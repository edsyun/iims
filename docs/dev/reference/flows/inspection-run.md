# 巡检执行流程

> 代码参考文档 · 依据 `core` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 触发入口

巡检轮次有两种触发方式：

1. **手动触发**：通过 `iims_server/web/routes_inspection.py` 中的路由发起，调用 `iims_server/executor.py` 的 `start_run` 启动一轮巡检。路由层先通过 `executor.get_run(run_id, scope)` 做 DAO 行级过滤（越权/不存在 → 404），再用 `row["project_slug"]` 判项目能力——"先查行、后判能力"。
2. **定时触发**：由 `iims_server/scheduler.py` 驱动，采用"一个每分钟 tick + 数据库驱动到期判断"模型。纯函数 `due_projects` / `next_run_at` 负责到期判定，不碰库、不碰时钟。窗口基于今天的 `fire_at`，晚起必然在窗口外，因此"不补跑"在结构上成立。

## 时序步骤

1. **触发信号到达执行器**：路由层或调度器调用 `iims_server/executor.py` 的 `start_run`，传入 `conn`（路由注入的每请求连接）。执行器全局并发 1，重入跳过（同一时刻只允许一轮运行）。
2. **加载巡检目标**：`iims_server/core/config.py` 的 `load_targets` 从 `targets.json` 读取目标列表，返回 `(targets, recovered_from_corruption)`。损坏文件由 `backup_corrupt_file` 改名备份（`<原文件名>.corrupt-<时间戳>.json`），然后静默回退为空列表。数据库实例同理，由 `iims_server/core/db_config.py` 的 `load_instances` 从 `db_instances.json` 读取。
3. **进入公共编排框架**：`iims_server/core/inspection_runner.py` 的 `run_concurrent_inspection` 接收目标列表，执行"过滤 enabled → 分批提交 `ThreadPoolExecutor` → 协作式停止 → 进度回调 → 结果按原始顺序汇总"。HTTP 目标默认并发 8，数据库实例默认并发 4（`iims_server/core/db_engine.py` 的 `run_db_inspection`）。
4. **HTTP 目标巡检**：`iims_server/core/engine.py` 的 `run_inspection` 对每个 enabled 目标调用 `iims_server/core/checkers.py` 的 `check_target`，该函数依次执行：
   - `resolve_dns`：解析主机名的 IPv4/IPv6 地址列表。
   - `fetch_certificate`：建立 TLS 连接并取回服务端证书。
   - `https_probe`：发起 HTTPS GET 探测，返回 `(状态码, 耗时毫秒)`。
   - 综合以上结果给出单项判定，产出 `TargetCheck` 结构（`iims_server/core/models.py`）。
5. **数据库实例巡检**：`iims_server/core/db_engine.py` 的 `run_db_inspection` 对每个 enabled 实例调用 `iims_server/core/db_checkers.py` 的 `check_db_instance`，该函数按类型直连数据库（MySQL/Doris 走 `open_mysql_connection`，Redis 走 `_open_redis`），采集可用性、连接数使用率、缓冲池占用率、主从复制状态、慢 SQL 等指标，产出 `DbCheck` 结构（`iims_server/core/db_models.py`）。驱动（PyMySQL / redis）采用延迟导入，未安装时抛 `DbDriverMissingError`，由 `check_db_instance` 兜底转为中文 `fail`。
6. **结果汇总**：`run_concurrent_inspection` 将各线程返回的单项结果按原始目标顺序汇总，分别产出 `InspectionReport`（HTTP 目标，`iims_server/core/models.py`）或 `DbInspectionReport`（数据库实例，`iims_server/core/db_models.py`）。
7. **逐项结果落库**：`iims_server/dao/item_results.py` 将每个检查项的结果写入 `item_result` 表。这张表的存在使得 `GET /runs/{id}/report` 可以"从 DB 重建"后渲染，保证报告不可变——避免同一天跑两轮时 `report_path` 指向被覆盖后的内容。
8. **轮次状态更新**：`iims_server/dao/inspection_runs.py` 通过 `update_progress` 更新 `inspection_run` 表中的进度与状态。写函数不接 `scope`（调用方是执行器或调度器，已经内部许可）。
9. **报告渲染**：`iims_server/core/report.py` 读取落库的逐项结果，渲染自包含 HTML 报告，文件名由 `report_filename` 生成（`<项目名>_<YYYY-MM-DD>.html`），落盘到 `reports_dir`。
10. **异步路径的线程模型**：worker 线程自己开一条连接（`db.connect(paths.db_file())`），`finally` 里关闭。不复用请求连接，因为 `sqlite3.connect()` 的 `check_same_thread` 限制。

