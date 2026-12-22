# tests/test_server_weekly_report.py
"""周巡检报告：装配口径 + 渲染 + 下载口。

分三块钉：
1. **取数口径**（`weekly_peaks` 取峰值且并列取最早、`weekly_latest` 取最新、窗口左闭右开）；
2. **装配口径**（窗口归一到周一、未采集=未知、摘要计数、风险与处置行）；
3. **渲染**（读回校验单元格值与样板行样式、0 主机说明行、模板缺失时的中文错误）。
"""

from __future__ import annotations

import json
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


def test_inode_is_tracked_so_the_weekly_risk_matches_the_pages(server_conn, server_project):
    """只采到 inode 的主机，周报风险等级必须与 host_verdict 一致（不再给"低"）。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, extra=[("inode_usage", 95.0, None)])

    row = _build(server_conn, server_project).hosts[0]

    assert row["verdict"].kind == "watch"
    assert row["risk"] == "中"
    assert "inode" in row["suggestion"]


def test_a_partially_collected_host_is_not_reported_as_never_collected(server_conn, server_project):
    """只采到一个"不参与容量判定"的指标（cpu_usage）也**不算**未采集。"""
    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, extra=[("cpu_usage", 12.0, None)])

    row = _build(server_conn, server_project).hosts[0]

    assert row["collected"] is True
    assert row["risk"] == "低"


def test_only_a_non_capacity_metric_still_counts_as_collected(server_conn, server_project):
    """真正的边界：窗口里**只有** cpu_usage（连容量都没有）⇒ 仍算已采集。

    上一条会因为 `_make_host` 总会写 `disk_capacity_tb`（旧清单里就有它）而不够锋利——
    这条不写任何容量指标，正是 `collected = bool(summary)` 曾经误报「未采集/未知」的形态。
    """
    _insert(server_conn, server_project.slug, _IP_A, [("cpu_usage", 12.0, None)], datetime(2026, 9, 8, 9, 0))

    row = _build(server_conn, server_project).hosts[0]

    assert row["collected"] is True
    assert row["risk"] == "低"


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

    assert any("≥ 80%（≤1T 或容量未知）" in item for item in items)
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


def test_followups_label_a_risk_without_hosts_explicitly(server_conn, server_project):
    """「分区行无法解析」没有具体主机 ⇒ IP 列写「（全项目）」，**不留空白**让人以为漏填。"""
    slug = server_project.slug
    _make_host(
        server_conn,
        slug,
        _IP_A,
        capacity=0.5,
        extra=[("over_80_partitions", None, "/dev/sda1 100G 50G 50G /")],
    )

    report = _build(server_conn, server_project)
    rows = [row for row in report.followups if row["item"] == "分区行无法解析"]

    assert report.malformed_partition_lines == 1
    assert rows, "畸形的 df 行必须生成一条处置事项"
    assert all(row["ip"] == "（全项目）" for row in rows)


_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_template_shape_is_one_sample_row_per_table():
    """模板必须是**清理过**的派生版：每张动态表恰好一行、且样板行是空的。

    这条守卫是"清理脚本跑没跑/跑对没有"的唯一自动判据。

    ⚠️ 渲染类用例的 `importorskip("openpyxl")` **放在用例内部**（不要提到模块级）：
    模块级会让本文件里**取数与装配**的用例一起被跳过。
    """
    pytest.importorskip("openpyxl")
    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import TEMPLATE_PATH

    sheet = load_workbook(TEMPLATE_PATH)["巡检详情"]
    assert sheet.max_row == 3, f"巡检详情应当只剩 标题+表头+样板 三行，实际 {sheet.max_row}"
    assert sheet["A3"].value is None and sheet["B3"].value is None
    summary = load_workbook(TEMPLATE_PATH)["报告摘要"]
    # 注意顺序是**字符串排序**的结果（不是行号顺序）：'F10:H10' < 'F9:H9'。
    assert sorted(str(m) for m in summary.merged_cells.ranges) == [
        "A12:H12", "A13:H13", "A1:H1", "A2:H2", "A4:H4", "A8:H8",
        "C5:H5", "C6:H6", "F10:H10", "F9:H9",
    ]


def _style_key(cell):  # noqa: ANN001, ANN202
    return (
        cell.font.name,
        cell.font.bold,
        cell.border.bottom.style,
        cell.border.top.style,
        cell.alignment.horizontal,
    )


def test_render_weekly_workbook_fills_values_and_clones_the_sample_style(
    server_conn, server_project
):
    pytest.importorskip("openpyxl")
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    slug = server_project.slug
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0, memory=85.0)
    _make_host(server_conn, slug, _IP_B, capacity=2.0, disk=82.0, memory=10.0)

    report = _build(server_conn, server_project)
    book = load_workbook(BytesIO(render_weekly_workbook(report)))

    assert book.sheetnames == ["报告摘要", "巡检详情", "风险预判与建议", "本周处置跟踪"]
    detail = book["巡检详情"]
    # 16 列新布局（D1 修正后）：A 序号 / B 类型 / C IP / D 环境 / E 系统 / F 部署应用
    #                       / G CPU(核) / H RAM / I DISK / J CPU 负载
    #                       / K 内存使用率 / L 磁盘使用率 / M >80%分区
    #                       / N 磁盘阈值 / O 风险等级 / P 本周建议
    assert detail["A3"].value == 1 and detail["C3"].value == _IP_A
    # 类型列（B）：_make_host 走 insert_metrics 自动补的资产行默认 type='未知'
    assert detail["B3"].value == "未知"
    # CPU 负载列（J）：未采集 loadavg_5 / loadavg_15 ⇒ 整格给「未采集」
    assert detail["J3"].value == "未采集"
    # 「磁盘阈值」列（N）带百分号的**文本**（模板样板值就是 '85%'）
    assert detail["N3"].value == "80%" and detail["O3"].value == "高"
    assert detail["C4"].value == _IP_B and detail["N4"].value == "85%" and detail["O4"].value == "中"
    assert "内存告警" in detail["P3"].value
    # 克隆行的样式必须与样板行一致（否则新行是白底无边框）
    assert _style_key(detail.cell(row=3, column=3)) == _style_key(detail.cell(row=4, column=3))
    assert _style_key(detail.cell(row=3, column=16)) == _style_key(detail.cell(row=4, column=16))


def test_render_weekly_workbook_notes_an_empty_project(server_conn, server_project):
    pytest.importorskip("openpyxl")
    """0 台已启用主机 ⇒ 详情表插一行灰字说明，不留一片空白让人猜。"""
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    book = load_workbook(BytesIO(render_weekly_workbook(_build(server_conn, server_project))))
    detail = book["巡检详情"]
    assert detail.max_row == 3
    assert "没有已启用的主机" in str(detail["B3"].value)


def test_put_escapes_formula_like_strings():
    """单元格文本以 = + - @ 开头时加 ' 前缀（公式注入防护，Issue #6 A4）。

    数值与普通文本原样：负数的 ``-`` 是数字字面量的一部分，不受影响。
    """
    pytest.importorskip("openpyxl")
    from openpyxl import Workbook

    from iims_server.reporter.xlsx_weekly import _put

    sheet = Workbook().active
    _put(sheet, 1, 1, "=cmd|'/C calc'!A1")
    _put(sheet, 2, 1, "+1+cmd")
    _put(sheet, 3, 1, "-2-3")
    _put(sheet, 4, 1, "@SUM(A1:A9)")
    _put(sheet, 5, 1, "普通文本")
    _put(sheet, 6, 1, "")
    _put(sheet, 7, 1, None)
    _put(sheet, 8, 1, 12345)
    _put(sheet, 9, 1, -0.5)

    assert sheet["A1"].value == "'=cmd|'/C calc'!A1"
    assert sheet["A2"].value == "'+1+cmd"
    assert sheet["A3"].value == "'-2-3"
    assert sheet["A4"].value == "'@SUM(A1:A9)"
    assert sheet["A5"].value == "普通文本"
    assert sheet["A6"].value == ""
    assert sheet["A7"].value == ""
    assert sheet["A8"].value == 12345
    assert sheet["A9"].value == -0.5


def test_render_weekly_workbook_escapes_formula_like_notes(server_conn, server_project):
    """端到端：处置跟踪表里的 "=cmd" 之类的 notes 值写出后以 ' 前缀呈现。"""
    pytest.importorskip("openpyxl")
    import dataclasses
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    report = _build(server_conn, server_project)
    report = dataclasses.replace(
        report,
        followups=[
            {
                "ip": "10.0.0.9",
                "item": '=cmd|\' /C calc\'!A1',
                "start": "",
                "end": "",
                "owner": "=alice",
                "status": "",
            }
        ],
    )

    book = load_workbook(BytesIO(render_weekly_workbook(report)))
    followups = book["本周处置跟踪"]
    assert followups["C3"].value == "'=cmd|' /C calc'!A1"
    assert followups["F3"].value == "'=alice"


