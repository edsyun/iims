# IIMS 服务端 SQLite 数据字典

> 本文描述 IIMS 服务端 SQLite 数据库的完整表结构，覆盖 52 张表 / 533 列 / 47 索引。
> 权威来源是 `iims_server/migrations.py` 的全部迁移（schema_version=38，末条 llm_provider_settings）；
> 本字典与建库脚本 [`../assets/iims-schema.sql`](../assets/iims-schema.sql) 同源，均由空库重放全部迁移后导出。
> 「—」表示列名已足够自解释或需结合业务上下文理解；密文列均为 AES-256-GCM 加密，主密钥见服务端运维文档。

## 业务域分组

| 业务域 | 涉及表 |
| --- | --- |
| 身份与授权 | `schema_version`, `user`, `role`, `membership`, `session`, `audit_log`, `app_setting`, `api_token` |
| 项目与巡检目标 | `project`, `http_target`, `db_instance` |
| 主机监控与凭据 | `host_assets`, `host_metrics`, `host_credential`, `host_credential_override`, `host_agent` |
| 巡检执行 | `inspection_run`, `item_result` |
| 慢 SQL 与告警 | `slow_sql_history`, `alert_rules`, `alert_records`, `alert_slow_sql_snapshot` |
| 时序与趋势 | `metric_timeseries` |
| 中间件巡检 | `flink_link`, `flink_link_credential`, `flink_check`, `flink_metrics`, `zk_metrics`, `rocketmq_cluster`, `rocketmq_cluster_credential`, `rocketmq_check`, `rocketmq_metrics`, `k8s_cluster`, `k8s_expect_empty`, `k8s_entry_service`, `k8s_cluster_credential`, `k8s_check`, `k8s_metrics` |
| CMDB 资产 | `cmdb_asset`, `cmdb_relation` |
| 日志与可观测 | `log_error_snapshot`, `log_api_daily` |
| 自监控与待办 | `system_health`, `ops_todo` |
| 数据同步核对 | `sync_pair`, `sync_check_run`, `sync_check_table_result` |
| 大模型 AI | `ai_interpretation`, `ai_slow_sql_advice`, `ai_slow_sql_diagnosis`, `llm_provider`, `llm_model` |

> 说明：所有业务表的 `scope` / `project_id` / `project_slug` 列（除 `metric_timeseries.scope` 外）均为项目作用域，做行级隔离；DAO 层强制以 scope 为首参过滤。

## 目录

