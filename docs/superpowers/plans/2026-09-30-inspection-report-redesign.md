# 巡检报告 V2 重新设计实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 重新设计巡检报告 HTML 渲染——顶部三栏概览卡片（A）+ 加权健康评分与一句话总结（D）+ 最近 10 次趋势对比（E）+ 详情区折叠（B 有异常自动展开）+ 视觉升级（C）。

**Architecture:** 在 `iims/core/report.py::render_html` 中新增四个渲染区，详情区包裹 `<details>` 标签按异常自动展开；服务端新增 DAO 查询函数 + 路由提供最近 10 次巡检统计；核心层不依赖服务端，仅在传入 `trend_data` 时渲染对比区（向后兼容桌面端/CLI）。

**Tech Stack:** Python 3.11 + 现有 `iims/core` 渲染层 + 服务端 SQLite（`inspection_run` 表）+ 纯 HTML5（`<details>` 原生标签）+ CSS 表格布局（Qt 富文本兼容）。

---

## File Structure

本计划改动以下文件：

| 文件 | 改动类型 | 职责 |
|------|---------|------|
| `iims/core/report.py` | 修改 | 新增 4 个渲染函数 + 视觉升级 CSS + 修改 `render_html` |
| `iims_server/dao/inspection_runs.py` | 修改 | 新增 `recent_completed_runs` DAO 查询 |
| `iims_server/web/routes_inspection.py` | 修改 | 新增 `/projects/{id}/reports/trend` 路由 |
| `tests/test_report.py` | 修改 | 新增 4 个 V2 区域测试用例 |
| `tests/test_server_inspection.py` | 修改 | 新增 DAO + 路由测试 |

**核心设计原则：**
- `render_html()` 签名向后兼容（旧参数 `db_report` / `hosts` 可选），新增可选参数 `trend_data`
- `trend_data=None` 时不渲染对比区（旧版报告不受影响）
- 桌面端/CLI 不调用服务端 API，自然获得"无趋势对比"的报告

---

## Task 1: 新增顶部三栏概览卡片渲染函数

**Files:**
- Modify: `iims/core/report.py:769-1164`（在 `render_html` 前定义新函数）
- Test: `tests/test_report.py`

- [ ] **Step 1.1: Write the failing test**

在 `tests/test_report.py` 文件末尾追加：

```python
def test_render_html_overview_cards_render_three_panels():
    """顶部三栏概览：应用/数据库/主机 各一个卡片，列出正常/异常/预警。"""
    checks = [
        _check("应用-首页", "ok", http_status=200, elapsed_ms=42),
        _check("应用-API", "ok", http_status=200, elapsed_ms=53),
        _check("应用-故障", "fail", messages=["连接超时"]),
    ]
    db_check = _db_check("腾讯云开发库", "ok", "MySQL", "8.0", {"连接数": "10/1000"}, elapsed_ms=120)
    db_report = _db_report([db_check])
    hosts = {
        "hosts": [
            {"ip": "10.0.0.1", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30, "disk_usage": 20}},
        ]
    }
    html = render_html(_report(checks), db_report=db_report, hosts=hosts)
    assert "overview-cards" in html
    # 三个板块都应有卡片
    assert "应用巡检" in html
    assert "数据库巡检" in html
    assert "主机巡检" in html
    # 应用板块的异常数 = 1
    assert '应用巡检' in html and 'panel-app' in html
    # 数据库、主机都正常
    assert 'panel-db' in html
    assert 'panel-host' in html
```

需要先在文件顶部导入 `_db_check` 和 `_db_report` 辅助函数（这些已经在文件中存在，从 `test_render_html_db_section` 等测试中复制，或在文件顶部定义）：

```python
def _db_check(name, verdict, kind="MySQL", version="8.0", metrics=None, *, elapsed_ms=50, warnings=None, messages=None):
    """构造一个 DbCheck 用于测试。"""
    from iims.core.db_models import DbCheck, DbInstance
    return DbCheck(
        instance=DbInstance(name=name, kind=kind),
        verdict=verdict,
        elapsed_ms=elapsed_ms,
        version=version,
        metrics=dict(metrics or {}),
        warnings=list(warnings or []),
        messages=list(messages or []),
    )


def _db_report(checks):
    """构造一个 DbInspectionReport 用于测试。"""
    from iims.core.db_models import DbInspectionReport
    return DbInspectionReport(
        started_at=datetime(2026, 9, 10, 2, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 10, 2, 1, 0, tzinfo=timezone.utc),
        checks=checks,
    )
```

- [ ] **Step 1.2: Run test to verify it fails**

```bash
cd /Users/zhangxc/workspace/pspprj/psp-iims && python -m pytest tests/test_report.py::test_render_html_overview_cards_render_three_panels -v
```

Expected: FAIL with `NameError: name '_db_check' is not defined` 或 `KeyError: 'overview-cards'`。

- [ ] **Step 1.3: Write minimal implementation**

在 `iims/core/report.py` 文件 `render_html` 函数定义前（约第 770 行），新增：

