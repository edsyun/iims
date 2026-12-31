# 数据库表结构

> 代码参考文档 · 依据 `data/schema` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 概览

### 身份与授权

该域覆盖用户生命周期、会话管理、多因素认证与细粒度权限控制。`user` 表存储账号主体及密码哈希、MFA 状态、登录失败计数与锁定策略；`session` 表维护服务端会话及 CSRF 令牌；`role` 与 `user_global_role` 实现全局角色分配；`membership` 表将用户绑定到具体项目并赋予 `role_code`；`mfa_bind_permit`、`mfa_challenge`、`mfa_recovery_code`、`user_mfa_factor` 四张表共同构成 MFA 绑定—挑战—恢复的完整流程；`approval_request` 表承载敏感操作（如角色变更、MFA 重置）的审批流；`api_token` 表支持基于 Token 的程序化访问；`user_email_token` 与 `system_smtp` 分别处理邮箱验证令牌与系统级 SMTP 发信配置；`rate_limit_hit` 记录限流命中情况。

### 项目与资产

该域管理巡检项目、被纳管的目标实例及 CMDB 资产。`project` 表是顶层组织单元，通过 `slug` 唯一标识，并持有定时调度参数（`schedule_enabled`、`schedule_time` 等）；`db_instance` 表登记数据库实例的连接信息；`http_target` 表登记 HTTP 探活目标；`host_assets` 表以 `(scope, ip)` 为主键维护主机资产清单；`host_credential` 与 `host_credential_override` 分别存储全局凭据和针对特定 IP 的覆盖凭据；`cmdb_asset` 与 `cmdb_relation` 构成通用 CMDB 资产及资产间拓扑关系。

### 巡检结果

该域记录巡检执行过程与产出。`inspection_run` 表是一次巡检运行的主记录，包含触发方式、进度、状态与报告路径；`item_result` 表存储单次运行中每个检查项的判定结果（`verdict`、`detail_json`）；`slow_sql_history` 表归档慢 SQL 采集数据；`log_error_snapshot` 表记录日志错误快照；`system_health` 表以键值形式存储系统健康指标。

### 指标与告警

该域负责指标采集、阈值规则与告警通知。`host_metrics` 表按 `(scope, ip, metric)` 维度存储采集值；`metric_timeseries` 表以 `(project_id, scope, scope_id, metric_name)` 为维度记录时序指标；`alert_rules` 表定义阈值规则（`metric`、`threshold`、`level`）；`alert_records` 表记录告警触发与通知状态，包含抑制（`suppressed`、`suppress_reason`）逻辑。

### 中间件

该域覆盖 Flink CDC、RocketMQ、Kubernetes 三类中间件的集群注册、凭据管理、指标采集与巡检。Flink 侧包含 `flink_link`（链路定义）、`flink_link_credential`（链路凭据）、`flink_check`（巡检结果）、`flink_metrics`（指标快照）、`zk_metrics`（ZooKeeper 指标）；RocketMQ 侧包含 `rocketmq_cluster`（集群定义）、`rocketmq_cluster_credential`（集群凭据）、`rocketmq_check`（巡检结果）、`rocketmq_metrics`（指标快照）；Kubernetes 侧包含 `k8s_cluster`（集群定义）、`k8s_cluster_credential`（集群凭据）、`k8s_entry_service`（入口服务）、`k8s_expect_empty`（预期空列表）、`k8s_check`（巡检结果）、`k8s_metrics`（指标快照）。

### 日志与统计

该域用于 API 调用统计与数据同步对账。`log_api_daily` 表按 `(scope, gen_day, instance_id, api)` 维度记录每日调用量、平均耗时、P95 耗时与错误计数；`sync_check_run` 表记录同步对账运行主状态；`sync_check_table_result` 表存储每张表的行数对比与校验和比对结果；`sync_pair` 表定义同步配对关系及目标端连接信息。

### 部署与资源

该域管理应用部署的全链路。`deploy_app` 表定义应用；`deploy_artifact` 表登记构建产物；`deploy_environment` 表定义部署环境；`deploy_template` 表存储部署模板（`definition_json`、`param_schema_json`）；`deploy_order` 表为部署工单；`deploy_order_target` 与 `deploy_order_resource` 分别记录工单的目标资产与资源快照；`deploy_target` 表维护应用—环境—资产的绑定关系；`deploy_run` 表记录每次部署执行的状态与日志；`deploy_run_log` 表存储部署输出日志流；`deploy_run_health` 表记录部署后健康验证结果。

### 大模型

该域管理 LLM 接入配置与 AI 辅助巡检结果。`llm_provider` 表定义模型供应商（`base_url`、`api_key_enc`）；`llm_model` 表注册具体模型及其上下文窗口、输出上限、推理级别等能力参数；`ai_interpretation` 表存储 AI 解读正文；`ai_slow_sql_advice` 表存储 AI 针对慢 SQL 的优化建议；`ai_slow_sql_diagnosis` 表存储 AI 对慢 SQL 的诊断结论；`alert_slow_sql_snapshot` 表存储告警触达时的慢 SQL 快照条目。

### 运维待办

`ops_todo` 表记录运维待办事项，通过 `source_kind` 与 `source_key` 关联到巡检或告警来源，`claimed_by` 与 `resolved_by` 跟踪认领与解决状态。

## 关键关系

### 项目维度

`project` 是顶层组织单元，其 `slug` 被 `inspection_run.project_slug` 引用以关联巡检运行。`membership` 表通过 `project_id` 将用户与项目绑定，`role_code` 字段引用 `role.code` 确定用户在该项目中的权限级别。`metric_timeseries`、`slow_sql_history`、`ops_todo` 均持有 `project_id` 列以归属到具体项目。

### 用户维度

`user.id` 是身份主键，被 `session.user_id`、`membership.user_id`、`api_token.user_id`、`approval_request.target_user_id`、`approval_request.requested_by`、`user_global_role.user_id`、`mfa_bind_permit.user_id`、`mfa_challenge.user_id`、`mfa_recovery_code.user_id`、`user_mfa_factor.user_id`、`user_email_token.user_id` 等多张表引用。`user_global_role` 通过 `role_code` 关联 `role.code` 实现全局角色分配。

