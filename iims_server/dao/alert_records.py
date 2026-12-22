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
from ..models import now_text
from .scope import Scope

__all__ = [
    "AlertRecord",
    "SUPPRESS_WINDOWS",
    "ALERT_STATUSES",
    "create_record",
    "list_recent",
    "list_by_host",
    "list_same_key",
    "list_by_filter",
    "list_open_across",
    "counts_open_across",
    "is_suppressed",
    "count_unsuppressed",
    "update_status",
    "batch_update_status",
    "update_notification",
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
    status: str  # 'pending' | 'acknowledged' | 'resolved'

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
            # v18 起该列必存在（DEFAULT 'pending'）；旧快照 dict 若缺 status 由 `or` 兜底。
            status=(row["status"] if "status" in row.keys() else "") or "pending",
        )


#: 告警状态：未处理 → 已确认 → 已处理 → 已归档
ALERT_STATUSES: tuple[str, ...] = ("pending", "acknowledged", "resolved", "archived")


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
        notify_channel: 通知渠道（'email' / 'wecom' / 'email,wecom'）。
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


def update_notification(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
    *,
    notified: bool,
    notify_channel: str,
    notify_error: str = "",
    now: datetime | None = None,
) -> bool:
    """更新通知结果；只允许作用域内的告警行被更新。"""
    scope.require(project_id)
    notified_at = now_text(now) if notified else ""
    with db.transaction(conn):
        cursor = conn.execute(
            """UPDATE alert_records
               SET notified = ?, notified_at = ?, notify_channel = ?, notify_error = ?
               WHERE id = ? AND scope = ?""",
            (
                1 if notified else 0,
                notified_at,
                notify_channel[:100],
                notify_error[:500] if notify_error else "",
                alert_id,
                project_id,
            ),
        )
    return cursor.rowcount > 0


def list_recent(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    limit: int = 50,
    hours: int = 24,
    include_archived: bool = False,
) -> list[AlertRecord]:
    """列出项目最近的告警记录（默认排除已归档）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        limit: 最多返回条数。
        hours: 时间窗口（小时）。
        include_archived: 是否包含已归档记录（默认 False）。

    Returns:
        按触发时间倒序排列的告警记录列表。
    """
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    where = "scope = ? AND triggered_at >= ?"
    params: list[Any] = [project_id, cutoff]
    if not include_archived:
        where += " AND status != 'archived'"
    params.append(limit)
    rows = conn.execute(
        f"""SELECT * FROM alert_records
            WHERE {where}
            ORDER BY triggered_at DESC, id DESC
            LIMIT ?""",
        params,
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
    include_archived: bool = False,
) -> list[AlertRecord]:
    """列出指定主机的告警历史（默认排除已归档）。"""
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    where = "scope = ? AND ip = ? AND triggered_at >= ?"
    params: list[Any] = [project_id, ip, cutoff]
    if not include_archived:
        where += " AND status != 'archived'"
    params.append(limit)
    rows = conn.execute(
        f"""SELECT * FROM alert_records
            WHERE {where}
            ORDER BY triggered_at DESC, id DESC
            LIMIT ?""",
        params,
    ).fetchall()
    return [AlertRecord.from_row(row) for row in rows]


