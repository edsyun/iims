# iims_server/collector/k8s_client.py
"""kube-apiserver 的 **GET-only** 客户端（设计文档 §2.1 / §4 第 8 条）。

**只许 ``GET`` 是硬约束**：巡检账号只授 ``get`` / ``list``（§2.1 的 RBAC YAML），
客户端也就只暴露 ``get()``——巡检系统全程只读，绝不 create / patch / delete。

其余口径：

- **认证**：``Authorization: Bearer <token>``（K8s 原生 ServiceAccount 的长期令牌，
  不是 KubeSphere 控制台的「服务账户」令牌——两者不通用，§2.1 专门澄清过）。
  token 只进请求头，**绝不进日志 / 异常文案 / argv**。
- **TLS**：``ca_pem`` 非空时写入临时文件作 CA bundle（自签集群的 CA 是公开资料，
  可落盘）；空则用系统信任链。**刻意不提供跳过校验的口子**——证书 SAN 不匹配
  就改地址或补 CA（§5.1 红线），TLS 错误按可行动中文原因抛出。
- **错误分类**：401 → token 失效（提示走轮换）；403 → RBAC 未绑定（提示贴
  §2.1 的 ClusterRoleBinding）；连接类 → 查 VPN 与端口；TLS 类 → 查地址与 CA。
  ``str(exc)`` 一律是可直接展示给运维的中文原因。
- **超时与重试**：单请求超时由调用方给定（集群配置，默认 10 s）；连接类失败重试
  1 次（GET 幂等）；4xx/5xx **不重试**。
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from typing import Any

import requests

__all__ = ["K8sClient", "K8sApiError", "DEFAULT_TIMEOUT_SECONDS"]

logger = logging.getLogger(__name__)

#: 单请求默认超时（秒）；真实取值来自集群配置 `k8s_cluster.timeout_seconds`。
DEFAULT_TIMEOUT_SECONDS = 10.0


class K8sApiError(Exception):
    """kube-apiserver 不可达 / HTTP 错误；``str(exc)`` 是可直接展示的中文原因。

    「连不上本身就是一个结论」（G1 集群可达）：调用方把它翻成 G1 的 fail finding，
    绝不静默吞成 messages。
    """


class K8sClient:
    """一个集群的只读客户端。所有响应按 JSON 解析；失败抛 `K8sApiError`。"""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        ca_pem: str = "",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not base_url.lower().startswith("https://"):
            raise K8sApiError(
                f"apiserver 地址必须是 https://（收到 {base_url!r}）；"
                "明文 http 不接受——token 在传输中会泄露"
            )
        self._base = base_url.rstrip("/")
        self._timeout = timeout
        self._ca_file: str | None = None
        if ca_pem.strip():
            # CA bundle 需要落盘路径（requests 不收 PEM 字符串）；CA 不是秘密，
            # 临时文件用后即删。写失败按 TLS 配置问题报。
            try:
                fd, path = tempfile.mkstemp(prefix="iims-ca-", suffix=".pem")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(ca_pem)
                self._ca_file = path
            except OSError as exc:
                raise K8sApiError(f"CA 证书暂存失败：{exc.__class__.__name__}") from exc
        self._verify: bool | str = self._ca_file or True
        # token 只进会话头；Session 复用连接，整轮采集一个客户端
        self._session = requests.Session()
        self._session.headers["Authorization"] = f"Bearer {token}"

    @property
    def base_url(self) -> str:
        return self._base

    def get(self, path: str, **params: Any) -> Any:
        """``GET <base><path>`` 并返回 JSON 解析结果（连接类失败重试 1 次）。"""
        url = f"{self._base}{path}"
        last_reason = ""
        for attempt in (1, 2):
            try:
                response = self._session.get(
                    url, params=params or None, timeout=self._timeout, verify=self._verify,
                )
            except requests.exceptions.SSLError as exc:
                raise K8sApiError(
                    f"TLS 校验失败（{exc.__class__.__name__}）："
                    "核对 apiserver 地址拼写与 CA 证书；不要关闭证书校验，"
                    "SAN 不匹配应改地址或补正确的 CA"
                ) from exc
            except requests.RequestException as exc:
                last_reason = f"连接失败：{exc.__class__.__name__}"
                if attempt == 1:
                    time.sleep(0.2)
                    continue
                raise K8sApiError(
                    f"{self._base} {last_reason}；请检查 VPN 连通与 6443 端口放行"
                ) from exc
            if response.status_code == 401:
                raise K8sApiError(
                    "认证失败（401）：token 无效或已过期，请在「更换 Token」里轮换凭据"
                )
            if response.status_code == 403:
                raise K8sApiError(
                    "权限不足（403）：RBAC 未绑定只读 ClusterRole，"
                    "请按设计文档 §2.1 的 YAML 创建 ClusterRoleBinding 后重试"
                )
            if response.status_code >= 400:
                raise K8sApiError(
                    f"{self._base}{path} 返回 HTTP {response.status_code}"
                )
            try:
                return response.json()
            except ValueError as exc:
                raise K8sApiError(
                    f"{self._base}{path} 返回的不是 JSON（地址是不是指向了别的服务？）"
                ) from exc
        raise K8sApiError(f"{self._base} {last_reason}")  # pragma: no cover

    def close(self) -> None:
        """关连接 + 删 CA 临时文件；重复调用无害。"""
        try:
            self._session.close()
        except Exception:  # noqa: BLE001 —— 清理失败不拖垮采集
            pass
        if self._ca_file:
            try:
                os.unlink(self._ca_file)
            except OSError:
                pass
            self._ca_file = None