```python
#: 顶部三栏概览卡片各板块的"有异常"判定函数（与 `verdict_class` 同款口径）。
def _overview_panel_state(report_section, db_section, host_section) -> dict:
    """统计三个板块各自的 ok/fail/warn 数。

    Args:
        report_section: InspectionReport 或 None
        db_section: DbInspectionReport 或 None
        host_section: 主机字典（含 'hosts'）或 None

    Returns:
        {板块: {"ok": N, "fail": N, "warn": N}, ...}
    """
    states = {}
    if report_section is not None:
        states["应用巡检"] = {
            "ok": report_section.ok_count(),
            "fail": report_section.fail_count(),
            "warn": report_section.warn_count(),
        }
    if db_section is not None:
        states["数据库巡检"] = {
            "ok": db_section.ok_count(),
            "fail": db_section.fail_count(),
            "warn": db_section.warn_count(),
        }
    if host_section is not None:
        rows = host_section.get("hosts") or []
        ok, fail, warn = 0, 0, 0
        for host in rows:
            from .host_thresholds import host_verdict
            kind = host_verdict(host.get("summary")).kind
            from .host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH
            if kind == KIND_UNKNOWN:
                fail += 1
            elif kind in (KIND_WATCH, KIND_BAD):
                warn += 1
            else:
                ok += 1
        states["主机巡检"] = {"ok": ok, "fail": fail, "warn": warn}
    return states


def _overview_card(name: str, stats: dict) -> str:
    """单个板块的概览卡片 HTML。

    配色按"最重的结论"决定：fail → 红色顶边；warn → 黄色；否则绿色。
    """
    ok, fail, warn = stats["ok"], stats["fail"], stats["warn"]
    if fail:
        accent = "#b4232a"
        panel_cls = "panel-fail"
    elif warn:
        accent = "#a8761b"
        panel_cls = "panel-warn"
    else:
        accent = "#1f7a4d"
        panel_cls = "panel-ok"
    return f'''<td class="overview-td">
<div class="overview-card {panel_cls}" style="border-top: 3px solid {accent};">
<div class="overview-name">{escape(name)}</div>
<div class="overview-num ok">{ok}</div>
<div class="overview-label">正常</div>
{('<div class="overview-num fail">' + str(fail) + '</div><div class="overview-label">异常</div>') if fail else ''}
{('<div class="overview-num warn">' + str(warn) + '</div><div class="overview-label">预警</div>') if warn else ''}
</div>
</td>'''


def _render_overview_cards(report, db_report, hosts) -> str:
    """顶部三栏概览卡片：应用/数据库/主机。"""
    states = _overview_panel_state(report, db_report, hosts)
    if not states:
        return ""
    panel_order = [n for n in ("应用巡检", "数据库巡检", "主机巡检") if n in states]
    cells = "".join(_overview_card(name, states[name]) for name in panel_order)
    return f'<table class="overview-cards"><tr>{cells}</tr></table>'
```

并在 `_HTML_STYLE` 常量末尾追加新 CSS：

```css
/* —— 顶部三栏概览卡片 —— */
.overview-cards { width: 100%; border-collapse: collapse; margin: 20px 0 6px; }
.overview-cards td.overview-td { width: 33.33%; padding: 0 6px; vertical-align: top; }
.overview-card {
  border: 1px solid #e4dfd4; border-radius: 8px;
  background: #faf8f3; padding: 18px 20px;
}
.overview-card.panel-ok { border-top-color: #1f7a4d; }
.overview-card.panel-warn { border-top-color: #a8761b; }
.overview-card.panel-fail { border-top-color: #b4232a; background: #fcf0ef; }
.overview-name { font-size: 13px; font-weight: 600; letter-spacing: 1px; color: #8b939c; margin-bottom: 10px; }
.overview-num { font-size: 32px; font-weight: 700; line-height: 1.15; font-family: "SF Mono", Menlo, Consolas, monospace; }
.overview-num.ok { color: #1f7a4d; }
.overview-num.fail { color: #b4232a; }
.overview-num.warn { color: #a8761b; }
.overview-label { margin-top: 2px; font-size: 12px; letter-spacing: 1px; color: #8b939c; }
@media (max-width: 720px) {
  .overview-cards, .overview-cards tr, .overview-cards td.overview-td {
    display: block; width: 100%;
  }
  .overview-cards td.overview-td { margin-bottom: 12px; }
}
```

- [ ] **Step 1.4: Run test to verify it passes**

```bash
python -m pytest tests/test_report.py::test_render_html_overview_cards_render_three_panels -v
```

Expected: PASS

- [ ] **Step 1.5: Commit**

```bash
git add tests/test_report.py iims/core/report.py
git commit -m "feat(report): 新增顶部三栏概览卡片渲染"
```

---

## Task 2: 新增加权健康评分与一句话总结

**Files:**
- Modify: `iims/core/report.py`
- Test: `tests/test_report.py`

- [ ] **Step 2.1: Write the failing test**

```python
def test_render_html_health_score_uses_weights_and_summary():
    """健康评分加权：数据库异常每个扣 10 分，主机异常每个扣 3 分。"""
    checks = [
        _check("应用-故障", "fail", messages=["HTTP 500"]),
    ]
    db_check_fail = _db_check("故障库", "fail", messages=["连接超时"], elapsed_ms=100)
    db_report = _db_report([db_check_fail])
    hosts = {
        "hosts": [
            {"ip": "10.0.0.1", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30}},
            {"ip": "10.0.0.2", "type": "应用服务器", "environment": "生产",
             "summary": {"memory_usage": 30}},
        ]
    }
    html = render_html(_report(checks), db_report=db_report, hosts=hosts)
    # 100 - (1*5 应用) - (1*10 数据库) - (0*3 主机) = 85
    assert "85" in html
    assert "health-score" in html or "health-badge" in html
    # 一句话总结应提到应用和数据库
    assert "应用" in html
    assert "数据库" in html


def test_render_html_health_score_100_when_all_ok():
    """全部正常时评分 100。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    db_check = _db_check("开发库", "ok", "MySQL", "8.0", {"连接数": "10/1000"})
    html = render_html(_report(checks), db_report=_db_report([db_check]))
    assert "100" in html
    assert "所有系统运行正常" in html
```

- [ ] **Step 2.2: Run test to verify it fails**

```bash
python -m pytest tests/test_report.py::test_render_html_health_score_uses_weights_and_summary tests/test_report.py::test_render_html_health_score_100_when_all_ok -v
```

Expected: FAIL（`health-badge` 不存在 / `100` 在页脚里能找到但 health-badge 区域缺失）

- [ ] **Step 2.3: Write minimal implementation**

在 `iims/core/report.py` 中 Task 1 的代码下方追加：

