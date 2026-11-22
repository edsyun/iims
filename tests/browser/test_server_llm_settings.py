# tests/browser/test_server_llm_settings.py
"""大模型供应商界面配置页（迁移 0038，``/settings/llm``）的渲染层覆盖（真实浏览器）。

钉住的都是**当前实现的事实**（``routes_llm_settings.py`` + ``templates/llm_settings.html``）：

- 「页面 / 写操作」两段路由全挂 ``MANAGE_SETTINGS``（v1.0 预留位的第一个使用者，仅超管）：
  viewer 访问 → **404**（不是 403，统一口径不暴露存在性）；匿名 → **303 /login**；
- 左栏「添加供应商」是 ``details.llm-add`` 内嵌表单（create 只收 ``name`` 一字段），
  详情（Base URL / API 格式 / API Key）在右栏供应商表单里补；
- API Key 三态文案：未设置（本地免鉴权服务可不填）/ 已设置（不回显，留空保持不变）/
  {原因}——重新保存一次即可修复；``type=password`` 输入框 **value 恒空**（明文/密文绝不回显）；
- 模型表单字段全集（模型 ID / 上下文窗口 / 最大输出 Token / 高级配置）里**没有**凭据输入框；
  「设为默认」后清单行出现「默认」tag、生效状态条切到「全局默认」；
- 表单校验失败是 **200 原地重渲染**（错误横幅 + 回填），CSRF 缺失才是 **400**（``check_csrf``）；
- 项目页「AI 大模型」卡片只做**选择**（``select`` 模型清单，凭据全局只存一份）。

硬约束：**绝不点「测试连接」**（``POST /settings/llm/test`` 会向 Base URL 发真实 HTTP 请求，
所以 Base URL 一律用 192.0.2.9 这类文档段地址且不碰该按钮）。

**清理不变量（同属车道红线）**：本文件建的每个供应商都必须在 ``finally`` 里经真实 UI 删掉——
「设为全局默认」的残留会武装 ``resolve_config``，让**本 session 里后续每一个巡检轮次**的
S1 报告 AI 摘要真实发起出网请求（连不上的 192.0.2.9 要等 30s 超时才降级），既违反
「测试不发真实网络请求」，又把每轮巡检拖慢 30 秒（2026-11-22 全量回归实测：
巡检进度用例的 finalize 阶段卡 29s、轮询探针 30s 死线被吃满）。
"""

from __future__ import annotations

import re
import uuid

import pytest

from tests.browser._functional_helpers import create_project, unique

pytestmark = pytest.mark.browser

#: 文档段（TEST-NET-1）Base URL：格式合法、永不真实可达，且**绝不**点「测试连接」。
DOC_BASE_URL = "http://192.0.2.9/v1"


def _open_add_provider_form(page):
    """左栏「添加供应商」的 details 是折叠态（已有供应商时）——先展开再拿表单。"""
    page.goto("/settings/llm")
    if page.locator("details.llm-add:not([open])").count() == 1:
        page.locator("details.llm-add summary").click()
    return page.locator('form[action="/settings/llm/providers"]')


def _create_provider(page, name: str) -> str:
    """经真实表单建供应商（只填名称），返回行 id（303 落点查询串里的 provider）。"""
    form = _open_add_provider_form(page)
    form.locator('input[name="name"]').fill(name)
    form.locator('button[type="submit"]').click()
    page.wait_for_url(re.compile(r"/settings/llm\?.*provider="))
    match = re.search(r"[?&]provider=([0-9a-f]+)", page.url)
    assert match, f"303 落点没带 provider=<id>：{page.url}"
    return match.group(1)


def _save_provider_details(page, provider_id: str, *, api_key: str = "") -> None:
    """在右栏供应商详情表单里补 Base URL（并可选 API Key），保存回设置页。"""
    form = page.locator(f'form[action="/settings/llm/providers/{provider_id}"]')
    form.locator('input[name="base_url"]').fill(DOC_BASE_URL)
    if api_key:
        form.locator('input[name="api_key"]').fill(api_key)
    with page.expect_navigation(wait_until="domcontentloaded"):
        form.locator('button[type="submit"]').click()
    page.wait_for_url(re.compile(r"/settings/llm\?"))
    assert "供应商配置已保存" in page.content()


