"""能力矩阵：超管全局、项目角色只在被授权项目内生效。

用例分三类：

1. 规格 §5.1 矩阵的直接翻译（超管全通、全局能力仅超管、项目能力限被授权项目）；
2. **失败方向**用例：停用账号、无授权、库里有代码不认识的"野角色" → 一律拒绝；
3. **一致性**用例：`ROLE_CAPABILITIES` 的键与迁移种子行、`ROLE_LABELS` 与种子 `role.name`
   必须一致（两份同源数据放两处会漂移，所以用断言钉住，而不是靠注释提醒）。

本模块只依赖 stdlib，所以本文件在两个 venv 里都能直接跑（不需要 importorskip）。
"""

from __future__ import annotations

import pytest

from iims_server import rbac
from iims_server.models import BUILTIN_ROLES, PROJECT_ROLES, User


def _user(*, superadmin=False, enabled=True) -> User:
    return User(
        id="u1",
        username="alice",
        display_name="",
        password={},
        is_superadmin=superadmin,
        enabled=enabled,
    )


def test_superadmin_has_every_capability_anywhere():
    user = _user(superadmin=True)
    for capability in rbac.Capability:
        assert rbac.can(user, capability, project_id="p-0001", roles={}) is True


def test_global_capabilities_are_superadmin_only():
    """项目管理员也不能建用户或改授权（规格 §5.1）。"""
    admin = _user()
    roles = {"p-0001": "project_admin"}
    for capability in rbac.GLOBAL_CAPABILITIES:
        assert rbac.can(admin, capability, project_id="p-0001", roles=roles) is False


def test_project_capabilities_only_inside_granted_project():
    admin = _user()
    roles = {"p-0001": "project_admin"}
    assert rbac.can(admin, rbac.Capability.EDIT_PROJECT, project_id="p-0001", roles=roles) is True
    assert rbac.can(admin, rbac.Capability.EDIT_PROJECT, project_id="p-0002", roles=roles) is False


def test_operator_can_run_but_not_edit_or_share():
    operator = _user()
    roles = {"p-0001": "operator"}
    assert rbac.can(operator, rbac.Capability.RUN_INSPECTION, project_id="p-0001", roles=roles) is True
    assert rbac.can(operator, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles=roles) is True
    assert rbac.can(operator, rbac.Capability.EDIT_PROJECT, project_id="p-0001", roles=roles) is False
    assert rbac.can(operator, rbac.Capability.CONFIGURE_SCHEDULE, project_id="p-0001", roles=roles) is False
    assert rbac.can(operator, rbac.Capability.SHARE_REPORTS, project_id="p-0001", roles=roles) is False


def test_viewer_can_only_view():
    viewer = _user()
    roles = {"p-0001": "viewer"}
    assert rbac.can(viewer, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles=roles) is True
    for capability in (
        rbac.Capability.RUN_INSPECTION,
        rbac.Capability.EDIT_PROJECT,
        rbac.Capability.CONFIGURE_SCHEDULE,
        rbac.Capability.SHARE_REPORTS,
    ):
        assert rbac.can(viewer, capability, project_id="p-0001", roles=roles) is False


def test_share_counts_as_write():
    """分享会向群里推消息，属写操作 → 只有管理员以上（规格 §5.1）。"""
    assert rbac.Capability.SHARE_REPORTS in rbac.ROLE_CAPABILITIES["project_admin"]
    assert rbac.Capability.SHARE_REPORTS not in rbac.ROLE_CAPABILITIES["operator"]
    assert rbac.Capability.SHARE_REPORTS not in rbac.ROLE_CAPABILITIES["viewer"]


def test_no_grant_means_no_project_capability():
    user = _user()
    assert rbac.can(user, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles={}) is False


def test_disabled_user_has_no_capability():
    user = _user(superadmin=True, enabled=False)
    assert rbac.can(user, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles={}) is False


def test_require_raises_permission_error():
    user = _user()
    roles = {"p-0001": "viewer"}
    rbac.require(user, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles=roles)
    with pytest.raises(PermissionError):
        rbac.require(user, rbac.Capability.EDIT_PROJECT, project_id="p-0001", roles=roles)


def test_scope_for_user():
    superadmin = _user(superadmin=True)
    assert rbac.scope_for_user(superadmin, {}).is_unrestricted is True
    normal = _user()
    scope = rbac.scope_for_user(normal, {"p-0002": "viewer"})
    assert scope.allows("p-0002") is True and scope.allows("p-0001") is False


# --- 失败方向：未知角色、停用账号的 scope -------------------------------------


