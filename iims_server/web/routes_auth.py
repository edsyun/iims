# iims_server/web/routes_auth.py
"""登录 / 登出。

登录页的 CSRF 用**双提交 + 签名**（登录前没有会话可绑定）：cookie 里放签名过的随机串，
表单里放同一个值，POST 时两者都要通过。

会话 cookie：``HttpOnly``（JS 读不到）+ ``SameSite=Lax`` + 经 https 时 ``Secure``。
登录成功/失败都写审计（多用户系统必须能追责）。
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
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


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else ""


def _safe_next(target: str) -> str:
    """只接受站内路径：挡掉 ``https://evil``、协议相对的 ``//evil``，以及 ``/\\evil``。

    最后一条容易漏：WHATWG URL 在 http(s) 下把反斜杠当斜杠解析，于是
    ``Location: /\\evil.example`` 会被浏览器解析成 ``http://evil.example/``——
    与 ``//evil`` 完全等价，同样能把用户送出站。实测
    ``new URL("/\\\\evil.example/", "http://iims.internal/login")`` → ``http://evil.example/``。
    """
    target = (target or "").strip()
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return "/"


def _set_session_cookie(response, request: Request, token: str, ttl_hours: int) -> None:
    response.set_cookie(
        deps.SESSION_COOKIE,
        token,
        max_age=ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path="/",
    )


def _set_csrf_cookie(response, request: Request, token: str) -> None:
    response.set_cookie(
        deps.CSRF_COOKIE,
        token,
        max_age=_CSRF_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path="/",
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
    if rotate:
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

    ip = _client_ip(request)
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
    response = RedirectResponse(target, status_code=303)
    _set_session_cookie(
        response, request, server_auth.sign_session_id(session.id, master_key), ttl_hours
    )
    response.delete_cookie(deps.CSRF_COOKIE, path="/")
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
    if not server_auth.csrf_matches(csrf_token, session.csrf_token):
        raise HTTPException(status_code=400, detail="表单已过期，请重新登录")
    sessions_dao.revoke(conn, session.id)
    audit_dao.record(conn, action="logout", user_id=user.id, ip=_client_ip(request))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(deps.SESSION_COOKIE, path="/")
    return response
