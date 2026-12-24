# iims_server/web/routes_admin.py
"""管理页面：用户管理、项目授权、审计查询（同一个 router，三组路由三个能力）。

M2 起三组路由分别挂 ``MANAGE_USERS``（系统管理员）/ ``MANAGE_GRANTS``（安全管理员）/
``VIEW_AUDIT``（审计管理员）——旧超管标志只在准备模式仍全通。

**能力校验发生在依赖解析期**：每个路由都挂
``dependencies=[Depends(deps.require(rbac.Capability.XXX))]``，不满足就抛
``PermissionError`` → ``app`` 层统一渲染 404（不暴露"存在但无权"）。
三组能力互不相同，所以**逐条**挂在路由上，绝不挂 ``APIRouter(dependencies=...)``——
router 级能力会让"这条路由到底要什么能力"看不出来，也挂不出三种。

状态码口径（Task 14 已定，跨任务一致）：CSRF 失败 **400**（表单已过期，重试没用，必须刷新）；
表单内容不合法 / 自锁守卫命中 → **200** 原地重渲染并显示中文原因。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from .. import auth as server_auth
from .. import global_roles, mfa, rbac
from ..dao import api_tokens
from ..dao import audit as audit_dao
from ..dao import memberships as grants
from ..dao import projects as projects_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import users as users_dao
from ..models import PROJECT_ROLES, AuditEntry, User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter(prefix="/admin")

#: 用户管理与审计的能力门槛。逐条挂在路由上（**不挂 router 级**，见模块说明）。
_REQUIRE_MANAGE_USERS = [Depends(deps.require(rbac.Capability.MANAGE_USERS))]
#: 项目授权的能力门槛（与上面是**两个**能力，别合并）。
_REQUIRE_MANAGE_GRANTS = [Depends(deps.require(rbac.Capability.MANAGE_GRANTS))]
#: 组合鉴别（M1）：签发绑定许可、执行 MFA 重置。
#: 刻意**不**复用 ``MANAGE_USERS``：能重置密码不等于能签发第二因子许可，
#: 否则"密码管理员"就能独自完成一次完整的账号接管（PRD §4.3 第 6 条）。
_REQUIRE_MANAGE_IDENTITY = [Depends(deps.require(rbac.Capability.MANAGE_IDENTITY_POLICY))]
#: 审计查询（PRD v4 §5.1.1 第 3 条：`/admin/audit` 从 MANAGE_USERS 改挂 VIEW_AUDIT）
_REQUIRE_VIEW_AUDIT = [Depends(deps.require(rbac.Capability.VIEW_AUDIT))]


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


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
        duties={holder.user_id: holder.role_code for holder in global_roles.holders(conn)},
        duty_labels=rbac.GLOBAL_ROLE_LABELS,
        error=message,
        message="",
        mfa_permit=None,
        mfa_states=_mfa_states(conn),
    )


def _mfa_states(conn: sqlite3.Connection) -> dict[str, str]:
    """``{user_id: 因子状态}``，给用户管理表显示"已绑定 / 待重绑 / 未绑定"。

    逐用户查一次（N 次小查询）。刻意不写一条 JOIN 的批量查询：``user_mfa_factor`` 是
    稀疏表，用户规模是"几十个"，而 JOIN 版本要在这里再维护一份 SQL 与状态映射——
    与 ``mfa.status_for`` 的判定漂移风险大于这点查询开销。
    """
    return {row.id: str(mfa.status_for(conn, row)["state"]) for row in users_dao.list_all(conn)}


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


@router.get("/users", dependencies=_REQUIRE_MANAGE_USERS)
def users_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return render(
        request,
        "admin_users.html",
        active="admin_users",
        users=users_dao.list_all(conn),
        duties={holder.user_id: holder.role_code for holder in global_roles.holders(conn)},
        duty_labels=rbac.GLOBAL_ROLE_LABELS,
        error="",
        message="",
        mfa_permit=None,
        mfa_states=_mfa_states(conn),
    )


@router.post("/users", dependencies=_REQUIRE_MANAGE_USERS)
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
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    if _checked(is_superadmin) and bool(getattr(request.state, "strict", False)):
        # PRD v4 §8.3：强制模式拒绝 Web 提交旧超管授权字段；改用全局职责 + 审批。
        return _error_page(
            request,
            conn,
            "强制模式下不再授予旧超管标志；请先创建普通账号，再由安全管理员申请全局职责",
        )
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
    return _redirect(request, "/admin/users")


# ---------- 启用 / 停用 ----------


@router.post("/users/{user_id}/enable", dependencies=_REQUIRE_MANAGE_USERS)
def enable_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    if global_roles.current(conn, target.id) is not None:
        return _error_page(
            request,
            conn,
            "该账号持有全局职责，启用须由安全管理员发起申请、系统管理员审批",
        )
    users_dao.set_enabled(conn, user_id, True)
    audit_dao.record(
        conn,
        action="enable_user",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/admin/users")


@router.post("/users/{user_id}/disable", dependencies=_REQUIRE_MANAGE_USERS)
def disable_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        # 自锁守卫：手滑停用自己就再也进不来了
        return _error_page(request, conn, "不能停用自己的账号")
    if global_roles.current(conn, target.id) is not None:
        return _error_page(
            request,
            conn,
            "该账号持有全局职责，停用须由安全管理员发起申请、系统管理员审批",
        )
    # 本阶段没有**事后**的提升/取消超管入口（超管只在新建时可授予），所以超管只增不减：
    # 操作者自己必然是另一个启用中的超管，**不需要** last-superadmin 守卫
    # （守卫得有能触达它的操作才有意义）。S2+ 增加授予/取消超管时，**必须**在这里补上该守卫。
    users_dao.set_enabled(conn, user_id, False)
    # 主控制仍然是 enabled 检查（停用期间任何请求都被 ``get_current_user`` / Token
    # 属主校验拦下）；这里再吊销既有会话与 OpenAPI Token，是为了堵
    # "停用 → 重新启用后旧 cookie/旧 Token **复活**"这个洞。
    # 审批停用路径已经同时吊销两者，直接路由必须同口径（PRD v4 §4.4）。
    sessions_dao.revoke_all_for_user(conn, user_id)
    api_tokens.revoke_all_for_user(conn, user_id)
    audit_dao.record(
        conn,
        action="disable_user",
        user_id=user.id,
        object_type="user",
        object_id=user_id,
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/admin/users")


# ---------- 重置密码 ----------


@router.post("/users/{user_id}/reset-password", dependencies=_REQUIRE_MANAGE_USERS)
def reset_password(
    request: Request,
    user_id: str,
    password: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        # 自锁守卫：改自己的密码有专门的 /me（它会轮换会话、且**不**把你踢下线）。在这里重置自己
        # 等于用管理员入口做个人操作，还会因 must_change_password=True 逼自己再改一次，
        # 并且（吊销会话后）下一个请求就被弹回 /login。
        # 刻意**不**走"补发一个新会话"那条路：那会引入会话轮换的额外失败面，收益不抵。
        return _error_page(request, conn, "请在设置里修改自己的密码")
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
    return _redirect(request, "/admin/users")


# ---------- 组合鉴别（M1）：签发绑定许可 / 重置因子 ----------


@router.post("/users/{user_id}/mfa/permit", dependencies=_REQUIRE_MANAGE_IDENTITY)
def issue_mfa_permit(
    request: Request,
    user_id: str,
    purpose: str = Form("initial_bind"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """签发一次性绑定许可（明文**只在本次响应出现一次**）。

    PRD §4.2 要求许可"经与初始密码不同的已核实渠道交付本人"，所以页面把它单独显示，
    并明确提示"不要与密码写在同一条消息里"——程序无法验证交付渠道，只能保证
    不把许可塞进密码通知、不写审计、不回读。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    purpose = "rebind" if purpose == "rebind" else "initial_bind"
    try:
        token, row = mfa.issue_permit(
            conn, actor=user, target=target, purpose=purpose
        )
    except PermissionError as exc:
        return _error_page(request, conn, str(exc))
    audit_dao.record(
        conn,
        action="mfa_permit_issued",
        user_id=user.id,
        object_type="user",
        object_id=target.id,
        # **许可明文绝不进审计**：只记用途与到期
        detail={"purpose": purpose, "expires_at": row.expires_at},
        ip=deps.client_ip(request),
    )
    return render(
        request,
        "admin_users.html",
        active="admin_users",
        users=users_dao.list_all(conn),
        duties={holder.user_id: holder.role_code for holder in global_roles.holders(conn)},
        duty_labels=rbac.GLOBAL_ROLE_LABELS,
        error="",
        message="",
        mfa_permit={"username": target.username, "token": token, "purpose": purpose,
                    "expires_at": row.expires_at},
        mfa_states=_mfa_states(conn),
    )


