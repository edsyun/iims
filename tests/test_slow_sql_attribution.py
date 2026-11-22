# tests/test_slow_sql_attribution.py
"""规则化归因单测：命中 / 不命中 / 信号不可得三种情况全覆盖。"""

import pytest

from iims_server.core import slow_sql_attribution as attr


def test_text_based_labels():
    entry = {
        "sql_template": "select * from t_order where name like '%abc%'",
        "window_rows_examined": 100,
        "window_rows_sent": 10,
    }
    labels = attr.attribute_entry(entry)
    assert attr.LABEL_LIKE_PREFIX in labels
    assert attr.LABEL_NO_LIMIT in labels


def test_full_scan_no_where():
    labels = attr.attribute_entry({"sql_template": "select * from t_user"})
    assert attr.LABEL_FULL_SCAN in labels


def test_high_scan_ratio_threshold():
    from iims_server.core.config import SLOW_SQL_SCAN_SENT_RATIO

    entry = {
        "sql_template": "select a from t where id = 1 limit 10",
        "window_rows_examined": 1000 * SLOW_SQL_SCAN_SENT_RATIO,
        "window_rows_sent": 1000,
    }
    assert attr.LABEL_HIGH_SCAN_RATIO in attr.attribute_entry(entry)


def test_high_scan_ratio_zero_rows_still_flags():
    entry = {
        "sql_template": "select a from t where x = 9 limit 10",
        "window_rows_examined": 5000,
        "window_rows_sent": 0,
    }
    assert attr.LABEL_HIGH_SCAN_RATIO in attr.attribute_entry(entry)


def test_signal_labels_mysql():
    entry = {
        "sql_template": "select a from t where b = 1 limit 10",
        "no_index_used": 3,
        "select_scan": 7,
        "sort_rows": 500,
        "tmp_disk_tables": 2,
    }
    labels = attr.attribute_entry(entry)
    assert attr.LABEL_NO_INDEX in labels
    assert attr.LABEL_FULL_SCAN in labels
    assert attr.LABEL_TEMP_SORT in labels


def test_doris_missing_signals_do_not_emit_mysql_labels():
    """Doris 信号字段为 None 时，MySQL 专属标签不得出现（口径不抹平）。"""
    entry = {
        "sql_template": "select a from t where b = 1 limit 10",
        "no_index_used": None,
        "no_good_index_used": None,
        "select_scan": None,
        "sort_rows": None,
        "tmp_disk_tables": None,
    }
    labels = attr.attribute_entry(entry)
    assert attr.LABEL_NO_INDEX not in labels
    assert attr.LABEL_TEMP_SORT not in labels


def test_evidence_insufficient_falls_back_to_unknown():
    labels = attr.attribute_entry({"sql_template": "select 1 limit 1"})
    assert labels == [attr.LABEL_UNKNOWN]


def test_deep_page():
    labels = attr.attribute_entry(
        {"sql_template": "select * from t where a=1 order by b limit 100000,20"}
    )
    assert attr.LABEL_DEEP_PAGE in labels


def test_suspected_implicit_cast_marked():
    labels = attr.attribute_entry(
        {"sql_template": "select * from t where date(create_time) = '2026-01-01' limit 10"}
    )
    assert attr.LABEL_IMPLICIT_CAST in labels


def test_attribute_entries_does_not_mutate_input():
    entries = [{"sql_template": "select * from t"}]
    result = attr.attribute_entries(entries)
    assert "attributions" not in entries[0]
    assert "attributions" in result[0]


def test_label_distribution_counts_and_limits():
    entries = [
        {"sql_template": "select * from t where a like '%x%'"},
        {"sql_template": "select * from t2 where b like '%y%'"},
        {"sql_template": "select 1 limit 1"},
    ]
    dist = attr.label_distribution(entries)
    like = dict(dist)[attr.LABEL_LIKE_PREFIX]
    assert like == 2
    assert len(attr.label_distribution(entries, top=1)) == 1
