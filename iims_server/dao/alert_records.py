# iims_server/dao/alert_records.py
"""告警记录 DAO：`alert_records` 表的读写入口。

记录每次告警触发的历史，用于告警抑制（同一问题在时间窗口内只触发一次）和审计追溯。

**告警抑制**：同一 (scope, ip, metric, level) 组合在抑制窗口内只记录一次告警，
后续触发标记为 suppressed=True 并记录原因。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from .. import db
from ..models import now_text, parse_text
from .scope import Scope

__all__ = [
    "AlertRecord",
    "SUPPRESS_WINDOWS",
    "create_record",
    "list_recent",
    "list_by_host",
    "is_suppressed",
    "count_unsuppressed",
]


@dataclass(frozen=True)
class AlertRecord:
    """一条告警记录（`alert_records` 表一行）。"""

    id: int
    scope: str
    ip: str
    metric: str
    value: float
    threshold: float
    level: str  # 'warning' | 'critical'
    triggered_at: str
    notified: bool
    notified_at: str
    notify_channel: str
    notify_error: str
    suppressed: bool
    suppress_reason: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "AlertRecord":
        return cls(
            id=row["id"],
            scope=row["scope"],
            ip=row["ip"],
            metric=row["metric"],
            value=float(row["value"]),
            threshold=float(row["threshold"]),
            level=row["level"],
            triggered_at=row["triggered_at"] or "",
            notified=bool(row["notified"]),
            notified_at=row["notified_at"] or "",
            notify_channel=row["notify_channel"] or "",
            notify_error=row["notify_error"] or "",
            suppressed=bool(row["suppressed"]),
            suppress_reason=row["suppress_reason"] or "",
        )


#: 抑制时间窗口（小时）：可选 1h/6h/12h/24h，默认 12h
SUPPRESS_WINDOWS: dict[str, int] = {
    "1h": 1,
    "6h": 6,
    "12h": 12,
    "24h": 24,
}
DEFAULT_SUPPRESS_HOURS = 12


def create_record(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metric: str,
    *,
    value: float,
    threshold: float,
    level: str,
    notified: bool = False,
    notify_channel: str = "",
    notify_error: str = "",
    suppressed: bool = False,
    suppress_reason: str = "",
    now: datetime | None = None,
) -> int:
    """创建一条告警记录。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        ip: 主机 IP。
        metric: 指标名称。
        value: 当前值。
        threshold: 阈值。
        level: 告警级别（'warning' | 'critical'）。
        notified: 是否已发送通知。
        notify_channel: 通知渠道（'feishu' / 'email' / 'feishu,email'）。
        notify_error: 通知失败原因。
        suppressed: 是否被抑制。
        suppress_reason: 抑制原因。
        now: 时间戳（测试用）。

    Returns:
        新记录的 ID。
    """
    scope.require(project_id)
    if level not in ("warning", "critical"):
        raise ValueError(f"告警级别必须是 warning 或 critical：{level}")

    ts = now_text(now)
    notified_at = ts if notified else ""

    with db.transaction(conn):
        cursor = conn.execute(
            """INSERT INTO alert_records
               (scope, ip, metric, value, threshold, level, triggered_at,
                notified, notified_at, notify_channel, notify_error,
                suppressed, suppress_reason)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                project_id,
                ip,
                metric,
                value,
                threshold,
                level,
                ts,
                1 if notified else 0,
                notified_at,
                notify_channel,
                notify_error[:500] if notify_error else "",
                1 if suppressed else 0,
                suppress_reason[:500] if suppress_reason else "",
            ),
        )
    return cursor.lastrowid


def list_recent(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    limit: int = 50,
    hours: int = 24,
) -> list[AlertRecord]:
    """列出项目最近的告警记录。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        limit: 最多返回条数。
        hours: 时间窗口（小时）。

    Returns:
        按触发时间倒序排列的告警记录列表。
    """
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    rows = conn.execute(
        """SELECT * FROM alert_records
           WHERE scope = ? AND triggered_at >= ?
           ORDER BY triggered_at DESC, id DESC
           LIMIT ?""",
        (project_id, cutoff, limit),
    ).fetchall()
    return [AlertRecord.from_row(row) for row in rows]


def list_by_host(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    limit: int = 20,
    hours: int = 168,  # 7 天
) -> list[AlertRecord]:
    """列出指定主机的告警历史。"""
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    rows = conn.execute(
        """SELECT * FROM alert_records
           WHERE scope = ? AND ip = ? AND triggered_at >= ?
           ORDER BY triggered_at DESC, id DESC
           LIMIT ?""",
        (project_id, ip, cutoff, limit),
    ).fetchall()
    return [AlertRecord.from_row(row) for row in rows]


def is_suppressed(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metric: str,
    level: str,
    *,
    hours: int = DEFAULT_SUPPRESS_HOURS,
) -> tuple[bool, str]:
    """检查该告警是否被抑制（同一问题在窗口内已触发过）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        ip: 主机 IP。
        metric: 指标名称。
        level: 告警级别。
        hours: 抑制窗口（小时）。

    Returns:
        (is_suppressed, reason)：是否被抑制及原因。
    """
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))

    # 查找窗口内是否有未抑制的同类告警
    row = conn.execute(
        """SELECT id, triggered_at FROM alert_records
           WHERE scope = ? AND ip = ? AND metric = ? AND level = ?
                 AND suppressed = 0 AND triggered_at >= ?
           ORDER BY triggered_at DESC, id DESC
           LIMIT 1""",
        (project_id, ip, metric, level, cutoff),
    ).fetchone()

    if row:
        return True, f"窗口内已有告警（{row['triggered_at']}），抑制本次"
    return False, ""


def count_unsuppressed(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    hours: int = 24,
) -> int:
    """统计窗口内未抑制的告警数量（用于首页 KPI）。"""
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    row = conn.execute(
        """SELECT COUNT(*) as cnt FROM alert_records
           WHERE scope = ? AND triggered_at >= ? AND suppressed = 0""",
        (project_id, cutoff),
    ).fetchone()
    return row["cnt"] if row else 0
