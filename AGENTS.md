# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）：记录**当前代码里真实成立的约定**（不是理想设计），
改动代码时若与本文冲突，以代码为准并顺手更新本文。细节一律下沉到下列子文档：

| 子文档 | 内容 |
| --- | --- |
| [`docs/dev/architecture.md`](docs/dev/architecture.md) | 分层与**模块清单**（§3 全文）、路由注册顺序、五条跨切约定 |
| [`docs/dev/testing.md`](docs/dev/testing.md) | 测试怎么写、假驱动模式、报告断言、离屏冒烟 |
| [`docs/dev/browser-testing.md`](docs/dev/browser-testing.md) | 浏览器自动化车道（**opt-in**）：真 Chromium + 真 uvicorn、四条硬约束、踩坑清单 |
| [`docs/dev/pitfalls.md`](docs/dev/pitfalls.md) | 易踩的坑全表（都真实发生过） |
| [`docs/dev/server-ops.md`](docs/dev/server-ops.md) | 服务端运维（目录布局、密钥、备份、导入临时目录、nginx、Docker） |
| [`docs/dev/v1.0-acceptance-checklist.md`](docs/dev/v1.0-acceptance-checklist.md) | **v1.0 S6/S7 真机验收清单**（部署验收 + 连续一周定时巡检的每日检查与出口判据） |
| [`docs/dev/desktop-ui.md`](docs/dev/desktop-ui.md) | 桌面端（`iims/ui`）约定 = §5 全文 |
| [`docs/dev/packaging.md`](docs/dev/packaging.md) | Nuitka 打包与三平台图标 |
| [`docs/dev/design-workbench.md`](docs/dev/design-workbench.md) | `docs/ui/` 设计稿约定与工作台重建 |
| [`docs/dev/prod-deploy.md`](docs/dev/prod-deploy.md) | **生产部署手册**（从拿到 Jenkins 构建产物到服务上线） |
| [`docs/dev/report-layout.md`](docs/dev/report-layout.md) | 报告 HTML 布局（V2 概览区 / 卡片 / `<details>` / 预览沙箱） |
| [`docs/designs/2026-09-11-database-metrics-monitoring-design.md`](docs/designs/2026-09-11-database-metrics-monitoring-design.md) | 指标口径、阈值、边界 |

---

## 1. 这个仓库是什么

**IIMS（Intelligent Inspection Management System / 智能巡检系统）**：连上 VPN 后一键巡检
HTTPS 应用与 MySQL / Redis / Doris 数据库，产出自包含 HTML 日报，可分享到飞书群或微信。

| 形态 | 位置 | 说明 |
| --- | --- | --- |
| 桌面应用（**v1.0 起冻结**，只修 bug） | `iims/` | PySide6：登录 + 选项目 + 两个页签 + 链式「一键巡检」 |
| 命令行 | `iims/cli.py` | 同一套 `core` 引擎，无图形环境可跑（服务器 / cron / CI）；**不校验登录密码**，用 `--project` 指定项目 |
| 服务端（v1.0 起，**唯一主线**） | `iims_server/` | FastAPI + SQLite + 服务端渲染：多用户 / 4 角色 / 项目级隔离；**S2 起可在 Web 上配项目与检查项、导入桌面端配置包**，**S5 起可在 Web 上配主机与 SSH 凭据并手动采集 OS 指标**，巡检执行在 S3 |
| 设计稿（静态 HTML） | `docs/ui/` | 3 个自包含视觉稿，浏览器直接打开即可看 |

v0.3 起**多项目**（一个项目 = 一套 `targets/db_instances/share` + 一个报告目录）与**登录门槛**
（本地密码哈希，不是加密边界；忘记可在数据目录删 `auth.json` 重置）。首次运行先选**数据存储目录**
（`core/storage.py`），再由 `projects.initialize_projects()` **按系统拆成 3 个项目**（旧配置同样分发，
**旧文件不删除**）。依据：[v0.3 实施设计](docs/designs/2026-09-14-v0.3-implementation-design.md)。
远程 `origin` = `https://git.tcc-cloud.com/tccpsp/psp-iims.git`，**日常提交在 `develop`**（见 §7）。