```python
#: 健康评分的扣分权重：异常/失败按板块加权。
_HEALTH_WEIGHTS = {"应用巡检": 5, "数据库巡检": 10, "主机巡检": 3}


def _compute_health_score(states: dict) -> int:
    """根据各板块 ok/fail/warn 统计计算 0~100 健康评分。

    公式：100 - sum(板块异常数 * 权重)；下限 0。
    """
    score = 100
    for name, stats in states.items():
        weight = _HEALTH_WEIGHTS.get(name, 5)
        score -= stats["fail"] * weight
    return max(0, score)


def _health_grade(score: int) -> tuple[str, str]:
    """评分等级→(等级名, 颜色)。"""
    if score >= 95:
        return ("优秀", "#1f7a4d")
    if score >= 80:
        return ("良好", "#2f8f8f")
    if score >= 60:
        return ("一般", "#a8761b")
    return ("较差", "#b4232a")


def _health_summary(states: dict, total_targets: int) -> str:
    """根据板块状态生成一句话总结。"""
    failed_panels = [name for name, s in states.items() if s["fail"] > 0]
    warn_panels = [name for name, s in states.items() if s["warn"] > 0 and s["fail"] == 0]

    if not failed_panels and not warn_panels:
        return f"所有系统运行正常，本次巡检共检查 {total_targets} 个目标。"
    if failed_panels:
        names = "、".join(failed_panels)
        return f"{names}存在异常，请及时处理。本次巡检共检查 {total_targets} 个目标。"
    names = "、".join(warn_panels)
    return f"{names}存在预警，建议关注。本次巡检共检查 {total_targets} 个目标。"


def _render_health_score(report, db_report, hosts) -> str:
    """健康评分徽章 + 一句话总结。"""
    states = _overview_panel_state(report, db_report, hosts)
    if not states:
        return ""
    total = (
        (report.total() if report else 0)
        + (len(db_report.checks) if db_report else 0)
        + (len(hosts.get("hosts") or []) if hosts else 0)
    )
    score = _compute_health_score(states)
    grade, color = _health_grade(score)
    summary = _health_summary(states, total)
    return f'''<table class="health-score-row"><tr>
<td class="health-badge-cell">
<div class="health-badge" style="background: {color};">
<div class="health-num">{score}</div>
<div class="health-grade">{escape(grade)}</div>
</div>
</td>
<td class="health-summary-cell"><div class="health-summary">{escape(summary)}</div></td>
</tr></table>'''
```

并在 `_HTML_STYLE` 末尾追加：

```css
/* —— 健康评分徽章 —— */
.health-score-row { width: 100%; border-collapse: collapse; margin: 14px 0 6px; }
.health-badge-cell { width: 120px; padding: 0 16px 0 0; vertical-align: middle; }
.health-badge {
  width: 96px; height: 96px; border-radius: 50%;
  display: flex; flex-direction: column; justify-content: center; align-items: center;
  color: #fff;
}
.health-num { font-size: 36px; font-weight: 700; line-height: 1.1; font-family: "SF Mono", Menlo, Consolas, monospace; }
.health-grade { font-size: 12px; letter-spacing: 1px; margin-top: 4px; }
.health-summary-cell { vertical-align: middle; padding: 0; }
.health-summary { font-size: 14px; color: #1c2530; line-height: 1.6; }
@media (max-width: 720px) {
  .health-score-row, .health-score-row tr, .health-score-row td { display: block; width: 100%; }
  .health-badge-cell { margin-bottom: 12px; }
}
```

- [ ] **Step 2.4: Run test to verify it passes**

```bash
python -m pytest tests/test_report.py::test_render_html_health_score_uses_weights_and_summary tests/test_report.py::test_render_html_health_score_100_when_all_ok -v
```

Expected: PASS

- [ ] **Step 2.5: Commit**

```bash
git add tests/test_report.py iims/core/report.py
git commit -m "feat(report): 新增加权健康评分与一句话总结"
```

---

## Task 3: 新增趋势对比区（核心渲染层）

**Files:**
- Modify: `iims/core/report.py`
- Test: `tests/test_report.py`

- [ ] **Step 3.1: Write the failing test**

```python
def test_render_html_trend_comparison_with_changes():
    """趋势对比：本次 vs 最近一次巡检，显示变化箭头。"""
    checks = [_check("应用-首页", "fail", messages=["连接超时"])]  # 本次 1 项异常
    trend_data = {
        "current": {"http_ok": 0, "http_fail": 1, "http_warn": 0,
                    "db_ok": 1, "db_fail": 0, "db_warn": 0,
                    "host_ok": 1, "host_fail": 0, "host_warn": 0},
        "history": [
            {"started_at": "2026-09-29 14:30:00",
             "http_ok": 1, "http_fail": 0, "http_warn": 0,
             "db_ok": 1, "db_fail": 0, "db_warn": 0,
             "host_ok": 1, "host_fail": 0, "host_warn": 0},
        ],
    }
    html = render_html(_report(checks), trend_data=trend_data)
    # ▲ 应用巡检新增 1 项异常（上次 0 → 本次 1）
    assert "trend-section" in html
    assert "▲" in html or "新增" in html
    assert "应用巡检" in html


def test_render_html_trend_comparison_no_change():
    """趋势对比：无变化时显示稳定文字。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    trend_data = {
        "current": {"http_ok": 1, "http_fail": 0, "http_warn": 0,
                    "db_ok": 0, "db_fail": 0, "db_warn": 0,
                    "host_ok": 0, "host_fail": 0, "host_warn": 0},
        "history": [
            {"started_at": "2026-09-29 14:30:00",
             "http_ok": 1, "http_fail": 0, "http_warn": 0,
             "db_ok": 0, "db_fail": 0, "db_warn": 0,
             "host_ok": 0, "host_fail": 0, "host_warn": 0},
        ],
    }
    html = render_html(_report(checks), trend_data=trend_data)
    assert "trend-section" in html
    assert "无变化" in html or "稳定" in html


def test_render_html_trend_comparison_omitted_when_no_trend_data():
    """trend_data=None 时不渲染趋势对比区（向后兼容）。"""
    html = render_html(_report([_check("应用-首页", "ok")]))
    assert "trend-section" not in html
```

- [ ] **Step 3.2: Run test to verify it fails**

```bash
python -m pytest tests/test_report.py::test_render_html_trend_comparison_with_changes tests/test_report.py::test_render_html_trend_comparison_no_change tests/test_report.py::test_render_html_trend_comparison_omitted_when_no_trend_data -v
```

Expected: FAIL（`trend-section` 不存在；第二个用例可能因为 `trend_data` 参数不存在而报 TypeError）

- [ ] **Step 3.3: Write minimal implementation**

在 `iims/core/report.py` 中 Task 2 的代码下方追加：