def _add_model(page, provider_id: str, model_id: str) -> None:
    """在选中供应商的「添加模型」表单里建一个启用模型。"""
    form = page.locator(f"#model-form[action='/settings/llm/providers/{provider_id}/models']")
    form.locator('input[name="model_id"]').fill(model_id)
    with page.expect_navigation(wait_until="domcontentloaded"):
        form.locator('button[type="submit"]').click()
    page.wait_for_url(re.compile(r"/settings/llm\?"))
    assert f"模型「{model_id}」已添加" in page.content()


def _provider_with_default_model(page) -> tuple[str, str, str]:
    """搭好「供应商（含 Base URL）+ 启用模型 + 设为全局默认」全链路。

    返回 ``(provider_id, 供应商名, 模型 ID)``。设默认后 ``resolve_config`` 第 2 级
    （全局默认）可用——设置页生效条与项目卡片都会从「未配置」切到「全局默认」，
    后续用例据此断言。**调用方必须在 ``finally`` 里 ``_delete_provider`` 清理**
    （见模块 docstring 的清理不变量）。
    """
    provider_name = unique("llmprov")
    model_id = f"qwen-test-{uuid.uuid4().hex[:8]}"
    provider_id = _create_provider(page, provider_name)
    _save_provider_details(page, provider_id, api_key=f"sk-browser-{uuid.uuid4().hex[:8]}")
    _add_model(page, provider_id, model_id)
    default_form = page.locator(
        f'form[action^="/settings/llm/providers/{provider_id}/models"][action$="/default"]'
    )
    assert default_form.count() == 1, "新模型行没有「设为默认」表单"
    with page.expect_navigation(wait_until="domcontentloaded"):
        default_form.locator('button[type="submit"]').click()
    page.wait_for_url(re.compile(r"/settings/llm\?"))
    assert f"已设为全局默认模型：{model_id}" in page.content()
    return provider_id, provider_name, model_id


def _delete_provider(page, provider_id: str) -> None:
    """经真实 UI（危险区折叠块 + 原生 confirm）删除供应商——模型的级联与项目引用
    由服务端同事务清理（flash 文案即证）。用例的 ``finally`` 清理口。"""
    page.goto(f"/settings/llm?provider={provider_id}")
    danger = page.locator("details.llm-danger")
    if danger.count() == 0:
        return  # 供应商已不存在（本轮断言失败后无需重复清理）
    danger.locator("summary").click()
    page.on("dialog", lambda dialog: dialog.accept())
    with page.expect_navigation(wait_until="domcontentloaded"):
        danger.locator('form[action$="/delete"] button[type="submit"]').click()
    assert "已删除（模型与项目引用一并清理）" in page.content(), "删除供应商的 flash 没渲染"


def test_admin_page_renders_add_form_and_empty_state(logged_in_page):
    """超管首访 /settings/llm：200；「添加供应商」表单字段齐全 + 空态提示 + 生效条「未配置」。

    ⚠️ 本用例是文件里**第一条**（pytest 按定义顺序执行），此刻库还没有任何页面供应商，
    所以「还没有供应商」/「从左侧选择一个供应商查看详情」两条空态才钉得住。
    """
    page = logged_in_page
    assert page.goto("/settings/llm").status == 200
    content = page.content()
    assert "模型设置" in content
    # 左栏：添加供应商表单（create 只收 name 一个可见字段；CSRF 在隐藏域）
    add_form = page.locator('form[action="/settings/llm/providers"]')
    assert add_form.count() == 1
    assert add_form.locator('input[name="name"]').count() == 1
    assert add_form.locator('input[name="csrf_token"]').count() == 1
    assert "添加供应商" in content
    # 空态：清单与右栏详情各有一条
    assert "还没有供应商" in content
    assert "从左侧选择一个供应商查看详情" in content
    # 生效状态条：页面与 env 都未配置 → warn + 可操作中文（子进程 env 无 IIMS_LLM_*）
    assert "未配置大模型接口" in content


