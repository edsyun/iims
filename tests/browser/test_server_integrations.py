# tests/browser/test_server_integrations.py
"""§3.6：Flink CDC / RocketMQ / K8s / CMDB 四个管理页（真实浏览器）。

钉住的都是**当前实现的事实**（模板与 routes_*.py 逐条核对过）：

- 四类列表页的**空态文案**（模板原文，含句号）：Flink / RocketMQ / K8s 三句
  「当前项目尚未登记任何 …」，CMDB 是「台账还没有纳管任何资产」；
- **新建页是注册在动态段之前的静态段**：Flink 详情路由是 ``/flink/{link_id}``，
  ``/flink/new`` 若注册在后会被吞成 ``link_id="new"`` ⇒ 404；本文件钉住它是 200；
- **新建页不渲染任何凭据输入框**（P0「凭据不回显」口径）：凭据在**编辑页**的
  ``/credential`` 表单里（模板 ``{% if link %}`` / ``{% if cluster %}`` 分支），
  新建页（``link=None``）没有 password 框 ⇒ **密文不进 DOM**。Flink 无
  ``password`` / ``clear_password``，RocketMQ 无 ``ks_token`` / ``dashboard_password``，
  K8s 无 ``token``（``token_file_path`` 是 type=text 的文件路径，不是密文，别误伤）；
- CMDB 页是**两个表单**：筛选条（GET ``…/cmdb``，所有人可见）与同步（POST
  ``…/cmdb/sync``，``can_edit`` 才渲染）——同步表单只断言在场，**刻意不提交**；
- viewer（只有 VIEW_REPORTS）四类列表页**可读但无写入口**（数链接/表单，不数文案）；
  进新建页统一 **404**（缺 EDIT_PROJECT ⇒ ``PermissionError`` ⇒ 统一 404，不是 403）；
- 匿名 GET 四类列表页统一 **303 到 /login**（``NotAuthenticated`` 异常处理器）。

相对文档的适配（预期值按当前代码现值）：

- 文档 TC-INT-002 写「表单 action ``/flink/links/new``」，实现里带项目前缀，
  现值是 ``/projects/{slug}/flink/links/new``（RocketMQ / K8s 同理为 ``…/clusters/new``）；
- CMDB「同步表单」现值 action 是 ``/projects/{slug}/cmdb/sync``；
- 空态文案以模板现值为准（文档与模板逐字一致，含句号）。
"""

from __future__ import annotations

import pytest

from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import ADMIN_USERNAME, VIEWER_USERNAME, grant_project_role, login

pytestmark = pytest.mark.browser

#: 三类列表页的空态文案（模板原文，含句号——逐字钉住）。
FLINK_EMPTY = "当前项目尚未登记任何 Flink CDC 链路。"
ROCKETMQ_EMPTY = "当前项目尚未登记任何 RocketMQ 集群。"
K8S_EMPTY = "当前项目尚未登记任何 K8s 集群。"
#: CMDB 空态（模板在 total>0 时会在句中插入筛选提示，所以只钉前缀）。
CMDB_EMPTY = "台账还没有纳管任何资产"


def test_flink_list_empty_and_new_static_route(logged_in_page):
    """TC-INT-001：空项目 Flink 列表空态 + ``/flink/new`` 静态段不被动态段吞。

    Flink 的详情路由是 ``/flink/{link_id}``（VIEW_REPORTS）：``/flink/new`` 必须注册在
    它之前，否则 "new" 会被当成 link_id 查库 ⇒ 404。这里钉住新建页是 200 且标题是
    「新增链路」——静态段路由守卫（P0）。
    """
    slug = create_project(logged_in_page, unique("Flink空态"))
    resp = logged_in_page.goto(f"/projects/{slug}/flink")
    assert resp.status == 200, f"Flink 列表页返回 {resp.status}"
    assert FLINK_EMPTY in logged_in_page.content(), "空项目没有空态文案"

    resp = logged_in_page.goto(f"/projects/{slug}/flink/new")
    assert resp.status == 200, f"/flink/new 返回了 {resp.status}（被动态段吞成 link_id 了？）"
    assert "新增链路" in logged_in_page.content()


