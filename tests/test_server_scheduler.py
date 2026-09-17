# tests/test_server_scheduler.py
"""S4 调度器：定时采集的到期判定与下次时刻。

**本文件只测纯函数** `due_projects` / `next_run_at` 与模块级共享采集锁：不连网、
不连 SSH、不碰真实时钟（AGENTS.md §2 第 2 条）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


def test_due_projects_window_is_left_open():
    """`fire_at` 恰等于 `now - GRACE` 时**不**跑（左端不含）。

    设计 §6 声称本套用例覆盖"（左开右闭）"，这条与下一条就是那个声称的依据：
    少了它们，把 `window_start < fire_at` 写成 `<=` 也不会有任何用例变红。
    """
    now = datetime(2026, 9, 18, 2, 10, 0, tzinfo=TZ)  # now - GRACE == 02:00:00 == fire_at
    assert scheduler.due_projects([_row("p-a", "02:00")], now) == []


def test_due_projects_window_is_right_closed():
    """`now` 恰等于 `fire_at`（整分整秒）时**要**跑（右端含）。"""
    now = datetime(2026, 9, 18, 2, 0, 0, tzinfo=TZ)  # now == fire_at
    assert scheduler.due_projects([_row("p-a", "02:00")], now) == ["p-a"]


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


def test_collection_lock_is_a_shared_plain_lock():
    """锁必须是**模块级、可复用**的同一把：两路采集靠它互斥。

    这里钉的是"模块级、能当普通不可重入锁用"（第二条断言就是非重入：重入锁会让
    ``acquire`` 返回 ``True``）。**路由在采集期间真的持锁**这条跨线程保证不在这里——
    那由 ``tests/test_server_web_monitoring.py`` 的假采集器用例驱动真实
    「立即采集」POST 来钉（本文件只碰锁对象、碰不到路由）。

    整段包在 ``try/finally`` 里：第二个断言若失败（典型是锁被误做成可重入，
    那次 ``acquire`` 其实已经成功），单次 ``release`` 会留下未释放的计数、
    污染后续用例。这里按"实际成功了几次"逐个释放，保证任何断言失败都不泄漏锁。
    """
    from iims_server import host_collect

    lock = host_collect.COLLECTION_LOCK
    acquired = 0
    try:
        first = lock.acquire(blocking=False)
        if first:
            acquired += 1
        assert first is True

        second = lock.acquire(blocking=False)
        if second:
            acquired += 1
        assert second is False
    finally:
        for _ in range(acquired):
            lock.release()

    # 释放后必须还能用（证明是普通锁、且没被留在持有状态）
    assert lock.acquire(blocking=False) is True
    lock.release()