def test_summary_tables_shift_with_the_asset_row_count(server_conn, server_project):
    """资产总览行数变化时，异常表与结论必须整体下移，**不许与资产表重叠**。

    回归：`_fill_summary` 曾把异常表锚点写死，资产行一多就与资产表重叠、表头下没有数据。
    这里用 2 种 type + 2 种 environment ⇒ 资产行 = 1(总数) + 2(type) + 2(环境) = 5 行。
    """
    import pytest

    pytest.importorskip("openpyxl")
    from io import BytesIO

    from openpyxl import load_workbook

    from iims_server.reporter.xlsx_weekly import render_weekly_workbook

    slug = server_project.slug
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_A, "数据库服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, slug, _IP_B, "应用服务器", "自建机房", "")
    _make_host(server_conn, slug, _IP_A, capacity=0.5, disk=86.0)

    report = _build(server_conn, server_project)
    assert len(report.assets["by_type"]) == 2 and len(report.assets["by_environment"]) == 2

    sheet = load_workbook(BytesIO(render_weekly_workbook(report)))["报告摘要"]
    delta = 5 - 1                              # 资产表实际行数(5) - 1 = 插入的行数
    anomaly_delta = len(report.anomalies) - 1  # 异常表固定 5 行 ⇒ 又下移 4 行
    # 异常表块整体跟着资产表下移（模板里标题=8、表头=9）
    assert sheet.cell(row=8 + delta, column=1).value == "二、本周巡检异常汇总"
    assert sheet.cell(row=9 + delta, column=1).value == "指标"          # 异常表头
    # 结论还要再让开异常表自己插出来的行（模板里标题=12）
    assert sheet.cell(row=12 + delta + anomaly_delta, column=1).value == "三、本周总体结论"
    # 资产表与异常表不许重叠：资产最后一行(6+delta)有内容，紧接着是空行
    assert sheet.cell(row=6 + delta, column=1).value                    # 资产末行有内容
    assert sheet.cell(row=6 + delta + 1, column=1).value is None        # 紧接着是空行


