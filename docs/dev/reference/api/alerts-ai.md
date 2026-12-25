# alerts-ai — 告警规则与告警记录、告警页面、大模型 AI 解读、运维待办、数据同步核对、表统计

> 代码参考文档 · 依据 `api/alerts-ai` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `routes_alerts.py` | 告警状态管理（B8）与趋势数据（B9）的 JSON API | 告警列表/详情/趋势的 REST JSON 端点，以及状态更新与批量更新 |
| `routes_alert_pages.py` | 告警列表页、指标趋势页、批量更新告警状态 | 告警管理页面路由（v1.1 F1/F3），含筛选 + 分页 + 批量操作 |
| `routes_ai.py` | AI 解读生成与缓存、慢 SQL AI 深度诊断 | 告警/待办的「AI 解读」文字解读，以及慢 SQL 告警的语句级证据建议 |
| `routes_ops_todo.py` | 运维待办列表、认领/关闭/批量归档 | 巡检 fail 对象自动生成的工作项，认领 → 关闭闭环 |
| `routes_sync_check.py` | 数据对账页（项目级） | MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账，只读结果表 |
| `routes_table_stats.py` | 表空间一览页面 | 只读最近一轮巡检快照的表记录数与存储空间明细 |
| `routes_api_stats.py` | 接口调用分析看板 | 每日接口调用排名（频次 / 平均响应时间 / P95 / 失败信号） |

---

## 鉴权与状态码

### RBAC 权限分层

| 权限标识 | 适用操作 | 涉及模块 |
|---|---|---|
| `VIEW_REPORTS` | 只读：告警列表/详情/趋势、待办列表、AI 解读触发与查看、表空间一览、接口调用分析 | 告警、待办、AI、表统计、API 统计 |
| `RUN_INSPECTION` | 运维动作：告警状态更新/批量更新、待办认领/关闭/归档、手动对账 | 告警、待办、数据同步核对 |
| `EDIT_PROJECT` | 编辑告警规则阈值 | 告警规则设置页 |

viewer 角色仅拥有 `VIEW_REPORTS`，所有写操作（状态更新、批量更新、认领、关闭、归档）均要求 `RUN_INSPECTION`（operator 及以上）。

### CSRF 防护

所有写路由都调 `check_csrf`。`/api/agent/*` 是全仓唯一豁免 CSRF 的路径前缀。

### 状态码与重定向口径

- 表单 POST 操作（批量更新告警状态、认领/关闭/归档待办、保存对账链路等）成功后返回 **303** 重定向，配合 flash 消息。
- 告警详情、待办详情等资源不存在时返回 **404**。
- AI 解读端点**绝不满 500**：异常折成 JSON 返回。
- 批量更新告警状态：空 id 列表按契约返回 `updated_count=0`，不算错误。

---

## 典型流程

### 告警规则配置

1. `GET /projects/{project_id}/alerts/rules` → 展示三指标两档的生效值（需 `EDIT_PROJECT`）。
2. `POST /projects/{project_id}/alerts/rules` → 保存告警规则，十四个字段（七指标 × 两档，与 `_RULE_METRICS` 逐项对应）。
3. 如需恢复单个指标的默认阈值：`POST /projects/{project_id}/alerts/rules/reset`，删除该指标的两行自定义规则。

### 告警查看与处理

1. `GET /projects/{project_id}/alerts` → 告警列表页，支持级别 / 状态 / 时间范围三组筛选 + 分页 + 批量操作。
2. `GET /projects/{project_id}/alerts/{alert_id}` → 告警详情页，展示单条告警的完整信息与状态流转操作。
3. 单条处理：`PATCH /api/projects/{project_id}/alerts/{alert_id}/status`，状态流转路径 pending → acknowledged → resolved。
4. 批量处理：`POST /projects/{project_id}/alerts/batch-status`（页面表单 POST）或 `POST /api/projects/{project_id}/alerts/batch-update`（REST JSON）。

### 指标趋势

`GET /projects/{project_id}/trend` → 选对象 + 多指标 + 时间窗口 + 粒度，逐指标渲染折线图。底层 JSON 通道为 `GET /api/projects/{project_id}/metrics/trend`，支持一次拉多指标，前端叠加渲染。

### AI 解读与慢 SQL 深度诊断

