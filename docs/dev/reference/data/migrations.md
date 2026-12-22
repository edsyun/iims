# 迁移序列与演进

> 代码参考文档 · 依据 `data/migrations` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 演进概览

IIMS 服务端基于 FastAPI 与 SQLite 构建，采用 Jinja2 进行服务端渲染。系统通过 Alembic 风格的迁移脚本管理 SQLite 数据库状态，核心机制为 `schema_version` 表记录当前版本。演进过程遵循“只追加、不修改”原则，确保存量数据兼容。所有功能迭代均通过新增迁移文件实现，从身份授权到多源巡检，逐步构建完整的运维闭环。

## 关键阶段

### 0001-0010：基础架构与主机巡检
此阶段完成系统基石构建。M0001 建立身份、授权、角色与会话体系；M0002 定义项目模型及 HTTP/DB 目标；M0003 引入主机巡检核心表 `host_assets` 与 `host_metrics`；M0004 实现项目级 SSH 凭据管理；M0005 提供主机启用开关及凭据覆盖能力；M0006 引入项目级定时任务调度；M0007 与 M0008 分别为主机与项目级凭据补充 `port` 字段；M0009 创建巡检轮次表 `inspection_run`；M0010 建立检查项结果表 `item_result`。

### 0011-0020：调度优化与通知体系
此阶段强化调度灵活性与告警能力。M0011 引入 `INSPECT_SCHEDULE` 区分调度计划与触发轮次；M0012 建立主机主动上报通道 `host_agent`；M0015 归档慢 SQL 历史至 `slow_sql_history`；M0016 修正 `slow_sql_history.instance_id` 类型为 TEXT；M0017 配置 SMTP 邮件通知并创建告警规则表 `alert_records`；M0018 建立时序指标表 `metric_timeseries` 及告警状态字段；M0019 升级 `alert_rules` 唯一约束至 `(scope, metric, level)`；M0020 扩展调度频率支持每小时巡检；M0021 引入通知抑制机制；M0022 实现 Flink CDC 数据同步链路巡检，涉及 `flink_check` 等表；M0023 实现 RocketMQ P0 级巡检，涉及 `rocketmq_check` 等表；M0024 实现 K8s 集群巡检 S2 Web 层，涉及 `k8s_check` 等表。

### 0021-0030：运维闭环与智能增强
此阶段聚焦运维自动化与 AI 集成。M0025 建立 CMDB 资产台账，作为纯引用层；M0026 实现周报定时邮件，扩展 `project` 表第三组调度配置；M0027 建立日志监控快照 `log_error_snapshot`；M0028 实现服务端自监控 `system_health`，采用 KV 状态表每检查项一行 upsert；M0029 实现运维待办闭环 `ops_todo`，巡检 fail 对象自动生成工作项；M0030 实现运维待办通知，`notified_at` 支持 12h 跨行继承。

### 0031-0040：API 凭据、AI 能力与通知扩展
M0031 提供 OpenAPI Token 机器凭据，支持只读 B8/B9 接口；M0032 建立接口调用分析表 `log_api_daily`，基于生产数据验证；M0033 实现数据同步对账 `sync_check_run` 等表；M0034 建立 AI 解读缓存 `ai_interpretation`；M0035 实现 AI 慢 SQL 优化建议 `ai_slow_sql_advice`；M0036 实现首页门户化，配置用户默认项目 `user_default_project`；M0037 增强告警详情慢 SQL 诊断 `alert_slow_sql_snapshot`；M0038 提供大模型供应商界面配置 `llm_provider` 与 `llm_model`；M0039 实现企业微信告警通知，Webhook 密文绑定项目 slug；M0040 实现组合鉴别 MFA，涉及 `mfa_bind_permit`、`mfa_challenge` 等表。

### 0041-0050：权限隔离、邮件通道与限流持久化
M0041 实现 RBAC 分离，创建 `approval_request` 与 `user_global_role` 表，细化权限控制；M0042 系统消息批量操作；M0043-M0046 为告警 / 运维待办 / 巡检历史 / 审批记录补「已归档」状态；M0047 项目二级导航模块启用开关（16 入口）；M0048 项目级消息推送场景开关（`project.notify_scenes_json`）；M0049 实现邮箱绑定、邮件令牌与系统级 SMTP（密码重置 / 邮箱核验邮件，`user_email_token` / `system_smtp`）；M0050 将匿名页限流账本落库 `rate_limit_hit`（滑动窗口记账、跨重启保留，Issue #6 A1）。

