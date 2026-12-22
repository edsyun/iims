# iims_server/collector/flink_client.py
"""Flink REST 的 **GET-only** 客户端封装（方案 §5.1 / §5.4）。

**只许 ``GET`` 是硬约束**：Flink REST 无认证且 ``web-submit = true``——能连上 8081 的人
就能上传 jar 执行任意代码。巡检系统全程只读（与「绝不代改库」同一口径），所以本类
**只暴露 ``get()``**；`tests/test_flink_client_readonly.py` 用词边界正则钉住采集器源码
不得出现任何写动词或写端点（本 docstring 刻意不写它们的字面量，守卫连注释一起扫）。

其余口径（全部来自方案 §5.1 / §5.4）：

- **认证**：Flink REST 本身不认任何凭据（FLINK-10371 / FLINK-21108 的官方立场是
  要鉴权就挂反向代理）；``auth`` 是**可选**的 ``(user, password)``，供「前面挂了开了
  Basic Auth 的反向代理」的集群使用，``None`` = 不带 Authorization 头。
  401/403 一律按「集群不可达或需代理凭据」报中文原因，绝不重试。
- **超时与重试**：单实例 5 s，连接类失败重试 1 次（GET 幂等）；仍失败抛
  `FlinkUnreachableError`（``str`` 是可直接展示的中文原因）。
- **端点分两类**（指标预热规则，§5.0 实测 FLINK-32173）：``/overview`` 等事实端点
  直问 Dispatcher、不走指标缓存；``…/metrics`` 端点走 Web 端异步缓存、首读可能是
  任意旧的值——预热由采集器编排（先打一遍再等 12 s），本客户端不藏这个逻辑。
"""

from __future__ import annotations

import time
from typing import Any

import requests

__all__ = [
    "FlinkRestClient",
    "FlinkUnreachableError",
    "DEFAULT_TIMEOUT_SECONDS",
    "METRICS_WARMUP_WAIT_SECONDS",
]

#: 单实例超时（方案 §5.4：单实例 5 s）。
DEFAULT_TIMEOUT_SECONDS = 5.0

#: 指标预热后的正式读延迟 = `metrics.fetcher.update-interval`（现场默认 10 s）+ 2 s。
METRICS_WARMUP_WAIT_SECONDS = 12.0


class FlinkUnreachableError(Exception):
    """REST 不可达 / HTTP 错误；``str(exc)`` 是可直接展示给用户的中文原因。

    「连不上本身就是一个结论」（方案 §3 结论 2）：调用方把它翻成
    ``cluster_unreachable`` / ``jm_unreachable_count``，**绝不**按单向降级吞成
    messages 跳过。
    """


class FlinkRestClient:
    """一个 Flink REST 地址的只读客户端。

    所有响应按 JSON 解析；非 2xx / 连接失败 / 超时 / 非 JSON 一律抛
    `FlinkUnreachableError`（文案带地址与原因），调用方不区分异常子类。
    """

    def __init__(
        self,
        base_url: str,
        *,
        auth: tuple[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._auth = auth
        self._timeout = timeout

    @property
    def base_url(self) -> str:
        return self._base

    def get(self, path: str, **params: Any) -> Any:
        """``GET <base><path>`` 并返回 JSON 解析结果（重试 1 次，只对连接类失败）。

        4xx/5xx **不重试**（401/403 重试只会把同一口令再送一遍；404 重试没有意义）。
        """
        url = f"{self._base}{path}"
        last_reason = ""
        for attempt in (1, 2):
            try:
                response = requests.get(
                    url, params=params or None, auth=self._auth, timeout=self._timeout,
                )
            except requests.RequestException as exc:
                last_reason = f"连接失败：{exc.__class__.__name__}"
                if attempt == 1:
                    time.sleep(0.2)
                    continue
                raise FlinkUnreachableError(f"{self._base} {last_reason}") from exc
            if response.status_code in (401, 403):
                # Flink REST 本身无认证：401/403 只可能是反向代理在挡——按不可达口径报，
                # 提示代理凭据，而不是让人去 Flink 找"认证配置"。
                raise FlinkUnreachableError(
                    f"{self._base} 返回 {response.status_code}：集群不可达或需代理凭据"
                    "（Flink REST 自身不认证，检查反向代理的用户名/密码）"
                )
            if response.status_code >= 400:
                raise FlinkUnreachableError(
                    f"{self._base}{path} 返回 HTTP {response.status_code}"
                )
            try:
                return response.json()
            except ValueError as exc:
                raise FlinkUnreachableError(
                    f"{self._base}{path} 返回的不是 JSON（端口对错？）"
                ) from exc
        raise FlinkUnreachableError(f"{self._base} {last_reason}")  # pragma: no cover
