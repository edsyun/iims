# tests/browser/test_server_config.py
"""P0/P1：应用巡检项 / 数据库实例配置页（真实浏览器），对应功能用例 §3.2 TC-CFG-001~009。

钉住的都是**当前实现的事实**（`routes_targets.py` + `routes_instances.py` + 四张模板）：

- 检查项/实例的新建页是**静态段** `/projects/{slug}/targets/new`、`/projects/{slug}/instances/new`
  （路由注册在 `{target_id}` / `{instance_id}` 动态段之前，不会被吞；列表页的
  「+ 新建检查项 / + 新建数据库巡检」链接只在有 `EDIT_PROJECT` 时渲染）；
- 表单校验失败是 **200 原地重渲染 + 中文 error + 回填用户输入**（303 只留给成功，
  400 只留给 CSRF）；校验文案与 core 逐字一致：「期望状态码必须是 100~599 的整数」
  「端口必须是 1~65535 的整数」；
- CSRF 缺失/不符 → **400**（`deps.check_csrf` 是全仓唯一比对点），绝不落库；
- 实例表单的**口令永不回显**：`value=""` 恒为空串，明文与密文都不进模板上下文，
  标签与占位符都写明「留空」语义；
- 越权口径：viewer 看列表 200（只读、无新建入口），新建页 **404**（不是 403）；
  匿名一律 **303** 落 `/login`（auth 依赖在项目查询之前就被拦）。

硬约束自查：只造**空项目**（不造检查项/实例/主机）；URL 与主机一律用 RFC 5737 文档段
`192.0.2.9`；**绝不点「测试连通性」**（它会发真实网络请求）；断言文案全中文。
"""

from __future__ import annotations

import pytest

from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import VIEWER_USERNAME, grant_project_role

pytestmark = pytest.mark.browser

#: 测试 URL / 主机一律用 RFC 5737 文档段地址（192.0.2.0/24）——绝不连真实目标。
DOC_IP = "192.0.2.9"


# ---------- TC-CFG-001 ~ 004：应用巡检项 ----------


def test_targets_empty_state_and_new_link(logged_in_page):
    """TC-CFG-001：空项目的检查项列表 200；含空态文案；「新建检查项」链接恰好 1 个。"""
    page = logged_in_page
    slug = create_project(page, unique("巡检项空态"))
    resp = page.goto(f"/projects/{slug}/targets")
    assert resp.status == 200, f"检查项列表应 200，实际 {resp.status}"
    content = page.content()
    assert "还没有检查项。" in content, "空项目没有渲染「还没有检查项。」空态"
    # 数链接（结构）而不是数文案：「新建检查项」这个说法只在链接上出现一次
    link = page.locator('a[href$="/targets/new"]')
    assert link.count() == 1, f"新建检查项入口应恰好 1 个，实际 {link.count()}"
    assert "新建检查项" in link.first.inner_text()


def test_target_new_form_renders_all_fields(logged_in_page):
    """TC-CFG-002：`/targets/new` 静态段渲染完整表单；CSRF 非空；有「测试连通性」与「链路通」提示。

    「测试连通性」按钮**只断言存在、绝不点击**——它会按表单内容发真实 HTTP 探测
    （浏览器车道硬约束：绝不连真实目标）。
    """
    page = logged_in_page
    slug = create_project(page, unique("巡检项表单"))
    resp = page.goto(f"/projects/{slug}/targets/new")
    assert resp.status == 200, f"新建检查项静态段应 200（不被动态段吞），实际 {resp.status}"

    form = page.locator(f'form[action="/projects/{slug}/targets"]')
    assert form.count() == 1, "新建页应恰好一个 POST 到 /targets 的表单"
    for name in ("name", "url", "expected_status", "timeout_seconds", "note"):
        assert form.locator(f'input[name="{name}"]').count() == 1, f"表单缺 {name} 字段"
    # CSRF 隐藏域必须带真值（空的 token 提交会被 400，正常路径跑不通）
    assert form.locator('input[name="csrf_token"]').input_value() != "", "CSRF 隐藏域是空的"
    # 「测试连通性」按钮在（formaction 指向 /targets/test），只看不用
    test_btn = page.locator("#target-test-btn")
    assert test_btn.count() == 1, "新建页没有「测试连通性」按钮"
    assert "测试连通性" in test_btn.inner_text()
    # 判定口径提示：占位与说明里要讲清「链路通」（any / 链路通 / 0 的语义）
    assert "链路通" in page.content(), "表单页没有「链路通」口径提示"


