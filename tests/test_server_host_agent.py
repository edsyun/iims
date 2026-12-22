"""`host_agent` DAO：令牌哈希落库、单槽待采请求、上报的**原子**消费。

三条要守住的语义：

1. **只存哈希**：任何 DAO 函数都不接受明文令牌（明文只在 `agent_collect.generate_token` 的返回值里）；
2. **单槽请求**：新的待采请求**覆盖**旧的（不排队），且只有"有令牌的行"才写得进去；
3. **原子消费**：``finish_report`` 要么"消费请求 + 写指标"同时成立，要么一行都不写——
   ``host_metrics`` 没有唯一索引，分成两个事务时进程崩在中间会让重试**灌重复行**。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from iims_server.dao import host_agent as agent_dao
from iims_server.dao import host_monitor as host_dao
from iims_server.dao.host_agent import ReportConflict
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import now_text

_NOW = datetime(2026, 9, 25, 10, 0, 0)


@pytest.fixture
def world(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    agent_dao.upsert_token(
        all_scope(), server_conn, server_project.slug, "10.0.0.9", token_hash="a" * 64, now=_NOW
    )
    return server_project.slug


def test_upsert_token_flips_collection_method(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    agent_dao.upsert_token(
        all_scope(), server_conn, server_project.slug, "10.0.0.9", token_hash="b" * 64, now=_NOW
    )
    asset = host_dao.get_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9")
    assert asset.collection_method == "agent"
    assert agent_dao.get_agent(all_scope(), server_conn, server_project.slug, "10.0.0.9").token_hash == "b" * 64


def test_clear_token_also_returns_the_host_to_ssh(server_conn, world):
    assert agent_dao.clear_token(all_scope(), server_conn, world, "10.0.0.9") is True
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").token_hash == ""
    # 没有令牌却挂着 agent 方式 = 服务端会一直下发没人领的请求（页面永远"待上报"）
    assert host_dao.get_asset(all_scope(), server_conn, world, "10.0.0.9").collection_method == "ssh"


def test_set_request_overwrites_the_single_slot(server_conn, world):
    expires = now_text(_NOW + timedelta(hours=6))
    assert agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="scheduled", expires_at=expires, now=_NOW,
    )
    assert agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r2", kind="manual", expires_at=expires, now=_NOW,
    )
    state = agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9")
    assert (state.request_id, state.request_kind) == ("r2", "manual")
    assert [s.ip for s in agent_dao.list_pending(all_scope(), server_conn, world)] == ["10.0.0.9"]


def test_set_request_without_a_token_row_is_a_noop(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "应用服务器", "腾讯云", "")
    assert agent_dao.set_request(
        all_scope(), server_conn, server_project.slug, "10.0.0.8",
        request_id="r1", kind="manual", expires_at=now_text(_NOW + timedelta(hours=6)), now=_NOW,
    ) is False


def test_finish_report_consumes_the_request_and_writes_metrics_atomically(server_conn, world):
    expires = now_text(_NOW + timedelta(hours=6))
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="manual", expires_at=expires, now=_NOW,
    )
    saved = agent_dao.finish_report(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", metrics=[("cpu_cores", 8.0, None)], error="", now=_NOW,
    )
    assert saved == 1
    assert agent_dao.get_agent(all_scope(), server_conn, world, "10.0.0.9").request_id == ""
    assert host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")["cpu_cores"] == 8.0


def test_finish_report_rejects_a_consumed_or_expired_request_without_writing(server_conn, world):
    """重复上报 / 过期 / id 不匹配：**一条指标都不许写**（幂等）。"""
    expires = now_text(_NOW + timedelta(hours=6))
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", kind="manual", expires_at=expires, now=_NOW,
    )
    agent_dao.finish_report(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r1", metrics=[("cpu_cores", 8.0, None)], error="", now=_NOW,
    )
    with pytest.raises(ReportConflict):
        agent_dao.finish_report(
            all_scope(), server_conn, world, "10.0.0.9",
            request_id="r1", metrics=[("cpu_cores", 99.0, None)], error="", now=_NOW,
        )
    # 过期也要拒
    agent_dao.set_request(
        all_scope(), server_conn, world, "10.0.0.9",
        request_id="r2", kind="manual", expires_at=now_text(_NOW - timedelta(seconds=1)), now=_NOW,
    )
    with pytest.raises(ReportConflict):
        agent_dao.finish_report(
            all_scope(), server_conn, world, "10.0.0.9",
            request_id="r2", metrics=[("cpu_cores", 77.0, None)], error="", now=_NOW,
        )
    summary = host_dao.get_metrics_summary(all_scope(), server_conn, world, "10.0.0.9")
    assert summary["cpu_cores"] == 8.0


def test_find_by_token_hash_is_the_only_function_without_a_scope(server_conn, world):
    """鉴权时还不知道项目，所以查找跨项目做；它不返回任何项目数据。

    （``idx_host_agent_token`` 是**部分**唯一索引：SQLite 不认为 ``token_hash = ?`` 能推出
    ``token_hash <> ''``，所以查询里那句 ``AND token_hash <> ''`` 不能被"优化"掉——
    去掉它就从索引查找退化成全表扫描。见 DAO 里的说明。）
    """
    state = agent_dao.find_by_token_hash(server_conn, "a" * 64)
    assert (state.scope, state.ip) == (world, "10.0.0.9")
    assert agent_dao.find_by_token_hash(server_conn, "") is None


def test_scope_isolation(server_conn, world):
    """别的项目拿不到这一行（``for_projects`` 之外的 project_id 一律 PermissionError）。"""
    from iims_server.dao import projects as projects_dao

    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    with pytest.raises(PermissionError):
        agent_dao.get_agent(for_projects([world]), server_conn, other.slug, "10.0.0.9")
