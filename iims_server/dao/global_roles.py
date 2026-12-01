# iims_server/dao/global_roles.py
"""全局职责（`user_global_role`，迁移 0041）的读写。

三条语义：

1. **一人一职责**由主键保证——本模块的 ``grant_in_tx`` 是 upsert，但服务层只允许
   "空 → 某职责"或"同职责幂等"；换职责必须先 revoke 再 grant（两次审批，PRD v4 §5.2）。
2. **有效性**判定唯一实现是 :func:`is_valid_holder` / :func:`count_valid`：
   有效 = 账号启用 ∧ 持有 ``user_mfa_factor.state='active'``（PRD v4 §5.2"有效指启用、
   已完成 MFA、可以完成职责操作"）。"最后一名有效人员"守卫只调用这里，别处不许另写一份。
3. 本模块**不接 Scope**：全局职责与项目无关（与 `user` 表同口径）；项目角色冲突检查
   由服务层调用 `memberships.roles_of` 完成。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from ..models import now_text

__all__ = [
    "GlobalRoleRow",
    "DutyHolder",
    "current",
    "get",
    "list_all",
    "holders",
    "count_valid",
    "is_valid_holder",
    "has_active_mfa",
    "grant_in_tx",
    "revoke_in_tx",
]


@dataclass(frozen=True)
class GlobalRoleRow:
    user_id: str
    role_code: str
    granted_by: str = ""
    granted_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row) -> "GlobalRoleRow":
        return cls(
            user_id=row["user_id"],
            role_code=row["role_code"],
            granted_by=row["granted_by"] or "",
            granted_at=row["granted_at"] or "",
            updated_at=row["updated_at"] or "",
        )


@dataclass(frozen=True)
class DutyHolder:
    """职责一览的一行（只含展示所需字段，**不含密码摘要/因子材料**）。"""

    user_id: str
    username: str
    display_name: str
    enabled: bool
    role_code: str
    #: 是否持有 active 因子（"有效职责人员"的判据）
    has_mfa: bool


def current(conn: sqlite3.Connection, user_id: str) -> str | None:
    """该账号当前职责；没有返回 ``None``（**不是**空串）。"""
    row = conn.execute(
        "SELECT role_code FROM user_global_role WHERE user_id = ?", (user_id,)
    ).fetchone()
    return row["role_code"] if row else None


def get(conn: sqlite3.Connection, user_id: str) -> GlobalRoleRow | None:
    row = conn.execute(
        "SELECT * FROM user_global_role WHERE user_id = ?", (user_id,)
    ).fetchone()
    return GlobalRoleRow.from_row(row) if row else None


def list_all(conn: sqlite3.Connection) -> list[GlobalRoleRow]:
    rows = conn.execute(
        "SELECT * FROM user_global_role ORDER BY role_code, user_id"
    ).fetchall()
    return [GlobalRoleRow.from_row(row) for row in rows]


def holders(conn: sqlite3.Connection) -> list[DutyHolder]:
    """职责一览（JOIN 用户与因子状态），页面只读这一份。"""
    rows = conn.execute(
        "SELECT r.user_id, r.role_code, u.username, u.display_name, u.enabled, "
        "       CASE WHEN f.state = 'active' AND f.secret_enc <> '' THEN 1 ELSE 0 END AS has_mfa "
        "FROM user_global_role r "
        "JOIN user u ON u.id = r.user_id "
        "LEFT JOIN user_mfa_factor f ON f.user_id = r.user_id "
        "ORDER BY r.role_code, u.username"
    ).fetchall()
    return [
        DutyHolder(
            user_id=row["user_id"],
            username=row["username"],
            display_name=row["display_name"] or "",
            enabled=bool(row["enabled"]),
            role_code=row["role_code"],
            has_mfa=bool(row["has_mfa"]),
        )
        for row in rows
    ]


def has_active_mfa(conn: sqlite3.Connection, user_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM user_mfa_factor "
        "WHERE user_id = ? AND state = 'active' AND secret_enc <> ''",
        (user_id,),
    ).fetchone()
    return row is not None


def is_valid_holder(conn: sqlite3.Connection, user_id: str, role_code: str) -> bool:
    """该账号是否是**有效**的该职责人员（启用 + 已完成 MFA + 职责确实匹配）。"""
    row = conn.execute(
        "SELECT 1 FROM user_global_role r "
        "JOIN user u ON u.id = r.user_id "
        "JOIN user_mfa_factor f ON f.user_id = r.user_id "
        "WHERE r.user_id = ? AND r.role_code = ? AND u.enabled = 1 "
        "AND f.state = 'active' AND f.secret_enc <> ''",
        (user_id, role_code),
    ).fetchone()
    return row is not None


def count_valid(
    conn: sqlite3.Connection, role_code: str, *, exclude_user_id: str = ""
) -> int:
    """该职责的有效人员数；``exclude_user_id`` 用于"移除这个人以后还剩几个"。"""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM user_global_role r "
        "JOIN user u ON u.id = r.user_id "
        "JOIN user_mfa_factor f ON f.user_id = r.user_id "
        "WHERE r.role_code = ? AND u.enabled = 1 "
        "AND f.state = 'active' AND f.secret_enc <> '' AND r.user_id <> ?",
        (role_code, exclude_user_id),
    ).fetchone()
    return int(row["c"])


def grant_in_tx(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    role_code: str,
    granted_by: str,
    now: datetime | None = None,
) -> None:
    """写入职责（调用方事务）。同职责重复授予是幂等 no-op，只刷新 ``updated_at``。

    换职责**不**在这里悄悄覆盖：``role_code`` 变化时先 ``revoke_in_tx`` 再调本函数，
    两次动作各自走审批（服务层负责）。
    """
    moment = now_text(now)
    conn.execute(
        "INSERT INTO user_global_role(user_id, role_code, granted_by, granted_at, updated_at) "
        "VALUES (?,?,?,?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "role_code = excluded.role_code, granted_by = excluded.granted_by, "
        "updated_at = excluded.updated_at",
        (user_id, role_code, granted_by, moment, moment),
    )


def revoke_in_tx(conn: sqlite3.Connection, user_id: str) -> bool:
    """删除职责（调用方事务）；返回是否命中。"""
    cursor = conn.execute("DELETE FROM user_global_role WHERE user_id = ?", (user_id,))
    return cursor.rowcount > 0
