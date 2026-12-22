# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）：记录**当前代码里真实成立的约定**（不是理想设计），
改动代码时若与本文冲突，以代码为准并顺手更新本文。细节一律下沉到下列子文档：

> **切换代理 / 代理交接时先读**：[`state.md`](state.md)（做到哪一步、已测通什么、下一步干嘛）·
> [`避坑.md`](避坑.md)（掉进坑里→爬出来→记下来）· [`时间线.md`](时间线.md)（最近每次具体改动）。
> 本文件只放**约定**；文档去哪儿找看 [`docs/README.md`](docs/README.md)。

> **交接同步是强制动作，不是建议**：
> - 每次实质改动后：更新 [`state.md`](state.md)（做到哪一步、已测通、下一步）与
>   [`时间线.md`](时间线.md)（具体改动 + 提交号）；踩坑后按三段式追加 [`避坑.md`](避坑.md)。
> - `post-commit` 钩子自动调用 `scripts/handoff_sync.py`：把最后一次提交追加到
>   时间线、刷新 state 的 HEAD 与更新时间，并暂存这两个文件进入下一次提交。
> - **新克隆先跑 `bash scripts/install-hooks.sh`**（幂等，备份并追加，不覆盖既有钩子）。
>   模板在 `scripts/handoff-post-commit.sh`；主题以 `chore(handoff):` 开头会跳过，防止递归。
> - 新代理开工前先读三份；交接时不得跳过同步。

