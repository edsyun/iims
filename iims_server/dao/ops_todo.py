# iims_server/dao/ops_todo.py
"""运维待办 DAO（迁移 0029，2026-11-13 设计）：巡检 fail 对象自动生成工作项，
人工认领 / 关闭闭环。

状态机：``pending → acknowledged → resolved → archived``（只向前流转；同对象关闭或
归档后再 fail = 新一轮问题，插入**新** pending 行，历史行保留）。同对象**至多一行未结**
由部分唯一索引 ``idx_ops_todo_open`` 承重（并发兜底，代码只做"查了没有"的快路径）。

`sync_from_run` 是 executor 挂钩的批量封装（收集本轮 fail 清单 → 逐键 upsert），
与纯 SQL 函数同居一文件：逻辑很薄（一个循环 + 两个分支），独立模块是仪式感。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from iims_server.core.db_models import DbInspectionReport

from .. import db
from ..models import now_text
from . import audit as audit_dao
from .scope import Scope

_logger = logging.getLogger(__name__)

__all__ = [
    "SOURCE_KIND_LABELS",
    "TODO_STATUSES",
    "archive_batch",
    "claim",
    "counts",
    "counts_across",
    "get",
    "list_open",
    "list_open_across",
    "list_same_key",
    "list_todos",
    "resolve",
    "sync_from_run",
]

#: 来源分型的中文标签（列表页「来源」列唯一来源）。
SOURCE_KIND_LABELS: dict[str, str] = {
    "http_target": "HTTP 目标",
    "db_instance": "数据库实例",
    "flink_link": "Flink 链路",
    "rocketmq_cluster": "RocketMQ 集群",
    "k8s_cluster": "K8s 集群",
}

#: 状态闭集合（与 `alert_records` 同款四态；CHECK 约束已在表上）。
TODO_STATUSES: tuple[str, ...] = ("pending", "acknowledged", "resolved", "archived")


# ---------- 自动生成（executor 挂钩） -----------------------------------------------


def sync_from_run(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    *,
    http_checks=None,
    db_report: DbInspectionReport | None = None,
    flink_results=None,
    rocketmq_results=None,
    k8s_results=None,
    now: datetime | None = None,
) -> tuple[int, list[dict]]:
    """把本轮各分区的 fail / ok 对象 reconcile 成待办（增量设计 §2/§4）。

    返回 ``(fail 总数, 新插行清单)``——`created_rows` 是通知候选（dict 含
    ``id / source_kind / kind_label / source_key / detail / notified_at``）。

    各分区对象标识与 verdict 判定（executor.py 的既有口径，这里不造第二份）：
    HTTP=`target.name` + `TargetCheck.verdict`；DB=`instance.name` + `DbCheck.verdict`；
    Flink/RocketMQ/K8s=链路名/集群名 + `check.verdict`。host **不进**（采集失败不计入
    整轮 verdict，单向降级——与整轮口径一致，设计 §3）。每键独立事务：一行失败不该
    丢掉其余行；异常向上抛给 executor 的挂钩兜底（照 timeseries 的调用侧分工）。
    """
    scope.require(project_id)
    fail_items: list[tuple[str, str, str]] = []
    ok_items: list[tuple[str, str]] = []
    for check in getattr(http_checks, "checks", None) or []:
        verdict = getattr(check, "verdict", None)
        messages = getattr(check, "messages", None) or []
        if verdict == "fail":
            fail_items.append((
                "http_target", check.target.name,
                str(messages[0]) if messages else "",
            ))
        elif verdict == "ok":
            ok_items.append(("http_target", check.target.name))
    for check in getattr(db_report, "checks", None) or []:
        verdict = getattr(check, "verdict", None)
        messages = getattr(check, "messages", None) or []
        if verdict == "fail":
            fail_items.append((
                "db_instance", check.instance.name,
                str(messages[0]) if messages else "",
            ))
        elif verdict == "ok":
            ok_items.append(("db_instance", check.instance.name))
    for link_name, check, _raw in flink_results or []:
        verdict = getattr(check, "verdict", None)
        if verdict == "fail":
            fail_items.append(("flink_link", str(link_name), ""))
        elif verdict == "ok":
            ok_items.append(("flink_link", str(link_name)))
    for cluster_name, check, _raw in rocketmq_results or []:
        verdict = getattr(check, "verdict", None)
        if verdict == "fail":
            fail_items.append(("rocketmq_cluster", str(cluster_name), ""))
        elif verdict == "ok":
            ok_items.append(("rocketmq_cluster", str(cluster_name)))
    for cluster_name, check, _raw in k8s_results or []:
        verdict = getattr(check, "verdict", None)
        if verdict == "fail":
            fail_items.append(("k8s_cluster", str(cluster_name), ""))
        elif verdict == "ok":
            ok_items.append(("k8s_cluster", str(cluster_name)))

    created_rows: list[dict] = []
    for kind, key, detail in fail_items:
        row = _upsert_one(
            scope, conn, project_id, kind, key, detail, run_id=run_id, now=now
        )
        if row is not None:
            created_rows.append(row)
    for kind, key in ok_items:
        _auto_close_one(scope, conn, project_id, kind, key, run_id=run_id, now=now)
    return len(fail_items), created_rows


def _upsert_one(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    kind: str,
    key: str,
    detail: str,
    *,
    run_id: int,
    now: datetime | None,
) -> dict | None:
    """同键未结行 → 只更新 detail/last_*（认领人不动，返回 None 不通知）；
    无 → 插新 pending 行（返回行 dict 作通知候选，含**继承来的** notified_at）。

    并发兜底是部分唯一索引：两个 worker 同刻插同键时后者 IntegrityError 上抛
    （executor 挂钩捕获整批记日志——单 worker + 全局并发 1 下不会发生，纵深而已）。

    生成审计（`ops_todo_generated`，定时轮次例外口径：user/ip 空 + scheduled 标记）
    写在事务**外**（`audit_dao.record` 自带事务不可嵌套），失败只记日志——审计缺失
    不回滚已生成的待办。
    """
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        open_row = conn.execute(
            "SELECT id FROM ops_todo"
            " WHERE project_id = ? AND source_kind = ? AND source_key = ?"
            " AND status NOT IN ('resolved', 'archived')",
            (project_id, kind, key),
        ).fetchone()
        if open_row is not None:
            conn.execute(
                "UPDATE ops_todo SET detail = ?, last_run_id = ?, last_seen_at = ?,"
                " updated_at = ? WHERE id = ?",
                (detail, run_id, ts, ts, open_row["id"]),
            )
            return None
        # 继承同键上一行（任意状态，最新优先）的 notified_at：跨行抑制的依据
        # （增量设计 §3.1——flappy 的 fail→ok→fail 只响一次）。
        prior = conn.execute(
            "SELECT notified_at FROM ops_todo"
            " WHERE project_id = ? AND source_kind = ? AND source_key = ?"
            " ORDER BY updated_at DESC, id DESC LIMIT 1",
            (project_id, kind, key),
        ).fetchone()
        inherited_notified_at = prior["notified_at"] if prior is not None else ""
        cursor = conn.execute(
            "INSERT INTO ops_todo (project_id, source_kind, source_key, title, detail,"
            " status, first_run_id, last_run_id, first_seen_at, last_seen_at,"
            " created_at, updated_at, notified_at)"
            " VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?)",
            (project_id, kind, key, f"{key} 巡检异常", detail,
             run_id, run_id, ts, ts, ts, ts, inherited_notified_at),
        )
        todo_id = cursor.lastrowid
    try:
        audit_dao.record(
            conn,
            action="ops_todo_generated",
            object_type="ops_todo",
            object_id=str(todo_id),
            project_id=project_id,
            detail={"todo_id": todo_id, "run_id": run_id,
                    "source_kind": kind, "source_key": key, "scheduled": True},
        )
    except Exception:  # noqa: BLE001 —— 审计失败不影响已生成的待办
        _logger.exception("ops_todo_generated 审计写入失败（todo=%s）", todo_id)
    return {
        "id": todo_id,
        "source_kind": kind,
        "kind_label": SOURCE_KIND_LABELS.get(kind, kind),
        "source_key": key,
        "detail": detail,
        "notified_at": inherited_notified_at,
    }


def _auto_close_one(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    kind: str,
    key: str,
    *,
    run_id: int,
    now: datetime | None,
) -> bool:
    """本轮 ok → 同键未结行自动关闭（增量设计 §2）。已 resolved / archived / 无行 → False。

    `resolved_by` 留空 = 系统动作（页面可辨识）；`resolve_note` 固定文案。
    审计（`ops_todo_auto_closed`）同 `_upsert_one`：事务外 + 失败只记日志。
    """
    scope.require(project_id)
    ts = now_text(now)
    todo_id: int | None = None
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE ops_todo SET status = 'resolved', resolved_by = '',"
            " resolved_at = ?, resolve_note = '巡检已恢复', updated_at = ?"
            " WHERE project_id = ? AND source_kind = ? AND source_key = ?"
            " AND status NOT IN ('resolved', 'archived')",
            (ts, ts, project_id, kind, key),
        )
        if cursor.rowcount > 0:
            row = conn.execute(
                "SELECT id FROM ops_todo"
                " WHERE project_id = ? AND source_kind = ? AND source_key = ?"
                " AND status = 'resolved' ORDER BY id DESC LIMIT 1",
                (project_id, kind, key),
            ).fetchone()
            todo_id = row["id"] if row is not None else None
    if todo_id is None:
        return False
    try:
        audit_dao.record(
            conn,
            action="ops_todo_auto_closed",
            object_type="ops_todo",
            object_id=str(todo_id),
            project_id=project_id,
            detail={"todo_id": todo_id, "run_id": run_id, "scheduled": True},
        )
    except Exception:  # noqa: BLE001 —— 审计失败不影响已关闭的待办
        _logger.exception("ops_todo_auto_closed 审计写入失败（todo=%s）", todo_id)
    return True


# ---------- 状态流转（人工闭环） ----------------------------------------------------


def get(scope: Scope, conn: sqlite3.Connection, project_id: str, todo_id: int):
    """单条待办；不存在 / 不属于该项目返回 None（越权 404 口径由路由处理）。"""
    scope.require(project_id)
    return conn.execute(
        "SELECT * FROM ops_todo WHERE id = ? AND project_id = ?",
        (todo_id, project_id),
    ).fetchone()


def list_same_key(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    source_kind: str,
    source_key: str,
    exclude_id: int | None = None,
    limit: int = 5,
) -> list[sqlite3.Row]:
    """同键待办历史（AI 解读上下文用，`ai_advisor` 消费；最新更新在前）。

    resolved 行的 ``resolve_note``（人工处置说明）是「这个问题当时怎么处理的」的
    直接语料——SQL 形态与 `_upsert_one` 的同键查询同源，不另造第二份口径。
    """
    scope.require(project_id)
    sql = (
        "SELECT * FROM ops_todo"
        " WHERE project_id = ? AND source_kind = ? AND source_key = ?"
    )
    params: list[object] = [project_id, source_kind, source_key]
    if exclude_id is not None:
        sql += " AND id != ?"
        params.append(exclude_id)
    sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
    params.append(limit)
    return list(conn.execute(sql, params).fetchall())


def list_todos(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    include_archived: bool = False,
) -> tuple[list[sqlite3.Row], int]:
    """分页列表；`status=None` = 全部（闭集合校验由路由层做）。
    默认排除已归档（`include_archived=False`）。最新更新在前。"""
    scope.require(project_id)
    where = "WHERE project_id = ?"
    params: list[object] = [project_id]
    if status is not None:
        where += " AND status = ?"
        params.append(status)
    elif not include_archived:
        where += " AND status != 'archived'"
    total = conn.execute(
        f"SELECT COUNT(*) AS c FROM ops_todo {where}", params
    ).fetchone()["c"]
    rows = conn.execute(
        f"SELECT * FROM ops_todo {where}"
        " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, page_size, (max(1, page) - 1) * page_size],
    ).fetchall()
    return list(rows), total


def counts(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, int]:
    """四档计数（页面顶部计数条，含已归档）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT status, COUNT(*) AS c FROM ops_todo WHERE project_id = ? GROUP BY status",
        (project_id,),
    ).fetchall()
    base = {status: 0 for status in TODO_STATUSES}
    for row in rows:
        base[row["status"]] = row["c"]
    return base


