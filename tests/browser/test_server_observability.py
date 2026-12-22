# tests/browser/test_server_observability.py
"""可观测看板（慢 SQL / 日志 / 入口看板 / 接口调用分析 / 结构对比）：TC-OBS-001~008。

用例清单与编号对应 `docs/dev/playwright-functional-testcases.md` §3.5；
本模块的承重口径是 **「拿不到 ≠ 0」**：

- 慢 SQL 两条口径（历史采集 = SQLite 巡检落库 / 实时审计 = Doris audit_log）用页签分开；
  `/slow-sql/audit` 静态段**注册在** `/slow-sql/{instance_id}` **之前**——顺序颠倒会被当成
  实例 UUID 吞掉 404（routes_slow_sql.py 顶部注释的承重事实）；
- 日志 / 入口看板**首屏不查 Doris、也不扫描共享目录**（单 worker 进程里实时查询只应由
  用户触发）⇒ 首屏 KPI 一律「—」，把"还没载入 / 没配置"渲染成 0 会被误读成"系统很健康"；
- 接口调用分析只读 SQLite 聚合表，首屏零 Doris；「补算」是唯一的实时查询入口
  （EDIT_PROJECT 专属 + CSRF），viewer 不可见；
- 结构对比页 GET 表单只读渲染——**绝不提交**对比表单，那会连真实库（车道硬约束）。

浏览器车道硬约束：只造空项目（不造任何 Doris 实例 / 检查项 / 主机）⇒ 这些页面全部走
「无实例 / 无数据」空态分支，一次外部请求都不发。
"""

from __future__ import annotations

import pytest

from tests.browser._functional_helpers import create_project, unique
from tests.browser.conftest import VIEWER_USERNAME, grant_project_role

pytestmark = pytest.mark.browser

#: 「拿不到」的展示形态：em dash（KPI 值）或半角连字符（表格单元格），**绝不是 0**。
NOT_AVAILABLE_MARKS = ("—", "-")

#: 日志筛选条的六个具名控件（logs.html 的 `form.log-toolbar`；另有隐藏域 live 与提交按钮）。
LOG_FILTER_FIELDS = ("instance", "day", "level", "tenant", "keyword", "auto")


def _kpi_value(page, label: str) -> str:
    """按标题取一个 KPI 卡片的 `.v` 值（strip 后的整段文本）。

    数字与单位常被标签隔开，所以取 `.kpi` 整卡再落到 `.v`：外层 `has_text` 定位、
    内层取值，两层都 `.first` 防祖先/兄弟串扰。
    """
    card = page.locator(".kpi", has_text=label).first
    return card.locator(".v").first.inner_text().strip()


# ---------------------------------------------------------------- 慢 SQL


def test_slow_sql_history_empty_state(logged_in_page):
    """TC-OBS-001（P1）：慢 SQL「历史采集」页空态 + 两口径页签。

    空项目没有任何巡检落库 ⇒ 表格为空并出现「最近窗口内没有采集到慢 SQL」空态文案
    （模板对 `view.total == 0` 的分支）；「历史采集 / 实时审计」两个页签各在——
    它们是两条**数据源不同**的口径入口（routes_slow_sql.py 顶部表格），少一个就是口径混淆。
    """
    page = logged_in_page
    slug = create_project(page, unique("慢SQL空态"))
    resp = page.goto(f"/projects/{slug}/slow-sql")
    assert resp.status == 200
    content = page.content()
    assert "慢 SQL 监控" in content, "页面标题（h1）应为「慢 SQL 监控」"
    assert "最近窗口内没有采集到慢 SQL" in content, "空项目应出现慢 SQL 空态文案"
    subnav = page.locator("nav.subnav", has_text="历史采集")
    assert subnav.count() == 1, "两口径页签的 subnav 应恰好 1 个"
    assert subnav.locator('a:has-text("历史采集")').count() == 1
    assert subnav.locator('a:has-text("实时审计")').count() == 1