| 子文档 | 内容 |
| --- | --- |
| [`docs/dev/architecture.md`](docs/dev/architecture.md) | 分层与**模块清单**（§3 全文）、路由注册顺序、五条跨切约定 |
| [`docs/dev/reference/README.md`](docs/dev/reference/README.md) | **代码参考总入口**（生成物）：架构分层 / 8 个包 / 225 条路由 / 60 张表 / 4 条主链路 / 交互图谱 `graph/graph.html`；`scripts/docsgen/` 生成 + `verify.py` 校验。**数字以 `extract.py` 产出为准**（它按装饰器 AST 数路由、按"跑完全部迁移后的内存库 PRAGMA"数表，比 grep DDL / 正则数装饰器更准） |
| [`docs/dev/agent-notes/`](docs/dev/agent-notes/) | **代理常读约定的明细下沉**：服务端能力清单、指标不变量、AOCI 协议、常用命令；AGENTS 只留规则与指针 | 按需查 |
| [`docs/dev/testing.md`](docs/dev/testing.md) | 测试怎么写、假驱动模式、报告断言、离屏冒烟 |
| [`docs/dev/browser-testing.md`](docs/dev/browser-testing.md) | 浏览器自动化车道（**opt-in**）：真 Chromium + 真 uvicorn、四条硬约束、踩坑清单 |
| [`docs/dev/playwright-functional-testcases.md`](docs/dev/playwright-functional-testcases.md) | **浏览器功能用例清单**：逐模块用例表（编号 / 优先级 / 覆盖矩阵）与车道质量口径；配套可执行用例在 `tests/browser/test_server_*.py` |
| [`docs/dev/pitfalls.md`](docs/dev/pitfalls.md) | 易踩的坑全表（都真实发生过） |
| [`docs/dev/server-ops.md`](docs/dev/server-ops.md) | 服务端运维（目录布局、密钥、备份、导入临时目录、nginx、Docker） |
| [`docs/dev/v1.1-incremental-acceptance-checklist.md`](docs/dev/v1.1-incremental-acceptance-checklist.md) | **新能力增量真机验收清单**（主动告警 / SMTP / 时序 / K8s / CMDB / 证书；v1.0 验收稿已归档，不再作为当前出口判据） |
| [`docs/dev/prod-deploy.md`](docs/dev/prod-deploy.md) | **生产部署手册**（从拿到 release workflow 构建产物到服务上线） |
| [`docs/dev/prod-release-update.md`](docs/dev/prod-release-update.md) | **生产环境发布更新手册**（已上线环境的版本更新：路线选择 / 备份 / 迁移 / 验证 / 回滚；镜像 tag 走 `.env` 的 `IIMS_VERSION`、迁移必须 `--entrypoint python` 覆盖 entrypoint） |
| [`docs/dev/report-layout.md`](docs/dev/report-layout.md) | 报告 HTML 布局（V2 概览区 / 卡片 / `<details>` / 预览沙箱） |
| [`docs/dev/kb-index.md`](docs/dev/kb-index.md) | **代码知识索引**（`deploy/kb/`，DeepWiki-Open + 本地端点）：当前 L1 配置共享、容器内路径 `/repos/psp-iims` 是索引 key、密钥只走 `env_file` |
| [`docs/designs/2026-09-11-database-metrics-monitoring-design.md`](docs/designs/2026-09-11-database-metrics-monitoring-design.md) | 指标口径、阈值、边界 |
| [`docs/designs/v1.1-api-spec.md`](docs/designs/v1.1-api-spec.md) | **v1.1 趋势 / 告警 REST 契约**、分级保留天数、告警通知口径 |
| [`docs/designs/2026-11-08-logging-design.md`](docs/designs/2026-11-08-logging-design.md) | 服务端运行日志：命名空间配置（`logging_setup`，**配置点只在 `_cmd_serve`**）、级别/文件环境变量、埋点口径与「凭据绝不进日志」红线 |
| [`docs/designs/2026-11-12-k8s-cluster-inspection-design.md`](docs/designs/2026-11-12-k8s-cluster-inspection-design.md) | K8s 集群巡检设计规格（实现后回写）：两车道 / GET-only / 结论现算 / 0024 六表 / P0 冻结快照 / S2 装配出口 |
| [`docs/designs/2026-11-12-cmdb-asset-management-design.md`](docs/designs/2026-11-12-cmdb-asset-management-design.md) | CMDB 资产台账（0025 迁移）设计规格 |
| [`docs/designs/2026-11-13-cert-expiry-alerting-design.md`](docs/designs/2026-11-13-cert-expiry-alerting-design.md) | HTTPS 证书剩余天数接入主动告警与时序：30/7 阈值、外科式跳过、`http_target` 时序 scope |
| [`docs/designs/2026-11-20-project-nav-grouping-design.md`](docs/designs/2026-11-20-project-nav-grouping-design.md) | **项目二级导航两行分组**（4 组 16 入口）：归属权威表、**新入口先归组再落位**、非当前组 tab 行 `hidden` 但必须渲染（守卫从 nav 块数 href）、零 JS |
| [`docs/designs/2026-12-04-sidebar-nav-grouping-design.md`](docs/designs/2026-12-04-sidebar-nav-grouping-design.md) | **侧栏一级导航分组**（组 = 全局职责）：`web/nav.py` 是唯一声明表、可见性只看能力、空组不渲染、**单组不渲染标题**（普通用户视觉不变）；「关于 IIMS」移出主导航进内容页页脚 |
| [`docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md`](docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md) | 大模型接入 + 运维知识库调研规划稿：商业/开源调研 / S1-S7 场景评估 / D1-D9 决策点（D1 已拍板立项） |
| [`docs/designs/2026-11-19-llm-aiops-gateway-design.md`](docs/designs/2026-11-19-llm-aiops-gateway-design.md) | 大模型 AI 解读设计规格（近期档已实现）：gateway / 两档脱敏 / 0034 缓存 / S1 烘进报告 / S2 页面点按 |
| [`docs/designs/2026-11-22-llm-provider-settings-design.md`](docs/designs/2026-11-22-llm-provider-settings-design.md) | **大模型供应商界面配置**设计规格（0038 迁移，已实现）：多供应商 / 模型清单两表、`resolve_config` 四级装配（页面优先 env 兜底）、Anthropic Messages 适配、全局密文 AAD、模型设置页与项目卡片 |
| [`docs/designs/2026-12-01-mfa-identity-design.md`](docs/designs/2026-12-01-mfa-identity-design.md) | **组合鉴别（M1）**设计规格（0040 迁移，已实现）：状态机 / 受限登录态不是会话 / 两级失败计数 / 时间步防重放 / 用户维度 AAD / 一次性绑定许可 / 恢复码 |
| [`docs/designs/2026-12-01-rbac-separation-design.md`](docs/designs/2026-12-01-rbac-separation-design.md) | **职责分离（M2）**设计规格（0041 迁移）：三类全局职责与 11 项能力 / 一人一职责 / 审批框架（24h、参数绑定、幂等）/ 5 分钟再鉴别 / 最小管理投影与导入边界 / 旧超管迁移与离线条目 |
| [`docs/designs/2026-12-08-slow-sql-three-dimension-alert-design.md`](docs/designs/2026-12-08-slow-sql-three-dimension-alert-design.md) | **慢 SQL 四维告警**（方案 C + 速率）：规模 / 严重度 / 趋势 / 速率四指标、严重度阈值派生自展示分档（1s/5s）、突增档 1/3 与速率档 60/600 新字面量、同实例合并一封邮件、快照只挂 `slow_sql_count`；MySQL 严重度只在本轮刷新峰值时产出（累计值不可直接用）、Doris 用窗口值不套该过滤；**速率分母 = 上次巡检间隔**（`inspection_runs.previous_started_at` 单源），Doris 分子用采集侧 `window_count`、MySQL 用累计 count 差分 |
| [`docs/_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`](docs/_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md) | v1.2+ 路线图规划稿：事实底座 / 强化与新功能提案 / 三档路线 / 决策点 D1-D5（**待拍板**） |

