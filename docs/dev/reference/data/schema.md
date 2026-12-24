# 数据库表结构

> 代码参考文档 · 依据 `data/schema` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-24）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 概览

### 身份与授权

该域覆盖用户生命周期、会话管理、多因素认证与细粒度权限控制。`user` 表存储账号主体及密码策略（`password_json`、`must_change_password`、`failed_attempts`、`locked_until`、`mfa_failed_attempts`、`mfa_lock`），`session` 表维护有状态登录会话并绑定 CSRF 令牌。`role` 表定义角色编码与排序权重，`membership` 表将用户与项目绑定并赋予 `role_code`。`user_global_role` 表提供跨项目的全局角色授予。MFA 体系由 `mfa_bind_permit`（绑定授权凭证）、`mfa_challenge`（认证挑战会话）、`mfa_recovery_code`（恢复码哈希）、`user_mfa_factor`（TOTP 因子状态与加密密钥）四张表协作完成。`approval_request` 表承载 RBAC 分离审批流程。`api_token` 表支持用户级 API 令牌签发与撤销。`user_email_token` 表管理邮箱验证令牌。

### 项目与资产

该域管理巡检项目、被监控目标及 CMDB 资产。`project` 表是顶层组织单元，包含调度配置（`schedule_enabled`、`schedule_time`、`schedule_last_run_at` 等）。`db_instance` 表登记数据库实例的连接信息（`host`、`port`、`database`、`timeout_seconds`）。`http_target` 表登记 HTTP 探活目标（`url`、`expected_status`、`skip_verify`）。`host_assets` 表以 `scope` + `ip` 为主键管理主机资产清单。`host_credential` 与 `host_credential_override` 分别提供全局凭据和按 IP 覆盖的凭据。`cmdb_asset` 表记录资产类型、归属部门与关键性等级，`cmdb_relation` 表通过 `from_id` / `to_id` 表达资产间的拓扑关系。

### 巡检结果

该域存储巡检执行记录与逐项检查结果。`inspection_run` 表记录每次巡检的触发方式、状态、进度（`progress_done` / `progress_total`）及报告路径。`item_result` 表记录每条巡检项的判定结果（`verdict`）与耗时（`elapsed_ms`），通过 `run_id` 关联到所属巡检批次。`log_error_snapshot` 表按 `run_id` 归档日志错误快照，包含 `error_count`、`warn_count`、`error_rate` 等统计。`ops_todo` 表将巡检发现转化为待办事项，通过 `first_run_id` / `last_run_id` 关联巡检批次。

### 指标与告警

该域采集中间件与主机的运行时指标并驱动告警。`host_metrics` 表以 `scope` + `ip` + `metric` 三元组存储主机指标时序。`metric_timeseries` 表按 `project_id` + `scope` + `scope_id` + `metric_name` 维度存储通用指标时序。`alert_rules` 表定义告警阈值规则（`metric`、`threshold`、`level`），`alert_records` 表记录告警触发与通知状态（`notified`、`notify_channel`、`suppressed`、`suppress_reason`）。`slow_sql_history` 表记录慢 SQL 摘要（`sql_digest`、`avg_ms`、`max_ms`、`rows_examined`、`rows_sent`）。`system_health` 表以键值形式存储系统健康指标。`log_api_daily` 表按日统计 API 调用量与错误率（`call_cnt`、`avg_ms`、`p95_ms`、`err_cnt`）。`rate_limit_hit` 表记录限流命中事件。

### 中间件

该域覆盖 Flink CDC、RocketMQ、Kubernetes 三类中间件的集群管理、凭据、指标与巡检。Flink CDC 体系包含 `flink_link`（集群注册与连接信息）、`flink_link_credential`（认证凭据）、`flink_check`（巡检结果，含 `verdict`、`severity`、`metrics_json` 等）、`flink_metrics`（指标快照）与 `zk_metrics`（ZooKeeper 指标）。RocketMQ 体系包含 `rocketmq_cluster`（集群注册，含 `broker_groups`、`core_topics`、`expected_broker_groups` 等）、`rocketmq_cluster_credential`（凭据）、`rocketmq_check`（巡检结果）与 `rocketmq_metrics`（指标快照）。Kubernetes 体系包含 `k8s_cluster`（集群注册，含 `base_url`、`auth_mode`、`prometheus_service` 等）、`k8s_cluster_credential`（凭据）、`k8s_entry_service`（入口服务）、`k8s_expect_empty`（预期空集群基线）、`k8s_check`（巡检结果，含 `hits_json`、`fail_keys_fingerprint` 等）与 `k8s_metrics`（指标快照）。

### 日志与统计

