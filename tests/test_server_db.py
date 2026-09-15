"""服务端数据库：连接 pragma、迁移、幂等、降级保护、库层约束。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from iims_server import db, migrations, paths


def _migrated(tmp_path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "iims.db")
    db.migrate(conn)
    return conn


def _insert_user(conn, user_id: str = "u1") -> None:
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
        (user_id, f"user-{user_id}", "{}", "2026-09-14T00:00:00"),
    )


# ---------- paths：按调用时读环境变量 ----------

def test_paths_respect_env(monkeypatch, tmp_path):
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))
    assert paths.data_dir() == tmp_path / "data"
    assert paths.db_file() == tmp_path / "data" / "iims.db"
    assert paths.reports_dir() == tmp_path / "data" / "reports"
    assert paths.secret_key_file() == tmp_path / "etc" / "secret.key"


def test_secret_key_default_is_outside_data_dir(monkeypatch, tmp_path):
    """密钥默认在 /etc/iims（与数据分开放）——这是规格 §6.2 的硬要求。"""
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("IIMS_SECRET_KEY_PATH", raising=False)
    assert paths.secret_key_file() == Path("/etc/iims/secret.key")


# ---------- 连接 ----------

def test_connect_sets_pragmas(tmp_path):
    conn = db.connect(tmp_path / "iims.db")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_connect_creates_missing_parent_dir(tmp_path):
    conn = db.connect(tmp_path / "nested" / "iims.db")
    assert conn.execute("SELECT 1").fetchone()[0] == 1


# ---------- 迁移 ----------

def test_schema_version_is_zero_on_fresh_db(tmp_path):
    assert db.schema_version(db.connect(tmp_path / "iims.db")) == 0


def test_migrate_creates_identity_tables(tmp_path):
    conn = _migrated(tmp_path)
    names = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version"
    } <= names


def test_migrate_returns_latest_and_is_idempotent(tmp_path):
    conn = _migrated(tmp_path)
    assert db.schema_version(conn) == db.SCHEMA_VERSION
    assert db.migrate(conn) == db.SCHEMA_VERSION  # 再跑一次不报错
    assert conn.execute("SELECT COUNT(*) AS c FROM role").fetchone()["c"] == 4


def test_role_seeds_are_the_four_builtin_roles(tmp_path):
    conn = _migrated(tmp_path)
    codes = [
        row["code"]
        for row in conn.execute("SELECT code FROM role ORDER BY rank DESC")
    ]
    assert codes == ["superadmin", "project_admin", "operator", "viewer"]


def test_migrate_rejects_newer_schema(tmp_path):
    """降级保护：库比程序新 → 拒绝启动，而不是带着半懂的 schema 跑。"""
    conn = _migrated(tmp_path)
    conn.execute(
        "INSERT INTO schema_version(version, name, applied_at) VALUES (?,?,?)",
        (db.SCHEMA_VERSION + 1, "from-the-future", "2030-01-01T00:00:00"),
    )
    with pytest.raises(db.SchemaTooNewError):
        db.migrate(conn)


def test_transaction_commits_and_rolls_back(tmp_path):
    conn = _migrated(tmp_path)
    with db.transaction(conn):
        conn.execute("INSERT INTO app_setting(key, value) VALUES ('a','1')")
    with pytest.raises(RuntimeError):
        with db.transaction(conn):
            conn.execute("INSERT INTO app_setting(key, value) VALUES ('b','2')")
            raise RuntimeError("boom")
    keys = [row["key"] for row in conn.execute("SELECT key FROM app_setting")]
    assert keys == ["a"]


def test_migrate_failure_rolls_back_the_whole_script(tmp_path, monkeypatch):
    """脚本中途失败必须整段回滚，且不能把悬挂事务留在连接上。

    ``executescript`` 不会因为脚本出错就替你回滚：失败后事务仍开着、写锁不释放，
    下一次 ``executescript`` 还会先把这份半成品迁移**隐式提交**掉——对非幂等迁移
    （如 ``ALTER TABLE ADD COLUMN``）来说，重跑必挂。这里断言连接被清干净、
    写锁已释放（另一个连接能立刻拿到写锁）。
    """
    conn = db.connect(tmp_path / "iims.db")
    broken = migrations.Migration(
        1,
        "broken",
        "BEGIN;\n"
        "CREATE TABLE half(x INTEGER);\n"
        "THIS IS NOT SQL;\n"
        "COMMIT;\n",
    )
    monkeypatch.setattr(db, "MIGRATIONS", (broken,))
    with pytest.raises(sqlite3.OperationalError):
        db.migrate(conn)

    assert conn.in_transaction is False  # 没有悬挂事务
    assert db.schema_version(conn) == 0  # 半成品没有落盘
    assert conn.execute(
        "SELECT COUNT(*) AS c FROM sqlite_master WHERE name='half'"
    ).fetchone()["c"] == 0
    other = db.connect(tmp_path / "iims.db")  # 写锁已释放，否则这里会等满 busy_timeout
    with db.transaction(other):
        other.execute("CREATE TABLE probe(x INTEGER)")


# ---------- 库层约束（把"无意义的状态"挡在库外） ----------

def test_foreign_keys_are_enforced(tmp_path):
    conn = _migrated(tmp_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) "
            "VALUES ('s1','nobody','c','2030-01-01T00:00:00','2026-09-14T00:00:00')"
        )


def test_membership_rejects_superadmin_role(tmp_path):
    """超管是用户级标志，不是项目角色（见计划 §0.1）——库层直接挡住。"""
    conn = _migrated(tmp_path)
    _insert_user(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES ('u1','p-0001','superadmin','2026-09-14T00:00:00')"
        )


def test_membership_accepts_the_three_project_roles(tmp_path):
    conn = _migrated(tmp_path)
    _insert_user(conn)
    for index, role in enumerate(("project_admin", "operator", "viewer")):
        conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES ('u1', ?, ?, '2026-09-14T00:00:00')",
            (f"p-{index:04d}", role),
        )
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 3


def test_username_is_unique(tmp_path):
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
            ("u2", "user-u1", "{}", "2026-09-14T00:00:00"),
        )


def test_s1_creates_exactly_the_seven_tables_and_two_indexes(tmp_path):
    """S1 只建这七张表：多出一张就说明 S2+ 的 schema 提前漏进来了。

    必须过滤 ``sqlite_%``：``audit_log`` 的 AUTOINCREMENT 会建内部表 ``sqlite_sequence``，
    不筛掉的话"恰好七张"这条永远不成立。
    """
    conn = _migrated(tmp_path)
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert tables == {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version"
    }
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert indexes == {"idx_session_user", "idx_audit_at"}


def test_deleting_a_user_cascades_memberships_and_sessions(tmp_path):
    """Task 9 的 users.delete 声称"membership 与 session 由外键 CASCADE 一起清掉"——
    那条声明必须在这里就被证明，而不是等 Task 9 的用例去发现它不成立。"""
    conn = _migrated(tmp_path)
    _insert_user(conn)
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-14T00:00:00')"
    )
    conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) "
        "VALUES ('s1','u1','c','2030-01-01T00:00:00','2026-09-14T00:00:00')"
    )
    conn.execute("DELETE FROM user WHERE id = 'u1'")
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM session").fetchone()["c"] == 0


def test_membership_project_id_has_no_foreign_key(tmp_path):
    """故意不加外键：project 表 S2 才建，而 SQLite 事后无法给已有表补外键（要重建表）。

    这条断言把"故意"钉住——哪天有人顺手加上外键，这里会失败并提醒他去读迁移里的说明。
    """
    conn = _migrated(tmp_path)
    referenced = {
        row["table"] for row in conn.execute("PRAGMA foreign_key_list(membership)")
    }
    assert referenced == {"user", "role"}
    assert "project" not in referenced
