# 巡检执行流程

> 代码参考文档 · 依据 `core` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

- **手动触发**：通过 `iims_server/web/routes_inspection.py` 路由发起，调用 `executor.get_run(run_id, scope)` 获取巡检行后执行。
- **定时触发**：由 `iims_server/scheduler.py` 调度器驱动，基于每分钟 tick 与数据库驱动的到期判断（`due_projects` / `next_run_at`）执行主机 OS 指标采集。
- **并发/超时边界**：HTTP 目标巡检默认并发 8，数据库巡检默认并发 4；DB 巡检不分批、批间不休眠。

## 时序步骤

1. **启动巡检**：调用方（路由或调度器）发起请求，`iims_server/executor.py` 的 `start_run` 或 `request_stop` 进入同步路径，使用形参 `conn`（每请求连接）。
2. **并发执行**：`iims_server/core/inspection_runner.py` 的 `run_concurrent_inspection` 过滤 `enabled` 项，分批提交至 `ThreadPoolExecutor`。
3. **单项判定**：
   - HTTP 目标：`iims_server/core/engine.py` 的 `run_inspection` 调用 `iims_server/core/checkers.py` 中的 `check_target`（内部可能涉及 `resolve_dns`、`https_probe` 等）。
   - 数据库实例：`iims_server/core/db_engine.py` 的 `run_db_inspection` 调用 `check_db_instance`（内部可能涉及 `_connectivity_mysql`、`_collect_mysql_connections` 等）。
4. **结果汇总**：`run_concurrent_inspection` 接收协作式停止与进度回调，按原始顺序汇总结果。
5. **落库与持久化**：
   - 单项结果写入 `iims_server/dao/item_results.py` 管理的 `item_result` 表，确保 `GET /runs/{id}/report` 可从 DB 重建且不可变。
   - 巡检轮次状态写入 `iims_server/dao/inspection_runs.py` 管理的 `inspection_run` 表（通过 `create` / `update_progress` 等函数）。
   - 数据库指标快照通过 `iims_server/core/db_metrics_history.py` 的 `append_snapshot` 追加至 JSONL 文件。
6. **报告生成**：`iims_server/core/report.py` 渲染自包含 HTML 报告，通过 `report_filename` 生成文件名（格式 `<项目名>_<YYYY-MM-DD>.html` 或 `<YYYY-MM-DD>.html`）并落盘。
7. **分享通知**：若配置了飞书 Webhook，`iims_server/core/share.py` 的 `build_share_text` 生成摘要，并通过 `send_feishu_webhook` 发送。

## 关键判定

- **结果结构**：巡检结果封装在 `iims_server/core/models.py` 的 `InspectionReport`（HTTP）或 `DbInspectionReport`（数据库）中，单项结果对应 `TargetCheck` 或 `DbCheck`。
- **判定逻辑**：
  - HTTP：`iims_server/core/checkers.py` 的 `check_target` 给出判定。
  - 数据库：`iims_server/core/db_engine.py` 的 `check_db_instance` 给出判定；容量结论由 `iims_server/core/host_thresholds.py` 的 `host_verdict`（基于 `metric_level`）判定。
  - 慢 SQL：`iims_server/core/slow_sql_thresholds.py` 的 `slow_query_tier` 提供分档；`iims_server/core/slow_sql_attribution.py` 的 `attribute_entry` 提供归因标签。
- **状态过滤**：`inspection_run` 表的读写函数区分 scope（读函数接 scope，写函数不接），确保越权访问返回 404。

## 失败与回退

- **配置损坏**：`iims_server/core/config.py` 的 `backup_corrupt_file` 将损坏 JSON 改名为 `<原文件名>.corrupt-<时间戳>.json`，随后静默回退。
- **驱动缺失**：数据库驱动未安装时抛出 `DbDriverMissingError`，由 `check_db_instance` 兜底转为中文 `fail`。
- **解密失败**：`iims_server/core/secrets.py` 的 `decrypt` 失败一律转为 `DecryptError`；配置包解密错或篡改抛 `BundleDecryptError`。
- **数据重建**：若报告文件被覆盖（同一天跑两轮），通过 `item_result` 表从 DB 重建报告，保证“那一轮的报告”不可变。
- **调度回退**：`iims_server/scheduler.py` 采用“每分钟 tick + 到期判断”，避免 cron job 重排 bug；晚起任务在窗口外则不补跑。

## 相关文件

- `iims_server/core/inspection_runner.py`：并发巡检公共编排框架。
- `iims_server/core/engine.py`：HTTP 目标巡检引擎。
- `iims_server/core/db_engine.py`：数据库巡检引擎。
- `iims_server/core/checkers.py`：HTTP 检查器（DNS/HTTPS/证书）。
- `iims_server/core/db_checkers.py`：数据库检查器（MySQL/Redis 连通性与采集）。
- `iims_server/core/models.py`：数据模型（`Target`, `InspectionReport`, `TargetCheck`）。
- `iims_server/core/db_models.py`：数据库数据模型（`DbInstance`, `DbInspectionReport`, `DbCheck`）。
- `iims_server/core/report.py`：巡检报告渲染与落盘。
- `iims_server/core/share.py`：报告分享（飞书 Webhook）。
- `iims_server/core/host_thresholds.py`：主机容量阈值与结论口径。
- `iims_server/core/slow_sql_thresholds.py`：慢 SQL 展示分档。
- `iims_server/core/slow_sql_attribution.py`：慢 SQL 规则化归因。
- `iims_server/executor.py`：巡检执行器（S3）。
- `iims_server/scheduler.py`：S4 调度器。
- `iims_server/web/routes_inspection.py`：巡检轮次路由。
- `iims_server/dao/inspection_runs.py`：`inspection_run` 表 DAO。
- `iims_server/dao/item_results.py`：`item_result` 表 DAO。
- `iims_server/core/config.py`：配置与持久化助手。
- `iims_server/core/db_metrics_history.py`：数据库指标快照（JSONL）。
- `iims_server/core/secrets.py`：敏感字段静态加密。
- `iims_server/core/project_bundle.py`：项目配置包处理。
