# reporter — 报表渲染

> 代码参考文档 · 依据 `reporter` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/reporter` 模块负责生成多种格式的运维巡检报告，包括 HTML 日报、HTML 慢 SQL 专项报告以及 Excel 周报。核心目标是生成自包含的 HTML 产物（内联 CSS，无外部资源依赖）和可分发的 Excel 文件，确保报告能脱离服务端单独打开或转发。

## 关键文件（机械抽取）

`iims_server/reporter` 共 5 个文件、1236 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/reporter/__init__.py` | 6 | iims_server/reporter/__init__.py — HTML 报告生成模块。 |
| `iims_server/reporter/html_report.py` | 439 | iims_server/reporter/html_report.py — 主机巡检 HTML 报告生成器。  |
| `iims_server/reporter/slow_sql_special.py` | 435 | 慢 SQL 专项报告：把 `slow_sql_history` 的汇总行装配成**自包含** HTML。  |
| `iims_server/reporter/xlsx_preview.py` | 111 | 把周报 xlsx 转成可交给 Jinja 的**预览表格结构**（纯函数、不碰 DB）。  |
| `iims_server/reporter/xlsx_weekly.py` | 245 | 周巡检报告的 **xlsx 渲染**（纯函数：吃 `WeeklyReport`，吐 bytes）。  |


## 对外接口

以下函数/类被其他包（如 `web`、`(root)`）直接调用：

1. `generate_monitoring_report` (`html_report.py`)：生成主机巡检 HTML 报告。
2. `render_special_report` (`slow_sql_special.py`)：装配慢 SQL 专项自包含 HTML。
3. `workbook_to_sheets` (`xlsx_preview.py`)：将 xlsx 字节转换为预览表格结构列表。
4. `render_weekly_workbook` (`xlsx_weekly.py`)：将装配好的 `WeeklyReport` 渲染为 xlsx 字节。
5. `WeeklyReportUnavailable` (`xlsx_weekly.py`)：异常类，当周报生成前提不满足时抛出，由路由处理为 500 错误。

## 关键约束

1. **自包含性**：`html_report.py` 和 `slow_sql_special.py` 生成的 HTML 必须内联所有 CSS，零 JS 依赖，确保在飞书、微信或邮件附件中直接打开时样式正常。
2. **数据真实性展示**：`slow_sql_special.py` 中的 `_text` 函数规定，None 或 0 值必须展示为「-」，严禁用 0 冒充真实数据。
3. **Excel 预览局限性**：`xlsx_preview.py` 仅还原合并区、表头、列宽比例和空行结构，不还原颜色、数字格式或换行；预览页需如实标注「近似预览」。
4. **周报生成前提**：`xlsx_weekly.py` 依赖 `scripts/make_weekly_template.py` 清理出的模板文件；若模板缺失或依赖未安装，必须抛出 `WeeklyReportUnavailable` 异常，不得返回损坏文件。
5. **空数据处理**：`xlsx_weekly.py` 中 `_put` 函数将 None 统一写入空字符串，避免 Excel 显示 "None" 文本；`_fit_rows` 要求 count ≥ 1，空表由调用方提供一行说明文字。
6. **负载显示规则**：`_load_text` 函数将三档负载格式化为两位小数（如 `0.64/0.97/0.96`），任一缺失则显示「未采集」。

## 依赖关系

- **直接依赖**：`reporter` 包依赖 `core` 包。
- **被依赖方**：`reporter` 被 `(root)` 和 `web` 包调用。
- **内部模块依赖**：
    - `html_report.py` 与 `core/report.py` 共享逻辑但不共享 markup。
    - `slow_sql_special.py` 与 `core/slow_sql_view.py` 共享逻辑但不共享 markup。
    - `xlsx_weekly.py` 的模板由 `scripts/make_weekly_template.py` 生成，源文件为 `docs/req/零售终端平台巡检报告模板.xlsx`。

## 改动指引

1. **修改 HTML 报告结构**：若需调整主机巡检或慢 SQL 报告的 DOM 结构，请修改 `html_report.py` 或 `slow_sql_special.py` 中的对应 `_generate_*` 或装配函数。注意保持 CSS 内联，避免引入外部资源链接。
2. **调整周报模板**：若需变更周报列序或内容，必须同步更新 `scripts/make_weekly_template.py` 以生成新的模板文件，并确保 `xlsx_weekly.py` 中的 `_fill_*` 函数与新模板列序（A..P，16 列）保持一致。
3. **处理预览差异**：若需改进 Excel 预览效果，请注意 `xlsx_preview.py` 无法还原 Excel 原生格式（颜色、换行）。如需更精确的预览，需考虑在 `report_preview.html` 中增加更详细的 `note` 说明或采用其他渲染方案。
4. **异常处理**：任何导致周报无法生成的情况（如模板缺失），必须通过抛出 `WeeklyReportUnavailable` 异常来传递错误，由上层路由统一处理为 HTTP 500 响应及中文错误信息。

