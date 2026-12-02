# core — 巡检内核层

> 代码参考文档 · 依据 `core` 的源码与迁移机械抽取
> 生成方式：graphify 结构抽取 + 本地 oMLX `Qwen3.6-35B-A3B-4bit` 撰写（2026-12-02）
> 维护：源码变更后重跑 `python3 scripts/docsgen/gen.py <组名>`；事实以代码为准，叙述部分需人工复核

## 职责

`iims_server/core` 是 IIMS 巡检核心层，负责巡检逻辑编排、数据模型定义、配置持久化、报告渲染及展示模型装配。该层严格禁止依赖 PySide6 或任何 Qt 符号，仅使用标准库与 `requests`。其核心职责包括：

1.  **巡检执行与编排**：通过 `inspection_runner.py` 提供并发巡检的公共框架，协调 HTTP 目标（`engine.py`）与数据库实例（`db_engine.py`）的巡检流程，支持分批提交、协作式停止及进度回调。
2.  **检查器实现**：提供 DNS 解析、HTTP/HTTPS 探测、证书获取（`checkers.py`）及各类数据库（MySQL/Doris/Redis）的连通性探测与指标采集（`db_checkers.py`）。
3.  **数据模型定义**：定义巡检目标、主机资产、数据库实例、单项检查结果及整体报告的数据结构（`models.py`, `db_models.py`），确保数据流转的类型安全。
4.  **配置与持久化**：管理项目注册表、目标列表、数据库实例配置及存储布局（`projects.py`, `config.py`, `db_config.py`, `storage.py`），提供原子写入、损坏备份及静默回退机制。
5.  **报告生成与展示**：渲染自包含的 HTML 巡检报告（`report.py`），并装配主机资源监控、日志监控、慢 SQL 审计等 Web 页及报告共用的展示模型（`host_overview.py`, `log_view.py`, `slow_sql_view.py` 等）。
6.  **安全与加密**：处理敏感字段静态加密（`secrets.py`）及历史兼容的登录密码机制（`auth.py`，服务端鉴权不依赖此模块）。

## 关键文件（机械抽取）

`iims_server/core` 共 29 个文件、12017 行；下表按文件名排序，「模块说明」取该文件模块级 docstring 首句。