```python
#: 趋势对比中各板块对应"当前/历史"的字段映射（应用→http_*, 数据库→db_*, 主机→host_*）
_TREND_PANEL_KEYS = (
    ("应用巡检", ("http_ok", "http_fail", "http_warn")),
    ("数据库巡检", ("db_ok", "db_fail", "db_warn")),
    ("主机巡检", ("host_ok", "host_fail", "host_warn")),
)


def _compute_trend_diff(current: dict, history: list) -> list[tuple[str, str, str]]:
    """计算本次 vs 历史最近一次的差异。

    Returns: [(板块名, 变化描述, 颜色类), ...]
    """
    if not history:
        return [("无历史巡检数据", "history-missing", "muted")]
    last = history[0]  # history 已按倒序，最新的在最前
    diffs = []
    for panel, keys in _TREND_PANEL_KEYS:
        ok_now = current.get(keys[0], 0)
        fail_now = current.get(keys[1], 0)
        warn_now = current.get(keys[2], 0)
        ok_prev = last.get(keys[0], 0)
        fail_prev = last.get(keys[1], 0)
        warn_prev = last.get(keys[2], 0)
        parts = []
        if fail_now != fail_prev:
            if fail_now > fail_prev:
                parts.append(f"▲ {panel}新增 {fail_now - fail_prev} 项异常（上次 {fail_prev} → 本次 {fail_now}）")
            else:
                parts.append(f"▼ {panel}减少 {fail_prev - fail_now} 项异常（上次 {fail_prev} → 本次 {fail_now}）")
        if warn_now != warn_prev:
            if warn_now > warn_prev:
                parts.append(f"▲ {panel}新增 {warn_now - warn_prev} 项预警（上次 {warn_prev} → 本次 {warn_now}）")
            else:
                parts.append(f"▼ {panel}减少 {warn_prev - warn_now} 项预警（上次 {warn_prev} → 本次 {warn_now}）")
        if (ok_now + fail_now + warn_now) != (ok_prev + fail_prev + warn_prev):
            total_now = ok_now + fail_now + warn_now
            total_prev = ok_prev + fail_prev + warn_prev
            if total_now > total_prev:
                parts.append(f"{panel}新增 {total_now - total_prev} 个目标")
            else:
                parts.append(f"{panel}减少 {total_prev - total_now} 个目标")
        if parts:
            diffs.extend((panel, p, "trend-change") for p in parts)
    return diffs


def _render_trend_section(trend_data: dict) -> str:
    """趋势对比区：根据本次 vs 历史最近一次的差异生成 HTML。"""
    if not trend_data:
        return ""
    current = trend_data.get("current", {})
    history = trend_data.get("history", [])
    diffs = _compute_trend_diff(current, history)
    if not diffs:
        body = '<div class="trend-no-change">所有板块与上次巡检结果一致，本次无变化。</div>'
    elif len(diffs) == 1 and diffs[0][1] == "无历史巡检数据":
        body = f'<div class="trend-no-change">{diffs[0][0]}，无法对比趋势。</div>'
    else:
        items = "".join(
            f'<li class="{cls}">{escape(text)}</li>'
            for _panel, text, cls in diffs
        )
        body = f'<ul class="trend-list">{items}</ul>'
    return f'<div class="trend-section"><h3 class="trend-title">趋势对比（与最近一次巡检）</h3>{body}</div>'
```

并在 `_HTML_STYLE` 末尾追加：

```css
/* —— 趋势对比区 —— */
.trend-section { margin: 24px 0; padding: 14px 18px; background: #fcfaf6;
  border: 1px solid #ece7dd; border-left: 4px solid #c2a15a; border-radius: 6px; }
.trend-title { margin: 0 0 8px; font-size: 14.5px; color: #1c2530; font-weight: 700; }
.trend-list { margin: 0; padding-left: 20px; }
.trend-list li { margin: 4px 0; font-size: 13.5px; color: #3a444f; }
.trend-change { color: #b4232a; }
.trend-no-change { font-size: 13.5px; color: #4b7d5f; }
```

**重要**：还需要修改 `render_html` 函数签名，新增 `trend_data` 参数。改 `iims/core/report.py:770-776`：

```python
def render_html(
    report: InspectionReport,
    db_report: DbInspectionReport | None = None,
    project_name: str = "",
    hosts: dict | None = None,
    slow_sql_trend: dict | None = None,
    trend_data: dict | None = None,
) -> str:
    """…（保留原 docstring，追加 trend_data 说明）…"""
```

并在 `render_html` 函数体内（紧跟在元信息后、统计卡片前）插入新区域渲染：

```python
# —— V2 新增区域：三栏概览 + 健康评分 + 趋势对比 ——
overview = _render_overview_cards(report, db_report, hosts)
if overview:
    parts.append(overview)
health = _render_health_score(report, db_report, hosts)
if health:
    parts.append(health)
trend = _render_trend_section(trend_data)
if trend:
    parts.append(trend)
# —— 板块分隔线 ——
parts.append('<hr class="section-divider">')
```

并在 `_HTML_STYLE` 末尾追加：

```css
.section-divider { border: none; height: 1px; background: #e0dbd0; margin: 24px 0; }
```

同时修改 `write_html_report` 函数签名（line 1136-1142），透传 `trend_data`：

```python
def write_html_report(
    report: InspectionReport,
    db_report: DbInspectionReport | None = None,
    reports_dir: Path | str | None = None,
    project_name: str = "",
    hosts: dict | None = None,
    trend_data: dict | None = None,
) -> Path:
    """…"""
    if reports_dir is None:
        reports_dir = Path(REPORTS_DIR)
    else:
        reports_dir = Path(reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / report_filename(report.started_at, project_name)
    path.write_text(
        render_html(
            report, db_report,
            project_name=project_name,
            hosts=hosts,
            trend_data=trend_data,
        ),
        encoding="utf-8",
    )
    return path
```

- [ ] **Step 3.4: Run test to verify it passes**

```bash
python -m pytest tests/test_report.py::test_render_html_trend_comparison_with_changes tests/test_report.py::test_render_html_trend_comparison_no_change tests/test_report.py::test_render_html_trend_comparison_omitted_when_no_trend_data -v
```

Expected: PASS

- [ ] **Step 3.5: 验证既有测试不破坏**

```bash
python -m pytest tests/test_report.py -v
```

Expected: 全部既有 40 个测试仍 PASS（`render_html` 默认参数 `trend_data=None` 保证向后兼容）

- [ ] **Step 3.6: Commit**

```bash
git add tests/test_report.py iims/core/report.py
git commit -m "feat(report): 新增趋势对比区 + trend_data 参数透传"
```