def test_render_weekly_workbook_reports_a_missing_template(monkeypatch, tmp_path, server_conn, server_project):
    pytest.importorskip("openpyxl")
    from iims_server.reporter import xlsx_weekly

    monkeypatch.setattr(xlsx_weekly, "TEMPLATE_PATH", tmp_path / "nope.xlsx")
    with pytest.raises(xlsx_weekly.WeeklyReportUnavailable) as excinfo:
        xlsx_weekly.render_weekly_workbook(_build(server_conn, server_project))
    assert "模板缺失" in str(excinfo.value)


def _login_admin(login) -> None:  # noqa: ANN001
    """超管登录。

    `login` 夹具的真实签名是 `(username, password)`——**不要**把 `server_admin` 那个
    `(User, password)` 元组展开（`User` 不是用户名字符串）。这里**不断言**返回值状态码，
    与 `tests/test_server_web_monitoring.py` 的 `_login` 助手保持一致（登录成功与否由后续断言体现）。

    ⚠️ `server_admin` 夹具仍然是**必须**的：是它（而不是这个助手）在库里建出 root——
    漏写进用例参数就会"登录失败但后续断言只看到登录页"（Task 8 实测踩到：返回 200 的
    `text/html` 登录页，而不是 xlsx）。
    """
    login("root", "RootSecret123")


def test_weekly_report_route_downloads_xlsx(
    server_client, server_admin, server_project, login
):
    _login_admin(login)

    response = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith(_XLSX_MIME)
    assert response.content[:2] == b"PK", "响应不是 zip/xlsx"
    disposition = response.headers["content-disposition"]
    assert ".xlsx" in disposition and "filename*=UTF-8''" in disposition


def test_weekly_report_route_records_the_window_in_the_audit(
    server_client, server_admin, server_conn, server_project, login
):
    _login_admin(login)
    server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report?week=2026-09-09")

    row = server_conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = 'download_weekly_report'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()

    assert row is not None, "下载周报没有写审计"
    detail = json.loads(row["detail_json"])
    assert detail["week"].startswith("2026-09-07"), detail
    assert "hosts" in detail
    assert "10.0.0" not in row["detail_json"], "审计里不该出现 IP 明细"


def test_weekly_report_route_needs_a_project_role(
    server_client, server_project, server_user, login
):
    """看不见这个项目的人拿到 **404**（与其它项目页同口径，不是 403）。"""
    login("alice", "Secret123456")     # server_user 夹具建的就是 alice / Secret123456
    response = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report")
    assert response.status_code == 404


def test_monitoring_page_has_the_weekly_export_form(
    server_client, server_admin, server_project, login
):
    _login_admin(login)
    page = server_client.get(f"/projects/{server_project.slug}/monitoring")
    assert f'action="/projects/{server_project.slug}/monitoring/weekly-report"' in page.text
    # Task 5 起表单有两个提交按钮（都靠 `formaction` 改写提交地址）：预览周报 / 下载 Excel。
    assert "预览周报" in page.text
    assert "下载 Excel" in page.text


def test_weekly_report_route_reports_a_missing_template_as_a_chinese_error(
    server_client, server_project, server_admin, login, monkeypatch
):
    """模板缺失（打包漏了 package-data）⇒ **500 + 中文原因**，绝不 200 一个坏文件。"""
    from iims_server.reporter import xlsx_weekly

    _login_admin(login)
    monkeypatch.setattr(xlsx_weekly, "TEMPLATE_PATH", xlsx_weekly.TEMPLATE_PATH.parent / "nope.xlsx")

    response = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report")

    assert response.status_code == 500
    assert "模板缺失" in response.text