> **仓库形态**：2.0.0 起只保留服务端，唯一入口是 `iims-server`。v0.x / v1.0 的过程稿与验收稿已归档至 `docs/_archive/v1.0/`，当前事实只认本表及代码。

---

## 1. 这个仓库是什么

**IIMS（Intelligent Inspection Management System / 智能巡检系统）**：连上 VPN 后一键巡检
HTTPS 应用、MySQL / Redis / Doris 数据库、Linux 主机与 Flink CDC / RocketMQ / K8s 三类中间件，
产出自包含 HTML 日报与 Excel 周报，可分享到飞书群或微信；服务端另有趋势分析、主动告警、
邮件通知与大模型 AI 解读（v1.1 起）。

| 形态 | 位置 | 说明 |
| --- | --- | --- |
| 服务端（**唯一形态与入口**） | `iims_server/` | FastAPI + SQLite + 服务端渲染：多用户 / 3 个项目角色（`project_admin`/`operator`/`viewer`）+ 3 类全局职责（`system_admin`/`security_admin`/`audit_admin`，一人至多一个且须他人审批）/ 项目级隔离；可在 Web 上配项目与检查项、导入配置包、配主机与 SSH 凭据并手动采集 OS 指标；指标时序 / 主动告警 / 趋势分析 / 邮件与企微通知 / 告警规则自定义 / 组合鉴别（MFA）|

2.0.0 起桌面 GUI 与独立 CLI 均已移除；原 `iims` 包已整体并入 `iims_server`，仓库只有
`iims_server` 一个 Python 包与一个可运行入口。登录标识支持用户名或已核验邮箱
（邮箱兜底仅认 `enabled=1` 且 `email_verified_at` 非空）。

v0.3 起**多项目**（一个项目 = 一套 `targets/db_instances/share` + 一个报告目录）与**登录门槛**
（本地密码哈希，不是加密边界；忘记可在数据目录删 `auth.json` 重置）。首次运行先选**数据存储目录**
（`core/storage.py`），再由 `projects.initialize_projects()` **按系统拆成 3 个项目**（旧配置同样分发，
**旧文件不删除**）。（v0.3 设计稿已归档，见 `docs/_archive/README.md`。）
远程 `origin` = 公司内网 GitLab 的 `psp-iims` 仓库（地址仅内网可见），**日常提交在 `develop`**（见 §7）。

**许可证**：Apache-2.0（2026-11-23 拍板，版权主体为个人）——根目录 `LICENSE` / `NOTICE`
是唯一权威，`pyproject.toml` 的 license 元数据与之同步；贡献即同意按 Apache-2.0
（含显式专利授权）授权，贡献者流程见 `CONTRIBUTING.md`。

---

## 2. 硬性边界（违反即视为 bug）