---

## 2. 硬性边界（违反即视为 bug）

1. **`iims/core` 与 `iims_server` 绝不 import Qt**——只允许标准库 + `requests`/`certifi` + **函数内延迟导入**的
   数据库驱动（`core` 必须能在无图形环境的 Linux / cron / CI 里跑）。

   ```bash
   # 提交前自检：应为空输出。规则与 tests/test_server_package.py 的 _QT_IMPORT_RE 一一对应
   # （同一条正则的 grep 版；改了一处就要改另一处，否则文档会教人用更弱的规则）
   grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
     iims/core/ iims_server/ --include=*.py
   ```

   > 别写成 `^\s*(import|from)\s+.*\b(PySide6|PyQt)\b`：会**漏掉** `from iims import ui`，
   > 又会把 `from iims.core import auth  # 供 iims.ui 调用` 这种合法代码误判为违规。

   `pymysql` / `redis` 只在 `open_mysql_connection` / `_open_redis` 内部 import，失败时抛
   `DbDriverMissingError` 并转成中文 `fail`（顶层 import 会让未装驱动的环境连 `import iims.core` 都挂）。
2. **测试与冒烟绝不连真实数据库、不发真实网络请求**——用
   `check_db_instance(instance, _connect=lambda i: fake_conn)` 注入假连接，或 monkeypatch
   `pymysql.connect` / `redis.Redis`。不要用 SSH、真实实例、真实 webhook 做"验证"。
3. **会落盘的测试必须先重定向数据目录**，否则污染真实用户数据：`config.DATA_DIR`、`config.REPORTS_DIR`、
   `report_module.REPORTS_DIR`（导入期已绑定，**需单独改**）、`db_config.DATA_DIR`。
4. **实现规则**：以精简并删除历史冗余代码为荣，以堆砌重复实现为耻。注释用中文。
5. **路径必须按"现值"计算，绝不模块级固化**——路径函数在**调用时**读 `config.DATA_DIR` /
   `config.ACTIVE_PROJECT` / `config.REPORTS_DIR`（`config.active_root()`、`config.scoped_root(base)`、
   `config.reports_dir()`）。写死在模块顶层会导致"切了项目但数据没变"，测试也无法重定向。
   `db_config.DATA_DIR` / `report.REPORTS_DIR` 是刻意保留的 monkeypatch 点，别删。
6. **配置包写只写加密、口令不进 argv**——`core/project_bundle.py` 导出**只有加密一种形态**
   （scrypt + AES-256-GCM，信封头作 AAD），读取端才兼容明文包；口令只从 `IIMS_BUNDLE_PASSPHRASE`
   或 `getpass` 取，**绝不接受命令行参数**（argv 在 `ps` 里可见）。导入必须走
   `projects.create_project()`（唯一写入点，拒绝已被注册表/项目目录/报告目录占用的 slug），
   覆盖/合并前先备份，`projects.json` 最后一步才写。
   **slug 沿用只有一处收窄例外**：桌面端 / CLI 一律重新分配（包里的 slug 只写进 `source_slug`）；
   **服务端适配器**（`iims_server/bundle_import.py`）在 `new` 且 `source_slug` 未被
   "注册表 ∪ 项目目录 ∪ 报告目录"占用时**沿用**，否则仍重新分配——为让桌面端历史报告目录
   `reports/<slug>/` 不成孤儿。只改适配器、不改 `core`；边界见服务端设计 §10.1，
   **冲突时宁可目录不对齐，也绝不覆盖/继承**。
   **主机清单的"存在性"是承重语义**（详见导出设计 §6.4）：`host_assets` 键**存在** = 导出端
   掌握主机清单（权威，`overwrite` 整组替换）；键**缺失** = 导出端不管主机（桌面端 / CLI 的包），
   导入时**一个本地主机都不许动**。两者混同会让"桌面端导出的包在服务端 overwrite 导入"变成
   静默数据丢失（本地主机 + 主机级 SSH 凭据 + agent 令牌 + 指标历史一起没）。主机整组写入只走
   `host_dao.replace_assets()`（单事务、只删包外资产行、**绝不删 `host_metrics`**），别再用
   "逐台 `delete_asset` 再重建"；导入备份必须含 `host_credential_override` 与 `host_agent`，
   否则"可手工恢复"是假话。
