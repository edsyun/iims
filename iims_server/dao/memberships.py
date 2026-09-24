# iims_server/dao/memberships.py
"""项目授权（membership）：授权 = 一行。

- 写操作（grant/revoke）**只有超管**能触发（规格 §5.1，且全程审计）——本模块不做权限
  判断，由路由入口的能力检查把关；
- ``list_for_project`` 是"读取某项目的数据"，所以必须接 scope（第一个位置参数）。

时间口径：``created_at`` 走 ``models.now_text()``（本地时区 + 偏移）。本模块不做任何
时间比较，所以不受"跨偏移字符串序 ≠ 时间序"那条已知边界的影响。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .. import db
from ..models import PROJECT_ROLES, Membership, now_text
from .scope import Scope

__all__ = [
    "grant",
    "revoke",
    "list_for_user",
    "list_for_project",
    "list_all",
    "role_of",
    "roles_of",
    "visible_project_ids",
]


def grant(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    project_id: str,
    role_code: str,
    now: datetime | None = None,
) -> None:
    """授予（或改授）角色；``role_code`` 只能是三个项目角色。

    库层还有 ``CHECK (role_code <> 'superadmin')`` 兜底，但这里先给出可读的中文错误——
    超管是用户级标志，不是项目角色（见计划 §0.1）。
    """
    if role_code not in PROJECT_ROLES:
        raise ValueError(f"项目角色只能是 {PROJECT_ROLES}，收到：{role_code}")
    if not project_id:
        raise ValueError("项目标识不能为空")
    with db.transaction(conn):
        # 改授只动 role_code：``created_at`` 保持"第一次授权"的时间，不被 upsert 刷新
        # （否则"授权时间"会随着每次改角色变化，审计里对不上）。
        conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(user_id, project_id) DO UPDATE SET role_code = excluded.role_code",
            (user_id, project_id, role_code, now_text(now)),
        )


def revoke(conn: sqlite3.Connection, user_id: str, project_id: str) -> bool:
    """收回授权；返回是否命中。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM membership WHERE user_id = ? AND project_id = ?",
            (user_id, project_id),
        )
    return cursor.rowcount > 0


def list_for_user(conn: sqlite3.Connection, user_id: str) -> list[Membership]:
    """某用户的全部授权。**只按 user_id 过滤**，别的用户的行不会混进来。"""
    rows = conn.execute(
        "SELECT * FROM membership WHERE user_id = ? ORDER BY project_id", (user_id,)
    ).fetchall()
    return [Membership.from_row(row) for row in rows]


def list_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[Membership]:
    """某项目的全部授权。

    ``scope`` 必须是第一个位置参数且无默认值（防线 1）；越权时抛 ``PermissionError``，
    路由层统一转 404——**不返回空列表**，否则调用方会把"无权"误当"没人被授权"。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM membership WHERE project_id = ? ORDER BY user_id", (project_id,)
    ).fetchall()
    return [Membership.from_row(row) for row in rows]


def list_all(conn: sqlite3.Connection) -> list[Membership]:
    """全部授权（仅超管的授权总览页用）。"""
    rows = conn.execute("SELECT * FROM membership ORDER BY project_id, user_id").fetchall()
    return [Membership.from_row(row) for row in rows]


def role_of(conn: sqlite3.Connection, user_id: str, project_id: str) -> str | None:
    """某人在某项目里的角色；没有授权返回 ``None``（**不是** viewer）。"""
    row = conn.execute(
        "SELECT role_code FROM membership WHERE user_id = ? AND project_id = ?",
        (user_id, project_id),
    ).fetchone()
    return row["role_code"] if row else None


def roles_of(conn: sqlite3.Connection, user_id: str) -> dict[str, str]:
    """``{project_id: role_code}``——rbac 判断与 scope 解析都吃这个形状。"""
    rows = conn.execute(
        "SELECT project_id, role_code FROM membership WHERE user_id = ?", (user_id,)
    ).fetchall()
    return {row["project_id"]: row["role_code"] for row in rows}


def visible_project_ids(conn: sqlite3.Connection, user_id: str) -> frozenset[str]:
    """该用户被授权可见的项目 id 集合（空集合 = 什么都看不到）。"""
    return frozenset(roles_of(conn, user_id))
