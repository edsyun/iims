# iims_server/web/routes_home.py
"""首页 + 个人设置（``/me`` 改密码）+ 关于页（``/about`` 版本与运维信息）。

S1 的首页是**真实的"我的权限概览"**：我被授权了哪些项目、每个项目是什么角色；
超管另加一行系统规模统计。S2 起这里会补上"今天跑过没有/失败项/下次调度"。

``/me`` 是 ``must_change_password`` 那条链路的出口：``get_current_user`` 会把这类用户
303 到这里，所以它**必须**能被走到，否则用户会被钉在"改不了密码"的循环里。
"""

from __future__ import annotations

import platform
import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from iims import build_time, git_revision, version_string
from iims.core import auth as core_auth
from iims.core import secrets as core_secrets

from .. import auth as server_auth
from .. import db, paths, rbac
from ..dao import audit as audit_dao
from ..dao import memberships as grants
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import users as users_dao
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()


@router.get("/")
def index(
    request: Request,
    user: User = Depends(deps.get_current_user),
    roles: dict[str, str] = Depends(deps.get_roles),
    capabilities=Depends(deps.get_capabilities),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    my_grants = [
        {"project_id": project_id, "role_code": role, "role_label": rbac.ROLE_LABELS.get(role, role)}
        for project_id, role in sorted(roles.items())
    ]
    summary = None
    if user.is_superadmin:
        summary = {
            "users": users_dao.count(conn),
            "grants": len(grants.list_all(conn)),
            "audit": audit_dao.count(conn),
        }
    return render(
        request,
        "index.html",
        my_grants=my_grants,
        summary=summary,
        active="home",
    )


# ---------- 个人设置：/me ----------


@router.get("/me")
def me_page(
    request: Request,
    user: User = Depends(deps.get_current_user),
    capabilities=Depends(deps.get_capabilities),
    changed: int = 0,
):
    """个人设置页（改密码的唯一入口，也是 ``must_change_password`` 的出口）。

    ``changed`` 是改密成功后重定向带回来的展示标记（``/me?changed=1``）：它**不带任何状态**，
    刷新后重看一遍「密码已更新。」不构成误导，也无从借它触发第二次改密。声明成 ``int``
    顺带把非数字值挡在路由外（422），页面里不会出现调用方给的字符串。
    """
    return render(
        request,
        "me.html",
        user=user,
        capabilities=capabilities,
        active="me",
        message="密码已更新。" if changed else "",
        error="",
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
    session = request.state.session
    if not server_auth.csrf_matches(csrf_token, session.csrf_token):
        raise HTTPException(status_code=400, detail="表单已过期，请刷新页面重试")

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

    response = RedirectResponse("/me?changed=1", status_code=303)
    response.set_cookie(
        deps.SESSION_COOKIE,
        server_auth.sign_session_id(fresh.id, request.app.state.master_key),
        max_age=ttl_hours * 3600,
        httponly=True,
        samesite="lax",
        secure=bool(request.app.state.cookie_secure),
        path="/",
    )
    return response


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
    if user.is_superadmin:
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

