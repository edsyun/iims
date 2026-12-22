# iims_server/scheduler.py
"""S4 调度器（第一篇）：按项目定时采集主机 OS 指标。

设计见 `docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`。

**为什么是"一个每分钟 tick + 数据库驱动到期判断"，而不是"每个项目一个 cron job"**：
前者让"改配置"不需要管理 job 生命周期（下一个 tick 自动生效，没有"改了时刻但 job 没重排"
这类 bug），也让"不补跑"在**结构上**成立（窗口基于**今天**的 `fire_at`，晚起必然在窗口外）。

Task 3 落地**纯函数** `due_projects` / `next_run_at`（不碰库、不碰时钟）；
Task 5 落地**单轮执行** `run_due`（开连接 → 挑到期项目 → 逐个采 → 写回 last-run）；
Task 6 落地**进程内启停** `start` / `stop`（apscheduler 每分钟 tick + 多副本文件锁）。
"""

from __future__ import annotations

import errno
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable, Iterable

from iims_server.core.report import safe_name_component
from iims_server import (
    db,
    email_notify,
    executor,
    flink_collect,
    host_collect,
    k8s_collect,
    paths,
    rocketmq_collect,
    self_check,
    weekly_report,
)
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import internal_scope
from iims_server.reporter import xlsx_weekly