1. **`iims_server.core` 与 `iims_server` 绝不 import Qt**——只允许标准库 + `requests`/`certifi` + **函数内延迟导入**的
   数据库驱动（`core` 必须能在无图形环境的 Linux / cron / CI 里跑）。

   ```bash
   # 提交前自检：应为空输出。规则与 tests/test_server_package.py 的 _QT_IMPORT_RE 一一对应
   # （同一条正则的 grep 版；改了一处就要改另一处，否则文档会教人用更弱的规则）
   grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims(_server)?\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims(_server)?\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b)|from\s+iims_server\s+import\s+(\(\s*(ui|main)\b|(ui|main)\b))" \
     iims_server/ --include=*.py
   ```

   > 别写成 `^\s*(import|from)\s+.*\b(PySide6|PyQt)\b`：会**漏掉** `from iims_server import ui`，
   > 又会把 `from iims_server.core import auth  # 供历史 UI 调用` 这种合法代码误判为违规。

   `pymysql` / `redis` 只在 `open_mysql_connection` / `_open_redis` 内部 import，失败时抛
   `DbDriverMissingError` 并转成中文 `fail`（顶层 import 会让未装驱动的环境连 `import iims_server.core` 都挂）。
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
   覆盖/合并逐项目备份与提交，当前项目失败时回滚 SQLite 写入。`projects.json` 最后同步，
   可捕获的失败会补偿恢复当前项目条目。
   **slug 沿用只有一处收窄例外**：历史导出包一律重新分配（包里的 slug 只写进 `source_slug`）；
   **服务端适配器**（`iims_server/bundle_import.py`）在 `new` 且 `source_slug` 未被
   "注册表 ∪ 项目目录 ∪ 报告目录"占用时**沿用**，否则仍重新分配——为让历史报告目录
   `reports/<slug>/` 不成孤儿。只改适配器、不改 `core`；边界见服务端设计 §10.1，
   **冲突时宁可目录不对齐，也绝不覆盖/继承**。
   **主机清单的"存在性"是承重语义**（详见导出设计 §6.4）：`host_assets` 键**存在** = 导出端
   掌握主机清单（权威，`overwrite` 整组替换）；键**缺失** = 导出端不管主机（历史导出包），
   导入时**一个本地主机都不许动**。两者混同会让"历史导出包在服务端 overwrite 导入"变成
   静默数据丢失（本地主机 + 主机级 SSH 凭据 + agent 令牌 + 指标历史一起没）。主机整组写入只走
   `host_dao.replace_assets()`（单事务、只删包外资产行、**绝不删 `host_metrics`**），别再用
   "逐台 `delete_asset` 再重建"；导入备份必须含 `host_credential_override` 与 `host_agent`，
   否则"可手工恢复"是假话。
7. **版本号只有一个来源：`iims_server/__init__.py` 的 `__version__`**（`x.x.x.buildid`：前三段人定，
   第四段 buildid 由 `scripts/stamp_build.py` 从 git 提交数派生）。`pyproject.toml` 用
   `dynamic = ["version"]` 读它；**不许在构建脚本/文档/其它模块里再写死版本号**。打包产物没有
   `.git`，构建号靠 `iims_server/_buildinfo.py`（gitignore）注入；开发直跑优先用 git 现算。比较版本一律走
   `iims_server.version_tuple()`（按数字逐段比，字符串比较是错的）。当前只有服务端镜像形态，不再产出桌面端平台元数据。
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
   扫不到文件会响亮失败）。
   **已登记的 scope 豁免**（显式 `project_slug: str`、不引入 `Scope`——`Scope` 无 slug 属性，
   行级过滤由表内 `scope` 列承担；**新增调用方须先在路由侧挂同等能力依赖**，现有兜底是
   `VIEW_REPORTS` 项目能力依赖）：
   - `dao/ai_advice.py` 的 `get_cached` 起（连同 `save_advice` / `list_for_run` /
     `list_for_project`）——调用方 `routes_slow_sql` 的 AI 建议端点已挂 `_REQUIRE_VIEW`
     （`VIEW_REPORTS`）兜底；
   - `dao/ai_diagnosis.py` 的 `get_cached` / `save_diagnosis`——调用方 `routes_ai` 的
     诊断端点已挂 `_REQUIRE_VIEW`（`VIEW_REPORTS`）兜底。
   服务端**单 worker + 进程内调度**，**禁止多 worker**（多 worker 会让定时任务重复触发）。

