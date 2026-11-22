# iims_server/timeseries.py
"""时序数据采集（B3）：把每次巡检的指标写入 `metric_timeseries` 表。

    **写入时机**：`executor._worker` 完成主机采集与告警检测之后、写报告之前。
    **写入失败绝不拖垮巡检**（单向降级，AGENTS.md §4 第 2 条）——调用点用 try/except 包住。

    **指标来源与口径**：
    - 主机（scope='host'）：`collect_hosts_for_report` 返回的每台主机 `summary`
      （`host_dao.get_metrics_summary` 的形状，值可能是 float/str/None——只有 float 才写入）；
    - 数据库（scope='db_instance'）：`DbCheck.prometheus_metrics` 里**可解析为 float** 的键。
      慢 SQL 是累计快照/窗口口径（MySQL 累计、Doris 近 7 天），**不拆进时序**——
      趋势口径见 `docs/designs/v1.1-api-spec.md`，避免把两种不同口径的数字混进同一条曲线。
    - Flink 链路（scope='flink_link'，2026-11-08 Flink 巡检设计 §8 / 实施计划 §0 第 2 条）：
      `FlinkRaw.numeric` 白名单里的裸值，**指标名不加前缀**（scope 已经表达了归属）；
      `tm_id_set_hash` 这类哈希/时间戳键不进（没有趋势意义）。
    - RocketMQ 集群（scope='rocketmq_cluster'，2026-11-09 设计 §6 存储行）：
      `MqRaw.numeric` 白名单里的裸值，指标名保持裸名；`lane_*` 健康位、
      `collected_ts` 等非趋势键不进。
    - K8s 集群（scope='k8s_cluster'，0024 / k8s_verdict 表契约）：`K8sRaw` 经
      `k8s_verdict.numeric_metrics()` 的**集群级**四个键。逐节点键
      （``k8s:<节点名>:limits_mem_pct`` 等）含节点名、无法进固定的趋势白名单，
      且节点级曲线在集群粒度的趋势页没有读者——留在 `k8s_metrics` 快照与卡片里。
    - HTTP 目标（scope='http_target'，2026-11-13 证书告警设计 §5）：每条检查项的
      `TargetCheck.cert_days_left`（checkers 第 5 步无条件采集；证书取不到的目标不写）。
      scope_id 是目标名（`UNIQUE(project_id, name)`，与 db_instance 用实例名同一取舍）。
      **scope 全集的权威注释即本 docstring**——已应用的迁移 SQL（0018 行内注释只列了
      前两个 scope）不回改，避免对账风险。
    """

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from iims_server.core.db_models import DbInspectionReport

from . import db, paths
from .dao import metric_timeseries as ts_dao
from .dao.scope import internal_scope
from .k8s_verdict import numeric_metrics

__all__ = [
    "collect_and_store_timeseries",
    "FLINK_TIMESERIES_METRICS",
    "FLINK_METRIC_LABELS",
    "ROCKETMQ_TIMESERIES_METRICS",
    "K8S_TIMESERIES_METRICS",
]

logger = logging.getLogger(__name__)

#: 主机摘里值得进时序的指标白名单（数值型；`over_80_partitions` 等文本型不进）。
#: 百分比四键（cpu_usage 的口径是「开机以来均值」）+ 负载三键（/proc/loadavg，
#: 无量纲负载值非百分比；2026-11-12 起进时序供趋势页画「CPU 负载」曲线，
#: cpu_usage 本身保留写入（历史连续），只是趋势页不再展示。
_HOST_METRICS: tuple[str, ...] = (
    "cpu_usage", "memory_usage", "disk_usage", "inode_usage",
    "cpu_loadavg", "cpu_loadavg_5", "cpu_loadavg_15",
)

#: Flink 裸指标里值得画曲线的白名单（计划 §0 第 2 条：指标名保持裸名）。
#: 排除 `tm_id_set_hash`（哈希）/ `collected_ts`（时间戳）/ 各布尔事件键——没有趋势意义。
_FLINK_METRICS: tuple[str, ...] = (
    "lag_seconds", "binlog_days_left", "backpressure_ms_per_sec",
    "gc_time_ms_per_sec", "shared_storage_used_pct", "restarts_total",
    "checkpoint_failed_recent", "checkpoint_duration_ratio",
    "num_records_in_errors", "snapshot_progress",
    "source_in_per_sec", "sink_out_per_sec", "job_running",
)

#: 公开别名：趋势页 / 链路详情页的指标闭集合**只认这一份**，不在页面里再抄一遍白名单。
FLINK_TIMESERIES_METRICS: tuple[str, ...] = _FLINK_METRICS