__all__ = [
    "GRACE",
    "ScheduledInspection",
    "TICK_SECONDS",
    "ScheduleRun",
    "WeeklyReportRun",
    "due_projects",
    "due_weekly_reports",
    "is_running",
    "runs_due",
    "next_run_at",
    "run_due",
    "run_weekly_reports",
    "start",
    "stop",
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


def due_projects(
    rows: Iterable[Any],
    now: datetime,
    *,
    last_run_field: str = "schedule_last_run_at",
    frequency: str = "daily",
) -> list[str]:
    """此刻该跑定时任务的项目 slug（**纯函数**：不碰库、不碰时钟）。

    三条同时成立才算到期：

    1. `schedule_enabled`；
    2. `fire_at` 落在 `(now - GRACE, now]` 内；
    3. `last_run_field` 那一列的"判重前缀"与当前不匹配（本轮还没跑过）。

    ``last_run_field`` 让**宿主采集**与**一键巡检**共用这一份到期判断（时刻只有一份配置），
    但各查各的 last-run 列——共用一列会出现"巡检跑了导致今天的采集被跳过"这种串台。

    ``frequency`` 决定 fire_at 与判重前缀的形态：

    - ``'daily'``（默认）：`fire_at` = 今天 `schedule_time`，判重前缀 = 日期（前 10 字符）。
      每天只跑一次，与历史行为一致。
    - ``'hourly'``：`fire_at` = 当前小时的整点（如 14:00），判重前缀 = 日期+小时（前 13 字符）。
      每小时跑一次，整点触发。

    第 2 条的窗口是**左开右闭**，所以"窗口"不会变成补跑：
    服务器 09:00 才起来时 daily 的 `fire_at` = 今天 02:00，早在 `now - GRACE` 之前 ⇒ 不跑；
    hourly 的 `fire_at` = 今天 09:00，恰在窗口内 ⇒ 跑（这是预期行为：整点触发）。

    第 3 条用**字符串前缀**比日期/小时，不做时区运算：`now_text()` 写回的 `last_run_at`
    与本函数的 `now` 都是本地时间表示。

    返回值**排序**，让同一 tick 内的执行顺序稳定（便于测试与看日志）。

    只许 `row["列名"]` 取值：入参既可能是 `sqlite3.Row` 也可能是测试里的普通 dict。
    """
    window_start = now - GRACE
    today = now.date().isoformat()
    # hourly 模式的判重前缀：日期 + "T" + 小时（如 "2026-11-07T14"）
    current_hour_prefix = f"{today}T{now.hour:02d}"
    due: list[str] = []
    for row in rows:
        if not row["schedule_enabled"]:
            continue
        # sqlite3.Row 没有 .get() 方法，用 try/except 处理可能缺失的字段
        try:
            row_frequency = row["schedule_frequency"] or "daily"
        except (IndexError, KeyError):
            row_frequency = "daily"
        # 调用方传入的 frequency 参数是"全局默认"，行级字段是"项目级覆盖"；
        # 行级优先（与 DAO 查询返回的字段一致）。
        effective_frequency = row_frequency if row_frequency in ("daily", "hourly") else frequency
        if effective_frequency == "hourly":
            # hourly 模式：fire_at = 当前小时的整点
            fire_at = now.replace(minute=0, second=0, microsecond=0)
            # 判重前缀：日期+小时（同小时内跑过就不再跑）
            dedup_prefix = current_hour_prefix
            dedup_len = 13  # len("2026-11-07T14")
        else:
            # daily 模式：保持原有逻辑
            parsed = _hour_minute(row["schedule_time"])
            if parsed is None:
                continue
            fire_at = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
            dedup_prefix = today
            dedup_len = 10  # len("2026-11-07")
        if not window_start < fire_at <= now:
            continue
        last_run_at = row[last_run_field] or ""
        if last_run_at[:dedup_len] == dedup_prefix:
            continue
        due.append(row["slug"])
    return sorted(due)


def next_run_at(
    schedule_time: str, now: datetime, *, frequency: str = "daily"
) -> datetime | None:
    """下一次执行时刻。

    - ``daily``：今天还没到就是今天，已过就是明天；非法时刻返回 `None`。
    - ``hourly``：当前小时的整点已过就是下一个整点（如 14:05 → 15:00）。
    """
    if frequency == "hourly":
        # hourly 模式：下一个整点
        fire_at = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        return fire_at
    # daily 模式：保持原有逻辑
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


def _moment(now: datetime | None) -> datetime:
    """本轮某一刻的"现在"。注入了 `now` 就用它（测试要确定性），否则读真实时钟——
    重算到期集合时必须用**新的**时刻，否则 02:05 该跑的项目在 02:00 那轮里永远算不到。"""
    return now if now is not None else datetime.now().astimezone()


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
    scope = internal_scope()
    # 默认实现是**分流入口**（而不是 `collect_hosts`）：定时路径必须与手动路径走同一条分流，
    # 否则 agent 主机会被塞进 SSH 采集，永远报连接失败。
    collector = collect or host_collect.dispatch_collection

    conn = conn_factory(paths.db_file())
    try:
        # 到期集合**每轮重算**，而不是开场算一次：本轮可能跑很久（几十台主机逐台 SSH），
        # 而 `max_instances=1` 会把轮次期间的 tick 全部压掉——如果只在开场算一次，一个
        # 02:05 到期的项目在 02:00 那轮里永远进不了候选，而且**什么都没写**（页面继续显示
        # 「还没跑过」、日志里也没有错误），等于静默丢掉一整天。
        #
        # `handled` 是终止的保证：抢不到锁的项目本轮**不写 last-run**（见 `_run_one`），
        # 重算后它仍然到期，没有这个集合就会原地重试到天荒地老。它同时保证每个项目每轮
        # 至多采一次。循环因此以**项目总数**封顶：每轮要么消费掉一个 `handled`，要么
        # `pending` 为空直接退出。
        handled: set[str] = set()
        results: list[ScheduleRun] = []
        while True:
            pending = [
                slug
                for slug in due_projects(
                    projects_dao.list_schedules(scope, conn), _moment(now)
                )
                if slug not in handled
            ]
            if not pending:
                break
            for slug in pending:
                handled.add(slug)
                result = _run_one(
                    scope, conn, slug, _moment(now), master_key, collector
                )
                if result is not None:
                    results.append(result)
        if results:
            # 链路收口（2026-11-08 日志设计 §6）：定时采集本轮跑了什么、结果如何。
            # 只在至少采了一个项目时打——绝大多数 tick 是空转，不值得一行日志。
            _logger.info(
                "定时采集完成：%d 个项目，主机成功 %d 失败 %d",
                len(results), sum(r.ok for r in results), sum(r.failed for r in results),
            )
        return results
    finally:
        conn.close()


# ---------- 周报定时邮件（迁移 0026，2026-11-13 设计 §5） ----------


@dataclass(frozen=True)
class WeeklyReportRun:
    """一轮周报定时发送的结果（`sent=False` 时 `error` 写明中文原因）。"""

    slug: str
    sent: bool
    error: str = ""


def due_weekly_reports(
    rows: Iterable[Any],
    now: datetime,
    *,
    grace: timedelta = GRACE,
) -> list[str]:
    """到期的周报定时邮件项目 slug 列表（**纯函数**，不碰库不碰时钟）。

    三道闸（与 :func:`due_projects` 同一骨架，配置与 last-run 独立）：
    ① `weekly_report_day`（ISO weekday）对上今天；② `now` 落在
    ``(scheduled, scheduled + grace]`` 窗口（窗口基于**今天**的到点时刻，晚起必然
    在窗口外 → "不补跑"在结构上成立）；③ `weekly_report_last_run_at` 的**日期部分
    != 今天**（同日判重：窗口内多个 tick 只发一封；发送失败也写了 run_at，本周
    不再重试——D2 口径，错误在监控页可见，下周再试）。
    """
    due: list[str] = []
    weekday = now.isoweekday()
    today = now.date().isoformat()
    for row in rows:
        try:
            day = int(row["weekly_report_day"])
        except (TypeError, ValueError):
            continue  # 坏配置按"这个项目跳过"（DAO 已挡，这里是纵深防御）
        if day != weekday:
            continue
        hm = _hour_minute(row["weekly_report_time"])
        if hm is None:
            continue
        scheduled = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        if not (scheduled < now <= scheduled + grace):
            continue
        if (row["weekly_report_last_run_at"] or "")[:10] == today:
            continue
        due.append(row["slug"])
    return due


def _send_one_weekly(
    scope,
    conn,
    slug: str,
    *,
    moment: datetime,
    send: Callable[..., Any] | None,
) -> WeeklyReportRun:
    """生成并发送一个项目的周报；**本函数自己吞掉所有 `Exception`**。

    单项目隔离的理由与 `_run_one` 相同：装配/渲染/发送都会失败，异常逃出去会中止
    整轮循环，**后面所有到期项目一个都不发**。状态在尝试后**总是写回**（成功也写
    `run_at`，失败写 `error`）——这是"同日判重"的依据，写状态失败只记日志。
    """
    error = ""
    try:
        project = projects_dao.get(scope, conn, slug)
        if project is None:
            raise RuntimeError("项目不存在")
        window = weekly_report.resolve_week(None, now=moment)
        report = weekly_report.build_weekly_report(scope, conn, project, window=window)
        content = xlsx_weekly.render_weekly_workbook(report)
        label = safe_name_component(project.name) or slug
        filename = f"{label}_weekly_{window.monday.isoformat()}.xlsx"
        sender = send or email_notify.send_weekly_report_email
        outcome = sender(
            slug, conn=conn, filename=filename, content=content,
            window_label=window.label,
        )
        if not outcome.sent:
            error = outcome.reason or "周报邮件发送失败"
    except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
        _logger.exception("项目 %s 的周报生成/发送失败（其它项目继续）", slug)
        error = f"周报生成/发送失败：{exc}"
    try:
        projects_dao.set_weekly_report_state(scope, conn, slug, error=error, now=moment)
    except Exception:  # noqa: BLE001 —— 状态写不进只记日志（同 set_schedule_state 口径）
        _logger.exception("项目 %s 的周报 last-run 写回失败", slug)
    return WeeklyReportRun(slug=slug, sent=not error, error=error)


def run_weekly_reports(
    now: datetime | None = None,
    *,
    conn_factory: Callable[[Path], Any] = db.connect,
    send: Callable[..., Any] | None = None,
) -> list[WeeklyReportRun]:
    """跑一轮"到期的"周报定时邮件，返回每个已处理项目的结果。

    与宿主采集（:func:`run_due`）/ 一键巡检（:func:`runs_due`）共用"每分钟 tick +
    数据库到期判断"骨架，但**配置与 last-run 完全独立**（迁移 0026 第三组列）。
    `send` / `now` / `conn_factory` 供测试注入，生产路径全走默认值
    （SMTP 密码由 `email_notify.load_smtp_config` 自取密钥，本层不经手 master_key）。
    """
    scope = internal_scope()
    moment = _moment(now)
    conn = conn_factory(paths.db_file())
    results: list[WeeklyReportRun] = []
    try:
        rows = projects_dao.list_weekly_report_schedules(scope, conn)
        for slug in due_weekly_reports(rows, moment):
            results.append(
                _send_one_weekly(scope, conn, slug, moment=moment, send=send)
            )
        if results:
            _logger.info(
                "周报定时发送完成：%d 个项目，成功 %d",
                len(results), sum(1 for r in results if r.sent),
            )
        return results
    finally:
        conn.close()


#: 定时巡检**没有操作者**：`inspection_run.triggered_by` 存 NULL、审计的 `user_id` 留空。
#: 刻意不种一个假用户行（见 v11 迁移的说明：那会让 `init` 跳过首个超管、污染用户列表）。
TRIGGERED_BY_SYSTEM = None


@dataclass(frozen=True)
class ScheduledInspection:
    """定时巡检结果。跳过时记录原因，若已创建轮次则附上其 ID。"""

    slug: str
    run_id: int | None
    skipped: str = ""
    error: str = ""


def runs_due(
    now: datetime | None = None,
    *,
    conn_factory: Callable[[Path], Any] = db.connect,
    start: Callable[..., executor.RunStart] | None = None,
    is_busy: Callable[[], bool] | None = None,
    lock: Any = None,
) -> list[ScheduledInspection]:
    """跑一轮"到期的"**一键巡检**（HTTP + DB + 主机），返回每个到期项目的结果。

    与宿主定时采集（:func:`run_due`）共用同一份 `schedule_enabled` / `schedule_time`，
    但**各记各的 last-run**（`inspect_last_run_at`）：共用一列会让"巡检跑了"把"今天的采集"
    顶掉。到期判断复用纯函数 :func:`due_projects`（每天一次、10 分钟宽限、不补跑）。

    Args:
        now: 假时钟（测试注入）。
        conn_factory: 连接工厂（测试注入）。
        start: 起一轮巡检的实现，默认 :func:`iims_server.executor.start_run`。
            返回轮次 ID 与跳过原因。
        is_busy: 判断"巡检执行器是否正忙"（默认读 `executor.INSPECTION_LOCK`）。
            巡检是**全局并发 1**：正忙时记录原因，宽限窗口内可在下一 tick 重试。
        lock: 兼容旧签名（测试里曾传 `lock=`）；给了就按"锁对象"判忙。

    **单项目隔离**：任一项目起不来都只记它自己的 error，不影响其它到期项目。
    """
    scope = internal_scope()
    starter = start or executor.start_run_with_status
    if is_busy is None:
        busy = (lambda: lock.locked()) if lock is not None else executor.INSPECTION_LOCK.locked
    else:
        busy = is_busy

    moment = _moment(now)
    conn = conn_factory(paths.db_file())
    results: list[ScheduledInspection] = []
    try:
        rows = projects_dao.list_inspection_schedules(scope, conn)
        # tick 开始就正忙时只登记原因，避免每分钟为每个项目插入 skipped 行。
        # tick 内以启动入口的实际抢锁结果为准。
        busy_at_tick = busy()
        for slug in due_projects(rows, moment, last_run_field="inspect_last_run_at"):
            try:
                if busy_at_tick:
                    reason = "巡检执行器正忙（有其它轮次在跑），这一轮跳过"
                    projects_dao.set_inspect_state(scope, conn, slug, error=reason)
                    results.append(ScheduledInspection(slug=slug, run_id=None, skipped=reason))
                    continue
                outcome = starter(
                    slug, "http", TRIGGERED_BY_SYSTEM, conn=conn, ip="",
                    triggered_by="scheduler",
                )
            except Exception as exc:  # noqa: BLE001 —— 单项目隔离：一个起不来不影响别人
                _logger.exception("项目 %s 的定时巡检起不来（其它项目继续）", slug)
                message = f"起不来：{exc}"
                projects_dao.set_inspect_state(scope, conn, slug, error=message)
                results.append(ScheduledInspection(slug=slug, run_id=None, error=message))
                continue
            if outcome.skipped:
                projects_dao.set_inspect_state(scope, conn, slug, error=outcome.skipped)
                results.append(ScheduledInspection(slug=slug, run_id=outcome.run_id, skipped=outcome.skipped))
                continue
            projects_dao.set_inspect_state(
                scope, conn, slug, run_at=moment.isoformat(timespec="seconds"), error=""
            )
            _logger.info("项目 %s 的定时巡检已启动：run_id=%s", slug, outcome.run_id)
            results.append(ScheduledInspection(slug=slug, run_id=outcome.run_id))
        return results
    finally:
        conn.close()


def _collect_one(
    scope: Any,
    conn: Any,
    project_id: str,
    now: datetime,
    master_key: bytes | None,
    collect: Callable[..., list[Any]],
) -> tuple[int, int, str]:
    """取清单 + 采集一个项目，返回 `(ok, failed, error)`；**本函数自己吞掉所有 `Exception`**。

    为什么"取主机清单"也算采集的一部分、必须在这里被包住：`list_assets` 也会失败
    （典型是瞬时的 `sqlite3.OperationalError`，如 `BEGIN IMMEDIATE` 忙等超时）。若让它的
    异常逃到 `_run_one` 之外，整轮 `run_due` 的循环就会中止，**后面所有到期项目一个都不跑**——
    这正是"单项目隔离"要堵的洞。

    `ok` / `failed` 只在开头初始化一次：所有失败分支都保持 `0 / 0`，只有成功分支才覆盖。
    """
    ok = failed = 0
    try:
        ips = [
            asset.ip
            for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)
        ]
    except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
        _logger.exception("定时采集：取主机清单失败（%s）", project_id)
        return ok, failed, f"取主机清单失败：{exc}"

    if not ips:
        return ok, failed, "没有已启用的主机"

    try:
        result = collect(
            scope, conn, project_id, ips, master_key=master_key, now=now, kind="scheduled"
        )
    except host_collect.CredentialUnavailable as exc:
        # 凭据缺失/坏掉是"一个请求都不发"的失败方向，正是想要的；文案原样透出（不加前缀）
        return ok, failed, str(exc)
    except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
        _logger.exception("定时采集失败（%s）", project_id)
        return ok, failed, f"采集失败：{exc}"

    outcomes = result.outcomes
    ok = sum(1 for item in outcomes if item.ok)
    # 待上报**不计失败**：它是"已受理、等主机回话"，不是错误（设计 §6 的调用点表）
    failed = len(outcomes) - ok
    # 生成器只产出**非空**的 error，所以不需要再补 `or ""`（那是永远走不到的死代码）
    error = next((item.error for item in outcomes if not item.ok and item.error), "")
    if result.pending:
        note = f"{len(result.pending)} 台为上报模式，已下发采集请求（等待主机上报）"
        error = f"{error}；{note}" if error else note
    return ok, failed, error


