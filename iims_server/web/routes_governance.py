# iims_server/web/routes_governance.py
"""职责分离（M2）的管理页面：职责、审批、项目注册、身份策略。

三段职责（能力逐条显式挂，沿用 ``routes_admin`` 的口径）：

- 职责页 / 申请：``MANAGE_GRANTS``（安全管理员）
- 审批页 / 批准 / 拒绝：``APPROVE_IDENTITY_REQUEST``（系统管理员）；安全管理员可以
  **查看**自己提的申请（``require_any``），但不能审批
- 项目注册：``MANAGE_PROJECTS``（系统管理员）
- 身份策略：``MANAGE_IDENTITY_POLICY``（安全管理员）

所有写路由都先过 ``deps.require_recent_reauth``（PRD v4 §5.2：5 分钟内密码 + 第二因子）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from .. import global_roles, mfa, rbac
from ..dao import approvals as approvals_dao
from ..dao import audit as audit_dao
from ..dao import projects as projects_dao
from ..dao import users as users_dao
from ..dao.scope import for_projects
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter(prefix="/admin")

_REQUIRE_MANAGE_GRANTS = [Depends(deps.require(rbac.Capability.MANAGE_GRANTS))]
_REQUIRE_APPROVE = [Depends(deps.require(rbac.Capability.APPROVE_IDENTITY_REQUEST))]
_REQUIRE_APPROVALS_VIEW = [
    Depends(
        deps.require_any(
            rbac.Capability.APPROVE_IDENTITY_REQUEST,
            rbac.Capability.MANAGE_GRANTS,
        )
    )
]
_REQUIRE_MANAGE_PROJECTS = [Depends(deps.require(rbac.Capability.MANAGE_PROJECTS))]
_REQUIRE_IDENTITY_POLICY = [
    Depends(deps.require(rbac.Capability.MANAGE_IDENTITY_POLICY))
]

#: 审批类型 → 中文（页面展示；与 `dao.approvals.KINDS` 同集合）
_KIND_LABELS = {
    "grant_duty": "授予全局职责",
    "revoke_duty": "撤销全局职责",
    "disable_user": "停用管理账号",
    "enable_user": "启用管理账号",
    "delete_user": "删除管理账号",
    "mfa_reset": "重置第二因子",
    "identity_policy_change": "组合鉴别策略变更",
}

#: 申请动作 → 中文（职责页下拉）
_ACTION_LABELS = {
    "grant_duty": "授予全局职责",
    "revoke_duty": "撤销全局职责",
    "disable_user": "停用管理账号",
    "enable_user": "启用管理账号",
    "delete_user": "删除管理账号",
}


def _redirect(request: Request, path: str) -> RedirectResponse:
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _not_found(request: Request):
    """与 app 层 ``PermissionError`` 处理器同形的 404 页（不返回框架 JSON）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _target_names(conn: sqlite3.Connection) -> dict[str, str]:
    # PRD v4 §5.1.2：审批/职责页只需要账号的最小目录，不读密码摘要与会话材料。
    return {row.id: row.username for row in users_dao.list_directory(conn)}


def _duties_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    error: str = "",
    message: str = "",
):
    # 最小账号目录（不含密码摘要/会话材料）；职责人员状态由 `holders` 单独提供。
    users = users_dao.list_directory(conn)
    duty_holders = global_roles.holders(conn)
    holders_by_id = {holder.user_id: holder for holder in duty_holders}
    pending = approvals_dao.list_active(conn)
    names = {row.id: row.username for row in users}
    return render(
        request,
        "admin_duties.html",
        active="admin_duties",
        users=users,
        holders=duty_holders,
        holders_by_id=holders_by_id,
        pending=[
            {
                "id": row.id,
                "kind_label": _KIND_LABELS.get(row.kind, row.kind),
                "target": (
                    names.get(row.target_user_id, "已删除用户")
                    if row.target_user_id
                    else "—"
                ),
                "requester": names.get(row.requested_by, "已删除用户"),
                "created_at": row.created_at,
                "expires_at": row.expires_at,
            }
            for row in pending
        ],
        actions=_ACTION_LABELS,
        roles=[(code, rbac.GLOBAL_ROLE_LABELS[code]) for code in rbac.GLOBAL_ROLES],
        role_labels=rbac.GLOBAL_ROLE_LABELS,
        error=error,
        message=message,
    )


@router.get("/duties", dependencies=_REQUIRE_MANAGE_GRANTS)
def duties_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """安全管理员：职责一览 + 发起变更申请（申请与审批分离）。"""
    return _duties_page(request, conn)


