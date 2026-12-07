# iims_server/web/routes_home.py
"""首页（门户工作台）+ 个人设置（``/me`` 改密码与偏好）+ 关于页（``/about``）。

首页是**门户式工作台**：上半屏（问候区 / 行动三卡「待办 · 告警 · 系统消息」/
默认项目工作区或项目平铺）取数在 :mod:`iims_server.web.portal`；下半屏全局总览
（KPI / 图表 / 需要关注 / 项目台账，S1 授权表契约保留不动）取数在
:mod:`iims_server.web.overview`——两份上下文在 ``index`` 合并，项目台账行由
overview 传给 portal 复用，项目表一个请求只查一次。

``/me`` 是 ``must_change_password`` 那条链路的出口：``get_current_user`` 会把这类用户
303 到这里，所以它**必须**能被走到，否则用户会被钉在"改不了密码"的循环里。
``POST /me/default-project``（迁移 0036）是首页默认项目偏好的唯一写入点。
"""

from __future__ import annotations

import platform
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from iims_server import build_time, git_revision, version_string
from iims_server.core import auth as core_auth
from iims_server.core import secrets as core_secrets

from .. import auth as server_auth
from .. import db, mfa, paths, rbac, self_check
from ..dao import api_tokens
from ..dao import audit as audit_dao
from ..dao import mfa as mfa_dao
from ..dao import memberships as grants
from ..dao import projects as projects_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import users as users_dao
from ..dao.scope import Scope
from ..models import User
from . import deps, overview, portal
from .rendering import render

__all__ = ["router"]

router = APIRouter()


@router.get("/")
def index(
    request: Request,
    user: User = Depends(deps.get_current_user),
    roles: dict[str, str] = Depends(deps.get_roles),
    capabilities=Depends(deps.get_capabilities),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    pref_error: int = 0,
):
    """门户工作台：行动三卡 + 默认项目工作区（或平铺）+ 全局总览，全按 ``scope`` 过滤。

    ``scope`` 是**新加**的依赖：总览要汇总"我可见的项目"，而可见性只有这一个来源
    （AGENTS.md §2 第 9 条：路由层不许自己拼 project_id 列表）。
    ``pref_error`` 是设默认项目失败后重定向带回来的展示标记（``/?pref_error=1``），
    与 ``/me?changed=1`` 同款口径：不带任何状态，刷新后重看一遍不构成误导。
    """
    strict = bool(getattr(request.state, "strict", False))
    # M2：管理统计按能力裁剪，不看旧超管标志。准备模式下旧超管仍拿到全部能力，
    # 因此 `MANAGE_USERS in capabilities` 对两种模式都成立。
    summary = None
    if rbac.Capability.MANAGE_USERS in (capabilities or frozenset()):
        summary = {
            "users": users_dao.count(conn),
            "grants": len(grants.list_all(conn)),
            "audit": audit_dao.count(conn),
        }
    overview_ctx = overview.build(
        scope, conn, roles=roles, is_superadmin=user.is_superadmin and not strict
    )
    return render(
        request,
        "index.html",
        active="home",
        summary=summary,
        pref_error=bool(pref_error),
        **overview_ctx,
        **portal.build(
            scope,
            conn,
            user,
            project_rows=overview_ctx["projects"],
            # 全局系统消息：三类职责均持 VIEW_AUDIT_HEALTH；准备模式下旧超管仍在 capabilities 里。
            show_global_messages=(
                rbac.Capability.VIEW_AUDIT_HEALTH in (capabilities or frozenset())
            ),
        ),
    )


# ---------- 首页默认项目（迁移 0036）：/me 自助偏好 ----------


