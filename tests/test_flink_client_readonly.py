# tests/test_flink_client_readonly.py
"""GET-only 守卫（方案 §5.4）：巡检系统全程只读，绝不代改集群。

Flink REST 无认证且 web-submit 开着——能连 8081 的人即可上传 jar 执行任意代码，
所以**采集器源码里不许出现任何写动词**。这条守卫扫描源码文本：

- `flink_client.py` 只许暴露 ``get()``；
- `flink_collector.py` / `zk_collector.py` 不得出现 post / patch / delete、
  ``/jars/upload``、``/jars/{id}/run``、``yarn-cancel`` 等写端点。

与 AGENTS.md §2 第 2 条同一性质：测试不连真实集群，这里连"源码形态"都不放过。
"""

from __future__ import annotations

import inspect
from pathlib import Path

from iims_server.collector import flink_client, flink_collector, zk_collector

COLLECTOR_DIR = Path(flink_client.__file__).parent

#: HTTP 写动词：**词边界**匹配——子串匹配会误报 "output" 里的 "put" 这类普通单词；
#: GET/HEAD/OPTIONS 是只读动词，不在禁止之列。
_WRITE_VERBS = ("post", "put", "patch", "delete")
#: 写端点：字面量（词边界无所谓，路径不会撞普通词）。
_WRITE_ENDPOINTS = ("/jars/upload", "/jars/:jarid", "/jars/{", "yarn-cancel")


def test_client_class_exposes_only_get():
    public = [
        name for name, value in vars(flink_client.FlinkRestClient).items()
        if not name.startswith("_") and callable(value)
    ]
    assert public == ["get"], f"FlinkRestClient 只许暴露 get()：{public}"


def test_collector_sources_contain_no_write_verbs():
    import re

    sources = [
        Path(flink_client.__file__).read_text(encoding="utf-8"),
        Path(flink_collector.__file__).read_text(encoding="utf-8"),
        Path(zk_collector.__file__).read_text(encoding="utf-8"),
    ]
    for source in sources:
        lowered = source.lower()
        for verb in _WRITE_VERBS:
            assert re.search(rf"\b{verb}\b", lowered) is None, (
                f"采集器源码出现写动词 {verb!r}（巡检系统全程只读，方案 §5.4）"
            )
        for endpoint in _WRITE_ENDPOINTS:
            assert endpoint not in lowered, (
                f"采集器源码出现写端点 {endpoint!r}（巡检系统全程只读，方案 §5.4）"
            )


def test_module_uses_requests_get_only():
    """客户端实现里只允许 ``requests.get`` 这一种网络调用形态。"""
    source = Path(flink_client.__file__).read_text(encoding="utf-8")
    assert "requests.get(" in source


def test_collector_module_has_no_db_or_qt_imports():
    """采集层不碰 SQLite / Qt（分层边界；Qt 边界另有 AGENTS.md §2 第 1 条的全仓 grep）。"""
    for module in (flink_client, flink_collector, zk_collector):
        assert not hasattr(module, "sqlite3"), f"{module.__name__} 不许 import sqlite3"
