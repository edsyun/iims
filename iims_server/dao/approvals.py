# iims_server/dao/approvals.py
"""审批记录（`approval_request`，迁移 0041）的读写。

设计（docs/designs/2026-12-01-rbac-separation-design.md §6）：

- **申请/审批/执行共用一行**：``payload_json`` 是参数版本，``payload_hash`` 是它的摘要；
  执行前重算比对，DB 被手改即拒绝。
- 状态只有 ``pending / executed / rejected / expired``——"批准"不是独立状态，
  审批 POST 一步完成执行（避免"已批准未执行"的中间态）。
- ``target_user_id`` / ``requested_by`` / ``decided_by`` **无外键**：审批证据要比账号活得久。
- 本模块只做 SQL 与行解析；"谁能申请/谁能批/执行哪些变更"在 ``iims_server/global_roles.py``。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .. import db
from ..models import now_text, parse_text

__all__ = [
    "KINDS",
    "STATUS_PENDING",
    "STATUS_EXECUTED",
    "STATUS_REJECTED",
    "STATUS_EXPIRED",
    "STATUS_ARCHIVED",
    "DEFAULT_TTL_HOURS",
    "expires_at_for",
    "ApprovalRow",
    "create_in_tx",
    "get",
    "list_active",
    "list_history",
    "list_overdue",
    "list_pending_for_target",
    "mark_executed_in_tx",
    "mark_rejected_in_tx",
    "mark_expired_in_tx",
    "delete_terminal_older_than",
]

#: 允许的申请类型（与迁移 0041 的 CHECK 一一对应）
KINDS = (
    "grant_duty",
    "revoke_duty",
    "disable_user",
    "enable_user",
    "delete_user",
    "mfa_reset",
    "identity_policy_change",
)

STATUS_PENDING = "pending"
STATUS_EXECUTED = "executed"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"
STATUS_ARCHIVED = "archived"

#: 审批默认有效期（PRD v4 §5.2：24 小时）
DEFAULT_TTL_HOURS = 24


def expires_at_for(now: datetime | None = None) -> str:
    """申请/审批共用的到期时刻；摘要与落库必须用同一个值，避免秒级漂移。"""
    moment = now or datetime.now().astimezone()
    return now_text(moment + timedelta(hours=DEFAULT_TTL_HOURS))


@dataclass(frozen=True)
class ApprovalRow:
    id: str
    kind: str
    target_user_id: str
    requested_by: str
    payload: dict = field(default_factory=dict)
    payload_hash: str = ""
    status: str = STATUS_PENDING
    note: str = ""
    decision_note: str = ""
    created_at: str = ""
    expires_at: str = ""
    decided_by: str = ""
    decided_at: str | None = None
    executed_at: str | None = None

    @classmethod
    def from_row(cls, row) -> "ApprovalRow":
        """``payload_json`` 坏掉时**不抛异常**，退化为空 dict（与 AuditEntry 同口径）。

        坏行不能决定整页 500；执行时会因为参数缺失/摘要不符被服务层拒绝。
        """
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return cls(
            id=row["id"],
            kind=row["kind"],
            target_user_id=row["target_user_id"] or "",
            requested_by=row["requested_by"] or "",
            payload=payload,
            payload_hash=row["payload_hash"] or "",
            status=row["status"],
            note=row["note"] or "",
            decision_note=row["decision_note"] or "",
            created_at=row["created_at"] or "",
            expires_at=row["expires_at"] or "",
            decided_by=row["decided_by"] or "",
            decided_at=row["decided_at"],
            executed_at=row["executed_at"],
        )

    def is_expired(self, now: datetime | None = None) -> bool:
        moment = parse_text(self.expires_at)
        if moment is None:
            return True  # 坏时间按过期处理（fail-closed）
        return moment <= (now or datetime.now().astimezone())

    def display_status(self, now: datetime | None = None) -> str:
        """页面展示状态：pending 且已过期 → ``expired``（惰性，不写库）。"""
        if self.status == STATUS_PENDING and self.is_expired(now):
            return STATUS_EXPIRED
        return self.status


def create_in_tx(
    conn: sqlite3.Connection,
    *,
    approval_id: str,
    kind: str,
    target_user_id: str,
    requested_by: str,
    payload_json: str,
    payload_hash: str,
    note: str = "",
    expires_at: str | None = None,
    now: datetime | None = None,
) -> ApprovalRow:
    """写入一条 pending 申请（调用方事务；审计与申请同事务提交）。"""
    if kind not in KINDS:
        raise ValueError(f"未知的审批类型：{kind}")
    moment = now or datetime.now().astimezone()
    created_at = now_text(moment)
    expires_at = expires_at or expires_at_for(moment)
    conn.execute(
        "INSERT INTO approval_request(id, kind, target_user_id, requested_by, "
        "payload_json, payload_hash, status, note, created_at, expires_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            approval_id,
            kind,
            target_user_id,
            requested_by,
            payload_json,
            payload_hash,
            STATUS_PENDING,
            note,
            created_at,
            expires_at,
        ),
    )
    row = conn.execute(
        "SELECT * FROM approval_request WHERE id = ?", (approval_id,)
    ).fetchone()
    return ApprovalRow.from_row(row)


def get(conn: sqlite3.Connection, approval_id: str) -> ApprovalRow | None:
    row = conn.execute(
        "SELECT * FROM approval_request WHERE id = ?", (approval_id,)
    ).fetchone()
    return ApprovalRow.from_row(row) if row else None


# 比较实际时刻，兼容不同时区偏移。无法解析的时间按过期处理。
_UNEXPIRED_SQL = "COALESCE(julianday(expires_at) > julianday(?), 0)"


def list_active(conn: sqlite3.Connection, *, now: datetime | None = None) -> list[ApprovalRow]:
    rows = conn.execute(
        f"SELECT * FROM approval_request WHERE status = ? AND {_UNEXPIRED_SQL} "
        "ORDER BY created_at, id",
        (STATUS_PENDING, now_text(now)),
    ).fetchall()
    return [ApprovalRow.from_row(row) for row in rows]


def list_history(
    conn: sqlite3.Connection, *, limit: int, offset: int, now: datetime | None = None,
    include_archived: bool = False,
) -> list[ApprovalRow]:
    """已终结审批列表（executed/rejected/expired/archived），最新在前。
    默认排除已归档（`include_archived=False`）。"""
    conditions = [f"NOT (status = ? AND {_UNEXPIRED_SQL})"]
    if not include_archived:
        conditions.append("status != 'archived'")
    where = " WHERE " + " AND ".join(conditions)
    rows = conn.execute(
        f"SELECT * FROM approval_request{where}"
        " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
        (STATUS_PENDING, now_text(now), limit, offset),
    ).fetchall()
    return [ApprovalRow.from_row(row) for row in rows]


def list_overdue(
    conn: sqlite3.Connection, *, limit: int, now: datetime | None = None
) -> list[ApprovalRow]:
    rows = conn.execute(
        f"SELECT * FROM approval_request WHERE status = ? AND NOT {_UNEXPIRED_SQL} "
        "ORDER BY expires_at, id LIMIT ?",
        (STATUS_PENDING, now_text(now), limit),
    ).fetchall()
    return [ApprovalRow.from_row(row) for row in rows]


def list_pending_for_target(
    conn: sqlite3.Connection, *, kind: str, target_user_id: str
) -> list[ApprovalRow]:
    rows = conn.execute(
        "SELECT * FROM approval_request "
        "WHERE kind = ? AND target_user_id = ? AND status = ? "
        "ORDER BY created_at DESC",
        (kind, target_user_id, STATUS_PENDING),
    ).fetchall()
    return [ApprovalRow.from_row(row) for row in rows]


def mark_executed_in_tx(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    decided_by: str,
    decision_note: str = "",
    now: datetime | None = None,
) -> bool:
    """pending → executed；``rowcount == 0`` 即并发/重复/过期审批（幂等闸门）。

    ``expires_at > now`` 与 status 一起作为条件：`_load_pending` 的过期检查在事务外，
    审批与过期之间仍有窗口；写锁内再判一次，过期申请不可能被“补执行”。
    """
    moment = now_text(now)
    cursor = conn.execute(
        "UPDATE approval_request SET status = ?, decided_by = ?, decided_at = ?, "
        "executed_at = ?, decision_note = ? "
        f"WHERE id = ? AND status = ? AND {_UNEXPIRED_SQL}",
        (
            STATUS_EXECUTED,
            decided_by,
            moment,
            moment,
            decision_note,
            approval_id,
            STATUS_PENDING,
            moment,
        ),
    )
    return cursor.rowcount == 1


def mark_rejected_in_tx(
    conn: sqlite3.Connection,
    approval_id: str,
    *,
    decided_by: str,
    decision_note: str = "",
    now: datetime | None = None,
) -> bool:
    moment = now_text(now)
    cursor = conn.execute(
        "UPDATE approval_request SET status = ?, decided_by = ?, decided_at = ?, "
        "decision_note = ? WHERE id = ? AND status = ?",
        (STATUS_REJECTED, decided_by, moment, decision_note, approval_id, STATUS_PENDING),
    )
    return cursor.rowcount == 1


def mark_expired_in_tx(
    conn: sqlite3.Connection, approval_id: str, *, now: datetime | None = None
) -> bool:
    """落库时复核到期条件，终结时间记作实际到期时刻。"""
    moment = now_text(now)
    cursor = conn.execute(
        "UPDATE approval_request SET status = ?, "
        "decided_at = CASE WHEN julianday(expires_at) IS NULL THEN ? ELSE expires_at END "
        f"WHERE id = ? AND status = ? AND NOT {_UNEXPIRED_SQL}",
        (STATUS_EXPIRED, moment, approval_id, STATUS_PENDING, moment),
    )
    return cursor.rowcount == 1


def delete_terminal_older_than(
    conn: sqlite3.Connection, cutoff: str, *, batch_size: int = 500
) -> int:
    """删除超过保留期的**已终结**审批（executed/rejected/expired），返回行数。

    pending **绝不删**：它可能是还没处理的申请，删掉等于替人做决定。时间基准取
    ``COALESCE(executed_at, decided_at, created_at)``，保证“动作发生时间”而不是
    只是申请时间。分批删除避免 WAL 下大 DELETE 长锁阻塞读。
    """
    sql = (
        "DELETE FROM approval_request WHERE id IN ("
        "SELECT id FROM approval_request "
        "WHERE status IN (?, ?, ?, ?) "
        "AND julianday(CASE WHEN status = 'expired' AND julianday(expires_at) IS NOT NULL "
        "THEN expires_at ELSE COALESCE(executed_at, decided_at, created_at) END) < julianday(?) LIMIT ?)"
    )
    total = 0
    while True:
        with db.transaction(conn):
            cursor = conn.execute(
                sql,
                (STATUS_EXECUTED, STATUS_REJECTED, STATUS_EXPIRED, STATUS_ARCHIVED, cutoff, batch_size),
            )
            deleted = cursor.rowcount
        total += deleted
        if deleted < batch_size:
            break
    return total
