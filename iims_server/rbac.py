# iims_server/rbac.py
"""角色与能力（规格 §5.1）：四个内置角色的能力**写死在代码**，不做权限编辑器。

两条铁律：

1. 页面隐藏只是体验——**每个路由都重新校验**，隐藏绝不作为安全措施；
2. 全局能力（用户/授权/全局设置/身份策略/审计）只由三类全局职责分别持有；项目能力只在
   "被授权的那个项目里"成立。准备模式（``strict=False``）下旧超管仍全通，这是存量兼容，
   强制模式（``strict=True``，由 ``mfa_mode=enforced`` 派生）下旧标志不再产生任何能力。

本模块只依赖 stdlib（不 import itsdangerous / fastapi），所以两个 venv 都能直接用。
"""

from __future__ import annotations

from enum import Enum
from typing import Mapping

from .dao.scope import Scope, all_scope, for_projects
from .models import User

__all__ = [
    "Capability",
    "GLOBAL_CAPABILITIES",
    "GLOBAL_ROLE_CAPABILITIES",
    "GLOBAL_ROLES",
    "GLOBAL_ROLE_LABELS",
    "ROLE_CAPABILITIES",
    "ALL_CAPABILITIES",
    "ROLE_LABELS",
    "capabilities_for",
    "can",
    "require",
    "scope_for_user",
]


class Capability(str, Enum):
    """服务端全部能力。取值直接用于模板判断，所以是字符串枚举。"""

    MANAGE_USERS = "manage_users"
    MANAGE_GRANTS = "manage_grants"
    MANAGE_SETTINGS = "manage_settings"
    #: **新建 / 删除项目**——这是**全局**注册表动作，不属于任何项目（S2 Task 10）：
    #: ``projects_dao.create`` 完全忽略 scope、``delete`` 只做项目级可见性，所以安全性
    #: 全落在这个全局能力上。刻意**不**塞进 ``MANAGE_GRANTS``（"项目授权"名不副实），
    #: 也**不**下放给三个项目角色（``ROLE_CAPABILITIES`` 一个字不动）。
    MANAGE_PROJECTS = "manage_projects"
    #: 组合鉴别策略与绑定许可（M1，2026-12-01）。M1 阶段仍由 ``is_superadmin`` 短路覆盖，
    #: M2 才按职责映射到"安全管理员"。**不塞进 ``MANAGE_SETTINGS``**：后者的语义是
    #: "系统级配置（当前仅大模型供应商设置）"，把身份策略混进去会让 M2 无法只移交一项。
    MANAGE_IDENTITY_POLICY = "manage_identity_policy"
    #: 审批全局职责变更、管理账号启停、MFA 重置、鉴别参数降级。M1 尚未启用审批框架，
    #: 该能力先登记（M2 绑定到"系统管理员"），避免 M2 再改一次枚举与能力并集。
    APPROVE_IDENTITY_REQUEST = "approve_identity_request"
    # ---- 独立审计保护（M2 只做能力与归属；接收端/队列/健康页在 M3）----
    #: 审批审计目的地、保护与留存策略变更（安全管理员）
    APPROVE_AUDIT_POLICY = "approve_audit_policy"
    #: 查询审计事件全文（审计管理员）
    VIEW_AUDIT = "view_audit"
    #: 导出审计事件（审计管理员）
    EXPORT_AUDIT = "export_audit"
    #: 维护审计目的地、保护与留存策略（审计管理员）
    MANAGE_AUDIT_POLICY = "manage_audit_policy"
    #: 查看投递健康摘要（三类全局职责均持有，字段粒度不同；裁剪在服务层）
    VIEW_AUDIT_HEALTH = "view_audit_health"
    EDIT_PROJECT = "edit_project"
    CONFIGURE_SCHEDULE = "configure_schedule"
    RUN_INSPECTION = "run_inspection"
    RUN_DEPLOYMENT = "run_deployment"
    #: 规格 §5.1 的「查看结果与报告」与「下载报告」两行对四个角色**完全同号**，
    #: 所以这里合并成一个能力：没有哪个角色"能看不能下"或"能下不能看"。
    #: 将来若真的要拆开（比如只读访客禁下载），先改规格矩阵，再拆这个枚举。
    VIEW_REPORTS = "view_reports"
    SHARE_REPORTS = "share_reports"


#: 三类固定全局职责（PRD v4 §5.1）。**闭集**：新增职责必须先改本表与能力矩阵，
#: 不允许从库里读出"野职责"就当成有效职责（`GLOBAL_ROLE_CAPABILITIES.get` 查不到即空集）。
GLOBAL_ROLES = ("system_admin", "security_admin", "audit_admin")

#: 职责 → 能力（PRD v4 §5.1.1 的唯一实现）。`GLOBAL_CAPABILITIES` 只由此表并集而来，
#: 不要在这里之外再写一份"某职责有什么能力"。
GLOBAL_ROLE_CAPABILITIES: dict[str, frozenset["Capability"]] = {
    "system_admin": frozenset(
        {
            Capability.MANAGE_USERS,
            Capability.MANAGE_PROJECTS,
            Capability.MANAGE_SETTINGS,
            Capability.APPROVE_IDENTITY_REQUEST,
            Capability.VIEW_AUDIT_HEALTH,
        }
    ),
    "security_admin": frozenset(
        {
            Capability.MANAGE_GRANTS,
            Capability.MANAGE_IDENTITY_POLICY,
            Capability.APPROVE_AUDIT_POLICY,
            Capability.VIEW_AUDIT_HEALTH,
        }
    ),
    "audit_admin": frozenset(
        {
            Capability.VIEW_AUDIT,
            Capability.EXPORT_AUDIT,
            Capability.MANAGE_AUDIT_POLICY,
            Capability.VIEW_AUDIT_HEALTH,
        }
    ),
}