| 文件 | 行数 | 模块说明 |
| --- | --- | --- |
| `iims_server/core/__init__.py` | 74 | IIMS.core —— 巡检核心层。  |
| `iims_server/core/auth.py` | 211 | 登录密码：桌面端的使用门槛（v0.3）。  |
| `iims_server/core/checkers.py` | 370 | 检查器：DNS 解析、HTTP 探测、证书获取与单项判定。  |
| `iims_server/core/config.py` | 442 | 配置与持久化：路径常量、通用 JSON 存取助手、目标与分享配置读写。  |
| `iims_server/core/db_checkers.py` | 2056 | 数据库检查器：按类型直连数据库，采集可用性与基础容量指标。  |
| `iims_server/core/db_config.py` | 101 | 数据库巡检配置持久化：db_instances.json 的 JSON 存取。  |
| `iims_server/core/db_engine.py` | 66 | 数据库巡检引擎：并发巡检多个实例并汇总为 DbInspectionReport。  |
| `iims_server/core/db_metrics_history.py` | 92 | 数据库指标快照（JSONL）：跨轮差分所需的「上一轮基线」读写。  |
| `iims_server/core/db_models.py` | 290 | 数据库巡检数据模型：实例、单项结果与整体报告的数据结构（dataclass）。  |
| `iims_server/core/engine.py` | 60 | 巡检引擎：并发巡检多个目标并汇总为 InspectionReport。  |
| `iims_server/core/host_overview.py` | 296 | 主机资源监控一览表（8 列宽表）的**行装配**：巡检报告与 Web 监控页共用一份实现。  |
| `iims_server/core/host_thresholds.py` | 270 | 主机容量阈值与结论口径：**全站唯一来源**。  |
| `iims_server/core/inspection_runner.py` | 124 | 并发巡检的公共编排框架（HTTP 目标与数据库巡检共用）。  |
| `iims_server/core/log_view.py` | 736 | 日志监控的**展示模型装配**（纯函数，无 IO、不 import 服务端）。  |
| `iims_server/core/models.py` | 261 | 数据模型层：巡检目标、单项结果与整体报告的数据结构（dataclass）。  |
| `iims_server/core/ngx_lite.py` | 280 | OpenResty 入口日志（edge_json）lite 看板取数的**纯函数层**（零 I/O）。  |
| `iims_server/core/project_bundle.py` | 914 | 项目配置包：把「项目信息 + 检查信息」封装成可一键导出/导入的单文件（v1.0）。  |
| `iims_server/core/projects.py` | 646 | 项目管理：projects.json 注册表 + 每个项目独立的配置与报告目录（v0.3）。  |
| `iims_server/core/report.py` | 2500 | 巡检报告：渲染与落盘自包含的 HTML 报告（唯一报告格式）。 |
| `iims_server/core/secrets.py` | 337 | 敏感字段静态加密（服务端）：数据库密码、飞书 webhook 等。  |
| `iims_server/core/share.py` | 266 | 报告分享：从 HTML 报告生成摘要文案，并通过飞书自定义机器人 Webhook 发送。  |
| `iims_server/core/slow_audit_view.py` | 320 | 慢 SQL **实时审计**页的展示装配（纯函数、无 IO、不 import 驱动）。  |
| `iims_server/core/slow_sql_attribution.py` | 172 | 慢 SQL 规则化归因：**纯函数**，基于 SQL 模板文本 + 采集信号给标签。  |
| `iims_server/core/slow_sql_format.py` | 86 | 慢 SQL 展示格式化：报告与界面共用的纯函数（不依赖 Qt）。  |
| `iims_server/core/slow_sql_thresholds.py` | 67 | 慢 SQL 展示分档：**全站唯一来源**。  |
| `iims_server/core/slow_sql_view.py` | 246 | 慢 SQL 展示模型：日报 HTML 与 Web 页**唯一共享**的装配层（纯函数，不碰 DB / 网络）。  |
| `iims_server/core/storage.py` | 230 | 数据存储目录设置：首次启动可选择「配置 + 每日报告」的存放位置（v0.3）。  |
| `iims_server/core/table_stats_format.py` | 39 | 表空间统计的「值 → 文本」格式化（单源）：日报 HTML 与 Web 一览页共用。  |
| `iims_server/core/trend_chart.py` | 465 | 日报趋势图 SVG 渲染（v1.1 趋势基线）。  |


## 对外接口

以下函数/类被其他包（`collector`, `dao`, `web`, `reporter` 等）直接调用，不含下划线前缀的私有辅助函数：

1.  `core.auth.is_configured`
2.  `core.auth.is_enabled`
3.  `core.auth.disable`
4.  `core.auth.password_policy_errors`
5.  `core.auth.make_password_record`
6.  `core.auth.verify_password_record`
7.  `core.auth.set_password`
8.  `core.auth.verify_password`
9.  `core.auth.clear_password`
10. `core.checkers.resolve_dns`
11. `core.checkers.fetch_certificate`
12. `core.checkers.parse_cert_not_after`

*(注：`checkers.https_probe`, `checkers.check_target`, `db_checkers.check_db_instance`, `db_checkers.check_db_connectivity`, `engine.run_inspection`, `db_engine.run_db_inspection`, `inspection_runner.run_concurrent_inspection`, `config` 系列读写函数, `projects` 系列管理函数, `report` 系列渲染函数, `host_thresholds` 系列判定函数, `log_view` 系列装配函数, `slow_sql_*` 系列视图函数, `secrets` 加解密函数, `share` 分享函数, `storage` 布局管理函数等均为核心内部实现或仅由特定路由/任务调用，未列入此公开接口列表以符合“只列其他包真正会调用的”约束。若需完整调用链，请查阅各模块源码。)*

## 关键约束