## 关键判定

- **目标启用过滤**：`run_concurrent_inspection` 只处理 `enabled` 状态的目标，未启用的直接跳过。
- **单项判定**：HTTP 目标由 `check_target` 综合 DNS 解析结果、TLS 证书有效期（`parse_cert_not_after` 返回剩余天数）、HTTPS 探测状态码与耗时给出结论。数据库目标由 `check_db_instance` 按采集到的指标给出结论。
- **数据库驱动缺失**：`DbDriverMissingError` 被 `check_db_instance` 捕获后转为中文 `fail`，不向上抛异常。
- **配置损坏回退**：`read_json_list_with_status` 读取 JSON 数组文件时，若文件损坏，`backup_corrupt_file` 将其改名为 `<原文件名>.corrupt-<时间戳>.json`，返回空列表并标记 `recovered_from_corruption`。
- **指标值 0 与不可得的区分**：`iims_server/core/slow_sql_format.py` 中 `format_millis` / `format_rows` / `format_count` 统一约定"0 一律展示为 `-`"，避免把"采不到"误读成"耗时为 0 / 没返回数据"。`_number` 函数收敛指标值时，`bool` 显式排除（它是 `int` 子类），`None` / 空串 → `None`（拿不到 ≠ 0）。
- **慢 SQL 分档**：`iims_server/core/slow_sql_thresholds.py` 的 `slow_query_tier` 按最慢耗时给出展示分档，是全站唯一来源。
- **慢 SQL 归因**：`iims_server/core/slow_sql_attribution.py` 的 `attribute_entry` 基于 SQL 模板文本 + 采集信号打标签，无证据时返回 `[LABEL_UNKNOWN]`。
- **报告不可变**：`item_result` 表保证"那一轮的报告"不可变，通知说"异常 2 项"、点开却是"正常"的覆盖问题由此消除。

### SSH 采集前确认主机身份

手动采集与定时采集共用 `dispatch_collection` 入口，该函数按资产记录的 `collection_method` 将主机分流至 SSH 或 Agent 路径，SSH 路径最终调用 `collect_hosts`。`collect_hosts` 在发起任何网络请求之前，先通过 `host_dao.list_assets` 获取资产列表并过滤停用主机，再逐台调用 `load_credentials` 解析凭据；若任一启用主机的凭据不可用则抛出 `CredentialUnavailable`，确保不会出现"前一半连上了、后一半因缺凭据失败"的半截状态。

Paramiko 的指纹校验发生在用户认证以前。`collect_hosts` 构造 `verify_host_key` 回调并注入 `collector_kwargs`，`ssh_collector` 中的 `_HostKeyPolicy` 在 `missing_host_key` 回调里调用该函数，在 `client.connect` 握手阶段完成校验，然后才进入用户认证。首次遇到未知指纹时，回调通过 `host_keys_dao.replace` 将指纹写入数据库（`expected_revision=0`）；若并发首次登记由另一连接先写入，则重新读取已落库的指纹并比对。

采集结果仅保存成功指标：`collect_hosts` 遍历每台主机的 `MetricResult` 列表，过滤掉 `error is not None` 的条目后，将剩余 `(metric, value, text_value)` 三元组经 `host_dao.insert_metrics` 写入 `host_metrics` 表。指纹校验失败时抛出 `SecurityError` 并停止连接，该主机不会产出任何指标记录。

## 失败与回退

- **配置 JSON 损坏**：`iims_server/core/config.py` 的 `backup_corrupt_file` 将损坏文件改名备份，`_parse_items` 丢弃解析失败（返回 `None`）的项，整体静默回退为空列表，不中断巡检流程。
- **数据库驱动未安装**：`iims_server/core/db_checkers.py` 的 `check_db_instance` 捕获 `DbDriverMissingError`，兜底转为中文 `fail` 结论，不抛异常到编排层。
- **Redis 版本号获取失败**：`_connectivity_redis` 中版本号 best-effort，拿不到不影响连通性结论。
- **配置写入**：`write_json_atomic` 以 UTF-8、缩进 2 原子写入（临时文件 + `os.replace`），避免写入中途断电导致文件损坏。
- **敏感字段加密**：`iims_server/core/secrets.py` 的 `encrypt` / `decrypt` 基于 Fernet 对称加密，AAD 绑定 `<记录id>:<项目id>` 防止跨记录挪用。`_remove_quietly` 清理临时文件时，清理失败不盖掉真正的异常。
- **执行器重入**：`iims_server/executor.py` 全局并发 1，重入跳过——同一时刻只允许一轮运行，不会并发写同一份报告文件。
- **协作式停止**：`request_stop` 通过 `iims_server/dao/inspection_runs.py` 写入停止信号，编排框架在批次间检查信号后终止，已采集的结果仍按原始顺序汇总落库。
- **报告分享失败**：`iims_server/core/share.py` 的 `send_feishu_webhook` / `send_feishu_card` 失败时抛 `ShareError`，由调用方处理，不影响已落盘的报告文件。

