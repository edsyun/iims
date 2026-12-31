# iims_server/web/routes_auth.py
"""登录 / 登出。

登录页的 CSRF 用**双提交 + 签名**（登录前没有会话可绑定）：cookie 里放签名过的随机串，
表单里放同一个值，POST 时两者都要通过。

会话 cookie：``HttpOnly``（JS 读不到）+ ``SameSite=Lax`` + 经 https 时 ``Secure``。
登录成功/失败都写审计（多用户系统必须能追责）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import auth as server_auth
from .. import mfa
from ..core import auth as core_auth
from ..dao import api_tokens
from ..dao import audit as audit_dao
from ..dao import mfa as mfa_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import users as users_dao
from ..models import User
from . import deps, rate_limit
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 登录页 CSRF 的有效期（1 小时足够，过期就刷新页面）
_CSRF_MAX_AGE = 3600


def _safe_next(target: str) -> str:
    """只接受站内路径。**白名单式拒绝**，不依赖框架是否给 Location 转义。

    拒绝四类：

    1. 不以 ``/`` 开头（``https://evil``、``javascript:...``）；
    2. 协议相对（``//evil``）；
    3. 含反斜杠（``/\\evil``）——WHATWG URL 在 http(s) 下把 ``\\`` 当 ``/`` 解析；
    4. **含 ASCII 控制字符或空白**（``/\\t/evil``、``/\\n//evil``）：WHATWG 解析器会在
       解析前**剥掉** tab/LF/CR，于是 ``/\\t//evil`` 会变成 ``//evil`` 再变成 ``http://evil/``。

    第 4 条为什么不靠"Starlette 会把 Location 转义成 %09"：评审实测当前确实如此
    （``Location: /%09/evil.example/``，且浏览器不会先百分号解码再解析 authority），
    所以**今天**没有可复现的越权跳转；但那等于把安全寄托在框架实现细节上，
    哪天有人直接写 ``Location`` 头或者换了框架，它就变成真的开放重定向。
    这里自己判死，代价一行。
    """
    target = (target or "").strip()
    if not target.startswith("/") or target.startswith("//"):
        return "/"
    if "\\" in target:
        return "/"
    if any(char < " " or char == "\x7f" for char in target):
        return "/"
    return target


def _legacy_cookie_path(request: Request) -> str | None:
    """需要顺手清理的**历史 cookie path**；没有则 ``None``。

    `cdbfc5f` 把会话 / CSRF cookie 的 ``Path`` 从 ``/`` 改成 context path（如 ``/iims``），
    但浏览器**不会**丢弃旧的那份：之后每个 ``/iims/...`` 请求都同时带新旧两个同名 cookie，
    服务端解析到的是**旧的那个** ⇒ 登录 POST 即使成功（303），下一个请求也认不出会话，又被
    弹回登录页；重复登录多少次都一样，而 ``logout`` 按新 path 删也删不到它。症状就是
    "本地起来后登录一直跳回登录页"，只有手清浏览器 cookie 才能恢复。

    根路径部署（``context_path`` 为空）时 cookie 的 path 本来就是 ``/``，**什么都不能清**
    —— 清它会把刚写的那份一起删掉。
    """
    path = request.app.state.context_path or "/"
    return "/" if path != "/" else None


def _clear_legacy_cookies(response, request: Request) -> bool:
    """把历史 path 上的会话 / CSRF cookie 删掉；返回"这次清过没有"。

    调用方据此决定要不要重写当前 path 的 CSRF cookie：旧的被删掉之后浏览器就只剩新的那一份，
    若新那份不存在，表单里带回来的 token 就对不上 cookie 了（比原 bug 更难查）。
    """
    legacy = _legacy_cookie_path(request)
    if legacy is None:
        return False
    for name in (deps.SESSION_COOKIE, deps.CSRF_COOKIE):
        response.delete_cookie(name, path=legacy)
    return True


def _set_session_cookie(response, request: Request, token: str, ttl_hours: int) -> None:
    response.set_cookie(
        deps.SESSION_COOKIE,
        token,
        max_age=ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path=request.app.state.context_path or "/",
    )


def _set_csrf_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        deps.CSRF_COOKIE,
        token,
        max_age=_CSRF_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path=request.app.state.context_path or "/",
    )


def _login_csrf_token(request: Request) -> tuple[str, bool]:
    """取这次要写进表单的登录 CSRF token，返回 ``(token, 是否需要回写 cookie)``。

    **为什么必须显式取用**：登录前没有会话，``rendering.render()`` 从
    ``request.state.csrf_token`` 注入的是空串，隐藏域会渲染成 ``value=""``；真实浏览器
    提交的就是这个空值，于是 ``csrf_matches("", cookie)`` 必然 False → 400，
    **登录直接不可能**。测试若从 cookie 取 token 就会把这个问题藏起来。

    **为什么优先复用请求里仍然有效的 cookie**：双提交要求表单值 == cookie 值。
    "密码错 → 再试一次"时页面会重新渲染，如果换发新 token 而浏览器还带着旧 cookie，
    第二次提交又会失败。只有 cookie 缺失/过期/被改时才新签一个并回写。
    """
    existing = request.cookies.get(deps.CSRF_COOKIE, "")
    if server_auth.verify_csrf_token(
        existing, request.app.state.master_key, max_age_seconds=_CSRF_MAX_AGE
    ):
        return existing, False
    return server_auth.sign_csrf_token(request.app.state.master_key), True


def _render_login(request: Request, *, error: str, username: str, next_url: str, status: int = 200):
    token, rotate = _login_csrf_token(request)
    response = render(
        request,
        "login.html",
        error=error,
        username=username,
        next=next_url,
        active="login",
        # 显式传入：``render()`` 的 setdefault 对匿名请求只会给空串（见 _login_csrf_token）
        csrf_token=token,
    )
    response.status_code = status
    # ⚠️ 清理**必须无条件调用**（不能写成 `if rotate or _clear_legacy_cookies(...)`）：
    # `or` 会短路，`rotate=True` 时清理根本不会执行 —— 正是这条用例当场抓到的写法错误。
    cleared = _clear_legacy_cookies(response, request)
    # 清掉历史 path 上的旧 cookie 之后必须保证当前 path 这份存在且有值（见 _clear_legacy_cookies）：
    # 否则表单带回来的 token 在 cookie 里找不到，登录直接 400「表单已过期」。
    if rotate or cleared:
        _set_csrf_cookie(response, request, token)
    return response


@router.get("/login")
def login_form(request: Request, next: str = "/"):
    return _render_login(request, error="", username="", next_url=_safe_next(next))


@router.post("/login")
def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(""),
    next: str = Form("/"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    master_key = request.app.state.master_key
    cookie_token = request.cookies.get(deps.CSRF_COOKIE, "")
    if not (
        server_auth.verify_csrf_token(cookie_token, master_key, max_age_seconds=_CSRF_MAX_AGE)
        and server_auth.csrf_matches(csrf_token, cookie_token)
    ):
        return _render_login(
            request,
            error="表单已过期或校验失败，请重新提交",
            username=username,
            next_url=_safe_next(next),
            status=400,
        )

    ip = deps.client_ip(request)
    source_ip = deps.normalized_ip(ip) or "unknown"
    if not rate_limit.allow_login(conn, source_ip):
        return _render_login(
            request,
            error="登录请求过于频繁，请稍后重试",
            username=username,
            next_url=_safe_next(next),
            status=429,
        )
    user_agent = request.headers.get("user-agent", "")
    try:
        # **密码步**：只推进到"可以进入受限态"，不记 last_login_at、不签发会话
        user = server_auth.authenticate_password(conn, username, password)
    except (
        server_auth.InvalidCredentials,
        server_auth.AccountLocked,
        server_auth.AccountDisabled,
    ) as exc:
        audit_dao.record(
            conn,
            action="login_failed",
            object_type="user",
            object_id=server_auth.normalize_username(username),
            detail={"reason": type(exc).__name__},
            ip=ip,
        )
        return _render_login(request, error=str(exc), username=username, next_url=_safe_next(next))

    requirement = mfa.login_requirement(conn, user)
    if requirement == mfa.REQUIRE_SESSION:
        # 准备模式 + 从未绑定：沿用密码登录（存量兼容）。**不是**"第二因子可跳过"——
        # 已绑定用户无论全局什么模式都会走下面的挑战分支。
        response = _grant_full_session(
            request, conn, user, ip=ip, user_agent=user_agent, next_url=_safe_next(next)
        )
        return response

    if requirement == mfa.REQUIRE_LOGIN:
        # 已有因子：先验证第二因子，再处理首登改密（PRD §4.1）
        challenge = _new_challenge(request, conn, user, purpose=mfa_dao.PURPOSE_LOGIN)
        return _stepup_redirect(request, challenge, "/login/step-up")

    # 需要绑定：未绑定且要求首登改密的账号**先改密再绑定**（PRD §4.1）
    if user.must_change_password:
        challenge = _new_challenge(
            request,
            conn,
            user,
            purpose=mfa_dao.PURPOSE_PASSWORD,
            next_step="bind",
        )
        return _stepup_redirect(request, challenge, "/login/step-up/password")
    challenge = _new_challenge(request, conn, user, purpose=mfa_dao.PURPOSE_BIND)
    return _stepup_redirect(request, challenge, "/login/step-up/bind")


# ---------- 受限登录态（组合鉴别第二步）----------


def _new_challenge(
    request: Request,
    conn: sqlite3.Connection,
    user: User,
    *,
    purpose: str,
    next_step: str = "",
):
    """建一个受限挑战。CSRF token 由**挑战**持有（受限态还没有会话）。"""
    current = mfa.policy(conn)
    return mfa_dao.create_challenge(
        conn,
        user_id=user.id,
        purpose=purpose,
        csrf_token=server_auth.sign_csrf_token(request.app.state.master_key),
        ttl_minutes=current.challenge_ttl_minutes,
        ip=deps.client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
        next_step=next_step,
    )


def _set_stepup_cookie(response, request: Request, challenge_id: str, ttl_minutes: int) -> None:
    """写受限态 cookie：与会话 cookie 同名属性、**不同名**。

    ``max_age`` 用挑战 TTL（而不是签名上限 10 分钟）：cookie 活得比挑战久没有意义，
    只会让"明明过期了却还带着 cookie"的排障变复杂。
    """
    response.set_cookie(
        deps.STEPUP_COOKIE,
        server_auth.sign_stepup_id(challenge_id, request.app.state.master_key),
        max_age=max(60, int(ttl_minutes) * 60),
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path=request.app.state.context_path or "/",
    )


def _stepup_redirect(request: Request, challenge, target: str) -> RedirectResponse:
    response = RedirectResponse(deps.context_url(request, target), status_code=303)
    _set_stepup_cookie(
        response,
        request,
        challenge.id,
        _challenge_ttl_minutes(challenge),
    )
    # 受限态与完整会话互斥：进受限态就把会话 cookie 清掉，避免"半登录"两套凭据并存。
    response.delete_cookie(deps.SESSION_COOKIE, path=request.app.state.context_path or "/")
    return response


def _challenge_ttl_minutes(challenge) -> int:
    """从挑战行反推 TTL（分钟），用于 cookie ``max_age``。

    刻意不在路由里再读一次策略：策略可能在挑战创建后被改（管理员调小 TTL），
    那时 cookie 活得比挑战久只会制造"看着还有效、其实已过期"的排障噪声。
    """
    from ..models import parse_text

    created = parse_text(getattr(challenge, "created_at", ""))
    expires = parse_text(getattr(challenge, "expires_at", ""))
    if created is None or expires is None:
        return 5
    return max(1, int((expires - created).total_seconds() // 60))


def _attach_session(
    response,
    request: Request,
    conn: sqlite3.Connection,
    user: User,
    *,
    ip: str,
    user_agent: str,
) -> None:
    """在**给定响应**上挂完整会话（建 session 行 + 写 cookie + 记审计）。

    抽出来是为了让"绑定成功后展示恢复码"那一页也能带上会话：恢复码必须与登录成功
    在**同一个响应**里交付，否则用户点完"我已保存"就掉回登录页，还得再输一次验证码。
    """
    ttl_hours = settings_dao.get_int(conn, "session_hours")
    session = sessions_dao.create(
        conn, user_id=user.id, ttl_hours=ttl_hours, ip=ip, user_agent=user_agent
    )
    audit_dao.record(
        conn, action="login", user_id=user.id, object_type="user", object_id=user.id, ip=ip
    )
    _set_session_cookie(
        response,
        request,
        server_auth.sign_session_id(session.id, request.app.state.master_key),
        ttl_hours,
    )
    response.delete_cookie(deps.CSRF_COOKIE, path=request.app.state.context_path or "/")
    response.delete_cookie(deps.STEPUP_COOKIE, path=request.app.state.context_path or "/")
    _clear_legacy_cookies(response, request)


def _grant_full_session(
    request: Request,
    conn: sqlite3.Connection,
    user: User,
    *,
    ip: str,
    user_agent: str,
    next_url: str = "/",
):
    """签发**完整**会话并 303 跳转。

    只在"密码 + 第二因子都通过"或"准备模式下从未绑定"时调用。会话 id **新生成**，
    绝不复用挑战 id（MFA-03：旧挑战不能继续兑换成会话）。
    """
    target = "/me" if user.must_change_password else _safe_next(next_url)
    response = RedirectResponse(deps.context_url(request, target), status_code=303)
    _attach_session(
        response, request, conn, user, ip=ip, user_agent=user_agent
    )
    return response


def _stepup_fail(request: Request, template: str, message: str, status: int = 200, **extra):
    """受限态表单校验失败：原地重渲染（200），CSRF 不过才 400（与登录页同口径）。"""
    response = render(
        request,
        template,
        error=message,
        csrf_token=request.state.csrf_token,
        **extra,
    )
    response.status_code = status
    return response


@router.get("/login/step-up")
def stepup_form(
    request: Request,
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """第二步：输入 6 位验证码或一个恢复码。"""
    if stepup.purpose != mfa_dao.PURPOSE_LOGIN:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    return render(
        request,
        "login_stepup.html",
        active="login",
        csrf_token=stepup.csrf_token,
        username=stepup.user.username,
        recovery_remaining=mfa_dao.count_unused_recovery_codes(conn, stepup.user.id),
        error="",
        expires_at=stepup.challenge.expires_at,
    )


@router.post("/login/step-up")
def stepup_submit(
    request: Request,
    code: str = Form(""),
    csrf_token: str = Form(""),
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """校验第二因子；成功后按 MFA-03 换发**新的完整会话**。"""
    if stepup.purpose != mfa_dao.PURPOSE_LOGIN:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    deps.check_stepup_csrf(stepup, csrf_token)
    user = stepup.user
    ip = deps.client_ip(request)

    result = mfa.verify_factor(
        conn,
        user=user,
        challenge=stepup.challenge,
        code=code,
        master_key=request.app.state.master_key,
    )
    if not result.ok:
        audit_dao.record(
            conn,
            action="mfa_verify_failed",
            user_id=user.id,
            object_type="user",
            object_id=user.id,
            detail={"reason": result.reason, "locked": result.locked},
            ip=ip,
        )
        if result.locked:
            audit_dao.record(
                conn,
                action="mfa_locked",
                user_id=user.id,
                object_type="user",
                object_id=user.id,
                detail={"minutes": mfa.policy(conn).lock_minutes},
                ip=ip,
            )
            # 锁定后受限态立即失效：留着挑战只会让用户反复试到"挑战作废"的模糊提示
            _consume_quietly(conn, stepup.id)
            response = RedirectResponse(deps.context_url(request, "/login"), status_code=303)
            response.delete_cookie(deps.STEPUP_COOKIE, path=request.app.state.context_path or "/")
            return response
        return _stepup_fail(
            request,
            "login_stepup.html",
            result.reason,
            username=user.username,
            recovery_remaining=mfa_dao.count_unused_recovery_codes(conn, user.id),
            expires_at=stepup.challenge.expires_at,
        )

    audit_dao.record(
        conn,
        action="mfa_verified",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        detail={"method": result.method},
        ip=ip,
    )
    if result.unlocked:
        # MFA-05 要求“锁定与解锁有审计”：锁定是显式事件，解锁在验证成功时补记。
        audit_dao.record(
            conn,
            action="mfa_unlocked",
            user_id=user.id,
            object_type="user",
            object_id=user.id,
            ip=ip,
        )
    # 首登改密：第二因子已过，先改密再签发会话（PRD §4.1 的顺序）
    if user.must_change_password:
        if not _consume_quietly(conn, stepup.id):
            raise deps.StepUpRequired("受限登录态已失效，请重新登录")
        challenge = _new_challenge(
            request, conn, user, purpose=mfa_dao.PURPOSE_PASSWORD, next_step="session"
        )
        return _stepup_redirect(request, challenge, "/login/step-up/password")

    # 挑战**一次性**：并发两次提交同一个挑战时只有一次能拿到会话（MFA-02/03）
    if not _consume_quietly(conn, stepup.id):
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    return _grant_full_session(
        request,
        conn,
        user,
        ip=ip,
        user_agent=request.headers.get("user-agent", ""),
    )


def bind_challenge_redirect(request: Request, conn: sqlite3.Connection, user: User):
    """自助绑定/更换验证器的入口：建 bind 挑战并跳到绑定页。

    ``/me`` 的"绑定验证器""更换验证器"两个按钮用它。许可在绑定页解析（那里才知道
    该用户是首次绑定还是更换），所以这里**不校验许可**——没有许可的用户会停在
    绑定页的许可输入框，而不是看到一个"什么都不发生"的跳转。
    """
    challenge = _new_challenge(request, conn, user, purpose=mfa_dao.PURPOSE_BIND)
    return _stepup_redirect(request, challenge, "/login/step-up/bind")


def _consume_quietly(conn: sqlite3.Connection, challenge_id: str) -> bool:
    """消费挑战；已消费返回 False（不抛异常，调用方决定怎么提示）。"""
    return mfa_dao.consume_challenge(conn, challenge_id)


@router.get("/login/step-up/password")
def stepup_password_form(
    request: Request,
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
):
    """受限态改密页（**专用路由**，不扩大 `must_change_password` 白名单）。"""
    if stepup.purpose != mfa_dao.PURPOSE_PASSWORD:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    return render(
        request,
        "login_stepup_password.html",
        active="login",
        csrf_token=stepup.csrf_token,
        username=stepup.user.username,
        error="",
    )


@router.post("/login/step-up/password")
def stepup_password_submit(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """受限态强制改密；完成后按 ``next_step`` 继续（签发会话 / 进入绑定）。"""
    if stepup.purpose != mfa_dao.PURPOSE_PASSWORD:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    deps.check_stepup_csrf(stepup, csrf_token)
    user = stepup.user

    def fail(message: str):
        return _stepup_fail(
            request, "login_stepup_password.html", message, username=user.username
        )

    if new_password != confirm_password:
        return fail("两次输入的新密码不一致")
    if new_password == current_password:
        return fail("新密码不能与当前密码相同")
    try:
        matched = core_auth.verify_password_record(current_password, user.password)
    except ValueError:
        matched = False
    if not matched:
        return fail("当前密码不正确")

    try:
        record = server_auth.make_password_record(
            new_password,
            min_length=settings_dao.get_int(conn, "password_min_length"),
            require_letter_digit=settings_dao.get_bool(conn, "password_require_letter_digit"),
        )
    except server_auth.PasswordPolicyError as exc:
        return fail(str(exc))

    # 首登改密同样是密码轮换：先用旧密码/旧会话拿到的凭据必须在改密后失效。
    # 顺序与 `/me` 改密一致（先吊销、后设密）：中途失败是"会话全死、密码没变"，
    # 属于失败安全的一侧。
    sessions_dao.revoke_all_for_user(conn, user.id)
    api_tokens.revoke_all_for_user(conn, user.id)
    users_dao.set_password(conn, user.id, record, must_change_password=False)
    audit_dao.record(
        conn,
        action="change_password",
        user_id=user.id,
        object_type="user",
        object_id=user.id,
        # detail 保持空对象：`change_password` 的键集是既有审计契约（全空），
        # "这次是在受限态改的"由紧邻的 `mfa_verified` 事件表达，不新增第二种形状。
        ip=deps.client_ip(request),
    )
    if not _consume_quietly(conn, stepup.id):
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    fresh = users_dao.get(conn, user.id) or user
    if stepup.next_step == "bind":
        challenge = _new_challenge(
            request, conn, fresh, purpose=mfa_dao.PURPOSE_BIND
        )
        return _stepup_redirect(request, challenge, "/login/step-up/bind")
    return _grant_full_session(
        request,
        conn,
        fresh,
        ip=deps.client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )


@router.get("/login/step-up/bind")
def bind_form(
    request: Request,
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """绑定页：先凭许可生成种子，再确认验证码。

    **未取得许可不生成种子**（MFA-01：仅掌握密码/初始密码/旧会话不能抢绑）。
    刷新页面时若已存在未过期的待确认种子，则重新显示同一张二维码——不能换新的，
    否则用户手机里扫的和服务器上存的会是两个不同的种子。
    """
    if stepup.purpose != mfa_dao.PURPOSE_BIND:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    user = stepup.user
    secret = mfa.bind_secret_for_display(
        conn, user=user, master_key=request.app.state.master_key
    )
    context = {
        "active": "login",
        "csrf_token": stepup.csrf_token,
        "username": user.username,
        "error": "",
        "secret": "",
        "qr": "",
        "manual_key": "",
        "needs_permit": True,
        "reset_state": _factor_state(conn, user) == mfa_dao.STATE_RESET,
    }
    if secret:
        from .. import totp

        uri = totp.provisioning_uri(secret, username=user.username)
        context.update(
            needs_permit=False,
            secret=secret,
            manual_key=" ".join(
                secret[i : i + 4] for i in range(0, len(secret), 4)
            ),
            qr=totp.qr_data_uri(uri),
        )
    return render(request, "login_bind.html", **context)


def _factor_state(conn: sqlite3.Connection, user: User) -> str:
    factor = mfa_dao.get_factor(conn, user.id)
    return factor.state if factor is not None else "none"


def _permit_purpose(conn: sqlite3.Connection, user: User) -> str:
    """该用户当前能接受哪种许可。

    **已绑定（含待重绑）的账号只接受重绑许可**：否则一个"首次绑定"许可就能被用来
    悄悄替换掉用户正在使用的验证器——那等于绕过了"更换验证器需重新验证当前因子"。
    """
    state = _factor_state(conn, user)
    return "rebind" if state in (mfa_dao.STATE_ACTIVE, mfa_dao.STATE_RESET) else "initial_bind"


@router.post("/login/step-up/bind")
def bind_submit(
    request: Request,
    action: str = Form(""),
    permit: str = Form(""),
    code: str = Form(""),
    csrf_token: str = Form(""),
    stepup: deps.StepUpContext = Depends(deps.get_stepup),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """``action=permit`` 用许可换取种子；``action=confirm`` 提交验证码完成绑定。"""
    if stepup.purpose != mfa_dao.PURPOSE_BIND:
        raise deps.StepUpRequired("受限登录态已失效，请重新登录")
    deps.check_stepup_csrf(stepup, csrf_token)
    user = stepup.user
    ip = deps.client_ip(request)
    reset_state = _factor_state(conn, user) == mfa_dao.STATE_RESET
    permit_purpose = _permit_purpose(conn, user)

    if action == "confirm":
        # 许可行由"换种子"那一步记在会话外：确认时用最近一条未核销许可的 id。
        # 不用 cookie 传 id——那是可伪造的输入；查不到就说明流程被跳过。
        permit_row = _pending_permit(conn, user, permit_purpose)
        if permit_row is None:
            return _bind_error(request, stepup, conn, user, "绑定许可不可用，请重新获取")
        try:
            plaintext = mfa.confirm_binding(
                conn,
                user=user,
                code=code,
                permit_id=permit_row.id,
                master_key=request.app.state.master_key,
                challenge_id=stepup.id,
            )
        except mfa.CodeInvalid as exc:
            audit_dao.record(
                conn,
                action="mfa_bind_failed",
                user_id=user.id,
                object_type="user",
                object_id=user.id,
                detail={"reason": str(exc)},
                ip=ip,
            )
            return _bind_error(request, stepup, conn, user, str(exc))
        except mfa_dao.PermitInvalid as exc:
            return _bind_error(request, stepup, conn, user, str(exc))

        # 首次绑定完成即提升凭据版本（DAO 已做），这里吊销全部旧凭据（PRD §4.2）
        sessions_dao.revoke_all_for_user(conn, user.id)
        api_tokens.revoke_all_for_user(conn, user.id)
        audit_dao.record(
            conn,
            action="mfa_bound",
            user_id=user.id,
            object_type="user",
            object_id=user.id,
            detail={"purpose": permit_purpose},
            ip=ip,
        )
        if not _consume_quietly(conn, stepup.id):
            raise deps.StepUpRequired("受限登录态已失效，请重新登录")
        fresh = users_dao.get(conn, user.id) or user
        # 恢复码只在这一次显示：页面直接带会话（见 `_attach_session` 的说明），
        # 用户点"我已保存"之后就是正常登录态，不必再输一次验证码。
        response = _recovery_codes_page(request, fresh, plaintext)
        _attach_session(
            response,
            request,
            conn,
            fresh,
            ip=ip,
            user_agent=request.headers.get("user-agent", ""),
        )
        return response

    # action=permit（默认）
    try:
        permit_row = mfa.resolve_permit(
            conn, user=user, token=permit, purpose=permit_purpose
        )
    except mfa_dao.PermitInvalid as exc:
        audit_dao.record(
            conn,
            action="mfa_bind_failed",
            user_id=user.id,
            object_type="user",
            object_id=user.id,
            detail={"reason": "permit_invalid"},
            ip=ip,
        )
        return _bind_error(request, stepup, conn, user, str(exc))
    try:
        secret, _uri, qr = mfa.start_binding(
            conn, user=user, permit=permit_row, master_key=request.app.state.master_key
        )
    except PermissionError as exc:
        return _bind_error(request, stepup, conn, user, str(exc))

    return render(
        request,
        "login_bind.html",
        active="login",
        csrf_token=stepup.csrf_token,
        username=user.username,
        error="",
        secret=secret,
        manual_key=" ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
        qr=qr,
        needs_permit=False,
        reset_state=reset_state,
    )


def _pending_permit(conn: sqlite3.Connection, user: User, purpose: str):
    """取该用户当前用途下**最近一条**未核销未过期的许可行（确认绑定时用）。

    为什么不从表单/cookie 传 id：那是客户端输入，可伪造。服务端自己查"该用户当前
    待核销的许可"，把"用哪个许可"变成服务端事实。
    """
    row = conn.execute(
        "SELECT * FROM mfa_bind_permit WHERE user_id = ? AND purpose = ? "
        "AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1",
        (user.id, purpose),
    ).fetchone()
    if row is None:
        return None
    from ..models import parse_text

    expires = parse_text(row["expires_at"])
    if expires is None or expires <= datetime.now().astimezone():
        return None
    if int(row["credential_version"] or 0) != user.credential_version:
        return None
    return mfa_dao.PermitRow(
        id=row["id"],
        user_id=row["user_id"],
        purpose=row["purpose"],
        credential_version=int(row["credential_version"] or 0),
        issued_by=row["issued_by"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        consumed_at=row["consumed_at"],
    )


def _bind_error(request: Request, stepup, conn: sqlite3.Connection, user: User, message: str):
    """绑定失败：回到绑定页。若已有待确认种子则继续显示同一张二维码。"""
    secret = mfa.bind_secret_for_display(
        conn, user=user, master_key=request.app.state.master_key
    )
    context = {
        "active": "login",
        "csrf_token": stepup.csrf_token,
        "username": user.username,
        "error": message,
        "secret": "",
        "qr": "",
        "manual_key": "",
        "needs_permit": True,
        "reset_state": _factor_state(conn, user) == mfa_dao.STATE_RESET,
    }
    if secret:
        from .. import totp

        context.update(
            needs_permit=False,
            secret=secret,
            manual_key=" ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
            qr=totp.qr_data_uri(totp.provisioning_uri(secret, username=user.username)),
        )
    return render(request, "login_bind.html", **context)


def _recovery_codes_page(request: Request, user: User, codes: list[str]):
    """绑定成功后的恢复码展示页（**唯一一次**明文展示）。

    直接返回 200 而不是 303 重定向：恢复码明文只存在于这一次响应里，一旦重定向就丢了。
    页面上不放任何自动跳转，用户必须主动点"我已保存"。
    """
    return render(
        request,
        "login_recovery_codes.html",
        active="login",
        username=user.username,
        codes=codes,
        csrf_token="",
    )


# ---------- 近期再鉴别（M2 设计 §7）：高风险操作的 5 分钟窗口 ----------


def _reauth_context(
    request: Request,
    user: User,
    conn: sqlite3.Connection,
    *,
    next_url: str = "",
    error: str = "",
) -> dict:
    factor_state = _factor_state(conn, user)
    return {
        "active": "reauth",
        "csrf_token": request.state.csrf_token,
        "username": user.username,
        "next_url": _safe_next(next_url),
        "has_factor": factor_state == mfa_dao.STATE_ACTIVE,
        "error": error,
    }


@router.get("/reauth")
def reauth_form(
    request: Request,
    next: str = "",
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """再鉴别页：密码 + 当前第二因子（未绑定的准备模式账号仅密码）。

    ``next`` 可能是**带部署前缀**的旧链接（历史书签、外部构造的表单），先剥一层再交给
    ``_reauth_context``；否则隐藏域会把前缀原样带回去，提交后拼成双前缀并 404（issue #1）。
    """
    return render(
        request,
        "reauth.html",
        **_reauth_context(
            request, user, conn, next_url=deps.strip_context_path(request, next)
        ),
    )


@router.post("/reauth")
def reauth_submit(
    request: Request,
    password: str = Form(""),
    code: str = Form(""),
    next: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """验证密码 + 第二因子，成功后只给**当前会话**续 5 分钟窗口。

    失败方向：密码错、验证码错、账号锁定、强制模式下未绑定，一律停在原页并写
    ``reauth_failed`` 审计；**验证码/密码绝不进审计 detail**。
    """
    deps.check_csrf(request, csrf_token)
    # 先剥前缀再进 _safe_next：剥完可能露出 ``//evil``，必须让白名单式校验重新过一遍。
    next_url = _safe_next(deps.strip_context_path(request, next))

    def fail(message: str, reason: str):
        audit_dao.record(
            conn,
            action="reauth_failed",
            user_id=user.id,
            detail={"reason": reason},
            ip=deps.client_ip(request),
        )
        return render(
            request,
            "reauth.html",
            **_reauth_context(request, user, conn, next_url=next_url, error=message),
        )

    if user.is_locked():
        return fail("账号已被锁定，请稍后再试或联系管理员", "locked")
    try:
        matched = core_auth.verify_password_record(password, user.password)
    except ValueError:
        matched = False
    if not matched:
        # 再鉴别也是密码校验：失败必须计入**密码**失败计数并可能锁定账号，
        # 否则持有被盗会话的一方可以在 /reauth 上无限试密码（那正是 M2 要防的）。
        users_dao.register_failure(
            conn,
            user.id,
            threshold=settings_dao.get_int(conn, "login_max_failures"),
            lock_minutes=settings_dao.get_int(conn, "login_lock_minutes"),
        )
        return fail("当前密码不正确", "password")

    # 密码证明成功：清密码计数（与登录的密码步同口径），不动 MFA 计数/锁定。
    users_dao.register_password_step_success(conn, user.id)
    factor_state = _factor_state(conn, user)
    method = "password"
    unlocked = False
    if factor_state == mfa_dao.STATE_ACTIVE:
        result = mfa.verify_with_one_off_challenge(
            conn,
            user=user,
            code=code,
            csrf_token=request.state.csrf_token,
            ip=deps.client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
            master_key=request.app.state.master_key,
        )
        if not result.ok:
            return fail(result.reason, "code")
        method = result.method
        unlocked = result.unlocked
    elif bool(getattr(request.state, "strict", False)):
        # 强制模式下完整会话必然经过第二因子（M1 登录判定）；走到这里说明会话是
        # 强制启用前遗留的——失败关闭，要求重新登录完成绑定。
        return fail("当前账号尚未完成组合鉴别绑定，不能执行高风险操作，请重新登录", "mfa_required")

    sessions_dao.mark_reauth(conn, request.state.session.id)
    audit_dao.record(
        conn,
        action="reauth_success",
        user_id=user.id,
        detail={"method": method},
        ip=deps.client_ip(request),
    )
    if unlocked:
        audit_dao.record(
            conn,
            action="mfa_unlocked",
            user_id=user.id,
            object_type="user",
            object_id=user.id,
            ip=deps.client_ip(request),
        )
    return RedirectResponse(deps.context_url(request, next_url), status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    csrf_token: str = Form(""),
    user=Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """登出：**先校验会话内 CSRF**，再吊销会话（防止被第三方站点强制登出）。"""
    session = request.state.session
    deps.check_csrf(request, csrf_token, message="表单已过期，请重新登录")
    sessions_dao.revoke(conn, session.id)
    audit_dao.record(conn, action="logout", user_id=user.id, ip=deps.client_ip(request))
    response = RedirectResponse(
        deps.context_url(request, "/login"), status_code=303
    )
    response.delete_cookie(
        deps.SESSION_COOKIE, path=request.app.state.context_path or "/"
    )
    # 登出必须把历史 path 那份也删掉，否则"点了退出却还是登录态 / 或者一直被迫跳登录页"。
    _clear_legacy_cookies(response, request)
    return response
