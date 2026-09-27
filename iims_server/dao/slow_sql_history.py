# iims_server/dao/slow_sql_history.py
"""`slow_sql_history` 表 DAO（S+）：慢 SQL 历史归档与查询。

职责：
- `archive_entries()`：将指定轮次的慢 SQL 明细写入 `slow_sql_history`
- `list_by_project()`：项目级汇总（合并近期 + 远期）
- `list_by_instance()`：单实例历史明细（分页）

近期/远期合并策略：
- 近期（30 天内）：从 `item_result.detail_json` 实时提取
- 远期（30 天前）：从 `slow_sql_history` 表查询
- 两者合并去重（按 `run_id + sql_digest`），按 `max_ms` 降序
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

__all__ = [
    "archive_entries",
    "list_by_project",
    "list_by_instance",
    "trend_for_digest",
]


def archive_entries(
    run_id: int,
    project_slug: str,
    conn: sqlite3.Connection,
) -> None:
    """将指定轮次的慢 SQL 明细写入 `slow_sql_history`。

    从 `item_result` 的 `kind='db'` 行中提取 `detail_json['slow_queries']`，
    逐条写入 `slow_sql_history`。不修改 `item_result`。

    Args:
        run_id: 轮次 ID。
        project_slug: 项目 slug。
        conn: SQLite 连接（已设置 `row_factory = sqlite3.Row`）。
    """
    from ..dao import item_results as results_dao

    # 从 inspection_run 获取 finished_at（item_result 没有这个列）
    run_row = conn.execute(
        "SELECT finished_at FROM inspection_run WHERE id = ?", (run_id,)
    ).fetchone()
    collected_at = run_row["finished_at"] if run_row else datetime.now().isoformat()

    rows = results_dao.list_for_run(run_id, conn=conn)
    for row in rows:
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        if not instance_id:
            continue
        for entry in (detail.get("slow_queries") or []):
            sql_template_raw = entry.get("sql_template", "")
            # sql_digest: 完整归一化 SQL（不做截断）
            sql_digest = sql_template_raw
            # sql_template: ≤200 字符截断版（用于列表展示）
            sql_template = (
                sql_template_raw[:199] + "\u2026"
                if len(sql_template_raw) > 200
                else sql_template_raw
            )
            conn.execute(
                "INSERT INTO slow_sql_history("
                "run_id, project_id, instance_id, "
                "sql_digest, sql_template, schema_name, "
                "count, avg_ms, max_ms, rows_examined, rows_sent, "
                "first_seen, last_seen, collected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    project_slug,
                    instance_id,
                    sql_digest,
                    sql_template,
                    entry.get("schema", ""),
                    entry.get("count", 0),
                    entry.get("avg_ms", 0.0),
                    entry.get("max_ms", 0.0),
                    entry.get("rows_examined", 0),
                    entry.get("rows_sent", 0),
                    entry.get("first_seen"),
                    entry.get("last_seen"),
                    collected_at,
                ),
            )


def list_by_project(
    project_id: str,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """项目级汇总：所有实例的慢 SQL 按最慢耗时排序。

    合并近期（`item_result.detail_json`）和远期（`slow_sql_history`）数据，
    按 `run_id + sql_digest` 去重，取最大 `max_ms` 作为排序依据。

    Args:
        project_id: 项目 ID（slug）。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 近期：从 item_result.detail_json 提取
        recent = _recent_entries(project_id, cutoff, conn)

        # 远期：从 slow_sql_history 表查询
        archived = _archived_entries(project_id, cutoff, conn)

        # 合并去重（按 run_id + sql_digest），按 max_ms 降序，
        # 然后按 sql_digest 聚合成汇总行（同一条 SQL 跨轮次折叠）
        merged = _aggregate_by_digest(_merge_and_sort(recent, archived))
        total = len(merged)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": merged[start:end],
        }
    finally:
        if close:
            conn.close()


