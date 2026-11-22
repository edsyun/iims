# tests/test_cert_alerts.py
"""HTTPS 证书剩余天数进告警引擎（2026-11-13 证书告警设计；AGENTS §4 第 4 条已挂号）。

覆盖：默认档登记与 CERT_WARN_DAYS 单一来源等值守卫、lower-is-worse 方向、
同指标只报最高级、外科式跳过（过期∧fail 跳过 / 其它原因 fail 照常）、
证书取不到不检测、轮次流水线计数与落库、抑制窗口、邮件数值文案（含负值）、
时序 http_target 记录。全部离线（假 TargetCheck + monkeypatch 邮件）。
"""

from __future__ import annotations

import pytest

from iims_server.core.config import CERT_WARN_DAYS
from iims_server.core.models import Target, TargetCheck
from iims_server import alert_engine, timeseries
from iims_server.dao import alert_rules as rules_dao
from iims_server.dao.scope import all_scope


def _target(name: str = "门户") -> Target:
    return Target(name=name, url="https://portal.example.com")


def _check(
    days_left: float | None,
    *,
    verdict: str = "ok",
    expired: bool = False,
    name: str = "门户",
) -> TargetCheck:
    return TargetCheck(
        target=_target(name),
        verdict=verdict,
        cert_days_left=days_left,
        cert_expired=expired,
    )


# ---- 默认档登记与单一来源 --------------------------------------------------------


def test_default_thresholds_registered():
    assert rules_dao.DEFAULT_THRESHOLDS["cert_days_left"] == {
        "warning": 30.0,
        "critical": float(CERT_WARN_DAYS),
    }


def test_critical_derives_from_cert_warn_days():
    """写死字面量的回归守卫：改 CERT_WARN_DAYS 时告警 critical 必须跟随，
    否则报告黄标线与告警红线就漂成了两份 7。"""
    assert rules_dao.DEFAULT_THRESHOLDS["cert_days_left"]["critical"] == float(CERT_WARN_DAYS)
    assert rules_dao.max_threshold("cert_days_left") == 3650.0


def test_label_registered():
    assert rules_dao.METRIC_LABELS["cert_days_left"].startswith("证书剩余天数")


# ---- 检测函数（lower-is-worse / 外科式跳过） --------------------------------------


def test_far_future_no_alert(server_project, server_conn):
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug, [_check(45.0)],
    )
    assert triggers == []


def test_warning_at_20_days(server_project, server_conn):
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug, [_check(20.0)],
    )
    assert len(triggers) == 1
    trigger = triggers[0]
    assert (trigger.metric, trigger.level, trigger.ip) == ("cert_days_left", "warning", "门户")
    assert trigger.threshold == 30.0


def test_critical_at_5_days_only_highest(server_project, server_conn):
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug, [_check(5.0)],
    )
    assert len(triggers) == 1
    assert triggers[0].level == "critical"
    assert triggers[0].threshold == float(CERT_WARN_DAYS)


def test_expired_critical_in_link_mode(server_project, server_conn):
    """链路通模式：过期不改 verdict（verdict 仍 ok）→ 本告警是唯一主动信号。"""
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug,
        [_check(-3.0, verdict="ok", expired=True)],
    )
    assert len(triggers) == 1
    assert triggers[0].level == "critical"
    assert triggers[0].value == -3.0


def test_expired_fail_skipped(server_project, server_conn):
    """非链路模式：过期本身置 fail → 跳过（轮次异常通知负责该现象，不双发 F-01）。"""
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug,
        [_check(-3.0, verdict="fail", expired=True)],
    )
    assert triggers == []


def test_fail_for_other_reason_still_alerts(server_project, server_conn):
    """外科式跳过的另一半：HTTP 500 等非证书原因 fail，证书临期照常告警
    （故障与临期是两个现象）。"""
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug,
        [_check(20.0, verdict="fail")],
    )
    assert [t.level for t in triggers] == ["warning"]


def test_missing_cert_skipped(server_project, server_conn):
    """证书取不到（None）不检测——拿不到的指标不冒充（AGENTS §4 第 3 条）。"""
    assert alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug, [_check(None)],
    ) == []


def test_targets_are_independent(server_project, server_conn):
    """多目标互不吞：对象标识（ip 列）= 目标名，抑制键不互吞。"""
    checks = [_check(20.0, name="A 目标"), _check(5.0, name="B 目标")]
    triggers = alert_engine.check_http_cert_alerts(
        all_scope(), server_conn, server_project.slug, checks,
    )
    assert {(t.ip, t.level) for t in triggers} == {
        ("A 目标", "warning"), ("B 目标", "critical"),
    }


# ---- 邮件文案 --------------------------------------------------------------------


def test_format_alert_value_days_and_expired():
    assert alert_engine._format_alert_value("cert_days_left", 20.0) == "20.0 天"
    assert alert_engine._format_alert_value("cert_days_left", -3.0) == "已过期 3 天"


# ---- 轮次流水线 ------------------------------------------------------------------


class _FakeOutcome:
    sent = True
    reason = ""


def test_pipeline_counts_and_persists(server_project, server_conn, monkeypatch):
    monkeypatch.setattr(
        alert_engine.email_notify, "send_threshold_alert_email",
        lambda *args, **kwargs: _FakeOutcome(),
    )
    result = alert_engine.process_alerts_for_run(
        server_conn, server_project.slug, 1, {"hosts": []}, db_report=None,
        http_results=[_check(5.0)],
    )
    assert result["checked"] == 1
    assert result["notified"] == 1
    rows = server_conn.execute(
        "SELECT ip, metric, level, notified FROM alert_records WHERE scope = ?",
        (server_project.slug,),
    ).fetchall()
    assert [(r["ip"], r["metric"], r["level"]) for r in rows] == [
        ("门户", "cert_days_left", "critical"),
    ]


def test_suppression_second_run(server_project, server_conn, monkeypatch):
    """同一（目标, 指标, 级别）12h 抑制窗口内第二轮只记不发（复用既有流水线）。"""
    monkeypatch.setattr(
        alert_engine.email_notify, "send_threshold_alert_email",
        lambda *args, **kwargs: _FakeOutcome(),
    )

    def run_once():
        return alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, 1, {"hosts": []}, db_report=None,
            http_results=[_check(5.0)],
        )

    first = run_once()
    assert first["notified"] == 1
    second = run_once()
    assert second["suppressed"] == 1
    assert second["notified"] == 0


# ---- 时序（scope='http_target'）---------------------------------------------------


def test_timeseries_written_via_pipeline(server_conn, server_project):
    written = timeseries.collect_and_store_timeseries(
        server_conn, server_project.slug, hosts=None, db_report=None,
        http_results=[_check(12.0), _check(None, name="无证书目标")],
    )
    assert written == 1  # 证书取不到的目标不写
    row = server_conn.execute(
        "SELECT scope, scope_id, metric_name, metric_value FROM metric_timeseries "
        "WHERE project_id = ?",
        (server_project.slug,),
    ).fetchone()
    assert (row["scope"], row["scope_id"], row["metric_name"]) == (
        "http_target", "门户", "cert_days_left",
    )
    assert row["metric_value"] == 12.0
