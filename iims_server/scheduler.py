# iims_server/scheduler.py
"""S4 调度器（第一篇）：按项目定时采集主机 OS 指标。

设计见 `docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`。

**为什么是"一个每分钟 tick + 数据库驱动到期判断"，而不是"每个项目一个 cron job"**：
前者让"改配置"不需要管理 job 生命周期（下一个 tick 自动生效，没有"改了时刻但 job 没重排"
这类 bug），也让"不补跑"在**结构上**成立（窗口基于**今天**的 `fire_at`，晚起必然在窗口外）。

Task 3 落地**纯函数** `due_projects` / `next_run_at`（不碰库、不碰时钟）；
Task 5 落地**单轮执行** `run_due`（开连接 → 挑到期项目 → 逐个采 → 写回 last-run）。
`start` / `stop` 属于 Task 6，待落地时再补进 ``__all__``——`__all__` 里留未定义的名字
会让 ``from scheduler import *`` 直接 AttributeError。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from iims_server import db, host_collect, paths
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import internal_scope

__all__ = [
    "GRACE",
    "TICK_SECONDS",
    "ScheduleRun",
    "due_projects",
    "next_run_at",
    "run_due",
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


@dataclass(frozen=True)
class ScheduleRun:
    """一个项目这一轮定时采集的结果（只用于日志与测试断言，**不落库**）。"""

    project_id: str
    ok: int
    failed: int
    error: str


def run_due(
    now: datetime | None = None,
    *,
    master_key: bytes | None = None,
    conn_factory: Callable[[Path], Any] = db.connect,
    collect: Callable[..., list[Any]] | None = None,
) -> list[ScheduleRun]:
    """跑一轮"到期的"定时采集，返回本轮真跑过的项目结果。

    **不包外层事务**：`collect_hosts` 内部的每个 DAO 调用自带一层事务
    （`insert_metrics` 等），外面再包一层就是嵌套——`db.transaction` 明确不可嵌套。

    `collect` / `now` / `conn_factory` 都是为了测试可注入（假采集器 + 假时钟），
    生产路径全部走默认值。

    用 `internal_scope()`（不受限）读候选：调度器要看到**所有**项目的调度配置，
    所以 `iims_server/scheduler.py` 在 `tests/test_server_scope.py::INTERNAL_ALLOWED` 白名单里。
    """
    moment = now or datetime.now().astimezone()
    scope = internal_scope()
    collector = collect or host_collect.collect_hosts

    conn = conn_factory(paths.db_file())
    try:
        due = due_projects(projects_dao.list_schedules(scope, conn), moment)
        results: list[ScheduleRun] = []
        for slug in due:
            result = _run_one(scope, conn, slug, moment, master_key, collector)
            if result is not None:
                results.append(result)
        return results
    finally:
        conn.close()


def _run_one(
    scope: Any,
    conn: Any,
    project_id: str,
    now: datetime,
    master_key: bytes | None,
    collect: Callable[..., list[Any]],
) -> ScheduleRun | None:
    """采一个项目。抢不到共享锁返回 `None`（**且不写 last-run**，留给窗口内后续 tick）。

    单项目的任何异常都在这里被吃掉并记进该项目的结果：**一轮里一个项目出问题
    绝不能让其他项目不跑**。
    """
    if not host_collect.COLLECTION_LOCK.acquire(blocking=False):
        _logger.info("定时采集：上一轮采集仍在运行，本轮跳过（%s）", project_id)
        return None
    try:
        ips = [
            asset.ip
            for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)
        ]
        if not ips:
            ok = failed = 0
            error = "没有已启用的主机"
        else:
            try:
                outcomes = collect(
                    scope, conn, project_id, ips, master_key=master_key, now=now
                )
            except host_collect.CredentialUnavailable as exc:
                # 凭据缺失/坏掉是"一个请求都不发"的失败方向，正是想要的
                ok = failed = 0
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
                _logger.exception("定时采集失败（%s）", project_id)
                ok = failed = 0
                error = f"采集失败：{exc}"
            else:
                ok = sum(1 for item in outcomes if item.ok)
                failed = len(outcomes) - ok
                error = next(
                    (item.error for item in outcomes if not item.ok and item.error), ""
                ) or ""

        projects_dao.set_schedule_state(
            scope, conn, project_id, ok=ok, failed=failed, error=error, now=now
        )
        return ScheduleRun(project_id, ok, failed, error)
    finally:
        host_collect.COLLECTION_LOCK.release()
