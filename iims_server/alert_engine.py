# iims_server/alert_engine.py
"""告警检测引擎（v1.1 主动告警）。

每次巡检后检查主机指标（`host_metrics` 摘要）与数据库指标（`DbCheck.prometheus_metrics`）
是否超阈值，生成 `alert_records`。与现有 `host_thresholds.host_verdict()` 互补：
- `host_verdict()` 判断主机整体结论（ok/watch/bad），用于报告展示
- `alert_engine` 判断具体指标是否触发告警，用于主动通知

**检测范围**（与 `rules_dao.DEFAULT_THRESHOLDS` 对齐，8.4 适配设计 §5）：
- 主机：disk_usage / memory_usage / cpu_usage（db_connections 是存量档位，引擎未接入）
- 数据库：db_replication_lag（主从延迟，秒）——复制线程断不走这里：那已把整轮
  verdict 判 fail，由轮次异常通知链路负责，两条链路不重复报警
- Flink CDC 链路（2026-11-08 Flink 巡检设计 §6.1，2026-11-09 车道 a 拍板后接入）：
  - **纯阈值指标**（`flink_*` 已登记 `alert_rules`，项目级可覆盖）：消费延迟 /
    binlog 余量（**越小越糟**，方向特殊处理）/ 反压 / TM GC / 共享存储水位；
  - **verdict 的红色预警**（`FlinkCheck.alert_keys`）：重启预算、checkpoint 0 容忍、
    TM OOM 信号、单台 JM 不可达、ZK 节点掉线等条件判据——阈值比较在 `flink_verdict`
    做过了，这里只做「落记录 + 抑制窗口 + 发邮件」，阈值取 0（事件语义）。
  - **已判 `fail` 的链路整体跳过**：轮次异常通知（飞书 + 邮件）已负责，双发是噪声。
- RocketMQ 集群（2026-11-09 RocketMQ 巡检设计 §6，2026-11-11 并入）：
  - **纯阈值指标**（`rocketmq_*` 已登记 `alert_rules`，项目级可覆盖）：Pod 当日重启
    增量 / 近 1h Warning 事件数 / NodePort 不可达数——NodePort **只有 warning 档**
    （设计 A3：业务影响未确认不判红），红档由 `r20_business_impact` 事件直发；
  - **verdict 直发**（`MqCheck.alert_keys` / `warning_keys`）：拓扑残缺、broker 角色非法、
    PV 水位与堆占比（`warning_only` 封顶黄，不进上面的阈值比较）等条件判据；
  - **已判 `fail` 的集群整体跳过**：轮次异常通知已负责。
  - 对象标识（`AlertTrigger.ip`）是**集群名**，抑制键不互吞。
- K8s 集群（0024 迁移 / k8s_verdict 表契约，与上面两族同构）：
  - **纯阈值指标**（`k8s_*` 已在 `alert_rules` 派生登记，项目级可覆盖）：节点内存/CPU
    超配率与容器组占比——从 `numeric_metrics()` 的逐节点键取**全集群最大值**（判定层
    的节点全量口径，K4/K5）。工作空间汇总 / 24h 重启 / Pending 时长 / PVC 水位四项的
    数值只活在判定层内部（prom 快照 / Pod 现算），这里**不重复实现第二份口径**——
    它们的现象由下面直发通道覆盖（`k8s_workspace_limits_pct` 只登记了红线档，缺档
    整档跳过是引擎的既有约定，不是这里新增的豁免）；
  - **verdict 直发**（`K8sCheck.alert_keys` / `warning_keys`）：不可达/凭据失效以外的
    条件判据（副本基线、入口后端、Pending 超时、PVC 丢失/水位等）——阈值比较已在
    `k8s_verdict` 做过，这里只做「落记录 + 抑制窗口 + 发邮件」；
  - **已判 `fail` 的集群整体跳过**：轮次异常通知已负责。
- HTTP 证书剩余天数（2026-11-13 证书告警设计，v1.2 起；**2026-12-07 改为仅展示，不计入告警**）：
  - 唯一指标 `cert_days_left`（数据源 `TargetCheck.cert_days_left`，checkers 第 5 步
    无条件采集——verify=False 与链路通模式都填充），**lower-is-worse**：
    `value <= threshold` 触发；缺档整档跳过（`get_threshold_or_none`——80.0 兜底在
    lower-is-worse 下等于「80 天内全部 critical」，不是任何人的决定）；
  - **2026-12-07 变更**：`process_alerts_for_run` 不再调用 `check_http_cert_alerts`，
    证书剩余天数仅在巡检报告中展示，不生成告警记录、不发告警邮件；
  - `check_http_cert_alerts` 函数保留供单测验证，内部逻辑不变。

**告警级别**：
- warning：指标超过警戒阈值（如磁盘 70%）
- critical：指标超过严重阈值（如磁盘 90%）

**告警抑制**：同一问题（scope+ip+metric+level）在抑制窗口内只触发一次通知。
Flink 的对象标识（`AlertTrigger.ip`）是**链路名**（设计 §8 告警对象标识：
多链路共用集群时抑制键不互吞；`alert_records.ip` 是文本列，与 DB 侧 `host:port` 同思路）。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import asdict, dataclass
from typing import Sequence

from .dao import alert_records as records_dao
from .dao import alert_rules as rules_dao
from .dao import alert_snapshots as snapshots_dao
from .dao import inspection_runs as runs_dao
from .dao.scope import internal_scope
from . import email_notify, project_notify, run_notice, wecom_notify
from .dao import projects as projects_dao
from .models import now_text

__all__ = [
    "AlertTrigger",
    "check_host_alerts",
    "check_db_alerts",
    "check_flink_alerts",
    "check_rocketmq_alerts",
    "check_k8s_alerts",
    "check_http_cert_alerts",
    "process_alerts_for_run",
]

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AlertTrigger:
    """一条触发的告警。

    ``snapshot_entries`` 只在慢 SQL 类指标有值：当轮 ``check.slow_queries`` 的原始
    `SlowSqlEntry` 元组，供 ``process_alerts_for_run`` 在告警落库时同步写明细快照
    （迁移 0037）——其余指标一律空元组，序列化只发生在真正落快照的那一刻。
    """

    ip: str
    metric: str
    value: float
    threshold: float
    level: str  # 'warning' | 'critical'
    snapshot_entries: tuple = ()


def check_host_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    host_summary: dict,
) -> list[AlertTrigger]:
    """检查一台主机的指标是否触发告警。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        host_summary: 主机指标摘要 {"metric_name": value, ...}。

    Returns:
        触发的告警列表。
    """
    triggers = []
    ip = host_summary.get("ip", "")

    # 检查的指标列表（与 rules_dao.DEFAULT_THRESHOLDS 对齐）
    metrics_to_check = ["disk_usage", "memory_usage", "cpu_usage"]

    for metric in metrics_to_check:
        value = host_summary.get("summary", {}).get(metric)
        if value is None or not isinstance(value, (int, float)):
            continue

        # 检查 critical 级别——缺档整档跳过：get_threshold 的 80.0 兜底不是任何人的决定，
        # 与下方 RocketMQ / K8s 分支同一语义（AGENTS.md §4 第 4 条）
        critical_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, metric, level="critical"
        )
        if critical_threshold is not None and value >= critical_threshold:
            triggers.append(AlertTrigger(
                ip=ip,
                metric=metric,
                value=float(value),
                threshold=critical_threshold,
                level="critical",
            ))
            continue  # 同一指标只报最高级别

        # 检查 warning 级别
        warning_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, metric, level="warning"
        )
        if warning_threshold is not None and value >= warning_threshold:
            triggers.append(AlertTrigger(
                ip=ip,
                metric=metric,
                value=float(value),
                threshold=warning_threshold,
                level="warning",
            ))

    return triggers


#: DB 侧检测的指标 → `DbCheck.prometheus_metrics` 里的取值 key（与时序写入同源）
_DB_METRIC_SOURCES: dict[str, str] = {
    "db_replication_lag": "mysql_slave_status_seconds_behind_master",
}

#: 慢 SQL 类指标：**不走** `prometheus_metrics`，值从 `DbCheck.slow_queries` 现算。
#: MySQL（performance_schema）与 Doris（audit_log）产出的是同一种 `SlowSqlEntry`，
#: 在这里派生才能让两种库共用一条告警规则，也免去在两处采集器各写一遍指标。
#: 四维（2026-12-08 方案 C + 速率补充）：规模 / 严重度 / 趋势 / 速率。
#: `slow_sql_count` 的值是
#: 「本轮 TopN 明细条数」，受 `DB_SLOW_SQL_TOP_N` 约束；critical 默认 10
#: 正好等于该上限，语义是「明细打满」——不要把它当成真实的慢 SQL 总数。
#: `slow_sql_max_ms` 的口径**按库类型分叉**（2026-12-08 路径 A）：
#: - MySQL 的 `MAX_TIMER_WAIT` 是实例启动以来累计值、只增不减，直接拿它判阈值会让
#:   一条历史尖峰长期挂红。这里只在本轮**刷新峰值**时才产出（见 `_mysql_new_peak_ms`），
#:   得到的是「本轮窗口内确实出现过的最慢一次」；
#: - Doris 的 `MAX(query_time)` 本来就带 `time >= 窗口起点`，是**真窗口值**，原样产出——
#:   对它套「变大才报」会漏掉「本轮依然很慢但没有刷新上轮峰值」的真实劣化。
_SLOW_SQL_METRICS: tuple[str, ...] = (
    "slow_sql_count", "slow_sql_max_ms", "slow_sql_spike_digests",
    "slow_sql_exec_per_hour",
)
#: 只有条数指标带明细快照：三维同时命中时不能写三份重复快照（设计 §3.4）。
_SLOW_SQL_SNAPSHOT_METRIC = "slow_sql_count"

#: 速率指标的最小窗口（小时）。低于它说明两轮之间隔得太近（手动补跑、重试），
#: 计数差分的分母太小会把速率放大成噪声，按「不可得」处理而不是硬算。
_SLOW_SQL_MIN_WINDOW_HOURS = 0.25


def _mysql_new_peak_ms(entries, trend_map) -> float | None:
    """MySQL 侧「本轮窗口内可确认的最慢一次」；无一条刷新峰值时返回 ``None``。

    原理：`events_statements_summary_by_digest.MAX_TIMER_WAIT` 是**单调不减**的累计值，
    因此与上一轮同 digest 的 `max_ms`（`slow_sql_history`）比较只有三种结果：

    - **严格变大** → 该峰值必定产生于上一轮采集之后，`cur` 就是本轮窗口内的最慢值，精确；
    - **持平** → 本轮最慢 ≤ 历史峰值，无法确认，**不产出**（历史尖峰长期挂红的根因）；
    - **变小** → 实例重启 / digest 表被 truncate，基线失效，按「无基线」放行。

    无上轮记录（新 digest、上轮不在 TopN、历史已过保留期、归档线程未完成）同样按
    「无基线」放行——这是本策略唯一的假阳性来源，文案里必须注明「无上轮基线」。
    拿不到就放行而不是丢弃：宁可多报一次，也不把真实的首现尖峰吞掉。
    """
    from .core.slow_sql_view import trend_key

    peaks: list[float] = []
    for entry in entries:
        current = float(getattr(entry, "max_ms", 0) or 0)
        if current <= 0:
            continue
        bucket = (trend_map or {}).get(trend_key(entry)) or {}
        try:
            previous = float(bucket.get("prev_max_ms") or 0)
        except (TypeError, ValueError):
            previous = 0.0
        # 无基线（previous<=0）、基线失效（current<previous）、本轮刷新（current>previous）
        # 三种都产出；只有「与历史峰值持平」才判定为本轮没有更慢的语句。
        if previous <= 0 or current != previous:
            peaks.append(current)
    return max(peaks) if peaks else None


def _slow_sql_exec_per_hour(entries, trend_map, kind, window_hours) -> float | None:
    """本轮窗口内慢 SQL 执行速率（次/小时）；不可得返回 ``None``。

    两条取数路径**语义相同、来源不同**（设计 §3.5）：

    - **Doris**：采集侧已按 ``since`` 算好 ``window_count``（本轮窗口内执行次数），
      直接求和。不能用 ``count``——那是**分析窗口**（today/7d/30d）的计数，
      分母会随页面设置变化，等于让一个展示选项改写告警口径。
    - **MySQL**：summary 表只有累计 ``COUNT_STAR``，用 ``slow_sql_history`` 的上一轮
      ``count`` 差分得到窗口计数。无上轮记录、或计数回落（重启 / truncate）的 digest
      跳过不参与求和——宁可少算，不拿累计值冒充窗口值。

    只统计 TopN 内的 digest（上限 ``DB_SLOW_SQL_TOP_N``），因此是「受跟踪慢 SQL 的
    速率」，不是全库慢查询总数；邮件口径说明必须写清这一点。
    """
    if not window_hours or window_hours <= 0:
        return None
    from .core.slow_sql_view import trend_key

    total = 0
    found = False
    for entry in entries:
        if kind == "doris":
            window_count = getattr(entry, "window_count", None)
            if window_count is None:
                continue
            total += int(window_count)
            found = True
            continue
        bucket = (trend_map or {}).get(trend_key(entry)) or {}
        previous = bucket.get("prev_count")
        if not previous:  # None 或 0：没有可用基线，跳过该 digest
            continue
        current = int(getattr(entry, "count", 0) or 0)
        previous = int(previous)
        if current < previous:  # 重启 / truncate，差分无意义
            continue
        total += current - previous
        found = True
    if not found:
        return None
    return round(total / float(window_hours), 2)


def _slow_sql_metric_values(
    check, trend_map=None, *, window_hours: float | None = None,
) -> dict[str, float]:
    """从巡检明细派生慢 SQL 指标；没有明细的实例返回空 dict（不检测）。

    ``trend_map`` 缺省 / 无历史时突增指标**不产出**（拿不到不冒充 0，AGENTS §4 第 2 条）；
    突增判定复用 ``core.slow_sql_view.spike_count``，这里只计数。严重度按库类型分叉：
    MySQL 走「本轮新增峰值」，Doris 直接用窗口值（见 ``_SLOW_SQL_METRICS`` 注释）。
    速率需要 ``window_hours``（两轮间隔），不可得时整档不产出。
    """
    from .core.slow_sql_view import spike_count

    entries = getattr(check, "slow_queries", None) or []
    if not entries:
        return {}
    instance = getattr(check, "instance", None)
    kind = str(getattr(instance, "kind", "") or "")
    values: dict[str, float] = {"slow_sql_count": float(len(entries))}
    if kind == "mysql":
        peak = _mysql_new_peak_ms(entries, trend_map)
    else:
        # Doris（及其它未来类型）的 max_ms 已是窗口值，原样取最大；未知类型保守照报。
        peak = max(
            (float(getattr(entry, "max_ms", 0) or 0) for entry in entries),
            default=0.0,
        )
    if peak:
        values["slow_sql_max_ms"] = float(peak)
    spikes = spike_count(entries, trend_map)
    if spikes:
        values["slow_sql_spike_digests"] = float(spikes)
    rate = _slow_sql_exec_per_hour(entries, trend_map, kind, window_hours)
    if rate is not None:
        values["slow_sql_exec_per_hour"] = rate
    return values


def _format_alert_value(metric: str, value: float) -> str:
    """邮件数值文案：延迟/主从按秒（``120s``），慢 SQL 条数按条、耗时按毫秒，
    天数按 ``20.0 天``，百分比按 ``92.5%``，Flink/RocketMQ 其余带单位。
    """
    if metric in ("slow_sql_count", "slow_sql_spike_digests"):
        return f"{value:g} 条"
    if metric == "slow_sql_max_ms":
        return f"{value:g} ms"
    if metric == "slow_sql_exec_per_hour":
        return f"{value:g} 次/小时"
    if metric == "db_replication_lag" or metric == "flink_lag_seconds":
        return f"{value:g}s"
    if metric == "cert_days_left":
        if value < 0:
            return f"已过期 {-value:.0f} 天"
        return f"{value:.1f} 天"
    if metric == "flink_binlog_days_left":
        return f"{value:.1f} 天"
    if metric in ("flink_backpressure_ms_per_sec", "flink_gc_time_ms_per_sec"):
        return f"{value:g} ms/s"
    if metric in ("rocketmq_pv_partition_used_pct",):
        return f"{value:.1f}%"
    if metric == "rocketmq_broker_heap_ratio":
        return f"{value:.2f}"
    if metric.startswith("flink_") or metric.startswith("rocketmq_"):
        return f"{value:g}"
    return f"{value:.1f}%"


def _slow_sql_metric_note(metric: str) -> str:
    """聚合邮件里每个慢 SQL 维度的口径说明——不许把累计峰值说成「本轮最慢」。

    文案里的数字**一律引用既有常量**（`DB_SLOW_SQL_TOP_N` / `DB_SLOW_SQL_SPIKE_*`），
    不在这里复刻字面量：改上限或突增判定时邮件说明必须跟着变。
    """
    from .core.config import (
        DB_SLOW_SQL_SPIKE_MIN_DELTA, DB_SLOW_SQL_SPIKE_RATIO, DB_SLOW_SQL_TOP_N,
    )

    return {
        "slow_sql_count": (
            f"本轮 TopN 明细条数（上限 {DB_SLOW_SQL_TOP_N}，打满不代表真实总数）"
        ),
        "slow_sql_max_ms": (
            "最慢耗时：MySQL 取本轮新增峰值（与上一轮同 digest 比较，持平即视为本轮"
            "没有更慢的语句），Doris 取本轮窗口峰值；两者不横比"
        ),
        "slow_sql_spike_digests": (
            f"跨轮突增：与上一轮同 digest 相比达到 {DB_SLOW_SQL_SPIKE_RATIO:g} 倍"
            f"且增量 ≥{DB_SLOW_SQL_SPIKE_MIN_DELTA} 条"
        ),
        "slow_sql_exec_per_hour": (
            "本轮窗口内 TopN 慢 SQL 执行次数 ÷ 窗口小时数（只含 TopN，非全库慢查询总数）"
        ),
    }.get(metric, "")


#: Flink 裸指标 key（`FlinkRaw.numeric`）→ 告警规则 metric 名（`alert_rules` 侧）。
#: 只列「纯阈值」指标——条件判据（重启预算 / 0 容忍 checkpoint 等）走 verdict 的
#: 红色预警直发，见 `check_flink_alerts`。
_FLINK_METRIC_SOURCES: dict[str, str] = {
    "flink_lag_seconds": "lag_seconds",
    "flink_binlog_days_left": "binlog_days_left",
    "flink_backpressure_ms_per_sec": "backpressure_ms_per_sec",
    "flink_gc_time_ms_per_sec": "gc_time_ms_per_sec",
    "flink_shared_storage_used_pct": "shared_storage_used_pct",
}

#: **越小越糟**的 Flink 指标（其余默认越大越糟）。
_FLINK_LOWER_IS_WORSE: frozenset[str] = frozenset({"flink_binlog_days_left"})


#: RocketMQ 裸指标 key（`MqRaw.numeric`）→ 告警规则 metric 名（`alert_rules` 侧）。
#: 只列「纯阈值」指标——``pv_partition_used_pct`` / ``broker_heap_ratio`` 在判定层是
#: ``warning_only``（卡片封顶黄），照 Flink checkpoint_duration_ratio 先例**不进**
#: 阈值比较（双档登记会按 critical 发邮件、与卡片分叉），黄档由 part (b) 的
#: ``warning_keys`` 直发；条件判据（副本基线 / 拓扑残缺 / brokerRole 非法等）同走直发，
#: 见 `check_rocketmq_alerts`。
_ROCKETMQ_METRIC_SOURCES: dict[str, str] = {
    "rocketmq_pod_restarts_delta": "pod_restarts_delta",
    "rocketmq_warning_events_1h": "warning_events_1h",
    "rocketmq_nodeport_unreachable": "nodeport_unreachable",
}

#: **越小越糟**的 RocketMQ 指标（P0 全部是越大越糟，留空集保方向处理的形状）。
_ROCKETMQ_LOWER_IS_WORSE: frozenset[str] = frozenset()


def _family_item_label(metric: str) -> str:
    """告警对象的中文名：规则页标签 → Flink/RocketMQ/K8s 检查项标签 → 原样 key。"""
    from .flink_verdict import ITEM_LABELS as FLINK_LABELS
    from .k8s_verdict import ITEM_LABELS as K8S_LABELS
    from .rocketmq_verdict import ITEM_LABELS as ROCKETMQ_LABELS

    return (
        rules_dao.METRIC_LABELS.get(metric)
        or FLINK_LABELS.get(metric)
        or ROCKETMQ_LABELS.get(metric)
        or K8S_LABELS.get(metric)
        or metric
    )


def _event_value(numeric: dict, key: str) -> float:
    """直发事件的载荷值：真实 0.0 保真，缺 key 才落 1.0（事件语义占位）。

    `float(numeric.get(key, 1.0) or 1.0)` 的写法会把真实 0.0 伪造成 1.0
    （`0.0 or 1.0` 落到后者），`alert_records` 里记错值——flink/rocketmq 四处同改。
    """
    value = numeric.get(key)
    return 1.0 if value is None else float(value)


def check_rocketmq_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    rocketmq_results: Sequence,
) -> list[AlertTrigger]:
    """检查一轮巡检的 RocketMQ 集群结果是否触发告警（2026-11-09 设计 §6 告警行）。

    Args:
        rocketmq_results: ``(cluster_name, check, raw)`` 三元组列表——``check`` 是
            `rocketmq_verdict.MqCheck`（轮次车道判定结果），``raw`` 是带 ``numeric``
            的裸指标（``None`` 时跳过阈值检测）。**只由巡检轮次构造**（车道 a）。

    Returns:
        触发的告警列表（``AlertTrigger.ip`` = 集群名）。
    """
    triggers: list[AlertTrigger] = []
    for cluster_name, check, raw in rocketmq_results or []:
        if getattr(check, "verdict", "ok") == "fail":
            # 已判 fail 的不再进告警引擎（轮次异常通知负责，双发是噪声）
            continue
        produced: set[str] = set()

        # ---- (a) 纯阈值指标：走 alert_rules（项目级可覆盖），与卡片颜色解耦 ----
        numeric = getattr(raw, "numeric", None) or {}
        for metric, source_key in _ROCKETMQ_METRIC_SOURCES.items():
            value = numeric.get(source_key)
            if value is None or isinstance(value, bool):
                continue
            value = float(value)
            produced.add(source_key)
            # 单档指标（rocketmq_nodeport_unreachable 只有 warning，设计 A3）缺档
            # 整档跳过——get_threshold 的 80.0 兜底不是任何人的决定
            critical_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="critical"
            )
            hit_critical = critical_threshold is not None and (
                value <= critical_threshold
                if metric in _ROCKETMQ_LOWER_IS_WORSE
                else value >= critical_threshold
            )
            if hit_critical:
                triggers.append(AlertTrigger(
                    ip=cluster_name, metric=metric, value=value,
                    threshold=critical_threshold, level="critical",
                ))
                continue
            warning_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="warning"
            )
            hit_warning = warning_threshold is not None and (
                value <= warning_threshold
                if metric in _ROCKETMQ_LOWER_IS_WORSE
                else value >= warning_threshold
            )
            if hit_warning:
                triggers.append(AlertTrigger(
                    ip=cluster_name, metric=metric, value=value,
                    threshold=warning_threshold, level="warning",
                ))

        # ---- (b) verdict 的红色预警 / 黄标：条件判据直发（阈值比较已在 verdict 做过）----
        for key, text in zip(getattr(check, "alert_keys", []), getattr(check, "alerts", [])):
            if key in produced:
                continue  # (a) 已按项目规则处理过同一现象，不再双发
            triggers.append(AlertTrigger(
                ip=cluster_name, metric=key,
                value=_event_value(numeric, key),
                threshold=0.0, level="critical",
            ))
        for key, text in zip(
            getattr(check, "warning_keys", []), getattr(check, "warnings", []),
        ):
            if key in produced:
                continue
            triggers.append(AlertTrigger(
                ip=cluster_name, metric=key,
                value=_event_value(numeric, key),
                threshold=0.0, level="warning",
            ))
    return triggers


#: K8s 告警指标（`alert_rules` 侧）← `numeric_metrics()` 逐节点键的**后缀**。
#: 数值 = 全集群最大值（判定层 K4/K5 的节点全量口径：任一节点超限都该有人被通知）。
#: 工作空间汇总 / 24h 重启 / Pending / PVC 水位不在这里派生（口径只在判定层，
# 见模块 docstring 的 K8s 小节）。
_K8S_THRESHOLD_SOURCES: dict[str, str] = {
    "k8s_node_limits_mem_pct": ":limits_mem_pct",
    "k8s_node_limits_cpu_pct": ":limits_cpu_pct",
    "k8s_node_pods_pct": ":pods_pct",
}


def _k8s_threshold_values(raw) -> dict[str, float]:
    """`K8sRaw` → 三个节点级阈值指标的取值（逐节点键取最大值；缺键不造 0）。"""
    from .k8s_verdict import numeric_metrics as k8s_numeric

    numeric = k8s_numeric(raw)
    values: dict[str, float] = {}
    for metric, suffix in _K8S_THRESHOLD_SOURCES.items():
        candidates = [
            float(v) for k, v in numeric.items()
            if k.endswith(suffix) and not isinstance(v, bool)
        ]
        if candidates:
            values[metric] = max(candidates)
    return values


def check_k8s_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    k8s_results: Sequence,
) -> list[AlertTrigger]:
    """检查一轮巡检的 K8s 集群结果是否触发告警（0024 / k8s_verdict 表契约）。

    Args:
        k8s_results: ``(cluster_name, check, raw)`` 三元组列表——``check`` 是
            `k8s_verdict.K8sCheck`（轮次车道判定结果），``raw`` 是 `K8sRaw`
            （探测类早退的 flagged raw 没有快照，阈值检测自然跳过）。
            **只由巡检轮次构造**（车道 a）。

    Returns:
        触发的告警列表（``AlertTrigger.ip`` = 集群名）。
    """
    triggers: list[AlertTrigger] = []
    for cluster_name, check, raw in k8s_results or []:
        if getattr(check, "verdict", "ok") == "fail":
            # 已判 fail 的不再进告警引擎（轮次异常通知负责，双发是噪声）
            continue
        produced: set[str] = set()

        # ---- (a) 纯阈值指标：走 alert_rules（项目级可覆盖），与卡片颜色解耦 ----
        values = _k8s_threshold_values(raw) if raw is not None else {}
        for metric, value in values.items():
            produced.add(metric)
            # 与 Flink/RocketMQ 分支同口径：缺档整档跳过（get_threshold_or_none），
            # 不靠 get_threshold 的 80.0 兜底——k8s_workspace_limits_pct 只有红线档，
            # 接进来也照这个形状
            critical_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="critical"
            )
            if critical_threshold is not None and value >= critical_threshold:
                triggers.append(AlertTrigger(
                    ip=cluster_name, metric=metric, value=value,
                    threshold=critical_threshold, level="critical",
                ))
                continue
            warning_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="warning"
            )
            if warning_threshold is not None and value >= warning_threshold:
                triggers.append(AlertTrigger(
                    ip=cluster_name, metric=metric, value=value,
                    threshold=warning_threshold, level="warning",
                ))

        # ---- (b) verdict 的红色预警 / 黄标：条件判据直发（阈值比较已在 verdict 做过）----
        # 指标名是检查项 key（k8s_verdict.ITEM_LABELS），与 (a) 的 `k8s_*` 命名空间不同；
        # 载荷值恒为事件语义占位 1.0（`K8sRaw` 没有 numeric 字典，检查项键与
        # numeric_metrics 的 `k8s:…` 键也不是同一命名空间，无可取的真实值）。
        for key, text in zip(getattr(check, "alert_keys", []), getattr(check, "alerts", [])):
            triggers.append(AlertTrigger(
                ip=cluster_name, metric=key,
                value=1.0,
                threshold=0.0, level="critical",
            ))
        for key, text in zip(
            getattr(check, "warning_keys", []), getattr(check, "warnings", []),
        ):
            triggers.append(AlertTrigger(
                ip=cluster_name, metric=key,
                value=1.0,
                threshold=0.0, level="warning",
            ))
    return triggers


def check_flink_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    flink_results: Sequence,
) -> list[AlertTrigger]:
    """检查一轮巡检的 Flink 链路结果是否触发告警（方案 §6.1 落点表的车道 a 版本）。

    Args:
        flink_results: ``(link_name, check, raw)`` 三元组列表——``check`` 是
            `flink_verdict.FlinkCheck`（轮次车道判定结果），``raw`` 是带
            ``numeric`` / ``flags`` 的裸指标（``None`` 时跳过阈值检测）。
            **只由巡检轮次构造**（车道 a：定时车道不进告警引擎）。

    Returns:
        触发的告警列表（``AlertTrigger.ip`` = 链路名）。
    """
    triggers: list[AlertTrigger] = []
    for link_name, check, raw in flink_results or []:
        if getattr(check, "verdict", "ok") == "fail":
            # 已判 fail 的不再进告警引擎（模块说明的既有分工：轮次异常通知负责）
            continue
        produced: set[str] = set()

        # ---- (a) 纯阈值指标：走 alert_rules（项目级可覆盖），与卡片颜色解耦 ----
        numeric = getattr(raw, "numeric", None) or {}
        flags = getattr(raw, "flags", None) or frozenset()
        for metric, source_key in _FLINK_METRIC_SOURCES.items():
            value = numeric.get(source_key)
            if value is None or isinstance(value, bool):
                continue
            if source_key == "lag_seconds" and "snapshot" in flags:
                continue  # 全量阶段 lag 天然巨大，判了就是假红灯（§6.1 误报抑制）
            value = float(value)
            produced.add(source_key)
            # 与 RocketMQ 分支同口径：缺档整档跳过（get_threshold_or_none），
            # 不靠 get_threshold 的 80.0 兜底——未来 K8s 单档指标接进来也照这个形状
            critical_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="critical"
            )
            hit_critical = critical_threshold is not None and (
                value <= critical_threshold
                if metric in _FLINK_LOWER_IS_WORSE
                else value >= critical_threshold
            )
            if hit_critical:
                triggers.append(AlertTrigger(
                    ip=link_name, metric=metric, value=value,
                    threshold=critical_threshold, level="critical",
                ))
                continue
            warning_threshold = rules_dao.get_threshold_or_none(
                scope, conn, project_id, metric, level="warning"
            )
            hit_warning = warning_threshold is not None and (
                value <= warning_threshold
                if metric in _FLINK_LOWER_IS_WORSE
                else value >= warning_threshold
            )
            if hit_warning:
                triggers.append(AlertTrigger(
                    ip=link_name, metric=metric, value=value,
                    threshold=warning_threshold, level="warning",
                ))

        # ---- (b) verdict 的红色预警 / 黄标：条件判据直发（阈值比较已在 verdict 做过）----
        for key, text in zip(getattr(check, "alert_keys", []), getattr(check, "alerts", [])):
            if key in produced:
                continue  # (a) 已按项目规则处理过同一现象，不再双发
            triggers.append(AlertTrigger(
                ip=link_name, metric=key,
                value=_event_value(numeric, key),
                threshold=0.0, level="critical",
            ))
        for key, text in zip(
            getattr(check, "warning_keys", []), getattr(check, "warnings", []),
        ):
            if key in produced:
                continue
            triggers.append(AlertTrigger(
                ip=link_name, metric=key,
                value=_event_value(numeric, key),
                threshold=0.0, level="warning",
            ))
    return triggers


def _threshold_triggers(
    scope, conn: sqlite3.Connection, project_id: str,
    object_id: str, values: dict[str, float],
    snapshots: dict[str, tuple] | None = None,
) -> list[AlertTrigger]:
    """``metric → 数值`` 统一判 critical / warning（同一指标只报最高级别）。

    从 ``check_db_alerts`` 抽出来的原因：慢 SQL 与 prometheus 两类数据源共用
    同一套阈值读取与抑制对象标识，分开写两份必然漂移。

    读档统一走 ``get_threshold_or_none``：缺档整档跳过——80.0 兜底不是任何人的
    决定，与 RocketMQ / K8s 分支同一语义（AGENTS.md §4 第 4 条）。

    ``snapshots``（可选）：``metric → 明细条目元组``——慢 SQL 类指标把当轮明细随
    trigger 带出去，供落库时写快照；其余指标不传，trigger 不带明细。
    """
    triggers: list[AlertTrigger] = []
    for metric, value in values.items():
        critical_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, metric, level="critical"
        )
        if critical_threshold is not None and value >= critical_threshold:
            triggers.append(AlertTrigger(
                ip=object_id, metric=metric, value=value,
                threshold=critical_threshold, level="critical",
                snapshot_entries=(snapshots or {}).get(metric, ()),
            ))
            continue
        warning_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, metric, level="warning"
        )
        if warning_threshold is not None and value >= warning_threshold:
            triggers.append(AlertTrigger(
                ip=object_id, metric=metric, value=value,
                threshold=warning_threshold, level="warning",
                snapshot_entries=(snapshots or {}).get(metric, ()),
            ))
    return triggers


def _instance_id_map(scope, conn, project_id) -> dict[str, str]:
    """实例名 → 行 id 的映射。

    `core.db_models.DbInstance`（巡检模型）**没有 id 字段**，而
    ``slow_sql_history.instance_id`` 是 ``db_instance.id`` 外键。巡检报告里只有名字，
    所以趋势查询必须按名字反查一次表。读失败只让突增指标本轮不产出（单向降级），
    绝不阻断其余告警。
    """
    from .dao import instances as instances_dao

    try:
        rows = instances_dao.list_for_project(scope, conn, project_id)
    except Exception:  # noqa: BLE001 —— 趋势是增强视图，失败不影响告警主链路
        _logger.exception(
            "读取数据库巡检列表失败，慢 SQL 突增指标本轮不产出：项目=%s", project_id
        )
        return {}
    return {row.name: row.id for row in rows}


def _trend_map_for_check(scope, conn, project_id, check, instance_id, *, run_id=None) -> dict:
    """为本轮慢 SQL 明细取上一轮趋势（逐条查，TopN ≤ 10）。

    任一查询失败只让该条退化为「首次出现」，不影响其余指标（单向降级）。
    ``run_id`` 精确排除本轮，避免自己跟自己比；报告侧与告警侧同一个 DAO 入口。
    ``instance_id`` 由调用方按实例名从 DAO 解析——`DbInstance` 模型本身没有 id 字段。
    """
    from .core.slow_sql_view import trend_key
    from .dao.slow_sql_history import trend_for_digest

    trend_map: dict[str, dict] = {}
    if not instance_id:
        return trend_map
    for entry in getattr(check, "slow_queries", None) or []:
        key = trend_key(entry)
        if not key or key in trend_map:
            continue
        found = trend_for_digest(
            scope, key, project_id, str(instance_id),
            exclude_run_id=run_id, conn=conn,
        )
        if found:
            trend_map[key] = found
    return trend_map


def check_db_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    db_report,
    *,
    run_id: int | None = None,
    window_hours: float | None = None,
) -> list[AlertTrigger]:
    """检查一轮 DB 巡检结果是否触发告警（8.4 适配设计 §5.1）。

    两类数据源：
    - `DbCheck.prometheus_metrics`（`_DB_METRIC_SOURCES` 映射，与时序写入同源，
      **可解析为 float 才有效**）；
    - `DbCheck.slow_queries`（`_SLOW_SQL_METRICS`，从明细现算，MySQL / Doris 通用）。

    巡检失败的实例没有 prometheus 指标、也不会有慢 SQL 明细，自然跳过
    （拿不到不检测）。对象标识（`AlertTrigger.ip`）用 ``host:port``——同主机
    多实例的抑制键（scope+ip+metric+level）不会互相吞掉。
    """
    triggers: list[AlertTrigger] = []
    # 惰性构建：本轮没有任何慢 SQL 明细时不必读一次实例表。
    instance_ids: dict[str, str] | None = None
    for check in getattr(db_report, "checks", None) or []:
        instance = getattr(check, "instance", None)
        if instance is None:
            continue
        prometheus = getattr(check, "prometheus_metrics", None) or {}
        object_id = f"{instance.host}:{instance.port}"

        values: dict[str, float] = {}
        for metric, source_key in _DB_METRIC_SOURCES.items():
            raw = prometheus.get(source_key)
            if raw is None:
                continue
            try:
                values[metric] = float(raw)
            except (TypeError, ValueError):
                continue
        trend_map: dict[str, dict] = {}
        if getattr(check, "slow_queries", None):
            if instance_ids is None:
                instance_ids = _instance_id_map(scope, conn, project_id)
            trend_map = _trend_map_for_check(
                scope, conn, project_id, check,
                instance_ids.get(getattr(instance, "name", "") or ""), run_id=run_id,
            )
        slow_sql_values = _slow_sql_metric_values(
            check, trend_map, window_hours=window_hours
        )
        values.update(slow_sql_values)
        # 快照只在条数指标上写一次：三维同时命中时不能写三份重复明细（设计 §3.4）。
        snapshots = (
            {_SLOW_SQL_SNAPSHOT_METRIC: tuple(check.slow_queries or [])}
            if "slow_sql_count" in slow_sql_values else {}
        )

        triggers.extend(
            _threshold_triggers(scope, conn, project_id, object_id, values,
                                snapshots=snapshots)
        )
    return triggers


def check_http_cert_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    http_results: Sequence,
) -> list[AlertTrigger]:
    """检查一轮 HTTP 巡检的证书剩余天数是否触发告警（证书告警设计 §5）。

    Args:
        http_results: `TargetCheck` 列表（`InspectionReport.checks`，core 引擎产物）。

    Returns:
        触发的告警列表（``AlertTrigger.ip`` = 目标名）。
    """
    triggers: list[AlertTrigger] = []
    for item in http_results or []:
        if (
            getattr(item, "verdict", "ok") == "fail"
            and bool(getattr(item, "cert_expired", False))
        ):
            # 非链路模式下证书过期必然置 fail：该现象已由轮次异常通知负责，
            # 再发阈值邮件就是同一现象双发（F-01）。其余 fail 目标（HTTP 500 等）
            # 的证书照常检测——故障与临期是两个现象（外科式跳过，评审 R1）。
            continue
        target = getattr(item, "target", None)
        raw = getattr(item, "cert_days_left", None)
        if target is None or raw is None or isinstance(raw, bool):
            continue  # 证书取不到不检测（拿不到的指标不冒充，AGENTS §4 第 3 条）
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        # lower-is-worse：剩余天数越少越糟。缺档整档跳过（get_threshold_or_none），
        # 绝不靠 get_threshold 的 80.0 兜底——那在 lower-is-worse 下等于
        # 「80 天内全部 critical」（与 Flink/RocketMQ/K8s 分支同一约定）。
        critical_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, "cert_days_left", level="critical"
        )
        if critical_threshold is not None and value <= critical_threshold:
            triggers.append(AlertTrigger(
                ip=target.name, metric="cert_days_left", value=value,
                threshold=critical_threshold, level="critical",
            ))
            continue
        warning_threshold = rules_dao.get_threshold_or_none(
            scope, conn, project_id, "cert_days_left", level="warning"
        )
        if warning_threshold is not None and value <= warning_threshold:
            triggers.append(AlertTrigger(
                ip=target.name, metric="cert_days_left", value=value,
                threshold=warning_threshold, level="warning",
            ))
    return triggers


def process_alerts_for_run(
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    hosts_data: dict,
    db_report=None,
    flink_results: Sequence | None = None,
    rocketmq_results: Sequence | None = None,
    k8s_results: Sequence | None = None,
    http_results: Sequence | None = None,
) -> dict:
    """处理一轮巡检的告警：检查阈值、记录告警、发送通知。

    Args:
        conn: 数据库连接。
        project_id: 项目 slug。
        run_id: 巡检轮次 ID。
        hosts_data: 主机数据（来自 collect_hosts_for_report 的返回值）。
        db_report: DB 巡检结果（`DbInspectionReport`，可为 None）——DB 指标
            检测与主机共用同一条「抑制判定 → 通知 → 落库」流水线（8.4 适配设计 §5.1）。
        flink_results: Flink 链路的 ``(link_name, check, raw)`` 列表（可选；
            见 :func:`check_flink_alerts`）——**只由巡检轮次传入**（车道 a）。
        rocketmq_results: RocketMQ 集群的 ``(cluster_name, check, raw)`` 列表
            （可选；见 :func:`check_rocketmq_alerts`）——**只由巡检轮次传入**（车道 a）。
        k8s_results: K8s 集群的 ``(cluster_name, check, raw)`` 列表（可选；
            见 :func:`check_k8s_alerts`）——**只由巡检轮次传入**（车道 a）。
        http_results: HTTP 检查项的 `TargetCheck` 列表（可选；
            见 :func:`check_http_cert_alerts`）——**只由巡检轮次传入**。

    Returns:
        {"checked": int, "triggered": int, "notified": int, "suppressed": int}
        其中 checked = 主机数 + DB 实例数 + Flink 链路数 + RocketMQ 集群数
        + K8s 集群数 + HTTP 目标数。
    """
    scope = internal_scope()
    hosts = hosts_data.get("hosts", [])
    db_checks = list(getattr(db_report, "checks", None) or [])
    flink_results = list(flink_results or [])
    rocketmq_results = list(rocketmq_results or [])
    k8s_results = list(k8s_results or [])
    http_results = list(http_results or [])

    result = {
        "checked": (
            len(hosts) + len(db_checks) + len(flink_results)
            + len(rocketmq_results) + len(k8s_results) + len(http_results)
        ),
        "triggered": 0,
        "notified": 0,
        "suppressed": 0,
    }
    all_triggers: list[tuple[AlertTrigger, bool, str]] = []  # (trigger, notified, reason)
    wecom_batch: list[dict] = []

    triggers: list[AlertTrigger] = []
    for host in hosts:
        # 构建 summary 格式（与 host_dao.get_metrics_summary 返回一致）
        host_summary = {
            "ip": host.get("ip", ""),
            "summary": host.get("summary", {}),
        }
        triggers.extend(check_host_alerts(scope, conn, project_id, host_summary))
    # 慢 SQL 速率的分母：本轮与上一轮的间隔（与采集侧 `slow_sql_since` 同源）。
    # 首轮 / 手动补跑过近 / 查询失败 → None，速率档整档不产出（不拿假窗口硬算）。
    window_hours = None
    if run_id is not None:
        try:
            window_hours = runs_dao.window_hours_for_run(
                scope, conn, project_id, run_id
            )
        except Exception:  # noqa: BLE001 —— 窗口算不出只是少一档指标
            _logger.exception("计算巡检窗口失败，慢 SQL 速率指标本轮不产出：项目=%s", project_id)
        if window_hours is not None and window_hours < _SLOW_SQL_MIN_WINDOW_HOURS:
            window_hours = None
    triggers.extend(check_db_alerts(
        scope, conn, project_id, db_report,
        run_id=run_id, window_hours=window_hours,
    ))
    triggers.extend(check_flink_alerts(scope, conn, project_id, flink_results))
    triggers.extend(check_rocketmq_alerts(scope, conn, project_id, rocketmq_results))
    triggers.extend(check_k8s_alerts(scope, conn, project_id, k8s_results))
    # 证书剩余天数仅展示，不计入告警（2026-12-07 需求变更）
    # triggers.extend(check_http_cert_alerts(scope, conn, project_id, http_results))

    # 预筛抑制：慢 SQL 聚合邮件需要提前知道同实例哪些 trigger 会真正通知。
    decisions: list[tuple[AlertTrigger, bool, str]] = []
    for trigger in triggers:
        suppressed, suppress_reason = records_dao.is_suppressed(
            scope, conn, project_id, trigger.ip, trigger.metric, trigger.level
        )
        decisions.append((trigger, suppressed, suppress_reason))

    # 慢 SQL 四维：同一实例同一轮合并为**一封**邮件（设计 §3.3）。级别取成员最高。
    slow_sql_emails: dict[str, tuple[object, str]] = {}
    for trigger, suppressed, _reason in decisions:
        if (
            suppressed
            or trigger.metric not in _SLOW_SQL_METRICS
            or trigger.ip in slow_sql_emails
        ):
            continue
        members = tuple(
            item for item, was_suppressed, _ in decisions
            if not was_suppressed
            and item.ip == trigger.ip
            and item.metric in _SLOW_SQL_METRICS
        )
        trigger_time = now_text()
        outcome = email_notify.send_slow_sql_grouped_email(
            project_id,
            conn=conn,
            level="critical" if any(t.level == "critical" for t in members) else "warning",
            object_name=trigger.ip,
            items=[{
                "metric": _family_item_label(t.metric),
                "value": _format_alert_value(t.metric, t.value),
                "threshold": _format_alert_value(t.metric, t.threshold),
                "level": t.level,
                "note": _slow_sql_metric_note(t.metric),
            } for t in members],
            trigger_time=trigger_time,
        )
        slow_sql_emails[trigger.ip] = (outcome, trigger_time)

    for trigger, suppressed, suppress_reason in decisions:
        result["triggered"] += 1

        if suppressed:
            result["suppressed"] += 1
            # 记录被抑制的告警
            records_dao.create_record(
                scope, conn, project_id, trigger.ip, trigger.metric,
                value=trigger.value,
                threshold=trigger.threshold,
                level=trigger.level,
                notified=False,
                suppressed=True,
                suppress_reason=suppress_reason,
            )
            _logger.info(
                "告警被抑制：项目=%s 对象=%s 指标=%s 级别=%s 原因=%s",
                project_id, trigger.ip, trigger.metric, trigger.level, suppress_reason
            )
            all_triggers.append((trigger, False, suppress_reason))
            continue

        notified = False
        notify_error = ""
        notify_channels = []
        if trigger.metric in _SLOW_SQL_METRICS:
            # 同组三个 trigger 共享一封邮件的结果；计数仍按 trigger 记（设计 §3.3）。
            outcome, trigger_time = slow_sql_emails[trigger.ip]
            notified = outcome.sent
            notify_error = "" if outcome.sent else outcome.reason
            if notified:
                notify_channels.append("email")
        else:
            # 非慢 SQL 指标维持原口径：每个未被抑制的 trigger 一封 A6 阈值告警邮件。
            # 不调 `notify.run_completed`（轮次级通知由执行器统一负责），也不发
            # 轮次级告警邮件 `send_alert_email`（F-01 双重发送）。
            trigger_time = now_text()
            email_outcome = email_notify.send_threshold_alert_email(
                project_id,
                conn=conn,
                level=trigger.level,
                object_name=trigger.ip,
                metric_name=_family_item_label(trigger.metric),
                current_value=_format_alert_value(trigger.metric, trigger.value),
                threshold_value=_format_alert_value(trigger.metric, trigger.threshold),
                trigger_time=trigger_time,
            )
            if email_outcome.sent:
                notified = True
                notify_channels.append("email")
            elif email_outcome.reason:
                notify_error = email_outcome.reason

        if notified:
            result["notified"] += 1

        # 记录告警；快照只在条数指标上写一次（设计 §3.4），写失败不回滚告警本身。
        alert_id = records_dao.create_record(
            scope, conn, project_id, trigger.ip, trigger.metric,
            value=trigger.value,
            threshold=trigger.threshold,
            level=trigger.level,
            notified=notified,
            notify_channel=",".join(notify_channels),
            notify_error=notify_error[:500] if notify_error else "",
            suppressed=False,
        )
        if trigger.metric == _SLOW_SQL_SNAPSHOT_METRIC and trigger.snapshot_entries:
            try:
                snapshots_dao.save_snapshot(
                    scope, conn, project_id, alert_id,
                    [asdict(entry) for entry in trigger.snapshot_entries],
                )
            except Exception:  # noqa: BLE001 —— 快照失败不影响告警落库
                _logger.exception(
                    "慢 SQL 告警明细快照写入失败（不影响告警）：项目=%s 告警=%s",
                    project_id, alert_id,
                )
        wecom_batch.append({
            "alert_id": alert_id,
            "level": trigger.level,
            "object": trigger.ip,
            "metric": _family_item_label(trigger.metric),
            "value": _format_alert_value(trigger.metric, trigger.value),
            "threshold": _format_alert_value(trigger.metric, trigger.threshold),
            "triggered_at": trigger_time,
            "notified": notified,
            "notify_channel": ",".join(notify_channels),
            "notify_error": notify_error,
        })
        all_triggers.append((trigger, notified, notify_error))

    # 企业微信按项目/轮次聚合为一条消息；通道失败只更新通知字段，不影响告警结论。
    if wecom_batch:
        webhook, _reason = project_notify.decrypt_wecom_webhook(project_id, conn=conn)
        if webhook:
            try:
                project = projects_dao.get(scope, conn, project_id)
                project_name = project.name if project is not None else project_id
                content = wecom_notify.build_alert_markdown(
                    project_name,
                    wecom_batch,
                    report_url=run_notice.absolute_link(f"/projects/{project_id}/alerts"),
                )
                wecom_notify.send_wecom_webhook(webhook, content)
            except Exception as exc:  # noqa: BLE001
                error = f"企微发送失败：{exc}"
                for item in wecom_batch:
                    channels = item["notify_channel"]
                    records_dao.update_notification(
                        scope, conn, project_id, item["alert_id"],
                        notified=item["notified"],
                        notify_channel=channels,
                        notify_error="；".join(filter(None, (item["notify_error"], error))),
                    )
            else:
                for item in wecom_batch:
                    channels = [x for x in (item["notify_channel"].split(",") if item["notify_channel"] else []) if x]
                    was_notified = item["notified"]
                    if "wecom" not in channels:
                        channels.append("wecom")
                    records_dao.update_notification(
                        scope, conn, project_id, item["alert_id"],
                        notified=True,
                        notify_channel=",".join(channels),
                        notify_error=item["notify_error"],
                    )
                    if not was_notified:
                        result["notified"] += 1

    return result
