# iims_server/web/routes_ops_todo.py
"""运维待办页面路由（迁移 0029，2026-11-13 设计）：巡检 fail 对象自动生成的工作项，
在这里认领 / 关闭闭环。

模式与 `routes_alert_pages` 同构（列表 + 行内状态操作 + 审计 + 303 flash），
差异点：**没有详情页**（列表行内已含全部字段，设计 §3）；关闭仍需逐件写处置说明，
但**归档**是批量清理动作（不改变闭环记录），走全选 + 批量提交。
"""

from __future__ import annotations

import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from .. import rbac
from ..dao import audit as audit_dao
from ..dao import ops_todo as todos_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]

router = APIRouter()

_PAGE_SIZE = 20

#: 状态筛选闭集合（`all` = 不限）；来源 kind 的中文标签在 DAO（SOURCE_KIND_LABELS）。
_STATUS_FILTERS = {"all", *todos_dao.TODO_STATUSES}

_STATUS_LABELS = {
    "pending": "未处理",
    "acknowledged": "已确认",
    "resolved": "已处理",
    "archived": "已归档",
}


def _load_project(scope: Scope, conn: sqlite3.Connection, project_id: str):
    """按 slug 找项目（`list_visible` 只给得到可见项目——越权 404 口径同告警页）。"""
    projects = projects_dao.list_visible(scope, conn=conn)
    return next((p for p in projects if p.slug == project_id), None)


def _not_found(request: Request):
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _back(request: Request, project_id: str, *, flash: str, status: str) -> RedirectResponse:
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{quote(project_id)}/todos"
            f"?flash={quote(flash)}&status={quote(status)}",
        ),
        status_code=303,
    )


@router.get("/projects/{project_id}/todos", dependencies=_REQUIRE_VIEW)
def todos_page(
    request: Request,
    project_id: str,
    status: str = Query("all"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    flash: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
    capabilities: frozenset = Depends(deps.get_capabilities),
) -> Any:
    """运维待办列表（``VIEW_REPORTS``）：计数条 + 筛选 + 分页 + 行内操作。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        return _not_found(request)
    if status not in _STATUS_FILTERS:
        status = "all"  # 闭集合外值回落默认（不 422：手改 URL 照常渲染）

    rows, total = todos_dao.list_todos(
        scope, conn, project_id,
        status=None if status == "all" else status, page=page, page_size=page_size,
    )
    return render(
        request,
        "todos.html",
        project=project,
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        status=status,
        status_labels=_STATUS_LABELS,
        kind_labels=todos_dao.SOURCE_KIND_LABELS,
        counts=todos_dao.counts(scope, conn, project_id),
        flash=flash,
        can_manage=rbac.Capability.RUN_INSPECTION in capabilities,
    )


@router.post(
    "/projects/{project_id}/todos/{todo_id}/claim", dependencies=_REQUIRE_RUN
)
def claim_todo(
    request: Request,
    project_id: str,
    todo_id: int,
    status: str = Query("all"),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """认领待办（``pending → acknowledged``，``RUN_INSPECTION``）。

    行不在 pending（已被认领 / 已关闭）时 DAO 返回 no-op：页面 flash「状态已变化」
    **不报错**——待办是多人协作队列，双开页面点按钮是常态，409/500 都是噪音。
    """
    project = _load_project(scope, conn, project_id)
    if not project:
        return _not_found(request)

    deps.check_csrf(request, csrf_token)
    ok = todos_dao.claim(scope, conn, project_id, todo_id, user_id=user.id)
    if ok:
        audit_dao.record(
            conn,
            action="claim_ops_todo",
            user_id=user.id,
            object_type="ops_todo",
            object_id=str(todo_id),
            project_id=project_id,
            detail={"todo_id": todo_id},
            ip=deps.client_ip(request),
        )
        flash = "已认领待办"
    else:
        flash = "待办状态已变化（可能已被他人处理），列表已刷新"
    return _back(request, project_id, flash=flash, status=status)


@router.post(
    "/projects/{project_id}/todos/{todo_id}/resolve", dependencies=_REQUIRE_RUN
)
def resolve_todo(
    request: Request,
    project_id: str,
    todo_id: int,
    resolve_note: str = Form(""),
    status: str = Query("all"),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """关闭待办（``→ resolved``，附处置说明；``RUN_INSPECTION``）。

    说明**必填**（页面 required + 这里再挡一次）：空说明的"处理完成"不可追溯——
    闭环的价值就在这段文字里。
    """
    project = _load_project(scope, conn, project_id)
    if not project:
        return _not_found(request)

    deps.check_csrf(request, csrf_token)
    note = (resolve_note or "").strip()
    if not note:
        return _back(request, project_id, flash="关闭待办需填写处置说明", status=status)

    ok = todos_dao.resolve(scope, conn, project_id, todo_id, user_id=user.id, note=note)
    if ok:
        audit_dao.record(
            conn,
            action="resolve_ops_todo",
            user_id=user.id,
            object_type="ops_todo",
            object_id=str(todo_id),
            project_id=project_id,
            detail={"todo_id": todo_id, "note_chars": len(note)},
            ip=deps.client_ip(request),
        )
        flash = "已关闭待办"
    else:
        flash = "待办状态已变化（可能已被他人处理），列表已刷新"
    return _back(request, project_id, flash=flash, status=status)


@router.post("/projects/{project_id}/todos/batch-archive", dependencies=_REQUIRE_RUN)
def batch_archive_todos(
    request: Request,
    project_id: str,
    todo_ids: list[int] = Form([]),
    status: str = Query("all"),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """批量归档（`RUN_INSPECTION`）：任意状态 → archived，默认列表随即不再显示。

    已归档行幂等跳过（返回数只算真实变更）；越界 id 由 DAO 的 project_id 兜住。
    `status` 仅用于回跳保留筛选，闭集合外值回落 `all`。
    """
    project = _load_project(scope, conn, project_id)
    if not project:
        return _not_found(request)
    if status not in _STATUS_FILTERS:
        status = "all"
    deps.check_csrf(request, csrf_token)

    ids = list(dict.fromkeys(todo_ids))
    if not ids:
        return _back(request, project_id, flash="请先勾选要归档的待办", status=status)

    updated = todos_dao.archive_batch(scope, conn, project_id, ids)
    if updated:
        audit_dao.record(
            conn,
            action="archive_ops_todo_batch",
            user_id=user.id,
            object_type="ops_todo",
            object_id="",
            project_id=project_id,
            detail={"updated": updated, "ids": ids[:50]},
            ip=deps.client_ip(request),
        )
        flash = f"已归档 {updated} 条待办"
    else:
        flash = "所选待办无需归档（可能已被他人处理），列表已刷新"
    return _back(request, project_id, flash=flash, status=status)