---

## 3. 分层与职责

```
iims_server/
  __init__.py   版本号唯一来源（§2 第 7 条）
  core/         纯 Python 巡检层（边界见 §2）
  其余模块      服务端（FastAPI + SQLite + 服务端渲染）—— 唯一可运行入口
```

- `iims_server/core`：纯 Python 巡检层（2.0.0 起已并入服务端包）；`iims_server/` 其余模块：服务端，唯一入口
  （`iims-server` / `python -m iims_server`）。两处均**不得引入任何 Qt 依赖**（2.0.0 起全仓库无 GUI / 无独立 CLI）。
- **模块清单、各模块职责、路由注册顺序、五条跨切约定见
  [`docs/dev/architecture.md`](docs/dev/architecture.md)**。
- **「表为唯一权威」原则**：服务端不写也不读每项目的 `targets.json` / `db_instances.json`，
  SQLite 的 `http_target` / `db_instance` 才是权威；**主机清单同理**——唯一权威是 `host_assets` 表，
  没有任何运行时读 `hosts.json` 的路径；16 个 OS 指标的清单唯一权威是
  `collector.COLLECTION_COMMANDS`。这条最容易被新代理走错。
- **应用巡检的三种判定口径**：`http_target.expected_status` 只有三种合法值——`NULL` = 期望任意
  2xx、`ANY_HTTP_STATUS(0)`（定义在 `iims_server/core/models.py`）= **链路通口径**（只要对端返回
  2xx/3xx/4xx/5xx 任意 HTTP 响应即 `ok`，只有 DNS / 连接 / TLS / 读超时拿不到状态码才 `fail`）、
  100~599 的整数 = 精确匹配。**0 是约定值不是脏数据**，别用 `or 0` / `int(x or 0)` 收敛；
  链路模式下证书过期、取不到证书、响应超阈值都只记 `messages`、不改 `verdict`。
  表单填 `any` / `链路通` 或批量接口 `op=link_on` / `link_off` 可切换；`link_off` 只把
  链路模式的行回落成「任意 2xx」，不保留切换前的精确码。选 0 而非新增一列，是为了
  **生产升级不需要数据库迁移**、配置包格式不用改。

### 服务端能力（S2-S7 与 v1.1.x）

各能力的实现级明细（模块 / 迁移 / 唯一来源 / 口径）已下沉到
[`docs/dev/agent-notes/capabilities.md`](docs/dev/agent-notes/capabilities.md)，此处不再重复。

### 服务端三件容易踩错的事

1. **`start_run` 抢全局锁，worker 自己开数据库连接**：SQLite 默认禁止跨线程、请求连接在响应
   结束时关闭；全局并发 1 的锁**只有 `start_run` 碰**，worker 再抢会死锁。
2. **`INTERNAL` 哨兵只许执行器 / 调度器（S3/S4）引用**：路由层不许碰，守卫
   `tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files` 扫全部源码，
   扫不到文件会响亮失败。
3. **`/api/agent/*` 是全仓唯一不调 `check_csrf` 的写路由**：它没有 cookie 会话，**绝不**回退
   到 cookie——一旦回退，CSRF 面立刻回来。

### 通知（飞书 + 邮件 + 企微）

`notify.py` 三条口径：**只报忧**（只推 `status='fail'`；正常 / 停止 / 跳过都不推）、
**只推最新那一轮**（同一串失败不刷屏）、**连续失败升级**（`ESCALATE_AFTER=3`，从该轮往前数连续
fail，中间有 `ok`/`stopped`/`skipped` 就中断）。同项目上一次失败轮次成功通知后 **24 小时内**抑制，
飞书与 SMTP 共用这一窗口；窗口不改变连续失败计数。飞书与 SMTP **双通道**，`email_notify.py`
复用同一策略框架。webhook 与 SMTP 密码都是项目级密文（AAD 绑 slug），
解密后只在内存用一次；**发送失败绝不影响巡检**（结论早已落库）。
轮次飞书正文优先显示 HTTP / 数据库失败数和最多 3 个对象；`IIMS_FEISHU_RUN_FORMAT=card`
且 `IIMS_BASE_URL` 是有效绝对地址、该轮有报告时，提供报告预览按钮；否则只发纯文本。
卡片请求发出后不换格式重投，飞书失败不阻断邮件。飞书、轮次邮件和站内系统消息复用
`run_notice.py` 的失败摘要；站内仅展示有权访问的项目最近轮次，且不受外部通知抑制影响。
`IIMS_BASE_URL` 决定外部通知链接前缀（外部轮次和阈值告警无合法绝对地址时不挂链接）。

