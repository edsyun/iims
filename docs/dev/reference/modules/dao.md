# dao — 数据访问层

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-22）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/dao` 是服务端唯一的数据访问层：38 个 `.py`、14406 行，一个模块对应一张（或一组）表，把 SQL、事务边界与中文报错封在包内，向上只暴露函数与读模型类。

- **表为唯一权威**：`db_instance`、`flink_link`、`k8s_cluster`、`rocketmq_cluster` 等配置表由 DAO 读写，服务端不读也不写每项目的 `db_instances.json`（S2 计划 §0.2 第 9 条）。
- **行级可见性**：所有按项目取数的函数把 `scope` 放在第一个位置参数且不给默认值，漏传即 `TypeError`，而不是静默返回全部数据（规格 §5.2 防线 1）。
- **策略在调用方**：DAO 只做 SQL 与事务边界。阈值、窗口、能力校验留在服务层——`iims_server/mfa.py` 决定「什么时候锁定」「谁能签发许可」，`routes_email` 的常量决定限流窗口长度。
- **密文与明文的分界**：DAO 返回密文形态的读模型（`HostCredential` / `ClusterCredential` / `LinkCredential`，`""` = 未设置），绝不持明文；`api_tokens` 只存 sha256，明文只活在 `issue()` 的返回值里；`projects.webhook_enc` 取密文，解密交给页面层的 `secretstore`。
- **不可得不许兜成 0**：`log_snapshot._as_int_or_none` 对 NULL/空/坏值一律回 `None`，页面走「不可得」文案。

## 关键文件（机械抽取）

`iims_server/dao` 共 38 个文件、14406 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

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
| `iims_server/dao/rate_limit.py` | 86 | 匿名页限流账本（迁移 0050）：滑动窗口记账的持久化存储。  |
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

| 模块 | 公开接口 | 跨包用途 |
|---|---|---|
| `scope` | `Scope` / `all_scope` / `internal_scope` / `for_projects` | 构造一次查询的可见范围；`internal_scope` 只允许 executor / scheduler 引用 |
| `projects` | `list_visible` / `get` / `create` / `delete` / `reconcile` | 项目元数据的单一写入点；`reconcile` 在 lifespan 与测试里幂等对账 |
| `memberships` | `roles_of` / `visible_project_ids` / `grant` / `revoke` | rbac 判断与 scope 解析都吃 `{project_id: role_code}` 这个形状 |
| `sessions` | `create` / `get` / `extend` | 会话状态在库里，cookie 只放签名过的会话 id；不做项目作用域，归属是 user |
| `host_monitor` | `list_assets` / `get_asset` / `insert_metrics` / `upsert_asset` | 主机资产与指标读写；`list_assets` 固定 `ORDER BY ip` |
| `inspection_runs` | `create` / `get` / `latest_completed` / `list_history_runs` | S3 执行器的轮次状态机与历史页口径 |
| `instances` | `list_for_project` / `get` / `create` / `update` / `delete` | 数据库巡检配置，`ORDER BY system, name` 与报告分组口径一致 |
| `alert_records` | `list_same_key` / `list_open_across` / `counts_open_across` | 前两者供 `ai_advisor` 取 AI 解读上下文，后者供门户首页聚合 |
| `alert_rules` | `get_threshold` / `list_rules` / `set_rule` | 自定义优先、否则用默认阈值 |
| `metric_timeseries` | `create_records` / `query_trend` / `cleanup_old_data` | 时序指标读写，保留 90 天（B4 清理任务执行） |
| `api_tokens` | `hash_token` / `issue` / `authenticate` | OpenAPI 只读机器凭据；`authenticate` 对吊销行/不存在一律 `None`，不区分原因 |
| `mfa` | `get_factor` / `consume_totp_step` / `consume_recovery_code` | 原子消费时间步与恢复码，并发同码只有一个成功 |

## 关键约束

- **scope 签名不可协商**：`tests/test_server_memberships.py` 的元用例遍历整个 `dao/` 钉住「scope 第一位置参数、无默认值」。唯一例外是 `host_agent.find_by_token_hash`——鉴权时还不知道项目，它按唯一索引跨项目查。
- **全局配置表不接 scope**：`llm_provider` / `llm_model` 与 `app_setting` 键值不属于任何项目，对应函数一律不接 scope。
- **越权与缺失的返回口径**：越权抛 `PermissionError`（路由转 404），不存在返回 `None`；`memberships.role_of` 没有授权返回 `None`，**不是** viewer。
- **事务边界由调用方开**：批量写走单事务先删后写（`replace_day`、`replace_for_run`、`import_assets`、`replace_assets`）；`host_monitor.insert_metrics_rows` 是不做 scope 校验、不开事务的裸插入，调用方必须已经在事务里。
- **密文三态语义只有一处实现**：`host_monitor._resolve_secret` 定义 `None` = 保留现值 / `""` = 显式清空 / 有值 = 加密后落库；AAD 的 `record_id` 必须是这一行的主键（主机级覆盖用 ip 本身，私钥路径用 `"{ip}#key"`）。
- **未知码原样返回**：`audit.action_label` 与 `cmdb.rel_kind_label` 采取同一宽容策略，将来新增审计调用或关系类型不会把页面打崩。

## 依赖关系

- 包内引用：`dao → ['core', 'db', 'flink_verdict', 'k8s_verdict', 'models', 'rocketmq_verdict']`；被依赖：`['(root)', 'llm', 'web']`。
- 复用 `core` 的规则而非另写一套：`instances._validate` 构造临时 core `DbInstance` 跑 `validate_instance`；`alert_rules` 的证书 critical 档从 `iims_server.core.config.CERT_WARN_DAYS` **派生**，报告黄标线与告警红线共用同一个 7。
- 时间戳统一走 `now_text()` 写的 ISO 串（带时区偏移），`inspection_runs._parse_started_at` 解析失败返回 `None`。
- 表结构与迁移一一对应，DAO 只认迁移后的列：`alert_slow_sql_snapshot` / `ai_slow_sql_diagnosis`（0037）、`log_api_daily`（0032）、`ai_interpretation`（0034，2026-11-19）、`approval_request` / `user_global_role`（0041）、OpenAPI Token（0031，2026-11-14 设计）、匿名页限流账本（0050）。
- 判级层反向依赖 DAO 的历史行：`flink_links.latest_check` / `list_checks` 与 `rocketmq_clusters` 的同名函数是 `verdict(prior=…)` 的 prior 来源，不带时间。

## 改动指引

- **加新表**：先写迁移，再在 `dao/` 下建同名模块；配置类表以表为唯一权威，不要引入 json 双写。`projects` 是例外——`project` 表是权威，但 `core` 的 `projects.json` 与每项目目录仍是 slug/目录语义的载体，`make_slug` 靠它判重，所以 `create` / `delete` 必须同时改两处。
- **新模块必须过 scope 元用例**：按项目取数的函数一律 `scope` 第一位置参数、无默认值；只有全局配置表（如 `llm_provider`）和已持全局能力的入口（`list_management_directory`、`get_management`、`delete_management`）可以不接。
- **新增 object_type 必须同时定义审计 object_id 语义**（`dao/audit.py` 第 3 条约定）；写操作要在调用方已打开的事务里用 `audit.record_in_tx` 插一行，`detail` 里绝不能放密码/密文（规格 §12 第 2 条）。
- **列表与计数共用同一过滤口径**：`audit._audit_filter` 与 `inspection_runs._history_filter` 都是「唯一来源」，改过滤条件时不要只改一侧，否则页数漂移。
- **状态机只向前流转**：`ops_todo` 的 `pending → acknowledged → resolved → archived`，同对象至多一行未结；同键关闭或归档后再 fail 插入**新** pending 行，历史行保留。`_upsert_one` 只更新 detail/last_*，认领人不动。
- **改凭据相关 DAO 前先读同源先例**：`host_agent` / `agent_collect` / `api_tokens` 三套凭据体系不共用值，`hash_token` 同算法但各自独立；`restore_token` 只写哈希、绝不切采集方式，`upsert_token` / `clear_token` 则在**同一个事务**里切换采集方式。
- **删表行前先确认级联**：`flink_link` / `k8s_cluster` / `rocketmq_cluster` 的凭据行与白名单由复合外键级联清掉，历史 `*_check` / `*_metrics` 保留；`host_monitor.delete_asset` 返回 `(是否删到资产, 删掉的指标条数)`，改签名会同时影响审计与页面。
