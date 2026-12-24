# tests/browser/test_server_shell.py
"""全站骨架 / 项目二级导航 / 关于页（真实浏览器），对应功能用例 §3.1 TC-SHELL-001~007。

钉住的都是**当前实现的事实**（`base.html` + `_project_nav_macro.html` + `routes_home.py`），
对文档（写于 2026-11-17）过时处的适配都在各条 docstring 里写明：

- 项目二级导航 **2026-11-20 起是「4 组 17 入口两行分组」**（`_project_nav_macro.html`）：
  组行 4 个组名链接 + 4 条 tab 行（17 个入口 href **全部**渲染进 HTML，非当前组行带
  `hidden` 属性但必须在 HTML 里——模板红线 1）；非 active 项不输出 class 属性（红线 2）。
  TC-SHELL-001 / TC-SHELL-004 的「恰好 14 入口」适配为 17 入口；**函数名保留文档原名**
  （便于与用例表对号），实际断言以当前宏 DOM 为准；
- 侧栏全局入口 **2026-11-22 起多一个「模型设置」**（`/settings/llm`，MANAGE_SETTINGS）；
  第一个入口的 label 是「工作台」——文档里写的「我的项目」是首页台账区块的标题，
  不是侧栏导航的 label；
- 主题切换当前 JS 实现：切到深色写 `localStorage['iims-theme']='dark'`，
  切回浅色写 `'light'`（并移除 `<html data-theme>`）；
- 纯未知路由走 **FastAPI 默认 JSON 404**（`{"detail":"Not Found"}`）；HTML 404 页
  （404.html）只留给越权（PermissionError 统一 404）——两套 404 分工不同，别混。

车道硬约束（`conftest.py` 模块说明）：只造空项目（`create_project`，三类对象都不造），
绝不连真实目标；登录态断言一律走 `page.goto().status` 或同源读取；
`logged_in_page`（超管）与 `viewer_page`（普通用户）各自独立 context，杜绝会话串台。
"""

from __future__ import annotations

import pytest
from iims_server import version_string

from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import ADMIN_USERNAME, VIEWER_USERNAME, grant_project_role

pytestmark = pytest.mark.browser

#: 项目二级导航的权威「4 组 17 入口」（唯一来源 `_project_nav_macro.html` 的 groups；
#: 入口路径与 tests/test_server_web_project_entries.py::_CAPABILITY_PATHS 一一对应，
#: 顺序也一致）。改宏必须同步改这里，否则这条用例会把分组结构钉死在旧形状上。
NAV_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("巡检执行", (
        ("targets", "应用巡检"),
        ("instances", "数据库巡检"),
        ("monitoring", "主机巡检"),
        ("flink", "数据同步"),
        ("rocketmq", "消息队列"),
        ("k8s", "K8s 集群"),
    )),
    ("监控看板", (
        ("logs", "日志监控"),
        ("ngx", "入口看板"),
        ("api-stats", "接口调用分析"),
        ("sync-check", "数据对账"),
    )),
    ("资产容量", (
        ("table-stats", "表空间一览"),
        ("cmdb", "资产台账"),
    )),
    ("运营闭环", (
        ("deploy", "部署管理"),
        ("alerts", "告警管理"),
        ("todos", "运维待办"),
        ("trend", "趋势分析"),
        ("reports", "巡检历史"),
    )),
)

#: 17 个入口的路径尾段（扁平，按宏渲染顺序）。
NAV_ENTRY_PATHS: tuple[str, ...] = tuple(
    path for _, entries in NAV_GROUPS for path, _ in entries
)


def _expected_nav_hrefs(slug: str) -> list[str]:
    """按宏渲染顺序排出 `<nav class="project-nav">` 里全部链接的 href。

    顺序 = 组行 4 个组名链接（各落到该组第一个入口）+ 4 条 tab 行的 17 个入口。
    """
    base = f"/projects/{slug}"
    hrefs = [f"{base}/{entries[0][0]}" for _, entries in NAV_GROUPS]
    hrefs.extend(f"{base}/{path}" for path in NAV_ENTRY_PATHS)
    return hrefs