**飞书卡片统一走 `feishu_card.py`**（2026-12-08）：用飞书官方当前的 **schema 2.0**
（`card.schema="2.0"`，元素在 `card.body.elements`，按钮用 `behaviors.open_url`；
2.0 需客户端 ≥ 7.20，元素只用 `markdown`/`hr`/`button` 三个基础组件）。
三条通知链路的卡片由该层统一构建，**不各自手拼 JSON**：
- 巡检轮次异常 → `feishu_card.failure_items_card`（红头、失败项逐条、报告预览按钮）
- 运维待办 → `feishu_card.todo_card`（橙头、待办逐条、待办页按钮）
- 数据对账 → 复用 `feishu_card.todo_card`（橙头、对账页按钮）
卡片**只在 `IIMS_FEISHU_RUN_FORMAT=card` 且有合法绝对地址时发**；相对路径在群里点不开，
一律降级为纯文本。动态文本必须先过 `feishu_card.escape_md`（转义 `*`、`<at>` 等，
防伪装加粗与误 @ 人）；敏感信息过滤责任在调用方（`run_notice._safe_label`），
卡片层**不自行识别**（两处口径会漂移）。卡片构建/发送失败**不回退重投**。

**项目级推送场景开关**（2026-12-08，迁移 0048）：`project.notify_scenes_json` 存
`run_failure` / `ops_todo` / `sync_check` 三个场景，默认全开；项目详情页「消息推送」
三个 checkbox 控制。三条链路各自在"已决定要发"之前调 `notify_policy.scene_enabled()`
判定，关闭时**只跳过推送**，报告、待办行、告警记录照常生成落库。
判定层 **fail-open**：查不到项目 / 坏 JSON / 列缺失 / 未知场景码一律放行（漏报的代价远大于多推）。
`[]`（三个全关）是**合法配置**，DAO 判空必须 `is not None`；表单靠 `notify_present` 隐藏哨兵
区分"用户全取消"与"旧客户端没带字段"。详见
[`docs/designs/2026-12-08-notify-scene-toggle-design.md`](docs/designs/2026-12-08-notify-scene-toggle-design.md)。

监控页 / 项目页有「发送测试通知」按钮（`POST /projects/{id}/webhook/test` 与
`POST /projects/{id}/smtp/test`，均 `EDIT_PROJECT`）——
通知只在异常时才发，配错的 webhook / SMTP 平时看不出来，所以要能当场验证；
CLI 侧同款能力是 `iims-server smtp-set`（部分更新语义，密码走环境变量或交互、**不进 argv**）
与 `smtp-test`。**主动告警（`alert_engine`）的通知是邮件 + 企微两条**：邮件逐问题一封
（`send_threshold_alert_email`，失败重试 3 次、间隔 300s），企微按项目聚合成一条 Markdown（严重优先、最多列 3 条）
（`build_alert_markdown` + `send_wecom_webhook`，未配 webhook 则静默跳过）；**慢 SQL 四维是邮件侧的
唯一例外**——同一实例同一轮的规模 / 严重度 / 趋势 / 速率命中合并为一封（`send_slow_sql_grouped_email`，
级别取最高），四维各自仍按抑制键独立开窗口；它与轮次异常通知
是两条独立链路，**同一问题（scope+ip+metric+level）在抑制窗口（1h/6h/12h/24h，默认 12h）内
只通知一次**，且只认 `notified=1` 的记录进抑制。

### 报告与预览

报告 HTML 布局（V2 概览区 / 卡片 / `<details>` / 沙箱预览 / 入口口径 / 审计写入）见
[`docs/dev/report-layout.md`](docs/dev/report-layout.md)。摘要：本文件只放一个硬约束——
**HTML 内容路由的 iframe 沙箱不带 `allow-scripts`** + CSP `default-src 'none'`，
历史按日报告是磁盘上的任意 HTML（外部拷入 / 手工丢入），这是刻意的安全边界。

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