`log_error_snapshot` 表按 `instance_uuid` + `gen_day` 维度归档日志错误统计。`log_api_daily` 表按 `scope` + `gen_day` + `instance_id` + `api` 维度记录每日 API 调用量、平均耗时、P95 耗时与错误计数。`sync_check_run` 表记录数据同步对账批次的执行状态，`sync_check_table_result` 表记录逐表对账结果（`source_rows`、`target_rows`、`row_diff`、`checksum_match` 等），`sync_pair` 表定义对账配对（源端与目标端连接信息及表清单 `tables_json`）。

### 部署

该域管理应用发布的全生命周期。`deploy_app` 表定义应用（`kind`、`owner`、`department`），`deploy_artifact` 表登记构建产物（`version`、`digest`），`deploy_environment` 表定义部署环境。`deploy_template` 表存储部署模板（`definition_json`、`param_schema_json`），`deploy_target` 表定义目标资产。`deploy_order` 表为部署工单主体，`deploy_order_target` 表展开工单的目标资产清单。`deploy_run` 表记录每次部署执行（`status`、`exit_code`、`executor_kind`），`deploy_run_log` 表记录部署日志流，`deploy_run_health` 表记录部署后健康验证结果。

### 大模型

该域管理 LLM 提供方接入、模型配置及 AI 辅助运维能力。`llm_provider` 表存储供应商配置（`api_format`、`base_url`、`api_key_enc`），`llm_model` 表存储模型声明（`context_window`、`max_output_tokens`、`capabilities`、`reasoning_levels`）。`ai_interpretation` 表存储 AI 解读结果（`kind`、`ref_key`、`content`、`reason`），`ai_slow_sql_advice` 表存储慢 SQL AI 顾问建议，`ai_slow_sql_diagnosis` 表存储慢 SQL AI 诊断结果。`alert_slow_sql_snapshot` 表将告警 ID 与 AI 诊断条目关联。

## 关键关系

### 用户—项目—角色

`user.id` 是全局用户主体。`membership` 表通过 `user_id` + `project_id` 多对多关联用户与项目，并附带 `role_code` 字段指定角色。`user_global_role` 表通过 `user_id` + `role_code` 授予跨项目全局角色。`role` 表以 `code` 为主键定义角色规则，`membership.role_code` 与 `user_global_role.role_code` 均引用该编码。

### 项目—巡检

`project.slug` 是巡检分组的业务键。`inspection_run.project_slug` 引用 `project.slug`，每次巡检批次挂在项目下。`inspection_run.id` 被 `item_result.run_id` 引用，形成"批次→逐项结果"的父子关系。`ops_todo` 表通过 `project_id` 关联项目，通过 `first_run_id` / `last_run_id` 关联巡检批次。

### 项目—数据库实例

`db_instance.project_id` 引用 `project` 表，将数据库实例归属到具体项目。`slow_sql_history.project_id` 与 `slow_sql_history.instance_id` 分别关联项目与实例。`metric_timeseries.project_id` 关联项目，`scope` + `scope_id` 定位具体实例。

### 项目—HTTP 目标

`http_target.project_id` 引用 `project` 表，将 HTTP 探活目标归属到具体项目。

### 主机资产—凭据—采集

`host_assets` 以 `scope` + `ip` 为主键。`host_credential` 以 `scope` 为主键提供全局凭据。`host_credential_override` 以 `scope` + `ip` 为主键按 IP 覆盖全局凭据。`host_metrics` 以 `scope` + `ip` + `metric` 为维度存储指标。`host_agent` 以 `scope` + `ip` 为主键，`token_hash` 存储 Agent 注册令牌哈希。

### 中间件巡检

Flink CDC：`flink_link` 以 `scope` + `id` 为主键。`flink_link_credential` 通过 `scope` + `link_id` 关联。`flink_check` 通过 `scope` + `link_id` + `run_id` 关联集群与巡检批次。`flink_metrics` 通过 `scope` + `link_id` 关联。`zk_metrics` 通过 `scope` + `node_id` 关联 ZooKeeper 节点。

RocketMQ：`rocketmq_cluster` 以 `scope` + `id` 为主键。`rocketmq_cluster_credential` 通过 `scope` + `cluster_id` 关联。`rocketmq_check` 通过 `scope` + `cluster_id` + `run_id` 关联。`rocketmq_metrics` 通过 `scope` + `cluster_id` 关联。

Kubernetes：`k8s_cluster` 以 `scope` + `id` 为主键。`k8s_cluster_credential` 通过 `scope` + `cluster_id` 关联。`k8s_entry_service` 与 `k8s_expect_empty` 通过 `scope` + `cluster_id` 关联。`k8s_check` 通过 `scope` + `cluster_id` + `run_id` 关联。`k8s_metrics` 通过 `scope` + `cluster_id` 关联。

### 告警

`alert_rules` 以 `scope` + `metric` + `threshold` 定义规则。`alert_records` 通过 `scope` + `ip` + `metric` 关联规则与触发事件，`notified` 与 `notify_channel` 记录通知状态。

### 数据同步对账

