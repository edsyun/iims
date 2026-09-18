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
