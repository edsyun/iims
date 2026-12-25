# 主动告警流程

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

告警检测由 `iims_server/alert_engine.py` 在每次巡检轮次完成后触发。`iims_server/timeseries.py` 负责将巡检采集的指标写入 `metric_timeseries` 表，写入时机在 `executor._worker` 完成主机采集与告警检测之后、写报告之前。写入失败绝不拖垮巡检——调用点用 `try/except` 包住（单向降级，AGENTS.md §4 第 2 条）。

## 时序步骤

1. **指标采集与写入**：`executor._worker` 调用 `iims_server/timeseries.py` 的写入逻辑，将主机指标（`host_metrics`，scope='host'）与数据库指标（`DbCheck.prometheus_metrics`）写入 `metric_timeseries` 表。DAO 层由 `iims_server/dao/metric_timeseries.py` 提供读写入口，数据保留 90 天（由 B4 清理任务执行）。

2. **阈值获取**：`alert_engine` 调用 `iims_server/dao/alert_rules.py` 的 `get_threshold` 函数获取指定指标的阈值。该函数遵循"自定义优先，否则用默认值"策略；若项目没覆盖且默认没登记，`get_threshold_or_none` 返回 `None`。默认阈值为两级：磁盘 70/90%、CPU 70/85%、内存 80/90%、连接数 60/80%、主从延迟 60/300 秒（warning/critical）。证书剩余天数 `cert_days_left` 的 critical 档从 `iims_server.core.config.CERT_WARN_DAYS` 派生（报告黄标线与告警红线共用同一个 7）。Flink / K8s / RocketMQ 指标一律从各自判定层（`flink_verdict` / `k8s_verdict` / `rocketmq_verdict`）派生登记。

3. **阈值判定**：`alert_engine` 将采集到的指标值与 `alert_rules` 表中的 warning 档和 critical 档阈值逐一比对，判断是否触发告警。`alert_rules.py` 的 `max_threshold` 函数提供该指标允许的阈值上限（百分比指标 100，秒数指标见 `METRIC_MAX_THRESHOLDS`）。

4. **告警抑制检查**：对每个触发候选，调用 `iims_server/dao/alert_records.py` 的 `is_suppressed` 函数，检查同一 `(scope, ip, metric, level)` 组合在抑制窗口内是否已触发过。若已触发过，后续记录标记为 `suppressed=True` 并记录原因，不再重复通知。

5. **告警记录落库**：未抑制的告警通过 `alert_records.py` 的 `create_record` 函数写入 `alert_records` 表。对于 `slow_sql_count` 告警，`iims_server/dao/alert_snapshots.py` 的 `save_snapshot` 函数在告警记录**未被抑制**落库时写入当轮明细快照（`alert_slow_sql_snapshot` 表，主键即 `alert_id`，FK `ON DELETE CASCADE`）。之后同一问题的后续触发只产生 suppressed 记录，不重复写快照。

6. **通知发送**：`iims_server/notify.py` 负责轮次异常时推飞书 + 发邮件。策略为"只报忧"——`status='fail'` 的轮次才推送；"只推最新那一轮"——`_is_latest_completed` 判定，同一串连续失败里更早的轮次已被后面的取代。连续失败升级由 `_consecutive_failures` 计数。`iims_server/email_notify.py` 复用飞书通知的策略框架，增加邮件发送渠道；SMTP 密码是项目级密文（`project.smtp_password_enc`，AAD = slug），解密后只在内存里用一次，绝不进日志、审计或页面。

7. **通知结果回写**：`alert_records.py` 的 `update_notification` 函数更新通知结果；只允许作用域内的告警行被更新。

## 关键判定

**两级阈值体系**：每个指标设 warning 和 critical 两档。默认阈值（`alert_rules.py` 模块说明）：

| 指标 | warning | critical |
|---|---|---|
| 磁盘 | 70% | 90% |
| CPU | 70% | 85% |
| 内存 | 80% | 90% |
| 连接数 | 60% | 80% |
| 主从延迟 | 60 秒 | 300 秒 |