### 数据库实例维度

`db_instance.id` 被 `slow_sql_history.instance_id`、`ai_slow_sql_advice.instance_id`、`ai_slow_sql_diagnosis.instance_id`、`log_api_daily.instance_id` 引用。`db_instance.project_id` 将实例归属到具体项目。`flink_link.db_instance_id` 将 Flink 链路关联到数据库实例。

### 巡检运行维度

`inspection_run.id` 作为 `item_result.run_id` 的外键，形成运行—结果的一主多从关系。`inspection_run.project_slug` 关联 `project.slug` 以定位项目。`slow_sql_history.run_id`、`log_error_snapshot.run_id` 均引用 `inspection_run.id` 记录巡检来源。`flink_check.run_id`、`rocketmq_check.run_id`、`k8s_check.run_id` 分别引用 `inspection_run.id` 中间件巡检结果。

### 资产与中间件集群维度

`host_assets` 以 `(scope, ip)` 为主键。`host_credential` 以 `scope` 为前缀存储全局凭据；`host_credential_override` 以 `(scope, ip)` 为前缀存储针对特定 IP 的覆盖凭据，形成"全局—覆盖"的两级凭据优先级。`flink_link.id` 与 `flink_check`、`flink_metrics`、`flink_link_credential` 通过 `link_id` 关联。`rocketmq_cluster.id` 与 `rocketmq_check`、`rocketmq_metrics`、`rocketmq_cluster_credential` 通过 `cluster_id` 关联。`k8s_cluster.id` 与 `k8s_check`、`k8s_metrics`、`k8s_cluster_credential` 通过 `cluster_id` 关联。

### 同步对账维度

`sync_pair.id` 被 `sync_check_run.pair_id` 引用。`sync_check_run.id` 被 `sync_check_table_result.run_id` 引用，形成运行—结果的一主多从关系。

### 部署与资源维度

`deploy_app.id` 被 `deploy_artifact.app_id`、`deploy_target.app_id`、`deploy_order.app_id`、`deploy_run.app_id` 引用。`deploy_environment.id` 被 `deploy_target.environment_id`、`deploy_order.environment_id`、`deploy_run.environment_id` 引用。`deploy_order.id` 被 `deploy_order_target.order_id`、`deploy_run.order_id` 引用。`deploy_run.id` 被 `deploy_run_health.run_id`、`deploy_run_log.run_id` 引用。`deploy_resource.id` 被 `deploy_order_resource.resource_id` 引用。

### AI 分析维度

`ai_interpretation` 以 `(scope, kind, ref_key)` 维度存储 AI 解读结果，`ref_key` 可能指向 `inspection_run.id` 或 `alert_records.id`。`ai_slow_sql_advice` 以 `(scope, run_id, instance_id, sql_digest)` 维度存储 AI 优化建议。`ai_slow_sql_diagnosis` 以 `(scope, instance_id, sql_digest)` 维度存储 AI 诊断结论。`alert_slow_sql_snapshot` 以 `alert_id` 引用告警记录。

### 指标时序维度

`metric_timeseries` 以 `(project_id, scope, scope_id, metric_name)` 为复合维度，`scope_id` 可能指向 `db_instance.id`、`host_assets.ip` 或 `flink_link.id` 等，取决于 `scope` 列的值。`host_metrics` 以 `(scope, ip, metric)` 为复合维度。

## 改动指引

### 新增巡检项

在 `item_result` 表所在巡检域新增检查项时，需确认 `inspection_run` 的 `kind` 列枚举值是否需要扩展；`item_result.kind` 与 `item_result.verdict` 的取值范围需同步更新。若该巡检项涉及中间件集群，需在对应集群表（`flink_link`、`rocketmq_cluster`、`k8s_cluster`）中新增记录并在 `inspection_run` 中关联。

### 调整指标采集

修改 `host_metrics` 或 `metric_timeseries` 的采集逻辑时，需同步更新 `alert_rules` 中的 `metric` 阈值规则，以及 `alert_records` 的 `metric` 字段取值范围。`metric_timeseries` 的 `(scope, scope_id)` 复合维度需确保 `scope_id` 与被采集实体的主键一致。

### 新增中间件集群类型

参照 Flink/RocketMQ/K8S 的三表模式（集群定义表 + 集群凭据表 + 巡检结果表 + 指标快照表）新增集群类型。集群定义表需包含 `scope`、`id`、`name`、`enabled` 等基础列；凭据表需包含 `scope`、`cluster_id`（或 `link_id`）及加密凭据列；巡检结果表需包含 `run_id`、`verdict`、`severity`、`metrics_json` 等列。

### 变更凭据存储策略

`host_credential` 与 `host_credential_override` 采用"全局—覆盖"两级优先级。`host_credential` 以 `scope` 为前缀存储全局凭据；`host_credential_override` 以 `(scope, ip)` 为前缀存储覆盖凭据。`db_instance`、`flink_link_credential`、`rocketmq_cluster_credential`、`k8s_cluster_credential` 均使用 `_enc` 后缀标识加密凭据列，变更时需同步更新解密逻辑。

### 扩展 LLM 模型配置

`llm_provider` 表新增供应商后，`llm_model` 表通过 `provider_id` 关联。`llm_model` 的 `input_kinds`、`capabilities`、`reasoning_levels` 等列控制 AI 能力的边界，`ai_interpretation`、`ai_slow_sql_advice`、`ai_slow_sql_diagnosis` 的 `model` 列引用 `llm_model.id`（或 `llm_model.model_id`）确定使用的模型。

### 新增部署环境

`deploy_environment` 表需新增记录后，`deploy_target` 表绑定应用—环境—资产关系；`deploy_order` 与 `deploy_run` 通过 `environment_id` 关联到具体环境。`deploy_order_resource` 的 `resource_id` 引用 `deploy_resource`，需确保资源类型（`class`、`kind`）与部署场景匹配。

### SSH 主机信任与登录账本

