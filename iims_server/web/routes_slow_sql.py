# iims_server/web/routes_slow_sql.py
"""慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细。

RBAC：所有路由走 ``VIEW_REPORTS`` 能力校验。
CSRF：HTML 页面路由走 ``check_csrf``（有 cookie 会话）；
      JSON API 不走（无 cookie 会话，GET 请求无 CSRF 风险）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from .. import paths, rbac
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


@router.get("/projects/{project_id}/slow-sql", dependencies=_REQUIRE_VIEW)
def slow_sql_page(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """项目级汇总页面。"""
    from ..dao.slow_sql_history import list_by_project, trend_for_digest

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    data = list_by_project(project_id, conn=conn)

    # 项目级汇总的趋势：键是 sql_template（汇总行已按 digest 跨实例折叠，
    # 所以"这条 SQL 模板的上轮最慢"正是这里要的语义）。
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        instance_id = item.get("instance_id")
        if not digest or not instance_id or digest in trend_map:
            continue
        found = trend_for_digest(digest, project_id, instance_id, conn=conn)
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
    )


def _view_input(item: dict):
    """``list_by_project`` 的一行 → ``build_slow_sql_view`` 读的对象。

    ``slow_sql_view`` 读属性：``sql_template / schema / count / avg_ms / max_ms /
    rows_examined / rows_sent / first_seen / last_seen / instance_id / instance_name``。
    这里逐字段显式映射（含 ``total_*`` 优先），**不改 ``slow_sql_view`` 去迁就 DAO 命名**。
    """
    from types import SimpleNamespace

    return SimpleNamespace(
        sql_template=item.get("sql_digest") or item.get("sql_template") or "",
        schema=item.get("schema_name") or "",
        count=item.get("total_count", item.get("count", 0)),
        avg_ms=item.get("avg_ms", 0.0),
        max_ms=item.get("max_ms", 0.0),
        rows_examined=item.get("total_rows_examined", item.get("rows_examined", 0)),
        rows_sent=item.get("rows_sent", 0),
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
        project_id, since=since, page=page, page_size=page_size, conn=conn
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
    import uuid
    try:
        uuid.UUID(instance_id)
    except ValueError:
        return render(request, "404.html", status=404)

    # 获取实例列表（用于侧边栏选择器）
    instances = instances_dao.list_for_project(scope, conn, project_id)

    data = list_by_instance(project_id, instance_id, conn=conn)

    # 单实例趋势：键是 sql_template
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        if not digest or digest in trend_map:
            continue
        found = trend_for_digest(
            digest, project_id, instance_id, conn=conn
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
    import uuid
    try:
        uuid.UUID(instance_id)
    except ValueError:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="instance_id 必须是合法的 uuid")

    return list_by_instance(
        project_id, instance_id, since=since, page=page, page_size=page_size, conn=conn
    )
