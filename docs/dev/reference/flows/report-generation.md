# 报告生成流程

> 代码参考文档 · 依据 `reporter` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

# 巡检报告生成与预览分享流程

## 触发入口

报告生成由 `iims_server/web/routes_monitoring_reports.py` 中的路由统一触发，共四条路由：

| 路由 | 用途 | 输出格式 |
|---|---|---|
| `export_report` | 导出日常巡检 HTML 报告 | 自包含 HTML 文件 |
| `preview_monitoring_report` | 在管理端预览日常巡检报告 | HTML 页面 |
| `export_weekly_report` | 导出周巡检报告 | xlsx 字节流 |
| `preview_weekly_report` | 在管理端预览周巡检报告 | HTML 页面（近似预览） |

此外，慢 SQL 专项报告由 `iims_server/reporter/slow_sql_special.py` 的 `render_special_report` 函数装配，调用方负责取数、鉴权与设置响应头。

日常巡检报告的装配入口在 `iims_server/core/report.py`；周报的装配入口在 `iims_server/weekly_report.py`，负责窗口计算、取数口径与四张表的数据组装。`reporter/` 包的既有边界是**纯渲染**——只吃 plain list 或 `WeeklyReport` 结构，自身不碰 DB。

## 时序步骤

1. **路由接收请求**：`routes_monitoring_reports.py` 中的 `export_report` / `export_weekly_report` 等路由函数接收 HTTP 请求，解析参数后调用装配层。

2. **装配层取数**：
   - 日常巡检：`iims_server/core/report.py` 从 DAO 取主机列表与指标数据，组装为 plain list。
   - 周报：`iims_server/weekly_report.py` 按"上一个完整自然周"（周一 00:00 → 下周一 00:00，左闭右开）计算窗口，从 DAO 取数，组装 `WeeklyReport` 结构。所有时间文本走 `models.now_text()`（本地时区、秒精度、带偏移），窗口比较沿用字符串比较口径。

3. **HTML 报告渲染**（日常巡检）：
   - `iims_server/reporter/html_report.py` 的 `generate_monitoring_report` 函数接收 plain list，依次调用：
     - `_generate_asset_overview`：生成主机资产概览 HTML。
     - `_generate_host_details`：生成主机详细指标 HTML，内部对每台主机调用 `_metric_row` 生成单个指标行，调用 `_usage_class` 决定样式类（与 `host_verdict` 对该指标的定级一致）。
     - `_generate_partition_alerts`：生成异常分区告警 HTML。
   - 最终输出自包含 HTML（CSS 内联，零外部资源，零 JS 依赖），适配桌面和移动端浏览器。

4. **慢 SQL 专项报告渲染**：
   - `iims_server/reporter/slow_sql_special.py` 的 `render_special_report` 函数装配自包含 HTML，内部调用：
     - `_table_rows`：生成表格行。
     - `_day_bars`：按天分布的柱状图，日期键由 `_day_of` 计算（优先归档时刻，回退最近一次执行时刻）。
     - `_tag_badges`：把归因标签渲染成徽标；证据不足用中性色，其余按严重度着色。
     - `_attribution_bars`：归因分布图。
     - `_stat_grid`：按实例 / 库 / SQL 类型三个维度给模板数分布。
     - `_suggestion_blocks`：每条 TopN 给"证据 → 归因 → 可执行建议"；规则化建议，非 AI 生成。
   - 数值格式化由 `_text`（None/0 均展示为"-"，不拿 0 冒充真实值）、`_number`、`_int`、`_millis` 处理；严重度着色由 `_tier_class` 决定。

5. **周报 xlsx 渲染**：
   - `iims_server/reporter/xlsx_weekly.py` 的 `render_weekly_workbook` 函数接收 `WeeklyReport` 结构，吐 xlsx bytes。内部依次调用：
     - `_fill_summary`：填写"报告摘要"——副标题、资产总览、异常汇总、总体结论。
     - `_fill_details`：填写"巡检详情"——一行一台，列序与模板一致（A..P，16 列）；0 台时给一行说明。
     - `_fill_risks`：填写"风险预判与建议"——A 序号 / B 风险项 / C 描述 / D 建议 / E 优先级。
     - `_fill_followups`：填写"本周处置跟踪"——**只**填主机/IP 与处置事项，其余留空给人填。
   - 单元格写入由 `_put` 处理（`None` 一律写成空串，避免 Excel 出现 "None"）；多行文本由 `_detail_text` 在单元格内用换行展示；数值格式化由 `_number_text`、`_percent_text` 处理；负载三档由 `_load_text` 拼成 `0.64/0.97/0.96`（两位小数），任一缺失给"未采集"。
   - 样板行铺排由 `_fit_rows` 处理（`count` 必须 ≥1；空表由调用方给一行说明文字）。