def test_flink_form_fields_and_credential_not_echoed(logged_in_page):
    """TC-INT-002：新建表单字段齐全 + CSRF 非空 + 新建页无任何凭据输入框。

    凭据（反向代理 Basic Auth）只在**编辑页**的 ``/credential`` 表单里保存
    （模板 ``{% if link %}`` 分支）；新建页 ``link=None`` ⇒ 没有 password 框、
    没有 ``clear_password`` 勾选框 ⇒ **密文不进 DOM**（P0 口径）。
    """
    slug = create_project(logged_in_page, unique("Flink表单"))
    resp = logged_in_page.goto(f"/projects/{slug}/flink/new")
    assert resp.status == 200

    # 恰好一个主表单，action 指向创建端点（带项目前缀，见模块 docstring 适配说明）
    form = logged_in_page.locator(f'form[action="/projects/{slug}/flink/links/new"]')
    assert form.count() == 1, "新建页主表单不是恰好一个"
    # 文档点名的五个字段各 1 个（其余 source_kind/db_instance_id 等不在本用例口径内）
    for field in ("name", "rest_urls", "cluster", "job_name", "zk_endpoints"):
        assert form.locator(f'input[name="{field}"]').count() == 1, f"缺少字段 {field}"
    # CSRF 隐藏域在场且非空（会话中间件注入的现值）
    csrf = form.locator('input[name="csrf_token"]')
    assert csrf.count() == 1, "表单没有 CSRF 隐藏域"
    assert csrf.input_value(), "CSRF 隐藏域是空的"

    # 凭据不回显：整页无 password 框、无 clear_password
    assert logged_in_page.locator('input[type="password"]').count() == 0, \
        "新建页出现了密码框（凭据应该只在编辑页 /credential 表单）"
    assert logged_in_page.locator('input[name="clear_password"]').count() == 0


def test_rocketmq_list_empty_and_new_static_route(logged_in_page):
    """TC-INT-003：空项目 RocketMQ 列表空态 + ``/rocketmq/new`` 静态段。"""
    slug = create_project(logged_in_page, unique("RocketMQ空态"))
    resp = logged_in_page.goto(f"/projects/{slug}/rocketmq")
    assert resp.status == 200
    assert ROCKETMQ_EMPTY in logged_in_page.content(), "空项目没有空态文案"

    resp = logged_in_page.goto(f"/projects/{slug}/rocketmq/new")
    assert resp.status == 200
    assert "新增集群" in logged_in_page.content()


def test_rocketmq_form_two_secret_fields_not_echoed(logged_in_page):
    """TC-INT-004：新建页无 ``ks_token`` / ``dashboard_password`` 密码框。

    两个密文都只在**编辑页**的「凭据（KubeSphere / Dashboard）」表单里
    （模板 ``{% if cluster %}`` 分支）；新建页 ``cluster=None`` ⇒ 整页没有
    password 框 ⇒ 无密文进 DOM。``dashboard_url`` 是明文地址输入框（type=text），
    与 ``dashboard_password`` 同名前缀但不是密文，别误伤。
    """
    slug = create_project(logged_in_page, unique("RocketMQ表单"))
    resp = logged_in_page.goto(f"/projects/{slug}/rocketmq/new")
    assert resp.status == 200

    assert logged_in_page.locator('input[type="password"]').count() == 0, \
        "新建页出现了密码框（凭据应该只在编辑页 /credential 表单）"
    assert logged_in_page.locator('input[name="ks_token"]').count() == 0
    assert logged_in_page.locator('input[name="dashboard_password"]').count() == 0

    # 反向护栏：主表单在场——证明看到的是新建页本体，不是错误页碰巧没有密码框
    form = logged_in_page.locator(f'form[action="/projects/{slug}/rocketmq/clusters/new"]')
    assert form.count() == 1


