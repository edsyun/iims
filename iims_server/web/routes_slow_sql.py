# iims_server/web/routes_slow_sql.py
"""慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细。

RBAC：所有路由走 ``VIEW_REPORTS`` 能力校验。
CSRF：HTML 页面路由走 ``check_csrf``（有 cookie 会话）；
      JSON API 不走（无 cookie 会话，GET 请求无 CSRF 风险）。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, Response

from .. import rbac
from ..dao import projects as projects_dao
from ..dao import instances as instances_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render
from iims.core.slow_sql_view import build_slow_sql_view

__all__ = ["router"]

router = APIRouter()

#: 项目作用域页面用得上
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

#: 趋势查询的"够旧"下界（秒）。**只有无状态 GET 才需要**：
#: 详情/汇总页不知道"当前轮"是哪个 ``run_id``，刚跑完一轮就刷新会把本轮自己当成上轮。
#: 1 小时是经验值——足够躲开"刷新即看"，又不至于误排除日常调度（每天一轮远超 1 小时）。
#: 报告路径（``executor.collect_trend_for_report``）**不传**这个值：它手里有精确的
#: ``run_id``，靠 ``exclude_run_id`` 排除即可，用时间猜会误伤 1 小时内的相邻两轮。
_TREND_MIN_AGE_SECONDS = 3600


@router.get("/projects/{project_id}/slow-sql", dependencies=_REQUIRE_VIEW)
def slow_sql_page(
    request: Request,
    project_id: str,
    instance: str | None = Query(None, description="按实例 uuid 过滤（留空 = 全部）"),
    range_: str = Query("30d", alias="range", description="7d / 30d / all"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """项目级汇总页面（支持「实例」与「时间范围」两个筛选器）。"""
    from ..dao.slow_sql_history import (
        list_by_instance,
        list_by_project,
        trend_for_digest,
    )

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 侧栏/筛选器的实例清单：**必须显式传**，模板的 `{% for inst in instances %}`
    # 对未定义变量会静默渲染成空（Jinja2 不报错），下拉里只剩"全部"。
    instances = instances_dao.list_for_project(scope, conn, project_id)

    # 时间范围 → since。`all` 用一个早于任何数据的时刻（DAO 的 since=None 会退回 30 天，
    # 那不是"全部"）。取值按**闭集**判断，绝不把用户输入拼进查询。
    range_value = range_ if range_ in ("7d", "30d", "all") else "30d"
    if range_value == "all":
        since = "1970-01-01T00:00:00"
    else:
        days = 7 if range_value == "7d" else 30
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")

    # 选了实例就走**单实例**查询：跨实例折叠会把"某实例的累计"与别的实例混在一起，
    # 再按最慢那条挑实例名，出来的行既不是整项目的也不是该实例的。
    selected_instance = None
    if instance:
        try:
            uuid.UUID(instance)
        except ValueError:
            selected_instance = None  # 非法 uuid ⇒ 忽略该筛选，不 500
        else:
            selected_instance = instance

    if selected_instance:
        data = list_by_instance(scope, project_id, selected_instance, since=since, conn=conn)
    else:
        data = list_by_project(scope, project_id, since=since, conn=conn)

    # 趋势：键是 sql_digest。无状态 GET 不知道本轮 run_id，靠时间下限躲开"刷新即看"。
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        item_instance = item.get("instance_id")
        if not digest or not item_instance or digest in trend_map:
            continue
        found = trend_for_digest(
            scope,
            digest,
            project_id,
            item_instance,
            min_age_seconds=_TREND_MIN_AGE_SECONDS,
            conn=conn,
        )
        if found:
            trend_map[digest] = found

    view = build_slow_sql_view(
        [_view_input(i) for i in data["items"]], trend_map
    )
    return render(
        request,
        "slow_sql.html",
        project=project,
        projects=projects,
        data=data,
        view=view,
        instances=instances,
        selected_instance=selected_instance,
        range_value=range_value,
    )


def _view_input(item: dict):
    """``list_by_project`` 的一行 → ``build_slow_sql_view`` 读的对象。

    ``slow_sql_view`` 读属性：``sql_template / schema / count / avg_ms / max_ms /
    rows_examined / rows_sent / first_seen / last_seen / instance_id / instance_name``。
    这里逐字段显式映射（含 ``window_*`` 优先），**不改 ``slow_sql_view`` 去迁就 DAO 命名**。

    ``count`` / ``rows_examined`` / ``rows_sent`` 三个都必须优先取 ``window_*``：
    它们是 DAO 算好的**窗口内增量**（不是跨轮相加，也不该退回单轮原值）。
    合并列渲染的是"扫描 / 返回"，若扫描取窗口值、返回取单轮，同一格会混两种口径。

    ``digest`` 是**趋势查表键**（完整 SQL），``sql_template`` 是**展示文本**
    （DAO 已截断到 200 字）。两者必须分开传：拿截断文本去查按完整 SQL 建的
    趋势表会恒查不到，长 SQL 的「首次出现」会永远不消失。
    """
    from types import SimpleNamespace

    digest = item.get("sql_digest") or ""
    sql_template = item.get("sql_template") or digest
    return SimpleNamespace(
        sql_template=sql_template,
        sql_full=digest or sql_template,
        digest=digest,
        schema=item.get("schema_name") or "",
        count=item.get("window_count", item.get("count", 0)),
        avg_ms=item.get("avg_ms", 0.0),
        max_ms=item.get("max_ms", 0.0),
        rows_examined=item.get("window_rows_examined", item.get("rows_examined", 0)),
        rows_sent=item.get("window_rows_sent", item.get("rows_sent", 0)),
        first_seen=item.get("first_seen"),
        last_seen=item.get("last_seen"),
        instance_id=item.get("instance_id"),
        instance_name=item.get("instance_name", ""),
    )


@router.get("/projects/{project_id}/slow-sql.json", dependencies=_REQUIRE_VIEW)
def slow_sql_json(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """项目级汇总 JSON API。"""
    from ..dao.slow_sql_history import list_by_project

    return list_by_project(
        scope, project_id, since=since, page=page, page_size=page_size, conn=conn
    )


@router.get("/projects/{project_id}/slow-sql/report", dependencies=_REQUIRE_VIEW)
def slow_sql_special_report(
    request: Request,
    project_id: str,
    range_: str = Query("30d", alias="range", description="7d / 30d / all"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """导出项目级慢 SQL 专项报告（自包含 HTML，可离线打开 / 转发）。

    **注册顺序承重**：本路由必须排在 ``/slow-sql/{instance_id}`` 之前，
    否则 ``report`` 会被当成实例 UUID 吞掉并落到 404。
    """
    from ..dao.slow_sql_history import list_by_project
    from ..reporter.slow_sql_special import render_special_report

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 与汇总页同一套闭集判断；绝不把用户输入拼进 SQL（DAO 只接 since 时间戳）
    range_value = range_ if range_ in ("7d", "30d", "all") else "30d"
    if range_value == "all":
        since, label = "1970-01-01T00:00:00", "全部"
    else:
        days = 7 if range_value == "7d" else 30
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        label = f"最近 {days} 天"

    # 导出要全量：先取 total 再按 total 取一页，避免 JSON API 的 page_size<=200 限制
    head = list_by_project(scope, project_id, since=since, page=1, page_size=1, conn=conn)
    total = head["total"]
    items = head["items"] if total <= 1 else list_by_project(
        scope, project_id, since=since, page=1, page_size=total, conn=conn
    )["items"]

    html = render_special_report(
        project_name=project.name,
        project_slug=project.slug,
        items=items,
        range_label=label,
    )
    filename = f"slow-sql-{project.slug}-{datetime.now():%Y%m%d}.html"
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_page(
    request: Request,
    project_id: str,
    instance_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """单实例历史明细页面。"""
    from ..dao.slow_sql_history import list_by_instance, trend_for_digest

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 验证 instance_id 是合法的 uuid（与 db_instance.id 同型）
    try:
        uuid.UUID(instance_id)
    except ValueError:
        return render(request, "404.html", status=404)

    # 获取实例列表（用于侧边栏选择器）
    instances = instances_dao.list_for_project(scope, conn, project_id)

    data = list_by_instance(scope, project_id, instance_id, conn=conn)

    # 单实例趋势：键是 sql_template
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        if not digest or digest in trend_map:
            continue
        found = trend_for_digest(
            scope,
            digest,
            project_id,
            instance_id,
            min_age_seconds=_TREND_MIN_AGE_SECONDS,
            conn=conn,
        )
        if found:
            trend_map[digest] = found

    view = build_slow_sql_view(
        [_view_input(i) for i in data["items"]], trend_map
    )
    return render(
        request,
        "slow_sql_detail.html",
        project=project,
        projects=projects,
        instances=instances,
        selected_instance_id=instance_id,
        data=data,
        view=view,
    )


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}.json", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_json(
    project_id: str,
    instance_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """单实例历史明细 JSON API。"""
    from ..dao.slow_sql_history import list_by_instance

    # 验证 instance_id 是合法的 uuid（与 db_instance.id 同型）
    try:
        uuid.UUID(instance_id)
    except ValueError:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="instance_id 必须是合法的 uuid")

    return list_by_instance(
        project_id, instance_id, since=since, page=page, page_size=page_size, conn=conn
    )
