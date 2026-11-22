"""db_metrics_history 离线测试：纯文件读写，不连数据库、不碰真实用户目录。"""

import json

from iims_server.core import config
from iims_server.core.db_metrics_history import append_snapshot, read_baseline


def _baseline(path, instance, *, now_ts, lookback=300.0, tail=200):
    return read_baseline(
        path, instance, now_ts=now_ts, lookback_seconds=lookback, tail_lines=tail
    )


def test_append_then_read_hits(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 1000, now_ts=1000.0)
    assert _baseline(path, "门户系统-主库", now_ts=1100.0) == 1000


def test_append_creates_missing_parent_dir(tmp_path):
    path = tmp_path / "nested" / "h.jsonl"
    append_snapshot(path, "A", 1, now_ts=1.0)
    assert path.exists()


def test_record_shape(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 7, now_ts=1234.5)
    record = json.loads(path.read_text(encoding="utf-8").strip())
    assert record == {"ts": 1234.5, "instance": "A", "slow_queries": 7}


def test_cross_instance_isolated(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    assert _baseline(path, "B", now_ts=1010.0) is None


def test_outside_window_misses(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    assert _baseline(path, "A", now_ts=1400.0) is None  # 400s > 300s 窗口


def test_picks_latest_in_window(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)
    append_snapshot(path, "A", 20, now_ts=1100.0)
    assert _baseline(path, "A", now_ts=1150.0) == 20


def test_missing_file_returns_none(tmp_path):
    assert _baseline(tmp_path / "nope.jsonl", "A", now_ts=1.0) is None


def test_empty_file_returns_none(tmp_path):
    path = tmp_path / "h.jsonl"
    path.write_text("", encoding="utf-8")
    assert _baseline(path, "A", now_ts=1.0) is None


def test_corrupt_line_is_skipped(tmp_path):
    path = tmp_path / "h.jsonl"
    # 损坏的「一行」必须自带换行：写入是行级追加的，缺换行会让 append 的记录
    # 与半行拼成同一行，连新记录一起作废（这条用例要验的是「跳过坏行」）
    path.write_text('{"ts": 1.0, "instance": "A", "slow_queries"\n', encoding="utf-8")
    append_snapshot(path, "A", 42, now_ts=1000.0)
    assert _baseline(path, "A", now_ts=1010.0) == 42


def test_tail_lines_bounds_search(tmp_path):
    path = tmp_path / "h.jsonl"
    append_snapshot(path, "A", 10, now_ts=1000.0)  # 会被 tail=2 截掉
    append_snapshot(path, "B", 20, now_ts=1001.0)
    append_snapshot(path, "B", 30, now_ts=1002.0)
    assert _baseline(path, "A", now_ts=1010.0, tail=2) is None


def test_uses_project_scoped_default_path(tmp_path, monkeypatch):
    """未显式传 path 的调用方（db_checkers）拿到的是项目作用域文件。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.set_active_project(None)
    try:
        assert config.db_metrics_history_path() == tmp_path / "db_metrics_history.jsonl"
    finally:
        config.set_active_project(None)
