# tests/test_slow_sql_three_dimension_alerts.py
"""慢 SQL 三维告警（方案 C）测试：规模 / 严重度 / 趋势。

设计稿：``docs/designs/2026-12-08-slow-sql-three-dimension-alert-design.md``。

覆盖：
- 阈值登记与等值守卫（严重度派生自展示分档、突增档位是告警判定字面量）；
- 三维独立触发（只中一维 / 中两维 / 中三维）；
- 同一实例三维命中合并为**一封**邮件，级别取最高；
- 单维被抑制不影响其余维度的聚合与通知；
- 明细快照只在 ``slow_sql_count`` 上写一次；
- 旧 10 字段规则表单仍可保存，且不覆盖新增两档。

约束（AGENTS.md §2）：不连真实数据库、不发真实邮件——全部 monkeypatch 发送函数。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from iims_server import alert_engine, db, email_notify, paths  # noqa: E402
from iims_server.core import slow_sql_thresholds as thresholds  # noqa: E402
from iims_server.core.db_models import (  # noqa: E402
    DbCheck, DbInspectionReport, DbInstance as CoreDbInstance, SlowSqlEntry,
)
from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server.dao import alert_records as records_dao  # noqa: E402
from iims_server.dao import alert_rules as rules_dao  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402

SCOPE = all_scope()

#: 实例名固定，便于断言对象标识（host:port）。
INSTANCE_NAME = "订单系统-主库"
INSTANCE_HOST = "203.0.113.10"
INSTANCE_PORT = 3306


# ---------------------------------------------------------------------------
# 构造辅助
# ---------------------------------------------------------------------------


def _entries(*, count: int, max_ms: float, template: str = "SELECT slow") -> list[SlowSqlEntry]:
    """生成 count 条慢 SQL 明细；首条带 ``max_ms``，其余取较低值。

    这样 ``slow_sql_max_ms`` 的值可精确控制，而条数由 ``count`` 决定。
    每条明细的 ``count``（该 digest 的执行次数）同样取 ``count``——突增判定用的是
    明细的 ``count`` 而不是明细条数，两者别混。
    """
    return [
        SlowSqlEntry(
            sql_template=f"{template}_{i}", count=count,
            max_ms=max_ms if i == 0 else 10.0,
        )
        for i in range(count)
    ]


def _report(
    entries: list[SlowSqlEntry], *, name: str = INSTANCE_NAME, kind: str = "mysql",
) -> DbInspectionReport:
    instance = CoreDbInstance(
        name=name, kind=kind, host=INSTANCE_HOST, port=INSTANCE_PORT,
        timeout_seconds=5.0,
    )
    return DbInspectionReport(
        started_at=datetime.now(),
        checks=[DbCheck(instance=instance, verdict="ok", slow_queries=entries)],
    )


def _object_id() -> str:
    return f"{INSTANCE_HOST}:{INSTANCE_PORT}"


def _create_instance_row(conn: sqlite3.Connection, slug: str) -> str:
    """在 ``db_instance`` 建一行，名字与巡检模型一致；返回行 id（趋势查询的外键）。"""
    row = instances_dao.create(
        SCOPE, conn, slug,
        name=INSTANCE_NAME, kind="mysql", host=INSTANCE_HOST, port=INSTANCE_PORT,
        username="monitor", password="", database="", timeout_seconds=5.0,
        enabled=True, note="", master_key=core_secrets.generate_key(),
    )
    return row.id


def _seed_previous_round(
    conn: sqlite3.Connection,
    slug: str,
    instance_id: str,
    *,
    template: str = "SELECT slow_0",
    count: int = 1,
    max_ms: float = 100.0,
    hours_ago: float = 2.0,
) -> int:
    """写入一条「上一轮」慢 SQL 历史，供突增判定使用；返回 run_id。"""
    user = users_dao.create(
        conn, username=f"seeder_{int(datetime.now().timestamp() * 1000) % 100000}",
        password_record=core_auth.make_password_record("Seed123456"),
    )
    run_id = runs_dao.create(slug, "db", user.username, conn=conn)
    collected_at = (datetime.now() - timedelta(hours=hours_ago)).isoformat(
        timespec="seconds"
    )
    conn.execute(
        "INSERT INTO slow_sql_history("
        "run_id, project_id, instance_id, sql_digest, sql_template, schema_name, "
        "count, avg_ms, max_ms, rows_examined, rows_sent, first_seen, last_seen, collected_at"
        ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id, slug, instance_id, template, template, "",
            count, max_ms / 2, max_ms, 0, 0, None, None, collected_at,
        ),
    )
    conn.commit()
    return run_id


def _capture_grouped_email(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def _fake(slug, *, conn, level, object_name, items, trigger_time, **kw):
        calls.append({
            "level": level, "object": object_name, "items": items,
            "time": trigger_time,
        })
        return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

    monkeypatch.setattr(email_notify, "send_slow_sql_grouped_email", _fake)

    def _must_not_call(*args, **kwargs):  # pragma: no cover - 触发即测试失败
        raise AssertionError(
            "慢 SQL 三维必须走聚合邮件，不得逐 trigger 发阈值邮件"
        )

    monkeypatch.setattr(email_notify, "send_threshold_alert_email", _must_not_call)
    return calls


# ---------------------------------------------------------------------------
# 1. 阈值登记
# ---------------------------------------------------------------------------


class TestThresholdRegistration:
    """两个新指标的默认值与上限必须在 ``alert_rules`` 单点登记。"""

    def test_max_ms_derived_from_display_tiers(self):
        """严重度阈值派生自展示分档，两处必须等值（改红档时告警线跟着变）。"""
        assert rules_dao.DEFAULT_THRESHOLDS["slow_sql_max_ms"] == {
            "warning": float(thresholds.SLOW_SQL_WATCH_MS),
            "critical": float(thresholds.SLOW_SQL_SEVERE_MS),
        }
        assert thresholds.SLOW_SQL_SEVERE_MS == 5000

    def test_spike_thresholds_registered(self):
        assert rules_dao.DEFAULT_THRESHOLDS["slow_sql_spike_digests"] == {
            "warning": 1.0, "critical": 3.0,
        }

    def test_max_threshold_not_default_100(self):
        """毫秒档上限必须是 1 小时，否则 5s 红档都存不进去（默认 100 的坑）。"""
        assert rules_dao.max_threshold("slow_sql_max_ms") == 3600000.0
        assert rules_dao.max_threshold("slow_sql_spike_digests") == 100.0

    def test_labels_carry_caliber_note(self):
        """MySQL 的「本轮新增峰值」口径必须写进中文名，不许说成累计值。"""
        label = rules_dao.METRIC_LABELS["slow_sql_max_ms"]
        assert "毫秒" in label
        assert "本轮" in label
        assert "累计" not in label


# ---------------------------------------------------------------------------
# 2. 三维独立触发
# ---------------------------------------------------------------------------


class TestDimensionIndependence:
    """条数 / 严重度 / 趋势各自判定，互不替代。"""

    def test_count_only_when_latency_low(self, server_conn, server_project):
        """6 条但都很快 → 只报规模，不报严重度。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=100.0)),
        )
        assert {t.metric for t in triggers} == {"slow_sql_count"}

    def test_severity_only_when_count_low(self, server_conn, server_project):
        """2 条但其中一条 5s → 只报严重度（红档含等号）。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=2, max_ms=5000.0)),
        )
        assert {t.metric for t in triggers} == {"slow_sql_max_ms"}
        (trigger,) = triggers
        assert trigger.level == "critical"
        assert trigger.threshold == 5000.0

    def test_count_and_severity_together(self, server_conn, server_project):
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        assert {t.metric for t in triggers} == {
            "slow_sql_count", "slow_sql_max_ms",
        }

    def test_no_trend_data_means_no_spike_metric(self, server_conn, server_project):
        """无历史可比 → 突增指标不产出（不拿 0 冒充）。"""
        _create_instance_row(server_conn, server_project.slug)
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        assert "slow_sql_spike_digests" not in {t.metric for t in triggers}

    def test_spike_metric_counts_only_hits(self, server_conn, server_project):
        """上轮 1 条 → 本轮 6 条（≥3 倍且增量 5）→ 突增 1 条。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=1, max_ms=100.0,
        )
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        by_metric = {t.metric: t for t in triggers}
        assert "slow_sql_spike_digests" in by_metric
        assert by_metric["slow_sql_spike_digests"].value == 1.0
        assert by_metric["slow_sql_spike_digests"].level == "warning"


