# dao — 数据访问层

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/dao` 是 IIMS 服务端的数据访问层，封装 SQLite 全部读写操作，覆盖 42 个 `.py` 文件、15452 行代码。每个文件对应一组业务表（如 `alert_records`、`host_assets`、`flink_link`、`k8s_cluster`、`project` 等），对外暴露纯函数式接口，不做策略判断——权限校验、阈值决策、内容审查等业务逻辑一律留在调用方（路由层或服务层）。

核心职责可归纳为五项：

1. **行级 scope 强制**：所有按项目取数的函数把 `scope` 放在第一个位置参数且不给默认值，漏传即 `TypeError`，而非静默返回全部数据。
2. **事务边界管理**：写操作通过 `*_in_tx` 系列函数在调用方已打开的事务内执行，DAO 自身不开启独立事务（`replace_day`、`import_assets` 等批量入口除外，它们内部以单事务先删后写）。
3. **密文三态语义**：凭据字段统一遵循 `None` = 保留现值 / `""` = 显式清空 / 有值 = 加密后落库的三态约定，DAO 层绝不返回明文。
4. **幂等缓存**：AI 建议、诊断、解读等缓存表采用 `(project, digest, input_hash)` 或 `(project, instance, digest, input_hash)` 复合唯一键，UNIQUE 冲突时忽略或保留旧行。
5. **审计日志写入**：`audit.py` 提供 `record_in_tx` 与 `record` 两个入口，在调用方事务里写审计行，且 `detail` 里绝不能放密码/密文。

## 关键文件（机械抽取）

`iims_server/dao` 共 42 个文件、15452 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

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
| `iims_server/dao/audit.py` | 484 | 审计日志：多用户 + 项目隔离必须可追责（规格 §2.2 D9）。  |
| `iims_server/dao/cmdb.py` | 398 | CMDB 资产台账 DAO：`cmdb_asset` / `cmdb_relation` 两张表的读写入口。  |
| `iims_server/dao/deploy_assets.py` | 250 | 部署台账及派生拓扑的项目级存取。 |
| `iims_server/dao/deploy_orders.py` | 198 | 部署需求单、冻结目标和审批条件更新。 |
| `iims_server/dao/deploy_runs.py` | 313 | 部署运行、日志与健康检查台账的项目级存取。 |
| `iims_server/dao/deploy_templates.py` | 120 | 部署模板的项目级存取、校验和事务审计。 |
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
| `iims_server/dao/projects.py` | 1137 | 项目 DAO：`project` 表的**单一写入点** + 启动时的幂等对账。  |
| `iims_server/dao/rate_limit.py` | 210 | 匿名页限流账本（迁移 0050）：滑动窗口记账的持久化存储。  |
| `iims_server/dao/rocketmq_clusters.py` | 628 | iims_server/dao/rocketmq_clusters.py — RocketMQ 集群 DAO：`rocketmq_cluster`（集群配置， 表为唯一权威）/ `rocketmq_cluster_cre |
| `iims_server/dao/scope.py` | 105 | 行级可见范围（Scope）：越权最容易发生的地方，所以在这里一次性定死。  |
| `iims_server/dao/sessions.py` | 191 | 服务端会话：状态在库里，cookie 里只放签名过的会话 id。  |
| `iims_server/dao/settings.py` | 130 | app_setting 键值表：全局设置的**唯一**入口。  |
| `iims_server/dao/slow_sql_history.py` | 664 | `slow_sql_history` 表 DAO（S+）：慢 SQL 历史归档与查询。  |
| `iims_server/dao/sync_check.py` | 587 | 数据同步对账（迁移 0033）的读写：`sync_pair` 链路配置 + 对账轮次与表级明细。  |
| `iims_server/dao/system_smtp.py` | 110 | 系统级 SMTP 配置（迁移 0049）：密码重置 / 邮箱核验邮件的发送通道。  |
| `iims_server/dao/targets.py` | 488 | 应用巡检 DAO：`http_target` 表（S2 计划 Task 6）。  |
| `iims_server/dao/tokens.py` | 266 | 用户邮件令牌（迁移 0049）：邮箱核验与密码重置链接的一次性凭据。  |
| `iims_server/dao/users.py` | 376 | 用户表的读写。  |


## 对外接口

| 函数/类 | 所在模块 | 说明 |
|---|---|---|
| `list_visible` | `projects` | 当前用户可见的项目列表（不受限 → 全部；空集合 → 什么都看不到） |
| `get` | `projects` | 按 slug 取项目；越权抛 `PermissionError` |
| `create` | `projects` | 建目录 + 写 `projects.json` + 插 `project` 行（单一写入点） |
| `list_assets` | `host_monitor` | 项目的全部主机资产，`ORDER BY ip` |
| `list_links` | `flink_links` | 项目的全部 Flink 链路；`only_enabled=True` 供采集/报告使用 |
| `list_clusters` | `k8s_clusters` | 项目的全部 K8s 集群；`only_enabled=True` 供采集/报告使用 |
| `list_rules` | `alert_rules` | 列出项目的所有告警规则（含默认和自定义） |
| `list_for_project` | `instances` | 项目的全部数据库巡检，`ORDER BY system, name` |
| `sync_from_run` | `ops_todo` | 把本轮各分区的 fail/ok 对象 reconcile 成待办 |
| `record_hits` | `rate_limit` | 给每个维度记一行（只记不判：放行决定由调用方先做） |
| `list_providers` | `llm_settings` | 全部供应商（全局配置表，不接 scope） |
| `visible_project_ids` | `memberships` | 该用户被授权可见的项目 id 集合（空集合 = 什么都看不到） |