def test_unknown_role_is_fail_closed():
    """代码不认识的角色必须**什么都换不来**：can 拒绝，capabilities_for 也不贡献任何能力。

    真实来路不是"手改 membership"——**库层有外键**（``membership.role_code REFERENCES
    role(code)`` 且 ``PRAGMA foreign_keys=ON``），写一个不存在的 code 会直接 IntegrityError。
    真正的来路是有人往 ``role`` 表里插了一行新角色（那张表没有"只许内置"的约束），
    或将来加了自定义角色功能：那时成员行合法，而能力矩阵里没有它 → 必须失败关闭。
    """
    user = _user()
    roles = {"p-0001": "auditor"}  # 代码里没有这个角色
    for capability in rbac.Capability:
        assert rbac.can(user, capability, project_id="p-0001", roles=roles) is False
    assert rbac.capabilities_for(user, roles=roles) == frozenset()


def test_membership_role_code_has_a_foreign_key_to_role(server_conn):
    """把上面那条注释里的事实钉住：``role_code`` 确实有外键，所以"未知角色"不可能来自
    脏 membership 行；真正的来路是有人往 ``role`` 表里插了一行新角色。

    这条用例的价值：哪天有人为了省事把外键去掉，它会失败，提醒他上面那条测试的前提变了。
    """
    import sqlite3

    server_conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
        ("u1", "alice", "{}", "2026-09-14T00:00:00"),
    )
    # ① 矩阵里没有、role 表里也没有 → 外键拦住
    with pytest.raises(sqlite3.IntegrityError):
        server_conn.execute(
            "INSERT INTO membership(user_id, project_id, role_code, created_at) "
            "VALUES ('u1', 'p-0001', 'auditor', '2026-09-14T00:00:00')"
        )
    # ② role 表没有"只许内置"约束：插一行新角色之后，成员行就合法了 —— 这才是未知角色的真实来路
    server_conn.execute("INSERT INTO role(code, name) VALUES ('auditor', '审计员')")
    server_conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1', 'p-0001', 'auditor', '2026-09-14T00:00:00')"
    )
    assert server_conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 1


def test_can_and_require_handle_missing_user():
    """守卫的边界：``None`` 用户一律拒绝（漏掉这条判断会让匿名请求拿到超管待遇）。"""
    assert rbac.can(None, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles={}) is False
    assert rbac.can(None, rbac.Capability.MANAGE_USERS) is False
    with pytest.raises(PermissionError):
        rbac.require(None, rbac.Capability.VIEW_REPORTS, project_id="p-0001", roles={})


def test_project_capability_needs_a_project_id():
    """``not project_id`` 那一半守卫：有角色但没给项目时不能放行。

    漏掉它会让"项目能力"在缺少项目上下文时意外通过——那是最危险的一类退化。
    """
    user = _user()
    roles = {"p-0001": "project_admin"}
    assert rbac.can(user, rbac.Capability.EDIT_PROJECT, roles=roles) is False
    assert rbac.can(user, rbac.Capability.EDIT_PROJECT, project_id="", roles=roles) is False
    with pytest.raises(PermissionError):
        rbac.require(user, rbac.Capability.EDIT_PROJECT, roles=roles)


def test_disabled_user_gets_empty_scope():
    """停用是"真的停用"：连超管的 scope 也要收敛成"什么都看不到"。

    不能返回不受限 scope——否则调用方一旦忘了先查 enabled，停用超管反而能看到全部数据；
    空 ``for_projects([])`` 的失败方向是"看不到"，与 ``can()`` 的结论一致。
    """
    disabled = _user(superadmin=True, enabled=False)
    scope = rbac.scope_for_user(disabled, {"p-0001": "project_admin"})
    assert scope.is_unrestricted is False
    assert scope.allows("p-0001") is False
    assert scope.allows("p-0002") is False


# --- 一致性：代码里的角色表 vs 迁移种子行 -------------------------------------


def test_role_capabilities_cover_only_project_roles():
    """超管不走 ROLE_CAPABILITIES（它是"全部"），所以键必须正好是三个项目角色。"""
    assert frozenset(rbac.ROLE_CAPABILITIES) == frozenset(PROJECT_ROLES)
    assert "superadmin" not in rbac.ROLE_CAPABILITIES
    assert frozenset(rbac.ROLE_LABELS) == frozenset(BUILTIN_ROLES)