7. **版本号只有一个来源：`iims/__init__.py` 的 `__version__`**（`x.x.x.buildid`：前三段人定，
   第四段 buildid 由 `scripts/stamp_build.py` 从 git 提交数派生）。`pyproject.toml` 用
   `dynamic = ["version"]` 读它；**不许在构建脚本/文档/其它模块里再写死版本号**。打包产物没有
   `.git`，构建号靠 `iims/_buildinfo.py`（gitignore）注入；开发直跑优先用 git 现算。比较版本一律走
   `iims.version_tuple()`（按数字逐段比，字符串比较是错的）。平台元数据：Windows 用 4 段
   （buildid 超 65535 取模）；**macOS 只能 3 段**（应用内仍显示完整版本）。
8. **换存储目录只有一个入口：`storage.apply(layout)`**——它同步 config / db_config / report 三处路径；
   新增"路径持有者"必须一起加进去，否则会出现"配置写新目录、报告还写旧目录"的半生效状态。
   `storage.SETTINGS_DIR`（设置文件的固定位置）由 `tests/conftest.py` 的 autouse 夹具统一重定向到
   临时目录——**新用例不必自己处理**，但也不要写死回真实用户目录。
9. **行级过滤只在 DAO 层，且 `scope` 必须是项目作用域查询的第一个位置参数、没有默认值**（漏传即
   `TypeError`，而不是静默返回全部数据）。守卫：`tests/test_server_memberships.py::
   test_every_scoped_dao_function_puts_scope_first_without_default` 用 `pkgutil.iter_modules`
   遍历 `iims_server/dao/` 下所有模块（`scope.py` 除外——它定义 `Scope` 本身）。
   `INTERNAL` 哨兵只许执行器 / 调度器（S3/S4）引用，路由层不许碰
   （`tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files` 扫全部源码，
   扫不到文件会响亮失败）。服务端**单 worker + 进程内调度**，**禁止多 worker**（多 worker 会让定时任务重复触发）。

---

## 3. 分层与职责

```
iims/
  cli.py  命令行入口（不 import Qt）      main.py  GUI 入口
  core/   纯 Python 巡检层（边界见 §2）    ui/     PySide6 界面层
iims_server/  服务端（FastAPI + SQLite + 服务端渲染）
```

- `core`：纯 Python 巡检层，**服务端复用它的能力**；`ui`：PySide6 界面，**v1.0 起冻结**
  （约定见 [`docs/dev/desktop-ui.md`](docs/dev/desktop-ui.md)）；`iims_server/`：服务端，主动开发中。
- **模块清单、各模块职责、路由注册顺序、五条跨切约定见
  [`docs/dev/architecture.md`](docs/dev/architecture.md)**。
- **「表为唯一权威」原则**：服务端不写也不读每项目的 `targets.json` / `db_instances.json`，
  SQLite 的 `http_target` / `db_instance` 才是权威；**主机清单同理**——唯一权威是 `host_assets` 表，
  没有任何运行时读 `hosts.json` 的路径；14 个 OS 指标的清单唯一权威是
  `collector.COLLECTION_COMMANDS`。这条最容易被新代理走错。

### 服务端能力（S2-S7）

每条都已有设计稿（`docs/superpowers/specs/`）与单元测试；这一段只列**当前代码里的事实**与
**唯一入口**，理由/取舍看设计稿。