@router.post("/duties/request", dependencies=_REQUIRE_MANAGE_GRANTS)
def request_duty_change(
    request: Request,
    action: str = Form(""),
    user_id: str = Form(""),
    role_code: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """发起职责/管理账号变更申请；真正的执行在系统管理员审批时。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    if action not in _ACTION_LABELS:
        return _duties_page(request, conn, error="请选择有效的变更动作")
    target = users_dao.get(conn, user_id)
    if target is None:
        return _duties_page(request, conn, error="目标账号不存在")
    payload = {"role_code": role_code} if action == "grant_duty" else {}
    if action == "grant_duty" and not role_code:
        return _duties_page(request, conn, error="请选择要授予的全局职责")
    if action == "revoke_duty":
        current = global_roles.current(conn, target.id)
        if current is None:
            return _duties_page(request, conn, error="目标账号当前没有全局职责")
        payload = {"role_code": current}
    try:
        row = global_roles.request(
            conn,
            actor=user,
            kind=action,
            target=target,
            payload=payload,
            note=note,
            ip=deps.client_ip(request),
        )
    except global_roles.DutyError as exc:
        return _duties_page(request, conn, error=str(exc))
    return _duties_page(
        request,
        conn,
        message=f"已提交申请（编号 {row.id}），待系统管理员审批后执行",
    )


_APPROVAL_HISTORY_PAGE_SIZE = 50


def _approvals_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    history_page: int = 1,
    history_page_size: int = 50,
    error: str = "",
    message: str = "",
):
    names = _target_names(conn)
    user = request.state.user
    can_approve = (
        rbac.Capability.APPROVE_IDENTITY_REQUEST
        in getattr(request.state, "capabilities", frozenset())
    )
    now = datetime.now().astimezone()
    page_size = history_page_size
    history = approvals_dao.list_history(
        conn, now=now, limit=page_size + 1, offset=(history_page - 1) * page_size,
    )

    def view(row: approvals_dao.ApprovalRow, *, pending: bool) -> dict:
        return {
            "id": row.id,
            "kind_label": _KIND_LABELS.get(row.kind, row.kind),
            "target": (
                names.get(row.target_user_id, "已删除用户")
                if row.target_user_id
                else "—"
            ),
            "requester": names.get(row.requested_by, "已删除用户"),
            "status": approvals_dao.STATUS_PENDING if pending else row.display_status(now),
            "created_at": row.created_at,
            "expires_at": row.expires_at,
            "note": row.note,
            "decision_note": row.decision_note,
            "role_code": row.payload.get("role_code", ""),
            "can_act": (
                can_approve
                and pending
                and row.requested_by != user.id
                and row.target_user_id != user.id
            ),
        }

    return render(
        request,
        "admin_approvals.html",
        active="admin_approvals",
        pending_approvals=[view(row, pending=True) for row in approvals_dao.list_active(conn, now=now)],
        approval_history=[view(row, pending=False) for row in history[:page_size]],
        history_page=history_page,
        history_page_size=page_size,
        history_has_next=len(history) > page_size,
        error=error,
        message=message,
    )


@router.get("/approvals", dependencies=_REQUIRE_APPROVALS_VIEW)
def approvals_page(
    request: Request,
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(50, ge=1, le=200),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """审批记录：系统管理员审批；安全管理员只读自己/全部申请的进度。"""
    return _approvals_page(request, conn, history_page=page, history_page_size=page_size)


@router.post("/approvals/{approval_id}/approve", dependencies=_REQUIRE_APPROVE)
def approve_request(
    request: Request,
    approval_id: str,
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    try:
        row, already = global_roles.approve(
            conn,
            actor=user,
            approval_id=approval_id,
            note=note,
            ip=deps.client_ip(request),
        )
    except global_roles.DutyError as exc:
        return _approvals_page(request, conn, error=str(exc))
    if already:
        return _approvals_page(
            request, conn, message=f"申请 {row.id} 此前已执行（幂等返回）"
        )
    return _approvals_page(request, conn, message=f"申请 {row.id} 已批准并执行")


@router.post("/approvals/{approval_id}/reject", dependencies=_REQUIRE_APPROVE)
def reject_request(
    request: Request,
    approval_id: str,
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    try:
        row = global_roles.reject(
            conn,
            actor=user,
            approval_id=approval_id,
            note=note,
            ip=deps.client_ip(request),
        )
    except global_roles.DutyError as exc:
        return _approvals_page(request, conn, error=str(exc))
    return _approvals_page(request, conn, message=f"申请 {row.id} 已拒绝")


# ---------- 项目注册（最小管理投影） ----------


def _projects_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    error: str = "",
    message: str = "",
):
    return render(
        request,
        "admin_projects.html",
        active="admin_projects",
        projects=projects_dao.list_management_directory(conn),
        error=error,
        message=message,
    )


@router.get("/projects", dependencies=_REQUIRE_MANAGE_PROJECTS)
def admin_projects_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """项目注册目录：只含标识/名称/启用状态（PRD v4 §5.1.2）。"""
    return _projects_page(request, conn)


@router.post("/projects", dependencies=_REQUIRE_MANAGE_PROJECTS)
def admin_create_project(
    request: Request,
    name: str = Form(""),
    customer: str = Form(""),
    note: str = Form(""),
    slug: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建项目注册；**不自动授予操作者项目角色、不自动打开项目数据页**。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    name = (name or "").strip()
    slug = (slug or "").strip()
    if not name:
        return _projects_page(request, conn, error="项目名称不能为空")
    directory = projects_dao.list_management_directory(conn)
    if any(entry.name == name for entry in directory):
        return _projects_page(request, conn, error=f"项目名称已存在：{name}")
    try:
        project = projects_dao.create(
            for_projects(()),  # create 不参与行级过滤；用空 scope 明示"不借项目数据权限"
            conn,
            name=name,
            customer=customer,
            note=note,
            slug=slug or None,
        )
    except (ValueError, projects_dao.ProjectWriteError) as exc:
        return _projects_page(request, conn, error=str(exc))
    audit_dao.record(
        conn,
        action="create_project",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"name": project.name, "slug": project.slug, "customer": project.customer},
        ip=deps.client_ip(request),
    )
    return _projects_page(
        request,
        conn,
        message=f"项目「{project.name}」已创建（{project.slug}）；项目角色需由安全管理员单独授予",
    )


@router.post("/projects/{project_id}/delete", dependencies=_REQUIRE_MANAGE_PROJECTS)
def admin_delete_project(
    request: Request,
    project_id: str,
    delete_reports: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除项目注册（最小投影路径，不需要项目数据 Scope）。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    entry = projects_dao.get_management(conn, project_id)
    if entry is None:
        return _not_found(request)
    removed_reports = (delete_reports or "").strip() == "1"
    if not projects_dao.delete_management(
        conn, project_id, delete_reports=removed_reports
    ):
        return _not_found(request)
    audit_dao.record(
        conn,
        action="delete_project",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={"name": entry.name, "delete_reports": removed_reports},
        ip=deps.client_ip(request),
    )
    return _projects_page(request, conn, message=f"项目「{entry.name}」已删除")


# ---------- 组合鉴别策略（向弱方向调整需审批） ----------


def _identity_page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    error: str = "",
    message: str = "",
):
    current = mfa.policy(conn)
    return render(
        request,
        "admin_identity.html",
        active="admin_identity",
        policy=current,
        ranges=mfa.POLICY_RANGES,
        error=error,
        message=message,
    )


@router.get("/identity", dependencies=_REQUIRE_IDENTITY_POLICY)
def identity_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _identity_page(request, conn)


@router.post("/identity", dependencies=_REQUIRE_IDENTITY_POLICY)
def identity_submit(
    request: Request,
    challenge_ttl_minutes: str = Form(""),
    challenge_max_failures: str = Form(""),
    account_max_failures: str = Form(""),
    lock_minutes: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """修改组合鉴别参数：变弱 → 生成审批申请；变严 → 直接生效（仍写审计）。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    current = mfa.policy(conn)
    submitted = {
        "mfa_challenge_ttl_minutes": challenge_ttl_minutes,
        "mfa_challenge_max_failures": challenge_max_failures,
        "mfa_account_max_failures": account_max_failures,
        "mfa_lock_minutes": lock_minutes,
    }
    current_values = {
        "mfa_challenge_ttl_minutes": current.challenge_ttl_minutes,
        "mfa_challenge_max_failures": current.challenge_max_failures,
        "mfa_account_max_failures": current.account_max_failures,
        "mfa_lock_minutes": current.lock_minutes,
    }
    changes: dict[str, str] = {}
    for key, raw in submitted.items():
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return _identity_page(request, conn, error="策略参数必须是整数")
        if value != current_values[key]:
            changes[key] = str(value)
    if not changes:
        return _identity_page(request, conn, message="策略没有变化")
    try:
        if global_roles.policy_changes_are_weaker(conn, changes):
            row = global_roles.request(
                conn,
                actor=user,
                kind="identity_policy_change",
                target=None,
                payload={"changes": changes},
                note="向较弱方向调整组合鉴别参数",
                ip=deps.client_ip(request),
            )
            return _identity_page(
                request,
                conn,
                message=f"该调整会降低保护强度，已提交审批申请（编号 {row.id}）",
            )
        global_roles.apply_policy_changes_directly(
            conn, actor=user, changes=changes, ip=deps.client_ip(request)
        )
    except global_roles.DutyError as exc:
        return _identity_page(request, conn, error=str(exc))
    return _identity_page(request, conn, message="策略已更新")
