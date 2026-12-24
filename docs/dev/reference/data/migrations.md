# 迁移序列与演进

> 代码参考文档 · 依据 `data/migrations` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-24）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

# IIMS 数据库迁移演进

## 演进概览

IIMS 迁移体系覆盖 M0001 至 M0051 共 51 个编号迁移，底层数据库为 SQLite，通过 FastAPI 启动时顺序执行迁移脚本完成 schema 演进。迁移命名采用"领域_动作"大写蛇形格式（如 `HOST_CREDENTIAL`、`NOTIFY_SUPPRESSION`），每个迁移编号对应一个独立的 schema 变更单元，涉及建表、加列、约束升级或类型修正。

迁移编号与业务能力的对应关系可从表-迁移映射中追溯：例如 `host_assets` 与 `host_metrics` 两张表由 M0003:MONITORING 创建，`alert_rules` 与 `alert_records` 由 M0017:SMTP_AND_ALERT_RULES 创建，`deploy_app`、`deploy_order` 等 8 张部署域表由 M0051:DEPLOYMENT 统一引入。

## 关键阶段

### 0001–0010：基础骨架

此阶段建立 IIMS 最核心的实体模型。M0001:IDENTITY 创建 `user`、`role`、`membership`、`session`、`app_setting`、`audit_log` 六张表，完成身份与授权的基础设施。M0002:PROJECTS 引入 `project`、`db_instance`、`http_target` 三张表，确立项目与巡检目标的关联。M0003:MONITORING 建立 `host_assets` 和 `host_metrics`，打通主机巡检的数据采集链路。M0004:HOST_CREDENTIAL 新增 `host_credential` 表，实现项目级 SSH 凭据管理。M0005:HOST_ENABLED_AND_OVERRIDE 引入 `host_credential_override` 表，支持主机级凭据覆盖与启用开关。M0006:SCHEDULE 建立项目级定时任务调度。M0007:HOST_OVERRIDE_PORT 和 M0008:HOST_CREDENTIAL_PORT 分别为主机级覆盖和项目级凭据新增 `port` 列。M0009:INSPECTION_RUN 建立 `inspection_run` 巡检轮次表，M0010:ITEM_RESULT 建立 `item_result` 检查项逐项结果表，形成巡检执行与结果记录的完整闭环。

### 0011–0020：调度深化与多通道接入

此阶段重点扩展调度能力与数据通道。M0011:INSPECT_SCHEDULE 区分调度与触发的轮次概念。M0012:HOST_AGENT 建立 `host_agent` 表，开通主机主动上报通道。M0015:SLOW_SQL_HISTORY 建立 `slow_sql_history` 慢 SQL 历史归档表，M0016:SLOW_SQL_INSTANCE_TEXT 将 `slow_sql_history.instance_id` 的类型从 INTEGER 修正为 TEXT——这是迁移体系中少见的类型修正操作。M0017:SMTP_AND_ALERT_RULES 建立 `alert_rules` 和 `alert_records` 两张表，引入 SMTP 邮件通知与告警规则。M0018:METRIC_TIMESERIES 建立 `metric_timeseries` 时序指标表并增加告警状态字段。M0019:ALERT_RULES_TWO_LEVELS 将 `alert_rules` 唯一约束从 `(scope, metric)` 升级为 `(scope, metric, level)` 三级。M0020:SCHEDULE_FREQUENCY 扩展调度频率以支持每小时巡检改造。

### 0021–0030：通知抑制与多组件巡检

