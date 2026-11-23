# tests/test_core_slow_audit_view.py
"""`iims_server/core/slow_audit_view.py` 纯函数用例（不碰数据库、不碰网络）。

钉住的七件事：

1. **窗口按自然日对齐**：`to_time` 是明天 00:00:00 的**开区间**上界
   ——滑动窗口会让缓存 key 每毫秒变一次，TTL 300s 形同虚设；
2. **`total = 0` 时 `share` 是 `None` 而不是 0%**（"不知道"不等于"零占比"）；
3. **趋势补零**：`GROUP BY day` 只返回有数据的天，不补零会让空档消失；
4. **语句脱敏**：引号包裹的口令同样打码（慢 SQL 原文就是这个形态）；
5. **游标保留微秒**：截成整秒会丢同一秒内的其余行；
6. 阈值夹紧在 `[100, 60000]`，非法值回默认；
7. 所有输出 **JSON 安全**（`datetime` 折成文本）。
"""

from __future__ import annotations

import json
from datetime import date, datetime

import pytest

from iims_server.core import slow_audit_view as v


# ---------------------------------------------------------------- 入参


def test_parse_range_falls_back_to_default():
    assert v.parse_range("7d") == "7d"
    assert v.parse_range("30d") == "30d"
    # 乱传一律回默认，不报错——报错会在页面上显示成"数据暂不可用"，盖住真因
    for bad in ("", None, "999d", "TODAY", "1 year", "'; drop table"):
        assert v.parse_range(bad) == v.DEFAULT_RANGE


def test_range_window_is_natural_day():
    window = v.range_window("today", date(2026, 11, 13))
    assert window["from_time"] == "2026-11-13 00:00:00"
    # 开区间上界：明天零点。写 `time < to_time` 时今天整天的行都在里面。
    assert window["to_time"] == "2026-11-14 00:00:00"
    assert window["from_day"] == date(2026, 11, 13)
    assert window["to_day"] == date(2026, 11, 13)
    assert window["days"] == 1
    assert window["label"] == "今天"


def test_range_window_7d_includes_today():
    """近 7 天 = 今天 + 前 6 天（不是"前 7 天不含今天"）。"""
    window = v.range_window("7d", date(2026, 11, 13))
    assert window["from_time"] == "2026-11-07 00:00:00"
    assert window["to_time"] == "2026-11-14 00:00:00"


def test_range_window_30d_spans_month_boundary():
    window = v.range_window("30d", date(2026, 3, 1))
    assert window["from_time"] == "2026-01-31 00:00:00"
    assert window["to_time"] == "2026-03-02 00:00:00"


def test_window_is_stable_within_a_day():
    """同一天内多次调用必须给出**完全相同**的窗口 —— 缓存 key 才能命中。"""
    first = v.range_window("today", date(2026, 11, 13))
    second = v.range_window("today", date(2026, 11, 13))
    assert first == second


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("1000", 1000),
        (2000, 2000),
        (" 500 ", 500),
        ("", v.DEFAULT_MIN_MS),
        ("abc", v.DEFAULT_MIN_MS),
        (None, v.DEFAULT_MIN_MS),
        # 夹紧：太低会把毫秒级元数据查询全扫进来；太高只是少看，但也不能任人填
        ("1", v.MIN_MS_FLOOR),
        (0, v.MIN_MS_FLOOR),
        (-5, v.MIN_MS_FLOOR),
        ("999999", v.MIN_MS_CEIL),
        ("2.5", v.DEFAULT_MIN_MS),  # int() 不认小数 → 回默认，而不是 2ms
    ],
)
def test_parse_min_ms_clamps(raw, expected):
    assert v.parse_min_ms(raw) == expected


# ---------------------------------------------------------------- 格式化


def test_format_rows_uses_chinese_units():
    assert v.format_rows(5_709_000_000) == "57.09 亿"
    assert v.format_rows(12_345) == "1.2 万"
    assert v.format_rows(7) == "7"
    assert v.format_rows(0) == "0"
    # SUM() 在 0 行时返回 NULL —— 不能变成 "—"（这一格是"0 行"，不是"没拿到"）
    assert v.format_rows(None) == "0"


