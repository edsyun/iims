# tests/test_report_slow_sql.py
"""报告 HTML 慢 SQL 段：分档 class、折叠结构、SQL 全文进 title。"""

from __future__ import annotations

from datetime import datetime

from iims_server.core.db_models import (
    DbCheck,
    DbInspectionReport,
    DbInstance,
    SlowSqlEntry,
)
from iims_server.core.models import InspectionReport
from iims_server.core.report import render_html


def _db_check(max_ms, sql="SELECT * FROM orders WHERE id = 1"):
    instance = DbInstance(
        name="订单系统-订单库", kind="mysql", host="10.0.0.1", port=3306
    )
    return DbCheck(
        instance=instance,
        verdict="ok",
        elapsed_ms=12.0,
        slow_queries=[SlowSqlEntry(
            sql_template=sql,
            schema="orders_db",
            count=10,
            avg_ms=2000.0,
            max_ms=max_ms,
            rows_examined=1000,
            rows_sent=10,
            first_seen=datetime(2026, 9, 1, 10, 0),
            last_seen=datetime(2026, 9, 27, 10, 0),
        )],
    )


def _report():
    return InspectionReport(started_at=datetime(2026, 9, 27, 10, 0))


def test_severe_row_gets_severe_class():
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(12000.0)])
    )
    assert "slow-severe" in html


def test_notice_row_gets_notice_class():
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(3000.0)])
    )
    # 黄档行（tr class="slow-notice"），不出现红档行（tr class="slow-severe"）
    # 注：CSS 样式块里有 `.slow-severe`，所以只能断言具体行 class。
    assert '<tr class="slow-notice">' in html
    assert '<tr class="slow-severe">' not in html


def test_fine_row_no_special_class():
    """<1s 的行分档为 fine；不挂黄红档。"""
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(800.0)])
    )
    assert '<tr class="slow-fine">' in html
    assert '<tr class="slow-notice">' not in html
    assert '<tr class="slow-severe">' not in html


def test_sql_full_text_in_title():
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(12000.0)])
    )
    assert 'title="SELECT * FROM orders WHERE id = 1"' in html


def test_merged_columns_present():
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(12000.0)])
    )
    # 扫描 / 返回
    assert "1000 / 10" in html
    # 首次 → 最近（短格式）
    assert "09-01 10:00 → 09-27 10:00" in html


def test_summary_bar_shows_tier_counts():
    """单实例单 SQL：汇总条红 1。"""
    html = render_html(
        _report(),
        DbInspectionReport(
            started_at=datetime(2026, 9, 27, 10, 0),
            checks=[_db_check(12000.0)],
        ),
    )
    # 红 1 · 黄 0 · 青 0 · 共 1 条
    assert "红 1" in html
    assert "共 1 条" in html


def test_trend_first_appearance_without_history():
    """无 `slow_sql_trend` 时趋势列恒为「首次出现」。"""
    html = render_html(
        _report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(12000.0)])
    )
    assert "· 首次出现" in html


def test_trend_spike_note():
    """跨轮次数突增：趋势列在涨跌文案后追加「次数突增」说明（判定在 slow_sql_view）。

    夹具本轮 count=10、上轮 prev_count=2：×5（≥3）且 Δ8（≥5）→ 突增。
    """
    html = render_html(
        _report(),
        DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(8000.0)]),
        slow_sql_trend={
            "订单系统-订单库": {
                "SELECT * FROM orders WHERE id = 1": {
                    "prev_max_ms": 4000.0,
                    "prev_count": 2,
                },
            }
        },
    )
    assert "次数突增" in html
    assert "上轮 2" in html and "本轮 10 条" in html


def test_trend_up_down_with_history():
    """传入 ``slow_sql_trend`` 时，趋势列展示 ▲ / ▼。"""
    html = render_html(
        _report(),
        DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[_db_check(8000.0)]),
        slow_sql_trend={
            "订单系统-订单库": {
                "SELECT * FROM orders WHERE id = 1": {"prev_max_ms": 4000.0},
            }
        },
    )
    # 8000 vs 4000 → ▲ 上升 100%
    assert "▲ 上升 100%" in html


def test_empty_slow_queries_no_section():
    """没有慢 SQL 时该段不渲染（保持旧行为）。"""
    instance = DbInstance(
        name="订单系统-订单库", kind="mysql", host="10.0.0.1", port=3306
    )
    check = DbCheck(
        instance=instance, verdict="ok", elapsed_ms=12.0, slow_queries=[]
    )
    html = render_html(_report(), DbInspectionReport(started_at=datetime(2026, 9, 27, 10, 0), checks=[check]))
    assert "慢 SQL TopN" not in html