#: 职责中文名（页面展示；与迁移里的 CHECK 值一一对应）
GLOBAL_ROLE_LABELS: dict[str, str] = {
    "system_admin": "系统管理员",
    "security_admin": "安全管理员",
    "audit_admin": "审计管理员",
}

#: 全局能力：与具体项目无关，由三类职责分别持有（准备模式下旧超管仍全通）
GLOBAL_CAPABILITIES = frozenset(
    capability
    for capabilities in GLOBAL_ROLE_CAPABILITIES.values()
    for capability in capabilities
)

#: 三个项目角色的能力（超管不走这张表——它是"全部"）
ROLE_CAPABILITIES: dict[str, frozenset[Capability]] = {
    "project_admin": frozenset(
        {
            Capability.EDIT_PROJECT,
            Capability.CONFIGURE_SCHEDULE,
            Capability.RUN_INSPECTION,
            Capability.RUN_DEPLOYMENT,
            Capability.VIEW_REPORTS,
            Capability.SHARE_REPORTS,
        }
    ),
    "operator": frozenset(
        {Capability.RUN_INSPECTION, Capability.RUN_DEPLOYMENT, Capability.VIEW_REPORTS}
    ),
    "viewer": frozenset({Capability.VIEW_REPORTS}),
}

#: 超管 = 全部能力
ALL_CAPABILITIES = frozenset(Capability)

#: 角色中文名（页面展示；与迁移里的种子文案保持一致）
#:
#: 为什么留在这里而不是每次从 ``role`` 表读：本模块是纯函数、不碰数据库，页面渲染能力
#: 徽标时不该为四个常量多开一次查询；而"两份同源数据"的漂移风险由用例钉住——
#: ``test_role_labels_match_seeded_role_names`` 用真实库行逐字比对 ``role.name``。
ROLE_LABELS: dict[str, str] = {
    "superadmin": "超级管理员",
    "project_admin": "项目管理员",
    "operator": "巡检执行者",
    "viewer": "只读访客",
}


def can(
    user: User | None,
    capability: Capability,
    *,
    project_id: str | None = None,
    roles: Mapping[str, str] | None = None,
    global_role: str | None = None,
    strict: bool = False,
) -> bool:
    """判断能力。

    ``roles`` 是 ``{project_id: role_code}``（``dao.memberships.roles_of()`` 的形状）；
    ``global_role`` 是 ``user_global_role.role_code``（至多一个）。
    停用账号一切能力都没有——包括超管，这样"停用"就是真的停用。

    ``strict=False``（准备模式）保留 M1 的旧超管短路；``strict=True``（强制模式）下
    ``is_superadmin`` **不产生任何能力**，必须按职责 ∪ 项目角色判断（PRD v4 §5.3）。

    代码不认识的角色/职责（库里被手改成"野角色"）一律**换不到任何能力**：查不到就是空集合。
    """
    if user is None or not user.enabled:
        return False
    if not strict and user.is_superadmin:
        return True
    if capability in GLOBAL_CAPABILITIES:
        # 全局能力只认全局职责：项目管理员不会因为"在某个项目里是 admin"而拿到用户管理。
        return capability in GLOBAL_ROLE_CAPABILITIES.get(global_role or "", frozenset())
    if not project_id or not roles:
        return False
    role = roles.get(project_id)
    if role is None:
        return False
    return capability in ROLE_CAPABILITIES.get(role, frozenset())


def require(
    user: User | None,
    capability: Capability,
    *,
    project_id: str | None = None,
    roles: Mapping[str, str] | None = None,
    global_role: str | None = None,
    strict: bool = False,
) -> None:
    """不满足就抛 ``PermissionError``（路由层统一转 404，不暴露"存在但无权"）。"""
    if not can(
        user,
        capability,
        project_id=project_id,
        roles=roles,
        global_role=global_role,
        strict=strict,
    ):
        raise PermissionError(f"缺少能力：{capability.value}")


def capabilities_for(
    user: User | None,
    *,
    roles: Mapping[str, str] | None = None,
    global_role: str | None = None,
    strict: bool = False,
) -> frozenset[Capability]:
    """模板用来决定"显示哪些入口"；**绝不能**当作权限校验（那只在 can/require 里做）。

    未知角色/职责与 `can()` 同向：查不到就贡献空集合（fail-closed），不会"误以为有权限"。
    """
    if user is None or not user.enabled:
        return frozenset()
    if not strict and user.is_superadmin:
        return ALL_CAPABILITIES
    granted: set[Capability] = set(GLOBAL_ROLE_CAPABILITIES.get(global_role or "", frozenset()))
    for role in (roles or {}).values():
        granted |= ROLE_CAPABILITIES.get(role, frozenset())
    return frozenset(granted)


def scope_for_user(
    user: User, roles: Mapping[str, str] | None = None, *, strict: bool = False
) -> Scope:
    """用户的行级可见范围：准备模式下超管不受限，其余按被授权项目（空 = 什么都看不到）。

    停用账号取空范围：`can()` 对停用账号一律拒绝，若这里仍给超管 ``all_scope()``，
    就等于留下一个"能力全否、数据全见"的不一致状态——调用方漏查一次 ``enabled``
    就会泄露全部数据。所以这里把停用也做成失败方向一致的：什么都看不到。

    **强制模式下全局职责不扩张项目 Scope**（PRD v4 §5.1.2/§5.3）：没有显式项目角色
    就是空范围。只改 `can()` 不改这里，会让"进不了页面但列表/JSON 仍返回全量数据"
    的洞继续存在——这是 M2 的头号回归风险。
    """
    if not user.enabled:
        return for_projects(())
    if not strict and user.is_superadmin:
        return all_scope()
    return for_projects(roles or {})