`host_key_trust` 表以 `(scope, ip, port)` 三列为联合主键，其中 `scope` 为 TEXT 类型并以外键引用 `project(slug)`，删除项目时级联清除。`port` 列受 CHECK 约束，取值范围 1–65535。`fingerprint` 列要求长度恰好为 50 个字符。`revision` 列为 INTEGER，默认值 1，CHECK 约束其类型为整数且 ≥ 1，用于追踪同一主机信任条目的修订次数。

登录限流复用已有的 `rate_limit_hit` 表，该表以 `kind` 字段区分维度（如 `login_ip`、`ip`、`email`、`reset_ip`、`reset_token`），`key` 字段存储维度取值，`hit_at` 记录纪元秒级时间戳。`rate_limit.py` 中 `allow_login` 函数在密码校验前调用 `rate_limit_dao.reserve_hit` 占用配额，窗口 900 秒、上限 30 次、最大键数 4096；未放行的请求不记账。每次调用前先执行 `prune_older_than` 清理窗口外的过期记录，仅清理登录桶。邮件找回与密码重置单独计算配额、容量与清理范围。

## 表清单（机械抽取）

共 73 张业务表（不含 `schema_version`）：以内存库跑完 `MIGRATIONS` 后的最终形状为准，`alert_rules_new` / `slow_sql_history_v16` 这类重建中间表已随 `RENAME` 合并。

