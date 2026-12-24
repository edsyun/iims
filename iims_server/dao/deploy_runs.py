"""部署运行、日志与健康检查台账的项目级存取。"""

from __future__ import annotations

import sqlite3

from ..models import now_text
from .scope import Scope

_RUN_SELECT = """
    SELECT run.*, orders.title AS order_title, orders.spec_json AS order_spec_json,
           orders.spec_hash AS order_spec_hash, orders.health_check AS order_health_check,
           orders.status AS order_status,
           orders.rollback_of_run_id AS order_rollback_of_run_id
    FROM deploy_run AS run
    JOIN deploy_order AS orders ON orders.scope = run.scope AND orders.id = run.order_id
"""


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def get_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
) -> dict | None:
    scope.require(project_id)
    row = conn.execute(
        _RUN_SELECT + " WHERE run.scope = ? AND run.id = ?", (project_id, run_id),
    ).fetchone()
    return None if row is None else dict(row)


def get_run_for_order(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str,
) -> dict | None:
    scope.require(project_id)
    row = conn.execute(
        _RUN_SELECT + " WHERE run.scope = ? AND run.order_id = ?", (project_id, order_id),
    ).fetchone()
    return None if row is None else dict(row)


def list_runs(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    status: str = "", app_id: str = "", environment_id: str = "",
    date_from: str = "", date_to: str = "", query: str = "",
    limit: int = 50, offset: int = 0,
) -> list[dict]:
    scope.require(project_id)
    sql = [_RUN_SELECT, "WHERE run.scope = ?"]
    args: list[object] = [project_id]
    if status:
        sql.append("AND run.status = ?")
        args.append(status)
    if app_id:
        sql.append("AND run.app_id = ?")
        args.append(app_id)
    if environment_id:
        sql.append("AND run.environment_id = ?")
        args.append(environment_id)
    if date_from:
        sql.append("AND substr(run.queued_at, 1, 10) >= ?")
        args.append(date_from)
    if date_to:
        sql.append("AND substr(run.queued_at, 1, 10) <= ?")
        args.append(date_to)
    needle = query.strip()
    if needle:
        pattern = _like(needle)
        sql.append(
            "AND (run.order_id LIKE ? ESCAPE '\\' OR CAST(run.id AS TEXT) LIKE ? ESCAPE '\\'"
            " OR orders.title LIKE ? ESCAPE '\\')"
        )
        args.extend((pattern, pattern, pattern))
    sql.append("ORDER BY run.id DESC LIMIT ? OFFSET ?")
    args.extend((limit, offset))
    return [dict(row) for row in conn.execute(" ".join(sql), args)]


def create_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run: dict,
) -> int:
    scope.require(project_id)
    cursor = conn.execute(
        "INSERT INTO deploy_run "
        "(scope,order_id,app_id,environment_id,status,executor_kind,requested_by,requested_ip,"
        " queued_at,rollback_source_run_id,rollback_spec_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            project_id, run["order_id"], run["app_id"], run["environment_id"], run["status"],
            run["executor_kind"], run["requested_by"], run["requested_ip"], run["queued_at"],
            run.get("rollback_source_run_id"), run.get("rollback_spec_json", ""),
        ),
    )
    return int(cursor.lastrowid)


def latest_succeeded(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    app_id: str, environment_id: str,
) -> dict | None:
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM deploy_run WHERE scope = ? AND app_id = ? AND environment_id = ? "
        "AND status = 'succeeded' ORDER BY finished_at DESC, id DESC LIMIT 1",
        (project_id, app_id, environment_id),
    ).fetchone()
    return None if row is None else dict(row)


def start_running_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, *, stamp: str,
) -> bool:
    scope.require(project_id)
    return conn.execute(
        "UPDATE deploy_run SET status = 'running', started_at = ? "
        "WHERE scope = ? AND id = ? AND status = 'queued'",
        (stamp, project_id, run_id),
    ).rowcount == 1


def finish_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, *,
    expected: tuple[str, ...], status: str, stamp: str,
    exit_code: int | None = None, note: str = "",
) -> bool:
    scope.require(project_id)
    if not expected:
        raise ValueError("终态更新必须声明预期前态")
    placeholders = ",".join("?" for _ in expected)
    sql = (
        "UPDATE deploy_run SET status = ?, finished_at = ?, exit_code = ?, note = ? "
        f"WHERE scope = ? AND id = ? AND status IN ({placeholders})"
    )
    return conn.execute(
        sql, (status, stamp, exit_code, note, project_id, run_id, *expected),
    ).rowcount == 1


def list_unfinished(
    scope: Scope, conn: sqlite3.Connection, project_id: str,
) -> list[dict]:
    scope.require(project_id)
    return [dict(row) for row in conn.execute(
        "SELECT * FROM deploy_run WHERE scope = ? AND status IN ('queued','running') ORDER BY id",
        (project_id,),
    )]


