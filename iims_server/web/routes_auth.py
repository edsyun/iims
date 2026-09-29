# iims_server/web/routes_auth.py
"""登录 / 登出。

登录页的 CSRF 用**双提交 + 签名**（登录前没有会话可绑定）：cookie 里放签名过的随机串，
表单里放同一个值，POST 时两者都要通过。

会话 cookie：``HttpOnly``（JS 读不到）+ ``SameSite=Lax`` + 经 https 时 ``Secure``。
登录成功/失败都写审计（多用户系统必须能追责）。
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import auth as server_auth
from ..dao import audit as audit_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from . import deps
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
    user_agent = request.headers.get("user-agent", "")
    try:
        user = server_auth.authenticate(conn, username, password)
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

    ttl_hours = settings_dao.get_int(conn, "session_hours")
    session = sessions_dao.create(
        conn, user_id=user.id, ttl_hours=ttl_hours, ip=ip, user_agent=user_agent
    )
    audit_dao.record(
        conn, action="login", user_id=user.id, object_type="user", object_id=user.id, ip=ip
    )
    target = "/me" if user.must_change_password else _safe_next(next)
    # target 是合法站内路径（_safe_next 已白名单式判过），按 context_path 补成绝对路径。
    response = RedirectResponse(deps.context_url(request, target), status_code=303)
    _set_session_cookie(
        response, request, server_auth.sign_session_id(session.id, master_key), ttl_hours
    )
    response.delete_cookie(deps.CSRF_COOKIE, path=request.app.state.context_path or "/")
    # 顺手清掉历史 path 上的旧会话 cookie：不清的话它会一直盖住刚写的这份（见 _legacy_cookie_path）。
    _clear_legacy_cookies(response, request)
    return response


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
