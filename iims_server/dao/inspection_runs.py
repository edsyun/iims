# iims_server/dao/inspection_runs.py
"""inspection_run 表 DAO（S3 巡检执行器）。

约束（与既有 DAO 同款）：
- **读函数**（``get`` / ``latest_completed``）：``scope`` 是第一个位置参数且无默认值
  （``tests/test_server_memberships.py`` 的元用例遍历整个 ``dao/`` 钉住它）。
- **写函数**（``create`` / ``mark_skipped`` / ``update_progress`` / ``request_stop`` /
  ``mark_orphan_fail``）：**不接 scope**——调用方是执行器或调度器（已经内部许可）；
  路由层直连 DB 写本表的场景**不存在**（设计 §5.0 "唯一路径"）。

行级过滤语义：``get`` 越权 → ``PermissionError``（继承自 ``Scope.allows`` 的拒绝；
路由层已有"越权 → 404"的统一处理器，与 TargetNotFoundError 同款对外字节一致）。

库细节：``inspection_run.project_slug`` 是 slug（FK → ``project(slug)``）；
``triggered_by`` 是 username（FK → ``user.username``，与现有 audit 同款）。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from .. import db
from ..models import now_text
from .scope import Scope

__all__ = [
    "create",
    "mark_skipped",
    "update_progress",
    "request_stop",
    "get",
    "latest_completed",
    "recent_completed_runs",
    "list_stuck",
    "mark_orphan_fail",
]


#: 启动期判定 "running 行是否成了孤儿" 的窗口（与 host_collect 心跳 15min 对齐）
_STUCK_AFTER = timedelta(minutes=15)


def create(slug: str, kind: str, triggered_by: str, *,
           conn: sqlite3.Connection) -> int:
    """INSERT 一行 status='running'；返回 run_id。"""
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, triggered_by, "
            "started_at, status) VALUES (?,?,?,?, 'running')",
            (slug, kind, triggered_by, now_text()),
        )
        return int(cur.lastrowid)


def mark_skipped(run_id: int, skip_reason: str, *,
                 conn: sqlite3.Connection) -> None:
    """同行的 UPDATE：status='skipped' + skip_reason + finished_at。

    仅当行仍处于 ``running`` 时才更新——防御性：避免重入罕见竞态下被覆盖。
    """
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='skipped', finished_at=?, "
            "skip_reason=? WHERE id=? AND status='running'",
            (now_text(), skip_reason, run_id),
        )


def update_progress(run_id: int, done: int, total: int, *,
                    conn: sqlite3.Connection) -> None:
    """进度更新；不动 finished_at。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET progress_done=?, progress_total=? "
            "WHERE id=? AND status='running'",
            (done, total, run_id),
        )


def request_stop(run_id: int, *, conn: sqlite3.Connection) -> None:
    """置 stop_requested=1；不动 status（status 由 worker 协同改写）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET stop_requested=1 "
            "WHERE id=? AND status='running'",
            (run_id,),
        )


def get(scope: Scope, run_id: int, *,
       conn: sqlite3.Connection) -> sqlite3.Row:
    """按 scope 过滤：用户 scope 不含该项目 → ``PermissionError``（路由转 404）。

    行不存在时也抛 ``PermissionError``——与 TargetNotFoundError 同款，避免"存在性 oracle"。
    """
    row = conn.execute(
        "SELECT * FROM inspection_run WHERE id=?", (run_id,),
    ).fetchone()
    if row is None:
        raise PermissionError(f"run_id={run_id} 不存在")
    if not scope.allows(row["project_slug"]):
        raise PermissionError(f"run_id={run_id} 不在可见范围")
    return row


def latest_completed(scope: Scope, slug: str, *,
                     conn: sqlite3.Connection) -> sqlite3.Row | None:
    """项目页摘要用：该项目最近一条 ``status IN ('ok','fail')`` 的轮次；``LIMIT 1``。

    用 ``scope.require`` 走标准防御；越权 → ``PermissionError``。

    **排序必须带 ``id DESC`` 破并列**：`started_at` 只到秒，同一秒内跑两轮（或测试里连着造几轮）
    时 `ORDER BY started_at DESC` 会**任意**返回其中一条——实测踩到：三轮失败里返回了第 1 轮，
    于是"最新一轮"的判断与连续失败计数全错（通知会推错的那一条）。
    """
    scope.require(slug)
    return conn.execute(
        "SELECT * FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok','fail') ORDER BY started_at DESC, id DESC LIMIT 1",
        (slug,),
    ).fetchone()


def recent_completed_runs(
    scope: Scope, slug: str, *, limit: int = 10, conn: sqlite3.Connection,
) -> list[dict]:
    """查询该项目最近 ``limit`` 次**已完成**轮次的统计摘要。

    返回按 ``started_at DESC, id DESC`` 倒序，每条 dict 包含：
    ``id``, ``started_at``, ``finished_at``, ``status``,
    ``kind``, ``http_ok``, ``http_fail``, ``http_warn``,
    ``db_ok``, ``db_fail``, ``db_warn``,
    ``host_ok``, ``host_fail``, ``host_warn``。

    **当前实现**（v11）：每个轮次的板块统计从 ``inspection_run.status`` 派生——
    - 'ok' → 各板块 ok=1, fail=0, warn=0
    - 'fail' → 各板块 fail=1, ok=0, warn=0

    后续如要细化（"失败时哪些板块失败"），可改为读 ``item_results`` 表或
    ``report_detail_json``，但本期先用粗粒度统计。

    ``scope.require`` 走标准防御；越权 → ``PermissionError``。
    """
    scope.require(slug)
    rows = conn.execute(
        "SELECT id, started_at, finished_at, status, kind "
        "FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok', 'fail') "
        "ORDER BY started_at DESC, id DESC LIMIT ?",
        (slug, limit),
    ).fetchall()

    result = []
    for row in rows:
        is_ok = row["status"] == "ok"
        result.append({
            "id": row["id"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "status": row["status"],
            "kind": row["kind"],
            "http_ok": 1 if is_ok else 0,
            "http_fail": 0 if is_ok else 1,
            "http_warn": 0,
            "db_ok": 1 if is_ok else 0,
            "db_fail": 0 if is_ok else 1,
            "db_warn": 0,
            "host_ok": 1 if is_ok else 0,
            "host_fail": 0 if is_ok else 1,
            "host_warn": 0,
        })
    return result


def list_stuck(*, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """启动期清理：``status='running' AND started_at < now - 15min``。"""
    cutoff = (datetime.now() - _STUCK_AFTER).astimezone().isoformat(timespec="seconds")
    return list(conn.execute(
        "SELECT * FROM inspection_run WHERE status='running' "
        "AND started_at < ?",
        (cutoff,),
    ).fetchall())


def mark_orphan_fail(run_id: int, *, conn: sqlite3.Connection) -> None:
    """启动期把孤儿 running 行改写成 ``status='fail'``；不留 report_path。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='fail', finished_at=?, "
            "report_path=NULL WHERE id=? AND status='running'",
            (now_text(), run_id),
        )
