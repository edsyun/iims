# monitoring-inspection — 监控总览/表单/视图/报告、巡检执行、运行日志、NGX 日志看板

> 代码参考文档 · 依据 `api/monitoring-inspection` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

# 监控总览/表单/视图/报告、巡检执行、运行日志、NGX 日志看板 — 接口参考

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
|---|---|---|
| `iims_server/web/routes_monitoring.py` | 监控列表页、对比页、新建主机页、创建主机 | 渲染页面（GET 表单 + POST 重定向） |
| `iims_server/web/routes_monitoring_forms.py` | `batch_hosts`、`import_hosts`、`update_host`、`delete_host`、`save_credential`、`manage_agent_token`、`collect_all_hosts_now`、`run_collect`、`save_schedule` | 写操作：主机增删改、凭据管理、采集触发、定时任务 |
| `iims_server/web/routes_monitoring_views.py` | 主机巡检：页面 + JSON API | 路径全部落在 `/projects/{project_id}/monitoring…` 项目作用域下 |
| `iims_server/web/routes_monitoring_reports.py` | `export_report`、`preview_monitoring_report`、`export_weekly_report`、`preview_weekly_report`、`list_assets_api`、`get_asset_api`、`list_metrics_api`、`get_metrics_summary_api` | 报告导出/预览 + 主机资产/指标 JSON API |
| `iims_server/web/routes_inspection.py` | 启动/停止/详情/状态轮询/报告下载 | 巡检轮次路由（S3） |
| `iims_server/web/routes_logs.py` | `logs_page`、`logs_live` | 日志监控页面 + 实时数据 JSON |
| `iims_server/web/routes_ngx.py` | `ngx_page`、`ngx_live` | OpenResty 访问日志的入口看板：用户访问统计/接口性能/并发监控 |

---

## 鉴权与状态码

### 项目作用域与 `require_project`

所有 `/projects/{project_id}/…` 路由通过 `deps.require_project` 获取项目上下文。该依赖**只从** `request.path_params["project_id"]` 取值；若路径中不存在 `{project_id}` 占位符，依赖取不到键即抛 `RuntimeError`，导致 500。

### 巡检轮次路由的例外

`/runs/{run_id}` 路径里**没有** `project_id`，因此 `deps.require_project()` 不适用。正确顺序：先调用 `executor.get_run(run_id, scope)` 做 DAO 行级过滤（越权或不存在 → **404**），拿到行后再用 `row["project_slug"]` 判项目能力。

### RBAC 能力键

| 能力键 | 适用操作 |
|---|---|
| `VIEW_REPORTS` | 监控列表页、对比页、主机详情、报告导出/预览、周报导出/预览 |
| `EDIT_PROJECT` | 新增/编辑/删除/导入主机、凭据管理、Agent Token 管理、采集触发、定时任务保存、周报定时邮件保存 |

### 常见状态码

| 状态码 | 场景 |
|---|---|
| **303** | 表单 POST 成功后重定向（如 `create_host` 成功 → 303 到该主机详情页） |
| **404** | 资源不存在或越权（如 `get_asset_api` 主机不存在、`get_metrics_summary_api` 该主机无任何指标、`stop_run` 轮次不存在） |
| **409** | 协同停止已结束的轮次（`stop_run`：路由与轮次都存在，只是状态不对） |
| **200**（重渲染） | 表单校验失败时返回 200 并回填表单，而非 303 重定向 |

---

## 典型流程

### 1. 新建主机并采集

```
1. GET  /projects/{project_id}/monitoring/hosts/new          → 渲染新增主机表单（EDIT_PROJECT）
2. POST /projects/{project_id}/monitoring/hosts                → 校验失败 200 重渲染 + 回填；成功 303 → 主机详情页
3. POST /projects/{project_id}/monitoring/collect-all            → 一键采集全部已启用主机
```

### 2. 巡检轮次生命周期

