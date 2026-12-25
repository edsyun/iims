# 部署执行流程

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

部署需求单由 `iims_server/web/routes_deploy.py` 路由层接收提交，经 `iims_server/dao/deploy_orders.py` 的 `create_in_tx` 写入 `deploy_order` 表并冻结目标快照（`list_targets` / `list_resources` 读取冻结的资源清单，涵盖线下 VM 与线上云资源两类，seq 有序）。审批通过后，`iims_server/deploy_executor.py` 获取全局部署锁并启动后台运行，进入执行阶段。

## 时序步骤

1. **需求单创建与冻结快照**
   路由层调用 `deploy_orders.create_in_tx` 在单事务内写入需求单行，同时通过 `deploy_orders.create_in_tx` 冻结目标资源快照。冻结后的快照由 `deploy_orders.list_targets` 与 `deploy_orders.list_resources` 读取，确保审批与执行看到的是同一份参数。

2. **审批状态流转**
   审批记录写入 `approval_request` 表，由 `iims_server/dao/approvals.py` 的 `create_in_tx` 在调用方事务中写入 pending 申请。审批人操作后，`approvals.mark_executed_in_tx` 执行 pending → executed 的条件 UPDATE（`rowcount == 0` 即并发/重复/过期审批，充当幂等闸门）。拒绝走 `approvals.mark_rejected_in_tx`，过期走 `approvals.mark_expired_in_tx`（落库时复核到期条件，终结时间记作实际到期时刻）。`approvals.expires_at_for` 保证申请与审批共用同一到期时刻，避免秒级漂移。

3. **全局部署锁交接**
   `iims_server/deploy_executor.py` 在启动执行前获取全局部署锁，确保同一时刻只有一个部署运行在执行。锁的交接在 `deploy_executor.py` 内部完成，后台运行期间持有锁，终态后释放。

4. **执行前条件复核**
   `deploy_orders.claim_execution_in_tx` 在启动前做条件复核：订单须仍为 approved、未过期且尚无运行（不改业务态）。复核通过后，`deploy_runs.create_in_tx` 创建运行行，`deploy_runs.start_running_in_tx` 将状态置为 running。

5. **日志落库与脱敏**
   执行过程中，`deploy_runs.append_logs_in_tx` 追加一批已清洗日志并返回落库后的总行数。日志在写入前经过清洗（脱敏），`deploy_runs.count_logs` 与 `deploy_runs.list_logs` / `deploy_runs.list_logs_after` 提供分页读取。

6. **健康检查登记**
   部署运行进入终态后，`iims_server/deploy_health.py` 的 `register_after_run` 将订单目标快照去重登记为 `deploy_run_health` 的 pending 行（幂等，`INSERT OR IGNORE`，重复调用不重复插）。底层由 `deploy_runs.register_health_rows_in_tx` 执行，keys 为去重后的 `(类型, 键)` 集合，返回新建行数。

7. **触发既有巡检**
   `deploy_health.trigger_inspection` 调用既有 `executor.start_run_with_status`（`kind='http'` 与一键巡检同口径——一轮跑齐 HTTP/DB/主机/中间件），不新建执行器。触发成功后，`deploy_runs.link_health_rows_in_tx` 把本轮巡检 id 记到本运行全部健康行（设计 §9.1）。

8. **健康结论惰性同步**
   `deploy_runs.apply_health_sync_in_tx` 写回同步结论，**只更新 pending/unknown 行**（已 ok/fail 的结论不再覆盖）。`deploy_runs.note_health_rows_in_tx` 给指定状态的健康行写中文说明（执行中断 / 巡检忙 / 发起人不可用等）。

9. **RunStart.skipped 判定**
   `iims_server/dao/inspection_runs.py` 的 `mark_skipped` 将行 UPDATE 为 `status='skipped'` 并写入 `skip_reason` 与 `finished_at`。`consecutive_failures` 按轮次 ID 回数失败，正常、停止和跳过打断连续计数。

10. **重启核对**
    `deploy_executor.py` 在部署完成后执行重启核对，确认服务进程已按预期启动。核对逻辑在 `deploy_executor.py` 内部完成。

11. **回滚点采集**
    `iims_server/dao/deploy_assets.py` 的 `latest_successes` 获取每个应用与环境最新一次成功部署的冻结快照，作为回滚点。回滚时以此快照为基准恢复。

12. **终态审计**
    所有写操作通过 `iims_server/dao/audit.py` 的 `record_in_tx` 在调用方已打开的事务里写一条审计。`detail` 里绝不能放密码/密文（规格 §12 第 2 条）。`action_label` 对未知码原样返回，新增审计调用不会把页面打崩。

