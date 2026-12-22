# 主动告警流程

> 代码参考文档 · 依据 `dao` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

巡检执行器 `executor._worker` 完成主机采集与告警检测后，调用 `iims_server/timeseries.py` 将指标写入 `metric_timeseries` 表。写入时机位于告警检测之后、生成报告之前。

## 时序步骤

1. **指标写入**：`timeseries.py` 调用 `iims_server/dao/metric_timeseries.py` 的 `create_records`，将主机（scope='host'）的 `summary` 数据批量写入 `metric_timeseries` 表。
2. **阈值判定**：告警检测引擎 `iims_server/alert_engine.py` 读取 `host_metrics` 摘要与数据库指标，调用 `iims_server/dao/alert_rules.py` 的 `get_threshold` 获取自定义或默认阈值（如磁盘 70/90%、CPU 70/85%）。
3. **告警生成与抑制**：引擎调用 `iims_server/dao/alert_records.py` 的 `create_record`。若同一 `(scope, ip, metric, level)` 组合在抑制窗口内已存在，则调用 `is_suppressed` 标记为 `suppressed=True`。
4. **快照写入**：对于未被抑制的 `slow_sql_count` 告警，调用 `iims_server/dao/alert_snapshots.py` 的 `save_snapshot`，将当轮 `check.slow_queries` 的 JSON 序列化写入 `alert_slow_sql_snapshot` 表。
5. **通知触发**：若告警未被抑制，调用 `iims_server/email_notify.py` 或 `iims_server/notify.py`。飞书通知由 `notify.py` 处理，仅推送 `status='fail'` 的最新轮次；邮件由 `email_notify.py` 发送，解密项目级密文 `project.smtp_password_enc` 后发送。

## 关键判定

- **两级阈值**：通过 `iims_server/dao/alert_rules.py` 的 `get_threshold` 获取，优先使用项目自定义规则，否则回退至默认阈值（如磁盘 70/90%、CPU 70/85%）。证书剩余天数 `cert_days_left` 的 critical 档从 `iims_server.core.config.CERT_WARN_DAYS` 派生。
- **通知抑制**：`iims_server/dao/alert_records.py` 的 `is_suppressed` 检查同一 `(scope, ip, metric, level)` 组合在时间窗口内是否已触发。`iims_server/notify.py` 通过 `_is_latest_completed` 确保同一连续失败串中只推送最新一轮。
- **分级保留天数**：`iims_server/retention.py` 定义 `metric_timeseries` 和 `host_metrics` 保留 90 天，由 B4 清理任务执行 `iims_server/dao/metric_timeseries.py` 的 `cleanup_old_data`。告警记录保留 180 天，`alert_slow_sql_snapshot` 随 `alert_records` 级联删除。
- **告警恢复条件**：当指标值回落至阈值以下，且新的巡检轮次未触发告警抑制时，后续轮次不会产生 `alert_records` 新行，视为恢复。

## 失败与回退

- **时序写入失败**：`iims_server/timeseries.py` 使用 `try/except` 包裹写入调用，失败不拖垮巡检流程（单向降级）。
- **通知失败**：`iims_server/email_notify.py` 发送失败不影响巡检结论落库，仅由调用方记录原因。
- **快照缺失**：`iims_server/dao/alert_snapshots.py` 的 `get_snapshot` 在无快照行时返回 `None`，前端展示“不可得”文案。

## 相关文件

- `iims_server/timeseries.py`
- `iims_server/alert_engine.py`
- `iims_server/dao/metric_timeseries.py`
- `iims_server/dao/alert_rules.py`
- `iims_server/dao/alert_records.py`
- `iims_server/dao/alert_snapshots.py`
- `iims_server/email_notify.py`
- `iims_server/notify.py`
- `iims_server/retention.py`