def claim(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    todo_id: int,
    *,
    user_id: str,
    now: datetime | None = None,
) -> bool:
    """pending → acknowledged；行不在 pending（已被认领/关闭）时 no-op 返回 False。"""
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE ops_todo SET status = 'acknowledged', claimed_by = ?, claimed_at = ?,"
            " updated_at = ?"
            " WHERE id = ? AND project_id = ? AND status = 'pending'",
            (user_id, ts, ts, todo_id, project_id),
        )
    return cursor.rowcount > 0


def resolve(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    todo_id: int,
    *,
    user_id: str,
    note: str = "",
    now: datetime | None = None,
) -> bool:
    """pending/acknowledged → resolved（附处置说明）；已 resolved / archived 时 no-op 返回 False。"""
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE ops_todo SET status = 'resolved', resolved_by = ?, resolved_at = ?,"
            " resolve_note = ?, updated_at = ?"
            " WHERE id = ? AND project_id = ? AND status NOT IN ('resolved', 'archived')",
            (user_id, ts, note, ts, todo_id, project_id),
        )
    return cursor.rowcount > 0


def archive_batch(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    todo_ids: list[int],
    *,
    now: datetime | None = None,
) -> int:
    """批量归档（任意未归档状态 → archived），返回**实际**变更行数。

    去重 + 一事务内一条 UPDATE；`project_id` 与 `status != 'archived'` 都在 WHERE 里——
    越界 id / 重复勾选 / 已归档行一律不计入 updated，页面 flash 只报真实变更数。
    """
    scope.require(project_id)
    ids = list(dict.fromkeys(todo_ids))
    if not ids:
        return 0
    ts = now_text(now)
    placeholders = ",".join("?" for _ in ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE ops_todo SET status = 'archived', updated_at = ?"
            f" WHERE id IN ({placeholders}) AND project_id = ?"
            " AND status != 'archived'",
            (ts, *ids, project_id),
        )
    return cursor.rowcount


