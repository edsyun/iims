# tests/test_rocketmq_dao.py
"""RocketMQ 集群 DAO 单测（照 test_flink_dao 形态）：迁移建表、CRUD、scope 守卫、
项目隔离、凭据三态、metrics_json 无结论列。
"""

from __future__ import annotations

import json

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import secretstore
from iims_server.dao import projects as projects_dao
from iims_server.dao import rocketmq_clusters as dao
from iims_server.dao.scope import all_scope, for_projects
from iims_server.rocketmq_verdict import MqCheck

MASTER_KEY = b"0123456789abcdef0123456789abcdef"  # 恰好 32 字节（secrets.KEY_BYTES）


def _make_cluster(conn, slug, name="rocketmq-helm", **kwargs):
    return dao.create_cluster(
        all_scope(), conn, slug, name=name,
        ks_api_url="http://ks.example:30880",
        dashboard_url="http://ks.example:31028",
        nodeport_endpoints="10.178.8.113:31028,10.178.8.113:31871",
        **kwargs,
    )


# ---- 迁移 --------------------------------------------------------------------


def test_migration_23_creates_rocketmq_tables(server_conn):
    names = {
        row["name"]
        for row in server_conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "rocketmq_cluster", "rocketmq_cluster_credential",
        "rocketmq_check", "rocketmq_metrics",
    } <= names


def test_rocketmq_check_has_no_conclusion_columns_beyond_contract(server_conn):
    """`rocketmq_check` 的 verdict 二值 CHECK + severity 三色 CHECK 必须在列定义里。"""
    ddl = server_conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='rocketmq_check'"
    ).fetchone()["sql"]
    assert "CHECK(verdict IN ('ok','fail'))" in ddl
    assert "CHECK(severity IN ('ok','warning','critical'))" in ddl
    assert "run_id" in ddl


# ---- CRUD --------------------------------------------------------------------


def test_create_and_get_cluster(server_conn, server_project):
    cluster = _make_cluster(server_conn, server_project.slug)
    assert cluster.id
    fetched = dao.get_cluster(all_scope(), server_conn, server_project.slug, cluster.id)
    assert fetched is not None
    assert fetched.ks_api_url == "http://ks.example:30880"
    assert fetched.namespace == "rocketmq"
    assert fetched.r20_business_impact is False
    # 派生面：pv_hosts 从 pv_paths 派生
    assert fetched.pv_host_list() == []


def test_duplicate_name_rejected(server_conn, server_project):
    _make_cluster(server_conn, server_project.slug, name="同名")
    with pytest.raises(ValueError, match="同名集群已存在"):
        _make_cluster(server_conn, server_project.slug, name="同名")


def test_update_and_toggle(server_conn, server_project):
    cluster = _make_cluster(server_conn, server_project.slug)
    dao.update_cluster(
        all_scope(), server_conn, server_project.slug, cluster.id,
        name="rocketmq-helm", ks_api_url="http://ks2.example:30880",
        dashboard_url="", nodeport_endpoints="", namespace="rocketmq",
        pv_paths=json.dumps([{"host": "dfr-08", "path": "/pv/1", "fs": "dir"}]),
        broker_groups="{}", pv_hosts="[]", core_topics="[]",
        core_consumer_groups="[]", expected_broker_groups=3,
        r20_business_impact=True, enabled=False,
    )
    updated = dao.get_cluster(all_scope(), server_conn, server_project.slug, cluster.id)
    assert updated.ks_api_url == "http://ks2.example:30880"
    assert updated.r20_business_impact is True
    assert updated.enabled is False
    assert updated.pv_host_list() == ["dfr-08"]

    assert dao.set_enabled(
        all_scope(), server_conn, server_project.slug, cluster.id, enabled=True
    )
    assert dao.get_cluster(
        all_scope(), server_conn, server_project.slug, cluster.id
    ).enabled is True


def test_delete_keeps_history(server_conn, server_project):
    """删除集群不删历史结论/裸指标（与 flink 同口径：配置删除不毁巡检历史）。"""
    cluster = _make_cluster(server_conn, server_project.slug)
    dao.insert_check(
        all_scope(), server_conn, server_project.slug, cluster.id,
        run_id=1, check=MqCheck(verdict="ok"), now=None,
    )
    assert dao.delete_cluster(all_scope(), server_conn, server_project.slug, cluster.id)
    rows = server_conn.execute(
        "SELECT * FROM rocketmq_check WHERE cluster_id = ?", (cluster.id,)
    ).fetchall()
    assert rows


# ---- scope 守卫与隔离 ----------------------------------------------------------