def test_slow_sql_audit_static_route_and_not_loaded(logged_in_page):
    """TC-OBS-002（P0）：`/slow-sql/audit` 静态段不被 `/slow-sql/{instance_id}` 吞 + 拿不到≠0。

    路由注册顺序承重：`audit` 必须注册在动态段之前，否则 `audit` 被当成实例 UUID、
    UUID 校验不过 → 404。空项目没有 Doris 实例 ⇒ 状态条给出原因文案；首屏不查 Doris
    （也没点「载入实时数据」），summary 为 None ⇒ **首个 KPI 值必须是「—」**——
    「还没载入 / 没实例」与「真的 0 条慢 SQL」是两件完全不同的事。
    """
    page = logged_in_page
    slug = create_project(page, unique("慢SQL审计"))
    resp = page.goto(f"/projects/{slug}/slow-sql/audit")
    assert resp.status == 200, f"/slow-sql/audit 返回 {resp.status}（静态段被动态段吞了？）"
    content = page.content()
    assert "实时审计" in content, "应出现「实时审计」页签（本页即该口径）"
    assert "还没有启用的 Doris 实例" in content, "空项目应说明为什么没有数字（无实例）"
    value = page.locator(".kpi .v").first.inner_text().strip()
    assert value in NOT_AVAILABLE_MARKS, f"首个 KPI 值应为「—」，实际 {value!r}（拿不到≠0）"


# ---------------------------------------------------------------- 日志监控


def test_logs_no_instance_shows_dash_not_zero(logged_in_page):
    """TC-OBS-003（P0）：日志页无启用 Doris 实例 ⇒ KPI「—」不显示 0，首屏无趋势区块。

    no_instance 是五个状态里最优先的一个：日志表在 Doris 上，没有实例就什么都取不到。
    「日志总数 / 错误数」两个 KPI 必须是「—」；「错误趋势 · 按小时」只在 state=ok 的
    实时通道渲染——首屏（no_instance）不出现，出现即说明状态分支漏了。
    """
    page = logged_in_page
    slug = create_project(page, unique("日志空态"))
    resp = page.goto(f"/projects/{slug}/logs")
    assert resp.status == 200
    content = page.content()
    assert "还没有启用的 Doris 实例" in content, "无实例空态要说明原因"
    assert "前往「数据库巡检」添加实例" in content, "空态必须给出可操作的补救入口"
    for label in ("日志总数", "错误数（ERROR）"):
        kpi_text = page.locator(".kpi", has_text=label).first.inner_text()
        assert "—" in kpi_text, f"KPI「{label}」整行应含「—」，实际：{kpi_text!r}"
        value = _kpi_value(page, label)
        assert value in NOT_AVAILABLE_MARKS, f"KPI「{label}」应为「—」，实际 {value!r}（拿不到≠0）"
    assert page.locator("h2", has_text="错误趋势").count() == 0, (
        "首屏（无实例）不应出现「错误趋势 · 按小时」区块——它只在实时通道渲染"
    )


def test_logs_filter_controls_render(logged_in_page):
    """TC-OBS-004（P1）：日志筛选条控件齐全（数控件，不数文案）。

    筛选表单是 GET 表单（隐藏域 live=1 随表单带上）；「查询」是表单里唯一的提交按钮——
    「载入实时数据」是链接不是按钮，数文案会把两者混在一起。
    """
    page = logged_in_page
    slug = create_project(page, unique("日志筛选"))
    assert page.goto(f"/projects/{slug}/logs").status == 200
    form = page.locator("form.log-toolbar")
    assert form.count() == 1, "日志页应恰好一个筛选表单（form.log-toolbar）"
    for name in LOG_FILTER_FIELDS:
        assert form.locator(f'[name="{name}"]').count() == 1, f"筛选控件 {name} 应恰好 1 个"
    submit = form.locator('button[type="submit"]')
    assert submit.count() == 1, "筛选表单应恰好一个提交按钮"
    assert "查询" in submit.first.inner_text(), "提交按钮文案应为「查询」"


# ---------------------------------------------------------------- 入口看板


def test_ngx_first_screen_shows_dash(logged_in_page):
    """TC-OBS-005（P0）：入口看板首屏 PV 为「—」+ 三块卡片与「仅经入口流量」脚注。

    首屏不查 Doris、也不扫描共享目录（单 worker 红线，比 logs 的 live 参数更彻底）：
    summary 为 None ⇒ PV 必须是「—」。「仅经入口流量」是本页每个数字的口径脚注
    （直连 :8642 的流量不经入口机，R9）——模板契约，逐字钉住。
    """
    page = logged_in_page
    slug = create_project(page, unique("入口看板"))
    resp = page.goto(f"/projects/{slug}/ngx")
    assert resp.status == 200
    assert "入口看板" in page.content()
    for title in ("用户访问统计", "接口性能", "并发监控"):
        assert page.locator("h2", has_text=title).count() == 1, f"应恰好一块「{title}」卡片"
    assert "仅经入口流量" in page.content(), "口径脚注「仅经入口流量」必须出现（R9，不可删）"
    value = _kpi_value(page, "PV（请求数）")
    assert value in NOT_AVAILABLE_MARKS, f"PV 应为「—」（首屏不查库不扫描），实际 {value!r}"