def _run_one(
    scope: Any,
    conn: Any,
    project_id: str,
    now: datetime,
    master_key: bytes | None,
    collect: Callable[..., list[Any]],
) -> ScheduleRun | None:
    """采一个项目：**抢锁 → 采集 → 写回 → 返回**。抢不到共享锁返回 `None`（且不写 last-run）。

    单项目的任何异常都在这里被吃掉并记进该项目的结果：**一轮里一个项目出问题
    绝不能让其他项目不跑**。因此除 `BaseException`（`KeyboardInterrupt` / `SystemExit`）外，
    没有任何异常能穿出本函数——`_collect_one` 和下面的写回都各自吞掉了 `Exception`。
    """
    if not host_collect.COLLECTION_LOCK.acquire(blocking=False):
        _logger.info("定时采集：上一轮采集仍在运行，本轮跳过（%s）", project_id)
        return None
    try:
        ok, failed, error = _collect_one(
            scope, conn, project_id, now, master_key, collect
        )
        try:
            projects_dao.set_schedule_state(
                scope, conn, project_id, ok=ok, failed=failed, error=error, now=now
            )
        except Exception:  # noqa: BLE001 —— 写状态失败也不许让整轮挂掉
            # 写状态失败时**不再尝试写一次"写失败"**（递归只会更糟）。吞掉它是安全的：
            # `schedule_last_run_at` 因此没落库 ⇒ 后续 tick 在既有的 10 分钟窗口内还会重试
            # 该项目，窗口一关就等到明天——重试次数有界，不会死循环，也不会刷状态。
            _logger.exception("定时采集：写回采集状态失败（%s）", project_id)
    finally:
        host_collect.COLLECTION_LOCK.release()

    # Flink / RocketMQ / K8s 定时车道（车道 a）在 COLLECTION_LOCK **之外**跑（2026-11-11 移出）：
    # 只写裸指标（flink_metrics / zk_metrics / rocketmq_metrics / k8s_metrics /
    # metric_timeseries），不调 verdict()、不写 check 表、不发通知；
    # 各有独立锁（*_COLLECT_LOCK，非阻塞），抢不到跳过且不写 last-run。
    # 此前攥着主机采集的全局锁做 KubeSphere/NodePort 网络探测，会把**所有项目**的
    # 主机定时/手动采集堵在锁上——与 `rocketmq_collect` 独立成锁的分工理由相抵。
    # 车道边界由 tests/test_flink_lane_split.py、tests/test_rocketmq_collect.py 与
    # tests/test_k8s_lane_split.py 钉住。
    try:
        flink_collect.dispatch(
            scope, conn, project_id,
            run_id=None,  # 定时车道：不判级
            master_key=master_key,
            now=now,
            blocking=False,  # 非阻塞：抢不到跳过
        )
    except Exception:  # noqa: BLE001 —— Flink 采集失败不影响主机采集结果
        _logger.exception("定时采集：Flink 链路采集失败（%s，已忽略）", project_id)
    try:
        rocketmq_collect.dispatch(
            scope, conn, project_id,
            run_id=None,  # 定时车道：不判级
            master_key=master_key,
            now=now,
            blocking=False,  # 非阻塞：抢不到跳过
        )
    except Exception:  # noqa: BLE001 —— RocketMQ 采集失败不影响主机采集结果
        _logger.exception("定时采集：RocketMQ 集群采集失败（%s，已忽略）", project_id)
    try:
        k8s_collect.dispatch(
            scope, conn, project_id,
            run_id=None,  # 定时车道：不判级
            master_key=master_key,
            now=now,
            blocking=False,  # 非阻塞：抢不到跳过
        )
    except Exception:  # noqa: BLE001 —— K8s 采集失败不影响主机采集结果
        _logger.exception("定时采集：K8s 集群采集失败（%s，已忽略）", project_id)
    return ScheduleRun(project_id, ok, failed, error)


