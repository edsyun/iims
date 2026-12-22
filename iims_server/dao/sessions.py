# iims_server/dao/sessions.py
"""服务端会话：状态在库里，cookie 里只放签名过的会话 id。

放库里的三个好处（也是选它的原因）：能强制下线、能"改权限立即生效"、
能列"我的登录设备"。会话 **不做项目作用域**，它的归属是 user。

**时间口径的一条已知边界（务必知情，别当成 bug 乱改）**：``expires_at`` / ``created_at``
都是 ``models.now_text()`` 产出的"本地时区 + 偏移"ISO 文本，而 ``delete_expired`` 的
``expires_at <= ?`` 与 ``list_for_user`` 的 ``ORDER BY created_at`` 都是 **TEXT 比较**
（SQLite 按字典序，不比偏移，不是时间序）。这只在所有行携带**同一个偏移**时才等价于
时间比较——单机 S1 成立：所有写入都走 ``now_text()``，偏移取自宿主机时区。
**注意不是"恒定"**：宿主机若使用夏令时，同一个库里会同时存在两种偏移（换季前后各一种），
同样落进下面这条边界（误差 = 两个偏移之差）。生产默认 ``Asia/Shanghai`` 无夏令时，
所以当前无影响；**换宿主、有外部写入方、或宿主机时区变更时都要重新评估**——计划的
Task 8 偏差记录把这条记成了待办，别只当注释看。
跨偏移时字符串序 ≠ 时间序，两个方向都实测过（见 ``tests/test_server_sessions.py``）：

- ``delete_expired``：宿主机在 UTC 以东（生产 +08:00）时，``+00:00`` 写法的会话只要
  落在"真实到期前 |偏移| 小时内"就会被**提前删掉**（实测窗口 8 小时）；宿主机在 UTC
  以西则反过来——真正已过期的行会被漏删。**不是崩溃，是删错。**
- ``list_for_user``：``ORDER BY created_at DESC`` 会把 ``+00:00`` 写法的最新会话排到
  最后，"我的登录设备"顺序错。

正确做法是统一偏移（写入端全存 UTC）或读取后用 ``parse_text`` 重排，两者都要带迁移
一起做，S1 先保持现状。**改这里的比较语义前先看那两个用例。**
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from secrets import token_urlsafe

from .. import db
from ..models import SessionRow, now_text

__all__ = [
    "create",
    "get",
    "extend",
    "revoke",
    "revoke_all_for_user",
    "revoke_all_in_tx",
    "mark_reauth",
    "list_for_user",
    "delete_expired",
]

#: ``ip`` / ``user_agent`` 的落库上限：HTTP 头可以随意长，不能让它撑爆一行。
#: 截断是**静默**的（不报错、也不告警），但返回的 ``SessionRow`` 与库里的值一致，
#: 调用方拿到的就是真实存量。
_IP_MAX = 200
_UA_MAX = 300


def create(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    ttl_hours: int,
    ip: str = "",
    user_agent: str = "",
    now: datetime | None = None,
) -> SessionRow:
    """新建会话；id 与 csrf_token 都是 32 字节随机串。

    ``ip`` / ``user_agent`` 超长时截断到 ``_IP_MAX`` / ``_UA_MAX``（按**字符**截，
    SQLite 的 TEXT 没有长度上限，所以无论多长、是否非 ASCII 都不会抛错）。
    """
    moment = now or datetime.now().astimezone()
    session_id = token_urlsafe(32)
    csrf_token = token_urlsafe(32)
    expires_at = now_text(moment + timedelta(hours=ttl_hours))
    created_at = now_text(moment)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO session(id, user_id, csrf_token, expires_at, ip, user_agent, "
            "created_at, reauth_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                session_id,
                user_id,
                csrf_token,
                expires_at,
                ip[:_IP_MAX],
                user_agent[:_UA_MAX],
                created_at,
                # 刚登录完本来就在 5 分钟窗口内：新会话的"最近强鉴别"就是创建时刻。
                # 历史会话（迁移 0041 前）是空串，下一次高风险操作会要求重新验证。
                created_at,
            ),
        )
    return SessionRow(
        id=session_id,
        user_id=user_id,
        csrf_token=csrf_token,
        expires_at=expires_at,
        ip=ip[:_IP_MAX],
        user_agent=user_agent[:_UA_MAX],
        created_at=created_at,
        reauth_at=created_at,
    )


def get(conn: sqlite3.Connection, session_id: str) -> SessionRow | None:
    """按 id 取会话；不存在返回 ``None``（吊销与过期**不在这里**判定，见 ``SessionRow``）。"""
    row = conn.execute("SELECT * FROM session WHERE id = ?", (session_id,)).fetchone()
    return SessionRow.from_row(row) if row else None


def extend(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    ttl_hours: int,
    now: datetime | None = None,
) -> None:
    """滑动过期：每次通过校验的请求把到期时间往后推（规格 U3 默认 12 小时）。

    只更新 ``expires_at``；会话不存在时静默无操作（校验链已经在 ``get`` 那步挡掉了）。
    """
    moment = now or datetime.now().astimezone()
    with db.transaction(conn):
        conn.execute(
            "UPDATE session SET expires_at = ? WHERE id = ?",
            (now_text(moment + timedelta(hours=ttl_hours)), session_id),
        )


def mark_reauth(
    conn: sqlite3.Connection, session_id: str, *, now: datetime | None = None
) -> None:
    """记录一次**通过**的近期再鉴别（M2 设计 §7）。

    只更新本会话的 ``reauth_at``：再鉴别证明绑定当前会话，不能给同一用户的其他会话
    续期（PRD v4 §5.2"不能凭其他账号/其他会话的证明执行"）。
    """
    moment = now or datetime.now().astimezone()
    with db.transaction(conn):
        conn.execute(
            "UPDATE session SET reauth_at = ? WHERE id = ?",
            (now_text(moment), session_id),
        )


def revoke(conn: sqlite3.Connection, session_id: str) -> None:
    """吊销一个会话（登出）。会话不存在时静默无操作——登出本来就该幂等。"""
    with db.transaction(conn):
        conn.execute("UPDATE session SET revoked = 1 WHERE id = ?", (session_id,))


def revoke_all_for_user(conn: sqlite3.Connection, user_id: str) -> int:
    """强制下线（改密码/停用账号时调用）。

    返回值是 **UPDATE 命中的会话行数**，含**本来就已吊销**的行——所以它**不是**
    "本次新杀掉几个"。语义与 ``revoke`` 的"是否命中"刻意不同：调用方（Task 11 改密码、
    Task 15 强制下线）只用它做审计/提示，不需要"新杀数"；要那个数就得先查
    ``WHERE revoked = 0``（S1 无此需求，YAGNI）。
    """
    with db.transaction(conn):
        return revoke_all_in_tx(conn, user_id)


def revoke_all_in_tx(conn: sqlite3.Connection, user_id: str) -> int:
    """在调用方事务里吊销该用户全部会话（M2 审批执行与停用同事务）。"""
    cursor = conn.execute("UPDATE session SET revoked = 1 WHERE user_id = ?", (user_id,))
    return cursor.rowcount


def list_for_user(conn: sqlite3.Connection, user_id: str) -> list[SessionRow]:
    """某用户的全部会话，"我的登录设备"用；含已过期/已吊销的（由展示层标注）。

    ``ORDER BY created_at DESC`` 是 TEXT 序，只在偏移一致时等于时间序（见模块说明）。
    """
    rows = conn.execute(
        "SELECT * FROM session WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
    ).fetchall()
    return [SessionRow.from_row(row) for row in rows]


def delete_expired(
    conn: sqlite3.Connection, *, now: datetime | None = None
) -> int:
    """清理过期会话（S4 的每日清理任务会调用；也可由 CLI 手动跑）。

    比较是 TEXT 字典序（见模块说明的已知边界）；返回被删行数。已吊销但未到期的会话
    不会被删——吊销与过期是两条独立的清理线，别把它们合并成一个条件。
    """
    with db.transaction(conn):
        cursor = conn.execute("DELETE FROM session WHERE expires_at <= ?", (now_text(now),))
    return cursor.rowcount