def list_by_instance(
    project_id: str,
    instance_id: str,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """单实例历史明细：该实例历次巡检的慢 SQL 记录（分页）。

    优先从 ``slow_sql_history`` 表查询；如果历史表为空（刚上线、归档未完成），
    回退到从 ``item_result.detail_json`` 实时提取。

    Args:
        project_id: 项目 ID（slug）。
        instance_id: 数据库实例 ID（uuid 字符串）。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 优先查历史表
        archived = _archived_entries_for_instance(
            project_id, instance_id, cutoff, conn
        )

        # 如果历史表为空（刚上线），回退到 item_result
        if not archived:
            recent = _recent_entries_for_instance(
                project_id, instance_id, cutoff, conn
            )
            items = sorted(
                recent, key=lambda e: float(e.get("max_ms") or 0), reverse=True
            )
        else:
            items = sorted(archived, key=lambda e: e["collected_at"], reverse=True)

        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items[start:end],
        }
    finally:
        if close:
            conn.close()


# ---------- 内部辅助函数 ----------


def _recent_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `item_result.detail_json` 提取近期慢 SQL（30 天内）。"""
    from ..dao import item_results as results_dao

    runs = conn.execute(
        "SELECT id, finished_at FROM inspection_run WHERE project_slug = ? AND finished_at >= ? ORDER BY finished_at DESC",
        (project_id, cutoff),
    ).fetchall()

    entries: list[dict[str, Any]] = []
    for run_row in runs:
        run_id = run_row["id"]
        collected_at = run_row["finished_at"]
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            instance = detail.get("instance") or {}
            for entry in (detail.get("slow_queries") or []):
                entries.append({
                    "run_id": run_id,
                    "instance_id": instance.get("id"),
                    "instance_name": (instance.get("name") or ""),
                    "sql_digest": entry.get("sql_template", ""),
                    "sql_template": (
                        entry.get("sql_template", "")[:199] + "\u2026"
                        if len(entry.get("sql_template", "")) > 200
                        else entry.get("sql_template", "")
                    ),
                    "schema_name": entry.get("schema", ""),
                    "count": entry.get("count", 0),
                    "avg_ms": entry.get("avg_ms", 0.0),
                    "max_ms": entry.get("max_ms", 0.0),
                    "rows_examined": entry.get("rows_examined", 0),
                    "rows_sent": entry.get("rows_sent", 0),
                    "first_seen": entry.get("first_seen"),
                    "last_seen": entry.get("last_seen"),
                    "collected_at": collected_at,
                })
    return entries


def _archived_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询远期数据，补 ``instance_name``。"""
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND collected_at >= ? "
        "ORDER BY collected_at DESC",
        (project_id, cutoff),
    ).fetchall()
    entries = [dict(r) for r in rows]
    # 历史表没有存 instance_name，按 instance_id 一次性回填（一次查询，O(实例数)）
    _backfill_instance_name(entries, conn)
    return entries


def _archived_entries_for_instance(
    project_id: str, instance_id: int, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询指定实例的远期数据。"""
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND instance_id = ? AND collected_at >= ? "
        "ORDER BY collected_at DESC",
        (project_id, instance_id, cutoff),
    ).fetchall()
    return [dict(r) for r in rows]


