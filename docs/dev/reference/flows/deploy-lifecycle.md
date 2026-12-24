# 部署执行流程

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-24）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

部署需求单（deploy order）经 `iims_server/dao/deploy_orders.py` 的 `create_in_tx` 写入 `pending` 状态后，进入审批流程。审批通过后，`iims_server/deploy_executor.py` 通过全局部署锁获取执行权，启动后台运行。健康检查登记由 `iims_server/deploy_health.py` 的 `register_after_run` 在部署运行进入终态后触发，其唯一入口复用既有巡检执行器 `executor.start_run_with_status`（`kind='http'` 与一键巡检同口径）。

## 时序步骤

1. **需求单创建**：调用 `iims_server/dao/deploy_orders.py` 的 `create_in_tx` 在调用方事务中写入一条 `pending` 部署需求单，同时通过 `iims_server/dao/deploy_orders.py` 的 `list_targets` 获取冻结目标清单。

2. **审批提交**：调用 `iims_server/dao/approvals.py` 的 `create_in_tx` 写入一条 `pending` 审批申请（`payload_json` 是参数版本，`payload_hash` 是其摘要），审计与申请同事务提交。`expires_at_for` 计算到期时刻，摘要与落库必须用同一个值以避免秒级漂移。

3. **审批决策**：调用 `iims_server/dao/approvals.py` 的 `mark_executed_in_tx` 将审批行从 `pending` 改为 `executed`；`rowcount == 0` 即并发/重复/过期审批，作为幂等闸门拒绝执行。也可调用 `mark_rejected_in_tx` 标记拒绝。

4. **冻结快照采集**：调用 `iims_server/dao/deploy_assets.py` 的 `latest_successes` 获取每个应用与环境最新一次成功部署的冻结快照，作为本次部署的基线。

5. **执行前条件复核**：调用 `iims_server/dao/deploy_orders.py` 的 `claim_execution_in_tx`，复核订单须仍为 `approved`、未过期且尚无运行（不改业务态）。

6. **全局锁交接与后台运行**：`iims_server/deploy_executor.py` 获取全局部署锁，调用 `iims_server/dao/deploy_runs.py` 的 `create_in_tx` 创建运行记录，再通过 `start_running_in_tx` 将状态置为 `running`。

7. **日志落库**：执行过程中调用 `iims_server/dao/deploy_runs.py` 的 `append_logs_in_tx` 追加一批已清洗日志，返回落库后的总行数。日志上限与脱敏由 `deploy_executor.py` 的清洗逻辑控制。

8. **重启核对**：`iims_server/deploy_executor.py` 在部署完成后执行重启核对，确认服务可用。

9. **运行终态写入**：调用 `iims_server/dao/deploy_runs.py` 的 `finish_in_tx` 将运行记录标记为终态（`ok` / `fail`）。

10. **健康行登记**：`iims_server/deploy_health.py` 的 `register_after_run` 将订单目标快照去重登记为 `deploy_run_health` 的 `pending` 行（幂等，`INSERT OR IGNORE`），调用 `iims_server/dao/deploy_runs.py` 的 `register_health_rows_in_tx`，keys 为去重后的 `(类型, 键)`，返回新建行数。

11. **触发巡检**：`iims_server/deploy_health.py` 的 `trigger_inspection` 调用既有 `executor.start_run_with_status` 发起一轮巡检（`kind='http'`，一轮跑齐 HTTP/DB/主机/中间件）。

12. **健康行同步**：调用 `iims_server/dao/deploy_runs.py` 的 `apply_health_sync_in_tx` 写回同步结论，**只更新 `pending`/`unknown` 行**（已 `ok`/`fail` 的结论不再覆盖）。`note_health_rows_in_tx` 可给指定状态的健康行写中文说明（执行中断 / 巡检忙 / 发起人不可用等）。

13. **巡检结果关联**：调用 `iims_server/dao/deploy_runs.py` 的 `link_health_rows_in_tx` 把一轮巡检 id 记到本运行全部健康行（设计 §9.1）。

14. **保留清理**：`iims_server/retention.py` 按分级保留天数清理历史表。`iims_server/dao/deploy_orders.py` 的 `delete_terminal_older_than` 删除超过保留期的有效终态部署需求单，返回行数。`iims_server/dao/approvals.py` 的 `delete_terminal_older_than` 删除超过保留期的已终结审批（`executed`/`rejected`/`expired`），返回行数。