def test_viewer_without_manage_settings_gets_404(viewer_page, logged_in_page):
    """MANAGE_SETTINGS 仅超管：viewer 访问 /settings/llm → **404**（不是 403、不是登录页）。

    ⚠️ 匿名口径在下面单独一条用例里：``logged_in_page`` 夹具内部依赖 ``page``——
    同一条用例里再拿 ``page`` 会拿到**同一个已登录超管会话**（viewer_page 的 docstring
    记过同款坑），``page.request`` 就不是匿名访客了。
    """
    resp = viewer_page.goto("/settings/llm")
    assert resp.status == 404, f"viewer 访问模型设置页返回 {resp.status}（应为 404）"
    assert "模型设置" not in viewer_page.content(), "404 页不应渲染设置页内容"

    # 反向护栏：同一 URL 超管是 200 —— 证明上面的 404 来自能力位而非路由不存在
    assert logged_in_page.goto("/settings/llm").status == 200


def test_anonymous_gets_303_to_login(page, base_url):
    """匿名访问 /settings/llm：**303 /login**（``page.request`` 是独立 cookie 罐 = 匿名访客）。"""
    anon = page.request.get(f"{base_url}/settings/llm", max_redirects=0)
    assert anon.status == 303, f"匿名访问返回 {anon.status}（应为 303）"
    assert "/login" in anon.headers.get("location", ""), anon.headers


def test_create_provider_flow_echoes_name_and_api_key_unset_state(logged_in_page):
    """建供应商：303 落到选中态；详情表单回显名称；API Key 处于「未设置」三态且 value 恒空。"""
    page = logged_in_page
    name = unique("供应商")
    provider_id = _create_provider(page, name)
    try:
        content = page.content()
        assert f"供应商「{name}」已创建" in content, "创建成功 flash 没渲染"
        # 左栏清单出现该供应商，选中态链接指向 ?provider=<id>
        item = page.locator(f'a.llm-provider-item[href="/settings/llm?provider={provider_id}"]')
        assert item.count() == 1, "供应商清单里没有该条目（或链接形状变了）"
        # 右栏详情表单回显名称
        detail_form = page.locator(f'form[action="/settings/llm/providers/{provider_id}"]')
        assert detail_form.locator('input[name="name"]').input_value() == name
        # API Key 三态之「未设置」：提示文案在、输入框 value 恒空（明文/密文绝不回显）
        key_input = detail_form.locator('input[type="password"][name="api_key"]')
        assert key_input.count() == 1
        assert key_input.input_value() == "", "API Key 输入框不应回显任何值"
        assert "未设置（本地免鉴权服务可不填）" in content
        # 输入 API Key 时的占位符走「输入 API Key」分支（未设置态）
        assert key_input.get_attribute("placeholder") == "输入 API Key"
    finally:
        _delete_provider(page, provider_id)


def test_save_provider_details_and_api_key_state_flips_to_set(logged_in_page):
    """保存供应商详情：Base URL 回显；填了 API Key 后提示切到「已设置（不回显，留空保持不变）」。"""
    page = logged_in_page
    name = unique("密钥供应商")
    provider_id = _create_provider(page, name)
    try:
        api_key = f"sk-browser-{uuid.uuid4().hex[:8]}"
        _save_provider_details(page, provider_id, api_key=api_key)

        content = page.content()
        detail_form = page.locator(f'form[action="/settings/llm/providers/{provider_id}"]')
        # Base URL 真的存进去了（回显在编辑表单上）
        assert detail_form.locator('input[name="base_url"]').input_value() == DOC_BASE_URL
        # 三态之「已设置」：提示切换、明文/密文都不回显
        assert "已设置（不回显，留空保持不变）" in content
        assert api_key not in content, "API Key 明文绝不能出现在页面上"
        key_input = detail_form.locator('input[type="password"][name="api_key"]')
        assert key_input.input_value() == ""
        # 占位符也切到「留空保持不变」分支
        assert key_input.get_attribute("placeholder") == "已设置——留空保持不变"
        # 三态清除入口存在（勾选 = 清空，模板的 clear_api_key 复选框）
        assert detail_form.locator('input[name="clear_api_key"]').count() == 1
    finally:
        _delete_provider(page, provider_id)