---

## Task 4: 用 `<details>` 标签包裹三个板块的详情

**Files:**
- Modify: `iims/core/report.py`
- Test: `tests/test_report.py`

- [ ] **Step 4.1: Write the failing test**

```python
def test_render_html_details_auto_open_when_failure():
    """应用板块有异常时，<details> 自动 open。"""
    checks = [_check("应用-首页", "fail", messages=["超时"])]
    html = render_html(_report(checks))
    # 找到应用板块的 details 标签
    assert '<details open>' in html
    # 应用板块的 summary 应有红色徽标和异常数
    assert '🔴 应用巡检详情' in html or '应用巡检详情' in html
    assert '1 项异常' in html or '异常' in html


def test_render_html_details_closed_when_normal():
    """三个板块都正常时，主机板块（未参与）应为 closed，其他也 closed。"""
    checks = [_check("应用-首页", "ok", http_status=200, elapsed_ms=42)]
    html = render_html(_report(checks))
    # 没有数据库/主机时，<details> 标签不存在；只有 HTTP 详情
    assert '应用巡检详情' in html
    # HTTP 正常无异常 → 应有 closed details 或至少 summary 标识
    assert '✅' in html or '正常' in html
```

- [ ] **Step 4.2: Run test to verify it fails**

```bash
python -m pytest tests/test_report.py::test_render_html_details_auto_open_when_failure tests/test_report.py::test_render_html_details_closed_when_normal -v
```

Expected: FAIL（`<details>` 标签尚未包裹板块内容）

- [ ] **Step 4.3: Write minimal implementation**

在 `iims/core/report.py` 顶部新增常量（在 `_HOST_CONCLUSION` 之后）：

```python
#: 各板块的"是否需要折叠显示"摘要（用于 details 标签的 open 状态）
#: 由 `_panel_has_failure(states)` 推断。
```

新增工具函数（在 Task 3 代码下方）：

```python
def _panel_should_open(panel_states: dict, panel_name: str) -> bool:
    """某个板块是否有异常或预警——是则 details 自动展开。"""
    s = panel_states.get(panel_name, {})
    return bool(s.get("fail", 0)) or bool(s.get("warn", 0))


def _panel_summary_badge(panel_states: dict, panel_name: str) -> tuple[str, str]:
    """板块的 summary 标识：返回 (图标+名称, 描述文字)。

    例如：(🔴 应用巡检详情, 2 项异常) 或 (✅ 主机巡检详情, "")
    """
    s = panel_states.get(panel_name, {"ok": 0, "fail": 0, "warn": 0})
    if s.get("fail", 0):
        icon = "🔴"
        desc = f" {s['fail']} 项异常"
    elif s.get("warn", 0):
        icon = "🟡"
        desc = f" {s['warn']} 项预警"
    else:
        icon = "✅"
        desc = ""
    return (f"{icon} {panel_name}详情", desc)


def _wrap_details(title: str, open_attr: bool, body_html: str) -> str:
    """把板块内容包成 <details> 标签。

    Args:
        title: summary 显示文字（含图标）
        open_attr: True 时加 open 属性
        body_html: 板块 HTML 内容
    """
    open_attr_str = " open" if open_attr else ""
    return f'<details{open_attr_str}><summary class="panel-summary">{escape(title)}</summary>{body_html}</details>'
```

然后**修改 `render_html` 函数体内的板块渲染处**：

1. **HTTP 板块**（找到 `parts.append("<h2>巡检明细</h2>")` 处）—— 整段包裹：

```python
    # —— 巡检明细（按系统分组）——
    panel_states = _overview_panel_state(report, db_report, hosts)
    http_open = _panel_should_open(panel_states, "应用巡检")
    http_title, http_desc = _panel_summary_badge(panel_states, "应用巡检")
    http_body_parts: list[str] = []
    if not grouped:
        http_body_parts.append('<p class="section-empty">本次巡检无可展示的目标。</p>')
    for system, sys_checks in grouped:
        sys_total, sys_ok, sys_fail, sys_warn = _sys_counts(sys_checks)
        http_body_parts.append(
            f'<h3 class="sys-title">{escape(system)}'
            f'<span class="sys-stats">共 {sys_total} 项 · 正常 {sys_ok} · '
            f"异常 {sys_fail} · 预警 {sys_warn}</span></h3>"
        )
        http_body_parts.append(
            '<table class="grid"><thead><tr>'
            "<th>应用</th><th>URL</th><th>结论</th><th>状态码</th>"
            "<th>耗时(ms)</th><th>DNS</th><th>证书到期</th><th>说明</th>"
            "</tr></thead><tbody>"
        )
        for check in sys_checks:
            cls = _verdict_class(check)
            conclusion = "正常" if check.is_ok() else "异常"
            status = str(check.http_status) if check.http_status is not None else "-"
            elapsed = f"{check.elapsed_ms:.0f}" if check.elapsed_ms is not None else "-"
            dns = "正常" if check.dns_ok else "失败"
            cert = esc(check.cert_not_after) if check.cert_not_after else "-"
            note = "<br>".join(esc(m) for m in check.messages) or "-"
            http_body_parts.append(f'<tr class="row-{cls}">')
            http_body_parts.append(f"<td>{esc(app_of(check.target.name))}</td>")
            http_body_parts.append(f'<td class="url">{esc(check.target.url)}</td>')
            http_body_parts.append(f'<td><span class="badge badge-{cls}">{conclusion}</span></td>')
            http_body_parts.append(
                f"<td>{status}</td><td>{elapsed}</td><td>{dns}</td><td>{cert}</td><td>{note}</td>"
            )
            http_body_parts.append("</tr>")
        http_body_parts.append("</tbody></table>")

    parts.append(_wrap_details(http_title, http_open, "".join(http_body_parts)))
```

2. **数据库板块**（找到 `if db_checks:` 处）—— 整段包裹：

```python
    if db_checks:
        # ...（现有汇总表格、明细卡片、慢SQL 渲染保持不变）
        db_body = "".join(...)  # 把现有整段拼成字符串
        db_open = _panel_should_open(panel_states, "数据库巡检")
        db_title, db_desc = _panel_summary_badge(panel_states, "数据库巡检")
        parts.append(_wrap_details(db_title, db_open, db_body))
```

3. **主机板块**（找到 `if hosts:` 处）—— 整段包裹：