def test_target_validation_error_reports_and_refills(logged_in_page):
    """TC-CFG-003：`expected_status=abc` → 200 原地渲染中文错误；URL 回填；列表仍空态（未保存）。"""
    page = logged_in_page
    slug = create_project(page, unique("巡检项校验"))
    name = unique("校验目标")
    page.goto(f"/projects/{slug}/targets/new")
    form = page.locator(f'form[action="/projects/{slug}/targets"]')
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="url"]').fill(DOC_IP)
    form.locator('input[name="expected_status"]').fill("abc")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"/projects/{slug}/targets")
    ) as resp_info:
        form.locator("button.primary").click()  # 「保存」；绝不点「测试连通性」
    # 校验失败是 200 原地重渲染（400 只留给 CSRF、303 只留给成功）
    assert resp_info.value.status == 200, f"校验失败应 200 原地渲染，实际 {resp_info.value.status}"
    page.wait_for_load_state("load")
    content = page.content()
    assert "期望状态码必须是 100~599 的整数" in content, "没有显示期望状态码的中文校验错误"
    # 回填：用户刚填的 URL / 状态码原样保留（expected_status 保留原字符串 abc）
    form = page.locator(f'form[action="/projects/{slug}/targets"]')  # 重渲染后重新定位
    assert form.locator('input[name="url"]').input_value() == DOC_IP, "URL 没有被回填"
    assert form.locator('input[name="expected_status"]').input_value() == "abc", "状态码没有回填"
    # 没保存：列表仍是空态
    resp = page.goto(f"/projects/{slug}/targets")
    assert resp.status == 200
    assert "还没有检查项。" in page.content(), "校验失败却写进了检查项"


def test_target_without_csrf_is_rejected(logged_in_page):
    """TC-CFG-004：清空表单 csrf_token 后提交 → POST 400（不落库）。

    用 `locator.evaluate` 把隐藏域改成空串（真实浏览器发出的表单数据里就没有 token），
    `expect_response` 捕获这次 POST 断言真实状态码；400 之后列表仍是空态。
    """
    page = logged_in_page
    slug = create_project(page, unique("巡检项CSRF"))
    page.goto(f"/projects/{slug}/targets/new")
    form = page.locator(f'form[action="/projects/{slug}/targets"]')
    form.locator('input[name="name"]').fill(unique("csrf目标"))
    form.locator('input[name="url"]').fill(DOC_IP)
    # 只清空**本表单**的 token（页面只有这一个表单，仍收口到 form 内定位）
    form.locator('input[name="csrf_token"]').evaluate("el => el.value = ''")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"/projects/{slug}/targets")
    ) as resp_info:
        form.locator("button.primary").click()
    assert resp_info.value.status == 400, f"缺 CSRF 应 400，实际 {resp_info.value.status}"
    page.wait_for_load_state("load")
    # 400 = 依赖期就拒了，什么都还没写：列表必须仍是空态
    resp = page.goto(f"/projects/{slug}/targets")
    assert resp.status == 200
    assert "还没有检查项。" in page.content(), "缺 CSRF 的提交竟写进了检查项"


# ---------- TC-CFG-005：viewer 只读与越权 ----------