@router.post("/users/{user_id}/mfa/reset", dependencies=_REQUIRE_MANAGE_IDENTITY)
def reset_mfa(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """发起 MFA 重置**申请**（M2：安全管理员发起、独立系统管理员审批后执行）。

    M1 的 Web 直接重置已移除：PRD v4 §4.3 第 4 条要求发起人、审批人、目标用户两两不同，
    并在审批执行时撤销旧因子/恢复码/许可与会话/Token。执行落点在
    ``global_roles.approve``（``kind='mfa_reset'``）。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    # 准备模式兼容路径：旧超管仍是 M1 的全能身份，保留直接重置（M4 强制模式后才失效）。
    # 强制模式或职责账号一律走"安全管理员申请 → 系统管理员审批"。
    if user.is_superadmin and not bool(getattr(request.state, "strict", False)):
        try:
            mfa.reset_factor(conn, actor=user, target=target)
        except PermissionError as exc:
            return _error_page(request, conn, str(exc))
        sessions_dao.revoke_all_for_user(conn, target.id)
        api_tokens.revoke_all_for_user(conn, target.id)
        audit_dao.record(
            conn,
            action="mfa_reset",
            user_id=user.id,
            object_type="user",
            object_id=target.id,
            detail={"target_username": target.username},
            ip=deps.client_ip(request),
        )
        return _redirect(request, "/admin/users")
    try:
        row = global_roles.request(
            conn,
            actor=user,
            kind="mfa_reset",
            target=target,
            note="",
            ip=deps.client_ip(request),
        )
    except global_roles.DutyError as exc:
        return _error_page(request, conn, str(exc))
    return render(
        request,
        "admin_users.html",
        active="admin_users",
        users=users_dao.list_all(conn),
        duties={holder.user_id: holder.role_code for holder in global_roles.holders(conn)},
        duty_labels=rbac.GLOBAL_ROLE_LABELS,
        error="",
        message=f"已提交 MFA 重置申请（编号 {row.id}），待系统管理员审批后执行",
        mfa_permit=None,
        mfa_states=_mfa_states(conn),
    )


# ---------- 删除 ----------


@router.post("/users/{user_id}/delete", dependencies=_REQUIRE_MANAGE_USERS)
def delete_user(
    request: Request,
    user_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    if target.id == user.id:
        return _error_page(request, conn, "不能删除自己的账号")
    if global_roles.current(conn, target.id) is not None:
        return _error_page(
            request,
            conn,
            "该账号持有全局职责，删除须由安全管理员发起申请、系统管理员审批",
        )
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
    return _redirect(request, "/admin/users")


# ---------- 项目授权 ----------


def _grants_page(request: Request, conn: sqlite3.Connection, *, error: str = ""):
    """授权页：首次渲染与校验失败的原地重渲染共用同一个上下文（**200**）。

    ``names`` 是 ``{用户 id: 用户名}``——表格里不能出现裸 UUID（运维看不懂）。

    **项目下拉来自最小管理目录**（M2；本页是 ``MANAGE_GRANTS``，安全管理员）：
    ``list_management_directory`` 只给
    slug / 名称 / 启用状态，**不传全量 Scope**、不读报告或凭据。不过滤停用项目（停用 = 不再巡检，
    不是不能授权，过滤掉会让运维没法给停用项目补人）。``value`` 必须与 ``membership.project_id``
    同口径，即 **slug**（``Project.project_id`` 是 uuid4 hex，写错会"页面看着对、授权落到另一个项目"）。

    **兜底 option**：某条 membership 的 ``project_id`` 不在项目表里（S1 的历史数据 / 手工改库 /
    reconcile 之前）时，表格仍按原样显示那一行，下拉里补一个同名 option——否则这一行改不了也
    收不回，正是"下拉替代输入框"最容易引入的回归。兜底只补**表格里真的有**的那些 slug，
    不让下拉重新变成自由输入；同一个未知 slug 被多个用户的 membership 指向时只补**一个**
    （Task 14 评审 Minor-1：重复 option 会让运维以为有两个不同的项目）。

    **用户下拉过滤超管**（决定 2）：超管不需要项目角色，留着只会让人以为"给他授权有意义"。
    但**路由本身仍接受任何合法 user_id**（服务端语义不变，只是不给无效选项）——
    ``grant_project`` 里**没有**任何 ``is_superadmin`` 判断，这条分工由
    ``test_superusers_are_not_offered_in_the_user_select`` 的下半段钉住。
    """
    # PRD v4 §5.1.2：账号选择用最小投影（不含密码摘要/会话材料）。
    users = users_dao.list_directory(conn)
    # 授权页只需要"项目选择目录"，不把全量 Scope 传给业务 DAO。
    projects = projects_dao.list_management_directory(conn)
    project_labels = {project.slug: f"{project.name}（{project.slug}）" for project in projects}
    rows = grants.list_all(conn)
    options = [{"value": project.slug, "label": project_labels[project.slug]} for project in projects]
    known = set(project_labels)
    # 兜底 option 必须**去重**（Task 14 评审 Minor-1）：两个用户的 membership 指向同一个已被删掉的
    # 未知 slug 时，直接 ``extend`` 会让下拉出现两个一模一样的 ``p-ghost``（实测
    # ``['p-0001','p-ghost','p-ghost']``）。用 list 记"已补过的 slug"保持**出现的顺序稳定**，
    # 刻意不用 set——无序会让页面上的兜底项顺序随机，可读性对不上表格里的行序。
    appended: list[str] = []
    for row in rows:
        if not row.project_id or row.project_id in known or row.project_id in appended:
            continue
        appended.append(row.project_id)
        options.append({"value": row.project_id, "label": row.project_id})
    return render(
        request,
        "admin_grants.html",
        active="admin_grants",
        # 表格的「用户」列要能解析**所有**用户（含超管的历史授权行），所以 users 不在这里过滤；
        # 过滤只作用于下拉。强制模式下旧超管标志不再代表"不需要项目角色"，因此不再排除。
        users=[
            row
            for row in users
            if not (
                row.is_superadmin
                and not bool(getattr(request.state, "strict", False))
            )
        ],
        names={row.id: row.username for row in users},
        grants=rows,
        project_options=options,
        roles=PROJECT_ROLES,  # 只有三个项目角色，**不含** superadmin（库层还有 CHECK）
        role_labels=rbac.ROLE_LABELS,
        error=error,
    )


@router.get("/grants", dependencies=_REQUIRE_MANAGE_GRANTS)
def grants_page(
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _grants_page(request, conn)


@router.post("/grants", dependencies=_REQUIRE_MANAGE_GRANTS)
def grant_project(
    request: Request,
    user_id: str = Form(""),
    project_id: str = Form(""),
    role_code: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """授权 / 改授。校验失败 → 200 重渲染（400 只留给 CSRF），且不写任何审计。

    **项目必须存在于 ``project`` 表**（Task 14）：下拉的 option 集合只是体验层约束，
    真实浏览器之外的客户端可以 POST 任意字符串；不校验就会写进一行"指向不存在项目"的授权
    （membership 对 project **没有外键**，库层也挡不住）——用户拿不到任何权限，页面上却显示
    已授权。文案与 ``ProjectNotFoundError`` 同款（"项目不存在：<slug>"），但**不是 404**：
    这是超管页面上的表单校验失败，与"用户不存在"同一档。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = users_dao.get(conn, user_id)
    if target is None:
        return _grants_page(request, conn, error="用户不存在")
    if target.id == user.id:
        # PRD v4 §5.1：安全管理员可以授予/收回项目角色，但不得给自己授权。
        return _grants_page(request, conn, error="不能给自己授予项目角色，请由另一名安全管理员操作")
    conflict = global_roles.project_role_conflict(conn, target.id, role_code)
    if conflict:
        return _grants_page(request, conn, error=conflict)
    project_id = project_id.strip()
    if project_id and projects_dao.get_management(conn, project_id) is None:
        return _grants_page(request, conn, error=f"项目不存在：{project_id}")
    try:
        grants.grant(conn, user_id=user_id, project_id=project_id, role_code=role_code)
    except ValueError as exc:
        return _grants_page(request, conn, error=str(exc))
    except sqlite3.IntegrityError:
        # 能撞到这里只可能是"用户刚被删掉"（membership 只有 user_id 一个外键，project 表 S2 才建）：
        # 非法角色已被 grants.grant 的 ValueError 挡下，重复授权由 ON CONFLICT 兜住。
        # 两个超管并发（一个删号、一个授权）就会走到这里，别让它变成 500。
        return _grants_page(request, conn, error="用户不存在")
    audit_dao.record(
        conn,
        action="grant_project",
        user_id=user.id,
        object_type="membership",
        # 审计的"对象"是**被授权的人**（项目另有 project_id 列）：这样审计页能直接显示
        # 用户名，而不是一句"membership · p-0001"（谁被授权了才是关键信息）。
        object_id=target.id,
        project_id=project_id,
        detail={"username": target.username, "role_code": role_code},
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/admin/grants")


@router.post("/grants/{user_id}/revoke", dependencies=_REQUIRE_MANAGE_GRANTS)
def revoke_project(
    request: Request,
    user_id: str,
    project_id: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """收回授权；没有这一行也照样记审计（``removed`` 说明是否真的命中）。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    target = _target_or_404(conn, user_id)
    project_id = project_id.strip()
    removed = grants.revoke(conn, user_id, project_id)
    audit_dao.record(
        conn,
        action="revoke_project",
        user_id=user.id,
        object_type="membership",
        object_id=target.id,
        project_id=project_id,
        detail={"username": target.username, "removed": removed},
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/admin/grants")


# ---------- 审计 ----------

#: 审计行的对象类型 → 中文标签；未知类型原样显示（宁可显示原始值，也不藏信息）
#: ``run`` = S3 巡检轮次（``executor.py`` 的两条审计），``object_id`` 就是 run_id。
_OBJECT_LABELS = {
    "user": "用户", "membership": "授权", "run": "巡检轮次",
    "deploy_app": "部署应用", "deploy_environment": "部署环境",
    "deploy_artifact": "产物版本", "deploy_target": "部署目标",
    "deploy_template": "部署模板", "deploy_order": "部署需求单", "deploy_run": "部署运行",
}
#: 这几类审计的 ``object_id`` 是**用户** id，要解析成用户名
_USER_OBJECT_TYPES = frozenset({"user", "membership"})
#: 用户已被删除、本行 detail 里也没留名字时的回退文案
_GONE_USER = "已删除用户"


def _audit_rows(entries: list[AuditEntry], names: dict[str, str]) -> list[dict]:
    """把审计行的裸 UUID 解析成用户名，模板直接渲染。

    ``audit_log`` **没有外键**（只有 membership / session 是 CASCADE）：用户删掉后审计行还在，
    用户表里却查不到它。所以逐级回退：users 表 → 本行 ``detail`` 里留下的用户名
    （``create_user`` / ``delete_user`` 正好记了它）→ 「已删除用户」。
    裸 id 一律保留在 ``title`` 里，排障时鼠标悬停可见——**主显示绝不是裸 id**。

    回退放在 Python 而不是模板里：这是有分支的逻辑，模板只负责把结果摆进格子。
    """
    rows = []
    for entry in entries:
        actor = names.get(entry.user_id) or (_GONE_USER if entry.user_id else "—")
        label = _OBJECT_LABELS.get(entry.object_type, entry.object_type)
        if not entry.object_type:
            obj = "—"
        elif entry.object_type in _USER_OBJECT_TYPES and entry.object_id:
            name = names.get(entry.object_id) or entry.detail.get("username") or _GONE_USER
            obj = f"{label} · {name}"
        elif entry.object_id:
            obj = f"{label} · {entry.object_id}"
        else:
            obj = label
        rows.append(
            {
                "at": entry.at,
                "action_label": audit_dao.action_label(entry.action),
                "actor": actor,
                "actor_id": entry.user_id,
                "object": obj,
                "object_id": entry.object_id,
                "project_id": entry.project_id,
                "ip": entry.ip,
            }
        )
    return rows


_AUDIT_RANGES = {"7d", "30d", "all"}


@router.get("/audit", dependencies=_REQUIRE_VIEW_AUDIT)
def audit_page(
    request: Request,
    offset: int | None = Query(None, description="旧式页偏移；给了就优先于 page"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    range_: str = Query("7d", alias="range", description="查询时间：7d/30d/all"),
    action: str = Query(""),
    actor: str = Query(""),
    project: str = Query(""),
    ip: str = Query(""),
    scope=Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """审计查询：默认近 7 天 + 条件筛选 + 分页。不记录密码与密文。

    `offset` 保留旧链接语义（``?offset=50``），新页面用 `page` / `page_size`；
    两者都夹到 `[0, total]`，避免超大值在绑 SQLite 参数时抛 OverflowError → 500。
    """
    range_value = range_ if range_ in _AUDIT_RANGES else "7d"
    range_start = ""
    if range_value != "all":
        days = 7 if range_value == "7d" else 30
        start = datetime.now().astimezone().date() - timedelta(days=days)
        range_start = f"{start.isoformat()}T00:00:00"

    total = audit_dao.count(
        conn, range_start=range_start, action=action, actor=actor,
        project=project, ip=ip,
    )
    offset = max(0, min(
        (page - 1) * page_size if offset is None else offset, total
    ))
    page = offset // page_size + 1
    pages = max(1, (total + page_size - 1) // page_size)
    entries = audit_dao.list_recent(
        conn, limit=page_size, offset=offset, range_start=range_start,
        action=action, actor=actor, project=project, ip=ip,
    )
    names = {row.id: row.username for row in users_dao.list_all(conn)}
    projects = {
        p.slug: p.name for p in projects_dao.list_visible(scope, conn=conn)
    }
    return render(
        request,
        "admin_audit.html",
        active="admin_audit",
        entries=_audit_rows(entries, names),
        total=total,
        pages=pages,
        page=page,
        page_size=page_size,
        offset=offset,
        range_value=range_value,
        action=action,
        actor=actor,
        project=project,
        ip=ip,
        action_options=audit_dao.ACTION_LABELS,
        actor_options=names,
        project_options=projects,
    )