- **AI 解读**：`POST /projects/{project_id}/ai/interpret`，生成（或返回 24h 缓存的）一条告警/待办解读。解读 = 告警元数据（值/阈值/对象）的文字解读。
- **慢 SQL AI 深度诊断**：`POST /projects/{project_id}/alerts/{alert_id}/slow-sql-diagnosis`，系统侧只读代查证据（`slow_sql_diagnostics`，模型不连库）后交大模型，产出带证据的语句级优化建议，幂等缓存进 `ai_slow_sql_diagnosis`（迁移 0037）。诊断 = 语句级证据建议，与解读的分工不同。
- 告警详情页「查看完整 SQL」：`GET /projects/{project_id}/alerts/{alert_id}/slow-sql-text`，按 digest 回查 `events_statements_hi`。

### 运维待办闭环

1. `GET /projects/{project_id}/todos` → 待办列表（`VIEW_REPORTS`），计数条 + 筛选 + 分页 + 行内操作。
2. 认领：`POST /projects/{project_id}/todos/{todo_id}/claim`，状态 pending → acknowledged（需 `RUN_INSPECTION`）。
3. 关闭：`POST /projects/{project_id}/todos/{todo_id}/resolve`，状态 → resolved，附处置说明（需 `RUN_INSPECTION`）。
4. 批量归档：`POST /projects/{project_id}/todos/batch-archive`，任意状态 → archived，默认列表随即不再显示（需 `RUN_INSPECTION`）。

### 数据同步核对

1. `GET /projects/{project_id}/sync-check` → 数据对账页，只读结果表，首屏零源/目标库查询。
2. 新建/更新同步链路：`POST /projects/{project_id}/sync-check/pairs`（更新时口令留空 = 不修改，与实例表单同款三态）。
3. 探测源实例表清单：`POST /projects/{project_id}/sync-check/probe`，只读 `information_schema`。
4. 手动对账：`POST /projects/{project_id}/sync-check/run`，`table` 空 = 链路的常规对账（C1–C3）；指定表 + `full=1` = 全量。
5. 调度配置：`POST /projects/{project_id}/sync-check/schedule`，默认 03:30，错开 02:30/03:10。

### 表空间一览

`GET /projects/{project_id}/table-stats` → 只读最近一轮巡检快照，不触发任何真库查询。JSON 通道：`GET /projects/{project_id}/table-stats.json`，契约与页面逐键一致，错误也走统一形状。

### 接口调用分析

`GET /projects/{project_id}/api-stats` → 接口调用分析看板。手动补算：`POST /projects/{project_id}/api-stats/recompute`，覆盖式重写，幂等，实时查 Doris 两条白名单聚合 → 先删后写。

---

## 注意事项

1. **参数名逐字 `project_id`**：所有路由路径参数均为 `{project_id}`，不可缩写或改写。
2. **告警状态流转为单向链**：pending → acknowledged → resolved，不可逆序。
3. **待办没有详情页**：列表行内已含全部字段，这是与告警模块的显式设计差异。
4. **批量更新告警状态空 id 列表**：按契约返回 `updated_count=0`，不算错误。
5. **AI 解读端点绝不满 500**：异常折成 JSON 返回，调用方无需处理 500 状态码。
6. **AI 解读缓存 24 小时**：`POST /projects/{project_id}/ai/interpret` 返回 24h 缓存的解读结果。
7. **慢 SQL 诊断幂等缓存**：结果缓存进 `ai_slow_sql_diagnosis`（迁移 0037），失败降级。
8. **数据对账页只读结果表**：首屏零源/目标库查询，单 worker 红线（与 api-stats 同款）。
9. **表空间一览不触发任何真库查询**：只读最近一轮巡检快照。
10. **同步链路口令三态**：更新时口令留空 = 不修改，与实例表单同款三态。
11. **接口调用分析幂等先删后写**：`dao.replace_day` 先删后写，手动补算覆盖式重写。
12. **`/api/agent/*` 是全仓唯一豁免 CSRF 的路径前缀**，其余所有写路由都调 `check_csrf`。
13. **告警规则保存涉及十四个字段**：七指标 × 两档，与 `_RULE_METRICS` 逐项对应。
14. **批量归档不改变闭环记录**：归档是批量清理动作，任意状态 → archived，默认列表随即不再显示。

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

