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
    from ..dao.slow_sql_history import list_by_project

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    data = list_by_project(project_id, conn=conn)
    return render(
        request,
        "slow_sql.html",
        project=project,
        projects=projects,
        data=data,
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
    from ..dao.slow_sql_history import list_by_instance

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
    return render(
        request,
        "slow_sql_detail.html",
        project=project,
        projects=projects,
        instances=instances,
        selected_instance_id=instance_id,
        data=data,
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