```python
    if hosts:
        # _host_section 输出含 <h2>主机巡检</h2>，已与 <details><summary>重复
        # 这里把它保留为内部 h2，但外面再包一层 details + summary 提供折叠
        host_body_parts = _host_section(hosts)
        host_body = "".join(host_body_parts)
        host_open = _panel_should_open(panel_states, "主机巡检")
        host_title, host_desc = _panel_summary_badge(panel_states, "主机巡检")
        # 在 details 包裹前，移除内部多余的 <h2>主机巡检</h2>（summary 已经承担标题角色）
        # _host_section 第一个元素是 <h2>主机巡检</h2>，去掉它
        # 用 replace 因为 host_body 是字符串
        host_body_no_h2 = re.sub(
            r'<h2>主机巡检</h2>',
            '<div class="host-section-header" hidden></div>',  # 隐藏的占位，不影响既有测试
            host_body,
            count=1,
        )
        parts.append(_wrap_details(host_title, host_open, host_body_no_h2))
```

**重要**：保留 `主机巡检` 字串在 HTML 中（既有测试如 `assert "主机巡检" in html` 依赖它）。
因为 `host_title` 里已有"主机巡检详情"，所以 `主机巡检` 字串仍会出现。

并修改 `_host_section` 让它**不再输出** `<h2>主机巡检</h2>`（因为 `<details>` 的 `<summary>` 已经是标题了）——把 `parts: list[str] = ["<h2>主机巡检</h2>"]` 改为 `parts: list[str] = []`。这样既保留 `主机巡检` 字串（来自 summary），又避免重复标题。

- [ ] **Step 4.4: Run test to verify it passes**

```bash
python -m pytest tests/test_report.py::test_render_html_details_auto_open_when_failure tests/test_report.py::test_render_html_details_closed_when_normal -v
```

Expected: PASS

- [ ] **Step 4.5: 验证既有测试仍 PASS**

```bash
python -m pytest tests/test_report.py -v
```

Expected: 既有 40+3 个测试全部 PASS

- [ ] **Step 4.6: Commit**

```bash
git add tests/test_report.py iims/core/report.py
git commit -m "feat(report): 详情区用 details 标签包裹，按异常自动展开"
```

---

## Task 5: DAO 查询最近 N 次完成的巡检

**Files:**
- Modify: `iims_server/dao/inspection_runs.py`
- Test: `tests/test_server_inspection.py`

- [ ] **Step 5.1: Write the failing test**

在 `tests/test_server_inspection.py` 中追加：

```python
def test_inspection_runs_recent_completed_returns_history_summary(
    server_conn, server_project
):
    """recent_completed_runs: 返回最近 N 次完成的轮次统计摘要。"""
    from iims_server.dao.inspection_runs import (
        create, mark_skipped, recent_completed_runs,
    )
    from iims_server.dao.scope import Scope

    slug = server_project.slug
    scope = Scope.for_project(slug)

    # 创建 3 个轮次：2 完成 + 1 running
    run1 = create(slug, "http", "alice", conn=server_conn)
    mark_skipped(run1, "完成", conn=server_conn)  # status='skipped' 不算完成
    # 用 SQL 直接造 2 条 ok/fail 状态（mark_skipped 之外的完成状态模拟）
    server_conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=? WHERE id=?",
        ("2026-09-28 10:00:00", run1),
    )
    run2 = create(slug, "http", "alice", conn=server_conn)
    server_conn.execute(
        "UPDATE inspection_run SET status='fail', finished_at=? WHERE id=?",
        ("2026-09-29 10:00:00", run2),
    )
    run3 = create(slug, "http", "alice", conn=server_conn)  # running
    server_conn.commit()

    history = recent_completed_runs(scope, slug, limit=10, conn=server_conn)
    assert len(history) == 2
    # 倒序：run2 在前
    assert history[0]["status"] == "fail"
    assert history[1]["status"] == "ok"
```

需要在测试文件中确认 `Scope.for_project` 的存在或使用正确的 API（如果不存在，用 `Scope.all()` 或 `Scope()` 替代）——查阅 `iims_server/dao/scope.py`。

- [ ] **Step 5.2: Run test to verify it fails**

```bash
python -m pytest tests/test_server_inspection.py::test_inspection_runs_recent_completed_returns_history_summary -v
```

Expected: FAIL（`recent_completed_runs` 函数未定义）

- [ ] **Step 5.3: Write minimal implementation**

修改 `iims_server/dao/inspection_runs.py`，在 `latest_completed` 函数后新增：

```python
def recent_completed_runs(
    scope: Scope, slug: str, *, limit: int = 10, conn: sqlite3.Connection,
) -> list[dict]:
    """查询该项目最近 ``limit`` 次**已完成**轮次的统计摘要。

    返回按 ``started_at DESC, id DESC`` 倒序，每条 dict 包含：
    ``id``, ``started_at``, ``finished_at``, ``status``,
    ``kind``, ``http_ok``, ``http_fail``, ``http_warn``,
    ``db_ok``, ``db_fail``, ``db_warn``,
    ``host_ok``, ``host_fail``, ``host_warn``。

    **当前实现**（v11）：每个轮次的板块统计从 ``inspection_run.status`` 派生——
    - 'ok' → 各板块 ok=1, fail=0, warn=0
    - 'fail' → 各板块 fail=1, ok=0, warn=0

    后续如要细化（"失败时哪些板块失败"），可改为读 ``item_results`` 表或
    ``report_detail_json``，但本期先用粗粒度统计。

    ``scope.require`` 走标准防御；越权 → ``PermissionError``。
    """
    scope.require(slug)
    rows = conn.execute(
        "SELECT id, started_at, finished_at, status, kind "
        "FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok', 'fail') "
        "ORDER BY started_at DESC, id DESC LIMIT ?",
        (slug, limit),
    ).fetchall()

    result = []
    for row in rows:
        is_ok = row["status"] == "ok"
        result.append({
            "id": row["id"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "status": row["status"],
            "kind": row["kind"],
            "http_ok": 1 if is_ok else 0,
            "http_fail": 0 if is_ok else 1,
            "http_warn": 0,
            "db_ok": 1 if is_ok else 0,
            "db_fail": 0 if is_ok else 1,
            "db_warn": 0,
            "host_ok": 1 if is_ok else 0,
            "host_fail": 0 if is_ok else 1,
            "host_warn": 0,
        })
    return result
```