```
1. POST /projects/{project_id}/inspect/http                     → 启动 HTTP 巡检，返回 run_id
2. GET  /runs/{run_id}                                            → 轮次详情页（轮询进度）
3. GET  /runs/{run_id}/status.json                                 → 轮询用摘要
4. POST /runs/{run_id}/stop                                        → 协同停止；已结束 → 409
5. GET  /runs/{run_id}/report                                      → 下载落盘 HTML 报告
6. GET  /runs/{run_id}/report/preview                               → 管理端预览页（外壳 + 沙箱 iframe）
```

### 3. 日志监控

```
1. GET  /projects/{project_id}/logs                                 → 首屏只渲染筛选器与状态说明，卡片全「—」
2. GET  /projects/{project_id}/logs/live?live=1                      → 用户点「载入实时数据」才真正发查询
```

### 4. 报告导出

```
1. GET  /projects/{project_id}/reports                                → 巡检历史页：查询 + 分页 + 批量归档
2. POST /projects/{project_id}/reports/archive-batch                    → 终态轮次 → archived
3. GET  /projects/{project_id}/reports/trend                           → 最近 N 次巡检统计摘要
4. GET  /projects/{project_id}/reports/{filename}                       → 下载某份历史报告
5. GET  /projects/{project_id}/reports/{filename}/preview               → 管理端预览页
```

---

## 注意事项

1. **`project_id` 必须出现在路径中。** `deps.require_project` 只从 `request.path_params["project_id"]` 取值，缺失即 500。`routes_monitoring_views.py` 最初写成裸的 `/api/monitoring/*`，6 条路由全部 500 且无人发现。

2. **IP 只读不只在渲染层。** `update_host` 的 IP 取**路径**参数 `{ip}`，表单里的 `ip=` 字段一律忽略。

3. **删除主机连带历史指标。** `delete_host` 删除主机及其全部历史指标，两者之间没有外键约束（见 `host_monitor.delete_`）。

4. **首屏不查库。** 日志监控页面默认不查 Doris；`GET /logs` 只渲染筛选器与状态说明，卡片全是「—」。用户必须点「载入实时数据」（`?live=1`）才真正发查询。原因：`iims_server/cli.py` 把 `workers=1` 写死，所有请求共用一个进程，一条 1 秒的 Doris 查询就会让全站卡住。

5. **巡检轮次路由无 `project_id` 路径参数。** `/runs/{run_id}` 系列路由的鉴权顺序是"先查行、后判能力"：先 `executor.get_run(run_id, scope)` 做 DAO 行级过滤，再用 `row["project_slug"]` 判项目能力。

6. **批量归档仅对终态轮次生效。** `archive_runs_batch` 只归档终态轮次，归档后默认列表随即隐藏。

7. **NGX 看板数据链路。** 数据来自 `.111/.112` 的 `/data/openresty/logs/access.jsonl`（edge_json 格式），经 Vector Doris Sink 写入 Doris `demo_db.log_ngx_access`（动态分区）。

8. **周报导出为 Excel，预览需服务端转换。** `export_weekly_report` 导出 xlsx；`preview_weekly_report` 由服务端把 xlsx 转成表格渲染（浏览器不能原生渲染 xlsx）。

9. **`collect_all_hosts_now` 仅采集已启用主机。** 一键采集按钮只触发该项目下状态为"已启用"的主机。

10. **`save_schedule` 与 `save_weekly_report_schedule` 是两个独立端点。** 前者保存定时采集的开关/时刻/频率，后者保存周报定时邮件的开关/星期/时刻，均要求 `EDIT_PROJECT` 能力。

### SSH 主机指纹管理

SSH 主机指纹通过两条路由完成：GET `/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key` 展示当前端口及已固定的公开主机密钥指纹，POST `/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key` 执行保存或轮换。两条路由均要求项目能力 `EDIT_PROJECT`，并要求 `collection_method` 为 `"ssh"`，否则返回 404。POST 端首先调用 `deps.check_csrf` 校验 CSRF 令牌，再通过 `deps.require_recent_reauth` 执行再鉴别，确保操作者身份可信。

