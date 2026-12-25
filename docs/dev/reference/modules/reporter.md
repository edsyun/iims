# reporter — 报表渲染

> 代码参考文档 · 依据 `reporter` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`reporter` 是 IIMS 的**报告渲染层**，负责将已装配好的业务数据转换为可交付的自包含文件产物，覆盖三种输出格式：

| 产物 | 入口模块 | 用途 |
|------|----------|------|
| 主机巡检 HTML 报告 | `html_report.py` | 桌面 + 移动端浏览器直接打开，CSS 内联、零外部资源 |
| 慢 SQL 专项 HTML 报告 | `slow_sql_special.py` | 可脱离服务端单独转发（飞书、微信、邮件附件），内联 CSS、零 JS 依赖 |
| 周巡检 xlsx 报告 | `xlsx_weekly.py` | 按模板渲染周报工作簿 |
| xlsx 预览结构 | `xlsx_preview.py` | 将 xlsx 字节转为 Jinja 可渲染的表格结构，供管理端在线预览（近似预览，不还原颜色/数字格式/换行） |

所有模块均为**纯函数**设计——不碰数据库、不做业务判断，取数与鉴权由调用方（`core` 层及路由层）负责。

## 关键文件（机械抽取）

`iims_server/reporter` 共 5 个文件、1249 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/reporter/__init__.py` | 6 | iims_server/reporter/__init__.py — HTML 报告生成模块。 |
| `iims_server/reporter/html_report.py` | 439 | iims_server/reporter/html_report.py — 主机巡检 HTML 报告生成器。  |
| `iims_server/reporter/slow_sql_special.py` | 435 | 慢 SQL 专项报告：把 `slow_sql_history` 的汇总行装配成**自包含** HTML。  |
| `iims_server/reporter/xlsx_preview.py` | 111 | 把周报 xlsx 转成可交给 Jinja 的**预览表格结构**（纯函数、不碰 DB）。  |
| `iims_server/reporter/xlsx_weekly.py` | 258 | 周巡检报告的 **xlsx 渲染**（纯函数：吃 `WeeklyReport`，吐 bytes）。  |


## 对外接口

| 函数 / 类 | 所在模块 | 说明 |
|-----------|----------|------|
| `generate_monitoring_report` | `html_report` | 生成主机巡检 HTML 报告，返回自包含 HTML 字符串 |
| `render_special_report` | `slow_sql_special` | 装配慢 SQL 专项自包含 HTML；调用方负责取数、鉴权与设置响应头 |
| `render_weekly_workbook` | `xlsx_weekly` | 将装配好的 `WeeklyReport` 渲染成 xlsx 字节 |
| `workbook_to_sheets` | `xlsx_preview` | 将 xlsx 字节转为 `[{"name", "columns", "rows", "truncated"}]` 预览结构 |
| `WeeklyReportUnavailable` | `xlsx_weekly` | 异常类：模板缺失或依赖未装时抛出，由路由层转 500 + 中文原因，**不返回坏文件** |

## 关键约束

1. **自包含产物**：所有 HTML 报告必须 CSS 内联、零外部资源、零 JS 依赖，确保脱离服务端后仍可独立打开和转发。
2. **纯函数、不碰 DB**：`reporter` 包内所有公开函数只接收已装配好的数据结构，数据库访问和业务判断由上游 `core` 层完成。
3. **`_text` 空值语义**：`None` 和 `0` 均按"不可得"展示为 `-`，不拿 `0` 冒充真实值（`slow_sql_special` 与 `xlsx_weekly` 共同遵循）。
4. **xlsx 模板来源固定**：周报模板由 `scripts/make_weekly_template.py` 从 `docs/req/零售终端平台巡检报告模板.xlsx` 清理而来，巡检详情列序与模板一致（A..P，16 列）。
5. **预览只还原结构**：`xlsx_preview` 仅还原合并区、表头、列宽比例、空行，不还原颜色/数字格式/换行，预览页会如实标注"近似预览"。
6. **失败不返回坏文件**：`WeeklyReportUnavailable` 异常保证模板缺失或依赖缺失时由路由层返回 500，而非输出残缺的 xlsx。

## 依赖关系

```
web (路由层)
  │
  ▼
reporter          ──→  core
  (渲染)              (取数 / 业务逻辑)
```

- **上游依赖**：`reporter` → `core`（获取巡检数据、慢 SQL 历史等已装配好的结构）。
- **被依赖**：`(root)` 和 `web` 调用 `reporter` 的公开函数生成报告产物。
- **模板脚本**：`scripts/make_weekly_template.py` 负责生成 xlsx 模板文件，属于离线工具链，不在运行时依赖链中。
- 包规模：5 个 `.py` 文件，共 1249 行。

## 改动指引

**新增报告类型**
1. 在 `reporter/` 下新建模块，遵循纯函数约定：接收已装配好的数据结构，返回 HTML 字符串或 xlsx 字节。
2. 若输出 HTML，必须内联全部 CSS，不引用外部资源，确保产物可独立打开。
3. 在 `__init__.py` 中导出新的公开函数，供 `web` 路由层调用。

**修改现有报告样式或内容**
- 主机巡检 HTML：改动 `html_report.py`，注意 `_usage_class` 的样式类必须与 `host_verdict` 对该指标的定级保持一致。
- 慢 SQL 专项 HTML：改动 `slow_sql_special.py`，注意 `_text` 对 `None`/`0` 的展示约定。
- 周报 xlsx：改动 `xlsx_weekly.py`，列序必须与模板一致（A..P，16 列）；模板文件本身需同步更新 `docs/req/零售终端平台巡检报告模板.xlsx` 并重新运行 `scripts/make_weekly_template.py`。

**修改预览逻辑**
- 改动 `xlsx_preview.py` 中的 `workbook_to_sheets`，返回结构保持 `[{"name", "columns", "rows", "truncated"}]` 格式不变，以兼容 Jinja 模板 `report_preview.html`。
