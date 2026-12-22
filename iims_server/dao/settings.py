# iims_server/dao/settings.py
"""app_setting 键值表：全局设置的**唯一**入口。

默认值集中在这里（``DEFAULTS``）——不要在各页面/路由里散写默认值，
否则"没设置过"和"设成了别的值"会表现不一致。规格 §15 的未决项就是这几个键。

未知键名**抛 KeyError**（拼错要立刻发现，不能静默返回空串）。
"""

from __future__ import annotations

import sqlite3

from .. import db

__all__ = [
    "DEFAULTS",
    "get",
    "get_int",
    "get_bool",
    "default",
    "default_int",
    "default_bool",
    "set",
    "all",
]

#: 全局设置默认值（规格 §15 U2~U5）
DEFAULTS: dict[str, str] = {
    "timezone": "Asia/Shanghai",
    "retention_days": "365",  # 0 = 不清理
    "session_hours": "12",
    "password_min_length": "10",
    "password_require_letter_digit": "1",
    "login_max_failures": "5",
    "login_lock_minutes": "15",
    # 慢 SQL 分析窗口（2026-11-22）：闭集枚举，值域 = `core.slow_audit_view.RANGES`
    # （today / 7d / 30d）。巡检采集层现读本键；写入端点在 routes_instances
    # （数据库巡检页卡片，EDIT_PROJECT + 审计）。默认近 7 天。
    "slow_sql_window": "7d",
    # ---- 组合鉴别（M1，2026-12-01，设计 docs/designs/2026-12-01-mfa-identity-design.md）----
    # 全局模式：prepare（默认，存量兼容）| enforced。**刻意没有**"关闭"这个值——
    # 强制模式退出只走 PRD §5.3 停服应急，不是普通开关。
    "mfa_mode": "prepare",
    # 挑战有效期（分钟）：1–5。写入端做范围校验，越界拒绝。
    "mfa_challenge_ttl_minutes": "5",
    # 挑战级失败阈值：3–5（单个挑战作废）
    "mfa_challenge_max_failures": "5",
    # 账号级失败阈值：3–5（跨挑战累计，达阈值锁定）
    "mfa_account_max_failures": "5",
    # 第二因子锁定时长（分钟）：15–60
    "mfa_lock_minutes": "15",
    # 绑定许可有效期（分钟）：固定 30，PRD §4.2 明确"默认 30 分钟"，
    # 刻意不做成可配项——许可是应急凭据，越短越安全，长于 30 分钟没有正当场景。
    "mfa_permit_ttl_minutes": "30",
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


def _truthy(value: str) -> bool:
    """字符串设置值的真假判定——**只此一处**（``get_bool`` / ``default_bool`` 共用）。"""
    return value not in ("", "0", "false", "False")


def get_int(conn: sqlite3.Connection, key: str) -> int:
    return int(get(conn, key))


def get_bool(conn: sqlite3.Connection, key: str) -> bool:
    return _truthy(get(conn, key))


def default(key: str) -> str:
    """取**默认值**（不查库）。

    给"拿到连接之前就要用默认值"的纯函数用：``iims_server/auth.py`` 的密码策略默认值
    与这里保持同一来源，避免两处各写一个 10（漂移后运维调大下限也静默不生效）。
    """
    return DEFAULTS[_known(key)]


def default_int(key: str) -> int:
    return int(default(key))


def default_bool(key: str) -> bool:
    return _truthy(default(key))


def set(conn: sqlite3.Connection, key: str, value: str) -> None:
    """写入设置值（upsert）。"""
    _known(key)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO app_setting(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )
    if key.startswith("password_"):
        # 密码策略变更后作废登录陪跑的假记录缓存（``auth._dummy_record`` 固化的是
        # 首建时的 PBKDF2 迭代数，强度档位调整后必须重建才能与真实校验等时，
        # 见 auth.reset_decoy_record_cache）。本模块是全局设置的唯一写入口，
        # 挂在这里覆盖所有调用方；``login_*`` 只影响锁定计数，不涉及派生代价，
        # 不需要失效。函数内延迟导入避免 dao ↔ auth 的模块级循环依赖
        # （auth 在模块级 import 本模块）。
        from ..auth import reset_decoy_record_cache

        reset_decoy_record_cache()


def all(conn: sqlite3.Connection) -> dict[str, str]:
    """默认值打底 + 库里的覆盖（页面渲染只需要这一个调用）。"""
    values = dict(DEFAULTS)
    for row in conn.execute("SELECT key, value FROM app_setting"):
        if row["key"] in values:
            values[row["key"]] = row["value"]
    return values