#: 时序裸指标的中文标签。措辞与 `flink_verdict.ITEM_LABELS` 对齐；没进检查项的
#: 指标（重启累计 / 吞吐 / 快照进度等）在这里补齐，页面不许自己另写一份映射。
FLINK_METRIC_LABELS: dict[str, str] = {
    "lag_seconds": "消费延迟（秒）",
    "binlog_days_left": "Binlog 剩余余量（天）",
    "backpressure_ms_per_sec": "反压时长占比（ms/s）",
    "gc_time_ms_per_sec": "TM GC 耗时（ms/s）",
    "shared_storage_used_pct": "共享存储水位（%）",
    "restarts_total": "累计重启次数",
    "checkpoint_failed_recent": "近 10 次 checkpoint 失败数",
    "checkpoint_duration_ratio": "Checkpoint 耗时/超时",
    "num_records_in_errors": "记录处理错误数",
    "snapshot_progress": "全量快照进度（%）",
    "source_in_per_sec": "源端输入（条/秒）",
    "sink_out_per_sec": "目标端输出（条/秒）",
    "job_running": "作业运行中（1/0）",
}

#: RocketMQ 裸指标里值得画曲线的白名单（2026-11-09 设计 §6 存储行：指标名保持裸名）。
#: 排除 `lane_*`（健康位）/ `collected_ts`（时间戳）/ `r20_business_impact` 等布尔配置键。
_ROCKETMQ_METRICS: tuple[str, ...] = (
    "pod_not_ready", "pod_restarts_total_max", "pod_restarts_delta",
    "warning_events_1h", "broker_group_total", "broker_group_incomplete_count",
    "broker_group_same_node", "ns_pod_ready_count", "nodeport_unreachable",
    "pv_partition_used_pct", "pv_partition_hosts_missing", "broker_heap_ratio",
)

#: 公开别名：趋势页的指标闭集合**只认这一份**（与 Flink 的公开别名同一理由）。
ROCKETMQ_TIMESERIES_METRICS: tuple[str, ...] = _ROCKETMQ_METRICS

#: RocketMQ 裸指标的中文标签（趋势页唯一标签来源，页面不许自己另写一份映射）。
ROCKETMQ_METRIC_LABELS: dict[str, str] = {
    "pod_not_ready": "Pod 未就绪数",
    "pod_restarts_total_max": "Pod 重启累计最大值",
    "pod_restarts_delta": "Pod 重启增量（跨轮）",
    "warning_events_1h": "近 1h Warning 事件数",
    "broker_group_total": "Broker 分组数",
    "broker_group_incomplete_count": "Broker 组内配对残缺数",
    "broker_group_same_node": "Broker 主备同节点组数",
    "ns_pod_ready_count": "NameServer Pod 就绪数",
    "nodeport_unreachable": "NodePort 不可达数",
    "pv_partition_used_pct": "PV 分区使用率（%）",
    "pv_partition_hosts_missing": "PV 宿主机缺指标数",
    "broker_heap_ratio": "Broker 堆/Xmx 比",
}

#: K8s 集群级趋势白名单：`k8s_verdict.numeric_metrics()` 的四个固定键。
#: 逐节点键（``k8s:<节点名>:…``）含节点名，不进固定白名单（见模块 docstring）。
_K8S_METRICS: tuple[str, ...] = (
    "k8s:nodes:total", "k8s:nodes:not_ready",
    "k8s:pods:total", "k8s:pods:unscheduled_pending",
)

#: 公开别名：趋势页的指标闭集合**只认这一份**。
K8S_TIMESERIES_METRICS: tuple[str, ...] = _K8S_METRICS

#: K8s 裸指标的中文标签（趋势页唯一标签来源）。
K8S_METRIC_LABELS: dict[str, str] = {
    "k8s:nodes:total": "节点总数",
    "k8s:nodes:not_ready": "未就绪节点数",
    "k8s:pods:total": "容器组总数",
    "k8s:pods:unscheduled_pending": "未调度 Pending 容器组数",
}