| 表 | 引入迁移 | 列数 | 主要列 |
| --- | --- | --- | --- |
| `ai_interpretation` | M0034:AI_INTERPRETATION | 9 | `id`, `scope`, `kind`, `ref_key`, `status`, `content` … |
| `ai_slow_sql_advice` | M0035:AI_SLOW_SQL_ADVICE | 12 | `id`, `scope`, `run_id`, `instance_id`, `sql_digest`, `input_hash` … |
| `ai_slow_sql_diagnosis` | M0037:ALERT_SLOW_SQL_DIAGNOSIS | 11 | `id`, `scope`, `instance_id`, `sql_digest`, `input_hash`, `model` … |
| `alert_records` | M0017:SMTP_AND_ALERT_RULES | 15 | `id`, `scope`, `ip`, `metric`, `value`, `threshold` … |
| `alert_rules` | M0017:SMTP_AND_ALERT_RULES | 8 | `id`, `scope`, `metric`, `threshold`, `level`, `enabled` … |
| `alert_slow_sql_snapshot` | M0037:ALERT_SLOW_SQL_DIAGNOSIS | 3 | `alert_id`, `entries`, `created_at` |
| `api_token` | M0031:API_TOKEN | 8 | `id`, `user_id`, `name`, `token_hash`, `token_prefix`, `created_at` … |
| `app_setting` | M0001:IDENTITY | 2 | `key`, `value` |
| `approval_request` | M0041:RBAC_SEPARATION | 14 | `id`, `kind`, `target_user_id`, `requested_by`, `payload_json`, `payload_hash` … |
| `audit_log` | M0001:IDENTITY | 9 | `id`, `at`, `user_id`, `action`, `object_type`, `object_id` … |
| `cmdb_asset` | M0025:CMDB | 11 | `scope`, `id`, `asset_type`, `asset_key`, `environment`, `owner` … |
| `cmdb_relation` | M0025:CMDB | 6 | `scope`, `from_id`, `to_id`, `rel_kind`, `note`, `created_at` |
| `db_instance` | M0002:PROJECTS | 15 | `id`, `project_id`, `name`, `system`, `kind`, `host` … |
| `deploy_app` | M0051:DEPLOYMENT | 10 | `scope`, `id`, `name`, `kind`, `parent_id`, `owner` … |
| `deploy_artifact` | M0051:DEPLOYMENT | 11 | `scope`, `id`, `app_id`, `version`, `kind`, `reference` … |
| `deploy_environment` | M0051:DEPLOYMENT | 7 | `scope`, `id`, `name`, `kind`, `note`, `created_at` … |
| `deploy_order` | M0051:DEPLOYMENT | 24 | `scope`, `id`, `title`, `reason`, `status`, `app_id` … |
| `deploy_order_resource` | M0052:UNIFIED_RESOURCES | 12 | `scope`, `order_id`, `seq`, `resource_id`, `class`, `kind` … |
| `deploy_order_target` | M0051:DEPLOYMENT | 10 | `scope`, `order_id`, `seq`, `target_id`, `asset_id`, `asset_type` … |
| `deploy_resource` | M0052:UNIFIED_RESOURCES | 14 | `scope`, `id`, `class`, `kind`, `name`, `environment_id` … |
| `deploy_run` | M0051:DEPLOYMENT | 18 | `id`, `scope`, `order_id`, `app_id`, `environment_id`, `status` … |
| `deploy_run_health` | M0051:DEPLOYMENT | 9 | `scope`, `run_id`, `asset_type`, `asset_key`, `status`, `verdict` … |
| `deploy_run_log` | M0051:DEPLOYMENT | 6 | `scope`, `run_id`, `seq`, `stream`, `line`, `created_at` |
| `deploy_target` | M0051:DEPLOYMENT | 9 | `scope`, `id`, `app_id`, `environment_id`, `asset_id`, `role` … |
| `deploy_template` | M0051:DEPLOYMENT | 12 | `scope`, `id`, `app_id`, `name`, `executor_kind`, `definition_json` … |
| `flink_check` | M0022:FLINK_CDC | 14 | `id`, `scope`, `link_id`, `run_id`, `collected_at`, `verdict` … |
| `flink_link` | M0022:FLINK_CDC | 16 | `scope`, `id`, `name`, `rest_urls`, `cluster`, `job_name` … |
| `flink_link_credential` | M0022:FLINK_CDC | 5 | `scope`, `link_id`, `auth_user`, `auth_password_enc`, `updated_at` |
| `flink_metrics` | M0022:FLINK_CDC | 5 | `id`, `scope`, `link_id`, `collected_at`, `metrics_json` |
| `host_agent` | M0012:HOST_AGENT | 13 | `scope`, `ip`, `token_hash`, `token_created_at`, `token_used_at`, `agent_version` … |
| `host_assets` | M0003:MONITORING | 8 | `scope`, `ip`, `type`, `environment`, `notes`, `updated_at` … |
| `host_credential` | M0004:HOST_CREDENTIAL | 6 | `scope`, `username`, `password_enc`, `key_path_enc`, `updated_at`, `port` |
| `host_credential_override` | M0005:HOST_ENABLED_AND_OVERRIDE | 7 | `scope`, `ip`, `username`, `password_enc`, `key_path_enc`, `updated_at` … |
| `host_key_trust` | M0053:HOST_KEY_TRUST | 5 | `scope`, `ip`, `port`, `fingerprint`, `revision` |
| `host_metrics` | M0003:MONITORING | 7 | `id`, `scope`, `ip`, `metric`, `value`, `text_value` … |
| `http_target` | M0002:PROJECTS | 12 | `id`, `project_id`, `name`, `system`, `url`, `expected_status` … |
| `inspection_run` | M0009:INSPECTION_RUN | 13 | `id`, `project_slug`, `kind`, `triggered_by`, `started_at`, `finished_at` … |
| `item_result` | M0010:ITEM_RESULT | 9 | `id`, `run_id`, `kind`, `ordinal`, `name`, `system` … |
| `k8s_check` | M0024:K8S | 17 | `id`, `scope`, `cluster_id`, `run_id`, `collected_at`, `hits_json` … |
| `k8s_cluster` | M0024:K8S | 18 | `scope`, `id`, `name`, `base_url`, `auth_mode`, `monitoring_namespace` … |
| `k8s_cluster_credential` | M0024:K8S | 4 | `scope`, `cluster_id`, `token_enc`, `updated_at` |
| `k8s_entry_service` | M0024:K8S | 4 | `scope`, `cluster_id`, `ident`, `created_at` |
| `k8s_expect_empty` | M0024:K8S | 4 | `scope`, `cluster_id`, `ident`, `created_at` |
| `k8s_metrics` | M0024:K8S | 5 | `id`, `scope`, `cluster_id`, `collected_at`, `metrics_json` |
| `llm_model` | M0038:LLM_PROVIDER_SETTINGS | 14 | `id`, `provider_id`, `model_id`, `context_window`, `max_output_tokens`, `input_kinds` … |
| `llm_provider` | M0038:LLM_PROVIDER_SETTINGS | 9 | `id`, `name`, `api_format`, `base_url`, `api_key_enc`, `enabled` … |
| `log_api_daily` | M0032:API_CALL_STATS | 12 | `id`, `scope`, `gen_day`, `instance_id`, `source`, `api` … |
| `log_error_snapshot` | M0027:LOG_MONITOR | 13 | `id`, `run_id`, `project_slug`, `instance_uuid`, `gen_day`, `tenant_id` … |
| `membership` | M0001:IDENTITY | 4 | `user_id`, `project_id`, `role_code`, `created_at` |
| `metric_timeseries` | M0018:METRIC_TIMESERIES | 8 | `id`, `project_id`, `scope`, `scope_id`, `metric_name`, `metric_value` … |
| `mfa_bind_permit` | M0040:MFA_IDENTITY | 9 | `id`, `user_id`, `purpose`, `token_digest`, `credential_version`, `issued_by` … |
| `mfa_challenge` | M0040:MFA_IDENTITY | 11 | `id`, `user_id`, `purpose`, `csrf_token`, `created_at`, `expires_at` … |
| `mfa_recovery_code` | M0040:MFA_IDENTITY | 4 | `user_id`, `code_hash`, `created_at`, `used_at` |
| `ops_todo` | M0029:OPS_TODO | 19 | `id`, `project_id`, `source_kind`, `source_key`, `title`, `detail` … |
| `project` | M0002:PROJECTS | 40 | `slug`, `project_id`, `name`, `customer`, `note`, `enabled` … |
| `rate_limit_hit` | M0050:RATE_LIMIT_HIT | 4 | `id`, `kind`, `key`, `hit_at` |
| `rocketmq_check` | M0023:ROCKETMQ | 14 | `id`, `scope`, `cluster_id`, `run_id`, `collected_at`, `verdict` … |
| `rocketmq_cluster` | M0023:ROCKETMQ | 17 | `scope`, `id`, `name`, `ks_api_url`, `dashboard_url`, `nodeport_endpoints` … |
| `rocketmq_cluster_credential` | M0023:ROCKETMQ | 6 | `scope`, `cluster_id`, `dashboard_user`, `ks_token_enc`, `dashboard_password_enc`, `updated_at` |
| `rocketmq_metrics` | M0023:ROCKETMQ | 5 | `id`, `scope`, `cluster_id`, `collected_at`, `metrics_json` |
| `role` | M0001:IDENTITY | 5 | `code`, `name`, `description`, `is_builtin`, `rank` |
| `session` | M0001:IDENTITY | 9 | `id`, `user_id`, `csrf_token`, `expires_at`, `ip`, `user_agent` … |
| `slow_sql_history` | M0015:SLOW_SQL_HISTORY | 15 | `id`, `run_id`, `project_id`, `instance_id`, `sql_digest`, `sql_template` … |
| `sync_check_run` | M0033:SYNC_RECONCILIATION | 14 | `id`, `scope`, `pair_id`, `pair_name`, `day`, `sync_check_trigger` … |
| `sync_check_table_result` | M0033:SYNC_RECONCILIATION | 19 | `id`, `scope`, `run_id`, `table_name`, `source_rows`, `target_rows` … |
| `sync_pair` | M0033:SYNC_RECONCILIATION | 14 | `id`, `scope`, `name`, `source_instance_id`, `source_database`, `target_host` … |
| `system_health` | M0028:SYSTEM_HEALTH | 6 | `key`, `value_text`, `value_at`, `notified_at`, `read_at`, `archived` |
| `system_smtp` | M0049:EMAIL_TOKENS_AND_SYSTEM_SMTP | 9 | `id`, `host`, `port`, `user`, `password_enc`, `from_addr` … |
| `user` | M0001:IDENTITY | 17 | `id`, `username`, `display_name`, `password_json`, `must_change_password`, `is_superadmin` … |
| `user_email_token` | M0049:EMAIL_TOKENS_AND_SYSTEM_SMTP | 9 | `id`, `user_id`, `email_snapshot`, `purpose`, `token_hash`, `created_at` … |
| `user_global_role` | M0041:RBAC_SEPARATION | 5 | `user_id`, `role_code`, `granted_by`, `granted_at`, `updated_at` |
| `user_mfa_factor` | M0040:MFA_IDENTITY | 10 | `user_id`, `state`, `secret_enc`, `pending_secret_enc`, `created_at`, `activated_at` … |
| `zk_metrics` | M0022:FLINK_CDC | 5 | `id`, `scope`, `node_id`, `collected_at`, `metrics_json` |

