# iims_server/dao/alert_rules.py
"""告警规则 DAO：`alert_rules` 表的读写入口。

**默认阈值**：磁盘 70/90%、CPU 70/85%、内存 80/90%、连接数 60/80%、
主从延迟 60/300 秒（warning/critical）。
自定义阈值存储在 `alert_rules` 表中（按 scope + metric + level 唯一）。

**行级防线**：带 scope 的函数把 ``scope`` 放在**第一个位置参数且无默认值**（防线 1）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from .. import db
from ..flink_verdict import DEFAULT_FLINK_THRESHOLDS as _FLINK_THRESHOLDS
from ..models import now_text
from ..rocketmq_verdict import DEFAULT_ROCKETMQ_THRESHOLDS as _ROCKETMQ_THRESHOLDS
from .scope import Scope

__all__ = [
    "AlertRule",
    "DEFAULT_THRESHOLDS",
    "METRIC_LABELS",
    "list_rules",
    "get_rule",
    "set_rule",
    "set_rules",
    "delete_rule",
    "delete_metric_rules",
    "get_threshold",
    "max_threshold",
    "METRIC_MAX_THRESHOLDS",
]


@dataclass(frozen=True)
class AlertRule:
    """一条告警规则（`alert_rules` 表一行）。"""

    id: int
    scope: str
    metric: str
    threshold: float
    level: str  # 'warning' | 'critical'
    enabled: bool
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "AlertRule":
        return cls(
            id=row["id"],
            scope=row["scope"],
            metric=row["metric"],
            threshold=float(row["threshold"]),
            level=row["level"],
            enabled=bool(row["enabled"]),
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


#: 默认阈值：磁盘 70/90%、内存 80/90%、CPU 70/85%、连接数 60/80%、主从延迟 60/300 秒
#: 级别：warning（警戒）和 critical（严重）
DEFAULT_THRESHOLDS: dict[str, dict[str, float]] = {
    "disk_usage": {"warning": 70.0, "critical": 90.0},
    "memory_usage": {"warning": 80.0, "critical": 90.0},
    "cpu_usage": {"warning": 70.0, "critical": 85.0},
    "db_connections": {"warning": 60.0, "critical": 80.0},
    "db_replication_lag": {"warning": 60.0, "critical": 300.0},
    # ---- Flink CDC 链路（2026-11-08 Flink 巡检设计 §6.2 / 实施计划 §0.1 第 4 条）----
    # 默认值从展示定级的唯一来源**派生**（两处默认值刻意相同），主动告警侧允许按项目
    # 覆盖；覆盖后**报告卡片颜色不跟着变**（展示定级固定，方案 §12.3 第 11 项拍板）。
    # 只登记「纯阈值」指标：重启预算（fixed-delay 终身不回血）与 checkpoint 0 容忍是
    # 条件判据，由 flink_verdict 判、走 verdict.alerts → 告警引擎直发 critical，
    # 在这里做无方向比较会得出与卡片相反的结论（计划 §0.1 第 4 条）。
    "flink_lag_seconds": dict(_FLINK_THRESHOLDS["flink_lag_seconds"]),
    # 余量是**越小越糟**（lower-is-worse，方向处理在 alert_engine）
    "flink_binlog_days_left": dict(_FLINK_THRESHOLDS["flink_binlog_days_left"]),
    "flink_backpressure_ms_per_sec": dict(_FLINK_THRESHOLDS["flink_backpressure"]),
    "flink_gc_time_ms_per_sec": dict(_FLINK_THRESHOLDS["flink_gc_time_ms_per_sec"]),
    "flink_shared_storage_used_pct": dict(_FLINK_THRESHOLDS["flink_shared_storage_used_pct"]),
    # ---- RocketMQ 集群（2026-11-09 RocketMQ 巡检设计 §4.1 / §6 告警行）----
    # 默认值从展示定级的唯一来源（rocketmq_verdict.DEFAULT_ROCKETMQ_THRESHOLDS）
    # **派生**（两处默认值刻意相同、字面量只写一份），主动告警侧允许按项目覆盖；
    # 只登记「纯阈值」指标：副本基线 / 拓扑残缺 / brokerRole 非法等条件判据由
    # rocketmq_verdict 判、走 verdict.alerts → 告警引擎直发 critical。
    "rocketmq_pod_restarts_delta": dict(_ROCKETMQ_THRESHOLDS["rocketmq_pod_restarts_delta"]),
    "rocketmq_warning_events_1h": dict(_ROCKETMQ_THRESHOLDS["rocketmq_warning_events_1h"]),
    "rocketmq_pv_partition_used_pct": dict(_ROCKETMQ_THRESHOLDS["rocketmq_pv_partition_used_pct"]),
    "rocketmq_nodeport_unreachable": dict(_ROCKETMQ_THRESHOLDS["rocketmq_nodeport_unreachable"]),
    "rocketmq_broker_heap_ratio": dict(_ROCKETMQ_THRESHOLDS["rocketmq_broker_heap_ratio"]),
}

#: 指标中文名（页面展示用）
METRIC_LABELS: dict[str, str] = {
    "disk_usage": "磁盘使用率",
    "memory_usage": "内存使用率",
    "cpu_usage": "CPU 使用率",
    "db_connections": "数据库连接数",
    "db_replication_lag": "主从延迟（秒）",
    "flink_lag_seconds": "Flink 消费延迟（秒）",
    "flink_binlog_days_left": "Flink binlog 余量（天，低于阈值告警）",
    "flink_backpressure_ms_per_sec": "Flink 反压时长（ms/s）",
    "flink_gc_time_ms_per_sec": "Flink TM GC 耗时（ms/s）",
    "flink_shared_storage_used_pct": "Flink 共享存储水位（%）",
    "rocketmq_pod_restarts_delta": "RocketMQ Pod 当日重启增量",
    "rocketmq_warning_events_1h": "RocketMQ 近 1h Warning 事件数",
    "rocketmq_pv_partition_used_pct": "RocketMQ PV 底层分区水位（%）",
    "rocketmq_nodeport_unreachable": "RocketMQ NodePort 不可达数",
    "rocketmq_broker_heap_ratio": "RocketMQ Broker 堆/limit 比",
}

#: 阈值上限按指标区分：百分比指标 0–100；主从延迟单位是**秒**（critical 默认 300），
#: 上限放宽到一天——统一卡 0–100 会让秒数档位根本存不进去（8.4 适配设计 §5.2）
METRIC_MAX_THRESHOLDS: dict[str, float] = {
    "db_replication_lag": 86400.0,
    # Flink 指标单位各异（秒 / 天 / ms/s），逐项登记上限，不许吃默认 100
    #（8.4 适配踩过同一个坑：默认上限会把合理档位卡死）
    "flink_lag_seconds": 86400.0,
    "flink_binlog_days_left": 30.0,
    "flink_backpressure_ms_per_sec": 1000.0,
    "flink_gc_time_ms_per_sec": 1000.0,
    "flink_shared_storage_used_pct": 100.0,
    # RocketMQ 指标单位各异（次数 / 事件数 / % / 个数 / 比值），逐项登记上限，
    # 不许吃默认 100（flink 先例：默认上限会把合理档位卡死）
    "rocketmq_pod_restarts_delta": 100.0,
    "rocketmq_warning_events_1h": 1000.0,
    "rocketmq_pv_partition_used_pct": 100.0,
    "rocketmq_nodeport_unreachable": 10.0,
    "rocketmq_broker_heap_ratio": 1.0,
}

_DEFAULT_MAX_THRESHOLD = 100.0


def max_threshold(metric: str) -> float:
    """该指标允许的阈值上限（百分比指标 100，秒数指标见 METRIC_MAX_THRESHOLDS）。"""
    return METRIC_MAX_THRESHOLDS.get(metric, _DEFAULT_MAX_THRESHOLD)


def list_rules(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> list[AlertRule]:
    """列出项目的所有告警规则（含默认和自定义）。

    返回按 metric + level 排序的规则列表。一个指标最多两行（warning + critical）。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM alert_rules WHERE scope = ? ORDER BY metric, level",
        (project_id,),
    ).fetchall()
    return [AlertRule.from_row(row) for row in rows]


