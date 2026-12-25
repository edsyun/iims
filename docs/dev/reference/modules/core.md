# core — 巡检内核层

> 代码参考文档 · 依据 `core` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen4-35B-A3B-4bit` 撰写（2026-12-25）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/core` 是巡检系统的核心层，承担以下职责：

- **巡检引擎**：并发巡检 HTTP 目标（`engine.py`）与数据库实例（`db_engine.py`），公共编排流程收敛在 `inspection_runner.py`。
- **检查器**：DNS 解析、HTTP 探测、证书获取（`checkers.py`）；数据库可用性、容量、慢 SQL、主从复制等指标采集（`db_checkers.py`）。
- **数据模型**：`Target`、`TargetCheck`、`InspectionReport`、`DbInstance`、`DbCheck`、`DbInspectionReport` 等 dataclass（`models.py`、`db_models.py`）。
- **配置持久化**：目标列表、数据库实例、分享配置、项目注册表的 JSON 读写，统一使用原子写 + 损坏备份 + 静默回退策略（`config.py`、`db_config.py`、`projects.py`）。
- **报告渲染**：自包含 HTML 巡检报告的生成与落盘（`report.py`，2594 行）。
- **展示装配**：主机资源监控一览表行装配（`host_overview.py`）、日志监控模型装配（`log_view.py`）、慢 SQL 展示模型装配（`slow_sql_view.py`、`slow_sql_format.py`、`slow_sql_thresholds.py`、`slow_sql_attribution.py`、`slow_audit_view.py`）、表空间统计格式化（`table_stats_format.py`）、趋势图 SVG 渲染（`trend_chart.py`）。
- **安全**：敏感字段静态加密（`secrets.py`，AES-GCM + scrypt 密钥派生）；登录密码（`auth.py`，PBKDF2-HMAC-SHA256，2.0.0 起仅作历史兼容保留）。
- **分享**：从 HTML 报告生成摘要文案并通过飞书 Webhook 发送（`share.py`）。
- **项目配置包**：导出/导入加密的单文件配置包（`project_bundle.py`，929 行）。
- **存储目录设置**：首次启动的存储布局选择与持久化（`storage.py`）。
- **阈值与结论口径**：主机容量阈值（`host_thresholds.py`）与慢 SQL 展示分档（`slow_sql_thresholds.py`）的全站唯一来源。

## 关键文件（机械抽取）