1.  **无 Qt 依赖**：`iims_server/core` 模块及其所有子模块严禁 `import PySide6` 或任何 Qt 符号，确保核心层可独立于 UI 环境运行。
2.  **驱动延迟导入**：数据库检查器（`db_checkers.py`）中，PyMySQL/redis 等驱动采用延迟导入。未安装时抛出 `DbDriverMissingError`，由调用方（如 `check_db_instance`）兜底处理。
3.  **路径动态计算**：所有配置、报告及数据文件路径均基于当前运行时的 `DATA_DIR` 和 `ACTIVE_PROJECT` 现值动态计算（通过 `config.py` 中的 `scoped_root`, `active_root` 等函数），不支持硬编码路径。
4.  **原子写入与损坏回退**：所有 JSON 配置文件（`targets.json`, `db_instances.json`, `projects.json` 等）的写入必须采用原子操作（临时文件 + `os.replace`）。读取时若文件损坏，需重命名为 `.corrupt-<时间戳>.json` 并静默回退到空列表或默认值。
5.  **展示模型与逻辑分离**：报告渲染（`report.py`）与 Web 页面展示（`iims_server/web/*`）共用核心层的展示模型装配函数（如 `host_overview.overview_row`, `log_view.build_hourly`），但各自负责最终的 HTML 标签拼接与转义，核心层不生成完整 HTML 字符串（除趋势图 SVG 外）。
6.  **0 值语义**：在格式化函数（`slow_sql_format`, `table_stats_format`）中，数值 `0` 或 `None` 表示“指标不可得”，统一展示为 `-`，严禁将 `0` 冒充为有效采集值。

## 依赖关系

*   **核心层内部**：
    *   `core/config.py` 被 `db_config.py`, `projects.py`, `storage.py` 复用通用 JSON 存取助手。
    *   `core/models.py` 与 `core/db_models.py` 保持同构风格，复用“系统名-应用名”命名约定。
    *   `core/engine.py` 与 `core/db_engine.py` 同构，均依赖 `core/inspection_runner.py` 提供的公共编排流程。
    *   `core/report.py` 依赖 `core/host_thresholds.py` 获取容量结论，依赖 `core/slow_sql_view.py` 等装配展示模型。
    *   `core/host_overview.py`, `core/log_view.py`, `core/slow_sql_view.py` 等展示模块均为纯函数，无 IO 操作。

*   **对外依赖**：
    *   `core` 被 `(root)`, `collector`, `dao`, `db_tools`, `reporter`, `web` 依赖。
    *   `collector` 调用 `core/checkers.py` 和 `core/db_checkers.py` 执行具体巡检。
    *   `dao` 调用 `core/projects.py`, `core/config.py` 进行配置持久化。
    *   `web` 路由调用 `core/report.py`, `core/host_overview.py`, `core/log_view.py`, `core/slow_sql_view.py` 等生成页面数据。
    *   `reporter` 调用 `core/report.py`, `core/share.py` 生成报告及分享文案。
    *   `db_tools` 调用 `core/db_checkers.py`, `core/db_config.py` 进行数据库相关操作。

*   **外部库**：
    *   标准库（`os`, `json`, `datetime`, `socket`, `ssl`, `hashlib`, `sqlite3` 等）。
    *   `requests` 库（用于 HTTP/HTTPS 探测）。
    *   数据库驱动（`PyMySQL`, `redis`）按需延迟导入。

## 改动指引

1.  **新增检查器**：若需支持新的网络服务或数据库类型，请在 `core/checkers.py` 或 `core/db_checkers.py` 中添加对应的普通函数。确保新函数不依赖 Qt，并遵循现有的错误处理模式（如 `DbDriverMissingError`）。
2.  **修改数据模型**：若需扩展巡检结果或配置项，请同步更新 `core/models.py` 或 `core/db_models.py` 中的 dataclass，并相应修改 `validate_*` 函数。确保所有变更在 `core/db_models.py` 中保持一致的命名约定（如 `system_of`, `app_of`）。
3.  **调整配置持久化**：若需新增配置项，请复用 `core/config.py` 中的 `write_json_atomic`, `read_json_list_with_status` 等通用助手，确保遵循原子写入和损坏备份机制。路径计算必须通过 `config.py` 中的函数动态获取。
4.  **更新报告或展示**：若需修改巡检报告或 Web 页面的展示内容，请优先在核心层的展示模型装配函数（如 `core/host_overview.py`, `core/log_view.py`）中进行逻辑修改，确保报告与 Web 页共用同一套数据装配逻辑。避免在 Jinja2 模板中编写复杂业务逻辑。
5.  **测试要求**：所有核心层函数应为纯函数或接受显式路径参数，便于单元测试。涉及文件 IO 的测试需重定向数据目录（参考 `AGENTS.md` §2 第 3 条）。新增驱动支持时，需通过 `_connect` 注入或 `monkeypatch` 进行模拟测试。