**完整清单见 [`docs/dev/agent-notes/metric-invariants.md`](docs/dev/agent-notes/metric-invariants.md)**——
含每个"已挂号"阈值的唯一来源、例外、设计文档链接；阈值定义与口径另见
[`docs/designs/2026-09-11-database-metrics-monitoring-design.md`](docs/designs/2026-09-11-database-metrics-monitoring-design.md)。
下面只留**常驻规则**，违反任一都是 bug：

1. **容量预警只黄标、不改 `verdict`**；单指标查询失败单向降级（只写 `messages`，不影响可用性结论）。
2. **拿不到的指标不要输出该 key**，不许用 `0` / 假值冒充；展示统一走 `slow_sql_format`（0 = 不可得 → 「-」）。
3. **每类阈值只有一个来源，别处不许复刻**。分布：DB 容量 → `core/config.py`；主机展示 → `core/host_thresholds.py`；
   慢 SQL 分档 → `core/slow_sql_thresholds.py`；主动告警 → `dao/alert_rules.DEFAULT_THRESHOLDS`
   （**唯一支持项目级覆盖**的一档）。引擎读档统一走 `get_threshold_or_none`，缺档跳过、绝不吃 80.0 兜底。
   新增展示型指标不要顺手引入新阈值；确需新增必须登记唯一来源并在清单里挂号。
4. **面向用户的文案一律中文且可操作**；口径差异必须写进报告，不要"抹平"。
5. **安全策略常量不是指标阈值**：M2 的 24h 审批有效期 / 5 分钟再鉴别等不进 `alert_rules`。

## 5. 界面层约定（已移除，历史占位）

2.0.0 起无 GUI；原约定见 `docs/_archive/`。

## 6. 常用命令

安装、pytest、浏览器车道、Docker 冒烟的完整命令与约束见
[`docs/dev/agent-notes/commands.md`](docs/dev/agent-notes/commands.md)；
运维见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

## 7. 版本控制（分支与提交约定）

**日常开发与提交一律在 `develop`**（该分支同时是远程默认分支）；`master` 是历史遗留不要动，`main` 已删除。
本仓库有**两个远端**：`origin` = 公司 GitLab（权威，PR/CI 在这）；`forgejo` = 本机 Forgejo 备份镜像
（`http://127.0.0.1:3001/<user>/psp-iims.git`，Mac 本机 Docker，仅部分机器配置了它——没有该远端的
克隆不受影响，`git push`/`git pull` 行为不变）。**双仓齐推用 repo 别名 `git pushboth`**
（先 `forgejo` 后 `origin`，`&&` 串联：forgejo 失败不会推 GitLab）；拉取始终走 `origin`。