| 能力 | 模块 / 入口 | 设计稿 |
| --- | --- | --- |
| **S2 项目 / 检查项 / 桌面端配置包导入** | `iims_server/bundle_import.py`（桌面端 → 服务端适配器）+ `web/routes_bundle.py` | `bundle-import-design.md` |
| **S3 巡检执行器** | `iims_server/executor.py` + `web/routes_inspection.py`（轮次表 `inspection_run`） | `2026-09-18-server-inspection-executor-design.md` |
| **S4 定时调度 + 飞书通知** | `iims_server/scheduler.py`（定时采集 + 一键巡检到点触发）+ `notify.py`（异常推送） | `2026-09-18-host-scheduled-collection-design.md` |
| **S5 主机监控**（SSH + agent） | `iims_server/collector/ssh_collector.py` + `web/routes_monitoring.py` + `host_collect.py`（`COLLECTION_LOCK`） | host-monitoring 系列 |
| **S5 历史报告 / 周报 Excel** | `web/routes_inspection.py`（按日报告）+ `iims_server/weekly_report.py`（装配）+ `iims_server/reporter/xlsx_weekly.py`（纯渲染，吐 bytes） | weekly-report-design |
| **S6 数据库结构对比工具** | `iims_server/db_tools/`（`snapshot` 碰网络 / `diff` + `sqlgen` 纯函数 / `models` 数据类 / `artifacts` 唯一碰文件系统）+ `web/routes_db_tools.py` | db-tools-design |

### 服务端三件容易踩错的事

1. **`start_run` 抢全局锁，worker 自己开数据库连接**：SQLite 默认禁止跨线程、请求连接在响应
   结束时关闭；全局并发 1 的锁**只有 `start_run` 碰**，worker 再抢会死锁。
2. **`INTERNAL` 哨兵只许执行器 / 调度器（S3/S4）引用**：路由层不许碰，守卫
   `tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files` 扫全部源码，
   扫不到文件会响亮失败。
3. **`/api/agent/*` 是全仓唯一不调 `check_csrf` 的写路由**：它没有 cookie 会话，**绝不**回退
   到 cookie——一旦回退，CSRF 面立刻回来。

### 通知（飞书）

`notify.py` 三条口径：**只报忧**（只推 `status='fail'`；正常 / 停止 / 跳过都不推）、
**只推最新那一轮**（同一串失败不刷屏）、**连续失败升级**（`ESCALATE_AFTER=3`，从该轮往前数连续
fail，中间有 `ok`/`stopped`/`skipped` 就中断）。webhook 是项目级密文（AAD 绑 slug），
解密后只在内存用一次；**发送失败绝不影响巡检**（结论早已落库）。
`IIMS_BASE_URL` 决定通知里的报告链接前缀（留空则用相对路径）。
监控页 / 项目页有「发送测试通知」按钮（`POST /projects/{id}/webhook/test`，`EDIT_PROJECT`）——
通知只在异常时才发，配错的 webhook 平时看不出来，所以要能当场验证。

### 报告与预览

报告 HTML 布局（V2 概览区 / 卡片 / `<details>` / 沙箱预览 / 入口口径 / 审计写入）见
[`docs/dev/report-layout.md`](docs/dev/report-layout.md)。摘要：本文件只放一个硬约束——
**HTML 内容路由的 iframe 沙箱不带 `allow-scripts`** + CSP `default-src 'none'`，
历史按日报告是磁盘上的任意 HTML（桌面端拷入 / 手工丢入），这是刻意的安全边界。

### 主机主动上报（agent 通道）

SSH 不到的主机由主机侧脚本每分钟心跳领指令、自己跑命令、把**原始输出**回传，数据落进同一张
`host_metrics`、报告与页面零改动即生效。
模块：`agent_protocol.py`（线协议编解码，纯函数）、`agent_collect.py`（令牌 / 心跳 / 受理 / 下发编排）、
`dao/host_agent.py`（纯 SQL）、`web/routes_agent.py`（`/api/agent/*` 三条）、
`agent_scripts/`（`iims-agent.sh` + `install.sh`，随包分发）。

**分流**只在 `host_collect.dispatch_collection` 一处；SSH 拨走 `collect_hosts`，
agent 拨只写"待采槽"（**不碰 `host_metrics`**，所以不占采集锁），停用主机两边都不进。
**`COLLECTION_COMMANDS` 是指标清单的唯一权威、`parse_metric_output` 是输出解析的唯一权威**
（两条通道共用，谁都不许另写一份 float / 空输出判定）。

---

## 4. 数据与指标的不变量（改指标前必读）

