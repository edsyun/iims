# db-tools — 数据库工具箱与慢 SQL 分析

> 代码参考文档 · 依据 `api/db-tools` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_db_tools.py` | `/projects/{project_id}/db-tools` | 数据库结构对比工具路由，提供只读视图与已保存脚本列表。 |
| `iims_server/web/routes_slow_sql.py` | `/projects/{project_id}/slow-sql` | 慢 SQL 监控路由，提供项目级汇总、单实例历史明细及实时审计功能。 |

## 鉴权与状态码

- `db_tools_page` 与 `db_tools_databases` 依赖 `VIEW_REPORTS` 权限。
- `db_tools_compare` 执行对比并渲染，属于**只读**操作，无副作用。
- `db_tools_save_script` 依赖 `EDIT_PROJECT` 权限，且必须通过 CSRF 验证。
- `db_tools_download_script` 依赖 `VIEW_REPORTS` 权限。
- `slow_sql_page`、`slow_sql_json`、`slow_sql_special_report`、`slow_sql_ai_status`、`slow_sql_ai_advice`、`slow_sql_audit_page`、`slow_sql_audit_json`、`slow_sql_detail_json`、`slow_sql_detail_page` 均属于只读 GET 请求，具体鉴权依赖需结合项目配置核实，但 `slow_sql_ai_advice` 明确说明未配置或无数据时返回空列表，不报错。

## 典型流程

1.  **数据库工具箱**：
    -   访问 `/projects/{project_id}/db-tools` 加载对比页，包含表单与已保存脚本列表。
    -   若携带实例参数，页面通过 `db_tools_databases` 接口填充库下拉列表；若无 JS，则通过 GET 回退机制获取数据。
    -   执行对比操作调用 `db_tools_compare`，该接口仅渲染结果并写入 `compare_db_schema` 审计记录，不执行任何变更。
    -   保存变更脚本通过 `db_tools_save_script` 将内容落盘至 `reports/<slug>/` 目录。
    -   下载已保存脚本通过 `db_tools_download_script` 提供文件下载。

2.  **慢 SQL 监控**：
    -   **历史采集通道**：访问 `/projects/{project_id}/slow-sql` 或 `slow_sql_json`，数据源自 SQLite `slow_sql_history` 表。系统按巡检轮次落库，每轮展示 Top N 结果，跨轮使用窗口增量统计。支持“实例”与“时间范围”两个筛选器。
    -   **实时审计通道**：访问 `/projects/{project_id}/slow-sql/audit` 或 `slow_sql_audit_json`，数据源自 Doris `__internal_schema.audit_log`。系统实时捕获当前时刻窗口内所有 `query_time >= 阈值` 的语句。
    -   **专项报告**：通过 `slow_sql_special_report` 导出项目级慢 SQL 专项报告，生成自包含 HTML，支持离线打开或转发。
    -   **AI 建议**：通过 `slow_sql_ai_status` 获取 AI 建议配置状态（不含凭据）；通过 `slow_sql_ai_advice` 读取已生成的 AI 建议（只读 GET，无数据时返回空列表）。
    -   **单实例明细**：通过 `slow_sql_detail_page` 或 `slow_sql_detail_json` 查看特定 `{instance_id}` 的历史明细。

## 注意事项

-   **权限与 CSRF**：`db_tools_save_script` 必须同时满足 `EDIT_PROJECT` 权限并通过 CSRF 验证，否则无法保存脚本。
-   **只读约束**：`db_tools_compare` 严格限制为只读操作，不执行任何数据库变更，仅生成审计记录 `compare_db_schema`。
-   **数据源差异**：慢 SQL 的历史采集与实时审计使用完全不同的数据源（SQLite `slow_sql_history` 与 Doris `__internal_schema.audit_log`），页面通过页签区分，不可混用。
-   **参数命名**：路由路径中的项目标识必须严格使用 `project_id`，实例标识使用 `instance_id`，不可替换或省略。
-   **空值处理**：`slow_sql_ai_advice` 在 AI 未配置或无生成数据时，必须返回空列表，严禁抛出错误。
-   **模板与回退**：`db_tools_databases` 接口不仅服务于前端 `onchange` 事件，还作为无 JS 环境下的 GET 回退数据源，需保证 HTML 页面与 JSON 接口的一致性。
-   **审计记录**：所有数据库结构对比操作均会写入 `compare_db_schema` 审计日志，用于追溯变更历史。

## 路由清单（机械抽取）

以下 14 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_db_tools.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/db-tools` | `db_tools_page` | — | 对比页：表单 + 已保存脚本列表。带了实例参数就把库下拉填好（无 JS 也能用）。 |
| GET | `/projects/{project_id}/db-tools/databases` | `db_tools_databases` | — | 库下拉的 JSON 源（页面的 `onchange` 用它；没有 JS 时走页面自身的 GET 回退）。 |
| GET | `/projects/{project_id}/db-tools/compare` | `db_tools_compare` | — | 执行对比并渲染（**只读**，无副作用）；写一条 `compare_db_schema` 审计。 |
| POST | `/projects/{project_id}/db-tools/scripts` | `db_tools_save_script` | — | 把变更脚本落盘到 `reports/<slug>/`（`EDIT_PROJECT` + CSRF）。 |
| GET | `/projects/{project_id}/db-tools/scripts/{filename}` | `db_tools_download_script` | — | 下载已保存的变更脚本（`VIEW_REPORTS`）。 |

### `iims_server/web/routes_slow_sql.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/slow-sql` | `slow_sql_page` | — | 项目级汇总页面（支持「实例」与「时间范围」两个筛选器）。 |
| GET | `/projects/{project_id}/slow-sql.json` | `slow_sql_json` | — | 项目级汇总 JSON API。 |
| GET | `/projects/{project_id}/slow-sql/report` | `slow_sql_special_report` | — | 导出项目级慢 SQL 专项报告（自包含 HTML，可离线打开 / 转发）。 |
| GET | `/projects/{project_id}/slow-sql/ai-status` | `slow_sql_ai_status` | — | AI 建议的配置状态（不含任何凭据）——供诊断 / 页面提示。 |
| GET | `/projects/{project_id}/slow-sql/ai-advice` | `slow_sql_ai_advice` | — | 读取已生成的 AI 建议（只读 GET；未配置 / 无数据均返回空列表，不报错）。 |
| GET | `/projects/{project_id}/slow-sql/audit` | `slow_sql_audit_page` | — | 实时审计页面（Doris `__internal_schema.audit_log`）。 |
| GET | `/projects/{project_id}/slow-sql/audit.json` | `slow_sql_audit_json` | — | 实时审计 JSON（与页面同一套状态判定，便于脚本/告警取数）。 |
| GET | `/projects/{project_id}/slow-sql/{instance_id}.json` | `slow_sql_detail_json` | — | 单实例历史明细 JSON API。 |
| GET | `/projects/{project_id}/slow-sql/{instance_id}` | `slow_sql_detail_page` | — | 单实例历史明细页面。 |

