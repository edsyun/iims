# tests/browser/test_server_admin.py
"""P0/P1：用户管理 / 项目授权 / 审计页（真实浏览器），对应功能用例 §3.3 TC-ADM-001~008。

钉住的都是**当前实现的事实**（`routes_admin.py` + 三张 admin 模板）：

- 建用户是 `/admin/users` 列表页**内嵌表单**（字段 `username` / `display_name` /
  `password` / `confirm_password` + `is_superadmin` 复选框）；两次密码不一致 →
  **200 原地重渲染**中文错误（303 只留给成功，400 只留给 CSRF）；
- 建成功后 **303 回 `/admin/users`**；新行是「普通用户」标签，行内**没有**任何
  提升/取消超管入口（超管只能在新建时授予，模板原文「创建后不提供提升/取消入口」）；
- 授权页三个 `select`（`user_id` / `project_id` / `role_code`），项目下拉的 value 是
  **slug**；「当前授权」表按行「收回」；
- 审计页表头「时间/操作/操作者/对象/项目/来源 IP」，且**绝不回显口令**
  （`audit_log` 不记录密码与密文，页面上也看不到）；
- 越权口径：viewer 访问三个管理页一律 **404**（不是 403，不暴露"存在但无权"）；
  匿名访问 303 到 `/login`；
- 停用是行内表单直接提交；删除弹**原生 `confirm`**（模板 `onsubmit="return confirm(…)"`
  —— 所以必须挂 `page.on("dialog", …)`，没有"确认弹层"这种东西）。

测试自己建的用户在用例结束前用**真实表单**停用 + 删除清理（session 级服务共用，
用户名带唯一前缀防撞名）。
"""

from __future__ import annotations

import uuid

import pytest

from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME

pytestmark = pytest.mark.browser

#: 审计页必须齐备的表头（`admin_audit.html`，docstring 顺序即模板列序）。
AUDIT_HEADERS = ("时间", "操作", "操作者", "对象", "项目", "来源 IP")

#: 建用户表单的四个输入字段名（`admin_users.html`，顺序即模板行序）。
CREATE_USER_FIELDS = ("username", "display_name", "password", "confirm_password")


def unique_username() -> str:
    """测试自建用户的唯一名（session 级服务共用；须过服务端 USERNAME_PATTERN）。"""
    return f"adm-{uuid.uuid4().hex[:6]}"


def unique_password() -> str:
    """唯一口令（≥10 位、含字母与数字，默认策略可过；hex 保证不重复）。"""
    return f"BrowserSecret{uuid.uuid4().hex[:6]}"


def _create_form(page):
    """用户页的「新建用户」表单（行内停用/重置/删除表单的 action 各带后缀，精确匹配不混淆）。"""
    return page.locator('form[action="/admin/users"]')


def _user_row(page, username: str):
    """用户列表里该用户名所在行（用户名唯一，行定位就是身份定位）。"""
    return page.locator(f'tr:has-text("{username}")')


def create_user_via_form(page, username: str, *, password: str | None = None) -> str:
    """经管理页真实表单建一个普通用户；返回所用口令（审计用例拿它做「不回显」断言）。"""
    password = password or unique_password()
    page.goto("/admin/users")
    form = _create_form(page)
    form.locator('input[name="username"]').fill(username)
    form.locator('input[name="password"]').fill(password)
    form.locator('input[name="confirm_password"]').fill(password)
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/admin/users")
    ) as resp:
        form.locator('button[type="submit"]').click()
    assert resp.value.status == 303, f"建用户应 303 回列表页，实际 {resp.value.status}"
    page.wait_for_url("**/admin/users")
    assert username in page.content(), "新用户没出现在列表里"
    return password