# ---------------------------------------------------------------------------
# 2b. MySQL 严重度：只在本轮刷新峰值时才报（路径 A）
# ---------------------------------------------------------------------------


class TestMysqlNewPeakSemantics:
    """MySQL 的累计 MAX 只在跨轮变大时才等于「本轮窗口内最慢」。

    Doris 的 `max_ms` 本就是窗口值，**不套**这条过滤（见
    ``alert_engine._SLOW_SQL_METRICS`` 的注释）——两类库必须分别钉住。
    """

    def test_stale_peak_does_not_alert(self, server_conn, server_project):
        """上轮已是 6000ms、本轮仍 6000ms → 本轮没有更慢的语句，不报严重度。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=6, max_ms=6000.0,
        )
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        assert "slow_sql_max_ms" not in {t.metric for t in triggers}

    def test_new_peak_alerts(self, server_conn, server_project):
        """上轮 4000ms → 本轮 6000ms：峰值在本轮被刷新，就是本轮最慢。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=6, max_ms=4000.0,
        )
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        by_metric = {t.metric: t for t in triggers}
        assert by_metric["slow_sql_max_ms"].value == 6000.0
        assert by_metric["slow_sql_max_ms"].level == "critical"

    def test_lower_than_previous_treated_as_baseline_reset(
        self, server_conn, server_project
    ):
        """本轮 6000ms < 上轮 8000ms：实例重启 / digest 表被 truncate，基线失效 → 照报。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=6, max_ms=8000.0,
        )
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        assert "slow_sql_max_ms" in {t.metric for t in triggers}

    def test_doris_window_value_is_not_filtered(self, server_conn, server_project):
        """Doris 每轮都是窗口值：即便与上轮同值也必须照报，否则真实劣化被吞。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=6, max_ms=6000.0,
        )
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0), kind="doris"),
        )
        assert "slow_sql_max_ms" in {t.metric for t in triggers}

    def test_no_baseline_still_alerts(self, server_conn, server_project):
        """无上轮记录（首轮 / 新 digest）：放行并报，宁可多报一次也不吞首现尖峰。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(_entries(count=6, max_ms=6000.0)),
        )
        assert "slow_sql_max_ms" in {t.metric for t in triggers}


# ---------------------------------------------------------------------------
# 2c. 执行速率（次/小时）：Doris 用采集侧窗口计数，MySQL 用累计计数差分
# ---------------------------------------------------------------------------


class TestExecPerHour:
    """`slow_sql_exec_per_hour` 的取数与降级。"""

    @staticmethod
    def _doris_entries(*window_counts: int | None) -> list[SlowSqlEntry]:
        return [
            SlowSqlEntry(
                sql_template=f"SELECT doris_{i}", count=10, max_ms=100.0,
                window_count=wc,
            )
            for i, wc in enumerate(window_counts)
        ]

    def test_doris_sums_window_counts(self, server_conn, server_project):
        """两条各 40 次、窗口 1 小时 → 80 次/小时（warning 档，60 含等号）。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(self._doris_entries(40, 40), kind="doris"),
            window_hours=1.0,
        )
        by_metric = {t.metric: t for t in triggers}
        assert by_metric["slow_sql_exec_per_hour"].value == 80.0
        assert by_metric["slow_sql_exec_per_hour"].level == "warning"

    def test_doris_normalizes_by_window(self, server_conn, server_project):
        """同样 1440 次，24 小时窗口 = 60 次/小时，而不是 1440。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(self._doris_entries(1440), kind="doris"),
            window_hours=24.0,
        )
        assert {t.metric: t.value for t in triggers}[
            "slow_sql_exec_per_hour"
        ] == 60.0

    def test_doris_without_window_count_is_not_produced(
        self, server_conn, server_project
    ):
        """采集侧没传 since（桌面 / CLI / 首轮）→ 该档不产出，不拿 0 冒充。"""
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(self._doris_entries(None), kind="doris"),
            window_hours=1.0,
        )
        assert "slow_sql_exec_per_hour" not in {t.metric for t in triggers}

    def test_mysql_uses_count_delta(self, server_conn, server_project):
        """MySQL：上轮累计 100 → 本轮 160，窗口 1 小时 = 60 次/小时。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=100, max_ms=100.0,
        )
        entries = [
            SlowSqlEntry(sql_template="SELECT slow_0", count=160, max_ms=100.0)
        ]
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(entries), run_id=None, window_hours=1.0,
        )
        by_metric = {t.metric: t for t in triggers}
        assert by_metric["slow_sql_exec_per_hour"].value == 60.0

    def test_mysql_count_reset_is_skipped(self, server_conn, server_project):
        """本轮累计 50 < 上轮 100：实例重启 / truncate，差分无意义 → 不产出。"""
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=100, max_ms=100.0,
        )
        entries = [
            SlowSqlEntry(sql_template="SELECT slow_0", count=50, max_ms=100.0)
        ]
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(entries), run_id=None, window_hours=1.0,
        )
        assert "slow_sql_exec_per_hour" not in {t.metric for t in triggers}

    def test_unknown_window_skips_metric(self, server_conn, server_project):
        triggers = alert_engine.check_db_alerts(
            SCOPE, server_conn, server_project.slug,
            _report(self._doris_entries(1000), kind="doris"),
            window_hours=None,
        )
        assert "slow_sql_exec_per_hour" not in {t.metric for t in triggers}

    def test_too_short_window_is_floored(self, server_conn, server_project):
        """两轮间隔 5 分钟（手动补跑）：分母太小会把速率放大，整档不产出。"""
        user = users_dao.create(
            server_conn, username="floor_user",
            password_record=core_auth.make_password_record("Floor123456"),
        )
        first = runs_dao.create(server_project.slug, "db", user.username, conn=server_conn)
        five_min_ago = (datetime.now() - timedelta(minutes=5)).isoformat(
            timespec="seconds"
        )
        server_conn.execute(
            "UPDATE inspection_run SET started_at = ? WHERE id = ?",
            (five_min_ago, first),
        )
        second = runs_dao.create(
            server_project.slug, "db", user.username, conn=server_conn
        )
        server_conn.commit()

        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=second,
            hosts_data={"hosts": []},
            db_report=_report(self._doris_entries(1000), kind="doris"),
        )
        assert result["triggered"] == 0
        assert "slow_sql_exec_per_hour" not in {
            row["metric"] for row in server_conn.execute(
                "SELECT metric FROM alert_records"
            )
        }

    def test_format_carries_unit(self):
        assert alert_engine._format_alert_value("slow_sql_exec_per_hour", 60.0) == (
            "60 次/小时"
        )

    def test_thresholds_registered(self):
        assert rules_dao.DEFAULT_THRESHOLDS["slow_sql_exec_per_hour"] == {
            "warning": 60.0, "critical": 600.0,
        }
        assert rules_dao.max_threshold("slow_sql_exec_per_hour") == 3600000.0
        assert "次/小时" in rules_dao.METRIC_LABELS["slow_sql_exec_per_hour"]


