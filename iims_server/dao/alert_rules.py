# iims_server/dao/alert_rules.py
"""告警规则 DAO：`alert_rules` 表的读写入口。

**默认阈值**：磁盘 70/90%、CPU 70/85%、内存 80/90%、连接数 60/80%、
主从延迟 60/300 秒（warning/critical）；证书剩余天数 `cert_days_left` 的 critical
档从 `iims_server.core.config.CERT_WARN_DAYS` **派生**（报告黄标线与告警红线共用同一个 7）；
Flink / K8s / RocketMQ 指标一律从各自
判定层（`flink_verdict` / `k8s_verdict` / `rocketmq_verdict`）**派生登记，
不写字面量**（单一来源守卫：`tests/test_k8s_threshold_single_source.py`）。
自定义阈值存储在 `alert_rules` 表中（按 scope + metric + level 唯一）。

**行级防线**：带 scope 的函数把 ``scope`` 放在**第一个位置参数且无默认值**（防线 1）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from iims_server.core.config import CERT_WARN_DAYS
from iims_server.core.slow_sql_thresholds import SLOW_SQL_SEVERE_MS, SLOW_SQL_WATCH_MS

from .. import db
from ..flink_verdict import DEFAULT_FLINK_THRESHOLDS as _FLINK_THRESHOLDS
from ..k8s_verdict import DEFAULT_K8S_THRESHOLDS as _K8S_THRESHOLDS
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
    # 慢 SQL 条数（2026-11-10 接入，AGENTS.md §4.4 已挂号）。值是「本轮 TopN
    # 明细条数」，受 core/config.py 的 DB_SLOW_SQL_TOP_N=10 约束，故 critical
    # 取 10 = 明细打满。
    "slow_sql_count": {"warning": 5.0, "critical": 10.0},
    # 慢 SQL 严重度 / 趋势（2026-12-08 三维告警，方案 C；AGENTS §4 挂号）。
    # 严重度默认值**派生**自展示分档唯一来源，不写字面量（Flink/K8s 先例）：
    # 改 1s/5s 红档时告警线必须跟着变，等值守卫见测试。
    "slow_sql_max_ms": {
        "warning": float(SLOW_SQL_WATCH_MS),
        "critical": float(SLOW_SQL_SEVERE_MS),
    },
    # 突增档位是告警判定新增字面量，唯一来源就是这里；与 core/config.py 的
    # DB_SLOW_SQL_SPIKE_RATIO / MIN_DELTA 不是一类数字（后者决定单条算不算突增）。
    "slow_sql_spike_digests": {"warning": 1.0, "critical": 3.0},
    # 速率（2026-12-08，单位「次/小时」）：1 次/分 = 60 次/小时 是「偶发转持续」的
    # 经验分界；10 次/分 = 600 次/小时 时，1s 以上的语句已足以在高峰期耗尽连接池。
    # 按小时归一是为了让 1h 与 1d 两种巡检频率共用同一套阈值（见设计稿附录）。
    "slow_sql_exec_per_hour": {"warning": 60.0, "critical": 600.0},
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
    # ---- K8s 集群巡检（后端设计 §4.2，S1 契约；同样只派生、不复刻字面量）----
    # 展示定级唯一来源是 k8s_verdict.DEFAULT_K8S_THRESHOLDS，这里派生登记，
    # 让"同一数字写两遍"没有落脚点（守卫见 tests/test_k8s_threshold_single_source.py）。
    # k8s_workspace_limits_pct 刻意只有 critical（红线）、无 warning 档——照派生原样带过，
    # 告警引擎接入时不得替它补黄档（get_threshold 缺档会兜底 80.0，那不是任何人的决定）。
    "k8s_node_limits_mem_pct": dict(_K8S_THRESHOLDS["k8s_node_limits_mem_pct"]),
    "k8s_node_limits_cpu_pct": dict(_K8S_THRESHOLDS["k8s_node_limits_cpu_pct"]),
    "k8s_node_pods_pct": dict(_K8S_THRESHOLDS["k8s_node_pods_pct"]),
    "k8s_workspace_limits_pct": dict(_K8S_THRESHOLDS["k8s_workspace_limits_pct"]),
    "k8s_container_restarts_24h": dict(_K8S_THRESHOLDS["k8s_container_restarts_24h"]),
    "k8s_pending_seconds": dict(_K8S_THRESHOLDS["k8s_pending_seconds"]),
    "k8s_pvc_used_pct": dict(_K8S_THRESHOLDS["k8s_pvc_used_pct"]),
    # ---- RocketMQ 集群（2026-11-09 RocketMQ 巡检设计 §4.1 / §6 告警行）----
    # 默认值从展示定级的唯一来源（rocketmq_verdict.DEFAULT_ROCKETMQ_THRESHOLDS）
    # **派生**（两处默认值刻意相同、字面量只写一份），主动告警侧允许按项目覆盖。
    # 只登记「纯阈值」指标：``pv_partition_used_pct`` / ``broker_heap_ratio`` 在判定层
    # 是 ``warning_only``（卡片封顶黄——目录型 PV 的百分比属于宿主机整块盘、堆占比
    # 是 OOM 前兆但仍可救），照 Flink checkpoint_duration_ratio 先例**不进引擎的
    # 阈值比较**（双档登记会按 critical 发邮件，与卡片黄档分叉），黄档由
    # verdict.warning_keys 直发；副本基线 / 拓扑残缺 / brokerRole 非法等条件判据同走直发。
    "rocketmq_pod_restarts_delta": dict(_ROCKETMQ_THRESHOLDS["rocketmq_pod_restarts_delta"]),
    "rocketmq_warning_events_1h": dict(_ROCKETMQ_THRESHOLDS["rocketmq_warning_events_1h"]),
    "rocketmq_nodeport_unreachable": dict(_ROCKETMQ_THRESHOLDS["rocketmq_nodeport_unreachable"]),
    # ---- HTTPS 证书剩余天数（2026-11-13 证书告警设计 §4；AGENTS §4 第 4 条已挂号）----
    # warning 30 天是本档唯一新数字；critical **派生**自 core/config.py 的
    # CERT_WARN_DAYS——报告黄标线与告警红线共用同一个 7（等值守卫：
    # tests/test_cert_alerts.py，写死字面量会在改 CERT_WARN_DAYS 时变红）。
    # 方向 lower-is-worse（value <= threshold 触发），引擎侧走 get_threshold_or_none
    # 缺档整档跳过——80.0 兜底在 lower-is-worse 下等于「80 天内全部 critical」。
    "cert_days_left": {"warning": 30.0, "critical": float(CERT_WARN_DAYS)},
}

#: 指标中文名（页面展示用）
METRIC_LABELS: dict[str, str] = {
    "disk_usage": "磁盘使用率",
    "memory_usage": "内存使用率",
    "cpu_usage": "CPU 使用率",
    "db_connections": "数据库连接数",
    "db_replication_lag": "主从延迟（秒）",
    "slow_sql_count": "慢 SQL 条数（本轮明细）",
    # 口径写进中文名：MySQL 只在本轮刷新峰值时产出（累计值不可直接用）、Doris 是窗口峰值。
    "slow_sql_max_ms": "慢 SQL 最慢耗时（毫秒；MySQL 取本轮新增峰值）",
    "slow_sql_spike_digests": "慢 SQL 跨轮突增条数（命中突增的 digest 数）",
    "slow_sql_exec_per_hour": "慢 SQL 执行速率（次/小时，TopN 内）",
    "flink_lag_seconds": "Flink 消费延迟（秒）",
    "flink_binlog_days_left": "Flink binlog 余量（天，低于阈值告警）",
    "flink_backpressure_ms_per_sec": "Flink 反压时长（ms/s）",
    "flink_gc_time_ms_per_sec": "Flink TM GC 耗时（ms/s）",
    "flink_shared_storage_used_pct": "Flink 共享存储水位（%）",
    # ---- K8s 集群巡检（单位各异，中文名把口径写全，规则页不再需要额外 tooltip）----
    "k8s_node_limits_mem_pct": "K8s 节点内存超配率（承诺量/可分配量，%）",
    "k8s_node_limits_cpu_pct": "K8s 节点 CPU 超配率（承诺量/可分配量，%）",
    "k8s_node_pods_pct": "K8s 节点容器组数量占比（%）",
    "k8s_workspace_limits_pct": "K8s 工作空间 limits 汇总占比（%，仅红线档）",
    "k8s_container_restarts_24h": "K8s 容器重启次数（24h 窗口增量）",
    "k8s_pending_seconds": "K8s Pod Pending 时长（秒，工程默认值无现网校准）",
    "k8s_pvc_used_pct": "K8s PVC 实际用量水位（实际用量/卷容量，%）",
    "rocketmq_pod_restarts_delta": "RocketMQ Pod 当日重启增量",
    "rocketmq_warning_events_1h": "RocketMQ 近 1h Warning 事件数",
    "rocketmq_nodeport_unreachable": "RocketMQ NodePort 不可达数",
    "cert_days_left": "证书剩余天数（天，低于阈值告警）",
}

#: 阈值上限按指标区分：百分比指标 0–100；主从延迟单位是**秒**（critical 默认 300），
#: 上限放宽到一天——统一卡 0–100 会让秒数档位根本存不进去（8.4 适配设计 §5.2）
METRIC_MAX_THRESHOLDS: dict[str, float] = {
    "db_replication_lag": 86400.0,
    # 慢 SQL 条数上限与采集侧 DB_SLOW_SQL_TOP_N 对齐，防止规则页配出永远触发不了的档位
    "slow_sql_count": 100.0,
    # 严重度单位是毫秒：上限 1 小时，别吃默认 100（否则 5s 红档根本存不进去）
    "slow_sql_max_ms": 3600000.0,
    "slow_sql_spike_digests": 100.0,
    # 速率是「次/小时」：上限按 1000 次/秒的理论天花板给，别吃默认 100
    "slow_sql_exec_per_hour": 3600000.0,
    # Flink 指标单位各异（秒 / 天 / ms/s），逐项登记上限，不许吃默认 100
    #（8.4 适配踩过同一个坑：默认上限会把合理档位卡死）
    "flink_lag_seconds": 86400.0,
    "flink_binlog_days_left": 30.0,
    "flink_backpressure_ms_per_sec": 1000.0,
    "flink_gc_time_ms_per_sec": 1000.0,
    "flink_shared_storage_used_pct": 100.0,
    # ---- K8s（§4.2：S1 就落，别留到联调；否则超配率 202% 这类合法档位会在规则页被静默挡掉）----
    # "超过 100% 的百分比"（超配率/工作空间汇总，承诺量可 > 可分配量）与
    # "用量百分比"（容器组占比、卷水位天然 ≤100）是两种语义，值域分开登记，不统一放开。
    "k8s_node_limits_mem_pct": 1000.0,   # 实测 202%
    "k8s_node_limits_cpu_pct": 1000.0,   # 实测 217–242%
    "k8s_workspace_limits_pct": 1000.0,  # 同超配率语义
    "k8s_node_pods_pct": 100.0,          # 用量百分比：分母 capacity.pods，天然 ≤100
    "k8s_pvc_used_pct": 100.0,           # 实际用量/卷容量：天然 ≤100
    "k8s_container_restarts_24h": 10000.0,  # 计数型（24h 窗口增量），非百分比
    "k8s_pending_seconds": 86400.0,      # 秒数指标，同 db_replication_lag 先例放宽到一天
    # RocketMQ 指标单位各异（次数 / 事件数 / % / 个数 / 比值），逐项登记上限，
    # 不许吃默认 100（flink 先例：默认上限会把合理档位卡死）
    "rocketmq_pod_restarts_delta": 100.0,
    "rocketmq_warning_events_1h": 1000.0,
    "rocketmq_nodeport_unreachable": 10.0,
    # 证书剩余天数（天）：上限 10 年——天数档位不许吃默认 100（flink 先例）
    "cert_days_left": 3650.0,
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


def get_threshold_or_none(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    level: str,
) -> float | None:
    """同 `get_threshold`，但「项目没覆盖且默认没登记」该档时返回 ``None``。

    `get_threshold` 缺档兜底 80.0——对单档指标（``k8s_workspace_limits_pct`` 只有
    critical、``rocketmq_nodeport_unreachable`` 只有 warning，见各 verdict 阈值表）
    那是「不是任何人的决定」的数；引擎比较前用它确认这档真的登记过
    （项目显式写行也算决定），没登记就整档跳过。
    """
    rule = get_rule(scope, conn, project_id, metric, level)
    if rule is not None and rule.enabled:
        return rule.threshold
    return DEFAULT_THRESHOLDS.get(metric, {}).get(level)