首次登记时 `revision_snapshot` 为 0，DAO 层以 `INSERT … ON CONFLICT DO NOTHING` 写入 `host_key_trust` 表；后续轮换要求 `revision_snapshot` 大于 0，DAO 层以 `UPDATE … WHERE revision = ?` 做乐观并发控制，仅当修订号匹配时才写入新指纹，否则返回 409 冲突。端口快照机制防止端口变更后误提交旧指纹：若表单携带的 `port_snapshot` 与当前实际端口不一致，直接拒绝并提示核对。

写入与审计在同一事务内完成——`host_keys_dao.replace` 成功后立即调用 `audit_dao.record_in_tx` 记录 `set_ssh_host_key` 动作，包含端口、操作状态（`set` 或 `rotated`）及客户端 IP。

## 路由清单（机械抽取）

以下 44 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

### `iims_server/web/routes_inspection.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/projects/{project_id}/inspect/http` | `start_http_inspection` | — | 启动一轮 HTTP 巡检；返回的 run_id 可能是「已跳过」那一行（详情页会说明）。 |
| POST | `/projects/{project_id}/inspect/db` | `start_db_inspection` | — | 启动一轮数据库巡检。 |
| POST | `/runs/{run_id}/stop` | `stop_run` | — | 协同停止；已结束的轮次 → **409**（路由与轮次都存在，只是状态不对）。 |
| GET | `/projects/{project_id}/reports` | `project_reports` | — | 项目的**巡检历史**页：查询时间 + 分页 + 批量归档。 |
| POST | `/projects/{project_id}/reports/archive-batch` | `archive_runs_batch` | — | 巡检历史批量归档（`RUN_INSPECTION`）：终态轮次 → archived，默认列表随即隐藏。 |
| GET | `/projects/{project_id}/reports/trend` | `project_reports_trend` | — | 最近 N 次（默认 10）巡检统计摘要：供巡检报告 V2 趋势对比区使用。 |
| GET | `/projects/{project_id}/reports/{filename}` | `download_archived_report` | — | 下载/预览**某一份历史报告**。 |
| GET | `/projects/{project_id}/reports/{filename}/preview` | `preview_archived_report` | — | 历史报告的**管理端预览页**。 |
| GET | `/runs/{run_id}` | `run_detail` | — | 轮次详情页（轮询进度；状态一变就整页刷新以渲染终态）。 |
| GET | `/runs/{run_id}/status.json` | `run_status_json` | — | 轮询用摘要。 |
| GET | `/runs/{run_id}/report` | `download_run_report` | — | 下载该轮落盘的 HTML 报告（v1.0 设计 §8.1 的 ``GET /runs/{id}/report``）。 |
| GET | `/runs/{run_id}/report/preview` | `preview_run_report` | — | 轮次报告的**管理端预览页**（外壳：元信息 + 下载/返回 + 沙箱 iframe）。 |

### `iims_server/web/routes_logs.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/logs` | `logs_page` | — | 日志监控页面。 |
| GET | `/projects/{project_id}/logs/live` | `logs_live` | — | 实时数据 JSON（给页面 XHR / 后续快照通道对比用）。 |

### `iims_server/web/routes_monitoring.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/monitoring` | `monitoring_page` | — | 主机资产列表 + 健康概览 + SSH 凭据配置（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/monitoring/compare` | `compare_page` | — | 多主机关键指标对比（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/monitoring/hosts/new` | `new_host_page` | — | 新增主机表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/hosts` | `create_host` | — | 新增主机：校验失败 200 重渲染 + 回填；成功 303 到该主机详情页。 |

