# iims_server/scheduler.py
"""S4 调度器（第一篇）：按项目定时采集主机 OS 指标。

设计见 `docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`。

**为什么是"一个每分钟 tick + 数据库驱动到期判断"，而不是"每个项目一个 cron job"**：
前者让"改配置"不需要管理 job 生命周期（下一个 tick 自动生效，没有"改了时刻但 job 没重排"
这类 bug），也让"不补跑"在**结构上**成立（窗口基于**今天**的 `fire_at`，晚起必然在窗口外）。

本任务（Task 3）只落地**纯函数** `due_projects` / `next_run_at`：不碰库、不碰时钟。
执行体 `run_due` 与 `start` / `stop` 属于后续任务（Task 5 / Task 6），待它们落地时再补进
``__all__``——`__all__` 里留未定义的名字会让 ``from scheduler import *`` 直接 AttributeError。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Iterable

from iims_server.dao import projects as projects_dao

__all__ = [
    "GRACE",
    "TICK_SECONDS",
    "due_projects",
    "next_run_at",
]

_logger = logging.getLogger(__name__)

#: 迟到的 tick 还认账的窗口。存在的唯一理由是"上一轮采集把 tick 挤掉"
#: （`max_instances=1`）：只匹配"当前分钟恰等"会让后面的项目被永久漏掉。
GRACE = timedelta(minutes=10)

#: tick 间隔（秒）。
TICK_SECONDS = 60


def _hour_minute(text: str) -> tuple[int, int] | None:
    """`"HH:MM"` → `(hour, minute)`；不合法返回 `None`（调用方按"这个项目跳过"处理）。

    正则**复用** `projects_dao.SCHEDULE_TIME_RE`，本文件不另写一份：DAO 里那处已经写了
    "只在服务端定义一处，两处各写一份正则迟早会漂移"——时刻的合法形态只有那一个权威。
    """
    match = projects_dao.SCHEDULE_TIME_RE.match(text or "")
    if match is None:
        return None
    hour_text, minute_text = match.group(0).split(":")
    return int(hour_text), int(minute_text)


def due_projects(rows: Iterable[Any], now: datetime) -> list[str]:
    """此刻该跑定时采集的项目 slug（**纯函数**：不碰库、不碰时钟）。

    三条同时成立才算到期：

    1. `schedule_enabled`；
    2. `schedule_time` 落在 `(now - GRACE, now]` 内（`fire_at` 用**今天**的日期）；
    3. `schedule_last_run_at` 的日期 ≠ 今天（今天还没跑过）。

    第 2 条的窗口是**左开右闭**且 `fire_at` 只借今天的日期，所以"窗口"不会变成补跑：
    服务器 09:00 才起来时 `fire_at` = 今天 02:00，早在 `now - GRACE` 之前 ⇒ 不跑。

    第 3 条用**字符串前缀**比日期，不做时区运算：`now_text()` 写回的 `last_run_at` 与本函数的
    `now` 都是本地时间表示，前 10 个字符就是本地日期。

    返回值**排序**，让同一 tick 内的执行顺序稳定（便于测试与看日志）。

    只许 `row["列名"]` 取值：入参既可能是 `sqlite3.Row` 也可能是测试里的普通 dict。
    """
    window_start = now - GRACE
    today = now.date().isoformat()
    due: list[str] = []
    for row in rows:
        if not row["schedule_enabled"]:
            continue
        parsed = _hour_minute(row["schedule_time"])
        if parsed is None:
            continue
        fire_at = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
        if not window_start < fire_at <= now:
            continue
        last_run_at = row["schedule_last_run_at"] or ""
        if last_run_at[:10] == today:
            continue
        due.append(row["slug"])
    return sorted(due)


def next_run_at(schedule_time: str, now: datetime) -> datetime | None:
    """下一次执行时刻（今天还没到就是今天，已过就是明天）；非法时刻返回 `None`。"""
    parsed = _hour_minute(schedule_time)
    if parsed is None:
        return None
    fire_at = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
    if fire_at <= now:
        fire_at += timedelta(days=1)
    return fire_at