# ---------------------------------------------------------------------------
# 3. 聚合通知
# ---------------------------------------------------------------------------


class TestGroupedNotification:
    """同一实例同一轮的三维命中合并为一封邮件。"""

    def test_three_dimensions_send_one_email(self, server_conn, server_project,
                                             monkeypatch):
        calls = _capture_grouped_email(monkeypatch)
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=1, max_ms=100.0,
        )

        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            db_report=_report(_entries(count=6, max_ms=6000.0)),
        )

        assert result["triggered"] == 3
        assert result["notified"] == 3  # 计数按 trigger，不按邮件
        assert len(calls) == 1
        assert calls[0]["level"] == "critical"  # 成员最高级别
        assert calls[0]["object"] == _object_id()
        assert len(calls[0]["items"]) == 3
        # 每个成员都带口径说明，不许留空
        assert all(item["note"] for item in calls[0]["items"])

    def test_single_dimension_still_one_email(self, server_conn, server_project,
                                              monkeypatch):
        calls = _capture_grouped_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            db_report=_report(_entries(count=6, max_ms=100.0)),
        )
        assert result["triggered"] == 1
        assert len(calls) == 1
        assert len(calls[0]["items"]) == 1

    def test_two_instances_send_two_emails(self, server_conn, server_project,
                                           monkeypatch):
        """聚合的边界是实例，不是项目——两个实例仍各一封。"""
        calls = _capture_grouped_email(monkeypatch)
        report = _report(_entries(count=6, max_ms=100.0))
        other = CoreDbInstance(
            name="订单系统-从库", kind="mysql", host="203.0.113.11", port=3306,
            timeout_seconds=5.0,
        )
        report.checks.append(
            DbCheck(instance=other, verdict="ok",
                    slow_queries=_entries(count=6, max_ms=100.0))
        )
        alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=report,
        )
        assert len(calls) == 2
        assert {c["object"] for c in calls} == {
            "203.0.113.10:3306", "203.0.113.11:3306",
        }


