# tests/test_server_slow_sql_history.py
"""`slow_sql_history` DAO 层单元测试。

约束：不连真实数据库 — 使用内存 SQLite（`sqlite3.connect(":memory:")`）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")


def _create_test_db() -> sqlite3.Connection:
    """创建一个包含完整 schema 的测试数据库。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    # 创建必要的基础表
    conn.executescript("""
        CREATE TABLE project (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL
        );
        CREATE TABLE db_instance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            host TEXT NOT NULL DEFAULT '',
            port INTEGER NOT NULL DEFAULT 3306,
            database TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE inspection_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_slug TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT,
            finished_at TEXT,
            report_path TEXT
        );
        CREATE TABLE item_result (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            ordinal INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL DEFAULT '',
            system TEXT NOT NULL DEFAULT '',
            verdict TEXT NOT NULL DEFAULT '',
            elapsed_ms REAL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_item_result_run ON item_result(run_id, ordinal);
        CREATE TABLE slow_sql_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL REFERENCES inspection_run(id),
            project_id TEXT NOT NULL,
            instance_id INTEGER NOT NULL REFERENCES db_instance(id),
            sql_digest TEXT NOT NULL,
            sql_template TEXT,
            schema_name TEXT DEFAULT '',
            count INTEGER DEFAULT 0,
            avg_ms REAL DEFAULT 0,
            max_ms REAL DEFAULT 0,
            rows_examined INTEGER DEFAULT 0,
            rows_sent INTEGER DEFAULT 0,
            first_seen TEXT,
            last_seen TEXT,
            collected_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ssh_run ON slow_sql_history(run_id);
        CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
        CREATE INDEX IF NOT EXISTS idx_ssh_digest ON slow_sql_history(sql_digest);
    """)

    return conn


def _insert_test_data(conn: sqlite3.Connection) -> tuple[str, int, int]:
    """插入测试数据，返回 (project_slug, instance_id, run_id)。"""
    project_slug = "test-project"
    project_id = "proj-001"

    conn.execute(
        "INSERT INTO project(id, slug, name) VALUES (?, ?, ?)",
        (project_id, project_slug, "测试项目"),
    )

    conn.execute(
        "INSERT INTO db_instance(project_id, name, kind, host) VALUES (?, ?, ?, ?)",
        (project_id, "MySQL-订单库", "mysql", "10.0.0.1"),
    )
    instance_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    now = datetime.now().isoformat(timespec="seconds")
    recent = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")

    conn.execute(
        "INSERT INTO inspection_run(project_slug, status, started_at, finished_at) VALUES (?, ?, ?, ?)",
        (project_slug, "ok", recent, now),
    )
    run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # 插入一条包含慢 SQL 的 item_result
    slow_queries = [
        {
            "sql_template": "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'",
            "schema": "orders_db",
            "count": 567,
            "avg_ms": 8500.0,
            "max_ms": 12300.0,
            "rows_examined": 890000,
            "rows_sent": 100,
            "first_seen": recent,
            "last_seen": now,
        },
        {
            "sql_template": "SELECT id FROM users WHERE email = 'test@example.com'",
            "schema": "users_db",
            "count": 234,
            "avg_ms": 3200.0,
            "max_ms": 5600.0,
            "rows_examined": 345000,
            "rows_sent": 50,
            "first_seen": recent,
            "last_seen": now,
        },
    ]

    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            "db",
            0,
            "MySQL-订单库",
            "订单系统",
            "ok",
            json.dumps(
                {
                    "instance": {"id": instance_id, "name": "MySQL-订单库"},
                    "slow_queries": slow_queries,
                },
                ensure_ascii=False,
            ),
        ),
    )

    return project_slug, instance_id, run_id


