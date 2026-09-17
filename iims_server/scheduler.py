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

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, Callable, Iterable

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
        outcomes = collect(scope, conn, project_id, ips, master_key=master_key, now=now)
    except host_collect.CredentialUnavailable as exc:
        # 凭据缺失/坏掉是"一个请求都不发"的失败方向，正是想要的；文案原样透出（不加前缀）
        return ok, failed, str(exc)
    except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
        _logger.exception("定时采集失败（%s）", project_id)
        return ok, failed, f"采集失败：{exc}"

    ok = sum(1 for item in outcomes if item.ok)
    failed = len(outcomes) - ok
    # 生成器只产出**非空**的 error，所以不需要再补 `or ""`（那是永远走不到的死代码）
    return ok, failed, next(
        (item.error for item in outcomes if not item.ok and item.error), ""
    )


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
        return ScheduleRun(project_id, ok, failed, error)
    finally:
        host_collect.COLLECTION_LOCK.release()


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
    （见 `_has_fcntl`），所以能走到这里的进程一定拿得到 `fcntl`——于是本函数的 `None`
    只有一种含义：**锁正被另一个进程持有**。
    """
    import fcntl

    data_dir = paths.data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    # 用 "w" 而不是 "a"：锁文件**没有内容**，每次启动重写空文件即可，不必保留陈旧内容。
    handle = open(data_dir / "scheduler.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # 抢不到锁（EWOULDBLOCK/EAGAIN，或文件系统不支持 flock）——**任何** OSError
        # 都按"有别的进程在跑"处理：宁可这个副本不调度，也不能冒重复触发的风险。
        handle.close()
        return None
    return handle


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


def start(*, master_key: bytes | None = None) -> bool:
    """启动进程内调度器。抢不到文件锁（多副本）、或本平台没有 `fcntl`
    （多副本防线不成立）都返回 `False` 且**不启动**。

    幂等：已启动时直接返回 `True`，不重复 add_job（否则同一个 tick 会被注册多份）。
    """
    global _scheduler, _lock_handle, _master_key
    if _scheduler is not None:
        return True

    # 在碰锁**之前**就如实拒绝：没有 `fcntl` 就没有多副本防线，宁可不起，也不要重复触发采集。
    # 这条 warning 必须说真话——若走 `_acquire_process_lock` 的 `None` 分支，
    # 用户会看到"另一个进程持锁"，那是误报。
    if not _has_fcntl():
        _logger.warning(
            "定时采集调度器未启动：本平台没有 fcntl，无法保证只跑一个副本"
            "（宁可不起，也不要重复触发采集）"
        )
        return False

    _lock_handle = _acquire_process_lock()
    if _lock_handle is None:
        _logger.warning(
            "定时采集调度器未启动：另一个进程已持有 scheduler.lock（多副本？只允许一个）"
        )
        return False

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
    instance.start()
    _scheduler = instance
    _master_key = master_key
    _logger.info("定时采集调度器已启动（每 %s 秒检查一次到期项目）", TICK_SECONDS)
    return True


def stop() -> None:
    """停止调度器（**幂等**：没启动、或重复调用都不许抛）。

    释放文件锁是这里的关键动作——不回锁的话，容器重建/进程重启后的新副本会永远
    抢不到锁、定时采集**静默死掉**（比重复触发更隐蔽）。
    """
    global _scheduler, _lock_handle
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001 —— 关停失败不该影响进程退出
            _logger.exception("定时采集调度器关停时出错（已忽略）")
        _scheduler = None
    if _lock_handle is not None:
        try:
            _lock_handle.close()
        except Exception:  # noqa: BLE001
            pass
        _lock_handle = None
