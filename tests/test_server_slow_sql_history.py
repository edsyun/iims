# tests/test_server_slow_sql_history.py
"""`slow_sql_history` DAO 层单元测试。

约束：不连真实数据库 — 使用内存 SQLite（`sqlite3.connect(":memory:")`）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from iims_server.dao.scope import all_scope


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
            id TEXT PRIMARY KEY,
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
            instance_id TEXT NOT NULL REFERENCES db_instance(id),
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


def _insert_test_data(conn: sqlite3.Connection) -> tuple[str, str, int]:
    """插入测试数据，返回 (project_slug, instance_id, run_id)。

    ``instance_id`` 是 **uuid hex 字符串**，与生产 ``db_instance.id`` 同型
    （``dao/instances.py`` 用 ``uuid.uuid4().hex``）。设计文档 §3.3 批评过"测试断言了
    一个生产不存在的世界"——用自增整数当实例 id 就是那个世界，故这里显式写 uuid。
    """
    project_slug = "test-project"
    project_id = "proj-001"

    conn.execute(
        "INSERT INTO project(id, slug, name) VALUES (?, ?, ?)",
        (project_id, project_slug, "测试项目"),
    )

    instance_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO db_instance(id, project_id, name, kind, host) VALUES (?, ?, ?, ?, ?)",
        (instance_id, project_id, "MySQL-订单库", "mysql", "10.0.0.1"),
    )

    now = datetime.now().isoformat(timespec="seconds")
    recent = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    _old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")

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

    def test_collected_at_falls_back_when_finished_at_is_null(self):
        """守卫 C2：``finished_at`` 为 NULL 的轮次也必须能归档。

        ``collected_at`` 是 NOT NULL。若直接取 ``finished_at``（None），INSERT 会抛
        ``IntegrityError``，而归档线程 ``except Exception: pass`` 会**静默吞掉** ——
        症状是"``slow_sql_history`` 永远是空的"，极难排查。兜底链：
        ``finished_at → started_at → now``。
        """
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        # 抹掉结束时刻，模拟"跑完了但没记 finished_at"的轮次
        conn.execute(
            "UPDATE inspection_run SET finished_at = NULL WHERE id = ?", (run_id,)
        )

        archive_entries(run_id, project_slug, conn=conn)

        row = conn.execute(
            "SELECT collected_at FROM slow_sql_history WHERE run_id = ? LIMIT 1",
            (run_id,),
        ).fetchone()
        assert row is not None, "finished_at 为 NULL 时归档必须照样落库，不能静默丢"
        assert row["collected_at"], "collected_at 必须有真时刻（NOT NULL 约束）"
        conn.close()

    def test_archived_round_is_visible_when_finished_at_is_null(self):
        """守卫 C2 的另一半：``finished_at`` 为 NULL 的轮次在页面上**不能消失**。

        近期/远期分界用 ``COALESCE(finished_at, started_at)``；裸 ``finished_at``
        参与比较对 NULL 恒为假，会让整轮从 ``list_by_project`` / ``list_by_instance`` 里蒸发。
        """
        from iims_server.dao.slow_sql_history import list_by_instance, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        conn.execute(
            "UPDATE inspection_run SET finished_at = NULL WHERE id = ?", (run_id,)
        )

        assert list_by_project(all_scope(), project_slug, conn=conn)["total"] >= 1, (
            "finished_at 为 NULL 不该让整轮从汇总页消失"
        )
        assert list_by_instance(all_scope(), project_slug, instance_id, conn=conn)["total"] >= 1, (
            "finished_at 为 NULL 不该让整轮从详情页消失"
        )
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

        result = list_by_project(all_scope(), project_slug, conn=conn)
        digests = [it["sql_digest"] for it in result["items"]]
        assert len(digests) == len(set(digests)), "同一 digest 不许出现多行"
        assert len(result["items"]) == 2, f"应剩 2 条不同 SQL，实际 {len(result['items'])}"
        conn.close()

    def test_rows_carry_keys_the_template_reads(self):
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        item = list_by_project(all_scope(), project_slug, conn=conn)["items"][0]
        for key in (
            "window_count",
            "window_rows_examined",
            "instance_name",
            "sql_digest",
            "max_ms",
        ):
            assert key in item, f"模板要读 {key}，DAO 必须产出（此前缺失 ⇒ 页面恒显示 '-'）"
        assert item["instance_name"] == "MySQL-\u8ba2\u5355\u5e93"
        # 该实例只归档了 1 轮 ⇒ 累计型快照缺基线 ⇒ 窗口增量**不可得**（0 哨兵 → 页面「-」）
        assert item["window_count"] == 0, (
            "单次观测算不出增量，应该是 0（不可得），不能拿累计值冒充窗口值"
        )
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

        items = list_by_project(all_scope(), project_slug, conn=conn)["items"]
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

        result = list_by_project(all_scope(), project_slug, conn=conn)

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

        result = list_by_project(all_scope(), project_slug, page=1, page_size=1, conn=conn)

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

        result = list_by_instance(all_scope(), project_slug, instance_id, conn=conn)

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
        result = list_by_instance(all_scope(), project_slug, instance_id, conn=conn)

        # 应该从 item_result 提取到数据
        assert result["total"] >= 2
        conn.close()

    def test_rows_aggregate_by_digest_for_total_columns(self):
        """详情页 DAO 必须按 digest 聚合，让 ``total_count`` / ``total_rows_examined`` 真正反映窗口累计。

        否则 `_view_input()` 拿到的 ``total_*`` 全是单轮值，详情页的"累计执行"
        列与汇总页"窗口累计"语义不一致（修复 M1 回归守卫）。
        """
        from iims_server.dao.slow_sql_history import archive_entries, list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        # 真正的第二轮：**新的 run_id**，且累计计数**增长**（567 → 700）。
        # 不要用"给同一 run_id 再插一遍 item_result 再归档"来假装第二轮——那测的是
        # 重复归档，而不是跨轮次窗口，且生产路径每轮只归档一次。
        # 计数**必须变**：累计型快照两轮相同 ⇒ 窗口增量为 0（这本身就是正确行为，
        # 见 test_window_increment_* 那组用例）。
        finish2 = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO inspection_run(project_slug, status, started_at, finished_at) "
            "VALUES (?, 'ok', ?, ?)",
            (project_slug, finish2, finish2),
        )
        run2 = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        detail = json.loads(
            conn.execute(
                "SELECT detail_json FROM item_result WHERE run_id = ? AND kind = 'db'",
                (run_id,),
            ).fetchone()["detail_json"]
        )
        for entry in detail["slow_queries"]:
            entry["count"] = 700
            entry["rows_examined"] = 990000
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "VALUES (?, 'db', 0, 'MySQL-订单库', '订单', 'ok', ?)",
            (run2, json.dumps(detail, ensure_ascii=False)),
        )
        archive_entries(run2, project_slug, conn=conn)

        result = list_by_instance(all_scope(), project_slug, instance_id, conn=conn)
        digests = [it["sql_digest"] for it in result["items"]]
        # 关键：同一 digest 不应出现多行（聚合必须生效）
        assert len(digests) == len(set(digests)), (
            f"详情页 DAO 应按 digest 聚合，出现 {len(digests) - len(set(digests))} 条重复"
        )

        orders = next(
            it for it in result["items"]
            if it["sql_digest"] == "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        )
        # 窗口增量 = 末次累计 − 首次累计 = 700 − 567（**不是** 567+700=1267）
        assert orders["window_count"] == 700 - 567, (
            f"窗口增量应为 133（末次−首次），实际 {orders['window_count']}；"
            "若等于 1267 说明又退回跨轮相加了"
        )
        assert orders["window_rows_examined"] == 990000 - 890000, (
            f"扫描行数同样走窗口增量（100000），实际 {orders['window_rows_examined']}"
        )
        # ``max_ms`` 取 MAX：两轮相同 → 仍是单轮值，不该被相加成 24600
        assert orders["max_ms"] == 12300.0, (
            f"最慢应取 MAX（12300），实际 {orders['max_ms']}——取 SUM 就是口径错误"
        )
        conn.close()


def _kinds_conn(kinds: dict[str, str]) -> sqlite3.Connection:
    """最小连接：只放 ``db_instance(id, kind)``，供 ``_aggregate_by_digest`` 查数据库类型。

    增量规则**按实例的 kind 分**（MySQL 是累计快照、Doris 是近 N 天窗口），
    所以聚合函数必须有连接；单测用这个最小表即可，不需要整套 schema。
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE db_instance (id TEXT PRIMARY KEY, kind TEXT NOT NULL)")
    conn.executemany(
        "INSERT INTO db_instance(id, kind) VALUES (?, ?)", list(kinds.items())
    )
    return conn