@router.post("/me/default-project")
def set_default_project(
    request: Request,
    project: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """设置 / 清除首页默认项目——用户**自己的偏好**，登录即可、不需要任何能力。

    与 ``/me`` POST 改密码同一既有口径：全局用户路由不进项目作用域越权扫描
    （语义钉在 ``tests/test_server_home_portal.py``）。**不写审计**：个人偏好、
    非状态变更、非安全动作（与 AI 解读缓存「纯缓存写入非状态变更不写审计」同款取舍）。

    校验三关：空串 = 清除回平铺；否则项目必须**存在 ∧ 在我 scope 内 ∧ 启用**
    （停用项目不许设为默认——门户聚焦区对停用项目没有可看的东西，且停用是
    服务端事实）。失败 303 回 ``/?pref_error=1``（展示标记，不带状态）；
    成功 303 回 ``/``。首页每次 GET 都会重新校验该偏好，授权随时被撤也安全。
    """
    deps.check_csrf(request, csrf_token)
    slug = (project or "").strip()
    if slug:
        usable = any(
            p.slug == slug and p.enabled for p in projects_dao.list_visible(scope, conn)
        )
        if not usable:
            return RedirectResponse(
                deps.context_url(request, "/?pref_error=1"), status_code=303
            )
    users_dao.set_default_project(conn, user.id, slug)
    return RedirectResponse(deps.context_url(request, "/"), status_code=303)


# ---------- 系统消息批量操作（迁移 0042） ----------


class _SystemMessageBody(BaseModel):
    """系统消息批量操作的请求体。"""

    keys: list[str]
    csrf_token: str = ""


@router.post("/api/system-messages/mark-read")
def system_messages_mark_read(
    request: Request,
    body: _SystemMessageBody,
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """批量标记系统消息已读（写入 read_at 时间戳）。

    登录即可（个人视角），不需要特殊能力。CSRF 校验。
    """
    deps.check_csrf(request, body.csrf_token or request.headers.get("X-CSRF-Token", ""))
    if not body.keys:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "INVALID_PARAMETER", "message": "keys 不能为空"}},
        )
    updated = self_check.mark_read(conn, body.keys)
    audit_dao.record(
        conn,
        action="system_messages_mark_read",
        user_id=user.id,
        object_type="system_message",
        object_id="",
        detail={"updated": updated, "keys": body.keys[:50]},
        ip=deps.client_ip(request),
    )
    return {"success": True, "updated_count": updated}