阈值定义与完整口径见[数据库巡检设计文档](docs/designs/2026-09-11-database-metrics-monitoring-design.md)
（§6 采集指标 / §7 阈值）。本节只列**不许违反的**——任何"顺手引入新阈值 / 抹平口径差异 /
把派生结论落库"的改动都是 bug。

1. **容量预警不改变 `verdict`**：`warnings` 只是黄标，`verdict='ok'` + 有 `warnings` 仍是「正常」；
   只有连接失败 / FE 节点不存活才 `fail`。
2. **单向降级**：单个指标查询失败只写 `messages` 并跳过该指标，**不影响可用性结论**
   （用 `_guard(messages, "指标名", gather)` 包住每个指标）。
3. **拿不到的指标不要输出该 key**，也不要用 `0` 或假值冒充；展示统一走 `slow_sql_format`
   （**0 = 不可得 → 显示「-」**）。
4. **阈值只在 `core/config.py` 定义，不做逐实例覆盖**（YAGNI）：`DB_CONN_WARN_RATIO` /
   `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO`。新增展示型指标**不要**顺手引入新阈值。
5. **面向用户的文案一律中文**，且要可操作（如「未安装 PyMySQL 驱动，请先安装：pip install PyMySQL」）。
6. **口径差异必须写进报告**，不要"抹平"。下面按"指标 → 阈值 → 主机"三组分述。

### 4.1 数据库指标口径（MySQL / Redis / Doris）

- MySQL 慢 SQL：`performance_schema` 的**累计快照**（按**平均耗时**降序）。
- Doris 慢 SQL：`__internal_schema.audit_log` 的**近 7 天窗口**（按**最慢一次**降序，
  且**不提供平均耗时与返回行数**）。
- **`performance_schema_digests_size` 用尽**后新语句被折叠进 `DIGEST IS NULL`，
  明细查询按 `DIGEST_TEXT IS NOT NULL` 过滤正好把它滤掉——所以「0 条明细」**不等于**「没有慢 SQL」。
  只有「表在正常记录 + 没有折叠 + `Slow_queries` 计数器为 0」才写「无」；
  计数器 > 0（**哪怕 `long_query_time` 读不到或为 0**）就必须写「明细不可得（原因）」——
  报告里「慢SQL 无」与「慢查询计数 2616」并排出现是自相矛盾（评审发现）。
  「拿不到」的判定只有一处实现（`slow_sql_format.slow_sql_unavailable_note`，只认「明细不可得」前缀），
  报告分区与桌面端面板都调它；**正常的「N 条（最慢 …）」不得被当成采集故障**（假阳性）。
  处置（`TRUNCATE …events_statements_summary_by_digest` 或调大 `performance_schema_digests_size`）
  必须写进**报告可见的文案**（ok 实例的 `messages` 不会渲染）；系统全程只读、绝不代改库。
- 资源指标一律是**数据库自带口径**（Doris = BE 数据盘余量 + BE 进程内存，**非整机**；
  Redis CPU = 累计秒数，**非占用率**）。

### 4.2 主机指标口径与阈值（SSH / agent 两条通道）

- `cpu_usage` 来自 `top -bn1`，是**开机以来均值**而非瞬时值；
  `inode_usage` 与 `disk_usage` **只覆盖根分区**；`over_80_partitions` 才是**全分区磁盘**。
- 阈值**唯一来源**：`iims/core/host_thresholds.py`（内存 80%；磁盘 >1T 主机 85%、其余 80%；
  70% 起算警戒档）。`collector/ssh_collector.py` 的 `HOST_DISK_WARN_PERCENT` 是它的**同名别名**。
  页面徽标、对比页红黄牌、HTML 报告与巡检报告的主机分区**全部**走
  `host_thresholds.host_verdict()`；**单指标**上色与该函数对指标的定级一致
  （bad → 红 / watch → 琥珀 / 其余 → 青）。**不要**在任何地方再写一套 80/85/70，
  也**不要**把阈值加进 `core/config.py`。