自定义规则通过 `set_rule`（UPSERT）写入 `alert_rules` 表，`get_threshold` 取阈值时自定义优先、默认兜底。`delete_rule` 删除单档自定义规则后恢复为默认阈值；`delete_metric_rules` 删除指定指标的全部自定义规则（两档一起删）。

**告警抑制**：同一 `(scope, ip, metric, level)` 组合在抑制窗口内只记录一次告警，后续触发标记为 `suppressed=True` 并记录原因。`is_suppressed` 函数执行此检查。`count_unsuppressed` 统计窗口内未抑制的告警数量（用于首页 KPI，默认排除已归档）。

**通知抑制**：`notify.py` 的"只报忧"策略——`status='fail'` 的轮次才推送，正常轮次不推；"只推最新那一轮"——`_is_latest_completed` 判定，避免重复推送。停止/跳过（用户主动、重入）也不推。

**告警恢复条件**：`alert_records.py` 的 `update_status` 和 `batch_update_status` 函数用于更新单条或批量告警状态。`list_open_across` 跨可见项目列出未处理（pending）告警，`counts_open_across` 返回 `{project_id: {critical: n, warning: n}}` 的计数。

**分级保留天数**（`iims_server/retention.py`，B4 清理任务）：

| 表 | 保留天数 | 理由 |
|---|---|---|
| `metric_timeseries` | 90 天 | 时序数据，量大，90 天满足趋势分析 |
| `host_metrics` | 90 天 | 与 `metric_timeseries` 对齐 |

`alert_slow_sql_snapshot` 表不单独登记 retention——`alert_id` 主键 + FK `ON DELETE CASCADE`，告警行被保留清理（180 天）删掉时快照随行级联消失。

## 失败与回退

- **时序写入失败**：`timeseries.py` 的写入失败绝不拖垮巡检——调用点用 `try/except` 包住，单向降级。
- **通知发送失败**：`email_notify.py` 的失败方向——发送失败绝不影响巡检本身，巡检的结论早已落库，通知只是尽力而为；原因由调用方如实记录。
- **告警规则不存在**：`get_threshold_or_none` 在"项目没覆盖且默认没登记"该档时返回 `None`，`alert_engine` 据此跳过该指标的检测，不产生告警。
- **快照不可得**：`alert_snapshots.py` 的 `get_snapshot` 取告警的明细快照，没有快照行返回 `None`（历史告警，转「不可得」文案）。
- **通知更新越权**：`alert_records.py` 的 `update_notification` 只允许作用域内的告警行被更新。

## 相关文件

| 文件 | 职责 |
|---|---|
| `iims_server/timeseries.py` | 时序数据写入，写入时机在 `executor._worker` 完成采集与告警检测之后 |
| `iims_server/alert_engine.py` | 告警检测引擎，检查主机指标与数据库指标是否超阈值，生成 `alert_records` |
| `iims_server/dao/alert_rules.py` | 告警规则 DAO，`alert_rules` 表读写，默认阈值与自定义阈值的 UPSERT |
| `iims_server/dao/alert_records.py` | 告警记录 DAO，`alert_records` 表读写，告警抑制与审计追溯 |
| `iims_server/dao/alert_snapshots.py` | 告警快照 DAO，`alert_slow_sql_snapshot` 表，只在未抑制落库时写一行 |
| `iims_server/dao/metric_timeseries.py` | 时序指标 DAO，`metric_timeseries` 表读写，保留 90 天 |
| `iims_server/notify.py` | 巡检通知，飞书 + 邮件，只报忧 + 只推最新一轮 + 连续失败升级 |
| `iims_server/email_notify.py` | SMTP 邮件通知模块，复用飞书通知的策略框架 |
| `iims_server/retention.py` | 数据保留策略（B4），按分级保留天数清理历史表 |
