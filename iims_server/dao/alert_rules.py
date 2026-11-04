# iims_server/dao/alert_rules.py
"""告警规则 DAO：`alert_rules` 表的读写入口。

**默认阈值**：磁盘 90%、CPU 85%、内存 90%、连接数 80%（与 PRD 一致）。
超级管理员可自定义阈值，自定义值存储在 `alert_rules` 表中（按 scope + metric 唯一）。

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
    "delete_rule",
    "get_threshold",
    "init_default_rules",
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


#: 默认阈值（PRD 要求）：磁盘 90%、CPU 85%、内存 90%、连接数 80%
#: 级别：warning（70% 起）和 critical（上述阈值）
DEFAULT_THRESHOLDS: dict[str, dict[str, float]] = {
    "disk_usage": {"warning": 70.0, "critical": 90.0},
    "memory_usage": {"warning": 80.0, "critical": 90.0},
    "cpu_usage": {"warning": 70.0, "critical": 85.0},
    "db_connections": {"warning": 60.0, "critical": 80.0},
}

#: 指标中文名（页面展示用）
METRIC_LABELS: dict[str, str] = {
    "disk_usage": "磁盘使用率",
    "memory_usage": "内存使用率",
    "cpu_usage": "CPU 使用率",
    "db_connections": "数据库连接数",
}


def list_rules(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> list[AlertRule]:
    """列出项目的所有告警规则（含默认和自定义）。

    返回按 metric 排序的规则列表。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM alert_rules WHERE scope = ? ORDER BY metric",
        (project_id,),
    ).fetchall()
    return [AlertRule.from_row(row) for row in rows]


def get_rule(
    scope: Scope, conn: sqlite3.Connection, project_id: str, metric: str
) -> AlertRule | None:
    """获取项目的指定指标告警规则；不存在时返回 None。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM alert_rules WHERE scope = ? AND metric = ?",
        (project_id, metric),
    ).fetchone()
    return AlertRule.from_row(row) if row else None


def set_rule(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    *,
    threshold: float,
    level: str = "critical",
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
        level: 告警级别（'warning' | 'critical'）。
        enabled: 是否启用。
        now: 时间戳（测试用）。

    Returns:
        创建或更新后的 AlertRule。
    """
    scope.require(project_id)
    if level not in ("warning", "critical"):
        raise ValueError(f"告警级别必须是 warning 或 critical：{level}")
    if not 0 <= threshold <= 100:
        raise ValueError(f"阈值必须在 0-100 之间：{threshold}")

    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            """INSERT INTO alert_rules (scope, metric, threshold, level, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(scope, metric) DO UPDATE SET
                   threshold = excluded.threshold,
                   level = excluded.level,
                   enabled = excluded.enabled,
                   updated_at = excluded.updated_at""",
            (project_id, metric, threshold, level, 1 if enabled else 0, ts, ts),
        )

    rule = get_rule(scope, conn, project_id, metric)
    if rule is None:
        raise RuntimeError(f"规则写入后读取失败：{project_id}/{metric}")
    return rule


def delete_rule(
    scope: Scope, conn: sqlite3.Connection, project_id: str, metric: str
) -> bool:
    """删除自定义告警规则（恢复为默认阈值）。

    Returns:
        True 如果删除了规则，False 如果规则不存在。
    """
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM alert_rules WHERE scope = ? AND metric = ?",
            (project_id, metric),
        )
    return cursor.rowcount > 0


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
    rule = get_rule(scope, conn, project_id, metric)
    if rule is not None and rule.enabled and rule.level == level:
        return rule.threshold
    # 使用默认值
    defaults = DEFAULT_THRESHOLDS.get(metric, {})
    return defaults.get(level, 80.0)


def init_default_rules(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    now: datetime | None = None,
) -> int:
    """为项目初始化默认告警规则（如果尚未存在）。

    只在项目没有该指标的规则时才写入，不覆盖已有自定义规则。

    Returns:
        新写入的规则数量。
    """
    scope.require(project_id)
    count = 0
    for metric, levels in DEFAULT_THRESHOLDS.items():
        existing = get_rule(scope, conn, project_id, metric)
        if existing is None:
            # 写入 critical 级别的默认阈值
            set_rule(
                scope,
                conn,
                project_id,
                metric,
                threshold=levels["critical"],
                level="critical",
                enabled=True,
                now=now,
            )
            count += 1
    return count