def test_provider_update_rejects_bad_base_url_with_inline_chinese_error(logged_in_page):
    """非法 Base URL：200 原地重渲染（不是 303），中文错误 + 表单值回填。"""
    page = logged_in_page
    name = unique("坏地址")
    provider_id = _create_provider(page, name)
    try:
        form = page.locator(f'form[action="/settings/llm/providers/{provider_id}"]')
        form.locator('input[name="base_url"]').fill("192.0.2.9/v1")  # 缺协议头
        with page.expect_navigation(wait_until="domcontentloaded"):
            form.locator('button[type="submit"]').click()

        content = page.content()
        assert "服务地址必须以 http:// 或 https:// 开头" in content, "校验错误文案没渲染"
        # 回填：提交的坏值与名称都留在表单里，用户改一处即可重试
        assert form.locator('input[name="base_url"]').input_value() == "192.0.2.9/v1"
        assert form.locator('input[name="name"]').input_value() == name
    finally:
        _delete_provider(page, provider_id)


def test_provider_create_empty_name_shows_inline_chinese_error(logged_in_page):
    """空名称建供应商（绕过 HTML5 required 直达服务端校验）：200 原地中文错误。"""
    page = logged_in_page
    form = _open_add_provider_form(page)
    # 前端 `required` 会拦住空提交；这里显式关掉，钉的是服务端兜底校验那条路径
    form.evaluate("el => { el.noValidate = true; }")
    with page.expect_navigation(wait_until="domcontentloaded"):
        form.locator('button[type="submit"]').click()

    assert "供应商名称不能为空" in page.content(), "空名称的服务端校验错误没渲染"


def test_model_form_fields_and_model_creation(logged_in_page):
    """模型表单字段齐全且**无凭据输入框**；提交后模型出现在清单里。"""
    page = logged_in_page
    name = unique("模型供应商")
    provider_id = _create_provider(page, name)
    try:
        _save_provider_details(page, provider_id)

        model_form = page.locator(f"#model-form[action='/settings/llm/providers/{provider_id}/models']")
        assert model_form.count() == 1
        assert "添加模型" in page.content()
        # 字段全集（照截图：模型 ID / 上下文窗口 / 最大输出 Token；高级配置在 details 里）
        for field in ("model_id", "context_window", "max_output_tokens"):
            assert model_form.locator(f'input[name="{field}"]').count() == 1, f"模型表单缺 {field}"
        for kind in ("image", "video", "pdf"):
            assert model_form.locator(f'input[name="input_{kind}"]').count() == 1, f"缺输入类型 {kind}"
        for cap in ("structured", "web_search", "system_message"):
            assert model_form.locator(f'input[name="cap_{cap}"]').count() == 1, f"缺能力 {cap}"
        # 凭据全局只存一份：模型表单里没有任何密码框
        assert model_form.locator('input[type="password"]').count() == 0

        model_id = f"qwen-test-{uuid.uuid4().hex[:8]}"
        _add_model(page, provider_id, model_id)
        # 清单表格出现该模型（单元格是 mono 样式的模型 ID）
        assert page.locator(f'td.mono:has-text("{model_id}")').count() == 1, "模型没出现在清单里"
    finally:
        _delete_provider(page, provider_id)