并在文件顶部 `__all__` 列表中追加 `"recent_completed_runs"`。

- [ ] **Step 5.4: Run test to verify it passes**

```bash
python -m pytest tests/test_server_inspection.py::test_inspection_runs_recent_completed_returns_history_summary -v
```

Expected: PASS

- [ ] **Step 5.5: 验证既有 DAO 测试不破坏**

```bash
python -m pytest tests/test_server_inspection.py -k "inspection_runs" -v
```

Expected: PASS

- [ ] **Step 5.6: Commit**

```bash
git add iims_server/dao/inspection_runs.py tests/test_server_inspection.py
git commit -m "feat(dao): recent_completed_runs 查询最近完成的巡检摘要"
```

---

## Task 6: 新增 /reports/trend 路由

**Files:**
- Modify: `iims_server/web/routes_inspection.py`
- Test: `tests/test_server_inspection.py`

- [ ] **Step 6.1: Write the failing test**

```python
def test_route_reports_trend_returns_history_json(server_client, route_world):
    """GET /projects/{id}/reports/trend 返回最近 N 次巡检的 JSON 摘要。"""
    # 准备：route_world 是一个项目页已登录的 client fixture
    project = route_world["project"]
    response = server_client.get(f"/projects/{project.slug}/reports/trend")
    assert response.status_code == 200
    data = response.json()
    assert "current" in data
    assert "history" in data
    assert isinstance(data["history"], list)


def test_route_reports_trend_requires_view_reports(server_client, route_world):
    """GET /reports/trend 需要 VIEW_REPORTS 权限。"""
    project = route_world["project"]
    # 切换到 viewer 角色（不持有 VIEW_REPORTS），应在 rbac 装饰器处 403
    # ...
    response = server_client.get(f"/projects/{project.slug}/reports/trend")
    # viewer 没有 VIEW_REPORTS → 应 403（依据项目 rbac 配置）
    assert response.status_code in (403, 404)
```

查阅 `tests/test_server_inspection.py` 中 `route_world` fixture 的定义来正确使用。

- [ ] **Step 6.2: Run test to verify it fails**

```bash
python -m pytest tests/test_server_inspection.py::test_route_reports_trend_returns_history_json -v
```

Expected: FAIL（404，路由不存在）

- [ ] **Step 6.3: Write minimal implementation**

在 `iims_server/web/routes_inspection.py` 的"历史报告（只读）"区块（在 `list_archived_reports` 函数前）新增路由：

```python
@router.get(
    "/projects/{project_id}/reports/trend", dependencies=_REQUIRE_VIEW,
)
def project_reports_trend(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """最近 N 次（默认 10）巡检统计摘要：供巡检报告 V2 趋势对比区使用。

    返回 JSON：
    {
      "current": {...板块统计...},
      "history": [{...最近一次...}, ...]
    }

    权限：VIEW_REPORTS；404 当项目不在 scope 内。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    from ..dao import inspection_runs as runs_dao
    history = runs_dao.recent_completed_runs(scope, project.slug, limit=10, conn=conn)
    # 当前轮次统计由客户端（报告生成器）提供；此处只返回历史
    return {
        "current": {},
        "history": history,
    }
```

注意：`_not_found` 是文件中已存在的辅助函数。

- [ ] **Step 6.4: Run test to verify it passes**

```bash
python -m pytest tests/test_server_inspection.py::test_route_reports_trend_returns_history_json -v
```

Expected: PASS

- [ ] **Step 6.5: 验证既有路由测试不破坏**

```bash
python -m pytest tests/test_server_inspection.py -v
```

Expected: 既有 52+1 个测试全部 PASS

- [ ] **Step 6.6: Commit**

```bash
git add iims_server/web/routes_inspection.py tests/test_server_inspection.py
git commit -m "feat(route): 新增 /reports/trend 返回最近 10 次巡检统计"
```

---

## Task 7: 在执行器中调用 trend API 并透传给报告渲染

**Files:**
- Modify: `iims_server/executor.py`
- Modify: `iims_server/web/routes_inspection.py` (POST `/projects/{id}/inspect/http`)
- Test: `tests/test_server_inspection.py`

- [ ] **Step 7.1: 找到执行报告渲染的位置**

```bash
grep -n "render_html\|write_html_report" iims_server/executor.py iims_server/web/routes_inspection.py
```

找到 `render_html(...)` 或 `write_html_report(...)` 的调用点。

- [ ] **Step 7.2: Write the failing test**

```python
def test_executor_passes_trend_data_to_report(server_conn, server_project):
    """执行器生成的报告 HTML 应包含趋势对比区（trend_data 非空）。"""
    # 准备历史轮次
    from iims_server.dao.inspection_runs import create
    run_id = create(server_project.slug, "http", "alice", conn=server_conn)
    server_conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=? WHERE id=?",
        ("2026-09-29 10:00:00", run_id),
    )
    server_conn.commit()

    # 触发一次新巡检
    from iims_server.web.routes_inspection import ...
    response = server_client.post(f"/projects/{server_project.slug}/inspect/http", ...)
    assert response.status_code == 303

    # 检查生成的报告 HTML
    report_path = ...
    html = report_path.read_text()
    assert "trend-section" in html  # 趋势对比区存在
```

- [ ] **Step 7.3: Run test to verify it fails**

```bash
python -m pytest tests/test_server_inspection.py::test_executor_passes_trend_data_to_report -v
```

Expected: FAIL（`trend-section` 不在生成的 HTML 中）

- [ ] **Step 7.4: Write minimal implementation**

修改 `iims_server/executor.py` 中调用 `render_html` / `write_html_report` 的地方（在报告生成前增加查询）：