## 兼容与回滚

迁移执行遵循严格的安全规范。所有迁移脚本仅执行追加操作（如新增表、新增列），严禁修改或删除现有数据结构，确保存量数据完整性。每次迁移成功后，系统自动更新 `schema_version` 表中的版本号，作为当前数据库状态的唯一可信来源。

在升级前，必须对 SQLite 数据库文件进行完整备份。由于 SQLite 的单文件特性，备份操作应包含 `*.db` 或具体数据库文件名。若迁移失败或发现数据异常，可通过恢复备份文件并重置 `schema_version` 至上一版本实现回滚。禁止直接修改迁移历史表，必须通过官方提供的回滚脚本或手动恢复备份来确保状态一致。

## 改动指引

开发新功能或修复 Bug 时，需遵循以下规范：

1.  **新增迁移**：若涉及数据库结构变更，必须创建新的迁移文件（如 M00XX），并在 `migrations/` 目录下注册。迁移名需准确描述变更内容（如 `PROJECTS`、`MONITORING`）。
2.  **表映射确认**：新建表必须对应唯一的迁移 ID。参考现有映射关系，如 `host_assets` 对应 M0003，`alert_rules` 对应 M0019。确保 `alembic_version` 或等效机制能正确追踪版本。
3.  **依赖检查**：新增迁移不得依赖未提交的迁移。例如，M0016 修正 `slow_sql_history.instance_id` 类型，需确保 M0015 已存在。
4.  **测试验证**：在 `develop` 分支合并前，需使用生产数据（如 GEN_DAY=20261116）验证新迁移的兼容性与性能。
5.  **文档同步**：涉及 UI 配置（如 M0038 LLM_PROVIDER_SETTINGS）或通知配置（如 M0039 WECOM_ALERT_NOTIFY）的迁移，需同步更新相关设计文档（如 `docs/designs/...`）。

## 迁移清单（机械抽取）

