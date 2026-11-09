# tests/test_flink_alerts.py
"""T4 用例：Flink 指标进告警引擎（方案 §6.1 / §8；车道 a：只由巡检轮次触发）。

覆盖：纯阈值指标按项目规则触发（含覆盖）、binlog 余量的**越小越糟**方向、
verdict 红色预警直发 critical、已判 fail 的链路跳过（不与轮次异常通知双发）、
全量阶段跳过 lag、抑制窗口、邮件文案带中文名与单位。
"""

from __future__ import annotations

import pytest

from iims_server import alert_engine
from iims_server.dao import alert_rules as rules_dao
from iims_server.dao.scope import all_scope
from iims_server.flink_verdict import DEFAULT_FLINK_THRESHOLDS, FlinkRaw, verdict

from tests.test_flink_collect import _healthy_raw  # 复用健康 raw 构造


def _check(raw=None, **kwargs):
    kwargs.setdefault("now", None)
    return verdict(raw or _healthy_raw(), **kwargs)


# ---- 默认值派生（两处来源、默认值相同） ----------------------------------------


def test_alert_defaults_derived_from_display_thresholds():
    """告警侧默认值与展示定级**同源派生**——改展示定级时这里自动跟随。"""
    assert rules_dao.DEFAULT_THRESHOLDS["flink_lag_seconds"] == (
        DEFAULT_FLINK_THRESHOLDS["flink_lag_seconds"]
    )
    assert rules_dao.DEFAULT_THRESHOLDS["flink_binlog_days_left"] == {"warning": 1.0, "critical": 0.25}
    # 上限逐项登记：默认 100 会把秒数/天数档位卡死（8.4 适配踩过的坑）
    assert rules_dao.max_threshold("flink_lag_seconds") == 86400.0
    assert rules_dao.max_threshold("flink_binlog_days_left") == 30.0


# ---- 纯阈值指标 ----------------------------------------------------------------


def _results(**numeric_extra):
    raw = _healthy_raw(**numeric_extra)
    return [("订单库→Doris", _check(raw), raw)]


def test_lag_over_threshold_triggers(server_project, server_conn):
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug, _results(lag_seconds=700.0),
    )
    lag = [t for t in triggers if t.metric == "flink_lag_seconds"]
    assert lag and lag[0].level == "critical"
    assert lag[0].ip == "订单库→Doris"  # 对象标识 = 链路名（设计 §8）


def test_project_override_changes_alert_but_not_card(server_project, server_conn):
    """项目把两档都上调 → 700s 不再告警；卡片定级不受影响（§12.3 第 11 项）。"""
    rules_dao.set_rule(
        all_scope(), server_conn, server_project.slug, "flink_lag_seconds",
        threshold=10000.0, level="critical",
    )
    rules_dao.set_rule(
        all_scope(), server_conn, server_project.slug, "flink_lag_seconds",
        threshold=9000.0, level="warning",
    )
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug, _results(lag_seconds=700.0),
    )
    assert [t for t in triggers if t.metric == "flink_lag_seconds"] == []


def test_binlog_margin_is_lower_is_worse(server_project, server_conn):
    """余量 0.2 天：低于 critical 0.25 → critical；余量充足不触发。"""
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug, _results(binlog_days_left=0.2),
    )
    margin = [t for t in triggers if t.metric == "flink_binlog_days_left"]
    assert margin and margin[0].level == "critical"

    triggers_ok = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug, _results(binlog_days_left=7.0),
    )
    assert [t for t in triggers_ok if t.metric == "flink_binlog_days_left"] == []


def test_backpressure_and_gc_and_shared_storage(server_project, server_conn):
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug,
        _results(backpressure_ms_per_sec=950.0, gc_time_ms_per_sec=250.0,
                 shared_storage_used_pct=85.0),
    )
    by_metric = {t.metric: t.level for t in triggers}
    assert by_metric.get("flink_backpressure_ms_per_sec") == "critical"
    assert by_metric.get("flink_gc_time_ms_per_sec") == "warning"  # 200-500 之间是黄
    assert by_metric.get("flink_shared_storage_used_pct") == "critical"


