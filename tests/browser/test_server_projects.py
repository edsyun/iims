# tests/browser/test_server_projects.py
"""P0：项目建 / 改 / 删 + 三张巡检卡片 + 越权口径（真实浏览器）。

钉住的都是**当前实现的事实**：

- 建项目是 `/projects` **列表页内嵌表单**（`action="/projects"`，字段 `name`/`customer`/`note`/`slug`
  全是 `input`）—— **没有** `/projects/new` 这个路由；
- 详情页是 `/projects/{slug}`（**按 slug**；中文项目名只能用于文本断言，不能进 URL）；
- 改名是详情页表单 `POST /projects/{slug}`；
- 删除是详情页「危险操作」表单 `POST /projects/{slug}/delete` + **原生 `confirm`**
  （所以必须用 `page.on("dialog", …)`，没有"确认弹层"这种东西）；
- 项目页有**唯一一个**「一键巡检」按钮（三张卡片都提到这个词，所以**数文案会数错**，要数表单）；
- 越权一律 **404**（不是 403）—— 统一口径，不暴露"存在但无权"。
"""

from __future__ import annotations

import uuid

import pytest

from tests.browser.conftest import INSPECTION_CARDS, VIEWER_USERNAME, grant_project_role

pytestmark = pytest.mark.browser


def unique(prefix: str) -> str:
    """给每个用例一份**唯一**的项目名（同一个 session 级的服务被所有用例共用）。"""
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


def create_project(page, name: str) -> str:
    """在列表页的内嵌表单里建项目，返回 slug（从详情链接里抠）。"""
    page.goto("/projects")
    form = page.locator('form[action="/projects"]')
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="customer"]').fill("浏览器测试")
    form.locator('button[type="submit"]').click()
    page.wait_for_url("**/projects")
    href = page.locator(f'a:has-text("{name}")').first.get_attribute("href")
    assert href and href.startswith("/projects/"), f"列表里没找到 {name} 的链接：{href!r}"
    return href.rstrip("/").rsplit("/", 1)[-1]


def test_create_project_and_open_detail(logged_in_page):
    """建项目 ⇒ 列表出现 ⇒ 详情能打开（slug 形如 `p-xxxx`，不是中文名）。"""
    name = unique("浏览器项目")
    slug = create_project(logged_in_page, name)
    assert slug.startswith("p-"), slug
    logged_in_page.goto(f"/projects/{slug}")
    content = logged_in_page.content()
    assert name in content
    assert slug in content


def test_detail_has_three_cards_and_one_button(logged_in_page):
    """三张卡片的文案都在，但**提交表单只有一个**（数文案会数出 5 个「一键巡检」）。"""
    slug = create_project(logged_in_page, unique("卡片"))
    logged_in_page.goto(f"/projects/{slug}")
    content = logged_in_page.content()
    for label in INSPECTION_CARDS:
        assert label in content, f"详情页缺少「{label}」卡片"
    assert logged_in_page.locator(f'form[action="/projects/{slug}/inspect/http"]').count() == 1
    assert logged_in_page.locator('button:has-text("一键巡检")').count() == 1


def test_rename_project(logged_in_page):
    """改名：详情页表单 `POST /projects/{slug}`（不是 `/edit`）。"""
    slug = create_project(logged_in_page, unique("改名前"))
    new_name = unique("改名后")
    logged_in_page.goto(f"/projects/{slug}")
    form = logged_in_page.locator(f'form[action="/projects/{slug}"]')
    form.locator('input[name="name"]').fill(new_name)
    form.locator('button[type="submit"]').click()
    logged_in_page.goto(f"/projects/{slug}")
    assert new_name in logged_in_page.content()


def test_delete_project_accepts_native_confirm(logged_in_page):
    """删除：详情页危险操作表单 + **原生 confirm** ⇒ 用 dialog 处理器 accept。"""
    slug = create_project(logged_in_page, unique("待删"))
    logged_in_page.goto(f"/projects/{slug}")
    logged_in_page.on("dialog", lambda dialog: dialog.accept())
    logged_in_page.click(f'form[action="/projects/{slug}/delete"] button[type="submit"]')
    logged_in_page.wait_for_url("**/projects")
    assert logged_in_page.locator(f'a[href="/projects/{slug}"]').count() == 0


def test_outsider_gets_404_not_403(viewer_page, logged_in_page):
    """对**没有授权**的项目：viewer 拿到 **404**（不是 403、也不是 200）。

    这条同时验两件事：① 越权是 404 的统一口径；② `viewer_page` 确实是"另一个账号的干净会话"
    （否则会以自己的权限看到项目，断言就会失败）。

    ⚠️ 状态码必须从 `page.goto()` 的返回里取，**不能**用 `page.request.get()` ——
    Playwright 的 `page.request` 是**独立 cookie 罐**，不复用浏览器会话，于是它永远是
    "匿名请求"的结果：越权用例会**假绿**（匿名也 404），反向护栏会**假红**。
    """
    slug = create_project(logged_in_page, unique("越权"))
    resp = viewer_page.goto(f"/projects/{slug}")
    assert resp.status == 404, f"越权访问返回了 {resp.status}（应为 404）"
    # 反向护栏：超管看同一个项目必须是 200 —— 证明上面的 404 来自权限，不是"页面根本不存在"
    assert logged_in_page.goto(f"/projects/{slug}").status == 200


def test_viewer_with_project_admin_sees_cards_but_not_danger_zone(
    viewer_page, logged_in_page
):
    """**看得见**项目但权限不同：卡片都在、能点「一键巡检」，但**没有**「危险操作」。

    与上一条互补：上一条是"看不见 ⇒ 404"，这条是"看得见 ⇒ 页面按权限渲染不同部分"。
    """
    slug = create_project(logged_in_page, unique("授权"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")
    assert viewer_page.goto(f"/projects/{slug}").status == 200
    content = viewer_page.content()
    for label in INSPECTION_CARDS:
        assert label in content, f"viewer 看不到「{label}」卡片"
    # 巡检是 RUN_INSPECTION：viewer 没有 ⇒ 按钮不渲染、但要说明为什么
    assert viewer_page.locator(f'form[action="/projects/{slug}/inspect/http"]').count() == 0
    assert "没有立即巡检权限" in content
    # 项目管理员专属的「危险操作」（MANAGE_PROJECTS）viewer 更不该有
    assert "危险操作" not in content