def test_capability_matches_spec_matrix():
    """能力清单 = 规格 §5.1 的 8 行 **+ 全局动作能力**，不多不少。

    ``MANAGE_PROJECTS``（新建 / 删除项目）是 S2 新增的**全局**能力：建 / 删是注册表动作，
    不属于任何项目，塞进 ``MANAGE_GRANTS`` 会让"项目授权"名不副实。

    组合鉴别（M1）再加两个**全局**能力，理由见 ``rbac.Capability`` 里的逐条注释：
    ``MANAGE_IDENTITY_POLICY``（鉴别策略、签发绑定许可）与 ``APPROVE_IDENTITY_REQUEST``
    （审批职责变更、MFA 重置）**刻意不并进** ``MANAGE_SETTINGS`` / ``MANAGE_USERS``——
    M2 的职责分离要求它们能被单独移交给"安全管理员"，混进既有能力就没法只移交一项。
    M1 阶段两者都由 ``is_superadmin`` 短路覆盖，所以三个项目角色的能力集合**不变**
    （见 ``test_capability_matrix_is_unchanged`` 与下面的逐角色断言）。
    """
    assert frozenset(rbac.Capability) == frozenset(
        {
            rbac.Capability.MANAGE_USERS,
            rbac.Capability.MANAGE_GRANTS,
            rbac.Capability.MANAGE_SETTINGS,
            rbac.Capability.MANAGE_PROJECTS,
            rbac.Capability.MANAGE_IDENTITY_POLICY,
            rbac.Capability.APPROVE_IDENTITY_REQUEST,
            # M2：独立审计保护的能力与归属先落定（接收端在 M3）
            rbac.Capability.APPROVE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT,
            rbac.Capability.EXPORT_AUDIT,
            rbac.Capability.MANAGE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT_HEALTH,
            rbac.Capability.EDIT_PROJECT,
            rbac.Capability.CONFIGURE_SCHEDULE,
            rbac.Capability.RUN_INSPECTION,
            rbac.Capability.RUN_DEPLOYMENT,
            rbac.Capability.VIEW_REPORTS,
            rbac.Capability.SHARE_REPORTS,
        }
    )
    # 新增的全局能力必须真的进 GLOBAL_CAPABILITIES（否则项目管理员会拿到它）
    assert rbac.Capability.MANAGE_PROJECTS in rbac.GLOBAL_CAPABILITIES
    assert rbac.Capability.MANAGE_IDENTITY_POLICY in rbac.GLOBAL_CAPABILITIES
    assert rbac.Capability.APPROVE_IDENTITY_REQUEST in rbac.GLOBAL_CAPABILITIES
    # M2：全局能力集合必须恰好等于三类职责能力的并集（多一项 = 有职责承载不了的能力，
    # 少一项 = 有职责悄悄多拿了权）。
    assert rbac.GLOBAL_CAPABILITIES == frozenset(
        capability
        for capabilities in rbac.GLOBAL_ROLE_CAPABILITIES.values()
        for capability in capabilities
    )
    assert set(rbac.GLOBAL_ROLE_CAPABILITIES) == set(rbac.GLOBAL_ROLES)
    assert rbac.GLOBAL_ROLE_CAPABILITIES["system_admin"] == frozenset(
        {
            rbac.Capability.MANAGE_USERS,
            rbac.Capability.MANAGE_PROJECTS,
            rbac.Capability.MANAGE_SETTINGS,
            rbac.Capability.APPROVE_IDENTITY_REQUEST,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        }
    )
    assert rbac.GLOBAL_ROLE_CAPABILITIES["security_admin"] == frozenset(
        {
            rbac.Capability.MANAGE_GRANTS,
            rbac.Capability.MANAGE_IDENTITY_POLICY,
            rbac.Capability.APPROVE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        }
    )
    assert rbac.GLOBAL_ROLE_CAPABILITIES["audit_admin"] == frozenset(
        {
            rbac.Capability.VIEW_AUDIT,
            rbac.Capability.EXPORT_AUDIT,
            rbac.Capability.MANAGE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        }
    )
    # 规格 §5.1 的「查看结果与报告」与「下载报告」两行对四个角色**完全同号**，
    # 所以代码里合并成一个 VIEW_REPORTS（没有角色在两行上不同 → 合并是忠实的）。
    assert rbac.ROLE_CAPABILITIES["project_admin"] == frozenset(
        {
            rbac.Capability.EDIT_PROJECT,
            rbac.Capability.CONFIGURE_SCHEDULE,
            rbac.Capability.RUN_INSPECTION,
            rbac.Capability.RUN_DEPLOYMENT,
            rbac.Capability.VIEW_REPORTS,
            rbac.Capability.SHARE_REPORTS,
        }
    )
    assert rbac.ROLE_CAPABILITIES["operator"] == frozenset(
        {rbac.Capability.RUN_INSPECTION, rbac.Capability.RUN_DEPLOYMENT, rbac.Capability.VIEW_REPORTS}
    )
    assert rbac.ROLE_CAPABILITIES["viewer"] == frozenset({rbac.Capability.VIEW_REPORTS})


def test_role_labels_match_seeded_role_names(server_conn):
    """`ROLE_LABELS` 与迁移里种下的 `role.name` 必须逐字一致。

    同一条中文名放两处（代码常量 + 迁移种子行）就会漂移：改了迁移忘了代码，
    页面显示旧名字而授权页显示新名字。这里用真实库行钉住，而不是靠注释提醒。

    只比**内置**角色（is_builtin = 1）：将来若支持自定义角色，那些行不该让这条失败。
    """
    rows = server_conn.execute("SELECT code, name FROM role WHERE is_builtin = 1").fetchall()
    seeded = {row["code"]: row["name"] for row in rows}
    assert seeded == dict(rbac.ROLE_LABELS)