6. **周报预览渲染**：
   - `iims_server/reporter/xlsx_preview.py` 的 `workbook_to_sheets` 函数把 xlsx 字节转成 `[{"name", "columns", "rows", "truncated"}]` 结构，交给 Jinja 模板 `report_preview.html` 渲染。
   - 列宽百分比由 `_column_widths` 计算（按该表总宽归一化；拿不到宽度则均分）。
   - 单元格填充由 `_filled_cells` 处理。
   - 预览页只还原结构（合并区、表头、列宽比例、空行），**不还原**颜色 / 数字格式 / 换行，页面如实写明"近似预览"（`report_preview.html` 的 `note`）。

7. **响应返回**：路由函数将渲染结果（HTML 文件 / xlsx 字节流 / 预览 HTML 页面）设为 HTTP 响应，返回给客户端。

## 关键判定

- **自包含性**：所有 HTML 报告（日常巡检、慢 SQL 专项）均内联 CSS，零外部资源、零 JS 依赖，确保脱离服务端后可单独打开或转发（飞书、微信、邮件附件）。
- **模板来源**：周报 xlsx 模板是 `scripts/make_weekly_template.py` 由 `docs/req/零售终端平台巡检报告模板.xlsx` 清理出来的派生版，每张动态表只留一行空样式样板行，随包分发。
- **openpyxl 延迟 import**：`xlsx_preview.py` 与 `xlsx_weekly.py` 均采用延迟到函数内 import openpyxl 的口径，避免模块加载时的硬依赖。
- **`_usage_class` 与 `host_verdict` 一致性**：单个使用率指标的样式类必须与 `host_verdict` 对该指标的定级一致，防止视觉与结论矛盾。
- **`_text` 的零值处理**：None 和 0 都按"不可得"展示为"-"，不拿 0 冒充真实值。
- **`_put` 的空值处理**：`None` 一律写成空串，避免 Excel 中出现字面量 "None"。
- **预览精度声明**：预览页只还原结构，不还原颜色/数字格式/换行，页面明确标注"近似预览"。
- **`_fit_rows` 下限**：`count` 必须 ≥1，空表由调用方给一行说明文字，不允许生成空 sheet。

## 失败与回退

- **模板缺失 / 依赖未装**：`xlsx_weekly.py` 定义异常类 `WeeklyReportUnavailable`，在生成周报的前提不满足（模板缺失 / 依赖没装）时抛出，**不返回坏文件**，由路由转 500 + 中文原因。
- **openpyxl 未安装**：由于 openpyxl 延迟到函数内 import，若运行环境未安装该库，调用 `render_weekly_workbook` 或 `workbook_to_sheets` 时会在 import 阶段抛出 `ImportError`，路由层捕获后返回 500。
- **周报详情 0 台主机**：`_fill_details` 在 0 台时给一行说明文字，不生成空表。
- **负载数据缺失**：`_load_text` 在任一档缺失时给"未采集"，不抛异常。
- **列宽信息不可得**：`_column_widths` 在拿不到宽度时回退为均分。
- **`_day_of` 日期键回退**：优先使用归档时刻，若不可得则回退到最近一次执行时刻。
- **`_text` 对 None/0 的降级**：统一展示为"-"，避免在报告中出现误导性数值。

## 相关文件

| 文件 | 职责 |
|---|---|
| `iims_server/reporter/__init__.py` | 模块声明，HTML 报告生成模块入口（6 行） |
| `iims_server/reporter/html_report.py` | 日常巡检 HTML 报告生成器，生成自包含 HTML（439 行） |
| `iims_server/reporter/slow_sql_special.py` | 慢 SQL 专项报告，装配自包含 HTML（435 行） |
| `iims_server/reporter/xlsx_weekly.py` | 周报 xlsx 渲染，纯函数：吃 `WeeklyReport`，吐 bytes（258 行） |
| `iims_server/reporter/xlsx_preview.py` | 周报 xlsx 转预览表格结构，纯函数、不碰 DB（111 行） |
| `iims_server/core/report.py` | 日常巡检报告的装配与落盘，渲染自包含 HTML 报告（唯一报告格式） |
| `iims_server/weekly_report.py` | 周报的装配层：窗口计算、取数口径、四张表数据组装 |
| `iims_server/web/routes_monitoring_reports.py` | 报告路由集中管理：导出/预览/JSON API |
| `iims_server/web/routes_monitoring.py` | 页面处理 |
| `iims_server/web/routes_monitoring_forms.py` | 写操作处理 |
| `scripts/make_weekly_template.py` | 周报模板生成脚本 |
| `docs/req/零售终端平台巡检报告模板.xlsx` | 周报模板源文件 |
| `report_preview.html` | 周报预览 Jinja2 模板 |
