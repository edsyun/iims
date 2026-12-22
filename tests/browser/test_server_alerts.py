# tests/browser/test_server_alerts.py
"""告警管理 / 告警规则设置 / 趋势分析：TC-ALT-001~010（文档 §3.4）。

用例骨架对齐 `docs/dev/playwright-functional-testcases.md` §3.4（写于 2026-11-17），
预期值已适配**当前代码现实**，差异都写在对应用例的 docstring 里：

- 规则页指标集合（TC-ALT-003）：文档写的是「4 指标 8 输入」；`slow_sql_count`
  （2026-11-10 接入，AGENTS §4.4 挂号）加入后是 **5 指标 10 输入**。集合以
  `routes_alert_pages._RULE_METRICS` 为权威（= 引擎实际检测的指标；DAO 的
  `DEFAULT_THRESHOLDS` 现在有 22 个指标，但 `db_connections` 引擎未接入不展示，
  Flink/RocketMQ/K8s/证书的派生档位也不进规则页）——期望值从权威常量**现算**，
  将来指标再扩容时本文件自动跟随，模板漏渲染才会红。
- 趋势对象类型（TC-ALT-006）：5 种，顺序以 `routes_alert_pages._SCOPE_LABELS`
  为权威（模板下拉的硬编码顺序与该字典一致）。
- B8/B9 JSON 契约（TC-ALT-007/008）：`v1.1-api-spec.md` 锁定的
  `data/total/limit/offset` 列表形状与 400 `INVALID_PARAMETER` 错误信封。

浏览器车道硬约束：只造空项目（不造任何检查项 / 实例 / 主机 / 告警）⇒ 全部走
空态分支，不发任何外部请求；越权用例只访问 `id=1` 的**不存在**告警（404 在
依赖层就拦下，与记录是否存在无关）。

已登记的产品疑点（只记录、不在本车道断言）：规则页编辑表单渲染了
`slow_sql_count` 一行输入，但 `save_alert_rules` 的表单解析只收 4 个指标的字段
（`slow_sql_count` 的输入在保存时被静默丢弃，函数 docstring 的「八个字段」
还停在四指标时代）——见 `routes_alert_pages.save_alert_rules` 的 `form_values`
字面量与 `_RULE_METRICS` 的差集。
"""

from __future__ import annotations

import pytest

from iims_server.dao import alert_rules as alert_rules_dao
from iims_server.web import routes_alert_pages as alert_pages
from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import VIEWER_USERNAME, grant_project_role

pytestmark = pytest.mark.browser

#: 规则页展示的指标闭集合（`routes_alert_pages._RULE_METRICS`：页面表格与编辑表单
#: 都按它渲染；文档的「4 指标」过时了）。
RULE_METRICS: tuple[str, ...] = alert_pages._RULE_METRICS

#: 趋势页对象类型 → 中文名（模板下拉 5 个 `<option>` 的顺序与该字典一致）。
SCOPE_OPTIONS: list[tuple[str, str]] = list(alert_pages._SCOPE_LABELS.items())


#: 在**页面里**发同源 fetch —— 与 `test_server_inspection.FETCH_JSON_JS` 同一理由：
#: 裸 `requests` 没有会话 cookie，问到的只是跳登录页；页面自己的会话才测得到真实路径。
FETCH_JSON_JS = """async (url) => {
  const r = await fetch(url, {credentials: "same-origin"});
  return {status: r.status, body: await r.json()};
}"""


def fetch_json(page, url: str) -> dict:
    """用页面自己的会话抓一个 JSON 接口，返回 `{"status": ..., "body": ...}`。"""
    return page.evaluate(FETCH_JSON_JS, url)


# ---------------------------------------------------------------- 告警列表页