def remove_user_via_forms(page, username: str) -> None:
    """清理：走**真实表单**把测试自建的用户停用 + 删除（confirm 自动接受）。

    刻意不直连子进程的库删行——清理本身就是一条「停用 → 删除」的真实业务路径，
    顺带把这两个端点又过了一遍。
    """
    page.goto("/admin/users")  # 用例结束时页面可能停在授权页/审计页，先回用户列表
    page.on("dialog", lambda dialog: dialog.accept())
    row = _user_row(page, username)
    if row.locator('form[action$="/disable"]').count():
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/disable" in r.url
        ):
            row.locator('form[action$="/disable"] button[type="submit"]').click()
        page.wait_for_load_state("load")
    row = _user_row(page, username)  # 停用后整页重渲染，重新定位
    with page.expect_response(
        lambda r: r.request.method == "POST" and "/delete" in r.url
    ):
        row.locator('form[action$="/delete"] button[type="submit"]').click()
    page.wait_for_load_state("load")
    assert _user_row(page, username).count() == 0, "清理失败：用户还在列表里"


# ---------- TC-ADM-001 ~ 003：用户页 ----------


def test_users_page_renders_form_and_list(logged_in_page):
    """TC-ADM-001：用户页 200；建用户表单 4 字段 + is_superadmin 复选框；列表含超管且带「你」。"""
    page = logged_in_page
    resp = page.goto("/admin/users")
    assert resp.status == 200

    form = _create_form(page)
    for name in CREATE_USER_FIELDS:
        assert form.locator(f'input[name="{name}"]').count() == 1, f"建用户表单缺 {name} 字段"
    checkbox = form.locator('input[name="is_superadmin"]')
    assert checkbox.count() == 1, "建用户表单缺 is_superadmin 复选框"
    assert checkbox.get_attribute("type") == "checkbox"

    # 列表含超管行：角色徽标「超级管理员」，且当前登录者行带「你」徽标
    admin_row = page.locator(f'tr:has-text("{ADMIN_USERNAME}")')
    assert admin_row.count() == 1, f"列表应恰好有一行 {ADMIN_USERNAME}"
    row_text = admin_row.inner_text()
    assert "超级管理员" in row_text, "超管行的角色徽标不是「超级管理员」"
    assert "你" in row_text, "当前登录用户的行没有「你」徽标"


def test_create_user_password_mismatch_shows_error(logged_in_page):
    """TC-ADM-002：两次密码不一致 → 200 原地重渲染中文错误；用户列表无该用户名（没建成）。"""
    page = logged_in_page
    username = unique_username()
    page.goto("/admin/users")
    form = _create_form(page)
    form.locator('input[name="username"]').fill(username)
    form.locator('input[name="password"]').fill("MismatchAaa111")
    form.locator('input[name="confirm_password"]').fill("MismatchBbb222")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/admin/users")
    ) as resp:
        form.locator('button[type="submit"]').click()
    # 校验失败是 200 原地重渲染（与登录页"密码错 → 200"同口径）；400 只留给 CSRF
    assert resp.value.status == 200, f"两次密码不一致应 200 原地渲染，实际 {resp.value.status}"
    page.wait_for_load_state("load")
    content = page.content()
    assert "两次输入的密码不一致" in content, "没有显示中文错误文案"
    assert username not in content, "校验失败不应把该用户带进列表"


def test_create_user_success_and_no_promote_control(logged_in_page):
    """TC-ADM-003：合法字段建普通用户 → 303 回列表；新行含「普通用户」，行内无提升入口。"""
    page = logged_in_page
    username = unique_username()
    create_user_via_form(page, username)
    try:
        row = _user_row(page, username)
        assert row.count() == 1, "新建用户没出现在列表里"
        row_text = row.inner_text()
        assert "普通用户" in row_text, "不勾超管建出的应是「普通用户」徽标"
        # 超管只能在新建时授予：行内（停用/重置密码/删除之外）不得出现提升入口
        assert "设为超级管理员" not in row_text, "行内出现了「设为超级管理员」入口"
        assert "提升" not in row_text, "行内出现了「提升」入口"
    finally:
        remove_user_via_forms(page, username)


# ---------- TC-ADM-004：授权与收回 ----------