# ---------------------------------------------------------------- 接口调用分析


def test_api_stats_no_data_state_and_footnotes(logged_in_page):
    """TC-OBS-006（P1）：接口调用分析空态 + 三类数据质量脚注 + 补算表单存在（不点）。

    首屏只读 SQLite 聚合表（空项目必然无数据）⇒「还没有聚合数据」。三类脚注是
    **页面契约**（AGENTS §4 第 4 条：口径差异必须写进页面）：仅统计 Call API 日志行 /
    两类失败信号互补不合并、不相加 / p95 为近似分位。「补算」会实时查 Doris——
    本用例只数表单，绝不点它。
    """
    page = logged_in_page
    slug = create_project(page, unique("接口分析"))
    resp = page.goto(f"/projects/{slug}/api-stats")
    assert resp.status == 200
    content = page.content()
    assert "还没有聚合数据" in content, "空项目应出现聚合空态文案"
    assert "仅统计 Call API 日志行" in content, "脚注①：只统计 Call API 日志行"
    assert "不合并、不相加" in content, "脚注②：err 与 failure 两类失败信号互补不合并"
    assert "p95 为近似分位" in content, "脚注③：p95 是近似分位口径"
    assert page.locator('form[action$="/recompute"]').count() == 1, (
        "超管应看到补算表单（EDIT_PROJECT）；本用例只验证渲染，不提交"
    )


def test_api_stats_viewer_has_no_recompute(viewer_page, logged_in_page):
    """TC-OBS-007（P1）：viewer 看板可读，但没有补算写入口。

    授权 viewer 后页面 200 可读（数据在 SQLite，读只需 VIEW_REPORTS）；
    补算表单数 0——「补算」是唯一的实时 Doris 查询入口，属 EDIT_PROJECT 写能力，
    模板按 `can_edit` 分支隐藏。数表单而不数文案：空态提示里也提到「补算」二字。
    """
    slug = create_project(logged_in_page, unique("接口分析授权"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, slug, "viewer")
    resp = viewer_page.goto(f"/projects/{slug}/api-stats")
    assert resp.status == 200, f"viewer 访问接口分析页返回 {resp.status}"
    content = viewer_page.content()
    assert "接口调用分析" in content, "viewer 应能读到看板（VIEW_REPORTS 不断链）"
    assert "还没有聚合数据" in content, "viewer 看到的空态与超管一致"
    assert viewer_page.locator('form[action$="/recompute"]').count() == 0, (
        "viewer 不应看到补算表单（写能力 EDIT_PROJECT 缺失）"
    )


# ---------------------------------------------------------------- 结构对比


def test_db_tools_page_renders_read_only(logged_in_page):
    """TC-OBS-008（P2）：结构对比页只读入口渲染（不提交对比表单——那会连真实库）。

    标题「结构对比 · <项目名>」；「选库 & 忽略项」区块在；对比表单是 **GET** 表单——
    method=get 是"对比只读、可刷新可分享、不直接执行变更"的结构保证（spec D9），
    逐字钉住；本用例只验渲染，不提交表单。
    """
    page = logged_in_page
    slug = create_project(page, unique("结构对比"))
    resp = page.goto(f"/projects/{slug}/db-tools")
    assert resp.status == 200
    assert "结构对比" in page.content(), "页面标题（h1）应为「结构对比 · …」"
    heading = page.locator("h2", has_text="选库").first
    assert "忽略项" in heading.inner_text(), "应出现「选库 & 忽略项」区块标题"
    form = page.locator('form[action$="/db-tools/compare"]')
    assert form.count() == 1, "对比表单应恰好 1 个"
    assert (form.get_attribute("method") or "").lower() == "get", (
        "对比必须是 GET 表单（只读、不直接执行变更）"
    )
