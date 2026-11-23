# 数据库巡检结果改卡片展示 实施计划

- 日期：2026-09-30
- 设计：[docs/superpowers/specs/2026-09-30-db-inspection-cards-design.md](../specs/2026-09-30-db-inspection-cards-design.md)
- 环境：本机虚拟环境是 `.venv311/`（`.venv/` 不存在）

**目标**：`iims/core/report.py` 的「数据库巡检」明细由 7 列表格改为「汇总表 + 每实例一张卡片」，
指标按 `check.metrics` 顺序自动铺排（两列组网格，长值整行），口径与其它分区零改动。

---

### Task 1（RED）：把既有断言改成卡片断言 + 新增卡片用例

**Files**：`tests/test_report.py`

- `test_render_html_db_section`：删掉 7 个明细表头断言与三条 `<td>` 行断言，改为
  「`<section class="db-card db-ok|warn|fail"` 数量 = 实例数」「卡头三段（实例名 / 类型 / 耗时）」
  「`<th>关键指标</th>` 与 `<th>说明</th>` 不再出现」；汇总表断言**原样保留**。
- `test_render_html_db_empty_metrics_and_missing_version` → 卡片 + 「未采集到指标」。
- `test_write_html_report_with_db_section`：`<td>订单库</td>…` → 卡片断言。
- `test_render_html_reports_resource_metric_scope`：`"剩余磁盘 9.0 GB…"` 仍在 html 里（卡片里是
  「标签 + 值」两格，故断言改为分别出现）。
- 新增：`test_render_html_db_card_lists_every_metric`（一个不漏）、
  `test_render_html_db_card_wide_value_takes_own_row`（`class="dm-wide"`）、
  `test_render_html_db_card_three_states`（正常/容量预警/异常徽标）、
  `test_render_html_db_fail_card_lists_messages`。

**验证**：`.venv311/bin/python -m pytest tests/test_report.py -q` → 新断言全部 FAIL（`db-card` 不存在），
且失败原因是"卡片没渲染"而不是笔误。

### Task 2（GREEN）：report.py 渲染卡片

**Files**：`iims/core/report.py`

- 新增常量：`_DB_CARD_WIDE_LABEL = 7` / `_DB_CARD_WIDE_VALUE = 24` /
  `_DB_CONCLUSION = {"ok": "正常", "warn": "容量预警", "fail": "异常"}` / `_DB_EMPTY = '<span class="dm-empty">未采集到指标</span>'`。
- 新增 `_db_cell_wide(label, value)` / `_db_card_rows(metrics)` / `_db_card(check)`。
- 分区明细渲染：`<table class="grid">…</table>` → `<div class="db-cards">` + 每实例 `_db_card(check)`。
- 删除只服务表格的 `_db_metrics_text`。
- CSS：卡片骨架规则改为 `host-*` 与 `db-*` **并列选择器**；新增 `.db-notes`；窄屏媒体查询加 `.db-metrics`。

**验证**：`tests/test_report.py` 全绿；`tests/test_server_report_merge.py` 全绿（主机卡片零改动）。

### Task 3（回归）：全量用例 + 两条冒烟 + 样例报告

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
QT_QPA_PLATFORM=offscreen .venv311/bin/python scripts/smoke_ui.py
.venv311/bin/python scripts/smoke_server.py
```

另生成一份样例报告（MySQL / Redis / Doris + 超长指标值）人工过目：结论一眼可见、长值不溢出、
窄屏标签值竖排可读。

### Task 4：文档同步

- `docs/2026-09-11-database-metrics-monitoring-design.md` §10：数据库明细 = 卡片（指标网格自动铺排，
  不硬编码指标清单）。
- `AGENTS.md` §4：补一句「数据库卡片按 metrics 自动铺排，不得硬编码指标清单；主机卡片才允许写死
  （有 `COLLECTION_COMMANDS` 做权威清单）」。