- `autostart_missing` = **当前运行中、且 `systemctl is-enabled` 明确输出 `disabled`** 的服务；
  `static` / `indirect` / `generated` / `alias` **不算**。命令末尾的 `; true` 是承重的
  （`while read … done` 的退出码会让健康主机被判采集失败，`tests/test_server_ssh_collector.py` 钉着）。
- **主机摘里不再有 `over_threshold` 字段**（早先由执行器落库的派生状态）：结论一律**现算**，
  这样"落盘那份"与"从 DB 重建那份"不可能分叉。
- **主机的启用 / 停用**是服务端事实（`host_assets.enabled`）：停用 = 不采集、不进报告、
  不计入磁盘告警，但历史数据保留（采集端还会再挡一次，不靠"页面不勾"）。
- **SSH 凭据两级回退**：`host_credential` 项目默认 + `host_credential_override` 主机级稀疏覆盖
  （覆盖的密文 AAD 绑 ip）；覆盖坏掉时**不回退**——那会以错误身份登录，比直接失败更糟。
- **SSH 端口（v8 起）两级都有**：项目级默认值 + 主机级覆盖（两列 DDL 默认 22）。
  端口**不是秘密**：不加密、不进 AAD；范围 1-65535 由路由层校验，留空 = 保留现有值
  （端口**永远有值**，没有"清空"语义）。

### 4.3 采集通道与并发

- **两条采集通道共用同一口径**：SSH（`iims_server/collector/ssh_collector.py`）和 agent 上报
  （`web/routes_agent.py` + `agent_collect.py` + `agent_scripts/`）都进同一张 `host_metrics`、
  都调 `collector.parse_metric_output`——**谁都不许另写一份 float / 空输出判定**
  （另写一份必然与 SSH 通道漂移，症状是"同一条命令两种结论"）。
- **采集方式分流只在 `host_collect.dispatch_collection` 一处**：SSH 拨走 `collect_hosts`，
  agent 拨只写"待采槽"（**不碰 `host_metrics`**，所以不占采集锁），停用主机两边都不进。
- **手动 + 定时采集共用一把 `host_collect.COLLECTION_LOCK`**（`host_metrics` 没有唯一索引兜底，
  两路并发会灌重复行）；调度器**只允许单副本**（靠数据目录里的 `scheduler.lock` 挡，
  `--workers` 那层只管得住 uvicorn）。
- agent 令牌**只存 sha256**（明文只在生成那一次响应里出现）；安装命令**刷新即不可再现**。
  `/api/agent/*` 不认 cookie 会话、唯一不调 `check_csrf` 的写路由——**绝不**回退到 cookie。

### 4.4 巡检与定时（项目级事实）

- **巡检是三合一的**：项目页的「一键巡检」（`POST /projects/{id}/inspect/http`）一次跑齐
  HTTP + 数据库 + 主机，产出一份合并报告。`executor._run_core` 一次调用跑**两个引擎**
  （HTTP 检查项当 `items`、数据库实例当 `db_items`），主机指标另由 `collect_hosts_for_report` 采集。
  `inspection_run.kind` **只决定报告的"主视图"**，不再决定"跑哪个引擎"——
  早先按 `kind` 只跑一个引擎，于是点一键巡检**根本不碰数据库实例**。
- **巡检是全局并发 1**：执行器正忙时那一轮**跳过并记原因**（留给明天，不排队），
  单项目失败不影响其它项目。
- **定时配置**是项目级事实（`project.schedule_enabled` / `schedule_time`）：
  每天到点对**已启用**主机采一次，**服务器在预定时刻没运行就跳过那一次、不补跑**。
  同一个时刻也跑一轮「一键巡检」（`scheduler.runs_due`：HTTP + DB + 主机）。
  两件事共用一份"到点"配置，但 **last-run 各记各的**
  （`schedule_last_*` vs `inspect_last_run_at` / `inspect_last_error`）——共用一列会出现
  "巡检跑了导致今天的采集被跳过"的串台。配置入口有两个（项目页 + 主机监控页）、
  同一个写入端点 `POST /projects/{id}/monitoring/schedule`，卡片 markup 共用
  `web/templates/_schedule_macro.html`。