`sync_pair` 以 `scope` + `id` 为主键。`sync_check_run` 通过 `scope` + `pair_id` 关联对账配对本。`sync_check_table_result` 通过 `scope` + `run_id` 关联批次，`table_name` 标识具体表。

### 部署

`deploy_app` 以 `scope` + `id` 为主键。`deploy_artifact` 通过 `scope` + `app_id` 关联应用。`deploy_environment` 以 `scope` + `id` 为主键。`deploy_template` 通过 `scope` + `app_id` 关联应用。`deploy_target` 通过 `scope` + `app_id` + `environment_id` 关联。`deploy_order` 通过 `app_id` + `environment_id` 关联。`deploy_order_target` 通过 `scope` + `order_id` 关联工单。`deploy_run` 通过 `scope` + `order_id` + `app_id` + `environment_id` 关联工单。`deploy_run_log` 通过 `scope` + `run_id` 关联部署执行。`deploy_run_health` 通过 `scope` + `run_id` 关联部署执行与健康验证。

### 大模型

`llm_provider` 以 `id` 为主键。`llm_model` 通过 `provider_id` 关联供应商。`ai_interpretation` 通过 `scope` + `kind` + `ref_key` 标记AI解释来源。`ai_slow_sql_advice` 通过 `scope` + `run_id` + `instance_id` + `sql_digest` 关联巡检批次与实例。`ai_slow_sql_diagnosis` 通过 `scope` + `instance_id` + `sql_digest` 关联实例。`alert_slow_sql_snapshot` 通过 `alert_id` 关联告警记录。

### 审批

`approval_request` 通过 `target_user_id` 关联被审批用户，`requested_by` 关联发起用户，`decided_by` 关联决策用户。

### 会话与令牌

`session.user_id` 关联 `user.id`，`csrf_token` 用于跨站请求防护。`api_token.user_id` 关联 `user.id`，`token_hash` 存储 API 令牌哈希。`user_email_token` 通过 `user_id` 关联用户。

### MFA

`mfa_bind_permit`、`mfa_challenge`、`mfa_recovery_code`、`user_mfa_factor` 均通过 `user_id` 关联 `user.id`。

## 改动指引

### 新增巡检项类型

1. 在 `inspection_run` 的 `kind` 字段中新增枚举值。
2. 在 `item_result` 中新增对应 `kind` 的记录，`detail_json` 存储巡检项特有的结果结构。
3. 若巡检项依赖新的凭据，在 `host_credential` 或 `host_credential_override` 中新增凭据记录。

### 新增中间件集群

1. 在对应的集群注册表（`flink_link` / `rocketmq_cluster` / `k8s_cluster`）中新增记录，`scope` 字段标识项目范围。
2. 在对应的凭据表中新增认证信息。
3. 在对应的指标表（`flink_metrics` / `rocketmq_metrics` / `k8s_metrics`）中写入采集数据。
4. 在对应的巡检结果表（`flink_check` / `rocketmq_check` / `k8s_check`）中记录巡检判定。

### 新增 LLM 供应商或模型

1. 在 `llm_provider` 表中新增供应商记录，`api_key_enc` 字段存储加密后的 API 密钥。
2. 在 `llm_model` 表中新增模型记录，通过 `provider_id` 关联供应商，`capabilities` 字段声明模型能力。
3. 在 `ai_interpretation`、`ai_slow_sql_advice`、`ai_slow_sql_diagnosis` 中按需引用新模型。

### 新增部署环境或目标

1. 在 `deploy_environment` 表中新增环境记录。
2. 在 `deploy_target` 表中新增目标资产，通过 `app_id` + `environment_id` 关联。
3. 在 `deploy_template` 表中新增部署模板，`definition_json` 定义部署步骤，`param_schema_json` 定义参数校验规则。

### 字段变更注意事项

- `project.slug` 是 `inspection_run.project_slug` 的外键引用，变更 `slug` 需同步更新所有巡检批次记录。
- `db_instance.project_id` 关联 `project` 表，删除项目前需先解除实例关联。
- `membership.role_code` 引用 `role.code`，变更角色编码需同步更新所有 `membership` 记录。
- `alert_rules` 的 `scope` + `metric` + `threshold` 组合是规则的唯一标识，变更需评估告警记录的兼容性。
- `sync_pair.tables_json` 存储表清单 JSON，对账逻辑依赖该字段，结构变更需同步修改对账引擎。
- `deploy_order.spec_json` 与 `deploy_run.rollback_spec_json` 均依赖 `deploy_template.definition_json` 的结构，模板变更需同步修改部署执行逻辑。

## 表清单（机械抽取）

共 70 张业务表（不含 `schema_version`）：以内存库跑完 `MIGRATIONS` 后的最终形状为准，`alert_rules_new` / `slow_sql_history_v16` 这类重建中间表已随 `RENAME` 合并。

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
| `deploy_order_target` | M0051:DEPLOYMENT | 10 | `scope`, `order_id`, `seq`, `target_id`, `asset_id`, `asset_type` … |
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
