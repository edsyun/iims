# iims_server/collector/k8s_client.py
"""K8s 清单取数的 **GET-only** HTTP 客户端（设计稿 §3.1，A1 的机器化）。

**只许 GET 是硬约束**：巡检全程对集群零写入（与「绝不代改库」同一口径）。可注册
方法集合就是 `_TRANSPORT` 的键集合，运行时与测试面**共用同一份事实**：

* `registered_methods()` 返回 `_TRANSPORT` 键集合——测试钉 `== {"GET"}`；
* `_request` 只按名字查 `_TRANSPORT` 发起请求，查不到即 `RuntimeError` 拒绝；
  任何调用路径都不存在"临时换个动词"的口子。

异常三分法是 K1 的承重结构（设计 §3.1）——可达性、凭据、能力缺失三者必须分开：

* `K8sUnreachableError`：连接失败 / 超时 / TLS 失败 / console 5xx / 响应非 JSON；
* `K8sCredentialError`：401/403——「凭据无效或权限不足」，绝不与宕机混为一谈
  （抑制规则 7）；
* `K8sApiAbsentError`：404——**未注册不等于故障，也不等于正常**（F2 metrics-server、
  能力探测三态的前提）。

其余口径：

- **base 归一化**（`_normalize_base`）：只取 `scheme://host[:port]`，丢深链
  path/query/fragment；拒绝 userinfo；scheme 只允许 `http`/`https`（F3/F4）。
- **两条通道形态同一个客户端容纳**：`https://…`（6443 回退）**必须**带 CA 校验，
  代码里不存在关闭校验的开关；`http://…`（console NodePort）允许，但 token
  明文可截的风险写进设计 §13 D-7。
- **重试**：只对连接类失败重试 1 次（GET 幂等）；401/403/404/5xx 不重试
  ——重试只会把同一 token 再送一遍，并把撞锁风险乘二（F9）。
- **超时**：单请求 10 s（F5：现网最慢 pods 5.1 s）。
"""

from __future__ import annotations

import time
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests

__all__ = [
    "ALLOWED_METHODS",
    "registered_methods",
    "DEFAULT_TIMEOUT_SECONDS",
    "LIST_PAGE_LIMIT",
    "K8sUnreachableError",
    "K8sCredentialError",
    "K8sApiAbsentError",
    "K8sClient",
]

#: 唯一允许的方法集合（设计 §3.1）。`_TRANSPORT` 的键必须与之相等，测试双向钉。
ALLOWED_METHODS: frozenset[str] = frozenset({"GET"})

#: 真正的可注册传输表：运行时按名字查表发起请求，"已注册方法"以此为准——
#: 不是给测试看的第二份账。
_TRANSPORT: dict[str, Any] = {"GET": requests.get}

#: 单请求超时（F5）。
DEFAULT_TIMEOUT_SECONDS = 10.0

#: 分页兜底（配合 continue token，设计 §3.4）。
LIST_PAGE_LIMIT = 500


def registered_methods() -> frozenset[str]:
    """当前注册的 HTTP 方法集合——A1 机器断言的可断言入口。"""
    return frozenset(_TRANSPORT)


class K8sUnreachableError(Exception):
    """连接失败/超时/TLS 失败/console 5xx/响应非 JSON → K1「集群/控制台不可达」。"""


class K8sCredentialError(Exception):
    """401/403 → K1「凭据无效或权限不足，请检查配置」（与不可达分列，抑制规则 7）。"""


class K8sApiAbsentError(Exception):
    """404/组不存在 → 能力缺失（metrics-server 未装、endpointslices 未授权等）。"""


def _normalize_base(base_url: str) -> str:
    """任意配置串 → `scheme://host[:port]`；拒绝 userinfo 与非法 scheme（F3/F4）。"""
    text = (base_url or "").strip()
    parts = urlsplit(text if "//" in text else f"//{text}")
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"K8s 端点 scheme 只允许 http/https：{scheme or text!r}")
    if parts.username or parts.password:
        raise ValueError("K8s 端点不许携带 userinfo（凭据只走认证 provider，不进 URL）")
    host = (parts.hostname or "").strip()
    if not host:
        raise ValueError(f"K8s 端点缺少主机名：{text!r}")
    netloc = f"{host}:{parts.port}" if parts.port else host
    return f"{scheme}://{netloc}"       # 深链的 path/query/fragment 在这里丢掉


