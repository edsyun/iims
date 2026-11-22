# tests/test_slow_sql_view.py
"""slow_sql_view 测试：两端共享的展示模型口径。"""

from __future__ import annotations

from datetime import datetime

from iims_server.core.db_models import SlowSqlEntry
from iims_server.core.slow_sql_view import build_slow_sql_view


def _entry(**kw):
    base = dict(
        sql_template="SELECT 1",
        schema="s",
        count=10,
        avg_ms=2000.0,
        max_ms=8000.0,
        rows_examined=1000,
        rows_sent=10,
        first_seen=datetime(2026, 9, 1, 10, 0),
        last_seen=datetime(2026, 9, 27, 10, 0),
    )
    base.update(kw)
    return SlowSqlEntry(**base)


def test_tier_and_formatted_text():
    view = build_slow_sql_view([_entry()])
    row = view["top_n"][0]
    assert row["tier"] == "severe"          # 8000ms
    assert row["max_text"] == "8s"
    assert row["avg_text"] == "2s"
    assert row["count_text"] == "10"


def test_merged_columns():
    view = build_slow_sql_view([_entry(rows_examined=890000, rows_sent=100)])
    row = view["top_n"][0]
    assert row["rows_text"] == "890000 / 100"
    assert row["seen_text"] == "09-01 10:00 → 09-27 10:00"


def test_seen_column_accepts_iso_strings_from_db():
    """Web 侧来自 `slow_sql_history` 表的时间是 ISO 文本，必须也能格式化。

    否则「首次 → 最近」列在 Web 上恒为「-」（`format_first_seen` 只吃 datetime）。
    """
    view = build_slow_sql_view([
        _entry(first_seen="2026-09-01T10:00:00", last_seen="2026-09-27T10:00:00")
    ])
    assert view["top_n"][0]["seen_text"] == "09-01 10:00 → 09-27 10:00"


def test_seen_column_tolerates_garbage():
    view = build_slow_sql_view([_entry(first_seen="not-a-date", last_seen=None)])
    assert view["top_n"][0]["seen_text"] == "-"


def test_unavailable_metrics_show_dash_not_zero():
    """Doris 不提供 avg_ms / rows_sent —— 必须「-」，不许冒充 0（AGENTS.md §4.3）。

    「扫描 / 返回」合并列在两端都不可得时退化为单个「-」（不让列里出现「- / -」）。
    """
    view = build_slow_sql_view(
        [_entry(avg_ms=0.0, rows_sent=0, rows_examined=0, count=0)]
    )
    row = view["top_n"][0]
    assert row["avg_text"] == "-"
    assert row["rows_text"] == "-"
    assert row["count_text"] == "-"


def test_summary_counts_by_tier():
    entries = [
        _entry(max_ms=12000.0),
        _entry(max_ms=3000.0),
        _entry(max_ms=2000.0),
        _entry(max_ms=500.0),
    ]
    summary = build_slow_sql_view(entries)["summary"]
    assert summary["severe"] == 1
    assert summary["notice"] == 2
    assert summary["fine"] == 1
    assert summary["worst_ms"] == 12000.0
    assert summary["total"] == 4
    assert summary["total_count"] == 40        # 4 × 10


def test_spike_requires_ratio_and_min_delta():
    """跨轮突增：涨幅 ≥ R 倍**且**绝对增量 ≥ M 条才置 spike（AGENTS §4.4 挂号数字）。

    A：上轮 2 → 本轮 20（×10，Δ18）→ 突增；B：3 → 9（×3 达标、Δ6 达标）→ 突增（边界含等号）；
    C：2 → 6（×3 达标但 Δ4 < 5）→ 不算；D：2 → 4（倍数不足）→ 不算；
    E：上轮次数缺失 → 不判定（没有可信上轮就不冒充）。
    """
    entries = [
        _entry(sql_template="A", count=20),
        _entry(sql_template="B", count=9),
        _entry(sql_template="C", count=6),
        _entry(sql_template="D", count=4),
        _entry(sql_template="E", count=10),
    ]
    trend_map = {
        "A": {"prev_max_ms": 8000.0, "prev_count": 2},
        "B": {"prev_max_ms": 8000.0, "prev_count": 3},
        "C": {"prev_max_ms": 8000.0, "prev_count": 2},
        "D": {"prev_max_ms": 8000.0, "prev_count": 2},
        "E": {"prev_max_ms": 8000.0},
    }
    view = build_slow_sql_view(entries, trend_map)
    by_sql = {r["sql_short"]: r["trend"] for r in view["top_n"]}
    assert by_sql["A"]["spike"] is True and by_sql["A"]["prev_count"] == 2
    assert by_sql["B"]["spike"] is True
    assert by_sql["C"]["spike"] is False
    assert by_sql["D"]["spike"] is False
    assert by_sql["E"]["spike"] is False and by_sql["E"]["prev_count"] is None


