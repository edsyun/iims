# tests/test_server_timeseries_retention.py
"""B3 时序采集写入（`iims_server/timeseries.py`）与 B4 保留清理（`iims_server/retention.py`）。

约束（AGENTS.md §2）：不连真实数据库——用 conftest 的 `server_conn`（临时目录里的文件库）。
时序写入绝不拖垮巡检（单向降级）与分级保留天数是本模块钉住的两个契约。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from iims_server import db, retention, timeseries  # noqa: E402
from iims_server.dao import metric_timeseries as ts_dao  # noqa: E402
from iims_server.dao.scope import all_scope, internal_scope  # noqa: E402


# ---------- B3：时序采集写入 ----------


class TestHostRecords:
    """主机摘 → 时序记录的过滤口径。"""

    def test_numeric_metrics_are_collected(self):
        hosts = {
            "hosts": [
                {
                    "ip": "10.0.0.1",
                    "type": "应用服务器",
                    "summary": {
                        "cpu_usage": 55.5,
                        "memory_usage": 71.2,
                        "disk_usage": 63.0,
                        "inode_usage": 12.4,
                        "cpu_loadavg": 0.64,
                        "cpu_loadavg_5": 0.87,
                        "cpu_loadavg_15": 0.96,
                    },
                }
            ]
        }
        records = timeseries._host_records(hosts)
        # 2026-11-12 起白名单扩到七键：百分比四键 + 负载三键（趋势页画负载曲线）
        assert len(records) == 7
        assert {r["metric_name"] for r in records} == {
            "cpu_usage", "memory_usage", "disk_usage", "inode_usage",
            "cpu_loadavg", "cpu_loadavg_5", "cpu_loadavg_15",
        }
        assert all(r["scope"] == "host" for r in records)
        assert all(r["scope_id"] == "10.0.0.1" for r in records)

    def test_none_and_text_values_are_dropped(self):
        """拿不到的指标（None / 文本 / 空串）不输出该 key 的记录——不造假值。"""
        hosts = {
            "hosts": [
                {
                    "ip": "10.0.0.2",
                    "summary": {
                        "cpu_usage": None,
                        "memory_usage": "n/a",
                        "disk_usage": "",
                        "over_80_partitions": "/dev/sda1 92%",
                    },
                }
            ]
        }
        assert timeseries._host_records(hosts) == []

    def test_numeric_strings_are_accepted(self):
        """host_metrics 的 value 列可能是 REAL 也可能落成字符串数字：宽松解析。"""
        hosts = {"hosts": [{"ip": "10.0.0.3", "summary": {"cpu_usage": "42.5"}}]}
        records = timeseries._host_records(hosts)
        assert len(records) == 1
        assert records[0]["metric_value"] == 42.5

    def test_empty_hosts(self):
        assert timeseries._host_records(None) == []
        assert timeseries._host_records({"hosts": []}) == []


class TestDbRecords:
    """DB prometheus 指标 → 时序记录。"""

    def _make_report(self, prometheus: dict[str, str], instance_name: str = "订单库"):
        from iims_server.core.db_models import DbCheck, DbInstance, DbInspectionReport

        instance = DbInstance(
            name=instance_name, kind="mysql",
            host="127.0.0.1", port=3306, database="orders",
            username="inspect", password="pw",
        )
        check = DbCheck(instance=instance, verdict="ok", prometheus_metrics=prometheus)
        return DbInspectionReport(started_at=datetime.now(), checks=[check])

    def test_numeric_prometheus_metrics_collected(self):
        report = self._make_report({
            "mysql_up": "1",
            "mysql_global_status_threads_connected": "42",
        })
        records = timeseries._db_records(report)
        assert len(records) == 2
        assert all(r["scope"] == "db_instance" for r in records)
        assert {r["scope_id"] for r in records} == {"订单库"}

    def test_unparseable_values_dropped(self):
        report = self._make_report({
            "mysql_slave_status_seconds_behind_master": "NULL",
            "mysql_up": "1",
        })
        records = timeseries._db_records(report)
        assert len(records) == 1
        assert records[0]["metric_name"] == "mysql_up"

    def test_none_report(self):
        assert timeseries._db_records(None) == []


class TestHttpRecords:
    """HTTP 检查项 cert_days_left → 时序记录（scope='http_target'，2026-11-13 证书告警设计）。"""

    def _check(self, days_left, *, verdict="ok", expired=False, name="门户"):
        from iims_server.core.models import Target, TargetCheck

        return TargetCheck(
            target=Target(name=name, url="https://portal.example.com"),
            verdict=verdict,
            cert_days_left=days_left,
            cert_expired=expired,
        )

    def test_cert_days_collected(self):
        records = timeseries._http_records([self._check(12.0)])
        assert len(records) == 1
        assert records[0]["scope"] == "http_target"
        assert records[0]["scope_id"] == "门户"
        assert records[0]["metric_name"] == "cert_days_left"
        assert records[0]["metric_value"] == 12.0

    def test_negative_value_still_recorded(self):
        """过期（负值）照写：时序记数据事实，告警式跳过是 alert_engine 的分工。"""
        records = timeseries._http_records([self._check(-2.0, verdict="fail", expired=True)])
        assert len(records) == 1
        assert records[0]["metric_value"] == -2.0

    def test_none_dropped(self):
        assert timeseries._http_records([self._check(None)]) == []
        assert timeseries._http_records(None) == []


class TestCollectAndStore:
    """collect_and_store_timeseries：落库 + 失败兜底。"""

    def test_writes_both_sources(self, server_conn, server_project):
        hosts = {"hosts": [{"ip": "10.0.0.1", "summary": {"cpu_usage": 33.3}}]}
        from iims_server.core.db_models import DbCheck, DbInstance, DbInspectionReport

        instance = DbInstance(
            name="库A", kind="mysql", host="127.0.0.1", port=3306,
            database="d", username="u", password="p",
        )
        report = DbInspectionReport(
            started_at=datetime.now(),
            checks=[DbCheck(instance=instance, verdict="ok", prometheus_metrics={"mysql_up": "1"})],
        )
        written = timeseries.collect_and_store_timeseries(
            server_conn, server_project.slug, hosts=hosts, db_report=report
        )
        assert written == 2
        rows = ts_dao.query_trend(
            internal_scope(), server_conn, server_project.slug,
            scope_type="host", scope_id="10.0.0.1",
            metric_names=["cpu_usage"],
            start_date="2000-01-01", end_date="2100-01-01",
        )
        assert rows["cpu_usage"][0].value == 33.3

    def test_no_records_writes_nothing(self, server_conn, server_project):
        assert timeseries.collect_and_store_timeseries(
            server_conn, server_project.slug, hosts=None, db_report=None
        ) == 0

    def test_failure_never_raises(self, server_conn, server_project, monkeypatch):
        """时序写入失败只吞掉（返回 0），绝不抛——巡检主流程不许被它拖垮。"""
        def _boom(*args, **kwargs):
            raise RuntimeError("模拟写入失败")
        monkeypatch.setattr(ts_dao, "create_records", _boom)
        hosts = {"hosts": [{"ip": "10.0.0.1", "summary": {"cpu_usage": 1.0}}]}
        assert timeseries.collect_and_store_timeseries(
            server_conn, server_project.slug, hosts=hosts, db_report=None
        ) == 0


# ---------- B4：保留清理 ----------


def _insert_old_and_new(
    conn: sqlite3.Connection,
    table: str,
    time_column: str,
    *,
    old_days: int,
    new_days: int,
) -> None:
    """往表里插一老一新一共两行（时间偏移由调用方给）。"""
    now = datetime.now()
    old = (now - timedelta(days=old_days)).strftime("%Y-%m-%dT%H:%M:%S")
    new = (now - timedelta(days=new_days)).strftime("%Y-%m-%dT%H:%M:%S")
    if table == "metric_timeseries":
        conn.execute(
            "INSERT INTO metric_timeseries(project_id, scope, scope_id, metric_name,"
            " metric_value, collected_at, created_at) VALUES ('p','host','1','cpu_usage',1,?,?)",
            (old, old),
        )
        conn.execute(
            "INSERT INTO metric_timeseries(project_id, scope, scope_id, metric_name,"
            " metric_value, collected_at, created_at) VALUES ('p','host','1','cpu_usage',2,?,?)",
            (new, new),
        )
    else:  # pragma: no cover - 其他表在具体用例里单独插
        raise AssertionError(f"未支持的表：{table}")


class TestRetentionCleanup:
    """run_retention_cleanup：分级保留 + 分批删除 + 审计。"""

    def test_metric_timeseries_90_days(self, server_conn):
        with db.transaction(server_conn):
            _insert_old_and_new(
                server_conn, "metric_timeseries", "collected_at",
                old_days=91, new_days=89,
            )
        deleted = retention.run_retention_cleanup(server_conn)
        assert deleted["metric_timeseries"] == 1
        count = server_conn.execute(
            "SELECT COUNT(*) AS c FROM metric_timeseries"
        ).fetchone()["c"]
        assert count == 1

    def test_all_tables_reported(self, server_conn):
        """十一张表都在结果里（没数据的表是 0，不是缺失）。"""
        deleted = retention.run_retention_cleanup(server_conn)
        assert set(deleted) == set(retention.RETENTION_DAYS)
        assert all(v >= 0 for v in deleted.values())

    def test_approval_retention_expires_overdue_pending_and_keeps_active(self, server_conn):
        from iims_server.dao import approvals
        from iims_server.models import now_text

        now = datetime.now().astimezone()
        old = now_text(now - timedelta(days=400))
        yesterday = now_text(now - timedelta(days=1))
        future = now_text(now + timedelta(hours=1))
        rows = [
            ("old-executed", "executed", old, old, old),
            ("old-rejected", "rejected", old, old, None),
            ("old-expired", "expired", old, now_text(now), None),
            ("old-overdue", "pending", old, None, None),
            ("recent-overdue", "pending", yesterday, None, None),
            ("active", "pending", future, None, None),
        ]
        with db.transaction(server_conn):
            server_conn.executemany(
                "INSERT INTO approval_request "
                "(kind, target_user_id, requested_by, payload_json, payload_hash, created_at, "
                "id, status, expires_at, decided_at, executed_at) "
                "VALUES ('disable_user', 'target', 'requester', '{}', 'hash', ?, ?, ?, ?, ?, ?)",
                [(old, *row) for row in rows],
            )
        retention.run_retention_cleanup(server_conn)
        remaining = {row["id"] for row in server_conn.execute("SELECT id FROM approval_request")}
        assert remaining == {"active", "recent-overdue"}
        assert approvals.get(server_conn, "active").status == approvals.STATUS_PENDING
        overdue = approvals.get(server_conn, "recent-overdue")
        assert overdue.status == approvals.STATUS_EXPIRED and overdue.decided_at == yesterday
        retention.run_retention_cleanup(server_conn)
        expired_ids = server_conn.execute(
            "SELECT json_extract(detail_json, '$.approval_id') FROM audit_log "
            "WHERE action = 'approval_expired' ORDER BY id"
        ).fetchall()
        assert [row[0] for row in expired_ids] == ["old-overdue", "recent-overdue"]

    def test_every_run_id_table_is_registered(self, server_conn):
        """带 ``run_id`` 列的表必须登记进 ``retention._TABLES``——漏登记就是只增不减。

        ``flink_check`` / ``rocketmq_check`` / ``k8s_check`` 的 ``run_id`` 刻意**无外键**
        （轮次清理不级联带走它们，AGENTS.md §4.5），所以必须逐表登记；本用例从
        ``sqlite_master`` 现扫，新增"每轮写一行"的追加型表时漏登记即红，不靠人眼。
        """
        tables = {
            row["name"]
            for row in server_conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        with_run_id: set[str] = set()
        for table in tables:
            if table.startswith("sqlite_"):  # sqlite_sequence 等内部表
                continue
            cols = {
                r["name"]
                for r in server_conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if "run_id" in cols:
                with_run_id.add(table)

        assert with_run_id, "一张带 run_id 的表都没扫到——schema 变了，先修扫描"
        # 豁免表（均带外键级联，随父行删除，AGENTS.md §4.5）：
        # - item_result：随 inspection_run 级联（v1.1 既有）；
        # - deploy_run_log / deploy_run_health：随 deploy_run 级联（v2.1 设计 §7.4——
        #   它们没有独立保留期，deploy_order 清理时 ON DELETE CASCADE 一起走）。
        exempt = {"item_result", "deploy_run_log", "deploy_run_health"}
        unregistered = with_run_id - set(retention._TABLES) - exempt
        assert not unregistered, (
            f"以下表带 run_id 列但未登记进 retention._TABLES（90/180 天后只增不减）："
            f"{sorted(unregistered)}；新豁免条目必须注释级联依据"
        )
        # 两个注册表必须同键：只写 RETENTION_DAYS 没写 _TABLES 的 DELETE 语句（或反之），
        # 清理照样有缺口——红测验证过，删 _TABLES 条目本用例必须红。
        missing_delete = set(retention.RETENTION_DAYS) - set(retention._TABLES)
        missing_days = set(retention._TABLES) - set(retention.RETENTION_DAYS)
        assert not missing_delete and not missing_days, (
            f"RETENTION_DAYS 与 _TABLES 键集不一致："
            f"缺 DELETE 语句 {sorted(missing_delete)}，缺天数 {sorted(missing_days)}"
        )

    def test_rocketmq_tables_are_cleaned(self, server_conn, server_project):
        """rocketmq_check / rocketmq_metrics 是追加型且无 run 外键——漏登记就只增不减。

        （flink_check / flink_metrics / zk_metrics 有同款缺口，2026-11-11 一起补的；
        这里钉 RocketMQ 一对作代表，键集完整性由 test_all_tables_reported 钉住。）
        """
        from iims_server.rocketmq_verdict import MqCheck
        from iims_server.dao import rocketmq_clusters as rocketmq_dao

        slug = server_project.slug
        cluster = rocketmq_dao.create_cluster(
            all_scope(), server_conn, slug, name="保留集群",
            ks_api_url="http://ks.example:30880",
        )
        old = datetime.now() - timedelta(days=91)
        rocketmq_dao.insert_check(
            all_scope(), server_conn, slug, cluster.id, run_id=1,
            check=MqCheck(verdict="ok", severity="ok"),
            now=old,
        )
        rocketmq_dao.insert_metrics(
            all_scope(), server_conn, slug, cluster.id, {"cpu_usage": 1.0}, now=old,
        )

        deleted = retention.run_retention_cleanup(server_conn)
        assert deleted["rocketmq_check"] == 1
        assert deleted["rocketmq_metrics"] == 1
        for table in ("rocketmq_check", "rocketmq_metrics"):
            count = server_conn.execute(
                f"SELECT COUNT(*) AS c FROM {table}"
            ).fetchone()["c"]
            assert count == 0

    def test_batching_stops_when_batch_smaller(self, server_conn):
        """每批 1000 行：不足一批时删除一次就停（不会死循环）。"""
        with db.transaction(server_conn):
            for i in range(3):
                old = (datetime.now() - timedelta(days=200)).strftime("%Y-%m-%dT%H:%M:%S")
                server_conn.execute(
                    "INSERT INTO metric_timeseries(project_id, scope, scope_id, metric_name,"
                    " metric_value, collected_at, created_at)"
                    " VALUES ('p','host',?,'cpu_usage',1,?,?)",
                    (str(i), old, old),
                )
        deleted = retention.run_retention_cleanup(server_conn)
        assert deleted["metric_timeseries"] == 3

    def test_single_table_failure_does_not_stop_others(self, server_conn, monkeypatch):
        """单表清理失败记 -1，其余表照常清理。"""
        real_exec = retention._batched_delete

        def _boom_on_host_metrics(conn, sql, params, **kwargs):
            if "host_metrics" in sql:
                raise RuntimeError("模拟 host_metrics 清理失败")
            return real_exec(conn, sql, params, **kwargs)

        monkeypatch.setattr(retention, "_batched_delete", _boom_on_host_metrics)
        deleted = retention.run_retention_cleanup(server_conn)
        assert deleted["host_metrics"] == -1
        assert deleted["metric_timeseries"] >= 0

    def test_audit_entry_written(self, server_conn):
        retention.run_retention_cleanup(server_conn)
        row = server_conn.execute(
            "SELECT action, detail_json, user_id, ip FROM audit_log"
            " WHERE action = 'cleanup_retention' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["user_id"] == "" and row["ip"] == ""  # 定时任务没有操作者
        detail = __import__("json").loads(row["detail_json"])
        assert set(detail["deleted"]) == set(retention.RETENTION_DAYS)

    def test_opens_own_connection_when_none(self, server_conn):
        """scheduler 形态：conn=None 时自己开连接（paths.db_file()）。"""
        deleted = retention.run_retention_cleanup(None)
        assert set(deleted) == set(retention.RETENTION_DAYS)


class TestInspectionRunCascade:
    """inspection_run 清理级联带走 item_result（外键 ON DELETE CASCADE）。"""

    def test_old_runs_and_items_deleted(self, server_conn, server_project):
        now = datetime.now()
        old = (now - timedelta(days=181)).strftime("%Y-%m-%dT%H:%M:%S")
        new = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%S")
        with db.transaction(server_conn):
            for started, tag in ((old, "old"), (new, "new")):
                cur = server_conn.execute(
                    "INSERT INTO inspection_run(project_slug, kind, status, started_at,"
                    " triggered_by) VALUES (?, 'http', 'ok', ?, NULL)",
                    (server_project.slug, started),
                )
                run_id = cur.lastrowid
                server_conn.execute(
                    "INSERT INTO item_result(run_id, kind, ordinal, name) VALUES (?,?,0,?)",
                    (run_id, "http", tag),
                )
        deleted = retention.run_retention_cleanup(server_conn)
        assert deleted["inspection_run"] == 1
        remaining = server_conn.execute(
            "SELECT COUNT(*) AS c FROM item_result"
        ).fetchone()["c"]
        assert remaining == 1  # 新轮次的 item_result 保留
