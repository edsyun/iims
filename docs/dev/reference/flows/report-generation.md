# 报告生成流程

> 代码参考文档 · 依据 `reporter` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

- `iims_server/web/routes_monitoring_reports.py` 集中处理报告相关路由与 API。
- 导出与预览触发点：`export_report`、`preview_monitoring_report`、`export_weekly_report`、`preview_weekly_report`。
- 数据支撑 API：`list_assets_api`、`get_asset_api`、`list_metrics_api`、`get_metrics_summary_api`。
- 页面渲染由 `routes_monitoring` 负责，写操作由 `routes_monitoring_forms` 负责。

## 时序步骤

1. **请求路由**：客户端访问 `iims_server/web/routes_monitoring_reports.py` 中的导出或预览路由。
2. **数据装配**：若为周报，调用 `iims_server/weekly_report.py` 进行窗口计算（上一个完整自然周，周一 00:00 → 下周一 00:00，左闭右开）与数据装配；若为日报，调用 `iims_server/core/report.py` 进行渲染与落盘。
3. **HTML 报告生成**：调用 `iims_server/reporter/html_report.py` 中的 `generate_monitoring_report`。
    - 子函数 `_generate_asset_overview` 生成主机资产概览。
    - 子函数 `_generate_host_details` 生成主机详细指标。
    - 子函数 `_generate_partition_alerts` 生成异常分区告警。
    - 子函数 `_metric_row` 生成单个指标行，调用 `_usage_class` 确定样式类（与 `host_verdict` 定级一致）。
4. **慢 SQL 专项报告生成**：调用 `iims_server/reporter/slow_sql_special.py` 中的 `render_special_report`。
    - 调用 `_text`、`_number`、`_int`、`_millis` 处理数值与时间，其中 `_text` 将 None/0 展示为「-」。
    - 调用 `_day_of` 获取日期键（优先归档时刻，回退最近执行时刻）。
    - 调用 `_tag_badges` 渲染归因标签（证据不足用中性色，其余按严重度着色）。
    - 调用 `_suggestion_blocks` 生成「证据 → 归因 → 可执行建议」。
5. **周报 Excel 生成**：调用 `iims_server/reporter/xlsx_weekly.py` 中的 `render_weekly_workbook`。
    - 检查模板存在性，若缺失或依赖未装，抛出 `WeeklyReportUnavailable` 异常。
    - 调用 `_fit_rows` 铺样板行，调用 `_put` 写入单元格（None 写为空串）。
    - 调用 `_fill_summary` 填充报告摘要，调用 `_fill_details` 填充巡检详情（0 台时给一行说明）。
    - 调用 `_fill_risks` 填充风险预判，调用 `_fill_followups` 填写处置跟踪（仅主机/IP 与处置事项）。
6. **周报预览转换**：若为预览，调用 `iims_server/reporter/xlsx_preview.py` 中的 `workbook_to_sheets`。
    - 调用 `_column_widths` 计算列宽百分比（拿不到宽度则均分）。
    - 调用 `_filled_cells` 还原合并区、表头、列宽比例与空行。
    - 返回 `[{"name", "columns", "rows", "truncated"}]` 结构供 `report_preview.html` 渲染。
7. **响应输出**：路由函数设置响应头，返回自包含 HTML 或 xlsx 字节流。

## 关键判定

