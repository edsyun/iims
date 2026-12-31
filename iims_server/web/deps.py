# iims_server/web/deps.py
"""FastAPI 依赖：数据库连接、当前用户、行级 scope、能力校验。

这里是**唯一**构造 ``Scope`` 的地方（规格 §5.2 防线 2）：路由层不许自己拼 project_id 列表。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
from typing import Iterator

from fastapi import Depends, HTTPException, Request

from .. import agent_collect
from .. import auth as server_auth
from .. import db, global_roles, paths, rbac
from ..dao import memberships as grants
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao.scope import Scope, for_projects
from ..models import User

__all__ = [
    "SESSION_COOKIE",
    "CSRF_COOKIE",
    "STEPUP_COOKIE",
    "REAUTH_WINDOW_SECONDS",
    "HostAgentAuth",
    "NotAuthenticated",
    "PasswordChangeRequired",
    "StepUpRequired",
    "StepUpContext",
    "ReauthRequired",
    "bearer_token",
    "get_conn",
    "get_master_key",
    "get_current_user",
    "get_roles",
    "get_scope",
    "get_capabilities",
    "get_stepup",
    "check_csrf",
    "check_stepup_csrf",
    "require",
    "require_any",
    "require_host_agent",
    "require_project",
    "require_recent_reauth",
    "client_ip",
    "context_url",
]

#: 会话 cookie 名（值是签名过的会话 id，**不含**用户信息）
SESSION_COOKIE = "iims_session"
#: 登录前的 CSRF 双提交 cookie（见 routes_auth）
CSRF_COOKIE = "iims_csrf"
#: **受限登录态** cookie（组合鉴别未完成）：值是签名过的**挑战 id**，不是会话 id。
#: 与会话 cookie 分开是 M1 的结构性隔离——`get_current_user` 只读 `iims_session`，
#: 所以"未完成第二因子"的浏览器在业务路由上等于未登录，不依赖任何 if 判断。
STEPUP_COOKIE = "iims_stepup"
#: 受限态 cookie 的签名有效期上限（秒）。真实有效期以挑战行的 ``expires_at`` 为准；
#: 这里给一个**上限**是为了让被篡改/超长存在的 cookie 在签名层就失效。
#: 取 10 分钟 = 挑战最长 5 分钟 + 绑定流程重试余量。
STEPUP_MAX_AGE_SECONDS = 600
#: 高风险操作的近期再鉴别窗口（PRD v4 §5.2：最近 5 分钟重新验证密码 + 第二因子）
REAUTH_WINDOW_SECONDS = 300


class NotAuthenticated(Exception):
    """没有有效会话；异常处理器统一 303 到 /login。"""


class PasswordChangeRequired(Exception):
    """必须先改密码；异常处理器统一 303 到 /me。"""


class StepUpRequired(Exception):
    """受限态 cookie 缺失/过期/用途不符；异常处理器统一 303 到 /login。

    刻意与会话的 ``NotAuthenticated`` 分开：两者的处置都是回登录页，但原因不同——
    受限态失败意味着"第二因子流程中断"，需要清掉 ``iims_stepup`` cookie 并提示重新登录；
    会话失败只是"没登录"。合成一个异常会让排障时分不清用户卡在哪一段。
    """


class ReauthRequired(Exception):
    """高风险操作要求近期再鉴别（M2 设计 §7）；异常处理器 303 到 ``/reauth``。

    ``next_path`` 是本站绝对路径（``/admin/users`` 这种），由 :func:`require_recent_reauth`
    从当前请求的 path + query 拼出；``/reauth`` 侧仍会校验它不以 ``//`` 开头。
    """

    def __init__(self, next_path: str = "/") -> None:
        super().__init__("需要重新验证身份")
        self.next_path = next_path


def _request_scope_flags(request: Request) -> tuple[str | None, bool]:
    """从 ``request.state`` 取 (全局职责, 严格模式)；**没有 state 的桩对象按准备模式处理**。

    ``require_project`` 的单测会用只带 ``path_params`` 的桩请求直接调依赖闭包，
    不是真实 Starlette Request；这里集中兜住，避免每个调用点写一遍 getattr 链。
    """
    state = getattr(request, "state", None)
    if state is None:
        return None, False
    return getattr(state, "global_role", None), bool(getattr(state, "strict", False))


def context_url(request: Request, path: str) -> str:
    """把**站内绝对路径**按部署的 ``context_path`` 补成带前缀的绝对路径。

    全仓**唯一**一处拼 context path 的地方：``"/iims"`` + ``"/projects"`` → ``"/iims/projects"``。
    所有 ``RedirectResponse`` 的目标、以及模板里要自己拼的站内 URL 都走它。

    **返回值必须以 ``/`` 开头**：``Location`` 里给相对引用（如 ``iims/projects``）时，
    浏览器按 RFC 7231 §7.1.2 以**当前请求 URI 的目录**为基准解析——在 ``/iims/`` 下它会被
    解析成 ``/iims/iims/projects``，于是登录后、以及每次表单提交成功后的 303 全部落到 404。
    早期版本在拼接后误加了 ``.lstrip("/")``，正是这个 bug（根路径部署时恰好看不出来，
    因为那时不带前缀、也走不着这段拼接）。

    ``context_path`` 为空（根路径部署）时**原样返回** ``path``，既有行为逐字不变。
    """
    prefix = getattr(request.app.state, "context_path", "") or ""
    if not prefix:
        return path
    return prefix + (path if path.startswith("/") else "/" + path)


def strip_context_path(request: Request, path: str) -> str:
    """把**带部署前缀**的站内路径还原成 :func:`context_url` 期望的形态（不含前缀）。

    与 :func:`context_url` 互逆：``strip_context_path(context_url(p)) == p``。
    只剥一层，且只在确实以 ``prefix + "/"`` 开头时剥——``/iims2/x`` 不能被误剥成 ``2/x``。

    为什么需要它：``request.url.path`` 与 ``Referer`` 的 path 在 ``context_path`` 部署下
    **已经带前缀**（路由本身就按 prefix 注册，不是 ASGI ``root_path``），而
    ``ReauthRequired.next_path`` 的契约是**不含前缀**的站内路径，下游会再补一次。
    不剥就会拼出 ``/iims/iims/admin/grants`` 并 404（issue #1）。

    ``context_path`` 为空（根路径部署）时**原样返回**，既有行为逐字不变。
    """
    prefix = getattr(request.app.state, "context_path", "") or ""
    if not prefix or not path.startswith("/"):
        return path
    if path == prefix:
        return "/"
    if path.startswith(prefix + "/"):
        return path[len(prefix) :]
    return path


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
    # 职责与严格模式每请求现读：职责变更/强制模式切换要在**下一请求**生效，
    # 不能缓存到会话或进程（PRD v4 §5.2）。
    strict = global_roles.strict_mode(conn)
    global_role = global_roles.current(conn, user.id)
    request.state.session = session
    request.state.user = user
    request.state.csrf_token = session.csrf_token
    # 角色既给能力判断用，也缓存给 get_roles 复用——membership 每请求**只查一次**
    request.state.roles = roles
    request.state.global_role = global_role
    request.state.strict = strict
    request.state.capabilities = rbac.capabilities_for(
        user, roles=roles, global_role=global_role, strict=strict
    )
    # `must_change_password` 的**两个出口**自身不能被拦（否则用户被钉在改不了密码的循环里）。
    # 用 context_url 而不是写死两份路径：context_path 为一个前缀或为空各写一份，很容易漏。
    if user.must_change_password and request.url.path not in (
        context_url(request, "/me"),
        context_url(request, "/logout"),
    ):
        raise PasswordChangeRequired("请先修改初始密码")
    return user


@dataclass(frozen=True)
class StepUpContext:
    """受限登录态：一个**未消费、未过期**的挑战 + 它所属的用户。

    ``csrf_token`` 是挑战自己的（与会话的 csrf 不同源）：受限态还没有会话，
    表单 CSRF 只能绑在挑战上，否则"改密"这一步就裸奔。
    """

    challenge: object  # dao.mfa.ChallengeRow（此处不 import，避免 web 层依赖 DAO 类型）
    user: User

    @property
    def csrf_token(self) -> str:
        return getattr(self.challenge, "csrf_token", "")

    @property
    def purpose(self) -> str:
        return getattr(self.challenge, "purpose", "")

    @property
    def next_step(self) -> str:
        return getattr(self.challenge, "next_step", "") or ""

    @property
    def id(self) -> str:
        return getattr(self.challenge, "id", "")


def get_stepup(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    master_key: bytes = Depends(get_master_key),
) -> StepUpContext:
    """解析 ``iims_stepup`` cookie → 受限态上下文；任一环节不过抛 ``StepUpRequired``。

    校验链：签名 → 未过期（签名 max_age 用挑战 TTL 上限）→ 挑战存在 → 未消费 →
    未过期 → 用户仍启用。**不校验用途**：用途由各路由自己判（`/login/step-up` 只收
    ``login``，绑定页只收 ``bind``），集中在这里判会让"用途不符"变成 500。
    """
    from ..dao import mfa as mfa_dao

    token = request.cookies.get(STEPUP_COOKIE, "")
    challenge_id = server_auth.unsign_stepup_id(
        token, master_key, max_age_seconds=STEPUP_MAX_AGE_SECONDS
    )
    if not challenge_id:
        raise StepUpRequired("受限登录态已失效，请重新登录")
    challenge = mfa_dao.get_challenge(conn, challenge_id)
    if challenge is None or challenge.is_consumed or challenge.is_expired():
        raise StepUpRequired("受限登录态已失效，请重新登录")
    user = request.app.state.get_user(conn, challenge.user_id)
    if user is None or not user.enabled:
        raise StepUpRequired("账号不可用，请重新登录")
    # 账号级 MFA 锁定必须在这里也拦一次：预建的其他挑战不能在锁定后继续验证。
    # （verify_factor 里还有第二道入口检查，两处都在，任何一条路径都绕不过。）
    if user.is_locked():
        raise StepUpRequired("账号已锁定，请稍后再试或联系管理员")
    request.state.stepup = challenge
    request.state.user = user
    request.state.csrf_token = challenge.csrf_token
    return StepUpContext(challenge=challenge, user=user)


def check_stepup_csrf(stepup: StepUpContext, submitted: str) -> None:
    """受限态表单的 CSRF 比对；不通过 → 400（与 ``check_csrf`` 同口径）。

    必须用**挑战自己的** token：受限态没有会话，``check_csrf`` 读
    ``request.state.session`` 会直接 ``AttributeError``。
    """
    if not server_auth.csrf_matches(submitted, stepup.csrf_token):
        raise HTTPException(status_code=400, detail="表单已过期，请刷新页面重试")


def get_principal(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    master_key: bytes = Depends(get_master_key),
) -> User:
    """JSON API 的**双认证** principal（2026-11-14 OpenAPI Token 设计 §5）。

    - ``Authorization: Bearer <token>`` 头**在场** → 只走令牌路径（`api_tokens.authenticate`；
      无效/吊销 = `NotAuthenticated`，**绝不回落 cookie**——头在场即切换凭据体系）；
      成功后照会话路径做属主启用校验并 `touch` 使用痕迹；
    - 头**不在场** → 原 cookie 路径（`get_current_user`，浏览器行为零变化）。

    两条路径都会把 ``roles`` / ``capabilities`` 缓存进 ``request.state``（下游
    `get_roles` / `get_capabilities` 的缓存读取自动复用，membership 每请求仍只查一次）。
    """
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        from ..dao import api_tokens

        plaintext = auth_header[len("Bearer "):].strip()
        token_row = api_tokens.authenticate(conn, plaintext)
        if token_row is None:
            raise NotAuthenticated("API Token 无效或已吊销")
        user = request.app.state.get_user(conn, token_row["user_id"])
        if user is None or not user.enabled:
            raise NotAuthenticated("账号不可用")
        api_tokens.touch(conn, token_row["id"])
        roles = grants.roles_of(conn, user.id)
        strict = global_roles.strict_mode(conn)
        global_role = global_roles.current(conn, user.id)
        request.state.user = user
        request.state.roles = roles
        request.state.global_role = global_role
        request.state.strict = strict
        request.state.capabilities = rbac.capabilities_for(
            user, roles=roles, global_role=global_role, strict=strict
        )
        request.state.auth_via = "api_token"
        return user
    return get_current_user(request, conn=conn, master_key=master_key)


def get_principal_roles(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    principal: User = Depends(get_principal),
) -> dict[str, str]:
    """principal 的 ``{project_id: role_code}``（优先读 `get_principal` 的缓存）。"""
    cached = getattr(request.state, "roles", None)
    if cached is None:
        cached = grants.roles_of(conn, principal.id)
        request.state.roles = cached
    return cached


def get_principal_scope(
    request: Request,
    principal: User = Depends(get_principal),
    roles: dict[str, str] = Depends(get_principal_roles),
) -> Scope:
    """principal 的行级可见范围（与 `get_scope` 同源：`rbac.scope_for_user`）。"""
    return rbac.scope_for_user(
        principal, roles, strict=bool(getattr(request.state, "strict", False))
    )


def require_principal_project(capability: rbac.Capability):
    """`require_project` 的 **principal 版**（OpenAPI Token 设计 §5）。

    语义逐项镜像 `require_project`：路径参数必须叫 ``project_id``、能力 + scope
    双校验、越权一律 ``PermissionError``（→ 统一 404）；差异只在用户来源是
    `get_principal`（Bearer 或 cookie 双认证）——只接到 JSON **GET** 路由上；
    **写路由不得使用**（令牌是只读凭据，写请求仍走 cookie + CSRF）。
    """

    def _check(
        request: Request,
        principal: User = Depends(get_principal),
        roles: dict[str, str] = Depends(get_principal_roles),
        scope: Scope = Depends(get_principal_scope),
    ) -> None:
        project_id = request.path_params.get("project_id")
        if not project_id:
            raise RuntimeError(
                "路由路径参数必须命名为 project_id（require_principal_project 只从路径取它）"
            )
        global_role, strict = _request_scope_flags(request)
        rbac.require(
            principal,
            capability,
            project_id=project_id,
            roles=roles,
            global_role=global_role,
            strict=strict,
        )
        scope.require(project_id)

    return _check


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
    request: Request,
    user: User = Depends(get_current_user),
    roles: dict[str, str] = Depends(get_roles),
) -> Scope:
    """当前请求的行级可见范围——**唯一**来源（防线 2）。"""
    return rbac.scope_for_user(
        user, roles, strict=bool(getattr(request.state, "strict", False))
    )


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
        cached = rbac.capabilities_for(
            user,
            roles=roles,
            global_role=getattr(request.state, "global_role", None),
            strict=bool(getattr(request.state, "strict", False)),
        )
        request.state.capabilities = cached
    return cached


def check_csrf(
    request: Request, submitted: str, *, message: str = "表单已过期，请刷新页面重试"
) -> None:
    """会话内 CSRF 比对；不通过 → **400**。全仓唯一的比对点。

    为什么是 400 而不是"重渲染 + 200"：token 过期后重试同一个表单没用，必须先刷新页面
    拿到新 token（表单校验失败才是 200 重渲染，见 ``routes_admin`` 的口径说明）。

    ``message`` 只影响文案：登出那条说"请重新登录"（它会把会话吊销掉），其余说"请刷新
    页面重试"。
    """
    session = request.state.session
    if not server_auth.csrf_matches(submitted, session.csrf_token):
        raise HTTPException(status_code=400, detail=message)


def require(capability: rbac.Capability):
    """把能力绑进依赖，校验发生在**依赖解析期**。

    用法（唯一的正确形式）::

        @router.post("/x", dependencies=[Depends(deps.require(rbac.Capability.MANAGE_USERS))])

    为什么是这个形状：``require_capability`` 那种"返回校验器、必须在路由体内调用"的写法，
    写成 ``dependencies=[Depends(...)]`` 时会**静默不校验**（校验器进了依赖列表却没人调用）。
    能力进了闭包之后，"忘调用"在结构上不可能发生，所以旧函数已删除。

    目前只支持**全局能力**。项目级能力走 :func:`require_project`（它从 ``request.path_params``
    取 ``project_id``）；**别**把本函数挂到项目作用域路由上——``project_id=None`` 时
    ``rbac.can()`` 对项目能力直接 False，连项目管理员都会被 404。
    """

    def _check(
        request: Request,
        user: User = Depends(get_current_user),
        roles: dict[str, str] = Depends(get_roles),
    ) -> None:
        global_role, strict = _request_scope_flags(request)
        rbac.require(
            user,
            capability,
            roles=roles,
            global_role=global_role,
            strict=strict,
        )

    return _check


def require_project(capability: rbac.Capability):
    """项目级能力依赖：``project_id`` **只从路径参数取**（``request.path_params``）。

    ⚠️ **路由里的路径参数必须叫 ``project_id``**（值 = 项目 slug，见 S2 计划 §0.2 第 13 条）::

        @router.get("/projects/{project_id}/targets",
                    dependencies=[Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))])

    **为什么刻意不用 FastAPI 的参数注入**：注入按**名字**在"路径参数 + 查询串 + 请求体"
    里解析（解析期取值顺序：路径 → 查询），于是路由一旦把路径参数写成别的名字（如
    ``/projects/{pid}/...``），依赖里的 ``project_id`` 就会去**查询串**取值：

    - ``GET /projects/{pid}/...``（不带查询串）→ 旧的注入式实现返回 **422**（``project_id``
      被当成必填查询参数），症状像"权限没生效"，容易被误判成框架坏了；
    - ``GET /projects/{pid}/...?project_id=<自己有权访问的 slug>`` → 旧的注入式实现返回
      **200 越权**：依赖拿**查询串**里那个有权的 slug 去判能力/scope（有权 ⇒ 放行），而路由
      handler 用的是**路径**里的值——**校验的 id 与实际使用的 id 不是同一个，且静默通过**。
      这是真正危险的形态（实测，FastAPI 0.141 / Starlette 1.6）。

    改用 ``request.path_params`` 之后这条路在**结构上**消失：``path_params`` 只可能来自
    路由模板匹配，查询串再也冒充不了路径参数。代价是路径参数名写错时**没有**框架的 422
    兜底，所以下面用手写的响亮失败顶上——这是**刻意的失败方向**：

    - ``if not project_id`` → 抛中文 ``RuntimeError``（→ 500），**不是** 404、更不是 200。
      500 是"依赖被接在错误的路由上"的部署期缺陷，必须响亮；静默放行才是灾难。

    所以路由路径参数逐字写 ``project_id``，不要用 ``pid``/``slug``/``project`` 之类的名字；
    这条命名约定由 Task 16 的源码扫描护栏长期守着（单个路由的用例容易漏）。

    **为什么必须是新函数**：旧 ``require`` 的 ``_check`` 只声明 ``user``/``roles``，
    ``rbac.require(...)`` 拿到的 ``project_id=None``，而 ``rbac.can()`` 对非全局能力在
    ``not project_id or not roles`` 时直接返回 False —— 连**项目管理员**都会被 404。

    两道校验都在**依赖解析期**跑、都抛 ``PermissionError``（→ 统一 404）：

    1. ``rbac.require(...)``：能力（越权 → 404）；
    2. ``scope.require(project_id)``：行级防线 1（越权 → 404）。

    两者对**不存在的项目**都给出同一个 404 页，所以没有存在性 oracle：无权限者无法判断
    "这个项目存在吗"。顺序有意是能力在前——能力不通过时连 scope 都不必算。

    注意 ``scope`` 在 HTTP 路径上与 ``rbac.require`` **互为冗余**（``get_scope()`` 由同一份
    ``roles`` 派生 ⇒ "能力通过 ⇒ scope 必含该项目"），它的承重性只能在 ``_check`` 层证明，
    见 ``tests/test_server_project_capability.py::test_scope_line_rejects_when_capability_passes``
    与 Task 9 偏差记录 ③。
    """

    def _check(
        request: Request,
        user: User = Depends(get_current_user),
        roles: dict[str, str] = Depends(get_roles),
        scope: Scope = Depends(get_scope),
    ) -> None:
        # 只认路径参数：查询串里的同名参数**读都不读**（结构上无法再冒充）。
        project_id = request.path_params.get("project_id")
        if not project_id:
            raise RuntimeError(
                "路由路径参数必须命名为 project_id（deps.require_project 只从路径取它）"
            )
        global_role, strict = _request_scope_flags(request)
        rbac.require(
            user,
            capability,
            project_id=project_id,
            roles=roles,
            global_role=global_role,
            strict=strict,
        )
        scope.require(project_id)

    return _check


def require_any(*capabilities: rbac.Capability):
    """任一能力满足即可（审批记录页：系统管理员审批、安全管理员查看自己提的申请）。

    与 :func:`require` 同形状（依赖解析期校验），只是把多个能力放进同一个闭包。
    """

    def _check(
        request: Request,
        user: User = Depends(get_current_user),
        roles: dict[str, str] = Depends(get_roles),
    ) -> None:
        global_role, strict = _request_scope_flags(request)
        if not any(
            rbac.can(
                user,
                capability,
                roles=roles,
                global_role=global_role,
                strict=strict,
            )
            for capability in capabilities
        ):
            raise PermissionError("缺少能力：" + "/".join(cap.value for cap in capabilities))

    return _check


def require_recent_reauth(request: Request) -> None:
    """高风险操作的 5 分钟再鉴别闸门（M2 设计 §7）。

    只读 ``request.state.session``（`get_current_user` 已缓存），不查库、不开事务——
    所以 async 路由（配置包上传/落库）也能直接调用。Bearer 令牌路径没有会话，
    但写路由全部是 cookie-only，不会走到这里。
    """
    state = getattr(request, "state", None)
    session = getattr(state, "session", None) if state is not None else None
    if session is None:
        raise NotAuthenticated("会话无效或已过期")
    if session.is_recent_reauth(window_seconds=REAUTH_WINDOW_SECONDS):
        return
    # 优先回到**来源页面**（高风险动作多为 POST，直接回 POST 路径会得到 405；
    # 来源页是最接近"用户刚才在哪"的安全落点）。只接受同源 Referer，取不到再用当前路径。
    #
    # ⚠️ 两条来源取到的路径在 context_path 部署下**已带前缀**（路由按 prefix 注册），
    # 而 ReauthRequired 的契约是"不含前缀"、由下游 context_url() 统一补——必须先剥一层，
    # 否则再鉴别成功后会 303 到 /iims/iims/... 并 404（issue #1）。
    from urllib.parse import urlsplit

    referer = request.headers.get("referer", "")
    parts = urlsplit(referer)
    if parts.path.startswith("/") and parts.netloc == request.url.netloc:
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        raise ReauthRequired(strip_context_path(request, path))
    path = request.url.path
    if request.url.query:
        path = f"{path}?{request.url.query}"
    raise ReauthRequired(strip_context_path(request, path))


#: 未配置时只信任同机回环反代。容器桥接部署须显式登记 ASGI 实际看到的代理地址。
_DEFAULT_TRUSTED_PROXY_IPS = "127.0.0.1,::1"


def normalized_ip(value: str) -> str:
    """规范化 IPv4、IPv6 和 IPv4 映射地址，不接受带端口或区域标识的输入。"""
    if "%" in value:
        return ""
    try:
        address = ip_address(value.strip())
    except ValueError:
        return ""
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(address)


def trusted_proxy(peer: str) -> bool:
    """只接受明确登记的代理 IP。空配置表示禁用，不接受网段或通配符。"""
    peer_ip = normalized_ip(peer)
    if not peer_ip:
        return False
    configured = os.environ.get("IIMS_TRUSTED_PROXY_IPS", _DEFAULT_TRUSTED_PROXY_IPS)
    return any(peer_ip == normalized_ip(value) for value in configured.split(","))


def client_ip(request: Request) -> str:
    """真实客户端 IP：只信任已登记代理发出的 ``X-Forwarded-For``。

    **为什么取最右边那一条**：nginx 用 ``$proxy_add_x_forwarded_for`` 是**追加**，
    客户端自己伪造的 XFF 会留在最左边；取最左等于让攻击者随便改审计与会话里的来源 IP。
    最右那一条才是我们自己的 nginx 加上的，所以这里取最右的**非空**条目。

    非可信对端或末尾地址非法时退回 ``request.client.host``；
    ``request.client is None``（ASGI 层没给对端）→ ``""``。

    这里不截断长度：``audit`` / ``sessions`` DAO 已各自截到 200。
    """
    peer = request.client.host if request.client else ""
    if not trusted_proxy(peer):
        return normalized_ip(peer) or peer
    # 必须用 ``getlist``：``Headers.get`` 只返回**第一条**同名字段（框架未文档化的行为），
    # 那样攻击者只要多发一条 ``X-Forwarded-For`` 就能把审计里的 IP 写成自己想要的。
    # 先用逗号把全部同名字段接起来，再统一走下面"取最右"的逻辑。
    forwarded = ", ".join(request.headers.getlist("x-forwarded-for"))
    entries = [entry.strip() for entry in forwarded.split(",")]
    real = next((entry for entry in reversed(entries) if entry), "")
    return normalized_ip(real) or normalized_ip(peer)


# ---------- 主机上报通道专用依赖 ----------


@dataclass(frozen=True)
class HostAgentAuth:
    """已鉴权的主机上报身份：受限 scope + 项目 slug + ip（**不含令牌明文**）。

    令牌明文刻意不放进这里：它只被 `routes_agent.install_script` 当场用一次（客户端本来就有），
    放进一个带默认 ``repr`` 的数据类意味着某天 ``logger.info(auth)`` 就把令牌打进日志。
    """

    scope: Scope
    project_id: str
    ip: str

    @property
    def identity(self) -> agent_collect.AgentIdentity:
        """给路由层用的快捷方式：不带 scope 的身份对象。"""
        return agent_collect.AgentIdentity(project_id=self.project_id, ip=self.ip)


def bearer_token(request: Request) -> str:
    """从 ``Authorization: Bearer <令牌>`` 取令牌；缺失或格式不对返回空串。

    单独抽出来是因为安装脚本路由要把**明文令牌原样回填**进脚本，而 ``require_host_agent``
    只返回身份、不带令牌——两处共用同一个解析，避免"两套头解析迟早漂移"。

    ⚠️ **不要**在这里回退去读环境变量：``VAR=x curl …`` 只给**发起请求那台机器**的 curl
    进程设了变量，它**不会随 HTTP 请求传到服务端**；服务端读自己的环境变量与"客户端有没有
    带令牌"毫无关系（实测症状 = 安装命令稳定 401）。令牌**只走请求头**。
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return token.strip()


def require_host_agent(
    request: Request, conn: sqlite3.Connection = Depends(get_conn)
) -> HostAgentAuth:
    """主机上报的令牌鉴权（**不认 cookie 会话**）。

    `Scope` 的构造仍然只在这里：令牌解析出 ``(项目 slug, ip)`` 后，用
    ``for_projects([slug])`` 造**受限** scope——**不用** ``internal_scope()``（那是
    executor / scheduler 的白名单，`tests/test_server_scope.py` 钉着）。
    """
    token = bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=401, detail="缺少 Authorization: Bearer <上报令牌> 请求头"
        )
    identity = agent_collect.authenticate(conn, token)
    if identity is None:
        raise HTTPException(
            status_code=401,
            detail="上报令牌无效或已失效（主机可能已被删除）：请在服务端重新生成上报令牌",
        )
    return HostAgentAuth(
        scope=for_projects([identity.project_id]),
        project_id=identity.project_id,
        ip=identity.ip,
    )
