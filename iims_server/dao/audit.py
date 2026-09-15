# iims_server/dao/audit.py
"""审计日志：多用户 + 项目隔离必须可追责（规格 §2.2 D9）。

最小版的范围就是"写操作处插一行"：登录/登出、用户增删改与重置密码、项目授权与收回、
全局设置修改、报告下载。**不记录密码、密文与任何凭据**（规格 §12 第 2 条）。

两条要守住的语义：

1. ``detail`` 只放"事后想得起来发生了什么"的结构化事实（角色、用户名、字段名……），
   **绝不放**密码、密文、token、cookie 值。本模块无法校验这一点——把关在调用点，
   所以新增审计调用时先问一句"这串东西进日志安全吗"；
2. ``detail`` 无法 JSON 序列化时**直接抛 TypeError**（``json.dumps`` 的原生行为），
   刻意不兜底、不 ``default=str``：审计宁可写不进去（调用点当场报错、被测出来），
   也不能把 ``datetime`` / ``set`` 悄悄转成字符串后落库——那会立刻变成"审计内容不可信"。
   传入的时间请先自己 ``now_text()`` / ``isoformat()``。

本模块不做时间比较（排序按自增 ``id``，不按 ``at`` 字符串），所以不受"跨偏移
字符串序 ≠ 时间序"那条已知边界的影响。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from .. import db
from ..models import AuditEntry, now_text

__all__ = ["record", "list_recent", "count"]

#: ``ip`` 的落库上限，与 sessions.create 同一个理由：HTTP 头不能撑爆一行。
#: ``action`` 是代码里的字面量，**不截断**（拼错了要立刻看见，不是悄悄砍掉）。
_IP_MAX = 200


def record(
    conn: sqlite3.Connection,
    *,
    action: str,
    user_id: str = "",
    object_type: str = "",
    object_id: str = "",
    project_id: str = "",
    detail: dict | None = None,
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """写一条审计。``detail`` 里**绝不能**放密码/密文（会被页面与导出看到）。"""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO audit_log(at, user_id, action, object_type, object_id, "
            "project_id, detail_json, ip) VALUES (?,?,?,?,?,?,?,?)",
            (
                now_text(now),
                user_id,
                action,
                object_type,
                object_id,
                project_id,
                json.dumps(detail or {}, ensure_ascii=False),
                ip[:_IP_MAX],
            ),
        )


def list_recent(
    conn: sqlite3.Connection, *, limit: int = 200, offset: int = 0
) -> list[AuditEntry]:
    """按时间倒序（``id`` 倒序，避免同一秒内顺序不定）。"""
    rows = conn.execute(
        "SELECT * FROM audit_log ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
    ).fetchall()
    return [AuditEntry.from_row(row) for row in rows]


def count(conn: sqlite3.Connection) -> int:
    """总条数（分页用）。"""
    return int(conn.execute("SELECT COUNT(*) AS c FROM audit_log").fetchone()["c"])
