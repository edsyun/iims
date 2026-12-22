# monitoring-inspection — 监控总览/表单/视图/报告、巡检执行、运行日志、NGX 日志看板

> 代码参考文档 · 依据 `api/monitoring-inspection` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 覆盖范围

| 文件 | 主要页面/接口 | 用途 |
| :--- | :--- | :--- |
| `iims_server/web/routes_monitoring.py` | 监控列表页、对比页、新建主机页、创建主机 | 页面渲染（GET 表单 + POST 重定向） |
| `iims_server/web/routes_monitoring_forms.py` | 主机增删改、凭据管理、采集触发、定时任务 | 所有写操作（POST 路由） |
| `iims_server/web/routes_monitoring_views.py` | 主机巡检页面 + JSON API | 路径落在项目作用域下的页面与数据接口 |
| `iims_server/web/routes_monitoring_reports.py` | 主机列表/详情 API、监控报告导出/预览、周报表导出/预览 | 报告路由与 JSON API 集中处理 |
| `iims_server/web/routes_inspection.py` | 巡检轮次路由（S3） | 启动/停止/详情/状态轮询/报告下载 |
| `iims_server/web/routes_logs.py` | 日志监控页面 + 实时数据 JSON | 项目级日志监控与实时查询 |
| `iims_server/web/routes_ngx.py` | 入口看板页面 + 看板数据 JSON | OpenResty 访问日志统计与并发监控 |

## 鉴权与状态码

- **依赖注入**：`deps.require_project` 仅从 `request.path_params["project_id"]` 提取项目 ID。若路径中缺失该占位符，该依赖直接抛出 `RuntimeError`，导致请求返回 **500**。
- **状态码规范**：
    - `POST /projects/{project_id}/monitoring/hosts` 校验失败返回 **200**（重渲染并回填表单）；成功返回 **303** 跳转至详情页。
    - `POST /runs/{run_id}/stop` 若轮次已结束，返回 **409**。
    - `GET /projects/{project_id}/monitoring/api/assets/{ip}` 主机不存在时返回 **404**。
    - `GET /projects/{project_id}/monitoring/api/metrics/summary` 主机无指标时返回 **404**。
    - `GET /runs/{run_id}` 越权或不存在时返回 **404**（由 `executor.get_run` 的 DAO 行级过滤保证）。

## 典型流程

- **监控总览与主机管理**：`routes_monitoring` 负责渲染 GET 请求的页面；`routes_monitoring_forms` 集中处理 `batch_hosts`、`import_hosts`、`update_host`、`delete_host` 等 POST 写操作；`routes_monitoring_reports` 提供 `list_assets_api`、`get_asset_api` 等 JSON API 及报告导出功能。
- **巡检执行**：`routes_inspection.py` 处理 `/projects/{project_id}/inspect/*` 下的 `start_http_inspection` 与 `start_db_inspection`。轮次状态通过 `/runs/{run_id}/status.json` 轮询，最终报告由 `download_run_report` 下载或 `preview_run_report` 预览。
- **运行日志**：`routes_logs.py` 中 `GET /projects/{project_id}/logs` 首屏不查库，仅渲染筛选器；用户点击“载入实时数据”触发 `?live=1` 调用 `logs_live`，此时才同步查询生产 Doris。
- **NGX 日志看板**：`routes_ngx.py` 中 `ngx_page` 渲染页面，`ngx_live` 提供 XHR 数据。数据链路源自 `edge_json` 经 Vector Doris Sink 写入 `demo_db.log_ngx_access`。

## 注意事项

- **路径参数硬约束**：`routes_monitoring_views.py` 中所有路由必须包含 `{project_id}`。`deps.require_project` 对缺失该键的路由直接抛出 `RuntimeError`，此前裸写 `/api/monitoring/*` 导致全部路由返回 500。
- **巡检路由权限模型**：`/runs/{run_id}` 路径中无 `project_id`，故 `deps.require_project()` 不适用。必须遵循“先查行、后判能力”顺序：通过 `executor.get_run(run_id, scope)` 获取行（越权/不存在返回 404），再基于 `row["project_slug"]` 判断项目能力。
- **日志查询性能约束**：`iims_server/cli.py` 将 `workers=1` 写死，全站共用单进程。若首屏同步查询生产 Doris，一条耗时 1 秒的查询将阻塞全站（包括其他用户的巡检报告渲染）。因此 `GET /logs` 必须保持首屏不查库，仅在 `?live=1` 时触发查询。
- **参数名与数据处理**：`POST /projects/{project_id}/monitoring/hosts/{ip}/edit` 中，IP 取自路径参数，表单内的 `ip=` 字段一律被忽略（IP 只读）。
- **数据删除约束**：`delete_host` 删除主机时连带删除其全部历史指标，两者之间无外键约束（见 `host_monitor.delete_`）。
- **模板与渲染**：`preview_weekly_report` 需在服务端将 xlsx 转换为表格，因浏览器无法原生渲染 xlsx；`preview_run_report` 与 `preview_monitoring_report` 均使用沙箱 iframe 进行管理端预览。

## 路由清单（机械抽取）

以下 42 条由 AST 扫描 `@router.*` 装饰器得到，路径 = 路由前缀 + 装饰器路径；鉴权列取装饰器/签名里出现的 `require_*` 依赖。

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
