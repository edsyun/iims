# 分层与模块清单

> 本文是 [`AGENTS.md`](../../AGENTS.md) 的子文档（AGENTS.md §3 只留三行摘要）。
> 边界与硬约束见 AGENTS.md §2。2.0.0 起只保留服务端：原 `iims` 包已并入 `iims_server`，仓库只有一个 Python 包。

```
iims_server/
  __init__.py   版本号唯一来源
  core/         纯 Python 巡检层（边界见 AGENTS §2）
  其余模块      服务端（FastAPI + SQLite + 服务端渲染）—— 唯一可运行入口
```

## 1. `iims_server/core`（纯 Python 巡检层；**服务端复用它的能力**）

| 模块 | 职责 |
| --- | --- |
| `models` | HTTP 检查项的数据模型 |
| `checkers` | HTTP、DNS、证书三类检查；`system_of()` 推导「系统名」 |
| `engine` | HTTP 巡检编排：分批 10 + 批间休眠 1s |
| `inspection_runner` | HTTP 与 DB **共用**的并发编排：分批、协作式停止、进度、顺序汇总 |
| `report` | 自包含 HTML 报告（**唯一报告格式**）；`report_filename()` / `report_date_of()` / `safe_name_component()`；`render_html()` 的 keyword-only 可选分区 `flink_report` / `rocketmq_report` / `k8s_report`（`_k8s_card` / `_k8s_section`，K19b「待人工确认」独立成区块），不传时输出逐字节不变；K8s 分区与 K7/K25/K27/K28 的 S2 装配出口守卫在 `tests/test_report_k8s.py` |
| `share` | 分享文案 + 飞书 webhook |
| `db_models` | 数据库实例模型；`SUPPORTED_KINDS` / `KIND_LABELS` |
| `db_checkers` | 按 `kind` 分派；`check_db_instance(instance, _connect=…)` 是可注入假连接的入口 |
| `db_engine` | DB 巡检编排：并发 4，不分批不休眠 |
| `db_config` | 数据库配置读写；`DATA_DIR` 是刻意保留的 monkeypatch 点 |
| `config` | 路径与阈值常量、**项目作用域**（`active_root()` / `scoped_root()` / `reports_dir()`） |
| `projects` | 项目注册表、按系统初始化、旧数据分发、`create_project()`（**唯一写入点**） |
| `storage` | 数据存储目录设置：布局、校验、`apply()` 同步所有路径持有者 |
| `project_bundle` | 配置包加密导出/导入、三种冲突模式、备份；`seal_envelope()` 是"内存出包"的**公开**入口（服务端导出路由用它，不碰私有 `_seal`）。`BundleProject.hosts_known` 区分"包带主机清单"（权威，`overwrite` 整组替换）与"包不管主机"（**不动**本地主机） |
| `secrets` | 字段级加密（scrypt + AES-256-GCM，`record_aad()` 构造 AAD） |
| `auth` | 登录密码 PBKDF2 哈希（含可注入的 `ITERATIONS`，供测试调低） |
| `slow_sql_format` | 展示格式化：**0 = 不可得 → 「-」** |
| `slow_sql_thresholds` | 慢 SQL 展示分档的**全站唯一来源**（青/黄分界 = `DB_SLOW_SQL_DEFAULT_SECONDS` 换算 1000ms；`5s` 是唯一新增数字）——日报与 Web 页共用，放 core 让服务端单向引用 |
| `slow_sql_view` | 慢 SQL 展示模型：日报 HTML 与 Web 页**唯一共享**的装配层（纯函数；分档 / 趋势涨跌 / TopN 口径单源，markup 各端自理） |
| `log_view` | 日志监控展示装配（纯函数、无 IO）：分区日解析与夹紧（`[今天-30, 今天]`）、错误率、24 小时堆叠序列（Top 4 应用 + 其他）、原因 Top（占比按当日错误总数）、失败 API、"业务噪音"**打标签不减计数**、正文脱敏（手机号 / 身份证 / 口令键值 / Bearer / **引号包裹的口令字面量**）、keyset 游标。输出**全部 JSON 安全**（`datetime` 折成文本），页面与 JSON 接口共用同一份数据。还承载**快照与实时通道的口径单源 SQL**（`LOG_SUMMARY_SQL` / `LOG_REASONS_TOP_SQL`，2026-11-13）：`log_query` 注册它们走 guard/缓存，巡检采集器直接用同一文本——改口径只能改这里。2026-11-14 新增 **ngx 段**（入口看板，`routes_ngx` 专用）：`last_upstream_segment` / `last_upstream_number`（`upstream_*` 官方多值语义——组内逗号、跨组 ` : ` 分隔，取最后一组最后一段 = 最后一次实际响应）、`mask_ip`（展示层 IPv4 留前两段，明细只在库内）、`build_ngx_summary/hourly/routes/top_uris/status/peak`（"不可得"一律 None ≠ 0） |
| `slow_audit_view` | 慢 SQL 实时审计展示装配（纯函数）：窗口 today/7d/30d 自然日对齐、阈值夹紧（100~60000ms）、Top 归一（占比分母=当日总数）、趋势补零、`time` 游标（**微秒保留**，截秒会丢同秒其余行）；语句脱敏复用 `log_view.mask_sensitive` |
| `db_metrics_history` | `Slow_queries` 跨轮差分的 JSONL 基线读写（纯函数、显式 path）；**先 read_baseline 再 append_snapshot**，顺序反了增量恒为 0 |
| `host_thresholds` | 主机容量阈值的**唯一来源**（内存 80%、磁盘按容量分档 85/80、70% 警戒档）与 `host_verdict()` 结论函数 |
| `host_overview` | 主机资源监控一览表的**行装配唯一实现**（报告区块与 Web 监控页共用；单元格 `{text, cls, title}` 在这里算好，模板零阈值零格式化；「未采集」与「无」是两个不同 class） |
| `trend_chart` | 日报趋势图 **inline SVG** 渲染（v1.1 趋势基线；纯 Python 坐标计算，不引第三方 JS） |

版本号规则在包根 `iims_server/__init__.py`（`version_string()` / `version_tuple()`，见 AGENTS.md §2 第 7 条）。

## 2. 独立 CLI（已移除，历史占位）

2.0.0 起独立 CLI 与 `python -m iims` 入口已删除，定时任务改由服务端内置调度器承担。
`iims` 包也在 `feature/core-merge` 中删除：版本号与引擎均归 `iims_server`。

## 3. `iims_server/`（服务端，唯一入口，主动开发中）

### `web/`