def _recent_entries_for_instance(
    project_id: str, instance_id: int, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `item_result.detail_json` 提取指定实例的近期慢 SQL。"""
    from ..dao import item_results as results_dao

    runs = conn.execute(
        "SELECT id, finished_at FROM inspection_run WHERE project_slug = ? AND finished_at >= ? ORDER BY finished_at DESC",
        (project_id, cutoff),
    ).fetchall()

    entries: list[dict[str, Any]] = []
    for run_row in runs:
        run_id = run_row["id"]
        collected_at = run_row["finished_at"]
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            instance = detail.get("instance") or {}
            if instance.get("id") != instance_id:
                continue
            for entry in (detail.get("slow_queries") or []):
                entries.append({
                    "run_id": run_id,
                    "instance_id": instance_id,
                    "sql_digest": entry.get("sql_template", ""),
                    "sql_template": (
                        entry.get("sql_template", "")[:199] + "\u2026"
                        if len(entry.get("sql_template", "")) > 200
                        else entry.get("sql_template", "")
                    ),
                    "schema_name": entry.get("schema", ""),
                    "count": entry.get("count", 0),
                    "avg_ms": entry.get("avg_ms", 0.0),
                    "max_ms": entry.get("max_ms", 0.0),
                    "rows_examined": entry.get("rows_examined", 0),
                    "rows_sent": entry.get("rows_sent", 0),
                    "first_seen": entry.get("first_seen"),
                    "last_seen": entry.get("last_seen"),
                    "collected_at": collected_at,
                })
    return entries


def _merge_and_sort(
    recent: list[dict[str, Any]], archived: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """合并近期和远期数据，按 `run_id + sql_digest` 去重，按 `max_ms` 降序。"""
    # 去重：key = (run_id, sql_digest)，保留 max_ms 最大的那条
    seen: dict[tuple[int | None, str], dict[str, Any]] = {}
    for entry in archived + recent:
        key = (entry.get("run_id"), entry.get("sql_digest"))
        if key not in seen or float(entry.get("max_ms") or 0) > float(
            seen[key].get("max_ms") or 0
        ):
            seen[key] = entry
    return sorted(
        seen.values(),
        key=lambda e: float(e.get("max_ms") or 0),
        reverse=True,
    )


def _backfill_instance_name(
    entries: list[dict[str, Any]], conn: sqlite3.Connection
) -> None:
    """按 ``instance_id`` 一次性回填 ``instance_name``（历史表本身不存）。"""
    ids = {e.get("instance_id") for e in entries if e.get("instance_id")}
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, name FROM db_instance WHERE id IN ({placeholders})",
        list(ids),
    ).fetchall()
    name_by_id = {r["id"]: r["name"] for r in rows}
    for e in entries:
        iid = e.get("instance_id")
        if iid and not e.get("instance_name"):
            e["instance_name"] = name_by_id.get(iid, "")


def _aggregate_by_digest(
    entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """按 ``sql_digest`` 聚合成汇总行（跨轮次折叠）。

    口径：
    - ``max_ms`` 取 **MAX**（最慢一次，排序依据）；
    - ``total_count`` / ``total_rows_examined`` 取 **SUM**（窗口内累计）；
    - ``avg_ms`` 取**出现次数加权**的平均（各轮 avg_ms 是各自窗口均值，直接平均失真）；
    - ``instance_name`` / ``instance_id`` 取**最慢那条**所属的实例（汇总行只能挂一个）。
    """
    grouped: dict[str, dict[str, Any]] = {}
    weights: dict[str, float] = {}
    for entry in entries:
        digest = entry.get("sql_digest") or ""
        if not digest:
            continue
        row = grouped.get(digest)
        if row is None:
            grouped[digest] = {
                **entry,
                "total_count": int(entry.get("count") or 0),
                "total_rows_examined": int(entry.get("rows_examined") or 0),
            }
            weights[digest] = float(entry.get("count") or 1)
            continue
        weight = float(entry.get("count") or 1)
        total_weight = weights[digest] + weight
        row["avg_ms"] = (
            row["avg_ms"] * weights[digest]
            + float(entry.get("avg_ms") or 0.0) * weight
        ) / total_weight
        weights[digest] = total_weight
        row["total_count"] += int(entry.get("count") or 0)
        row["total_rows_examined"] += int(entry.get("rows_examined") or 0)
        if float(entry.get("max_ms") or 0) > float(row.get("max_ms") or 0):
            row.update({
                "max_ms": entry.get("max_ms"),
                "sql_template": entry.get("sql_template"),
                "instance_id": entry.get("instance_id"),
                "instance_name": entry.get("instance_name"),
                "collected_at": entry.get("collected_at"),
            })
    return sorted(
        grouped.values(),
        key=lambda e: float(e.get("max_ms") or 0),
        reverse=True,
    )


def trend_for_digest(
    sql_digest: str,
    project_id: str,
    instance_id: str,
    *,
    exclude_run_id: int | None = None,
    days: int = 30,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    """指定 digest 在指定实例上的**上一轮** ``max_ms``。

    取窗口内**最近一次不等于 ``exclude_run_id``** 的那条记录（``collected_at`` 倒序）。
    查不到 → ``None``（调用方降级为「首次出现」，绝不报错）。

    Args:
        sql_digest: 已归一的 SQL 模板（= ``slow_sql_history.sql_digest``）。
        project_id: 项目 slug。
        instance_id: 实例 uuid 字符串。
        exclude_run_id: 要排除的轮次（就是"本轮"），避免自己跟自己比。
        days: 回看天数。
        conn: SQLite 连接。
    """
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    params: list[Any] = [project_id, instance_id, sql_digest, cutoff]
    sql = (
        "SELECT max_ms, collected_at FROM slow_sql_history "
        "WHERE project_id = ? AND instance_id = ? AND sql_digest = ? "
        "AND collected_at >= ?"
    )
    if exclude_run_id is not None:
        sql += " AND run_id != ?"
        params.append(exclude_run_id)
    sql += " ORDER BY collected_at DESC LIMIT 1"

    try:
        row = conn.execute(sql, tuple(params)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "prev_max_ms": float(row["max_ms"] or 0.0),
        "prev_collected_at": row["collected_at"],
    }