def test_viewer_cannot_see_new_target_entry_or_form(viewer_page, logged_in_page):
    """TC-CFG-005：授权 viewer 看列表 200 + 空态，但无新建入口；新建页 404（不是 403）。

    列表门槛是 VIEW_REPORTS（viewer 有）、新建页门槛是 EDIT_PROJECT（viewer 没有）⇒ 404，
    与"项目不存在"同一张 404 页，不暴露存在性。
    """
    slug = create_project(logged_in_page, unique("巡检项只读"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")

    resp = viewer_page.goto(f"/projects/{slug}/targets")
    assert resp.status == 200, f"viewer 看列表应 200，实际 {resp.status}"
    content = viewer_page.content()
    assert "还没有检查项。" in content, "viewer 没看到空态文案（列表本身可见）"
    assert viewer_page.locator('a[href$="/targets/new"]').count() == 0, (
        "viewer（无 EDIT_PROJECT）不该看到「新建检查项」入口"
    )
    resp = viewer_page.goto(f"/projects/{slug}/targets/new")
    assert resp.status == 404, f"viewer 进新建页应 404，实际 {resp.status}"
    assert "页面不存在" in viewer_page.content(), "404 落的不是统一 404 页"


# ---------- TC-CFG-006 ~ 008：数据库实例 ----------


def test_instances_empty_state_and_new_link(logged_in_page):
    """TC-CFG-006：空项目的实例列表 200；含空态文案；「新建数据库巡检」链接恰好 1 个。"""
    page = logged_in_page
    slug = create_project(page, unique("实例空态"))
    resp = page.goto(f"/projects/{slug}/instances")
    assert resp.status == 200, f"实例列表应 200，实际 {resp.status}"
    content = page.content()
    assert "还没有数据库巡检。" in content, "空项目没有渲染「还没有数据库巡检。」空态"
    link = page.locator('a[href$="/instances/new"]')
    assert link.count() == 1, f"新建数据库巡检入口应恰好 1 个，实际 {link.count()}"
    assert "新建数据库巡检" in link.first.inner_text()


def test_instance_new_form_password_never_echoed(logged_in_page):
    """TC-CFG-007：`/instances/new` 表单字段齐全；密码框 value 恒空、标签含「留空」语义。

    口令永不回显是硬边界：明文与密文都不进模板上下文，新建页的密码框 `value=""`，
    标签「密码（留空 = 不设置）」把三态语义写在明面上。
    """
    page = logged_in_page
    slug = create_project(page, unique("实例表单"))
    resp = page.goto(f"/projects/{slug}/instances/new")
    assert resp.status == 200, f"新建实例静态段应 200（不被动态段吞），实际 {resp.status}"

    form = page.locator(f'form[action="/projects/{slug}/instances"]')
    assert form.count() == 1, "新建页应恰好一个 POST 到 /instances 的表单"
    # kind 是下拉，其余是 input——八个字段一一在位
    assert form.locator('select[name="kind"]').count() == 1, "表单缺 kind 下拉"
    for name in ("name", "host", "port", "username", "password", "database", "timeout_seconds"):
        assert form.locator(f'input[name="{name}"]').count() == 1, f"表单缺 {name} 字段"
    assert form.locator('input[name="csrf_token"]').input_value() != "", "CSRF 隐藏域是空的"

    password = form.locator('input[name="password"]')
    assert password.get_attribute("type") == "password", "密码框不是 type=password"
    assert password.input_value() == "", "密码框被回显了内容（value 必须恒为空串）"
    label = form.locator('label:has(input[name="password"])')
    assert "留空" in label.inner_text(), "密码标签没有「留空」语义说明"
    assert "留空" in (password.get_attribute("placeholder") or ""), "密码框占位符没有「留空」提示"


def test_instance_validation_error_reports_and_refills(logged_in_page):
    """TC-CFG-008：`port=abc` → 200 原地渲染中文错误；host 回填；列表仍空态（绝不连库）。"""
    page = logged_in_page
    slug = create_project(page, unique("实例校验"))
    page.goto(f"/projects/{slug}/instances/new")
    form = page.locator(f'form[action="/projects/{slug}/instances"]')
    form.locator('input[name="name"]').fill(unique("校验实例"))
    form.locator('input[name="host"]').fill(DOC_IP)
    form.locator('input[name="port"]').fill("abc")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"/projects/{slug}/instances")
    ) as resp_info:
        form.locator("button.primary").click()  # 「保存」；绝不点「测试连通性」（会真连库）
    assert resp_info.value.status == 200, f"校验失败应 200 原地渲染，实际 {resp_info.value.status}"
    page.wait_for_load_state("load")
    content = page.content()
    assert "端口必须是 1~65535 的整数" in content, "没有显示端口的中文校验错误"
    form = page.locator(f'form[action="/projects/{slug}/instances"]')  # 重渲染后重新定位
    assert form.locator('input[name="host"]').input_value() == DOC_IP, "主机没有回填"
    assert form.locator('input[name="port"]').input_value() == "abc", "端口没有回填"
    # 没保存、更没连库：列表仍是空态
    resp = page.goto(f"/projects/{slug}/instances")
    assert resp.status == 200
    assert "还没有数据库巡检。" in page.content(), "校验失败却写进了数据库巡检"


# ---------- TC-CFG-009：匿名 303 ----------


def test_config_pages_require_login(page, base_url):
    """TC-CFG-009：匿名 GET targets / instances / targets/new，每个都 303 到 `/login`。

    `page.request` 是**独立 cookie 罐**，正好当匿名访客用（`max_redirects=0` 才能看到 303 本身）。
    auth 依赖（`get_current_user`）在项目查询**之前**就被拦 ⇒ 303 与 slug 是否存在无关，
    用唯一假 slug 即可（真实 slug 的登录态路径由前面 8 条覆盖）。
    """
    slug = unique("匿名配置")
    for path in (
        f"/projects/{slug}/targets",
        f"/projects/{slug}/instances",
        f"/projects/{slug}/targets/new",
    ):
        resp = page.request.get(f"{base_url}{path}", max_redirects=0)
        assert resp.status == 303, f"{path} 未登录返回了 {resp.status}（应为 303）"
        assert "/login" in resp.headers.get("location", ""), f"{path} 的 303 没落向 /login"