### 完整列定义

#### `ai_interpretation`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `kind` | TEXT |
| `ref_key` | TEXT |
| `status` | TEXT |
| `content` | TEXT |
| `reason` | TEXT |
| `model` | TEXT |
| `created_at` | TEXT |

#### `ai_slow_sql_advice`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `run_id` | INTEGER |
| `instance_id` | TEXT |
| `sql_digest` | TEXT |
| `input_hash` | TEXT |
| `model` | TEXT |
| `prompt_version` | TEXT |
| `advice_json` | TEXT |
| `status` | TEXT |
| `reason` | TEXT |
| `created_at` | TEXT |

#### `ai_slow_sql_diagnosis`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `instance_id` | TEXT |
| `sql_digest` | TEXT |
| `input_hash` | TEXT |
| `model` | TEXT |
| `prompt_version` | TEXT |
| `diagnosis_json` | TEXT |
| `status` | TEXT |
| `reason` | TEXT |
| `created_at` | TEXT |

#### `alert_records`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `ip` | TEXT |
| `metric` | TEXT |
| `value` | REAL |
| `threshold` | REAL |
| `level` | TEXT |
| `triggered_at` | TEXT |
| `notified` | INTEGER |
| `notified_at` | TEXT |
| `notify_channel` | TEXT |
| `notify_error` | TEXT |
| `suppressed` | INTEGER |
| `suppress_reason` | TEXT |
| `status` | TEXT |

#### `alert_rules`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `metric` | TEXT |
| `threshold` | REAL |
| `level` | TEXT |
| `enabled` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `alert_slow_sql_snapshot`

| 列 | 类型 |
| --- | --- |
| `alert_id` | INTEGER |
| `entries` | TEXT |
| `created_at` | TEXT |

#### `api_token`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `user_id` | TEXT |
| `name` | TEXT |
| `token_hash` | TEXT |
| `token_prefix` | TEXT |
| `created_at` | TEXT |
| `last_used_at` | TEXT |
| `revoked_at` | TEXT |

#### `app_setting`

| 列 | 类型 |
| --- | --- |
| `key` | TEXT |
| `value` | TEXT |

#### `approval_request`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `kind` | TEXT |
| `target_user_id` | TEXT |
| `requested_by` | TEXT |
| `payload_json` | TEXT |
| `payload_hash` | TEXT |
| `status` | TEXT |
| `note` | TEXT |
| `decision_note` | TEXT |
| `created_at` | TEXT |
| `expires_at` | TEXT |
| `decided_by` | TEXT |
| `decided_at` | TEXT |
| `executed_at` | TEXT |

#### `audit_log`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `at` | TEXT |
| `user_id` | TEXT |
| `action` | TEXT |
| `object_type` | TEXT |
| `object_id` | TEXT |
| `project_id` | TEXT |
| `detail_json` | TEXT |
| `ip` | TEXT |

#### `cmdb_asset`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `asset_type` | TEXT |
| `asset_key` | TEXT |
| `environment` | TEXT |
| `owner` | TEXT |
| `department` | TEXT |
| `criticality` | TEXT |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `cmdb_relation`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `from_id` | TEXT |
| `to_id` | TEXT |
| `rel_kind` | TEXT |
| `note` | TEXT |
| `created_at` | TEXT |

#### `db_instance`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `project_id` | TEXT |
| `name` | TEXT |
| `system` | TEXT |
| `kind` | TEXT |
| `host` | TEXT |
| `port` | INTEGER |
| `username` | TEXT |
| `password_enc` | TEXT |
| `database` | TEXT |
| `timeout_seconds` | REAL |
| `enabled` | INTEGER |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_app`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `name` | TEXT |
| `kind` | TEXT |
| `parent_id` | TEXT |
| `owner` | TEXT |
| `department` | TEXT |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_artifact`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `app_id` | TEXT |
| `version` | TEXT |
| `kind` | TEXT |
| `reference` | TEXT |
| `digest` | TEXT |
| `note` | TEXT |
| `created_by` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_environment`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `name` | TEXT |
| `kind` | TEXT |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_order`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `title` | TEXT |
| `reason` | TEXT |
| `status` | TEXT |
| `app_id` | TEXT |
| `environment_id` | TEXT |
| `template_id` | TEXT |
| `artifact_id` | TEXT |
| `spec_json` | TEXT |
| `spec_hash` | TEXT |
| `health_check` | INTEGER |
| `requested_by` | TEXT |
| `requested_at` | TEXT |
| `expires_at` | TEXT |
| `decided_by` | TEXT |
| `decided_at` | TEXT |
| `decision_note` | TEXT |
| `cancelled_by` | TEXT |
| `cancelled_at` | TEXT |
| `cancel_note` | TEXT |
| `rollback_of_run_id` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_order_resource`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `order_id` | TEXT |
| `seq` | INTEGER |
| `resource_id` | TEXT |
| `class` | TEXT |
| `kind` | TEXT |
| `name` | TEXT |
| `ip` | TEXT |
| `spec_text` | TEXT |
| `apps` | TEXT |
| `note` | TEXT |
| `ext_json` | TEXT |

#### `deploy_order_target`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `order_id` | TEXT |
| `seq` | INTEGER |
| `target_id` | TEXT |
| `asset_id` | TEXT |
| `asset_type` | TEXT |
| `asset_key` | TEXT |
| `asset_name` | TEXT |
| `role` | TEXT |
| `note` | TEXT |

#### `deploy_resource`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `class` | TEXT |
| `kind` | TEXT |
| `name` | TEXT |
| `environment_id` | TEXT |
| `ip` | TEXT |
| `spec_text` | TEXT |
| `apps` | TEXT |
| `note` | TEXT |
| `ext_json` | TEXT |
| `created_by` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_run`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `order_id` | TEXT |
| `app_id` | TEXT |
| `environment_id` | TEXT |
| `status` | TEXT |
| `executor_kind` | TEXT |
| `requested_by` | TEXT |
| `requested_ip` | TEXT |
| `queued_at` | TEXT |
| `started_at` | TEXT |
| `finished_at` | TEXT |
| `exit_code` | INTEGER |
| `note` | TEXT |
| `rollback_source_run_id` | INTEGER |
| `rollback_spec_json` | TEXT |
| `log_truncated` | INTEGER |
| `log_line_count` | INTEGER |

