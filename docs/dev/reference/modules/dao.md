# dao — 数据访问层

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-24）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/dao` 是 IIMS 服务端的数据访问层，42 个 `.py` 文件共 15400 行，承担以下职责：

- 对 SQLite 表（`project`、`host_assets`、`host_metrics`、`db_instance`、`alert_records`、`alert_rules`、`flink_link`、`k8s_cluster`、`rocketmq_cluster`、`approval_request`、`user_global_role`、`metric_timeseries`、`log_api_daily`、`log_error_snapshot`、`item_result`、`inspection_run`、`cmdb_asset`、`cmdb_relation`、`deploy_*`、`ai_*`、`llm_provider`/`llm_model`、`rate_limit` 等）的读写封装。
- 行级 scope 强制：所有按项目取数的函数把 `scope` 放在第一个位置参数且**无默认值**，漏传即 `TypeError`，而非静默返回全部数据。
- 事务边界管理：写操作通过 `*_in_tx` 系列函数在调用方已打开的事务内执行，DAO 层自身不额外开事务。
- 密文三态语义：`None` = 保留现值、`""` = 显式清空、有值 = 加密后落库；DAO 层绝不返回明文。
- 幂等缓存：AI 建议（`ai_advice`）、AI 诊断（`ai_diagnosis`）、AI 解读（`ai_interpretation`）三类缓存表各有独立的 DAO 模块，写入方与读取方职责分离。

## 关键文件（机械抽取）

`iims_server/dao` 共 42 个文件、15400 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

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
| `iims_server/dao/audit.py` | 483 | 审计日志：多用户 + 项目隔离必须可追责（规格 §2.2 D9）。  |
| `iims_server/dao/cmdb.py` | 398 | CMDB 资产台账 DAO：`cmdb_asset` / `cmdb_relation` 两张表的读写入口。  |
| `iims_server/dao/deploy_assets.py` | 218 | 部署台账及派生拓扑的项目级存取。 |
| `iims_server/dao/deploy_orders.py` | 179 | 部署需求单、冻结目标和审批条件更新。 |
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

| 函数/类 | 所在模块 | 用途 |
|---|---|---|
| `list_visible` | `projects` | 当前用户可见的项目列表（不受限 → 全部；空集合 → 什么都看不到） |
| `get` | `projects` | 按 slug 取项目；越权抛 `PermissionError` |
| `create` | `projects` | 建目录 + 写 `projects.json` + 插 `project` 行（单一写入点） |
| `list_assets` | `host_monitor` | 项目的全部主机资产，`ORDER BY ip` |
| `list_for_project` | `instances` | 项目的全部数据库巡检，`ORDER BY system, name` |
| `list_links` | `flink_links` | 项目的全部 Flink 链路（`only_enabled=True` 供采集/报告使用） |
| `list_clusters` | `k8s_clusters` | 项目的全部 K8s 集群 |
| `list_rules` | `alert_rules` | 列出项目的所有告警规则（含默认和自定义） |
| `list_todos` | `ops_todo` | 运维待办分页列表 |
| `list_providers` | `llm_settings` | 全部供应商（全局配置表，不接 scope） |
| `list_for_user` | `memberships` | 某用户的全部授权（只按 `user_id` 过滤） |
| `visible_project_ids` | `memberships` | 该用户被授权可见的项目 id 集合 |

## 关键约束

1. **scope 第一参数强制**：所有按项目取数的函数把 `scope` 放在第一个位置参数且不给默认值——漏传即 `TypeError`，而不是静默返回全部数据。`tests/test_server_memberships.py` 的元用例遍历整个 `dao/` 钉住此约定。唯一例外是 `host_agent.find_by_token_hash`，因为鉴权时尚未确定项目，需按唯一索引跨项目查。

2. **DAO 层不做策略判断**：阈值、窗口、能力校验、权限判断均留在调用方（路由层或服务层）。例如 `alert_rules` 的默认阈值（磁盘 70/90%、CPU 70/85%、内存 80/90%、连接数 60/80%、主从延迟 60/300 秒）在此定义，但"是否触发告警"的判定逻辑在业务层。

3. **密文三态语义**：`None` = 保留现值 / `""` = 显式清空 / 有值 = 加密后落库。`_resolve_secret` 是 `host_monitor` 中三态语义的唯一实现；`llm_settings`、`deploy_templates` 等模块的 update 函数遵循同一约定。

4. **审计不记录凭据**：`audit.record` 的 `detail` 里绝不能放密码、密文或任何凭据（规格 §12 第 2 条）。`api_tokens` 模块任何返回值都不含明文令牌；明文只活在 `issue()` 的一次性返回值里。

5. **事务由调用方持有**：`create_in_tx`、`mark_executed_in_tx`、`replace_for_run` 等 `*_in_tx` 函数在调用方已打开的事务里执行，DAO 层自身不额外开事务。`audit.record_in_tx` 同理。

6. **SQLite 单写者模型**：`api_tokens.touch` 等高频写操作在注释中明确标注"SQLite 单写者，代价可忽略"，不做连接池或并发写优化。

## 依赖关系

**dao 包依赖**：`auth`、`core`、`db`、`deploy_adapters`、`deploy_ledger`、`flink_verdict`、`k8s_verdict`、`models`、`rocketmq_verdict`。

**被依赖**：`(root)`（应用入口）、`llm`（大模型服务层）、`web`（路由层）。

关键依赖路径：
- `dao` → `core`：`projects.py` 的 `create`/`delete` 需读写 `core` 的 `projects.json`；`instances.py` 的 `_validate` 复用 `core.db_models.validate_instance`。
- `dao` → `db`：底层 SQLite 连接与迁移管理。
- `dao` → `models`：各 DAO 的读模型类（`AlertRecord`、`CmdbAsset`、`FlinkLink`、`K8sCluster` 等）在此定义。
- `dao` → `auth`：`memberships.py` 的 `roles_of` 返回 `{project_id: role_code}` 形状，rbac 判断与 scope 解析都消费它。
- `dao` → `flink_verdict` / `k8s_verdict` / `rocketmq_verdict`：巡检结论的判级层取 prior 状态时消费 `list_checks` / `list_check_records` 的返回值。

## 改动指引

**新增 DAO 模块**：
1. 在 `iims_server/dao/` 下新建 `.py` 文件，在 `__init__.py` 中导出公开函数。
2. 所有按项目取数的函数必须把 `scope` 放在第一个位置参数且无默认值，否则 `tests/test_server_memberships.py` 的元用例会失败。
3. 写操作函数命名以 `_in_tx` 结尾表示在调用方事务内执行；DAO 层自身不开事务。
4. 涉及凭据的模块遵循密文三态语义（`None`/`""`/有值），AAD 的 `record_id` 必须是该行的主键。

**修改现有 DAO 的查询函数**：
- 新增过滤条件时，列表与计数必须共用同一过滤口径（如 `alert_records` 的 `_audit_filter` 是列表与计数的唯一来源），避免分页总数漂移。
- 删除操作返回被删的行（审计用）或 `False`/`None`（未命中），不抛异常。

**涉及迁移的改动**：
- 新增表或字段需编写迁移脚本（当前编号至 0050+），DAO 层只做 SQL 与事务边界，不做策略判断。
- 幂等缓存表（`ai_advice`、`ai_diagnosis`、`ai_interpretation`）的写入方是 executor 守护线程或路由层，读取方在路由层已做过 scope 校验才传 `project_slug` 进来，因此这些模块用显式 `project_slug: str`，不引入 `Scope` 参数（`Scope` 无 `slug` 属性）。
