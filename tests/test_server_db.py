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


_STAMP = "2026-09-16T00:00:00"


def _insert_project(conn, slug: str, project_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO project(slug, project_id, name, created_at, updated_at) VALUES (?,?,?,?,?)",
        (slug, project_id if project_id is not None else f"pid-{slug}", slug, _STAMP, _STAMP),
    )


def _insert_target(conn, item_id: str, project_id: str, name: str) -> None:
    conn.execute(
        "INSERT INTO http_target(id, project_id, name, url, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (item_id, project_id, name, "https://example.test/", _STAMP, _STAMP),
    )


def _insert_instance(
    conn, item_id: str, project_id: str, name: str, *, database: str = ""
) -> None:
    conn.execute(
        "INSERT INTO db_instance"
        "(id, project_id, name, kind, host, port, database, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (item_id, project_id, name, "redis", "127.0.0.1", 6379, database, _STAMP, _STAMP),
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


def test_migrate_v1_to_v2_adds_projects_and_items(tmp_path):
    """v1 库升到 v2：三张新表 + S1 遗留的两条索引都在，0001 的数据原样保留，重复迁移幂等。

    用 ``migrate(conn, target=1)`` 造"线上已跑过 0001 的旧库"——走的是真实的已发布脚本，
    而不是把 0001 另抄一遍（抄的那份迟早与 ``_M0001_IDENTITY`` 漂移）。
    """
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=1) == 1
    _insert_user(conn)
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-14T00:00:00')"
    )
    conn.execute("INSERT INTO audit_log(at, action) VALUES ('2026-09-14T00:00:00','login')")

    assert db.migrate(conn) == 2
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert {"project", "http_target", "db_instance"} <= tables
    # 1 与 2 两行都在：升级不是"跳到最新"，历史版本记录保留
    versions = [row["version"] for row in conn.execute("SELECT version FROM schema_version")]
    assert sorted(versions) == [1, 2]
    # S1 遗留的两条索引只能靠新迁移补（0001 已发布，绝不回改）
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert {"idx_session_expires", "idx_membership_project"} <= indexes
    # 0001 的数据原样还在
    assert conn.execute("SELECT COUNT(*) AS c FROM user").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"] == 1
    # 幂等：再跑一次不新增 schema_version 行、也不报错
    assert db.migrate(conn) == 2
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == 2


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


def test_schema_shape_is_exactly_expected_at_v2(tmp_path):
    """把 schema 形状钉死（精确集合，不是子集）：**加表/加索引必须显式更新本条**。

    S1 特意把它从"子集"收紧成"相等"，就是为了让 S2+ 加表时绕不过这一步；
    ``audit_log`` 的 AUTOINCREMENT 会建内部表 ``sqlite_sequence``，所以必须过滤
    ``sqlite_%``（UNIQUE 约束生成的 ``sqlite_autoindex_*`` 也一并被筛掉）。
    """
    conn = _migrated(tmp_path)
    tables = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert tables == {
        "user", "role", "membership", "session", "audit_log", "app_setting", "schema_version",
        "project", "http_target", "db_instance",
    }
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    assert indexes == {
        "idx_session_user", "idx_audit_at",
        "idx_http_target_project", "idx_db_instance_project",
        "idx_session_expires", "idx_membership_project",
    }


def test_duplicate_item_name_in_same_project_is_rejected(tmp_path):
    """UNIQUE (project_id, name) 真的生效：同项目同名 → IntegrityError，跨项目同名 → 可以。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    _insert_project(conn, "p-0002")
    _insert_target(conn, "t1", "p-0001", "订单系统-门户")
    _insert_instance(conn, "d1", "p-0001", "订单系统-门户")
    # 跨项目同名允许：两张表各自独立
    _insert_target(conn, "t2", "p-0002", "订单系统-门户")
    _insert_instance(conn, "d2", "p-0002", "订单系统-门户")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_target(conn, "t3", "p-0001", "订单系统-门户")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_instance(conn, "d3", "p-0001", "订单系统-门户")


def test_deleting_project_cascades_items(tmp_path):
    """删 project 行会级联清掉它的 http_target / db_instance（PRAGMA foreign_keys=ON 生效），
    且不碰别的项目的检查项。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    _insert_project(conn, "p-0002")
    _insert_target(conn, "t1", "p-0001", "订单系统-门户")
    _insert_instance(conn, "d1", "p-0001", "订单系统-缓存")
    _insert_target(conn, "t2", "p-0002", "库存系统-门户")

    conn.execute("DELETE FROM project WHERE slug = 'p-0001'")
    remaining = [row["id"] for row in conn.execute("SELECT id FROM http_target")]
    assert remaining == ["t2"]
    assert conn.execute("SELECT COUNT(*) AS c FROM db_instance").fetchone()["c"] == 0


def test_item_defaults_match_the_core_disk_models(tmp_path):
    """库层默认值必须与 ``core`` 的磁盘模型一致，否则同一目标在桌面端与服务端行为不同：

    - ``Target.skip_verify`` 默认 **True**（内网/自签名场景本就跳过证书链校验）；
    - ``Target.expected_status`` 默认 **None** = 期望任意 2xx（``checkers.py:288-290``），
      写成 DEFAULT 200 会把"2xx 即正常"的目标判成 fail；
    - 两边 ``timeout_seconds`` 都是 **5.0**；
    - ``DbInstance.port`` 构造期必填 → 库层 NOT NULL；
    - ``database`` 是 **TEXT**：Redis 把它当 db index 字符串解析（``db_checkers.py:120-121``），
      存成 INTEGER 会改变 ``str(...).isdigit()`` 的判定文本。
    """
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    conn.execute(
        "INSERT INTO http_target(id, project_id, name, url, created_at, updated_at) "
        "VALUES ('t1','p-0001','门户-首页','https://example.test/',?,?)",
        (_STAMP, _STAMP),
    )
    row = conn.execute("SELECT * FROM http_target WHERE id='t1'").fetchone()
    assert row["skip_verify"] == 1
    assert row["expected_status"] is None
    assert row["timeout_seconds"] == 5.0

    with pytest.raises(sqlite3.IntegrityError):  # port NOT NULL：不给端口插不进去
        conn.execute(
            "INSERT INTO db_instance(id, project_id, name, kind, host, created_at, updated_at) "
            "VALUES ('d1','p-0001','缓存-主','redis','127.0.0.1',?,?)",
            (_STAMP, _STAMP),
        )
    _insert_instance(conn, "d2", "p-0001", "缓存-主", database="3")
    stored = conn.execute(
        "SELECT database, typeof(database) AS t FROM db_instance WHERE id='d2'"
    ).fetchone()
    assert stored["database"] == "3"
    assert stored["t"] == "text"


def test_project_id_is_not_null_and_unique(tmp_path):
    """``project_id`` 是 ``core.Project`` 的项目身份（配置包导入靠它识别"同一个项目"）——
    设计文档 §4.1 漏了这一列，但 ``bundle_key = project_id or name``，
    不存它会让同一个包导两次变成两个项目。库层必须 NOT NULL + UNIQUE。"""
    conn = _migrated(tmp_path)
    _insert_project(conn, "p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_project(conn, "p-0002", project_id="pid-p-0001")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO project(slug, name, created_at, updated_at) VALUES ('p-0003','n',?,?)",
            (_STAMP, _STAMP),
        )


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
