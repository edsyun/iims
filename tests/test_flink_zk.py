# tests/test_flink_zk.py
"""ZK quorum 判定用例（§4.3 Z1/Z2 / §5.5）：假探针，绝不连真 ZK。

覆盖：leader ≠ 1 判 fail、只连上 1 台判多数派丢失、单台掉线判红不判 fail、
srvr 全盲按 quorum 异常保守判、AdminServer → 4lw 降级顺序、解析器边界。
"""

from __future__ import annotations

from iims_server.collector.zk_collector import (
    ZkNodeResult,
    check_quorum,
    parse_srvr_mode,
)

ENDPOINTS = ["10.178.8.125:2181", "10.178.8.126:2181", "10.178.8.127:2181"]


def _probe_factory(modes: dict[str, str | None], unreachable: set[str] = frozenset()):
    """构造假单节点探针：``modes`` 是 endpoint → 角色（None = 通了但取不到角色）。"""

    def probe(endpoint: str, timeout: float) -> ZkNodeResult:
        if endpoint in unreachable:
            return ZkNodeResult(endpoint, reachable=False, reason="连接超时")
        return ZkNodeResult(endpoint, reachable=True, mode=modes.get(endpoint))

    return probe


def test_healthy_quorum_one_leader_two_followers():
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory({
            ENDPOINTS[0]: "leader", ENDPOINTS[1]: "follower", ENDPOINTS[2]: "follower",
        }),
    )
    assert result.numeric == {"zk_quorum_lost": 0.0, "zk_node_down": 0.0}
    assert "1 leader + 2 follower" in result.summary
    assert result.messages == []


def test_no_leader_is_quorum_lost():
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory({
            ENDPOINTS[0]: "follower", ENDPOINTS[1]: "follower", ENDPOINTS[2]: "follower",
        }),
    )
    assert result.numeric["zk_quorum_lost"] == 1.0
    assert any("quorum 异常" in m for m in result.messages)


def test_split_brain_two_leaders_is_quorum_lost():
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory({
            ENDPOINTS[0]: "leader", ENDPOINTS[1]: "leader", ENDPOINTS[2]: "follower",
        }),
    )
    assert result.numeric["zk_quorum_lost"] == 1.0


def test_minority_reachable_is_quorum_lost():
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory(
            {ENDPOINTS[0]: "leader"}, unreachable={ENDPOINTS[1], ENDPOINTS[2]},
        ),
    )
    assert result.numeric["zk_quorum_lost"] == 1.0
    assert result.numeric["zk_node_down"] == 2.0


def test_single_node_down_is_warning_not_fail():
    """Z2：掉 1 台还剩 2 台（多数派在），只是红色预警不是 fail。"""
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory(
            {ENDPOINTS[0]: "leader", ENDPOINTS[1]: "follower"},
            unreachable={ENDPOINTS[2]},
        ),
    )
    assert result.numeric["zk_quorum_lost"] == 0.0
    assert result.numeric["zk_node_down"] == 1.0
    assert any("不可达" in m for m in result.messages)


def test_all_blind_is_conservative_quorum_lost():
    """三台都通但都取不到角色（srvr 全盲）→ 拿不到 ≠ 正常，按 quorum 异常保守判。"""
    result = check_quorum(
        ENDPOINTS,
        _probe=_probe_factory({
            ENDPOINTS[0]: None, ENDPOINTS[1]: None, ENDPOINTS[2]: None,
        }),
    )
    assert result.numeric["zk_quorum_lost"] == 1.0
    assert any("全盲" in m or "取不到角色" in m for m in result.messages)


def test_empty_endpoints_is_noop():
    result = check_quorum([], _probe=_probe_factory({}))
    assert result.numeric["zk_quorum_lost"] == 0.0
    assert result.summary == ""


# ---- AdminServer → 4lw 降级 ---------------------------------------------------


def test_adminserver_first_then_4lw_fallback(monkeypatch):
    """AdminServer 取不到角色时退 4lw（§5.5 的降级顺序）。"""
    from iims_server.collector import zk_collector as zkc

    class FakeResponse:
        status_code = 404
        def json(self):  # pragma: no cover
            return {}

    monkeypatch.setattr(
        zkc.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应二次请求 AdminServer")),
    )

    def fake_socket_conn(address, timeout):
        class FakeSock:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def sendall(self, data):
                assert data == b"srvr\n"
            def settimeout(self, value):
                pass
            def recv(self, n):
                return b"Zookeeper version: 3.9.6\r\nMode: leader\r\n"

        return FakeSock()

    monkeypatch.setattr(zkc.socket, "create_connection", fake_socket_conn)
    # AdminServer 404 → 退 4lw
    monkeypatch.setattr(
        zkc, "_probe_admin", lambda endpoint, timeout: ZkNodeResult(
            endpoint, reachable=False, reason="AdminServer 返回 HTTP 404",
        )
    )
    result = zkc._probe_node("10.178.8.125:2181", 3.0)
    assert result.reachable is True
    assert result.mode == "leader"
    assert result.path == "4lw"


def test_parse_srvr_mode_variants():
    assert parse_srvr_mode("Zookeeper version: 3.9.6\r\nMode: leader\r\n") == "leader"
    assert parse_srvr_mode("mode: FOLLOWER\n") == "follower"
    assert parse_srvr_mode("no mode line") is None
    assert parse_srvr_mode("") is None
    assert parse_srvr_mode(None) is None