class TestAggregateByDigest:
    """守卫：``_aggregate_by_digest`` 的窗口口径（MAX / 窗口增量 / 增量加权 / 身份整组）。"""

    @staticmethod
    def _entry(**kw):
        base = {
            "run_id": 1,
            "instance_id": "a" * 32,
            "instance_name": "A库",
            "sql_digest": "SELECT 1",
            "sql_template": "SELECT 1",
            "schema_name": "s",
            "count": 0,
            "avg_ms": 0.0,
            "max_ms": 0.0,
            "rows_examined": 0,
            "rows_sent": 0,
            "first_seen": "2026-01-01T00:00:00",
            "last_seen": "2026-01-01T00:00:00",
            "collected_at": "2026-01-01T00:00:00",
        }
        base.update(kw)
        return base

    def test_weighted_average_by_increment(self):
        """``avg_ms`` 按**各次观测的增量**加权，而不是按累计次数。

        用累计次数加权会让越靠后的观测权重越大（累计值天然更大），等于把早期观测挤没。
        这里三段增量是 0 / 50 / 30 → (500×50 + 300×30) / 80 = 425。
        """
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql"})
        merged = _aggregate_by_digest(
            [
                self._entry(run_id=1, count=50, avg_ms=1000.0, max_ms=1000.0),
                self._entry(run_id=2, count=100, avg_ms=500.0, max_ms=500.0),
                self._entry(run_id=3, count=130, avg_ms=300.0, max_ms=300.0),
            ],
            conn,
        )
        assert len(merged) == 1
        row = merged[0]
        assert row["window_count"] == 130 - 50, "窗口增量 = 末次累计 − 首次累计"
        assert row["max_ms"] == 1000.0, "最慢取 MAX"
        expected = (500.0 * 50 + 300.0 * 30) / 80
        assert row["avg_ms"] == pytest.approx(expected), (
            f"avg_ms 应按增量加权得 {expected}，实际 {row['avg_ms']}"
        )
        conn.close()

    def test_identity_fields_follow_the_slowest_entry_as_a_group(self):
        """``instance_id/name`` 与 ``first_seen/last_seen/schema_name`` 必须**同源**。

        回归背景：早先"后来者更慢"时只替换 ``max_ms/instance_id/instance_name``，
        ``first_seen/last_seen`` 留在另一条上 → 页面显示"B 库的这条 SQL，首次出现时间来自 A 库"。
        """
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql", "b" * 32: "mysql"})
        # 第 1 条最慢（9000ms，A 库）→ 身份应取自它
        merged = _aggregate_by_digest(
            [
                self._entry(
                    run_id=1, count=1, avg_ms=9000.0, max_ms=9000.0,
                    instance_id="a" * 32, instance_name="A库",
                    schema_name="schema_a",
                    first_seen="2026-01-01T00:00:00", last_seen="2026-01-01T00:00:00",
                ),
                self._entry(
                    run_id=2, count=5, avg_ms=100.0, max_ms=100.0,
                    instance_id="b" * 32, instance_name="B库",
                    schema_name="schema_b",
                    first_seen="2026-02-02T00:00:00", last_seen="2026-02-02T00:00:00",
                ),
            ],
            conn,
        )[0]
        assert merged["instance_name"] == "A库"
        assert merged["schema_name"] == "schema_a", "schema 必须与最慢那条同源"
        assert merged["first_seen"] == "2026-01-01T00:00:00", "first_seen 必须与最慢那条同源"
        assert merged["last_seen"] == "2026-01-01T00:00:00", "last_seen 必须与最慢那条同源"
        assert merged["collected_at"] == "2026-01-01T00:00:00"
        conn.close()

    def test_later_slower_entry_takes_identity(self):
        """反向：**后来那条更慢**时，身份字段要整组切到它（不许留前一条的 seen/schema）。"""
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql", "b" * 32: "mysql"})
        merged = _aggregate_by_digest(
            [
                self._entry(
                    run_id=1, count=1, avg_ms=100.0, max_ms=100.0,
                    instance_id="a" * 32, instance_name="A库", schema_name="schema_a",
                    first_seen="2026-01-01T00:00:00", last_seen="2026-01-01T00:00:00",
                    collected_at="2026-01-01T10:00:00",
                ),
                self._entry(
                    run_id=2, count=5, avg_ms=8000.0, max_ms=8000.0,
                    instance_id="b" * 32, instance_name="B库", schema_name="schema_b",
                    first_seen="2026-02-02T00:00:00", last_seen="2026-03-03T00:00:00",
                    collected_at="2026-03-03T10:00:00",
                ),
            ],
            conn,
        )[0]
        assert merged["max_ms"] == 8000.0
        assert merged["instance_name"] == "B库"
        assert merged["schema_name"] == "schema_b"
        assert merged["first_seen"] == "2026-02-02T00:00:00"
        assert merged["last_seen"] == "2026-03-03T00:00:00"
        assert merged["collected_at"] == "2026-03-03T10:00:00", (
            "collected_at 也必须切到更慢那条（它属于身份组）"
        )
        assert merged["run_id"] == 2
        conn.close()

    def test_window_kind_takes_latest_not_delta(self):
        """窗口型（Doris ``audit_log`` 近 7 天）取**最近一次**，不能当累计值算差。

        每次采集给的都是"近 7 天窗口"的值，两轮之间**没有**可减的关系；
        算差会得到负数（被当成重启）或凭空缩小，取最近一次才是那个窗口的真实值。
        """
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"d" * 32: "doris"})
        merged = _aggregate_by_digest(
            [
                self._entry(instance_id="d" * 32, run_id=1, count=900,
                            rows_examined=5000, avg_ms=0.0, max_ms=9000.0),
                self._entry(instance_id="d" * 32, run_id=2, count=120,
                            rows_examined=800, avg_ms=0.0, max_ms=1200.0),
            ],
            conn,
        )[0]
        assert merged["window_count"] == 120, (
            "窗口型必须取最近一次（120）；算成 900−120 或 900 都是口径错误"
        )
        assert merged["window_rows_examined"] == 800
        conn.close()

    def test_cumulative_counter_reset_is_treated_as_restart(self):
        """累计型计数**回落** = 实例重启过：把回落后的值整体计入，不能算成负数。"""
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql"})
        merged = _aggregate_by_digest(
            [
                self._entry(instance_id="a" * 32, run_id=1, count=1000, max_ms=900.0),
                self._entry(instance_id="a" * 32, run_id=2, count=200, max_ms=800.0),
                self._entry(instance_id="a" * 32, run_id=3, count=250, max_ms=700.0),
            ],
            conn,
        )[0]
        # 1000 → 200（重启，200 全算）→ 250（+50）⇒ 250
        assert merged["window_count"] == 250, (
            f"重启后应把新计数整体计入（250），实际 {merged['window_count']}"
        )
        conn.close()

    def test_single_observation_yields_unavailable_not_cumulative(self):
        """累计型只有 1 次观测 ⇒ 算不出增量 ⇒ 0（不可得 → 页面「-」）。

        不能退回"把累计值当窗口值"：那会把"实例启动以来"的次数冒充成"窗口内"的次数。
        """
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql"})
        merged = _aggregate_by_digest(
            [self._entry(instance_id="a" * 32, count=99999, rows_examined=123456)],
            conn,
        )[0]
        assert merged["window_count"] == 0, "单次观测没有基线，窗口增量不可得"
        assert merged["window_rows_examined"] == 0
        conn.close()

    def test_missing_avg_ms_does_not_crash(self):
        """``avg_ms`` 为 None / 缺失时不许 TypeError（老行 / 驱动缺字段）。"""
        from iims_server.dao.slow_sql_history import _aggregate_by_digest

        conn = _kinds_conn({"a" * 32: "mysql"})
        merged = _aggregate_by_digest(
            [
                self._entry(run_id=1, count=2, avg_ms=None, max_ms=500.0),
                self._entry(run_id=2, count=4, avg_ms=100.0, max_ms=400.0),
            ],
            conn,
        )
        assert len(merged) == 1
        # 第 1 段权重 0（基线）、第 2 段权重 2 → 只由第 2 段决定
        assert merged[0]["avg_ms"] == pytest.approx(100.0)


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
            assert SCHEMA_VERSION >= 17, f"预期至少 17（v16 修复生效），实际 {SCHEMA_VERSION}"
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
        trend = trend_for_digest(all_scope(), digest, project_slug, instance_id, conn=conn)

        assert trend is not None
        assert trend["prev_max_ms"] == 12300.0
        # 跨轮突增判定的数据源：上一轮的 count 必须随趋势一并返回
        assert trend["prev_count"] == 567
        conn.close()

    def test_unknown_digest_returns_none(self):
        from iims_server.dao.slow_sql_history import trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, _ = _insert_test_data(conn)

        assert (
            trend_for_digest(all_scope(), "SELECT 1", project_slug, instance_id, conn=conn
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
        trend = trend_for_digest(all_scope(), digest, project_slug, instance_id, conn=conn, exclude_run_id=run_id
        )

        assert trend is None
        conn.close()

    def test_default_does_not_exclude_recent_history(self):
        """DAO 默认 ``min_age_seconds=0``：**不**按时间排除。

        这是**报告路径的回归守卫**。``executor.collect_trend_for_report()`` 手里有精确的
        本轮 ``run_id``（靠 ``exclude_run_id`` 排除），因此**不传** ``min_age_seconds``；
        若默认值被设成 1 小时经验值，1 小时内跑过的相邻两轮（手动补跑 / 手动+定时）会把
        上一轮误排除 → 报告趋势退化成「首次出现」，恰是趋势列本来要解决的问题。
        """
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_now = _insert_test_data(conn)

        # 上一轮：30 分钟前结束——完全合法的"相邻轮次"，但落在 1 小时启发式窗口**内**
        prev_finish = (datetime.now() - timedelta(minutes=30)).isoformat(
            timespec="seconds"
        )
        conn.execute(
            "INSERT INTO inspection_run(project_slug, status, started_at, finished_at) "
            "VALUES (?, 'ok', ?, ?)",
            (project_slug, prev_finish, prev_finish),
        )
        run_prev = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "SELECT ?, kind, ordinal, name, system, verdict, detail_json "
            "FROM item_result WHERE run_id = ?",
            (run_prev, run_now),
        )
        # 两轮都归档（真实路径：每轮跑完都归档一次）
        archive_entries(run_prev, project_slug, conn=conn)
        archive_entries(run_now, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        # 报告路径的调用形状：只传 exclude_run_id，min_age_seconds 走默认
        trend = trend_for_digest(all_scope(), digest, project_slug, instance_id, exclude_run_id=run_now, conn=conn
        )

        assert trend is not None, (
            "报告路径必须能找到 30 分钟前的上一轮；"
            "DAO 默认若按时间排除（如 3600）会把相邻两轮误判为「首次出现」"
        )
        assert trend["prev_max_ms"] == 12300.0
        conn.close()

    def test_min_age_seconds_opt_in_excludes_just_collected(self):
        """无状态页面**显式**传 3600 时，刚归档的记录必须不可见。

        Web 详情/汇总页的 GET 不知道本轮 ``run_id`` 是哪个（见
        ``routes_slow_sql._TREND_MIN_AGE_SECONDS``），只能靠时间躲开"刷新即看"。
        """
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        # ``archive_entries`` 取 ``inspection_run.finished_at`` 作 ``collected_at``；
        # ``_insert_test_data`` 插的 run 结束于"现在"，故该记录"不够旧"。
        archive_entries(run_id, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        trend = trend_for_digest(all_scope(), digest, project_slug, instance_id, conn=conn, min_age_seconds=3600
        )
        assert trend is None, (
            "显式传 min_age_seconds=3600 时应排除刚归档的本轮记录，"
            "否则详情页会把'本轮自己'当上轮（永远持平、'首次出现'失效）"
        )

        # 显式传 0 → 不排除，能拿到
        trend = trend_for_digest(all_scope(), digest, project_slug, instance_id, conn=conn, min_age_seconds=0
        )
        assert trend is not None
        assert trend["prev_max_ms"] == 12300.0
        conn.close()


def test_db_detail_json_round_trips_prometheus_metrics():
    """db 行的 detail_json 必须带上 prometheus_metrics，且能从行重建回 DbCheck。"""
    from iims_server.core.db_models import DbCheck, DbInstance
    from iims_server.executor import _db_report_from_rows, _result_row

    instance = DbInstance(name="门户系统-主库", kind="mysql", host="10.0.0.1", port=3306)
    check = DbCheck(
        instance=instance,
        verdict="ok",
        metrics={"版本": "8.0.36"},
        prometheus_metrics={"mysql_up": "1", "mysql_global_status_slow_queries": "1027"},
    )
    row = _result_row("db", check, 0)
    assert row["detail"]["prometheus_metrics"] == {
        "mysql_up": "1",
        "mysql_global_status_slow_queries": "1027",
    }

    rebuilt = _db_report_from_rows(
        {"started_at": "2026-09-29 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(row["detail"], ensure_ascii=False),
          "verdict": "ok", "elapsed_ms": 12.0}],
    )
    assert rebuilt.checks[0].prometheus_metrics == check.prometheus_metrics


def test_db_detail_json_without_prometheus_metrics_is_backward_compatible():
    """旧行没有该键时应重建为空 dict，而不是抛异常。"""
    from iims_server.executor import _db_report_from_rows

    detail = {"instance": {"name": "A-主库", "kind": "mysql", "host": "h", "port": 3306}}
    rebuilt = _db_report_from_rows(
        {"started_at": "2026-09-29 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(detail), "verdict": "ok", "elapsed_ms": 1.0}],
    )
    assert rebuilt.checks[0].prometheus_metrics == {}


def test_db_detail_json_round_trips_table_stats():
    """db 行的 detail_json 必须带上 table_stats / table_stats_total，且能重建回 DbCheck。"""
    from iims_server.core.db_models import DbCheck, DbInstance, TableStatEntry
    from iims_server.executor import _db_report_from_rows, _result_row

    instance = DbInstance(name="门户系统-主库", kind="mysql", host="10.0.0.1", port=3306)
    check = DbCheck(
        instance=instance,
        verdict="ok",
        metrics={"表统计": "2 张表 · 约 450 行 · 数据 3.5 GB + 索引 30.0 MB · 共 3.5 GB"},
        table_stats=[
            TableStatEntry(
                table_name="t_orders", table_rows=300,
                data_bytes=2 * 1024**3, index_bytes=20 * 1024**2, data_free_bytes=0,
            ),
            TableStatEntry(
                table_name="t_logs", table_rows=None,
                data_bytes=512 * 1024**2, index_bytes=0,
            ),
        ],
        table_stats_total=25,
    )
    row = _result_row("db", check, 0)
    assert row["detail"]["table_stats_total"] == 25
    assert len(row["detail"]["table_stats"]) == 2

    rebuilt = _db_report_from_rows(
        {"started_at": "2026-11-19 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(row["detail"], ensure_ascii=False),
          "verdict": "ok", "elapsed_ms": 12.0}],
    )
    rebuilt_check = rebuilt.checks[0]
    assert rebuilt_check.table_stats == check.table_stats  # None 与 0 语义原样往返
    assert rebuilt_check.table_stats_total == 25


def test_db_detail_json_with_bad_table_stats_does_not_crash():
    """detail_json 是磁盘上的任意形状（历史行/手改数据）→ 重建绝不能 500。

    非 dict 项与未知键直接忽略；值类型坏的原样带入（渲染层负责降级为「-」）；
    table_stats_total 非 int（含 bool）按未采集处理。
    """
    from iims_server.executor import _db_report_from_rows

    detail = {
        "instance": {"name": "A-主库", "kind": "mysql", "host": "h", "port": 3306},
        "table_stats": [
            "not-a-dict",
            {"bogus_key": 1},                             # 未知键 → 空条目
            {"table_name": "t1", "table_rows": "oops"},   # 值类型坏 → 原样带入
            {"table_name": "t2", "data_bytes": 1024},
        ],
        "table_stats_total": "not-an-int",
    }
    rebuilt = _db_report_from_rows(
        {"started_at": "2026-11-19 10:00:00", "finished_at": None},
        [{"detail_json": json.dumps(detail), "verdict": "ok", "elapsed_ms": 1.0}],
    )
    check = rebuilt.checks[0]
    assert [e.table_name for e in check.table_stats] == ["", "t1", "t2"]
    assert check.table_stats[1].table_rows == "oops"
    assert check.table_stats_total is None


class TestExcludeTemplates:
    """事务控制语句（COMMIT / START TRANSACTION 等）在展示侧同样被排除。

    采集侧（db_checkers）已不采它们；这里的守卫对象是**存量数据**——排除清单
    出现之前已归档 / 已写进 item_result.detail_json 的 COMMIT / BEGIN 行不会
    自愈，三条查询路径（归档写入、远期表查、近期回退提取）都必须滤掉，
    否则它们会在页面上继续霸榜最多 30 天（归档保留期）。
    """

    def test_archive_skips_excluded_templates(self):
        """归档写入：detail_json 里的 COMMIT / START TRANSACTION 不落历史表。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        # 模拟老采集轮次：明细里混着事务控制语句（最慢 32.1s，会霸榜）
        detail = json.loads(
            conn.execute(
                "SELECT detail_json FROM item_result WHERE run_id = ? AND kind = 'db'",
                (run_id,),
            ).fetchone()["detail_json"]
        )
        detail["slow_queries"].extend([
            {
                "sql_template": "COMMIT",
                "schema": "orders_db", "count": 16691456,
                "avg_ms": 1.0, "max_ms": 32100.0,
                "rows_examined": 0, "rows_sent": 0,
            },
            {
                "sql_template": "START TRANSACTION",
                "schema": "orders_db", "count": 13868967,
                "avg_ms": 0.0, "max_ms": 1200.0,
                "rows_examined": 0, "rows_sent": 0,
            },
        ])
        conn.execute(
            "UPDATE item_result SET detail_json = ? WHERE run_id = ? AND kind = 'db'",
            (json.dumps(detail, ensure_ascii=False), run_id),
        )

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT sql_digest FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()
        digests = {r["sql_digest"] for r in rows}
        assert "COMMIT" not in digests and "START TRANSACTION" not in digests
        assert len(rows) == 2, "业务 SQL 照常归档，只滤事务控制语句"
        conn.close()

    def test_list_by_project_filters_archived_excluded_rows(self):
        """远期表查：排除清单出现**之前**已归档的 COMMIT 行也被滤掉。"""
        from iims_server.dao.slow_sql_history import list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        now = datetime.now().isoformat(timespec="seconds")
        # 直接落历史表，模拟"老数据"（绕过归档函数）
        conn.executemany(
            "INSERT INTO slow_sql_history("
            "run_id, project_id, instance_id, sql_digest, sql_template, schema_name,"
            "count, avg_ms, max_ms, rows_examined, rows_sent, collected_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (run_id, project_slug, instance_id, "COMMIT", "COMMIT",
                 "orders_db", 16691456, 1.0, 32100.0, 0, 0, now),
                (run_id, project_slug, instance_id, "commit", "commit",
                 "orders_db", 1, 1.0, 2000.0, 0, 0, now),  # 小写存量同样滤
                (run_id, project_slug, instance_id,
                 "SELECT * FROM legacy WHERE a = ?", "SELECT * FROM legacy WHERE a = ?",
                 "orders_db", 9, 900.0, 9000.0, 100, 1, now),
            ],
        )

        result = list_by_project(all_scope(), project_slug, conn=conn)

        templates = [it["sql_digest"] for it in result["items"]]
        assert "COMMIT" not in templates and "commit" not in templates
        assert "SELECT * FROM legacy WHERE a = ?" in templates
        conn.close()

    def test_list_by_instance_filters_archived_excluded_rows(self):
        """单实例远期查询：排除清单同样生效（大小写归一后全等比较）。"""
        from iims_server.dao.slow_sql_history import list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        now = datetime.now().isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO slow_sql_history("
            "run_id, project_id, instance_id, sql_digest, sql_template, schema_name,"
            "count, avg_ms, max_ms, rows_examined, rows_sent, collected_at"
            ") VALUES (?, ?, ?, 'BEGIN', 'BEGIN', 'db', 5, 1.0, 6000.0, 0, 0, ?)",
            (run_id, project_slug, instance_id, now),
        )

        result = list_by_instance(all_scope(), project_slug, instance_id, conn=conn)

        assert all(it["sql_digest"] != "BEGIN" for it in result["items"])
        conn.close()

    def test_recent_fallback_filters_excluded_templates(self):
        """近期回退提取：历史表为空时从 detail_json 提取，排除模板同样滤掉。"""
        from iims_server.dao.slow_sql_history import list_by_instance, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        detail = json.loads(
            conn.execute(
                "SELECT detail_json FROM item_result WHERE run_id = ? AND kind = 'db'",
                (run_id,),
            ).fetchone()["detail_json"]
        )
        detail["slow_queries"].append({
            "sql_template": "ROLLBACK",
            "schema": "orders_db", "count": 10,
            "avg_ms": 2.0, "max_ms": 7000.0,
            "rows_examined": 0, "rows_sent": 0,
        })
        conn.execute(
            "UPDATE item_result SET detail_json = ? WHERE run_id = ? AND kind = 'db'",
            (json.dumps(detail, ensure_ascii=False), run_id),
        )

        # 不归档，走近期回退路径
        for result in (
            list_by_project(all_scope(), project_slug, conn=conn),
            list_by_instance(all_scope(), project_slug, instance_id, conn=conn),
        ):
            templates = [it["sql_template"] for it in result["items"]]
            assert "ROLLBACK" not in templates
            assert "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'" in (
                templates
            )
        conn.close()