# ---------- 首页门户聚合（2026-11-21，只读） ---------------------------------------


def list_open(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    limit: int = 5,
) -> list[sqlite3.Row]:
    """单项目未结待办（pending + acknowledged），最新更新在前。

    与 `list_todos` 的差异：那个按 status **等值**过滤（页面三档筛选），这里的
    "未结"是一个**否定**条件（``status NOT IN ('resolved','archived')``）——门户默认
    项目工作区只关心还没关掉的事。
    """
    scope.require(project_id)
    return list(
        conn.execute(
            "SELECT * FROM ops_todo"
            " WHERE project_id = ? AND status NOT IN ('resolved','archived')"
            " ORDER BY updated_at DESC, id DESC LIMIT ?",
            (project_id, limit),
        ).fetchall()
    )


def list_open_across(
    scope: Scope,
    conn: sqlite3.Connection,
    *,
    limit: int = 8,
) -> list[sqlite3.Row]:
    """跨可见项目的未结待办（门户首页聚合，最新更新在前）。

    受限 scope 用 ``IN (…)`` 过滤；**不受限（超管）时不加 WHERE**——超管 scope
    没有 id 列表可拼，逐项目循环反而把一条查询放大成 N 条。空集合 scope 回空
    （"什么都看不到"是合法语义）。
    """
    where = "status NOT IN ('resolved','archived')"
    params: list[object] = []
    ids = scope.visible_ids()
    if ids is not None:
        if not ids:
            return []
        where += f" AND project_id IN ({','.join('?' for _ in ids)})"
        params.extend(sorted(ids))
    params.append(limit)
    return list(
        conn.execute(
            f"SELECT * FROM ops_todo WHERE {where}"
            " ORDER BY updated_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    )


def counts_across(scope: Scope, conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    """跨可见项目的未结计数：``{project_id: {pending: n, acknowledged: n}}``。

    平铺模式的项目卡直接按 slug 取数，一条 GROUP BY 出全部口径。
    """
    where = "status NOT IN ('resolved','archived')"
    params: list[object] = []
    ids = scope.visible_ids()
    if ids is not None:
        if not ids:
            return {}
        where += f" AND project_id IN ({','.join('?' for _ in ids)})"
        params.extend(sorted(ids))
    rows = conn.execute(
        f"SELECT project_id, status, COUNT(*) AS c FROM ops_todo"
        f" WHERE {where} GROUP BY project_id, status",
        params,
    ).fetchall()
    out: dict[str, dict[str, int]] = {}
    for row in rows:
        buckets = out.setdefault(row["project_id"], {"pending": 0, "acknowledged": 0})
        buckets[row["status"]] = row["c"]
    return out