def test_scope_first_without_default(server_conn, server_project):
    """漏传 scope 即 TypeError（防线 1 抽查，守卫 tests/test_server_memberships.py 全量扫）。"""
    with pytest.raises(TypeError):
        dao.list_clusters(server_conn, server_project.slug)


def test_project_isolation(server_conn, server_project):
    """受限 scope 跨项目取数：require 失败即 PermissionError（不泄露存在性）。"""
    cluster = _make_cluster(server_conn, server_project.slug, name="本项目集群")
    other_project = projects_dao.create(all_scope(), server_conn, name="隔离项目")
    restricted = for_projects([other_project.slug])
    with pytest.raises(PermissionError):
        dao.get_cluster(restricted, server_conn, server_project.slug, cluster.id)
    # 受限 scope 内看自己项目里不存在的 id：返回 None（不抛）
    assert dao.get_cluster(restricted, server_conn, other_project.slug, cluster.id) is None


# ---- 凭据三态 ------------------------------------------------------------------


def test_credential_three_states(server_conn, server_project):
    cluster = _make_cluster(server_conn, server_project.slug)
    assert dao.get_credential(all_scope(), server_conn, server_project.slug, cluster.id) is None

    saved = dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, cluster.id,
        dashboard_user="ops", ks_token="token-abc", dashboard_password=None,
        master_key=MASTER_KEY,
    )
    assert saved.ks_token_enc and saved.ks_token_enc != "token-abc"  # 只存密文

    fetched = dao.get_credential(all_scope(), server_conn, server_project.slug, cluster.id)
    plain = secretstore.decrypt_secret(
        fetched.ks_token_enc, MASTER_KEY,
        record_id=cluster.id, project_id=server_project.slug,
    )
    assert plain == "token-abc"

    # None = 不修改；"" = 显式清空
    dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, cluster.id,
        dashboard_user="ops2", ks_token=None, dashboard_password=None,
        master_key=MASTER_KEY,
    )
    kept = dao.get_credential(all_scope(), server_conn, server_project.slug, cluster.id)
    assert kept.ks_token_enc == fetched.ks_token_enc
    assert kept.dashboard_user == "ops2"

    dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, cluster.id,
        dashboard_user="ops2", ks_token="", dashboard_password=None,
        master_key=MASTER_KEY,
    )
    cleared = dao.get_credential(all_scope(), server_conn, server_project.slug, cluster.id)
    assert cleared.ks_token_enc == ""


def test_credential_aad_bound_to_cluster(server_conn, server_project):
    """AAD 绑 cluster_id：把 A 集群的密文搬给 B 集群会响亮解密失败。"""
    a = _make_cluster(server_conn, server_project.slug, name="集群A")
    b = _make_cluster(server_conn, server_project.slug, name="集群B")
    dao.upsert_credential(
        all_scope(), server_conn, server_project.slug, a.id,
        dashboard_user="", ks_token="secret-token", dashboard_password=None,
        master_key=MASTER_KEY,
    )
    stolen = dao.get_credential(all_scope(), server_conn, server_project.slug, a.id)
    ok, reason = secretstore.decrypt_or_reason(
        stolen.ks_token_enc, MASTER_KEY, record_id=b.id, project_id=server_project.slug,
    )
    assert not ok


# ---- 裸指标表边界 ----------------------------------------------------------------


def test_metrics_table_has_no_verdict_column(server_conn, server_project):
    cluster = _make_cluster(server_conn, server_project.slug)
    dao.insert_metrics(
        all_scope(), server_conn, server_project.slug, cluster.id,
        {"lane_a_ok": 1.0, "pv_partition_used_pct": 42.0},
    )
    columns = {
        row["name"]
        for row in server_conn.execute("PRAGMA table_info(rocketmq_metrics)")
    }
    assert "verdict" not in columns and "severity" not in columns
    row = server_conn.execute(
        "SELECT metrics_json FROM rocketmq_metrics WHERE cluster_id = ?", (cluster.id,)
    ).fetchone()
    assert json.loads(row["metrics_json"])["pv_partition_used_pct"] == 42.0


# ---- 工具函数 --------------------------------------------------------------------


def test_parse_pv_paths_and_endpoint_list():
    rows = dao.parse_pv_paths("dfr-08|/pv/1|dir\n\n# 注释\ndfr-09|/pv/2|fs\nbad-line-without-host")
    assert rows == [
        {"host": "dfr-08", "path": "/pv/1", "fs": "dir"},
        {"host": "dfr-09", "path": "/pv/2", "fs": "fs"},
    ]
    assert dao.parse_endpoint_list("a:1, b:2;;a:1") == ["a:1", "b:2"]