def _nav_href_list(page) -> list[str]:
    """按 DOM 顺序取 `<nav class="project-nav">` 里全部 `<a>` 的 href。"""
    return page.eval_on_selector_all(
        "nav.project-nav a", "els => els.map(e => e.getAttribute('href'))"
    )


def test_project_nav_has_exactly_fourteen_entries(logged_in_page):
    """TC-SHELL-001：项目子页面的二级导航按「4 组 17 入口两行分组」渲染并高亮当前页。

    函数名沿用文档原名（便于与用例表对号）；文档写作时的「恰好 14 入口」是
    2026-11-17 的单行 16 tab 之前的旧口径，2026-11-20 两行分组后的现实是
    **4 条组链接 + 17 个入口链接 = 21 个 `<a>`**。本条钉住：

    - `/projects/{slug}/targets`（巡检执行组第一个入口）返回 200；
    - 组行 4 个组名、顺序与宏一致；全部 href 的 DOM 顺序与宏渲染顺序一致；
    - 红线 1：4 条 tab 行**全部渲染**（17 个 href 全在），非当前组行带 `hidden`
      属性但仍在 HTML 里——只渲染当前组会让其它入口"从 DOM 消失"；
    - 当前页高亮：targets 入口 `aria-current="page"` + `class="active"`，
      所属组「巡检执行」组名同步高亮；
    - 红线 2：非 active 项**不输出 class 属性**（连空格都不留）——
      模板靠这一点让"高亮"成为可精确断言的 DOM 事实。
    """
    slug = create_project(logged_in_page, unique("骨架导航"))
    resp = logged_in_page.goto(f"/projects/{slug}/targets")
    assert resp is not None and resp.status == 200

    nav = logged_in_page.locator("nav.project-nav")
    assert nav.count() == 1, "项目子页面没有二级导航（或渲染了多份）"

    # 组行：4 个组名，顺序与宏一致
    group_labels = nav.locator(".nav-groups a").all_inner_texts()
    assert group_labels == [name for name, _ in NAV_GROUPS], group_labels

    # 全部链接（4 组链接 + 17 入口）按 DOM 顺序与宏渲染顺序逐一比对
    hrefs = _nav_href_list(logged_in_page)
    assert hrefs == _expected_nav_hrefs(slug), hrefs

    # 红线 1：4 条 tab 行全部渲染；当前组（巡检执行）展开，其余 3 条 hidden 但在 HTML 里
    assert nav.locator(".nav-tabs").count() == 4
    assert nav.locator(".nav-tabs[hidden]").count() == 3
    visible_tabs = nav.locator(".nav-tabs:not([hidden])")
    assert visible_tabs.count() == 1
    assert visible_tabs.locator("a").count() == 6, "展开的 tab 行应是巡检执行组的 6 个入口"

    # 当前页（targets）高亮：aria-current=page + active
    current = nav.locator('a[aria-current="page"]')
    assert current.count() == 1
    assert current.get_attribute("href") == f"/projects/{slug}/targets"
    assert current.inner_text() == "应用巡检"
    assert "active" in (current.get_attribute("class") or "")
    assert nav.locator(".nav-groups a.active").count() == 1
    assert nav.locator(".nav-groups a.active").inner_text() == "巡检执行"

    # 红线 2：非 active 项不输出 class 属性（21 个 <a> 里只有 2 个带 class）
    assert nav.locator("a[class]").count() == 2
    assert nav.locator("a:not([class])").count() == 18


