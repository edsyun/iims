# tests/test_server_isolation.py
"""S1 出口标准：项目隔离与越权不变量。

每个用例都是"两用户两项目"格局：alice 在 p-0001，bob 在 p-0002，
然后用 API 与 DAO 两个层面互相尝试越权。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims.core import auth as core_auth  # noqa: E402
from iims_server import db, paths, rbac  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import for_projects  # noqa: E402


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
    """没有授权 ≠ 看到全部：新用户必须看到空结果（即使这两个项目确实存在）。"""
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
    """
    assert {code: sorted(cap.value for cap in caps) for code, caps in rbac.ROLE_CAPABILITIES.items()} == {
        "project_admin": sorted(
            [
                "configure_schedule",
                "edit_project",
                "run_inspection",
                "share_reports",
                "view_reports",
            ]
        ),
        "operator": sorted(["run_inspection", "view_reports"]),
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
        assert server_client.get(path).status_code == 404


def test_admin_responses_do_not_leak_existence(server_app, two_projects, login, server_client):
    """越权与"不存在"必须给同样的响应：都 404，页面上不出现"无权限"这类区别信息。"""
    login("alice", two_projects["password"])
    forbidden = server_client.get("/admin/users")
    missing = server_client.get("/no-such-page-at-all")
    assert forbidden.status_code == missing.status_code == 404
    assert "无权限" not in forbidden.text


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
