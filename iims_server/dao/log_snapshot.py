# iims_server/dao/log_snapshot.py
"""`log_error_snapshot` 表 DAO（2026-11-13，log-monitor 提示词 §3.1）。

日志错误快照的写入与读取：

- `archive_log_errors()`：把本轮 `item_result.detail_json["log_errors"]` 写入快照表；
- `latest_for_day()`：某项目某天的**每实例最新一条**快照（首屏快照通道用）；
- `daily_series()`：按天聚合的错误趋势（KPI 与空态提示用）。

## 约定

- **NULL = 不可得，0 = 确实是 0**。读取层原样返回 `None`，不做 `or 0` 之类的
  "顺手兜底"——那正是"拿不到冒充 0"的入口（AGENTS §4.3）。
- **幂等**：同一 `(run_id, instance_uuid, gen_day)` 重复归档走
  `INSERT ... ON CONFLICT DO UPDATE`，不产生重复行（归档线程理论上单次，
  但"重跑上一轮"等运维动作会让同一 run 再进一次）。
- `reason_json` 存已归一化模板（UUID→`<UUID>`、数字→`<N>`），**不存原始正文**；
  读取时直接 `json.loads`，形状与实时通道 `log.reasons` 的行一致（口径单源的另一半）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..dao.scope import Scope

__all__ = [
    "archive_log_errors",
    "latest_for_day",
    "daily_series",
]

#: 逐条插入的列清单（与迁移 0026 的表结构一一对应）。
_UPSERT_SQL = """
INSERT INTO log_error_snapshot(
    run_id, project_slug, instance_uuid, gen_day, tenant_id,
    total_count, error_count, warn_count, error_rate, affected_apps,
    reason_json, collected_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(run_id, instance_uuid, gen_day) DO UPDATE SET
    tenant_id     = excluded.tenant_id,
    total_count   = excluded.total_count,
    error_count   = excluded.error_count,
    warn_count    = excluded.warn_count,
    error_rate    = excluded.error_rate,
    affected_apps = excluded.affected_apps,
    reason_json   = excluded.reason_json,
    collected_at  = excluded.collected_at
"""


def archive_log_errors(
    run_id: int,
    project_slug: str,
    conn: sqlite3.Connection,
) -> int:
    """把指定轮次的日志错误快照写入 `log_error_snapshot`，返回写入条数。

    与 `slow_sql_history.archive_entries` 同一模式：从 `item_result` 的
    `kind='db'` 行提取 `detail_json["log_errors"]`，逐条 upsert。不修改
    `item_result`；调用方（归档线程）负责 try/except——这里失败会抛，
    让 warning 记到日志里，而不是静默吞掉。
    """
    from . import item_results as results_dao

    run_row = conn.execute(
        "SELECT finished_at, started_at FROM inspection_run WHERE id = ?", (run_id,)
    ).fetchone()
    # 与慢 SQL 归档同款纵深防御：finished_at 可能缺（成功但没写结束时刻），
    # 退 started_at，再退 now——collected_at 是 NOT NULL，撞约束 = 整条归档蒸发。
    collected_at = None
    if run_row is not None:
        collected_at = run_row["finished_at"] or run_row["started_at"]
    if not collected_at:
        collected_at = datetime.now().isoformat(timespec="seconds")

    rows = results_dao.list_for_run(run_id, conn=conn)
    count = 0
    for row in rows:
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        if not instance_id:
            continue
        for entry in detail.get("log_errors") or []:
            conn.execute(
                _UPSERT_SQL,
                (
                    run_id,
                    project_slug,
                    instance_id,
                    str(entry.get("gen_day") or ""),
                    int(entry.get("tenant_id") or 0),
                    entry.get("total_count"),
                    entry.get("error_count"),
                    entry.get("warn_count"),
                    entry.get("error_rate"),
                    entry.get("affected_apps"),
                    json.dumps(entry.get("reasons") or [], ensure_ascii=False),
                    collected_at,
                ),
            )
            count += 1
    return count


def _as_int_or_none(value: Any) -> int | None:
    """宽容取整；NULL/空/坏值一律回 None——「不可得」不许被兜成 0。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    """行 → 视图字典。计数字段保持三态（None 或 int），reason_json 解成列表。"""
    reasons: list[dict[str, Any]] = []
    try:
        raw = json.loads(row["reason_json"] or "[]")
        if isinstance(raw, list):
            reasons = [item for item in raw if isinstance(item, dict)]
    except (TypeError, ValueError):
        reasons = []  # 坏 JSON 按"没采到原因"处理，不让整条快照作废
    return {
        "gen_day": str(row["gen_day"] or ""),
        "instance_id": str(row["instance_uuid"] or ""),
        "tenant_id": _as_int_or_none(row["tenant_id"]),
        "total_count": _as_int_or_none(row["total_count"]),
        "error_count": _as_int_or_none(row["error_count"]),
        "warn_count": _as_int_or_none(row["warn_count"]),
        "error_rate": row["error_rate"],
        "affected_apps": _as_int_or_none(row["affected_apps"]),
        "reasons": reasons,
        "collected_at": str(row["collected_at"] or ""),
        "run_id": int(row["run_id"]),
    }


def latest_for_day(
    scope: Scope,
    project_slug: str,
    gen_day: str,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """某项目某天、每个 Doris 实例**最新一轮**的快照行（首屏快照通道用）。

    同一天可能有多轮巡检；页面只关心"最新一眼看到的数"，所以按实例取 `MAX(id)`。
    `scope.require()` 先行：越权项目直接 403，与其它 DAO 同一道防线。
    """
    scope.require(project_slug)
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
        conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT * FROM log_error_snapshot
            WHERE project_slug = ? AND gen_day = ?
              AND id IN (
                SELECT MAX(id) FROM log_error_snapshot
                WHERE project_slug = ? AND gen_day = ?
                GROUP BY instance_uuid
              )
            ORDER BY instance_uuid
            """,
            (project_slug, str(gen_day), project_slug, str(gen_day)),
        ).fetchall()
        return [_row_to_dict(row) for row in rows]
    finally:
        if close:
            conn.close()


def daily_series(
    scope: Scope,
    project_slug: str,
    *,
    days: int = 7,
    to_day: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """按天聚合的错误趋势（最近 `days` 天，含 `to_day`，新日期在前）。

    每天 = 该日各实例**最新一轮**快照的求和。某实例当天计数字段为 NULL 时，
    `SUM` 跳过它（部分可得 > 全部不可得）；**全部**实例都取不到的那天，聚合值
    为 NULL——同样按三态返回，不冒充 0。

    `error_rate` 用聚合后的和**重算**（而不是对各行的 rate 求平均）：
    分母大的行权重大，才与实时通道"同一天"的口径可比。
    """
    scope.require(project_slug)
    from iims_server.core import log_view

    day_int = _as_int_or_none(to_day) or log_view.today_gen_day()
    from_day = (
        datetime.strptime(str(day_int), "%Y%m%d").date()
        - timedelta(days=max(0, int(days) - 1))
    ).strftime("%Y%m%d")

    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
        conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT gen_day,
                   SUM(total_count)   AS total_sum,
                   SUM(error_count)   AS error_sum,
                   SUM(warn_count)    AS warn_sum,
                   SUM(affected_apps) AS apps_sum,
                   MAX(collected_at)  AS collected_at,
                   COUNT(*)           AS instances
            FROM log_error_snapshot
            WHERE project_slug = ? AND gen_day >= ? AND gen_day <= ?
              AND id IN (
                SELECT MAX(id) FROM log_error_snapshot
                WHERE project_slug = ? AND gen_day >= ? AND gen_day <= ?
                GROUP BY gen_day, instance_uuid
              )
            GROUP BY gen_day
            ORDER BY gen_day DESC
            """,
            (
                project_slug, str(from_day), str(day_int),
                project_slug, str(from_day), str(day_int),
            ),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            total = _as_int_or_none(row["total_sum"])
            error = _as_int_or_none(row["error_sum"])
            out.append(
                {
                    "gen_day": str(row["gen_day"]),
                    "total_count": total,
                    "error_count": error,
                    "warn_count": _as_int_or_none(row["warn_sum"]),
                    "affected_apps": _as_int_or_none(row["apps_sum"]),
                    # 口径单源：日错误率与页面实时通道共用 log_view.error_rate
                    # （0 总数 / 不可得 → None，页面显示「—」而不是 0%）。
                    "error_rate": log_view.error_rate(error, total),
                    "instances": int(row["instances"] or 0),
                    "collected_at": str(row["collected_at"] or ""),
                }
            )
        return out
    finally:
        if close:
            conn.close()
