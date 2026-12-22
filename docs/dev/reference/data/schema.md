# 数据库表结构

> 代码参考文档 · 依据 `data/schema` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 概览

**身份与授权**：`user`、`role`、`membership`、`session`、`api_token`、`mfa_*` 系列表及 `approval_request` 共同构成认证、授权、会话管理及多因素认证体系，解决用户身份校验、权限隔离与安全审计问题。

**项目与资产**：`project`、`db_instance`、`http_target`、`host_assets`、`cmdb_asset` 及 `cmdb_relation` 定义业务边界、基础设施元数据及资产关联关系，解决多租户隔离与底层资源纳管问题。

**巡检结果**：`inspection_run`、`item_result` 以及各中间件（`flink_*`、`rocketmq_*`、`k8s_*`）的 `*_check` 与 `*_cluster`/`*_link` 表，记录巡检执行状态、具体项 verdict 及中间件健康度，解决标准化巡检流程与结果持久化问题。

**指标与告警**：`host_metrics`、`metric_timeseries`、`alert_rules`、`alert_records` 及 `slow_sql_history` 构成监控数据采集、阈值判定与告警触发链路，解决异常检测与历史追溯问题。

**中间件**：`flink_link`、`rocketmq_cluster`、`k8s_cluster` 及其对应的凭证表（`*_credential`）和指标表（`*_metrics`），专门处理 Flink CDC、RocketMQ 及 Kubernetes 集群的配置管理与运行时指标采集。

**日志与统计**：`audit_log`、`log_error_snapshot`、`system_health`、`ops_todo`、`log_api_daily` 及 `sync_check_*` 系列表，覆盖操作审计、错误快照、运维待办、API 调用统计及数据同步校验，解决运维操作留痕与系统健康概览问题。

**大模型**：`llm_provider`、`llm_model` 以及 `ai_interpretation`、`ai_slow_sql_advice`、`ai_slow_sql_diagnosis` 表，管理 LLM 提供商配置、模型参数及 AI 生成的诊断建议与解释内容，解决智能运维能力的底层配置与应用落地问题。

## 关键关系

**身份与授权链路**：
`user` 表通过 `id` 作为核心主体，被 `membership`（关联 `project_id`）、`session`、`api_token`、`mfa_bind_permit`、`mfa_challenge`、`mfa_recovery_code`、`user_mfa_factor` 及 `approval_request`（通过 `target_user_id` 和 `requested_by`/`decided_by`）引用。`role` 表通过 `code` 被 `membership` 和 `user_global_role` 引用，确立权限层级。

**项目与资产归属**：
`project` 表通过 `slug` 和 `project_id` 被 `db_instance`、`http_target`、`audit_log`、`inspection_run`（通过 `project_slug`）、`ops_todo` 及 `log_error_snapshot`（通过 `project_slug`）引用，确立业务上下文。`db_instance` 表通过 `id` 被 `slow_sql_history` 和 `sync_pair`（通过 `source_instance_id`）引用，关联具体数据库实例。

**巡检执行与结果追溯**：
`inspection_run` 表通过 `id` 被 `item_result`、`log_error_snapshot`、`ai_slow_sql_advice` 及 `sync_check_run`（间接通过 `run_id` 关联）引用，确立单次巡检任务的唯一标识。`flink_check`、`rocketmq_check` 和 `k8s_check` 表均通过 `run_id` 关联至 `inspection_run`，表明它们是特定巡检任务下的专项检查结果。

**中间件配置与监控**：
`flink_link` 表通过 `id` 被 `flink_check`、`flink_metrics` 及 `flink_link_credential` 引用；`rocketmq_cluster` 表通过 `id` 被 `rocketmq_check`、`rocketmq_metrics` 及 `rocketmq_cluster_credential` 引用；`k8s_cluster` 表通过 `id` 被 `k8s_check`、`k8s_metrics`、`k8s_entry_service` 及 `k8s_expect_empty` 引用。这些表通过 `scope` 和具体 ID 字段（如 `link_id`、`cluster_id`）建立配置与运行时数据的关联。

**告警与慢SQL诊断**：
`alert_records` 和 `slow_sql_history` 表通过 `instance_id` 和 `project_id` 关联具体数据库实例。`ai_slow_sql_diagnosis` 表通过 `instance_id` 和 `sql_digest` 关联慢SQL历史，而 `alert_slow_sql_snapshot` 表通过 `alert_id` 关联告警记录，形成从告警到AI诊断的闭环。

**同步校验链路**：
`sync_pair` 表通过 `id` 被 `sync_check_run` 和 `sync_check_table_result` 引用，确立数据同步对的关系。`sync_check_run` 通过 `run_id` 被 `sync_check_table_result` 引用，确保表级校验结果归属于具体的同步检查任务。

## 改动指引

**新增巡检类型**：若引入新的中间件或检查项，需参照 `M0009:INSPECTION_RUN` 和 `M0010:ITEM_RESULT` 的结构，新增对应的 `*_check` 表（如 `flink_check`）以存储检查结果，并确保其包含 `run_id` 字段以关联主巡检任务。同时需在 `inspection_run` 的 `kind` 字段中注册新的检查类型标识。

**扩展告警规则**：在 `alert_rules` 中新增规则时，需明确 `scope` 和 `metric` 字段以匹配 `host_metrics` 或 `metric_timeseries` 中的数据源。告警触发后，系统将在 `alert_records` 中生成记录，并通过 `notified` 和 `notified_at` 字段标记通知状态。

**集成大模型能力**：配置新的 LLM 提供商时，需在 `llm_provider` 中注册 `api_format` 和 `base_url`，并在 `llm_model` 中定义具体的模型参数（如 `context_window`、`max_output_tokens`）。应用层通过 `ai_interpretation`、`ai_slow_sql_advice` 或 `ai_slow_sql_diagnosis` 表存储 AI 生成的内容，确保 `model` 字段指向已配置的模型 ID。

**管理用户权限**：调整用户角色时，需更新 `membership` 表中的 `role_code` 以限定项目级权限，或通过 `user_global_role` 表赋予全局角色。涉及敏感操作时，需通过 `approval_request` 表记录审批流程，包括 `requested_by`、`decided_by` 及 `status` 字段。

**处理多因素认证**：启用 MFA 时，需在 `user_mfa_factor` 中注册用户的认证因子状态。认证过程中，系统生成 `mfa_challenge` 记录，并通过 `mfa_bind_permit` 管理凭证绑定。若认证失败，`failed_attempts` 和 `mfa_lock` 字段将用于限制暴力破解。

**监控数据同步**：配置数据同步任务时，需在 `sync_pair` 中定义源和目标实例信息。执行同步校验后，`sync_check_run` 记录整体状态，而 `sync_check_table_result` 存储表级校验结果，包括 `checksum_match` 和 `row_diff` 字段，用于判断数据一致性。

**审计与日志管理**：所有用户操作应记录在 `audit_log` 中，包含 `user_id`、`action` 和 `object_type` 等字段。API 调用统计通过 `log_api_daily` 表记录，包含 `call_cnt`、`avg_ms` 和 `err_cnt` 等指标，用于性能分析和故障排查。

## 表清单（机械抽取）

共 60 张业务表（不含 `schema_version`）：以内存库跑完 `MIGRATIONS` 后的最终形状为准，`alert_rules_new` / `slow_sql_history_v16` 这类重建中间表已随 `RENAME` 合并。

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

#### `rate_limit_hit`

| 列 | 类型 |
| --- | --- |
| `id` | INTEGER |
| `kind` | TEXT |
| `key` | TEXT |
| `hit_at` | REAL |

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
