# tests/test_server_scheduler.py
"""S4 调度器（第一篇：定时采集）。

**本文件只测纯函数与可注入的执行体**：不连网、不连 SSH、不碰真实时钟
（AGENTS.md §2 第 2 条）。apscheduler 本身不测内部，只测"注册了一个 job + stop 幂等"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from iims_server import scheduler

TZ = timezone(timedelta(hours=8))


def _now(hh: int, mm: int) -> datetime:
    return datetime(2026, 9, 18, hh, mm, 30, tzinfo=TZ)


def _row(slug: str, time: str, *, enabled: int = 1, last: str = "") -> dict:
    return {
        "slug": slug,
        "schedule_enabled": enabled,
        "schedule_time": time,
        "schedule_last_run_at": last,
    }


def test_due_projects_matches_exact_minute():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_disabled():
    rows = [_row("p-a", "02:00", enabled=0)]
    assert scheduler.due_projects(rows, _now(2, 0)) == []


def test_due_projects_window_covers_a_late_tick():
    """tick 被上一轮采集挤掉（02:00 那轮还在跑）时，02:08 必须仍然认账。

    这是"窗口"存在的**唯一理由**：只匹配"当前分钟恰等"会让 02:05 该跑的
    项目被 02:00 那轮永久漏掉。
    """
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 8)) == ["p-a"]


def test_due_projects_window_closes_after_grace():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 11)) == []


def test_due_projects_does_not_catch_up_after_restart():
    """服务器 09:00 才起来：今天的 02:00 早已在窗口外 ⇒ **不补跑**。"""
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(9, 0)) == []


def test_due_projects_skips_when_already_ran_today():
    rows = [_row("p-a", "02:00", last="2026-09-18T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 3)) == []


def test_due_projects_runs_again_next_day():
    rows = [_row("p-a", "02:00", last="2026-09-17T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_bad_time_and_sorts():
    rows = [
        _row("p-z", "02:00"),
        _row("p-a", "02:00"),
        _row("p-bad", "25:00"),
        _row("p-empty", ""),
    ]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a", "p-z"]


def test_due_projects_midnight_wrap_is_not_late_arrival():
    """`fire_at` 用**今天**的日期 ⇒ `schedule_time` 落在 23:5x 的项目，
    在次日 00:0x 不会被当成"迟到的 23:58"补跑（与设计 §4.2 的已知边界一致）。"""
    rows = [_row("p-a", "23:58")]
    assert scheduler.due_projects(rows, datetime(2026, 9, 19, 0, 2, tzinfo=TZ)) == []


def test_next_run_at_today_and_tomorrow():
    assert scheduler.next_run_at("03:15", _now(2, 0)) == datetime(
        2026, 9, 18, 3, 15, tzinfo=TZ
    )
    assert scheduler.next_run_at("02:00", _now(2, 0)) == datetime(
        2026, 9, 19, 2, 0, tzinfo=TZ
    )


def test_next_run_at_none_for_bad_time():
    assert scheduler.next_run_at("25:00", _now(2, 0)) is None