| 版本 | 名称 | 说明 |
| --- | --- | --- |
| M0001 | `IDENTITY` | 身份与授权（S1） |
| M0002 | `PROJECTS` | 项目 + HTTP/DB 目标（S2） |
| M0003 | `MONITORING` | 主机巡检（host_assets + host_metrics） |
| M0004 | `HOST_CREDENTIAL` | 项目级 SSH 凭据（host_credential） |
| M0005 | `HOST_ENABLED_AND_OVERRIDE` | 主机启用开关 + 主机级凭据覆盖 |
| M0006 | `SCHEDULE` | 项目级定时任务 |
| M0007 | `HOST_OVERRIDE_PORT` | 主机级覆盖新增 port 列 |
| M0008 | `HOST_CREDENTIAL_PORT` | 项目级凭据新增 port 列 |
| M0009 | `INSPECTION_RUN` | 巡检轮次表 |
| M0010 | `ITEM_RESULT` | 检查项逐项结果表 |
| M0011 | `INSPECT_SCHEDULE` | 巡检调度（区分调度与触发的轮次） |
| M0012 | `HOST_AGENT` | 主机主动上报通道（host_agent） |
| M0015 | `SLOW_SQL_HISTORY` | 慢 SQL 历史归档表（slow_sql_history） |
| M0016 | `SLOW_SQL_INSTANCE_TEXT` | `slow_sql_history.instance_id` 的类型修正（INTEGER → TEXT）。 |
| M0017 | `SMTP_AND_ALERT_RULES` | SMTP 邮件通知配置 + 告警规则表 |
| M0018 | `METRIC_TIMESERIES` | 时序指标表 + 告警状态字段 |
| M0019 | `ALERT_RULES_TWO_LEVELS` | alert_rules 唯一约束升级 —— 从 (scope, metric) 改为 (scope, metric, level)。 |
| M0020 | `SCHEDULE_FREQUENCY` | 调度频率扩展（每小时巡检改造） |
| M0021 | `NOTIFY_SUPPRESSION` | 通知抑制支持（每小时巡检改造） |
| M0022 | `FLINK_CDC` | Flink CDC 数据同步链路巡检（车道 a，见 docs/designs/2026-11-08-flink-cdc-implementation-plan.md §0.1） |
| M0023 | `ROCKETMQ` | RocketMQ 运维巡检 P0（A 面，见 docs/designs/2026-11-09-rocketmq-inspection-design.md §6） |
| M0024 | `K8S` | K8s 集群巡检 S2 Web 层（S1 核心引擎见 merge 8898861c；表契约来自 |
| M0025 | `CMDB` | CMDB 资产台账（定位 A：纯引用层，见 |
| M0026 | `WEEKLY_REPORT_EMAIL` | 周报定时邮件（2026-11-13 设计 §4）。project 表第三组调度配置—— |
| M0027 | `LOG_MONITOR` | 日志监控快照（2026-11-13，log-monitor 提示词 §3.1；合入 develop 时 |
| M0028 | `SYSTEM_HEALTH` | 服务端自监控（2026-11-13 设计 §5）。每检查项**一行 upsert** 的 KV 状态表： |
| M0029 | `OPS_TODO` | 运维待办闭环（2026-11-13 设计 §4）。巡检 fail 对象自动生成工作项（同对象 |
| M0030 | `OPS_TODO_NOTIFY` | 运维待办通知（2026-11-13 增量设计 §3.2）。`notified_at` 是 12h **跨行继承** |
| M0031 | `API_TOKEN` | OpenAPI Token（2026-11-14 设计 §4）。用户自有的机器凭据（只读 B8/B9）： |
| M0032 | `API_CALL_STATS` | 接口调用分析（2026-11-17，口径已用生产 GEN_DAY=20261116 全天数据验证， |
| M0033 | `SYNC_RECONCILIATION` | 数据同步对账（2026-11-18，docs/_archive/2026-12-21-process/prompts/2026-11-18-dts-reconciliation-prompt.md）。 |
| M0034 | `AI_INTERPRETATION` | AI 解读缓存（2026-11-19，docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md §4 / 设计稿）。 |
| M0035 | `AI_SLOW_SQL_ADVICE` | AI 慢 SQL 优化建议（2026-11-19，docs/_archive/2026-12-21-process/prompts/2026-11-19-slow-sql-analysis-topic-prompt.md）。 |
| M0036 | `USER_DEFAULT_PROJECT` | 首页门户化（2026-11-21，docs/_archive/2026-12-21-process/prompts/2026-11-21-home-portal-prompt.md）。 |
| M0037 | `ALERT_SLOW_SQL_DIAGNOSIS` | 告警详情慢 SQL 增强（2026-11-22，docs/_archive/2026-12-21-process/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md）。 |
| M0038 | `LLM_PROVIDER_SETTINGS` | 大模型供应商界面配置（2026-11-22，docs/designs/2026-11-22-llm-provider-settings-design.md）。 |
| M0039 | `WECOM_ALERT_NOTIFY` | 企业微信告警通知。Webhook 属于服务端项目事实，密文绑定项目 slug。 |
| M0040 | `MFA_IDENTITY` | 组合鉴别（M1，设计 `docs/designs/2026-12-01-mfa-identity-design.md` §2）。 |
| M0041 | `RBAC_SEPARATION` |  |
| M0042 | `SYSTEM_MESSAGE_BATCH` | 系统消息批量操作（2026-12-01）。 |
| M0043 | `ALERT_STATUS_ARCHIVED` | 告警状态扩展"已归档"（2026-12-01）。 |
| M0044 | `OPS_TODO_ARCHIVED` | 运维待办状态扩展"已归档"（2026-12-07）。 |
| M0045 | `INSPECTION_RUN_ARCHIVED` | 巡检历史状态扩展"已归档"（2026-12-07）。 |
| M0046 | `APPROVAL_ARCHIVED` | 审批记录状态扩展"已归档"（2026-12-07）。 |
| M0047 | `NAV_MODULE_TOGGLE` | 项目二级导航模块启用/关闭（2026-12-07 设计 §4.1，同日需求变更：6 → 16 入口）。 |
| M0048 | `NOTIFY_SCENE_TOGGLE` | 项目级消息推送场景开关（2026-12-08 需求：巡检异常 / 运维待办 / 数据对账 |
| M0049 | `EMAIL_TOKENS_AND_SYSTEM_SMTP` | 邮箱绑定 + 邮件令牌 + 系统级 SMTP（密码重置 / 邮箱核验邮件，2026-12-19）。 |
| M0050 | `RATE_LIMIT_HIT` | 匿名页限流账本持久化（Issue #6 A1，2026-12-22）。 |