#### `deploy_run_health`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `run_id` | INTEGER |
| `asset_type` | TEXT |
| `asset_key` | TEXT |
| `status` | TEXT |
| `verdict` | TEXT |
| `inspection_run_id` | INTEGER |
| `checked_at` | TEXT |
| `note` | TEXT |

#### `deploy_run_log`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `run_id` | INTEGER |
| `seq` | INTEGER |
| `stream` | TEXT |
| `line` | TEXT |
| `created_at` | TEXT |

#### `deploy_target`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `app_id` | TEXT |
| `environment_id` | TEXT |
| `asset_id` | TEXT |
| `role` | TEXT |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `deploy_template`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `app_id` | TEXT |
| `name` | TEXT |
| `executor_kind` | TEXT |
| `definition_json` | TEXT |
| `param_schema_json` | TEXT |
| `note` | TEXT |
| `created_by` | TEXT |
| `updated_by` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `flink_check`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `link_id` | TEXT |
| `run_id` | INTEGER |
| `collected_at` | TEXT |
| `verdict` | TEXT |
| `severity` | TEXT |
| `metrics_json` | TEXT |
| `warnings_json` | TEXT |
| `alerts_json` | TEXT |
| `fail_reasons_json` | TEXT |
| `messages_json` | TEXT |
| `actions_json` | TEXT |
| `state_json` | TEXT |

#### `flink_link`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `name` | TEXT |
| `rest_urls` | TEXT |
| `cluster` | TEXT |
| `job_name` | TEXT |
| `zk_endpoints` | TEXT |
| `source_kind` | TEXT |
| `target_kind` | TEXT |
| `db_instance_id` | TEXT |
| `schema_change_behavior` | TEXT |
| `consistency_tables` | TEXT |
| `shared_storage` | TEXT |
| `enabled` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `flink_link_credential`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `link_id` | TEXT |
| `auth_user` | TEXT |
| `auth_password_enc` | TEXT |
| `updated_at` | TEXT |

#### `flink_metrics`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `link_id` | TEXT |
| `collected_at` | TEXT |
| `metrics_json` | TEXT |

#### `host_agent`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `ip` | TEXT |
| `token_hash` | TEXT |
| `token_created_at` | TEXT |
| `token_used_at` | TEXT |
| `agent_version` | TEXT |
| `last_heartbeat_at` | TEXT |
| `last_report_at` | TEXT |
| `last_error` | TEXT |
| `request_id` | TEXT |
| `request_kind` | TEXT |
| `request_at` | TEXT |
| `request_expires_at` | TEXT |

#### `host_assets`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `ip` | TEXT |
| `type` | TEXT |
| `environment` | TEXT |
| `notes` | TEXT |
| `updated_at` | TEXT |
| `enabled` | INTEGER |
| `collection_method` | TEXT |

#### `host_credential`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `username` | TEXT |
| `password_enc` | TEXT |
| `key_path_enc` | TEXT |
| `updated_at` | TEXT |
| `port` | INTEGER |

#### `host_credential_override`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `ip` | TEXT |
| `username` | TEXT |
| `password_enc` | TEXT |
| `key_path_enc` | TEXT |
| `updated_at` | TEXT |
| `port` | INTEGER |

#### `host_key_trust`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `ip` | TEXT |
| `port` | INTEGER |
| `fingerprint` | TEXT |
| `revision` | INTEGER |

#### `host_metrics`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `ip` | TEXT |
| `metric` | TEXT |
| `value` | REAL |
| `text_value` | TEXT |
| `collected_at` | TEXT |

#### `http_target`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `project_id` | TEXT |
| `name` | TEXT |
| `system` | TEXT |
| `url` | TEXT |
| `expected_status` | INTEGER |
| `timeout_seconds` | REAL |
| `skip_verify` | INTEGER |
| `enabled` | INTEGER |
| `note` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `inspection_run`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `project_slug` | TEXT |
| `kind` | TEXT |
| `triggered_by` | TEXT |
| `started_at` | TEXT |
| `finished_at` | TEXT |
| `status` | TEXT |
| `progress_done` | INTEGER |
| `progress_total` | INTEGER |
| `stop_requested` | INTEGER |
| `report_path` | TEXT |
| `skip_reason` | TEXT |
| `notified_at` | TEXT |

#### `item_result`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `run_id` | INTEGER |
| `kind` | TEXT |
| `ordinal` | INTEGER |
| `name` | TEXT |
| `system` | TEXT |
| `verdict` | TEXT |
| `elapsed_ms` | REAL |
| `detail_json` | TEXT |

#### `k8s_check`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `run_id` | INTEGER |
| `collected_at` | TEXT |
| `hits_json` | TEXT |
| `fail_keys_fingerprint` | TEXT |
| `metrics_json` | TEXT |
| `warnings_json` | TEXT |
| `alerts_json` | TEXT |
| `messages_json` | TEXT |
| `actions_json` | TEXT |
| `fail_reasons_json` | TEXT |
| `pending_manual_json` | TEXT |
| `state_json` | TEXT |
| `alert_keys_json` | TEXT |
| `warning_keys_json` | TEXT |

