# tests/test_server_web_nav.py
"""侧栏一级导航（``iims_server/web/nav.py``）：分组可见性、路径与图标守卫。

为什么需要这组用例：导航从模板里的 11 个硬编码 ``<a>`` 改成数据表之后，
"某个入口漏进表里""路由改了忘改导航""职责有组但组里没入口""新入口没有图标分支"
这四类漂移**不会再被模板结构本身挡住**——模板只会安静地少渲染一项。
它们只能由断言挡住，而这里是最便宜的挡法（离线、不起 uvicorn、不连浏览器）。
"""

from __future__ import annotations

import pytest

from iims_server import rbac
from iims_server.web import nav

pytest.importorskip("fastapi")  # 桌面端没有 fastapi：整模块跳过

#: 侧栏**业务入口 + 全部管理入口**的权威全集（顺序即渲染顺序，超管视角）。
#: 改这里等于改产品：入口增删必须先改 ``nav.NAV_SECTIONS``，再改这张表。
_EXPECTED_ADMIN_HREFS = [
    "/",
    "/projects",
    "/admin/users",
    "/admin/approvals",
    "/admin/projects",
    "/settings/llm",
    "/settings/system-smtp",
    "/admin/grants",
    "/admin/duties",
    "/admin/identity",
    "/admin/audit",
]


def _labels(sections) -> list[list[str]]:
    return [[item.label for item in sec.items] for sec in sections]


def test_no_duty_user_sees_single_untitled_section():
    """无任何全局职责：只剩业务组，且**标题被置空**——视觉与分组前逐字一致。"""
    sections = nav.visible_sections(frozenset())

    assert _labels(sections) == [["工作台", "项目管理"]]
    assert sections[0].title == ""
    assert sections[0].duty is None


def test_all_capabilities_render_four_sections_in_duty_order():
    """准备模式超管拿到 ``ALL_CAPABILITIES`` → 四组全开，顺序与 ``GLOBAL_ROLES`` 一致。"""
    sections = nav.visible_sections(rbac.ALL_CAPABILITIES)

    assert [sec.title for sec in sections] == [
        "巡检业务",
        "系统管理员",
        "安全管理员",
        "审计管理员",
    ]
    assert [sec.duty for sec in sections] == [
        None,
        "system_admin",
        "security_admin",
        "audit_admin",
    ]
    assert _labels(sections) == [
        ["工作台", "项目管理"],
        ["用户管理", "审批记录", "项目注册", "模型设置", "邮件通道"],
        ["项目授权", "职责分配", "身份策略"],
        ["操作审计"],
    ]


@pytest.mark.parametrize(
    ("duty", "expected_title", "expected_labels"),
    [
        ("system_admin", "系统管理员", ["用户管理", "审批记录", "项目注册", "模型设置", "邮件通道"]),
        ("security_admin", "安全管理员", ["项目授权", "职责分配", "身份策略"]),
        ("audit_admin", "审计管理员", ["操作审计"]),
    ],
)
def test_single_duty_sees_business_plus_own_section(
    duty, expected_title, expected_labels
):
    """一人一职责：只多出自己那一组，别人的入口一个都不出现。"""
    sections = nav.visible_sections(rbac.GLOBAL_ROLE_CAPABILITIES[duty])

    assert [sec.title for sec in sections] == ["巡检业务", expected_title]
    assert _labels(sections) == [["工作台", "项目管理"], expected_labels]


def test_capability_missing_hides_whole_section():
    """能力不足时**整组消失**（含标题），不留空标题——例如只有 VIEW_AUDIT 的人不该看到「安全管理员」。"""
    sections = nav.visible_sections(frozenset({rbac.Capability.VIEW_AUDIT}))

    assert [sec.title for sec in sections] == ["巡检业务", "审计管理员"]


def test_nav_items_use_declared_capabilities_and_unique_hrefs():
    """声明表自身的完整性：能力必须是枚举成员、href/active 不重复、标签不重复。"""
    items = [item for sec in nav.NAV_SECTIONS for item in sec.items]

    for item in items:
        assert item.capability is None or isinstance(item.capability, rbac.Capability), item
        assert item.href.startswith("/"), item
    assert len({item.href for item in items}) == len(items)
    assert len({item.active for item in items}) == len(items)
    assert len({item.label for item in items}) == len(items)


def test_every_global_role_owns_a_non_empty_section():
    """每个职责都要有落脚的组：否则该职责的人登录后"有权限却无入口"。"""
    owned = {sec.duty for sec in nav.NAV_SECTIONS if sec.duty}
    assert owned == set(rbac.GLOBAL_ROLES)


def test_hrefs_match_the_authoritative_list():
    """入口全集与顺序钉死：漏一项（或插错位置）就红。"""
    hrefs = [item.href for sec in nav.NAV_SECTIONS for item in sec.items]
    assert hrefs == _EXPECTED_ADMIN_HREFS