def test_alerts_list_empty_state_and_summary(logged_in_page):
    """TC-ALT-001（P1）：告警列表空态 + 三格汇总 + 规则页入口。

    空项目没有任何告警 ⇒ 「当前筛选条件下没有告警记录。」；告警概览的三格
    （未处理 / 已确认 / 已处理）各渲染一次——它们是**不带当前筛选**的全量计数
    （`alerts_page` 的 `status_counts`，与列表筛选无关的固定三格）；
    「告警规则设置」是本页专属入口（不在项目二级导航 tab 条里），恰好一个链接。
    """
    page = logged_in_page
    slug = create_project(page, unique("告警空态"))
    resp = page.goto(f"/projects/{slug}/alerts")
    assert resp.status == 200
    content = page.content()
    assert "告警管理" in content
    assert "告警概览" in content
    assert "当前筛选条件下没有告警记录。" in content
    for label in ("未处理", "已确认", "已处理"):
        assert page.locator("ul.stats li", has_text=label).count() == 1, (
            f"告警概览缺「{label}」格（或重复渲染）"
        )
    assert page.locator(f'a[href="/projects/{slug}/alerts/rules"]').count() == 1


# ---------------------------------------------------------------- 告警规则页


def test_alert_rules_static_route_not_swallowed(logged_in_page):
    """TC-ALT-002（P0）：`/alerts/rules` 静态段不被 `/alerts/{alert_id}` 动态段吞掉。

    GET 路由的注册顺序必须「rules 在前、{alert_id} 在后」（`routes_alert_pages`
    里规则页定义在详情页之前）——顺序颠倒时「规则页」会被当成 alert_id=rules 的
    详情请求吃掉。这条钉的是路由表形状，与数据无关。
    """
    page = logged_in_page
    slug = create_project(page, unique("规则页静态段"))
    resp = page.goto(f"/projects/{slug}/alerts/rules")
    assert resp.status == 200, f"/alerts/rules 落到了 {resp.status}（像被动态段吞了）"
    content = page.content()
    assert "告警规则设置" in content
    assert "阈值配置" in content


def test_alert_rules_show_defaults_and_edit_form(logged_in_page):
    """TC-ALT-003（P1）：规则页默认阈值表 + 编辑表单（指标数按当前实现现算）。

    文档写作时是「4 指标 + 8 输入」；`slow_sql_count` 加入后是 **5 指标 + 10 输入**。
    期望集合从权威常量现算（`_RULE_METRICS` × `DEFAULT_THRESHOLDS`），不拍脑袋写死：

    - 展示表每指标一行，两档来源标记都是「默认」（空项目没有任何自定义规则）；
    - 编辑表单每个指标恰好一个 `warn_*` 与一个 `crit_*` 输入，预填当前生效值
      （float 经 Jinja 渲染成 "70.0" 这种带一位小数的字面量）。
    """
    page = logged_in_page
    slug = create_project(page, unique("规则默认值"))
    resp = page.goto(f"/projects/{slug}/alerts/rules")
    assert resp.status == 200

    # 展示表：两档「默认」来源标记 = 指标数 × 2；中文名与默认值逐个在场
    assert page.locator('span.tag:text-is("默认")').count() == 2 * len(RULE_METRICS)
    content = page.content()
    for metric in RULE_METRICS:
        label = alert_rules_dao.METRIC_LABELS[metric]
        assert label in content, f"规则页缺指标「{label}」"
        defaults = alert_rules_dao.DEFAULT_THRESHOLDS[metric]
        assert str(defaults["warning"]) in content, f"{metric} 缺 warning 默认值"
        assert str(defaults["critical"]) in content, f"{metric} 缺 critical 默认值"

    # 编辑表单：warn_*/crit_* 各恰好一个，且预填当前生效值（= 默认值）
    form = page.locator(f'form[action="/projects/{slug}/alerts/rules"]')
    assert form.count() == 1
    for metric in RULE_METRICS:
        defaults = alert_rules_dao.DEFAULT_THRESHOLDS[metric]
        for prefix, level in (("warn", "warning"), ("crit", "critical")):
            box = form.locator(f'input[name="{prefix}_{metric}"]')
            assert box.count() == 1, f"编辑表单缺 {prefix}_{metric}"
            assert box.input_value() == str(defaults[level])


