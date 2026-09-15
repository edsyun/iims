# iims_server/web/routes_admin.py
"""超管页面：用户管理（Task 15）。项目授权与审计在 Task 16 追加到同一个 router。

**能力校验发生在依赖解析期**：每个路由都挂
``dependencies=[Depends(deps.require(rbac.Capability.MANAGE_USERS))]``，不满足就抛
``PermissionError`` → ``app`` 层统一渲染 404（不暴露"存在但无权"）。
刻意**不**把能力挂到 ``APIRouter(dependencies=...)``：Task 16 会往同一个 router 里加需要
``MANAGE_GRANTS`` 的路由，router 级能力会让"这条路由到底要什么能力"看不出来。

状态码口径（Task 14 已定，跨任务一致）：CSRF 失败 **400**（表单已过期，重试没用，必须刷新）；
表单内容不合法 / 自锁守卫命中 → **200** 原地重渲染并显示中文原因。
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .. import auth as server_auth
from .. import rbac
from ..dao import audit as audit_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import users as users_dao
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter(prefix="/admin")

#: 用户管理的能力门槛。逐条挂在路由上（**不挂 router 级**，见模块说明）。
_REQUIRE_SUPERADMIN = [Depends(deps.require(rbac.Capability.MANAGE_USERS))]


def _check_csrf(request: Request, submitted: str) -> None:
    """会话内 CSRF 比对；不通过 → 400（与 ``routes_home`` 完全一致）。"""
    session = request.state.session
    if not server_auth.csrf_matches(submitted, session.csrf_token):
        raise HTTPException(status_code=400, detail="表单已过期，请刷新页面重试")


def _redirect() -> RedirectResponse:
    return RedirectResponse("/admin/users", status_code=303)


def _error_page(request: Request, conn: sqlite3.Connection, message: str):
    """校验/守卫失败：重渲染用户管理页并显示中文原因，状态**200**（不是 400）。

    400 只留给 CSRF：那儿重试没用、必须先刷新页面；这里的失败用户重填即可——
    与登录页"密码错 → 200 重渲染"同一口径。
    """
    return render(
        request,
        "admin_users.html",
        active="admin_users",
        users=users_dao.list_all(conn),
        error=message,
        message="",
    )


def _target_or_404(conn: sqlite3.Connection, user_id: str) -> User:
    target = users_dao.get(conn, user_id)
    if target is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return target


def _checked(raw: str) -> bool:
    """复选框是否勾选：模板送 ``value="1"``，没勾时浏览器根本不发这个字段（空串）。

    不能写成 ``bool(raw)``——``"0"`` 也不是空串，会把"没勾"判成超管。
    """
    return raw.strip() == "1"


# ---------- 用户列表 / 新建 ----------


@router.get("/users", dependencies=_REQUIRE_SUPERADMIN)
def users_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return render(
        request,
        "admin_users.html",
        active="admin_users",
        users=users_dao.list_all(conn),
        error="",
        message="",
    )


@router.post("/users", dependencies=_REQUIRE_SUPERADMIN)
def create_user(
    request: Request,
    username: str = Form(""),
    display_name: str = Form(""),
    password: str = Form(""),
    confirm_password: str = Form(""),
    is_superadmin: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _check_csrf(request, csrf_token)
    if password != confirm_password:
        return _error_page(request, conn, "两次输入的密码不一致")
    min_length = settings_dao.get_int(conn, "password_min_length")
    require_letter_digit = settings_dao.get_bool(conn, "password_require_letter_digit")
    try:
        record = server_auth.make_password_record(
            password, min_length=min_length, require_letter_digit=require_letter_digit
        )
        name = server_auth.validate_username(username)
    except (server_auth.PasswordPolicyError, server_auth.UsernameError) as exc:
        return _error_page(request, conn, str(exc))
    try:
        created = users_dao.create(
            conn,
            username=name,
            password_record=record,
            display_name=display_name.strip(),
            is_superadmin=_checked(is_superadmin),
            must_change_password=True,  # 别人代设的密码一律要求首登改密
        )
    except users_dao.UserExistsError as exc:
        return _error_page(request, conn, str(exc))
    audit_dao.record(
        conn,
        action="create_user",
        user_id=user.id,
        object_type="user",
        object_id=created.id,
        detail={"username": created.username, "is_superadmin": created.is_superadmin},
        ip=deps.client_ip(request),
    )
    return _redirect()


# ---------- 启用 / 停用 ----------


@router.post("/users/{user_id}/enable", dependencies=_REQUIRE_SUPERADMIN)
def enable_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _check_csrf(request, csrf_token)
    _target_or_404(conn, user_id)
    users_dao.set_enabled(conn, user_id, True)
    audit_dao.record(
        conn,
        action="enable_user",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        ip=deps.client_ip(request),
    )
    return _redirect()


@router.post("/users/{user_id}/disable", dependencies=_REQUIRE_SUPERADMIN)
def disable_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _check_csrf(request, csrf_token)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        # 自锁守卫：手滑停用自己就再也进不来了
        return _error_page(request, conn, "不能停用自己的账号")
    # 本阶段没有**事后**的提升/取消超管入口（超管只在新建时可授予），所以超管只增不减：
    # 操作者自己必然是另一个启用中的超管，**不需要** last-superadmin 守卫
    # （守卫得有能触达它的操作才有意义）。S2+ 增加授予/取消超管时，**必须**在这里补上该守卫。
    users_dao.set_enabled(conn, user_id, False)
    # 主控制仍然是 enabled 检查（停用期间任何请求都被 ``get_current_user`` 拦下）；
    # 这里再吊销既有会话，是为了堵"停用 → 重新启用后旧 cookie **复活**"这个洞——
    # 只靠 enabled 的话，被停用者手里的会话在启用那一刻就又有效了。
    sessions_dao.revoke_all_for_user(conn, user_id)
    audit_dao.record(
        conn,
        action="disable_user",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        ip=deps.client_ip(request),
    )
    return _redirect()


# ---------- 重置密码 ----------


@router.post("/users/{user_id}/reset-password", dependencies=_REQUIRE_SUPERADMIN)
def reset_password(
    request: Request,
    user_id: str,
    password: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _check_csrf(request, csrf_token)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        # 自锁守卫：改自己的密码有专门的 /me（它会轮换会话、且**不**把你踢下线）。在这里重置自己
        # 等于用管理员入口做个人操作，还会因 must_change_password=True 逼自己再改一次，
        # 并且（吊销会话后）下一个请求就被弹回 /login。
        # 刻意**不**走"补发一个新会话"那条路：那会引入会话轮换的额外失败面，收益不抵。
        return _error_page(request, conn, "请在个人设置里修改自己的密码")
    min_length = settings_dao.get_int(conn, "password_min_length")
    require_letter_digit = settings_dao.get_bool(conn, "password_require_letter_digit")
    try:
        record = server_auth.make_password_record(
            password, min_length=min_length, require_letter_digit=require_letter_digit
        )
    except server_auth.PasswordPolicyError as exc:
        return _error_page(request, conn, str(exc))
    # 管理员代设的密码一律要求首登改密（守卫 3）。
    # 顺序与 Task 14 的改密完全一致，是刻意的"失败安全"选择：
    #   先吊销后设密：中途挂了 → 会话全死、密码没变 → 用户重新登录即可（失败安全）；
    #   先设密后吊销：中途挂了 → 密码已是新的、旧会话还活着 → 正是"重置密码"要防的事。
    # 两个 DAO 各自开一层事务（``db.transaction`` 不可嵌套），所以顺序就是唯一的保险。
    sessions_dao.revoke_all_for_user(conn, user_id)
    users_dao.set_password(conn, user_id, record, must_change_password=True)
    audit_dao.record(
        conn,
        action="reset_password",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        ip=deps.client_ip(request),
    )
    return _redirect()


# ---------- 删除 ----------


@router.post("/users/{user_id}/delete", dependencies=_REQUIRE_SUPERADMIN)
def delete_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _check_csrf(request, csrf_token)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        return _error_page(request, conn, "不能删除自己的账号")
    # 同上：S2+ 增加"取消超管"后，这里必须补 last-superadmin 守卫。
    users_dao.delete(conn, user_id)
    audit_dao.record(
        conn,
        action="delete_user",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        detail={"username": target.username},
        ip=deps.client_ip(request),
    )
    return _redirect()
