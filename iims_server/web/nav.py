# iims_server/web/nav.py
"""侧栏一级导航的**唯一声明表**（组 = 全局职责）。

为什么要有这张表：侧栏此前是 ``base.html`` 里 11 个连续 ``<a>``，分组信息只存在于人的
脑子里；而"哪些入口属于哪类职责"在 :data:`iims_server.rbac.GLOBAL_ROLE_CAPABILITIES`
里已经是一份权威数据。把导航写成数据、组标题直接取职责中文名，界面就与能力矩阵同源，
不会再出现"入口插在 X 之后"式的平铺理由（项目二级导航踩过同样的坑，见
``docs/designs/2026-11-20-project-nav-grouping-design.md``）。

三条渲染规则（由 :func:`visible_sections` 实现）：

1. **可见性只看能力**，不看 ``global_role`` 字段——强制模式（``strict=True``）下旧超管
   标志失效后自动收缩，与 PRD v4 §5.3 同向；也因此模板不需要知道"我是哪个职责"。
2. **空组整块不渲染**（含标题），不留空标题。
3. **只有一个可见组时把标题置空**——普通用户看到的仍是"两项平铺"，分组只对管理员出现。

新增入口的顺序：**先归组、再落位**（写进 ``NAV_SECTIONS``），不许再造"插在某项之后"的理由。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .. import rbac

__all__ = ["NAV_SECTIONS", "NavItem", "NavSection", "visible_sections"]


@dataclass(frozen=True)
class NavItem:
    """一个侧栏入口。

    ``active`` 是模板里 ``active`` 变量的取值（与路由渲染时传的那个字符串一致），
    既用于高亮判定，也用于在 ``_nav_icon.html`` 里选图标——**一个键管两件事**，
    避免"高亮对了图标错了"这种只能靠肉眼发现的偏差。
    """

    label: str
    href: str
    active: str
    #: ``None`` = 所有登录用户可见（业务入口）；否则是 ``rbac.Capability`` 成员。
    capability: rbac.Capability | None = None


@dataclass(frozen=True)
class NavSection:
    """一组入口。``title`` 是组标题（= 职责中文名），空串表示不渲染标题。"""

    title: str
    #: 归属职责代码（``rbac.GLOBAL_ROLES`` 之一）；``None`` = 业务组，不属于任何职责。
    duty: str | None
    items: tuple[NavItem, ...]


#: 组顺序 = ``rbac.GLOBAL_ROLES`` 的顺序（系统 → 安全 → 审计）+ 最前面的业务组；
#: 组内顺序按动作动线（管人 → 审批 → 建项目 → 配置）。
NAV_SECTIONS: tuple[NavSection, ...] = (
    NavSection(
        title="巡检业务",
        duty=None,
        items=(
            NavItem("工作台", "/", "home"),
            NavItem("项目管理", "/projects", "projects"),
        ),
    ),
    NavSection(
        title="系统管理员",
        duty="system_admin",
        items=(
            NavItem("用户管理", "/admin/users", "admin_users", rbac.Capability.MANAGE_USERS),
            NavItem(
                "审批记录",
                "/admin/approvals",
                "admin_approvals",
                rbac.Capability.APPROVE_IDENTITY_REQUEST,
            ),
            NavItem(
                "项目注册",
                "/admin/projects",
                "admin_projects",
                rbac.Capability.MANAGE_PROJECTS,
            ),
            NavItem(
                "模型设置",
                "/settings/llm",
                "llm_settings",
                rbac.Capability.MANAGE_SETTINGS,
            ),
            NavItem(
                "邮件通道",
                "/settings/system-smtp",
                "system_smtp",
                rbac.Capability.MANAGE_SETTINGS,
            ),
        ),
    ),
    NavSection(
        title="安全管理员",
        duty="security_admin",
        items=(
            NavItem("项目授权", "/admin/grants", "admin_grants", rbac.Capability.MANAGE_GRANTS),
            # 「职责分配」就是 /admin/duties：发起职责变更申请。它与「项目授权」同受
            # MANAGE_GRANTS 门控（routes_governance.py 的 _REQUIRE_MANAGE_GRANTS），
            # 两者同属安全管理员——所以放在同一组里不是巧合。
            NavItem("职责分配", "/admin/duties", "admin_duties", rbac.Capability.MANAGE_GRANTS),
            NavItem(
                "身份策略",
                "/admin/identity",
                "admin_identity",
                rbac.Capability.MANAGE_IDENTITY_POLICY,
            ),
        ),
    ),
    NavSection(
        title="审计管理员",
        duty="audit_admin",
        items=(
            NavItem("操作审计", "/admin/audit", "admin_audit", rbac.Capability.VIEW_AUDIT),
        ),
    ),
)


def visible_sections(
    capabilities: frozenset[rbac.Capability] | None = None,
) -> list[NavSection]:
    """按能力裁出**本次请求该渲染的组**（模板只负责遍历，不再写任何 if）。

    ``capabilities`` 是 ``rbac.capabilities_for()`` 的产物（模板上下文里的
    ``capabilities``）。空集合/``None`` 时只留业务组——这正是未登录页与无职责用户的形态。
    """
    granted = capabilities or frozenset()
    sections: list[NavSection] = []
    for section in NAV_SECTIONS:
        items = tuple(
            item
            for item in section.items
            if item.capability is None or item.capability in granted
        )
        if items:
            sections.append(replace(section, items=items))
    # 只剩一组时不渲染标题：普通用户的侧栏因此与"分组前"逐像素一致，
    # 分组是管理员的渐进披露，不是所有人的视觉噪音。
    if len(sections) == 1:
        sections[0] = replace(sections[0], title="")
    return sections
