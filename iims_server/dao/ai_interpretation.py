# iims_server/dao/ai_interpretation.py
"""AI 解读缓存 DAO（迁移 0034，2026-11-19）。

`ai_interpretation` 是**追加型**缓存表：同键每次生成都插新行、读侧取最新一行
（24h 新鲜度判定在 `ai_advisor`，本层只管存取）。三类 kind：

- ``run_summary``：S1 轮次摘要，``ref_key = "run:<run_id>"``（**刻意无外键**，
  与 ops_todo.last_run_id 同款取舍；90 天保留清理见 retention 两处登记）；
- ``alert`` / ``ops_todo``：S2 解读，``ref_key = "alert:<id>" / "todo:<id>"``。

写入内容一律先经 `llm_redact` 脱敏（产物本身是模型输出，不携带装配侧凭据，
但 status/reason 同样只存中文原因，绝不存 env 值）。
"""

from __future__ import annotations

import sqlite3

from .scope import Scope

__all__ = [
    "KINDS",
    "STATUSES",
    "RUN_SUMMARY",
    "save",
    "latest_for_key",
    "latest_for_run",
]

#: kind 闭集合（与 0034 DDL 的 CHECK 同源——改这里必须同步改迁移）。
KINDS: tuple[str, ...] = ("run_summary", "alert", "ops_todo")
STATUSES: tuple[str, ...] = ("ok", "unavailable")

#: S1 轮次摘要的 kind 常量（executor / read_run_report 共用）。
RUN_SUMMARY = "run_summary"


def save(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    kind: str,
    ref_key: str,
    status: str,
    content: str = "",
    reason: str = "",
    model: str = "",
    created_at: str,
) -> int:
    """追加一行解读缓存，返回行 id（调用方先脱敏，本层不做内容审查）。"""
    scope.require(project_id)
    if kind not in KINDS:
        raise ValueError(f"未知 kind：{kind}（合法值 {'/'.join(KINDS)}）")
    if status not in STATUSES:
        raise ValueError(f"未知 status：{status}（合法值 {'/'.join(STATUSES)}）")
    cursor = conn.execute(
        "INSERT INTO ai_interpretation"
        " (scope, kind, ref_key, status, content, reason, model, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (project_id, kind, ref_key, status, content, reason, model, created_at),
    )
    return cursor.lastrowid


def latest_for_key(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    kind: str,
    ref_key: str,
) -> sqlite3.Row | None:
    """同键最新一行（不存在返回 None）。"""
    scope.require(project_id)
    return conn.execute(
        "SELECT * FROM ai_interpretation"
        " WHERE scope = ? AND kind = ? AND ref_key = ?"
        " ORDER BY id DESC LIMIT 1",
        (project_id, kind, ref_key),
    ).fetchone()


def latest_for_run(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    run_id: int,
) -> sqlite3.Row | None:
    """某一轮的 S1 摘要缓存（``ref_key = "run:<run_id>"`` 的语法糖）。"""
    return latest_for_key(
        scope, conn, project_id, kind=RUN_SUMMARY, ref_key=f"run:{run_id}"
    )