#: 进程内调度器实例（模块级单例）。`None` = 未启动。
_scheduler: Any = None

#: 持有中的 `scheduler.lock` 文件句柄。**必须活到进程退出/`stop()`**：句柄一关，
#: `flock` 就释放，多副本防线立刻失效。
_lock_handle: IO[str] | None = None

#: 主密钥（解密 SSH 凭据用），由 `start()` 注入、`_tick` 读取。
_master_key: bytes | None = None


def _has_fcntl() -> bool:
    """本平台是否有 `fcntl`（多副本文件锁的前提）。独立成函数是为了让"没有它"这条
    分支**可被测试**——否则它只会在非 Unix 平台上出现，等于永远没有覆盖。"""
    try:
        import fcntl  # noqa: F401
    except ImportError:
        return False
    return True


def _acquire_process_lock() -> IO[str] | None:
    """抢数据目录里的 `scheduler.lock`（排他、非阻塞）。抢不到返回 `None`。

    **为什么用文件锁而不是"只跑单 worker"**：`_cmd_serve` 只能挡住 `--workers > 1`
    这一个入口；`docker compose` 起两个副本是**两个独立进程**，谁也不知道谁存在。
    排他文件锁是唯一由内核仲裁、跨进程生效的机制，且进程崩溃时锁会被内核自动释放
    （不会留下"锁文件还在但持有者已死"的假占用）。

    `fcntl` 只在 Unix 上存在。没有它的平台由 `start()` 在更早处**如实拒绝启动**
    （见 `_has_fcntl`），所以能走到这里的进程一定拿得到 `fcntl`。

    `None` 有**两种**含义，本函数按 `errno` 分别记中文日志（调用方拿不到 errno，
    再补一句含糊的 warning 只会盖掉真正的原因）：**锁正被另一个进程持有**，
    或**这个文件系统不支持 `flock`**（NFS 常报 `ENOLCK` / `EOPNOTSUPP`）。两种都
    不启动——宁可这个副本不调度，也不能冒重复触发的风险；但排查方向完全不同，
    日志必须说清是哪一种。
    """
    import fcntl

    data_dir = paths.data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    # 用 "w" 而不是 "a"：锁文件**没有内容**，每次启动重写空文件即可，不必保留陈旧内容。
    handle = open(data_dir / "scheduler.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            # 锁**被持有**：非阻塞抢锁失败的正规含义（Linux 上两者同值）。
            _logger.warning(
                "定时采集调度器未启动：另一个进程已持有 scheduler.lock（多副本？只允许一个）"
            )
        else:
            # 锁**没被持有**，是这种文件系统压根不支持 flock。说成"另一个进程持锁"
            # 会把人引到完全错误的方向（以为有个副本在跑，实际一个都没有）。
            _logger.warning(
                "定时采集调度器未启动：本文件系统不支持 flock（errno=%s），"
                "无法保证只跑一个副本（宁可不起，也不要重复触发采集）",
                exc.errno,
            )
        return None
    return handle


def _release_process_lock() -> None:
    """关掉并清空持有中的 `scheduler.lock` 句柄——`flock` 随句柄关闭而释放。

    抽成函数是因为**两条路径**都要还锁：正常 `stop()`，以及 `start()` 中途失败。
    失败路径尤其不能漏：`flock` 是按"打开的文件描述"计数的，同一个进程第二次 open
    一样抢不到自己持有的锁，不还的话重试 `start()` 会把原因误报成"另一个进程持锁"。
    """
    global _lock_handle
    if _lock_handle is None:
        return
    try:
        _lock_handle.close()
    except Exception:  # noqa: BLE001 —— 关句柄失败不该影响调用方（stop / 启动失败清理）
        _logger.exception("关闭 scheduler.lock 句柄时出错（已忽略）")
    _lock_handle = None


def _tick() -> None:
    """apscheduler 调用的入口。**整体 try/except**：绝不让异常打断调度器。

    实测 apscheduler 3.11 自己会捕获 job 异常并**继续**后续触发（不是这一轮之后就停），
    但这里仍然整体兜住，理由是：不把"调度器不会因异常停摆"寄托在第三方实现细节上
    （换执行器 / 换大版本都可能变），并且日志文案要由我们给中文上下文。吞掉异常后
    下一轮 tick 照常尝试——采集失败本来就是"留给下一轮"的语义。
    """
    try:
        run_due(master_key=_master_key)
    except Exception:  # noqa: BLE001 —— 调度器必须活着，失败留给下一轮
        _logger.exception("定时采集这一轮整体失败（下一轮会照常尝试）")
    # 同一个 tick 里也跑"到点的一键巡检"（S4 第二篇）：两件事各自吞异常、互不牵连。
    try:
        runs_due()
    except Exception:  # noqa: BLE001 —— 同上，巡检失败留给下一轮
        _logger.exception("定时巡检这一轮整体失败（下一轮会照常尝试）")


def _retention_tick() -> None:
    """数据保留清理（B4）的调度入口：每天 02:30 触发一次。

    延迟导入 `retention`（它只在这里用，纯函数测试不依赖它）；清理本身幂等，
    内部已按批次提交、失败只记日志（见 `retention.run_retention_cleanup`）。
    失败/成功同时写 `system_health['retention_error']`（自监控设计 §6 C4）：
    失败留在库上由自检推送，成功清空——状态语义是「当前未恢复的异常」。
    """
    try:
        from . import retention

        deleted = retention.run_retention_cleanup()
        _logger.info("数据保留清理完成：%s", deleted)
        conn = db.connect(paths.db_file())
        try:
            self_check.set_state(conn, "retention_error", "")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 调度器必须活着，失败留给明天
        _logger.exception("数据保留清理这一轮失败（明天会照常尝试）")
        try:
            conn = db.connect(paths.db_file())
            try:
                self_check.set_state(conn, "retention_error", str(exc)[:300])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 —— 状态写不进只记日志
            _logger.exception("retention_error 状态写回失败")


def _self_check_tick() -> None:
    """服务端自监控（迁移 0028）的调度入口：每 5 分钟检查一次，异常推系统 webhook。

    整体 try/except 与 `_tick` 同款（`run_self_check` 内部已兜底，这里再包一层
    是防"连接都开不了"这类早期失败逃出去）。
    """
    try:
        self_check.run_self_check()
    except Exception:  # noqa: BLE001 —— 调度器必须活着
        _logger.exception("服务端自检这一轮整体失败（下一轮会照常尝试）")


def _api_call_stats_tick() -> None:
    """接口调用分析（迁移 0032）的调度入口：每天 03:10 聚合上一天的 Call API 行。

    兜底分两层（与 `_retention_tick` 同款骨架）：跑批内部**逐项目隔离**——单项目
    失败写它自己的 `api_daily_last_error`（自监控 C6 读它），不影响其它项目；
    整轮崩溃（连库都开不了之类）才写全局 `system_health['api_daily_error']`，
    成功清空——状态语义是「当前未恢复的异常」。
    """
    try:
        from . import api_call_stats

        results = api_call_stats.run_daily()
        failed = [r["slug"] for r in results if r["error"]]
        _logger.info(
            "接口调用跑批完成：%d 个项目，失败 %d", len(results), len(failed)
        )
        conn = db.connect(paths.db_file())
        try:
            self_check.set_state(conn, "api_daily_error", "")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 调度器必须活着，失败留给明天
        _logger.exception("接口调用跑批这一轮失败（明天会照常尝试）")
        try:
            conn = db.connect(paths.db_file())
            try:
                self_check.set_state(conn, "api_daily_error", str(exc)[:300])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 —— 状态写不进只记日志
            _logger.exception("api_daily_error 状态写回失败")


def _weekly_report_tick() -> None:
    """周报定时邮件（迁移 0026）的调度入口：每分钟 tick，到期才真发。

    整体 try/except 与 `_tick` 同款。残余风险说明：若发送成功之后、状态写回之前
    整体崩溃（进程被杀），同日判重会失效、下一 tick 可能重发一封——与其它 tick 的
    "至少一次"语义一致，周报是订阅类，重复一封可接受。
    """
    try:
        run_weekly_reports()
    except Exception:  # noqa: BLE001 —— 调度器必须活着
        _logger.exception("周报定时发送这一轮整体失败（同日判重挡重复，下周窗口兜底）")


def _sync_check_tick() -> None:
    """数据同步对账（迁移 0033）的调度入口：每分钟 tick，到期才真跑。

    与周报 tick 同为 60s 轮询——到期判断全在 `sync_check.due_sync_checks` 纯函数
    （项目级时刻，同日判重），tick 白跑只是一次轻量 SELECT。兜底分两层
    （与 `_api_call_stats_tick` 同款骨架）：跑批内部逐项目隔离（链路级失败折成
    run error + 项目列 `sync_check_last_error`，自监控 C8 读它）；整轮崩溃才写全局
    `system_health['sync_check_error']`（C9），成功清空。
    """
    try:
        from . import sync_check

        results = sync_check.run_due_sync_checks()
        failed = [r["slug"] for r in results if r["error"]]
        _logger.info(
            "数据对账跑批完成：%d 个项目到期，执行失败 %d", len(results), len(failed)
        )
        conn = db.connect(paths.db_file())
        try:
            self_check.set_state(conn, "sync_check_error", "")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 调度器必须活着，失败留给下一轮 tick
        _logger.exception("数据对账跑批这一轮失败（下一轮会照常尝试）")
        try:
            conn = db.connect(paths.db_file())
            try:
                self_check.set_state(conn, "sync_check_error", str(exc)[:300])
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 —— 状态写不进只记日志
            _logger.exception("sync_check_error 状态写回失败")


def start(*, master_key: bytes | None = None) -> bool:
    """启动进程内调度器。抢不到文件锁（多副本）、本平台没有 `fcntl`
    （多副本防线不成立）、或启动**中途失败**（apscheduler 构造 / 注册 / `start()` 抛异常）
    都返回 `False` 且**不启动**；中途失败还会把已抢到的锁还回去，让重试拿到准确原因。

    幂等：已启动时直接返回 `True`，不重复 add_job（否则同一个 tick 会被注册多份）。
    """
    global _scheduler, _lock_handle, _master_key
    if _scheduler is not None:
        # 已启动时**参数 `master_key` 会被默默忽略**：调度器只在装配期（app 启动）用一把
        # 密钥起一次，本函数不负责"给运行中的调度器换密钥"。真要换得先 stop() 再 start()，
        # 别指望这一行能把新密钥灌进正在跑的 tick。
        return True

    # 在碰锁**之前**就如实拒绝：没有 `fcntl` 就没有多副本防线，宁可不起，也不要重复触发采集。
    # 必须专门判一次，而不是让 `_acquire_process_lock` 里的 `import fcntl` 自己失败——那条路
    # 是未捕获的 ImportError，会把"平台不支持"报成启动崩溃，而不是一行能读懂的中文日志。
    if not _has_fcntl():
        _logger.warning(
            "定时采集调度器未启动：本平台没有 fcntl，无法保证只跑一个副本"
            "（宁可不起，也不要重复触发采集）"
        )
        return False

    _lock_handle = _acquire_process_lock()
    if _lock_handle is None:
        # 具体原因（被别的进程持有 / 文件系统不支持 flock）已由 `_acquire_process_lock`
        # 按 errno 分别记进日志——这里**刻意不再补一句**，否则又会把两种原因混成一种。
        return False

    # 构造/注册/启动整段包在 try 里：中途任何异常都必须**把锁还回去**。`flock` 是按
    # "打开的文件描述"计的，同一个进程第二次 open 一样抢不到自己持有的锁——不还锁的话
    # 重试 `start()` 会看到 `None`，日志把原因误报成"另一个进程持锁"，而且 `_lock_handle`
    # 被覆盖成 `None`，唯一引用也丢了（CPython 靠 GC 回收 fd 侥幸自愈，不是设计）。
    # 延迟导入也放进 try：apscheduler 缺失同样属于"启动没成"，不该漏锁。
    instance: Any = None
    try:
        # 延迟导入：apscheduler 只在真正需要起调度器时才要求存在，`import iims_server.scheduler`
        # 本身（纯函数/单轮执行用例）不依赖它。
        from apscheduler.schedulers.background import BackgroundScheduler

        # 局部名用 `instance` 而不是 `scheduler`：后者会**遮蔽模块名**，本文件后续若要引用
        # 模块级的东西（或测试 monkeypatch 模块属性）就会读到这个局部对象，排查起来极绕。
        instance = BackgroundScheduler()
        instance.add_job(
            _tick,
            "interval",
            seconds=TICK_SECONDS,
            id="host-collect-tick",
            # max_instances=1：上一轮还没跑完时本轮直接跳过（配合 `run_due` 内部的
            # COLLECTION_LOCK，双层防重入）。coalesce=True：积压的多次触发合并成一次，
            # 不做"补跑"——补跑会与窗口语义打架。
            max_instances=1,
            coalesce=True,
        )
        # 数据保留清理（B4）：每天凌晨 02:30（低峰期）跑一次分级清理。
        # misfire_grace_time 给足余量：进程恰好在 02:30 重启时，醒来后 1 小时内补跑一次
        # （清理幂等，重复跑无害；真正漏一天也没事，第二天会追上）。
        instance.add_job(
            _retention_tick,
            "cron",
            hour=2,
            minute=30,
            id="retention-cleanup",
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        # 接口调用分析（迁移 0032）：每天凌晨 03:10 聚合**上一天**的 Call API 行——
        # 低峰期且错开 02:30 的保留清理（同宿主 SQLite，两个 cron 不重叠）。跑批幂等
        # （先删后写），misfire 1 小时内补跑一次无害；错过不补跑，手动补算兜底。
        instance.add_job(
            _api_call_stats_tick,
            "cron",
            hour=3,
            minute=10,
            id="api-call-stats-tick",
            misfire_grace_time=3600,
            coalesce=True,
            max_instances=1,
        )
        # 周报定时邮件（迁移 0026）：与 host-collect-tick 同为 60s tick——到期判断
        # 全在 `due_weekly_reports` 纯函数（同日判重挡重复发送），tick 白跑只是一次
        # 轻量 SELECT。单独注册（不并进 `_tick`）：失败互不牵连，id 稳定便于排查。
        instance.add_job(
            _weekly_report_tick,
            "interval",
            seconds=TICK_SECONDS,
            id="weekly-report-tick",
            max_instances=1,
            coalesce=True,
        )
        # 数据同步对账（迁移 0033）：同为 60s tick + `due_sync_checks` 纯函数到期判断
        # （项目级时刻默认 03:30，错开 02:30 保留清理 / 03:10 接口跑批——对账是重查询，
        # 同刻叠跑会加倍数据库压力）。单独注册：失败与其它 tick 互不牵连。
        instance.add_job(
            _sync_check_tick,
            "interval",
            seconds=TICK_SECONDS,
            id="sync-check-tick",
            max_instances=1,
            coalesce=True,
        )
        # 服务端自监控（迁移 0028）：每 5 分钟一轮轻量 SELECT，异常推系统 webhook
        # （未配置则纯落库）。结构性边界见 self_check 模块 docstring §3。
        instance.add_job(
            _self_check_tick,
            "interval",
            seconds=self_check.SELF_CHECK_TICK_SECONDS,
            id="self-check-tick",
            max_instances=1,
            coalesce=True,
        )
        instance.start()
    except Exception:  # noqa: BLE001 —— 启动失败要如实返回 False，且必须还锁
        _logger.exception("定时采集调度器启动失败（已释放 scheduler.lock，可重试）")
        _release_process_lock()
        if instance is not None:
            # `start()` 可能已经起了线程/执行器，半成品也要尽量收掉；收不掉只记日志，
            # 不能盖掉上面那条真正的原因。
            try:
                instance.shutdown(wait=False)
            except Exception:  # noqa: BLE001
                _logger.exception("定时采集调度器启动失败后清理半成品时出错（已忽略）")
        # `_scheduler` 只在启动**完全成功**后才赋值，所以失败路径上它保持 `None`。
        return False

    _scheduler = instance
    _master_key = master_key
    _logger.info("定时采集调度器已启动（每 %s 秒检查一次到期项目）", TICK_SECONDS)
    return True


def stop() -> None:
    """停止调度器（**幂等**：没启动、或重复调用都不许抛）。

    释放文件锁是这里的关键动作——不回锁的话，容器重建/进程重启后的新副本会永远
    抢不到锁、定时采集**静默死掉**（比重复触发更隐蔽）。
    """
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001 —— 关停失败不该影响进程退出
            _logger.exception("定时采集调度器关停时出错（已忽略）")
        _scheduler = None
    _release_process_lock()
    # 本函数刻意**不清** `_master_key`：它只在"本进程还活着"的范围内有用，进程一退引用
    # 自然消失（没有跨进程泄漏面），而 `start()` 下次启动时本来就会重新赋值——清了只是
    # 多出一处需要维护的状态。


def is_running() -> bool:
    """进程内调度器是否已启动（`_scheduler` 非空）。

    给 `lifespan` 判定"调度器是不是**本 app** 起的"用：`_scheduler` 是进程级单例，
    嵌套/重叠的 app 退出时若无条件 `stop()`，会把别的 app 正在跑的调度器与文件锁收掉。
    """
    return _scheduler is not None
