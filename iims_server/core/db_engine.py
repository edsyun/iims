"""数据库巡检引擎：并发巡检多个实例并汇总为 DbInspectionReport。

与 core/engine.py 同构，公共编排流程见 core/inspection_runner.py；差异只在批次参数：
不分批、批间不休眠（DB 实例数量远小于 HTTP 目标，且单次连接已带超时），
默认并发 4（低于 HTTP 的 8）。
"""

from __future__ import annotations

import functools
from datetime import datetime
from typing import Callable

from . import db_checkers
from .config import DB_DEFAULT_CONCURRENCY
from .db_models import DbCheck, DbInspectionReport, DbInstance
from .inspection_runner import run_concurrent_inspection

__all__ = ["run_db_inspection"]

# on_progress(done, total, check)：done/total 为完成数与应检数，check 为刚完成的结果
ProgressCallback = Callable[[int, int, DbCheck], None]
# should_stop()：返回 True 表示请求提前停止
StopCheck = Callable[[], bool]


def run_db_inspection(
    instances: list[DbInstance],
    concurrency: int = DB_DEFAULT_CONCURRENCY,
    should_stop: StopCheck | None = None,
    on_progress: ProgressCallback | None = None,
    slow_sql_window: str | None = None,
    slow_sql_since: datetime | None = None,
) -> DbInspectionReport:
    """并发巡检全部 enabled 实例。

    - 只巡检 enabled 的实例；
    - 不分批、批间不休眠，一次性提交给 ThreadPoolExecutor(max_workers=concurrency)；
    - 每个实例完成后回调 on_progress(done, total, check)；
    - 提交前与每个任务完成后都会检查 should_stop()：返回 True 时置
      report.stopped=True，不再提交后续任务并取消尚未开始的任务，
      已在运行的任务自然完成；
    - 单实例异常由 _guard 兜底转为 fail，保证单点失败不中断整轮；
    - checks 按实例原始顺序（过滤 disabled 后）排序返回，便于 UI 对应行。

    ``slow_sql_window``：慢 SQL 分析窗口（`slow_audit_view.RANGES` 闭集键），
    服务端从 app_setting 现读后传入；None（桌面 / CLI 不传）= 采集层落到
    `DB_SLOW_SQL_WINDOW_DEFAULT`。经 ``functools.partial`` 绑定给
    `check_db_instance`，不改动 `run_concurrent_inspection` 的 check_one 契约。

    ``slow_sql_since``：上一轮巡检的开始时间（2026-12-08）。Doris 侧据此多算
    「本轮窗口执行次数」，供告警侧算慢 SQL 速率；None（桌面 / CLI / 首轮）= 不算。
    与 ``slow_sql_window`` 一样经 ``functools.partial`` 绑定，不扩散到引擎契约。
    """
    bindings: dict = {}
    if slow_sql_window:
        bindings["slow_sql_window"] = slow_sql_window
    if slow_sql_since is not None:
        bindings["slow_sql_since"] = slow_sql_since
    check_one = (
        functools.partial(db_checkers.check_db_instance, **bindings)
        if bindings else db_checkers.check_db_instance
    )
    return run_concurrent_inspection(
        instances,
        check_one=check_one,
        fail_check=lambda instance, message: DbCheck(
            instance=instance, verdict="fail", messages=[message]
        ),
        make_report=lambda: DbInspectionReport(started_at=datetime.now().astimezone()),
        concurrency=concurrency,
        should_stop=should_stop,
        on_progress=on_progress,
    )
