"""部署需求单、冻结目标和审批条件更新。"""

from __future__ import annotations

import sqlite3

from .. import db
from .scope import Scope

TARGET_FIELDS = ("seq", "target_id", "asset_id", "asset_type", "asset_key", "asset_name", "role", "note")
RESOURCE_FIELDS = ("seq", "resource_id", "class", "kind", "name", "ip", "spec_text", "apps", "note", "ext_json")
ACTIVE_STATES = ("pending_approval", "approved")
_ORDER_WITH_RUN = """
    SELECT orders.*, run.id AS run_id, run.status AS run_status
    FROM deploy_order AS orders LEFT JOIN deploy_run AS run
    ON run.scope = orders.scope AND run.order_id = orders.id
"""


def get_order(scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str) -> dict | None:
    scope.require(project_id)
    row = conn.execute(_ORDER_WITH_RUN + " WHERE orders.scope = ? AND orders.id = ?", (project_id, order_id)).fetchone()
    return None if row is None else dict(row)


def list_orders(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, state: str = "", now: str,
    limit: int = 50, offset: int = 0,
) -> list[dict]:
    scope.require(project_id)
    query = _ORDER_WITH_RUN + " WHERE orders.scope = ?"
    args = [project_id]
    if state:
        query += """
            AND CASE WHEN run.id IS NULL AND orders.status IN ('pending_approval','approved')
                      AND NOT COALESCE(julianday(orders.expires_at) > julianday(?), 0)
                THEN 'expired' ELSE orders.status END = ?
        """
        args.extend((now, state))
    query += " ORDER BY orders.requested_at DESC, orders.id DESC LIMIT ? OFFSET ?"
    return [dict(row) for row in conn.execute(query, (*args, limit, offset))]


def list_targets(scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str) -> list[dict]:
    scope.require(project_id)
    return [dict(row) for row in conn.execute(
        "SELECT seq,target_id,asset_id,asset_type,asset_key,asset_name,role,note "
        "FROM deploy_order_target WHERE scope = ? AND order_id = ? ORDER BY seq",
        (project_id, order_id),
    )]


def list_resources(scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str) -> list[dict]:
    """需求单冻结的资源快照(线下 VM / 线上云资源两类,seq 有序)。"""
    scope.require(project_id)
    return [dict(row) for row in conn.execute(
        "SELECT seq,resource_id,class,kind,name,ip,spec_text,apps,note,ext_json "
        "FROM deploy_order_resource WHERE scope = ? AND order_id = ? ORDER BY seq",
        (project_id, order_id),
    )]


def create_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order: dict, targets: list[dict],
    resources: list[dict] | None = None,
) -> None:
    scope.require(project_id)
    conn.execute(
        "INSERT INTO deploy_order (scope,id,title,reason,app_id,environment_id,template_id,artifact_id,"
        " spec_json,spec_hash,health_check,requested_by,requested_at,expires_at,"
        " rollback_of_run_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (project_id, order["id"], order["title"], order["reason"], order["app_id"], order["environment_id"],
         order["template_id"], order["artifact_id"], order["spec_json"], order["spec_hash"], order["health_check"],
         order["requested_by"], order["requested_at"], order["expires_at"], order.get("rollback_of_run_id"),
         order["requested_at"], order["requested_at"]),
    )
    conn.executemany(
        "INSERT INTO deploy_order_target "
        "(scope,order_id,seq,target_id,asset_id,asset_type,asset_key,asset_name,role,note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ((project_id, order["id"], *(row[key] for key in TARGET_FIELDS)) for row in targets),
    )
    if resources:
        conn.executemany(
            "INSERT INTO deploy_order_resource "
            "(scope,order_id,seq,resource_id,class,kind,name,ip,spec_text,apps,note,ext_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ((project_id, order["id"], *(row[key] for key in RESOURCE_FIELDS)) for row in resources),
        )


def decide_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *,
    status: str, user_id: str, stamp: str, note: str,
) -> bool:
    scope.require(project_id)
    return conn.execute("""
        UPDATE deploy_order SET status=?, decided_by=?, decided_at=?, decision_note=?, updated_at=?
        WHERE scope=? AND id=? AND status='pending_approval' AND requested_by<>?
          AND julianday(expires_at)>julianday(?)
    """, (status, user_id, stamp, note, stamp, project_id, order_id, user_id, stamp)).rowcount == 1