@router.post("/api/system-messages/archive")
def system_messages_archive(
    request: Request,
    body: _SystemMessageBody,
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """批量归档系统消息（设置 archived = 1）。

    登录即可（个人视角），不需要特殊能力。CSRF 校验。
    """
    deps.check_csrf(request, body.csrf_token or request.headers.get("X-CSRF-Token", ""))
    if not body.keys:
        return JSONResponse(
            status_code=400,
            content={"error": {"code": "INVALID_PARAMETER", "message": "keys 不能为空"}},
        )
    updated = self_check.mark_archived(conn, body.keys)
    audit_dao.record(
        conn,
        action="system_messages_archive",
        user_id=user.id,
        object_type="system_message",
        object_id="",
        detail={"updated": updated, "keys": body.keys[:50]},
        ip=deps.client_ip(request),
    )
    return {"success": True, "updated_count": updated}


# ---------- 个人设置：/me ----------


@router.get("/me")
def me_page(
    request: Request,
    user: User = Depends(deps.get_current_user),
    capabilities=Depends(deps.get_capabilities),
    changed: int = 0,
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """个人设置页（改密码的唯一入口，也是 ``must_change_password`` 的出口）。

    ``changed`` 是改密成功后重定向带回来的展示标记（``/me?changed=1``）：它**不带任何状态**，
    刷新后重看一遍「密码已更新。」不构成误导，也无从借它触发第二次改密。声明成 ``int``
    顺带把非数字值挡在路由外（422），页面里不会出现调用方给的字符串。
    """
    tokens = api_tokens.list_for_user(conn, user.id)
    return render(
        request,
        "me.html",
        user=user,
        capabilities=capabilities,
        active="me",
        tokens=tokens,
        new_token="",
        message="密码已更新。" if changed else "",
        error="",
        mfa_status=mfa.status_for(conn, user),
        mfa_new_codes=[],
    )


@router.post("/me")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """改密码；成功后**吊销全部会话并重新签发一个**给当前浏览器。

    为什么轮换会话必须两件事一起做：

    ① 密码泄露场景下，"改密码"的意义就是踢掉别人——只重签不吊销等于没踢；
    ② 顺手换掉会话 id 就挡掉了会话固定——只吊销不重签则把用户自己也踢下线。

    CSRF 用**会话内** token（不是登录前那种签名 token），失败时不做任何写操作。
    """
    deps.check_csrf(request, csrf_token)

    def fail(message: str):
        """校验不通过：原地重渲染表单（**200**）并把原因显示出来。

        ``csrf_token`` 由 ``render()`` 从 ``request.state`` 自动注入——此时会话还没动，
        用户可以直接重试，不必先刷新页面。

        刻意用 200 而不是 400：这是"表单内容不合法、请重填"，与登录页"密码错 → 200 重渲染"
        同一口径；400 只留给 CSRF 不过（表单已过期，重试也没用，必须先刷新页面）。
        """
        return render(
            request,
            "me.html",
            user=user,
            capabilities=request.state.capabilities,
            active="me",
            message="",
            error=message,
        )

    if new_password != confirm_password:
        return fail("两次输入的新密码不一致")
    if new_password == current_password:
        return fail("新密码不能与当前密码相同")
    try:
        matched = core_auth.verify_password_record(current_password, user.password)
    except ValueError:
        matched = False  # fail-closed：记录坏了就当当前密码不对
    if not matched:
        return fail("当前密码不正确")

    min_length = settings_dao.get_int(conn, "password_min_length")
    require_letter_digit = settings_dao.get_bool(conn, "password_require_letter_digit")
    try:
        record = server_auth.make_password_record(
            new_password, min_length=min_length, require_letter_digit=require_letter_digit
        )
    except server_auth.PasswordPolicyError as exc:
        return fail(str(exc))

    # 已知窗口：下面两个 DAO 各自开一层事务，而 ``db.transaction`` **不可嵌套**，
    # 进程若死在两次提交之间就会有一步没做。**顺序刻意是"先吊销、后改密码"**：
    #   - 先吊销后改密：中途挂了 → 会话全死、密码没变 → 用户重新登录即可（**失败安全**）；
    #   - 先改密后吊销：中途挂了 → 密码已变、别人的会话还活着 → 正是改密码想防的事（失败危险）。
    # 概率极小（两次本机 SQLite 提交之间是微秒级），但既然零成本，就选安全的那一侧。
    # 要根除这个窗口得加一个"一个事务里同时改密 + 吊销会话"的组合 DAO（跨 user / session 两张表，
    # 与"一个 DAO 函数一层事务"的约定冲突），留待 S2 统一处理。
    sessions_dao.revoke_all_for_user(conn, user.id)
    users_dao.set_password(conn, user.id, record, must_change_password=False)
    ttl_hours = settings_dao.get_int(conn, "session_hours")
    fresh = sessions_dao.create(
        conn,
        user_id=user.id,
        ttl_hours=ttl_hours,
        ip=deps.client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    audit_dao.record(
        conn,
        action="change_password",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        ip=deps.client_ip(request),
    )

    response = RedirectResponse(
        deps.context_url(request, "/me?changed=1"), status_code=303
    )
    response.set_cookie(
        deps.SESSION_COOKIE,
        server_auth.sign_session_id(fresh.id, request.app.state.master_key),
        max_age=ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path=request.app.state.context_path or "/",
    )
    return response


# ---------- 登录安全（组合鉴别 M1）：/me 自助入口 ----------


def _me_context(request: Request, user: User, conn: sqlite3.Connection, **extra) -> dict:
    """``me.html`` 的完整上下文（新增卡片时只改这一处，避免各路由漏传）。"""
    context = {
        "user": user,
        "capabilities": getattr(request.state, "capabilities", frozenset()),
        "active": "me",
        "tokens": api_tokens.list_for_user(conn, user.id),
        "new_token": "",
        "message": "",
        "error": "",
        "mfa_status": mfa.status_for(conn, user),
        "mfa_new_codes": [],
    }
    context.update(extra)
    return context


def _reauth_with_factor(
    request: Request,
    conn: sqlite3.Connection,
    user: User,
    code: str,
):
    """再鉴别：用当前因子验证一次（复用挑战表做失败计数与锁定）。

    为什么造一个 ``purpose='login'`` 的挑战而不是"裸验一次码"：失败计数、账号锁定、
    时间步防重放三件事都挂在挑战上（``mfa.verify_factor`` 的签名要求）。没有挑战就等于
    开了一条"不计失败次数"的验证旁路——攻击者可以拿它无限试码。
    """
    current = mfa.policy(conn)
    challenge = mfa_dao.create_challenge(
        conn,
        user_id=user.id,
        purpose=mfa_dao.PURPOSE_LOGIN,
        csrf_token=request.state.session.csrf_token,
        ttl_minutes=current.challenge_ttl_minutes,
        ip=deps.client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    result = mfa.verify_factor(
        conn,
        user=user,
        challenge=challenge,
        code=code,
        master_key=request.app.state.master_key,
    )
    if result.ok:
        mfa_dao.consume_challenge(conn, challenge.id)
        if result.unlocked:
            audit_dao.record(
                conn,
                action="mfa_unlocked",
                user_id=user.id,
                object_type="user",
                object_id=user.id,
                ip=deps.client_ip(request),
            )
    return result


@router.post("/me/mfa/bind")
def me_start_bind(
    request: Request,
    permit: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """开始绑定验证器：先核销许可资格，再进绑定页（种子在绑定页生成）。"""
    deps.check_csrf(request, csrf_token)
    try:
        mfa.resolve_permit(conn, user=user, token=permit, purpose="initial_bind")
    except mfa_dao.PermitInvalid as exc:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error=str(exc)),
        )
    audit_dao.record(
        conn,
        action="mfa_bind_started",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        # `self_service` 两条路径都写：键集合按**动作**固定，而不是按触发路径。
        # 导出/检索按动作取字段，少一个键会让下游拿到 KeyError。
        detail={"purpose": "initial_bind", "self_service": False},
        ip=deps.client_ip(request),
    )
    from .routes_auth import bind_challenge_redirect

    return bind_challenge_redirect(request, conn, user)


@router.post("/me/mfa/rebind")
def me_start_rebind(
    request: Request,
    password: str = Form(""),
    code: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更换验证器：**当前密码 + 当前因子**再鉴别通过后，自助签发重绑许可。

    PRD §4.3 第 2 条：自助更换验证器的门槛是"当前密码 + TOTP"，不是管理员许可。
    管理员签发只用于两种情况——从未绑定（首次绑定）和已被重置（因子不可用）。
    这两类账号在这里会被 ``issue_self_service_permit`` 挡住，错误信息把人指回
    "联系管理员签发绑定许可"。

    **旧因子在确认新因子之前一直有效**（候选种子单独存一列），所以中途放弃不会
    把用户锁在门外。确认成功后由绑定流程吊销全部会话与令牌。
    """
    deps.check_csrf(request, csrf_token)
    try:
        matched = core_auth.verify_password_record(password or "", user.password)
    except ValueError:
        matched = False  # fail-closed：记录损坏即拒绝（与登录同一判据）
    if not matched:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error="当前密码不正确"),
        )
    result = _reauth_with_factor(request, conn, user, code)
    if not result.ok:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error=result.reason),
        )
    try:
        permit_token, _row = mfa.issue_self_service_permit(conn, user=user)
    except PermissionError as exc:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error=str(exc)),
        )
    audit_dao.record(
        conn,
        action="mfa_bind_started",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        detail={"purpose": "rebind", "self_service": True},
        ip=deps.client_ip(request),
    )
    from .routes_auth import bind_challenge_redirect

    # 许可必须落到绑定挑战的 next_step 上：绑定确认时凭 ``_pending_permit`` 取回它。
    # 自助路径没有页面展示许可明文这一步（用户本来就已登录），所以直接进绑定页。
    return bind_challenge_redirect(request, conn, user)


@router.post("/me/mfa/recovery")
def me_regenerate_recovery(
    request: Request,
    current_password: str = Form(""),
    code: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """重发恢复码：当前密码 + 一个有效因子（TOTP 或恢复码）。

    只替换恢复码整组，**保留**现有 TOTP 种子（PRD §4.3 第 2 条）。
    """
    deps.check_csrf(request, csrf_token)
    try:
        matched = core_auth.verify_password_record(current_password, user.password)
    except ValueError:
        matched = False
    if not matched:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error="当前密码不正确"),
        )
    result = _reauth_with_factor(request, conn, user, code)
    if not result.ok:
        return render(
            request,
            "me.html",
            **_me_context(request, user, conn, error=result.reason),
        )
    codes = mfa.regenerate_recovery_codes(conn, user=user)
    # PRD v4 §4.3 第 2 条：重发恢复码也算凭据轮换，必须吊销已有会话与 Token，
    # 并换发新的 MFA 会话——只吊销 Token 会让被盗会话在重发后继续有效。
    sessions_dao.revoke_all_for_user(conn, user.id)
    api_tokens.revoke_all_for_user(conn, user.id)
    ttl_hours = settings_dao.get_int(conn, "session_hours")
    session = sessions_dao.create(
        conn,
        user_id=user.id,
        ttl_hours=ttl_hours,
        ip=deps.client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    fresh = users_dao.get(conn, user.id) or user
    # 当前页面要立刻用新会话的 CSRF token 渲染，否则表单提交会被旧 token 拒绝。
    request.state.session = session
    request.state.user = fresh
    request.state.csrf_token = session.csrf_token
    audit_dao.record(
        conn,
        action="mfa_recovery_regenerated",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        detail={"count": len(codes), "method": result.method},
        ip=deps.client_ip(request),
    )
    response = render(
        request,
        "me.html",
        **_me_context(
            request,
            fresh,
            conn,
            message="恢复码已重新生成，旧的已全部失效；已有会话与 API Token 均已吊销，已换发新会话。",
            mfa_new_codes=codes,
        ),
    )
    response.set_cookie(
        deps.SESSION_COOKIE,
        server_auth.sign_session_id(session.id, request.app.state.master_key),
        max_age=ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path=request.app.state.context_path or "/",
    )
    return response


# ---------- API Token（迁移 0031，2026-11-14 设计 §6）：/me 自助管理 ----------


def _me_with_token_error(request, user, conn, message: str):
    """令牌操作失败：原地重渲染 /me（**200**，与改密码表单校验同一口径）。"""
    tokens = api_tokens.list_for_user(conn, user.id)
    return render(
        request,
        "me.html",
        user=user,
        capabilities=request.state.capabilities,
        active="me",
        tokens=tokens,
        new_token="",
        message="",
        error=message,
    )


@router.post("/me/tokens")
def create_api_token(
    request: Request,
    name: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """创建 API Token：明文**只在本响应渲染一次**（设计 D-c）。

    名称必填（空 = 200 重渲染提示，与改密码表单同口径）；上限校验在 DAO
    （`TokenLimitError` 中文报错）。审计只记名称与**前缀**——明文与哈希绝不落审计。
    """
    deps.check_csrf(request, csrf_token)
    name = (name or "").strip()
    if not name:
        return _me_with_token_error(request, user, conn, "用途名称不能为空")
    try:
        issued = api_tokens.issue(conn, user.id, name)
    except api_tokens.TokenLimitError as exc:
        return _me_with_token_error(request, user, conn, str(exc))
    audit_dao.record(
        conn,
        action="api_token_created",
        user_id=user.id,
        object_type="api_token",
        object_id=str(issued["id"]),
        detail={"name": name, "prefix": issued["prefix"]},
        ip=deps.client_ip(request),
    )
    tokens = api_tokens.list_for_user(conn, user.id)
    return render(
        request,
        "me.html",
        user=user,
        capabilities=request.state.capabilities,
        active="me",
        tokens=tokens,
        new_token=issued["token"],
        message="",
        error="",
    )


@router.post("/me/tokens/{token_id}/revoke")
def revoke_api_token(
    request: Request,
    token_id: int,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """吊销自己的 API Token（属主校验在 DAO；非属主 / 已吊销 → no-op 提示）。"""
    deps.check_csrf(request, csrf_token)
    revoked = api_tokens.revoke(conn, user.id, token_id)
    if revoked:
        audit_dao.record(
            conn,
            action="api_token_revoked",
            user_id=user.id,
            object_type="api_token",
            object_id=str(token_id),
            detail={"token_id": token_id},
            ip=deps.client_ip(request),
        )
        message, error = "令牌已吊销。", ""
    else:
        message, error = "", "令牌不存在、不属于你或已吊销。"
    tokens = api_tokens.list_for_user(conn, user.id)
    return render(
        request,
        "me.html",
        user=user,
        capabilities=request.state.capabilities,
        active="me",
        tokens=tokens,
        new_token="",
        message=message,
        error=error,
    )


# ---------- 产品站点页：/site（免登录） ----------


@router.get("/site")
def product_site(request: Request):
    """产品站点页（**免登录**，匿名可看——页面是纯静态文案，无任何敏感数据）。

    模板 ``product.html`` 是独立整页（不继承 base.html、无控制台侧栏），
    母本为设计稿 ``docs/ui/ops-platform-home.html``；版本号走 Jinja 全局
    ``{{ version }}``，站内链接经 ``{{ context_path }}`` 拼接（登录 / 控制台入口）。
    """
    return render(request, "product.html")


# ---------- 关于：/about ----------


@router.get("/about")
def about(
    request: Request,
    user: User = Depends(deps.get_current_user),
    capabilities=Depends(deps.get_capabilities),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """版本与运维信息。

    **密钥指纹只给超管看**：指纹本身不泄密，但它是"备份里那把密钥对不对"的判据，
    属运维信息，普通用户没有理由看到。密钥读不到时如实显示「（密钥不可读）」——
    这页本来就是在运维出问题时看的，绝不能因此 500。
    """
    info = {
        "version": version_string(),
        "build_time": build_time() or "（开发环境直跑，无构建时间）",
        "revision": git_revision() or "（无 git 信息）",
        "python": platform.python_version(),
        "data_dir": str(paths.data_dir()),
        "reports_dir": str(paths.reports_dir()),
        "schema": db.schema_version(conn),
    }
    fingerprint = ""
    # M2：密钥指纹属系统级运维信息，改挂 MANAGE_SETTINGS（系统管理员）；
    # 准备模式下旧超管仍持全部能力，行为不变。
    if rbac.Capability.MANAGE_SETTINGS in (capabilities or frozenset()):
        try:
            fingerprint = core_secrets.key_fingerprint(
                core_secrets.load_key(paths.secret_key_file())
            )
        except core_secrets.SecretError:
            fingerprint = "（密钥不可读）"
    return render(
        request,
        "about.html",
        user=user,
        capabilities=capabilities,
        active="about",
        info=info,
        key_fingerprint=fingerprint,
    )

