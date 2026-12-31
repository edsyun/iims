"""密码登录的来源限流策略，账本存取统一由 DAO 完成。"""

from __future__ import annotations

import sqlite3
import time

from ..dao import rate_limit as rate_limit_dao

_LOGIN_IP_KIND = "login_ip"
_LOGIN_IP_WINDOW = 15 * 60
_LOGIN_IP_LIMIT = 30
_LOGIN_IP_MAX_KEYS = 4096


def allow_login(conn: sqlite3.Connection, ip: str) -> bool:
    """在密码校验前占用一次配额，未放行的请求不记账。"""
    now = time.time()
    rate_limit_dao.prune_older_than(
        conn, cutoff=now - _LOGIN_IP_WINDOW, kinds=(_LOGIN_IP_KIND,)
    )
    return rate_limit_dao.reserve_hit(
        conn,
        kind=_LOGIN_IP_KIND,
        key=ip,
        now=now,
        window_seconds=_LOGIN_IP_WINDOW,
        limit=_LOGIN_IP_LIMIT,
        max_keys=_LOGIN_IP_MAX_KEYS,
    )