此阶段将巡检能力从主机扩展到 Flink CDC、RocketMQ、K8s 等组件，同时补齐通知与运维闭环。M0021:NOTIFY_SUPPRESSION 实现通知抑制机制，配合每小时巡检改造。M0022:FLINK_CDC 建立 `flink_check`、`flink_link`、`flink_link_credential`、`flink_metrics`、`zk_metrics` 五张表，覆盖 Flink CDC 数据同步链路巡检。M0023:ROCKETMQ 建立 `rocketmq_check`、`rocketmq_cluster`、`rocketmq_cluster_credential`、`rocketmq_metrics` 四张表，覆盖 RocketMQ 运维巡检 P0。M0024:K8S 建立 `k8s_check`、`k8s_cluster`、`k8s_cluster_credential`、`k8s_entry_service`、`k8s_expect_empty`、`k8s_metrics` 六张表，覆盖 K8s 集群巡检 S2 Web 层。M0025:CMDB 建立 `cmdb_asset` 和 `cmdb_relation` 两张表，作为纯引用层的资产台账。M0026:WEEKLY_REPORT_EMAIL 在 `project` 表新增第三组调度配置以支持周报定时邮件。M0027:LOG_MONITOR 建立 `log_error_snapshot` 表，引入日志监控快照。M0028:SYSTEM_HEALTH 建立 `system_health` KV 状态表，实现服务端自监控，每检查项一行 upsert。M0029:OPS_TODO 建立 `ops_todo` 表，巡检 fail 对象自动生成工作项。M0030:OPS_TODO_NOTIFY 为运维待办通知增加 `notified_at` 字段，支持 12h 跨行继承。

### 0031–0041：开放接口与智能化

此阶段引入 OpenAPI Token、AI 解读、数据对账、门户化等高级能力。M0031:API_TOKEN 建立 `api_token` 表，为用户签发只读 B8/B9 机器凭据。M0032:API_CALL_STATS 建立 `log_api_daily` 表，口径已用生产 GEN_DAY=20261116 全天数据验证。M0033:SYNC_RECONCILIATION 建立 `sync_check_run`、`sync_check_table_result`、`sync_pair` 三张表，实现数据同步对账。M0034:AI_INTERPRETATION 建立 `ai_interpretation` 表，缓存 AI 解读结果。M0035:AI_SLOW_SQL_ADVICE 建立 `ai_slow_sql_advice` 表，提供 AI 慢 SQL 优化建议。M0036:USER_DEFAULT_PROJECT 实现首页门户化。M0037:ALERT_SLOW_SQL_DIAGNOSIS 建立 `alert_slow_sql_snapshot` 和 `ai_slow_sql_diagnosis` 两张表，增强告警详情慢 SQL 诊断。M0038:LLM_PROVIDER_SETTINGS 建立 `llm_model` 和 `llm_provider` 两张表，支持大模型供应商界面配置。M0039:WECOM_ALERT_NOTIFY 引入企业微信告警通知，Webhook 密文绑定项目 slug。M0040:MFA_IDENTITY 建立 `mfa_bind_permit`、`mfa_challenge`、`mfa_recovery_code`、`user_mfa_factor` 四张表，实现组合鉴别。M0041:RBAC_SEPARATION 建立 `user_global_role` 和 `approval_request` 两张表，完成 RBAC 权限分离。

### 0042–0051：运营闭环与部署台账

此阶段补齐归档状态、导航开关、限流、部署台账等运营能力。M0042:SYSTEM_MESSAGE_BATCH 实现系统消息批量操作。M0043:ALERT_STATUS_ARCHIVED 为告警状态扩展"已归档"。M0044:OPS_TODO_ARCHIVED 为运维待办状态扩展"已归档"。M0045:INSPECTION_RUN_ARCHIVED 为巡检历史状态扩展"已归档"。M0046:APPROVAL_ARCHIVED 为审批记录状态扩展"已归档"。M0047:NAV_MODULE_TOGGLE 实现项目二级导航模块启用/关闭，同日需求变更从 6 个入口扩展到 16 个入口。M0048:NOTIFY_SCENE_TOGGLE 实现项目级消息推送场景开关，覆盖巡检异常、运维待办、数据对账等场景。M0049:EMAIL_TOKENS_AND_SYSTEM_SMTP 建立 `system_smtp` 和 `user_email_token` 两张表，支持邮箱绑定、邮件令牌及密码重置/邮箱核验邮件。M0050:RATE_LIMIT_HIT 建立 `rate_limit_hit` 表，持久化匿名页限流账本。M0051:DEPLOYMENT 建立 `deploy_app`、`deploy_artifact`、`deploy_environment`、`deploy_order`、`deploy_order_target`、`deploy_run`、`deploy_run_health`、`deploy_run_log`、`deploy_target`、`deploy_template` 共十张表，引入完整的部署台账、需求单及执行证据体系。

