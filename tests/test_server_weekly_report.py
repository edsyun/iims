# tests/test_server_weekly_report.py
"""周巡检报告：装配口径 + 渲染 + 下载口。

分三块钉：
1. **取数口径**（`weekly_peaks` 取峰值且并列取最早、`weekly_latest` 取最新、窗口左闭右开）；
2. **装配口径**（窗口归一到周一、未采集=未知、摘要计数、风险与处置行）；
3. **渲染**（读回校验单元格值与样板行样式、0 主机说明行、模板缺失时的中文错误）。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
# ⚠️ **不要**在这里 `importorskip("openpyxl")`：openpyxl 是后续任务才加的依赖，模块级 skip 会让
# 本文件里**取数与装配**的用例一起被跳过（命令看起来全绿，其实一条没跑）。渲染用例自己在用例内 skip。

from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.models import now_text  # noqa: E402

_IP_A = "10.0.0.1"
_IP_B = "10.0.0.2"
_MONDAY = date(2026, 9, 7)


def _window(monday: date = _MONDAY) -> tuple[str, str]:
    """测试用的窗口：周一 00:00 → 下周一 00:00（左闭右开），与实现同口径。"""
    start = datetime.combine(monday, time.min).astimezone()
    return now_text(start), now_text(start + timedelta(days=7))


def _insert(conn, slug, ip, metrics, when):  # noqa: ANN001, ANN202
    host_dao.insert_metrics(all_scope(), conn, slug, ip, metrics, now=when)


def test_weekly_peaks_takes_the_max_and_ignores_outside_the_window(server_conn, server_project):
    slug = server_project.slug
    base = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("disk_usage", 82.0, None)], base)
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], base + timedelta(hours=1))
    _insert(server_conn, slug, _IP_A, [("disk_usage", 95.0, None)], base + timedelta(days=7))

    peaks = host_dao.weekly_peaks(all_scope(), server_conn, slug, "disk_usage", start, end)

    assert peaks[_IP_A].value == 88.0


def test_weekly_peaks_breaks_ties_with_the_earliest_moment(server_conn, server_project):
    """并列取**最早**那次：同一份数据渲染两次必须一致（报告重建的逐字节一致依赖它）。"""
    slug = server_project.slug
    first = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], first + timedelta(hours=3))
    _insert(server_conn, slug, _IP_A, [("disk_usage", 88.0, None)], first)

    peaks = host_dao.weekly_peaks(all_scope(), server_conn, slug, "disk_usage", start, end)

    assert peaks[_IP_A].collected_at == now_text(first)


def test_weekly_peaks_omits_hosts_without_data(server_conn, server_project):
    """窗口内没数据的主机**不出现在返回值里**——"这周没数据"由装配层按主机清单补行，
    不能靠"字典里恰好没有"隐式表达。"""
    start, end = _window()
    peaks = host_dao.weekly_peaks(all_scope(), server_conn, server_project.slug, "disk_usage", start, end)
    assert peaks == {}


def test_weekly_latest_takes_the_newest_per_host_and_metric(server_conn, server_project):
    slug = server_project.slug
    base = datetime(2026, 9, 7, 9, 0)
    start, end = _window()
    _insert(server_conn, slug, _IP_A, [("system_type", None, "Ubuntu22")], base)
    _insert(server_conn, slug, _IP_A, [("system_type", None, "Ubuntu24")], base + timedelta(days=1))
    _insert(server_conn, slug, _IP_A, [("cpu_cores", 8.0, None)], base + timedelta(days=2))
    _insert(server_conn, slug, _IP_B, [("cpu_cores", 4.0, None)], base + timedelta(days=3))

    latest = host_dao.weekly_latest(
        all_scope(), server_conn, slug, ("system_type", "cpu_cores"), start, end
    )

    assert latest[_IP_A]["system_type"].text_value == "Ubuntu24"
    assert latest[_IP_A]["cpu_cores"].value == 8.0
    assert latest[_IP_B]["cpu_cores"].value == 4.0


def test_weekly_latest_with_no_metrics_asked_returns_empty(server_conn, server_project):
    start, end = _window()
    assert host_dao.weekly_latest(all_scope(), server_conn, server_project.slug, (), start, end) == {}


def test_default_window_is_the_previous_full_calendar_week():
    from iims_server.weekly_report import resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))   # 周五
    assert window.monday == date(2026, 9, 7)
    assert window.label == "2026-09-07 ~ 2026-09-13"
    start = datetime.fromisoformat(window.start)
    # 时区无关的断言：本地 00:00 起、整 7 天、带偏移（不写死 +08:00，否则换台机器就红）
    assert (start.date(), start.hour, start.minute) == (date(2026, 9, 7), 0, 0)
    assert start.utcoffset() is not None
    assert datetime.fromisoformat(window.end) - start == timedelta(days=7)


def test_monday_itself_still_looks_at_the_previous_week():
    """周一导出的是**上一个完整周**，不是"本周至今"（否则周一早上导出来几乎是空的）。"""
    from iims_server.weekly_report import resolve_week

    assert resolve_week(None, now=datetime(2026, 9, 14, 8, 0)).monday == date(2026, 9, 7)


def test_week_parameter_picks_the_week_containing_that_day():
    from iims_server.weekly_report import resolve_week

    assert resolve_week("2026-09-13", now=datetime(2026, 9, 18, 10, 0)).monday == date(2026, 9, 7)   # 周日
    assert resolve_week("2026-09-14", now=datetime(2026, 9, 18, 10, 0)).monday == date(2026, 9, 14)  # 周一
    assert resolve_week("2026-08-31", now=datetime(2026, 9, 18, 10, 0)).label == "2026-08-31 ~ 2026-09-06"


def test_bad_week_parameter_falls_back_instead_of_422():
    """参数写坏 → 回落默认周，**不 422**（给浏览器看的下载口，收口优于框架报错）。"""
    from iims_server.weekly_report import resolve_week

    now = datetime(2026, 9, 18, 10, 0)
    for bad in ("", "  ", "上周", "2026-13-01", "2026-09-07T00:00:00"):
        assert resolve_week(bad, now=now).monday == date(2026, 9, 7), bad


def _make_host(conn, slug, ip, *, capacity, disk=None, memory=None, extra=()):  # noqa: ANN001, ANN202
    """在窗口内给一台主机写一轮指标（`_MONDAY` 那周的周二）。"""
    when = datetime(2026, 9, 8, 9, 0)
    metrics = [("disk_capacity_tb", capacity, None)]
    if disk is not None:
        metrics.append(("disk_usage", disk, None))
    if memory is not None:
        metrics.append(("memory_usage", memory, None))
    _insert(conn, slug, ip, metrics + list(extra), when)


def _build(conn, project):
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    return build_weekly_report(all_scope(), conn, project, window=window)


def test_detail_rows_carry_peaks_and_the_tiered_threshold(server_conn, server_project):
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=82.0, memory=76.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=82.0, memory=10.0)

    report = _build(server_conn, server_project)
    rows = {row["ip"]: row for row in report.hosts}

    assert rows[_IP_A]["disk_warn_percent"] == 80
    assert rows[_IP_B]["disk_warn_percent"] == 85
    assert rows[_IP_A]["risk"] == "高"        # <1T 82% ≥ 80
    assert rows[_IP_B]["risk"] == "中"        # >1T 82% 只是警戒档
    assert rows[_IP_B]["verdict"].kind == "watch"
    assert rows[_IP_A]["memory_usage"] == 76.0


def test_host_without_data_in_the_window_still_gets_a_row(server_conn, server_project):
    """窗口内没采到 ⇒ 仍出行、风险等级「未知」、建议写未采集（模板的"低"+资源正常是敷衍）。"""
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "应用服务器", "腾讯云", "")

    report = _build(server_conn, server_project)
    row = report.hosts[0]

    assert row["ip"] == _IP_A
    assert row["risk"] == "未知"
    assert row["verdict"].kind == "unknown"
    assert "未采集" in row["suggestion"]
    assert row["memory_usage"] is None


def test_disabled_hosts_are_not_in_the_report(server_conn, server_project):
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "应用服务器", "腾讯云", "")
    host_dao.set_enabled_many(all_scope(), server_conn, slug, [_IP_A], enabled=False)

    assert _build(server_conn, server_project).hosts == []


def test_assets_overview_counts_by_type_and_environment(server_conn, server_project):
    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "数据库服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_B, "应用服务器", "自建机房", "")

    report = _build(server_conn, server_project)

    assert report.assets["total"] == 2
    assert report.assets["by_type"] == {"数据库服务器": 1, "应用服务器": 1}
    assert report.assets["by_environment"] == {"腾讯云": 1, "自建机房": 1}


def test_anomaly_summary_counts_and_examples(server_conn, server_project):
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=86.0, extra=[("autostart_missing", None, "redis.service")])

    report = _build(server_conn, server_project)
    rows = {row["key"]: row for row in report.anomalies}

    assert rows["disk_small"]["count"] == 1
    assert _IP_A in rows["disk_small"]["examples"]
    assert rows["disk_large"]["count"] == 1
    assert rows["autostart"]["count"] == 1
    assert rows["memory"]["count"] == 0
    assert rows["memory"]["risk"] == "—"


def test_conclusion_says_so_when_nothing_was_collected(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, _IP_A, "应用服务器", "腾讯云", "")

    report = _build(server_conn, server_project)

    assert "没有采集到任何指标" in report.conclusion


def test_risks_are_derived_from_data_only(server_conn, server_project):
    """只放**推得出来**的风险行；人工背景说明（如"阈值口径变更"）不生成。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=86.0, extra=[("autostart_missing", None, "redis.service")])

    risks = _build(server_conn, server_project).risks
    items = [risk["item"] for risk in risks]

    assert any("≥ 80%（≤1T）" in item for item in items)
    assert any("自启" in item for item in items)
    assert all(risk["priority"] in ("P0", "P1", "P2") for risk in risks)
    assert all(risk["action"] for risk in risks)


def test_risks_mention_hosts_without_data(server_conn, server_project):
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, _IP_A, "应用服务器", "腾讯云", "")

    risks = _build(server_conn, server_project).risks

    assert any("未采集" in risk["item"] for risk in risks)


def test_followups_expand_risks_per_host_with_blank_owner_and_status(server_conn, server_project):
    """处置跟踪表：**只**自动填「主机/IP」与「处置事项」，日期/负责人/状态留空给人填。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)
    _make_host(server_conn, slug, _IP_B, capacity=0.5, disk=90.0)

    followups = _build(server_conn, server_project).followups

    assert followups, "两条磁盘告警至少各生成一行"
    assert {row["ip"] for row in followups} >= {_IP_A, _IP_B}
    for row in followups:
        assert row["item"]
        assert row["start"] == "" and row["end"] == "" and row["owner"] == "" and row["status"] == ""
