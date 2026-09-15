# iims_server/web/deps.py
"""FastAPI 依赖：数据库连接、当前用户、行级 scope、能力校验。

这里是**唯一**构造 ``Scope`` 的地方（规格 §5.2 防线 2）：路由层不许自己拼 project_id 列表。
"""

from __future__ import annotations

import sqlite3
from typing import Iterator

from fastapi import Depends, Request

from .. import auth as server_auth
from .. import db, paths, rbac
from ..dao import memberships as grants
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao.scope import Scope
from ..models import User

__all__ = [
    "SESSION_COOKIE",
    "CSRF_COOKIE",
    "NotAuthenticated",
    "PasswordChangeRequired",
    "get_conn",
    "get_master_key",
    "get_current_user",
    "get_roles",
    "get_scope",
    "get_capabilities",
    "require_capability",
]

#: 会话 cookie 名（值是签名过的会话 id，**不含**用户信息）
SESSION_COOKIE = "iims_session"
#: 登录前的 CSRF 双提交 cookie（见 routes_auth）
CSRF_COOKIE = "iims_csrf"


class NotAuthenticated(Exception):
    """没有有效会话；异常处理器统一 303 到 /login。"""


class PasswordChangeRequired(Exception):
    """必须先改密码；异常处理器统一 303 到 /me。"""


def get_master_key(request: Request) -> bytes:
    """主密钥由 create_app 放进 app.state（测试可直接构造应用传入）。"""
    return request.app.state.master_key


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """每请求一个连接（单 worker，不需要连接池）。"""
    conn = db.connect(paths.db_file())
    try:
        yield conn
    finally:
        conn.close()


def get_current_user(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    master_key: bytes = Depends(get_master_key),
) -> User:
    """解析会话 cookie → 当前用户；失败抛 ``NotAuthenticated``。

    校验链条（任一环节不过都等于未登录）：签名 → 未过期 → 未吊销 → 用户仍启用。
    另外做**滑动过期**：通过校验就把到期时间往后推（规格 U3）。
    """
    token = request.cookies.get(SESSION_COOKIE, "")
    ttl_hours = settings_dao.get_int(conn, "session_hours")
    session_id = server_auth.unsign_session_id(
        token, master_key, max_age_seconds=ttl_hours * 3600
    )
    if not session_id:
        raise NotAuthenticated("会话无效或已过期")
    session = sessions_dao.get(conn, session_id)
    if session is None or session.revoked or session.is_expired():
        raise NotAuthenticated("会话无效或已过期")
    user = request.app.state.get_user(conn, session.user_id)
    if user is None or not user.enabled:
        raise NotAuthenticated("账号不可用")
    sessions_dao.extend(conn, session_id, ttl_hours=ttl_hours)
    roles = grants.roles_of(conn, user.id)
    request.state.session = session
    request.state.user = user
    request.state.csrf_token = session.csrf_token
    # 角色既给能力判断用，也缓存给 get_roles 复用——membership 每请求**只查一次**
    request.state.roles = roles
    request.state.capabilities = rbac.capabilities_for(user, roles=roles)
    if user.must_change_password and request.url.path not in ("/me", "/logout"):
        raise PasswordChangeRequired("请先修改初始密码")
    return user


def get_roles(
    request: Request,
    user: User = Depends(get_current_user),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, str]:
    """当前用户的 ``{project_id: role_code}``（超管也返回它，但权限判断走 is_superadmin）。

    ``get_current_user`` 已经查过一次并写进 ``request.state.roles``（它算能力时本来就要这份
    角色表）；这里直接复用，**不为第二个依赖再查一遍 membership**。``get_scope`` /
    ``get_capabilities`` 都依赖本函数，所以它们也不会各自重复查询。
    """
    cached = getattr(request.state, "roles", None)
    if cached is None:
        cached = grants.roles_of(conn, user.id)
        request.state.roles = cached
    return cached


def get_scope(
    user: User = Depends(get_current_user),
    roles: dict[str, str] = Depends(get_roles),
) -> Scope:
    """当前请求的行级可见范围——**唯一**来源（防线 2）。"""
    return rbac.scope_for_user(user, roles)


def get_capabilities(
    request: Request,
    user: User = Depends(get_current_user),
    roles: dict[str, str] = Depends(get_roles),
) -> frozenset[rbac.Capability]:
    """给模板决定"显示哪些入口"用；**不是**权限校验。

    ``get_current_user`` 已经算过一次（写进 ``request.state``），这里直接复用，
    避免同一个请求把 membership 查两遍。
    """
    cached = getattr(request.state, "capabilities", None)
    if cached is None:
        cached = rbac.capabilities_for(user, roles=roles)
        request.state.capabilities = cached
    return cached


def require_capability(
    user: User = Depends(get_current_user),
    roles: dict[str, str] = Depends(get_roles),
):
    """返回一个"校验器"：``check = Depends(deps.require_capability)``，再在**路由体内**调用。

    用法（只此一种）：

        def route(check=Depends(deps.require_capability)):
            check(rbac.Capability.MANAGE_USERS)                    # 全局能力
            check(rbac.Capability.EDIT_PROJECT, project_id=pid)    # 项目能力（pid 来自路径）

    ⚠️ **写成 ``dependencies=[Depends(deps.require_capability)]`` 不会生效**：那只是把
    "校验器函数"放进了依赖列表而没人调用它，等于完全没校验。要用 ``dependencies=`` 形式，
    就必须传一个"自己会校验"的依赖。

    TODO（Task 15/16 落地管理页时定）：再加一个绑定能力的工厂 ``require(capability)``，
    让校验发生在**依赖解析时**，从而支持
    ``dependencies=[Depends(deps.require(capability))]``，从根上消掉上面这个坑。
    在那之前，本函数是唯一入口，且只允许在路由体内调用。
    """

    def _check(capability: rbac.Capability, *, project_id: str | None = None) -> None:
        rbac.require(user, capability, project_id=project_id, roles=roles)

    return _check