# ---------------------------------------------------------------------------
# 4. 抑制
# ---------------------------------------------------------------------------


class TestSuppression:
    """三维各自开抑制窗口；被抑制的成员不进聚合邮件。"""

    def test_suppressed_member_excluded_from_group(self, server_conn, server_project,
                                                   monkeypatch):
        calls = _capture_grouped_email(monkeypatch)
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=1, max_ms=100.0,
        )
        records_dao.create_record(
            SCOPE, server_conn, server_project.slug, _object_id(),
            "slow_sql_max_ms", value=6000.0, threshold=5000.0, level="critical",
            notified=True, now=datetime.now() - timedelta(hours=1),
        )

        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            db_report=_report(_entries(count=6, max_ms=6000.0)),
        )

        assert result["triggered"] == 3
        assert result["suppressed"] == 1
        assert result["notified"] == 2
        assert len(calls) == 1
        metrics = {item["metric"] for item in calls[0]["items"]}
        assert "慢 SQL 最慢耗时（毫秒；MySQL 取本轮新增峰值）" not in metrics
        assert metrics == {
            "慢 SQL 条数（本轮明细）",
            "慢 SQL 跨轮突增条数（命中突增的 digest 数）",
        }


# ---------------------------------------------------------------------------
# 5. 快照去重
# ---------------------------------------------------------------------------


