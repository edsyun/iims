# tests/test_server_project_capability.py
"""项目级能力依赖 ``deps.require_project``（S2 Task 9）。

**为什么要有这个依赖**：旧的 ``deps.require(capability)`` 只声明 ``user``/``roles``，调用
``rbac.require(...)`` 时 ``project_id=None``；而 ``rbac.can()`` 对非全局能力在
``not project_id or not roles`` 时**直接返回 False**（``rbac.py``）。所以把旧依赖挂到项目
作用域路由上，**连项目管理员也会 404**——症状是"有权限的人打不开页面"，极易被误判成路由
写错。本模块第 1 条用例就是针对这个陷阱的**反向断言**（正确实现下必须 200）。

**测试方式**：Task 10 的项目页还不存在，所以这里用真实的 ``create_app`` + 动态
``include_router`` 一个小探针路由（``/projects/{project_id}/probe``）。探针只证明**依赖本身**
的行为，与 Task 10 的页面用例是"依赖 + 页面渲染"两个层次，重复覆盖是刻意的（与
``test_server_isolation.py`` 对矩阵的有意重复同理）。

用例共 12 条：计划 Task 9 Step 1 指定的 8 条（名字见各函数）+ 4 条是本任务实测出来的
补充（1 条 ``_check`` 层的 scope 承重用例 + 1 条顺序护栏 + 2 条"路径参数名写错/查询串冒充"
的安全用例，见偏差记录）。评审修复轮（F1）把依赖改成**只从 ``request.path_params`` 取**
``project_id``，改名与查询串冒充都变成 500 响亮失败。

``project_id`` 的取值全链路是 **slug**（S2 计划 §0.2 第 13 条）：路由从路径取到的就是
``project.slug``，本模块用 ``projects_dao.create`` 真实建项目、不手写 slug 常量。
"""

from __future__ import annotations

import inspect

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi import APIRouter, Depends  # noqa: E402

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server import db, paths, rbac  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.models import User  # noqa: E402
from iims_server.web import deps  # noqa: E402

PASSWORD = "Secret123456"

#: 旧 ``require`` 保护的既有管理页（回归用第 7 条）；它们全部只吃**全局能力**。
ADMIN_PAGES = ("/admin/users", "/admin/grants", "/admin/audit")


@pytest.fixture
def probe_app(server_app):
    """探针路由挂在真实 app 上，形状与 Task 10/11/12 的项目页**完全一致**。

    三条路由只在路径参数名与所需能力上有区别——正是本任务要钉住的约束：

    - ``/projects/{project_id}/probe``（VIEW_REPORTS）→ 依赖收到路径值；
    - ``/projects/{project_id}/edit-probe``（EDIT_PROJECT）→ 能力分层；
    - ``/projects/{pid}/misnamed-probe`` → 路径参数名写错：依赖读不到 ``project_id`` ⇒
      中文 ``RuntimeError`` → **500**（不是 422、更不是 200），见最后三条用例。
    """
    app = server_app[0]
    router = APIRouter()

    @router.get(
        "/projects/{project_id}/probe",
        dependencies=[Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))],
    )
    def probe_read(project_id: str) -> dict:
        return {"ok": True, "project_id": project_id}

    @router.get(
        "/projects/{project_id}/edit-probe",
        dependencies=[Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))],
    )
    def probe_edit(project_id: str) -> dict:
        return {"ok": True}

    @router.get(
        "/projects/{pid}/misnamed-probe",
        dependencies=[Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))],
    )
    def probe_misnamed(pid: str) -> dict:
        return {"ok": True}

    app.include_router(router)
    return app


@pytest.fixture
def project_world(server_app):
    """两用户两项目：alice 是 ``alpha`` 的**项目管理员**、``beta`` 的只读访客；bob 只在 ``beta``。

    alice 同时握有 ``beta`` 的 ``viewer`` 角色是刻意的：她的 ``roles`` 里**有** ``beta``，
    所以"打不开 ``beta`` 的编辑探针"只能由**能力**拦下（``viewer`` 没有 ``EDIT_PROJECT``），
    而不是被 scope 顺手挡掉——两条防线各自都必须是承重的（第 2 条用例）。

    项目元数据走 ``projects_dao.create`` 单一写入点（真实建目录 + 写 json + 插行），
    所以路径里的 slug 是**真的**存在于库里的值，不存在性用例才有意义。
    """
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="alice", password_record=record)
    bob = users_dao.create(conn, username="bob", password_record=record)
    alpha = projects_dao.create(all_scope(), conn, name="甲项目")
    beta = projects_dao.create(all_scope(), conn, name="乙项目")
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="project_admin")
    grants.grant(conn, user_id=alice.id, project_id=beta.slug, role_code="viewer")
    grants.grant(conn, user_id=bob.id, project_id=beta.slug, role_code="viewer")
    conn.close()
    return {
        "alice": alice,
        "bob": bob,
        "alpha": alpha.slug,
        "beta": beta.slug,
    }


@pytest.fixture
def loud_client_factory(server_app):
    """按需造一个 ``raise_server_exceptions=False`` 的客户端：用来观察**真实 HTTP 500**。

    conftest 的 ``server_client`` 用默认值（``True``），异常会原样抛进测试——那适合钉中文
    文案，却看不到"面向请求方到底是几"。500 用例要的是后者。

    **为什么是工厂而不是直接给一个 client**：cookie 必须在 ``login()`` **之后**才能拿到，
    而夹具在测试体之前就构造完了（第一版就是这么错的：快照到的是**登录前**的空 cookie，
    请求 303 → 跟到 /login → 拿到 200，看起来像"越权还在"）。所以这里按需造、由测试体在
    登录后把当前 cookie 显式传进来。退出时统一 ``close()``。
    """
    test_client_module = pytest.importorskip("fastapi.testclient")
    created: list = []

    def _make(cookies=None):
        client = test_client_module.TestClient(
            server_app[0], raise_server_exceptions=False, cookies=cookies
        )
        created.append(client)
        return client

    yield _make
    for client in created:
        client.close()


def test_project_admin_can_open_own_project_route(probe_app, project_world, login, server_client):
    """**反向断言：不能被误 404**——这条用例就是本任务存在的理由。

    若把旧的全局 ``require`` 直接挂到项目作用域路由上（``project_id=None`` →
    ``rbac.can()`` 对 ``VIEW_REPORTS`` 直接 False），项目管理员会被误 404，这条立刻红。
    返回体里回显 ``project_id``，顺带证明依赖解析期真的把**路径值**注入了。
    """
    login("alice", PASSWORD)
    response = server_client.get(f"/projects/{project_world['alpha']}/probe")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "project_id": project_world["alpha"]}


def test_viewer_can_read_but_cannot_edit(probe_app, project_world, login, server_client):
    """``viewer`` 有 ``VIEW_REPORTS``（读探针 200）但没有 ``EDIT_PROJECT``（编辑探针 404）。

    alice 对 ``beta`` 恰好是 ``viewer``：她有该项目的 scope，所以编辑探针的 404 **只能**
    来自能力校验——这条把"能力"和"scope"两条防线分离开，避免其中一条把另一条的用例盖住。
    """
    login("alice", PASSWORD)
    beta = project_world["beta"]
    assert server_client.get(f"/projects/{beta}/probe").status_code == 200
    denied = server_client.get(f"/projects/{beta}/edit-probe")
    assert denied.status_code == 404
    # 被能力拦下 ⇒ 应用统一渲染的 404 页（路由确实存在，不是框架默认 JSON 404）。
    # 这是非空跑护栏：探针没挂上时这里会变成 application/json。
    assert denied.headers["content-type"].startswith("text/html")


def test_outsider_gets_404_for_existing_project(probe_app, project_world, login, server_client):
    """alpha 是**真实存在**的项目，但 alice 之外的 bob 对它没有任何角色 → 404。"""
    login("bob", PASSWORD)
    response = server_client.get(f"/projects/{project_world['alpha']}/probe")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")


def test_nonexistent_project_is_indistinguishable_from_unauthorized(
    probe_app, project_world, login, server_client
):
    """越权项目与不存在的 slug：状态码与**响应字节完全相同** → 没有存在性 oracle。

    两条防线（``rbac.require`` 与 ``scope.require``）对不存在的项目都给出同一个 404 页，
    所以"这个项目存在吗"在无权限者视角下无从判断。
    """
    login("bob", PASSWORD)
    unauthorized = server_client.get(f"/projects/{project_world['alpha']}/probe")
    missing = server_client.get("/projects/no-such-slug-at-all/probe")
    assert unauthorized.status_code == missing.status_code == 404
    assert unauthorized.text == missing.text


def _require_project_check(*, roles, scope):
    """直接拿到 ``require_project(...)`` 返回的 ``_check``，并把三个子依赖换成给定值。

    绕开 FastAPI 的依赖解析，只测 ``_check`` **自己的**逻辑：这是唯一能构造
    "roles 与 scope 不同源"的手段（见下面那条用例的说明）。
    ``_check`` 的形状是 ``(request, user=..., roles=..., scope=...)``：``request`` 是**没有
    默认值的第一个位置参数**，另外三个才是关键字默认值，所以这里只替换 ``__defaults__``
    （= 那三个子依赖），``request`` 由调用方用 :class:`_StubRequest` 传进来。
    """
    check = deps.require_project(rbac.Capability.VIEW_REPORTS)
    user = User(
        id="u-test",
        username="u",
        display_name="",
        password={},
        is_superadmin=False,
        enabled=True,
    )
    # 响亮护栏：依赖签名一变（比如又改回注入式、或 request 带上默认值）就立刻失败，
    # 而不是让下面的 __defaults__ 替换静默错位。
    parameters = list(inspect.signature(check).parameters.values())
    assert [p.name for p in parameters] == ["request", "user", "roles", "scope"], (
        "require_project 的 _check 应恰好是 (request, user, roles, scope)，"
        f"实际是 {[p.name for p in parameters]!r}——依赖签名变了，本助手需要同步"
    )
    assert parameters[0].default is inspect.Parameter.empty, (
        "_check 的第一个参数 request 必须无默认值（它由 FastAPI 注入，不是可替换子依赖）"
    )
    keyword_defaults = check.__defaults__
    assert len(keyword_defaults) == 3, (
        "require_project 的 _check 应恰好有 user/roles/scope 三个子依赖默认值，"
        f"实际拿到 {keyword_defaults!r}——依赖签名变了，本助手需要同步"
    )
    check.__defaults__ = (user, roles, scope)
    return check


class _StubRequest:
    """只带 ``path_params`` 的假 Request。

    ``_check`` 现在**只**读 ``request.path_params``（这正是 F1 的修法：查询串冒充不了路径
    参数），所以这个最小替身足以驱动它——顺带说明"依赖不再从别处取值"。
    """

    def __init__(self, path_params: dict[str, str]) -> None:
        self.path_params = path_params


def test_scope_line_rejects_when_capability_passes():
    """``scope.require`` 是承重的：**能力通过但 scope 不含该项目**时必须 404。

    **为什么不能靠接口用例**（改坏验证实测出来的事实）：``get_scope()`` 就是
    ``rbac.scope_for_user(user, get_roles())``，即 **scope 必然 ⊇ roles 的项目集合**；
    而项目能力又只在 ``roles[project_id]`` 存在时才成立。于是在**真实请求**里
    "能力通过 ⇒ scope 必然含它"，两条防线互为冗余——直接删掉 ``scope.require``，
    本模块其余黑盒用例全绿，``dependency_overrides`` 也造不出分歧（放大 roles 会同步放大
    scope，实测如此）。这不能证明防线 1 不重要，只说明它防的是**另一种事故**：
    scope 与 roles 不同源（将来 ``get_scope`` 换成别处取数、或缓存脏了）。

    所以这条在 ``_check`` 层面注入"能力通过 + scope 不含"的组合，把那个事故显式做出来：
    删掉 ``scope.require`` 即变红（见 Task 9 偏差记录的改坏验证③）。
    """
    check = _require_project_check(
        roles={"p-0001": "viewer"},                  # 能力：VIEW_REPORTS 成立
        scope=for_projects(["p-0002"]),              # 范围：**不含** p-0001
    )
    with pytest.raises(PermissionError):
        check(_StubRequest({"project_id": "p-0001"}))


def test_scope_line_alone_is_not_enough_when_capability_missing():
    """反过来：**scope 含该项目但没有能力**时，``rbac.require`` 必须先拦下（顺序承重）。

    这条同时给上面那条当"非空跑"护栏：一个连 ``rbac.require`` 都删掉的实现，会因为
    这里不再抛 ``PermissionError`` 而红。
    """
    check = _require_project_check(
        roles={},                                    # 能力：VIEW_REPORTS 不成立
        scope=all_scope(),                           # 范围：不受限（含任何项目）
    )
    with pytest.raises(PermissionError):
        check(_StubRequest({"project_id": "p-0001"}))


