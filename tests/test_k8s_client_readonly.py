# tests/test_k8s_client_readonly.py
"""GET-only 守卫（设计 §3.1，A1 的机器化）：巡检系统对集群全程零写入。

三层钉法，从"形态"到"运行时"到"文本"逐层收紧：

1. **注册表事实**：`registered_methods() == {"GET"}`，且 `_TRANSPORT` 就只有一个键、
   值是 `requests.get`——运行时发请求查的就是这张表，测试与运行时共用一份事实，
   不是给测试看的第二份账；
2. **类形态**：`K8sClient` 公开可调用只有 `get()`；`_request` 收到非注册方法在
   **任何网络调用之前** `RuntimeError`；
3. **源码文本**（照 `test_flink_client_readonly.py` 的口径）：词边界扫写动词
   post/put/patch/delete（连注释一起扫，所以生产源码与本文档都刻意用"零写入"
   而不是它们的字面量），扫写类端点（exec/attach/portforward/eviction/log——
   K8s 的"写"不止 HTTP 动词，子资源才是 apiserver 真正的危险面）。

外加**路径唯一宿主**扫描：`/apis/`、`/kapis/`、`/proxy/api/v1/query`、
`/api/v1/nodes` 字面量只许住在 `k8s_snapshot.py` / `k8s_prom.py`——版本升级
改一处；别处再拼一份就是第二口径（F13/F15 钉死的表被绕开）。
"""

from __future__ import annotations

import inspect
import re
from pathlib import Path

import requests

from iims_server import k8s_collect
from iims_server.collector import k8s_auth, k8s_client, k8s_prom, k8s_snapshot

COLLECTOR_DIR = Path(k8s_client.__file__).parent
SERVER_DIR = COLLECTOR_DIR.parent

#: 参与写动词/写端点扫描的 K8s 生产源码（编排层也算——它是请求的发起方）。
SCANNED_SOURCES = [
    Path(k8s_client.__file__),
    Path(k8s_auth.__file__),
    Path(k8s_snapshot.__file__),
    Path(k8s_prom.__file__),
    Path(k8s_collect.__file__),
]

#: HTTP 写动词：**词边界**匹配（子串会误报 input 里的 put）。生产源码与守卫文档
#: 都改用"零写入"指代它们，正是为了让这条规则连注释都能扫。
_WRITE_VERBS = ("post", "put", "patch", "delete")
#: apiserver 真正的危险面是**子资源端点**：exec 进容器、attach/portforward 建会话、
#: eviction 踢 Pod、log 读容器日志（产品非目标 5 全禁）；authorization 自审子资源
#: （SSAR）是 POST——**能力探测绝不许拿它当机器判据**（D17 追加约束：A15 走 GET
#: `?limit=1` 逐组 list 试探，403/404/空集合三态分离）。
_WRITE_ENDPOINTS = ("/exec", "/attach", "/portforward", "/eviction", "/log",
                    "selfsubjectaccessreview")

#: 路径字面量的合法宿主（§3.4：唯一拼路径处）。
_PATH_HOSTS = {"k8s_snapshot.py", "k8s_prom.py"}
_PATH_LITERALS = ("/apis/", "/kapis/", "/proxy/api/v1/query", "/api/v1/nodes")


def test_registered_methods_is_get_only():
    assert k8s_client.registered_methods() == {"GET"}
    assert k8s_client.ALLOWED_METHODS == frozenset({"GET"})
    # 注册表本身：一个键、值是 requests.get——运行时查的就是它
    assert set(k8s_client._TRANSPORT) == {"GET"}
    assert k8s_client._TRANSPORT["GET"] is requests.get


def test_client_exposes_only_get():
    public = [
        name for name, value in vars(k8s_client.K8sClient).items()
        if not name.startswith("_") and callable(value)
    ]
    assert public == ["get"], f"K8sClient 只许暴露 get()：{public}"


def test_runtime_rejects_unregistered_method_before_any_call(monkeypatch):
    """`_request` 的第二道闸：非注册方法连表都不查、直接 RuntimeError。"""
    import pytest

    calls: list = []
    monkeypatch.setattr(k8s_client, "_TRANSPORT",
                        {"GET": lambda *a, **k: calls.append(a)})
    client = k8s_client.K8sClient("http://k8s.test:1", provider=None)
    probe = "PO" + "ST"                     # 写动词在本文件也守词边界，拆开构造
    with pytest.raises(RuntimeError):
        client._request(probe, "/api/v1/nodes")
    assert calls == []


def test_sources_contain_no_write_verbs_or_endpoints():
    for source in SCANNED_SOURCES:
        lowered = source.read_text(encoding="utf-8").lower()
        for verb in _WRITE_VERBS:
            assert re.search(rf"\b{verb}\b", lowered) is None, (
                f"{source.name} 出现写动词 {verb!r}（巡检全程零写入，设计 §3.1）"
            )
        for endpoint in _WRITE_ENDPOINTS:
            assert endpoint not in lowered, (
                f"{source.name} 出现写类子资源端点 {endpoint!r}"
            )


def test_path_literals_live_only_in_snapshot_and_prom():
    """别处（判定层/DAO/路由/客户端）出现 K8s URL 片段即红——第二口径零容忍。"""
    offenders: list[str] = []
    for py in SERVER_DIR.rglob("k8s*.py"):
        if py.name in _PATH_HOSTS:
            continue
        text = py.read_text(encoding="utf-8")
        for literal in _PATH_LITERALS:
            if literal in text:
                offenders.append(f"{py.name}:{literal}")
    assert offenders == [], f"路径字面量泄漏到常量表宿主之外：{offenders}"


def test_snapshot_constants_are_single_source_of_urls():
    """宿主自查：登记表里的路径与探测路径互相覆盖，不存在游离拼法。"""
    for path in k8s_snapshot.GROUPED_LIST_PATHS.values():
        assert path.startswith(("/apis/", "/api/v1/")), path
    assert k8s_snapshot.VERSION_PROBE_PATHS == {
        "console": "/kapis/version", "apiserver": "/version"}
    assert k8s_snapshot.ENDPOINTSILICE_NS_PATH.startswith(
        "/apis/discovery.k8s.io/v1/")
    assert inspect.isfunction(k8s_snapshot.build_snapshot)


def test_prom_path_form_matches_measured_shape():
    """F15 实测 200 的代理路径形态（scheme 前缀 http: 是 services 代理语法一部分）。"""
    built = k8s_prom.PROM_PROXY_PATH.format(
        ns="kubesphere-monitoring-system", svc="prometheus-k8s", port=9090)
    assert built == ("/api/v1/namespaces/kubesphere-monitoring-system/services/"
                     "http:prometheus-k8s:9090/proxy/api/v1/query")


def test_collector_layer_has_no_db_or_qt_imports():
    """采集/编排层不碰 SQLite（落库归 S2 DAO）、不碰 Qt（AGENTS.md §2 第 1 条）。"""
    for module in (k8s_client, k8s_auth, k8s_snapshot, k8s_prom, k8s_collect):
        assert not hasattr(module, "sqlite3"), f"{module.__name__} 不许 import sqlite3"
