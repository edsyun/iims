# iims_server/dao/metric_timeseries.py
"""时序指标 DAO：`metric_timeseries` 表的读写入口。

存储每次巡检采集的指标数据（慢 SQL、数据库资源、主机资源），用于趋势分析。
数据保留策略：90 天（由 B4 清理任务执行）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from .. import db
from ..models import now_text
from .scope import Scope

__all__ = [
    "MetricTimeseries",
    "create_records",
    "query_trend",
    "cleanup_old_data",
]


@dataclass(frozen=True)
class MetricTimeseries:
    """一条时序指标记录（`metric_timeseries` 表一行）。"""

    id: int
    project_id: str
    scope: str  # 'host' | 'db_instance'
    scope_id: str
    metric_name: str
    metric_value: float
    collected_at: str
    created_at: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "MetricTimeseries":
        return cls(
            id=row["id"],
            project_id=row["project_id"],
            scope=row["scope"],
            scope_id=row["scope_id"],
            metric_name=row["metric_name"],
            metric_value=float(row["metric_value"]),
            collected_at=row["collected_at"],
            created_at=row["created_at"],
        )


def create_records(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    records: list[dict[str, Any]],
    *,
    collected_at: datetime | None = None,
) -> int:
    """批量写入时序指标记录。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        records: 指标列表，每项包含 scope/scope_id/metric_name/metric_value。
        collected_at: 采集时间（默认当前时间）。

    Returns:
        写入的记录数。
    """
    scope.require(project_id)
    if not records:
        return 0

    ts = now_text(collected_at)
    rows = [
        (
            project_id,
            r["scope"],
            r["scope_id"],
            r["metric_name"],
            float(r["metric_value"]),
            ts,
            ts,
        )
        for r in records
        if r.get("metric_value") is not None
    ]

    if not rows:
        return 0

    with db.transaction(conn):
        conn.executemany(
            """INSERT INTO metric_timeseries
               (project_id, scope, scope_id, metric_name, metric_value, collected_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            rows,
        )
    return len(rows)


@dataclass(frozen=True)
class TrendDataPoint:
    """趋势图数据点。"""

    timestamp: str
    value: float


@dataclass(frozen=True)
class TrendAggregation:
    """趋势图聚合统计。"""

    avg: float
    max: float
    min: float


def query_trend(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    scope_type: str,
    scope_id: str,
    metric_names: list[str],
    start_date: str,
    end_date: str,
    granularity: str = "raw",
) -> dict[str, list[TrendDataPoint]]:
    """查询趋势数据。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        scope_type: 范围类型（'host' | 'db_instance'）。
        scope_id: 范围标识（主机 IP 或实例 ID）。
        metric_names: 指标名列表（支持多指标查询）。
        start_date: 开始日期（ISO8601，如 '2026-10-28'）。
        end_date: 结束日期（ISO8601，如 '2026-11-04'）。
        granularity: 粒度（'raw' | 'daily' | 'weekly'）。

    Returns:
        按指标名分组的时间序列数据。
    """
    scope.require(project_id)

    if granularity == "raw":
        # 原始数据：直接查询
        placeholders = ",".join("?" for _ in metric_names)
        rows = conn.execute(
            f"""SELECT metric_name, collected_at, metric_value
                FROM metric_timeseries
                WHERE project_id = ? AND scope = ? AND scope_id = ?
                      AND metric_name IN ({placeholders})
                      AND collected_at >= ? AND collected_at < ?
                ORDER BY collected_at ASC""",
            (project_id, scope_type, scope_id, *metric_names, start_date, end_date),
        ).fetchall()

        result: dict[str, list[TrendDataPoint]] = {name: [] for name in metric_names}
        for row in rows:
            result[row["metric_name"]].append(
                TrendDataPoint(timestamp=row["collected_at"], value=row["metric_value"])
            )
        return result

    # 聚合查询：按天或按周
    if granularity == "daily":
        group_expr = "date(collected_at)"
    elif granularity == "weekly":
        group_expr = "strftime('%Y-W%W', collected_at)"
    else:
        raise ValueError(f"不支持的粒度：{granularity}")

    placeholders = ",".join("?" for _ in metric_names)
    rows = conn.execute(
        f"""SELECT metric_name, {group_expr} as period, AVG(metric_value) as avg_value
            FROM metric_timeseries
            WHERE project_id = ? AND scope = ? AND scope_id = ?
                  AND metric_name IN ({placeholders})
                  AND collected_at >= ? AND collected_at < ?
            GROUP BY metric_name, period
            ORDER BY period ASC""",
        (project_id, scope_type, scope_id, *metric_names, start_date, end_date),
    ).fetchall()

    result = {name: [] for name in metric_names}
    for row in rows:
        result[row["metric_name"]].append(
            TrendDataPoint(timestamp=row["period"], value=row["avg_value"])
        )
    return result


def query_trend_aggregation(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    scope_type: str,
    scope_id: str,
    metric_names: list[str],
    start_date: str,
    end_date: str,
) -> dict[str, TrendAggregation]:
    """查询趋势聚合统计（avg/max/min）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        scope_type: 范围类型（'host' | 'db_instance'）。
        scope_id: 范围标识。
        metric_names: 指标名列表。
        start_date: 开始日期。
        end_date: 结束日期。

    Returns:
        按指标名分组的聚合统计。
    """
    scope.require(project_id)
    placeholders = ",".join("?" for _ in metric_names)
    rows = conn.execute(
        f"""SELECT metric_name,
                   AVG(metric_value) as avg_value,
                   MAX(metric_value) as max_value,
                   MIN(metric_value) as min_value
            FROM metric_timeseries
            WHERE project_id = ? AND scope = ? AND scope_id = ?
                  AND metric_name IN ({placeholders})
                  AND collected_at >= ? AND collected_at < ?
            GROUP BY metric_name""",
        (project_id, scope_type, scope_id, *metric_names, start_date, end_date),
    ).fetchall()

    return {
        row["metric_name"]: TrendAggregation(
            avg=row["avg_value"],
            max=row["max_value"],
            min=row["min_value"],
        )
        for row in rows
    }


def cleanup_old_data(
    conn: sqlite3.Connection,
    *,
    retention_days: int = 90,
    batch_size: int = 1000,
) -> int:
    """清理过期数据（按批次删除，避免长锁）。

    Args:
        conn: 数据库连接。
        retention_days: 保留天数。
        batch_size: 每批删除行数。

    Returns:
        删除的总行数。
    """
    cutoff = now_text(datetime.now() - timedelta(days=retention_days))
    total_deleted = 0

    while True:
        with db.transaction(conn):
            cursor = conn.execute(
                """DELETE FROM metric_timeseries
                   WHERE id IN (
                       SELECT id FROM metric_timeseries
                       WHERE collected_at < ?
                       LIMIT ?
                   )""",
                (cutoff, batch_size),
            )
            deleted = cursor.rowcount
        total_deleted += deleted
        if deleted == 0:
            break

    return total_deleted