class TestSnapshotDeduplication:
    """三维同时命中时明细快照只写一条（挂在 slow_sql_count 上）。"""

    def test_only_one_snapshot_row(self, server_conn, server_project, monkeypatch):
        _capture_grouped_email(monkeypatch)
        instance_id = _create_instance_row(server_conn, server_project.slug)
        _seed_previous_round(
            server_conn, server_project.slug, instance_id,
            template="SELECT slow_0", count=1, max_ms=100.0,
        )
        alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            db_report=_report(_entries(count=6, max_ms=6000.0)),
        )

        snapshot_rows = server_conn.execute(
            "SELECT COUNT(*) AS n FROM alert_slow_sql_snapshot"
        ).fetchone()["n"]
        assert snapshot_rows == 1

        attached = server_conn.execute(
            "SELECT a.metric FROM alert_slow_sql_snapshot s "
            "JOIN alert_records a ON a.id = s.alert_id"
        ).fetchall()
        assert [row["metric"] for row in attached] == ["slow_sql_count"]


# ---------------------------------------------------------------------------
# 6. 规则页兼容
# ---------------------------------------------------------------------------


def _create_project() -> str:
    conn = db.connect(paths.db_file())
    project = projects_dao.create(SCOPE, conn, name="三维告警演示项目")
    conn.close()
    return project.slug


def _extract_csrf(html: str) -> str:
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    return ""


class TestRulesPageCompatibility:
    """旧 10 字段表单仍可保存；新表单能存两档；互不覆盖。"""

    @staticmethod
    def _old_form(csrf: str) -> dict:
        return {
            "csrf_token": csrf,
            "warn_disk_usage": "70", "crit_disk_usage": "90",
            "warn_memory_usage": "80", "crit_memory_usage": "90",
            "warn_cpu_usage": "70", "crit_cpu_usage": "85",
            "warn_db_replication_lag": "60", "crit_db_replication_lag": "300",
            "warn_slow_sql_count": "5", "crit_slow_sql_count": "10",
        }

    def test_old_form_saves_without_new_metrics(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = server_client.post(
            f"/projects/{slug}/alerts/rules",
            data=self._old_form(csrf), follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "saved=ok" in resp.headers["location"]

        conn = db.connect(paths.db_file())
        rows = conn.execute(
            "SELECT metric FROM alert_rules WHERE scope = ? "
            "AND metric IN ('slow_sql_max_ms', 'slow_sql_spike_digests', "
            "'slow_sql_exec_per_hour')",
            (slug,),
        ).fetchall()
        conn.close()
        assert rows == []  # 缺省字段不写规则行，回落默认阈值

    def test_new_form_saves_all_metrics(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        data = self._old_form(csrf)
        data.update({
            "warn_slow_sql_max_ms": "2000", "crit_slow_sql_max_ms": "8000",
            "warn_slow_sql_spike_digests": "2", "crit_slow_sql_spike_digests": "5",
            "warn_slow_sql_exec_per_hour": "80", "crit_slow_sql_exec_per_hour": "900",
        })
        resp = server_client.post(
            f"/projects/{slug}/alerts/rules", data=data, follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "saved=ok" in resp.headers["location"]

        conn = db.connect(paths.db_file())
        rows = conn.execute(
            "SELECT metric, level, threshold FROM alert_rules WHERE scope = ? "
            "AND metric IN ('slow_sql_max_ms', 'slow_sql_spike_digests', "
            "'slow_sql_exec_per_hour') "
            "ORDER BY metric, level",
            (slug,),
        ).fetchall()
        conn.close()
        assert [(r["metric"], r["level"], r["threshold"]) for r in rows] == [
            ("slow_sql_exec_per_hour", "critical", 900.0),
            ("slow_sql_exec_per_hour", "warning", 80.0),
            ("slow_sql_max_ms", "critical", 8000.0),
            ("slow_sql_max_ms", "warning", 2000.0),
            ("slow_sql_spike_digests", "critical", 5.0),
            ("slow_sql_spike_digests", "warning", 2.0),
        ]
