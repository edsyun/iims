# iims_server/web/routes_table_stats.py
"""数据库表空间一览（项目级，只读）：最近一轮巡检的表记录数与存储空间明细。

## 数据链路与口径（docs/designs/2026-11-19-db-table-stats-design.md §10）

```
巡检执行器（S3）→ item_result（kind='db'，detail_json.table_stats 随轮落库）
  → 本页只读 SQLite：latest_completed 取最近完成轮次 → db_models 还原助手还原明细
```

- **首屏零真库**：只读 SQLite（与慢 SQL 汇总页 / 接口调用分析同款硬约束），
  绝不连任何 MySQL / Doris——表统计是**巡检时一并采集的快照**，本页不做实时查询；
  采集口径（范围 / TopN / 三态）单源在 `core/db_checkers._collect_table_stats`。
- **与日报同源同口径**：日报「表空间明细」区与本页共用 `TableStatEntry` 数据、
  `db_models` 还原助手与 `core/table_stats_format` 值→文本格式化（谁都不许另写一份）；
  明细只存 TopN（`DB_TABLE_STATS_TOP_N`），余量给条数不给明细（与日报折叠块同款）。
- **只读两段**（页面 + JSON），无写操作段；读 `VIEW_REPORTS`（viewer 不断链）。
- 无完成轮次 / 最近一轮没有 db 行 → 中文空态，不显示 0（"拿不到"不冒充）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from iims_server.core.config import DB_TABLE_STATS_TOP_N
from iims_server.core.db_models import (
    KIND_LABELS,
    table_stats_from_detail,
    table_stats_total_from_detail,
)
from iims_server.core.table_stats_format import format_mb, format_table_rows

from .. import rbac
from ..dao import inspection_runs as runs_dao
from ..dao import item_results as results_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 项目作用域页面统一能力（与 routes_logs / routes_slow_sql 一致：viewer 也不断链）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]


def _not_found(request: Request):
    """统一 404（与 routes_logs / routes_ngx 同款：真正把 HTTP 状态也置成 404）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _instance_payload(row: sqlite3.Row) -> dict[str, Any]:
    """一行 db `item_result` → 展示载荷（投影掉 instance detail 里的密文位）。

    `detail_json` 由 `db_models.table_stats_from_detail` 守卫还原（坏形状 → 空明细），
    汇总行 `metrics["表统计"]` 原样展示（采集侧生成的文案，含「明细不可得：原因」时
    页面如实出声——分区不静默消失的口径与日报一致）。
    """
    detail = json.loads(row["detail_json"] or "{}")
    metrics = detail.get("metrics") if isinstance(detail, dict) else None
    summary = metrics.get("表统计") if isinstance(metrics, dict) else None
    tables = table_stats_from_detail(detail.get("table_stats") if isinstance(detail, dict) else None)
    total = table_stats_total_from_detail(
        detail.get("table_stats_total") if isinstance(detail, dict) else None
    )
    # 实例类型在 detail["instance"]["kind"]（item_result.kind 是**行类别** 'db'，
    # 不是实例类型）；detail 缺 instance 时回退行类别，不猜
    instance = detail.get("instance") if isinstance(detail, dict) else None
    kind = instance.get("kind", row["kind"]) if isinstance(instance, dict) else row["kind"]
    return {
        "name": row["name"],
        "system": row["system"],
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "verdict": row["verdict"],
        "summary": summary,
        "total": total,
        # TopN 余量：明细只存前 N 张（采集侧截断），余下均为更小的表——给条数不给明细
        "rest": max(total - len(tables), 0) if total is not None else 0,
        "has_free": any(entry.data_free_bytes is not None for entry in tables),
        "tables": [
            {
                "name": entry.table_name,
                "rows_text": format_table_rows(entry.table_rows),
                "data_mb": format_mb(entry.data_bytes),
                "index_mb": format_mb(entry.index_bytes),
                "total_mb": format_mb(
                    (entry.data_bytes + entry.index_bytes)
                    if entry.data_bytes is not None and entry.index_bytes is not None
                    else None
                ),
                "free_mb": format_mb(entry.data_free_bytes),
            }
            for entry in tables
        ],
    }


def _payload(scope: Scope, slug: str, conn: sqlite3.Connection) -> dict[str, Any]:
    """装配页面 / JSON 共用的载荷（首屏零真库：只有 SQLite 查询）。"""
    run = runs_dao.latest_completed(scope, slug, conn=conn)
    if run is None:
        return {
            "state": "no_run",
            "reason": "本项目还没有完成的巡检轮次——到「数据库巡检」跑一轮后，"
                      "这里会显示最近一轮的表记录数与存储空间统计。",
            "run_id": None,
            "collected_at": None,
            "instances": [],
        }
    rows = [
        row
        for row in results_dao.list_for_run(run["id"], conn=conn)
        if row["kind"] == "db"
    ]
    if not rows:
        return {
            "state": "no_db_rows",
            "reason": "最近一轮巡检没有数据库检查结果（可能只配置了应用巡检项）。",
            "run_id": run["id"],
            "collected_at": run["finished_at"] or run["started_at"],
            "instances": [],
        }
    return {
        "state": "ok",
        "reason": "",
        "run_id": run["id"],
        # 采集时刻兜底链与 slow_sql_history 同款：finished_at → started_at
        "collected_at": run["finished_at"] or run["started_at"],
        "instances": [_instance_payload(row) for row in rows],
    }


# ---------------------------------------------------------------- 页面


@router.get("/projects/{project_id}/table-stats", dependencies=_REQUIRE_VIEW)
def table_stats_page(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """表空间一览页面（只读最近一轮巡检快照，不触发任何真库查询）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    payload = _payload(scope, project.slug, conn)
    return render(
        request,
        "table_stats.html",
        project=project,
        payload=payload,
        # TopN 口径脚注从常量取值，不在模板里写死数字
        top_n=DB_TABLE_STATS_TOP_N,
        base_path=f"/projects/{project.slug}/table-stats",
    )


# ---------------------------------------------------------------- JSON


@router.get("/projects/{project_id}/table-stats.json", dependencies=_REQUIRE_VIEW)
def table_stats_json(
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """页面同款载荷的 JSON 通道（契约与页面逐键一致；错误也走统一形状）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return JSONResponse(
            {"error": {"code": "not_found", "message": "项目不存在或无权访问"}},
            status_code=404,
        )
    return JSONResponse(_payload(scope, project.slug, conn))