def _status_hint(response: requests.Response) -> str:
    """4xx/5xx 的 JSON Status 体 → 简短 reason 提示；解析不了就退 HTTP 码。"""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, Mapping) and payload.get("reason"):
        return f"{payload['reason']}"
    return "HTTP 响应无 JSON 原因字段"


class K8sClient:
    """一个集群端点的只读客户端。

    公开方法只有 `get()`（守卫测试 `test_k8s_client_readonly.py` 钉住类形态）；
    认证走注入的 `authorization_header()` 回调（`collector/k8s_auth.py`），
    本模块**不认识**"登录"这件事——Q14 透传与 6443 回退只改 base 与 provider。
    """

    def __init__(
        self,
        base_url: str,
        *,
        provider: Any = None,
        ca_path: str | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base = _normalize_base(base_url)
        self._provider = provider
        self._timeout = timeout
        # https 必须校验：给了 ca_path 就用它，否则走系统信任链——没有关闭开关。
        self._verify: Any = ca_path or True

    @property
    def base_url(self) -> str:
        return self._base

    @property
    def channel(self) -> str:
        """通道形态由 scheme 判定（F3：console NodePort 是 http，6443 回退必 https）。"""
        return "console" if self._base.startswith("http://") else "apiserver"

    def get(self, path: str, *, authenticated: bool = True, **params: Any) -> Any:
        """`GET <base><path>` 并返回 JSON 解析结果；异常按三分法抛出。

        `authenticated=False` 只供**免认证版本探针**（K1 用来把"不可达"与
        "凭据失效"分开，设计 §3.4 表），其余调用一律带 Authorization 头。
        """
        headers: dict[str, str] = {"Accept": "application/json"}
        if authenticated and self._provider is not None:
            headers["Authorization"] = self._provider.authorization_header()
        query = {k: v for k, v in params.items() if v is not None} or None
        url = f"{self._base}{path}"
        last_reason = ""
        for attempt in (1, 2):
            try:
                response = _TRANSPORT["GET"](
                    url, params=query, headers=headers,
                    timeout=self._timeout, verify=self._verify,
                )
            except requests.RequestException as exc:
                last_reason = f"连接失败：{exc.__class__.__name__}"
                if attempt == 1:
                    time.sleep(0.2)
                    continue            # 只重试连接类失败（GET 幂等）
                raise K8sUnreachableError(f"{self._base}{path} {last_reason}") from exc
            break
        code = response.status_code
        if code in (401, 403):
            raise K8sCredentialError(
                f"{self._base}{path} 返回 {code}（{_status_hint(response)}）："
                "凭据无效或权限不足，请检查配置"
            )
        if code == 404:
            raise K8sApiAbsentError(f"{self._base}{path} 返回 404：接口未注册")
        if code >= 500:
            raise K8sUnreachableError(
                f"{self._base}{path} 返回 HTTP {code}（集群/控制台不可达）"
            )
        if code >= 400:
            raise K8sUnreachableError(f"{self._base}{path} 返回 HTTP {code}")
        try:
            return response.json()
        except ValueError as exc:
            # console 未放行 SA token 时会回登录页 HTML（Q14 待验形态）——
            # 按通道异常报"不可达"，文案里点出最可能的原因。
            raise K8sUnreachableError(
                f"{self._base}{path} 响应不是 JSON（console 会话页/代理异常？）"
            ) from exc

    def _request(self, method: str, path: str, **params: Any) -> Any:
        """唯一内部出口：方法不在 `ALLOWED_METHODS` 里就直接拒绝。

        公开面只有 `get()`，本函数是第二道闸——即便将来有人绕开 `get` 调到这里，
        非注册方法也会 `RuntimeError`，而不是悄悄发出去。
        """
        if method not in ALLOWED_METHODS:
            raise RuntimeError(f"K8s 巡检只注册 {sorted(ALLOWED_METHODS)}，拒绝 {method!r}")
        return self.get(path, **params)