## 关键约束

1. **scope 位置参数不可省略**：所有按项目取数的函数，`scope` 必须是第一个位置参数且无默认值。`tests/test_server_memberships.py` 的元用例遍历整个 `dao/` 包自动覆盖此约束；唯一例外是 `host_agent.find_by_token_hash`——鉴权时尚未确定项目，按唯一索引跨项目查。
2. **DAO 不做策略判断**：阈值决策、锁定窗口、能力校验等业务逻辑留在调用方（路由层或服务层）。DAO 只做 SQL 与事务边界，"什么时候锁定""谁能签发许可"只有一处实现。
3. **密文绝不以明文形态出现在返回值中**：`api_tokens` 模块明文只活在 `issue()` 的一次性返回值里；`host_monitor`、`flink_links`、`k8s_clusters`、`rocketmq_clusters` 的凭据读模型均为密文形态，`""` 表示未设置。
4. **审计日志不记录密码、密文与任何凭据**（规格 §12 第 2 条）：`audit.record` 的 `detail` 参数内容由调用方负责脱敏。
5. **批量写入必须单事务**：`import_assets`、`replace_assets`、`replace_for_run`、`replace_day` 等批量入口内部以"先删后插"的单事务完成，避免导入走 N 层事务导致部分写入。
6. **`_in_tx` 系列函数不开独立事务**：它们要求调用方已打开事务，DAO 自身不嵌套 `BEGIN`；`mark_executed_in_tx` 等函数通过 `rowcount == 0` 做幂等闸门，而非回滚。

## 依赖关系

**dao 包依赖的模块**：`auth`、`core`、`db`、`deploy_adapters`、`deploy_ledger`、`flink_verdict`、`k8s_verdict`、`models`、`rocketmq_verdict`。其中 `core` 提供 `projects.json` 的读写与 `make_slug` 判重；`db` 提供 SQLite 连接与迁移基础设施；`models` 提供 `DbInstance` 等校验模型供 `_validate` 复用。

**被依赖方**：根包 `(root)`（lifespan 启动时调用 `reconcile` 做幂等对账）、`llm`（消费 `llm_settings` 的供应商/模型配置）、`web`（路由层调用各 DAO 函数完成请求处理）。

**内部交叉**：`projects.py` 的 `_ensure_json_entry` 与 `_replace_json_fields` 直接读写 `core` 的 `projects.json`；`host_monitor.py` 的 `_resolve_secret` 是凭据三态语义的唯一实现，被 `instances.py` 的 `_encrypt` 等同款逻辑参照；`memberships.py` 的 `roles_of` 返回 `{project_id: role_code}` 形状，rbac 判断与 scope 解析都消费此形状。

## 改动指引

**新增 DAO 模块时**：

1. 在 `iims_server/dao/` 下新建 `.py` 文件，模块 docstring 必须声明 scope 约束。
2. 所有按项目取数的函数，`scope` 必须是第一个位置参数且无默认值——`tests/test_server_memberships.py` 的元用例会自动扫描新模块。
3. 若涉及凭据字段，遵循三态语义（`None` = 保留 / `""` = 清空 / 有值 = 加密落库），AAD 的 `record_id` 必须是该行的主键。
4. 批量写入入口（如 `import_*`、`replace_*`）内部以单事务"先删后插"实现，返回写入条数。
5. 在 `__init__.py` 中导出公开函数/类名，确保路由层可通过 `from iims_server.dao.<module> import <func>` 调用。

**修改既有 DAO 时**：

1. 写操作函数名以 `_in_tx` 后缀标识"调用方事务"语义；新增函数若需独立事务，必须在 docstring 中显式声明。
2. 删除操作返回"是否命中"（`bool`）或被删行（审计用），不存在时返回 `False` 或 `None`，绝不抛裸 FK 错误——`_require_project` 先拦截并给中文报错。
3. 幂等缓存表（`ai_advice`、`ai_diagnosis`、`ai_interpretation`）的写入函数在 UNIQUE 冲突时忽略或保留旧行，读取函数返回最新一行或 `None`。
4. 告警抑制逻辑（`alert_records.is_suppressed`）与快照写入（`alert_snapshots.save_snapshot`）的触发条件必须与 `notified_at` 抑制记录同口径：只在告警未被抑制落库时写快照。
5. 涉及迁移的表结构变更，必须在对应迁移编号（如 0037、0041、0050）的迁移脚本中同步修改，DAO 层不自行执行 DDL。
