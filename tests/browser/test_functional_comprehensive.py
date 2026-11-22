# tests/browser/test_functional_comprehensive.py
"""IIMS 系统功能测试（浏览器车道）— 通用页面渲染与交互烟测。

覆盖登录、首页、项目、巡检卡片、监控、报告、管理页、系统设置、CSRF/会话。

**历史遗留清理说明**：本文件 20 条用例原先用 ``try/except`` + ``print`` 吞异常／假绿
（页面 404、文案不符都算"通过"）。现已逐条改成**真实断言**，复用车道里已验证的
常量与文案（``ADMIN_*`` / ``INSPECTION_CARDS`` / ``UNIFIED_ERROR``），断言取整行文本、
数元素用选择器——与 ``docs/dev/browser-testing.md`` 的口径一致。

走 conftest 的隔离 ``live_server``（临时数据目录 + 真 uvicorn 子进程 + 真 Chromium）。
**绝不连真实目标**：只建空项目、只打开页面看渲染，不提交任何采集／巡检到真实实例。
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME, INSPECTION_CARDS
from tests.browser.test_server_login import UNIFIED_ERROR
from tests.browser.test_server_projects import create_project, unique

pytestmark = pytest.mark.browser


class TestLoginFunctionality:
    """登录页渲染与登录成败（未登录的 ``page`` fixture）。"""

    def test_login_page_renders(self, page):
        """登录页：200 + 用户名/密码框可见 + CSRF 隐藏域非空。"""
        resp = page.goto("/login")
        assert resp.status == 200
        assert page.locator('input[name="username"]').is_visible()
        assert page.locator('input[name="password"]').is_visible()
        assert page.locator('input[name="csrf_token"]').input_value(), "登录页 CSRF 隐藏域不该为空"

    def test_login_with_valid_credentials(self, page):
        """有效凭据 → 落到首页（"系统概览"），不是停在登录页。"""
        page.goto("/login")
        page.fill('input[name="username"]', ADMIN_USERNAME)
        page.fill('input[name="password"]', ADMIN_PASSWORD)
        page.click('button[type="submit"]')
        page.wait_for_load_state("networkidle")
        assert "系统概览" in page.content(), "有效凭据没有落到首页"

    def test_login_with_invalid_password(self, page):
        """错误密码 → 统一错误文案（不再靠 try/except 兜底）。"""
        page.goto("/login")
        page.fill('input[name="username"]', ADMIN_USERNAME)
        page.fill('input[name="password"]', "wrong_password")
        page.click('button[type="submit"]')
        alert = page.locator("div.alert.error")
        alert.wait_for(timeout=5000)
        assert UNIFIED_ERROR in alert.text_content()

    def test_login_with_nonexistent_user(self, page):
        """不存在的用户 → 与错误密码同款统一文案（不泄露用户是否存在）。"""
        page.goto("/login")
        page.fill('input[name="username"]', "nonexistent_user")
        page.fill('input[name="password"]', "any_password")
        page.click('button[type="submit"]')
        alert = page.locator("div.alert.error")
        alert.wait_for(timeout=5000)
        assert UNIFIED_ERROR in alert.text_content()


class TestHomePage:
    """已登录首页渲染。"""

    def test_homepage_loads(self, logged_in_page):
        """首页 200 且渲染「系统概览」。"""
        resp = logged_in_page.goto("/")
        assert resp.status == 200
        assert "系统概览" in logged_in_page.content()

    def test_homepage_user_info(self, logged_in_page):
        """首页显示当前登录用户（超管 root）。"""
        logged_in_page.goto("/")
        assert ADMIN_USERNAME in logged_in_page.content(), "首页没显示当前用户名"


class TestProjectManagement:
    """项目列表与建项目（空项目，不配任何检查项）。"""

    def test_projects_page_loads(self, logged_in_page):
        """项目页 200 且有列表页内嵌建项表单（无 /projects/new）。"""
        resp = logged_in_page.goto("/projects")
        assert resp.status == 200
        assert logged_in_page.locator('form[action="/projects"]').count() == 1

    def test_create_project(self, logged_in_page):
        """经真实表单建项目 → 拿到 p- 开头 slug → 列表出现项目名。"""
        name = unique("综合建项目")
        slug = create_project(logged_in_page, name)
        assert slug.startswith("p-"), slug
        logged_in_page.goto("/projects")
        assert name in logged_in_page.content(), "新建项目没出现在列表里"


class TestInspectionFeatures:
    """项目详情三张巡检卡片的渲染（只看页面，不点巡检）。"""

    def test_http_inspection_card(self, logged_in_page):
        """详情页有「应用巡检」卡片。"""
        slug = create_project(logged_in_page, unique("应用卡"))
        resp = logged_in_page.goto(f"/projects/{slug}")
        assert resp.status == 200
        assert INSPECTION_CARDS[0] in logged_in_page.content(), "缺「应用巡检」卡片"

    def test_database_inspection_card(self, logged_in_page):
        """详情页有「数据库巡检」卡片。"""
        slug = create_project(logged_in_page, unique("数据库卡"))
        logged_in_page.goto(f"/projects/{slug}")
        assert INSPECTION_CARDS[1] in logged_in_page.content(), "缺「数据库巡检」卡片"

    def test_host_inspection_card(self, logged_in_page):
        """详情页有「主机巡检」卡片。"""
        slug = create_project(logged_in_page, unique("主机卡"))
        logged_in_page.goto(f"/projects/{slug}")
        assert INSPECTION_CARDS[2] in logged_in_page.content(), "缺「主机巡检」卡片"


class TestMonitoringFeatures:
    """主机监控入口页（空项目只渲染空态，不采集）。"""

    def test_monitoring_page(self, logged_in_page):
        """监控入口页 200 + 资源一览表标题（数据区如实显示空态）。"""
        slug = create_project(logged_in_page, unique("监控页"))
        resp = logged_in_page.goto(f"/projects/{slug}/monitoring")
        assert resp.status == 200
        content = logged_in_page.content()
        assert "主机巡检" in content
        assert "主机资源监控一览表" in content

    def test_host_asset_management(self, logged_in_page):
        """主机列表区：空项目显示「还没有主机」+ 新增入口，不编造主机。"""
        slug = create_project(logged_in_page, unique("主机清单"))
        resp = logged_in_page.goto(f"/projects/{slug}/monitoring")
        assert resp.status == 200
        content = logged_in_page.content()
        assert "主机列表" in content
        assert "还没有主机" in content, "空项目却没如实显示无主机"
        assert logged_in_page.locator(f'a[href="/projects/{slug}/monitoring/hosts/new"]').count() == 1


class TestReportFeatures:
    """历史报告只读页（空项目显示空态）。"""

    def test_reports_list(self, logged_in_page):
        """报告页 200 + 历史报告标题与归档小节（标题以 project_reports.html 现版为准）。"""
        slug = create_project(logged_in_page, unique("报告列表"))
        resp = logged_in_page.goto(f"/projects/{slug}/reports")
        assert resp.status == 200
        content = logged_in_page.content()
        assert "巡检轮次" in content
        assert "按日归档报告" in content

    def test_report_preview(self, logged_in_page):
        """空项目无报告可预览：如实显示空态文案，不是 0、不是假装成功。"""
        slug = create_project(logged_in_page, unique("报告预览"))
        logged_in_page.goto(f"/projects/{slug}/reports")
        assert "该项目还没有按日归档的历史报告。" in logged_in_page.content()


class TestUserManagement:
    """超管的管理页渲染（logged_in_page 是 root）。"""

    def test_user_management_access(self, logged_in_page):
        """用户管理页 200 + 建用户表单（不再靠 try/except 跳过）。"""
        resp = logged_in_page.goto("/admin/users")
        assert resp.status == 200
        assert "用户管理" in logged_in_page.content()
        assert logged_in_page.locator('form[action="/admin/users"]').count() == 1

    def test_audit_log(self, logged_in_page):
        """审计页 200 + 标题与表头（不再靠 try/except 跳过）。"""
        resp = logged_in_page.goto("/admin/audit")
        assert resp.status == 200
        assert "审计记录" in logged_in_page.content()
        for th in ("时间", "操作", "操作者", "对象", "项目", "来源 IP"):
            assert logged_in_page.locator(f"th:has-text('{th}')").count() >= 1, th


class TestSystemSettings:
    """系统设置入口（IIMS 服务端无 /settings，真实入口是个人设置 /me）。"""

    def test_settings_page(self, logged_in_page):
        """/me 个人设置页 200 + 改密表单。"""
        resp = logged_in_page.goto("/me")
        assert resp.status == 200
        assert "个人设置" in logged_in_page.content()
        assert logged_in_page.locator('form[action="/me"]').count() >= 1


class TestSecurityFeatures:
    """CSRF 隐藏域与会话 cookie。"""

    def test_csrf_protection(self, page):
        """登录页 CSRF 隐藏域非空（不是"找不到就跳过"）。"""
        page.goto("/login")
        assert page.locator('input[name="csrf_token"]').input_value(), "登录页 CSRF 隐藏域不该为空"

    def test_session_management(self, logged_in_page):
        """登录后恰有一个非空的 iims_session 会话 cookie。"""
        logged_in_page.goto("/")
        sessions = [c for c in logged_in_page.context.cookies() if c["name"] == "iims_session"]
        assert len(sessions) == 1, f"会话 cookie 数量异常：{len(sessions)}"
        assert sessions[0]["value"], "会话 cookie 值为空"


# 如果直接运行此文件，给出提示（本文件应由 pytest -m browser 执行）。
if __name__ == "__main__":
    print("=" * 60)
    print("IIMS 系统功能测试报告（浏览器车道）")
    print("=" * 60)
    print("⚠ 本文件应通过 pytest 运行（-m browser），不可直接执行。")
    print("如需生成测试报告，请运行: pytest tests/browser/test_functional_comprehensive.py -m browser")
    print("=" * 60)
