# tests/browser/test_server_login.py
"""P0：登录 / 登出 / CSRF（真实浏览器）。

钉住的都是**当前实现的事实**（改实现之前先读这几个文件的源码，别改断言迁就）：

- 表单字段：`username` / `password` / `csrf_token`（隐藏域）/ `next` —— `templates/login.html`；
- 失败文案**统一**为「用户名或密码错误」（`iims_server/auth.py`，刻意不区分是用户名还是密码错）；
- 错误容器是 `<div class="alert error">`（**没有** `.error-message` 这个 class）；
- 登录成功跳 `next`（默认 `/`），首页含**「系统概览」**（**没有** `/dashboard`）；
- 登出是 **POST** 表单（`base.html`），不是 `<a href="/logout">`。
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME

pytestmark = pytest.mark.browser

#: 统一错误文案（auth.py 里刻意只此一句）。
UNIFIED_ERROR = "用户名或密码错误"


def test_login_page_renders(page):
    """未登录访问 /login：两个输入框与**非空**的 CSRF 隐藏域都在。"""
    page.goto("/login")
    assert page.locator('input[name="username"]').is_visible()
    assert page.locator('input[name="password"]').is_visible()
    assert page.locator('input[name="csrf_token"]').input_value(), "CSRF 隐藏域渲染成了空串"


def test_login_success_lands_on_home(logged_in_page):
    """登录成功 ⇒ 落到首页，且首页有「系统概览」与当前用户名。"""
    content = logged_in_page.content()
    assert "系统概览" in content
    assert ADMIN_USERNAME in content


def test_login_wrong_password_shows_unified_message(page):
    """密码错 ⇒ `.alert.error` 里是**统一**文案（不提示"是密码错"）。"""
    page.goto("/login")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', "definitely-wrong-password")
    page.click('button[type="submit"]')
    alert = page.locator("div.alert.error")
    alert.wait_for()
    assert UNIFIED_ERROR in alert.text_content()


def test_login_unknown_user_shows_same_message(page):
    """用户不存在与密码错**文案一致**（防用户名枚举）—— 用页面把这条安全设计钉住。

    服务端刻意让两条路径的文案完全相同（否则攻击者能靠文案差异枚举用户名）。
    """
    page.goto("/login")
    page.fill('input[name="username"]', "no-such-user-at-all")
    page.fill('input[name="password"]', "whatever-12345")
    page.click('button[type="submit"]')
    alert = page.locator("div.alert.error")
    alert.wait_for()
    assert UNIFIED_ERROR in alert.text_content()


def test_login_without_csrf_is_rejected(page):
    """CSRF 隐藏域被清空 ⇒ 服务端拒绝，且**没有**登录成功。

    刻意不断言具体状态码：页面上的表现是"停在登录页"，而**关键的否定断言**是
    "没有进到首页" —— 那才是"没被放行"的判据（状态码 400 由 HTTP 层用例负责）。
    """
    page.goto("/login")
    page.evaluate("document.querySelector('input[name=csrf_token]').value = ''")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', ADMIN_PASSWORD)
    page.click('button[type="submit"]')
    assert "系统概览" not in page.content(), "缺 CSRF 竟然登录成功了"


def test_logout_clears_session(logged_in_page):
    """登出（POST 表单）⇒ 回登录页；再访问 `/` 仍被送回登录页。"""
    logged_in_page.click('form[action="/logout"] button[type="submit"]')
    logged_in_page.wait_for_url("**/login")
    logged_in_page.goto("/")
    logged_in_page.wait_for_url("**/login")
    assert "/login" in logged_in_page.url
