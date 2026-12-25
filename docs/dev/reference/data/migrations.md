# 迁移序列与演进

> 代码参考文档 · 依据 `data/migrations` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 演进概览

IIMS 数据库 schema 以迁移编号 M0001–M0052 线性递增，每次迁移只做追加（ADD COLUMN / CREATE TABLE / 新增约束），不做破坏性变更。迁移脚本按编号顺序执行，执行完成后在 `schema_version` 表登记当前版本号，后续升级以此版本号做增量判定。

整体演进可归纳为六条主线：

1. **身份与权限**：M0001 建立 user / role / membership / session / app_setting 基础表，M0031 追加 API Token 机器凭据，M0040 引入 MFA 组合鉴别，M0041 拆分 RBAC 全局角色。
2. **资产与目标**：M0002 建立 project / db_instance / http_target，M0003 建立 host_assets / host_metrics，M0025 引入 CMDB 资产台账（纯引用层）。
3. **巡检引擎**：M0009 建立 inspection_run 轮次表，M0010 建立 item_result 逐项结果表，M0011 区分调度与触发的轮次，M0020 扩展调度频率至每小时。
4. **监控与告警**：M0015 慢 SQL 历史归档，M0017 SMTP 邮件通知 + 告警规则表，M0018 时序指标表 + 告警状态字段，M0019 告警规则唯一约束升级。
5. **运维闭环**：M0029 运维待办，M0030 待办通知，M0033 数据同步对账，M0037 告警详情慢 SQL 增强。
6. **平台治理**：M0028 服务端自监控，M0032 接口调用分析，M0036 首页门户化，M0047 导航模块开关，M0051 部署台账，M0052 统一资源管理。

---

## 关键阶段

### 0001–0010：基础骨架

此段建立系统最核心的领域模型。

| 迁移 | 名称 | 补齐能力 |
|---|---|---|
| M0001 | IDENTITY | 身份与授权：user、role、membership、session、app_setting、audit_log 六表 |
| M0002 | PROJECTS | 项目 + HTTP/DB 目标：project、db_instance、http_target |
| M0003 | MONITORING | 主机巡检：host_assets + host_metrics |
| M0004 | HOST_CREDENTIAL | 项目级 SSH 凭据：host_credential |
| M0005 | HOST_ENABLED_AND_OVERRIDE | 主机启用开关 + 主机级凭据覆盖：host_credential_override |
| M0006 | SCHEDULE | 项目级定时任务 |
| M0007 | HOST_OVERRIDE_PORT | 主机级覆盖新增 port 列 |
| M0008 | HOST_CREDENTIAL_PORT | 项目级凭据新增 port 列 |
| M0009 | INSPECTION_RUN | 巡检轮次表 inspection_run |
| M0010 | ITEM_RESULT | 检查项逐项结果表 item_result |

### 0011–0020：调度、上报与告警

此段补齐调度频率、Agent 上报通道、慢 SQL 归档、时序指标与告警规则。

| 迁移 | 名称 | 补齐能力 |
|---|---|---|
| M0011 | INSPECT_SCHEDULE | 巡检调度，区分调度与触发的轮次 |
| M0012 | HOST_AGENT | 主机主动上报通道：host_agent |
| M0015 | SLOW_SQL_HISTORY | 慢 SQL 历史归档表 slow_sql_history |
| M0016 | SLOW_SQL_INSTANCE_TEXT | slow_sql_history.instance_id 类型修正（INTEGER → TEXT） |
| M0017 | SMTP_AND_ALERT_RULES | SMTP 邮件通知配置 + 告警规则表 alert_rules / alert_records |
| M0018 | METRIC_TIMESERIES | 时序指标表 metric_timeseries + 告警状态字段 |
| M0019 | ALERT_RULES_TWO_LEVELS | alert_rules 唯一约束升级——从 (scope, metric) 改为 (scope, metric, level) |
| M0020 | SCHEDULE_FREQUENCY | 调度频率扩展（每小时巡检改造） |

### 0021–0030：多通道巡检与运维闭环

此段引入通知抑制、Flink CDC / RocketMQ / K8s 多通道巡检、日志监控、自监控、运维待办及周报邮件。