def cancel_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *,
    expected: str, user_id: str, stamp: str, note: str,
) -> bool:
    scope.require(project_id)
    return conn.execute("""
        UPDATE deploy_order SET status='cancelled', cancelled_by=?, cancelled_at=?, cancel_note=?, updated_at=?
        WHERE scope=? AND id=? AND status=? AND julianday(expires_at)>julianday(?)
          AND NOT EXISTS (SELECT 1 FROM deploy_run WHERE scope = deploy_order.scope AND order_id = deploy_order.id)
    """, (user_id, stamp, note, stamp, project_id, order_id, expected, stamp)).rowcount == 1


def expire_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *, stamp: str,
) -> bool:
    scope.require(project_id)
    return conn.execute("""
        UPDATE deploy_order SET status='expired', updated_at=?
        WHERE scope=? AND id=? AND status IN ('pending_approval','approved')
          AND NOT COALESCE(julianday(expires_at)>julianday(?), 0)
          AND NOT EXISTS (SELECT 1 FROM deploy_run WHERE scope = deploy_order.scope AND order_id = deploy_order.id)
    """, (stamp, project_id, order_id, stamp)).rowcount == 1


def claim_execution_in_tx(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *, stamp: str,
) -> bool:
    """执行前条件复核：订单须仍为 approved、未过期且尚无运行（不改业务态）。"""
    scope.require(project_id)
    return conn.execute("""
        UPDATE deploy_order SET updated_at = updated_at
        WHERE scope = ? AND id = ? AND status = 'approved'
          AND julianday(expires_at) > julianday(?)
          AND NOT EXISTS (
              SELECT 1 FROM deploy_run
              WHERE deploy_run.scope = deploy_order.scope AND deploy_run.order_id = deploy_order.id
          )
    """, (project_id, order_id, stamp)).rowcount == 1


#: 终态保留清理的**有效终态**口径（设计 §7.4）见下方 SQL 内注释；
#: 运行终态闭集与 `deploy_executor._TERMINAL_RUN_STATES` 同语义（不 import 执行器，避免依赖倒挂）。
_TERMINAL_RUN_STATES = ("succeeded", "failed", "interrupted")


def delete_terminal_older_than(
    conn: sqlite3.Connection, cutoff: str, *, batch_size: int = 500,
) -> int:
    """保留清理（设计 §7.4）：删除超过保留期的**有效终态**部署需求单，返回行数。

    时间基准是 ``updated_at``（最后一次状态变化），通过订单/运行外键
    ``ON DELETE CASCADE`` 级联带走目标快照、运行、日志与健康行（``db.connect``
    已设 ``PRAGMA foreign_keys=ON``）。三类"永不删"：

    - 非终态且未过期（pending/approved 还有效）——删了等于替人做决定；
    - 已批准但还没有任何运行——它还能被执行，删掉会把可执行单悄悄作废；
    - 仍有 ``queued``/``running`` 运行——部署正在路上，删了会留下半截状态。

    分批删除避免 WAL 下大 DELETE 长锁阻塞读（与 ``approvals.delete_terminal_older_than``
    同款模式）；**本函数不接 Scope**——保留清理是系统级运维动作，无用户范围。
    """
    run_terminal = ",".join("?" for _ in _TERMINAL_RUN_STATES)
    sql = f"""
        DELETE FROM deploy_order WHERE id IN (
            SELECT o.id FROM deploy_order AS o
            WHERE julianday(o.updated_at) < julianday(?)
            AND (
                o.status IN ('rejected', 'cancelled', 'expired')
                OR (o.status IN ('pending_approval', 'approved')
                    AND julianday(o.expires_at) IS NOT NULL
                    AND julianday(o.expires_at) < julianday(?))
                OR (o.status = 'approved' AND EXISTS (
                    SELECT 1 FROM deploy_run AS r
                    WHERE r.order_id = o.id AND r.status IN ({run_terminal})
                ))
            )
            AND NOT EXISTS (
                SELECT 1 FROM deploy_run AS r2
                WHERE r2.order_id = o.id AND r2.status IN ('queued', 'running')
            )
            LIMIT ?
        )
    """
    total = 0
    while True:
        with db.transaction(conn):
            cursor = conn.execute(
                sql, (cutoff, cutoff, *_TERMINAL_RUN_STATES, batch_size),
            )
            deleted = cursor.rowcount
        total += deleted
        if deleted < batch_size:
            break
    return total
