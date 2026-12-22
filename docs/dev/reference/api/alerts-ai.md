# alerts-ai — 告警规则与告警记录、告警页面、大模型 AI 解读、运维待办、数据同步核对、表统计

> 代码参考文档 · 依据 `api/alerts-ai` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_alerts.py` | B8/B9 JSON API (`list_alerts`, `get_alert`, `update_alert_status`, `batch_update_alerts`, `metrics_trend`) | 告警状态管理、趋势数据查询的 JSON API 交互。 |
| `iims_server/web/routes_alert_pages.py` | 告警列表页 (`alerts_page`)、批量状态更新 (`alerts_batch_status`)、指标趋势页 (`trend_page`) | 告警管理页面路由，含筛选、分页、批量操作及多指标折线渲染。 |
| `iims_server/web/routes_ai.py` | AI 解读端点 (`ai_interpret`)、慢 SQL 诊断端点 (`alert_slow_sql_diagnosis`) | 告警/待办文字解读生成与缓存；慢 SQL 语句级证据建议及幂等缓存。 |
| `iims_server/web/routes_ops_todo.py` | 运维待办列表 (`todos_page`)、认领 (`claim_todo`)、关闭 (`resolve_todo`) | 巡检 fail 对象生成的工作项认领与闭环，含行内状态操作。 |
| `iims_server/web/routes_sync_check.py` | 数据对账页 (`sync_check_page`)、链路管理 (`save_pair`, `delete_pair`)、探测 (`probe_tables`)、对账执行 (`run_check`) | MySQL 至腾讯云 TDSQL-C (DTS 链路) 的每日库侧对账配置与执行。 |
| `iims_server/web/routes_table_stats.py` | 表空间一览页 (`table_stats_page`)、JSON 通道 (`table_stats_json`) | 读取最近一轮巡检的表记录数与存储空间明细，不触发真库查询。 |
| `iims_server/web/routes_api_stats.py` | 接口调用分析看板 (`api_stats_page`)、补算 (`api_stats_recompute`) | 每日接口调用排名（频次/响应时间/P95/失败信号）的夜间跑批与手动补算。 |

## 鉴权与状态码

- **RBAC 权限控制**：
    - `VIEW_REPORTS`：用于所有只读视图，包括告警列表/详情、趋势数据、AI 解读（生成与查看）、运维待办列表、数据对账页、表空间一览、接口调用分析。`viewer`（管理层）拥有此权限。
    - `RUN_INSPECTION`：用于所有写操作，包括告警状态更新/批量更新、运维待办认领/关闭（`claim_todo`, `resolve_todo`）。要求 `operator` 及以上权限。
    - `EDIT_PROJECT`：用于告警规则保存 (`save_alert_rules`) 与重置 (`reset_alert_rule`)。
- **CSRF 保护**：所有写路由（POST/PATCH）均调用 `check_csrf`。`/api/agent/*` 是全仓唯一例外（材料未明确列出其他例外，故默认所有写接口均需校验）。
- **状态码与重定向**：
    - 页面表单提交（如 `alerts_batch_status`, `claim_todo`）遵循 `303 See Other` 重定向规范，配合 flash 消息反馈。
    - JSON API 异常（如 `ai_interpret`）绝不返回 HTML 500，而是折成 JSON 格式的错误响应。
    - `batch_update_alerts` 接收空 id 列表时，按契约返回 `updated_count=0`，不视为错误。
    - 404 用于资源不存在或权限不足的场景（材料隐含标准 HTTP 语义）。

## 典型流程

1.  **告警与趋势交互**：
    - 用户访问 `GET /projects/{project_id}/alerts` 查看列表，通过级别/状态/时间范围筛选。
    - 点击详情进入 `GET /projects/{project_id}/alerts/{alert_id}`，执行状态流转（`pending` → `acknowledged` → `resolved`）。
    - 批量操作通过 `POST /projects/{project_id}/alerts/batch-status` 提交，后端调用 `check_csrf` 后更新状态。
    - 趋势数据通过 `GET /projects/{project_id}/trend` 获取，支持选对象、多指标、时间窗口（7天/30天）及粒度，前端渲染折线图。

2.  **AI 解读与诊断**：
    - 用户触发 `POST /projects/{project_id}/ai/interpret`，后端生成告警元数据（值/阈值/对象）的文字解读并缓存 24h。
    - 针对慢 SQL 告警，触发 `POST /projects/{project_id}/alerts/{alert_id}/slow-sql-diagnosis`。系统侧只读代查 `slow_sql_diagnostics` 表（模型不连库），产出带证据的语句级优化建议，幂等缓存至 `ai_slow_sql_diagnosis` 表。

3.  **运维待办闭环**：
    - 巡检 fail 对象自动生成工作项，用户访问 `GET /projects/{project_id}/todos` 查看列表。
    - 逐件认领：`POST /projects/{project_id}/todos/{todo_id}/claim` 将状态转为 `acknowledged`。
    - 逐件关闭：`POST /projects/{project_id}/todos/{todo_id}/resolve` 提交处置说明，状态转为 `resolved`。MVP 阶段不支持批量关闭，以确保处置说明的关联性。

4.  **数据同步核对**：
    - 配置阶段：通过 `save_pair` 新建/更新同步链路（口令留空表示不修改），使用 `probe_tables` 探测源实例表清单。
    - 执行阶段：手动触发 `POST /projects/{project_id}/sync-check/run`。若 `table` 为空，执行常规对账（C1–C3）；指定表且 `full=1` 执行全量对账。
    - 夜间跑批：由 `scheduler sync-check-tick` 触发 `sync_check.run_due_sync_checks`，结果落库至 `sync_check_run` 和 `sync_check_table_result`。页面仅只读结果表，首屏零源/目标库查询。

5.  **表统计与 API 统计**：
    - 表统计：页面 `GET /projects/{project_id}/table-stats` 从 SQLite `latest_completed` 取最近完成轮次，通过 `db_models` 还原助手展示明细。JSON 通道 `table_stats_json` 提供同结构数据。
    - API 统计：夜间 03:10 由 `scheduler cron api-call-stats-tick` 触发 `api_call_stats.run_daily`，从 Doris `log_record` 提取数据，经 `dao.log_api_daily.replace_day` 先删后写幂等存入 SQLite `log_api_daily`。页面支持手动补算 `api_stats_recompute`，实时查 Doris 两条白名单聚合后覆盖重写。

## 注意事项

- **参数名严格匹配**：路由路径中必须逐字使用 `project_id`，不可替换为其他变量名。
- **告警规则必填项**：`save_alert_rules` 接口要求十个字段（五指标 × 两档）全部必填，与 `_RULE_METRICS` 逐项对应。
- **模板转义与安全**：所有页面渲染需确保 Jinja2 模板正确转义，防止 XSS。CSRF 令牌必须随所有写请求（POST/PATCH）提交。
- **无存在性 Oracle 依赖**：数据同步核对页面首屏查询 SQLite 结果表，严禁在页面渲染时直接查询源/目标数据库（MySQL/TDSQL-C），以避免单 worker 红线性能问题。
- **AI 缓存与降级**：`ai_interpret` 提供 24h 缓存；`alert_slow_sql_diagnosis` 为幂等缓存，失败时需降级处理。慢 SQL 诊断依赖 `slow_sql_diagnostics` 表数据，模型不直接连接数据库。
- **待办单件闭环约束**：`routes_ops_todo.py` 明确无详情页，列表行内已含全部字段；MVP 阶段禁止批量关闭待办，因为批量操作会使“处置说明”失去业务意义。
- **幂等性与数据一致性**：`api_call_stats.run_daily` 使用 `dao.log_api_daily.replace_day` 实现先删后写的幂等写入；`batch_update_alerts` 对空 ID 列表返回 `updated_count=0` 而非错误，前端需据此判断。
- **路由职责分离**：`routes_alerts.py` 仅处理 JSON API（B8/B9），`routes_alert_pages.py` 处理 HTML 页面路由，两者 RBAC 逻辑一致但实现分离，不可混淆调用。

## 路由清单（机械抽取）

以下 29 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_ai.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/projects/{project_id}/ai/interpret` | `ai_interpret` | — | 生成（或返回 24h 缓存的）一条告警 / 待办解读。**绝不满 500**：异常折成 JSON。 |
| POST | `/projects/{project_id}/alerts/{alert_id}/slow-sql-diagnosis` | `alert_slow_sql_diagnosis` | — | 慢 SQL 告警的 AI 深度诊断（详情页点按触发；幂等缓存，失败降级）。 |
| GET | `/projects/{project_id}/alerts/{alert_id}/slow-sql-text` | `alert_slow_sql_text` | — | 告警详情页「查看完整 SQL」：按 digest 回查 ``events_statements_history_long |

### `iims_server/web/routes_alert_pages.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/alerts` | `alerts_page` | — | 告警列表页：级别 / 状态 / 时间范围三组筛选 + 分页 + 批量操作。 |
| GET | `/projects/{project_id}/alerts/rules` | `alert_rules_page` | — | 告警规则设置页：展示三指标两档的生效值，EDIT_PROJECT 可编辑。 |
| POST | `/projects/{project_id}/alerts/rules` | `save_alert_rules` | — | 保存告警规则：十四个字段（七指标 × 两档，与 ``_RULE_METRICS`` 逐项对应）。 |
| POST | `/projects/{project_id}/alerts/rules/reset` | `reset_alert_rule` | — | 恢复单个指标的默认阈值：删除该指标的两行自定义规则。 |
| GET | `/projects/{project_id}/alerts/{alert_id}` | `alert_detail` | — | 告警详情页：展示单条告警的完整信息与状态流转操作。 |
| POST | `/projects/{project_id}/alerts/batch-status` | `alerts_batch_status` | — | 批量更新告警状态（批量确认 / 批量已处理）。 |
| GET | `/projects/{project_id}/trend` | `trend_page` | — | 指标趋势页：选对象 + 多指标 + 时间窗口 + 粒度，逐指标渲染折线图。 |

### `iims_server/web/routes_alerts.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/api/projects/{project_id}/alerts` | `list_alerts` | — | 告警列表（筛选：level / status / 时间范围；分页）。 |
| GET | `/api/projects/{project_id}/alerts/{alert_id}` | `get_alert` | — | 告警详情。 |
| PATCH | `/api/projects/{project_id}/alerts/{alert_id}/status` | `update_alert_status` | — | 更新单条告警状态（pending → acknowledged → resolved）。 |
| POST | `/api/projects/{project_id}/alerts/batch-update` | `batch_update_alerts` | — | 批量更新告警状态。空 id 列表按契约返回 updated_count=0（不算错误）。 |
| GET | `/api/projects/{project_id}/metrics/trend` | `metrics_trend` | — | 按时间窗口查询时序数据（支持一次拉多指标，前端叠加渲染）。 |

### `iims_server/web/routes_api_stats.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/api-stats` | `api_stats_page` | — |  |
| POST | `/projects/{project_id}/api-stats/recompute` | `api_stats_recompute` | — | 手动补算一天（覆盖式重写，幂等）。实时查 Doris 两条白名单聚合 → 先删后写。 |

### `iims_server/web/routes_ops_todo.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/todos` | `todos_page` | — | 运维待办列表（``VIEW_REPORTS``）：计数条 + 筛选 + 分页 + 行内操作。 |
| POST | `/projects/{project_id}/todos/{todo_id}/claim` | `claim_todo` | — | 认领待办（``pending → acknowledged``，``RUN_INSPECTION``）。 |
| POST | `/projects/{project_id}/todos/{todo_id}/resolve` | `resolve_todo` | — | 关闭待办（``→ resolved``，附处置说明；``RUN_INSPECTION``）。 |
| POST | `/projects/{project_id}/todos/batch-archive` | `batch_archive_todos` | — | 批量归档（`RUN_INSPECTION`）：任意状态 → archived，默认列表随即不再显示。 |

### `iims_server/web/routes_sync_check.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/sync-check` | `sync_check_page` | — |  |
| POST | `/projects/{project_id}/sync-check/pairs` | `save_pair` | — | 新建 / 更新一条同步链路（更新时口令留空 = 不修改，与实例表单同款三态）。 |
| POST | `/projects/{project_id}/sync-check/pairs/delete` | `delete_pair` | — |  |
| POST | `/projects/{project_id}/sync-check/probe` | `probe_tables` | — | 探测源实例某库的表清单（只读 information_schema；帮助填写表清单）。 |
| POST | `/projects/{project_id}/sync-check/run` | `run_check` | — | 手动对账：``table`` 空 = 链路的常规对账（C1–C3）；指定表 + full=1 = C4 全表校验和。 |
| POST | `/projects/{project_id}/sync-check/schedule` | `save_schedule` | — | 写「数据对账」的项目级调度配置（默认 03:30，错开 02:30/03:10）。 |

### `iims_server/web/routes_table_stats.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/table-stats` | `table_stats_page` | — | 表空间一览页面（只读最近一轮巡检快照，不触发任何真库查询）。 |
| GET | `/projects/{project_id}/table-stats.json` | `table_stats_json` | — | 页面同款载荷的 JSON 通道（契约与页面逐键一致；错误也走统一形状）。 |