def test_sidebar_global_entries_differ_by_role(logged_in_page, viewer_page):
    """TC-SHELL-002：侧栏按「组 = 职责」渲染——超管 4 组 11 项、普通用户 1 组 2 项。

    2026-12-04 起侧栏改为数据驱动（``iims_server/web/nav.py`` 是唯一声明表）：

    - 组标题取职责中文名，只渲染当前用户有能力的那几组；
    - 「关于 IIMS」移出主导航，与「产品介绍」并列在内容页页脚；
    - 普通用户只剩「巡检业务」一组，且**单组不渲染标题**（视觉与分组前一致）。

    断言仍按 href 数（不数文案出现次数，避免与页面正文撞车）。
    """
    logged_in_page.goto("/")
    admin_hrefs = logged_in_page.eval_on_selector_all(
        "nav.nav a", "els => els.map(e => e.getAttribute('href'))"
    )
    assert admin_hrefs == [
        "/", "/projects", "/admin/users", "/admin/approvals", "/admin/projects",
        "/settings/llm", "/settings/system-smtp", "/admin/grants", "/admin/duties",
        "/admin/identity", "/admin/audit",
    ], admin_hrefs
    admin_labels = logged_in_page.eval_on_selector_all(
        "nav.nav .nav-label", "els => els.map(e => e.textContent.trim())"
    )
    assert admin_labels == [
        "工作台", "项目管理", "用户管理", "审批记录", "项目注册", "模型设置",
        "邮件通道", "项目授权", "职责分配", "身份策略", "操作审计",
    ], admin_labels
    admin_sections = logged_in_page.eval_on_selector_all(
        "nav.nav .nav-sec", "els => els.map(e => e.textContent.trim())"
    )
    assert admin_sections == [
        "巡检业务", "系统管理员", "安全管理员", "审计管理员",
    ], admin_sections
    assert logged_in_page.locator('.footer a[href="/about"]').count() == 1, (
        "关于页必须仍在内容页页脚可达（它已移出主导航）"
    )

    viewer_page.goto("/")
    viewer_hrefs = viewer_page.eval_on_selector_all(
        "nav.nav a", "els => els.map(e => e.getAttribute('href'))"
    )
    assert viewer_hrefs == ["/", "/projects"], viewer_hrefs
    assert viewer_page.locator("nav.nav .nav-sec").count() == 0, (
        "只有一个可见组时不该渲染组标题"
    )
    for href in (
        "/admin/users", "/admin/grants", "/admin/duties", "/admin/approvals",
        "/admin/projects", "/admin/identity", "/settings/llm", "/admin/audit",
    ):
        assert viewer_page.locator(f'nav.nav a[href="{href}"]').count() == 0, (
            f"viewer 侧栏不该出现 {href}"
        )
    assert "用户管理" not in viewer_page.locator("nav.nav").inner_text()


def test_about_page_proves_child_process_uses_temp_data_dir(logged_in_page):
    """TC-SHELL-003（P0 数据隔离举证）：/about 的「数据目录」值是夹具的临时目录。

    页面显示的是**服务子进程**实际在用的目录（`routes_home.about` 里
    `paths.data_dir()` 按现值现算），比在测试进程里断言环境变量可信得多——
    后者可能压根没传进子进程。夹具把 `IIMS_DATA_DIR` 指到
    `mktemp("browser-live")` 下 ⇒ 值必须含 `browser-live`（这就是隔离举证本体）；
    反向：绝不含真实用户数据目录（macOS `Library/Application Support/IIMS`）
    或系统默认目录（`/var/lib/iims`）。

    ⚠️ 刻意**不断言**路径里含 `/tmp`：macOS 不带 `--basetemp` 时 pytest 的临时根是
    `/private/var/folders/...`，按字面断言会把"跑法不同"误判成"隔离被破坏"
    （2026-11-22 全量回归真踩过）。
    """
    resp = logged_in_page.goto("/about")
    assert resp is not None and resp.status == 200
    row = logged_in_page.locator('tr:has(th:text-is("数据目录")) td')
    assert row.count() == 1, "关于页没有「数据目录」行"
    data_dir = row.first.inner_text()
    assert "browser-live" in data_dir, data_dir
    assert "Library/Application Support/IIMS" not in data_dir, "子进程用了真实用户数据目录！"
    assert "/var/lib/iims" not in data_dir, "子进程用了默认系统数据目录！"


