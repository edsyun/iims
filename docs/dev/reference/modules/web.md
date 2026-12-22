# web — HTTP 与页面层

> 代码参考文档 · 依据 `web` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责
- 装配 FastAPI 应用生命周期（`app.py::lifespan`、`create_app`），处理会话解析、异常到 303/404 的映射、静态文件与健康检查。
- 提供 Jinja2 模板渲染管线（`rendering.py::render`），自动注入 `user`、`csrf_token`、`capabilities`，确保密码/密文/密钥不进入上下文。
- 实现基于 `deps.py` 的依赖注入体系，包括数据库连接、当前用户解析、行级 scope 校验及能力校验。
- 封装首页门户（`portal.py::build`）与总览（`overview.py::build`）的数据装配，仅读取数据，不执行写操作。
- 提供主机上报通道（`routes_agent.py`），处理心跳、指标上报及安装脚本渲染，采用逐台令牌鉴权。
- 实现各类业务管理页面路由（`routes_admin`, `routes_cmdb`, `routes_db_tools` 等），涵盖用户管理、项目授权、审计查询、CMDB、数据库对比、Flink/K8s 管理等。
- 提供告警与巡检管理（`routes_alert_pages`, `routes_inspection`），包括列表、详情、状态更新、轮次启动/停止及报告下载。
- 实现 AI 解读端点（`routes_ai.py`），处理告警/待办解读及慢 SQL 深度诊断，提供幂等缓存。
- 处理认证流程（`routes_auth.py`），包括登录、登出、MFA 受限态（StepUp）及会话管理。
- 处理配置包导入（`routes_bundle.py`），实现上传、预览、按项目选模式及落库的四步式流程。
- 提供接口调用分析看板（`routes_api_stats.py`）及系统设置页面（`routes_llm_settings.py`）。

## 关键文件（机械抽取）