#### `k8s_cluster`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `name` | TEXT |
| `base_url` | TEXT |
| `auth_mode` | TEXT |
| `monitoring_namespace` | TEXT |
| `prometheus_service` | TEXT |
| `prometheus_port` | INTEGER |
| `deadline_seconds` | REAL |
| `expected_master_count` | INTEGER |
| `expected_worker_count` | INTEGER |
| `event_window_seconds` | REAL |
| `fail_keys_json` | TEXT |
| `in_scope_json` | TEXT |
| `token_file_path` | TEXT |
| `enabled` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `k8s_cluster_credential`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `token_enc` | TEXT |
| `updated_at` | TEXT |

#### `k8s_entry_service`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `ident` | TEXT |
| `created_at` | TEXT |

#### `k8s_expect_empty`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `ident` | TEXT |
| `created_at` | TEXT |

#### `k8s_metrics`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `collected_at` | TEXT |
| `metrics_json` | TEXT |

#### `llm_model`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `provider_id` | TEXT |
| `model_id` | TEXT |
| `context_window` | INTEGER |
| `max_output_tokens` | INTEGER |
| `input_kinds` | TEXT |
| `capabilities` | TEXT |
| `reasoning_levels` | TEXT |
| `reasoning_param_map` | TEXT |
| `enabled` | INTEGER |
| `is_default` | INTEGER |
| `sort` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `llm_provider`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `name` | TEXT |
| `api_format` | TEXT |
| `base_url` | TEXT |
| `api_key_enc` | TEXT |
| `enabled` | INTEGER |
| `sort` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `log_api_daily`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `gen_day` | INTEGER |
| `instance_id` | TEXT |
| `source` | TEXT |
| `api` | TEXT |
| `call_cnt` | INTEGER |
| `avg_ms` | REAL |
| `p95_ms` | REAL |
| `err_cnt` | INTEGER |
| `failure_cnt` | INTEGER |
| `created_at` | TEXT |

#### `log_error_snapshot`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `run_id` | INTEGER |
| `project_slug` | TEXT |
| `instance_uuid` | TEXT |
| `gen_day` | TEXT |
| `tenant_id` | INTEGER |
| `total_count` | INTEGER |
| `error_count` | INTEGER |
| `warn_count` | INTEGER |
| `error_rate` | REAL |
| `affected_apps` | INTEGER |
| `reason_json` | TEXT |
| `collected_at` | TEXT |

#### `membership`

| 列 | 类型 |
| --- | --- |
| `user_id` | TEXT |
| `project_id` | TEXT |
| `role_code` | TEXT |
| `created_at` | TEXT |

#### `metric_timeseries`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `project_id` | TEXT |
| `scope` | TEXT |
| `scope_id` | TEXT |
| `metric_name` | TEXT |
| `metric_value` | REAL |
| `collected_at` | TEXT |
| `created_at` | TEXT |

#### `mfa_bind_permit`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `user_id` | TEXT |
| `purpose` | TEXT |
| `token_digest` | TEXT |
| `credential_version` | INTEGER |
| `issued_by` | TEXT |
| `created_at` | TEXT |
| `expires_at` | TEXT |
| `consumed_at` | TEXT |

#### `mfa_challenge`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `user_id` | TEXT |
| `purpose` | TEXT |
| `csrf_token` | TEXT |
| `created_at` | TEXT |
| `expires_at` | TEXT |
| `failed_attempts` | INTEGER |
| `consumed_at` | TEXT |
| `ip` | TEXT |
| `user_agent` | TEXT |
| `next_step` | TEXT |

#### `mfa_recovery_code`

| 列 | 类型 |
| --- | --- |
| `user_id` | TEXT |
| `code_hash` | TEXT |
| `created_at` | TEXT |
| `used_at` | TEXT |

#### `ops_todo`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `project_id` | TEXT |
| `source_kind` | TEXT |
| `source_key` | TEXT |
| `title` | TEXT |
| `detail` | TEXT |
| `status` | TEXT |
| `claimed_by` | TEXT |
| `claimed_at` | TEXT |
| `resolved_by` | TEXT |
| `resolved_at` | TEXT |
| `resolve_note` | TEXT |
| `first_run_id` | INTEGER |
| `last_run_id` | INTEGER |
| `first_seen_at` | TEXT |
| `last_seen_at` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |
| `notified_at` | TEXT |

#### `project`

| 列 | 类型 |
| --- | --- |
| `slug` | TEXT |
| `project_id` | TEXT |
| `name` | TEXT |
| `customer` | TEXT |
| `note` | TEXT |
| `enabled` | INTEGER |
| `feishu_webhook_enc` | TEXT |
| `created_at` | TEXT |
| `updated_at` | TEXT |
| `schedule_enabled` | INTEGER |
| `schedule_time` | TEXT |
| `schedule_last_run_at` | TEXT |
| `schedule_last_ok` | INTEGER |
| `schedule_last_failed` | INTEGER |
| `schedule_last_error` | TEXT |
| `inspect_last_run_at` | TEXT |
| `inspect_last_error` | TEXT |
| `smtp_host` | TEXT |
| `smtp_port` | INTEGER |
| `smtp_user` | TEXT |
| `smtp_password_enc` | TEXT |
| `smtp_from` | TEXT |
| `smtp_use_tls` | INTEGER |
| `smtp_recipients` | TEXT |
| `schedule_frequency` | TEXT |
| `weekly_report_enabled` | INTEGER |
| `weekly_report_day` | INTEGER |
| `weekly_report_time` | TEXT |
| `weekly_report_last_run_at` | TEXT |
| `weekly_report_last_error` | TEXT |
| `api_daily_last_run_at` | TEXT |
| `api_daily_last_error` | TEXT |
| `sync_check_enabled` | INTEGER |
| `sync_check_time` | TEXT |
| `sync_check_last_run_at` | TEXT |
| `sync_check_last_error` | TEXT |
| `llm_model_id` | TEXT |
| `wecom_webhook_enc` | TEXT |
| `enabled_modules_json` | TEXT |
| `notify_scenes_json` | TEXT |

#### `rate_limit_hit`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `kind` | TEXT |
| `key` | TEXT |
| `hit_at` | REAL |

