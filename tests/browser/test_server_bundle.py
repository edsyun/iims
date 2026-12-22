# tests/browser/test_server_bundle.py
"""功能用例 §3.7：配置包导入页（真实浏览器）。

钉住的都是**当前实现的事实**（`routes_bundle.py` + `templates/project_import.html`）：

- `/projects/import` 是**静态段**，注册顺序必须先于 `routes_projects` 的
  `/projects/{project_id}` 通配段（`app.py` 里的注释就是为此而写）——本模块从渲染层
  钉住它不被通配段吞掉；
- 上传表单 `enctype=multipart/form-data`，字段 `file` / `passphrase` + 隐藏 `csrf_token`，
  按钮「上传并预览」恰一个，脚注承诺口令「不写盘、不进日志、不进审计」；
- 两条失败路径口径不同：未选文件 = **200 中文错误原地重渲染**（表单校验失败口径），
  缺 CSRF = **依赖期 400**（`check_csrf` 的全仓统一口径）；
- 整条链路挂全局 `MANAGE_PROJECTS`：viewer 拿 **404**（与"不存在"同形，不是 403）、
  匿名 **303** 到 `/login`。

**硬约束**：绝不真的上传成功一个配置包——那会往共享的 session 级服务里落真实
检查项 / 数据库实例 / 主机（AGENTS.md §2 第 2 条 + `docs/dev/browser-testing.md`）。
本模块只验上传页渲染与**失败路径**，成功路径（预览/落库）由单元测试覆盖。
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.browser

#: 上传表单的提交地址（`context_path` 为空时的最终 action；`project_import.html` 权威）。
_IMPORT_ACTION = "/projects/import"


def _upload_form(page):
    """定位导入页**唯一**的上传表单（预览态的表单 action 带 token，不会混进来）。"""
    return page.locator(f'form[action="{_IMPORT_ACTION}"]')


def _allow_empty_submit(form) -> None:
    """去掉 `file` 输入的 `required`，让浏览器**真的**把 POST 发出去。

    模板给文件输入加了 `required`：不摘掉它，浏览器原生校验会拦住提交，
    `expect_response` 等不到任何请求（TC-BND-003/004 的操作步骤都依赖这一步）。
    """
    form.locator('input[name="file"]').evaluate("el => el.removeAttribute('required')")


def test_import_page_static_route_not_swallowed(logged_in_page):
    """TC-BND-001：`/projects/import` 静态段不被 `/projects/{project_id}` 通配段吞掉。

    这是最容易回归的一条：`routes_projects` 里有 `/projects/{project_id}` 通配路径，
    `bundle_router` 一旦注册顺序被挪到它后面，本页就会 404（把 "import" 当 slug 去查库）。
    断言三件事：200（非 404）、上传分支的标题都在、**初始态**不含「导入预览」
    （预览区只在带 token 的第 3 步渲染，`plans is none` 分支里没有它）。
    """
    page = logged_in_page
    resp = page.goto(_IMPORT_ACTION)
    assert resp.status == 200, f"/projects/import 返回了 {resp.status}（应为 200，404 即被通配段吞掉）"
    content = page.content()
    assert "导入配置包" in content, "页面缺少「导入配置包」标题"
    assert "上传配置包" in content, "页面缺少「上传配置包」小节标题"
    assert "导入预览" not in content, "初始态不该出现「导入预览」（那是带 token 的第 3 步）"


def test_import_upload_form_fields_and_hint(logged_in_page):
    """TC-BND-002：上传表单字段齐全、口令"三不"脚注在页面上。

    数表单而不数文案：**内容区**恰好 **1 个**表单、`enctype=multipart/form-data`（multipart
    是上传能成功的结构前提，丢了它 FastAPI 收不到文件）；`file` / `passphrase` /
    `csrf_token` 三字段齐全且 token 非空（隐藏域渲染成空值这类缺陷在纯文本断言里隐身）；
    「上传并预览」按钮恰 1 个；脚注承诺「不写盘、不进日志、不进审计」。

    与文档的一处适配：`base.html` 侧栏**永远**渲染一个注销表单（`action="/logout"`），
    所以整页 `<form>` 有 2 个——"表单 1 个"按**内容区**（`main` 容器）口径数。
    """
    page = logged_in_page
    page.goto(_IMPORT_ACTION)
    assert page.locator("main form").count() == 1, "导入页内容区应只有 1 个表单"
    form = _upload_form(page)
    assert form.count() == 1, f"没有 action={_IMPORT_ACTION} 的上传表单"
    assert form.get_attribute("enctype") == "multipart/form-data", "上传表单丢了 multipart enctype"
    # 三个字段齐全；CSRF 必须有真值（空 token 提交必 400，等于表单天然不可用）
    file_input = form.locator('input[name="file"]')
    assert file_input.count() == 1 and file_input.get_attribute("type") == "file"
    passphrase = form.locator('input[name="passphrase"]')
    assert passphrase.count() == 1 and passphrase.get_attribute("type") == "password"
    csrf = form.locator('input[name="csrf_token"]')
    assert csrf.count() == 1, "上传表单缺少 csrf_token 隐藏域"
    assert csrf.input_value() != "", "csrf_token 隐藏域渲染成了空值"
    assert form.locator('button:has-text("上传并预览")').count() == 1, "「上传并预览」按钮应恰 1 个"
    assert "不写盘、不进日志、不进审计" in page.content(), "口令「三不」脚注缺失"


def test_import_without_file_shows_chinese_error(logged_in_page):
    """TC-BND-003：未选文件提交 → 200 中文错误，仍停在上传页（不落任何配置）。

    服务器侧的口径：`file.filename` 为空 → `_upload_page(error="请选择要导入的配置文件")`，
    是**200 原地重渲染**（表单校验失败口径），不是 4xx、更不是重定向到带 token 的预览页。
    断言"没落任何配置"的代理证据：URL 没变成 `/projects/import/<token>`（成功路径才会
    303 过去），页面仍是上传表单、没有预览区。
    """
    page = logged_in_page
    page.goto(_IMPORT_ACTION)
    form = _upload_form(page)
    _allow_empty_submit(form)
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(_IMPORT_ACTION)
    ) as resp_info:
        form.locator("button[type=\"submit\"]").click()
    assert resp_info.value.status == 200, f"未选文件应 200 原地重渲染，实际 {resp_info.value.status}"
    page.wait_for_load_state("load")
    content = page.content()
    assert "请选择要导入的配置文件" in content, "没有显示未选文件的中文错误"
    assert "/projects/import/" not in page.url, "未选文件却跳到了预览页（不该落任何配置）"
    assert _upload_form(page).count() == 1, "错误后没有停在上传页"
    assert "导入预览" not in content, "未选文件却渲染出了导入预览"


def test_import_without_csrf_is_rejected(logged_in_page):
    """TC-BND-004：清空 csrf_token 后提交 → POST **400**（不进入预览）。

    `check_csrf` 是全仓唯一比对点：不通过抛 `HTTPException(400)`——400 只留给 CSRF，
    与"200 重渲染校验错误 / 303 成功"三分。用 `locator.evaluate` 把隐藏域改成空串
    （真实浏览器发出的表单数据里就没有 token），`expect_response` 捕获这次 POST 断言
    真实状态码；400 之后页面不是预览态。
    """
    page = logged_in_page
    page.goto(_IMPORT_ACTION)
    form = _upload_form(page)
    # 同时摘掉 file 的 required：浏览器原生校验否则拦住提交，POST 根本发不出去
    _allow_empty_submit(form)
    form.locator('input[name="csrf_token"]').evaluate("el => el.value = ''")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(_IMPORT_ACTION)
    ) as resp_info:
        form.locator("button[type=\"submit\"]").click()
    assert resp_info.value.status == 400, f"缺 CSRF 应 400，实际 {resp_info.value.status}"
    page.wait_for_load_state("load")
    assert "/projects/import/" not in page.url, "缺 CSRF 却进入了预览页"
    assert "导入预览" not in page.content(), "缺 CSRF 的提交竟渲染出了导入预览"


def test_import_page_is_404_for_viewer(viewer_page):
    """TC-BND-005：viewer 访问导入页 → **404** 且 URL 不含 `/login`。

    导入链路挂全局 `MANAGE_PROJECTS`：无能力与"不存在"同形（统一 404，不暴露
    存在性 oracle）。URL 不含 `/login` 是反向护栏——404 页说明**会话本身正常**，
    不是被统一处理器弹去了登录页（那样也是 404 前先 303，URL 会变）。
    状态码从 `page.goto()` 的返回取（`page.request` 是独立 cookie 罐，会假绿）。
    """
    resp = viewer_page.goto(_IMPORT_ACTION)
    assert resp.status == 404, f"viewer 访问导入页返回了 {resp.status}（应为 404）"
    assert "404" in viewer_page.content(), "404 响应体里没有「404」文案"
    assert "/login" not in viewer_page.url, "viewer 被弹去了登录页（会话异常，不是能力拦截）"


def test_import_page_requires_login(page, base_url):
    """TC-BND-006：匿名 GET `/projects/import` → **303**，`Location` 含 `/login`。

    本用例的 `page` 全程保持匿名（不碰 `logged_in_page`——它会在同一个 context 里登录，
    污染 `page.request` 的 cookie 语义）。`page.request` 的"独立 cookie 罐"正好扮演
    匿名访客（与 `test_server_lane.py` 同款）；`max_redirects=0` 才能看到 303 本身。
    """
    resp = page.request.get(f"{base_url}{_IMPORT_ACTION}", max_redirects=0)
    assert resp.status == 303, f"匿名访问导入页返回了 {resp.status}（应为 303）"
    assert "/login" in resp.headers.get("location", ""), "303 的 Location 没有落到 /login"
