# iims_server/dao/api_tokens.py
"""OpenAPI Token DAO（迁移 0031，2026-11-14 设计）：用户自有的只读机器凭据。

约定（照 `host_agent` / `agent_collect` 的成熟先例）：
1. **只存 sha256**：本模块任何返回值都不含明文令牌；明文只活在
   `issue()` 的返回值里（一次性，创建响应渲染后不可再见）；
2. 时间戳一律 `models.now_text()`（本地时区 + 偏移）；
3. **属主制**：每条令牌绑定一个 user；能力/范围不在本模块——
   由 web 层经 rbac 从 owner 的 roles 现派生（owner 失权令牌即失效）；
4. 吊销是**软删**（`revoked_at` 非空），行保留供 /me 历史展示。

认证入口 `authenticate()` 只回答「这个明文对应哪条**有效**令牌行」：
吊销行、不存在、哈希不匹配一律 `None`——不区分原因（不泄露令牌形态）。
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
from datetime import datetime

from .. import db
from ..models import now_text

__all__ = [
    "MAX_ACTIVE_PER_USER",
    "TOKEN_PREFIX",
    "authenticate",
    "hash_token",
    "issue",
    "list_for_user",
    "revoke",
    "revoke_all_for_user",
    "revoke_all_in_tx",
    "touch",
]

#: 明文前缀：让机器凭据在日志 / 配置文件里可被辨认（与 `iims_agent_` 同思路）
TOKEN_PREFIX = "iims_api_"

#: 每用户**未吊销**令牌上限（防无界增长；吊销后可再建，设计 D-e）
MAX_ACTIVE_PER_USER = 5

#: 明文前 12 字符进 `token_prefix`（前缀常量 9 字符 + 3 随机字符，足够辨识不泄露）
_PREFIX_CHARS = 12


class TokenLimitError(RuntimeError):
    """未吊销令牌已达上限（中文报错，路由层直接展示）。"""


def hash_token(token: str) -> str:
    """明文 → sha256 hex（与 `agent_collect.hash_token` 同算法，两套凭据体系不共用值）。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue(
    conn: sqlite3.Connection, user_id: str, name: str, *, now: datetime | None = None
) -> dict:
    """生成一条令牌：返回 ``{"token": 明文, "prefix", "id", "created_at"}``。

    未吊销令牌达 :data:`MAX_ACTIVE_PER_USER` 时抛 :class:`TokenLimitError`
    （中文消息，路由层直接展示、不落库）。
    """
    active = conn.execute(
        "SELECT COUNT(*) AS c FROM api_token WHERE user_id = ? AND revoked_at = ''",
        (user_id,),
    ).fetchone()["c"]
    if active >= MAX_ACTIVE_PER_USER:
        raise TokenLimitError(
            f"未吊销的 API Token 已达上限（{MAX_ACTIVE_PER_USER} 条），"
            "请先吊销不再使用的令牌"
        )
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    ts = now_text(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO api_token (user_id, name, token_hash, token_prefix, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (user_id, name, hash_token(token), token[:_PREFIX_CHARS], ts),
        )
    return {
        "token": token,
        "prefix": token[:_PREFIX_CHARS],
        "id": cursor.lastrowid,
        "created_at": ts,
    }


def list_for_user(conn: sqlite3.Connection, user_id: str) -> list[sqlite3.Row]:
    """某用户的全部令牌行（含已吊销，/me 历史展示用），新建在前。"""
    return list(
        conn.execute(
            "SELECT * FROM api_token WHERE user_id = ?"
            " ORDER BY (revoked_at = '') DESC, created_at DESC, id DESC",
            (user_id,),
        )
    )


def revoke(conn: sqlite3.Connection, user_id: str, token_id: int) -> bool:
    """吊销一条**属于自己的**令牌；不存在 / 不属于该用户 / 已吊销 → False（no-op）。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE api_token SET revoked_at = ?"
            " WHERE id = ? AND user_id = ? AND revoked_at = ''",
            (now_text(), token_id, user_id),
        )
    return cursor.rowcount > 0


def revoke_all_for_user(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> int:
    """吊销该用户**全部**未吊销令牌，返回条数。

    组合鉴别（M1）的强制要求：首次绑定、更换因子、管理重置、重发恢复码、停用账号都必须
    让旧令牌失效（PRD §4.4）。令牌是"属主实时权限派生"的只读凭据，但它同时也是
    **一次已经完成的认证结果**——因子换了还留着旧令牌，等于换锁不换钥匙。
    """
    with db.transaction(conn):
        return revoke_all_in_tx(conn, user_id, now=now)


def revoke_all_in_tx(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> int:
    """在调用方事务里吊销该用户全部未吊销令牌（M2 审批执行/停用同事务）。"""
    cursor = conn.execute(
        "UPDATE api_token SET revoked_at = ? WHERE user_id = ? AND revoked_at = ''",
        (now_text(now), user_id),
    )
    return cursor.rowcount


def authenticate(conn: sqlite3.Connection, plaintext: str) -> sqlite3.Row | None:
    """明文 → **有效**令牌行；吊销行 / 不存在一律 ``None``（不区分原因）。"""
    if not plaintext:
        return None
    row = conn.execute(
        "SELECT * FROM api_token WHERE token_hash = ?", (hash_token(plaintext),)
    ).fetchone()
    if row is None or row["revoked_at"]:
        return None
    return row


def touch(conn: sqlite3.Connection, token_id: int, *, now: datetime | None = None) -> None:
    """更新使用痕迹（每次认证成功写一次；SQLite 单写者，代价可忽略）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE api_token SET last_used_at = ? WHERE id = ?", (now_text(now), token_id)
        )