def list_same_key(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    ip: str,
    metric: str,
    exclude_id: int | None = None,
    limit: int = 5,
    include_archived: bool = False,
) -> list[AlertRecord]:
    """同一对象同一指标的告警历史（AI 解读上下文用，`ai_advisor` 消费）。

    与 `is_suppressed` 的区别：那是抑制判定的内部查询（只认触达成功的行、返回
    bool），这里面向解读上下文——不限 level、可排除当前行、最新在前。
    默认排除已归档（归档 = 不再活跃，不该出现在解读上下文里）。
    """
    scope.require(project_id)
    sql = (
        "SELECT * FROM alert_records WHERE scope = ? AND ip = ? AND metric = ?"
    )
    params: list[object] = [project_id, ip, metric]
    if not include_archived:
        sql += " AND status != 'archived'"
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    sql += " ORDER BY triggered_at DESC, id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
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

    # 查找窗口内是否有未抑制的同类告警。
    # F-04：只认 **触达成功**（notified=1）的记录进入抑制——首次通知失败时用户 12h
    # 无感知比重复通知更糟（产品口径"通知触达优先于抑制"，2026-11-05 裁决）。
    # 已归档的告警不再参与抑制判定（归档 = 不再活跃）。
    row = conn.execute(
        """SELECT id, triggered_at FROM alert_records
           WHERE scope = ? AND ip = ? AND metric = ? AND level = ?
                 AND suppressed = 0 AND notified = 1 AND triggered_at >= ?
                 AND status != 'archived'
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
    include_archived: bool = False,
) -> int:
    """统计窗口内未抑制的告警数量（用于首页 KPI，默认排除已归档）。"""
    scope.require(project_id)
    cutoff = now_text(datetime.now() - timedelta(hours=hours))
    where = "scope = ? AND triggered_at >= ? AND suppressed = 0"
    params: list[Any] = [project_id, cutoff]
    if not include_archived:
        where += " AND status != 'archived'"
    row = conn.execute(
        f"SELECT COUNT(*) as cnt FROM alert_records WHERE {where}",
        params,
    ).fetchone()
    return row["cnt"] if row else 0


def list_by_filter(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    level: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    limit: int = 50,
    offset: int = 0,
    include_archived: bool = False,
) -> list[AlertRecord]:
    """按条件筛选告警记录列表（支持分页）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        level: 告警级别筛选（'warning' | 'critical'）。
        status: 告警状态筛选（'pending' | 'acknowledged' | 'resolved' | 'archived'）。
        start_date: 开始日期（ISO8601）。
        end_date: 结束日期（ISO8601）。
        limit: 每页条数。
        offset: 偏移量。
        include_archived: 是否包含已归档记录（默认 False）。

    Returns:
        按触发时间倒序排列的告警记录列表。
    """
    scope.require(project_id)

    conditions = ["scope = ?"]
    params: list[Any] = [project_id]

    if level:
        conditions.append("level = ?")
        params.append(level)
    if status:
        conditions.append("status = ?")
        params.append(status)
    elif not include_archived:
        # 未指定 status 且未要求包含归档 → 默认排除已归档
        conditions.append("status != 'archived'")
    if start_date:
        conditions.append("triggered_at >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("triggered_at < ?")
        params.append(end_date)

    where_clause = " AND ".join(conditions)
    params.extend([limit, offset])

    rows = conn.execute(
        f"""SELECT * FROM alert_records
            WHERE {where_clause}
            ORDER BY triggered_at DESC, id DESC
            LIMIT ? OFFSET ?""",
        params,
    ).fetchall()
    return [AlertRecord.from_row(row) for row in rows]


def count_by_filter(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    level: str | None = None,
    status: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    include_archived: bool = False,
) -> int:
    """按条件统计告警记录数量（默认排除已归档）。"""
    scope.require(project_id)

    conditions = ["scope = ?"]
    params: list[Any] = [project_id]

    if level:
        conditions.append("level = ?")
        params.append(level)
    if status:
        conditions.append("status = ?")
        params.append(status)
    elif not include_archived:
        conditions.append("status != 'archived'")
    if start_date:
        conditions.append("triggered_at >= ?")
        params.append(start_date)
    if end_date:
        conditions.append("triggered_at < ?")
        params.append(end_date)

    where_clause = " AND ".join(conditions)
    row = conn.execute(
        f"SELECT COUNT(*) as cnt FROM alert_records WHERE {where_clause}",
        params,
    ).fetchone()
    return row["cnt"] if row else 0


def update_status(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
    status: str,
) -> bool:
    """更新单条告警状态。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        alert_id: 告警 ID。
        status: 新状态（'pending' | 'acknowledged' | 'resolved'）。

    Returns:
        是否更新成功。
    """
    scope.require(project_id)
    if status not in ALERT_STATUSES:
        raise ValueError(f"无效的告警状态：{status}")

    with db.transaction(conn):
        cursor = conn.execute(
            """UPDATE alert_records
               SET status = ?
               WHERE id = ? AND scope = ?""",
            (status, alert_id, project_id),
        )
    return cursor.rowcount > 0


def batch_update_status(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_ids: list[int],
    status: str,
) -> int:
    """批量更新告警状态。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        alert_ids: 告警 ID 列表。
        status: 新状态。

    Returns:
        更新的记录数。
    """
    scope.require(project_id)
    if status not in ALERT_STATUSES:
        raise ValueError(f"无效的告警状态：{status}")
    if not alert_ids:
        return 0

    placeholders = ",".join("?" for _ in alert_ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"""UPDATE alert_records
                SET status = ?
                WHERE id IN ({placeholders}) AND scope = ?""",
            (status, *alert_ids, project_id),
        )
    return cursor.rowcount


def get_by_id(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
) -> AlertRecord | None:
    """按 ID 获取单条告警记录。"""
    scope.require(project_id)
    row = conn.execute(
        """SELECT * FROM alert_records
           WHERE id = ? AND scope = ?""",
        (alert_id, project_id),
    ).fetchone()
    return AlertRecord.from_row(row) if row else None


# ---------- 首页门户聚合（2026-11-21，只读） ---------------------------------------


def list_open_across(
    scope: Scope,
    conn: sqlite3.Connection,
    *,
    limit: int = 8,
) -> list[AlertRecord]:
    """跨可见项目的**未处理**（pending）告警，门户首页聚合（触发时间倒序）。

    受限 scope 用 ``IN (…)`` 过滤；**不受限（超管）时不加 WHERE**（超管 scope 没有
    id 列表可拼）。注意本表的项目列名是 **scope**（历史命名，不是 project_id）。
    """
    where = "status = 'pending'"
    params: list[Any] = []
    ids = scope.visible_ids()
    if ids is not None:
        if not ids:
            return []
        where += f" AND scope IN ({','.join('?' for _ in ids)})"
        params.extend(sorted(ids))
    params.append(limit)
    rows = conn.execute(
        f"SELECT * FROM alert_records WHERE {where}"
        " ORDER BY triggered_at DESC, id DESC LIMIT ?",
        params,
    ).fetchall()
    return [AlertRecord.from_row(row) for row in rows]


def counts_open_across(
    scope: Scope,
    conn: sqlite3.Connection,
) -> dict[str, dict[str, int]]:
    """跨可见项目的未处理告警计数：``{project_id: {critical: n, warning: n}}``。

    平铺模式的项目卡按 slug 取数；只统计 pending（acknowledged/resolved 不再需要
    被门户提醒）。
    """
    where = "status = 'pending'"
    params: list[Any] = []
    ids = scope.visible_ids()
    if ids is not None:
        if not ids:
            return {}
        where += f" AND scope IN ({','.join('?' for _ in ids)})"
        params.extend(sorted(ids))
    rows = conn.execute(
        f"SELECT scope, level, COUNT(*) AS c FROM alert_records"
        f" WHERE {where} GROUP BY scope, level",
        params,
    ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        buckets = out.setdefault(row["scope"], {"critical": 0, "warning": 0})
        buckets[row["level"]] = row["c"]
    return out
