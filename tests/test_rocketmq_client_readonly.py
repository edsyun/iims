# tests/test_rocketmq_client_readonly.py
"""GET-only 守卫（设计 §6 采集行 / 误报抑制 11）：巡检系统全程只读，绝不代改集群。

KubeSphere token 拥有 namespace 级读权限，一旦被用来发写请求就是权限放大；Dashboard
的 normal 角色甚至能调写接口——「只读」只能由 IIMS 客户端硬保证。守卫扫描源码文本：

- `rocketmq_client.py` 只许暴露 ``get()``；
- `rocketmq_client.py` / `rocketmq_collector.py` 不得出现任何写动词或写端点字面量；
- 客户端实现里只允许 ``requests.get`` 这一种网络调用形态（探测走标准库 socket /
  http.client，同样只读）；
- 采集层不碰 SQLite / Qt。

与 `tests/test_flink_client_readonly.py` 同性质：连"源码形态"都不放过。
"""

from __future__ import annotations

import re
from pathlib import Path

from iims_server.collector import rocketmq_client, rocketmq_collector

#: HTTP 写动词：**词边界**匹配——子串匹配会误报 "output" 里的 "put" 这类普通单词。
_WRITE_VERBS = ("post", "put", "patch", "delete")
#: 写端点 / 写操作字面量（RocketMQ 侧：建删 Topic、重置位点、改配置）。
_WRITE_ENDPOINTS = (
    "createTopic", "deleteTopic", "resetOffset", "updateBrokerConfig",
    "consumer/delete", "/topic/delete",
)


def test_client_class_exposes_only_get():
    public = [
        name for name, value in vars(rocketmq_client.KubeSphereClient).items()
        if not name.startswith("_") and callable(value)
    ]
    assert public == ["get"], f"KubeSphereClient 只许暴露 get()：{public}"


def test_client_sources_contain_no_write_verbs():
    sources = [
        Path(rocketmq_client.__file__).read_text(encoding="utf-8"),
        Path(rocketmq_collector.__file__).read_text(encoding="utf-8"),
    ]
    for source in sources:
        lowered = source.lower()
        for verb in _WRITE_VERBS:
            assert re.search(rf"\b{verb}\b", lowered) is None, (
                f"采集器源码出现写动词 {verb!r}（巡检系统全程只读，设计误报抑制 11）"
            )
        for endpoint in _WRITE_ENDPOINTS:
            assert endpoint not in lowered, (
                f"采集器源码出现写端点/写操作 {endpoint!r}（巡检系统全程只读）"
            )


def test_module_uses_requests_get_only():
    """JSON 客户端实现里只允许 ``requests.get`` 这一种 requests 调用形态。"""
    source = Path(rocketmq_client.__file__).read_text(encoding="utf-8")
    assert "requests.get(" in source
    assert "requests.post" not in source.lower()


def test_collector_module_has_no_db_or_qt_imports():
    """采集层不碰 SQLite / Qt（分层边界；Qt 边界另有 AGENTS.md §2 第 1 条的全仓 grep）。"""
    for module in (rocketmq_client, rocketmq_collector):
        assert not hasattr(module, "sqlite3"), f"{module.__name__} 不许 import sqlite3"