# ---------------------------------------------------------------- 概览


def test_build_summary_shapes_none_like_a_row():
    """`None` 也要返回**逐键一致**的字典：模板对未定义变量不报错，会静默渲染成空。"""
    empty = v.build_summary(None)
    real = v.build_summary(
        {"total": 132, "max_ms": 2648, "avg_ms": 1100.4, "scan_rows": 100, "dbs": 2, "clients": 1}
    )
    assert set(empty) == set(real)
    assert empty["total"] == 0
    assert empty["scan_text"] == "0"


def test_build_summary_accepts_doris_decimal_strings():
    """Doris 的 `ROUND(AVG(...))` 可能回 `Decimal` / 字符串，`as_float` 要能吃下。"""
    stats = v.build_summary(
        {"total": "132", "max_ms": "2648", "avg_ms": "1100.4", "scan_rows": "5709000000"}
    )
    assert stats["total"] == 132
    assert stats["max_ms"] == 2648.0
    assert stats["avg_ms"] == 1100.4
    assert stats["scan_text"] == "57.09 亿"


# ---------------------------------------------------------------- 模板 Top


def _top_row(**overrides):
    row = {
        "group_key": "hash-1",
        "db": "demo_db",
        "sql_template": "select * from log_record where content like '%x%'",
        "exec_count": 20,
        "max_ms": 2648,
        "avg_ms": 1200,
        "scan_rows": 57_000_000,
        "client_ip": "203.0.113.34",
        "first_seen": datetime(2026, 11, 9, 1, 2, 3),
        "last_seen": datetime(2026, 11, 9, 2, 3, 4),
    }
    row.update(overrides)
    return row


def test_build_top_share_uses_window_total():
    """分母是窗口内全部慢 SQL 条数 —— 用 Top N 之和的话前 10 条永远占满 100%。"""
    rows = v.build_top([_top_row(exec_count=20), _top_row(exec_count=30)], total=200)
    assert rows[0]["share"] == pytest.approx(0.10)
    assert rows[0]["share_text"] == "10.00%"
    assert rows[1]["share"] == pytest.approx(0.15)


def test_build_top_share_is_none_when_total_unknown():
    """`total = 0` ⇒ 占比"不知道"，不是 0%。"""
    rows = v.build_top([_top_row()], total=0)
    assert rows[0]["share"] is None
    assert rows[0]["share_text"] == "—"


def test_build_top_collapses_newlines_and_truncates():
    row = _top_row(sql_template="select a,\n   b\nfrom t")
    built = v.build_top([row], total=1)[0]
    assert "\n" not in built["template"]
    assert built["template"] == "select a, b from t"

    long_sql = "select " + "x" * (v.TEMPLATE_CHARS + 50)
    built = v.build_top([_top_row(sql_template=long_sql)], total=1)[0]
    assert len(built["template_short"]) == v.TEMPLATE_CHARS
    assert built["template"] == long_sql  # 全文保留，模板用 short 展示


def test_build_top_masks_secrets():
    """慢 SQL 原文里的口令是 SQL 字面量（引号包裹），必须同样打码。"""
    built = v.build_top(
        [_top_row(sql_template="select * from u where token='abcdef123456' and pwd='hunter2hunter2'")],
        total=1,
    )[0]
    assert "abcdef123456" not in built["template"]
    assert "hunter2hunter2" not in built["template"]
    assert "token='a***'" in built["template"]


def test_build_top_converts_datetime_to_text():
    """页面与 JSON 共用同一份数据，`datetime` 必须折成文本，否则 `json.dumps` 直接抛。"""
    built = v.build_top([_top_row()], total=1)[0]
    assert built["first_seen"] == "2026-11-09 01:02:03"
    json.dumps(built)  # 不抛即通过


# ---------------------------------------------------------------- 趋势


