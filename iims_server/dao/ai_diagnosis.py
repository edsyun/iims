# iims_server/dao/ai_diagnosis.py
"""`ai_slow_sql_diagnosis` 表 DAO（迁移 0037）：慢 SQL 告警 AI 深度诊断的幂等缓存。

与 `ai_advice`（巡检后自动生成的建议缓存）同一形态与同一理由：写入方是路由层
「AI 深度诊断」点按（scope 已在路由校验），读取方同源——这里用显式
``project_slug: str``，不引入 Scope 参数（`Scope` 无 slug 属性），行级过滤由
``scope`` 列承担。

幂等键 ``(scope, instance_id, sql_digest, input_hash)``：``input_hash`` 覆盖语句
字段 + 证据摘要 + 提示词版本（`llm.diagnosis.diagnosis_input_hash`）——证据变了
（EXPLAIN 计划 / 索引清单 / 表规模）结论必须重算。只缓存 ``status='ok'`` 行
（失败不落缓存，修复后点按可重试，照 `ai_advice` 先例）；追加型表，retention
90 天两处已登记（`retention.RETENTION_DAYS` / `retention._TABLES`）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from ..db import transaction
from ..models import now_text

__all__ = ["get_cached", "save_diagnosis"]


def get_cached(
    project_slug: str,
    instance_id: str,
    sql_digest: str,
    input_hash: str,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    """命中 ``(project, instance, digest, input_hash)`` 缓存则返回诊断结果；否则 None。"""
    row = conn.execute(
        "SELECT model, prompt_version, diagnosis_json, status, reason, created_at "
        "FROM ai_slow_sql_diagnosis "
        "WHERE scope = ? AND instance_id = ? AND sql_digest = ? AND input_hash = ? "
        "ORDER BY id DESC LIMIT 1",
        (project_slug, instance_id, sql_digest, input_hash),
    ).fetchone()
    if row is None:
        return None
    try:
        diagnosis = json.loads(row["diagnosis_json"] or "{}")
    except ValueError:
        diagnosis = {}
    return {
        "model": row["model"],
        "prompt_version": row["prompt_version"],
        "diagnosis": diagnosis if isinstance(diagnosis, dict) else {},
        "status": row["status"],
        "reason": row["reason"],
        "cached_at": row["created_at"],
    }


def save_diagnosis(
    project_slug: str,
    *,
    instance_id: str,
    sql_digest: str,
    input_hash: str,
    diagnosis: dict[str, Any],
    model: str,
    prompt_version: str,
    status: str = "ok",
    reason: str = "",
    now: datetime | None = None,
    conn: sqlite3.Connection,
) -> None:
    """写一条诊断缓存（幂等：唯一键冲突时保留旧行——同一输入不重复出网）。"""
    with transaction(conn):
        conn.execute(
            """INSERT OR IGNORE INTO ai_slow_sql_diagnosis
               (scope, instance_id, sql_digest, input_hash, model, prompt_version,
                diagnosis_json, status, reason, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                project_slug,
                instance_id,
                sql_digest,
                input_hash,
                model,
                prompt_version,
                json.dumps(diagnosis, ensure_ascii=False, default=str),
                status,
                reason[:500],
                now_text(now),
            ),
        )