def test_viewer_sees_project_but_no_global_admin_links(viewer_page, logged_in_page):
    """TC-SHELL-004：被授权的 viewer 进项目页——17 入口与「巡检历史」都在，侧栏无管理入口。

    对文档的适配：「14 入口」→ 当前两行分组导航的 **17 入口**（viewer 对 17 个入口
    全是 VIEW_REPORTS，模板层不过滤能力、不断链）。同时钉住会话归属：页面上出现的
    是 viewer 自己的用户名（两个夹具各用独立 context，不可能串台）。
    """
    name = unique("骨架授权")
    slug = create_project(logged_in_page, name)
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")

    resp = viewer_page.goto(f"/projects/{slug}")
    assert resp is not None and resp.status == 200
    content = viewer_page.content()
    assert name in content
    assert VIEWER_USERNAME in content, "项目页没显示 viewer 用户名（会话可能被顶掉）"

    # 17 个入口 href 全部渲染（viewer 不断链），含「巡检历史」（历史报告）。
    # 注意 inner_text() 不含 hidden 行的文本——所以这里按 <a> 元素断言，不按导航整块文本。
    hrefs = _nav_href_list(viewer_page)
    base = f"/projects/{slug}"
    for path in NAV_ENTRY_PATHS:
        assert f"{base}/{path}" in hrefs, f"viewer 项目页缺入口 {path}"
    reports_link = viewer_page.locator('nav.project-nav a:text-is("巡检历史")')
    assert reports_link.count() == 1
    assert reports_link.first.get_attribute("href") == f"{base}/reports"

    # 侧栏没有全局管理入口（viewer 只有 工作台 / 项目管理；关于页在内容页页脚）
    for href in ("/admin/users", "/admin/grants", "/settings/llm", "/admin/audit"):
        assert viewer_page.locator(f'nav.nav a[href="{href}"]').count() == 0, (
            f"viewer 侧栏不该出现 {href}"
        )


def test_unknown_path_renders_404_page(logged_in_page):
    """TC-SHELL-005：未知路由是 FastAPI 默认 JSON 404。

    两套 404 分工不同：纯未知路径走框架 JSON 404（`{"detail":"Not Found"}`）；
    HTML 404 页（404.html，「页面不存在，或你没有访问它的权限。」）只留给
    越权（PermissionError 统一 404，不暴露"存在但无权"）。反向断言保证本页
    不是那个 HTML 页——两条路径谁都不能悄悄换成另一套。
    """
    resp = logged_in_page.goto("/no-such-page-at-all")
    assert resp is not None and resp.status == 404
    content = logged_in_page.content()
    assert "Not Found" in content, "未知路由没有返回 FastAPI 默认 JSON 404"
    assert "页面不存在，或你没有访问它的权限。" not in content, (
        "纯未知路由不该渲染 HTML 404 页（那是越权专用口径）"
    )


def test_theme_toggle_persists_in_local_storage(logged_in_page):
    """TC-SHELL-006：主题切换写 `<html data-theme>` 并持久化到 localStorage。

    当前 JS 实现（base.html 内联脚本）：默认浅色（html 无 data-theme）；
    点 `.theme-toggle` 切到深色（`data-theme="dark"`）并写
    `localStorage['iims-theme']='dark'`；再点切回浅色时移除属性并写 `'light'`
    （文档只写了前半段的 'dark'，回写 'light' 是当前实现的事实，一并钉住——
    `<head>` 的防 FOUC 脚本读的是同一个键，键名改了会在下次加载时露馅）。
    """
    logged_in_page.goto("/")
    html = logged_in_page.locator("html")
    assert html.get_attribute("data-theme") is None, "全新 context 应是默认浅色"

    logged_in_page.click(".theme-toggle")
    assert html.get_attribute("data-theme") == "dark"
    assert logged_in_page.evaluate("localStorage.getItem('iims-theme')") == "dark"

    logged_in_page.click(".theme-toggle")
    assert html.get_attribute("data-theme") is None
    assert logged_in_page.evaluate("localStorage.getItem('iims-theme')") == "light"


def test_footer_shows_version(logged_in_page):
    """TC-SHELL-007：页脚显示版本号，且不夹带登录用户名。

    版本号只有一个来源（AGENTS.md §2 第 7 条）：页脚 `{{ version }}` 由
    `rendering.py` 注入 `iims_server.version_string()`——测试进程现算同一个值比对，
    钉住"页脚版本 = 唯一来源"而不是随便一个写死的字符串。页脚只有
    版本 / 产品名 / 产品介绍链接，绝不出现当前登录用户名。
    """
    logged_in_page.goto("/")
    footer = logged_in_page.locator("footer.footer")
    assert footer.count() == 1
    text = footer.inner_text()
    assert "IIMS v" in text, text
    assert f"IIMS v{version_string()}" in text, f"页脚版本与唯一来源不一致：{text}"
    assert ADMIN_USERNAME not in text, "页脚不该出现登录用户名"