- **HTML 自包含性**：`iims_server/reporter/html_report.py` 确保 CSS 内联，无需外部资源，适配桌面和移动端。
- **慢 SQL 报告独立性**：`iims_server/reporter/slow_sql_special.py` 生成的 HTML 零 JS 依赖，可脱离服务端直接通过飞书、微信或邮件附件查看。
- **数值展示规则**：`iims_server/reporter/slow_sql_special.py` 中 `_text` 函数将 None 或 0 统一展示为「-」，避免用 0 冒充真实值。
- **周报边界约束**：`iims_server/reporter/xlsx_weekly.py` 严格不碰 DB、不做业务判断，仅负责将 `WeeklyReport` 装配体渲染为 bytes。
- **预览近似性**：`iims_server/reporter/xlsx_preview.py` 仅还原表格结构（合并区、列宽），不还原颜色、数字格式与换行，`report_preview.html` 需注明「近似预览」。
- **周报装配逻辑**：`iims_server/weekly_report.py` 负责窗口口径（字符串比较）与 DAO 取数，逻辑位于应用层而非 reporter 包。
- **模板来源**：周报模板由 `scripts/make_weekly_template.py` 从 `docs/req/零售终端平台巡检报告模板.xlsx` 清理派生，每张动态表仅留一行空样式样板行。

## 失败与回退

- **周报模板缺失或依赖未装**：`iims_server/reporter/xlsx_weekly.py` 抛出 `WeeklyReportUnavailable` 异常，路由层捕获后返回 HTTP 500 及中文原因说明，不返回坏文件。
- **空数据表处理**：`iims_server/reporter/xlsx_weekly.py` 中 `_fit_rows` 要求 `count` ≥1；若数据为空，由调用方提供一行说明文字。
- **单元格空值处理**：`iims_server/reporter/xlsx_weekly.py` 中 `_put` 函数将 `None` 统一写入为空字符串，防止 Excel 显示 "None"。
- **列宽计算回退**：`iims_server/reporter/xlsx_preview.py` 中 `_column_widths` 若无法获取具体列宽，则按总宽均分处理。
- **日期键回退**：`iims_server/reporter/slow_sql_special.py` 中 `_day_of` 优先使用归档时刻，若不可用则回退至最近一次执行时刻。
- **负载文本缺失**：`iims_server/reporter/xlsx_weekly.py` 中 `_load_text` 若任一负载数据缺失，则显示「未采集」。
- **预览页提示**：`report_preview.html` 包含 `note` 字段，明确告知用户当前视图为「近似预览」，非最终 Excel 效果。

## 相关文件

- `iims_server/reporter/__init__.py`：模块说明，标识 HTML 报告生成模块。
- `iims_server/reporter/html_report.py`：主机巡检 HTML 报告生成器，包含 `generate_monitoring_report`、`_generate_asset_overview`、`_generate_host_details`、`_generate_partition_alerts`、`_metric_row`、`_usage_class`。
- `iims_server/reporter/slow_sql_special.py`：慢 SQL 专项报告生成器，包含 `render_special_report`、`_text`、`_number`、`_int`、`_millis`、`_day_of`、`_tier_class`、`_table_rows`、`_day_bars`、`_tag_badges`、`_attribution_bars`、`_stat_grid`、`_suggestion_blocks`。
- `iims_server/reporter/xlsx_preview.py`：周报预览转换模块，包含 `_column_widths`、`_filled_cells`、`workbook_to_sheets`。
- `iims_server/reporter/xlsx_weekly.py`：周巡检报告渲染模块，包含 `WeeklyReportUnavailable`、`_fit_rows`、`_put`、`_detail_text`、`_number_text`、`render_weekly_workbook`、`_fill_summary`、`_fill_details`、`_percent_text`、`_load_text`、`_fill_risks`、`_fill_followups`。
- `iims_server/core/report.py`：巡检报告渲染与落盘模块，生成唯一报告格式。
- `iims_server/weekly_report.py`：周巡检报告装配模块，负责窗口计算与数据装配。
- `iims_server/web/routes_monitoring_reports.py`：报告路由与 API 集中处理文件，包含 `export_report`、`preview_monitoring_report`、`export_weekly_report`、`preview_weekly_report` 及资产/指标相关 API。
- `scripts/make_weekly_template.py`：生成周报 Excel 模板的脚本。
- `docs/req/零售终端平台巡检报告模板.xlsx`：原始周报模板文件。
- `report_preview.html`：包含 `note` 字段的预览页面模板。
