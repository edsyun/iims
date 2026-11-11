# iims_server/collector/rocketmq_client.py
"""KubeSphere/k8s 只读 API 的 **GET-only** 客户端 + NodePort 探测（RocketMQ 巡检 A 面）。

**只许 ``GET`` 是硬约束**（设计 §6 采集行 / 误报抑制 11）：巡检系统全程只读，本类
**只暴露 ``get()``**；`tests/test_rocketmq_client_readonly.py` 用词边界正则钉住采集器
源码不得出现任何写动词（本 docstring 刻意不写它们的字面量，守卫连注释一起扫）。

其余口径（设计 §5 车道 A / §附A 已核实的端点）：

- **认证**：``token`` 是 KubeSphere 只读账号的 Bearer token；``None``/空 = 不带
  Authorization 头（浏览器 cookie 不构成服务端凭据，设计 A2）。401 按「凭据不可用」、
  403 按「权限不足」分开报中文原因（错误分类闭环 §6.1 依赖这两句区分 2 / 5），绝不重试。
- **超时与重试**：单地址 5 s，连接类失败重试 1 次（GET 幂等）；仍失败抛
  `RocketMQUnreachableError`（``str`` 是可直接展示的中文原因）。
- **端点**：namespace 级资源走 ``/api/v1`` 与 ``/apis/apps/v1``（KubeSphere 3.4.1 网关
  放行性是 P0 第 0 步验证项；验证不过换 apiserver + SA token，本类不改）；PV 与节点
  是集群级资源（``/api/v1/persistentvolumes``、``/api/v1/nodes``），需要集群级只读权限。
- **探测**：NodePort 可达性用标准库 socket（TCP）与 http.client（Dashboard 的 HTTP
  探测）——`requests` 只用于 JSON 客户端，探测不引入它。HTTP 探测只发 **GET** 且
  认任何响应码（401/403/302 都证明服务在），绝不发写动词。
"""

from __future__ import annotations

import http.client
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import requests

__all__ = [
    "KubeSphereClient",
    "RocketMQUnreachableError",
    "DEFAULT_TIMEOUT_SECONDS",
    "probe_nodeport_tcp",
    "probe_dashboard_http",
]

#: 单地址超时（设计 §5 车道 A：单地址 5 s）。
DEFAULT_TIMEOUT_SECONDS = 5.0

#: NodePort TCP 探测超时（与办公网「超时（非拒绝）」的现场观察对齐，短超时快速失败）。
PROBE_TIMEOUT_SECONDS = 3.0


class RocketMQUnreachableError(Exception):
    """K8s API 不可达 / HTTP 错误；``str(exc)`` 是可直接展示给用户的中文原因。

    「连不上本身就是一个结论」（设计 §3 结论 2）：调用方把它翻成
    ``cluster_unreachable`` / ``lane_a_failed``，**绝不**按单向降级吞成 messages 跳过。
    """


class KubeSphereClient:
    """一个 KubeSphere/k8s API 地址的只读客户端。

    所有响应按 JSON 解析；非 2xx / 连接失败 / 超时 / 非 JSON 一律抛
    `RocketMQUnreachableError`（文案带地址与原因），调用方不区分异常子类。
    """

    def __init__(
        self,
        base_url: str,
        *,
        token: str = "",
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token or ""
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return self._base

    def _headers(self) -> dict[str, str]:
        if not self._token:
            return {}
        return {"Authorization": f"Bearer {self._token}"}

    def get(self, path: str, **params: Any) -> Any:
        """``GET <base><path>`` 并返回 JSON 解析结果（重试 1 次，只对连接类失败）。

        4xx/5xx **不重试**（401/403 重试只会把同一 token 再送一遍；404 重试没有意义）。
        """
        url = f"{self._base}{path}"
        last_reason = ""
        for attempt in (1, 2):
            try:
                response = requests.get(
                    url, params=params or None, headers=self._headers(),
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_reason = f"连接失败：{exc.__class__.__name__}"
                if attempt == 1:
                    time.sleep(0.2)
                    continue
                raise RocketMQUnreachableError(f"{self._base} {last_reason}") from exc
            if response.status_code == 401:
                # 401 与 403 分开说：_classify_error 把「凭据/认证」归 lane_a_error=2
                # （认证失败）、「权限不足/403」归 5——合并文案会让坏 token 被引导去
                # 申请权限，方向给错
                raise RocketMQUnreachableError(
                    f"{self._base}{path} 返回 401：KubeSphere 凭据不可用"
                    "（token 过期或已失效？重新生成后在集群页重新保存）"
                )
            if response.status_code == 403:
                raise RocketMQUnreachableError(
                    f"{self._base}{path} 返回 403：KubeSphere 权限不足"
                    "（申请 namespace 级只读授权）"
                )
            if response.status_code >= 400:
                raise RocketMQUnreachableError(
                    f"{self._base}{path} 返回 HTTP {response.status_code}"
                    "（网关不放行该路径？见设计 §5.1 第 0 步）"
                )
            try:
                return response.json()
            except ValueError as exc:
                raise RocketMQUnreachableError(
                    f"{self._base}{path} 返回的不是 JSON（地址或网关对错？）"
                ) from exc
        raise RocketMQUnreachableError(f"{self._base} {last_reason}")  # pragma: no cover


# ---------------------------------------------------------------------------
# NodePort / Dashboard 探测（R20；标准库实现，不用 requests）
# ---------------------------------------------------------------------------

def probe_nodeport_tcp(host: str, port: int, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """TCP 三次握手探测（非纯判健康的协议探测——P0 的 R20 只做通道可用性口径）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe_dashboard_http(url: str, *, timeout: float = PROBE_TIMEOUT_SECONDS) -> bool:
    """Dashboard（31028）的 HTTP 探测：**只发 GET**，任何 HTTP 响应都算「服务在」。

    连接失败 / 超时 / 非 HTTP 响应一律 False（调用方按 ``dashboard_http_fail`` 黄档处理）。
    """
    parts = urlsplit(url if "//" in url else f"http://{url}")
    host = parts.hostname or ""
    if not host:
        return False
    port = parts.port or (443 if parts.scheme == "https" else 80)
    target = parts.path or "/"
    try:
        if parts.scheme == "https":
            connection = http.client.HTTPSConnection(host, port, timeout=timeout)
        else:
            connection = http.client.HTTPConnection(host, port, timeout=timeout)
    except (ValueError, OSError):
        return False
    try:
        connection.request("GET", target, headers={"User-Agent": "iims-probe"})
        response = connection.getresponse()
        response.read(64)  # 读完一小块即算拿到响应，不吞整个 body
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        try:
            connection.close()
        except Exception:  # noqa: BLE001 —— 探测收尾失败不影响结果
            pass
