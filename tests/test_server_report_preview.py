# tests/test_server_report_preview.py
"""四类报告的管理端预览：内容服务的 inline 形态、四个预览页、xlsx→表格转换、审计不重不漏。

分四块钉：
1. **转换契约**（`workbook_to_sheets`：合并区 → rowspan/colspan、表头数据驱动、空行不渲染）；
2. **内容服务**（`?inline=1` → inline + CSP；不带参数 → 逐字仍是 attachment）；
3. **预览页**（四个页面 200、外壳正确、iframe 必须带 sandbox）；
4. **审计与权限**（预览写 preview_*、下载写 download_*、两者不同时出现；越权 404）。
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.models import now_text  # noqa: E402

#: 造出来的报告正文里的稳定标记：用它证明"预览拿到的就是那份报告"。
MARK = "PREVIEW-MARK-42"


def _write_report_file(slug: str, name: str, text: str = "") -> str:
    """在报告根内写一份报告文件，返回**相对路径**（与执行器落盘同形）。"""
    path = paths.reports_dir() / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text or f"<html><body>{MARK}</body></html>", encoding="utf-8")
    return f"reports/{slug}/{name}"


def _run_with_report(conn, slug: str, *, name: str = "报告预览_2026-09-18.html") -> int:
    """造一条**已完成且有报告**的轮次：报告落在报告根内，`report_path` 指向它。

    **不**写任何 `item_result` 行 ⇒ `executor.read_run_report` 返回 `None` ⇒ 走**磁盘文件**那条
    分支（确定性最强：预览拿到的就是我们写进去的那段 HTML）。
    """
    rel = _write_report_file(slug, name)
    run_id = runs_dao.create(slug=slug, kind="http", triggered_by=None, conn=conn)
    conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=?, report_path=? WHERE id=?",
        (now_text(), rel, run_id),
    )
    conn.commit()
    return run_id


def test_workbook_to_sheets_restores_merged_cells_and_skips_empty_rows(server_conn, server_project):
    """用**真跑一遍** `render_weekly_workbook` 的产物做输入（不自造 xlsx）。"""
    from iims_server.reporter.xlsx_preview import workbook_to_sheets
    from iims_server.reporter.xlsx_weekly import render_weekly_workbook
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    report = build_weekly_report(all_scope(), server_conn, server_project, window=window)
    sheets = {sheet["name"]: sheet for sheet in workbook_to_sheets(render_weekly_workbook(report))}

    assert list(sheets) == ["报告摘要", "巡检详情", "风险预判与建议", "本周处置跟踪"]

    summary = sheets["报告摘要"]
    # A1:H1 是那张 8 列的大标题 ⇒ 左上格必须 colspan=8
    assert summary["rows"][0][0]["text"].startswith("零售终端平台")
    assert summary["rows"][0][0]["colspan"] == 8
    assert [cell.get("skip") for cell in summary["rows"][0][1:]] == [True] * 7
    # 空行不渲染：任何一行都不该是"全空"
    assert all(any(cell["text"] for cell in row if not cell.get("skip")) for row in summary["rows"])
    # 表头靠"整行加粗"数据驱动：资产表表头那一行 header=True，数据行不是
    assert any(
        cell.get("header") and cell["text"] == "项目"
        for row in summary["rows"]
        for cell in row
        if not cell.get("skip")
    )
    assert all(
        not cell.get("header")
        for row in summary["rows"]
        for cell in row
        if not cell.get("skip") and cell["text"] == "服务器总数"
    )


def test_workbook_to_sheets_column_widths_are_percentages(server_conn, server_project):
    from iims_server.reporter.xlsx_preview import workbook_to_sheets
    from iims_server.reporter.xlsx_weekly import render_weekly_workbook
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    report = build_weekly_report(all_scope(), server_conn, server_project, window=window)
    detail = {s["name"]: s for s in workbook_to_sheets(render_weekly_workbook(report))}["巡检详情"]

    assert len(detail["columns"]) == 14
    assert abs(sum(detail["columns"]) - 100) < 1.0, detail["columns"]