def test_build_trend_fills_missing_days():
    """只有 11-09 有数据 ⇒ 仍返回 7 根柱，其余是 0。"""
    window = v.range_window("7d", date(2026, 11, 13))
    trend = v.build_trend([{"day": date(2026, 11, 9), "cnt": 129}], window)
    assert len(trend["bars"]) == 7
    # 精确断言：11-07 … 11-13，只有 11-09 是 129
    assert {bar["day"]: bar["count"] for bar in trend["bars"]} == {
        "2026-11-07": 0,
        "2026-11-08": 0,
        "2026-11-09": 129,
        "2026-11-10": 0,
        "2026-11-11": 0,
        "2026-11-12": 0,
        "2026-11-13": 0,
    }
    assert trend["total"] == 129
    assert trend["peak"] == 129
    assert trend["peak_day"] == "11/9"


def test_build_trend_heights_are_relative_to_peak():
    window = v.range_window("7d", date(2026, 11, 13))
    trend = v.build_trend(
        [{"day": date(2026, 11, 9), "cnt": 50}, {"day": date(2026, 11, 10), "cnt": 100}],
        window,
    )
    heights = {bar["day"]: bar["height"] for bar in trend["bars"]}
    assert heights["2026-11-10"] == 100
    assert heights["2026-11-09"] == 50
    assert heights["2026-11-11"] == 0


def test_build_trend_all_zero_has_no_peak_day():
    window = v.range_window("today", date(2026, 11, 13))
    trend = v.build_trend([], window)
    assert trend["total"] == 0
    assert trend["peak"] == 0
    assert trend["peak_day"] == ""  # 模板据此不显示"峰值"
    assert len(trend["bars"]) == 1


def test_build_trend_tolerates_datetime_and_garbage_days():
    window = v.range_window("today", date(2026, 11, 13))
    trend = v.build_trend(
        [{"day": datetime(2026, 11, 13, 0, 0), "cnt": 3}, {"day": "not-a-date", "cnt": 99}],
        window,
    )
    assert trend["total"] == 3  # 脏行被跳过，不是把 99 算进来


def test_build_trend_merges_rows_of_same_day():
    window = v.range_window("today", date(2026, 11, 13))
    trend = v.build_trend(
        [{"day": "2026-11-13", "cnt": 2}, {"day": date(2026, 11, 13), "cnt": 5}], window
    )
    assert trend["total"] == 7


# ---------------------------------------------------------------- 明细 / 游标


def test_build_detail_masks_and_converts():
    rows = v.build_detail(
        [
            {
                "time": datetime(2026, 11, 13, 10, 0, 0, 123456),
                "query_time": 2648,
                "db": "demo_db",
                "user": "root",
                "client_ip": "203.0.113.34",
                "stmt_brief": "select * from t where password='hunter2hunter2'",
            }
        ]
    )
    assert rows[0]["time"] == "2026-11-13 10:00:00"
    assert rows[0]["query_ms"] == 2648.0
    assert "hunter2hunter2" not in rows[0]["stmt"]
    json.dumps(rows[0])  # JSON 安全


def test_build_detail_truncates_long_statement():
    rows = v.build_detail([{"stmt_brief": "x" * 900}])
    assert len(rows[0]["stmt"]) == v.BRIEF_CHARS


def test_next_cursor_keeps_microseconds():
    """截成整秒会把同一秒内的其余行**丢掉**（那是"漏"，与允许的"重复"性质相反）。"""
    cursor = v.next_cursor([{"time": datetime(2026, 11, 13, 10, 0, 0, 123456)}])
    assert cursor == "2026-11-13 10:00:00.123456"


def test_next_cursor_without_microseconds():
    assert v.next_cursor([{"time": datetime(2026, 11, 13, 10, 0, 0)}]) == "2026-11-13 10:00:00"
    assert v.next_cursor([{"time": "2026-11-13 10:00:00"}]) == "2026-11-13 10:00:00"


def test_next_cursor_uses_last_row():
    cursor = v.next_cursor(
        [
            {"time": datetime(2026, 11, 13, 10, 0, 5)},
            {"time": datetime(2026, 11, 13, 10, 0, 1)},
        ]
    )
    assert cursor == "2026-11-13 10:00:01"


def test_next_cursor_is_none_when_no_rows():
    assert v.next_cursor([]) is None
    assert v.next_cursor([{"time": None}]) is None