def get_rule(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    level: str,
) -> AlertRule | None:
    """获取项目的指定指标、指定档位告警规则；不存在时返回 None。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        metric: 指标名称（如 'disk_usage'）。
        level: 告警级别（'warning' | 'critical'）。
    """
    scope.require(project_id)
    if level not in ("warning", "critical"):
        raise ValueError(f"告警级别必须是 warning 或 critical：{level}")
    row = conn.execute(
        "SELECT * FROM alert_rules WHERE scope = ? AND metric = ? AND level = ?",
        (project_id, metric, level),
    ).fetchone()
    return AlertRule.from_row(row) if row else None


def set_rule(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    *,
    threshold: float,
    level: str,
    enabled: bool = True,
    now: datetime | None = None,
) -> AlertRule:
    """创建或更新告警规则（UPSERT）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        metric: 指标名称（如 'disk_usage'）。
        threshold: 阈值（百分比）。
        level: 告警级别（'warning' | 'critical'）。**必填**。
        enabled: 是否启用。
        now: 时间戳（测试用）。

    Returns:
        创建或更新后的 AlertRule。
    """
    scope.require(project_id)
    if level not in ("warning", "critical"):
        raise ValueError(f"告警级别必须是 warning 或 critical：{level}")
    upper = max_threshold(metric)
    if not 0 <= threshold <= upper:
        raise ValueError(f"阈值必须在 0-{upper:g} 之间：{threshold}")

    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            """INSERT INTO alert_rules (scope, metric, threshold, level, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(scope, metric, level) DO UPDATE SET
                   threshold = excluded.threshold,
                   enabled = excluded.enabled,
                   updated_at = excluded.updated_at""",
            (project_id, metric, threshold, level, 1 if enabled else 0, ts, ts),
        )

    rule = get_rule(scope, conn, project_id, metric, level)
    if rule is None:
        raise RuntimeError(f"规则写入后读取失败：{project_id}/{metric}/{level}")
    return rule


