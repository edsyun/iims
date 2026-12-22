# tests/test_slow_sql_thresholds.py
"""slow_sql_thresholds 测试：分档边界必须精确（这是全站唯一来源）。"""

from __future__ import annotations

import pytest

from iims_server.core.slow_sql_thresholds import (
    KIND_FINE,
    KIND_NOTICE,
    KIND_SEVERE,
    KIND_UNKNOWN,
    SLOW_SQL_SEVERE_MS,
    SLOW_SQL_WATCH_MS,
    slow_query_tier,
)


@pytest.mark.parametrize(
    "max_ms, expected",
    [
        (0, KIND_UNKNOWN),          # 不可得
        (None, KIND_UNKNOWN),
        ("", KIND_UNKNOWN),
        ("abc", KIND_UNKNOWN),
        (0.4, KIND_FINE),           # 低于 1s
        (999.9, KIND_FINE),
        (1000.0, KIND_NOTICE),      # 下边界含
        (4999.9, KIND_NOTICE),
        (5000.0, KIND_SEVERE),      # 下边界含
        (12300.0, KIND_SEVERE),
    ],
)
def test_tier_boundaries(max_ms, expected):
    assert slow_query_tier(max_ms) == expected


def test_constants_are_the_documented_numbers():
    """阈值本身也钉住：改数字必须是有意识的（AGENTS.md §4.4）。"""
    assert SLOW_SQL_WATCH_MS == 1000.0
    assert SLOW_SQL_SEVERE_MS == 5000.0


def test_bool_is_not_a_number():
    """``bool`` 是 ``int`` 子类；显式挡掉避免 ``True`` 被当作 1.0ms。"""
    assert slow_query_tier(True) == KIND_UNKNOWN
    assert slow_query_tier(False) == KIND_UNKNOWN