| 模块 | 职责 |
| --- | --- |
| `app.py` | FastAPI 装配 + 横切关注点：会话解析、异常 → 303/404、静态、`/healthz`、`/readyz` |
| `asgi.py` | 正式生产 ASGI 入口（uvicorn 加载的模块级 `app`；与 `smoke_app.py` 的守门口径互为对照） |
| `deps.py` | 依赖注入：连接 / 当前用户 / `Scope` / 能力校验 / CSRF / `client_ip`。M2 起每请求装配**全局职责 + 严格模式**（`strict = mfa_mode=enforced`），并缓存 `request.state.global_role` / `strict`；`require_any` 支持"任一能力"页面（审批记录），`require_recent_reauth` 是高风险操作的 5 分钟闸门 |
| `rendering.py` | Jinja2 装配 |
| `filters.py` | Jinja2 全局过滤器（主机监控展示层格式化 4 个：`format_bytes` / `format_duration` / `verdict_for` / `worst_state`；阈值判定只引用 `core.host_thresholds`，不另写一套） |
| `routes_home.py` | `/`、`/me`、`/about`；首页总览的权限与渲染（取数全在 `overview.py`）。`/me` 另有 `POST /me/email`（迁移 0049 D3，邮箱绑定唯一写入口）：通道门禁 `_mail_channel_ready` → 换绑 `require_recent_reauth`（首绑免）→ `smtp_settings.validate_email_address` 格式校验 + `users.normalize_email` 规范化 → 唯一性明确提示（登录后页面无匿名枚举面）→ 重发冷却 5 分钟 → 签发 `verify_email` 令牌（库里只存 HMAC 哈希）→ `absolute_site_link` 组链接发信；base_url 缺失/非法 = 保存请求不发信（令牌已入库、冷却已生效）；审计 `email_bind_requested` 只记用途/域名/sent。`/me` 邮箱展示走 `rendering.mask_email` 打码（防肩窥） |
| `overview.py` | 首页总览**只读装配**：KPI / 项目构成 / 结论分布 / 主机水位 / 报告趋势 / 需要关注 / 最近巡检动态。`build(scope, conn, …)` 是唯一入口——**它不是路由**，不碰 `Request`、不读 `request.state.roles`（角色显示由路由层自己拼，与 `routes_projects._project_row` 同款），可见性只认传进来的 `scope`。图表是**服务端渲染的 inline SVG**（不引第三方 JS、不发额外请求）；拿不到就显示「—」，绝不拿 0 冒充 |
| `routes_auth.py` | `/login`、`/logout`（含历史 root-path cookie 清理，见 §4 第 5 条）；M2 加 `/reauth`：高风险操作的 5 分钟再鉴别（密码 + 当前第二因子，只给当前会话续窗） |
| `routes_admin.py` | `/admin/*`：用户 / 授权 / 审计（能力**逐条**挂路由：`MANAGE_USERS` / `MANAGE_GRANTS` / `VIEW_AUDIT`）。MFA 重置在准备模式保留旧超管直接入口，其余走审批申请 |
| `routes_governance.py` | **职责分离（M2）**：`/admin/duties`（安全管理员发起职责/管理账号变更申请）、`/admin/approvals`（系统管理员审批并执行；安全管理员可看）、`/admin/projects`（最小管理投影 + 新建/删除注册）、`/admin/identity`（组合鉴别参数；向弱方向调整生成审批）。写路由全部过再鉴别；页面不碰业务数据 Scope |
| `routes_projects.py` | `/projects`：项目列表、详情、增改删、启停、webhook；**SMTP 配置卡片**（`_smtp_context`，v1.1.3 Web 配置入口）与 `webhook/test`、`smtp/test` 两个测试端点；**AI 大模型卡片**（`_llm_context` + `POST /projects/{id}/llm`，`EDIT_PROJECT`）只做项目级模型选择（凭据全局只存一份） |
| `routes_targets.py` | `/projects/{project_id}/targets`：HTTP 检查项增改删 + 批量 |
| `routes_instances.py` | `/projects/{project_id}/instances`：数据库实例增改删 + 批量；**慢 SQL 分析窗口**全局配置端点（`POST …/slow-sql-window`，`EDIT_PROJECT` + 审计 `set_slow_sql_window`，全局动作 project_id 留空；executor 现读后传给采集层，**core 绝不读 app_setting**） |
| `routes_bundle.py` | `/projects/import*`：配置包上传 → 预览 → 按项目选模式落库 |
| `routes_inspection.py` | 巡检轮次（S3）：启动 / 停止 / 详情 / 状态轮询 / 报告下载 + 历史按日报告。`/runs/{run_id}` 路径里**没有** `project_id`——先 `get_run(run_id, scope)`（DAO 行级过滤）再按行里的 slug 判能力。**实时明细进度**（2026-11-22）：`status.json` 运行中把计数切到 executor 内存注册表（旧键形状不变）并追加 `phase` / `items` 明细键；详情页运行中用注册表快照初始渲染 + JS 每 3s 重建（`textContent` 建 DOM，名称用户可控），终态从 `item_result` 渲染同一形状 |
| `routes_monitoring.py` | 主机监控**页面处理**（列表 / 对比 / 新建主机；GET 渲染 + POST 重定向）。写操作在 `_forms`、报告与 API 在 `_reports`、视图装配在 `_views`——拆分缘由见 [`split-routes-monitoring.md`](split-routes-monitoring.md) |
| `routes_monitoring_forms.py` | 主机监控**写操作**：增删改 / CSV 导入 / 凭据 / agent 令牌 / 采集触发 / 定时配置 |
| `routes_monitoring_views.py` | 主机监控**视图装配**（含主机资源监控一览表：行装配调 `core.host_overview`，模板零阈值零格式化） |
| `routes_monitoring_reports.py` | 主机监控**报告 + JSON API**：监控报告 / 周报表导出与预览、主机列表 / 详情 / 指标 API |
| `routes_slow_sql.py` | 慢 SQL 监控（项目级汇总 + 单实例历史明细 + **实时审计** `/slow-sql/audit` + `/audit.json`，2026-11-13）：页面 + JSON API，全走 `VIEW_REPORTS`；历史装配调 `core.slow_sql_view`，实时审计调 `core.slow_audit_view` + `log_query`（Doris `__internal_schema.audit_log`）。两通道不合并的理由与页签样式见模块 docstring。**路由顺序承重**：`audit` / `audit.json` 与**明细 `.json`** 都必须排在 `/slow-sql/{instance_id}` 动态段之前，否则被当实例 UUID 吞掉（明细 `.json` 曾真被吞成死路由，见下方第 6 条）。404 必须显式置 `response.status_code`（`render()` 不收 status 参数） |
| `routes_logs.py` | 日志监控（项目级，`/projects/{project_id}/logs` + `/logs/live`）：页面 + JSON，全走 `VIEW_REPORTS`；装配调 `core.log_view`。**首屏走快照通道**（读 `log_error_snapshot`，一次 Doris 查询都不发；快照按"默认租户 + ERROR"口径采集，筛选不符时退回 `not_loaded`），点「载入实时数据」才查 Doris——单 worker 下把生产查询塞进首屏会拖慢全站；状态机 `no_instance / not_loaded / busy / failed / empty / ok` **各自文案**，"拿不到"一律不显示 0 |
| `routes_ngx.py` | **入口看板**（项目级，`/projects/{project_id}/ngx` + `/ngx/live`，2026-11-14）：OpenResty 访问日志的用户访问统计 / 接口性能 / 并发监控，数据源 `demo_db.log_ngx_access`（入口 `edge_json` → Vector Doris Sink，链路见 `docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md`）。装配调 `core.log_view` 的 ngx 段（多值取值 `last_upstream_segment`、IP 打码 `mask_ip`）；查询走 `log_query` 白名单 `ngx.*`（六条，全带 `gen_day` 分区裁剪）。沿用 routes_logs 全套纪律：首屏不查库、五状态各自文案。**口径脚注写死在模板**：仅经入口流量（R9，直连 :8642 不在表内）、IP 级访客（日志无登录身份）、UV 待 V8（SNAT）确认、并发为事后口径不冒充实时。**不取 project `scope` 参数的说明**：`log_ngx_access` 无项目维度，不是 §2.9 所约束的"项目作用域查询"；sqlite 侧项目/实例查询照常带 `scope` |
| `routes_alert_pages.py` | 告警管理**页面**（v1.1 F1/F3）：列表（筛选 + 分页 + 批量状态流转）、详情、趋势页（多指标折线 7/30 天）、**告警规则设置页** `/alerts/rules`（v1.1.2；路由顺序必须先于 `/alerts/{alert_id}`）。趋势页三种对象：主机 / 数据库实例 / **Flink CDC 链路**（`scope=flink_link`，指标白名单与中文标签只认 `timeseries.FLINK_TIMESERIES_METRICS` / `FLINK_METRIC_LABELS`）。阈值带只对主机指标生效，只用 `core.host_thresholds` 既有常量 |
| `routes_alerts.py` | 告警状态（B8）与趋势数据（B9）的 **JSON API**：读 `VIEW_REPORTS` / 写 `RUN_INSPECTION`；写路由全部 `check_csrf`（令牌 `X-CSRF-Token` 头优先）；错误格式锁定 `{"error": {code, message}}`（契约 `docs/designs/v1.1-api-spec.md`） |
| `routes_db_tools.py` | `/projects/{project_id}/db-tools*`：数据库结构对比（页面 / 库下拉 JSON / 对比 = `VIEW_REPORTS`；保存与下载变更脚本 = `POST+CSRF+EDIT_PROJECT` / `VIEW_REPORTS`）。**只读**：没有任何修改被对比库的代码路径 |
| `routes_agent.py` | `/api/agent/*`：主机上报通道的 HTTP 入口（3 条，见下）。鉴权是**逐台令牌**（`Authorization: Bearer`），**不认 cookie 会话**，是全仓唯一**不调 `check_csrf`** 的写路由 |
| `routes_flink.py` | Flink CDC 链路管理（v1.1.4）：列表页 / **单链路详情页** / 新建 / 编辑 / 删除 / 启停 / 凭据保存 + JSON API。三段路由（页面 / 写操作 / API）合在一文件（规模较小）。详情页把两条车道分开读：`flink_check`（轮次判级 + 告警 + 处置）与 `flink_metrics`（定时裸数值，页面不自行判级）；历史趋势走 `/trend?scope=flink_link`，不另起一套。全部写路由 `check_csrf`；凭据**绝不回显**（只显"已设置/未设置"二态） |
| `routes_rocketmq.py` | RocketMQ 集群管理（v1.1.5）：与 `routes_flink` 同构的页面 / 写操作 / API 三段（无集群详情页，列表 + 编辑两页）。表单层的**格式校验**（端点 `host:port` 1-65535、URL `http(s)://` 前缀）在这里做——DAO 只拆分不校验；凭据保存失败**原地重渲染**并带 DAO 的可操作中文原因（不重定向 `?error=`）；凭据两个密文字段（KubeSphere token + Dashboard 密码）**任一非空**即显「已设置」。全部写路由 `check_csrf`，密文**绝不回显** |
| `routes_k8s.py` | K8s 集群管理（0024 迁移 / `k8s_verdict` 表契约）：列表 / 新建 / 编辑 / 增删改 / 启停 / 凭据保存 + `/k8s/api/clusters` JSON API，三段同文件（与 `routes_flink` 同构）。列表页只装配**配置**（不做判级）；巡检结论在报告分区与轮次重建路径现算。三段式标识（预期为 0 / 对外入口）与 fail_keys 白名单的格式校验在表单层、DAO 只拆分；集群凭据密文只显「已设置/未设置」二态。全部写路由 `check_csrf` |
| `routes_cmdb.py` | CMDB 资产台账（0025 迁移）：与 `routes_k8s` 同构的三段路由（页面 / 写操作 / API 注释分节）。同步 / 关系 / 资产详情；静态段 `/cmdb/sync`、`/cmdb/relations*` 先于动态段 `/cmdb/assets/{asset_id}*` |
| `routes_deploy_cmdb.py` | CMDB 部署扩展页签（v2.1 M0051）：四类部署台账（应用/环境/产物/目标）与拓扑页（成功部署现算当前版本）；复用 `cmdb_ledger` 注册表与 D02 路径/引用校验，审计走 `change_deploy_*` 动作 |
| `routes_deploy.py` | 部署管理页面（v2.1 M0051，设计见子文档表 v2.1 设计稿）：模板 CRUD、需求单提交/审批/取消/过期、执行（`DEPLOY_LOCK` + 5 分钟再鉴别）、运行列表/详情/`status.json`（`no-store` + `after_seq` 增量）、回滚新建待审批单、健康检查触发；权限 `VIEW_REPORTS` / `EDIT_PROJECT` / `RUN_DEPLOYMENT` 分层，越权与不存在统一 404 |
| `routes_llm_settings.py` | 系统设置-模型设置（0038 迁移，`/settings/llm`）：大模型供应商与模型清单的页面管理（页面 / 写操作两段，无独立 JSON 段）。全部路由挂 `MANAGE_SETTINGS`（该能力位自 v1.0 预留、本页是第一个使用者；非超管 404）。API Key 三态（留空 = 不修改 / 勾选 = 清空 / 填值 = 加密写入），**明文与密文绝不回显**；测试连接照 `smtp-test` 口径（测已保存配置、`_TRANSPORT` 假传输可离线测） |
| `routes_system_smtp.py` | 系统设置-邮件通道（0049 迁移，`/settings/system-smtp`）：系统级 SMTP（密码重置 / 邮箱核验的发信通道）的配置与测试入口，只授予 system_admin（经 `MANAGE_SETTINGS`）+ 写动作再鉴别。密码三分支与项目级同款、**永不回显**；测试发送**失败也写审计**（系统通道是密码重置承重链路，detail 只记归类码与收件人个数）。发信服务在 `system_mailer.py`（单次短超时不重试、`send_system_mail` 返回归类结果、`valid_base_url` 校验 `IIMS_BASE_URL`） |
| `routes_email.py` | 邮件令牌驱动的匿名页面（0049 迁移 D3+D4）：**匿名可达**（点链接 / 忘记密码时没有会话），凭据完全由令牌明文承担（库里只存 HMAC 哈希），CSRF 复用 `routes_auth` 登录前双提交模式，每条响应显式 `Cache-Control: no-store` + `Referrer-Policy: no-referrer`。**D3 `/email/verify`**：GET 确认页**不查库**（不给令牌枚举 oracle）、POST 原子消费（`dao.tokens.consume`）→ 快照地址仍唯一可用 → `set_email` + `mark_email_verified`；换绑成功向**旧**邮箱发变更通知（best-effort，正文不含新地址）；过期/已用/被替换/篡改 → **统一**中文失败页。**D4 `/forgot-password` + `/reset-password`**（自助重置匿名闭环）：申请页统一文案 + 不发信路径陪跑哈希（`auth.decoy_password_derivation`）防枚举、IP+邮箱双维落库限流（迁移 0050 `rate_limit_hit`，15 分钟 5 次、重启保留，`dao.rate_limit` 读写）、重发冷却 5 分钟、通道门禁与 base_url 缺失拒发；重置页 GET 查库**不消费**令牌、提交时**单事务**原子消费（`consume_in_tx`）+ 改密（`set_password_in_tx`）+ 吊销全部会话与 API Token（MFA/恢复码/credential_version/email_verified_at 不动），资格复核含停用/换绑/提权（统一失败页），改密通知邮件 best-effort。`/me` 的绑定入口在 `routes_home.py`（`POST /me/email`：通道门禁 → 换绑再鉴别 → 格式/唯一性 → 重发冷却 5 分钟 → 签发 `verify_email` 令牌 → `absolute_site_link` 组链接发信；base_url 缺失时保存请求不发信） |
| `routes_ai.py` | AI 解读端点（2026-11-19/22）：`POST /projects/{id}/ai/interpret`（告警 / 待办点按解读，24h 同键缓存）与告警详情「慢 SQL 深度诊断」`POST /projects/{id}/alerts/{alert_id}/slow-sql-diagnosis`。全挂 `VIEW_REPORTS`；纯缓存写入非状态变更、**不写审计**；未配置模型时零连库降级 |
| `routes_ops_todo.py` | 运维待办闭环（2026-11-13，0029/0030）：列表 / 认领 / 关闭。读 `VIEW_REPORTS`、写 `RUN_INSPECTION`（与告警状态流转同权限）；关闭必填处置说明、双开页面 stale 认领回 flash 不报错 |
| `routes_api_stats.py` | 接口调用分析看板（2026-11-17，0032）：夜间聚合数据的排名（默认按 P95 倒序）/ 失败分类 / 三类数据质量脚注。**首屏零 Doris**；手动补算是唯一写操作（`EDIT_PROJECT` + 审计） |
| `routes_sync_check.py` | 数据同步对账（2026-11-18，0033）：MySQL → 腾讯云 TDSQL-C（DTS）的每日对账——页面 / 写操作两段，**首屏零源/目标库**，投影掉密文；历史列表按对账目标日 `?day=YYYY-MM-DD` 筛选（非法日期当"没筛"） |
| `routes_table_stats.py` | 表空间一览（2026-11-19）：GET-only 两段（页面 + JSON），读 `latest_completed` 轮次的 item_result 快照——**首屏零真库**；坏形状还原单源 `db_models.table_stats_from_detail`、值→文本单源 `core/table_stats_format` |
| `portal.py` | 首页门户上半屏**只读装配**（2026-11-21）：行动三卡（待办/告警/系统消息）跨项目聚合 + 默认项目工作区/平铺卡。消息卡消费 `system_health` 必须**自行过滤 scope**——项目级键按 `scope.allows`、四个全局键仅超管、未知键形态按全局键对待（fail-closed） |

