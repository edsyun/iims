# iims_server/dao/ai_advice.py
"""`ai_slow_sql_advice` 表 DAO（S+）：AI 建议的幂等缓存与查询。

本 DAO 服务于「后台生成 + 报告读取」：写入方是 executor 的守护线程（`internal_scope`
语境，项目可见性由巡检本身决定），读取方在路由层已做过 scope 校验才传 project_slug
进来。因此这里用显式 `project_slug: str`，不引入 Scope 参数（`Scope` 无 slug 属性）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

__all__ = [
    "get_cached",
    "save_advice",
    "list_for_run",
    "list_for_project",
]


def get_cached(
    project_slug: str,
    sql_digest: str,
    input_hash: str,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    """命中 `(project, digest, input_hash)` 缓存则返回已校验的建议；否则 None。"""
    row = conn.execute(
        "SELECT model, prompt_version, advice_json, status, reason, created_at "
        "FROM ai_slow_sql_advice "
        "WHERE scope = ? AND sql_digest = ? AND input_hash = ? "
        "ORDER BY id DESC LIMIT 1",
        (project_slug, sql_digest, input_hash),
    ).fetchone()
    if row is None:
        return None
    return {
        "model": row["model"],
        "prompt_version": row["prompt_version"],
        "advice": json.loads(row["advice_json"] or "[]"),
        "status": row["status"],
        "reason": row["reason"],
        "cached_at": row["created_at"],
        "from_cache": True,
    }


def save_advice(
    project_slug: str,
    *,
    run_id: int,
    instance_id: str,
    sql_digest: str,
    input_hash: str,
    advice: list[dict[str, Any]],
    model: str,
    prompt_version: str,
    status: str = "ok",
    reason: str = "",
    created_at: str,
    conn: sqlite3.Connection,
) -> None:
    """写入一条已校验的建议（或失败留痕）。UNIQUE 冲突时忽略（并发下另一线程已写）。"""
    conn.execute(
        "INSERT OR IGNORE INTO ai_slow_sql_advice("
        "scope, run_id, instance_id, sql_digest, input_hash, model, prompt_version, "
        "advice_json, status, reason, created_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            project_slug,
            run_id,
            instance_id,
            sql_digest,
            input_hash,
            model,
            prompt_version,
            json.dumps(advice, ensure_ascii=False),
            status,
            reason,
            created_at,
        ),
    )
    conn.commit()


def list_for_run(project_slug: str, run_id: int, conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """某轮生成的全部建议（报告/页面读取用）。"""
    rows = conn.execute(
        "SELECT sql_digest, model, prompt_version, advice_json, status, reason, created_at "
        "FROM ai_slow_sql_advice WHERE scope = ? AND run_id = ? ORDER BY id",
        (project_slug, run_id),
    ).fetchall()
    return [_to_dict(r) for r in rows]


def list_for_project(
    project_slug: str, sql_digest: str, conn: sqlite3.Connection, *, limit: int = 10
) -> list[dict[str, Any]]:
    """某条 SQL 模板的最新建议（详情下钻用）。"""
    rows = conn.execute(
        "SELECT sql_digest, model, prompt_version, advice_json, status, reason, created_at "
        "FROM ai_slow_sql_advice WHERE scope = ? AND sql_digest = ? "
        "ORDER BY id DESC LIMIT ?",
        (project_slug, sql_digest, limit),
    ).fetchall()
    return [_to_dict(r) for r in rows]


def _to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "sql_digest": row["sql_digest"],
        "model": row["model"],
        "prompt_version": row["prompt_version"],
        "advice": json.loads(row["advice_json"] or "[]"),
        "status": row["status"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }
