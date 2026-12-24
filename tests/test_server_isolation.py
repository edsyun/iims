# tests/test_server_isolation.py
"""S1 出口标准：项目隔离与越权不变量。

每个用例都是"两用户两项目"格局：alice 在 p-0001，bob 在 p-0002，
然后用 API 与 DAO 两个层面互相尝试越权。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server import db, paths, rbac  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import for_projects  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


@pytest.fixture
def two_projects(server_app):
    """alice@(p-0001) 与 bob@(p-0002)，密码统一。"""
    conn = db.connect(paths.db_file())
    password_record = core_auth.make_password_record("Secret123456")
    alice = users_dao.create(conn, username="alice", password_record=password_record)
    bob = users_dao.create(conn, username="bob", password_record=password_record)
    grants.grant(conn, user_id=alice.id, project_id="p-0001", role_code="operator")
    grants.grant(conn, user_id=bob.id, project_id="p-0002", role_code="operator")
    conn.close()
    return {"alice": alice, "bob": bob, "password": "Secret123456"}


@pytest.fixture
def no_grant_user(server_app):
    """carol：完全没有授权的普通用户——"没有授权 ≠ 看到全部"的对照组。

    刻意不复用 conftest 的 ``server_user``：那个夹具建的也是 alice，与 ``two_projects``
    在同一个库里会撞用户名唯一约束。
    """
    conn = db.connect(paths.db_file())
    carol = users_dao.create(
        conn, username="carol", password_record=core_auth.make_password_record("Secret123456")
    )
    conn.close()
    return carol, "Secret123456"


def _scope_for(conn, user_id):
    user = users_dao.get(conn, user_id)
    return rbac.scope_for_user(user, grants.roles_of(conn, user_id))


# ---------- 行级：两人看不到对方的项目 ----------


def test_each_user_only_sees_their_own_project(server_app, two_projects):
    conn = db.connect(paths.db_file())
    alice_scope = _scope_for(conn, two_projects["alice"].id)
    bob_scope = _scope_for(conn, two_projects["bob"].id)
    conn.close()

    assert alice_scope.allows("p-0001") is True
    assert alice_scope.allows("p-0002") is False   # 正向 + 反向都断言
    assert bob_scope.allows("p-0002") is True
    assert bob_scope.allows("p-0001") is False


def test_membership_listing_is_scope_gated(server_app, two_projects):
    conn = db.connect(paths.db_file())
    alice_scope = _scope_for(conn, two_projects["alice"].id)
    assert len(grants.list_for_project(alice_scope, conn, "p-0001")) == 1
    with pytest.raises(PermissionError):
        grants.list_for_project(alice_scope, conn, "p-0002")
    conn.close()


def test_scope_from_empty_grants_sees_nothing(server_app, two_projects, no_grant_user):
    """没有授权 ≠ 看到全部：无授权用户的 scope 必须"受限且什么都看不到"。

    ``two_projects`` 在这里是**装饰性**的：``scope.allows()`` 只读 Scope 对象、不查库，
    真正让这条非空跑的是 ``is_unrestricted is False``（把 ``scope_for_user`` 的非超管分支
    写成 ``all_scope()``，这条立刻红）。真正需要"库里确实存在项目"的是它的接口层孪生用例
    ``test_home_page_shows_nothing_without_grants``。
    """
    carol, _ = no_grant_user
    conn = db.connect(paths.db_file())
    scope = rbac.scope_for_user(carol, grants.roles_of(conn, carol.id))
    conn.close()
    assert scope.is_unrestricted is False
    assert scope.allows("p-0001") is False and scope.allows("p-0002") is False


def test_scope_require_raises_instead_of_returning_empty():
    """越权必须抛错，不能静默返回空——否则调用方会把"无权"当成"没有数据"。"""
    scope = for_projects(["p-0001"])
    assert scope.allows("p-0001") is True
    with pytest.raises(PermissionError):
        scope.require("p-0002")


# ---------- 能力：项目角色不能越到别的项目或全局 ----------


def test_operator_capabilities_do_not_leak_across_projects(server_app, two_projects):
    conn = db.connect(paths.db_file())
    alice = two_projects["alice"]
    roles = grants.roles_of(conn, alice.id)
    conn.close()

    assert rbac.can(alice, rbac.Capability.RUN_INSPECTION, project_id="p-0001", roles=roles) is True
    # 同一个用户、同一个能力，换个项目就不成立
    assert rbac.can(alice, rbac.Capability.RUN_INSPECTION, project_id="p-0002", roles=roles) is False
    # 项目角色永远拿不到全局能力
    for capability in rbac.GLOBAL_CAPABILITIES:
        assert rbac.can(alice, capability, project_id="p-0001", roles=roles) is False


def test_capability_matrix_is_unchanged(server_app):
    """把矩阵本身钉住：改动它会被这条用例挡下来（防止悄悄放宽权限）。

    与 Task 10 的矩阵用例有意重复：验收套件把安全不变量重新钉一遍，
    这样"改动隔离语义"至少要同时骗过两处，不是漏看。

    v2.1（迁移 0051）新增 `run_deployment` 能力：project_admin 与 operator
    按设计 §5.1 拿到该能力（有意变更，更新钉死值而不是删守卫）。
    """
    assert {code: sorted(cap.value for cap in caps) for code, caps in rbac.ROLE_CAPABILITIES.items()} == {
        "project_admin": sorted(
            [
                "configure_schedule",
                "edit_project",
                "run_deployment",
                "run_inspection",
                "share_reports",
                "view_reports",
            ]
        ),
        "operator": sorted(["run_deployment", "run_inspection", "view_reports"]),
        "viewer": sorted(["view_reports"]),
    }


# ---------- 超管：不受限，但仍然要受"启用"约束 ----------


def test_superadmin_scope_is_unrestricted(server_app, server_admin):
    admin, _ = server_admin
    conn = db.connect(paths.db_file())
    scope = rbac.scope_for_user(admin, grants.roles_of(conn, admin.id))
    conn.close()
    assert scope.is_unrestricted is True
    assert scope.allows("any-project-at-all") is True


def test_disabled_superadmin_loses_everything(server_app, server_admin):
    admin, _ = server_admin
    conn = db.connect(paths.db_file())
    users_dao.set_enabled(conn, admin.id, False)
    disabled = users_dao.get(conn, admin.id)
    conn.close()
    assert rbac.capabilities_for(disabled, roles={}) == frozenset()
    for capability in rbac.Capability:
        assert rbac.can(disabled, capability, project_id="p-0001", roles={}) is False


# ---------- 接口层：越权请求得到 404 而不是别人的数据 ----------


def test_admin_pages_are_404_for_project_admin(server_app, two_projects, login, server_client):
    """项目管理员（operator 以上都不行）不能碰用户/授权/审计三个页面。"""
    from iims_server import db as db_module

    conn = db_module.connect(paths.db_file())
    grants.grant(
        conn, user_id=two_projects["alice"].id, project_id="p-0001", role_code="project_admin"
    )
    conn.close()
    login("alice", two_projects["password"])
    for path in ("/admin/users", "/admin/grants", "/admin/audit"):
        response = server_client.get(path)
        assert response.status_code == 404
        # 被能力拦下 ⇒ 应用统一渲染的 404 页（路由**确实存在**）；未知路径才是框架默认的
        # JSON 404。这条同时是非空跑护栏：admin 路由没挂载时会变成 application/json。
        assert response.headers["content-type"].startswith("text/html")


def test_admin_pages_are_200_for_superadmin(
    server_app, two_projects, server_admin, login, server_client
):
    """正向对照：同一批路径超管必须 200。

    没有这条，上面的 404 断言在"admin 路由根本没挂载"时**条件恒真**也照样过。
    """
    admin, password = server_admin
    login(admin.username, password)
    for path in ("/admin/users", "/admin/grants", "/admin/audit"):
        assert server_client.get(path).status_code == 200, path


def _admin_write_requests(user_id: str) -> list[tuple[str, dict]]:
    """管理面**全部**写路由（用户管理 5 条 + 授权 2 条）+ 能让它"看起来能成功"的字段。

    越权时这些字段一个都不该生效——写路由的 404 半边必须在**本套件**里独立成立，
    不能靠"去 Task 15/16 的模块翻"。
    """
    return [
        (
            "/admin/users",
            {
                "username": "mallory",
                "password": "Secret123456",
                "confirm_password": "Secret123456",
            },
        ),
        (f"/admin/users/{user_id}/enable", {}),
        (f"/admin/users/{user_id}/disable", {}),
        (f"/admin/users/{user_id}/reset-password", {"password": "Secret123456"}),
        (f"/admin/users/{user_id}/delete", {}),
        ("/admin/grants", {"user_id": user_id, "project_id": "p-0002", "role_code": "viewer"}),
        (f"/admin/grants/{user_id}/revoke", {"project_id": "p-0001"}),
    ]


def _admin_state(user_id: str) -> tuple:
    """管理面写路由能碰到的全部状态：用户数、目标用户整行、授权行、审计条数。"""
    conn = db.connect(paths.db_file())
    state = (
        users_dao.count(conn),
        users_dao.get(conn, user_id),
        sorted((m.user_id, m.project_id, m.role_code) for m in grants.list_all(conn)),
        audit_dao.count(conn),
    )
    conn.close()
    return state


def test_admin_write_routes_are_404_for_non_superadmin(
    server_app, two_projects, login, server_client
):
    """非超管拿**有效**会话 CSRF 打管理面全部写路由：全部 404，且一个副作用都不许有。

    token 刻意从 ``/me`` 取一个**有效**的会话 CSRF：否则请求会被 CSRF 的 400 提前挡下，
    用例就"靠别的机制侥幸通过"了（Task 15/16 同一先例）。
    """
    alice = two_projects["alice"]
    login("alice", two_projects["password"])
    token = extract_csrf(server_client.get("/me").text)
    assert token, "/me 没有可提交的 csrf_token"

    # 快照取在登录**之后**：登录自己会写一条审计，不能算成越权的副作用。
    before = _admin_state(alice.id)

    for url, data in _admin_write_requests(alice.id):
        response = server_client.post(url, data={"csrf_token": token, **data}, follow_redirects=False)
        assert response.status_code == 404, f"{url} 没校验能力，返回 {response.status_code}"
        assert response.headers["content-type"].startswith("text/html"), url

    assert _admin_state(alice.id) == before, "越权写入产生了副作用"


def test_admin_write_404_has_no_existence_oracle(server_app, two_projects, login, server_client):
    """同一条真实写路由下，"存在的用户 id"与"不存在的 id"响应必须完全一致。

    这是"不泄露存在性"的**精确**版本：能力依赖发生在 ``_target_or_404`` **之前**，所以非超管
    视角下"这个用户存在吗"无从判断。哪天把能力检查挪到目标查询之后，两者就会分叉
    （一个 404、一个 200 中文错误页），这条立刻红。
    """
    login("alice", two_projects["password"])
    token = extract_csrf(server_client.get("/me").text)
    existing = server_client.post(
        f"/admin/users/{two_projects['alice'].id}/disable",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    missing = server_client.post(
        "/admin/users/no-such-user-id-at-all/disable",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert existing.status_code == missing.status_code == 404
    # 字节相等是"无存在性 oracle"的充要断言：404 页的文案刻意把"页面不存在"与"你没有权限"
    # 合在一句里（"页面不存在，或你没有访问它的权限。"），两种 id 的响应因此无从区分。
    assert existing.text == missing.text
    # 同上面的非空跑护栏：路由确实存在（被权限拦下 ⇒ 应用渲染的 404 页）。
    assert existing.headers["content-type"].startswith("text/html")


def test_admin_responses_do_not_leak_existence(server_app, two_projects, login, server_client):
    """越权与"路径不存在"必须都是 404，且页面不带"无权限"/403 这类差别标记。

    精确口径（**别**过度声明成"响应字节相同"）：
    1. 保证：两者状态码同为 404，页面不出现 403 或「无权限」之类标记；
    2. 保证：不泄露"目标资源是否存在"——见 ``test_admin_write_404_has_no_existence_oracle``；
    3. 已知差异（有意不修）：未知路由是**框架默认 JSON 404**，而权限 404 是应用统一渲染的
       404 页（``app.py`` 的 ``PermissionError`` 处理器）。这个 content-type 差异只暴露
       "这条路径是不是一条真实路由"，不暴露资源存在性；要做到字节级一致就得连"是否登录"
       都藏掉（未知路径没有路由匹配 ⇒ ``get_current_user`` 不跑 ⇒ 导航栏不渲染），收益不抵
       ——未知路径返回 JSON 在服务器渲染应用里本就是体验瑕疵，一并归 S6 打磨。
    """
    login("alice", two_projects["password"])
    forbidden = server_client.get("/admin/users")
    missing = server_client.get("/no-such-page-at-all")
    assert forbidden.status_code == missing.status_code == 404
    assert "无权限" not in forbidden.text and "403" not in forbidden.text
    # 被权限拦下 ⇒ 应用渲染的 404 页（路由确实存在）。这也是本用例的非空跑护栏：
    # admin 路由没挂载时会退化成框架 JSON 404（见上面第 3 条）。
    assert forbidden.headers["content-type"].startswith("text/html")


# ---------- 接口层：首页端到端（两用户两项目互相看不到） ----------


def test_home_page_lists_only_my_project(server_app, two_projects, login, server_client):
    """端到端版的行级隔离：alice 首页出现 p-0001 且**不出现** p-0002，bob 反之。

    这是 S1 出口标准的字面表达（规格 §13）——上面的 scope/rbac 用例证明"判定正确"，
    这条证明"页面真的照判定渲染"。项目 id 只会来自 index.html 的授权表，
    所以"不出现"是一个能真的失败的断言（把 index() 的 roles 换成全部项目即变红）。
    """
    login("alice", two_projects["password"])
    alice_page = server_client.get("/").text
    assert "p-0001" in alice_page
    assert "p-0002" not in alice_page

    login("bob", two_projects["password"])
    bob_page = server_client.get("/").text
    assert "p-0002" in bob_page
    assert "p-0001" not in bob_page


def test_home_page_shows_nothing_without_grants(
    server_app, two_projects, no_grant_user, login, server_client
):
    """没有授权 ≠ 看到全部（接口层）：别人确有项目时，carol 首页仍只有"未授权"提示。

    这里刻意让 ``two_projects`` 也在场：若只建一个没有项目的库，"不出现任何项目 id"
    会退化成恒真断言（本来就没有 id 可显示），证明不了"没有授权 ≠ 看到全部"。
    """
    carol, password = no_grant_user
    login(carol.username, password)
    page = server_client.get("/").text
    assert "你还没有被授权任何项目" in page
    assert "p-0001" not in page
    assert "p-0002" not in page