#### `rocketmq_check`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `run_id` | INTEGER |
| `collected_at` | TEXT |
| `verdict` | TEXT |
| `severity` | TEXT |
| `metrics_json` | TEXT |
| `warnings_json` | TEXT |
| `alerts_json` | TEXT |
| `fail_reasons_json` | TEXT |
| `messages_json` | TEXT |
| `actions_json` | TEXT |
| `state_json` | TEXT |

#### `rocketmq_cluster`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `id` | TEXT |
| `name` | TEXT |
| `ks_api_url` | TEXT |
| `dashboard_url` | TEXT |
| `nodeport_endpoints` | TEXT |
| `namespace` | TEXT |
| `pv_paths` | TEXT |
| `broker_groups` | TEXT |
| `pv_hosts` | TEXT |
| `core_topics` | TEXT |
| `core_consumer_groups` | TEXT |
| `expected_broker_groups` | INTEGER |
| `r20_business_impact` | INTEGER |
| `enabled` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `rocketmq_cluster_credential`

| 列 | 类型 |
| --- | --- |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `dashboard_user` | TEXT |
| `ks_token_enc` | TEXT |
| `dashboard_password_enc` | TEXT |
| `updated_at` | TEXT |

#### `rocketmq_metrics`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `cluster_id` | TEXT |
| `collected_at` | TEXT |
| `metrics_json` | TEXT |

#### `role`

| 列 | 类型 |
| --- | --- |
| `code` | TEXT |
| `name` | TEXT |
| `description` | TEXT |
| `is_builtin` | INTEGER |
| `rank` | INTEGER |

#### `session`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `user_id` | TEXT |
| `csrf_token` | TEXT |
| `expires_at` | TEXT |
| `ip` | TEXT |
| `user_agent` | TEXT |
| `revoked` | INTEGER |
| `created_at` | TEXT |
| `reauth_at` | TEXT |

#### `slow_sql_history`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `run_id` | INTEGER |
| `project_id` | TEXT |
| `instance_id` | TEXT |
| `sql_digest` | TEXT |
| `sql_template` | TEXT |
| `schema_name` | TEXT |
| `count` | INTEGER |
| `avg_ms` | REAL |
| `max_ms` | REAL |
| `rows_examined` | INTEGER |
| `rows_sent` | INTEGER |
| `first_seen` | TEXT |
| `last_seen` | TEXT |
| `collected_at` | TEXT |

#### `sync_check_run`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `pair_id` | TEXT |
| `pair_name` | TEXT |
| `day` | INTEGER |
| `sync_check_trigger` | TEXT |
| `started_at` | TEXT |
| `finished_at` | TEXT |
| `status` | TEXT |
| `table_total` | INTEGER |
| `table_fail` | INTEGER |
| `table_warn` | INTEGER |
| `error` | TEXT |
| `created_at` | TEXT |

#### `sync_check_table_result`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `run_id` | INTEGER |
| `table_name` | TEXT |
| `source_rows` | INTEGER |
| `target_rows` | INTEGER |
| `row_diff` | INTEGER |
| `source_window_rows` | INTEGER |
| `target_window_rows` | INTEGER |
| `source_checksum` | TEXT |
| `target_checksum` | TEXT |
| `checksum_match` | INTEGER |
| `source_watermark` | TEXT |
| `target_watermark` | TEXT |
| `watermark_lag_seconds` | INTEGER |
| `excluded_columns` | TEXT |
| `verdict` | TEXT |
| `message` | TEXT |
| `created_at` | TEXT |

#### `sync_pair`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `scope` | TEXT |
| `name` | TEXT |
| `source_instance_id` | TEXT |
| `source_database` | TEXT |
| `target_host` | TEXT |
| `target_port` | INTEGER |
| `target_user` | TEXT |
| `target_password_enc` | TEXT |
| `target_database` | TEXT |
| `tables_json` | TEXT |
| `enabled` | INTEGER |
| `created_at` | TEXT |
| `updated_at` | TEXT |

#### `system_health`

| 列 | 类型 |
| --- | --- |
| `key` | TEXT |
| `value_text` | TEXT |
| `value_at` | TEXT |
| `notified_at` | TEXT |
| `read_at` | TEXT |
| `archived` | INTEGER |

#### `system_smtp`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `host` | TEXT |
| `port` | INTEGER |
| `user` | TEXT |
| `password_enc` | TEXT |
| `from_addr` | TEXT |
| `use_tls` | INTEGER |
| `enabled` | INTEGER |
| `updated_at` | TEXT |

#### `user`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `username` | TEXT |
| `display_name` | TEXT |
| `password_json` | TEXT |
| `must_change_password` | INTEGER |
| `is_superadmin` | INTEGER |
| `enabled` | INTEGER |
| `failed_attempts` | INTEGER |
| `locked_until` | TEXT |
| `last_login_at` | TEXT |
| `created_at` | TEXT |
| `default_project` | TEXT |
| `mfa_failed_attempts` | INTEGER |
| `mfa_locked_until` | TEXT |
| `credential_version` | INTEGER |
| `email` | TEXT |
| `email_verified_at` | TEXT |

#### `user_email_token`

| 列 | 类型 |
| --- | --- |
| `id` | TEXT |
| `user_id` | TEXT |
| `email_snapshot` | TEXT |
| `purpose` | TEXT |
| `token_hash` | TEXT |
| `created_at` | TEXT |
| `expires_at` | TEXT |
| `consumed_at` | TEXT |
| `ip` | TEXT |

#### `user_global_role`

| 列 | 类型 |
| --- | --- |
| `user_id` | TEXT |
| `role_code` | TEXT |
| `granted_by` | TEXT |
| `granted_at` | TEXT |
| `updated_at` | TEXT |

#### `user_mfa_factor`

| 列 | 类型 |
| --- | --- |
| `user_id` | TEXT |
| `state` | TEXT |
| `secret_enc` | TEXT |
| `pending_secret_enc` | TEXT |
| `created_at` | TEXT |
| `activated_at` | TEXT |
| `reset_at` | TEXT |
| `reset_by` | TEXT |
| `pending_expires_at` | TEXT |
| `last_used_step` | INTEGER |

#### `zk_metrics`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `scope` | TEXT |
| `node_id` | TEXT |
| `collected_at` | TEXT |
| `metrics_json` | TEXT |