- **定时轮次没有操作者**：`inspection_run.triggered_by` 存 NULL、审计 `user_id` / `ip` 留空
  并以 `detail.scheduled=True` 标记——这是"带 project_id 的审计行必须凑齐 user_id + ip"的
  **唯一例外**（`tests/test_server_audit_secrets.py` 按 detail 标记放行）。
  **刻意不种"系统用户"**：那会让 `iims-server init` 认为库里已有用户而跳过首个超管的创建。

7. **行结果可能是字典也可能是元组**（PyMySQL 普通 cursor 返回元组、DictCursor 返回字典）：
   按列名取值用 `db_checkers.cell`（按名优先，非字典行自动回退位置索引）/ `db_checkers.row_field`，**不要**用 `row[index]`；`_row_number` 是 core 内部名，服务端不要 import。

---

## 5. 界面层约定（桌面端）

桌面端 **v1.0 起冻结**（只修 bug、不加功能）；完整约定（表格分组与配色、跨线程更新与巡检链式、报告命名、
项目切换与启动装配、配置包入口与导入后默认项目让位、存储目录对话框、版本号显示位置）见
[`docs/dev/desktop-ui.md`](docs/dev/desktop-ui.md)——改这块之前先读它。最容易踩的三条：

- **密码列绝不进入任何表格显示文本**（桌面端 `db_instances.json` 是本地明文存储）；
- **耗时更新只经 Qt 信号**（队列连接），停止一律**协作式**；整轮结束**不自动弹出预览窗口**；
- **报告文件名只用 `core/report.py` 的 `report_filename()` / `report_date_of()`**，项目名拼进文件名前
  必须过 `safe_name_component()`（别处另写正则会导致历史报告列不出来）。

---

## 6. 常用命令

```bash
# 安装（可编辑）；⚠️ **新增 Python 子包必须同步 pyproject.toml 的 [tool.setuptools] packages**：
# 漏掉不会报错，只会让**非 editable** 安装（Docker 的 pip install '.[server]'、真实 wheel）
# 静默缺包、运行期才 ImportError（iims_server.collector / .reporter 就这么漏过一次）。
# 反过来也不能少声明：扁平布局下 setuptools 自动发现会把根目录的 assets/ 当顶层包，install 直接失败
.venv/bin/pip install -e '.[desktop]'                  # 只运行桌面端
.venv/bin/pip install -e '.[desktop,test]'             # 参与开发（含测试依赖）
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'   # 服务端（无 Qt，需 3.11）

.venv/bin/python -m pytest -q                                      # 单元测试（全部离线）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py         # 服务端（3.11，无 Qt）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py     # 界面离屏冒烟（不入 pytest）
.venv311/bin/python scripts/smoke_server.py                        # 服务端冒烟（真 uvicorn + 真 HTTP）
.venv/bin/python -m iims.cli --help                                # 命令行巡检（无图形环境）

# 浏览器自动化车道（**opt-in**，默认套件不含它 —— 缺 Chromium 时用例 skip 而不是红）。
# 真 Chromium 打真 uvicorn；四条硬约束（子进程 env / IIMS_COOKIE_SECURE=0 / 绝不连真目标 …）
# 与踩坑清单见 docs/dev/browser-testing.md。用 -m "not browser" 排除它。
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py

# 主机监控（S5）：冒烟只走到"建主机 / 配凭据 / 下载报告"为止，**不触发真实 SSH 采集**
# （AGENTS.md §2 第 2 条：测试与冒烟绝不连真实主机）。真机采集靠页面上的「立即采集」。
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q   # 监控页面与 API
.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q    # 采集层（全部假 SSH）

# 周巡检报告（Excel）：装配 + 渲染 + 下载口（不连真 SSH；模板缺失时报中文错而不是 200）
# 依赖：openpyxl（已在 [server] extra 里；模板随包分发，见 reporter/templates/）
.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q

# Docker 容器化部署（v1.0 S6 起，详见 docs/dev/server-ops.md §7.8）
# 依赖由 pip 从阿里云 PyPI 镜像**在线**装进 builder 阶段（构建机需能访问 mirrors.aliyun.com）；
# 早先"本地 dist/wheels + --find-links 离线构建"的做法已移除，别再往 Dockerfile 里加回来。
docker compose up -d --build                               # 构建并启动（首次 ~3min，再次 <1s）
docker compose ps                                          # 查看容器状态（应 healthy）
docker compose logs -f iims                                # 跟踪服务日志
docker compose exec -e IIMS_ADMIN_PASSWORD='YourPass' iims \
    iims-server init-admin --username admin                # 重置超管（仅当库里无用户时）
```

