# iims_server/dao/log_api_daily.py
"""`log_api_daily`（迁移 0032）的读写：接口调用分析夜间跑批的聚合结果表。

scope 约定与其它 DAO 同款：项目作用域查询 **scope 第一参数、无默认值**（漏传即
TypeError，tests/test_server_memberships.py 自动扫描本模块）。

写入口只有一个 :func:`replace_day`（**先删后写、单事务**）：夜间跑批与手动补算
都走它，同一天重跑绝不产生重复行（幂等的承重点）。`api = ''` 的"未记录路径"组
照存——它是数据质量事实，页面要拿它做汇总提示，不许在写入口悄悄丢掉。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any, Mapping, Sequence

from .. import db
from ..models import now_text
from .scope import Scope

__all__ = ["replace_day", "list_day", "latest_day", "available_days"]


def replace_day(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    gen_day: int,
    *,
    instance_id: str,
    rows: Sequence[Mapping[str, Any]],
    now: datetime | None = None,
) -> int:
    """覆盖式写入一天的聚合行，返回写入行数。

    单事务内先删后插：删除范围带 `instance_id`——一个项目将来接多个 Doris 实例时，
    补算其中一个实例不碰其它实例当天的行。
    """
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM log_api_daily WHERE scope=? AND gen_day=? AND instance_id=?",
            (project_id, int(gen_day), instance_id),
        )
        for row in rows:
            conn.execute(
                "INSERT INTO log_api_daily(scope, gen_day, instance_id, source, api,"
                " call_cnt, avg_ms, p95_ms, err_cnt, failure_cnt, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    int(gen_day),
                    instance_id,
                    str(row.get("source") or ""),
                    str(row.get("api") or ""),
                    int(row.get("call_cnt") or 0),
                    row.get("avg_ms"),
                    row.get("p95_ms"),
                    int(row.get("err_cnt") or 0),
                    int(row.get("failure_cnt") or 0),
                    ts,
                ),
            )
    return len(rows)


def list_day(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    gen_day: int,
) -> list[sqlite3.Row]:
    """某一天的聚合行（按调用量倒序）。当前每项目只跑批第一个已启用实例，
    直接返回全部行；页面侧再做服务筛选 / 排序 / Top N 切片。"""
    scope.require(project_id)
    return list(
        conn.execute(
            "SELECT * FROM log_api_daily WHERE scope=? AND gen_day=?"
            " ORDER BY call_cnt DESC, api ASC, source ASC",
            (project_id, int(gen_day)),
        ).fetchall()
    )


def latest_day(scope: Scope, conn: sqlite3.Connection, project_id: str) -> int | None:
    """最近一个有聚合数据的日期；没有任何数据返回 None（页面走"未聚合"文案）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT MAX(gen_day) AS d FROM log_api_daily WHERE scope=?", (project_id,)
    ).fetchone()
    return int(row["d"]) if row is not None and row["d"] else None


def available_days(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, limit: int = 35
) -> list[int]:
    """有聚合数据的日期清单（倒序，日期下拉用）。保留期 90 天，回看上限 35 天
    与日志页同口径（parse_gen_day 的夹紧区间）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT DISTINCT gen_day FROM log_api_daily WHERE scope=?"
        " ORDER BY gen_day DESC LIMIT ?",
        (project_id, int(limit)),
    ).fetchall()
    return [int(row["gen_day"]) for row in rows]
