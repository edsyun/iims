# db-tools — 数据库工具箱与慢 SQL 分析

> 代码参考文档 · 依据 `api/db-tools` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_db_tools.py` | `/projects/{project_id}/db-tools`、`/projects/{project_id}/db-tools/databases`、`/projects/{project_id}/db-tools/compare`、`/projects/{project_id}/db-tools/scripts`、`/projects/{project_id}/db-tools/scripts/{filename}` | 数据库结构对比工具：表单提交、库下拉 JSON、执行对比（只读）、变更脚本落盘与下载 |
| `iims_server/web/routes_slow_sql.py` | `/projects/{project_id}/slow-sql`、`/projects/{project_id}/slow-sql.json`、`/projects/{project_id}/slow-sql/report`、`/projects/{project_id}/slow-sql/ai-status`、`/projects/{project_id}/slow-sql/ai-advice`、`/projects/{project_id}/slow-sql/audit`、`/projects/{project_id}/slow-sql/audit.json`、`/projects/{project_id}/slow-sql/{instance_id}.json`、`/projects/{project_id}/slow-sql/{instance_id}` | 慢 SQL 监控：项目级汇总、单实例历史明细、实时审计（Doris `__internal_schema.audit_log`）、专项报告导出、AI 建议读取 |

## 鉴权与状态码

- **db-tools 页面与 JSON 接口**（`db_tools_page`、`db_tools_databases`、`db_tools_compare`、`db_tools_download_script`）均需 `VIEW_REPORTS` 权限。
- **保存变更脚本**（`POST /projects/{project_id}/db-tools/scripts`）需 `EDIT_PROJECT` 权限 + CSRF 校验。
- **slow-sql 全部接口**均为 GET 只读，无写操作，不涉及 CSRF。
- 对比操作（`db_tools_compare`）为**只读**，无副作用，但会写一条 `compare_db_schema` 审计记录。
- AI 建议接口（`ai-status`、`ai-advice`）在未配置或无数据时均返回空列表，不报错（即不返回 404 或 500）。

## 典型流程

### 数据库结构对比

1. 访问 `/projects/{project_id}/db-tools`，页面渲染表单 + 已保存脚本列表；若 URL 携带实例参数，库下拉自动填充。
2. 前端 `onchange` 调用 `/projects/{project_id}/db-tools/databases` 获取库列表 JSON；无 JS 时走页面自身的 GET 回退。
3. 提交对比请求至 `/projects/{project_id}/db-tools/compare`，服务端执行只读对比并渲染结果，同时写入 `compare_db_schema` 审计。
4. 如需保存变更脚本，`POST /projects/{project_id}/db-tools/scripts`（需 `EDIT_PROJECT` + CSRF），脚本落盘到 `reports/<slug>/` 目录。
5. 已保存脚本可通过 `/projects/{project_id}/db-tools/scripts/{filename}` 下载。

### 慢 SQL 监控

1. 访问 `/projects/{project_id}/slow-sql` 进入项目级汇总页面，支持「实例」与「时间范围」两个筛选器；数据源为 SQLite `slow_sql_history`，按巡检轮次落库，每轮 Top N，跨轮用窗口增量。
2. 点击某实例进入 `/projects/{project_id}/slow-sql/{instance_id}` 查看单实例历史明细；对应 JSON 接口为 `/projects/{project_id}/slow-sql/{instance_id}.json`。
3. 切换到「实时审计」页签，访问 `/projects/{project_id}/slow-sql/audit`，数据源为 Doris `__internal_schema.audit_log`，展示当前时刻窗口内全部 `query_time >= 阈值` 的语句；JSON 接口为 `/projects/{project_id}/slow-sql/audit.json`。
4. 导出专项报告：`/projects/{project_id}/slow-sql/report`，生成自包含 HTML，可离线打开或转发。
5. AI 建议：`/projects/{project_id}/slow-sql/ai-status` 查看配置状态（不含任何凭据）；`/projects/{project_id}/slow-sql/ai-advice` 读取已生成的建议内容。

## 注意事项

- **参数名逐字为 `project_id`**，所有路由路径中的占位符均为 `{project_id}`，不可使用 `project_id` 以外的变体。
- **db-tools 对比操作只读**：`db_tools_compare` 不执行任何变更，仅对比并渲染结果；但会写入审计记录，因此并非完全无副作用。
- **变更脚本落盘路径**为 `reports/<slug>/`，`<slug>` 由服务端根据项目标识生成，用户不可自定义目录名。
- **库下拉 JSON 接口**（`db_tools_databases`）同时服务于 JS `onchange` 回调和无 JS 回退场景，两种模式共用同一 GET 端点。
- **慢 SQL 两条通道数据源不同**：历史采集读 SQLite `slow_sql_history`（按巡检轮次落库），实时审计读 Doris `__internal_schema.audit_log`（当前时刻窗口），页面以页签分开，不可混淆。
- **AI 建议接口**在未配置或无数据时返回空列表而非错误码，调用方需自行判断空列表含义，不可依赖 404 区分"未配置"与"无数据"。
- **专项报告**为自包含 HTML，不依赖外部资源，可直接离线打开或转发。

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