def test_grant_and_revoke_project_role(logged_in_page):
    """TC-ADM-004：授权页三个 select 齐全 → 授 viewer → 当前授权表出现 slug +「只读访客」→ 收回后消失。"""
    page = logged_in_page
    username = unique_username()
    create_user_via_form(page, username)  # 授权页的用户下拉不含超管，必须是普通用户
    try:
        slug = create_project(page, unique("授权项目"))
        page.goto("/admin/grants")
        form = page.locator('form[action="/admin/grants"]')
        for name in ("user_id", "project_id", "role_code"):
            assert form.locator(f'select[name="{name}"]').count() == 1, f"授权表单缺 {name} 下拉"

        # 项目下拉的 value 是 slug（membership.project_id 口径）；角色下拉授 viewer
        form.locator('select[name="user_id"]').select_option(label=username)
        form.locator('select[name="project_id"]').select_option(slug)
        form.locator('select[name="role_code"]').select_option("viewer")
        with page.expect_response(
            lambda r: r.request.method == "POST" and r.url.endswith("/admin/grants")
        ) as resp:
            form.locator('button[type="submit"]').click()
        assert resp.value.status == 303, f"授权提交应 303，实际 {resp.value.status}"
        page.wait_for_url("**/admin/grants")

        # 「当前授权」表出现一行：项目列是 slug、用户列是用户名、角色是「只读访客」
        row = page.locator(f'tr:has-text("{slug}")')
        assert row.count() == 1, f"当前授权表没有出现 {slug} 的行"
        row_text = row.inner_text()
        assert slug in row_text and username in row_text, f"授权行内容不对：{row_text!r}"
        assert "只读访客" in row_text, "viewer 角色的中文标签应是「只读访客」"

        # 收回：行内「收回」表单提交后该行消失（slug 在项目下拉 option 里仍会出现，
        # 所以断言只看 tr，不看整页）
        with page.expect_response(
            lambda r: r.request.method == "POST" and "/revoke" in r.url
        ) as resp:
            row.locator('form[action$="/revoke"] button[type="submit"]').click()
        assert resp.value.status == 303, f"收回提交应 303，实际 {resp.value.status}"
        page.wait_for_url("**/admin/grants")
        assert page.locator(f'tr:has-text("{slug}")').count() == 0, "收回后授权行还在"
    finally:
        remove_user_via_forms(page, username)  # 删除用户会级联清掉残留授权


# ---------- TC-ADM-005：审计页 ----------


def test_audit_page_renders_no_secrets(logged_in_page):
    """TC-ADM-005：审计页 200；六列表头齐全；页面绝不回显口令（先做一次带口令的建用户动作）。"""
    page = logged_in_page
    # 先经真实表单建一个用户：保证本会话有一条**携带过口令**的审计动作可查
    username = unique_username()
    password = create_user_via_form(page, username)
    try:
        resp = page.goto("/admin/audit")
        assert resp.status == 200
        headers = page.locator("thead th").all_inner_texts()
        for header in AUDIT_HEADERS:
            assert header in headers, f"审计表缺「{header}」表头（实际：{headers}）"
        content = page.content()
        # 刚做的动作在第一页可见（列表按时间倒序）
        assert "新建用户" in content, "审计页看不到刚执行的「新建用户」动作"
        assert username in content, "审计行应显示被建用户的用户名"
        # 口令绝不回显：本用例输入的口令、乃至超管登录口令都不出现在页面上
        assert password not in content, "审计页回显了测试口令！"
        assert ADMIN_PASSWORD not in content, "审计页回显了超管口令！"
    finally:
        remove_user_via_forms(page, username)


def test_audit_page_query_controls_and_pagination(logged_in_page):
    """审计页：查询条件齐全、默认近 7 天、范围切换与分页控件可用。"""
    page = logged_in_page
    resp = page.goto("/admin/audit")
    assert resp.status == 200
    assert page.locator('select[name="range"]').input_value() == "7d"
    for selector in (
        'select[name="action"]', 'select[name="actor"]',
        'select[name="project"]', 'input[name="ip"]', 'select[name="page_size"]',
    ):
        assert page.locator(selector).count() == 1, f"审计页缺少查询控件 {selector}"
    assert "第 1 /" in page.content(), "分页控件没显示页码"

    page.select_option('select[name="range"]', "all")
    page.wait_for_load_state("networkidle")
    assert page.locator('select[name="range"]').input_value() == "all"

    page.goto("/admin/audit?page_size=20")
    assert "第 1 /" in page.content()
    assert page.locator('a:has-text("下一页")').count() in (0, 1)