模板与本地 CSS 同目录（`web/templates/`、`web/static/`）。

**路由注册顺序有硬要求**（Starlette 线性首命中，两条都由用例钉住）：

1. `routes_bundle` 的 router 必须**先于** `routes_projects` 注册
   （`/projects/{project_id}` 会吞掉 `/projects/import`），由出口套件第 12 条钉住；
2. `routes_monitoring` **内部**：`/monitoring/hosts/new`、`/monitoring/hosts/import`、
   `/monitoring/hosts/batch` 这些**静态段**必须写在 `/monitoring/hosts/{ip}` **之前**，
   否则 `new` / `import` / `batch` 会被 `{ip}` 吞掉（症状是"新增主机页 404"）；
3. `routes_flink` **内部**：`/flink/new` 必须写在 `/flink/{link_id}`（详情页）**之前**，
   否则 `new` 会被当成链路 id（由 `tests/test_flink_pages.py` 的 HTTP 用例钉住）。
   冒烟脚本里有一条专门 GET `/monitoring/hosts/new` 的检查守着它。
4. `app.py` 里 `k8s_router` / `cmdb_router` 依次插在 `rocketmq_router` **之后**、
   `alerts` **之前**（`app.py:234-242`）：路径都比 `/projects/{project_id}` 多一段，
   不与通配冲突，顺序只为阅读一致；`routes_cmdb` **内部**的静态段 `/cmdb/sync`、
   `/cmdb/relations*` 必须先于 `/cmdb/assets/{asset_id}*`（同第 2、3 条的理由）。
5. `routes_logs` **内部**：`/logs/live`（静态段）目前与 `/logs` 同级、不冲突；但只要将来
   加"单条日志详情"`/logs/{log_id}`，`live` 必须写在它**之前**，否则 JSON 接口会被当成
   `log_id=live` 吞掉（与第 3 条同一个坑）。