| 迁移 | 名称 | 补齐能力 |
|---|---|---|
| M0021 | NOTIFY_SUPPRESSION | 通知抑制支持（每小时巡检改造） |
| M0022 | FLINK_CDC | Flink CDC 数据同步链路巡检（flink_check / flink_link / flink_link_credential / flink_metrics / zk_metrics） |
| M0023 | ROCKETMQ | RocketMQ 运维巡检 P0（rocketmq_cluster / rocketmq_cluster_credential / rocketmq_check / rocketmq_metrics） |
| M0024 | K8S | K8s 集群巡检 S2 Web 层（k8s_cluster / k8s_cluster_credential / k8s_check / k8s_metrics / k8s_entry_service / k8s_expect_empty） |
| M0025 | CMDB | CMDB 资产台账（cmdb_asset / cmdb_relation），纯引用层 |
| M0026 | WEEKLY_REPORT_EMAIL | 周报定时邮件，project 表第三组调度配置 |
| M0027 | LOG_MONITOR | 日志监控快照（log_error_snapshot） |
| M0028 | SYSTEM_HEALTH | 服务端自监控，每检查项一行 upsert 的 KV 状态表 system_health |
| M0029 | OPS_TODO | 运维待办闭环：巡检 fail 对象自动生成工作项 ops_todo |
| M0030 | OPS_TODO_NOTIFY | 运维待办通知，notified_at 是 12h 跨行继承 |

### 0031–0041：开放接口、AI 能力与门户化

此段引入 API Token、接口调用分析、数据同步对账、AI 解读/慢 SQL 建议、LLM 供应商配置、企业微信通知、MFA 与 RBAC 拆分。

| 迁移 | 名称 | 补齐能力 |
|---|---|---|
| M0031 | API_TOKEN | OpenAPI Token 机器凭据 api_token |
| M0032 | API_CALL_STATS | 接口调用分析 log_api_daily |
| M0033 | SYNC_RECONCILIATION | 数据同步对账 sync_pair / sync_check_run / sync_check_table_result |
| M0034 | AI_INTERPRETATION | AI 解读缓存 ai_interpretation |
| M0035 | AI_SLOW_SQL_ADVICE | AI 慢 SQL 优化建议 ai_slow_sql_advice |
| M0036 | USER_DEFAULT_PROJECT | 首页门户化 |
| M0037 | ALERT_SLOW_SQL_DIAGNOSIS | 告警详情慢 SQL 增强 ai_slow_sql_diagnosis / alert_slow_sql_snapshot |
| M0038 | LLM_PROVIDER_SETTINGS | 大模型供应商界面配置 llm_provider / llm_model |
| M0039 | WECOM_ALERT_NOTIFY | 企业微信告警通知，Webhook 密文绑定项目 slug |
| M0040 | MFA_IDENTITY | 组合鉴别 mfa_bind_permit / mfa_challenge / mfa_recovery_code / user_mfa_factor |
| M0041 | RBAC_SEPARATION | RBAC 拆分 user_global_role / approval_request |

---

## 兼容与回滚

**只追加原则。** 所有迁移脚本仅执行 `CREATE TABLE`、`ADD COLUMN`、`ALTER TABLE … ADD CONSTRAINT` 等追加操作，不执行 `DROP TABLE`、`DROP COLUMN` 或 `DELETE`。这意味着：

- 新增列一律带 `DEFAULT` 或允许 `NULL`，旧版本代码读取新 schema 时不会因缺列报错。
- 新增表不影响已有查询路径，旧代码忽略新表即可。

**schema_version 登记。** 每次迁移执行成功后，系统在 `schema_version` 表写入当前版本号。升级流程在启动时读取该版本号，仅执行大于已登记版本号的增量迁移，保证幂等。

**备份后再升级。** 升级前必须对 SQLite 文件执行完整备份（`cp` 或 `.backup` 命令）。若迁移失败或需要回退，直接用备份文件覆盖即可恢复至升级前状态，因为迁移本身不删除数据。

**约束变更的兼容处理。** 以 M0019 为例，alert_rules 唯一约束从 `(scope, metric)` 改为 `(scope, metric, level)` 时，先 DROP 旧约束再 ADD 新约束，但旧约束对应的列不删除，仅约束元组发生变化，因此已有行数据不受影响。

---

## 改动指引

新增迁移时遵循以下步骤：

1. **编号递增**：取当前最大编号 +1，命名格式 `M00XX`，大写英文 + 下划线，如 `M0053`。
2. **只追加**：新迁移只做 `CREATE TABLE` 或 `ADD COLUMN`。若需删除列或表，先在新迁移中将其标记为废弃（加注释），在后续大版本中统一清理。
3. **登记映射**：在表-迁移映射文档中追加新表与迁移编号的对应关系。
4. **schema_version 写入**：迁移脚本末尾执行 `INSERT INTO schema_version (version, applied_at) VALUES (?, datetime('now'))` 登记版本号。
5. **备份**：升级脚本在 `sqlite3` 连接打开前执行文件级备份，备份路径由部署台账 M0051 管理。
6. **测试**：在本地 SQLite 实例上执行迁移后，运行全量回归用例确认旧接口不受影响。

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
| M0052 | `UNIFIED_RESOURCES` | 统一部署资源（线下 VM 虚拟机 + 线上云资源）与需求单资源快照。 |

