# tests/test_flink_dao.py
"""T1 DAO 用例：CRUD 往返、项目隔离、凭据三态与搬运响亮失败、车道 a 落库边界。

全部离线（AGENTS.md §2 第 2 条）：只碰 `server_conn` 夹具里的临时 SQLite，
不发任何网络请求。
"""

from __future__ import annotations

import sqlite3

import pytest

from iims_server.dao import flink_links as dao
from iims_server.dao.scope import all_scope, for_projects
from iims_server.flink_verdict import FlinkCheck


def _make_link(conn, slug, name="订单库→Doris", **kwargs):
    return dao.create_link(
        all_scope(), conn, slug, name=name,
        rest_urls=kwargs.pop("rest_urls", "http://10.178.8.132:8081,http://10.178.8.133:8081"),
        **kwargs,
    )


# ---- 迁移 --------------------------------------------------------------------


def test_migration_22_creates_flink_tables(server_conn):
    names = {
        row["name"]
        for row in server_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    for table in ("flink_link", "flink_link_credential", "flink_check",
                  "flink_metrics", "zk_metrics"):
        assert table in names, f"迁移 22 少建了 {table}"


def test_flink_check_run_id_not_null(server_conn):
    """车道 a：`flink_check.run_id` 不设可空（无轮次不落库）。"""
    columns = {
        row["name"]: row
        for row in server_conn.execute("PRAGMA table_info(flink_check)").fetchall()
    }
    assert columns["run_id"]["notnull"] == 1
    assert columns["run_id"]["dflt_value"] is None


# ---- CRUD 与项目隔离 ----------------------------------------------------------


def test_link_crud_roundtrip(server_project, server_conn):
    slug = server_project.slug
    link = _make_link(
        server_conn, slug, job_name="mysql-orders-to-doris",
        zk_endpoints="10.178.8.125:2181,10.178.8.126:2181,10.178.8.127:2181",
        schema_change_behavior="lenient",
    )
    assert link.name == "订单库→Doris"
    assert link.enabled is True
    # 多地址解析：去重保序
    assert link.rest_url_list() == [
        "http://10.178.8.132:8081", "http://10.178.8.133:8081",
    ]
    assert link.zk_endpoint_list() == [
        "10.178.8.125:2181", "10.178.8.126:2181", "10.178.8.127:2181",
    ]

    updated = dao.update_link(
        all_scope(), server_conn, slug, link.id, name="订单库→Doris",
        rest_urls="http://10.178.8.132:8081", cluster="生产集群",
        job_name="mysql-orders-to-doris", zk_endpoints="", source_kind="mysql",
        target_kind="doris", db_instance_id="", schema_change_behavior="ignore",
        consistency_tables='["orders.summary"]', shared_storage="/mnt/pos-update/flink-shared",
        enabled=False,
    )
    assert updated.rest_urls == "http://10.178.8.132:8081"
    assert updated.cluster == "生产集群"
    assert updated.schema_change_behavior == "ignore"
    assert updated.shared_storage == "/mnt/pos-update/flink-shared"
    assert updated.enabled is False
    assert updated.consistency_table_list() == ["orders.summary"]

    assert dao.set_enabled(all_scope(), server_conn, slug, link.id, enabled=True)
    assert dao.get_link(all_scope(), server_conn, slug, link.id).enabled is True
    assert dao.delete_link(all_scope(), server_conn, slug, link.id)
    assert dao.get_link(all_scope(), server_conn, slug, link.id) is None


def test_duplicate_link_name_rejected(server_project, server_conn):
    slug = server_project.slug
    _make_link(server_conn, slug)
    with pytest.raises(ValueError, match="同名链路已存在"):
        _make_link(server_conn, slug)


def test_invalid_schema_change_behavior_rejected(server_project, server_conn):
    with pytest.raises(ValueError, match="schema_change_behavior"):
        _make_link(server_conn, server_project.slug, schema_change_behavior="drop")


def test_project_isolation(server_project, server_conn, server_project_factory=None):
    """A 项目看不到 B 项目的链路（行级过滤在 DAO）。"""
    from iims_server.dao import projects as projects_dao

    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    slug_a = server_project.slug
    slug_b = other.slug
    link = _make_link(server_conn, slug_a)
    scope_b = for_projects([slug_b])  # 只授权 B 项目的作用域

    # B 的作用域看 B 自己是空的；拿 B 的作用域摸 A 的链路 = 越权，响亮失败
    assert dao.get_link(scope_b, server_conn, slug_b, link.id) is None
    assert dao.list_links(scope_b, server_conn, slug_b) == []
    with pytest.raises(PermissionError):
        dao.get_link(scope_b, server_conn, slug_a, link.id)
    # all_scope 反而看得见（超管/内部口径），list 是按 slug 过滤的
    assert dao.get_link(all_scope(), server_conn, slug_a, link.id) is not None


def test_scope_first_without_default(server_project, server_conn):
    """守卫同款语义抽查：漏传 scope 即 TypeError（防线 1）。"""
    with pytest.raises(TypeError):
        dao.list_links(server_conn, server_project.slug)  # type: ignore[call-arg]


# ---- 代理凭据（三态 + 搬运响亮失败） -------------------------------------------


@pytest.fixture
def master_key(tmp_path):
    """server_conn 夹具不建密钥文件；凭据用例自建一份（与 server_app 同款生成方式）。"""
    from iims.core import secrets as core_secrets
    from iims_server import paths

    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    return key


def test_credential_three_states(server_project, server_conn, master_key):
    from iims_server import secretstore

    slug = server_project.slug
    link = _make_link(server_conn, slug)

    key = master_key
    cred = dao.upsert_credential(
        all_scope(), server_conn, slug, link.id, auth_user="iims",
        password="ProxyPass1", master_key=key,
    )
    assert cred.auth_password_enc != "ProxyPass1"  # 只存密文

    # None = 保留现值；"" = 显式清空
    kept = dao.upsert_credential(
        all_scope(), server_conn, slug, link.id, auth_user="iims2",
        password=None, master_key=key,
    )
    assert kept.auth_password_enc == cred.auth_password_enc
    cleared = dao.upsert_credential(
        all_scope(), server_conn, slug, link.id, auth_user="iims2",
        password="", master_key=key,
    )
    assert cleared.auth_password_enc == ""

    # 解密：AAD record_id = link_id
    dao.upsert_credential(
        all_scope(), server_conn, slug, link.id, auth_user="iims",
        password="ProxyPass2", master_key=key,
    )
    plain = secretstore.decrypt_secret(
        dao.get_credential(all_scope(), server_conn, slug, link.id).auth_password_enc,
        key, record_id=link.id, project_id=slug,
    )
    assert plain == "ProxyPass2"


def test_credential_cipher_move_fails_loudly(server_project, server_conn, master_key):
    """把 A 链路的密文搬给 B 链路 → 解密响亮失败，而不是静默用别人的口令。"""
    from iims_server import secretstore

    slug = server_project.slug
    link_a = _make_link(server_conn, slug, name="A")
    link_b = _make_link(server_conn, slug, name="B")
    key = master_key
    dao.upsert_credential(
        all_scope(), server_conn, slug, link_a.id, auth_user="u",
        password="SecretX", master_key=key,
    )
    cipher = dao.get_credential(all_scope(), server_conn, slug, link_a.id).auth_password_enc
    with pytest.raises(Exception):
        secretstore.decrypt_secret(cipher, key, record_id=link_b.id, project_id=slug)


# ---- 车道 a 落库边界 -----------------------------------------------------------


def _sample_check(**overrides) -> FlinkCheck:
    defaults = dict(
        verdict="ok", severity="critical",
        metrics={"消费延迟": "5s"},
        warnings=["黄标一条"],
        alerts=["红色预警一条"],
        messages=["说明一条"],
        actions=["处置一条"],
        fail_reasons=[],
        state={"lag_seconds": 5.0, "ts": 1.0},
    )
    defaults.update(overrides)
    return FlinkCheck(**defaults)


def test_insert_and_latest_check_roundtrip(server_project, server_conn):
    slug = server_project.slug
    link = _make_link(server_conn, slug)
    dao.insert_check(
        all_scope(), server_conn, slug, link.id, run_id=1, check=_sample_check(),
    )
    dao.insert_check(
        all_scope(), server_conn, slug, link.id, run_id=2,
        check=_sample_check(verdict="fail", severity="critical",
                            fail_reasons=["作业非 RUNNING"], state={"lag_seconds": 600.0}),
    )
    latest = dao.latest_check(all_scope(), server_conn, slug, link.id)
    assert latest.verdict == "fail"
    assert latest.fail_reasons == ["作业非 RUNNING"]
    assert latest.state["lag_seconds"] == 600.0
    checks = dao.list_checks(all_scope(), server_conn, slug, link.id)
    assert [c.verdict for c in checks] == ["fail", "ok"]  # 最新在前


def test_flink_metrics_stores_bare_values_only(server_project, server_conn):
    """定时车道落库：只写裸值，无任何结论字段（车道 a 硬边界，T9 的 lane_split 钉全量）。"""
    slug = server_project.slug
    link = _make_link(server_conn, slug)
    dao.insert_flink_metrics(
        all_scope(), server_conn, slug, link.id,
        {"lag_seconds": 5.0, "job_running": 1.0},
    )
    row = server_conn.execute(
        "SELECT * FROM flink_metrics WHERE scope = ?", (slug,)
    ).fetchone()
    stored = sqlite3.Row(row) if not isinstance(row, sqlite3.Row) else row
    assert stored["metrics_json"] == '{"lag_seconds": 5.0, "job_running": 1.0}'
    columns = {r["name"] for r in server_conn.execute("PRAGMA table_info(flink_metrics)")}
    for banned in ("verdict", "severity", "warnings", "alerts"):
        assert banned not in columns, f"flink_metrics 不许有结论列：{banned}"


def test_distinct_zk_endpoint_sets_groups_and_skips_disabled(server_project, server_conn):
    from iims_server.dao import projects as projects_dao

    slug = server_project.slug
    zk = "10.178.8.125:2181,10.178.8.126:2181,10.178.8.127:2181"
    _make_link(server_conn, slug, name="链路1", zk_endpoints=zk)
    # 同一组端点换顺序 = 同一集群，不重复采
    _make_link(server_conn, slug, name="链路2",
               zk_endpoints="10.178.8.127:2181,10.178.8.126:2181,10.178.8.125:2181")
    _make_link(server_conn, slug, name="链路3", zk_endpoints="")  # 不巡 ZK
    _make_link(server_conn, slug, name="链路4停用", zk_endpoints="10.0.0.9:2181", enabled=False)

    groups = dao.distinct_zk_endpoint_sets(all_scope(), server_conn, slug)
    assert groups == [[
        "10.178.8.125:2181", "10.178.8.126:2181", "10.178.8.127:2181",
    ]]


def test_zk_metrics_insert(server_project, server_conn):
    slug = server_project.slug
    dao.insert_zk_metrics(
        all_scope(), server_conn, slug, "10.178.8.125:2181",
        {"leader": 1.0, "alive": 1.0},
    )
    row = server_conn.execute(
        "SELECT * FROM zk_metrics WHERE scope = ?", (slug,)
    ).fetchone()
    assert row["node_id"] == "10.178.8.125:2181"