def test_spike_absent_without_trend_map():
    """无 trend_map：突增恒 False，形状字段齐全（count 带上供文案引用）。"""
    trend = build_slow_sql_view([_entry()])["top_n"][0]["trend"]
    assert trend["spike"] is False
    assert trend["prev_count"] is None
    assert trend["count"] == 10


def test_spike_and_status_are_independent():
    """spike 是「次数」突增，status 是「耗时」涨跌——耗时下降也照样可以突增。"""
    entries = [_entry(sql_template="A", count=20, max_ms=2000.0)]
    trend_map = {"A": {"prev_max_ms": 8000.0, "prev_count": 2}}
    trend = build_slow_sql_view(entries, trend_map)["top_n"][0]["trend"]
    assert trend["status"] == "down"
    assert trend["spike"] is True


def test_trend_up_down_new_same():
    entries = [
        _entry(sql_template="A"),
        _entry(sql_template="B"),
        _entry(sql_template="C"),
    ]
    trend_map = {
        "A": {"prev_max_ms": 4000.0},   # 8000 vs 4000 → up 100%
        "B": {"prev_max_ms": 16000.0},  # 8000 vs 16000 → down -50%
        # C 无历史 → new
    }
    view = build_slow_sql_view(entries, trend_map)
    by_sql = {r["sql_short"]: r["trend"] for r in view["top_n"]}
    assert by_sql["A"]["status"] == "up" and by_sql["A"]["delta_pct"] == 100.0
    assert by_sql["B"]["status"] == "down" and by_sql["B"]["delta_pct"] == -50.0
    assert by_sql["C"]["status"] == "new"
    assert by_sql["C"]["delta_pct"] is None


def test_top_n_split_and_rest():
    entries = [
        _entry(sql_template=f"SELECT {i}", max_ms=float(10000 - i)) for i in range(12)
    ]
    view = build_slow_sql_view(entries, top_n=10)
    assert len(view["top_n"]) == 10
    assert len(view["rest"]) == 2
    assert view["total"] == 12


def test_instance_level_rest_is_empty_at_collector_cap():
    """采集端限流 10 条/实例 ⇒ 实例级 rest 恒空（TopN 折叠只对项目级汇总有意义）。"""
    entries = [_entry(sql_template=f"S{i}") for i in range(10)]
    view = build_slow_sql_view(entries)
    assert len(view["top_n"]) == 10 and view["rest"] == []


def test_empty_entries_is_safe():
    view = build_slow_sql_view([])
    assert view["total"] == 0 and view["top_n"] == [] and view["rest"] == []


def test_carries_instance_id_and_name_when_present():
    """汇总页要跳详情页 + 显示「实例」列；模型必须带上 instance 身份。"""
    from types import SimpleNamespace
    entries = [
        SimpleNamespace(
            sql_template="SELECT 1",
            schema="s",
            count=10,
            avg_ms=2000.0,
            max_ms=8000.0,
            rows_examined=100,
            rows_sent=10,
            first_seen=datetime(2026, 9, 1),
            last_seen=datetime(2026, 9, 27),
            instance_id="abc123",
            instance_name="MySQL-订单库",
        )
    ]
    view = build_slow_sql_view(entries)
    row = view["top_n"][0]
    assert row["instance_id"] == "abc123"
    assert row["instance_name"] == "MySQL-订单库"