`iims_server/web` 共 42 个文件、22655 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/web/__init__.py` | 2 | 服务端 Web 层：路由、Jinja2 模板与静态资源。 |
| `iims_server/web/app.py` | 416 | FastAPI 应用装配。  |
| `iims_server/web/asgi.py` | 65 | 正式生产 ASGI 入口。  |
| `iims_server/web/deps.py` | 724 | FastAPI 依赖：数据库连接、当前用户、行级 scope、能力校验。  |
| `iims_server/web/doris_target.py` | 89 | 「挑一个 Doris 实例并解密口令」——日志监控与慢 SQL 实时审计共用。  |
| `iims_server/web/filters.py` | 148 | Jinja2 全局过滤器：主机监控展示层格式化。  |
| `iims_server/web/nav.py` | 147 | 侧栏一级导航的**唯一声明表**（组 = 全局职责）。  |
| `iims_server/web/overview.py` | 397 | 首页「巡检总览」的取数与装配（**只读**，一行库都不写）。  |
| `iims_server/web/portal.py` | 326 | 首页门户层的取数与装配（**只读**，一行库都不写）。  |
| `iims_server/web/rendering.py` | 118 | Jinja2 模板装配与公共上下文。  |
| `iims_server/web/routes_admin.py` | 723 | 管理页面：用户管理、项目授权、审计查询（同一个 router，三组路由三个能力）。  |
| `iims_server/web/routes_agent.py` | 188 | iims_server/web/routes_agent.py — 主机上报通道的 HTTP 入口（``/api/agent/*``）。  |
| `iims_server/web/routes_ai.py` | 370 | AI 解读 JSON 端点（2026-11-19 规划稿 S2）：告警 / 待办的「AI 解读」生成与缓存。  |
| `iims_server/web/routes_alert_pages.py` | 981 | 告警管理页面路由（v1.1 F1/F3）。  |
| `iims_server/web/routes_alerts.py` | 323 | 告警状态管理（B8）与趋势数据（B9）的 JSON API。  |
| `iims_server/web/routes_api_stats.py` | 191 | 接口调用分析看板（项目级）：每日接口调用排名（频次 / 平均响应时间 / P95 / 失败信号）。  |
| `iims_server/web/routes_auth.py` | 1009 | 登录 / 登出。  |
| `iims_server/web/routes_bundle.py` | 755 | 配置包导入页面：上传 → 预览 → 按项目选模式 → 落库（S2 Task 13）。  |
| `iims_server/web/routes_cmdb.py` | 478 | CMDB 资产台账：`/projects/{project_id}/cmdb`（列表 + 详情 + 编辑 + 同步 + 关系 + API）。  |
| `iims_server/web/routes_db_tools.py` | 576 | 数据库结构对比工具的路由（**只读**：不执行任何变更）。  |
| `iims_server/web/routes_email.py` | 872 | 邮件令牌驱动的匿名页面（迁移 0049：D3 ``/email/verify`` 邮箱核验 + D4 密码重置； 迁移 0050：限流账本落库，Issue #6 A1）。 |
| `iims_server/web/routes_flink.py` | 659 | Flink CDC 链路管理：`/projects/{project_id}/flink`（列表 + 详情 + 增删改 + 凭据 + JSON API）。  |
| `iims_server/web/routes_governance.py` | 512 | 职责分离（M2）的管理页面：职责、审批、项目注册、身份策略。  |
| `iims_server/web/routes_home.py` | 922 | 首页（门户工作台）+ 设置（``/me`` 改密码与偏好）+ 关于页（``/about``）。  |
| `iims_server/web/routes_inspection.py` | 761 | 巡检轮次路由（S3）：启动 / 停止 / 详情 / 状态轮询 / 报告下载。  |
| `iims_server/web/routes_instances.py` | 965 | 数据库巡检页面：`/projects/{project_id}/instances`（列表 + 增改删 + 批量）。  |
| `iims_server/web/routes_k8s.py` | 630 | K8s 集群管理：`/projects/{project_id}/k8s`（列表 + 增删改 + 凭据 + JSON API）。  |
| `iims_server/web/routes_llm_settings.py` | 617 | 系统设置-模型设置（2026-11-22，迁移 0038）：大模型供应商与模型清单的页面管理。  |
| `iims_server/web/routes_logs.py` | 619 | 日志监控（项目级）：页面 + 实时数据 JSON。  |
| `iims_server/web/routes_monitoring.py` | 353 | iims_server/web/routes_monitoring.py — 页面处理（监控列表页、对比页、新建主机页、创建主机）。  |
| `iims_server/web/routes_monitoring_forms.py` | 1026 | iims_server/web/routes_monitoring_forms.py — 写操作（主机增删改、凭据管理、采集触发、定时任务）。  |
| `iims_server/web/routes_monitoring_reports.py` | 568 | iims_server/web/routes_monitoring_reports.py — 报告 + API（主机列表/详情 API、监控报告导出/预览、周报表导出/预览）。  |
| `iims_server/web/routes_monitoring_views.py` | 746 | iims_server/web/routes_monitoring.py — 主机巡检：页面 + JSON API。  |
| `iims_server/web/routes_ngx.py` | 452 | 入口看板（项目级）：OpenResty 访问日志的用户访问统计 / 接口性能 / 并发监控。  |
| `iims_server/web/routes_ops_todo.py` | 242 | 运维待办页面路由（迁移 0029，2026-11-13 设计）：巡检 fail 对象自动生成的工作项， 在这里认领 / 关闭闭环。 |
| `iims_server/web/routes_projects.py` | 1634 | 项目页面：`/projects`（列表 + 新建）与 `/projects/{project_id}`（详情 + 改名 + 启停 + webhook + 删除）。  |
| `iims_server/web/routes_rocketmq.py` | 609 | RocketMQ 集群管理：`/projects/{project_id}/rocketmq`（列表 + 增删改 + 凭据 + JSON API）。  |
| `iims_server/web/routes_slow_sql.py` | 703 | 慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细 + **实时审计**。  |
| `iims_server/web/routes_sync_check.py` | 516 | 数据对账页（项目级）：MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账。  |
| `iims_server/web/routes_system_smtp.py` | 299 | 系统设置-邮件通道（迁移 0049 的 D2 部分）：系统级 SMTP 的配置与测试入口。  |
| `iims_server/web/routes_table_stats.py` | 187 | 数据库表空间一览（项目级，只读）：最近一轮巡检的表记录数与存储空间明细。  |
| `iims_server/web/routes_targets.py` | 737 | 应用巡检页面：`/projects/{project_id}/targets`（列表 + 增改删 + 批量）。  |

## 对外接口
- `app.py::create_app`：构造 FastAPI 应用实例。
- `app.py::lifespan`：启动期数据对账与定时采集调度器装配。
- `asgi.py::app`：生产 ASGI 入口对象（供 uvicorn 加载）。
- `deps.py::get_conn`：每请求获取数据库连接。
- `deps.py::get_current_user`：解析会话 cookie 获取当前用户。
- `deps.py::get_principal`：获取 JSON API 的双认证 principal。
- `deps.py::get_scope`：获取当前请求的行级可见范围。
- `deps.py::check_csrf`：会话内 CSRF 令牌比对。
- `rendering.py::render`：渲染 Jinja2 模板并自动注入公共上下文。
- `overview.py::build`：装配首页总览上下文（KPI、图表等）。
- `portal.py::build`：装配首页门户上下文（问候区、行动卡等）。
- `filters.py::register_filters`：注册 Jinja2 全局过滤器。

## 关键约束
- **单 Worker 限制**：规格 D1 下仅运行单 worker，S4 调度器为进程内状态，多 worker 会重复触发；SQLite 单写者配置也要求单进程。
- **CSRF 处理口径**：全仓唯一的 CSRF 比对点为 `deps.check_cscs`，不通过返回 **400**；主机上报通道（`routes_agent.py`）不调用 `check_csrf`，因无 cookie 会话。
- **密码/密文/密钥隔离**：规格 §12 第 2 条规定，密码、密文、密钥永不进入模板上下文；解密后的明文仅在内存中使用一次（如 `routes_db_tools::core_instance`）。
- **404 响应规范**：越权或资源不存在时，统一返回 HTML 404 页（如 `routes_admin::not_found`、`routes_cmdb::not_found`），不泄露存在性，且 HTTP 状态码必须为 404。
- **写操作重定向**：所有 POST 写操作成功后，统一使用 **303** 重定向到 GET 页面，避免刷新导致重复提交（如 `routes_admin::redirect`、`routes_db_tools::redirect`）。
- **只读页面约束**：`overview.py` 与 `portal.py` 明确为只读模块，一行库都不写；`routes_db_tools` 的对比功能也明确为只读，不执行任何变更。

## 依赖关系
- **直接依赖**：`bundle_import`, `collector`, `core`, `coreenv`, `dao`, `db_tools`, `k8s_verdict`, `llm`, `models`, `reporter`, `smtp_settings`, `timeseries`, `weekly_report`。
- **被依赖**：`(root)`（作为 Web 层，被根应用加载）。
- **内部依赖**：`app.py` 依赖 `asgi.py` 提供 ASGI 入口；`routes_*.py` 依赖 `deps.py` 进行依赖注入；各路由模块依赖 `rendering.py` 进行模板渲染。
- **环境依赖**：`asgi.py` 读取 `IIMS_COOKIE_SECURE` 和 `IIMS_CONTEXT_PATH` 环境变量；`routes_bundle.py` 读取 `IIMS_DATA_DIR` 确定上传目录。

