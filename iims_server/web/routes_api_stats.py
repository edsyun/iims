# iims_server/web/routes_api_stats.py
"""接口调用分析看板（项目级）：每日接口调用排名（频次 / 平均响应时间 / P95 / 失败信号）。

## 数据链路（docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md，生产已验证口径）

```
Doris demo_db.log_record 的 Call API 行
  → 夜间 03:10 跑批（scheduler cron `api-call-stats-tick` → api_call_stats.run_daily）
  → SQLite log_api_daily（迁移 0032，dao.replace_day 先删后写幂等）
  → 本页**只读聚合表**——首屏零 Doris 查询（单 worker 红线，比 ngx 的 live 参数更彻底）；
    「手动补算」是唯一的实时 Doris 查询入口（EDIT_PROJECT + CSRF + 审计）。
```

## 口径（页面脚注是契约，测试逐字钉住）

- 仅统计 Call API 日志行（服务间调用与对外接口）；排名只排有路径接口，空路径组
  （业务侧 LogAspect 未记录路径，占 40%+）不进排名、只在汇总提示；
- p95 为近似分位（percentile_approx）；
- 两类失败信号互补不合并：错误次数 = 响应码非 ok；调用失败次数 = Call API failure 模板行；
- 路由「页面 / 写操作」两段（本页无独立 JSON 段：数据都在 SQLite，页面即数据）。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from iims_server.core import log_view

from .. import api_call_stats, rbac
from ..dao import log_api_daily as log_api_daily_dao
from ..dao import projects as projects_dao
from ..dao import audit as audit_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验，viewer 也不断链）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛（手动补算）。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()

#: 排序键闭集（查询串受限枚举，坏值回落默认档 P95；下拉按此顺序渲染）。
_SORT_KEYS = ("p95", "avg_ms", "cnt")
#: Top N 闭集。
_TOP_VALUES = (20, 50, 100)

_SORT_LABELS = {"p95": "按 P95 耗时", "avg_ms": "按平均耗时", "cnt": "按调用次数"}


def _not_found(request: Request):
    """统一 404（与 routes_ngx 同款：真正把 HTTP 状态也置成 404）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _can_edit(request: Request) -> bool:
    caps = getattr(request.state, "capabilities", None) or set()
    return rbac.Capability.EDIT_PROJECT.value in caps


def _gen_day_to_iso(gen_day: int) -> str:
    d = date(gen_day // 10000, gen_day % 10000 // 100, gen_day % 100)
    return d.isoformat()


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET）——只读 SQLite 聚合表
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/api-stats", dependencies=_REQUIRE_VIEW)
def api_stats_page(
    request: Request,
    project_id: str,
    day: str = Query("", description="YYYY-MM-DD（留空 = 最近一个已聚合日）"),
    source: str = Query("", description="服务筛选（留空 = 全部服务）"),
    sort: str = Query("p95", description="p95=按 P95 耗时（默认）/ avg_ms=按平均耗时 / cnt=按调用次数"),
    top: int = Query(20, description="Top N（20/50/100）"),
    flash: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    # 日期：显式给参走 parse_gen_day 夹紧（手改 URL 只碰一个分区口径）；留空回退
    # 最近一个已聚合日（验收口径：默认最近一个已聚合日），完全没有数据才用今天。
    days = log_api_daily_dao.available_days(scope, conn, project.slug)
    if day:
        gen_day = log_view.parse_gen_day(day)
    else:
        gen_day = days[0] if days else log_view.parse_gen_day(None)
    if sort not in _SORT_KEYS:
        sort = "p95"
    if top not in _TOP_VALUES:
        top = 20

    rows = [dict(row) for row in log_api_daily_dao.list_day(scope, conn, project.slug, gen_day)]
    summary = api_call_stats.day_summary(rows) if rows else None
    ranked = api_call_stats.rank_rows(rows, source=source, sort=sort, top=top)
    state = projects_dao.api_daily_state_view(scope, conn, project.slug)

    return render(
        request,
        "api_stats.html",
        project=project,
        flash=flash,
        base_path=f"/projects/{project.slug}/api-stats",
        day_options=log_view.date_options(selected=_gen_day_to_iso(gen_day)),
        day_value=_gen_day_to_iso(gen_day),
        selected_source=source,
        source_options=api_call_stats.day_sources(rows),
        sort=sort,
        sort_labels=_SORT_LABELS,
        top=top,
        top_values=_TOP_VALUES,
        summary=summary,
        rows=ranked,
        row_count=len(rows),
        has_data=bool(rows),
        state=state,
        can_edit=_can_edit(request),
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——手动补算（唯一的实时 Doris 查询入口）
# ---------------------------------------------------------------------------

@router.post("/projects/{project_id}/api-stats/recompute", dependencies=_REQUIRE_EDIT)
def api_stats_recompute(
    request: Request,
    project_id: str,
    day: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """手动补算一天（覆盖式重写，幂等）。实时查 Doris 两条白名单聚合 → 先删后写。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    gen_day = log_view.parse_gen_day(day or None)
    try:
        written, reason = api_call_stats.collect_and_store(
            scope, conn, project.slug, gen_day=gen_day
        )
    except Exception as exc:  # noqa: BLE001 —— 补算失败折成中文 flash，绝不 500
        _logger.exception("项目 %s 手动补算 %s 失败", project.slug, gen_day)
        written, reason = 0, f"补算执行失败：{exc}"
    if reason:
        flash = f"{gen_day} 补算未完成：{reason}"
    else:
        flash = f"{gen_day} 补算完成：{written} 行聚合结果"
    # 审计统一直调 + 字面量 action（tests/test_server_audit_labels.py 守卫）。
    audit_dao.record(
        conn,
        user_id=user.id,
        ip=deps.client_ip(request),
        action="recompute_api_stats",
        project_id=project_id,
        object_type="log_api_daily",
        object_id=str(gen_day),
        detail={"gen_day": gen_day, "rows": written},
    )
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{project_id}/api-stats?day={_gen_day_to_iso(gen_day)}"
            f"&flash={quote(flash)}",
        ),
        status_code=303,
    )