class TestArchiveEntries:
    """测试 archive_entries 函数。"""

    def test_archives_slow_queries_from_item_result(self):
        """归档函数从 item_result.detail_json 提取慢 SQL 并写入 slow_sql_history。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()

        assert len(rows) == 2
        conn.close()

    def test_archived_row_has_correct_fields(self):
        """归档后的行包含所有必要字段。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        archive_entries(run_id, project_slug, conn=conn)

        row = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ? AND instance_id = ?",
            (run_id, instance_id),
        ).fetchone()

        assert row is not None
        assert row["project_id"] == project_slug
        assert row["instance_id"] == instance_id
        assert row["count"] == 567
        assert row["max_ms"] == 12300.0
        assert row["sql_digest"] is not None
        assert len(row["sql_template"]) <= 200
        conn.close()

    def test_skips_non_db_results(self):
        """kind != 'db' 的 item_result 行被跳过。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 额外插入一条 HTTP 检查结果
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                "http",
                0,
                "首页",
                "前端",
                "ok",
                json.dumps({"url": "https://example.com"}, ensure_ascii=False),
            ),
        )

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()

        # 只有 DB 类型的结果被归档
        assert len(rows) == 2
        conn.close()


class TestListByProjectAggregation:
    """守卫：项目级汇总必须按 sql_digest 聚合，并补齐模板要读的键。

    实现要点（见实施计划 Task 5）：
    - 同一 digest 跨轮次折叠成一行（``_aggregate_by_digest``）
    - 补 ``instance_name`` / ``total_count`` / ``total_rows_examined`` 三个键
    """

    def test_same_digest_across_runs_collapses_to_one_row(self):
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        # 第二轮：同一条 SQL 再出现一次（克隆上一条 item_result）
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "SELECT run_id, kind, ordinal, name, system, verdict, detail_json FROM item_result"
        )
        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, conn=conn)
        digests = [it["sql_digest"] for it in result["items"]]
        assert len(digests) == len(set(digests)), "同一 digest 不许出现多行"
        assert len(result["items"]) == 2, f"应剩 2 条不同 SQL，实际 {len(result['items'])}"
        conn.close()

    def test_rows_carry_keys_the_template_reads(self):
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        item = list_by_project(project_slug, conn=conn)["items"][0]
        for key in (
            "total_count",
            "total_rows_examined",
            "instance_name",
            "sql_digest",
            "max_ms",
        ):
            assert key in item, f"模板要读 {key}，DAO 必须产出（此前缺失 ⇒ 页面恒显示 '-'）"
        assert item["instance_name"] == "MySQL-\u8ba2\u5355\u5e93"
        assert item["total_count"] > 0
        conn.close()

    def test_aggregation_max_ms_takes_largest(self):
        """同一 digest 跨轮次时 max_ms 必须取 MAX（最慢一次）。"""
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        # 第二轮：第二条 SQL 的 max_ms 改为更高；第一条保留
        conn.execute(
            "UPDATE item_result SET detail_json = ?",
            (json.dumps(
                {
                    "instance": {"id": instance_id, "name": "MySQL-\u8ba2\u5355\u5e93"},
                    "slow_queries": [
                        {
                            "sql_template": "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'",
                            "schema": "orders_db",
                            "count": 100,
                            "avg_ms": 9999.0,
                            "max_ms": 99999.0,
                            "rows_examined": 1000,
                            "rows_sent": 1,
                        },
                        {
                            "sql_template": "SELECT id FROM users WHERE email = 'test@example.com'",
                            "schema": "users_db",
                            "count": 50,
                            "avg_ms": 100.0,
                            "max_ms": 200.0,
                            "rows_examined": 100,
                            "rows_sent": 1,
                        },
                    ],
                },
                ensure_ascii=False,
            ),),
        )
        archive_entries(run_id, project_slug, conn=conn)

        items = list_by_project(project_slug, conn=conn)["items"]
        orders = [it for it in items if "orders" in it["sql_digest"]]
        assert len(orders) == 1
        # 第一次归档 max_ms=12300.0，第二次 99999.0；聚合必须取 MAX
        assert orders[0]["max_ms"] == 99999.0
        conn.close()


class TestListByProject:
    """测试 list_by_project 函数。"""

    def test_returns_merged_data(self):
        """汇总函数合并近期（item_result）和远期（slow_sql_history）数据。"""
        from iims_server.dao.slow_sql_history import list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 先归档一条数据到历史表
        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, conn=conn)

        assert "total" in result
        assert "items" in result
        assert result["total"] >= 2
        conn.close()

    def test_respects_page_and_page_size(self):
        """分页参数生效。"""
        from iims_server.dao.slow_sql_history import list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, page=1, page_size=1, conn=conn)

        assert result["page_size"] == 1
        assert len(result["items"]) <= 1
        conn.close()


class TestListByInstance:
    """测试 list_by_instance 函数。"""

    def test_filters_by_instance_id(self):
        """单实例查询只返回指定实例的数据。"""
        from iims_server.dao.slow_sql_history import list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_instance(project_slug, instance_id, conn=conn)

        assert "items" in result
        for item in result["items"]:
            assert item["instance_id"] == instance_id
        conn.close()

    def test_fallback_to_item_result_when_history_empty(self):
        """历史表为空时回退到 item_result 提取。"""
        from iims_server.dao.slow_sql_history import list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 不调用 archive_entries，直接查询
        result = list_by_instance(project_slug, instance_id, conn=conn)

        # 应该从 item_result 提取到数据
        assert result["total"] >= 2
        conn.close()


class TestInstanceDetailShape:
    """守卫：``_db_instance_detail()`` 必须吐 ``id``。

    真实生产者不吐 ``id`` ⇒ ``archive_entries`` 永远 ``continue`` ⇒
    ``slow_sql_history`` 永久为空。这条用例是那个 bug 的回归守卫
    （fixture 曾用**手造**的 detail 掩盖了它）。
    """

    def test_db_instance_detail_includes_id(self):
        from iims_server.executor import _db_instance_detail

        class _Stub:
            id = "a" * 32
            name = "MySQL-\u8ba2\u5355\u5e93"
            kind = "mysql"
            host = "10.0.0.1"
            port = 3306
            username = "u"
            database = "orders_db"
            timeout_seconds = 5.0
            enabled = True
            note = ""

        detail = _db_instance_detail(_Stub())
        assert detail["id"] == "a" * 32

    def test_db_instance_detail_has_no_secret(self):
        """``id`` 加进去了，但口令相关字段一个都不许有（该函数是白名单）。"""
        from iims_server.executor import _db_instance_detail
        import json

        class _Stub:
            id = "b" * 32
            name = "n"
            kind = "mysql"
            host = "h"
            port = 3306
            username = "u"
            database = "d"
            timeout_seconds = 5.0
            enabled = True
            note = ""
            password = "SuperSecret"
            password_enc = "enc-blob"

        detail = _db_instance_detail(_Stub())
        assert "password" not in detail
        assert "password_enc" not in detail
        assert "SuperSecret" not in json.dumps(detail, ensure_ascii=False)


class TestMigrationV16:
    """守卫：``slow_sql_history.instance_id`` 必须是 TEXT（与 ``db_instance.id`` 的 uuid 同型）。

    走真实迁移链路：``db.connect`` + ``db.migrate`` —— 直接拿 PRAGMA 比对。
    """

    def test_instance_id_column_is_text_after_migrate(self, tmp_path):
        """运行全部迁移后，``slow_sql_history.instance_id`` 列类型必须是 TEXT。"""
        import os
        os.environ["IIMS_DATA_DIR"] = str(tmp_path)

        from iims_server import db, paths
        from iims_server.migrations import SCHEMA_VERSION

        conn = db.connect(paths.db_file())
        try:
            db.migrate(conn)
            assert SCHEMA_VERSION == 16, f"预期最高版本 16，实际 {SCHEMA_VERSION}"
            rows = conn.execute(
                "PRAGMA table_info(slow_sql_history)"
            ).fetchall()
            col_type = {r[1]: r[2] for r in rows}
            assert col_type["instance_id"] == "TEXT", (
                f"预期 TEXT，实际 {col_type['instance_id']}（M16 未生效）"
            )
        finally:
            conn.close()

    def test_uuid_instance_id_round_trips(self, tmp_path):
        """迁移后写入一个 32 位 uuid 实例 id，读回来必须**逐字相等**。"""
        import os
        os.environ["IIMS_DATA_DIR"] = str(tmp_path)

        from iims_server import db, paths

        conn = db.connect(paths.db_file())
        try:
            db.migrate(conn)
            # 创建 project（满足 db_instance.project_id 的外键约束）
            conn.execute(
                "INSERT INTO project(slug, project_id, name, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    "test-slug",
                    "test-slug-uuid",
                    "测试项目",
                    "2026-09-27T01:00:00",
                    "2026-09-27T01:00:00",
                ),
            )
            uuid_hex = "0123456789abcdef0123456789abcdef"
            conn.execute(
                "INSERT INTO db_instance(id, project_id, name, kind, host, port, "
                "database, username, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    uuid_hex,
                    "test-slug",
                    "MySQL-订单库",
                    "mysql",
                    "10.0.0.1",
                    3306,
                    "orders_db",
                    "u",
                    "2026-09-27T01:00:00",
                    "2026-09-27T01:00:00",
                ),
            )
            conn.execute(
                "INSERT INTO inspection_run(project_slug, status, started_at, kind) "
                "VALUES (?, ?, ?, ?)",
                ("test-slug", "ok", "2026-09-27T01:00:00", "http"),
            )
            run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute(
                "INSERT INTO slow_sql_history(run_id, project_id, instance_id, "
                "sql_digest, sql_template, collected_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    "test-slug",
                    uuid_hex,
                    "SELECT 1",
                    "SELECT 1",
                    "2026-09-27T01:00:00",
                ),
            )
            got = conn.execute(
                "SELECT instance_id FROM slow_sql_history WHERE sql_digest = 'SELECT 1'"
            ).fetchone()[0]
            assert got == uuid_hex, f"uuid 变味了：写入 {uuid_hex!r}，读回 {got!r}"
        finally:
            conn.close()

    def test_migrate_is_idempotent(self, tmp_path):
        """再跑一次迁移应该是 no-op（最高版本号已登记）。"""
        import os
        os.environ["IIMS_DATA_DIR"] = str(tmp_path)

        from iims_server import db, paths
        from iims_server.migrations import SCHEMA_VERSION

        conn = db.connect(paths.db_file())
        try:
            db.migrate(conn)
            version_after_first = (
                conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            )
            assert version_after_first == SCHEMA_VERSION
            # 再跑一次不应抛错
            db.migrate(conn)
            version_after_second = (
                conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            )
            assert version_after_second == SCHEMA_VERSION
        finally:
            conn.close()


class TestTrendForDigest:
    """趋势查询：取同 digest 的**上一轮** max_ms；查不到返回 None（单向降级）。"""

    def test_returns_previous_run_max_ms(self):
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        trend = trend_for_digest(digest, project_slug, instance_id, conn=conn)

        assert trend is not None
        assert trend["prev_max_ms"] == 12300.0
        conn.close()

    def test_unknown_digest_returns_none(self):
        from iims_server.dao.slow_sql_history import trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, _ = _insert_test_data(conn)

        assert (
            trend_for_digest(
                "SELECT 1", project_slug, instance_id, conn=conn
            )
            is None
        )
        conn.close()

    def test_excludes_the_current_run(self):
        """趋势必须是**别的轮次**：本轮自己不能当自己的"上轮"。"""
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        trend = trend_for_digest(
            digest, project_slug, instance_id, conn=conn, exclude_run_id=run_id
        )

        assert trend is None
        conn.close()