- 打包与图标：[`docs/dev/packaging.md`](docs/dev/packaging.md)；Docker：[`docs/dev/server-ops.md`](docs/dev/server-ops.md)。
- 本仓库**没有**配置 linter / formatter，不要凭空发明 lint 命令。

---

## 7. 版本控制（分支与提交约定）

**日常开发与提交一律在 `develop`**（该分支同时是远程默认分支）；`master` 是历史遗留不要动，`main` 已删除。

```bash
git switch develop && git pull --rebase origin develop   # 开工前先同步
# …改动…
.venv/bin/python -m pytest -q                            # 提交前至少跑一遍离线校验（见 §6）
git add -A && git commit -m "…" && git push               # 已设 upstream，直接推 origin/develop
```

- `.gitignore` 已忽略 `dist/`、`build/`、`.venv/`、`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、
  `.DS_Store`、`.idea/`；新增构建或缓存产物时同步补规则。`.dockerignore` 同样整个忽略 `dist`
  （它只放本地构建产物）。
- `tests/fixtures/selfsigned.key` 是**一次性自签测试私钥**（`CN=localhost`），允许入库；但**真实凭据与
  `targets.json` / `db_instances.json` / `share.json`（含明文密码）、`auth.json`（密码哈希）绝不能
  提交**——它们都在用户数据目录（`projects/<slug>/`）下。

---

## 8. 文档

### 8.1 目录结构与分类标准

`docs/` 根目录**不存放顶层文档**，所有 Markdown 文档按类型归入子目录：

| 子目录 | 分类标准 | 典型文件名特征 |
|---|---|---|
| [`docs/designs/`](docs/designs/) | **设计文档**：方案已定稿或已实现的实施设计规格，定义"做什么 + 为什么" | 文件名含 `-design.md`，标题为"设计（规格）" |
| [`docs/plans/`](docs/plans/) | **规划 / 实施计划**：方案发散与取舍分析（头脑风暴稿），以及已落地的分阶段实施计划，定义"怎么做"的步骤与检查项 | 文件名含 `-planning.md` 或 `-plan.md`，标题为"规划"或"计划" |
| [`docs/reference/`](docs/reference/) | **参考文档**：面向使用的命令参考、参数速查等工具性内容 | 如 `cli.md` |
| [`docs/user-guide/`](docs/user-guide/) | **用户手册**：面向最终用户的操作指南（含配套截图、HTML 渲染版、CSS） | `user-manual.md` 及关联文件 |

**已有子目录**（无需移动）：
- `docs/dev/` — 开发约定（架构、测试、踩坑、运维等）
- `docs/superpowers/plans/` 和 `specs/` — 功能迭代的设计与计划（按日期前缀命名）
- `docs/req/` — 需求相关文档（模板、样例数据）
- `docs/ui/` — UI 设计稿（静态 HTML）
- `docs/exports/ddl/` — SQL 导出文件

**新增文档的分类规则**：
- 标题含"设计"或文件名含 `-design` → `docs/designs/`
- 标题含"计划"/"规划"或文件名含 `-plan` / `-planning` → `docs/plans/`
- 命令行参考、参数速查等工具文档 → `docs/reference/`
- 面向用户的操作手册 → `docs/user-guide/`

### 8.2 文档同步原则

- **实现与文档必须同步**：新增指标 / 改变口径 / 改变边界时，更新设计文档对应小节
  （§6 采集指标、§7 阈值、§10 界面、§12 测试策略）。
- 本文件保持精炼：细节写进顶部「子文档」表里的 `docs/dev/` 文档，本文只留约定与索引；
  改了影响约定的代码就顺手改本文，否则下一个代理会按过时约定行事。