## 相关文件

| 文件 | 职责 |
|---|---|
| `iims_server/web/routes_inspection.py` | 巡检轮次路由：启动 / 停止 / 详情 / 状态轮询 / 报告下载 |
| `iims_server/executor.py` | 巡检执行器：全局并发 1，重入跳过，线程模型（同步路径走形参 `conn`，异步路径 worker 自己开连接） |
| `iims_server/scheduler.py` | 调度器：每分钟 tick + 数据库驱动到期判断，纯函数 `due_projects` / `next_run_at` |
| `iims_server/core/inspection_runner.py` | 公共编排框架：过滤 enabled → 分批提交 `ThreadPoolExecutor` → 协作式停止 → 进度回调 → 结果按原始顺序汇总 |
| `iims_server/core/engine.py` | HTTP 目标巡检引擎，`run_inspection` 并发巡检全部 enabled 目标 |
| `iims_server/core/db_engine.py` | 数据库巡检引擎，`run_db_inspection` 并发巡检全部 enabled 实例，默认并发 4 |
| `iims_server/core/checkers.py` | 检查器：DNS 解析、HTTP 探测、证书获取与单项判定 |
| `iims_server/core/db_checkers.py` | 数据库检查器：按类型直连数据库，采集可用性与基础容量指标 |
| `iims_server/core/models.py` | 数据模型：`Target`、`TargetCheck`、`InspectionReport`、`HostAsset` |
| `iims_server/core/db_models.py` | 数据库巡检数据模型：`DbInstance`、`DbCheck`、`DbInspectionReport`、`SlowSqlEntry`、`TableStatEntry` |
| `iims_server/core/config.py` | 配置与持久化：路径常量、JSON 存取助手、目标与分享配置读写 |
| `iims_server/core/db_config.py` | 数据库巡检配置持久化：`db_instances.json` 的 JSON 存取 |
| `iims_server/core/report.py` | 巡检报告渲染与落盘（唯一报告格式 HTML） |
| `iims_server/core/share.py` | 报告分享：从 HTML 报告生成摘要文案，通过飞书 Webhook 发送 |
| `iims_server/dao/inspection_runs.py` | `inspection_run` 表 DAO：`create` / `update_progress` / `request_stop` / `mark_orphan_fail` 等 |
| `iims_server/dao/item_results.py` | `item_result` 表 DAO：每轮巡检的逐项结果与快照，保证报告不可变 |
| `iims_server/core/secrets.py` | 敏感字段静态加密：数据库密码、飞书 webhook 等 |
| `iims_server/core/host_thresholds.py` | 主机容量阈值与结论口径（全站唯一来源） |
| `iims_server/core/slow_sql_thresholds.py` | 慢 SQL 展示分档（全站唯一来源） |
| `iims_server/core/slow_sql_attribution.py` | 慢 SQL 规则化归因（纯函数） |
| `iims_server/core/slow_sql_format.py` | 慢 SQL 展示格式化：0 一律展示为 `-` |
| `iims_server/core/slow_sql_view.py` | 慢 SQL 展示模型：日报 HTML 与 Web 页唯一共享的装配层 |
| `iims_server/core/db_metrics_history.py` | 数据库指标快照（JSONL）：跨轮差分所需的上一轮基线读写 |
| `iims_server/core/projects.py` | 项目管理：`projects.json` 注册表 + 每个项目独立的配置与报告目录 |
| `iims_server/core/project_bundle.py` | 项目配置包：导出/导入单文件 |
| `iims_server/core/host_overview.py` | 主机资源监控一览表的行装配 |
| `iims_server/core/log_view.py` | 日志监控的展示模型装配 |
| `iims_server/core/ngx_lite.py` | OpenResty 入口日志 lite 看板取数的纯函数层 |
| `iims_server/core/storage.py` | 数据存储目录设置 |
