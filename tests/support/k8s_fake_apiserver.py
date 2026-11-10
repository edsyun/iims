# tests/support/k8s_fake_apiserver.py
"""S1c 离线假 apiserver：路由表 + 三态故障注入 + 调用台账。

AGENTS.md §2 第 2 条的 K8s 形态——测试连真实时钟都不必（`clock` 注入），
更不碰 6443/console。用法：`install(monkeypatch, k8s_client)` 把
`_TRANSPORT` 整个换成 `handle`，注册表机器断言不受影响（换的是键值，
键集合仍是 {GET}）。
"""

from __future__ import annotations

from typing import Any, Callable
from urllib.parse import urlsplit

import requests


class FakeResponse:
    """最小响应形态：`status_code` + `json()`；`not_json=True` 复现登录页 HTML。"""

    def __init__(self, status_code: int = 200, payload: Any = None,
                 not_json: bool = False) -> None:
        self.status_code = status_code
        self._payload = payload
        self._not_json = not_json

    def json(self) -> Any:
        if self._not_json:
            raise ValueError("响应不是 JSON")
        return self._payload


def list_payload(items: list[dict], continue_token: str | None = None) -> dict:
    """apiserver list 响应骨架；continue 放 metadata（分页契约位）。"""
    meta: dict[str, Any] = {}
    if continue_token:
        meta["continue"] = continue_token
    return {"metadata": meta, "items": items}


class FakeApiserver:
    """路径精确匹配路由 + 前缀匹配故障注入；`calls` 是逐调用台账。

    * `route(path, payload_or_callable)`：callable 收本次 query params；
    * `fail_with(prefix, status, ...)`：401/403/404/5xx 三态注入；
    * `fail_connect(prefix, times)`：前 `times` 次抛 `requests.ConnectionError`
      （客户端连接类重试 1 次的行为面就靠它）；
    * 未命中路由 = 404 NotFound（与真实 apiserver 一致）。
    """

    def __init__(self) -> None:
        self.routes: dict[str, Any] = {}
        self._failures: list[tuple[str, dict[str, Any]]] = []
        self.calls: list[dict[str, Any]] = []

    def route(self, path: str, payload: Any) -> "FakeApiserver":
        self.routes[path] = payload
        return self

    def fail_with(self, prefix: str, status: int, *, reason: str = "",
                  not_json: bool = False) -> "FakeApiserver":
        self._failures.append((prefix, {"status": status, "reason": reason,
                                       "not_json": not_json}))
        return self

    def fail_connect(self, prefix: str, times: int = 1) -> "FakeApiserver":
        self._failures.append((prefix, {"connect": times}))
        return self

    def paths_called(self) -> list[str]:
        return [c["path"] for c in self.calls]

    def params_for(self, path: str, index: int = 0) -> dict[str, Any]:
        hits = [c["params"] or {} for c in self.calls if c["path"] == path]
        return hits[index] if len(hits) > index else {}

    def handle(self, url: str, params: dict | None = None, headers: dict | None = None,
               timeout: float | None = None, verify: Any = None) -> FakeResponse:
        path = urlsplit(url).path
        self.calls.append({"url": url, "path": path, "params": params,
                           "headers": headers or {}, "timeout": timeout,
                           "verify": verify})
        for prefix, spec in self._failures:
            if not path.startswith(prefix):
                continue
            if "connect" in spec:
                if spec["connect"] > 0:
                    spec["connect"] -= 1
                    raise requests.ConnectionError("假连接失败（超时/TLS 同型）")
                continue
            payload = {"reason": spec["reason"] or "Forbidden"}
            if spec["status"] == 404:
                payload = {"reason": "NotFound"}
            return FakeResponse(spec["status"], payload, not_json=spec["not_json"])
        if path not in self.routes:
            return FakeResponse(404, {"reason": "NotFound"})
        entry = self.routes[path]
        payload = entry(params or {}) if callable(entry) else entry
        return FakeResponse(200, payload)

    def install(self, monkeypatch, client_module) -> "FakeApiserver":
        """把客户端模块的传输注册表整体换成 `handle`（键仍是唯一 GET）。"""
        monkeypatch.setattr(client_module, "_TRANSPORT", {"GET": self.handle})
        return self