def test_nav_icons_have_a_branch_for_every_entry():
    """每个入口都必须能画出图标：``_nav_icon.html`` 漏分支时渲染成空 ``<svg>``，不会报错。"""
    from iims_server.web.rendering import templates

    module = templates.get_template("_nav_icon.html").module
    for item in (item for sec in nav.NAV_SECTIONS for item in sec.items):
        svg = module.nav_icon(item.active)
        assert "<svg" in svg, item
        assert any(shape in svg for shape in ("<path", "<circle", "<rect")), (
            f"{item.label}（{item.active}）没有图标分支：_nav_icon.html 少一条 elif"
        )


def test_base_template_renders_sections_and_moves_about_out_of_nav():
    """模板层：组标题数量随能力变化；「关于」不再占主导航位，但仍在内容页页脚可达。"""
    from types import SimpleNamespace

    from iims_server.web.rendering import templates

    def render(capabilities):
        return templates.get_template("base.html").render(
            user=SimpleNamespace(username="u", display_name="U"),
            capabilities=capabilities,
            nav_sections=nav.visible_sections(capabilities),
            active="home",
            context_path="",
            csrf_token="",
            strict=False,
        )

    admin_html = render(rbac.ALL_CAPABILITIES)
    admin_nav = admin_html.split('<nav class="nav"')[1].split("</nav>")[0]
    assert admin_nav.count('class="nav-sec"') == 4
    assert admin_nav.count("<a href=") == len(_EXPECTED_ADMIN_HREFS)
    assert "/about" not in admin_nav, "关于页不该再占主导航位"
    assert admin_html.count('href="/about"') == 1, "关于页必须在内容页页脚仍可达（且只有一处）"

    plain_html = render(frozenset())
    plain_nav = plain_html.split('<nav class="nav"')[1].split("</nav>")[0]
    assert 'class="nav-sec"' not in plain_nav, "单组时不该渲染标题"
    assert plain_nav.count("<a href=") == 2


def test_context_path_prefixes_nav_links():
    """``context_path`` 部署下侧栏链接必须带前缀（数据表里的 href 都是站内绝对路径）。"""
    from types import SimpleNamespace

    from iims_server.web.rendering import templates

    html = templates.get_template("base.html").render(
        user=SimpleNamespace(username="u", display_name="U"),
        capabilities=rbac.ALL_CAPABILITIES,
        nav_sections=nav.visible_sections(rbac.ALL_CAPABILITIES),
        active="home",
        context_path="/iims",
        csrf_token="",
        strict=False,
    )
    nav_block = html.split('<nav class="nav"')[1].split("</nav>")[0]
    assert 'href="/iims/projects"' in nav_block
    assert 'href="/projects"' not in nav_block


def _registered_paths(app) -> set[str]:
    """收集应用里**全部**已注册路径（含子路由）。

    ⚠️ 不能直接读 ``app.routes`` 的 ``.path``：当前 Starlette 的 ``include_router()``
    产出的是 ``_IncludedRouter`` 包装对象，它**没有** ``.path``/``.routes``，真正的子路由
    挂在 ``.original_router.routes`` 上。只看顶层会得到 3 条路径（``/static`` 与两个文档页），
    于是本用例会把每个 href 都判成"未注册"——那是假红，不是真问题。
    """
    paths: set[str] = set()
    stack = list(app.routes)
    while stack:
        route = stack.pop()
        path = getattr(route, "path", None)
        if isinstance(path, str):
            paths.add(path)
        children = getattr(route, "routes", None)
        if not children:
            original = getattr(route, "original_router", None)
            children = getattr(original, "routes", None)
        stack.extend(children or ())
    return paths


def test_nav_hrefs_are_registered_routes(tmp_path, monkeypatch):
    """每个 href 都必须真的能打开：路由改名后导航不会 404 才算过关。"""
    from fastapi.testclient import TestClient

    from iims_server.core import secrets as core_secrets
    from iims_server import db, paths
    from iims_server.web.app import create_app

    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))
    master_key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), master_key)
    conn = db.connect(paths.db_file())
    db.migrate(conn)
    conn.close()
    app = create_app(master_key=master_key, cookie_secure=False, context_path="")

    registered = _registered_paths(app)
    missing = [
        item.href
        for sec in nav.NAV_SECTIONS
        for item in sec.items
        if item.href not in registered
    ]
    assert not missing, f"导航里有未注册的路由：{missing}"

    with TestClient(app) as client:
        # 应用能起来 = rendering → nav 的导入没有形成循环（真起不来时这里就炸）。
        # 路由存在性由上面的 registered 判定，不依赖登录态与数据。
        assert client.get("/", follow_redirects=False).status_code == 303