def test_k8s_list_empty_and_new_static_route(logged_in_page):
    """TC-INT-005：空项目 K8s 列表空态 + ``/k8s/new`` 静态段。"""
    slug = create_project(logged_in_page, unique("K8s空态"))
    resp = logged_in_page.goto(f"/projects/{slug}/k8s")
    assert resp.status == 200
    assert K8S_EMPTY in logged_in_page.content(), "空项目没有空态文案"

    resp = logged_in_page.goto(f"/projects/{slug}/k8s/new")
    assert resp.status == 200
    assert "新增集群" in logged_in_page.content()


def test_k8s_form_token_not_echoed(logged_in_page):
    """TC-INT-006：新建页无 ``token`` 密码框（SA token 只在编辑页凭据区）。

    ``token_file_path``（兜底文件通道）是 type=text 的**路径**输入框，不是密文；
    ``input[name="token"]`` 用精确匹配，不会命中它。真正的 token 密码框只在
    编辑页「凭据（只读 SA token）」区（模板 ``{% if cluster %}`` 分支）。
    """
    slug = create_project(logged_in_page, unique("K8s表单"))
    resp = logged_in_page.goto(f"/projects/{slug}/k8s/new")
    assert resp.status == 200
    assert "新增集群" in logged_in_page.content()

    assert logged_in_page.locator('input[type="password"]').count() == 0, \
        "新建页出现了密码框（凭据应该只在编辑页 /credential 表单）"
    # 精确匹配 name="token"：token_file_path 是明文路径（type=text），不算密文入口
    assert logged_in_page.locator('input[name="token"]').count() == 0

    # 反向护栏：主表单在场
    form = logged_in_page.locator(f'form[action="/projects/{slug}/k8s/clusters/new"]')
    assert form.count() == 1


def test_cmdb_list_empty_state_and_sync_entry(logged_in_page):
    """TC-INT-007：台账空态 + 同步表单在场（**刻意不提交**）。

    「从巡检配置同步」是 POST ``…/cmdb/sync``：空项目上点了也是 0 项新增，
    但本车道绝不提交写表单——只钉住入口在场（can_edit 才渲染）。
    """
    slug = create_project(logged_in_page, unique("台账空态"))
    resp = logged_in_page.goto(f"/projects/{slug}/cmdb")
    assert resp.status == 200

    content = logged_in_page.content()
    assert "资产台账" in content, "页面标题不是「资产台账」"
    assert CMDB_EMPTY in content, "空台账没有空态文案"
    assert logged_in_page.locator(f'form[action="/projects/{slug}/cmdb/sync"]').count() == 1, \
        "同步表单不在场"


def test_cmdb_filter_form_renders(logged_in_page):
    """TC-INT-008：筛选条是独立的 GET 表单，四个控件 + 「筛选」按钮各 1。

    用 action **精确匹配**区分两个表单：筛选条 action 是 ``…/cmdb``，
    同步表单是 ``…/cmdb/sync``（更长），互不误伤。
    """
    slug = create_project(logged_in_page, unique("台账筛选"))
    resp = logged_in_page.goto(f"/projects/{slug}/cmdb")
    assert resp.status == 200

    form = logged_in_page.locator(f'form[action="/projects/{slug}/cmdb"]')
    assert form.count() == 1, "筛选表单不是恰好一个（是不是和同步表单混着数了？）"
    for selector in (
        'select[name="type"]',
        'input[name="environment"]',
        'select[name="criticality"]',
        'input[name="q"]',
    ):
        assert form.locator(selector).count() == 1, f"筛选条缺少控件 {selector}"
    assert form.locator('button:has-text("筛选")').count() == 1


