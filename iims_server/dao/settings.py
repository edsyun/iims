# iims_server/dao/settings.py
"""app_setting 键值表：全局设置的**唯一**入口。

默认值集中在这里（``DEFAULTS``）——不要在各页面/路由里散写默认值，
否则"没设置过"和"设成了别的值"会表现不一致。规格 §15 的未决项就是这几个键。

未知键名**抛 KeyError**（拼错要立刻发现，不能静默返回空串）。
"""

from __future__ import annotations

import sqlite3

from .. import db

__all__ = ["DEFAULTS", "get", "get_int", "get_bool", "set", "all"]

#: 全局设置默认值（规格 §15 U2~U5）
DEFAULTS: dict[str, str] = {
    "timezone": "Asia/Shanghai",
    "retention_days": "365",  # 0 = 不清理
    "session_hours": "12",
    "password_min_length": "10",
    "password_require_letter_digit": "1",
    "login_max_failures": "5",
    "login_lock_minutes": "15",
}


def _known(key: str) -> str:
    if key not in DEFAULTS:
        raise KeyError(f"未知的全局设置项：{key}")
    return key


def get(conn: sqlite3.Connection, key: str) -> str:
    """取设置值：库里没有就用默认值。"""
    _known(key)
    row = conn.execute("SELECT value FROM app_setting WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else DEFAULTS[key]


def get_int(conn: sqlite3.Connection, key: str) -> int:
    return int(get(conn, key))


def get_bool(conn: sqlite3.Connection, key: str) -> bool:
    return get(conn, key) not in ("", "0", "false", "False")


def set(conn: sqlite3.Connection, key: str, value: str) -> None:
    """写入设置值（upsert）。"""
    _known(key)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def all(conn: sqlite3.Connection) -> dict[str, str]:
    """默认值打底 + 库里的覆盖（页面渲染只需要这一个调用）。"""
    values = dict(DEFAULTS)
    for row in conn.execute("SELECT key, value FROM app_setting"):
        if row["key"] in values:
            values[row["key"]] = row["value"]
    return values
