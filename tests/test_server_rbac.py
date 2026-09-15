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
    """库层不设 role_code 外键=任意字符串都能落库（手改/未来自定义角色）。

    代码不认识的角色必须**什么都换不来**：can 拒绝，capabilities_for 也不贡献任何能力。
    """
    user = _user()
    roles = {"p-0001": "auditor"}  # 代码里没有这个角色
    for capability in rbac.Capability:
        assert rbac.can(user, capability, project_id="p-0001", roles=roles) is False
    assert rbac.capabilities_for(user, roles=roles) == frozenset()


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
    """能力清单就是规格 §5.1 的 8 行，不多不少——防止顺手加能力忘了补规格。"""
    assert frozenset(rbac.Capability) == frozenset(
        {
            rbac.Capability.MANAGE_USERS,
            rbac.Capability.MANAGE_GRANTS,
            rbac.Capability.MANAGE_SETTINGS,
            rbac.Capability.EDIT_PROJECT,
            rbac.Capability.CONFIGURE_SCHEDULE,
            rbac.Capability.RUN_INSPECTION,
            rbac.Capability.VIEW_REPORTS,
            rbac.Capability.SHARE_REPORTS,
        }
    )
    # 规格 §5.1 的「查看结果与报告」与「下载报告」两行对四个角色**完全同号**，
    # 所以代码里合并成一个 VIEW_REPORTS（没有角色在两行上不同 → 合并是忠实的）。
    assert rbac.ROLE_CAPABILITIES["project_admin"] == frozenset(
        {
            rbac.Capability.EDIT_PROJECT,
            rbac.Capability.CONFIGURE_SCHEDULE,
            rbac.Capability.RUN_INSPECTION,
            rbac.Capability.VIEW_REPORTS,
            rbac.Capability.SHARE_REPORTS,
        }
    )
    assert rbac.ROLE_CAPABILITIES["operator"] == frozenset(
        {rbac.Capability.RUN_INSPECTION, rbac.Capability.VIEW_REPORTS}
    )
    assert rbac.ROLE_CAPABILITIES["viewer"] == frozenset({rbac.Capability.VIEW_REPORTS})


def test_role_labels_match_seeded_role_names(server_conn):
    """`ROLE_LABELS` 与迁移里种下的 `role.name` 必须逐字一致。

    同一条中文名放两处（代码常量 + 迁移种子行）就会漂移：改了迁移忘了代码，
    页面显示旧名字而授权页显示新名字。这里用真实库行钉住，而不是靠注释提醒。
    """
    rows = server_conn.execute("SELECT code, name FROM role").fetchall()
    seeded = {row["code"]: row["name"] for row in rows}
    assert seeded == dict(rbac.ROLE_LABELS)
