"""M0051 存量数据、原子性与部署域外键。"""

import json
import sqlite3
from contextlib import closing

import pytest

from iims_server import db
from iims_server.models import DEFAULT_NAV_MODULES

_STAMP = "2026-12-23T00:00:00"


@pytest.fixture
def old_db():
    with closing(db.connect(":memory:")) as conn:
        assert db.migrate(conn, target=50) == 50
        yield conn


def _project(conn, slug, navigation):
    conn.execute(
        "INSERT INTO project(slug,project_id,name,created_at,updated_at,enabled_modules_json) "
        "VALUES(?,?,?,?,?,?)", (slug, slug, slug, _STAMP, _STAMP, navigation),
    )


def test_upgrade_preserves_custom_navigation(old_db):
    existing = {
        "custom": '["reports","targets"]',
        "empty": "[]",
        "present": '[ "deploy", "cmdb" ]',
        "broken": "[",
        "object": '{"deploy": true}',
        "null": "null",
    }
    for slug, nav in existing.items():
        _project(old_db, slug, nav)
    assert db.migrate(old_db) == db.SCHEMA_VERSION
    actual = dict(old_db.execute("SELECT slug,enabled_modules_json FROM project"))
    assert json.loads(actual["custom"]) == ["reports", "targets", "deploy"]
    assert json.loads(actual["empty"]) == ["deploy"]
    assert actual["present"] == existing["present"]
    for slug in ("broken", "object", "null"):
        assert json.loads(actual[slug]) == list(DEFAULT_NAV_MODULES)
    assert db.migrate(old_db) == db.SCHEMA_VERSION


def test_upgrade_rolls_back_ddl_and_backfill_on_failure(old_db):
    _project(old_db, "alpha", "[]")
    old_db.executescript("""
        CREATE TRIGGER stop_deploy_migration BEFORE INSERT ON schema_version
        WHEN new.version = 51 BEGIN SELECT RAISE(ABORT, 'migration test'); END;
    """)
    with pytest.raises(sqlite3.IntegrityError):
        db.migrate(old_db)
    assert db.schema_version(old_db) == 50
    assert old_db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'deploy_%'").fetchall() == []
    assert old_db.execute("SELECT enabled_modules_json FROM project").fetchone()[0] == "[]"
    assert not old_db.in_transaction
    old_db.execute("DROP TRIGGER stop_deploy_migration")
    assert db.migrate(old_db) == db.SCHEMA_VERSION


def test_deployment_foreign_keys_and_cascades(old_db):
    conn = old_db
    _project(conn, "alpha", "[]")
    _project(conn, "beta", "[]")
    db.migrate(conn)
    conn.execute(
        "INSERT INTO deploy_app(scope,id,name,created_at,updated_at) VALUES('alpha','a','应用',?,?)",
        (_STAMP, _STAMP),
    )
    conn.execute(
        "INSERT INTO deploy_app(scope,id,name,kind,parent_id,created_at,updated_at) "
        "VALUES('alpha','s','服务','service','a',?,?)", (_STAMP, _STAMP),
    )
    conn.execute(
        "INSERT INTO deploy_environment(scope,id,name,created_at,updated_at) VALUES('alpha','e','预发',?,?)",
        (_STAMP, _STAMP),
    )
    for scope in ("alpha", "beta"):
        conn.execute(
            "INSERT INTO cmdb_asset(scope,id,asset_type,asset_key,created_at,updated_at) "
            "VALUES(?,'asset','host','192.0.2.1',?,?)", (scope, _STAMP, _STAMP),
        )
    add_target = (
        "INSERT INTO deploy_target(scope,id,app_id,environment_id,asset_id,created_at,updated_at) "
        "VALUES(?,'target','s','e','asset',?,?)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add_target, ("beta", _STAMP, _STAMP))
    conn.execute(add_target, ("alpha", _STAMP, _STAMP))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM cmdb_asset WHERE scope='alpha' AND id='asset'")
    conn.execute(
        "INSERT INTO deploy_order(scope,id,title,reason,app_id,environment_id,template_id,artifact_id,"
        "spec_json,spec_hash,requested_by,requested_at,expires_at,created_at,updated_at) "
        "VALUES('alpha','ord','标题','原因','s','e','t','p','{}','hash','user',?,?,?,?)",
        (_STAMP, _STAMP, _STAMP, _STAMP),
    )
    add_snapshot = (
        "INSERT INTO deploy_order_target(scope,order_id,seq,asset_id,asset_type,asset_key,asset_name) "
        "VALUES(?,'ord',0,'asset','host','192.0.2.1','主机')"
    )
    add_run = (
        "INSERT INTO deploy_run(scope,order_id,app_id,environment_id,status,executor_kind,requested_by,queued_at) "
        "VALUES(?,'ord','s','e','queued','script','user',?)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add_snapshot, ("beta",))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(add_run, ("beta", _STAMP))
    conn.execute(add_snapshot, ("alpha",))
    run_id = conn.execute(add_run, ("alpha", _STAMP)).lastrowid
    conn.execute(
        "INSERT INTO deploy_run_log VALUES('alpha',?,0,'system','排队',?)", (run_id, _STAMP),
    )
    conn.execute(
        "INSERT INTO deploy_run_health(scope,run_id,asset_type,asset_key,inspection_run_id) "
        "VALUES('alpha',?,'host','192.0.2.1',999)", (run_id,),
    )
    conn.execute("DELETE FROM deploy_order WHERE scope='alpha' AND id='ord'")
    for table in ("deploy_order_target", "deploy_run", "deploy_run_log", "deploy_run_health"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    conn.execute("DELETE FROM project WHERE slug='alpha'")
    for table in ("deploy_app", "deploy_environment", "deploy_target", "cmdb_asset"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE scope='alpha'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM cmdb_asset WHERE scope='beta'").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