# ---------- TC-ADM-006 / 007：越权与匿名 ----------


def test_admin_pages_are_404_for_viewer(viewer_page):
    """TC-ADM-006：viewer 访问三个管理页一律 **404**（不是 403、不是登录页）。

    状态码从 `page.goto()` 返回取（viewer_page 是独立 cookie 罐的真实会话）；
    404 页文案是「页面不存在，或你没有访问它的权限。」——顺带证明不是登录页。
    """
    for path in ("/admin/users", "/admin/grants", "/admin/audit"):
        resp = viewer_page.goto(path)
        assert resp.status == 404, f"{path} 对 viewer 返回了 {resp.status}（应为 404）"
        content = viewer_page.content()
        assert "404" in content, f"{path} 的 404 页没有「404」字样"
        assert "页面不存在" in content, f"{path} 渲染的不是 404 页"
        assert viewer_page.locator('input[name="password"]').count() == 0, (
            f"{path} 对 viewer 渲染出了登录页"
        )


def test_admin_pages_require_login(page, base_url):
    """TC-ADM-007：匿名 GET 三个管理页，每个都 303 到 `/login`。

    `page.request` 是**独立 cookie 罐**，正好当匿名访客用（`max_redirects=0` 才能看到 303 本身）。
    """
    for path in ("/admin/users", "/admin/grants", "/admin/audit"):
        resp = page.request.get(f"{base_url}{path}", max_redirects=0)
        assert resp.status == 303, f"{path} 未登录返回了 {resp.status}（应为 303）"
        assert "/login" in resp.headers.get("location", ""), f"{path} 的 303 没落向 /login"


# ---------- TC-ADM-008：停用 / 原生 confirm 删除 ----------


def test_admin_page_toggle_user_uses_native_confirm_on_delete(logged_in_page):
    """TC-ADM-008：点「停用」行内状态更新；点「删除」弹原生 confirm（被 accept）后行消失。"""
    page = logged_in_page
    username = unique_username()
    create_user_via_form(page, username)

    # 停用：行内表单直接提交 → 303 回列表 → 换成「启用」表单 + 停用徽标
    row = _user_row(page, username)
    with page.expect_response(
        lambda r: r.request.method == "POST" and "/disable" in r.url
    ) as resp:
        row.locator('form[action$="/disable"] button[type="submit"]').click()
    assert resp.value.status == 303
    page.wait_for_url("**/admin/users")
    row = _user_row(page, username)  # 重渲染后重新定位
    assert row.locator('form[action$="/enable"]').count() == 1, "停用后行内应换成「启用」表单"
    assert row.locator('form[action$="/disable"]').count() == 0, "停用后不应再有「停用」表单"
    assert "停用" in row.inner_text(), "停用后行内状态没有显示「停用」"

    # 删除：模板 onsubmit 里的**原生 confirm**——挂 dialog 处理器记录并接受
    seen: list[tuple[str, str]] = []

    def on_dialog(dialog):
        seen.append((dialog.type, dialog.message))
        dialog.accept()

    page.on("dialog", on_dialog)
    row = _user_row(page, username)
    with page.expect_response(
        lambda r: r.request.method == "POST" and "/delete" in r.url
    ):
        row.locator('form[action$="/delete"] button[type="submit"]').click()
    page.wait_for_url("**/admin/users")
    assert seen and seen[0][0] == "confirm" and "确定删除该用户" in seen[0][1], (
        f"删除必须先弹原生 confirm（实际：{seen}）"
    )
    assert _user_row(page, username).count() == 0, "删除后用户行还在"
    assert username not in page.content(), "删除后用户名仍出现在页面上"