6. `routes_slow_sql` **内部**：`/slow-sql/audit` 与 `/slow-sql/audit.json`（静态段）必须
   写在 `/slow-sql/{instance_id}` **之前**，否则 `audit` 会被当成实例 UUID 吞掉（UUID
   校验不过 → 404）。由 `tests/test_server_routes_slow_sql_audit.py::test_audit_route_is_not_swallowed_by_instance_detail`
   钉住（2026-11-13，与第 3 条同一个坑的第二次出现）。
   **同坑的第三次出现（2026-11-22 修复）**：明细页 `/slow-sql/{instance_id}` 曾注册在
   `/slow-sql/{instance_id}.json` **之前**——`{instance_id}` 匹配含点号的任何字符串，
   `.json` 端点成了**不可达死路由**（且路由体还漏传 `scope` 首参必 500；离线用例只打
   "非法 uuid → 404"分支所以一直全绿）。已对调顺序；JSON 形状由
   `test_server_slow_sql_api.py::test_slow_sql_detail_json_with_project`
   （**真实实例 uuid** 打到 DAO 调用）钉住。教训：**任何"字面量段 + 动态段"同前缀的路由，
   字面量必须在前；守卫用例必须走到真实处理路径，只测校验分支等于没测。**
7. `routes_deploy` **内部**：`/deploy/orders/new`（静态段）先于 `/deploy/orders/{order_id}`、
   `/deploy/runs`（列表）先于 `/deploy/runs/{run_id}`（详情与 `status.json`）——同一个坑的
   部署域版本；`cmdb_deploy_router` 与 `deploy_router` 在 `app.py` 里依次注册在既有 CMDB
   路由之后（多一段静态前缀，不与通配冲突）。

**监控路径必须在项目作用域下**：`deps.require_project` **只从** `request.path_params["project_id"]`
取项目 id（见 `deps.py` 的说明），路径里没有这个占位符的路由**每个请求都是 500**——
`routes_monitoring.py` 最初写成裸的 `/api/monitoring/*` 就是这么全挂的。
护栏：`tests/test_server_web_monitoring.py::test_every_monitoring_route_is_project_scoped`。

### `dao/`（**行级 scope 强制**，见 AGENTS.md §2 第 9 条）

`alert_records`（告警记录 + 抑制判定 `is_suppressed`，抑制窗口 1h/6h/12h/24h、默认 12h）/
`alert_rules`（告警规则：`DEFAULT_THRESHOLDS` = 主机磁盘/内存/CPU + 连接数存量档 + 主从延迟 +
慢 SQL 条数 + 证书天数 + 三类中间件的派生纯阈值指标，
项目级自定义走 `set_rules` 批量接口单事务写入；引擎读档统一走 `get_threshold_or_none`，缺档整档跳过）/
`alert_snapshots`（0037 告警慢 SQL 明细快照，`alert_id` 主键 + FK 级联随 `alert_records` 删、
刻意不登记 retention）/
`audit`（含 `record_in_tx`：M2 审批执行要求"状态 + 变更 + 审计"同事务）/
`approvals`（0041 审批记录：申请/审批/执行共用一行，`payload_hash` 绑定参数版本；
状态 `pending/executed/rejected/expired`，过期惰性标记；**不登记 retention**——审批证据与审计同寿命）/
`global_roles`（0041 `user_global_role`：`PRIMARY KEY(user_id)` = 一人一职责；
`count_valid` / `is_valid_holder` 是"最后一名有效职责人员"的唯一判定）/
`api_tokens`（0031 OpenAPI 令牌，只存 sha256、明文只在创建响应出现一次）/
`mfa`（0040 组合鉴别四表：`user_mfa_factor` / `mfa_recovery_code` / `mfa_challenge` / `mfa_bind_permit`。
只放 SQL 与事务边界，策略在顶层 `mfa.py`。三处非显然约定：①`user_mfa_factor` 同时有
`secret_enc`（已确认）与 `pending_secret_enc`（候选）——"更换验证器"要能中途失败而旧因子继续有效；
②`last_used_step` 的消费是 `UPDATE ... WHERE last_used_step IS NULL OR last_used_step < :step`，
先 SELECT 再 UPDATE 会让同一验证码换两个会话；③`activate_binding` 把确认用的时间步一并落库，
否则绑定完的码能在同一 30 秒窗口里再登录一次。过期清理由 `retention` 调 `delete_expired`
（保留 1 天宽限）但**不并入 `deleted` 字典**——那个键集是既有审计契约）/
`ai_advice`（0034 慢 SQL AI 建议，90 天）/ `ai_diagnosis`（0037 慢 SQL 诊断缓存，只缓存 ok 行）/
`ai_interpretation`（0034 AI 解读 24h 缓存，`run:<id>` ref_key 刻意无外键）/
`flink_links`（Flink CDC 链路配置 + `flink_check` 巡检结论 + `flink_metrics` / `zk_metrics` 定时车道裸指标；车道 a 边界由 `tests/test_flink_lane_split.py` 钉住）/
`rocketmq_clusters`（RocketMQ 集群配置 + `rocketmq_check` 轮次结论 + `rocketmq_metrics` 定时车道裸指标；车道 a 边界由 `tests/test_rocketmq_collect.py` 钉住；`list_checks_for_run` 供报告重建按轮次现取）/
`k8s_clusters`（0024 六表：`k8s_cluster` / `k8s_expect_empty` / `k8s_entry_service` / `k8s_cluster_credential` 配置与白名单，`k8s_check` **只存命中集、无 verdict 列** / `k8s_metrics` 只装裸值；`list_check_rows_for_run` 供报告重建按轮次现取，结论一律走 `k8s_verdict.derive_status()` 现算）/
`cmdb`（0025 迁移：资产台账与关系；按项目函数 `scope` 首位无默认）/
`log_api_daily`（0032 接口调用日聚合，`replace_day` 先删后写幂等、`api=''` 空路径组刻意照存）/
`host_agent`（`host_agent`：上报令牌哈希 + 单槽待采请求 + 心跳/上报时刻；**唯一一个
没有 `scope` 参数的函数是 `find_by_token_hash`**——鉴权时还没有项目身份，它按令牌哈希全局查一行）/
`host_monitor`（`host_assets` / `host_metrics` / `host_credential` /
`host_credential_override`）/ `inspection_runs` / `instances` / `item_results` /
`ops_todo`（0029/0030 运维待办：同对象**至多一行未结**的部分唯一索引 `idx_ops_todo_open`，
本轮 ok 自动关闭、resolved 后再 fail 插新行）/
`llm_settings`（0038 两张**全局**表：供应商 / 模型清单的函数**不接 scope**——与 `settings`
同款；项目级选择的两个函数照 §2.9 接 `scope` 首位无默认）/ `memberships` / `metric_timeseries`
（v1.1 时序表）/ `projects` / `scope`（`Scope` 本身）/
`sessions` / `settings` / `slow_sql_history`（慢 SQL 历史归档）/
`sync_check`（0033 对账链路 + run/明细，`pair_id` / `source_instance_id` 刻意无外键——
删实例/链路不静默带走配置与历史）/ `targets` / `users`。

⚠️ `host_assets` 的主键是 `(scope, ip)`，**没有 `id` 列**：写"取现有行"一律按这两列
（`SELECT id FROM host_assets` 曾让两个写函数 100% 抛 `OperationalError`，见 pitfalls）。

`host_credential_override` 是**稀疏**表（有行 = 主机级覆盖，无行 = 回退 `host_credential`）；
它的两个密文列 AAD 按 **ip** 绑定（`override_password_record_id` / `override_key_record_id`），
所以跨主机的密文搬运会响亮失败。删主机时它由**复合外键**级联清掉（`host_metrics` 没有外键，
那一张仍靠 `delete_asset` 显式删——两种子行的机制**不同**，别照搬）。

### 顶层模块