def test_snapshot_stage_skips_lag(server_project, server_conn):
    """全量阶段 lag 天然巨大：跳过 lag 判定（§6.1 误报抑制）。"""
    raw = _healthy_raw(lag_seconds=60000.0)
    raw = type(raw)(  # FlinkRaw 冻结但 flags 要带上 snapshot
        link_id=raw.link_id, numeric=raw.numeric, metrics=raw.metrics,
        messages=raw.messages, flags=frozenset({"snapshot"}),
        elapsed_ms=raw.elapsed_ms,
    )
    check = verdict(raw)
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug,
        [("订单库→Doris", check, raw)],
    )
    assert [t for t in triggers if t.metric == "flink_lag_seconds"] == []


# ---- verdict 红色预警 / 黄标直发 -------------------------------------------------


def test_verdict_alerts_become_critical_triggers(server_project, server_conn):
    """重启预算告罄（fixed-delay attempts=3、numRestarts=2）→ verdict 红色预警 → critical。"""
    raw = _healthy_raw(restarts_total=2.0)
    check = verdict(raw)
    assert check.alerts  # verdict 已判红
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug,
        [("订单库→Doris", check, raw)],
    )
    budget = [t for t in triggers if t.metric == "restart_budget"]
    assert budget and budget[0].level == "critical"
    # 邮件文案用中文名（ITEM_LABELS），不是裸 key
    from iims_server.flink_verdict import ITEM_LABELS
    assert ITEM_LABELS["restart_budget"].startswith("重启预算")


def test_failed_link_skipped_entirely(server_project, server_conn):
    """已判 fail 的链路整体跳过——轮次异常通知负责，双发是噪声（模块头注释分工）。"""
    raw = _healthy_raw(job_running=0.0, lag_seconds=700.0)
    check = verdict(raw)
    assert check.verdict == "fail"
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug,
        [("订单库→Doris", check, raw)],
    )
    assert triggers == []


def test_no_duplicate_between_threshold_and_alert_items(server_project, server_conn):
    """lag 已按项目规则触发 → verdict 的同名黄标不再重复产一条。"""
    raw = _healthy_raw(lag_seconds=120.0)  # 60-600 之间：规则黄 + verdict 黄
    check = verdict(raw)
    triggers = alert_engine.check_flink_alerts(
        all_scope(), server_conn, server_project.slug,
        [("订单库→Doris", check, raw)],
    )
    items = [t for t in triggers if "lag" in t.metric]
    assert len(items) == 1  # 只有一条（flink_lag_seconds warning）


# ---- 轮次流水线汇总 --------------------------------------------------------------


def test_process_alerts_for_run_counts_flink_objects(server_project, server_conn):
    hosts = {"hosts": []}
    result = alert_engine.process_alerts_for_run(
        server_conn, server_project.slug, 1, hosts, db_report=None,
        flink_results=_results(lag_seconds=700.0),
    )
    assert result["checked"] == 1  # 1 条链路
    assert result["triggered"] >= 1
    rows = server_conn.execute(
        "SELECT * FROM alert_records WHERE scope = ?", (server_project.slug,)
    ).fetchall()
    assert rows, "Flink 触发的告警必须落 alert_records"


# ---- 抑制窗口（复用既有 is_suppressed 机制） --------------------------------------


def test_suppression_window_reuses_alert_records(server_project, server_conn, monkeypatch):
    """同一 (链路, 指标, 级别) 在抑制窗口内第二轮只记不发。"""
    import contextlib

    sent: list[str] = []

    class FakeOutcome:
        sent = True
        reason = ""

    def fake_email(*args, **kwargs):
        sent.append(kwargs.get("metric_name", ""))
        return FakeOutcome()

    monkeypatch.setattr(alert_engine.email_notify, "send_threshold_alert_email", fake_email)

    def run_once():
        return alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, 1, {"hosts": []}, db_report=None,
            flink_results=_results(lag_seconds=700.0),
        )

    first = run_once()
    assert first["notified"] >= 1
    second = run_once()
    assert second["suppressed"] >= 1, "第二轮同问题必须被抑制"