```bash
git switch develop && git pull --rebase origin develop   # 开工前先同步（拉取只走 origin）
# …改动…
.venv311/bin/python -m pytest -q                        # 提交前至少跑一遍离线校验（见 §6）
git add -A && git commit -m "…" && git pushboth           # 双仓齐推；只推 origin 用 git push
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

`docs/` 按「怎么用 → 怎么改 → 为什么 → 过程稿 → 历史」五层组织，根目录只放目录索引
[`docs/README.md`](docs/README.md)，其余文档按类型归入子目录：

| 子目录 | 分类标准 | 典型文件名特征 |
|---|---|---|
| [`docs/designs/`](docs/designs/) | **设计文档**：方案已定稿或已实现的实施设计规格，定义"做什么 + 为什么" | 文件名含 `-design.md`，标题为"设计（规格）"；评估稿用 `-assessment.md` |
| [`docs/dev/`](docs/dev/) | **开发者文档**：架构、测试、踩坑、运维与部署（入口 `architecture.md`） | 主题命名 |
| [`docs/dev/reference/`](docs/dev/reference/) | **代码参考**：由源码与迁移机械抽取 + 本地模型撰写的现状文档（架构 / 模块 / 接口 / 数据 / 流程），**生成物，不手写** | 组名目录：`architecture` `modules` `api` `data` `flows` |
| [`docs/user-guide/`](docs/user-guide/) | **用户手册**：面向最终用户的操作指南（`user-manual.md` 为唯一现行权威；截图、样式在 `assets/`；HTML 渲染版由 `scripts/build_manual_html.py` 生成，勿手改） | `user-manual.md` 及 `assets/` |
| [`docs/assets/`](docs/assets/) | **非 Markdown 资产**：建库脚本、建表授权 SQL、公开排除清单等二进制/配置文件；不按"文档类型"硬塞进 designs/ | `.sql` / `.yml` / `.json` |
| [`docs/_archive/`](docs/_archive/) | **历史归档（只读）**：仅供追溯，不代表当前事实，**禁止新增文件**；含 `v1.0/`、`orphans-2026-12/`（无人引用的文档）、`v1.0/user-guide-html/`（旧口径 HTML）、`2026-12-21-process/`（plans 过程稿 / prompts 提示词 / poc PoC 证据，只读历史区，含内网信息禁止外发） | — |

**已撤销的分类**（2026-11-23 重构，不要再往这些路径放文件）：`docs/reference/`、`docs/req/`、
`docs/ui/`、`docs/superpowers/`、`docs/exports/`、`docs/workbench/`。

**新增文档的分类规则**：
- 标题含"设计"或文件名含 `-design` → `docs/designs/`
- **过程稿（规划 / 实施计划 / 执行报告）、生成的 prompt（提示词）、一次性的 PoC / 实测证据默认不入库**：
  正式结论沉淀进 `docs/designs/` 或 `docs/dev/`，过程本体留在本地（`.planning/` 等已 gitignore 的本机目录）；
  确需入库**先请示仓库主人**再定落点——`docs/_archive/` 是只读历史区，**禁止当新文档落点**
  （历史区里的 `2026-12-21-process/plans|prompts|poc/` 三目录已随 2026-12-21 归档冻结）。
  **搬迁既有失效文档到归档不算新增**（属归档不删除范畴），但**不得向归档目录新增过程稿**。
- 面向用户的操作手册 / 样例数据 → `docs/user-guide/`（图片、样式、JSON 等归 `assets/`）
- **非 Markdown 的脚本 / 配置 / 数据样本**（建库 SQL、排除清单 yml 等）→ `docs/assets/`；不要塞进按文档类型分类的目录
- 开发约定 / 运维口径 → `docs/dev/`
- **代码现状参考（自动生成）→ `docs/dev/reference/<组>/`**：走 `scripts/docsgen/`，不要手写同名文档；
  改完代码按 [`docs/dev/reference/README.md`](docs/dev/reference/README.md) §三 重跑对应组并跑 `verify.py`
- 失效文档**归档不删除**：移 `docs/_archive/` 并在 `docs/_archive/README.md` 登记一句去向

**公开仓口径**：`_archive/` 整目录（含 `2026-12-21-process/` 的 plans / prompts / poc 过程稿）及全部
含内部信息的文件不进公开仓，排除清单见 `docs/assets/2026-11-23-public-exclusions.yml`
（公开保留区文档，orphan 公开分支生成时消费）。
提交文档改动前可跑 `python3 scripts/check_doc_links.py` 校验相对链接（范围与口径见脚本头注释）。

### 8.2 文档同步原则

- **实现与文档必须同步**：新增指标 / 改变口径 / 改变边界时，更新设计文档对应小节
  （§6 采集指标、§7 阈值、§10 界面、§12 测试策略）。
- 本文件保持精炼：细节写进顶部「子文档」表里的 `docs/dev/` 文档，本文只留约定与索引；
  改了影响约定的代码就顺手改本文，否则下一个代理会按过时约定行事。

<!-- aoci:begin -->

## AOCI 仓库认知

会话合同与完整协议见 [`docs/dev/agent-notes/aoci-protocol.md`](docs/dev/agent-notes/aoci-protocol.md)。
`aoci_rules` 承载当前会话合同、Guide 实时输出执行顺序；本文件不自建索引状态机。
只在受管理对象达到本次任务最终稳定状态后调用一次 `aoci_maintain`；收尾后若又改动对象，需重新收尾。
