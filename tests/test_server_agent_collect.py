"""上报通道编排层：令牌、鉴权、心跳判定、受理上报、下发请求。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from iims_server import agent_collect
from iims_server import agent_protocol as proto
from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, parse_metric_output
from iims_server.dao import host_agent as agent_dao
from iims_server.dao import host_monitor as host_dao
from iims_server.dao.scope import all_scope

_NOW = datetime(2026, 9, 25, 10, 0, 0)


@pytest.fixture
def world(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "数据库服务器", "腾讯云", "")
    return server_project.slug


# ========== 令牌测试 ==========


def test_generate_token_stores_only_the_hash_and_flips_method(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert issued.token.startswith(agent_collect.TOKEN_PREFIX)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert state.token_hash == agent_collect.hash_token(issued.token)
    assert issued.token not in state.token_hash
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "agent"


def test_authenticate_returns_the_identity_and_rejects_unknown_tokens(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    assert (identity.project_id, identity.ip) == (world, "10.0.0.9")
    assert agent_collect.authenticate(server_conn, "iims_agent_nope") is None
    assert agent_collect.authenticate(server_conn, "") is None


def test_regenerating_invalidates_the_old_token(server_conn, world):
    first = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    second = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert first.token != second.token
    assert agent_collect.authenticate(server_conn, first.token) is None
    assert agent_collect.authenticate(server_conn, second.token) is not None


def test_revoke_token_returns_host_to_ssh_and_invalidates(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    assert agent_collect.revoke_token(all_scope(), server_conn, world, "10.0.0.9") is True
    assert agent_collect.authenticate(server_conn, issued.token) is None
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "ssh"


def test_deleting_a_host_revokes_its_token(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    host_dao.delete_asset(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.authenticate(server_conn, issued.token) is None


# ========== 心跳与受理测试 ==========


def _hb(version="1"):
    return proto.decode_heartbeat_request(
        (
            f"agent_version\t{version}\n"
            f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
            "host_time\t2026-09-25T10:00:00+08:00\n"
        ).encode()
    )


def _report(request_id, **overrides):
    rows = {spec.name: (0, "1", "") for spec in COLLECTION_COMMANDS}
    rows.update(overrides)
    body = "".join(
        f"RESULT\t{name}\t{exit_code}\t{proto.b64_encode(out.encode())}\t"
        f"{proto.b64_encode(err.encode())}\n"
        for name, (exit_code, out, err) in rows.items()
    )
    return proto.decode_report(f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n{body}".encode())


def test_heartbeat_says_no_request_when_nothing_is_pending(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "no_request")
    # 心跳时间戳必须落库（页面「最近心跳」靠它）
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").last_heartbeat_at != ""


def test_heartbeat_reasons_are_a_closed_set_with_priority(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)

    # 版本过旧优先于"有请求"
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(version="0"), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "agent_outdated")

    # 切回 ssh ⇒ 不再下发（避免两种方式同时采）
    host_dao.upsert_asset(
        all_scope(), server_conn, world, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="ssh",
    )
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "method_not_agent")

    # 停用优先于一切
    host_dao.upsert_asset(
        all_scope(), server_conn, world, "10.0.0.9", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    host_dao.set_enabled_many(all_scope(), server_conn, world, ["10.0.0.9"], enabled=False)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert (plan.collect, plan.reason) == (False, "disabled")


def test_heartbeat_returns_the_command_list_derived_from_the_single_authority(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    plan = agent_collect.heartbeat(all_scope(), server_conn, identity, _hb(), now=_NOW)
    assert plan.collect is True
    assert plan.metrics == tuple((spec.name, spec.command) for spec in COLLECTION_COMMANDS)
    assert plan.expires_at != ""


def test_issue_requests_skips_hosts_without_a_token_or_disabled(server_conn, world):
    agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    issued = agent_collect.issue_requests(
        all_scope(), server_conn, world, ["10.0.0.9", "10.0.0.8"], kind="manual", now=_NOW
    )
    assert issued == ["10.0.0.9"]  # 10.0.0.8 没令牌 ⇒ 写不进请求槽


def test_accept_report_parses_with_the_ssh_parser_and_stores_metrics(server_conn, world):
    assert agent_collect.parse_metric_output is parse_metric_output  # 口径唯一
    # 包级重导出也要真的指向同一个函数（Task 2 的用例只调了模块属性，"从 __all__ 里被删掉"
    # 这件事它抓不到；这里补齐）
    from iims_server.collector import parse_metric_output as packaged

    assert packaged is parse_metric_output
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")

    outcome = agent_collect.accept_report(
        all_scope(), server_conn, identity,
        _report(state.request_id, cpu_cores=(0, str(8), ""), memory_capacity_gb=(0, str(16 * 1024**3), "")),
        now=_NOW,
    )
    assert (outcome.saved, outcome.failed) == (len(COLLECTION_COMMANDS), 0)
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert (summary["cpu_cores"], summary["memory_capacity_gb"]) == (8.0, 16.0)
    # 消费后请求槽清空
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id == ""


def test_accept_report_rejects_unknown_metrics_and_consumed_requests(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id

    bogus = proto.decode_report(
        f"REQUEST_ID\t{request_id}\n"
        f"RESULT\tnot_a_metric\t0\t{proto.b64_encode(b'1')}\t\n".encode()
    )
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, bogus, now=_NOW)
    assert exc.value.status == 400
    assert host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9") == {}

    agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    assert exc.value.status == 409


def test_accept_report_records_partial_failures_and_keeps_the_rest(server_conn, world):
    """单向降级：失败的指标写 `last_error`，成功的照常落库。

    只报了 2 个指标：`cpu_cores` 成功、`memory_capacity_gb` 失败，其余 12 个补成
    "主机未返回该指标" ⇒ saved=1、failed=13。
    """
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id

    report = proto.decode_report(
        f"REQUEST_ID\t{request_id}\n"
        f"RESULT\tcpu_cores\t0\t{proto.b64_encode(b'8')}\t\n"
        f"RESULT\tmemory_capacity_gb\t1\t{proto.b64_encode(b'')}\t{proto.b64_encode('没有权限'.encode())}\n".encode()
    )
    outcome = agent_collect.accept_report(all_scope(), server_conn, identity, report, now=_NOW)
    assert (outcome.saved, outcome.failed) == (1, len(COLLECTION_COMMANDS) - 1)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert state.last_error.startswith(str(len(COLLECTION_COMMANDS) - 1))
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert summary["cpu_cores"] == 8.0 and "memory_capacity_gb" not in summary


def test_accept_report_403_for_a_disabled_host(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    identity = agent_collect.authenticate(server_conn, issued.token)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    request_id = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id
    host_dao.set_enabled_many(all_scope(), server_conn, world, ["10.0.0.9"], enabled=False)
    with pytest.raises(agent_collect.ReportRejected) as exc:
        agent_collect.accept_report(all_scope(), server_conn, identity, _report(request_id), now=_NOW)
    assert exc.value.status == 403


def test_is_stale_only_after_the_threshold(server_conn, world):
    issued = agent_collect.generate_token(all_scope(), server_conn, world, "10.0.0.9", now=_NOW)
    agent_collect.issue_requests(all_scope(), server_conn, world, ["10.0.0.9"], kind="manual", now=_NOW)
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.is_stale(state, now=_NOW) is True  # 从未上报
    agent_collect.accept_report(
        all_scope(), server_conn, agent_collect.authenticate(server_conn, issued.token),
        _report(state.request_id), now=_NOW,
    )
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert agent_collect.is_stale(state, now=_NOW) is False
    assert agent_collect.is_stale(state, now=_NOW + timedelta(hours=27)) is True
