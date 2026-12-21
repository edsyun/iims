# dao — 数据访问层

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/dao` 是服务端数据访问层，共 35 个 `.py` 文件，总计 13346 行。核心职责包括：
- **数据持久化与查询**：封装 SQLite 数据库操作，覆盖 `project`、`host_agent`、`host_metrics`、`db_instance`、`alert_records`、`alert_rules`、`flink_link`、`k8s_cluster`、`rocketmq_cluster`、`inspection_run`、`item_result`、`slow_sql_history`、`log_api_daily`、`log_error_snapshot`、`metric_timeseries`、`ai_advice`、`ai_slow_sql_diagnosis`、`ai_interpretation`、`approval_request`、`user_global_role`、`api_tokens`、`audit_log`、`cmdb_asset`、`cmdb_relation`、`mfa_factor`、`mfa_challenge`、`mfa_permit`、`ops_todo`、`session`、`app_setting` 等表。
- **行级可见性控制**：通过 `scope` 参数强制实现项目隔离，所有按项目取数的函数将 `scope` 置于第一个位置参数且无默认值。
- **事务与一致性保障**：提供 `create_in_tx`、`mark_executed_in_tx` 等接口，确保审计、审批、令牌吊销等操作在调用方事务中提交。
- **业务逻辑封装**：处理告警抑制、令牌哈希存储（仅存 sha256）、凭据加密（密文形态）、巡检轮次状态流转、待办事项状态机（`pending → acknowledged → resolved`）等特定业务规则。

## 关键文件（机械抽取）

`iims_server/dao` 共 37 个文件、14320 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/dao/__init__.py` | 10 | 服务端数据访问层。  |
| `iims_server/dao/ai_advice.py` | 121 | `ai_slow_sql_advice` 表 DAO（S+）：AI 建议的幂等缓存与查询。  |
| `iims_server/dao/ai_diagnosis.py` | 94 | `ai_slow_sql_diagnosis` 表 DAO（迁移 0037）：慢 SQL 告警 AI 深度诊断的幂等缓存。  |
| `iims_server/dao/ai_interpretation.py` | 95 | AI 解读缓存 DAO（迁移 0034，2026-11-19）。  |
| `iims_server/dao/alert_records.py` | 613 | 告警记录 DAO：`alert_records` 表的读写入口。  |
| `iims_server/dao/alert_rules.py` | 468 | 告警规则 DAO：`alert_rules` 表的读写入口。  |
| `iims_server/dao/alert_snapshots.py` | 74 | `alert_slow_sql_snapshot` 表 DAO（迁移 0037）：slow_sql_count 告警的明细快照。  |
| `iims_server/dao/api_tokens.py` | 155 | OpenAPI Token DAO（迁移 0031，2026-11-14 设计）：用户自有的只读机器凭据。  |
| `iims_server/dao/approvals.py` | 326 | 审批记录（`approval_request`，迁移 0041）的读写。  |
| `iims_server/dao/audit.py` | 454 | 审计日志：多用户 + 项目隔离必须可追责（规格 §2.2 D9）。  |
| `iims_server/dao/cmdb.py` | 398 | CMDB 资产台账 DAO：`cmdb_asset` / `cmdb_relation` 两张表的读写入口。  |
| `iims_server/dao/flink_links.py` | 717 | iims_server/dao/flink_links.py — Flink CDC 链路 DAO：`flink_link`（链路配置，表为唯一权威） / `flink_link_credential`（可选反向代理 B |
| `iims_server/dao/global_roles.py` | 180 | 全局职责（`user_global_role`，迁移 0041）的读写。  |
| `iims_server/dao/host_agent.py` | 328 | iims_server/dao/host_agent.py — 主机上报通道的 DAO（``host_agent`` 一行一机的令牌与状态）。  |
| `iims_server/dao/host_monitor.py` | 1305 | iims_server/dao/host_monitor.py — 主机巡检 DAO：`host_assets` / `host_metrics` / `host_credential`（项目级默认）与 `host_cr |
| `iims_server/dao/inspection_runs.py` | 519 | inspection_run 表 DAO（S3 巡检执行器）。  |
| `iims_server/dao/instances.py` | 599 | 数据库巡检 DAO：`db_instance` 表（S2 计划 Task 7）。  |
| `iims_server/dao/item_results.py` | 107 | `item_result` 表 DAO（S3+）：每轮巡检的**逐项结果**与快照。  |
| `iims_server/dao/k8s_clusters.py` | 803 | iims_server/dao/k8s_clusters.py — K8s 集群 DAO：`k8s_cluster`（集群连接与范围配置， 表为唯一权威）/ `k8s_expect_empty` / `k8s_entry |
| `iims_server/dao/llm_settings.py` | 323 | 大模型供应商 / 模型配置（0038 两张全局表）+ 项目级模型选择的读写。  |
| `iims_server/dao/log_api_daily.py` | 108 | `log_api_daily`（迁移 0032）的读写：接口调用分析夜间跑批的聚合结果表。  |
| `iims_server/dao/log_snapshot.py` | 263 | `log_error_snapshot` 表 DAO（2026-11-13，log-monitor 提示词 §3.1）。  |
| `iims_server/dao/memberships.py` | 118 | 项目授权（membership）：授权 = 一行。  |
| `iims_server/dao/metric_timeseries.py` | 288 | 时序指标 DAO：`metric_timeseries` 表的读写入口。  |
| `iims_server/dao/mfa.py` | 679 | 组合鉴别（M1）的状态存取：因子、恢复码、受限挑战、绑定许可。  |
| `iims_server/dao/ops_todo.py` | 504 | 运维待办 DAO（迁移 0029，2026-11-13 设计）：巡检 fail 对象自动生成工作项， 人工认领 / 关闭闭环。 |
| `iims_server/dao/projects.py` | 1136 | 项目 DAO：`project` 表的**单一写入点** + 启动时的幂等对账。  |
| `iims_server/dao/rocketmq_clusters.py` | 628 | iims_server/dao/rocketmq_clusters.py — RocketMQ 集群 DAO：`rocketmq_cluster`（集群配置， 表为唯一权威）/ `rocketmq_cluster_cre |
| `iims_server/dao/scope.py` | 105 | 行级可见范围（Scope）：越权最容易发生的地方，所以在这里一次性定死。  |
| `iims_server/dao/sessions.py` | 191 | 服务端会话：状态在库里，cookie 里只放签名过的会话 id。  |
| `iims_server/dao/settings.py` | 120 | app_setting 键值表：全局设置的**唯一**入口。  |
| `iims_server/dao/slow_sql_history.py` | 664 | `slow_sql_history` 表 DAO（S+）：慢 SQL 历史归档与查询。  |
| `iims_server/dao/sync_check.py` | 587 | 数据同步对账（迁移 0033）的读写：`sync_pair` 链路配置 + 对账轮次与表级明细。  |
| `iims_server/dao/system_smtp.py` | 110 | 系统级 SMTP 配置（迁移 0049）：密码重置 / 邮箱核验邮件的发送通道。  |
| `iims_server/dao/targets.py` | 488 | 应用巡检 DAO：`http_target` 表（S2 计划 Task 6）。  |
| `iims_server/dao/tokens.py` | 266 | 用户邮件令牌（迁移 0049）：邮箱核验与密码重置链接的一次性凭据。  |
| `iims_server/dao/users.py` | 376 | 用户表的读写。  |

## 对外接口

以下函数/类被其他包（`core`, `llm`, `web` 等）直接调用，均不带下划线前缀：

1. `Scope` (类)
2. `all_scope()`
3. `internal_scope()`
4. `for_projects()`
5. `get_cached()` (ai_advice / ai_diagnosis)
6. `save_advice()`
7. `list_for_run()` (ai_advice / item_result)
8. `list_for_project()` (ai_advice)
9. `save_diagnosis()`
10. `latest_for_key()` (ai_interpretation)
11. `create_record()` (alert_records)
12. `list_recent()` (alert_records)

## 关键约束

1. **Scope 参数强制**：所有按项目作用域的查询函数，`scope` 必须作为第一个位置参数且不提供默认值。漏传将直接抛出 `TypeError`，严禁静默返回全部数据（防线 1）。
2. **令牌安全存储**：`api_tokens` 模块仅存储令牌的 `sha256` 哈希值，任何返回值不得包含明文令牌；明文仅在 `issue()` 返回时出现一次。
3. **审计数据隔离**：`audit.py` 记录的审计日志严禁包含密码、密文或任何凭据信息，确保页面与导出安全。
4. **幂等性与状态机**：`ops_todo` 的状态流转严格遵循 `pending → acknowledged → resolved`，同对象至多一行未结；`approval_request` 的 `mark_executed_in_tx` 通过 `rowcount == 0` 实现并发幂等闸门。
5. **SQLite 事务边界**：所有写操作（如 `create_assets`, `insert_metrics_rows`）需严格遵循事务规范，部分函数（如 `insert_metrics_rows`）明确声明“不开事务”，要求调用方已在事务中。
6. **默认值集中管理**：`settings.py` 是全局设置的唯一入口，未知键名抛出 `KeyError`；告警阈值（如磁盘 70/90%）在 `alert_rules.py` 中集中定义，禁止散写在路由层。

## 依赖关系

- **内部依赖**：`dao` 包依赖 `core`, `db`, `flink_verdict`, `k8s_verdict`, `models`, `rocketmq_verdict`。
- **被依赖方**：`dao` 被 `(root)`, `llm`, `web` 包依赖。
- **跨模块调用**：`ai_advisor` 消费 `alert_records.list_same_key` 和 `ops_todo.list_same_key`；巡检执行器（executor）调用 `inspection_runs` 和各类集群 DAO；路由层通过 `scope.require()` 拦截越权。

## 改动指引

1. **新增 DAO 函数**：若新函数涉及项目数据查询，必须将 `scope` 作为第一个位置参数且无默认值，以通过 `tests/test_server_memberships.py` 的自动守卫检查。
2. **新增审计点**：在 `audit.py` 中新增动作时，必须同步定义 `action_label` 的中文名，且确保 `detail` 中不包含任何凭据或密文。
3. **新增令牌/凭据**：遵循 `api_tokens` 和 `host_monitor` 的先例，仅存储哈希或密文，明文仅在创建响应中短暂存在；涉及外键操作时需处理中文报错（如 `_require_project`）。
4. **新增状态流转**：参考 `ops_todo` 的状态机设计，确保状态只向前流转（如 `pending → acknowledged`），并在 DAO 层处理并发冲突（如返回 False 或抛出特定错误）。
5. **事务操作**：涉及多表写入（如审批、令牌吊销、会话管理）时，使用 `_in_tx` 后缀的函数，并确保调用方已打开事务；注意 SQLite 的单写者特性，避免长事务锁表。
6. **默认值与配置**：新增全局配置或告警阈值时，在 `settings.py` 或 `alert_rules.py` 中集中定义，避免硬编码在路由或页面逻辑中。