- [schema_version](#schema_version)
- [user](#user)
- [role](#role)
- [membership](#membership)
- [session](#session)
- [audit_log](#audit_log)
- [app_setting](#app_setting)
- [project](#project)
- [http_target](#http_target)
- [db_instance](#db_instance)
- [host_assets](#host_assets)
- [host_metrics](#host_metrics)
- [host_credential](#host_credential)
- [host_credential_override](#host_credential_override)
- [item_result](#item_result)
- [inspection_run](#inspection_run)
- [host_agent](#host_agent)
- [slow_sql_history](#slow_sql_history)
- [alert_records](#alert_records)
- [metric_timeseries](#metric_timeseries)
- [alert_rules](#alert_rules)
- [flink_link](#flink_link)
- [flink_link_credential](#flink_link_credential)
- [flink_check](#flink_check)
- [flink_metrics](#flink_metrics)
- [zk_metrics](#zk_metrics)
- [rocketmq_cluster](#rocketmq_cluster)
- [rocketmq_cluster_credential](#rocketmq_cluster_credential)
- [rocketmq_check](#rocketmq_check)
- [rocketmq_metrics](#rocketmq_metrics)
- [k8s_cluster](#k8s_cluster)
- [k8s_expect_empty](#k8s_expect_empty)
- [k8s_entry_service](#k8s_entry_service)
- [k8s_cluster_credential](#k8s_cluster_credential)
- [k8s_check](#k8s_check)
- [k8s_metrics](#k8s_metrics)
- [cmdb_asset](#cmdb_asset)
- [cmdb_relation](#cmdb_relation)
- [log_error_snapshot](#log_error_snapshot)
- [system_health](#system_health)
- [ops_todo](#ops_todo)
- [api_token](#api_token)
- [log_api_daily](#log_api_daily)
- [sync_pair](#sync_pair)
- [sync_check_run](#sync_check_run)
- [sync_check_table_result](#sync_check_table_result)
- [ai_interpretation](#ai_interpretation)
- [ai_slow_sql_advice](#ai_slow_sql_advice)
- [alert_slow_sql_snapshot](#alert_slow_sql_snapshot)
- [ai_slow_sql_diagnosis](#ai_slow_sql_diagnosis)
- [llm_provider](#llm_provider)
- [llm_model](#llm_model)

---

## schema_version

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `version` | INTEGER | 否 | — | ✓ | 版本号 |
| `name` | TEXT | 否 | — |  | 迁移名称 |
| `applied_at` | TEXT | 否 | — |  | 应用时间 |

---

## user

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `username` | TEXT | 否 | — |  | 用户名 |
| `display_name` | TEXT | 否 | '' |  | 显示名 |
| `password_json` | TEXT | 否 | — |  | 密码哈希（JSON，含 salt） |
| `must_change_password` | INTEGER | 否 | 0 |  | 是否强制首次改密 |
| `is_superadmin` | INTEGER | 否 | 0 |  | 是否超级管理员 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `failed_attempts` | INTEGER | 否 | 0 |  | 连续登录失败次数 |
| `locked_until` | TEXT | 是 | — |  | 锁定截止时间 |
| `last_login_at` | TEXT | 是 | — |  | 最近登录时间 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `default_project` | TEXT | 否 | '' |  | 默认项目 slug |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(username)
- 唯一约束（自动索引）(id)

---

## role

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `code` | TEXT | 否 | — | ✓ | 角色编码 |
| `name` | TEXT | 否 | — |  | 名称 |
| `description` | TEXT | 否 | '' |  | 描述 |
| `is_builtin` | INTEGER | 否 | 1 |  | 是否内置角色 |
| `rank` | INTEGER | 否 | 0 |  | 权限等级（数值越大越高） |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(code)

---

## membership

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `user_id` | TEXT | 否 | — | ✓ | 用户 ID |
| `project_id` | TEXT | 否 | — | ✓ | 项目作用域（外键 → project.slug） |
| `role_code` | TEXT | 否 | — |  | 角色编码（外键 → role.code） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `role_code` → `role.code` (ON DELETE NO ACTION)
- `user_id` → `user.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_membership_project` (project_id)
- 唯一约束（自动索引）(user_id, project_id)

---

## session

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `user_id` | TEXT | 否 | — |  | 用户 ID |
| `csrf_token` | TEXT | 否 | — |  | CSRF 令牌 |
| `expires_at` | TEXT | 否 | — |  | 过期时间 |
| `ip` | TEXT | 否 | '' |  | 登录 IP |
| `user_agent` | TEXT | 否 | '' |  | User-Agent |
| `revoked` | INTEGER | 否 | 0 |  | 是否已吊销 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `reauth_at` | TEXT | 否 | '' |  | 最近一次强鉴别时刻（M2 高风险操作 5 分钟窗口；空 = 从未再鉴别） |

**外键**：
- `user_id` → `user.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_session_expires` (expires_at)
- `idx_session_user` (user_id)
- 唯一约束（自动索引）(id)

---

## audit_log

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `at` | TEXT | 否 | — |  | 操作时间 |
| `user_id` | TEXT | 是 | — |  | 操作人 ID |
| `action` | TEXT | 否 | — |  | 操作 |
| `object_type` | TEXT | 否 | '' |  | 对象类型 |
| `object_id` | TEXT | 否 | '' |  | 对象 ID |
| `project_id` | TEXT | 否 | '' |  | 项目作用域 |
| `detail_json` | TEXT | 否 | '{}' |  | 明细（JSON） |
| `ip` | TEXT | 否 | '' |  | IP 地址 |

**索引 / 唯一约束**：
- `idx_audit_at` (at)

---

## app_setting

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `key` | TEXT | 否 | — | ✓ | 键 |
| `value` | TEXT | 否 | — |  | 数值 |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(key)

---

## project

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `slug` | TEXT | 否 | — | ✓ | 项目唯一标识（URL 用） |
| `project_id` | TEXT | 否 | — |  | 项目 ID |
| `name` | TEXT | 否 | — |  | 名称 |
| `customer` | TEXT | 否 | '' |  | 客户 |
| `note` | TEXT | 否 | '' |  | 备注 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `feishu_webhook_enc` | TEXT | 否 | '' |  | 飞书通知 webhook 密文 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |
| `schedule_enabled` | INTEGER | 否 | 0 |  | 是否启用定时巡检 |
| `schedule_time` | TEXT | 否 | '02:00' |  | 定时巡检时间（HH:MM） |
| `schedule_last_run_at` | TEXT | 否 | '' |  | 上次定时巡检时间 |
| `schedule_last_ok` | INTEGER | 否 | 0 |  | 上次巡检成功数 |
| `schedule_last_failed` | INTEGER | 否 | 0 |  | 上次巡检失败数 |
| `schedule_last_error` | TEXT | 否 | '' |  | 上次巡检错误 |
| `inspect_last_run_at` | TEXT | 否 | '' |  | 巡检采集最近时间 |
| `inspect_last_error` | TEXT | 否 | '' |  | 巡检采集最近错误 |
| `smtp_host` | TEXT | 否 | '' |  | SMTP 服务器 |
| `smtp_port` | INTEGER | 否 | 465 |  | SMTP 端口 |
| `smtp_user` | TEXT | 否 | '' |  | SMTP 用户名 |
| `smtp_password_enc` | TEXT | 否 | '' |  | SMTP 密码密文 |
| `smtp_from` | TEXT | 否 | '' |  | 发件人 |
| `smtp_use_tls` | INTEGER | 否 | 1 |  | 是否使用 TLS |
| `smtp_recipients` | TEXT | 否 | '' |  | 收件人列表 |
| `schedule_frequency` | TEXT | 否 | 'daily' |  | 调度频率 |
| `weekly_report_enabled` | INTEGER | 否 | 0 |  | 是否启用周报 |
| `weekly_report_day` | INTEGER | 否 | 1 |  | 周报发送日 |
| `weekly_report_time` | TEXT | 否 | '08:00' |  | 周报发送时间 |
| `weekly_report_last_run_at` | TEXT | 否 | '' |  | 周报最近时间 |
| `weekly_report_last_error` | TEXT | 否 | '' |  | 周报最近错误 |
| `api_daily_last_run_at` | TEXT | 否 | '' |  | 接口统计最近采集时间 |
| `api_daily_last_error` | TEXT | 否 | '' |  | 接口统计采集最近错误 |
| `sync_check_enabled` | INTEGER | 否 | 0 |  | 是否启用同步核对 |
| `sync_check_time` | TEXT | 否 | '03:30' |  | 同步核对时间 |
| `sync_check_last_run_at` | TEXT | 否 | '' |  | 同步核对最近时间 |
| `sync_check_last_error` | TEXT | 否 | '' |  | 同步核对最近错误 |
| `llm_model_id` | TEXT | 否 | '' |  | 大模型 ID |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(project_id)
- 唯一约束（自动索引）(slug)

---

## http_target

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `project_id` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `name` | TEXT | 否 | — |  | 名称 |
| `system` | TEXT | 否 | '' |  | 所属系统 |
| `url` | TEXT | 否 | — |  | URL 地址 |
| `expected_status` | INTEGER | 是 | — |  | 期望 HTTP 状态码 |
| `timeout_seconds` | REAL | 否 | 5.0 |  | 超时（秒） |
| `skip_verify` | INTEGER | 否 | 1 |  | 是否跳过 TLS 校验 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `note` | TEXT | 否 | '' |  | 备注 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `project_id` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_http_target_project` (project_id)
- 唯一约束（自动索引）(project_id, name)
- 唯一约束（自动索引）(id)

---

## db_instance

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `project_id` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `name` | TEXT | 否 | — |  | 名称 |
| `system` | TEXT | 否 | '' |  | 所属系统 |
| `kind` | TEXT | 否 | — |  | 数据库类型（mysql/redis/doris 等） |
| `host` | TEXT | 否 | — |  | 主机地址 |
| `port` | INTEGER | 否 | — |  | 端口 |
| `username` | TEXT | 否 | '' |  | 用户名 |
| `password_enc` | TEXT | 否 | '' |  | 密码密文（AES-256-GCM，AAD 绑定记录） |
| `database` | TEXT | 否 | '' |  | 数据库名 |
| `timeout_seconds` | REAL | 否 | 5.0 |  | 超时（秒） |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `note` | TEXT | 否 | '' |  | 备注 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `project_id` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_db_instance_project` (project_id)
- 唯一约束（自动索引）(project_id, name)
- 唯一约束（自动索引）(id)

---

## host_assets

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `ip` | TEXT | 否 | — | ✓ | 主机 IP |
| `type` | TEXT | 否 | '未知' |  | 主机类型 |
| `environment` | TEXT | 否 | '未知' |  | 运行环境 |
| `notes` | TEXT | 否 | '' |  | 备注 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `collection_method` | TEXT | 否 | 'ssh' |  | 采集方式 |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, ip)

---

## host_metrics

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `ip` | TEXT | 否 | — |  | IP 地址 |
| `metric` | TEXT | 否 | — |  | 指标名 |
| `value` | REAL | 是 | — |  | 指标数值 |
| `text_value` | TEXT | 是 | — |  | 文本值 |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_metrics_scope_ip_time` (scope, ip, collected_at)

---

## host_credential

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `username` | TEXT | 否 | 'root' |  | 用户名 |
| `password_enc` | TEXT | 否 | '' |  | 密码密文（AES-256-GCM，AAD 绑定记录） |
| `key_path_enc` | TEXT | 否 | '' |  | 私钥路径密文 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |
| `port` | INTEGER | 否 | 22 |  | SSH 端口 |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope)

---

## host_credential_override

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 项目 slug（复合外键 → host_assets.scope） |
| `ip` | TEXT | 否 | — | ✓ | IP 地址 |
| `username` | TEXT | 否 | 'root' |  | 用户名 |
| `password_enc` | TEXT | 否 | '' |  | 密码密文（AES-256-GCM，AAD 绑定记录） |
| `key_path_enc` | TEXT | 否 | '' |  | 私钥路径密文 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |
| `port` | INTEGER | 否 | 22 |  | 端口 |

**外键**：
- `scope` → `host_assets.scope` (ON DELETE CASCADE)
- `ip` → `host_assets.ip` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, ip)

---

## item_result

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `kind` | TEXT | 否 | — |  | 类型 / 种类 |
| `ordinal` | INTEGER | 否 | 0 |  | 序号 |
| `name` | TEXT | 否 | '' |  | 名称 |
| `system` | TEXT | 否 | '' |  | 所属系统 |
| `verdict` | TEXT | 否 | '' |  | 结论 |
| `elapsed_ms` | REAL | 是 | — |  | 耗时（毫秒） |
| `detail_json` | TEXT | 否 | '{}' |  | 结果明细（JSON） |

**外键**：
- `run_id` → `inspection_run.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_item_result_run` (run_id, ordinal)

---

## inspection_run

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `project_slug` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `kind` | TEXT | 否 | — |  | 巡检类型（http/db） |
| `triggered_by` | TEXT | 是 | — |  | 触发人 |
| `started_at` | TEXT | 否 | — |  | 开始时间 |
| `finished_at` | TEXT | 是 | — |  | 结束时间 |
| `status` | TEXT | 否 | — |  | 轮次状态 |
| `progress_done` | INTEGER | 否 | 0 |  | 进度已完成数 |
| `progress_total` | INTEGER | 否 | 0 |  | 进度总数 |
| `stop_requested` | INTEGER | 否 | 0 |  | 是否已请求停止 |
| `report_path` | TEXT | 是 | — |  | 报告文件路径 |
| `skip_reason` | TEXT | 是 | — |  | 跳过原因 |
| `notified_at` | TEXT | 是 | — |  | 通知时间 |

**外键**：
- `triggered_by` → `user.username` (ON DELETE RESTRICT)
- `project_slug` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_inspection_run_project` (project_slug, started_at)

---

## host_agent

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 项目 slug（复合外键 → host_assets.scope） |
| `ip` | TEXT | 否 | — | ✓ | IP 地址 |
| `token_hash` | TEXT | 否 | '' |  | sha256(明文令牌) 的 hex；不可逆 |
| `token_created_at` | TEXT | 否 | '' |  | 令牌创建时间 |
| `token_used_at` | TEXT | 否 | '' |  | 最近一次用该令牌成功通过鉴权 |
| `agent_version` | TEXT | 否 | '' |  | 心跳自报，页面可诊断 |
| `last_heartbeat_at` | TEXT | 否 | '' |  | 最近心跳时间 |
| `last_report_at` | TEXT | 否 | '' |  | 最近上报时间 |
| `last_error` | TEXT | 否 | '' |  | 上报失败/部分失败的中文原因（截断 500） |
| `request_id` | TEXT | 否 | '' |  | 空 = 没有待采请求（单槽，新请求覆盖旧请求） |
| `request_kind` | TEXT | 否 | '' |  | manual \| scheduled 闭集，**由 DAO/路由层校验** |
| `request_at` | TEXT | 否 | '' |  | 请求时间 |
| `request_expires_at` | TEXT | 否 | '' |  | 过期由字符串比较判定 |

**外键**：
- `scope` → `host_assets.scope` (ON DELETE CASCADE)
- `ip` → `host_assets.ip` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_host_agent_token` UNIQUE (token_hash)
- 唯一约束（自动索引）(scope, ip)

---

## slow_sql_history

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `project_id` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `instance_id` | TEXT | 否 | — |  | 实例 ID |
| `sql_digest` | TEXT | 否 | — |  | SQL 指纹 |
| `sql_template` | TEXT | 是 | — |  | SQL 模板 |
| `schema_name` | TEXT | 是 | '' |  | 库名 |
| `count` | INTEGER | 是 | 0 |  | 数量 |
| `avg_ms` | REAL | 是 | 0 |  | 平均耗时（毫秒） |
| `max_ms` | REAL | 是 | 0 |  | 最大耗时（毫秒） |
| `rows_examined` | INTEGER | 是 | 0 |  | 扫描行数 |
| `rows_sent` | INTEGER | 是 | 0 |  | 返回行数 |
| `first_seen` | TEXT | 是 | — |  | 首次发现时间 |
| `last_seen` | TEXT | 是 | — |  | 最近发现时间 |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |

**外键**：
- `instance_id` → `db_instance.id` (ON DELETE NO ACTION)
- `run_id` → `inspection_run.id` (ON DELETE NO ACTION)

**索引 / 唯一约束**：
- `idx_ssh_digest` (sql_digest)
- `idx_ssh_instance` (instance_id)
- `idx_ssh_run` (run_id)

---

## alert_records

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `ip` | TEXT | 否 | — |  | IP 地址 |
| `metric` | TEXT | 否 | — |  | 指标名 |
| `value` | REAL | 否 | — |  | 数值 |
| `threshold` | REAL | 否 | — |  | 阈值 |
| `level` | TEXT | 否 | — |  | 级别 |
| `triggered_at` | TEXT | 否 | — |  | 触发时间 |
| `notified` | INTEGER | 否 | 0 |  | 是否已通知 |
| `notified_at` | TEXT | 是 | — |  | 通知时间 |
| `notify_channel` | TEXT | 否 | '' |  | 通知渠道 |
| `notify_error` | TEXT | 否 | '' |  | 通知错误 |
| `suppressed` | INTEGER | 否 | 0 |  | 是否已抑制 |
| `suppress_reason` | TEXT | 否 | '' |  | 抑制原因 |
| `status` | TEXT | 否 | 'pending' |  | 状态 |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_alert_records_status` (scope, status)
- `idx_alert_records_scope_ip_metric` (scope, ip, metric)
- `idx_alert_records_scope_time` (scope, triggered_at)

---

## metric_timeseries

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `project_id` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `scope` | TEXT | 否 | — |  | 作用域类型（host/db_instance，非项目外键） |
| `scope_id` | TEXT | 否 | — |  | 主机 IP 或实例标识 |
| `metric_name` | TEXT | 否 | — |  | 指标名（如 cpu_usage, slow_sql_count） |
| `metric_value` | REAL | 否 | — |  | 指标值 |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**索引 / 唯一约束**：
- `idx_metric_ts_cleanup` (collected_at)
- `idx_metric_ts_query` (project_id, scope, scope_id, metric_name, collected_at)

---

## alert_rules

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `metric` | TEXT | 否 | — |  | 告警指标名 |
| `threshold` | REAL | 否 | — |  | 阈值 |
| `level` | TEXT | 否 | 'warning' |  | 告警档位 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_alert_rules_scope` (scope)
- 唯一约束（自动索引）(scope, metric, level)

---

## flink_link

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `name` | TEXT | 否 | — |  | 名称 |
| `rest_urls` | TEXT | 否 | '' |  | REST 地址列表 |
| `cluster` | TEXT | 否 | '' |  | 集群名 |
| `job_name` | TEXT | 否 | '' |  | 任务名 |
| `zk_endpoints` | TEXT | 否 | '' |  | ZooKeeper 端点列表 |
| `source_kind` | TEXT | 否 | 'mysql' |  | 源端类型 |
| `target_kind` | TEXT | 否 | 'doris' |  | 目标端类型 |
| `db_instance_id` | TEXT | 否 | '' |  | 数据库实例 ID |
| `schema_change_behavior` | TEXT | 否 | '' |  | 表结构变更行为 |
| `consistency_tables` | TEXT | 否 | '[]' |  | 一致性核对表清单 |
| `shared_storage` | TEXT | 否 | '' |  | 共享存储配置 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_flink_link_scope` (scope)
- 唯一约束（自动索引）(scope, name)
- 唯一约束（自动索引）(scope, id)

---

## flink_link_credential

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `link_id` | TEXT | 否 | — | ✓ | 链路 ID |
| `auth_user` | TEXT | 否 | '' |  | 认证用户名 |
| `auth_password_enc` | TEXT | 否 | '' |  | 认证密码密文 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `flink_link.scope` (ON DELETE CASCADE)
- `link_id` → `flink_link.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, link_id)

---

## flink_check

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `link_id` | TEXT | 否 | — |  | 链路 ID |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `verdict` | TEXT | 否 | — |  | 结论 |
| `severity` | TEXT | 否 | — |  | 严重程度 |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |
| `warnings_json` | TEXT | 否 | '[]' |  | 警告明细（JSON） |
| `alerts_json` | TEXT | 否 | '[]' |  | 告警条目明细（JSON） |
| `fail_reasons_json` | TEXT | 否 | '[]' |  | 失败原因（JSON） |
| `messages_json` | TEXT | 否 | '[]' |  | 消息明细（JSON） |
| `actions_json` | TEXT | 否 | '[]' |  | 处置动作明细（JSON） |
| `state_json` | TEXT | 否 | '{}' |  | 状态明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_flink_check_query` (scope, link_id, collected_at)

---

## flink_metrics

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `link_id` | TEXT | 否 | — |  | 链路 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_flink_metrics_query` (scope, link_id, collected_at)

---

## zk_metrics

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `node_id` | TEXT | 否 | — |  | 节点 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_zk_metrics_query` (scope, node_id, collected_at)

---

## rocketmq_cluster

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `name` | TEXT | 否 | — |  | 名称 |
| `ks_api_url` | TEXT | 否 | '' |  | Kubesphere API 地址 |
| `dashboard_url` | TEXT | 否 | '' |  | 看板地址 |
| `nodeport_endpoints` | TEXT | 否 | '' |  | NodePort 端点列表 |
| `namespace` | TEXT | 否 | 'rocketmq' |  | 命名空间 |
| `pv_paths` | TEXT | 否 | '[]' |  | PV 路径列表 |
| `broker_groups` | TEXT | 否 | '{}' |  | Broker 组列表 |
| `pv_hosts` | TEXT | 否 | '[]' |  | PV 所在主机列表 |
| `core_topics` | TEXT | 否 | '[]' |  | 核心 Topic 列表 |
| `core_consumer_groups` | TEXT | 否 | '[]' |  | 核心消费组列表 |
| `expected_broker_groups` | INTEGER | 否 | 0 |  | 期望 Broker 组数 |
| `r20_business_impact` | INTEGER | 否 | 0 |  | R20 业务影响评估 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_rocketmq_cluster_scope` (scope)
- 唯一约束（自动索引）(scope, name)
- 唯一约束（自动索引）(scope, id)

---

## rocketmq_cluster_credential

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — | ✓ | 集群 ID |
| `dashboard_user` | TEXT | 否 | '' |  | 看板登录用户名 |
| `ks_token_enc` | TEXT | 否 | '' |  | Kubesphere 令牌密文 |
| `dashboard_password_enc` | TEXT | 否 | '' |  | 看板登录密码密文 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `rocketmq_cluster.scope` (ON DELETE CASCADE)
- `cluster_id` → `rocketmq_cluster.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, cluster_id)

---

## rocketmq_check

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — |  | 集群 ID |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `verdict` | TEXT | 否 | — |  | 结论 |
| `severity` | TEXT | 否 | — |  | 严重程度 |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |
| `warnings_json` | TEXT | 否 | '[]' |  | 警告明细（JSON） |
| `alerts_json` | TEXT | 否 | '[]' |  | 告警条目明细（JSON） |
| `fail_reasons_json` | TEXT | 否 | '[]' |  | 失败原因（JSON） |
| `messages_json` | TEXT | 否 | '[]' |  | 消息明细（JSON） |
| `actions_json` | TEXT | 否 | '[]' |  | 处置动作明细（JSON） |
| `state_json` | TEXT | 否 | '{}' |  | 状态明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_rocketmq_check_query` (scope, cluster_id, collected_at)

---

## rocketmq_metrics

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — |  | 集群 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_rocketmq_metrics_query` (scope, cluster_id, collected_at)

---

## k8s_cluster

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `name` | TEXT | 否 | — |  | 名称 |
| `base_url` | TEXT | 否 | '' |  | API 地址 |
| `auth_mode` | TEXT | 否 | 'static_token' |  | 认证方式 |
| `monitoring_namespace` | TEXT | 否 | 'kubesphere-monitoring-system' |  | 监控命名空间 |
| `prometheus_service` | TEXT | 否 | 'prometheus-k8s' |  | Prometheus 服务名 |
| `prometheus_port` | INTEGER | 否 | 9090 |  | Prometheus 端口 |
| `deadline_seconds` | REAL | 否 | 60.0 |  | 截止时间（秒） |
| `expected_master_count` | INTEGER | 是 | — |  | 期望 Master 节点数 |
| `expected_worker_count` | INTEGER | 是 | — |  | 期望 Worker 节点数 |
| `event_window_seconds` | REAL | 否 | 86400.0 |  | 事件窗口（秒） |
| `fail_keys_json` | TEXT | 否 | '[]' |  | 失败项键（JSON） |
| `in_scope_json` | TEXT | 否 | '[]' |  | 范围内对象（JSON） |
| `token_file_path` | TEXT | 否 | '' |  | 令牌文件路径 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_k8s_cluster_scope` (scope)
- 唯一约束（自动索引）(scope, name)
- 唯一约束（自动索引）(scope, id)

---

## k8s_expect_empty

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — | ✓ | 集群 ID |
| `ident` | TEXT | 否 | — | ✓ | 标识 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `k8s_cluster.scope` (ON DELETE CASCADE)
- `cluster_id` → `k8s_cluster.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, cluster_id, ident)

---

## k8s_entry_service

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — | ✓ | 集群 ID |
| `ident` | TEXT | 否 | — | ✓ | 标识 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `k8s_cluster.scope` (ON DELETE CASCADE)
- `cluster_id` → `k8s_cluster.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, cluster_id, ident)

---

## k8s_cluster_credential

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — | ✓ | 集群 ID |
| `token_enc` | TEXT | 否 | '' |  | 令牌密文 |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `k8s_cluster.scope` (ON DELETE CASCADE)
- `cluster_id` → `k8s_cluster.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- 唯一约束（自动索引）(scope, cluster_id)

---

## k8s_check

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — |  | 集群 ID |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `hits_json` | TEXT | 否 | '[]' |  | 命中明细（JSON） |
| `fail_keys_fingerprint` | TEXT | 否 | '' |  | 失败项键指纹 |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |
| `warnings_json` | TEXT | 否 | '[]' |  | 警告明细（JSON） |
| `alerts_json` | TEXT | 否 | '[]' |  | 告警条目明细（JSON） |
| `messages_json` | TEXT | 否 | '[]' |  | 消息明细（JSON） |
| `actions_json` | TEXT | 否 | '[]' |  | 处置动作明细（JSON） |
| `fail_reasons_json` | TEXT | 否 | '[]' |  | 失败原因（JSON） |
| `pending_manual_json` | TEXT | 否 | '[]' |  | 待人工处理项（JSON） |
| `state_json` | TEXT | 否 | '{}' |  | 状态明细（JSON） |
| `alert_keys_json` | TEXT | 否 | '[]' |  | 触发的严重档指标键（JSON） |
| `warning_keys_json` | TEXT | 否 | '[]' |  | 警告档指标键（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_k8s_check_query` (scope, cluster_id, collected_at)

---

## k8s_metrics

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `cluster_id` | TEXT | 否 | — |  | 集群 ID |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |
| `metrics_json` | TEXT | 否 | '{}' |  | 指标明细（JSON） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_k8s_metrics_query` (scope, cluster_id, collected_at)

---

## cmdb_asset

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `asset_type` | TEXT | 否 | — |  | 资产类型 |
| `asset_key` | TEXT | 否 | — |  | 资产键（唯一标识） |
| `environment` | TEXT | 否 | '' |  | 环境 |
| `owner` | TEXT | 否 | '' |  | 负责人 / 所有者 |
| `department` | TEXT | 否 | '' |  | 部门 |
| `criticality` | TEXT | 否 | 'normal' |  | 重要程度 |
| `note` | TEXT | 否 | '' |  | 备注 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_cmdb_asset_scope` (scope)
- 唯一约束（自动索引）(scope, asset_type, asset_key)
- 唯一约束（自动索引）(scope, id)

---

## cmdb_relation

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `scope` | TEXT | 否 | — | ✓ | 作用域（外键 → project.slug） |
| `from_id` | TEXT | 否 | — | ✓ | 源端 ID |
| `to_id` | TEXT | 否 | — | ✓ | 目标端 ID |
| `rel_kind` | TEXT | 否 | — | ✓ | 关系类型 |
| `note` | TEXT | 否 | '' |  | 备注 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `cmdb_asset.scope` (ON DELETE CASCADE)
- `to_id` → `cmdb_asset.id` (ON DELETE CASCADE)
- `scope` → `cmdb_asset.scope` (ON DELETE CASCADE)
- `from_id` → `cmdb_asset.id` (ON DELETE CASCADE)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_cmdb_relation_to` (scope, to_id)
- 唯一约束（自动索引）(scope, from_id, to_id, rel_kind)

---

## log_error_snapshot

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `project_slug` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `instance_uuid` | TEXT | 否 | — |  | 实例 UUID |
| `gen_day` | TEXT | 否 | — |  | 'YYYYMMDD'，对应 log_record.GEN_DAY |
| `tenant_id` | INTEGER | 否 | — |  | 租户 ID |
| `total_count` | INTEGER | 是 | — |  | NULL = 不可得，不是 0 |
| `error_count` | INTEGER | 是 | — |  | 错误数 |
| `warn_count` | INTEGER | 是 | — |  | 警告数 |
| `error_rate` | REAL | 是 | — |  | 错误率 |
| `affected_apps` | INTEGER | 是 | — |  | 受影响应用列表 |
| `reason_json` | TEXT | 是 | — |  | [{"reason","count","first_seen","last_seen","sample_source"}] |
| `collected_at` | TEXT | 否 | — |  | 采集时间（ISO8601） |

**外键**：
- `project_slug` → `project.slug` (ON DELETE CASCADE)
- `run_id` → `inspection_run.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_log_snap_run` UNIQUE (run_id, instance_uuid, gen_day)
- `idx_log_snap_proj_day` (project_slug, gen_day)

---

## system_health

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `key` | TEXT | 否 | — | ✓ | 键 |
| `value_text` | TEXT | 否 | '' |  | 文本取值 |
| `value_at` | TEXT | 否 | '' |  | 取值时间 |
| `notified_at` | TEXT | 否 | '' |  | 通知时间 |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(key)

---

## ops_todo

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `project_id` | TEXT | 否 | — |  | 项目作用域（外键 → project.slug） |
| `source_kind` | TEXT | 否 | — |  | 源端类型 |
| `source_key` | TEXT | 否 | — |  | 源端键 |
| `title` | TEXT | 否 | — |  | 标题 |
| `detail` | TEXT | 否 | '' |  | 明细 |
| `status` | TEXT | 否 | 'pending' |  | 状态 |
| `claimed_by` | TEXT | 否 | '' |  | 认领人 |
| `claimed_at` | TEXT | 否 | '' |  | 认领时间 |
| `resolved_by` | TEXT | 否 | '' |  | 解决人 |
| `resolved_at` | TEXT | 否 | '' |  | 解决时间 |
| `resolve_note` | TEXT | 否 | '' |  | 处置说明 |
| `first_run_id` | INTEGER | 是 | — |  | 首次发现的巡检轮次 ID |
| `last_run_id` | INTEGER | 是 | — |  | 最近一次轮次 ID |
| `first_seen_at` | TEXT | 否 | '' |  | 首次发现时间 |
| `last_seen_at` | TEXT | 否 | '' |  | 最近发现时间 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |
| `notified_at` | TEXT | 否 | '' |  | 通知时间 |

**外键**：
- `project_id` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_ops_todo_open` UNIQUE (project_id, source_kind, source_key)
- `idx_ops_todo_project` (project_id, status, updated_at)

---

## api_token

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `user_id` | TEXT | 否 | — |  | 用户 ID |
| `name` | TEXT | 否 | '' |  | 名称 |
| `token_hash` | TEXT | 否 | — |  | sha256(明文令牌) 的 hex；不可逆 |
| `token_prefix` | TEXT | 否 | '' |  | 令牌前缀 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `last_used_at` | TEXT | 否 | '' |  | 最近使用时间 |
| `revoked_at` | TEXT | 否 | '' |  | 吊销时间 |

**外键**：
- `user_id` → `user.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_api_token_user` (user_id, revoked_at)
- 唯一约束（自动索引）(token_hash)

---

## log_api_daily

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `gen_day` | INTEGER | 否 | — |  | 'YYYYMMDD'，对应 log_record.GEN_DAY |
| `instance_id` | TEXT | 否 | '' |  | 实例 ID |
| `source` | TEXT | 否 | '' |  | 来源 |
| `api` | TEXT | 否 | '' |  | API 名称 / 路径 |
| `call_cnt` | INTEGER | 否 | 0 |  | 调用次数 |
| `avg_ms` | REAL | 是 | — |  | 平均耗时（毫秒） |
| `p95_ms` | REAL | 是 | — |  | P95 耗时（毫秒） |
| `err_cnt` | INTEGER | 否 | 0 |  | 错误数 |
| `failure_cnt` | INTEGER | 否 | 0 |  | 失败数 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_log_api_daily_day` (scope, gen_day)
- 唯一约束（自动索引）(scope, gen_day, instance_id, source, api)

---

## sync_pair

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `name` | TEXT | 否 | — |  | 名称 |
| `source_instance_id` | TEXT | 否 | — |  | 源端实例 ID |
| `source_database` | TEXT | 否 | '' |  | 源端库名 |
| `target_host` | TEXT | 否 | '' |  | 目标端主机 |
| `target_port` | INTEGER | 否 | 3306 |  | 目标端端口 |
| `target_user` | TEXT | 否 | '' |  | 目标端用户名 |
| `target_password_enc` | TEXT | 否 | '' |  | 目标端密码密文 |
| `target_database` | TEXT | 否 | '' |  | 目标端库名 |
| `tables_json` | TEXT | 否 | '[]' |  | 表清单（JSON） |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_sync_pair_scope` (scope, enabled)
- 唯一约束（自动索引）(scope, name)
- 唯一约束（自动索引）(id)

---

## sync_check_run

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `pair_id` | TEXT | 否 | — |  | 对账对 ID |
| `pair_name` | TEXT | 否 | '' |  | 对账对名称 |
| `day` | INTEGER | 否 | — |  | 对账目标日 YYYYMMDD（与 log_api_daily.gen_day 同口径） |
| `sync_check_trigger` | TEXT | 否 | 'scheduled' |  | 同步核对触发方式 |
| `started_at` | TEXT | 否 | — |  | 开始时间 |
| `finished_at` | TEXT | 否 | '' |  | 结束时间 |
| `status` | TEXT | 否 | 'running' |  | 状态 |
| `table_total` | INTEGER | 否 | 0 |  | 表总数 |
| `table_fail` | INTEGER | 否 | 0 |  | 失败表数 |
| `table_warn` | INTEGER | 否 | 0 |  | 警告表数 |
| `error` | TEXT | 否 | '' |  | 错误信息 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_sync_check_run_scope` (scope, id)

---

## sync_check_table_result

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `table_name` | TEXT | 否 | — |  | 表名 |
| `source_rows` | INTEGER | 是 | — |  | 源端行数 |
| `target_rows` | INTEGER | 是 | — |  | 目标端行数 |
| `row_diff` | INTEGER | 是 | — |  | 行数差异 |
| `source_window_rows` | INTEGER | 是 | — |  | 源端窗口行数 |
| `target_window_rows` | INTEGER | 是 | — |  | 目标端窗口行数 |
| `source_checksum` | TEXT | 否 | '' |  | 源端校验和 |
| `target_checksum` | TEXT | 否 | '' |  | 目标端校验和 |
| `checksum_match` | INTEGER | 是 | — |  | 校验和是否一致 |
| `source_watermark` | TEXT | 否 | '' |  | 源端水位 |
| `target_watermark` | TEXT | 否 | '' |  | 目标端水位 |
| `watermark_lag_seconds` | INTEGER | 是 | — |  | 水位延迟（秒） |
| `excluded_columns` | TEXT | 否 | '' |  | 排除列清单 |
| `verdict` | TEXT | 否 | 'unknown' |  | 结论 |
| `message` | TEXT | 否 | '' |  | 消息 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_sync_check_table_run` (run_id)

---

## ai_interpretation

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `kind` | TEXT | 否 | — |  | 类型 / 种类 |
| `ref_key` | TEXT | 否 | — |  | 关联键 |
| `status` | TEXT | 否 | — |  | 状态 |
| `content` | TEXT | 否 | '' |  | 内容 |
| `reason` | TEXT | 否 | '' |  | 原因 |
| `model` | TEXT | 否 | '' |  | 模型名 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_ai_interpretation_key` (scope, kind, ref_key, id)

---

## ai_slow_sql_advice

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `run_id` | INTEGER | 否 | — |  | 巡检轮次 ID |
| `instance_id` | TEXT | 否 | '' |  | 实例 ID |
| `sql_digest` | TEXT | 否 | — |  | SQL 指纹 |
| `input_hash` | TEXT | 否 | — |  | 输入摘要哈希 |
| `model` | TEXT | 否 | '' |  | 模型名 |
| `prompt_version` | TEXT | 否 | '' |  | 提示词版本 |
| `advice_json` | TEXT | 否 | '[]' |  | AI 建议正文（JSON） |
| `status` | TEXT | 否 | 'ok' |  | 状态 |
| `reason` | TEXT | 否 | '' |  | 原因 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `run_id` → `inspection_run.id` (ON DELETE NO ACTION)
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_ai_advice_created` (created_at)
- `idx_ai_advice_scope_digest` (scope, sql_digest)
- 唯一约束（自动索引）(scope, sql_digest, input_hash)

---

## alert_slow_sql_snapshot

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `alert_id` | INTEGER | 否 | — | ✓ | 告警记录 ID |
| `entries` | TEXT | 否 | — |  | 条目数 / 明细列表 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `alert_id` → `alert_records.id` (ON DELETE CASCADE)

---

## ai_slow_sql_diagnosis

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | INTEGER | 否 | — | ✓ | 主键 |
| `scope` | TEXT | 否 | — |  | 作用域（外键 → project.slug） |
| `instance_id` | TEXT | 否 | '' |  | 实例 ID |
| `sql_digest` | TEXT | 否 | — |  | SQL 指纹 |
| `input_hash` | TEXT | 否 | — |  | 输入摘要哈希 |
| `model` | TEXT | 否 | '' |  | 模型名 |
| `prompt_version` | TEXT | 否 | '' |  | 提示词版本 |
| `diagnosis_json` | TEXT | 否 | '{}' |  | AI 诊断正文（JSON） |
| `status` | TEXT | 否 | 'ok' |  | 状态 |
| `reason` | TEXT | 否 | '' |  | 原因 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |

**外键**：
- `scope` → `project.slug` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_ai_diagnosis_created` (created_at)
- `idx_ai_diagnosis_scope_digest` (scope, sql_digest)
- 唯一约束（自动索引）(scope, instance_id, sql_digest, input_hash)

---

## llm_provider

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `name` | TEXT | 否 | '' |  | 供应商名称 |
| `api_format` | TEXT | 否 | 'openai' |  | 接口数据格式 |
| `base_url` | TEXT | 否 | '' |  | API 基地址 |
| `api_key_enc` | TEXT | 否 | '' |  | API Key 密文 |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `sort` | INTEGER | 否 | 0 |  | 排序号 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**索引 / 唯一约束**：
- 唯一约束（自动索引）(id)

---

## llm_model

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 主键 |
| `provider_id` | TEXT | 否 | — |  | 供应商 ID（外键） |
| `model_id` | TEXT | 否 | — |  | 模型标识 |
| `context_window` | INTEGER | 是 | — |  | 上下文窗口大小 |
| `max_output_tokens` | INTEGER | 是 | — |  | 最大输出 token 数 |
| `input_kinds` | TEXT | 否 | 'text' |  | 输入类型列表 |
| `capabilities` | TEXT | 否 | '' |  | 能力清单（JSON） |
| `reasoning_levels` | TEXT | 否 | '' |  | 推理档位列表 |
| `reasoning_param_map` | TEXT | 否 | '' |  | 推理参数映射（JSON） |
| `enabled` | INTEGER | 否 | 1 |  | 是否启用（1 是 / 0 否） |
| `is_default` | INTEGER | 否 | 0 |  | 是否默认 |
| `sort` | INTEGER | 否 | 0 |  | 排序号 |
| `created_at` | TEXT | 否 | — |  | 创建时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 更新时间（ISO8601） |

**外键**：
- `provider_id` → `llm_provider.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_llm_model_default` UNIQUE (is_default)
- `idx_llm_model_provider` (provider_id)
- 唯一约束（自动索引）(id)

---

## user_global_role

M2 职责分离（迁移 0041）：每个账号至多一个全局职责，`PRIMARY KEY(user_id)` 就是互斥的库层约束。

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `user_id` | TEXT | 否 | — | ✓ | 用户 ID（一人一职责） |
| `role_code` | TEXT | 否 | — |  | system_admin / security_admin / audit_admin |
| `granted_by` | TEXT | 否 | '' |  | 批准执行人（离线记 offline-cli） |
| `granted_at` | TEXT | 否 | — |  | 首次授予时间（ISO8601） |
| `updated_at` | TEXT | 否 | — |  | 最近更新时间（ISO8601） |

**外键**：
- `user_id` → `user.id` (ON DELETE CASCADE)

**索引 / 唯一约束**：
- `idx_global_role_code` (role_code)
- 唯一约束（自动索引）(user_id)

---

## approval_request

M2 审批记录（迁移 0041）：申请 / 审批 / 执行共用一行，`payload_hash` 绑定参数版本。
`target_user_id` / `requested_by` / `decided_by` 刻意无外键——审批证据要比账号活得久。

| 列 | 类型 | 允许 NULL | 默认值 | 主键 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `id` | TEXT | 否 | — | ✓ | 申请 ID |
| `kind` | TEXT | 否 | — |  | grant_duty / revoke_duty / disable_user / enable_user / delete_user / mfa_reset / identity_policy_change |
| `target_user_id` | TEXT | 否 | '' |  | 目标用户（无目标的策略申请为空串） |
| `requested_by` | TEXT | 否 | — |  | 申请人用户 ID |
| `payload_json` | TEXT | 否 | — |  | 参数正文（规范化 JSON） |
| `payload_hash` | TEXT | 否 | — |  | 参数摘要（执行前重算比对） |
| `status` | TEXT | 否 | — |  | pending / executed / rejected / expired |
| `note` | TEXT | 否 | '' |  | 申请说明 |
| `decision_note` | TEXT | 否 | '' |  | 审批说明 |
| `created_at` | TEXT | 否 | — |  | 提交时间（ISO8601） |
| `expires_at` | TEXT | 否 | — |  | 到期时间（默认 24h） |
| `decided_by` | TEXT | 否 | '' |  | 审批人用户 ID |
| `decided_at` | TEXT | 是 | — |  | 决定时间 |
| `executed_at` | TEXT | 是 | — |  | 执行时间 |

**索引 / 唯一约束**：
- `idx_approval_pending` (status, expires_at)
- `idx_approval_target` (kind, target_user_id, status)
- 唯一约束（自动索引）(id)

---