def test_model_form_rejects_non_integer_context_window(logged_in_page):
    """上下文窗口填非正整数：200 原地中文错误 + model_id 回填（数值字段校验）。"""
    page = logged_in_page
    provider_id = _create_provider(page, unique("窗口校验"))
    try:
        _save_provider_details(page, provider_id)
        model_id = f"qwen-test-{uuid.uuid4().hex[:8]}"
        form = page.locator(f"#model-form[action='/settings/llm/providers/{provider_id}/models']")
        form.locator('input[name="model_id"]').fill(model_id)
        form.locator('input[name="context_window"]').fill("abc")
        with page.expect_navigation(wait_until="domcontentloaded"):
            form.locator('button[type="submit"]').click()

        content = page.content()
        assert "上下文窗口必须是正整数" in content, "数值字段校验错误没渲染"
        # 回填：模型 ID 原样留在表单里
        assert form.locator('input[name="model_id"]').input_value() == model_id
        # 校验失败不落库：清单里没有这个模型
        assert page.locator(f'td.mono:has-text("{model_id}")').count() == 0
    finally:
        _delete_provider(page, provider_id)


def test_set_default_model_marks_row_and_effective_bar(logged_in_page):
    """设为全局默认：清单行出现「默认」tag，生效状态条切到「全局默认」并给出供应商与模型。"""
    page = logged_in_page
    provider_id, provider_name, model_id = _provider_with_default_model(page)
    try:
        content = page.content()
        # 清单行的「默认」徽标
        assert page.locator('span.tag.tag-ok:has-text("默认")').count() == 1, "默认标记没渲染"
        # 生效状态条：来源 = 全局默认，且带上供应商名与模型名
        assert "当前生效：" in content
        assert "全局默认" in content
        assert f"供应商「{provider_name}」" in content
        assert model_id in content
    finally:
        # 全局默认残留会让后续巡检轮次的 AI 摘要真实出网（见模块 docstring），必须删干净
        _delete_provider(page, provider_id)


def test_missing_csrf_token_rejected_with_400(logged_in_page):
    """缺 CSRF 提交被 ``check_csrf`` 拒以 400（表单校验失败是 200，CSRF 缺失才是 400）。"""
    page = logged_in_page
    form = _open_add_provider_form(page)
    form.locator('input[name="name"]').fill(unique("无令牌"))  # 名称合法，排除表单校验干扰
    form.locator('input[name="csrf_token"]').evaluate("el => el.remove()")
    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith("/settings/llm/providers")
    ) as response_info:
        form.locator('button[type="submit"]').click()
    assert response_info.value.status == 400, "缺 CSRF 的写请求没有被 400 拒绝"


def test_project_llm_card_is_selection_only(logged_in_page):
    """项目页「AI 大模型」卡片：只有选择表单（模型清单 select），没有任何凭据输入框。"""
    page = logged_in_page
    provider_id, provider_name, model_id = _provider_with_default_model(page)
    try:
        slug = create_project(page, unique("卡片"))
        page.goto(f"/projects/{slug}")

        card = page.locator("section.card").filter(
            has=page.locator('h2', has_text="AI 大模型")
        )
        assert card.count() == 1, "项目页没有「AI 大模型」卡片"

        # 凭据全局只存一份：卡片里没有任何密码框，只有「选择」表单
        assert card.locator('input[type="password"]').count() == 0, "项目卡片不该有凭据输入框"
        select = card.locator('select[name="model_row_id"]')
        assert select.count() == 1, "卡片没有模型选择下拉"
        save_form = page.locator(f'form[action="/projects/{slug}/llm"]')
        assert save_form.count() == 1, "卡片没有保存选择的表单"

        # 全局默认已可用：下拉给出「跟随全局默认」兜底项 + 该供应商分组下的模型选项
        assert select.locator("option", has_text="跟随全局默认").count() == 1
        group = card.locator(f'optgroup[label="{provider_name}"]')
        assert group.count() == 1, "下拉里没有供应商分组"
        assert group.locator("option", has_text=model_id).count() == 1

        # 生效区：项目未单独选择 → 来源切到「全局默认」，模型名可见
        card_text = card.inner_text()
        assert "全局默认" in card_text
        assert model_id in card_text
    finally:
        # 同上：全局默认残留会污染本 session 后续所有巡检用例，必须删干净
        _delete_provider(page, provider_id)