| 模块 | 职责 |
| --- | --- |
| `coreenv.py` | 装配期把 `core` 的路径全局绑到服务端数据目录（`core` 默认值面向独立运行形态，不绑会写进运维的家目录） |
| `secretstore.py` | 口令与 webhook 的**密文存取**；复用 `core.secrets`。**三个 AAD 构造点**，按秘密的归属维度选：`record_aad(record_id, project_id)` → `"<id>:<slug>"`（项目维度）、`core.secrets.user_aad(user_id, purpose)` → `"user:<id>:<purpose>"`（用户维度，M1 第二因子种子）、`core.secrets.system_aad(purpose)` → `"system:<purpose>"`（系统级，系统 SMTP 密码，迁移 0049）。用户/系统维度刻意带前缀：否则用户 id 与 slug 同形状时，"用户/系统冒充项目"的密文搬运在字节层面无法区分 |
| `totp.py` | **TOTP（RFC 6238）唯一入口**：6 位 / 30 秒 / `valid_window=1`（前后各一步）/ 20 字节 base32 种子（`pyotp` 拒绝 <112 bit 的种子，别用 16 字符示例值）；`qr_data_uri` 走 `segno` 出 SVG，不需要 Pillow。`verify()` 返回**命中的时间步**而非 bool——调用方要拿它做原子防重放 |
| `global_roles.py` | **职责分离（M2）的服务层与唯一写入点**：三类全局职责（`user_global_role`）的授予/撤销、审批申请/批准/拒绝、最后一名有效职责人员守卫、审计管理员项目角色互斥、策略变更"变弱需审批"判定、离线 `duty-grant/revoke`。审批执行在**一个事务**里落"申请状态 + 变更 + 审计"（`db.transaction` 不可嵌套，所以用各 DAO 的 `*_in_tx` 低层版本）。设计见 `docs/designs/2026-12-01-rbac-separation-design.md` |
| `mfa.py` | **组合鉴别的策略层**（M1，迁移 0040）：`login_requirement` 决定"给会话 / 进受限态 / 去绑定"三分支；两级失败计数（挑战级 + 账号级）、一次性绑定许可、恢复码摘要、`credential_version` 提升。**只放策略，不写 SQL 也不写审计**——SQL 在 `dao/mfa.py`，审计由路由层写（路由掌握 `ip` 与操作者，两处都写会让"哪条是真的"无解）。设计见 `docs/designs/2026-12-01-mfa-identity-design.md` |
| `system_mailer.py` | **系统级 SMTP 发信服务**（迁移 0049，密码重置 / 邮箱核验邮件的唯一发送端）：`send_system_mail` 单次短超时（30s）**不重试**、绝不抛异常（返回 `SystemMailResult` 归类结果）；配置读 `dao/system_smtp` 单行、密码解密后只在内存用一次。日志只记归类码 / 收件人个数 / 域名与 `type(exc).__name__`，**不记**地址明细与异常 `str`。`valid_base_url` 校验 `IIMS_BASE_URL`（借 `run_notice.absolute_link` 的完整校验语义）；`absolute_site_link` 组部署级链接（缺前缀补一次且只补一次，base_url 缺失/非法返回空串 → 调用方拒发整封邮件）。设计见 `docs/designs/2026-12-19-password-reset-email-design.md` |
| `llm_gateway.py` | **全仓唯一 LLM HTTP 出口**：OpenAI 兼容 `/chat/completions` + Anthropic Messages `/v1/messages`（`LlmConfig.api_format` 分派）；env `IIMS_LLM_*` 是它**唯一**的读取点（env-only 原语，页面配置的装配在 `llm_settings`）；失败不重试、七类中文原因、`_TRANSPORT` 注入点供离线测试、API key 只进请求头 |
| `llm_settings.py` | 大模型供应商配置域（0038）：`resolve_config(conn, project_id)` 是**页面优先、env 兜底**的唯一装配点（项目选择 > 全局默认 > env > 未配置）；API Key 密文 AAD = `record_aad(<provider id>, GLOBAL_AAD_SCOPE)`（`"__global__"` 是 slug 永不可能的保留值，**上线后不可改**）；表单校验纯函数 + 闭集常量（API 格式 / 输入类型 / 模型能力） |
| `ai_advisor.py` | AI 解读编排层（S1 摘要 / S2 告警·待办解读）：上下文装配 → `llm_redact` 脱敏 → `llm_gateway.chat` → `ai_interpretation` 缓存；未配置单向降级（S1 返回 None、S2 返回 unavailable），绝不拖垮巡检主链路 |
| `llm/`（包） | 慢 SQL AI 建议 / 诊断的**组包与校验**（`generator` / `diagnosis` / `config` / `client`）：提示词构造 + JSON schema 校验 + 文本脱敏纯函数，HTTP 出口统一走 `llm_gateway`（本包不自带第二套 HTTP/配置）；**core 绝不 import** |
| `llm_redact.py` | 出网脱敏两档的唯一来源：`public`（默认保守——自由文本键整体剥除 + 对象名代称化，别名映射只留内存）/ `internal`（内网保留全文）；凭据类键两档结构性剥除（第二道纵深） |
| `deploy_ledger.py` | 部署域内置模型注册表与文本/引用校验（v2.1）：`BUILTIN_MODELS` 六类台账字段闭集、`validate_deploy_text`（控制字符 + 部署模式凭据特征拒绝）、产物引用校验（只接受 `<deploy_root>/artifacts/` 下规范化相对路径） |
| `deploy_adapters.py` | 四类执行器适配器闭集（script/ansible/helm/kubectl）：`validate_spec` 参数与占位符校验、`build_invocation` 构造 argv/env/cwd/清理清单（`shell=False`、最小环境变量闭集、临时文件 0600）、日志上限常量；外部 CLI 只走 `IIMS_DEPLOY_*_BIN` 显式绝对路径 |
| `deploy_workflow.py` | 需求单域：快照冻结 + `spec_hash` 重算（只基于持久化快照）、审批/取消/过期状态机（条件 UPDATE + 同事务审计）、回滚点校验与 `create_rollback_order`（只新建待审批单） |
| `deploy_executor.py` | 部署执行：`DEPLOY_LOCK` 一次性交接（`_Handoff`）、worker 自开连接跑 `queued→running→终态` 状态机、日志清洗与批量落库（2000 行 / 256KiB 上限）、超时终止进程组、`reconcile_interrupted` 启动核对；`_post_terminal` 只在锁释放后调 `deploy_health.register_after_run` |
| `deploy_health.py` | 部署后健康检查三入口：`register_after_run`（终态登记 pending 行、幂等、真新建行才自动触发）、`trigger_inspection`（唯一入口既有 `executor.start_run_with_status`，`RunStart.skipped` 非空绝不关联轮次）、`sync_for_deploy_run`（页面读取惰性同步，ok/fail 不覆盖、无结果绝不冒充 ok）；六类映射复用既有唯一来源，模块自身不碰任何锁 |
| `slow_sql_diagnostics.py` | 告警慢 SQL **AI 深度诊断**的证据采集（系统代查）：实例既有凭据连库**只读白名单**（EXPLAIN FORMAT=JSON / SHOW / information_schema，禁 `EXPLAIN ANALYZE`、禁 `COUNT(*)`），模型**不连库**；超时预算 `SLOW_SQL_DIAG_*` 只住 `core/config.py` |
| `doris_pool.py` | **Doris 只读查询的连接池**（日志分析 / 慢 SQL 实时审计共用）。零第三方依赖、不 import 驱动（factory 由调用方给）。实测建连 243ms、复用查询 65ms，池化省 79.9%；`run()` 已内建"断连换连接重试一次"。按 key `host:port/user/database` 分池，**key 不含密码**。进程退出调 `close_all()`。评估见 `docs/designs/2026-11-13-log-query-cache-pool-assessment.md` |
| `log_query.py` | **日志 / 慢 SQL 的白名单查询层**：SQL 只在这里注册（`LOG_QUERIES` / `SLOW_QUERIES`），调用方只给参数。`guard()` 强制"单条只读 + `log_record` 必带 `GEN_DAY`"，导入时即校验。结果分 `ok/empty/busy/unavailable` 四态——**空结果与失败必须能区分**。TTL 缓存：聚合 30s / 慢 SQL 300s，**明细与失败不缓存**，key 含数据源防串。任何异常都不上抛，统一折成 `QueryOutcome`。概览/原因两条 SQL 的正文来自 `core.log_view`（口径单源：巡检采集器用同一文本）。2026-11-14 新增 `ngx.*` 六条（入口看板，表 `log_ngx_access` 动态分区、按 `gen_day` 单分区裁剪）——同住 `LOG_QUERIES`（同为 Doris 日志类查询），guard 校验循环自动覆盖 |
| `web/doris_target.py` | **Doris 实例选择与解密的共享层**（`routes_logs` 与 `routes_slow_sql` 共用，2026-11-13 从 `routes_logs` 提取）：`doris_instances`（只取已启用 Doris）、`pick_instance`（没选中就退第一个，不 404）、`core_instance`（解密 + 把过小的 `timeout_seconds` 抬到 `query_timeout + 2`，否则 socket 超时先于 Doris 1105 触发、超时被误判成断连）。`_instance_options` 投影**不含 `password_enc`** |
| `dao/log_snapshot.py` | **`log_error_snapshot` DAO**（迁移 0027，2026-11-13；合入 develop 时由 26 重编号为 27，26 已被 weekly_report_email 占用）：`archive_log_errors`（`ON CONFLICT DO UPDATE` 幂等，从 `item_result.detail_json["log_errors"]` 转写）、`latest_for_day`（每实例 `MAX(id)`，首屏快照通道用）、`daily_series`（按天聚合，日错误率**用和重算**而非各行平均——与实时通道口径一致）。NULL 三态贯穿读写：全 NULL 聚合仍是 None，不塌缩成 0 |
| `bundle_import.py` | 配置包导入适配器：表口径落库 + 预览 + 备份（见 AGENTS.md §2 第 6 条）。覆盖与合并逐项目备份、原子写入 SQLite，`projects.json` 在项目提交前最后同步，失败时补偿恢复条目。主机资产走 `host_dao.replace_assets`（单事务、**不删指标**）；包里没有主机清单信息时**不动**本地主机（见 `core.project_bundle` 的 `hosts_known`） |
| `bundle_export.py` | 配置包**导出**适配器：从**表**（不是磁盘 JSON）读 HTTP 检查项 / 数据库实例 / 主机资产 / webhook，组装成 `core.project_bundle.seal_envelope()` 吃的 payload。与 `bundle_import.py` 互为反方向，同样把"表是唯一权威"贯穿到导出端 |
| `host_collect.py` | 主机采集编排：装载/解密项目级 SSH 凭据 → 并发采集 → 落库 → 每台主机的结构化结果。**`dispatch_collection` 是全仓唯一的"按采集方式分流"入口**（SSH 拨走 `collect_hosts`、agent 拨只写待采槽），手动 / 定时 / 巡检三个调用点都走它 |
| `agent_protocol.py` | 主机上报通道的**线协议编解码**（纯函数，不碰 DB/HTTP）：`text/plain` + TAB + 字段 base64；`encode_plan` / `encode_no_collect` / `encode_report_ack` 与两个 `decode_*` |
| `agent_collect.py` | 上报通道的**编排层**：令牌（生成/轮换/吊销/鉴权，**只存 sha256**）、心跳判定（闭集原因）、受理上报（复用 `parse_metric_output`）、下发待采请求 |
| `agent_scripts/` | **主机侧**脚本，随包分发：`iims-agent.sh`（每分钟心跳 → 采集 → 回传，**令牌不进 argv / 不 export**）、`install.sh`（安装器模板，占位符由 `render_install_script` 替换）。新增子包必须同步 `pyproject.toml` 的 `packages` + `package-data` |
| `host_csv.py` | 主机清单 CSV 的解析与**逐行**校验（纯函数；落库交给 `host_monitor.import_assets` 的单事务） |
| `collector/ssh_collector.py` | paramiko SSH 采集 16 个 OS 指标；`COLLECTION_COMMANDS` 是**指标清单的唯一权威**，`parse_metric_output` 是**输出解析的唯一权威**（SSH 与主机上报**两条通道共用**——函数住在这个叫 *ssh* 的模块里，但它**不是** SSH 专属；谁都不许另写一份 float / 空输出判定） |
| `collector/flink_collector.py` | Flink CDC 链路**纯 HTTP 采集**（`check_link(link, creds, _client=None, _sql=None) → FlinkRaw`）：REST 六端点 + binlog 四连查 + ZK srvr；不碰 DB、不碰日志凭据。测试注入假 `_client` / `_sql`（AGENTS.md §2 第 2 条） |
| `collector/flink_client.py` | Flink REST API 客户端（`FlinkClient`）：`/overview`、`/jobs/{id}/checkpoints`、`/jobs/{id}/exceptions`、vertices metrics 等端点的 HTTP 调用封装 |
| `collector/zk_collector.py` | ZooKeeper 探测（`check_quorum(endpoints) → ZkQuorumResult`）：`srvr` / `mntr` 命令解析，3 台 ZK 清单级巡检 |
| `flink_collect.py` | Flink 链路采集**编排层**（车道 a 的唯一落库口）：凭据装载 → 共享存储探针 → 跨轮派生 → 采集 → 判定 → 落库。`FLINK_COLLECT_LOCK` 与主机采集锁**刻意不共用**；`run_id=None` = 定时车道（只写裸指标），`run_id` 给了 = 巡检轮次（判级 + 写 `flink_check`）。**不许**引用 `internal_scope()`（scope 由 executor / scheduler 传入） |
| `flink_verdict.py` | Flink 链路**纯函数判定层**：IIMS 二值 verdict（`ok`/`fail`）+ 卡片三色（`ok`/`warning`/`critical`）+ 四类误报抑制 + 处置文案。零 I/O（可整组单测）。`numeric_metrics(raw)` 是定时车道的唯一出口（裸值副本，不含任何结论字段） |
| `dao/flink_links.py` | Flink 链路 CRUD + `flink_check` 读写 + `flink_metrics` / `zk_metrics` 裸指标落库；详情页只读查询 `list_check_records()`（带时间/轮次）与 `latest_metric_snapshot()`（最新裸值）。所有按项目函数 `scope` 首位无默认（守卫 `tests/test_server_memberships.py` 自动扫描）。密文走 `secretstore`，AAD 绑 `link_id` |
| `collector/rocketmq_collector.py` | RocketMQ 集群**纯 HTTP 采集**（`collect_cluster(...) → MqRaw`）：KubeSphere namespace 级资源 + NodePort/VIP 探测 + Dashboard/审计面。「取不到 ≠ 0」：可选资源降级只记 message、PV 缺宿主机记 `pv_partition_hosts_missing` 而不造 0；「无 readinessProbe」与「只探 TCP」分开计数。测试注入假路由表（AGENTS.md §2 第 2 条） |
| `collector/rocketmq_client.py` | KubeSphere REST 客户端（`KubeSphereClient`，**GET-only 有源码守卫** `tests/test_rocketmq_client_readonly.py`）：单地址 5s 超时、连接类失败重试 1 次；401 按「凭据不可用」、403 按「权限不足」**分开报中文**（错误分类闭环 §6.1 依赖措辞区分 lane_a_error 2/5）；token 只进 Authorization 头 |
| `rocketmq_collect.py` | RocketMQ 集群采集**编排层**（车道 a 的唯一落库口，与 `flink_collect` 同构）：凭据装载 → 跨轮派生（重启增量 / Warning 事件连击）→ 采集 → 错误分类（lane_a_error 数值化 1-5）→ 判定 → 落库。`ROCKETMQ_COLLECT_LOCK` 与主机采集锁**刻意不共用**；`run_id=None` = 定时车道（只写裸指标），`run_id` 给了 = 巡检轮次（判级 + 写 `rocketmq_check`）。**不许**引用 `internal_scope()`（scope 由 executor / scheduler 传入） |
| `rocketmq_verdict.py` | RocketMQ 集群**纯函数判定层**（与 `flink_verdict` 同构）：IIMS 二值 verdict + 卡片三色 + 处置文案，零 I/O。R20 入口可达性**只有黄档**（设计 A3：业务影响未确认不判红，红档由 `r20_business_impact` 事件承载）；`DEFAULT_ROCKETMQ_THRESHOLDS` 是展示定级的唯一来源（告警侧派生登记，`warning_only` 双指标不进引擎阈值比较） |
| `dao/rocketmq_clusters.py` | RocketMQ 集群 CRUD + `rocketmq_check` / `rocketmq_metrics` 读写 + `list_checks_for_run`（报告重建按轮次现取）。所有按项目函数 `scope` 首位无默认（守卫自动扫描）。密文走 `secretstore`，AAD 绑 `cluster_id`；`parse_endpoint_list` / `parse_pv_paths` 只拆分不校验（格式校验是路由层的事） |
| `collector/k8s_client.py` | K8s **GET-only** HTTP 客户端（可注册方法集合由 `tests/test_k8s_client_readonly.py` 守卫）；单请求 10s 超时、`LIST_PAGE_LIMIT` 500，连接类失败重试只在这里收口 |
| `collector/k8s_snapshot.py` | T1 清单快照：K8s URL 常量**唯一宿主**（`CORE_LIST_RESOURCES` / `GROUPED_LIST_PATHS` / `VERSION_PROBE_PATHS` / `PROM_PROXY_PATH`）、8 组能力探测（A15 三态 → `gaps`）；全仓扫 `/apis/` 字面量的守卫落点 |
| `collector/k8s_prom.py` | T2 apiserver 服务代理查集群内 Prometheus：3 条固定 PromQL + 唯一代理路径 |
| `collector/k8s_auth.py` | 认证 provider：token 只进 Authorization 头，**不进 argv / 日志 / 报告**；console 用户名口令通道首期显式拒绝（刻意不做） |
| `k8s_models.py` | 清单 JSON → 判据字段的**纯解析**（解析即脱敏，范围外明细压根不进输出）；`EFFECTIVE_RESOURCE_SPEC_VERSION` 在这里 |
| `k8s_verdict.py` | **零 I/O 纯函数判定层**：档位与 verdict 一律现算、不入库；`DEFAULT_K8S_THRESHOLDS` 是展示定级唯一来源，`K8S_FAIL_KEYS` / `ITEM_LABELS` / `K_ITEM_PHASE` 各住此处，`derive_status()` 是历史重建唯一入口、`fail_keys_fingerprint()` 是口径变更护栏。**K7 / K25 / K27 / K28 标 `PHASE_S2` 是批次归属不是未做**，验收落点在报告 / Web 装配出口 |
| `k8s_collect.py` | K8s 采集编排层（车道 a 唯一落库口）：凭据 → 采集 → 判定 → 落库；`K8S_COLLECT_LOCK` **刻意不与** `COLLECTION_LOCK` / `FLINK_COLLECT_LOCK` 共用；`run_id=None` 只写 `k8s_metrics`，给了才判级写 `k8s_check`。**不许**引用 `internal_scope()` |
| `dao/k8s_clusters.py` | 0024 六表 CRUD + `list_check_rows_for_run` / `fail_keys_for`；`k8s_check.run_id` **刻意无外键**（轮次清理不带走结论，单独登记进 `retention._TABLES`）。所有按项目函数 `scope` 首位无默认，凭据密文 AAD 绑 `cluster_id` |
| `dao/cmdb.py` | CMDB 资产台账与关系（0025 迁移），scope 首位无默认 |
| `dao/deploy_assets.py` / `dao/deploy_templates.py` | 部署台账与模板 DAO（v2.1 M0051），scope 首位无默认；模板删除受活动需求单引用保护 |
| `dao/deploy_orders.py` / `dao/deploy_runs.py` | 需求单与运行/日志/健康 DAO（v2.1 M0051），scope 首位无默认；审批/取消/过期/执行认领均为条件 UPDATE；`delete_terminal_older_than` 是 365 天保留清理入口（**不接 Scope**，系统级运维动作） |
| `reporter/html_report.py` | 主机巡检报告（自包含 HTML，无外部资源） |
| `reporter/xlsx_weekly.py` | 周报 xlsx **纯渲染**（吃装配结果吐 bytes，不碰 DB；模板缺失抛 `WeeklyReportUnavailable`） |
| `db_tools/` | 数据库结构对比（**只读，不执行任何变更**）：`snapshot.py` 是唯一碰网络/驱动的模块（复用 `core.db_checkers`，`_connect` 注入）、`diff.py`/`sqlgen.py` 是纯函数（不碰网络/文件/SQLite）、`artifacts.py` 是唯一碰文件系统的模块（落 `reports/<slug>/`，路径按调用时取）、`models.py` 是快照/差异数据类（不对应任何表）。**零新表、零迁移** |
| `weekly_report.py` | 周巡检报告的**装配**（窗口 = 上一个完整自然周；内存/磁盘取峰值、其余取最新；只统计已启用主机） |
| `alert_engine.py` | **告警检测引擎（v1.1）**：每轮巡检后按 `alert_rules`（默认 + 项目级自定义）检测主机磁盘 / 内存 / CPU + 数据库主从延迟 + Flink / RocketMQ / K8s 的「纯阈值」指标 + HTTPS **证书剩余天数**（`cert_days_left`，数据源是内存 `TargetCheck` 而非 `item_result`；warning 30 / critical 派生 `CERT_WARN_DAYS`，lower-is-worse；「证书过期 ∧ verdict=fail」外科式跳过，其余 fail 目标照常检测）；条件判据（verdict 的 alert_keys / warning_keys）直发，生成 `alert_records` 并发邮件；与 `host_verdict()` / 各 verdict 展示定级互补（一个管主动通知、一个管展示）。同一问题（scope+ip+metric+level）在抑制窗口内只通知一次；**缺档整档跳过**（`get_threshold_or_none`，单档指标不靠 80.0 兜底） |
| `timeseries.py` | **时序采集写入（B3）**：executor 完成采集与告警检测后、写报告前，把主机 summary / DB `prometheus_metrics` / Flink·RocketMQ·K8s 裸值白名单 / HTTP `cert_days_left` 中可解析为 float 的键写进 `metric_timeseries`；**写入失败绝不拖垮巡检**；慢 SQL 不拆进时序（口径见 `docs/designs/v1.1-api-spec.md`）。**scope 全集的权威注释是本模块 docstring**（`host` / `db_instance` / `flink_link` / `rocketmq_cluster` / `k8s_cluster` / `http_target`），已应用的 0018 迁移 SQL 行内注释不回改；`http_target` 本期只写数据、不进趋势页白名单 |
| `retention.py` | **分级保留清理（B4）**：`metric_timeseries` / `host_metrics` / `slow_sql_history` / `flink_*` / `zk_metrics` / `rocketmq_*` / `k8s_check` / `k8s_metrics` 90 天、`alert_records` / `inspection_run` 180 天、`audit_log` 365 天；每天凌晨 2:30 由 scheduler cron 触发，每批逐批提交（WAL 防长锁）并写一条无操作者审计。**新增「每轮写一行」的追加型表必须进 `_TABLES`**，漏登记就是只增不减 |
| `email_notify.py` | **SMTP 邮件通知**：复用飞书通知策略框架（只报忧 + 去重 + 连续失败升级）；SMTP 密码是项目级密文（AAD = slug），解密后只在内存用一次；发送失败绝不影响巡检 |
| `smtp_settings.py` | SMTP 配置的**纯函数**工具（收件人解析 / 表单校验 / 异常归类）：页面路由、CLI 与 `email_notify` 装载端共用同一份实现，防止口径漂移 |
| `project_notify.py` | 飞书 + SMTP 双通道通知的**公共层**（`send_project_notice`）：轮次异常（`notify.py`）与运维待办（`ops_todo_notify.py`）共用；`send_project_notice` 可选收 `card` / `send_feishu_card`（给了卡片就走卡片通道） |
| `feishu_card.py` | **飞书卡片构建层**（schema 2.0）：轮次异常 / 运维待办 / 数据对账三条链路的卡片统一在这里构建（不各自手拼 JSON）；`escape_md` 转义动态文本（防伪装加粗、误 @ 人）；只做呈现，**不取数、不发请求、不做敏感串识别** |
| `notify_policy.py` | **推送场景开关判定层**（0048）：`scene_enabled(slug, scene, *, conn)` 读 `project.notify_scenes_json` 判断 `run_failure` / `ops_todo` / `sync_check` 三个场景是否推送。**fail-open**——查不到项目 / 坏 JSON / 列缺失 / 未知场景码一律放行；只做判定，**不发送、不改业务数据**（关开关不影响报告与待办落库） |
| `ops_todo_notify.py` | 运维待办新行**通知编排**：聚合一条双通道推送、**只报忧**（自动关闭不通知）、12h 抑制**跨行继承**（新行继承同键上一行 `notified_at`）、发送失败不重试 |
| `self_check.py` | 服务端**自监控**（0028）：每 5 分钟把库里已有的系统异常推一条飞书（env `IIMS_SELF_NOTIFY_WEBHOOK`，未配置降级纯落库）；`system_health` 每检查项一行 upsert（非追加型，不登记 retention）、per key 12h 抑制；**不走 Scope 体系**（系统级全表只读） |
| `logging_setup.py` | 服务端运行日志的命名空间配置（**配置点只在 `_cmd_serve`**）；级别 / 文件环境变量与「凭据绝不进日志」红线见日志设计稿（子文档表） |
| `ngx_lite_source.py` | 入口看板 **lite 数据源**：env `IIMS_NGX_LITE_DIR` 共享目录**扫描式零状态**聚合 + 常驻 daemon 线程隔离 NFS hang + TTL 缓存（失败不缓存、key 含时间段）；与 Doris 数据源同页自动回退 |
| `api_call_stats.py` | 接口调用分析**夜间跑批**编排 + `merge_stats` / `day_summary` / `rank_rows` 纯函数；scheduler cron `api-call-stats-tick` 03:10 聚合上一天、错开 2:30 清理 |
| `sync_check.py` | 数据同步对账**编排** + `reconcile_window` / `checksum_sql` / `table_verdict` 纯函数：滚动 24h 窗口两端内缩缓冲、`BIT_XOR(CRC32(...))` 行序无关 + NULL 哨兵、全程 SELECT-only；阈值与 verdict 判定唯一实现 |
| `cmdb_ledger.py` | CMDB 台账**装配**：`ASSET_SOURCES` 类型注册表是 `asset_key` 语义分型（host=ip、其余=源表 id）的唯一实现；同步只补缺、悬空 / 未纳管现算、名称不落库（v2.1 起同时服务部署台账与部署目标冻结） |
| `scripts/make_weekly_template.py` | 把需求模板 `原 docs/req/（2026-11-23 已撤销）零售终端平台巡检报告模板.xlsx` 清理成随包分发的**派生版**（一次性脚本，每张动态表只留一行空样式样板行） |
| `scheduler.py` | S4 第一篇：按项目定时采集主机 OS 指标（进程内 apscheduler + 数据库驱动到期判断；单副本靠数据目录 `scheduler.lock`）；另注册每天 2:30 的保留清理 cron（延迟导入 `retention`） |
| `db.py` | SQLite 连接 + schema 版本 + 迁移驱动 |
| `migrations.py` | 迁移清单，**只在末尾追加** |
| `models.py` | 与表一一对应的 dataclass |
| `paths.py` | 按调用时读 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH`；报告路径**包含性校验**（`contained_report_file`，安全判定：越界 / 畸形输入一律 `None`，下载口与预览口共用这一份） |
| `auth.py` | 密码策略 / 登录锁定 / 会话令牌 |
| `rbac.py` | 3 个项目角色 + **3 类全局职责**能力矩阵（11 项全局能力）。`can/capabilities_for/scope_for_user` 都有 `strict` 参数：准备模式（默认）保留旧超管短路，强制模式（`mfa_mode=enforced`）下旧标志不产生任何能力/范围；全局职责只贡献全局能力，**不扩张项目 Scope** |
| `cli.py` | `iims-server` 入口 |

`iims_server/scheduler.py` / `executor.py` / `notify.py` **已建**（S3/S4：
`executor.py` 跑一键巡检三合一（并在采集后串起告警检测与时序写入，v1.1；
**实时明细进度**住 `_Progress` 内存注册表 + `PHASE_LABELS` 阶段表，2026-11-22，
细节见 AGENTS.md 能力表 S3 条目与 `docs/_archive/2026-12-21-process/prompts/2026-11-22-inspection-item-progress-prompt.md`）、
`notify.py` 轮次异常推飞书 + 发邮件、`scheduler.py` 定时采集与定时巡检，
单副本靠数据目录 `scheduler.lock`；设计见 `docs/designs/2026-09-18-host-scheduled-collection-design.md`
与 `docs/designs/2026-09-18-server-inspection-executor-design.md`）。
**主机上报通道**由 `agent_protocol.py` / `agent_collect.py` / `dao/host_agent.py` /
`web/routes_agent.py` / `agent_scripts/` 五个模块组成，设计见
`docs/designs/2026-09-25-host-agent-push-collection-design.md`。

**上报通道的三条路由**（都在 `routes_agent.py`，前缀 `/api/agent`）：

| 路由 | 方法 | 作用 |
| --- | --- | --- |
| `/api/agent/heartbeat` | POST | 心跳：回「采吗 + 原因」，要采时连**命令清单**一起回（`COLLECTION_COMMANDS` 派生） |
| `/api/agent/metrics` | POST | 受理一次上报：解析（复用 SSH 口径）→ 与"消费待采请求"**同事务**落库 |
| `/api/agent/install.sh` | GET | 按主机渲染安装器（内嵌对外地址与**明文令牌**，令牌从请求头原样回填） |

**令牌的写路由只有一条**（`POST /projects/{project_id}/monitoring/hosts/{ip}/agent-token`，
两个 action：`generate` / `revoke`），与主机级凭据覆盖同形——它**在项目作用域下**、走 `csrf`、
权限 `EDIT_PROJECT`；`generate` **当场 200 渲染**（不 303：重定向会丢明文令牌）。

## 4. 五条跨切约定

1. **检查项以表为唯一权威**：服务端**不写也不读**每个项目的 `targets.json` / `db_instances.json`
   （SQLite 的 `http_target` / `db_instance` 表才是权威；导入也不落那两个文件）。历史设计里
   "项目 = 三个 json 文件"的写法不适用于服务端，别照搬。主机清单同理：唯一权威是 `host_assets`
   表，**没有**任何运行时读 `hosts.json` 的路径。
2. **新增一种数据库（如 PostgreSQL）**：只需在 `db_checkers.check_db_instance` 加一个分支 +
   `db_models.SUPPORTED_KINDS` / `KIND_LABELS` / `config.DB_DEFAULT_PORTS`，模型层、报告层、
   界面层**无需改动**——这是刻意的设计（`DbCheck.metrics` 是通用 `dict[str, str]`）。
3. **按采集方式分流只在 `host_collect.dispatch_collection` 一处**：手动（`run_collect` /
   `collect_all_hosts_now`）、定时（`scheduler._collect_one`）、巡检
   （`executor.collect_hosts_for_report`）三个调用点全部走它。**绝不**在调用点抄一份
   `if method == 'agent'`——三份必然漂移，症状是"某条路径把 agent 主机也塞进 SSH 采集"，
   于是那几台永远报连接失败。分流的两个结果桶 `DispatchResult.outcomes` / `.pending`
   **刻意不混**：把"已下发、等主机回话"伪装成成功会让成功率说谎，伪装成失败会让人去查
   不存在的问题（`pending` 在定时路径上**不计失败**，只写进说明）。
4. **`/api/agent/*` 是全仓唯一不调 `check_csrf` 的写路由**：请求不携带 cookie 也能通过，
   所以**不存在** CSRF 面；反过来说，它**绝不**回退到 cookie 会话——一旦回退，第三方站点
   就能借浏览器里的登录态打这些接口，CSRF 面立刻回来
   （`tests/test_server_web_agent.py::test_cookie_session_is_ignored_by_the_agent_api` 钉着）。
   令牌只从 `Authorization: Bearer` 取（**绝不放 URL**，否则会写进 nginx access log），
   且令牌与上报正文**都不进日志、不进审计**（审计只记 `generate_host_agent_token` /
   `revoke_host_agent_token` 这两个动作与 ip）。
5. **context path 只有 `deps.context_url(request, path)` 一处拼接**：部署在 `/iims` 下时
   （`IIMS_CONTEXT_PATH`），路由前缀与静态挂载点由 `create_app` 加，**站内 URL 的拼接一律走这个
   函数**——所有 `RedirectResponse` 的目标、模板里要自己拼的预览/下载链接都算。两条硬约束：
   返回的必须是**绝对路径**（以 `/` 开头），且 `context_path` 为空时**原样返回**（根路径部署
   行为逐字不变）。⚠️ 拼接后**绝不能** `.lstrip("/")`：那样 `Location` 变成相对引用
   （`iims/login`），浏览器按 RFC 7231 §7.1.2 以当前请求的目录为基准解析，在 `/iims/` 下会变成
   `/iims/iims/login`，于是登录后与每次表单提交成功后全部 404；而根路径部署下压根走不着这段
   拼接，测试全绿也发现不了。守卫：`tests/test_server_web_asgi.py::
   test_context_path_redirect_locations_are_absolute`（断言 `Location` 字面值）与
   `test_context_url_keeps_leading_slash`（取值表）。nginx 侧同款坑见
   [`server-ops.md`](server-ops.md) §7.4：`proxy_pass` 带尾部斜杠会把应用的前缀再剥一次。

   模板侧的两个补充口径（cdbfc5f 漏掉过，症状是「一键巡检」一点就 404）：

   - 模板里手拼站内链接写成 `{{ (context_path or '') + '/projects/' ~ … }}`（`context_path` 由
     `rendering.render` 注入）；**当端点作为实参传给 `{% from %}` 导入的宏时，必须在调用处就拼好**
     —— 导入的宏看不到调用方上下文，宏体里读 `context_path` 恒为空；
   - **不走模板的手写 HTML**（如路由里直接 `HTMLResponse("<a href=…>")`）用不了 `context_path`，
     一律过 `deps.context_url(request, path)`。
   - 守卫：`tests/test_server_web_asgi.py::test_context_path_no_internal_url_is_missing_the_prefix`
     （登录后按链接抓一遍全站页面，凡根相对 URL 未带前缀即失败——新增页面自动覆盖）。

   **cookie 的 `Path` 也跟着 context path 走，所以必须清理历史 path 上的同名 cookie**：会话与 CSRF
   cookie 的 path 是 `context_path or "/"`；从根路径部署切到 `/iims` 时浏览器**不会**丢弃旧的那份，
   之后每个请求都同时带新旧两个同名 cookie，服务端解析到的是**旧的那个** ⇒ 登录 POST 成功（303）
   后下一个请求认不出会话、又被弹回登录页，CSRF 那份取错还会先吃一个 400；重复登录多少次都没用，
   `logout` 按新 path 删也删不到它（症状：**"本地起来后登录一直跳回登录页"**，只能手清浏览器 cookie）。
   因此 `routes_auth` 在**登录页 / 登录成功 / 登出**三处都无条件调 `_clear_legacy_cookies()`
   （即 `delete_cookie(name, path="/")`），并且清完要保证当前 path 那份 CSRF 仍存在且有值
   （否则表单 token 对不上 cookie，登录直接 400）。**别写成 `if rotate or _clear_legacy_cookies()`**
   —— `or` 会短路、清理被跳过（这条写法错误就是被守卫当场抓到的）。守卫：
   `tests/test_server_web_asgi.py::test_context_path_sweeps_legacy_root_path_cookies`。