def test_superadmin_can_open_any_project(probe_app, project_world, server_admin, login, server_client):
    """超管不受项目限制：别人的项目、甚至**库里不存在**的 slug 都能打开。

    刻意用不存在的 slug 也断言 200：超管的 scope 是"不受限"，所以不存在性判断只能在
    真的去查项目行时发生，而本依赖**不查库**（这正是"没有 oracle"的机制来源）。
    """
    admin, password = server_admin
    login(admin.username, password)
    for slug in (project_world["alpha"], project_world["beta"], "no-such-slug-at-all"):
        assert server_client.get(f"/projects/{slug}/probe").status_code == 200, slug


def test_disabled_project_admin_loses_project_capability(
    probe_app, project_world, login, server_client
):
    """停用账号连**自己的**项目也进不去——顺带钉住 ``rbac.can`` 的 ``enabled`` 检查。

    有两个层次，本用例把两层都钉住（实测出来的形状，与初稿假设不同）：

    1. **接口层**：停用后 ``get_current_user`` 直接抛 ``NotAuthenticated`` → **303 到
       ``/login``**（``rbac.can`` 的 ``enabled`` 检查根本轮不到）。所以断言是"303 到
       /login **且响应体是登录页**"，不是"404"——404 会意味着请求带着停用账号的会话
       走到了能力校验，那反而是漏洞。
    2. **判定层**：直接调 ``rbac.can`` / ``scope_for_user``，证明"停用 ⇒ 能力全否 +
       空范围"这两个失败方向一致（否则哪天有人只改其中一处，第 1 层会被登录闸门遮住）。

    **先登录、再停用**是刻意的：停用后**无法登录**（登录会因账号不可用被拒），
    只有"会话在停用之前建立"才能观察到第 1 层的 303。
    """
    login("alice", PASSWORD)
    alpha = project_world["alpha"]
    assert server_client.get(f"/projects/{alpha}/probe").status_code == 200

    conn = db.connect(paths.db_file())
    users_dao.set_enabled(conn, project_world["alice"].id, False)
    disabled = users_dao.get(conn, project_world["alice"].id)
    roles = grants.roles_of(conn, disabled.id)
    conn.close()

    response = server_client.get(f"/projects/{alpha}/probe", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    # 跟随后确认落到的确是登录页（不是被静默当成已登录的其他页面）
    assert "登录" in server_client.get(f"/projects/{alpha}/probe").text

    # 判定层：能力与范围**同时**失效（下面任一为真都说明"停用只挡了一半"）
    assert rbac.can(disabled, rbac.Capability.VIEW_REPORTS, project_id=alpha, roles=roles) is False
    assert rbac.scope_for_user(disabled, roles).allows(alpha) is False


def test_global_require_still_works_for_admin_pages(
    probe_app, project_world, server_admin, login, server_client
):
    """回归：旧的全局 ``require`` 没被本任务改坏（项目角色 404 / 超管 200）。

    两个方向都要：只有 404 半边时，"路由根本没挂载"也会让断言恒真；
    只有 200 半边时，"校验被整个删掉"照样绿。
    """
    login("alice", PASSWORD)
    for path in ADMIN_PAGES:
        assert server_client.get(path).status_code == 404, path

    admin, password = server_admin
    login(admin.username, password)
    for path in ADMIN_PAGES:
        assert server_client.get(path).status_code == 200, path


def test_misnamed_path_parameter_fails_loudly_not_422_not_200(
    probe_app, server_admin, login, server_client, loud_client_factory
):
    """路径参数不叫 ``project_id`` → **响亮失败（500 + 中文）**，不是 422、更不是 200 越权。

    **这条的期望值被评审订正过两次**（Task 9 偏差记录 ②+评审修复）：

    - 计划初稿写"422（响亮失败）"——那是**注入式**实现的症状，而且只在**不带查询串**时成立；
    - 带上 ``?project_id=<有权项目>`` 时注入式实现返回 **200 越权**（同一份错误结论掩盖了
      更危险的形态）；
    - 改成"只从 ``request.path_params`` 取"之后，框架的 422 兜底**不存在了**，路径里没有
      ``project_id`` ⇒ 依赖自己抛中文 ``RuntimeError`` ⇒ **500**。查询串在这里**完全不参与**
      取值，所以带不带它都一样。

    用超管发起请求，排除"是不是权限拦的"这一歧义：到这里既不是 404 也不是 200，说明它发生在
    依赖**取值**阶段，与能力判定无关。两条断言各钉一半，缺一不可：

    1. ``loud_client``（``raise_server_exceptions=False``）→ 真实 HTTP 状态码 **500**；
    2. 默认客户端 → 异常原样抛出，钉住**中文文案**（500 响应体里看不到它，Starlette 只回
       "Internal Server Error"）。
    """
    admin, password = server_admin
    login(admin.username, password)
    loud_client = loud_client_factory(server_client.cookies)
    path = "/projects/anything-at-all/misnamed-probe"

    assert loud_client.get(path).status_code == 500
    # 带上查询串也**不会**变成另一条路径（既不 200，也不 422）
    assert loud_client.get(f"{path}?project_id=anything-at-all").status_code == 500

    with pytest.raises(RuntimeError, match="路由路径参数必须命名为 project_id"):
        server_client.get(path)


def test_misnamed_path_parameter_query_cannot_hijack_the_guard(
    probe_app, project_world, login, server_client, loud_client_factory
):
    """⚠️ **原安全发现已修复**：`{pid}` 路由 + `?project_id=<自己有权访问的 slug>`
    曾经**绕过校验并返回 200**（校验的 id ≠ 实际使用的 id，静默越权）。

    实测现象（修复前）：bob 只在 ``beta`` 有 viewer 角色，请求
    ``/projects/<alpha>/misnamed-probe?project_id=<beta>`` → **200**；对照
    ``?project_id=<alpha>`` → 404。机制：FastAPI 解析依赖里的 ``project_id`` 时依次查
    **路径参数 → 查询参数**，路径里没有这个名字 ⇒ 取**查询串**里的 beta 去判能力/范围
    （有权 ⇒ 放行），而路由 handler 的 ``pid`` 用的是**路径**里的 alpha。

    修复后（``_check`` 只读 ``request.path_params``）：路径里没有 ``project_id`` ⇒ 一律
    中文 ``RuntimeError`` → **500**，**无论查询串给什么**。**非空跑证明**：把实现改回注入式，
    下面第一条断言会拿到 **200**（Task 9 偏差记录「评审修复」的非空跑证明①贴了真实输出）。
    """
    login("bob", PASSWORD)
    alpha, beta = project_world["alpha"], project_world["beta"]
    loud_client = loud_client_factory(server_client.cookies)

    hijack = loud_client.get(f"/projects/{alpha}/misnamed-probe?project_id={beta}")
    assert hijack.status_code == 500, "查询串不再能冒充路径参数"
    assert hijack.status_code != 200

    # 不带查询串、以及查询串给自己没权的 alpha：同样是 500（改名一律响亮失败，与查询串无关）
    assert loud_client.get(f"/projects/{alpha}/misnamed-probe").status_code == 500
    assert (
        loud_client.get(f"/projects/{alpha}/misnamed-probe?project_id={alpha}").status_code
        == 500
    )


def test_query_string_cannot_override_a_correctly_named_path_parameter(
    probe_app, project_world, login, server_client
):
    """正确命名的路由：查询串里的同名参数**不参与**判定（既不能放行、也不能误拦）。

    这是 F1 修法的另一面——依赖只读 ``request.path_params``。bob 对 ``alpha`` 无任何角色、
    对 ``beta`` 是 viewer：

    - ``/projects/<alpha>/probe?project_id=<beta>`` → 查询串**不能**把他带进去 ⇒ **404**；
    - ``/projects/<beta>/probe?project_id=<alpha>`` → 查询串也**不能**把他拦下 ⇒ **200**。

    两条都断言，避免"实现干脆不看查询串、但也根本没读路径"这类假绿（读不到路径会是 500）。
    """
    login("bob", PASSWORD)
    alpha, beta = project_world["alpha"], project_world["beta"]
    assert server_client.get(f"/projects/{alpha}/probe?project_id={beta}").status_code == 404
    assert server_client.get(f"/projects/{beta}/probe?project_id={alpha}").status_code == 200