def test_alert_rules_validation_warn_must_be_less_than_crit(logged_in_page):
    """TC-ALT-004（P1）：warning ≥ critical ⇒ 200 原地重渲染 + 中文错误 + 输入回填。

    校验在 `save_alert_rules` 里逐指标做（`disk_usage` 排第一、先被检查），文案是
    `{中文名}：警戒阈值必须小于严重阈值（{warn} ≥ {crit}）`——阈值解析成 float，
    所以数字带 ".0"。这里把磁盘警戒抬到 95（≥ 严重档默认 90）触发它；失败是
    **200 重渲染**而不是 303 重定向，用户填的 warn 值经 `form_values` 回填。
    """
    page = logged_in_page
    slug = create_project(page, unique("规则校验"))
    page.goto(f"/projects/{slug}/alerts/rules")
    form = page.locator(f'form[action="/projects/{slug}/alerts/rules"]')

    # 表单字段全部 required：其余指标照默认值填，磁盘两档 95 / 90（warn ≥ crit）
    for metric in RULE_METRICS:
        defaults = alert_rules_dao.DEFAULT_THRESHOLDS[metric]
        form.locator(f'input[name="warn_{metric}"]').fill(f"{defaults['warning']:g}")
        form.locator(f'input[name="crit_{metric}"]').fill(f"{defaults['critical']:g}")
    form.locator('input[name="warn_disk_usage"]').fill("95")
    form.locator('input[name="crit_disk_usage"]').fill("90")

    with page.expect_response(lambda r: r.request.method == "POST") as resp_info:
        form.locator('button[type="submit"]').click()
    assert resp_info.value.status == 200, "校验失败应原地重渲染（200），不是重定向"
    content = page.content()
    assert "警戒阈值必须小于严重阈值" in content
    assert "95.0 ≥ 90.0" in content
    # 用户输入回填：磁盘两档仍是提交值，没有被静默改写或清空
    assert form.locator('input[name="warn_disk_usage"]').input_value() == "95"
    assert form.locator('input[name="crit_disk_usage"]').input_value() == "90"


