# iims_server/executor.py
"""巡检执行器（S3）：复用 `iims_server.core` 引擎，全局并发 1，重入跳过，停止不落盘。

线程模型（**两条路别混**）：

- **同步路径**（`start_run` / `request_stop` / 审计）：只走形参 ``conn``——它是路由注入的
  每请求连接，在本调用线程内合法。
- **异步路径**（worker 线程体）：worker **自己开一条连接**（``db.connect(paths.db_file())``），
  ``finally`` 里关。为什么不复用请求连接：``sqlite3.connect()`` 的 ``check_same_thread``
  默认 True（``iims_server/db.py`` 没关它），跨线程 execute 会抛 ``ProgrammingError``；
  而且 ``deps.get_conn`` 是每请求连接、响应结束就 ``close()``，daemon worker 比请求活得久。
  连接自持之后就不需要 ContextVar 了（它本来就只是为了把连接递进 worker）。

分工：

- ``start_run`` 同步插行、非阻塞抢锁、起 daemon 线程，返回 ``run_id``；
- ``_worker`` 载入检查项 → 跑 core 引擎 → 落盘 → 写终态；**任何异常都兜底成 fail**；
- ``request_stop`` 置 ``stop_requested`` 并 set 轮次级 Event，worker 在**下一个**检查点退出。

秘密边界：DB 实例口令只在 worker 内存里解密存活，**不进日志、不进审计、不进报告路径**。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import json
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Callable

from iims_server.core import db_engine, engine
from iims_server.core import models as core_models
from iims_server.core import report as core_report
from iims_server.core.models import InspectionReport
from iims_server.core.host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH, host_verdict

from . import db, host_collect, paths, secretstore
from . import ai_advisor
from . import alert_engine
from . import flink_collect
from . import rocketmq_collect
from . import k8s_collect
from . import timeseries
from .dao import ai_interpretation as ai_dao
from .dao import host_agent as agent_dao
from .dao import host_monitor as host_dao
from .dao import item_results as results_dao
from .dao import ops_todo
from .dao import settings as settings_dao
from .dao import flink_links as flink_dao
from .dao import rocketmq_clusters as rocketmq_dao
from .dao import k8s_clusters as k8s_dao
from .dao import audit as audit_dao
from .dao import inspection_runs as runs_dao
from .dao import instances as instances_dao
from .dao import targets as targets_dao
from .dao.scope import Scope, internal_scope
from .k8s_verdict import fail_keys_fingerprint
from .models import as_core_instance, as_core_target

__all__ = [
    "INSPECTION_LOCK",
    "PHASE_LABELS",
    "RunNotStoppableError",
    "RunStart",
    "start_run",
    "start_run_with_status",
    "request_stop",
    "get_run",
    "current_run_id",
    "live_progress",
    "can_stop",
]

logger = logging.getLogger(__name__)

#: 全局并发 1（设计 D12）：同一时刻只允许一个巡检轮次在跑。
#:
#: 只有 `start_run_with_status` 获取这把锁，随后交给 worker 在退出时释放。
#: 为什么不让 worker 自己 `with INSPECTION_LOCK:`：`threading.Lock` **不可重入**，请求线程
#: 抢到之后 worker 再抢同一把会**永久死锁**——worker 卡在 `acquire`，行永远停在 ``running``
#: （实测踩到过）。所以"谁能跑"的判定与"谁去跑"必须在同一个调用点完成。
#:
#: **进程内**锁；多副本不挡（已知限制，见设计 §6.3）。刻意与
#: `host_collect.COLLECTION_LOCK` **分开**：主机采集不该被一轮巡检长时间堵住，反之亦然
#: （两者写的是不同的表，没有互斥需求）。
INSPECTION_LOCK = threading.Lock()

#: agent 上报主机的**报告等待窗口**（秒）：agent 心跳周期 60s（agent_collect.
#: AGENT_HEARTBEAT_SECONDS）+ 采集执行与回传余量。worker 在主机下发完成后
#: 轮询等待这些主机把本轮数据报上来，等到了再读 `host_metrics` 生成报告——
#: 否则报告里的 agent 主机参数是空的或旧的（2026-11-12 用户反馈）。
#:
#: ⚠️ 影响面（已接受的取舍）：等待发生在 worker 内、`INSPECTION_LOCK` 全程持有——
#: 等待期间其它项目会被判忙，定时巡检可在宽限窗口内重试。
#: 纯 SSH 或无主机项目不进等待分支。
AGENT_REPORT_WAIT_SECONDS: float = 90.0
#: 轮询间隔：待采槽 `host_agent.request_id` 被回传清空即视为该主机已上报。
_AGENT_REPORT_POLL_SECONDS: float = 2.0

#: 保护下面两个模块级变量的**元数据锁**（与 `INSPECTION_LOCK` 是两码事）。
_META_LOCK = threading.Lock()

#: 正在跑的 run_id（诊断 / 错误文案用）；worker 退出时清回 None。
_current_run_id: int | None = None
#: run_id → 停止信号；worker 退出即 pop。
_stop_events: dict[int, threading.Event] = {}

# ---------- 实时明细进度（2026-11-22，内存注册表，见 docs/_archive/2026-12-21-process/prompts/
# 2026-11-22-inspection-item-progress-prompt.md）----------
#
# 运行中轮次的**逐项进度**（每个检查项 待检→已完成、当前阶段）只住内存，不落库：
# - 单 worker + 进程内调度是硬约定（AGENTS.md §2），内存即权威；
# - worker 线程在引擎内部**无法中途写库**（回调在引擎线程池的工作线程里触发，
#   sqlite 连接禁止跨线程）——DB 的 progress_done/total 照旧只写 0/N（开始）与
#   N/N（收尾），运行中的实时计数由 `/runs/{id}/status.json` 从注册表合并给出；
# - 进程重启 ⇒ 孤儿 running 行由启动期 `mark_orphan_fail` 收成 fail，注册表
#   随之消失与终态天然一致，无需持久化。
#
#: 阶段中文标签（**唯一来源**）：worker 在各阶段前 `set_phase(key)`，页面显示中文。
PHASE_LABELS: dict[str, str] = {
    "http": "应用巡检",
    "db": "数据库巡检",
    "host": "主机指标采集",
    "flink": "数据同步巡检（Flink）",
    "rocketmq": "消息队列巡检（RocketMQ）",
    "k8s": "K8s 集群巡检",
    "finalize": "生成报告与收尾",
}
#: run_id → 正在跑的那一轮的 `_Progress`（进度注册表）；worker `finally` 里 pop。
#: 与 `_stop_events` 同用 `_META_LOCK` 保护。
_RUN_PROGRESS: dict[int, "_Progress"] = {}


def _phase_label(key: str) -> str:
    """阶段中文标签；``host`` 段附**上报模式等待上限**说明（引用常量现算，不手抄数字）。

    为什么要现算不进 `PHASE_LABELS` 字面量：`AGENT_REPORT_WAIT_SECONDS` 是测试
    monkeypatch 点（运行时取），写死在 import 期字典里就漂了。
    """
    label = PHASE_LABELS.get(key, "")
    if key == "host" and label:
        label += f"（上报模式主机最长等待 {AGENT_REPORT_WAIT_SECONDS:.0f} 秒）"
    return label


@dataclass(frozen=True)
class RunResults:
    """一轮巡检的结果：HTTP 部分 + 数据库部分（主机部分由采集层另行组装）。

    ``kind`` 决定报告的**主视图**（只有一种报告对象能当"主"），另一部分作为可选分区并入。
    """

    kind: str
    http: InspectionReport
    db: object | None = None

    @property
    def fail_count(self) -> int:
        """两部分加起来算整轮结论（三部分一起看才有意义）。"""
        return self.http.fail_count() + (
            self.db.fail_count() if self.db is not None else 0
        )

    def run_report(self) -> InspectionReport:
        """报告要用的 ``InspectionReport``：DB 主视图时给一个**空 HTTP 报告**占位。

        （`core.report.render_html` 一进来就算 `report.total()/ok_count()/…`，不能传 `None`。）

        ⚠️ 占位报告**必须带上 ``finished_at``**：报告页脚（`core.report` 只读第一个位置参数的
        ``finished_at``）与 ``inspection_run.finished_at`` 都是从它取的；漏掉会让 DB 主视图那轮
        "跑完了却说不出什么时候结束"，进而在重建报告时与落盘那份不一致。
        """
        if self.kind == "db":
            return InspectionReport(
                started_at=self.http.started_at,
                finished_at=self.http.finished_at,
            )
        return self.http


class RunNotStoppableError(RuntimeError):
    """轮次已结束、正在收尾或没有活动执行器（路由转 409）。"""


# ---------- 同步路径 ----------


@dataclass(frozen=True)
class RunStart:
    run_id: int
    skipped: str = ""


def start_run(
    slug: str,
    kind: str,
    user,
    *,
    conn: sqlite3.Connection,
    ip: str = "",
    triggered_by: str = "manual",
) -> int:
    """启动巡检，返回轮次 ID（正忙时返回 skipped 轮次的 ID 供详情页使用）。"""
    return start_run_with_status(
        slug, kind, user, conn=conn, ip=ip, triggered_by=triggered_by,
    ).run_id


def start_run_with_status(
    slug: str,
    kind: str,
    user,
    *,
    conn: sqlite3.Connection,
    ip: str = "",
    triggered_by: str = "manual",
) -> RunStart:
    """启动巡检并返回抢锁结果，供调度器区分已启动与被跳过。"""
    if kind not in ("http", "db"):
        raise ValueError(f"kind 必须是 'http' / 'db'，收到 {kind!r}")
    username = getattr(user, "username", user)

    run_id = runs_dao.create(slug=slug, kind=kind, triggered_by=username, conn=conn)

    user_id, detail = _audit_fields(user, kind, triggered_by=triggered_by)
    reason = ""
    with _META_LOCK:
        if INSPECTION_LOCK.acquire(blocking=False):
            global _current_run_id
            _current_run_id = run_id
            try:
                stop_event = threading.Event()
                _stop_events[run_id] = stop_event
                threading.Thread(
                    target=_worker,
                    args=(run_id, slug, kind, stop_event),
                    name=f"inspection-run-{run_id}",
                    daemon=True,
                ).start()
            except Exception:
                _release_run_locked(run_id)
                with db.transaction(conn):
                    conn.execute(_FINISH_FAILED_SQL, ("fail", run_id))
                raise
        else:
            busy = _current_run_id
            reason = (
                f"上一轮巡检还在跑（run_id={busy}），本轮已跳过"
                if busy is not None
                else "巡检执行器正忙，本轮已跳过"
            )
            runs_dao.mark_skipped(run_id, reason, conn=conn)

    audit_dao.record(
        conn,
        action="start_manual_inspection",
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=slug,
        detail=detail,
        ip=ip,
    )
    return RunStart(run_id, skipped=reason)


def request_stop(
    run_id: int,
    *,
    conn: sqlite3.Connection,
    user=None,
    ip: str = "",
) -> None:
    """协同停止：置 ``stop_requested`` + set Event。

    Raises:
        RunNotStoppableError: 轮次没有可用的停止入口（路由转 409）。
    """
    with _META_LOCK:
        row = runs_dao.get(internal_scope(), run_id, conn=conn)
        if row["status"] != "running":
            raise RunNotStoppableError(f"轮次 #{run_id} 当前状态是 {row['status']}，不能停止")
        event = _stop_events.get(run_id)
        if event is None:
            raise RunNotStoppableError(f"轮次 #{run_id} 已进入收尾或没有活动的执行器，不能停止")
        runs_dao.request_stop(run_id, conn=conn)
        event.set()
    user_id, detail = _audit_fields(user, row["kind"])
    audit_dao.record(
        conn,
        action="stop_manual_inspection",
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=row["project_slug"],
        detail=detail,
        ip=ip,
    )


def get_run(run_id: int, scope: Scope, *, conn: sqlite3.Connection) -> sqlite3.Row:
    """轮次详情；越权/不存在 → ``PermissionError``（路由统一 404，无存在性 oracle）。"""
    return runs_dao.get(scope, run_id, conn=conn)


def current_run_id() -> int | None:
    """正在跑的 run_id；没有则 ``None``（诊断 / 测试用）。"""
    return _current_run_id


def live_progress(run_id: int) -> dict | None:
    """运行中轮次的**实时明细进度快照**（内存注册表）；没有条目返回 ``None``。

    供 ``/runs/{id}/status.json`` 与轮次详情页初始渲染用（2026-11-22 明细进度）。
    快照形状（``items`` 顺序 = 应用在前、数据库在后，与报告一致）::

        {"phase": "http", "phase_label": "应用巡检", "phase_elapsed_seconds": 12,
         "run_elapsed_seconds": 45, "done": 3, "total": 12, "disabled_count": 1,
         "items": [{"kind": "http", "name": "…", "state": "pending" / "done",
                    "verdict": "ok" / "fail" / None, "elapsed_ms": float / None}, …]}

    终态轮次（或进程重启后）没有条目——终态明细从 `item_result` 渲染（路由侧），
    两条数据源在页面上同一形状。条目只含本 run 自己的检查项，越权访问由路由的
    `_visible_run`（scope 过滤）挡在前面。
    """
    with _META_LOCK:
        progress = _RUN_PROGRESS.get(run_id)
    return progress.snapshot() if progress is not None else None


def can_stop(run_id: int) -> bool:
    """本轮是否还有活动的停止入口（进程内执行器存在、且未进入收尾）。

    孤儿 ``running`` 行（进程重启遗留）没有条目，返回 ``False``——页面据此不渲染停止按钮，
    也不会把一键巡检卡片钉成"正在巡检"。
    """
    with _META_LOCK:
        return run_id in _stop_events


# ---------- 异步路径（worker 线程体） ----------


class _InspectionStopped(Exception):
    """在阶段交界响应协同停止。"""


def _check_stop(stop_event: threading.Event) -> None:
    if stop_event.is_set():
        raise _InspectionStopped


def _release_run_locked(run_id: int) -> None:
    """持有 _META_LOCK 时回收本轮登记并释放执行权。"""
    global _current_run_id
    if _current_run_id == run_id:
        _current_run_id = None
        _stop_events.pop(run_id, None)
        _RUN_PROGRESS.pop(run_id, None)
        INSPECTION_LOCK.release()


def _worker(run_id: int, slug: str, kind: str, stop_event: threading.Event) -> None:
    """后台线程自开连接、跑引擎、落盘、写终态并归还执行权。"""
    conn = None
    started = time.monotonic()
    try:
        conn = db.connect(paths.db_file())
        progress = _Progress(run_id, conn)
        with _META_LOCK:
            _RUN_PROGRESS[run_id] = progress
        logger.info("巡检轮次 #%s 开始：项目=%s 类型=%s", run_id, slug, kind)
        _check_stop(stop_event)
        # **一键巡检 = 一次运行里跑齐三项**（用户口径）：应用巡检、数据库巡检、主机指标。
        # `kind` 只决定报告的"主视图"（合并报告里三块都在），不再决定"跑哪个引擎"。
        http_items = _load_items(slug, "http", conn)
        db_items = _load_items(slug, "db", conn)
        # 登记实时明细清单并写 `0 / N`（口径只数 enabled，与引擎回调一致）：
        # 页面一打开就有逐项"待检"清单可看；否则要等第一条检查完成才有动静，
        # 而长超时的项目可能几分钟都没有第一条。
        total_items = progress.register_roster(http_items, db_items)
        result = _run_core(
            kind, http_items, stop_event.is_set, progress=progress, db_items=db_items,
            slow_sql_window=settings_dao.get(conn, "slow_sql_window"),
            # 慢 SQL「本轮窗口」的唯一口径：上一轮的开始时间。采集侧（Doris 窗口计数）
            # 与告警侧（次/小时归一）共用同一份，避免两处各算一套窗口。
            slow_sql_since=runs_dao.previous_started_at(
                internal_scope(), conn, slug, run_id
            ),
        )
        _check_stop(stop_event)
        progress.finish()  # 收尾：把 done 推到最后（见方法说明）
        # 一次巡检 = HTTP/DB + **主机**：主机采一份最新的并进同一份报告（用户拍板的"一键巡检"）。
        # 主机采集失败**绝不**把整轮判成 fail —— 单向降级（AGENTS.md §4 第 2 条），
        # 失败的**原因**由 `collect_hosts_for_report` 写进 `note`，报告里如实说明。
        progress.set_phase("host")
        hosts = collect_hosts_for_report(
            slug, conn, should_stop=lambda: stop_event.is_set()
        )
        _check_stop(stop_event)
        # Flink CDC 链路（2026-11-08 Flink 巡检设计，车道 a）：**轮次车道是唯一判级点**——
        # dispatch(run_id=…) 会判级并落 `flink_check`；采集/判级失败**绝不**拖垮巡检
        # （单向降级），原因进报告说明。flink 链路的 `verdict='fail'` 计入整轮结论，
        # 走既有的轮次异常通知（飞书 + 邮件），不新增通知链路。
        flink_results: list[tuple] = []
        flink_fails = 0
        flink_note = ""
        try:
            progress.set_phase("flink")
            flink_outcomes = flink_collect.dispatch(
                internal_scope(), conn, slug, run_id=run_id,
            )
            flink_results = [
                (outcome.link_name, outcome.check, outcome.raw)
                for outcome in flink_outcomes if outcome.raw is not None
            ]
            flink_fails = sum(
                1 for outcome in flink_outcomes if outcome.verdict == "fail"
            )
            failed_links = [
                outcome.link_name for outcome in flink_outcomes
                if outcome.error and not outcome.ok
            ]
            if failed_links:
                flink_note = f"Flink 链路未完成采集：{'、'.join(failed_links)}"
        except Exception:  # noqa: BLE001 —— Flink 采集绝不拖垮巡检
            logger.exception("Flink 链路采集失败（不影响巡检结果）")
            flink_note = "Flink 链路采集过程出错（本轮跳过，不影响其它巡检项）"
        _check_stop(stop_event)
        # RocketMQ 集群（2026-11-09 RocketMQ 巡检设计，车道 a）：与 Flink 同构——
        # 轮次车道是唯一判级点；采集/判级失败绝不拖垮巡检（单向降级）；
        # verdict='fail' 计入整轮结论，走既有的轮次异常通知，不新增通知链路。
        rocketmq_results: list[tuple] = []
        rocketmq_fails = 0
        rocketmq_note = ""
        try:
            progress.set_phase("rocketmq")
            rocketmq_outcomes = rocketmq_collect.dispatch(
                internal_scope(), conn, slug, run_id=run_id,
            )
            rocketmq_results = [
                (outcome.cluster_name, outcome.check, outcome.raw)
                for outcome in rocketmq_outcomes if outcome.raw is not None
            ]
            rocketmq_fails = sum(
                1 for outcome in rocketmq_outcomes if outcome.verdict == "fail"
            )
            failed_clusters = [
                outcome.cluster_name for outcome in rocketmq_outcomes
                if outcome.error and not outcome.ok
            ]
            if failed_clusters:
                rocketmq_note = f"RocketMQ 集群未完成采集：{'、'.join(failed_clusters)}"
        except Exception:  # noqa: BLE001 —— RocketMQ 采集绝不拖垮巡检
            logger.exception("RocketMQ 集群采集失败（不影响巡检结果）")
            rocketmq_note = "RocketMQ 集群采集过程出错（本轮跳过，不影响其它巡检项）"
        # K8s 集群（0024 / k8s_verdict 表契约，车道 a）：与 Flink/RocketMQ 同构——
        # 轮次车道是唯一判级点；采集/判级失败绝不拖垮巡检（单向降级）；
        # verdict='fail' 计入整轮结论，走既有的轮次异常通知，不新增通知链路。
        _check_stop(stop_event)
        k8s_results: list[tuple] = []
        k8s_fails = 0
        k8s_note = ""
        try:
            progress.set_phase("k8s")
            k8s_outcomes = k8s_collect.dispatch(
                internal_scope(), conn, slug, run_id=run_id,
            )
            k8s_results = [
                (outcome.cluster_name, outcome.check, outcome.raw)
                for outcome in k8s_outcomes if outcome.raw is not None
            ]
            k8s_fails = sum(
                1 for outcome in k8s_outcomes if outcome.check is not None
                and outcome.check.verdict == "fail"
            )
            failed_clusters = [
                outcome.cluster_name for outcome in k8s_outcomes
                if outcome.error and not outcome.ok
            ]
            if failed_clusters:
                k8s_note = f"K8s 集群未完成采集：{'、'.join(failed_clusters)}"
        except Exception:  # noqa: BLE001 —— K8s 采集绝不拖垮巡检
            logger.exception("K8s 集群采集失败（不影响巡检结果）")
            k8s_note = "K8s 集群采集过程出错（本轮跳过，不影响其它巡检项）"
        verdict = (
            "ok"
            if result.fail_count + flink_fails + rocketmq_fails + k8s_fails == 0
            else "fail"
        )
        # 告警检测：检查主机 / DB / Flink / RocketMQ / K8s 指标与 HTTP 证书剩余天数
        # 是否超阈值，触发告警记录与通知
        # 收尾会写告警和报告。在同一把锁下关闭停止入口，避免漏掉已受理的停止。
        with _META_LOCK:
            _check_stop(stop_event)
            _stop_events.pop(run_id, None)
            progress.set_phase("finalize")
        try:
            alert_result = alert_engine.process_alerts_for_run(
                conn, slug, run_id, hosts, db_report=result.db,
                flink_results=flink_results, rocketmq_results=rocketmq_results,
                k8s_results=k8s_results,
                http_results=(result.http.checks if result.http is not None else None),
            )
            if alert_result["triggered"] > 0:
                logger.info(
                    "告警检测完成：项目=%s 检查=%d 触发=%d 通知=%d 抑制=%d",
                    slug, alert_result["checked"], alert_result["triggered"],
                    alert_result["notified"], alert_result["suppressed"]
                )
        except Exception:  # noqa: BLE001 —— 告警检测绝不拖垮巡检
            logger.exception("告警检测失败（不影响巡检结果）")
        # 时序数据写入（B3）：主机指标 + DB prometheus 指标 + Flink / RocketMQ / K8s
        # 裸指标 + HTTP 证书剩余天数进 `metric_timeseries`，供趋势图查询。
        # 写入失败绝不拖垮巡检（函数内部已兜底）。
        timeseries.collect_and_store_timeseries(
            conn, slug, hosts=hosts, db_report=result.db,
            flink_results=flink_results, rocketmq_results=rocketmq_results,
            k8s_results=k8s_results,
            http_results=(result.http.checks if result.http is not None else None),
        )
        # 趋势对比的"历史"：本轮此刻还是 running，天然不在 `recent_completed_runs` 里，
        # 所以**不需要**排除（排除逻辑只在重建路径上，见 `_trend_history_for_run`）。
        trend_history = _trend_history_for_run(slug, conn)
        host_trends = _build_host_trends(slug, conn)
        # AI 摘要（2026-11-19 规划稿 S1，D5 修正为 worker 同步生成）：在报告写盘**之前**
        # 生成并烘进自包含 HTML——重建路径 `/runs/<id>/report` 从缓存行还原同一区块。
        # 未配置（IIMS_LLM_BASE_URL 空）→ 返回 None、区块整段不出现、零网络零耗时；
        # 配置了但失败 → unavailable 载荷（报告如实展示「AI 解读不可得：原因」）。
        # 耗时面上限 = gateway 超时（默认 30s），期间 INSPECTION_LOCK 持有——与
        # AGENT_REPORT_WAIT_SECONDS 同款已接受取舍；ai_advisor 内部全兜底（单向降级）。
        ai_summary = ai_advisor.generate_run_summary(
            slug, run_id, result=result, hosts=hosts,
            flink_results=flink_results, rocketmq_results=rocketmq_results,
            k8s_results=k8s_results, trend_history=trend_history, conn=conn,
        )
        rel_path = _write_report(
            result, slug, _project_name(slug, conn), kind, hosts=hosts,
            trend_history=trend_history,
            host_trends=host_trends, ai_summary=ai_summary,
            flink_results=flink_results,
            flink_note=flink_note, rocketmq_results=rocketmq_results,
            rocketmq_note=rocketmq_note, k8s_results=k8s_results,
            k8s_note=k8s_note,
        )
        # 逐项结果落库 + 终态 **同一事务**：`/runs/<id>/report` 之后从 DB 重建（v1.0 §8.1），
        # 而"结果"与"终态"必须一起可见——分两次写会留下一个"status 已终态、结果还没到"
        # 的窗口（轮询到 ok 时重建报告会拿不到行；实测踩到）。
        store_run_results(
            run_id, result, kind=kind, hosts=hosts, conn=conn,
            finish_status=verdict, report_path=rel_path,
        )
        logger.info(
            "巡检轮次 #%s 完成：项目=%s 结论=%s 检查=%d 失败=%d 耗时=%.0f 秒",
            run_id, slug, verdict, total_items, result.fail_count, time.monotonic() - started,
        )
        # 异步归档慢 SQL 到 slow_sql_history 表（独立线程，不阻塞巡检结果落库）
        _schedule_slow_sql_archive(run_id, slug)
        # AI 慢 SQL 优化建议（C 形态，独立线程；默认关闭，配置开启才出网；失败不影响结论）
        _schedule_ai_advice(run_id, slug)
        # 运维待办 reconcile（迁移 0029/0030，增量设计 §4）：fail upsert + ok 自动关闭
        # + 新行双通道通知，三步全兜底——待办失败绝不拖垮巡检（单向降级照 timeseries 先例）。
        try:
            _total_fail, created_rows = ops_todo.sync_from_run(
                internal_scope(), conn, slug, run_id,
                http_checks=result.http, db_report=result.db,
                flink_results=flink_results, rocketmq_results=rocketmq_results,
                k8s_results=k8s_results,
            )
            if created_rows:
                from . import ops_todo_notify

                ops_todo_notify.notify_new_todos(
                    conn, slug, _project_name(slug, conn), created_rows, run_id=run_id,
                )
        except Exception:  # noqa: BLE001 —— 单向降级
            logger.exception("运维待办生成失败（不影响巡检结果）：项目=%s 轮次=%s", slug, run_id)
        # 通知放在**终态提交之后**：先让结论可见，再尽力推送（推不出去也不能影响巡检）。
        _notify(run_id, conn)
    except _InspectionStopped:
        logger.info("巡检轮次 #%s 已停止（不落盘），耗时 %.0f 秒", run_id, time.monotonic() - started)
        try:
            _finish(run_id, "stopped", "", conn)
        except Exception:  # noqa: BLE001 —— 再开连接尝试写终态
            logger.exception("巡检轮次 #%s 停止时写入终态失败", run_id)
            _finish_safely(run_id, "stopped")
    except Exception:  # noqa: BLE001 —— worker 异常走兜底终态
        logger.exception("巡检轮次 #%s 执行失败", run_id)
        _finish_safely(run_id, "fail")
    finally:
        with _META_LOCK:
            _release_run_locked(run_id)
        if conn is not None:
            conn.close()


def _finish_safely(run_id: int, status: str) -> None:
    """异常路径的终态写入：**再开一条连接**，失败也只记日志（绝不再抛）。"""
    try:
        conn = db.connect(paths.db_file())
        try:
            with db.transaction(conn):
                conn.execute(_FINISH_FAILED_SQL, (status, run_id))
            # 兜底失败也是"巡检异常"，同样通知（通知自己出错由 `_notify` 吞掉）
            if status == "fail":
                _notify(run_id, conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        logger.exception("巡检轮次 #%s 的终态写入也失败了", run_id)


def _finish(run_id: int, status: str, report_path: str, conn: sqlite3.Connection) -> None:
    """写终态（**不动 `finished_at`**：那是正常路径的字段，见 `_FINISH_KEEP_SQL` 的说明）。"""
    with db.transaction(conn):
        conn.execute(_FINISH_KEEP_SQL, (status, report_path or None, run_id))


# ---------- 载入 / 执行 / 落盘 ----------


def _load_items(slug: str, kind: str, conn: sqlite3.Connection) -> list:
    """项目下的全部检查项 → core 模型。

    ⚠️ ``list_for_project`` 返回**全量（含停用）**：过滤 ``enabled`` 是 core 引擎自己的事
    （`inspection_runner` 会跳过 disabled，但仍把它们放进报告）。这里**不**再过滤一遍，
    否则"停用项显示成从未巡检过"会与桌面端口径不一致。

    DB 路径要逐条解密口令：AAD 必须是 ``(行主键 id, 项目 slug)``——与 ``instances_dao``
    写入时用的完全一致，写错会抛"密钥不匹配"这种极具误导性的错误。
    """
    scope = internal_scope()
    if kind == "http":
        rows = targets_dao.list_for_project(scope, conn, slug)
        return [as_core_target(row) for row in rows]

    rows = instances_dao.list_for_project(scope, conn, slug)
    master_key = secretstore.load_master_key()
    if master_key is None:
        raise RuntimeError(
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），"
            "无法解密数据库巡检口令"
        )
    items: list = []
    for row in rows:
        core_inst = as_core_instance(
            row,
            secretstore.decrypt_secret(
                row.password_enc, master_key, record_id=row.id, project_id=slug,
            ),
        )
        # **把 DAO 行的 id 附加回 core 模型**（core `DbInstance` 无 id 字段，转换会丢）。
        # 这个 id 是服务端承重字段：`_db_instance_detail` 落进 detail_json 后，
        # `slow_sql_history.archive_entries()`、周报趋势 `_build_db_trends` 都靠它
        # 关联实例——缺了它这两条路径**静默跳过所有行**（2026-11-22 发现：本地环境
        # slow_sql_history 自建库以来一直为空，无告警、无日志）。
        core_inst.id = row.id
        items.append(core_inst)
    return items


def _run_core(
    kind: str,
    items: list,
    should_stop,
    *,
    progress: "_Progress | None" = None,
    db_items: list | None = None,
    slow_sql_window: str | None = None,
    slow_sql_since=None,
):
    """跑 core 引擎；返回 ``RunResults``（HTTP + DB 两部分）。

    **模块级函数**：测试用 ``monkeypatch.setattr(executor, "_run_core", ...)`` 注入假引擎，
    从而**绝不**连真实目标（AGENTS.md §2 第 2 条）。

    一键巡检**一次跑两个引擎**（应用巡检 + 数据库巡检），主视图由 ``kind`` 决定；
    主机指标由 :func:`collect_hosts_for_report` 负责（不走 core 引擎）。

    ``progress`` 是 :class:`_Progress`（``None`` = 不报进度；多数测试桩不需要它）。
    假引擎可以只接 4 个位置参数（``db_items`` 是关键字参数，不传就不跑 DB 部分）。

    ``slow_sql_window``：慢 SQL 分析窗口（app_setting `slow_sql_window` 的现读值，
    worker 已取好）；透传给 `db_engine.run_db_inspection`，DB 引擎按实例绑定给
    `check_db_instance`。None = 采集层落 core 默认（近 7 天）。

    ``slow_sql_since``：上一轮巡检的开始时间（`runs_dao.previous_started_at` 的返回值）。
    同样透传给 DB 引擎，Doris 据此多算「本轮窗口执行次数」；None（首轮）= 不算。
    """
    if progress is None:
        # 兼容"按 3 个位置参数注入假引擎"的调用方（`_Progress()` 在纯汇总模式下不写库）。
        # 真引擎仍然拿得到回调：假引擎若想报进度，调 `progress.callback(done, total, check)` 即可。
        progress = _Progress()
    on_progress = progress.callback
    # 阶段标签（明细进度，2026-11-22）：两个引擎先后共用一个 _run_core 调用，
    # http→db 的阶段切换只能在这里做（worker 拿不到引擎内部边界）。
    progress.set_phase("http")
    http_report = engine.run_inspection(
        items, should_stop=should_stop, on_progress=on_progress,
    )
    db_report = None
    if db_items:
        progress.set_phase("db")
        db_report = db_engine.run_db_inspection(
            list(db_items), should_stop=should_stop, on_progress=on_progress,
            slow_sql_window=slow_sql_window,
            slow_sql_since=slow_sql_since,
        )
    return RunResults(kind=kind, http=http_report, db=db_report)


class _Progress:
    """进度汇总器 + **实时明细注册表**：引擎回调 → 记内存；写库只发生在 worker 线程。

    为什么要绕一层：``engine.run_inspection`` 的回调会在 ``ThreadPoolExecutor`` 的
    **工作线程**里触发（`inspection_runner` 的 ``as_completed`` 循环），而 sqlite 连接
    默认禁止跨线程使用（``check_same_thread=True``）。所以回调只把逐项结论写进内存（带锁），
    真正的 ``UPDATE inspection_run`` 只在 worker 线程发生：**开始**（``register_roster``
    写上 ``0 / N``，页面立刻有进度可看）、**结束时**（`finish` 推到 ``N / N``）。

    明细进度（2026-11-22）：``register_roster`` 登记本轮 enabled 检查项清单（应用在前、
    数据库在后），``callback`` 只取回调的 ``check``（**忽略回调的 done/total**——HTTP 与
    DB 两个引擎先后共用同一回调，那两个数字在合并场景语义已断裂）把对应项推进到"已完成"；
    ``set_phase`` 由 worker 在各阶段切换处调用；路由经 :func:`live_progress` 拿
    ``snapshot()``。``run_id=None`` 的**纯汇总模式**（无 run 的调用方 / 测试桩）行为不变：
    不写库、也不进 `_RUN_PROGRESS` 注册表。
    """

    def __init__(self, run_id: int | None = None, conn: sqlite3.Connection | None = None):
        #: ``None`` = 只汇总不写库：给"没有 run_id 的调用方"与测试用（见 `_write`）。
        self._run_id = run_id
        self._conn = conn
        self._lock = threading.Lock()
        self._done = 0
        self._total = 0
        # —— 明细注册表状态（全部 `_lock` 内读写）——
        #: 应检清单：``{"kind","name","state","verdict","elapsed_ms"}``；
        #: 顺序 = http 在前、db 在后（各按原始顺序），与报告分区一致。
        self._items: list[dict] = []
        self._disabled_count = 0
        #: 当前阶段键（`PHASE_LABELS` 的 key）；``""`` = 尚未开始。
        self._phase = ""
        self._phase_started = time.monotonic()
        self._created_mono = time.monotonic()

    def _write(self, done: int, total: int) -> None:
        """把数字写库；没有 run_id/连接时**静默跳过**（纯汇总模式）。"""
        if self._run_id is None or self._conn is None:
            return
        runs_dao.update_progress(self._run_id, done, total, conn=self._conn)

    def register_roster(self, http_items: list, db_items: list) -> int:
        """登记本轮 enabled 检查项清单并写 ``0 / N``；返回应检总数（worker 线程调用）。

        口径（2026-11-22 修正）：``total`` **只数 enabled**——与引擎回调的 total 一致
        （`inspection_runner` 只巡检 enabled、不回调停用项）。早先 ``set_total`` 传的
        ``len(http_items) + len(db_items)`` 含停用项，两个口径对不上；停用数量单独记进
        `disabled_count`，页面文案「停用跳过 N 项」。总数为 0 时不写库（与旧行为一致，
        空轮次 ``progress_total`` 保持 0）。
        """
        items: list[dict] = []
        disabled = 0
        for kind, group in (("http", http_items), ("db", db_items)):
            for item in group or []:
                if not getattr(item, "enabled", True):
                    disabled += 1
                    continue
                items.append(
                    {
                        "kind": kind,
                        "name": getattr(item, "name", ""),
                        "state": "pending",
                        "verdict": None,
                        "elapsed_ms": None,
                    }
                )
        with self._lock:
            self._items = items
            self._total = len(items)
            self._disabled_count = disabled
        if items:
            self._write(0, len(items))
        return len(items)

    def callback(self, done: int, total: int, check) -> None:
        """引擎的 ``on_progress``：只记内存（**绝不写库**，它在别的线程里）。

        ``done`` / ``total`` 刻意忽略：HTTP 与 DB 两引擎先后共用本回调，各自从头计数，
        合并口径已断裂；逐项进度只认 ``check`` 本身（目标/实例名 + 结论 + 耗时），
        完成计数由清单自己累计。清单里找不到对应项时忽略（宁可少一项进度显示，
        也不冒充/错配——理论上不可达，两项名在各自 kind 内唯一）。
        """
        target = getattr(check, "target", None)
        item_obj = target if target is not None else getattr(check, "instance", None)
        if item_obj is None:
            return
        kind = "http" if target is not None else "db"
        name = getattr(item_obj, "name", "")
        with self._lock:
            for entry in self._items:
                if (
                    entry["kind"] == kind
                    and entry["name"] == name
                    and entry["state"] == "pending"
                ):
                    entry["state"] = "done"
                    entry["verdict"] = getattr(check, "verdict", None)
                    entry["elapsed_ms"] = getattr(check, "elapsed_ms", None)
                    self._done += 1
                    return

    def set_phase(self, key: str) -> None:
        """worker 线程在阶段切换处调用（只改内存；快照经 :func:`live_progress` 出去）。"""
        with self._lock:
            self._phase = key
            self._phase_started = time.monotonic()

    def snapshot(self) -> dict:
        """只读快照（路由轮询 / 详情页初始渲染用）；形状见 :func:`live_progress`。"""
        with self._lock:
            return {
                "phase": self._phase,
                "phase_label": _phase_label(self._phase),
                "phase_elapsed_seconds": (
                    int(time.monotonic() - self._phase_started) if self._phase else 0
                ),
                "run_elapsed_seconds": int(time.monotonic() - self._created_mono),
                "done": self._done,
                "total": self._total,
                "disabled_count": self._disabled_count,
                "items": [dict(entry) for entry in self._items],
            }

    def finish(self) -> None:
        """收尾：``done`` 推到 ``total``。

        为什么不能只靠引擎的最后一次回调：``inspection_runner`` 在**停止**或**异常**路径上
        可能在最后一项完成之前就跳出循环，进度会停在 ``done < total``。跑完了却显示
        "3 / 5" 会让人以为还有指标没收。**只在正常收尾调用**（stopped/fail 走各自的终态）。
        """
        with self._lock:
            self._done = self._total
            done, total = self._done, self._total
        self._write(done, total)


def _write_report(
    result, slug: str, project_name: str, kind: str, *, hosts: dict | None = None,
    trend_history: list | None = None, host_trends: dict | None = None,
    ai_summary: dict | None = None,
    flink_results: list | None = None, flink_note: str = "",
    rocketmq_results: list | None = None, rocketmq_note: str = "",
    k8s_results: list | None = None, k8s_note: str = "",
) -> str:
    """落盘自包含 HTML；返回库里的**相对路径**（数据目录搬家后链接仍有效）。

    两条口径（都踩过）：

    1. **DB 报告必须走 ``db_report=`` 参数**：`core.report.render_html` 的两个报告是**两个
       dataclass**，把 ``DbInspectionReport`` 当成 HTTP 报告传第一个位置参数会抛
       ``AttributeError: 'DbCheck' object has no attribute 'target'`` —— 症状是"数据库巡检
       一律异常"（报告根本没写出来，行被兜底成 ``fail``）。桌面端也是
       ``write_html_report(http_report, db_report, …)`` 这个形状。
    2. **文件名必须带类型后缀，且**DB 报告的后缀放在**日期之前**：``report_filename`` 只认
       "最后一个 ``_`` 之后是日期"的命名（`report_date_of` 靠它列历史报告），所以
       ``<项目名>_db_<日期>.html`` 能被历史列表认出，而 ``<项目名>_<日期>_db.html`` 认不出。
       不带后缀会让同一天的 HTTP 与 DB 两轮**互相覆盖**（文件名含项目名 + 日期，不含类型）：
       先跑 DB、再跑 HTTP，DB 的报告就变成了 HTTP 的那份。

    ``trend_history`` 由 :func:`_trend_history_for_run` 提供；趋势对比区里"本次"那一半由
    `core.report` 自己按 `report` / `db_report` / `hosts` 现算，这里**只传历史**。
    """
    if kind == "db":
        abs_path = core_report.write_html_report(
            result.run_report(), result.db, reports_dir=paths.reports_dir() / slug,
            project_name=project_name, hosts=hosts, trend_history=trend_history,
            host_trends=host_trends, ai_summary=ai_summary,
            flink_report=_flink_report_payload(
                flink_results, flink_note,
            ),
            rocketmq_report=_rocketmq_report_payload(
                rocketmq_results, rocketmq_note,
            ),
            k8s_report=_k8s_report_payload(
                k8s_results, k8s_note,
            ),
        )
        date = f"{result.run_report().started_at.astimezone():%Y-%m-%d}"
        # `db_` 后缀放在**日期之前**（见 docstring 第 2 条）。名字**显式拼**而不是切
        # `report_filename()` 的结果：它的日期段是 `…_<date>.html`（带扩展名），
        # 按 `len(date)` 去切会把月份切坏（实测得到 `演示项目_2026-db_2026-09-18.html`）。
        label = core_report.safe_name_component(project_name)
        target = abs_path.with_name(f"{label}_db_{date}.html" if label else f"db_{date}.html")
        if target != abs_path:
            abs_path.replace(target)   # 改名，避免留下一个"被覆盖过的"中间文件
        return f"reports/{slug}/{target.name}"

    abs_path = core_report.write_html_report(
        result.run_report(), result.db, reports_dir=paths.reports_dir() / slug,
        project_name=project_name, hosts=hosts, trend_history=trend_history,
        host_trends=host_trends, ai_summary=ai_summary,
        flink_report=_flink_report_payload(
            flink_results, flink_note,
        ),
        rocketmq_report=_rocketmq_report_payload(
            rocketmq_results, rocketmq_note,
        ),
        k8s_report=_k8s_report_payload(
            k8s_results, k8s_note,
        ),
    )
    return f"reports/{slug}/{abs_path.name}"


def _rocketmq_cluster_item(cluster_name: str, check, elapsed_ms: float) -> dict:
    """单个集群的报告卡片字段表（与 `_flink_link_item` 同形，键名表见 `_payload_totals`）。"""
    return {
        "name": cluster_name,
        "verdict": check.verdict,
        "severity": check.severity,
        "metrics": dict(check.metrics),
        "warnings": list(check.warnings),
        "alerts": list(check.alerts),
        "fail_reasons": list(check.fail_reasons),
        "messages": list(check.messages),
        "actions": list(check.actions),
        "elapsed_ms": elapsed_ms,
    }


def _rocketmq_report_payload(
    rocketmq_results: list | None, rocketmq_note: str = "",
) -> dict | None:
    """把本轮回次的 RocketMQ 结果装配成 `core.report` 的 ``rocketmq_report`` 载荷。

    形状（与 `_flink_report_payload` 同构，键名换成 ``clusters``）::

        {"clusters": [{name, verdict, severity, metrics, warnings, alerts,
                       fail_reasons, messages, actions, elapsed_ms}, …],
         "note": str, "total"/"fail"/"attention"/"warning": int}

    没有集群也没有 note 时返回 ``None``——**没登记集群的项目，报告与旧版逐字节一致**
    （设计 §9 P0 DoD 第 ⑥ 条）。
    """
    clusters = [
        _rocketmq_cluster_item(cluster_name, check, getattr(raw, "elapsed_ms", 0.0))
        for cluster_name, check, raw in rocketmq_results or []
    ]
    if not clusters and not rocketmq_note:
        return None
    return {"clusters": clusters, "note": rocketmq_note, **_payload_totals(clusters)}


def _rocketmq_report_payload_from_run(
    scope: Scope, conn: sqlite3.Connection, project_slug: str, *, run_id: int,
) -> dict | None:
    """从 `rocketmq_check` 行重建某一轮的 ``rocketmq_report`` 载荷（`read_run_report` 用）。

    与当轮装配的差异同 `_flink_report_payload_from_run`：``elapsed_ms`` → 0.0、
    ``rocketmq_note`` 不带（都是未持久化的运行期字段）。没有行时返回 ``None``。
    """
    pairs = rocketmq_dao.list_checks_for_run(scope, conn, project_slug, run_id=run_id)
    clusters = [_rocketmq_cluster_item(name, check, 0.0) for name, check in pairs]
    if not clusters:
        return None
    return {"clusters": clusters, "note": "", **_payload_totals(clusters)}


def _k8s_cluster_item(cluster_name: str, check, elapsed_ms: float) -> dict:
    """单个 K8s 集群的报告卡片字段表（与 `_rocketmq_cluster_item` 同形，多 `pending_manual`）。"""
    return {
        "name": cluster_name,
        "verdict": check.verdict,
        "severity": check.severity,
        "metrics": dict(check.metrics),
        "warnings": list(check.warnings),
        "alerts": list(check.alerts),
        "fail_reasons": list(check.fail_reasons),
        "messages": list(check.messages),
        "actions": list(check.actions),
        "pending_manual": list(getattr(check, "pending_manual", []) or []),
        "elapsed_ms": elapsed_ms,
    }


def _k8s_report_payload(k8s_results: list | None, k8s_note: str = "") -> dict | None:
    """把本轮回次的 K8s 结果装配成 `core.report` 的 ``k8s_report`` 载荷。

    形状（与 `_rocketmq_report_payload` 同构，键名换成 ``clusters``）::

        {"clusters": [{name, verdict, severity, metrics, warnings, alerts,
                       fail_reasons, messages, actions, pending_manual, elapsed_ms}, …],
         "note": str, "total"/"fail"/"attention"/"warning": int}

    没有集群也没有 note 时返回 ``None``——**没登记集群的项目，报告与旧版逐字节一致**。
    """
    clusters = [
        _k8s_cluster_item(cluster_name, check, getattr(raw, "elapsed_ms", 0.0))
        for cluster_name, check, raw in k8s_results or []
    ]
    if not clusters and not k8s_note:
        return None
    return {"clusters": clusters, "note": k8s_note, **_payload_totals(clusters)}


def _k8s_report_payload_from_run(
    scope: Scope, conn: sqlite3.Connection, project_slug: str, *, run_id: int,
) -> dict | None:
    """从 `k8s_check` 行重建某一轮的 ``k8s_report`` 载荷（`read_run_report` 用）。

    与当轮装配的差异同 `_rocketmq_report_payload_from_run`：``elapsed_ms`` → 0.0、
    ``k8s_note`` 不带（都是未持久化的运行期字段）。没有行时返回 ``None``。

    结论按 `k8s_verdict` 模块约束 1 **现算**（`derive_status(hits, fail_keys=集群当前
    口径)`，DAO 已做）；采集那一刻的口径指纹不一致（fail 口径后来改过）时在 messages
    里加「口径已变更」标注（§4.8 验收判据 1）。集群已被删除的行不标注——另一侧指纹
    无从取，拿默认口径硬比会伪造差异。
    """
    pairs = k8s_dao.list_check_rows_for_run(scope, conn, project_slug, run_id=run_id)
    if not pairs:
        return None
    clusters_by_id = {
        cluster.id: cluster
        for cluster in k8s_dao.list_clusters(scope, conn, project_slug)
    }
    clusters: list[dict] = []
    for name, row in pairs:
        item = _k8s_cluster_item(name, row.check, 0.0)
        if row.fingerprint:
            cluster = clusters_by_id.get(row.cluster_id)
            if cluster is not None:
                current_fp = fail_keys_fingerprint(
                    k8s_dao.fail_keys_for(scope, conn, project_slug, cluster)
                )
                if current_fp != row.fingerprint:
                    item["messages"] = list(item["messages"]) + [
                        "fail 口径在本轮采集后变更过：以上结论按当前口径重述"
                        f"（采集时指纹 {row.fingerprint}，当前 {current_fp}）"
                    ]
        clusters.append(item)
    return {"clusters": clusters, "note": "", **_payload_totals(clusters)}


def _payload_totals(items: list[dict]) -> dict:
    """分区载荷的计数尾（flink 与 rocketmq 两个家族同形：total/fail/attention/warning）。"""
    return {
        "total": len(items),
        "fail": sum(1 for item in items if item["verdict"] == "fail"),
        "attention": sum(
            1 for item in items
            if item["severity"] == "critical" and item["verdict"] == "ok"
        ),
        "warning": sum(1 for item in items if item["severity"] == "warning"),
    }


def _flink_link_item(link_name: str, check, elapsed_ms: float) -> dict:
    """单条链路的报告卡片字段表（当轮装配与 DB 重建共用同一份，绝不各写一份）。"""
    return {
        "name": link_name,
        "verdict": check.verdict,
        "severity": check.severity,
        "metrics": dict(check.metrics),
        "warnings": list(check.warnings),
        "alerts": list(check.alerts),
        "fail_reasons": list(check.fail_reasons),
        "messages": list(check.messages),
        "actions": list(check.actions),
        "elapsed_ms": elapsed_ms,
    }


def _flink_report_payload(
    flink_results: list | None, flink_note: str = "",
) -> dict | None:
    """把本轮回次的 Flink 结果装配成 `core.report` 的 ``flink_report`` 载荷。

    形状（与 `_flink_report_payload_from_run` 的重建路径同构）::

        {"links": [{name, verdict, severity, metrics, warnings, alerts,
                    fail_reasons, messages, actions, elapsed_ms}, …],
         "note": str, "total"/"fail"/"attention"/"warning": int}

    没有链路也没有 note 时返回 ``None``——**没登记链路的项目，报告与旧版逐字节一致**
    （计划 DoD 第 2 条）。
    """
    links = [
        _flink_link_item(link_name, check, getattr(raw, "elapsed_ms", 0.0))
        for link_name, check, raw in flink_results or []
    ]
    if not links and not flink_note:
        return None
    return {"links": links, "note": flink_note, **_payload_totals(links)}


def _flink_report_payload_from_run(
    scope: Scope, conn: sqlite3.Connection, project_slug: str, *, run_id: int,
) -> dict | None:
    """从 `flink_check` 行重建某一轮的 ``flink_report`` 载荷（`read_run_report` 用）。

    与当轮装配（`_flink_report_payload`）的差异只有两处，都是**未持久化**的运行期
    字段：``elapsed_ms`` → 0.0（卡片对 ≤0 显示「-」，不冒充真值）；分发级失败说明
    ``flink_note`` → 不带（没落库）。没有行时返回 ``None``——该轮没采 Flink（老轮次
    / 未登记链路），分区整体不出现，与当轮「空项目」同形。
    """
    pairs = flink_dao.list_checks_for_run(scope, conn, project_slug, run_id=run_id)
    links = [_flink_link_item(name, check, 0.0) for name, check in pairs]
    if not links:
        return None
    return {"links": links, "note": "", **_payload_totals(links)}


def _trend_history_for_run(
    slug: str, conn: sqlite3.Connection, *,
    exclude_run_id: int | None = None, before: str | None = None,
) -> list[dict]:
    """本项目最近 10 次**已完成**轮次的统计摘要（供报告的趋势对比区）。

    两个过滤都是承重的：
    - `exclude_run_id`：**重建**路径上该轮已是终态、会被查出来，不排除就"自己跟自己比"
      → 永远显示「无变化」；
    - `before`：重建**旧**轮次时，历史里可能混进比它更新的轮次，与「与最近一次巡检」
      的标题矛盾；按 `started_at` 上界切掉（ISO 文本同格式，字典序即时间序）。
    """
    history = runs_dao.recent_completed_runs(
        internal_scope(), slug, limit=10, conn=conn,
    )
    if exclude_run_id is not None:
        history = [h for h in history if h.get("id") != exclude_run_id]
    if before is not None:
        # 缺 `started_at` 的条目一律丢弃：拿不到时间就无法判断它是否早于本轮
        # （宁可少一条历史，也不能让"未来的轮次"混进来当"上一次"）。
        history = [h for h in history if h.get("started_at") and h["started_at"] <= before]
    return history


def _pending_timeout_note(note: str, wait_seconds: float, outstanding: set[str]) -> str:
    """agent 主机等待超时的降级文案：逐台写明，数据回退为最近一次采集。"""
    prefix = f"{note}；" if note else ""
    ips = "、".join(sorted(outstanding))
    return prefix + (
        f"其中 {len(outstanding)} 台为上报模式，等待 {wait_seconds:.0f} 秒后仍未上报"
        f"（{ips}），以下为其最近一次采集数据"
    )


def collect_hosts_for_report(
    slug: str,
    conn: sqlite3.Connection,
    *,
    collect: "Callable[..., host_collect.DispatchResult] | None" = None,
    wait_seconds: float | None = None,
    poll_seconds: float | None = None,
    _sleep: "Callable[[float], None]" = time.sleep,
    should_stop: "Callable[[], bool] | None" = None,
) -> dict:
    """本项目**已启用**主机的最新指标摘 → 报告的主机分区数据。

    返回 ``{"hosts": [...], "total"/"ok"/"warn"/"unseen": int, "note": str}``；每台主机是
    ``{"ip","type","environment","summary"}``——**不再有** ``over_threshold``：结论由
    :func:`iims_server.core.host_thresholds.host_verdict` 现算（派生状态不落库，于是"落盘那份"与
    "从 DB 重建那份"不可能分叉）。旧轮次的快照里可能仍带这个键，那是历史数据，读侧
    （``core.report`` 的主机分区）已不读它。``summary`` 是 ``{metric_name: 值}``
    （``host_dao.get_metrics_summary`` 的既有形状）。

    ``collect`` 是采集实现，**默认在调用时才取**（``host_collect.collect_hosts``）——
    写成函数默认值会在 ``def`` 时绑死，测试 monkeypatch ``collect_all_hosts`` 就不生效
    （与 `host_collect.collect_hosts` 同样的理由）。

    **agent 上报主机的等待**（2026-11-12）：dispatch 只给 agent 主机写下待采指令，
    数据要等主机心跳回传（≤1 分钟）。有被下发的主机（``pending``）时，本函数轮询
    待采槽 ``host_agent.request_id`` 是否已清空（回传完成即清空，TTL 内必然有效），
    全部清空提前结束、超时（``wait_seconds``）则逐台降级写明；等待期间用户点停止
    （``should_stop``）会中断等待，由 worker 结束本轮，不生成报告。纯 SSH / 无主机项目
    ``pending`` 为空，完全不进等待分支。``wait_seconds``/``poll_seconds`` 传
    ``None`` 时取模块常量（**运行时取**，测试 monkeypatch 常量即生效——写成
    签名默认值会在 ``def`` 时绑死）。
    """
    wait = AGENT_REPORT_WAIT_SECONDS if wait_seconds is None else wait_seconds
    poll = _AGENT_REPORT_POLL_SECONDS if poll_seconds is None else poll_seconds
    assets = host_dao.list_assets(internal_scope(), conn, slug, only_enabled=True)
    note = ""
    pending: list[str] = []
    if assets:
        dispatcher = collect or host_collect.dispatch_collection
        try:
            # SSH 部分与手动/定时采集共用同一把锁（`host_metrics` 没有唯一索引兜底）；
            # 上报模式的主机只是被下发一次请求（不写 `host_metrics`，所以不占锁）。
            with host_collect.COLLECTION_LOCK:
                result = dispatcher(
                    internal_scope(), conn, slug, [asset.ip for asset in assets], kind="manual"
                )
            pending = list(result.pending)
        except host_collect.CredentialUnavailable as exc:
            note = f"主机指标未采集：{exc}"
        except Exception as exc:  # noqa: BLE001 —— 主机采集绝不拖垮整轮巡检
            logger.exception("巡检期间的主机采集失败")
            note = f"主机指标未采集（采集过程出错）：{exc}"
    if pending:
        # agent 上报主机：等它们把本轮数据报回来（待采槽 request_id 被清空）再读
        # host_metrics，报告里的参数才是"本轮"的。超时则如实降级（AGENTS.md §4：
        # 拿不到不造假、口径差异写进报告）；等待占用 INSPECTION_LOCK 的影响面
        # 见模块常量 AGENT_REPORT_WAIT_SECONDS 的注释。
        deadline = time.monotonic() + wait
        while True:
            outstanding = {
                s.ip
                for s in agent_dao.list_pending(internal_scope(), conn, slug)
                if s.ip in set(pending)
            }
            if not outstanding:
                prefix = f"{note}；" if note else ""
                note = prefix + (
                    f"其中 {len(pending)} 台为上报模式，已在本轮等待窗口内上报，"
                    "数据为各自主机的最新采集值"
                )
                break
            if should_stop is not None and should_stop():
                note = _pending_timeout_note(note, wait, outstanding)
                break
            if time.monotonic() >= deadline:
                note = _pending_timeout_note(note, wait, outstanding)
                break
            _sleep(poll)

    hosts = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(internal_scope(), conn, slug, asset.ip)
        hosts.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "notes": asset.notes or "",
                "summary": summary,
            }
        )

    # 结论**现算**、不落库（`host_verdict` 是纯函数）：这样"落盘那份"与"从 DB 重建那份"
    # 不可能分叉。`unseen` 与 `ok` 的分母口径与旧的 `seen` 完全一致（空摘 = 未采集）。
    verdicts = {host["ip"]: host_verdict(host["summary"]) for host in hosts}
    warned = [h for h in hosts if verdicts[h["ip"]].kind in (KIND_BAD, KIND_WATCH)]
    unseen = [h for h in hosts if verdicts[h["ip"]].kind == KIND_UNKNOWN]
    return {
        "hosts": hosts,
        "total": len(hosts),
        "ok": len(hosts) - len(warned) - len(unseen),
        "warn": len(warned),
        "unseen": len(unseen),
        "note": note,
    }


#: 终态 SQL：只在行仍是 `running` 时生效（避免覆盖并发写下的状态）。
#: 三个写终态的入口各自的语句见下面三处注释（正常 / 停止 / 兜底）。
#: 终态里 ``finished_at`` 的三态（`None` 是**真实值**，所以"别动它"必须另用一个哨兵）：
#:
#: - 传 ``None``：引擎没记完成时刻（如实保持 NULL，重建报告才与落盘那份逐字一致）；
#: - 传 ISO 文本：用引擎自己记的完成时刻（报告页脚用的就是它）；
#: - **不动它**：停止/异常兜底路径用 `_FINISH_KEEP_SQL`（它们不参与报告重建）。
#:
#: 踩过的坑：早先写成 ``COALESCE(?, 现在)``，于是"引擎没记时刻"被兜成"现在"，
#: 重建出来的报告页脚有结束时间、落盘那份却是 ``-``（逐字一致用例当场红）。
_FINISH_KEEP_SQL = (
    "UPDATE inspection_run SET status=?, report_path=?, stop_requested=0 "
    "WHERE id=? AND status='running'"
)
#: 兜底终态（引擎抛异常等）：**没有报告、也没有引擎记的时刻**，`finished_at` 取当前时间，
#: 否则这一行会永远挂着 NULL（"跑完了却说不出什么时候结束"）。
_FINISH_FAILED_SQL = (
    "UPDATE inspection_run SET status=?, "
    "finished_at=COALESCE(finished_at, strftime('%Y-%m-%dT%H:%M:%S','now','localtime')), "
    "report_path=NULL, stop_requested=0 WHERE id=? AND status='running'"
)
_FINISH_WITH_TIME_SQL = (
    "UPDATE inspection_run SET status=?, finished_at=COALESCE(?, finished_at), "
    "report_path=?, stop_requested=0 WHERE id=? AND status='running'"
)


def store_run_results(
    run_id: int,
    result,
    *,
    kind: str,
    hosts: dict | None,
    conn: sqlite3.Connection,
    finish_status: str | None = None,
    report_path: str | None = None,
) -> None:
    """把一轮的逐项结果 + 那一轮的主机快照写进 `item_result`。

    一行 = 一个检查项（应用巡检 / 数据库巡检）；``kind='hosts'``
    的单行放快照。``detail`` 里**绝不放口令**：HTTP 用 `Target.to_dict()`（`core`
    的 Target 不含凭据），数据库巡检用 `asdict(DbInstance)` 里的展示字段。
    """
    rows: list[dict] = []
    # 一键巡检把两部分的逐项结果都落库（主视图在前，另一部分随后）——顺序只影响展示，
    # 重建时按 `kind` 分开取（`read_run_report`），所以不留"谁主谁次"的耦合。
    parts = [("http", result.http)]
    if result.db is not None:
        parts.append(("db", result.db))
    for part_kind, part_report in parts:
        for index, check in enumerate(getattr(part_report, "checks", []) or []):
            rows.append(_result_row(part_kind, check, index))
    rows.append(
        {
            "kind": results_dao.HOSTS_KIND,
            "ordinal": 0,
            "name": "",
            "system": "",
            "verdict": "",
            "elapsed_ms": None,
            "detail": {"hosts": hosts},
        }
    )
    with db.transaction(conn):
        conn.execute("DELETE FROM item_result WHERE run_id = ?", (run_id,))
        conn.executemany(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, "
            "elapsed_ms, detail_json) VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    run_id,
                    row["kind"],
                    int(row.get("ordinal") or 0),
                    row.get("name") or "",
                    row.get("system") or "",
                    row.get("verdict") or "",
                    row.get("elapsed_ms"),
                    json.dumps(row.get("detail") or {}, ensure_ascii=False),
                )
                for row in rows
            ],
        )
        if finish_status is not None:
            conn.execute(
                _FINISH_WITH_TIME_SQL,
                (
                    finish_status,
                    _run_finished_at(result),
                    report_path or None,
                    run_id,
                ),
            )


def _run_finished_at(result) -> str | None:
    """本轮结束时刻（库里的本地时间戳文本），取**引擎自己记的**那个。

    ⚠️ **不要**写成 ``getattr(result, "finished_at", None)``：``RunResults`` 上根本没有这个
    字段（只有 ``kind/http/db``），取不到 → ``_FINISH_WITH_TIME_SQL`` 的
    ``finished_at=COALESCE(NULL, finished_at)`` 保持 NULL。连锁后果（三条一起发生）：
    ``archive_entries`` 用 ``finished_at`` 当 ``collected_at`` → 撞 ``NOT NULL`` 约束、
    被归档线程静默吞掉 → ``slow_sql_history`` 永久为空；DAO 的
    ``finished_at >= cutoff`` 比较对 NULL 恒假 → 慢 SQL 两页永远渲染空页。

    取 ``run_report()`` 而不是 ``result.http``：与报告页脚**同源**，这样
    ``inspection_run.finished_at`` 与落盘报告逐字一致，重建报告也不会多/少一个页脚时刻。
    """
    return _iso(getattr(result.run_report(), "finished_at", None))


def _slow_query_detail(entry) -> dict:
    """`SlowSqlEntry` → **JSON 安全** dict（落库形状）。

    `first_seen` / `last_seen` 在模型层是 `datetime`（真实驱动的 FIRST_SEEN 列
    就返回 datetime），而 `json.dumps` 不认 datetime——漏转换会让
    `store_run_results` 整个事务失败、item_result 一行都不落（2026-11-20 事故：
    含 FIRST_SEEN 的实例每轮巡检全炸，表空间 / 慢 SQL / 日报全空态）。
    落库统一 ISO 文本：读侧（`slow_sql_view._as_datetime` /
    `slow_sql_special._day_of` / `slow_sql_history` 归档）都按
    「datetime 或 ISO 文本」双形态归一；桌面端直连模型不走磁盘，不受影响。
    """
    data = asdict(entry)
    for key in ("first_seen", "last_seen"):
        value = data.get(key)
        if isinstance(value, datetime):
            data[key] = value.isoformat()
    return data


def _result_row(part_kind: str, check, index: int) -> dict:
    """把一个检查项折成 `item_result` 的一行（HTTP / DB 两种形状）。"""
    if part_kind == "db":
        item = check.instance
        detail = {
            "instance": _db_instance_detail(item),
            "version": check.version,
            "metrics": dict(check.metrics or {}),
            "prometheus_metrics": dict(
                getattr(check, "prometheus_metrics", None) or {}
            ),
            "warnings": list(check.warnings or []),
            "messages": list(check.messages or []),
            "slow_queries": [
                _slow_query_detail(entry) for entry in (check.slow_queries or [])
            ],
            # 日志错误快照（2026-11-13，仅 Doris 实例非空）：随 item_result 落库，
            # 由归档线程转写 log_error_snapshot。空列表 = 没采（MySQL/Redis）或采集失败，
            # 两种情况在这层不可区分也不必区分——条目内部的三态字段负责语义。
            "log_errors": [asdict(entry) for entry in (getattr(check, "log_errors", None) or [])],
            # 表空间统计（2026-11-19）：TopN 明细 + 表总数（含 TopN 外）随 item_result
            # 落库，供历史轮次重建报告；刻意不建独立历史表（随 inspection_run 保留 180 天）。
            "table_stats": [
                asdict(entry) for entry in (getattr(check, "table_stats", None) or [])
            ],
            "table_stats_total": getattr(check, "table_stats_total", None),
        }
    else:
        item = check.target
        detail = {
            "target": item.to_dict(),
            "http_status": check.http_status,
            "warning": bool(check.warning),
            "dns_ok": bool(check.dns_ok),
            "dns_ips": list(check.dns_ips or []),
            "cert_not_after": check.cert_not_after,
            "cert_days_left": check.cert_days_left,
            "cert_expired": bool(check.cert_expired),
            "messages": list(check.messages or []),
        }
    return {
        "kind": part_kind,
        "ordinal": index,
        "name": item.name,
        "system": core_models.system_of(item.name),
        "verdict": check.verdict,
        "elapsed_ms": check.elapsed_ms,
        "detail": detail,
    }


def _db_instance_detail(instance) -> dict:
    """数据库巡检的**展示字段**（白名单，绝不含口令）。

    ``id`` 是承重的：``dao/slow_sql_history.archive_entries()`` 与周报趋势
    ``_build_db_trends`` 靠它把慢 SQL 挂到实例上，缺了它们会**静默跳过所有行**
    （``slow_sql_history`` 永远为空）。它是 uuid，不是秘密。

    ``executor._load_items`` 已把 DAO 行的 id 附加到 core 模型上（core `DbInstance`
    本身无此字段）；其他来源（如重建报告的 `_db_report_from_rows`，刻意剥掉 id）
    ``getattr`` 兜底为 ``None``，避免 AttributeError。
    """
    return {
        "id": getattr(instance, "id", None),
        "name": instance.name,
        "kind": instance.kind,
        "host": instance.host,
        "port": instance.port,
        "username": instance.username,
        "database": instance.database,
        "timeout_seconds": instance.timeout_seconds,
        "enabled": instance.enabled,
        "note": instance.note,
    }


def read_run_report(
    run_id: int,
    *,
    conn: sqlite3.Connection,
    for_download: bool = False,
    theme: str = "light",
) -> tuple[str, str] | None:
    """**从 DB 重建**某一轮的报告 HTML；没有逐项结果时返回 ``None``（调用方回落到磁盘文件）。

    重建覆盖 HTTP / DB / 主机 / 慢SQL / 趋势**以及 Flink / RocketMQ / K8s 分区**
    （按 ``run_id`` 从 `flink_check` / `rocketmq_check` / `k8s_check` 现取）**与 AI 摘要
    区块**（从 `ai_interpretation` 缓存行还原，0034）。运行期字段
    未持久化，重建轮与磁盘那份在这两处有已知差异：采集耗时显示「-」、分发级失败说明
    （note）不出现——note-only 的轮次（分发层整段失败）重建后没有该分区，磁盘文件仍是权威。

    Returns:
        ``(html, filename)``；文件名带轮次号（``…_run12_…``）——重建出的内容是**那一轮**的，
        与磁盘上按日覆盖的那份不是同一个东西，名字必须能区分开。
    """
    rows = results_dao.list_for_run(run_id, conn=conn)
    run = runs_dao.get(internal_scope(), run_id, conn=conn)
    if not rows:
        return None
    # 重建按"三部分一起"来：HTTP / DB 的行都取、各自成一份报告，主视图由 `run["kind"]` 决定。
    # 空的 `checks` 不是失败：那一轮可能只有主机部分（或全是停用项），照渲染空分区即可。
    http_rows = [row for row in rows if row["kind"] == "http"]
    db_rows = [row for row in rows if row["kind"] == "db"]

    project_name = _project_name(run["project_slug"], conn)
    db_report = _db_report_from_rows(run, db_rows) if db_rows else None
    http_report = _http_report_from_rows(run, http_rows)
    hosts_snapshot = results_dao.snapshot_for_run(run_id, conn=conn)
    hosts = (hosts_snapshot or {}).get("hosts") if hosts_snapshot else None

    slow_sql_trend = (
        _build_slow_sql_trend(run_id, run["project_slug"], conn)
        if db_rows
        else None
    )
    host_trends = _build_host_trends(run["project_slug"], conn)

    html = core_report.render_html(
        http_report,
        db_report,
        project_name=project_name,
        hosts=hosts,
        slow_sql_trend=slow_sql_trend,
        host_trends=host_trends,
        # 重建的这一轮**已是终态**、会被查出来，必须排除，否则"自己跟自己比"→ 永远"无变化"；
        # 同时按 `started_at` 切掉比它更新的轮次——否则「与最近一次巡检」会比到"未来"。
        trend_history=_trend_history_for_run(
            run["project_slug"], conn, exclude_run_id=run_id,
            before=run["started_at"],
        ),
        # 数据同步 / 消息队列分区同样按 run_id 从 DB 重建（Flink 存量缺陷 seq=118 的
        # 修复）：该轮没采就返回 None、分区整体不出现。耗时与分发级 note 未持久化，
        # 重建轮显示「-」/ 缺失——见 `_*_report_payload_from_run` 的 docstring。
        flink_report=_flink_report_payload_from_run(
            internal_scope(), conn, run["project_slug"], run_id=run_id,
        ),
        rocketmq_report=_rocketmq_report_payload_from_run(
            internal_scope(), conn, run["project_slug"], run_id=run_id,
        ),
        k8s_report=_k8s_report_payload_from_run(
            internal_scope(), conn, run["project_slug"], run_id=run_id,
        ),
        # AI 摘要从缓存行还原（当轮由 worker 写入）：没有行（未启用 AI 的老轮次 /
        # 保留清理过期）→ None、区块整体不出现，与磁盘那份同形。
        ai_summary=_ai_summary_payload_from_run(conn, run["project_slug"], run_id),
        # 主题只影响 CSS 令牌（<html data-theme>），不动任何数据/指标口径。
        theme=theme,
    )

    base = core_report.report_filename(http_report.started_at, project_name)
    filename = f"{base[:-len('.html')]}_run{run_id}.html"
    return html, filename


def _ai_summary_payload_from_run(
    conn: sqlite3.Connection, project_slug: str, run_id: int,
) -> dict | None:
    """从缓存行还原某轮的 AI 摘要载荷（``read_run_report`` 用）；没有行返回 ``None``。

    当轮 worker 已把摘要（或 unavailable 原因）写进 `ai_interpretation`，重建视图
    与磁盘那份因此同形；90 天保留清理过期后行消失 → 区块整体不出现（与
    flink/rocketmq 分区的重建取舍一致）。
    """
    row = ai_dao.latest_for_run(
        internal_scope(), conn, project_slug, run_id=run_id
    )
    if row is None:
        return None
    return {
        "status": row["status"],
        "content": row["content"],
        "reason": row["reason"],
        "model": row["model"],
        "generated_at": row["created_at"],
    }


def _http_report_from_rows(run: sqlite3.Row, rows: list[sqlite3.Row]):
    """把 `item_result` 的 HTTP 行还原成 `InspectionReport`（用于重建报告）。"""
    checks = []
    for row in rows:
        detail = json.loads(row["detail_json"] or "{}")
        target = core_models.Target.from_dict(detail.get("target") or {})
        checks.append(
            core_models.TargetCheck(
                target=target,
                verdict=row["verdict"],
                warning=bool(detail.get("warning")),
                http_status=detail.get("http_status"),
                elapsed_ms=row["elapsed_ms"],
                dns_ok=bool(detail.get("dns_ok")),
                dns_ips=list(detail.get("dns_ips") or []),
                cert_not_after=detail.get("cert_not_after"),
                cert_days_left=detail.get("cert_days_left"),
                cert_expired=bool(detail.get("cert_expired")),
                messages=list(detail.get("messages") or []),
            )
        )
    return core_models.InspectionReport(
        started_at=_parse_text(run["started_at"]),
        finished_at=_parse_text(run["finished_at"]),
        checks=checks,
    )


def _build_slow_sql_trend(
    run_id: int, project_slug: str, conn: sqlite3.Connection
) -> dict:
    """为本轮报告装配趋势：``{实例名: {sql_template: {"prev_max_ms": ...}}}``。

    键用**实例名**（``db_instance`` 有 ``UNIQUE (project_id, name)``，故项目内唯一），
    因为 ``core.report.render_html`` 只认实例名、不认 uuid。
    任何单个趋势查询失败都只让那一条退化为「首次出现」，不影响整份报告。
    """
    from .dao import instances as instances_dao
    from .dao.scope import internal_scope
    from .dao.slow_sql_history import trend_for_digest

    scope = internal_scope()
    names = {
        inst.id: inst.name
        for inst in instances_dao.list_for_project(scope, conn, project_slug)
    }
    trend: dict[str, dict] = {}
    for row in results_dao.list_for_run(run_id, conn=conn):
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        name = instance.get("name") or names.get(instance_id or "") or ""
        if not instance_id or not name:
            continue
        bucket = trend.setdefault(name, {})
        for entry in detail.get("slow_queries") or []:
            digest = entry.get("sql_template") or ""
            if not digest or digest in bucket:
                continue
            found = trend_for_digest(
                scope,
                digest,
                project_slug,
                instance_id,
                exclude_run_id=run_id,
                conn=conn,
            )
            if found:
                bucket[digest] = found
    return trend


def _build_host_trends(
    project_slug: str, conn: sqlite3.Connection, *, days: int = 7
) -> dict[str, dict[str, list[dict]]] | None:
    """为主机趋势图取近 N 天的日粒度数据。

    Returns:
        ``{ip: {metric: [{"date": "YYYY-MM-DD", "value": float}, ...]}}``；
        没有主机或没有时序数据时返回 ``None``（调用方不传给 ``render_html``）。

    阈值带由 ``core.report.HOST_TREND_METRICS`` 提供（单一来源，与趋势分析页共用）。
    """
    from datetime import timedelta

    from .dao import host_monitor as assets_dao
    from .dao import metric_timeseries as ts_dao
    from .dao.scope import internal_scope

    hosts = assets_dao.list_assets(internal_scope(), conn, project_slug)
    if not hosts:
        return None

    end_date = datetime.now()
    start_date = end_date - timedelta(days=days)
    start_text = start_date.strftime("%Y-%m-%d")
    end_text = end_date.strftime("%Y-%m-%d")

    # 只取 HOST_TREND_METRICS 里的 3 个核心指标（与报告/趋势页一致）
    metric_names = ["cpu_usage", "memory_usage", "disk_usage"]

    trends: dict[str, dict[str, list[dict]]] = {}
    for host in hosts:
        ip = host.ip
        if not ip:
            continue
        try:
            data = ts_dao.query_trend(
                internal_scope(),
                conn,
                project_slug,
                scope_type="host",
                scope_id=ip,
                metric_names=metric_names,
                start_date=start_text,
                end_date=end_text,
                granularity="daily",
            )
        except Exception:
            # 单台主机查询失败不影响其他主机（单向降级，与 AGENTS.md §4 第 2 条一致）
            continue

        host_trends: dict[str, list[dict]] = {}
        for metric, points in data.items():
            if points:
                host_trends[metric] = [
                    {"date": pt.timestamp, "value": pt.value} for pt in points
                ]
        if host_trends:
            trends[ip] = host_trends

    return trends if trends else None


def _db_report_from_rows(run: sqlite3.Row, rows: list[sqlite3.Row]):
    """把 `item_result` 的 DB 行还原成 `DbInspectionReport`。"""
    from iims_server.core.db_models import (
        DbCheck,
        DbInspectionReport,
        DbInstance,
        SlowSqlEntry,
        table_stats_from_detail,
        table_stats_total_from_detail,
    )

    checks = []
    for row in rows:
        detail = json.loads(row["detail_json"] or "{}")
        # ``DbInstance`` 不含 ``id``（那是服务端的 uuid 字段），从 detail 里剔除
        instance_dict = {k: v for k, v in (detail.get("instance") or {}).items() if k != "id"}
        instance = DbInstance(**{**instance_dict, "password": ""})
        checks.append(
            DbCheck(
                instance=instance,
                verdict=row["verdict"],
                elapsed_ms=row["elapsed_ms"],
                version=detail.get("version"),
                metrics=dict(detail.get("metrics") or {}),
                prometheus_metrics=dict(detail.get("prometheus_metrics") or {}),
                warnings=list(detail.get("warnings") or []),
                messages=list(detail.get("messages") or []),
                slow_queries=[
                    SlowSqlEntry(**entry) for entry in (detail.get("slow_queries") or [])
                ],
                # 表空间统计还原（2026-11-19）：坏形状守卫单源在
                # `db_models.table_stats_from_detail`（Web 一览页共用同一份实现）。
                table_stats=table_stats_from_detail(detail.get("table_stats")),
                table_stats_total=table_stats_total_from_detail(
                    detail.get("table_stats_total")
                ),
            )
        )
    return DbInspectionReport(
        started_at=_parse_text(run["started_at"]),
        finished_at=_parse_text(run["finished_at"]),
        checks=checks,
    )


def _notify(run_id: int, conn: sqlite3.Connection) -> None:
    """轮次收尾后的通知（尽力而为：`notify.run_completed` 自己吞掉所有异常）。"""
    from . import notify as notify_mod

    notify_mod.run_completed(run_id, conn=conn)


def _iso(value: datetime | None) -> str | None:
    """datetime → 库里的本地时间戳文本（与 `models.now_text()` 同形）；None 原样返回。"""
    return value.astimezone().isoformat(timespec="seconds") if value is not None else None


def _parse_text(value: str | None) -> datetime | None:
    """`inspection_run` 的时间戳 → datetime（与 `iims_server.models.parse_text` 同形兜底）。"""
    from .models import parse_text

    return parse_text(value) if value else None


def _project_name(slug: str, conn: sqlite3.Connection) -> str:
    """报告标题/文件名用的项目名；查不到就退回 slug（不抛）。"""
    row = conn.execute("SELECT name FROM project WHERE slug=?", (slug,)).fetchone()
    return (row["name"] if row else "") or slug


def _archive_slow_sql(run_id: int, project_slug: str) -> None:
    """从 item_result 提取派生数据，写入 `slow_sql_history` 与 `log_error_snapshot`。

    以独立线程调用（fire-and-forget），不阻塞巡检结果落库。
    **失败不抛**（不影响巡检结果和报告生成），但会**记一条 warning**：
    这里曾经完全静默，于是"`collected_at` 撞 NOT NULL"与"`instance_id` 撞外键"
    这两类系统性失败在生产上**毫无痕迹**，症状只剩"慢 SQL 页面永远是空的"。
    巡检结论照旧不受影响（单向降级）；日志只用于事后定位。

    ``connect()`` 也必须在 try 里：它在外层抛错时会撞上未绑定的 ``conn``（finally 里），
    异常逃出守护线程（pytest 里表现为 ``PytestUnhandledThreadExceptionWarning``，
    数据目录不可写时必现）。
    """
    import iims_server.db as db_mod
    from . import paths as server_paths

    conn = None
    try:
        conn = db_mod.connect(server_paths.db_file())
        conn.row_factory = sqlite3.Row
        # ⚠️ 单点：本模块是 `iims_server.executor`，`..dao` 会解析成不存在的 `iims.dao`
        # （曾是 `..dao` → `ImportError: attempted relative import beyond top-level package`，
        # 每次归档都在这里死掉、被上面的 except 吞掉 ⇒ 归档从未成功过一次）。
        from .dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)
    except Exception:  # noqa: BLE001 — 归档失败不影响巡检结果
        logger.warning(
            "慢 SQL 归档失败（不影响本轮结论）：run_id=%s project=%s",
            run_id, project_slug, exc_info=True,
        )
    # 日志错误快照（2026-11-13）：**独立的 try**。与慢 SQL 归档共用一个连接但
    # 失败互不牵连——慢 SQL 归档炸了不该连累日志快照，反之亦然。
    try:
        from .dao.log_snapshot import archive_log_errors

        archived = archive_log_errors(run_id, project_slug, conn=conn)
        if archived:
            logger.info("日志错误快照归档完成：run_id=%s project=%s 条目=%d", run_id, project_slug, archived)
    except Exception:  # noqa: BLE001 — 归档失败不影响巡检结果
        logger.warning(
            "日志错误快照归档失败（不影响本轮结论）：run_id=%s project=%s",
            run_id, project_slug, exc_info=True,
        )
    finally:
        if conn is not None:
            conn.close()


def _schedule_slow_sql_archive(run_id: int, project_slug: str) -> None:
    """以独立线程启动慢 SQL 归档（fire-and-forget）。"""
    threading.Thread(
        target=_archive_slow_sql,
        args=(run_id, project_slug),
        daemon=True,
        name="inspection-archive",
    ).start()


# —— AI 慢 SQL 优化建议（C 形态，2026-11-19）——
#
# 巡检后自动生成 = 每轮出网，默认关闭（IIMS_AI_ADVICE_ENABLED=0，独立闸门）；
# provider 配置统一走 llm_gateway 的 IIMS_LLM_*（2026-11-22 起，全站一套）。
# 与慢 SQL 归档同款：独立 daemon 线程、自开连接、吞异常、不碰 verdict / INSPECTION_LOCK。
# 生成逻辑全在 iims_server/llm/（core 不依赖 LLM / HTTP，AGENTS §2）；HTTP 出口唯一走 llm_gateway。


def _generate_ai_advice(run_id: int, project_slug: str) -> None:
    """后台线程体：生成 AI 建议；失败只记日志，不影响本轮结论。"""
    from .llm.generator import generate_for_run

    conn = None
    try:
        conn = db.connect(paths.db_file())
        conn.row_factory = sqlite3.Row
        outcome = generate_for_run(run_id, project_slug, conn=conn)
        if outcome.reason or outcome.failed:
            logger.warning(
                "AI 建议生成未完成（不影响本轮结论）：run_id=%s project=%s 结果=%s",
                run_id, project_slug, outcome.as_dict(),
            )
        elif outcome.generated or outcome.cached:
            logger.info(
                "AI 建议生成完成：run_id=%s project=%s 新增=%d 命中缓存=%d",
                run_id, project_slug, outcome.generated, outcome.cached,
            )
    except Exception:  # noqa: BLE001 — 单向降级，绝不外抛守护线程
        logger.warning(
            "AI 建议生成失败（不影响本轮结论）：run_id=%s project=%s",
            run_id, project_slug, exc_info=True,
        )
    finally:
        if conn is not None:
            conn.close()


def _schedule_ai_advice(run_id: int, project_slug: str) -> None:
    """以独立线程启动 AI 建议生成（fire-and-forget，默认配置关闭时线程内直接跳过）。"""
    threading.Thread(
        target=_generate_ai_advice,
        args=(run_id, project_slug),
        daemon=True,
        name="inspection-ai-advice",
    ).start()


# ---------- 审计 ----------
#
# ⚠️ ``action=`` 必须在每个调用点写成**字面量**：`tests/test_server_audit_labels.py`
# 用 AST 扫全部 ``audit_dao.record(...)`` 调用点，非字面量会让中文标签守卫**扫不到**它
# （那条守卫刻意不静默跳过——写在变量里正好把这次要防的漂移藏起来）。
# 所以这里只抽公共字段，调用点各自写 action。


def _actor(user) -> tuple[str, str]:
    """从 ``User``（或裸 username 字符串）取 ``(user_id, username)``。

    ``user_id`` 取 ``user.id``（UUID，带 project_id 的审计行必须有它）；username 进 detail，
    用户被删后审计页仍能显示是谁触发的。
    """
    if user is None:
        return "", ""
    return getattr(user, "id", ""), getattr(user, "username", user)


def _audit_fields(user, kind: str, *, triggered_by: str = "manual") -> tuple[str, dict]:
    """审计的公共实参：``(user_id, detail)``；``kind`` 是 ``'http'`` / ``'db'``。

    故意**不**把 ``action`` 也收进来：那样调用点就得写 ``action=action``，AST 守卫扫不到
    字面量（见本节开头的说明）。
    """
    user_id, username = _actor(user)
    detail = {"kind": kind, "triggered_by": username}
    if triggered_by == "scheduler":
        # 定时任务触发的轮次：没有操作者（见 start_run 的说明）
        detail["scheduled"] = True
    return user_id, detail
