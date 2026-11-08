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
from ..models import now_text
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
}

#: 指标中文名（页面展示用）
METRIC_LABELS: dict[str, str] = {
    "disk_usage": "磁盘使用率",
    "memory_usage": "内存使用率",
    "cpu_usage": "CPU 使用率",
    "db_connections": "数据库连接数",
    "db_replication_lag": "主从延迟（秒）",
}

#: 阈值上限按指标区分：百分比指标 0–100；主从延迟单位是**秒**（critical 默认 300），
#: 上限放宽到一天——统一卡 0–100 会让秒数档位根本存不进去（8.4 适配设计 §5.2）
METRIC_MAX_THRESHOLDS: dict[str, float] = {
    "db_replication_lag": 86400.0,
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