## 关键判定

- **审批幂等闸门**：`mark_executed_in_tx` 的 `rowcount == 0` 即并发/重复/过期审批，拒绝执行。
- **执行前条件复核**：`claim_execution_in_tx` 要求订单仍为 `approved`、未过期且尚无运行，不改业务态。
- **健康行幂等登记**：`register_health_rows_in_tx` 使用 `INSERT OR IGNORE`，重复调用不重复插。
- **健康行同步覆盖规则**：`apply_health_sync_in_tx` 只更新 `pending`/`unknown` 行，已 `ok`/`fail` 的结论不再覆盖。
- **RunStart.skipped 判定**：`iims_server/dao/inspection_runs.py` 的 `mark_skipped` 将行置为 `status='skipped'` 并写入 `skip_reason` 与 `finished_at`。
- **审批到期判定**：`expires_at_for` 计算申请/审批共用的到期时刻，`mark_expired_in_tx` 落库时复核到期条件，终结时间记作实际到期时刻。
- **日志脱敏**：`append_logs_in_tx` 接收的日志必须已经过清洗，`deploy_executor.py` 负责在落库前完成脱敏处理。
- **scope 防线**：所有 DAO 的查询函数把 `scope` 放在第一个位置参数且不给默认值——漏传即 `TypeError`，而不是静默返回全部数据。

## 失败与回退

- **审批并发/重复**：`mark_executed_in_tx` 的 `rowcount == 0` 作为幂等闸门，拒绝重复执行。
- **执行前复核失败**：`claim_execution_in_tx` 发现订单非 `approved`、已过期或已有运行时，拒绝启动执行。
- **健康行登记幂等**：`register_health_rows_in_tx` 使用 `INSERT OR IGNORE`，重复调用不产生副作用。
- **健康行同步不覆盖已结论行**：`apply_health_sync_in_tx` 只更新 `pending`/`unknown` 行，已 `ok`/`fail` 的结论不再覆盖，防止后续巡检结果冲销已确认的结论。
- **审批到期清理**：`mark_expired_in_tx` 在落库时复核到期条件，确保过期审批被正确终结。
- **保留期清理**：`delete_terminal_older_than`（`deploy_orders.py` 与 `approvals.py` 各有一份）仅删除已终结（`executed`/`rejected`/`expired`）的记录，返回删除行数，不影响活跃流程。
- **回滚点采集**：`iims_server/dao/deploy_assets.py` 的 `latest_successes` 获取每个应用与环境最新一次成功部署的冻结快照，作为回滚基线。
- **365 天保留清理**：`iims_server/retention.py` 按分级保留天数清理历史表，防止无限增长。`metric_timeseries` 与 `host_metrics` 保留 90 天。

## 相关文件

| 文件 | 职责 |
|---|---|
| `iims_server/deploy_workflow.py` | 部署规格冻结、审批状态及审计事务 |
| `iims_server/deploy_executor.py` | 部署执行：全局锁交接、后台运行、日志清洗与重启核对 |
| `iims_server/deploy_health.py` | 部署后健康检查：登记、触发既有巡检与结果惰性同步（设计 §4.5 / §9） |
| `iims_server/deploy_adapters.py` | 部署模板定义、实参与受控执行上下文 |
| `iims_server/dao/deploy_orders.py` | 部署需求单、冻结目标和审批条件更新 |
| `iims_server/dao/deploy_runs.py` | 部署运行、日志与健康检查台账的项目级存取 |
| `iims_server/dao/deploy_templates.py` | 部署模板的项目级存取、校验和事务审计 |
| `iims_server/dao/deploy_assets.py` | 部署台账及派生拓扑的项目级存取 |
| `iims_server/dao/approvals.py` | 审批记录（`approval_request`，迁移 0041）的读写 |
| `iims_server/dao/audit.py` | 审计日志：写操作处插一行，不记录密码/密文与任何凭据 |
| `iims_server/dao/inspection_runs.py` | 巡检执行器 DAO（`inspection_run` 表） |
| `iims_server/dao/item_results.py` | 每轮巡检的逐项结果与快照 |
| `iims_server/web/routes_deploy.py` | 项目部署管理页面 |
| `iims_server/retention.py` | 数据保留策略（B4）：按分级保留天数清理历史表 |
