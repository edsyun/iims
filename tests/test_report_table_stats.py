# tests/test_report_table_stats.py
"""报告 HTML 表空间明细段：汇总行进卡片网格、明细表列集（碎片列动态）、TopN 折叠块、
坏形状（detail_json 往返）不 500。"""

from __future__ import annotations

from datetime import datetime

from iims_server.core.db_models import (
    DbCheck,
    DbInspectionReport,
    DbInstance,
    TableStatEntry,
)
from iims_server.core.models import InspectionReport
from iims_server.core.report import render_html

_MB = 1024 * 1024


def _mysql_check(**overrides) -> DbCheck:
    instance = DbInstance(name="订单系统-订单库", kind="mysql", host="10.0.0.1", port=3306)
    data = dict(
        instance=instance,
        verdict="ok",
        elapsed_ms=12.0,
        metrics={"表统计": "2 张表 · 约 450 行 · 数据 2.5 GB + 索引 20.0 MB · 共 2.5 GB"},
        table_stats=[
            TableStatEntry(
                table_name="t_orders", table_rows=300,
                data_bytes=2 * 1024**3, index_bytes=20 * _MB, data_free_bytes=4 * _MB,
            ),
            TableStatEntry(
                table_name="t_logs", table_rows=None,
                data_bytes=512 * _MB, index_bytes=0, data_free_bytes=None,
            ),
        ],
        table_stats_total=5,
    )
    data.update(overrides)
    return DbCheck(**data)


def _report(db_checks) -> str:
    return render_html(
        InspectionReport(started_at=datetime(2026, 11, 19, 10, 0)),
        DbInspectionReport(started_at=datetime(2026, 11, 19, 10, 0), checks=list(db_checks)),
    )


def test_summary_line_renders_in_card_grid():
    """汇总行随 metrics 进实例卡片网格（自动铺排，报告层零硬编码）。"""
    html = _report([_mysql_check()])
    assert "表统计" in html
    assert "2 张表 · 约 450 行 · 数据 2.5 GB + 索引 20.0 MB · 共 2.5 GB" in html


def test_detail_section_renders_with_free_column():
    """任一表有碎片空间 → 六列齐全；None → 「-」，0/数值按 MB 两位小数。"""
    html = _report([_mysql_check()])
    assert "表空间明细" in html
    assert "<th>表名</th><th>记录数(估算)</th><th>数据空间(MB)</th>" in html
    assert "<th>碎片空间(MB)</th>" in html
    assert "<td>t_orders</td><td>300</td><td>2048.00</td><td>20.00</td><td>2068.00</td>" in html
    # t_logs：行数 None → 「-」；碎片 None → 「-」；索引 0 是真实测量值 → "0.00"
    assert "<td>t_logs</td><td>-</td><td>512.00</td><td>0.00</td><td>512.00</td><td>-</td>" in html


def test_doris_check_omits_free_column():
    """Doris（碎片恒 None）→ 五列，不渲染碎片列（列集动态，报告层不看 kind）。"""
    doris = DbCheck(
        instance=DbInstance(name="分析系统-Doris", kind="doris", host="10.0.0.2", port=9030),
        verdict="ok",
        metrics={"表统计": "1 张表 · 约 2,048 行"},
        table_stats=[
            TableStatEntry(
                table_name="t_visit", table_rows=2048,
                data_bytes=1024 * _MB, index_bytes=0, data_free_bytes=None,
            ),
        ],
        table_stats_total=1,
    )
    html = _report([_mysql_check(), doris])

    assert "<td>t_visit</td><td>2,048</td><td>1024.00</td><td>0.00</td><td>1024.00</td>" in html
    # 碎片列只在有值的实例表格里出现一次（t_orders 所在表）
    assert html.count("<th>碎片空间(MB)</th>") == 1


def test_rest_block_when_total_exceeds_stored_topn():
    """表总数 > 报告铺出的行数 → 平铺说明段给余量（2026-12-09 全平铺）。"""
    html = _report([_mysql_check()])
    assert "仅展示总占用最大的前 2 张表" in html
    assert "其余 3 张的占用已计入实例卡片" in html
    assert "点击展开" not in html


def test_report_shows_only_top10_table_stats():
    """报告层只铺前 10 行（REPORT_TABLE_STATS_TOP_N），余量按 total-10 说明。

    采集侧 TopN=20 不变；报告追求精简，与 Web 一览页（全列 TopN）口径不同。"""
    entries = [
        TableStatEntry(table_name=f"t_{i:02d}", table_rows=i,
                       data_bytes=(i + 1) * _MB, index_bytes=0, data_free_bytes=None)
        for i in range(15)
    ]
    html = _report([_mysql_check(table_stats=entries, table_stats_total=15)])
    for i in range(10):
        assert f"<td>t_{i:02d}</td>" in html
    # 第 11 张起不在报告表里（只在余量说明的说法里出现）
    body = html.split("表空间明细", 1)[1]
    assert "<td>t_10</td>" not in body
    assert "仅展示总占用最大的前 10 张表" in html
    assert "其余 5 张的占用已计入实例卡片" in html


def test_no_rest_block_when_total_matches():
    """表总数 ≤ 报告铺出的行数 → 无余量说明段。"""
    html = _report([_mysql_check(table_stats_total=2)])
    assert "仅展示总占用最大的前" not in html.split("表空间明细")[1].split("</section>")[0]
    assert "其余" not in html.split("表空间明细")[1].split("</section>")[0]


def test_section_absent_without_stats():
    """全部实例无明细（未采集/失败/无表）→ 整个明细区不渲染，卡片汇总行仍在。"""
    check = _mysql_check(
        metrics={"表统计": "明细不可得：查询失败"}, table_stats=[], table_stats_total=None,
    )
    html = _report([check])
    assert "表空间明细" not in html
    assert "明细不可得：查询失败" in html  # 失败说明在卡片指标网格里可见（分区不静默消失）


def test_metric_caveat_sentence_rendered():
    """口径说明段含「估算值」与同口径说明（逐字进报告，提示词验收第 4 条）。"""
    html = _report([_mysql_check()])
    assert "估算值" in html
    assert "与「数据容量」同口径" in html


def test_bad_shape_entries_render_dash_without_crash():
    """坏形状值（重建 detail_json 往返）→ 单元格降级「-」，绝不 500。"""
    check = _mysql_check(
        table_stats=[
            TableStatEntry(table_name="t_bad", table_rows="oops", data_bytes="x"),
        ],
        table_stats_total="not-an-int",
    )
    html = _report([check])

    assert "<td>t_bad</td><td>-</td><td>-</td><td>-</td><td>-</td>" in html
    assert "张未列出" not in html  # total 非 int → 无折叠块