## 兼容与回滚

**只追加、不修改**：迁移脚本一旦合入主干即视为不可变。后续版本段只能通过新增迁移编号来变更 schema，不允许回头修改已有迁移脚本的 DDL 语句。这一约束保证了任何环境的迁移序列均可从头重放。

**schema_version 登记**：系统通过 `app_setting` 表（M0001:IDENTITY 创建）记录当前已执行到的迁移版本号。启动时按编号顺序比对，仅执行版本号大于已登记值的迁移脚本，确保幂等性。

**备份后再升级**：升级前须对 SQLite 数据库文件进行完整备份。由于迁移涉及建表、加列、约束升级（如 M0019 将 `alert_rules` 唯一约束从 `(scope, metric)` 改为 `(scope, metric, level)`）以及类型修正（如 M0016 将 `slow_sql_history.instance_id` 从 INTEGER 改为 TEXT），一旦回滚需还原至备份快照。

**类型修正的破坏性**：M0016:SLOW_SQL_INSTANCE_TEXT 将 `slow_sql_history.instance_id` 从 INTEGER 修正为 TEXT，属于不兼容变更。SQLite 的 `ALTER TABLE ... ALTER COLUMN` 能力有限，此类修正实际上需要重建表并迁移数据，因此回滚时必须依赖备份恢复，无法通过简单 DDL 逆转。

**约束升级的兼容性**：M0019:ALERT_RULES_TWO_LEVELS 将 `alert_rules` 唯一约束从 `(scope, metric)` 升级为 `(scope, metric, level)`，属于放宽约束的变更——旧数据在新约束下仍然合法，因此该迁移在回滚场景下风险较低，但回滚后新增的 `level` 维度数据将丢失。

## 改动指引

新增迁移时须遵循以下流程：

1. **编号递增**：在迁移目录下新建以 `M{NNNN}_{DOMAIN}` 命名的迁移脚本，编号取当前最大编号加一。编号不可复用、不可跳号。

2. **命名规范**：迁移名采用"领域_动作"大写蛇形格式，如 `HOST_CREDENTIAL`、`NOTIFY_SUPPRESSION`。领域部分应能唯一标识所属业务域，动作部分应能概括变更类型（建表、加列、约束升级等）。

3. **表-迁移映射同步**：每新增一张表或新增一列，须同步更新表-迁移映射文档，确保映射关系与迁移脚本一致。映射格式为 `表名: M{NNNN}:{MIGRATION_NAME}`。

4. **不可变原则**：已合入主干的迁移脚本不可修改。若需变更已迁移的表结构，只能通过新增迁移编号实现。

5. **设计文档引用**：复杂迁移须在迁移脚本头部注释中引用对应的设计文档路径，如 M0022:FLINK_CDC 引用 `docs/designs/2026-11-08-flink-cdc-implementation-plan.md §0.1`，M0023:ROCKETMQ 引用 `docs/designs/2026-11-09-rocketmq-inspection-design.md §6`。

6. **升级前备份**：执行迁移前须对 SQLite 数据库文件进行完整备份，备份文件命名应包含时间戳与版本号，以便在迁移失败时快速回滚。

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
| M0051 | `DEPLOYMENT` | 部署台账、需求单及执行证据。台账引用在语句结束时检查， |