`iims_server/core` 共 29 个文件、12320 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/core/__init__.py` | 74 | IIMS.core —— 巡检核心层。  |
| `iims_server/core/auth.py` | 211 | 登录密码：桌面端的使用门槛（v0.3）。  |
| `iims_server/core/checkers.py` | 370 | 检查器：DNS 解析、HTTP 探测、证书获取与单项判定。  |
| `iims_server/core/config.py` | 458 | 配置与持久化：路径常量、通用 JSON 存取助手、目标与分享配置读写。  |
| `iims_server/core/db_checkers.py` | 2130 | 数据库检查器：按类型直连数据库，采集可用性与基础容量指标。  |
| `iims_server/core/db_config.py` | 101 | 数据库巡检配置持久化：db_instances.json 的 JSON 存取。  |
| `iims_server/core/db_engine.py` | 75 | 数据库巡检引擎：并发巡检多个实例并汇总为 DbInspectionReport。  |
| `iims_server/core/db_metrics_history.py` | 92 | 数据库指标快照（JSONL）：跨轮差分所需的「上一轮基线」读写。  |
| `iims_server/core/db_models.py` | 297 | 数据库巡检数据模型：实例、单项结果与整体报告的数据结构（dataclass）。  |
| `iims_server/core/engine.py` | 60 | 巡检引擎：并发巡检多个目标并汇总为 InspectionReport。  |
| `iims_server/core/host_overview.py` | 296 | 主机资源监控一览表（8 列宽表）的**行装配**：巡检报告与 Web 监控页共用一份实现。  |
| `iims_server/core/host_thresholds.py` | 270 | 主机容量阈值与结论口径：**全站唯一来源**。  |
| `iims_server/core/inspection_runner.py` | 124 | 并发巡检的公共编排框架（HTTP 目标与数据库巡检共用）。  |
| `iims_server/core/log_view.py` | 771 | 日志监控的**展示模型装配**（纯函数，无 IO、不 import 服务端）。  |
| `iims_server/core/models.py` | 261 | 数据模型层：巡检目标、单项结果与整体报告的数据结构（dataclass）。  |
| `iims_server/core/ngx_lite.py` | 280 | OpenResty 入口日志（edge_json）lite 看板取数的**纯函数层**（零 I/O）。  |
| `iims_server/core/project_bundle.py` | 929 | 项目配置包：把「项目信息 + 检查信息」封装成可一键导出/导入的单文件（v1.0）。  |
| `iims_server/core/projects.py` | 646 | 项目管理：projects.json 注册表 + 每个项目独立的配置与报告目录（v0.3）。  |
| `iims_server/core/report.py` | 2594 | 巡检报告：渲染与落盘自包含的 HTML 报告（唯一报告格式）。 |
| `iims_server/core/secrets.py` | 357 | 敏感字段静态加密（服务端）：数据库密码、飞书 webhook 等。  |
| `iims_server/core/share.py` | 283 | 报告分享：从 HTML 报告生成摘要文案，并通过飞书自定义机器人 Webhook 发送。  |
| `iims_server/core/slow_audit_view.py` | 320 | 慢 SQL **实时审计**页的展示装配（纯函数、无 IO、不 import 驱动）。  |
| `iims_server/core/slow_sql_attribution.py` | 172 | 慢 SQL 规则化归因：**纯函数**，基于 SQL 模板文本 + 采集信号给标签。  |
| `iims_server/core/slow_sql_format.py` | 86 | 慢 SQL 展示格式化：报告与界面共用的纯函数（不依赖 Qt）。  |
| `iims_server/core/slow_sql_thresholds.py` | 67 | 慢 SQL 展示分档：**全站唯一来源**。  |
| `iims_server/core/slow_sql_view.py` | 262 | 慢 SQL 展示模型：日报 HTML 与 Web 页**唯一共享**的装配层（纯函数，不碰 DB / 网络）。  |
| `iims_server/core/storage.py` | 230 | 数据存储目录设置：首次启动可选择「配置 + 每日报告」的存放位置（v0.3）。  |
| `iims_server/core/table_stats_format.py` | 39 | 表空间统计的「值 → 文本」格式化（单源）：日报 HTML 与 Web 一览页共用。  |
| `iims_server/core/trend_chart.py` | 465 | 日报趋势图 SVG 渲染（v1.1 趋势基线）。  |


## 对外接口

| 公开函数/类 | 所在模块 | 说明 |
|---|---|---|
| `run_inspection` | `engine` | 并发巡检全部 enabled HTTP 目标，返回 `InspectionReport` |
| `run_db_inspection` | `db_engine` | 并发巡检全部 enabled 数据库实例，返回 `DbInspectionReport` |
| `run_concurrent_inspection` | `inspection_runner` | HTTP 与数据库共用的并发编排入口 |
| `check_target` | `checkers` | 对单个 HTTPS 目标执行完整巡检并给出判定 |
| `check_db_instance` | `db_checkers` | 对单个数据库实例执行巡检并给出判定 |
| `check_db_connectivity` | `db_checkers` | 只连不采的即时探测（Web 表单测试按钮专用） |
| `build_share_text` | `share` | 从 HTML 报告文件生成飞书分享文案 |
| `send_feishu_webhook` | `share` | 发送文本消息到飞书群自定义机器人 Webhook |
| `build_slow_sql_view` | `slow_sql_view` | 慢 SQL 列表 → 日报与 Web 页共用的展示模型 |
| `host_verdict` | `host_thresholds` | 一台主机的容量结论（bad > watch > ok） |
| `overview_row` | `host_overview` | 一台主机的一览表行装配 |
| `render_trend_section` | `trend_chart` | 完整的趋势图分区 HTML（标题 + SVG + 图例 + 趋势说明） |

## 关键约束

1. **禁止 Qt 依赖**：`core` 层不允许 import PySide6 或任何 Qt 符号，只允许使用标准库与 requests。
2. **单向引用**：`core` 绝不允许 import 上层包（`iims_server` 根、`collector`、`dao`、`db_tools`、`reporter`、`web`），上层包单向引用 `core`。
3. **驱动延迟导入**：数据库驱动（PyMySQL / redis）在 `db_checkers.py` 中采用延迟导入，未安装时抛出 `DbDriverMissingError`，由 `check_db_instance` 兜底转为中文 `fail`。
4. **路径按现值计算**：所有配置路径基于当前用户目录按操作系统展开（Windows `%APPDATA%`、macOS `Application Support`、其余 XDG），`DATA_DIR` 与 `ACTIVE_PROJECT` 的现值决定实际路径。
5. **0 不等于"采不到"**：展示层统一约定——`None` / 非数值 / 空串 → 显示「-」，绝不用 0 冒充"采不到"（`slow_sql_format.py`、`table_stats_format.py`、`host_overview.py` 均遵循此规则）。
6. **阈值与分档单源**：主机容量阈值（`host_thresholds.py`）与慢 SQL 展示分档（`slow_sql_thresholds.py`）是全站唯一来源，`report.py` 与 Web 页必须引用而非自行定义。

## 依赖关系

- **外部依赖**：仅标准库 + `requests`（HTTP 探测）；数据库驱动（PyMySQL、redis）按需延迟导入，非硬依赖。
- **被依赖**：`(root)`、`collector`、`dao`、`db_tools`、`reporter`、`web` 六个包/模块单向引用 `core`。
- **内部模块间引用**：
  - `db_config.py` 复用 `config.py` 的通用助手（`backup_corrupt_file`、`read_json_list_with_status`、`write_json_atomic`）。
  - `engine.py` 与 `db_engine.py` 共用 `inspection_runner.py` 的并发编排流程。
  - `report.py` 引用 `host_thresholds.py`（容量结论）、`host_overview.py`（一览表行装配）、`slow_sql_view.py`（慢 SQL 展示模型）、`slow_sql_format.py`（格式化）、`slow_sql_thresholds.py`（分档）、`table_stats_format.py`（表空间格式化）、`trend_chart.py`（趋势图 SVG）。
  - `share.py` 读取已落盘的 HTML 报告文件，提炼摘要文案。
  - `slow_sql_view.py` 引用 `slow_sql_attribution.py`（规则化归因）与 `slow_sql_format.py`（格式化）。
  - `projects.py` 管理 `config.py` 中的项目作用域路径（`set_active_project`、`scoped_root`、`active_root`）。

## 改动指引

- **新增检查项**：在 `checkers.py` 或 `db_checkers.py` 中实现检查函数，返回 `(verdict, detail)` 结构；在 `models.py` 或 `db_models.py` 中补充对应的 dataclass 字段；在 `report.py` 中增加渲染分支。
- **新增展示列**：在 `host_overview.py` 的 `overview_row` 中增加单元格装配函数；在 `report.py` 的模板中引用新列。
- **修改阈值或分档**：只改 `host_thresholds.py` 或 `slow_sql_thresholds.py`，两端（日报 HTML 与 Web 页）自动生效。
- **新增配置项**：在 `config.py` 中增加读写函数，复用原子写 + 损坏备份策略；若涉及数据库实例，在 `db_config.py` 中扩展 `db_instances.json` 的字段。
- **新增项目操作**：在 `projects.py` 中实现，遵循 `is_safe_slug` 校验与 `make_slug` 生成规则；注册表文件 `projects.json` 的读写走 `save_projects` / `load_projects`。
- **加密相关改动**：`secrets.py` 的 `encrypt` / `decrypt` 是唯一入口，AAD 构造必须通过 `record_aad` / `user_aad` / `system_aad`，不可自行拼接。
- **测试要求**：所有会落盘的测试必须先重定向数据目录（`DATA_DIR`），驱动测试通过 `_connect` 注入或 monkeypatch `pymysql.connect` / `redis.Redis`。