### `iims_server/web/routes_monitoring_forms.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| POST | `/projects/{project_id}/monitoring/hosts/batch` | `batch_hosts` | — | 批量启用 / 停用 / 删除主机（删除会连带它们的历史指标）。 |
| POST | `/projects/{project_id}/monitoring/hosts/import` | `import_hosts` | — | CSV 导入（``EDIT_PROJECT``）。 |
| GET | `/projects/{project_id}/monitoring/hosts/{ip}/edit` | `edit_host_page` | — | 编辑主机表单（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/hosts/{ip}/edit` | `update_host` | — | 更新主机：IP 取**路径**，表单里的 ``ip=`` 一律忽略（IP 只读不只在渲染层）。 |
| GET | `/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key` | `host_key_form` | — | 查看当前 SSH 端口与已固定的公开主机指纹。 |
| POST | `/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key` | `save_host_key` | — | 保存或轮换已在可信渠道核对的 SSH 主机密钥指纹。 |
| POST | `/projects/{project_id}/monitoring/hosts/{ip}/credential` | `save_host_credential` | — | 保存 / 清除**主机级** SSH 凭据覆盖（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/hosts/{ip}/agent-token` | `manage_agent_token` | — | 生成 / 吊销本机的上报令牌（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/hosts/{ip}/delete` | `delete_host` | — | 删除主机**及其全部历史指标**（两者之间没有外键，见 ``host_monitor.delete_asset``）。 |
| POST | `/projects/{project_id}/monitoring/credential` | `save_credential` | — | 保存 / 部分清空项目级 SSH 凭据（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/collect-all` | `collect_all_hosts_now` | — | 项目页「主机巡检」按钮：**一键**采集该项目全部**已启用**主机（``EDIT_PROJECT``）。 |
| GET | `/projects/{project_id}/monitoring/collect` | `collect_page` | — | 手动触发采集的页面（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/collect` | `run_collect` | — | 同步采集所选主机，**当场**在页面上显示每台的成败（``EDIT_PROJECT``）。 |
| POST | `/projects/{project_id}/monitoring/schedule` | `save_schedule` | — | 保存"定时采集"的开关、时刻与频率（``EDIT_PROJECT``，与 role 表里 project_admin |
| POST | `/projects/{project_id}/weekly-report/schedule` | `save_weekly_report_schedule` | — | 保存「周报定时邮件」的开关、星期与时刻（``EDIT_PROJECT``；周报定时邮件设计 §5）。 |

### `iims_server/web/routes_monitoring_reports.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/monitoring/hosts/{ip}` | `host_detail_page` | — | 单机详情：当前 14 个指标 + 3 张趋势图 + 历史快照表（``VIEW_REPORTS``）。 |
| GET | `/projects/{project_id}/monitoring/api/assets` | `list_assets_api` | — | 项目的主机资产列表。 |
| GET | `/projects/{project_id}/monitoring/api/assets/{ip}` | `get_asset_api` | — | 单个主机资产；不存在 → 404。 |
| GET | `/projects/{project_id}/monitoring/api/metrics` | `list_metrics_api` | — | 主机的历史指标（最新在前）。 |
| GET | `/projects/{project_id}/monitoring/api/metrics/summary` | `get_metrics_summary_api` | — | 主机**最新**指标摘要；该主机一条指标都没有 → 404。 |
| GET | `/projects/{project_id}/monitoring/report` | `export_report` | — | 导出项目的主机巡检报告（自包含 HTML，可直接分享）。 |
| GET | `/projects/{project_id}/monitoring/report/preview` | `preview_monitoring_report` | — | 主机巡检报告的**管理端预览页**（外壳 + 沙箱 iframe）。 |
| GET | `/projects/{project_id}/monitoring/weekly-report` | `export_weekly_report` | — | 导出**周巡检报告**（Excel）。 |
| GET | `/projects/{project_id}/monitoring/weekly-report/preview` | `preview_weekly_report` | — | 周报的**管理端预览页**：服务端把 xlsx 转成表格（浏览器不能原生渲染 xlsx）。 |

### `iims_server/web/routes_ngx.py`

| 方法 | 路径 | 处理函数 | 鉴权 | 说明 |
| --- | --- | --- | --- | --- |
| GET | `/projects/{project_id}/ngx` | `ngx_page` | — | 入口看板页面。 |
| GET | `/projects/{project_id}/ngx/live` | `ngx_live` | — | 看板数据 JSON（页面 XHR 用）。 |