def test_integration_pages_viewer_read_only(viewer_page, logged_in_page):
    """TC-INT-009：授权 viewer 四类列表页**可读但无写入口**（数链接/表单，不数文案）。

    viewer 有 VIEW_REPORTS ⇒ 列表 200、空态可见；没有 EDIT_PROJECT ⇒
    三个「新增」链接与 CMDB 同步表单都不渲染（模板 ``can_edit`` 分支）。
    先用超管数一遍「写入口 = 1」做**反向护栏**——证明 viewer 的 0 是权限差异，
    不是模板本来就不渲染。
    """
    slug = create_project(logged_in_page, unique("集成只读"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")

    pages = (
        (f"/projects/{slug}/flink", FLINK_EMPTY, 'a[href$="/flink/new"]'),
        (f"/projects/{slug}/rocketmq", ROCKETMQ_EMPTY, 'a[href$="/rocketmq/new"]'),
        (f"/projects/{slug}/k8s", K8S_EMPTY, 'a[href$="/k8s/new"]'),
        (f"/projects/{slug}/cmdb", CMDB_EMPTY, 'form[action$="/cmdb/sync"]'),
    )
    # 反向护栏：超管每页恰好 1 个写入口
    for path, _, selector in pages:
        assert logged_in_page.goto(path).status == 200
        assert logged_in_page.locator(selector).count() == 1, f"超管在 {path} 看不到写入口"

    # viewer：可读（200 + 空态可见）但写入口为 0
    for path, empty_text, selector in pages:
        resp = viewer_page.goto(path)
        assert resp.status == 200, f"viewer 进 {path} 返回 {resp.status}"
        assert empty_text in viewer_page.content(), f"viewer 在 {path} 看不到空态（页面不可读？）"
        assert viewer_page.locator(selector).count() == 0, f"viewer 在 {path} 仍能看到写入口 {selector}"
    # CMDB 筛选条是 GET 只读表单，对所有人渲染——viewer 页面仍可用
    assert viewer_page.locator(f'form[action="/projects/{slug}/cmdb"]').count() == 1


def test_integration_new_pages_are_404_for_viewer(viewer_page, logged_in_page):
    """TC-INT-010：viewer 进三个新建页统一 **404**（缺 EDIT_PROJECT，路由层挡住）。

    viewer 已被授权本项目（VIEW_REPORTS 在场），所以 404 来自**能力校验**而非
    项目越权；统一 404 不是 403——不暴露「存在但无权」的口径（与项目页越权同款）。
    状态码从 ``page.goto()`` 的返回取（``page.request`` 是独立 cookie 罐，会假绿）。
    """
    slug = create_project(logged_in_page, unique("集成新建越权"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")

    for path in (
        f"/projects/{slug}/flink/new",
        f"/projects/{slug}/rocketmq/new",
        f"/projects/{slug}/k8s/new",
    ):
        resp = viewer_page.goto(path)
        assert resp.status == 404, f"{path} 对 viewer 返回了 {resp.status}（应为 404）"


def test_integration_pages_require_login(page, base_url, browser):
    """TC-INT-011：匿名 GET 四类列表页 ⇒ 每个 **303** 到 ``/login``。

    本用例的 ``page`` 全程保持匿名：建项目用**一次性管理员 context**（不用
    ``logged_in_page``——它会在同一个 context 里登录，污染 ``page.request`` 的
    cookie 语义）。``page.request`` 在这里正好扮演匿名访客（与
    ``test_server_lane.py`` 同款）；``max_redirects=0`` 让 303 不被跟随。
    """
    admin_context = browser.new_context(base_url=base_url)
    try:
        admin_page = admin_context.new_page()
        login(admin_page, ADMIN_USERNAME)
        slug = create_project(admin_page, unique("集成匿名"))
    finally:
        admin_context.close()

    for path in (
        f"/projects/{slug}/flink",
        f"/projects/{slug}/rocketmq",
        f"/projects/{slug}/k8s",
        f"/projects/{slug}/cmdb",
    ):
        resp = page.request.get(f"{base_url}{path}", max_redirects=0)
        assert resp.status == 303, f"{path} 未登录返回了 {resp.status}（应为 303）"
        assert "/login" in resp.headers.get("location", ""), f"{path} 的 303 没有落到 /login"
