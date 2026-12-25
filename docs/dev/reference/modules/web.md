# web — HTTP 与页面层

> 代码参考文档 · 依据 `web` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/web` 是 IIMS 的 Web 表现层，承担四项职责：

1. **FastAPI 应用装配**：`app.py` 构造单 worker 应用实例，注册中间件（`_StaticNoCacheMiddleware` 给静态资源补 `Cache-Control: no-cache, must-revalidate`）、异常处理器（`NotAuthenticated` → 303 `/login`、`PasswordChangeRequired` → 303 `/me`、`StepUpRequired` → 303 `/login`、`ReauthRequired` → 303 `/reauth`）、静态文件与健康检查端点，以及 `lifespan` 启动期的数据对账与定时采集调度器。
2. **路由注册**：44 个 `.py` 文件按业务域拆分为 `routes_*.py`，每个文件内部分"页面（GET + POST→303）/ 写操作（POST）/ JSON API"三段。路由注册顺序由 `create_app` 中 `app.include_router` 的调用顺序决定，先注册的路由优先匹配。
3. **Jinja2 渲染管线**：`rendering.py` 的 `render()` 函数是唯一渲染入口，自动从 `request.state` 注入 `user`、`csrf_token`、`capabilities` 三个公共上下文变量；`filters.py` 注册 `format_bytes`、`format_duration` 等全局过滤器；`nav.py` 的 `visible_sections()` 按能力裁剪侧栏导航。
4. **鉴权与能力校验**：`deps.py` 是唯一构造 `Scope` 的地方（规格 §5.2 防线 2），路由层禁止自行拼接 `project_id` 列表。能力校验发生在依赖解析期（`require()` 函数），而非路由函数体内。

## 关键文件（机械抽取）

`iims_server/web` 共 44 个文件、23467 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/web/__init__.py` | 2 | 服务端 Web 层：路由、Jinja2 模板与静态资源。 |
| `iims_server/web/app.py` | 427 | FastAPI 应用装配。  |
| `iims_server/web/asgi.py` | 65 | 正式生产 ASGI 入口。  |
| `iims_server/web/deps.py` | 724 | FastAPI 依赖：数据库连接、当前用户、行级 scope、能力校验。  |
| `iims_server/web/doris_target.py` | 89 | 「挑一个 Doris 实例并解密口令」——日志监控与慢 SQL 实时审计共用。  |
| `iims_server/web/filters.py` | 148 | Jinja2 全局过滤器：主机监控展示层格式化。  |
| `iims_server/web/nav.py` | 147 | 侧栏一级导航的**唯一声明表**（组 = 全局职责）。  |
| `iims_server/web/overview.py` | 397 | 首页「巡检总览」的取数与装配（**只读**，一行库都不写）。  |
| `iims_server/web/portal.py` | 326 | 首页门户层的取数与装配（**只读**，一行库都不写）。  |
| `iims_server/web/rendering.py` | 118 | Jinja2 模板装配与公共上下文。  |
| `iims_server/web/routes_admin.py` | 728 | 管理页面：用户管理、项目授权、审计查询（同一个 router，三组路由三个能力）。  |
| `iims_server/web/routes_agent.py` | 188 | iims_server/web/routes_agent.py — 主机上报通道的 HTTP 入口（``/api/agent/*``）。  |
| `iims_server/web/routes_ai.py` | 370 | AI 解读 JSON 端点（2026-11-19 规划稿 S2）：告警 / 待办的「AI 解读」生成与缓存。  |
| `iims_server/web/routes_alert_pages.py` | 981 | 告警管理页面路由（v1.1 F1/F3）。  |
| `iims_server/web/routes_alerts.py` | 323 | 告警状态管理（B8）与趋势数据（B9）的 JSON API。  |
| `iims_server/web/routes_api_stats.py` | 191 | 接口调用分析看板（项目级）：每日接口调用排名（频次 / 平均响应时间 / P95 / 失败信号）。  |
| `iims_server/web/routes_auth.py` | 1009 | 登录 / 登出。  |
| `iims_server/web/routes_bundle.py` | 755 | 配置包导入页面：上传 → 预览 → 按项目选模式 → 落库（S2 Task 13）。  |
| `iims_server/web/routes_cmdb.py` | 494 | CMDB 资产台账：`/projects/{project_id}/cmdb`（列表 + 详情 + 编辑 + 同步 + 关系 + API）。  |
| `iims_server/web/routes_db_tools.py` | 576 | 数据库结构对比工具的路由（**只读**：不执行任何变更）。  |
| `iims_server/web/routes_deploy.py` | 553 | 项目部署管理页面。 |
| `iims_server/web/routes_deploy_cmdb.py` | 219 | 项目 CMDB 的四类部署台账与派生拓扑。 |
| `iims_server/web/routes_email.py` | 878 | 邮件令牌驱动的匿名页面（迁移 0049：D3 ``/email/verify`` 邮箱核验 + D4 密码重置； 迁移 0050：限流账本落库，Issue #6 A1）。 |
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
| `iims_server/web/routes_projects.py` | 1636 | 项目页面：`/projects`（列表 + 新建）与 `/projects/{project_id}`（详情 + 改名 + 启停 + webhook + 删除）。  |
| `iims_server/web/routes_rocketmq.py` | 609 | RocketMQ 集群管理：`/projects/{project_id}/rocketmq`（列表 + 增删改 + 凭据 + JSON API）。  |
| `iims_server/web/routes_slow_sql.py` | 703 | 慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细 + **实时审计**。  |
| `iims_server/web/routes_sync_check.py` | 516 | 数据对账页（项目级）：MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账。  |
| `iims_server/web/routes_system_smtp.py` | 299 | 系统设置-邮件通道（迁移 0049 的 D2 部分）：系统级 SMTP 的配置与测试入口。  |
| `iims_server/web/routes_table_stats.py` | 187 | 数据库表空间一览（项目级，只读）：最近一轮巡检的表记录数与存储空间明细。  |
| `iims_server/web/routes_targets.py` | 737 | 应用巡检页面：`/projects/{project_id}/targets`（列表 + 增改删 + 批量）。  |


## 对外接口

| 公开函数/类 | 所在模块 | 用途 |
|---|---|---|
| `create_app` | `app.py` | 构造 FastAPI 应用实例，`asgi.py` 调用以暴露 `app` 对象 |
| `render` | `rendering.py` | 渲染模板，自动注入 `user`/`csrf_token`/`capabilities` |
| `get_current_user` | `deps.py` | 解析会话 cookie → 当前用户；失败抛 `NotAuthenticated` |
| `get_scope` | `deps.py` | 当前请求的行级可见范围——**唯一**来源（防线 2） |
| `get_roles` | `deps.py` | 当前用户的 `{project_id: role_code}` 映射 |
| `get_capabilities` | `deps.py` | 给模板决定"显示哪些入口"用；**不是**权限校验 |
| `check_csrf` | `deps.py` | 会话内 CSRF 比对；不通过 → 400。全仓唯一的比对点 |
| `require` | `deps.py` | 把能力绑进依赖，校验发生在依赖解析期 |
| `require_project` | `deps.py` | 项目级能力依赖：`project_id` **只从路径参数取** |
| `register_filters` | `filters.py` | 把四个过滤器注册到 Jinja2 Environment |
| `visible_sections` | `nav.py` | 按能力裁出本次请求该渲染的导航组 |
| `build` | `overview.py` / `portal.py` | 装配首页总览 / 门户上下文（两个模块各有一个同名函数） |

## 关键约束

1. **单 worker 部署**：调度器是进程内状态，多 worker 会重复触发；SQLite 单写者也配单进程。`app.py` 的 `lifespan` 在启动期执行数据对账与定时采集调度器，两件事都是尽力而为。
2. **CSRF 双提交 + 签名**：登录前没有会话可绑定，`routes_auth.py` 的登录页 CSRF 用 cookie 里放签名过的随机串 + 表单里放同一个值，POST 时两者都要通过。会话 cookie 属性：`HttpOnly` + `SameSite=Lax` + 经 HTTPS 时 `Secure`（由 `IIMS_COOKIE_SECURE` 环境变量控制）。
3. **404 口径统一**：越权与不存在返回字节一致的 404 页，不泄露存在性。各 `routes_*.py` 的 `_not_found` 函数渲染与 `app` 层 `PermissionError` 处理器完全相同的 404 页。
4. **密码/密文/密钥永不进入模板上下文**（规格 §12 第 2 条）。`rendering.py` 的 `render()` 函数是唯一的上下文注入点，`deps.py` 的 `get_scope` 是行级可见范围的唯一来源。
5. **`routes_agent.py` 是 CSRF 校验的唯一例外**：主机上报通道使用逐台令牌鉴权，请求不携带 cookie，不存在 CSRF 面；该模块**绝不**回退到 cookie 会话。
6. **路由注册顺序**：`create_app` 中 `include_router` 的调用顺序决定匹配优先级；`routes_inspection.py` 的 `/runs/{run_id}` 路径里没有 `project_id`，不能走 `deps.require_project()`，需先通过 `executor.get_run(run_id, scope)` 做 DAO 行级过滤。

## 依赖关系

`web` 包依赖 17 个同级包：`bundle_import`、`collector`、`core`、`coreenv`、`dao`、`db_tools`、`deploy_adapters`、`deploy_ledger`、`k8s_verdict`、`llm`、`models`、`rbac`、`reporter`、`smtp_settings`、`system_mailer`、`timeseries`、`weekly_report`。被根包 `(root)` 依赖。

关键依赖路径：
- `deps.py` → `rbac`（`rbac.scope_for_user` 构造行级可见范围）、`rbac.GLOBAL_ROLE_CAPABILITIES`（导航组标题取职责中文名的权威数据源）。
- `routes_auth.py` → `smtp_settings`（邮件通道就绪判断）、`system_mailer`（发送验证/重置链接）。
- `routes_ai.py` → `llm`（大模型调用）、`doris_target.py`（解密口令 → core 模型，供慢 SQL 实时审计页使用）。
- `overview.py` / `portal.py` → `dao`（只读取数，一行库都不写）。
- `rendering.py` → Jinja2 Environment（全局过滤器注册）；`filters.py` 的 `register_filters` 在应用装配期调用。

## 改动指引

**新增路由文件**：在 `iims_server/web/` 下创建 `routes_<domain>.py`，在 `app.py` 的 `create_app` 中 `app.include_router` 注册。文件内部按"页面 / 写操作 / JSON API"三段分节，写操作路由必须调用 `deps.check_csrf`（`routes_agent.py` 的令牌鉴权是唯一例外）。

**新增模板变量**：在 `rendering.py` 的 `render()` 函数中注入，或在路由函数中通过 `render()` 的 `extra` 参数传入。公共上下文（`user`、`csrf_token`、`capabilities`）由 `render()` 自动从 `request.state` 注入，调用方显式传的优先。

**新增能力位**：在 `rbac` 包的 `GLOBAL_ROLE_CAPABILITIES` 中声明，`deps.py` 的 `require()` 函数会自动将其绑进依赖。`nav.py` 的 `visible_sections()` 按能力裁剪导航组，模板只负责遍历，不再写 `if`。

**修改鉴权逻辑**：`deps.py` 是唯一构造 `Scope` 的地方（规格 §5.2 防线 2），路由层禁止自行拼接 `project_id` 列表。`get_scope` 是行级可见范围的唯一来源，`get_principal_scope` 是 OpenAPI Token 版的同源实现。

**CSRF 令牌获取**：`routes_ai.py` 和 `routes_alerts.py` 的 JSON API 写路由使用 `X-CSRF-Token` 头优先、body 字段兜底的口径，两者都缺 → 400。页面路由的 CSRF 由 `deps.check_csrf` 统一校验，不通过 → 400。