def append_logs_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
    entries: list[tuple[str, str]], *, truncated: bool = False,
    stamp: str | None = None,
) -> int:
    """追加一批已清洗日志；返回落库后的总行数。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT log_line_count, log_truncated FROM deploy_run WHERE scope = ? AND id = ?",
        (project_id, run_id),
    ).fetchone()
    if row is None:
        raise ValueError("部署运行不存在")
    seq = int(row["log_line_count"])
    created_at = stamp or now_text()
    for stream, line in entries:
        seq += 1
        conn.execute(
            "INSERT INTO deploy_run_log (scope, run_id, seq, stream, line, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (project_id, run_id, seq, stream, line, created_at),
        )
    flag = 1 if truncated or row["log_truncated"] else 0
    conn.execute(
        "UPDATE deploy_run SET log_line_count = ?, log_truncated = ? "
        "WHERE scope = ? AND id = ?",
        (seq, flag, project_id, run_id),
    )
    return seq


def count_logs(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
) -> int:
    scope.require(project_id)
    row = conn.execute(
        "SELECT COUNT(*) AS total FROM deploy_run_log WHERE scope = ? AND run_id = ?",
        (project_id, run_id),
    ).fetchone()
    return int(row["total"])


def list_logs(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, *,
    after_seq: int = 0, limit: int = 2100,
) -> list[dict]:
    scope.require(project_id)
    return [dict(row) for row in conn.execute(
        "SELECT seq, stream, line, created_at FROM deploy_run_log "
        "WHERE scope = ? AND run_id = ? AND seq > ? ORDER BY seq LIMIT ?",
        (project_id, run_id, after_seq, limit),
    )]


def list_logs_after(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
    after_seq: int = 0, *, limit: int = 2100,
) -> list[dict]:
    return list_logs(
        scope, conn, project_id, run_id, after_seq=after_seq, limit=limit,
    )


def list_health(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
) -> list[dict]:
    scope.require(project_id)
    return [dict(row) for row in conn.execute(
        "SELECT * FROM deploy_run_health WHERE scope = ? AND run_id = ? "
        "ORDER BY asset_type, asset_key",
        (project_id, run_id),
    )]


def register_health_rows_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
    keys: list[tuple[str, str]],
) -> int:
    """登记健康行（幂等 ``INSERT OR IGNORE``）；keys 为去重后的 ``(类型, 键)``。返回新建行数。"""
    scope.require(project_id)
    created = 0
    for asset_type, asset_key in keys:
        cursor = conn.execute(
            "INSERT OR IGNORE INTO deploy_run_health"
            " (scope, run_id, asset_type, asset_key, status, verdict, note)"
            " VALUES (?,?,?,?, 'pending', '', '待巡检')",
            (project_id, run_id, asset_type, asset_key),
        )
        created += cursor.rowcount
    return created


def note_health_rows_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, note: str,
    *, statuses: tuple[str, ...] = ("pending",),
) -> int:
    """给指定状态的健康行写中文说明（执行中断 / 巡检忙 / 发起人不可用等）。"""
    scope.require(project_id)
    if not statuses:
        raise ValueError("statuses 不能为空")
    placeholders = ",".join("?" for _ in statuses)
    cursor = conn.execute(
        f"UPDATE deploy_run_health SET note = ?"
        f" WHERE scope = ? AND run_id = ? AND status IN ({placeholders})",
        (note, project_id, run_id, *statuses),
    )
    return cursor.rowcount


def link_health_rows_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
    inspection_run_id: int,
) -> int:
    """把一轮巡检 id 记到本运行**全部**健康行（触发成功后，设计 §9.1）。"""
    scope.require(project_id)
    cursor = conn.execute(
        "UPDATE deploy_run_health SET inspection_run_id = ?"
        " WHERE scope = ? AND run_id = ?",
        (inspection_run_id, project_id, run_id),
    )
    return cursor.rowcount


def apply_health_sync_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
    updates: list[dict],
) -> int:
    """写回同步结论；**只更新 pending/unknown 行**（已 ok/fail 的结论不再覆盖）。"""
    scope.require(project_id)
    changed = 0
    for item in updates:
        cursor = conn.execute(
            "UPDATE deploy_run_health SET status = ?, verdict = ?, note = ?, checked_at = ?"
            " WHERE scope = ? AND run_id = ? AND asset_type = ? AND asset_key = ?"
            " AND status IN ('pending','unknown')",
            (item["status"], item["verdict"], item["note"], item["checked_at"],
             project_id, run_id, item["asset_type"], item["asset_key"]),
        )
        changed += cursor.rowcount
    return changed


__all__ = [
    "get_run",
    "get_run_for_order",
    "list_runs",
    "create_in_tx",
    "latest_succeeded",
    "start_running_in_tx",
    "finish_in_tx",
    "list_unfinished",
    "append_logs_in_tx",
    "count_logs",
    "list_logs",
    "list_logs_after",
    "list_health",
    "register_health_rows_in_tx",
    "note_health_rows_in_tx",
    "link_health_rows_in_tx",
    "apply_health_sync_in_tx",
]
