"""巡检引擎：并发巡检多个目标并汇总为 InspectionReport。

公共编排流程（分批、并发、协作式停止、进度回调、顺序汇总）见
core/inspection_runner.py；本模块只保留 HTTP 目标特有的批次参数。
"""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from . import checkers
from .config import DEFAULT_CONCURRENCY
from .inspection_runner import run_concurrent_inspection
from .models import InspectionReport, Target, TargetCheck

__all__ = ["run_inspection"]

# 每批次处理的目标数量
BATCH_SIZE = 10
# 批次之间的休眠秒数：分批 + 批间休眠，避免对服务器造成过大压力
BATCH_PAUSE_SECONDS = 1.0

# on_progress(done, total, check)：done/total 为完成数与应检数，check 为刚完成的结果
ProgressCallback = Callable[[int, int, TargetCheck], None]
# should_stop()：返回 True 表示请求提前停止
StopCheck = Callable[[], bool]


def run_inspection(
    targets: list[Target],
    concurrency: int = DEFAULT_CONCURRENCY,
    should_stop: StopCheck | None = None,
    on_progress: ProgressCallback | None = None,
) -> InspectionReport:
    """并发巡检全部 enabled 目标。

    - 只巡检 enabled 的目标；
    - 每 BATCH_SIZE（默认 10）个目标为一个批次，批间休眠 1 秒；
    - 每批次内使用 ThreadPoolExecutor(max_workers=concurrency) 并发执行；
    - 每个目标完成后回调 on_progress(done, total, check)；
    - 提交前与每个任务完成后都会检查 should_stop()：返回 True 时置
      report.stopped=True，不再提交后续任务并取消尚未开始的任务，
      已在运行的任务自然完成；
    - checks 按目标原始顺序（过滤 disabled 后）排序返回，便于 UI 对应行。
    """
    return run_concurrent_inspection(
        targets,
        check_one=checkers.check_target,
        fail_check=lambda target, message: TargetCheck(
            target=target, verdict="fail", messages=[message]
        ),
        make_report=lambda: InspectionReport(started_at=datetime.now().astimezone()),
        concurrency=concurrency,
        should_stop=should_stop,
        on_progress=on_progress,
        batch_size=BATCH_SIZE,
        batch_pause=BATCH_PAUSE_SECONDS,
    )