def _float_or_none(value: object) -> float | None:
    """宽松解析数值：能转 float 就转，否则 None（空串/文本/None 都算拿不到）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _host_records(hosts: dict | None) -> list[dict]:
    """主机摘 → 时序记录（只取白名单里的数值型指标）。"""
    if not hosts:
        return []
    records: list[dict] = []
    for host in hosts.get("hosts", []):
        summary = host.get("summary") or {}
        for metric in _HOST_METRICS:
            value = _float_or_none(summary.get(metric))
            if value is not None:
                records.append({
                    "scope": "host",
                    "scope_id": host["ip"],
                    "metric_name": metric,
                    "metric_value": value,
                })
    return records


def _db_records(db_report: DbInspectionReport | None) -> list[dict]:
    """DB 巡检结果 → 时序记录（prometheus_metrics 里可解析为 float 的键）。"""
    if db_report is None:
        return []
    records: list[dict] = []
    for check in db_report.checks:
        prometheus = getattr(check, "prometheus_metrics", None) or {}
        instance_name = check.instance.name
        for metric_name, raw in prometheus.items():
            value = _float_or_none(raw)
            if value is not None:
                records.append({
                    "scope": "db_instance",
                    "scope_id": instance_name,
                    "metric_name": metric_name,
                    "metric_value": value,
                })
    return records


def _flink_records(flink_results: list | None) -> list[dict]:
    """Flink 轮次结果 → 时序记录（``(链路 id, 裸指标白名单)``；车道 a：只记数据）。

    ``flink_results`` 是 executor 传的 ``(link_name, check, raw)`` 列表；
    ``raw`` 缺席（定时车道不会走到这里，采集失败的链路也没有 raw）自然跳过。
    """
    records: list[dict] = []
    for _link_name, _check, raw in flink_results or []:
        numeric = getattr(raw, "numeric", None) or {}
        scope_id = getattr(raw, "link_id", "") or ""
        if not scope_id:
            continue
        for metric in _FLINK_METRICS:
            value = numeric.get(metric)
            if isinstance(value, bool):
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            records.append({
                "scope": "flink_link",
                "scope_id": scope_id,
                "metric_name": metric,
                "metric_value": value,
            })
    return records


def _rocketmq_records(rocketmq_results: list | None) -> list[dict]:
    """RocketMQ 轮次结果 → 时序记录（``(集群 id, 裸指标白名单)``；车道 a：只记数据）。

    ``rocketmq_results`` 是 executor 传的 ``(cluster_name, check, raw)`` 列表；
    ``raw`` 缺席（采集失败的集群没有 raw）自然跳过。
    """
    records: list[dict] = []
    for _cluster_name, _check, raw in rocketmq_results or []:
        numeric = getattr(raw, "numeric", None) or {}
        scope_id = getattr(raw, "cluster_id", "") or ""
        if not scope_id:
            continue
        for metric in _ROCKETMQ_METRICS:
            value = numeric.get(metric)
            if isinstance(value, bool):
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            records.append({
                "scope": "rocketmq_cluster",
                "scope_id": scope_id,
                "metric_name": metric,
                "metric_value": value,
            })
    return records


def _k8s_records(k8s_results: list | None) -> list[dict]:
    """K8s 轮次结果 → 时序记录（``(集群 id, 集群级白名单)``；车道 a：只记数据）。

    ``k8s_results`` 是 executor 传的 ``(cluster_name, check, raw)`` 列表；
    ``raw`` 缺席（采集失败的集群没有 raw）自然跳过。`K8sRaw` 没有 ``numeric``
    字段（不同于 Flink/RocketMQ），集群级裸值由 `k8s_verdict.numeric_metrics`
    从快照现算。
    """
    records: list[dict] = []
    for _cluster_name, _check, raw in k8s_results or []:
        if raw is None:
            continue
        if getattr(raw, "flags", None):
            # 探测类早退（不可达/凭据失效）：快照没跑成，numeric_metrics 的 0 计数
            # 会冒充"集群 0 节点"的事实——趋势里一条都不写（A13③ 同口径）。
            continue
        numeric = numeric_metrics(raw)
        scope_id = getattr(raw, "cluster_id", "") or ""
        if not scope_id:
            continue
        for metric in _K8S_METRICS:
            value = numeric.get(metric)
            if isinstance(value, bool):
                continue
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            records.append({
                "scope": "k8s_cluster",
                "scope_id": scope_id,
                "metric_name": metric,
                "metric_value": value,
            })
    return records


def _http_records(http_results: list | None) -> list[dict]:
    """HTTP 检查项 → 时序记录（``cert_days_left``，scope='http_target'）。

    证书取不到（None）的目标不写——「拿不到的指标不要输出该 key」。
    过期（负值）照写：时序只记数据事实，不做告警式跳过（那是 alert_engine 的分工）。
    """
    records: list[dict] = []
    for item in http_results or []:
        raw = getattr(item, "cert_days_left", None)
        target = getattr(item, "target", None)
        if raw is None or isinstance(raw, bool) or target is None:
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        records.append({
            "scope": "http_target",
            "scope_id": target.name,
            "metric_name": "cert_days_left",
            "metric_value": value,
        })
    return records


def collect_and_store_timeseries(
    conn: sqlite3.Connection,
    slug: str,
    *,
    hosts: dict | None,
    db_report: DbInspectionReport | None,
    flink_results: list | None = None,
    rocketmq_results: list | None = None,
    k8s_results: list | None = None,
    http_results: list | None = None,
    collected_at: datetime | None = None,
) -> int:
    """把本轮巡检的指标写入 `metric_timeseries`，返回写入行数。

    **绝不抛异常**：任何失败只记日志（调用点不再包一层 try/except 也安全）。
    """
    try:
        records = (
            _host_records(hosts) + _db_records(db_report)
            + _flink_records(flink_results) + _rocketmq_records(rocketmq_results)
            + _k8s_records(k8s_results) + _http_records(http_results)
        )
        if not records:
            return 0
        written = ts_dao.create_records(
            internal_scope(), conn, slug, records, collected_at=collected_at
        )
        logger.info("时序数据写入完成：项目=%s 写入=%d 条", slug, written)
        return written
    except Exception:  # noqa: BLE001 —— 时序写入绝不拖垮巡检
        logger.exception("时序数据写入失败（不影响巡检结果）：项目=%s", slug)
        return 0