def set_rules(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    rules: Mapping[str, Mapping[str, float]],
    *,
    enabled: bool = True,
    now: datetime | None = None,
) -> int:
    """批量创建或更新告警规则（单事务 UPSERT）。

    用于页面保存：八个阈值（四指标 × 两档）在同一事务内写入，任一行非法则整体回滚。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        rules: 规则字典，形如 {"disk_usage": {"warning": 70.0, "critical": 90.0}, ...}。
        enabled: 是否启用（默认 True）。
        now: 时间戳（测试用）。

    Returns:
        写入的行数（通常为 8）。

    Raises:
        ValueError: 任一行 level 非法或阈值超出该指标允许范围。
    """
    scope.require(project_id)
    # 先校验全部，再写入（避免部分写入后发现非法）
    for metric, levels in rules.items():
        upper = max_threshold(metric)
        for level, threshold in levels.items():
            if level not in ("warning", "critical"):
                raise ValueError(f"告警级别必须是 warning 或 critical：{level}")
            if not isinstance(threshold, (int, float)):
                raise ValueError(f"阈值必须是数字：{threshold}")
            if not 0 <= threshold <= upper:
                raise ValueError(f"阈值必须在 0-{upper:g} 之间：{threshold}")

    ts = now_text(now)
    count = 0
    with db.transaction(conn):
        for metric, levels in rules.items():
            for level, threshold in levels.items():
                conn.execute(
                    """INSERT INTO alert_rules (scope, metric, threshold, level, enabled, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(scope, metric, level) DO UPDATE SET
                           threshold = excluded.threshold,
                           enabled = excluded.enabled,
                           updated_at = excluded.updated_at""",
                    (project_id, metric, float(threshold), level, 1 if enabled else 0, ts, ts),
                )
                count += 1
    return count


def delete_rule(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    level: str,
) -> bool:
    """删除单档自定义告警规则（恢复为默认阈值）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        metric: 指标名称。
        level: 告警级别（'warning' | 'critical'）。

    Returns:
        True 如果删除了规则，False 如果规则不存在。
    """
    scope.require(project_id)
    if level not in ("warning", "critical"):
        raise ValueError(f"告警级别必须是 warning 或 critical：{level}")
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM alert_rules WHERE scope = ? AND metric = ? AND level = ?",
            (project_id, metric, level),
        )
    return cursor.rowcount > 0


def delete_metric_rules(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
) -> int:
    """删除指定指标的全部自定义规则（两档一起删）。

    用于「恢复默认」操作：删除后该指标的 warning 和 critical 都回落默认值。

    Returns:
        删除的行数（0、1 或 2）。
    """
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM alert_rules WHERE scope = ? AND metric = ?",
            (project_id, metric),
        )
    return cursor.rowcount


def get_threshold(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    level: str = "critical",
) -> float:
    """获取指定指标的阈值（自定义优先，否则用默认值）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        metric: 指标名称。
        level: 告警级别（'warning' | 'critical'）。

    Returns:
        阈值（百分比）。
    """
    scope.require(project_id)
    rule = get_rule(scope, conn, project_id, metric, level)
    if rule is not None and rule.enabled:
        return rule.threshold
    # 使用默认值
    defaults = DEFAULT_THRESHOLDS.get(metric, {})
    return defaults.get(level, 80.0)
