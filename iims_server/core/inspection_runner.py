"""并发巡检的公共编排框架（HTTP 目标与数据库巡检共用）。

`core/engine.py`（HTTP 目标）与 `core/db_engine.py`（数据库巡检）的巡检流程同构：
过滤 enabled → 分批提交 `ThreadPoolExecutor` → 协作式停止 → 进度回调 → 结果按原始顺序汇总。
两者只有「巡检对象、单项巡检函数、报告类型、批次参数」不同，因此把流程收敛到本模块，
各自只保留自己的差异，避免两份实现日后各自漂移。

差异点由调用方传入：
- HTTP：每批 `BATCH_SIZE`（10）个，批间休眠 1 秒，降低服务器压力；
- DB：不分批、不休眠（实例数量远小于 HTTP 目标，且单次连接已带超时）。

本模块属 `core` 层，只依赖标准库，不 import 任何 Qt 符号。
"""

from __future__ import annotations

import time as _time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Callable

__all__ = ["run_concurrent_inspection"]

# on_progress(done, total, check)：done/total 为完成数与应检数，check 为刚完成的结果
ProgressCallback = Callable[[int, int, object], None]
# should_stop()：返回 True 表示请求提前停止
StopCheck = Callable[[], bool]
# check_one(item) → check：对单个巡检对象执行一次检查
CheckOne = Callable[[object], object]
# fail_check(item, message) → check：把未预期异常兜底为一条 fail 结果
FailCheck = Callable[[object, str], object]
# make_report() → report：构造本轮报告（含 started_at），由调用方保证类型
MakeReport = Callable[[], object]


def run_concurrent_inspection(
    items: list,
    check_one: CheckOne,
    fail_check: FailCheck,
    make_report: MakeReport,
    concurrency: int,
    should_stop: StopCheck | None = None,
    on_progress: ProgressCallback | None = None,
    batch_size: int | None = None,
    batch_pause: float = 0.0,
):
    """并发巡检 `items` 中 enabled 的项，返回汇总报告。

    - 只巡检 enabled 的项；`checks` 按原始顺序（过滤 disabled 后）返回，便于 UI 对应行；
    - `batch_size` 为 None 表示不分批；否则每批最多 `batch_size` 项，批间休眠
      `batch_pause` 秒（用于降低被巡检服务端的压力）；
    - 每批内用 `ThreadPoolExecutor(max_workers=max(1, concurrency))` 并发执行；
    - 每项完成后回调 `on_progress(done, total, check)`；
    - 提交前与每项完成后都检查 `should_stop()`：返回 True 时置 `report.stopped=True`，
      不再提交后续项并取消尚未开始的项，已在运行的项自然完成；
    - `check_one` 抛出的异常由 `fail_check` 兜底转为 fail，保证单点失败不中断整轮。
    """
    enabled = [item for item in items if item.enabled]
    total = len(enabled)
    report = make_report()
    if total == 0:
        report.finished_at = datetime.now().astimezone()
        return report

    def _guard(item):
        # 兜底保护：check_one 内部已自行捕获异常，这里再加一层保险，
        # 防止意外异常把整轮巡检弄挂。
        try:
            return check_one(item)
        except Exception as exc:
            return fail_check(item, f"未预期异常：{exc}")

    collected: dict[int, object] = {}
    done = 0
    stopped = False

    def _check_stop() -> bool:
        nonlocal stopped
        if not stopped and should_stop is not None and should_stop():
            stopped = True
            report.stopped = True
        return stopped

    # 分批处理：step 为批大小，不分批时即全部一次性提交
    step = batch_size if batch_size else total
    for batch_start in range(0, total, step):
        if _check_stop():
            break

        batch = enabled[batch_start:batch_start + step]

        # 批次间等待，避免对服务器造成过大压力
        if batch_start > 0 and batch_pause > 0:
            _time.sleep(batch_pause)

        with ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
            futures: dict[Future, int] = {}
            for idx, item in enumerate(batch):
                global_idx = batch_start + idx
                if _check_stop():  # 提交前判断：已停止则不再提交后续
                    break
                futures[pool.submit(_guard, item)] = global_idx

            for fut in as_completed(futures):
                global_idx = futures[fut]
                try:
                    check = fut.result()
                except Exception as exc:  # 理论不可达（_guard 已兜底），仅防御
                    check = fail_check(enabled[global_idx], f"未预期异常：{exc}")
                collected[global_idx] = check
                done += 1
                if on_progress is not None:
                    on_progress(done, total, check)
                if _check_stop():
                    # 已满足停止条件：取消尚未开始的任务；正在运行的自然完成
                    for f in list(futures):
                        if not f.done():
                            f.cancel()
                    break

    report.checks = [collected[i] for i in sorted(collected)]
    report.finished_at = datetime.now().astimezone()
    return report