13. **保留清理**
    `iims_server/retention.py` 按分级保留天数清理历史表：`metric_timeseries` 与 `host_metrics` 保留 90 天。审批记录由 `approvals.delete_terminal_older_than` 删除超过保留期的已终结审批（executed/rejected/expired），返回行数。部署需求单由 `deploy_orders.delete_terminal_older_than` 删除超过保留期的有效终态部署需求单（设计 §7.4），返回行数。

## 关键判定

- **条件 UPDATE 状态机**：审批执行通过 `approvals.mark_executed_in_tx` 的条件 UPDATE 实现幂等闸门——`rowcount == 0` 即拒绝（并发/重复/过期）。`deploy_orders.claim_execution_in_tx` 在启动前复核订单须仍为 approved、未过期且尚无运行，不改业务态。
- **健康行幂等登记**：`register_health_rows_in_tx` 使用 `INSERT OR IGNORE`，keys 为去重后的 `(类型, 键)` 集合，重复调用不重复插。
- **健康结论覆盖规则**：`apply_health_sync_in_tx` 只更新 pending/unknown 行，已 ok/fail 的结论不再覆盖。
- **日志上限**：`append_logs_in_tx` 返回落库后的总行数，调用方据此判断是否达到上限。
- **scope 防线**：所有 DAO 的 scope 参数放在第一个位置参数且无默认值——漏传即 `TypeError`，而不是静默返回全部数据。`tests/test_server_memberships.py` 的元用例遍历整个 `dao/` 钉住此约定。
- **审批到期时刻**：`approvals.expires_at_for` 保证申请与审批共用同一到期时刻，避免秒级漂移。
- **告警抑制**：`alert_records.is_suppressed` 检查同一 (scope, ip, metric, level) 组合在抑制窗口内是否已触发过，后续触发标记为 suppressed=True。

## 失败与回退

- **审批并发/重复**：`mark_executed_in_tx` 的 `rowcount == 0` 即拒绝，充当幂等闸门，不会出现重复执行。
- **健康行登记幂等**：`INSERT OR IGNORE` 保证重复调用不重复插，已 ok/fail 的结论不再被覆盖。
- **执行前条件复核失败**：`claim_execution_in_tx` 发现订单非 approved、已过期或已有运行时，拒绝启动，不改业务态。
- **回滚**：`deploy_assets.latest_successes` 提供每个应用与环境最新一次成功部署的冻结快照，回滚以此快照为基准恢复。
- **审批过期**：`mark_expired_in_tx` 落库时复核到期条件，终结时间记作实际到期时刻，确保过期审批被正确终结。
- **审计未知码**：`action_label` 对未知码原样返回，新增审计调用不会把页面打崩。
- **DAO 层 scope 漏传**：scope 作为第一个位置参数且无默认值，漏传即 `TypeError`，在运行时立即暴露而非静默返回全部数据。
- **保留清理**：`retention.py` 按分级保留天数清理历史表，`approvals.delete_terminal_older_than` 与 `deploy_orders.delete_terminal_older_than` 分别清理超过保留期的已终结审批与终态部署需求单，防止无限增长。

## 相关文件

| 文件 | 职责 |
|---|---|
| `iims_server/web/routes_deploy.py` | 项目部署管理页面路由入口 |
| `iims_server/deploy_workflow.py` | 部署规格冻结、审批状态及审计事务 |
| `iims_server/deploy_executor.py` | 全局锁交接、后台运行、日志清洗与重启核对 |
| `iims_server/deploy_health.py` | 健康检查登记、触发既有巡检与结果惰性同步 |
| `iims_server/deploy_adapters.py` | 部署模板定义、实参与受控执行上下文 |
| `iims_server/dao/deploy_orders.py` | 部署需求单、冻结目标和审批条件更新 |
| `iims_server/dao/deploy_runs.py` | 部署运行、日志与健康检查台账的项目级存取 |
| `iims_server/dao/deploy_templates.py` | 部署模板的项目级存取、校验和事务审计 |
| `iims_server/dao/deploy_assets.py` | 部署台账及派生拓扑的项目级存取；`latest_successes` 提供回滚点 |
| `iims_server/dao/approvals.py` | 审批记录读写（`approval_request` 表，迁移 0041） |
| `iims_server/dao/audit.py` | 审计日志写入（写操作处插一行，不记录密码/密文/凭据） |
| `iims_server/dao/inspection_runs.py` | 巡检轮次 DAO（`mark_skipped` / `consecutive_failures` 等） |
| `iims_server/dao/alert_records.py` | 告警记录 DAO（告警抑制与审计追溯） |
| `iims_server/retention.py` | 数据保留策略（B4）：按分级保留天数清理历史表 |