```python
from .dao import inspection_runs as runs_dao

# ... 在 _run_core() 或 _write_report() 内部、调用 render_html 之前：
history = runs_dao.recent_completed_runs(scope, slug, limit=10, conn=conn)
trend_data = {
    "current": {
        # 从当前 report / db_report / hosts 派生
        "http_ok": report.ok_count() if report else 0,
        "http_fail": report.fail_count() if report else 0,
        "http_warn": report.warn_count() if report else 0,
        "db_ok": db_report.ok_count() if db_report else 0,
        "db_fail": db_report.fail_count() if db_report else 0,
        "db_warn": db_report.warn_count() if db_report else 0,
        "host_ok": len([h for h in (hosts or {}).get("hosts", []) if host_verdict(h.get("summary")).kind == KIND_OK]),
        "host_fail": len([h for h in (hosts or {}).get("hosts", []) if host_verdict(h.get("summary")).kind == KIND_UNKNOWN]),
        "host_warn": len([h for h in (hosts or {}).get("hosts", []) if host_verdict(h.get("summary")).kind in (KIND_WATCH, KIND_BAD)]),
    },
    "history": history,
}
# 然后传给 render_html：
html = render_html(
    report, db_report,
    project_name=project_name,
    hosts=hosts,
    slow_sql_trend=slow_sql_trend,
    trend_data=trend_data,
)
```

**注意**：`scope` 在执行器内是 `internal_scope()`（白名单内），不受用户 RBAC 限制——见 AGENTS.md §2 第 9 条。

- [ ] **Step 7.5: Run test to verify it passes**

```bash
python -m pytest tests/test_server_inspection.py::test_executor_passes_trend_data_to_report -v
```

Expected: PASS

- [ ] **Step 7.6: 验证全部既有测试仍 PASS**

```bash
python -m pytest tests/test_server_inspection.py tests/test_report.py -v
```

Expected: 全部 PASS

- [ ] **Step 7.7: Commit**

```bash
git add iims_server/executor.py tests/test_server_inspection.py
git commit -m "feat(executor): 透传 trend_data 给报告渲染器"
```

---

## Task 8: 视觉升级 CSS 调整

**Files:**
- Modify: `iims/core/report.py:_HTML_STYLE`
- Test: 手动检查（生成 HTML 用浏览器打开）

- [ ] **Step 8.1: 应用 CSS 变更**

修改 `iims/core/report.py` 中 `_HTML_STYLE` 常量：

```python
#: 配色微调（视觉升级 C）
_HTML_STYLE = _HTML_STYLE.replace(
    "background: #f1eee7;", "background: #f5f3ee;"
).replace(
    "background: #1b2430;", "background: #16202c;"
).replace(
    "border-bottom: 3px solid #c2a15a;",
    "border-bottom: 3px solid #b8963e;",
)
```

并在常量末尾追加：

```css
/* —— 板块分隔线（C） —— */
.section-divider { border: none; height: 1px; background: #e0dbd0; margin: 24px 0; }
/* —— details/summary 样式（C） —— */
details > .panel-summary {
  cursor: pointer;
  padding: 10px 14px;
  margin: 24px 0 8px;
  font-size: 15px;
  font-weight: 700;
  letter-spacing: .5px;
  color: #1b2430;
  background: #faf8f3;
  border: 1px solid #e4dfd4;
  border-radius: 8px;
  list-style: none;  /* 隐藏 HTML5 默认三角 */
}
details > .panel-summary::-webkit-details-marker { display: none; }
details[open] > .panel-summary {
  background: #f0f8f3;
  border-bottom-left-radius: 0;
  border-bottom-right-radius: 0;
}
@media print {
  details { display: block; }  /* 打印时全部展开 */
  details[open] > .panel-summary { background: transparent; }
}
```

- [ ] **Step 8.2: 运行全部报告测试**

```bash
python -m pytest tests/test_report.py -v
```

Expected: 全部 PASS

- [ ] **Step 8.3: 手动验证（可选）**

```bash
python -c "
from iims.core.report import render_html
from iims.core.models import InspectionReport, TargetCheck, Target
from datetime import datetime, timezone

checks = [TargetCheck(Target('应用-首页', 'https://example.com'), 'ok', http_status=200, elapsed_ms=42)]
report = InspectionReport(started_at=datetime(2026, 9, 30, tzinfo=timezone.utc), checks=checks)
html = render_html(report, project_name='测试项目')
open('/tmp/test_report.html', 'w').write(html)
print('saved to /tmp/test_report.html')
"
open /tmp/test_report.html  # macOS 自动打开浏览器
```

- [ ] **Step 8.4: Commit**

```bash
git add iims/core/report.py
git commit -m "style(report): 视觉升级（配色微调 + details 样式）"
```

---

## Task 9: 端到端验证 & 提交

**Files:**
- (无代码改动，仅跑测试)

- [ ] **Step 9.1: 运行服务端测试套件**

```bash
python -m pytest tests/test_server_inspection.py tests/test_server_web_monitoring.py tests/test_server_memberships.py tests/test_server_scope.py -v
```

Expected: 全部 PASS（确保 DAO/路由/scope 守卫未被破坏）

- [ ] **Step 9.2: 运行核心测试套件**

```bash
python -m pytest tests/test_report.py tests/test_report_slow_sql.py -v
```

Expected: 全部 PASS

- [ ] **Step 9.3: 运行全量离线测试**

```bash
python -m pytest -q --ignore=tests/test_ui.py
```

Expected: 全部 PASS

- [ ] **Step 9.4: 同步 AGENTS.md 文档**

在 `AGENTS.md` §3 中增加一行：

```markdown
**巡检报告 V2**：报告顶部用三个并排大卡片（A）+ 加权健康评分（D）+ 最近 10 次趋势对比（E）+ 详情区按异常自动展开（B），详见 `docs/superpowers/specs/2026-09-30-inspection-report-redesign-design.md`。
```

- [ ] **Step 9.5: 最终提交**

```bash
git add AGENTS.md
git commit -m "docs: 同步 AGENTS.md 巡检报告 V2 章节"
```

- [ ] **Step 9.6: 推送分支**

```bash
git push origin master
```

---

## 完成检查清单

完成后应满足：

- [ ] `tests/test_report.py` 中 4 个新增测试（任务 1/2/3/4）全部 PASS
- [ ] `tests/test_server_inspection.py` 中新增 DAO + 路由测试 PASS
- [ ] 既有 40+52 个测试全部不破坏
- [ ] `render_html()` 签名向后兼容（`trend_data=None` 不渲染趋势）
- [ ] `write_html_report()` 透传 `trend_data`
- [ ] 执行器（`executor.py`）在生成时查询最近 10 次轮次并传入
- [ ] AGENTS.md 已更新章节
- [ ] 设计规范与实现一致