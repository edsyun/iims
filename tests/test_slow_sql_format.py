"""slow_sql_format 模块测试：0/None 表示「指标不可得」，必须显示为「-」。"""

from datetime import datetime

import pytest

from iims_server.core.slow_sql_format import (
    UNKNOWN_TEXT,
    format_count,
    format_first_seen,
    format_millis,
    format_rows,
)


# ---------------- 毫秒 ----------------

@pytest.mark.parametrize(
    "value, expected",
    [
        (4200.0, "4.2s"),
        (5000.0, "5s"),        # 整数秒去掉 .0
        (2000.0, "2s"),
        (1500.0, "1.5s"),
        (1000.0, "1s"),
        (350.0, "350ms"),
        (1.0, "1ms"),
        (0.4, "0ms"),
    ],
)
def test_format_millis_known_values(value, expected):
    assert format_millis(value) == expected


@pytest.mark.parametrize("value", [0, 0.0, None, "", "abc"])
def test_format_millis_unavailable_shows_dash(value):
    assert format_millis(value) == UNKNOWN_TEXT


# ---------------- 行数 / 次数 ----------------

@pytest.mark.parametrize("value, expected", [(120000, "120000"), (1, "1"), ("42", "42")])
def test_format_rows_known_values(value, expected):
    assert format_rows(value) == expected


@pytest.mark.parametrize("value", [0, None, "", "abc"])
def test_format_rows_unavailable_shows_dash(value):
    assert format_rows(value) == UNKNOWN_TEXT


@pytest.mark.parametrize("value, expected", [(12, "12"), ("7", "7")])
def test_format_count_known_values(value, expected):
    assert format_count(value) == expected


@pytest.mark.parametrize("value", [0, None, "", "abc"])
def test_format_count_unavailable_shows_dash(value):
    assert format_count(value) == UNKNOWN_TEXT


# ---------------- 时间 ----------------

def test_format_first_seen_to_minute():
    assert format_first_seen(datetime(2026, 9, 1, 8, 30, 5)) == "2026-09-01 08:30"


@pytest.mark.parametrize("value", [None, "", "not-a-date"])
def test_format_first_seen_unavailable_shows_dash(value):
    assert format_first_seen(value) == UNKNOWN_TEXT


def test_format_first_seen_custom_format():
    assert format_first_seen(datetime(2026, 9, 1, 8, 30), fmt="%H:%M") == "08:30"
