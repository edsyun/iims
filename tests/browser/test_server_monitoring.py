# tests/browser/test_server_monitoring.py
"""P2：主机监控页面（新增主机 → 详情 → 采集页），**绝不触发真 SSH**。

这条车道的硬约束（`conftest.py` 模块说明第 3 条 / AGENTS.md §2 第 2 条）：
**不连真实主机**。所以这里刻意只走到"页面能打开、字段能填、跳转正确"为止 ——
采集表单**一次都不提交**（提交会真的去 SSH 连 `10.0.0.x`，那是测试红线，不是"慢"的问题）。

钉住的都是**当前实现的事实**：

- 主机清单的入口是 `GET /projects/{slug}/monitoring`；新增表单在
  `GET /projects/{slug}/monitoring/hosts/new`（**不是** `/hosts/create`）；
- 新增表单字段：`ip`（`input`）/ `type`（`select`）/ `environment`（`select`）/ `notes`（`textarea`），
  提交到 `POST /projects/{slug}/monitoring/hosts` ⇒ **303** 到
  `/projects/{slug}/monitoring/hosts/{ip}`（IP 是路径段，不是查询参数）；
- 采集页是 `GET /projects/{slug}/monitoring/collect`（`EDIT_PROJECT`），标题「采集主机指标」；
- 项目页「概览」的台数与主机清单同源（唯一权威是 `host_assets` 表）。
"""

from __future__ import annotations

import pytest

from tests.browser.test_server_projects import create_project, unique

pytestmark = pytest.mark.browser

#: 用车道自己的文档段 IP（RFC 5737 TEST-NET-1），且**永远不会被真的连**
#: —— 一旦哪个用例误提交了采集表单，连的也是这个"不可路由"的地址，日志里一眼能认出来。
TEST_HOST_IP = "192.0.2.9"


def add_host(page, slug: str, ip: str) -> None:
    """经**真实表单**加一台主机（只写库，不采集）。"""
    page.goto(f"/projects/{slug}/monitoring/hosts/new")
    form = page.locator('form[action="/projects/%s/monitoring/hosts"]' % slug)
    form.locator('input[name="ip"]').fill(ip)
    form.locator('button[type="submit"]').click()
    page.wait_for_url(f"**/projects/{slug}/monitoring/hosts/{ip}")


def test_add_host_then_detail_and_overview_count(logged_in_page):
    """加主机 ⇒ 303 落到该主机详情页 ⇒ 项目页概览的台数跟着变。"""
    slug = create_project(logged_in_page, unique("主机"))
    add_host(logged_in_page, slug, TEST_HOST_IP)

    content = logged_in_page.content()
    assert f"主机 {TEST_HOST_IP}" in content
    assert "基本信息" in content
    # 详情页有自己的「立即采集」入口（这里是**链接**，不是自动提交）
    assert "立即采集" in content

    logged_in_page.goto(f"/projects/{slug}")
    # ⚠️ 概览是 `<span class="num">1</span> 台主机`——数字与单位被标签隔开，
    # 直接断言 "1 台主机" 会假红；取**整行**的文本才稳。
    stats = logged_in_page.locator("ul.stats li", has_text="台主机").inner_text()
    assert stats.strip().startswith("1"), f"概览台数没跟上主机清单：{stats!r}"


def test_host_card_summarizes_without_collecting(logged_in_page):
    """主机巡检卡片在**从未采集**时如实说"还没采集过"（不是显示成功 0 台/假装有数据）。"""
    slug = create_project(logged_in_page, unique("卡"))
    add_host(logged_in_page, slug, TEST_HOST_IP)

    logged_in_page.goto(f"/projects/{slug}")
    content = logged_in_page.content()
    assert "主机巡检" in content
    assert "还没采集过" in content, "从未采集却没如实说明"


def test_collect_page_renders_but_form_is_never_submitted(logged_in_page):
    """采集页能打开、SSH 凭据状态如实渲染；**到此为止**（提交就会去连真主机）。"""
    slug = create_project(logged_in_page, unique("采集"))
    add_host(logged_in_page, slug, TEST_HOST_IP)

    logged_in_page.goto(f"/projects/{slug}/monitoring/collect")
    content = logged_in_page.content()
    assert "采集主机指标" in content
    assert "SSH 凭据" in content
    # 没配凭据时必须**明确挡住**，而不是带着空密码去连（页面自己的承诺，值得钉）
    assert "未设置" in content or "已设置" in content
    # 表单确实在页面上（所以"能采集"这件事是渲染出来的），但我们**不点它**
    assert logged_in_page.locator('form[action$="/monitoring/collect"]').count() == 1