def test_viewer_rules_page_is_read_only(viewer_page, logged_in_page):
    """TC-ALT-005（P1）：授权 viewer 进规则页 → 只读。

    规则页读走 VIEW_REPORTS（viewer 有）、写走 EDIT_PROJECT（viewer 没有）⇒
    `can_edit=False` 分支：阈值表格照常渲染，但编辑表单与「恢复默认」表单都不出，
    并给出中文说明「你在该项目里的角色没有编辑权限。」。
    """
    page = viewer_page
    slug = create_project(logged_in_page, unique("规则只读"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")
    resp = page.goto(f"/projects/{slug}/alerts/rules")
    assert resp.status == 200
    assert "你在该项目里的角色没有编辑权限。" in page.content()
    assert page.locator(f'form[action="/projects/{slug}/alerts/rules"]').count() == 0
    assert page.locator(
        f'form[action="/projects/{slug}/alerts/rules/reset"]'
    ).count() == 0


# ---------------------------------------------------------------- 趋势分析页


def test_trend_page_empty_state_and_scope_options(logged_in_page):
    """TC-ALT-006（P1）：趋势页空态 + 对象类型下拉 5 项 + DB 同类空态。

    空项目没有任何主机 ⇒ 「该项目还没有主机，无法查询趋势。……」（`object_label`
    随 scope 走）；对象类型下拉恰好 5 项，值与顺序以 `_SCOPE_LABELS` 为权威：
    主机 → 数据库实例 → Flink CDC 链路 → RocketMQ 集群 → K8s 集群；
    切 `scope=db_instance` 后空态文案换成数据库实例的同款。
    """
    page = logged_in_page
    slug = create_project(page, unique("趋势空态"))
    resp = page.goto(f"/projects/{slug}/trend")
    assert resp.status == 200
    assert "该项目还没有主机，无法查询趋势" in page.content()

    options = page.evaluate(
        "() => Array.from(document.querySelectorAll('#scopeTypeFilter option'))"
        ".map(o => [o.value, o.textContent.trim()])"
    )
    assert options == [list(pair) for pair in SCOPE_OPTIONS], (
        f"趋势页对象类型下拉与权威清单不一致：{options}"
    )

    db_resp = page.goto(f"/projects/{slug}/trend?scope=db_instance")
    assert db_resp.status == 200
    assert "该项目还没有数据库实例，无法查询趋势" in page.content()


# ---------------------------------------------------------------- B8/B9 JSON API


def test_alerts_json_api_query_shape(logged_in_page):
    """TC-ALT-007（P1）：B8 告警读接口（GET /api/projects/{slug}/alerts）形状。

    契约锁定在 `v1.1-api-spec.md`：200 + `{data, total, limit, offset}`；空项目
    `total == 0`、`data` 是（空）list、默认 `limit == 50` / `offset == 0`。
    """
    page = logged_in_page
    slug = create_project(page, unique("B8形状"))
    page.goto(f"/projects/{slug}/alerts")  # 落到同源上下文里再发 fetch
    result = fetch_json(page, f"/api/projects/{slug}/alerts")
    assert result["status"] == 200
    body = result["body"]
    for key in ("data", "total", "limit", "offset"):
        assert key in body, f"B8 列表缺字段 {key}（契约：data/total/limit/offset）"
    assert body["total"] == 0
    assert body["data"] == []  # list 且为空（空项目没有任何告警）
    assert body["limit"] == 50
    assert body["offset"] == 0


def test_trend_json_api_rejects_unsupported_scope(logged_in_page):
    """TC-ALT-008（P1）：B9 趋势接口拒绝 host / db_instance 之外的 scope。

    JSON 接口只认 host / db_instance（B9 spec）；Flink / RocketMQ / K8s 的趋势
    走**页面**（trend.html 下拉有五种），不走这个 JSON 口。`scope=flink_link` ⇒
    400 + 错误信封 `{"error": {"code": "INVALID_PARAMETER", ...}}`（契约错误格式）。
    其余必填参数照常给足，保证 400 来自 scope 校验而不是框架 422。
    """
    page = logged_in_page
    slug = create_project(page, unique("B9拒绝"))
    page.goto(f"/projects/{slug}/alerts")
    url = (
        f"/api/projects/{slug}/metrics/trend?scope=flink_link&scope_id=probe"
        "&metric_name=lag_seconds"
        "&start_date=2026-11-01T00:00:00&end_date=2026-11-02T00:00:00"
    )
    result = fetch_json(page, url)
    assert result["status"] == 400
    error = result["body"]["error"]
    assert error["code"] == "INVALID_PARAMETER"


# ---------------------------------------------------------------- 登录 / 越权


def test_alerts_pages_require_login(page, base_url):
    """TC-ALT-009（P1）：匿名 GET 告警三页，每个 303 到 /login。

    auth 依赖（`get_current_user`）在项目查询**之前**就被拦 ⇒ 303 与 slug 是否
    真实存在无关，用唯一假 slug 即可（`test_server_config` 同款口径）。
    `page.request` 是独立 cookie 罐，正好当匿名访客；`max_redirects=0` 才能
    看到 303 本身而不是它落到的那一跳。
    """
    slug = unique("匿名告警")
    for path in (
        f"/projects/{slug}/alerts",
        f"/projects/{slug}/alerts/rules",
        f"/projects/{slug}/trend",
    ):
        resp = page.request.get(f"{base_url}{path}", max_redirects=0)
        assert resp.status == 303, f"{path} 未登录返回了 {resp.status}（应为 303）"
        assert "/login" in resp.headers.get("location", ""), f"{path} 的 303 没落向 /login"


def test_alert_detail_of_others_is_404(viewer_page, logged_in_page):
    """TC-ALT-010（P1）：未授权 viewer 访问告警列表与详情都是 404（不泄露存在性）。

    越权统一口径是 404（`rbac.require` → `PermissionError` → 全局 404 页），在
    依赖层就拦下，与 `alert_id=1` 是否真实存在无关；超管看同一项目列表是 200——
    证明 404 来自权限，而不是「路径不存在」。
    """
    slug = create_project(logged_in_page, unique("告警越权"))
    assert viewer_page.goto(f"/projects/{slug}/alerts/1").status == 404
    assert viewer_page.goto(f"/projects/{slug}/alerts").status == 404
    # 反向护栏：超管同一 URL 200 —— 404 是权限口径，不是路径问题
    assert logged_in_page.goto(f"/projects/{slug}/alerts").status == 200
