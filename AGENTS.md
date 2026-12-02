# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）：记录**当前代码里真实成立的约定**（不是理想设计），
改动代码时若与本文冲突，以代码为准并顺手更新本文。细节一律下沉到下列子文档：

> **切换代理 / 代理交接时先读**：[`state.md`](state.md)（做到哪一步、已测通什么、下一步干嘛）·
> [`避坑.md`](避坑.md)（掉进坑里→爬出来→记下来）· [`时间线.md`](时间线.md)（最近每次具体改动）。
> 本文件只放**约定**；文档去哪儿找看 [`docs/README.md`](docs/README.md)。

> **交接同步是强制动作，不是建议**：
> - 每次实质改动后：更新 [`state.md`](state.md)（做到哪一步、已测通、下一步）与
>   [`时间线.md`](时间线.md)（具体改动 + 提交号）；踩坑后按三段式追加 [`避坑.md`](避坑.md)。
> - 本地已装 `post-commit` 钩子，自动调用 `scripts/handoff_sync.py`：把最后一次提交追加到
>   时间线、刷新 state 的 HEAD 与更新时间，并暂存这两个文件进入下一次提交。
> - 钩子追加在既有 Qoder tracker 之后，**不要覆盖**；主题以 `chore(handoff):` 开头会跳过，防止递归。
> - 新代理开工前先读三份；交接时不得跳过同步。

| 子文档 | 内容 |
| --- | --- |
| [`docs/dev/architecture.md`](docs/dev/architecture.md) | 分层与**模块清单**（§3 全文）、路由注册顺序、五条跨切约定 |
| [`docs/dev/reference/README.md`](docs/dev/reference/README.md) | **代码参考总入口**（生成物）：架构分层 / 8 个包 / 210 条路由 / 57 张表 / 4 条主链路 / 交互图谱 `graph/graph.html`；`scripts/docsgen/` 生成 + `verify.py` 校验。**数字以 `extract.py` 产出为准**（它按装饰器 AST 数路由、按"跑完全部迁移后的内存库 PRAGMA"数表，比 grep DDL / 正则数装饰器更准） |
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
| [`docs/plans/2026-11-18-llm-aiops-planning.md`](docs/plans/2026-11-18-llm-aiops-planning.md) | 大模型接入 + 运维知识库调研规划稿：商业/开源调研 / S1-S7 场景评估 / D1-D9 决策点（D1 已拍板立项） |
| [`docs/designs/2026-11-19-llm-aiops-gateway-design.md`](docs/designs/2026-11-19-llm-aiops-gateway-design.md) | 大模型 AI 解读设计规格（近期档已实现）：gateway / 两档脱敏 / 0034 缓存 / S1 烘进报告 / S2 页面点按 |
| [`docs/designs/2026-11-22-llm-provider-settings-design.md`](docs/designs/2026-11-22-llm-provider-settings-design.md) | **大模型供应商界面配置**设计规格（0038 迁移，已实现）：多供应商 / 模型清单两表、`resolve_config` 四级装配（页面优先 env 兜底）、Anthropic Messages 适配、全局密文 AAD、模型设置页与项目卡片 |
| [`docs/designs/2026-12-01-mfa-identity-design.md`](docs/designs/2026-12-01-mfa-identity-design.md) | **组合鉴别（M1）**设计规格（0040 迁移，已实现）：状态机 / 受限登录态不是会话 / 两级失败计数 / 时间步防重放 / 用户维度 AAD / 一次性绑定许可 / 恢复码 |
| [`docs/designs/2026-12-01-rbac-separation-design.md`](docs/designs/2026-12-01-rbac-separation-design.md) | **职责分离（M2）**设计规格（0041 迁移）：三类全局职责与 11 项能力 / 一人一职责 / 审批框架（24h、参数绑定、幂等）/ 5 分钟再鉴别 / 最小管理投影与导入边界 / 旧超管迁移与离线条目 |
| [`docs/plans/2026-11-13-v1.2-roadmap-planning.md`](docs/plans/2026-11-13-v1.2-roadmap-planning.md) | v1.2+ 路线图规划稿：事实底座 / 强化与新功能提案 / 三档路线 / 决策点 D1-D5（**待拍板**） |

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
`iims_server` 一个 Python 包与一个可运行入口。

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
   扫不到文件会响亮失败）。服务端**单 worker + 进程内调度**，**禁止多 worker**（多 worker 会让定时任务重复触发）。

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

每条都已有设计稿（`docs/designs/`）与单元测试；这一段只列**当前代码里的事实**与
**唯一入口**，理由/取舍看设计稿。

| 能力 | 模块 / 入口 | 设计稿 |
| --- | --- | --- |
| **S2 项目 / 检查项 / 历史配置包导入** | `iims_server/bundle_import.py`（历史导出包 → 服务端适配器）+ `web/routes_bundle.py`；导出走 `bundle_export.py`（从**表**读，不碰磁盘 JSON） | `bundle-import-design.md` / `2026-09-28-project-export-design.md` |
| **S3 巡检执行器** | `iims_server/executor.py` + `web/routes_inspection.py`（轮次表 `inspection_run`）；**实时明细进度**（2026-11-22）：`_Progress` 内存注册表（`_RUN_PROGRESS` + `_META_LOCK`，**不落库**——worker 中途无法写库、重启即孤儿 fail 无需持久化），登记 enabled 项清单（**total 只数 enabled**，停用项单独 `disabled_count` 文案）+ 七段阶段 `PHASE_LABELS`（唯一来源，host 段等待上限文案引用 `AGENT_REPORT_WAIT_SECONDS` 现算）；引擎回调 `on_progress(done, total, check)` **只用 `check`、忽略 done/total**（HTTP/DB 两引擎先后共用回调，计数已断裂）；运行中经 `/runs/{id}/status.json` 出明细（**旧键形状不变**、计数以注册表为准——DB 列只写开始 0/N 与收尾 N/N，修复"中途恒 0/N"）；终态明细由 `/runs/{id}` 从 `item_result` 服务端渲染同一形状；worker `finally` 清理注册表（泄漏守卫测试钉住）；项目页一键巡检卡片在该项目有 running 轮次时显示「正在巡检 → 查看明细进度」（`runs_dao.latest_running`，scope 第一参数） | `2026-09-18-server-inspection-executor-design.md`；明细进度提示词 `docs/prompts/2026-11-22-inspection-item-progress-prompt.md` |
| **S4 定时调度 + 飞书/邮件通知** | `iims_server/scheduler.py`（定时采集 + 一键巡检到点触发 + 保留清理 cron）+ `notify.py`（轮次异常推飞书 + 发邮件） | `2026-09-18-host-scheduled-collection-design.md` |
| **S5 主机监控**（SSH + agent） | `iims_server/collector/ssh_collector.py` + `web/routes_monitoring*.py`（页面 / 写操作 / 报告与 API 三分，见 `docs/dev/split-routes-monitoring.md`）+ `host_collect.py`（`COLLECTION_LOCK`）+ `host_csv.py`（CSV 导入纯函数校验） | host-monitoring 系列 |
| **S5 历史报告 / 周报 Excel** | `web/routes_inspection.py`（按日报告）+ `iims_server/weekly_report.py`（装配）+ `iims_server/reporter/xlsx_weekly.py`（纯渲染，吐 bytes） | weekly-report-design |
| **S6 数据库结构对比工具** | `iims_server/db_tools/`（`snapshot` 碰网络 / `diff` + `sqlgen` 纯函数 / `models` 数据类 / `artifacts` 唯一碰文件系统）+ `web/routes_db_tools.py` | db-tools-design |
| **慢 SQL 监控页** | `web/routes_slow_sql.py`（项目级汇总 + 实例历史明细）+ `dao/slow_sql_history.py` + `core/slow_sql_view.py`（日报与 Web 唯一共享装配）+ `core/slow_sql_thresholds.py`（展示分档唯一来源）+ `core/db_metrics_history.py`（`Slow_queries` 跨轮差分基线） | `2026-09-27-server-slow-sql-design.md` / `2026-09-27-slow-sql-presentation-design.md` |
| **首页门户工作台**（2026-11-21） | 上半屏 `web/portal.py`（**只读装配**：行动三卡「待办/告警/系统消息」跨项目聚合 + 默认项目工作区/平铺卡）+ 下半屏 `web/overview.py`（原全局总览原样包进 `<details class="fold">`，零 JS）+ `routes_home.py` 的 `POST /me/default-project`（设/清默认项目唯一写入点，登录即可、不写审计）；迁移 0036 `user.default_project`（无外键的"上次的选择"，首页**每次 GET 重新校验**，失权/被删/停用静默回退平铺）；**行动三卡保留卡片形态、只加明细列表高度上限**（`.portal-cards .card-b .portal-items` 定高滚动，卡片 657→~370px；刻意只作用 `.portal-cards` 作用域，聚焦工作区同名列表不受影响）；**侧栏可手动收缩**（`base.html` 的 `.sb-toggle` 挂 `<html data-sb>`，localStorage `iims-sidebar` 与主题切换同款先例；紧凑态与 ≤900px 自动降级镜像两份，改一处必查另一处）；消息卡消费 `system_health` 必须**自行过滤 scope**——项目级键（`{check}:{slug}` 五类）按 `scope.allows` 判可见、四个全局键（retention_error / api_daily_error / sync_check_error / alert_email_error）仅超管、**未知键形态按全局键对待**（fail-closed）；跨项目聚合 DAO（`ops_todo.list_open_across/counts_across`、`alert_records.list_open_across/counts_open_across`）scope 第一参数，受限用 `IN (…)`、超管不加 WHERE | `docs/designs/2026-11-21-home-portal-design.md`（§6 二次收紧） |
| **v1.1 趋势基线 + 主动告警** | `timeseries.py`（巡检后写 `metric_timeseries`）+ `alert_engine.py`（检测 / 抑制）+ `retention.py`（分级保留清理）+ `web/routes_alert_pages.py`（告警列表 / 详情 / 趋势页 / 规则设置页 `/alerts/rules`）+ `web/routes_alerts.py`（B8/B9 JSON API）+ `core/trend_chart.py`（日报内嵌趋势 SVG） | `docs/designs/v1.1-api-spec.md` |
| **v1.1.1+ SMTP 邮件通知** | `email_notify.py`（发送）+ `smtp_settings.py`（纯函数校验/归类）+ `cli.py` 的 `smtp-set` / `smtp-test` + 项目页 SMTP 配置卡片（`routes_projects._smtp_context`） | `2026-11-05-smtp-config-ui-design.md` |
| **v1.1.2 告警规则自定义** | `dao/alert_rules.py`（`DEFAULT_THRESHOLDS` + `set_rules` 批量接口，单事务写入）——告警页路由顺序 `/alerts/rules` 必须先于 `/alerts/{alert_id}` | `2026-11-05-alert-rule-settings-design.md` |
| **v1.1.3 主机资源监控一览表** | `core/host_overview.py`（**行装配唯一实现**：报告区块与 Web 监控页共用，模板零阈值零格式化） | —（原 `docs/ui/` 视觉稿已下线，实现即文档） |
| **v1.1.4 Flink CDC 巡检** | `flink_verdict.py`（纯函数判定层：IIMS 二值 verdict + 卡片三色 + 四类抑制）+ `flink_collect.py`（编排层：凭据 → 采集 → 判定 → 落库；`FLINK_COLLECT_LOCK`）+ `collector/flink_collector.py`（纯 HTTP 采集）+ `collector/flink_client.py`（REST 客户端）+ `collector/zk_collector.py`（ZK 探测）+ `dao/flink_links.py`（链路 CRUD + `flink_check` / `flink_metrics` / `zk_metrics` 读写）+ `web/routes_flink.py`（页面 / 写操作 / API 三段）+ `core/report.py` 的 `flink_report` 可选参数（数据同步巡检分区）| `docs/designs/2026-11-08-flink-cdc-monitoring-design.md` / `docs/designs/2026-11-08-flink-cdc-implementation-plan.md` |
| **v1.1.5 RocketMQ 巡检** | `rocketmq_verdict.py`（纯函数判定层，与 flink 同构；R20 只有黄档——§4 第 4 条挂号）+ `rocketmq_collect.py`（编排层：凭据 → 跨轮派生 → 采集 → 错误分类 → 判定 → 落库；`ROCKETMQ_COLLECT_LOCK`）+ `collector/rocketmq_collector.py`（纯 HTTP 采集）+ `collector/rocketmq_client.py`（KubeSphere 客户端，**GET-only 有源码守卫**）+ `dao/rocketmq_clusters.py`（集群 CRUD + `rocketmq_check` / `rocketmq_metrics` 读写 + `list_checks_for_run`）+ `web/routes_rocketmq.py`（页面 / 写操作 / API 三段）+ `core/report.py` 的 `rocketmq_report` 可选参数（消息队列巡检分区）；报告重建路径同样接入两分区（`executor._*_report_payload_from_run`） | `docs/designs/2026-11-09-rocketmq-inspection-design.md` |
| **K8s 集群巡检** | `k8s_verdict.py`（**零 I/O 纯函数判定层**：档位与 verdict 一律现算、不入库，历史重建唯一入口 `derive_status()`；`k8s_workspace_limits_pct` 只有红线档——§4 第 4 条挂号）+ `k8s_collect.py`（编排层：凭据 → 采集 → 判定 → 落库；`K8S_COLLECT_LOCK` 刻意不与 `COLLECTION_LOCK` / `FLINK_COLLECT_LOCK` 共用）+ `collector/k8s_snapshot.py`（T1 清单快照，K8s URL 常量**唯一宿主**，全仓扫 `/apis/` 字面量）+ `collector/k8s_prom.py`（T2 apiserver 服务代理查集群内 Prometheus）+ `collector/k8s_client.py`（**GET-only** HTTP 客户端，可注册方法集合有守卫测试）+ `collector/k8s_auth.py`（认证 provider，token 不进 argv/日志/报告）+ `k8s_models.py`（清单 JSON → 判据字段纯解析，**解析即脱敏**）+ `dao/k8s_clusters.py`（集群 CRUD + `k8s_check` **只存命中集**无 verdict 列 / `k8s_metrics` 只装裸值）+ `web/routes_k8s.py`（页面 / 写操作 / API 三段）+ `core/report.py` 的 `k8s_report` 可选参数（K8s 集群巡检分区）；报告重建路径同样接入（`executor._k8s_report_payload_from_run`） | `docs/designs/2026-11-12-k8s-cluster-inspection-design.md` |
| **CMDB 资产台账** | **定位 A 纯引用层**：`dao/cmdb.py`（`cmdb_asset` / `cmdb_relation` 读写，scope 第一参数）+ `cmdb_ledger.py`（**`ASSET_SOURCES` 类型注册表是 `asset_key` 语义分型（host=ip、其余=源表 id）的唯一实现**；同步只补缺、悬空 / 未纳管现算、名称不落库）+ `web/routes_cmdb.py`（页面 / 写操作 / API 三段）+ 二级导航「资产台账」入口；台账对六类源资产**弱引用、只读零侵入**——不动巡检模块的表结构与判定口径；两表非追加型、不登记 `retention._TABLES`，变更历史复用 `audit_log` | `docs/designs/2026-11-12-cmdb-asset-management-design.md` |
| **运维待办闭环**（2026-11-13） | `dao/ops_todo.py`（`ops_todo` 表 0029/0030 读写 + `sync_from_run` 批量封装）+ `web/routes_ops_todo.py`（列表 / 认领 / 关闭）+ 二级导航「运维待办」入口；executor 在 `store_run_results` 之后挂 `sync_from_run` + 新行通知（**单向降级**，stopped/skipped 轮不挂）；同对象**至多一行未结**（部分唯一索引 `idx_ops_todo_open`），resolved 后再 fail = 新一轮问题插新行；**本轮 ok 的对象自动关闭**未结行（`resolve_note='巡检已恢复'`、resolved_by 空 = 系统动作；**本轮未出现的键不动**——禁用 ≠ 恢复）；主机**不进**待办（与整轮 verdict 口径一致）；`last_run_id` 刻意无外键（轮次清理后反链 404 可接受）；读 `VIEW_REPORTS` / 写（认领/关闭）`RUN_INSPECTION`（与告警状态流转同权限），关闭必填处置说明、双开页面 stale 认领回 flash 不报错；**新行双通道通知**（飞书 + SMTP，聚合一条，`project_notify.send_project_notice` 公共层 + `ops_todo_notify` 编排；只报忧——自动关闭不通知；12h 抑制**跨行继承**：新行继承同键上一行 `notified_at`，flappy 的 fail→ok→fail 只响一次；通知失败不重试）；自动动作审计 `ops_todo_generated` / `ops_todo_auto_closed`（定时轮次同款 `scheduled=True` 放行，`DETAIL_KEYS` 已登记）；工作台「需要关注」保持派生只读（两处互补） | `docs/designs/2026-11-13-ops-todo-closure-design.md` + `2026-11-13-ops-todo-notify-autoclose-design.md` |
| **OpenAPI Token**（2026-11-14） | `dao/api_tokens.py`（`api_token` 表 0031，**只存 sha256** 照 host_agent 先例，明文只在创建响应出现一次）+ `deps.get_principal` 三件套（Bearer/cookie **双认证**：`Authorization` 头**在场即切换**凭据体系，无效令牌**绝不回落 cookie**；roles/capabilities 走 request.state 缓存）+ `/me` 自助创建/吊销（上限 5 条未吊销）；**只挂 B8/B9 的 3 条 GET 读路由**——写路由（PATCH/POST）保持 cookie + CSRF，令牌**在结构上**发不出写请求；能力 = 属主 rbac/scope 派生（owner 失权令牌即失效）；`last_used_at` 使用痕迹；审计 `api_token_created` / `api_token_revoked`（全局动作，detail 只记名称与**前缀**，明文/哈希不落）；认证失败与 cookie-less 同形态（303 登录页，契约零变化）；`/api/agent/*` 不混通道（自有令牌体系）；**写路由清单刻意不含 /me/tokens\***（全局用户路由不进项目作用域越权扫描——/me POST 改密同一既有口径，语义在 `tests/test_server_api_token.py` 专钉） | `docs/designs/2026-11-14-openapi-token-design.md`；认证契约在 `v1.1-api-spec.md` 认证节 |
| **OpenResty 入口看板**（2026-11-14） | Doris 主链路：`log_query.py` 白名单 `ngx.*` 六条聚合（**带时间段静态过滤段 `_NGX_TIME_FILTER_SQL`，2026-11-20**：`time >= ? AND < ?` 参数恒在、默认全天边界；`DATE_FORMAT` 字面量 `%` 必须 `%%`——单 `%` 曾让小时曲线/峰值分钟静默失败一周，全白名单 mogrify 守卫测试钉住）+ `web/routes_ngx.py`（页面 / JSON，**无写操作段**）+ `core/log_view.py` 的 ngx 装配段（`last_upstream_segment` / `mask_ip` 口径单源）；**lite 数据源**（2026-11-15，无 Doris 兜底 + 两版互核）：`core/ngx_lite.py`（纯函数，**聚合行与 `ngx.*` SQL 逐键一致**，对齐测试钉住）+ `ngx_lite_source.py`（env `IIMS_NGX_LITE_DIR` 共享目录**扫描式零状态**聚合 + 常驻 daemon 线程隔离 NFS hang + TTL 缓存复用 `LOG_CACHE_TTL`、失败不缓存、key 含时间段）+ 同页 `?source=lite\|doris` 自动回退（D-L2：有 Doris 用 Doris）+ 手切；日内时间段两版同语义（lite 在 source 层按 ISO 串字典序过滤，设计稿 §4.5；`core/ngx_lite` 零改动），「平均每分钟请求」分母随窗口走（`window_minutes`）；每张卡脚注「仅经入口流量」（R9）、lite 脚注写明保留 14 天与 p95 精确分位口径差异；首屏不查库**也不扫描** | `docs/designs/2026-11-15-ngx-lite-dashboard-design.md` / `docs/plans/2026-11-14-openresty-access-dashboard-planning.md` |
| **接口调用分析看板**（2026-11-17） | 夜间跑批聚合 Doris `demo_db.log_record` 的 Call API 行：`api_call_stats.py`（编排 + `merge_stats`/`day_summary`/`rank_rows` 纯函数）+ `log_query.py` 白名单 `api.call_stats` / `api.failure_stats`（正则已用生产 20261116 全天验证；**raw string 双反斜杠**、LIKE 的 `%` 写 `%%`、LIMIT 参数刻意叫 `max_rows` 避开 `_norm_params` 的 DETAIL_LIMIT 夹紧）+ `dao/log_api_daily.py`（`replace_day` 先删后写幂等，`api=''` 的空路径组刻意照存）+ `web/routes_api_stats.py`（页面 / 写操作两段，**首屏零 Doris**）+ 二级导航「接口调用分析」（第 14 入口）+ scheduler cron `api-call-stats-tick`（03:10 聚合上一天，错开 2:30 清理）+ self_check C6（项目列 `api_daily_last_error`，25h 窗口）/ C7（整轮失败全局键）；迁移 0032；**三类数据质量口径进页面脚注**：空路径 40%+ 不进排名、err/failure 两类失败信号互补不合并（响应码锚定 ms 段之后，不锚会误吃参数 JSON 的业务 code）、p95 为近似分位；**首版无阈值不定级不接告警**（§4 第 4 条挂号原则：将来加分档必须先登记唯一来源） | `docs/designs/2026-11-17-api-call-stats-design.md` / `docs/prompts/2026-11-17-api-call-stats-prompt.md` |
| **数据同步对账**（2026-11-18） | MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账：`sync_check.py`（编排 + `reconcile_window`/`checksum_sql`/`table_verdict` 纯函数）+ `dao/sync_check.py`（`sync_pair` uuid 主键链路 CRUD + run/明细，**scope 第一参数**）+ `web/routes_sync_check.py`（页面/写操作两段，**首屏零源/目标库**，投影掉密文）+ 二级导航「数据对账」（第 15 入口）+ scheduler `sync-check-tick`（60s tick + `due_sync_checks` 纯函数，项目级时刻默认 03:30）+ self_check C8（`sync_check_fail:{slug}`）/ C9（全局键）；迁移 0033；**四条承重口径**：窗口是滚动 24h 两端内缩缓冲（连续不重不漏，`test_window_is_contiguous_without_gap_or_overlap` 钉住）、校验和 `BIT_XOR(CRC32(CONCAT_WS(...)))` 行序无关 + NULL 哨兵 `CONCAT(CHAR(1),'N')` + 浮点列排除、**DTS 不是 MySQL 原生复制**（`SHOW REPLICA STATUS` 看不到，延迟只看水位差；`db_replication_lag` 口径不适用）、**全程只读**（SELECT-only + 表名列名白名单 `quote_ident`）；阈值唯一来源 `core/config.py` 的 `SYNC_CHECK_*`（§4 第 4 条已挂号）；对账不进巡检轮次/报告、不接告警引擎；`sync_pair.source_instance_id` 与 `sync_check_run.pair_id` 刻意无外键（删实例/链路不静默带走配置与历史，`pair_name` 冗余列保可追溯）；追加型两表已登记 retention 两处；**轮次历史可按对账目标日筛选**（`?day=YYYY-MM-DD`，2026-11-20：只影响历史列表、不动 current_run 明细，非法日期当"没筛"，明细链接携带 day） | `docs/designs/2026-11-18-dts-reconciliation-design.md` / `docs/prompts/2026-11-18-dts-reconciliation-prompt.md` |
| **慢 SQL 深度分析专题**（2026-11-19） | 在既有慢 SQL 链路上增强「统计 + 归因 + 优化建议」+ **可选** AI 一键生成：采集侧 `db_checkers._SLOW_SQL_COLUMNS` 追加 5 个 perf_schema 信号列（`SUM_NO_INDEX_USED` / `SUM_NO_GOOD_INDEX_USED` / `SUM_SELECT_SCAN` / `SUM_SORT_ROWS` / `SUM_CREATED_TMP_DISK_TABLES`，Doris 无对应口径→None 不可得）+ `SlowSqlEntry` 末尾追加同名字段（老轮次 detail_json 缺键自动 None，落库/还原 `asdict`/`**entry` 成对无需改）；`core/slow_sql_attribution.py`（**纯函数归因唯一实现**：8 类标签，证据不足标「其他」、疑似类标「疑似待 EXPLAIN」、MySQL 专属信号 None 时不输出对应标签）+ `core/config.py` 的 `SLOW_SQL_*` 判据常量（§4 挂号）；`dao/slow_sql_history._recent_entries` 透传证据字段；`reporter/slow_sql_special.py` 加「统计总览 / 归因分布 / 优化建议」三段 + 明细归因列（自包含 HTML 无 JS、全文 escape 截断）；`core/report.py` 日报与专项报告**共享归因逻辑不共享 markup**。AI 接入（C 形态，默认关闭 `IIMS_AI_ADVICE_ENABLED=0`；**2026-11-22 起 provider 配置统一走 `llm_gateway` 的 `IIMS_LLM_*`**，本包只留形态闸门与展示条数）：`iims_server/llm/`（提示词构造 + JSON 校验 + 文本脱敏纯函数，HTTP 出口统一走 `llm_gateway`，不再自带第二套 HTTP/配置；core 绝不 import）+ `dao/ai_advice.py`（`ai_slow_sql_advice` 表 0034，幂等键 `scope+digest+input_hash`，登记 retention 90 天）+ `executor._schedule_ai_advice`（daemon 线程 fire-and-forget、自开连接、吞异常、不碰 verdict/锁）；模型**只收脱敏后查询文本不连库**，JSON schema 校验后才落库，失败降级为规则化建议，留痕 model/prompt_version/input_hash 不含凭据；`routes_slow_sql` 两个只读 GET（ai-status / ai-advice）。**刻意不做**：不读 slow.log、不进时序、不改 verdict/warnings、不自动执行任何建议 | `docs/prompts/2026-11-19-slow-sql-analysis-topic-prompt.md`（本特性完整规划稿） |
| **数据库表空间统计**（2026-11-19） | MySQL / Doris 随巡检一并采集表记录数与存储空间（只读、不改 verdict）：`db_checkers._collect_table_stats`（**一条明细查询两个维度**——Python 求和出汇总 + 切 TopN；SQL 取原始字节不 ROUND；统计范围与 `_collect_capacity` 完全同 WHERE 分支；`_TABLE_STATS_SQL_MYSQL`/`_DORIS` 两份常量，Doris 无 DATA_FREE 碎片口径不抹平）+ `db_models.TableStatEntry`（三态 None 语义，None→「-」绝不 0 冒充）+ `DbCheck.table_stats` / `table_stats_total`（TopN 明细 + 表总数，随 `item_result.detail_json` 落库、`_db_report_from_rows` 按类定义派生白名单还原，**成对改**）+ `core/report.py` 的「表空间明细」区（与慢 SQL 区块同构：分组 + `.grid`/`.slow-sql` 复用零新样式 + CSS-only 折叠块；**列集动态**——有任一 DATA_FREE 才渲染碎片列，报告层不看 kind；汇总 `metrics["表统计"]` 走 `_db_card_rows` 自动铺排）+ **Web 一览页第 16 入口**（`routes_table_stats.py` 页面+JSON 两段、GET-only 无写操作段、`table_stats.html`，读 `latest_completed` 的 item_result 快照——**首屏零真库**；坏形状还原单源 `db_models.table_stats_from_detail`、值→文本单源 `core/table_stats_format`，与日报共用谁都不许另写一份）+ `DB_TABLE_STATS_TOP_N=20`（展示条数非阈值，§4 第 4 条原则）；失败 = messages 记原因 + `metrics["表统计"]="明细不可得：原因"`（分区不静默消失）；**刻意不做**：不进时序（不填 prometheus_metrics）、不接告警、不建历史表、Web 端零新增（`_format_metrics` 自动拼接 1 个新 key） | `docs/designs/2026-11-19-db-table-stats-design.md` / `docs/prompts/2026-11-18-db-table-stats-prompt.md` |
| **大模型 AI 解读**（2026-11-19） | 接入层 + 解读层三件套（近期档，D1 已拍板立项）：`llm_gateway.py`（**全仓唯一** LLM HTTP 出口——2026-11-22 起慢 SQL AI 建议也统一走此出口，2026-11-22 晚起 provider **装配**统一走 `llm_settings.resolve_config`（页面优先、env 兜底，见「大模型供应商界面配置」行），`IIMS_LLM_*` 五变量是 env 兜底原语、`chat()` 支持按链路覆盖 temperature/max_tokens；OpenAI 兼容 `/chat/completions` + Anthropic Messages `/v1/messages`（`LlmConfig.api_format` 分派），vLLM/Ollama/公网 API 通吃；env `IIMS_LLM_BASE_URL/_API_KEY/_MODEL/_TIMEOUT_SECONDS/_REDACT_PROFILE` **按调用时读**——`BASE_URL` 空 = env 路径未配置（全站是否关闭由 `resolve_config` 四级装配判定）；失败**不重试**、七类中文原因、`_TRANSPORT` 注入点供离线测试、API key 绝不进日志）+ `llm_redact.py`（出网脱敏两档唯一来源：`public` 默认保守——自由文本键整体剥除 + 对象名代称化（别名映射只留内存）/ `internal` 内网保留全文；凭据类键两档结构性剥除，第二道纵深）；`ai_advisor.py`（S1 `generate_run_summary`：executor worker 在报告写盘**之前**同步生成、烘进自包含 HTML，重建视图 `/runs/<id>/report` 从缓存行还原同一区块——耗时面上限=gateway 超时，与 `AGENT_REPORT_WAIT_SECONDS` 同款已接受取舍；S2 `interpret_alert`/`interpret_todo`：页面点按 + **24h 同键缓存**（ok/unavailable 同样生效），同键历史经新 DAO `list_same_key` 取 `resolve_note` 语料）+ `dao/ai_interpretation.py`（迁移 0034 追加型缓存，`run:<id>` ref_key **刻意无外键**，retention 两处登记）+ `web/routes_ai.py`（唯一端点 `POST /projects/{id}/ai/interpret`，`VIEW_REPORTS`，D6 拍板**不进通知链路**，不写审计——纯缓存写入非状态变更）+ `core/report.py` 的 `ai_summary` keyword-only 分区（**None = 整段不出现、输出与旧版逐字节一致**，样式条件拼接、绝不碰页脚字符串——share.py 正则抠数红线）；**AI 只做解读层的四条红线**：不参与 verdict/阈值判定、不写回巡检/告警/待办任何判定字段（专测钉住）、区块带「AI 生成」标识 + 免责脚注、AI 输出照常转义；`test_server_scope.py` 的 INTERNAL_ALLOWED 已收 `ai_advisor.py`（S1 后台路径） | `docs/designs/2026-11-19-llm-aiops-gateway-design.md` / `docs/plans/2026-11-18-llm-aiops-planning.md` / `docs/prompts/2026-11-18-llm-aiops-planning-prompt.md` |
| **大模型供应商界面配置**（2026-11-22） | 把 LLM provider 配置从纯环境变量升级为**页面优先、env 兜底**（2026-11-20 提示稿的多供应商扩展实现，D1/D2/D4 沿用其拍板）：迁移 0038 建 `llm_provider` / `llm_model` 两张**全局**配置表（upsert 型、不登记 retention）+ `project.llm_model_id` 项目级选择列（**刻意无外键**，与 user.default_project 同款：模型被删时静默失效回落，删供应商/模型同事务清引用）；`llm_settings.py` 的 `resolve_config(conn, project_id)` 是**唯一装配点**——四级：项目选择 > 全局默认（`llm_model.is_default`，部分唯一索引兜底至多一个）> env `IIMS_LLM_*`（`llm_gateway.config()` 保持 env-only 原语不动，存量部署**零行为变化**有回归测试）> 未配置（可操作中文给两条路径）；API Key 密文走 secretstore，AAD = `record_aad(<provider id>, GLOBAL_AAD_SCOPE)`（`"__global__"` 是 slug 校验永不可能的保留值，**上线后永不可改**——改了已存密文全解不开）；模型条目照截图字段全集（模型 ID / 上下文窗口 / 最大输出 Token / 输入类型 / 模型能力 / 推理等级 / 推理参数映射）——**只有**模型 ID 与最大输出 Token 进行为（后者填了会作为 `max_tokens=None` 链路的输出上限，Anthropic 路径再兜 `ANTHROPIC_DEFAULT_MAX_TOKENS=4096` 补协议必填缺口），其余是展示型留痕、不进任何判定；全局设置页 `/settings/llm`（`routes_llm_settings.py`，侧栏「模型设置」入口）：页面/写操作两段、全部挂 `MANAGE_SETTINGS`（v1.0 预留位的首个使用者、仅超管），API Key 三态（留空=不修改/勾选=清空/填值=加密写入）、明文密文**绝不回显**、测试连接照 `smtp-test` 口径测**已保存**配置；项目页「AI 大模型」卡片（`routes_projects._llm_context` + `POST /projects/{id}/llm`，`EDIT_PROJECT`）：只做**选择**（从全局模型清单里选一个或跟随全局默认），供应商凭据全局只存一份；五个 AI 调用方（ai_advisor×3 / llm.generator / routes_ai 诊断）全部改走 `resolve_config`，`llm/config.py ai_advice_status` 现收 conn+project_id；错误文案中立化（未配置/认证失败同时给页面与 env 两条路径，未配置文案保留 `IIMS_LLM_BASE_URL` 字样）；审计 9 个新动作（`llm_provider_*` / `llm_model_*` / `llm_default_model_set` / `test_llm` / `set_project_llm`）两处键集登记齐全 | `docs/designs/2026-11-22-llm-provider-settings-design.md` / `docs/prompts/2026-11-20-llm-settings-ui-prompt.md` |
| **职责分离（M2）**（2026-12-01） | 三类全局职责 + 审批 + 再鉴别 + 管理投影：迁移 **0041** 建 `user_global_role`（`PRIMARY KEY(user_id)` = 一人一职责）与 `approval_request`（申请/审批/执行共用一行、`payload_hash` 绑定参数、24h 有效），并给 `session` 加 `reauth_at`；`rbac.py` 补 5 个审计能力，`GLOBAL_ROLE_CAPABILITIES` 是 11 项全局能力的唯一来源（`GLOBAL_CAPABILITIES` 只由它并集而来），`can/capabilities_for/scope_for_user` 增加 `strict` 参数——**准备模式保留旧超管短路，强制模式（`mfa_mode=enforced`）旧标志不产生任何能力/范围**（三处一起改，只改 `can` 会留下"列表仍返回全量数据"的洞）；`global_roles.py` 是职责/审批的唯一写入点：申请人/审批人/目标两两不同、最后一名**有效**职责人员（启用 ∧ 已完成 MFA）不可移除/停用/删除、审计管理员不得兼任项目 operator/project_admin、审批执行在**一个事务**里落"申请状态 + 变更 + 审计"（`db.transaction` 不可嵌套，用各 DAO 的 `*_in_tx`）；高风险写路由（账号/授权/绑定许可/职责/审批/项目增删/配置包应用）先过 `deps.require_recent_reauth`（5 分钟，密码 + 当前第二因子；准备模式下未绑定账号仅密码）；`routes_governance.py` 提供 `/admin/duties`、`/admin/approvals`、`/admin/projects`（最小目录，不传全量 Scope、新建不自动授项目角色）、`/admin/identity`；`/admin/audit` 改挂 `VIEW_AUDIT`（既有行为变更：只有系统管理员职责的账号不再有审计入口）；配置包 `merge/overwrite` 逐目标要求 Scope + `EDIT_PROJECT`、任一无权整批拒绝；CLI `duty-grant/duty-revoke/duties-status` 是首次初始化与受控恢复的离线口；验收 R01–R07 见 `tests/test_server_global_roles.py` | `docs/designs/2026-12-01-rbac-separation-design.md` |
| **告警详情慢 SQL 增强**（2026-11-22） | 明细快照 + AI 深度诊断：`alert_engine.AlertTrigger.snapshot_entries`（仅 slow_sql_count 触发器携带当轮 `check.slow_queries`）+ `process_alerts_for_run` 在**未被抑制**的告警落库时同步写 `alert_slow_sql_snapshot`（迁移 0037，`alert_id` 主键 + FK 级联随 `alert_records` 删——**刻意不登记 retention**；后续被抑制的触发不重复写快照）+ `dao/alert_snapshots.py`（读路径 join `alert_records` 复核 scope）+ 告警详情页「触发轮次慢 SQL 明细」区（归因 `attribute_entry` 现算 + 分档 `slow_query_tier` 唯一来源，TopN 口径脚注承重：**条数打满 ≠ 慢 SQL 总数**）+ 「AI 深度诊断」端点 `POST /projects/{id}/alerts/{alert_id}/slow-sql-diagnosis`（`routes_ai.py`，`VIEW_REPORTS`，未配置 `IIMS_LLM_*` 时**零连库**）；**架构口径 = 系统代查证据、模型不连库**：`slow_sql_diagnostics.py` 用实例既有凭据连库只读白名单代查（EXPLAIN FORMAT=JSON 真实 SQL——MySQL 从 `events_statements_history_long/current` 按 DIGEST_TEXT 取、Doris 的 `audit_log` stmt 本身即真实语句；SHOW CREATE TABLE / SHOW INDEX / information_schema 规模估算；标识符过白名单、禁 `EXPLAIN ANALYZE`）→ `llm/diagnosis.py` 组包（逐行 `redact`，**digest 也脱敏**并作缓存/校验键）→ `llm_gateway.chat` → `validate_diagnosis` → `ai_slow_sql_diagnosis` 缓存（幂等键 scope+instance+digest+input_hash，**input_hash 含证据面摘要**，只缓存 ok 行，retention 90 天两处登记）；既有「AI 解读」（告警元数据级）与既有 AI 建议（巡检轮次级）行为不变；诊断不进通知链路、不改告警状态与 verdict | `docs/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md` |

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
fail，中间有 `ok`/`stopped`/`skipped` 就中断）。飞书与 SMTP **双通道**，`email_notify.py`
复用同一策略框架。webhook 与 SMTP 密码都是项目级密文（AAD 绑 slug），
解密后只在内存用一次；**发送失败绝不影响巡检**（结论早已落库）。
`IIMS_BASE_URL` 决定通知里的报告链接前缀（留空则用相对路径）。
监控页 / 项目页有「发送测试通知」按钮（`POST /projects/{id}/webhook/test` 与
`POST /projects/{id}/smtp/test`，均 `EDIT_PROJECT`）——
通知只在异常时才发，配错的 webhook / SMTP 平时看不出来，所以要能当场验证；
CLI 侧同款能力是 `iims-server smtp-set`（部分更新语义，密码走环境变量或交互、**不进 argv**）
与 `smtp-test`。**主动告警（`alert_engine`）的通知是邮件 + 企微两条**：邮件逐问题一封
（`send_threshold_alert_email`，失败重试 3 次、间隔 300s），企微按项目聚合成一条 Markdown
（`build_alert_markdown` + `send_wecom_webhook`，未配 webhook 则静默跳过）；它与轮次异常通知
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

阈值定义与完整口径见[数据库巡检设计文档](docs/designs/2026-09-11-database-metrics-monitoring-design.md)
（§6 采集指标 / §7 阈值）。本节只列**不许违反的**——任何"顺手引入新阈值 / 抹平口径差异 /
把派生结论落库"的改动都是 bug。

1. **容量预警不改变 `verdict`**：`warnings` 只是黄标，`verdict='ok'` + 有 `warnings` 仍是「正常」；
   只有连接失败 / FE 节点不存活 / FE Master 数量 ≠ 1（选主失败或脑裂，Doris）才 `fail`。
   Doris SHOW 命令（FRONTENDS/BACKENDS/PROC）列解析统一走 `_column_value`
   （`cursor.description` 列名定位，真实驱动返回元组行）；口径见数据库指标设计 §6.3。
2. **单向降级**：单个指标查询失败只写 `messages` 并跳过该指标，**不影响可用性结论**
   （用 `_guard(messages, "指标名", gather)` 包住每个指标）。
3. **拿不到的指标不要输出该 key**，也不要用 `0` 或假值冒充；展示统一走 `slow_sql_format`
   （**0 = 不可得 → 显示「-」**）。
4. **每类阈值只有一个来源，别处不许复刻**。数据库容量预警阈值只在 `core/config.py`
   （`DB_CONN_WARN_RATIO` / `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO` /
   `DB_LONG_TRX_WARN_SECONDS`（MySQL 长事务，300s 黄标），**不做逐实例覆盖**）；
   主机展示定级只在 `core/host_thresholds.py`（§4.2）；慢 SQL 展示分档只在
   `core/slow_sql_thresholds.py`（1s 黄 / 5s 红，青黄分界复用采集侧
   `DB_SLOW_SQL_DEFAULT_SECONDS` 换算，**5s 是唯一新增数字**）；主动告警默认阈值只在
   `dao/alert_rules.DEFAULT_THRESHOLDS`——**唯一刻意支持按项目自定义的一档**（v1.1.2 起
   `alert_rules` 表覆盖默认值，页面走 `set_rules` 批量接口；`db_replication_lag` 是秒数
   指标，阈值上限按指标放宽到 86400，其余百分比指标仍 0–100）。新增展示型指标**不要**顺手
   引入新阈值；确需新增，必须登记进上述唯一来源并在本条挂上号。
   已挂号：**RocketMQ 展示定级**（2026-11-11 并入）——唯一来源
   `rocketmq_verdict.DEFAULT_ROCKETMQ_THRESHOLDS`（固定、不可按项目覆盖），告警侧只
   **派生登记「纯阈值」指标**（`rocketmq_pod_restarts_delta` / `rocketmq_warning_events_1h` /
   `rocketmq_nodeport_unreachable`）；三类刻意例外：R20 只有 warning 档（设计 A3：业务
   影响未确认不判红，红档走 `r20_business_impact` 事件直发）、`pv_partition_used_pct` /
   `broker_heap_ratio` 是 `warning_only` 封顶黄（黄档走 `verdict.warning_keys` 直发）——
   三者都不进引擎的阈值比较，登记进 `alert_rules` 就会按 critical 发邮件、与卡片分叉
   （照 Flink `checkpoint_duration_ratio` 先例）；引擎读档走
   `alert_rules.get_threshold_or_none`，缺档整档跳过、绝不靠 80.0 兜底。
   已挂号：**K8s 展示定级**（2026-11-12 并入）——唯一来源
   `k8s_verdict.DEFAULT_K8S_THRESHOLDS`（**固定，`k8s_verdict.verdict()` 不接受
   thresholds 参数**：报告三色不随项目漂，主动告警的项目级覆盖只影响邮件、不跟改卡片色）；
   告警侧**派生登记纯阈值指标**（上限见 `alert_rules.METRIC_MAX_THRESHOLDS` 的 k8s 段：
   超配率语义放宽到 1000.0——承诺量可超可分配量，`k8s_pending_seconds` 秒数放宽到
   86400）；`k8s_workspace_limits_pct` **只有 critical 档**，引擎读它的 warning 档必须
   走 `get_threshold_or_none` 缺档跳过、绝不吃 80.0 兜底。K 码判据表 `K_ITEM_PHASE`、
   fail 键集合 `K8S_FAIL_KEYS` 同样只住 `k8s_verdict.py`（P0 项数话一律引用表，
   不许各处写数字）。**引擎全部读档统一走 `get_threshold_or_none`**（2026-11-13 起，
   含主机三指标与 `_threshold_triggers` 共用路径）；`dao.get_threshold`（80.0 兜底）
   已无调用方，仅保留兼容导出。
   已挂号：慢 SQL **跨轮突增**（2026-11-10）——`DB_SLOW_SQL_SPIKE_RATIO`（×3）与
   `DB_SLOW_SQL_SPIKE_MIN_DELTA`（≥5 条）只在 `core/config.py`，判定实现在
   `core/slow_sql_view.py`（本轮 vs 上轮同 digest 次数，数据源 `slow_sql_history`，
   只写展示文案，不改 verdict、不写 warnings）；与 Doris 按天口径
   （`DB_DORIS_SLOW_SQL_SPIKE_*`）语义不同，不通用、不横比。
   已挂号：慢 SQL **归因判据**（2026-11-19）——`SLOW_SQL_SCAN_SENT_RATIO`（100，高扫描比）、
   `SLOW_SQL_PERSIST_ROUNDS`（3，持续标签）、`SLOW_SQL_ATTRIBUTION_TOP_N`（20，展示条数非阈值）
   只在 `core/config.py`，归因唯一实现 `core/slow_sql_attribution.py`（纯函数）；均为展示型、
   不改 verdict / warnings、不进 alert_rules。AI 生成属展示型增强，默认关闭、不改上述任何口径。
   已挂号：**HTTPS 证书剩余天数**（2026-11-13）——唯一来源
   `dao/alert_rules.DEFAULT_THRESHOLDS` 的 `cert_days_left`（warning 30 是新数字；
   critical 派生 `core/config.py` 的 `CERT_WARN_DAYS`，报告黄标线与告警红线共用
   同一个 7，等值守卫 `tests/test_cert_alerts.py`）。lower-is-worse
   （`value <= threshold`）走 `get_threshold_or_none` 缺档跳过；数据源是内存
   `TargetCheck.cert_days_left`（不读 item_result）；非链路模式「过期 ∧ verdict=fail」
   的目标跳过（轮次异常通知负责该现象），其余 fail 目标照常检测；时序
   scope=`http_target`、scope_id=目标名。设计：
   `docs/designs/2026-11-13-cert-expiry-alerting-design.md`。
   已挂号：**数据同步对账**（2026-11-18，迁移 0033）——唯一来源 `core/config.py` 的
   `SYNC_CHECK_LAG_GRACE_SECONDS`（300，窗口两端内缩缓冲）/ `SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS`
   （600，水位差 warning 档；负值同档）/ `SYNC_CHECK_QUERY_TIMEOUT_SECONDS`（300，对账查询超时）；
   首版不进 `alert_rules`、不接告警引擎（对账是每日一次性结论，差异走只报忧通知）；
   阈值与 verdict 判定唯一实现 `sync_check.table_verdict`，别处不许复刻。
   设计：`docs/designs/2026-11-18-dts-reconciliation-design.md`。
   已挂号：**慢 SQL 告警诊断超时**（2026-11-22，迁移 0037）——唯一来源 `core/config.py` 的
   `SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS`（10，告警详情「AI 深度诊断」系统代查证据的
   单条只读查询超时）与 `SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS`（30，采集总预算）；
   超时预算非阈值、不进 `alert_rules`；证据采集是**只读白名单**（EXPLAIN / SHOW /
   information_schema，禁 `EXPLAIN ANALYZE`、禁 `COUNT(*)`），模型**不连库**——证据面
   （EXPLAIN 摘要 / DDL / 索引 / 规模估算）由系统代查并脱敏后才进提示词；诊断
   input_hash 含证据面摘要（证据变了结论必须重算），缓存键用**脱敏后 digest**
   （Doris digest 兜底形态是 SQL 原文）。唯一实现 `iims_server/slow_sql_diagnostics.py`
   （采集）+ `llm/diagnosis.py`（组包校验）。
   已挂号：**慢 SQL 分析窗口**（2026-11-22）——枚举唯一来源
   `core/slow_audit_view.RANGES`（today / 7d / 30d，与实时审计页共用措辞），默认值唯一来源
   `core/config.py` 的 `DB_SLOW_SQL_WINDOW_DEFAULT`（"7d"）；全局存储 = `app_setting` 的
   `slow_sql_window` 键（写入端点 `POST /projects/{id}/instances/slow-sql-window`，
   EDIT_PROJECT + 审计 `set_slow_sql_window`，全局动作 project_id 留空）；executor 现读后
   经 `run_db_inspection(slow_sql_window=…)` → `check_db_instance` 传给采集层，**core 绝不读
   app_setting**。窗口判定（MySQL `LAST_SEEN` 过滤 / Doris 自然日 cutoff）唯一实现
   `core/db_checkers.py`；窗口内 0 条 + 计数器>0 = 「N 天无慢 SQL」正常空态，不是
   「明细不可得」。窗口不是阈值、不进 `alert_rules`。
   已挂号：**职责分离（M2）**（2026-12-01，迁移 0041）——审批有效期唯一来源
   `dao/approvals.DEFAULT_TTL_HOURS`（24h）；近期再鉴别窗口唯一来源
   `web/deps.REAUTH_WINDOW_SECONDS`（300 秒）；"最后一名有效职责人员"的唯一判定
   `dao/global_roles.is_valid_holder` / `count_valid`（有效 = 启用 ∧ 已完成 MFA）。
   三者都是安全策略常量，**不是指标阈值、不进 `alert_rules`**；强制模式开关沿用
   M1 的 `app_setting.mfa_mode`（不新增第二个 RBAC 开关，两套开关必然漂移）。
5. **面向用户的文案一律中文**，且要可操作（如「未安装 PyMySQL 驱动，请先安装：pip install PyMySQL」）。
6. **口径差异必须写进报告**，不要"抹平"。下面按 §4.1-§4.5 分述（指标 → 阈值 → 主机 → 通道 → 巡检/定时 → 趋势/告警）。

### 4.1 数据库指标口径（MySQL / Redis / Doris）

- MySQL 慢 SQL：`performance_schema` 的**分析窗口快照**（2026-11-22 起窗口可全局配置，
  见 §4 第 4 条挂号）：`LAST_SEEN >= 窗口起点` 只淘汰「窗口内不再执行」的死 digest，
  **存留行的 COUNT_STAR / AVG / MAX 仍是实例启动以来累计**（summary 表无窗口内统计）——
  文案的「近 N 天」指"窗口内仍在执行"，不是"窗口内发生的次数"；按**平均耗时**降序。
- 慢 SQL 归因（2026-11-19）：`core/slow_sql_attribution.py` 纯函数，证据来自 SQL 模板文本 +
  MySQL 专属 perf_schema 信号列（`SUM_NO_INDEX_USED` 等）；Doris 无这些信号 → 保持 None
  → 相关标签（缺索引 / 排序临时表）**不输出**，不抹平口径。证据不足标「其他 / 证据不足」，
  疑似类标「疑似…待 EXPLAIN」。AI 建议（默认关闭）只消费脱敏后的查询文本快照，
  结论不影响 `metrics` / verdict / 分档；无证据不臆断、拿不到不冒充。
- Doris 慢 SQL：`__internal_schema.audit_log` 的**分析窗口**（2026-11-22 起与 MySQL
  共用一套窗口枚举且按**自然日对齐**，默认近 7 天；`DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`
  常量已删，被 `core/slow_audit_view.RANGES` 取代）（按**最慢一次**降序）。
  分组键是 `COALESCE(NULLIF(sql_digest,''), sql_hash)`——生产实测 `sql_digest` 可全为空串，
  此时退到「SQL 原文」粒度（**不是模板**，故 `count` 多为 1、趋势键会随参数漂移，
  见 [评估稿](docs/designs/2026-11-10-doris-slow-sql-inspection-assessment.md) §9.3）；
  模板用 `MAX_BY(stmt, query_time)` 取自组内最慢那一行，`is_internal=0` 排除 FE 列统计采集。
  **新版本审计表提供**平均耗时 / 返回行数 / 客户端 IP / CPU / 内存峰值 / 扫描字节，
  缺列时按「不可得」降级（旧版本文「Doris 不提供平均耗时与返回行数」已作废）。
  审计日志关闭或查询失败必须写 `metrics["慢SQL"] = "明细不可得：原因"`，
  走既有报告通道**显式说明**，不许让慢 SQL 分区整段消失。
  另有「慢SQL突增」按天分布提示（阈值见 §4.4），只写展示指标与 messages，
  不改 verdict、不写 `warnings`（容量预警徽标口径专用）。
- **`performance_schema_digests_size` 用尽**后新语句被折叠进 `DIGEST IS NULL`，
  明细查询按 `DIGEST_TEXT IS NOT NULL` 过滤正好把它滤掉——所以「0 条明细」**不等于**「没有慢 SQL」。
  只有「表在正常记录 + 没有折叠 + `Slow_queries` 计数器为 0」才写「无」；
  计数器 > 0（**哪怕 `long_query_time` 读不到或为 0**）就必须写「明细不可得（原因）」——
  报告里「慢SQL 无」与「慢查询计数 2616」并排出现是自相矛盾（评审发现）。
  「拿不到」的判定只有一处实现（`slow_sql_format.slow_sql_unavailable_note`，只认「明细不可得」前缀），
  报告分区与 Web 面板都调它；**正常的「N 条（最慢 …）」不得被当成采集故障**（假阳性）。
  处置（`TRUNCATE …events_statements_summary_by_digest` 或调大 `performance_schema_digests_size`）
  必须写进**报告可见的文案**（ok 实例的 `messages` 不会渲染）；系统全程只读、绝不代改库。
- 资源指标一律是**数据库自带口径**（Doris = BE 数据盘余量 + BE 进程内存，**非整机**；
  Redis CPU = 累计秒数，**非占用率**）。
- **表空间统计是估算口径**（2026-11-19）：`TABLE_ROWS` 是存储引擎估算值（information_schema
  统计含缓存延迟，可能与真实行数有偏差），明细只存 TopN（`DB_TABLE_STATS_TOP_N`，
  展示条数非阈值）；表级总占用与「数据容量」同口径（DATA_LENGTH + INDEX_LENGTH），
  两个口径并存、各自展示，不合并；None → 「-」绝不 0 冒充；不进时序、不接告警
  （展示型指标，将来要趋势曲线再按第 4 条挂号）。

### 4.2 主机指标口径与阈值（SSH / agent 两条通道）

- `cpu_usage` 来自 `top -bn1`，是**开机以来均值**而非瞬时值；
  `inode_usage` 与 `disk_usage` **只覆盖根分区**；`over_80_partitions` 才是**全分区磁盘**。
- 阈值**唯一来源**：`iims_server/core/host_thresholds.py`（内存 80%；磁盘 >1T 主机 85%、其余 80%；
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
- **令牌哈希随配置包迁移**（v1.1.4，`host_assets[*]` 的 `agent_token_hash` 两键，非空才写）：
  导入端 `host_dao.restore_token` 还原哈希后，已装 agent（持原明文）在新服务器上直接心跳成功、
  零重装——这是 SSH 凭据"不随包迁移"（密文 AAD 绑 ip）之外**唯一刻意开出的例外**
  （哈希不可逆、不绑本机密钥）。导入语义：overwrite/new 以包为准（同哈希 no-op 保运行时痕迹）、
  merge 只填空、键缺失/为空**绝不清空**本地令牌、哈希被别的 (scope, ip) 占用则跳过+计数不失败；
  还原**不切** `collection_method`（方式由包内主机条目经 `replace_assets` 决定）。
  哈希不受 `include_secrets` 控制、不计入 `contains_secrets`；预览/展示件/审计/日志只许出现计数。
  口径见 [docs/designs/2026-11-08-agent-token-bundle-migration-design.md](docs/designs/2026-11-08-agent-token-bundle-migration-design.md)。

### 4.4 巡检与定时（项目级事实）

- **巡检是三合一的**：项目页的「一键巡检」（`POST /projects/{id}/inspect/http`）一次跑齐
  HTTP + 数据库 + 主机，产出一份合并报告。`executor._run_core` 一次调用跑**两个引擎**
  （HTTP 检查项当 `items`、数据库实例当 `db_items`），主机指标另由 `collect_hosts_for_report` 采集。
  `inspection_run.kind` **只决定报告的"主视图"**，不再决定"跑哪个引擎"——
  早先按 `kind` 只跑一个引擎，于是点一键巡检**根本不碰数据库实例**。
- **巡检是全局并发 1**。定时轮次正忙时记录跳过原因，并在 10 分钟宽限窗口内重试。
  调度器根据 `start_run_with_status` 的抢锁结果更新 `inspect_last_run_at`。
  停止请求在采集阶段之间生效，进入告警和报告收尾后返回 409。
- **定时配置**是项目级事实（`project.schedule_enabled` / `schedule_time`）：
  每天到点对**已启用**主机采一次，**服务器在预定时刻没运行就跳过那一次、不补跑**。
  同一个时刻也跑一轮「一键巡检」（`scheduler.runs_due`：HTTP + DB + 主机）。
  两件事共用一份"到点"配置，但 **last-run 各记各的**
  （`schedule_last_*` vs `inspect_last_run_at` / `inspect_last_error`）——共用一列会出现
  "巡检跑了导致今天的采集被跳过"的串台。配置入口有两个（项目页 + 主机监控页）、
  同一个写入端点 `POST /projects/{id}/monitoring/schedule`，卡片 markup 共用
  `web/templates/_schedule_macro.html`。
  **周报定时邮件是第三份独立调度**（迁移 0026，2026-11-13 起）：`weekly_report_*` 五列
  （enabled / day=ISO weekday / time / last_run_at / last_error），配置入口在监控页
  「周巡检报告」卡片（`POST /projects/{id}/weekly-report/schedule`，写入端点在
  `routes_monitoring_forms`）。装配与渲染复用 `weekly_report` / `xlsx_weekly` 纯函数；
  收件人**复用 SMTP 配置的收件人**（刻意不设第二份清单）；窗口 = 上一个完整自然周；
  **失败只记 `weekly_report_last_error` 不重试**（订阅类不适用「只报忧」，但
  「发送失败绝不影响巡检」照旧——tick 全兜底）；错过窗口不补发。
  设计：`docs/designs/2026-11-13-weekly-report-email-design.md`。
  此后还有**第四份**（接口调用聚合，0032，全局 cron 03:10，`api_daily_last_*`）与
  **第五份**（数据同步对账，0033，项目级时刻默认 03:30，`sync_check_last_*`）——
  同一原则：各记各的 last-run、错过不补跑、失败不重试、`self_check` 各有项目级+全局键。
- **服务端自监控**（迁移 0028，2026-11-13 起）：`self_check.py` 每 5 分钟把「库里已有、
  只在页面被动可见」的系统异常（采集失败 / 巡检未成功 / 周报发送失败 / 保留清理失败 /
  告警邮件投递失败）推一条飞书消息——通道是**环境变量 `IIMS_SELF_NOTIFY_WEBHOOK`**
  （D1 拍板：webhook/SMTP 密文都是项目级 AAD 语义，全局凭据存储 v1.3 单独设计；
  未配置时降级为纯落库）。`system_health` 表每检查项一行 upsert（**非追加型，不登记
  `retention._TABLES`**），value_text 语义 =「当前未恢复的异常」（恢复即清空，
  `notified_at` 抑制记录保留）；per key 12h 抑制、**发送失败不写 notified_at**
  （F-04 同款）。**不走 Scope 体系**（系统级全表只读，非 §2.9 的项目作用域查询）。
  结构性盲区如实声明：APScheduler 线程整体死亡时自检 job 同样不跑——调度器活性
  监督是进程外看门狗的事（CLI `iims-server self-check` 退出码 0/1 供脚本当门禁）。
  设计：`docs/designs/2026-11-13-server-self-monitoring-design.md`。
- **定时轮次没有操作者**：`inspection_run.triggered_by` 存 NULL、审计 `user_id` / `ip` 留空
  并以 `detail.scheduled=True` 标记——这是"带 project_id 的审计行必须凑齐 user_id + ip"的
  **唯一例外**（`tests/test_server_audit_secrets.py` 按 detail 标记放行）。
  **刻意不种"系统用户"**：那会让 `iims-server init` 认为库里已有用户而跳过首个超管的创建。

### 4.5 趋势时序与主动告警（v1.1，服务端事实）

- **时序写入时机唯一**：`timeseries.collect_and_store_timeseries` 由 `executor._worker`
  在主机采集与告警检测之后、写报告之前调用；**写入失败绝不拖垮巡检**（try/except 包住，
  单向降级同 §4 第 2 条）。只有 **float** 值才写：主机指标取每台 `summary`、
  数据库取 `DbCheck.prometheus_metrics` 里可解析为 float 的键。
- **慢 SQL 明细不拆进时序**：明细/分档是累计快照 / 窗口口径（§4.1），与瞬时指标混进同一条曲线就是
  口径混合（契约见 `docs/designs/v1.1-api-spec.md`）；**派生 float 量（条数类，如
  `slow_sql_count`）不受此限**，照常适用上一条「只有 float 才写」规则。
- **告警与展示定级互补、不互替**：`host_thresholds.host_verdict()` 判主机整体结论
  （报告 / 页面上色），`alert_engine` 按 `alert_rules`（默认 + 项目级自定义）判**单指标**
  是否触发 warning / critical 并主动通知。检测范围与 `DEFAULT_THRESHOLDS` 对齐：
  主机磁盘 / 内存 / CPU 三项 + 数据库**主从延迟**一项（`db_replication_lag`，单位秒，
  默认 60/300，2026-11 起；数据源 `DbCheck.prometheus_metrics`，对象标识 `host:port`，
  复制线程断不走告警引擎——那已把整轮判 fail，归轮次异常通知链路）；
  + HTTPS **证书剩余天数**一项（`cert_days_left`，warning 30 / critical 派生
  `CERT_WARN_DAYS`，lower-is-worse，2026-11 起；数据源内存 `TargetCheck`，对象标识
  目标名；「过期 ∧ verdict=fail」跳过——轮次异常已负责）；
  `db_connections` 是存量档位，引擎未接入、规则页不展示。
- **MySQL 主从探测语句按 `VERSION()` 分派**（2026-11 起）：MySQL ≥ 8.4 用
  `SHOW REPLICA STATUS` + `Replica_*` 新列名（8.4 移除了旧语句与旧列名别名），
  MariaDB / 5.7 / 8.0.x / 解析失败一律旧语句旧列名；**prometheus key 保持旧名**
  （已进时序，改名断曲线）。8.4 默认禁用 `mysql_native_password`，连接报错含该插件名时
  `db_checkers._describe_error` 输出可操作处置文案。
- **告警状态流转**：`pending → acknowledged → resolved`；读走 `VIEW_REPORTS`、
  写（含批量）走 `RUN_INSPECTION`，JSON API 契约锁定在 `v1.1-api-spec.md`
  （错误格式 `{"error": {"code", "message"}}`，写路由全部 `check_csrf`）。
- **分级保留清理**（`retention.py`）：`metric_timeseries` / `host_metrics` / `slow_sql_history` /
  `flink_check` / `flink_metrics` / `zk_metrics` / `rocketmq_check` / `rocketmq_metrics` /
  `k8s_check` / `k8s_metrics` / `log_error_snapshot` / `log_api_daily`（0032）/
  `sync_check_run` / `sync_check_table_result`（0033）
  90 天、`alert_records` / `inspection_run` 180 天、`audit_log` 365 天；`approval_request`
  （0041）的已终结行（executed/rejected/expired）也按 365 天清理。清理任务先将到期
  的 pending 标记为 expired 并写审计，过期记录按实际到期时间起算。审批表单独清理。
  每天凌晨 2:30 由
  `scheduler` cron 触发，**每批 `_BATCH_SIZE` 行逐批提交**（WAL 下大 DELETE 会长锁阻塞读）；
  `item_result` 靠外键级联随 `inspection_run` 删。**`flink_check` / `rocketmq_check` 的
  `run_id` 刻意无外键**（轮次清理不级联带走它们），所以必须单独登记进 `retention._TABLES`——
  新增"每次巡检写一行"的追加型表时同理，漏登记就是只增不减。90 天后旧轮次的**重建**报告
  不再含这两类分区（与 `slow_sql_history` 同款取舍），磁盘按日文件不受影响。清理审计行没有
  操作者——与定时轮次同一例外口径（project_id 为空的行不要求 user_id + ip）。

7. **行结果可能是字典也可能是元组**（PyMySQL 普通 cursor 返回元组、DictCursor 返回字典）：
   按列名取值用 `db_checkers.cell`（按名优先，非字典行自动回退位置索引）/ `db_checkers.row_field`，**不要**用 `row[index]`；`_row_number` 是 core 内部名，服务端不要 import。

---

## 5. 界面层约定（已移除，历史占位）

2.0.0 起桌面 GUI 已整体移除，本节不再有现行约定。保留编号仅为历史设计文档引用不失效。

从 1.x 继承、对服务端**仍然成立**的两条：

- **报告文件名只用 `core/report.py` 的 `report_filename()` / `report_date_of()`**，项目名拼进文件名前
  必须过 `safe_name_component()`（别处另写正则会导致历史报告列不出来）；
- **配置包里的口令不进 argv、只写加密**，服务端导入仍走 `iims_server/bundle_import.py`。

Qt 信号、离屏冒烟、表格分组配色等桌面专属约定随代码一并删除，不再适用。

---

## 6. 常用命令

```bash
# 安装（可编辑）；⚠️ **新增 Python 子包必须同步 pyproject.toml 的 [tool.setuptools] packages**：
# 漏掉不会报错，只会让**非 editable** 安装（Docker 的 pip install '.[server]'、真实 wheel）
# 静默缺包、运行期才 ImportError（iims_server.collector / .reporter 就这么漏过一次）。
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'   # 服务端（无 Qt，需 3.11）

.venv311/bin/python -m pytest -q                        # 全部测试（离线）
.venv311/bin/python scripts/smoke_server.py             # 服务端冒烟（真 uvicorn + 真 HTTP）
.venv311/bin/python scripts/smoke_docker.py             # Docker 镜像冒烟（需先起 compose）
.venv311/bin/iims-server --help                         # 唯一入口（2.0.0 起无独立 CLI）

# 浏览器自动化车道（**opt-in**，默认套件不含它 —— 缺 Chromium 时用例 skip 而不是红）。
# 真 Chromium 打真 uvicorn；四条硬约束（子进程 env / IIMS_COOKIE_SECURE=0 / 绝不连真目标 …）
# 与踩坑清单见 docs/dev/browser-testing.md。用 -m "not browser" 排除它。
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q

# 主机监控（S5）：冒烟只走到"建主机 / 配凭据 / 下载报告"为止，**不触发真实 SSH 采集**
# （AGENTS.md §2 第 2 条：测试与冒烟绝不连真实主机）。真机采集靠页面上的「立即采集」。
.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q   # 监控页面与 API
.venv311/bin/python -m pytest tests/test_server_ssh_collector.py -q    # 采集层（全部假 SSH）

# 周巡检报告（Excel）：装配 + 渲染 + 下载口（不连真 SSH；模板缺失时报中文错而不是 200）
# 依赖：openpyxl（已在 [server] extra 里；模板随包分发，见 reporter/templates/）
.venv311/bin/python -m pytest tests/test_server_weekly_report.py -q

# v1.1 趋势 / 告警 / SMTP / 慢 SQL 监控 / 总览（全部离线，不发真邮件、不连真 SMTP）
.venv311/bin/python -m pytest -q -k "alert or timeseries or retention or smtp or slow_sql or trend or overview"

# Docker 容器化部署（详见 docs/dev/server-ops.md §7.8）
# 依赖由 pip 从公开 PyPI（或 `PYPI_INDEX_URL` 指定的企业镜像）**在线**装进 builder 阶段；
# 早先"本地 dist/wheels + --find-links 离线构建"的做法已移除，别再往 Dockerfile 里加回来。
docker compose up -d --build                               # 构建并启动（首次 ~3min，再次 <1s）
docker compose ps                                          # 查看容器状态（应 healthy）
docker compose logs -f iims                                # 跟踪服务日志
docker compose exec -e IIMS_ADMIN_PASSWORD='YourPass' iims \
    iims-server init-admin --username admin                # 重置超管（仅当库里无用户时）
```

- 服务端镜像构建走 `scripts/build_and_push.sh`，部署与运维见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)；
  2.0.0 起无桌面打包与图标约定。
- lint 已接入 **ruff**（2026-11-23，配置在 `pyproject.toml` 的 `[tool.ruff]`，规则集 = ruff
  默认集 E4/E7/E9/F，豁免见 per-file-ignores）：提交前跑 `ruff check .`，CI（Forgejo Actions，
  见 `docs/dev/ci-cd.md`）强制。**formatter 未启用**——存量风格已统一，勿借格式化工具大规模重排；
  扩展 lint 规则（I / UP / B…）待存量清零后单独立项，不要凭空发明本仓库没有的检查。

---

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
| [`docs/plans/`](docs/plans/) | **规划 / 实施计划 / 执行报告**：方案发散与取舍分析（头脑风暴稿）、分阶段实施计划、执行 / 核对报告 | 文件名含 `-planning.md` / `-plan.md` / `-report.md` |
| [`docs/prompts/`](docs/prompts/) | **提示词（prompt）**：供 AI 代理 / 专家 / 自动化复用的提示词文本，**生成的 prompt 默认保存在此目录** | 文件名含 `-prompt.md` |
| [`docs/dev/`](docs/dev/) | **开发者文档**：架构、测试、踩坑、运维与部署（入口 `architecture.md`） | 主题命名 |
| [`docs/dev/reference/`](docs/dev/reference/) | **代码参考**：由源码与迁移机械抽取 + 本地模型撰写的现状文档（架构 / 模块 / 接口 / 数据 / 流程），**生成物，不手写** | 组名目录：`architecture` `modules` `api` `data` `flows` |
| [`docs/user-guide/`](docs/user-guide/) | **用户手册**：面向最终用户的操作指南（`user-manual.md` 为唯一现行权威；截图、样式、样例在 `assets/`；旧 HTML 渲染版已归档） | `user-manual.md` 及 `assets/` |
| [`docs/poc/`](docs/poc/) | **PoC 现场证据**：一次性实测的报告、问答原文、业务流程样例与复现脚本；**不代表当前事实**，只用于追查结论依据（配置已迁至 [`deploy/kb/`](deploy/kb/README.md)，可重建的生成物在 `$HOME/.iims-poc/`，不入库） | 文件名含"报告"/"说明"/"样例" |
| [`docs/assets/`](docs/assets/) | **非 Markdown 资产**：建库脚本、建表授权 SQL、公开排除清单等二进制/配置文件；不按"文档类型"硬塞进 designs/plans | `.sql` / `.yml` / `.json` |
| [`docs/_archive/`](docs/_archive/) | **历史归档**：仅供追溯，不代表当前事实；含 `v1.0/`、`orphans-2026-12/`（无人引用的文档）、`v1.0/user-guide-html/`（旧口径 HTML） | — |

**已撤销的分类**（2026-11-23 重构，不要再往这些路径放文件）：`docs/reference/`、`docs/req/`、
`docs/ui/`、`docs/superpowers/`、`docs/exports/`、`docs/workbench/`。

**新增文档的分类规则**：
- 标题含"设计"或文件名含 `-design` → `docs/designs/`
- 标题含"计划"/"规划"/"报告"或文件名含 `-plan` / `-planning` / `-report` → `docs/plans/`
- **生成的 prompt（提示词）→ `docs/prompts/`**（默认保存位置；即使内容涉及规划，prompt 本体也归入此处，被引用方仍留在各自目录）
- 面向用户的操作手册 / 样例数据 → `docs/user-guide/`（图片、样式、JSON 等归 `assets/`）
- **非 Markdown 的脚本 / 配置 / 数据样本**（建库 SQL、排除清单 yml 等）→ `docs/assets/`；不要塞进按文档类型分类的目录
- **一次性的 PoC / 实测证据**（不代表当前事实、不承担规范作用）→ `docs/poc/`；能沉淀成规范的另写进 `docs/dev/` 或 `docs/designs/`
- 开发约定 / 运维口径 → `docs/dev/`
- **代码现状参考（自动生成）→ `docs/dev/reference/<组>/`**：走 `scripts/docsgen/`，不要手写同名文档；
  改完代码按 [`docs/dev/reference/README.md`](docs/dev/reference/README.md) §三 重跑对应组并跑 `verify.py`
- 失效文档**归档不删除**：移 `docs/_archive/` 并在 `docs/_archive/README.md` 登记一句去向

**公开仓口径**：`plans/`、`prompts/`、`_archive/` 整目录及全部含内部信息的文件不进公开仓，
排除清单见 `docs/assets/2026-11-23-public-exclusions.yml`（内部文档，orphan 公开分支生成时消费）。
提交文档改动前可跑 `python3 scripts/check_doc_links.py` 校验相对链接（范围与口径见脚本头注释）。

### 8.2 文档同步原则

- **实现与文档必须同步**：新增指标 / 改变口径 / 改变边界时，更新设计文档对应小节
  （§6 采集指标、§7 阈值、§10 界面、§12 测试策略）。
- 本文件保持精炼：细节写进顶部「子文档」表里的 `docs/dev/` 文档，本文只留约定与索引；
  改了影响约定的代码就顺手改本文，否则下一个代理会按过时约定行事。

<!-- aoci:begin -->
## AOCI 仓库认知

AOCI 为本仓库维护一个稳定、可版本化、可增量更新的仓库级认知层，供模型跨任务复用对系统的理解。

`aoci.txt` 是面向模型的结构化认知索引。它以每个受管理文件、数据库表或其他受管理对象一条独立 Entry 的方式，用符号标签与 F/R/A/S 语义表达对象的核心职责、重要关系、对外契约，以及理解或修改系统时必须知道的非显然约束和设计决策。

Header、目录段和全部 Entry 共同组成完整仓库索引，可以覆盖前端、后端、配置、数据库结构及其他受管理内容。受管理内容发生变化时，通常只需维护受影响的认知条目，不需要重新生成整个索引。

AOCI 提供系统架构、对象职责、重要关系、对外契约和关键约束的高密度视图。

### 工作原理

AOCI 采用“模型生成、模型读取”的认知闭环。

Header、Entry 和 Curation 语义的创作只按当前机器签发的 Plan 与实时 Guide 执行；由 Host 模型基于当前绑定证据独立完成。

Entry 的语义必须来自模型对真实证据的理解。不得仅依据路径、文件名、扩展名、AST、符号列表、依赖扫描、正则、固定模板或规则引擎推导、预填、拼接或改写索引语义。

对 Fresh Bootstrap，只按当前机器签发的 Plan 和实时 Guide 执行。当它们要求创作时，Host 模型创作 Root、Meta、Tag 和 F/R/A/S，提供 authoring-run 声明，并把它绑定到 Plan、Evidence 与完整 Candidate。不得要求 AOCI 填写 `origin=host_model`、制造 Receipt 或把程序生成的 Framework 当作语义。本文件不自行重建 Onboarding 流程。内部批次不是用户决策；只有遇到既有批准边界或真实的安全、漂移、CAS、Recovery 条件才停止。

### 最小使用入口

- `aoci_rules`：取得当前AOCI版本的会话运行合同。
- `aoci_overview`：建立或恢复本仓库的完整认知。
- `aoci_maintain`：受管理对象达到最终稳定状态后检查认知是否需要维护。
- `aoci_update_entry`：提交与当前证据和源码摘要绑定的完整语义更新批次。
- `aoci_report`：仅当当前布局和工具状态支持时，在证据不足、无法可靠生成语义时登记待办，不猜写。

其他MCP工具、CLI命令、参数和专项流程，以当前工具说明、Guide和 `--help` 返回内容为准，不在本文件中重复完整手册。

本区块只规定仓库接入、认知使用和收尾原则。`aoci_rules` 承载当前会话合同，Guide实时输出承载当前Plan的执行顺序与停点，工具Schema、Spec和Validator承载机器结构与判据；Prompt、Description、README和静态文档不能覆盖这些机器事实。

### 建立、生成和恢复认知

1. 每个新的 Agent Run 开始时，应先判断：

   - 本仓库是否已经存在可用的完整AOCI索引；
   - 当前上下文中是否已有与本仓库根、当前索引版本和当前AOCI服务相匹配，并且模型仍可可靠使用的完整仓库认知。

2. 仓库已经存在可用的完整索引，但当前Run没有可靠完整认知时，先调用 `aoci_rules`，再调用 `aoci_overview`。

   完整认知仍可靠时直接复用。局部不确定本身不要求机械重读系统全貌。

   本Run从已知Host上下文压缩恢复时（包括宿主注入的压缩摘要），必须把此前模型认知视为不可靠。压缩handoff不得保留或摘要正式Whole-Index，也不得保留或摘要任何Overview Header、Entry、Chunk、Challenge或Attestation正文；只能保留安全续接所需的receipt身份、未完成write或Recovery状态，以及立即重载指令。复制进handoff的Whole-Index语义或receipt不能证明恢复后模型的当前认知可靠。若当前上下文已无法可靠保留运行合同，先调用 `aoci_rules`。继续业务任务前，使用 `refresh_reasons=["context_compaction"]` 和新的 `refresh_event_id` 调用普通完整Whole-Index `aoci_overview`（不设置 `check_only` 或设为false）；不得使用 `check_only` 或认知probe。原样跟随每个 `next_cursor` 直到 `completed=true`，确认交付，并且只基于新交付正文提交一次Attestation。完成这次新的完整传输后，即使Attestation为partial或fail也消费该generation，并按既有合同继续source-bound任务，不再自动调用第二次Overview。

   AOCI可以针对 `context_compaction`、项目 `cognition_refresh_threshold` 下的机器 `semantic_threshold` 或主要 `phase_transition` 提供checkpoint与认知状态事实。只需要这些紧凑事实时使用 `check_only=true`；这些事实只向Agent提供建议，不替模型决定是否需要系统全貌。

   Agent显式调用普通 `aoci_overview`（未设置 `check_only` 或为false）时，只要能形成一致的CognitionSet，AOCI必须完整交付请求scope。不得因为已有receipt、阈值未达到或没有待处理刷新原因而抑制正文。正式认知Dirty或Stale时仍交付正文，但必须标记不可靠。存在未决恢复或无法形成一致snapshot时失败关闭，不返回混合正文。

   普通Overview返回 `continuation_required=true` 时，必须原样提交 `next_cursor` 并自动继续到 `completed=true`。不得询问用户、开始业务任务或给出阶段性系统结论。Host截断、缺块、重复、乱序、cursor失败、Index变化或`chunk_tokens`变化时停止本次认知链。Attestation完成前不得用Memory、源码、Spec、`aoci.txt`、历史会话、scope、search或Entry读取修补或补充Whole-Index认知。Challenge ordinal是正式Entry序列中的1-based位置；Header内容、注释、空行、Section/Overview/Chunk Marker、Receipt与Metadata均不计数，Chunk Receipt ordinal使用同一序列。Attestation必须原样回绑本次Challenge发布的当前`index_sha256`、`entry_sequence_sha256`与`entry_count`；旧Index、旧Entry序列、旧数量或旧Attestation均无效。完整链结束后只正式提交一次既有模型认知Attestation；同一响应只允许一次不改变语义答案的JSON Schema或字段格式修正。对象、Tag或F不匹配即失败且认知吸收不确定，不得语义重试或旁路补答。首次认知失败时还不得执行Root/Meta、Migration、全局布局或其他未重新绑定的系统级决策。上下文压缩刷新若传输完整、认知身份不变、治理对齐且没有Recovery或第三方冲突，即使Attestation为partial或fail也消耗该refresh generation，并继续原任务，不再自动重读Overview。`system_mastery_percent`只自评系统框架——架构、职责、强关系、稳定外部契约以及高熵安全和维护约束——不表示完整实现或运行实况知识；机器索引覆盖率必须分开。默认只向用户输出由本次真实覆盖率、Challenge、块数、Token和掌握度生成的规定成功或失败一句话。Host截断时提示用户把 `overview_delivery.chunk_tokens` 设置为更小的合法值后重新开始，不得自动修改。

   加法认知等级必须与严格证明字段分开解释。`delivery_verified`表示已加载Index且Host交付已确认，但完整认知验证仍未完成；应表达为“已加载且交付已验证”，不得描述为“没有认知”或“没有理解系统”。`cognition_verified`要求Attestation通过（Challenge至少80%的ordinal完全正确且对象身份至多失手一处），`cognition_governed`还要求治理对齐。通用完整读取失败句只用于真实交付故障。

   当Overview响应包含可选`cognition-state/v2`投影时，必须分别解释各维度。其Level止于`model_cognition_usable`；`strict_attestation_verified`、`governance_aligned`与`current_system_cognition_reliable`都是独立状态，绝不参与该Level。ordinal、对象身份、Tag或核心F不匹配可以导致严格Attestation失败，而模型认知仍然可用；不得仅凭这种不匹配就宣称模型没有理解系统。只有`current_system_cognition_reliable=true`允许无保留地声称当前完整系统认知可靠。投影缺失时继续使用上述Legacy解释。

   普通的只读审计、分析、检查、不修改代码或不提交、不push，不自动等于严格零写入，也不改变上述认知有效性判断。Codex Memory和历史Skill只能辅助恢复经验、用户偏好与调查方向，不能替代与当前仓库根、索引摘要、AOCI服务身份和认知范围匹配的当前认知收据；项目AGENTS和当前AOCI身份在AOCI状态上优先于历史Memory。

   只有用户明确禁止Ledger、元数据、`.aoci`运行资产及任何文件写入时，才按严格零写入处理。若必要的认知建立与该边界冲突，必须报告冲突并请求用户裁决或建议使用隔离副本，不得静默以Memory替代当前仓库认知。

3. 仓库没有可用的完整索引，或当前只有最小骨架、Header不完整、Entries未完成、必要Curation尚未裁决时，如果需要建立正式完整AOCI索引，先取得 `aoci_rules`，然后进入当前AOCI Guide。由Guide依据仓库真实状态决定下一阶段并完成必要安全步骤。

   `aoci_maintain` 不替代索引建立流程。

   不在本文件中自行重建或硬编码完整索引生成状态机。

4. 在长程任务中，模型负责保留当前认知收据并正确使用刷新门禁：

   - Host报告上下文压缩或模型已知系统全貌丢失时，执行上述强制 `context_compaction` 重载规则；AOCI不能自行推断Host事件；
   - 进入真正的主要阶段时声明 `phase_transition`，不得把函数、测试运行或小步骤当作阶段；
   - 在有用的稳定检查点通过 `check_only=true` 取得机器语义计数；
   - 除已知压缩的强制重载外，由Agent判断当前任务是否需要再次显式获取指定scope或完整Overview；
   - 在维护和对齐完成前，保留AOCI报告的Dirty或Stale可靠性状态。

### 任务收尾与认知维护

5. 纯只读问答、分析、版本核验，或没有产生受AOCI管理对象变化的任务，不需要调用维护工具。当前AOCI版本是任意`aoci_overview` check_only或`aoci_maintain`响应里的`cognition_receipt.mcp_service_version`；二进制路径是项目`.mcp.json`里的`command`，CLI不必在PATH上。

6. 发生受AOCI管理对象变化时，待其达到本次任务的最终稳定状态后，只调用一次 `aoci_maintain`。不要在每次中间修改后逐文件维护。

7. 若维护结果返回真实语义候选，Host 模型必须基于每个候选绑定的对象和必要证据，独立创作完整标签与F/R/A/S更新。通过 `aoci_update_entry` 一次提交当前机器签发批次的完整候选集合，同时原样保留每项 `source_sha256`、`candidate_id` 与对应domain批次身份。`max_entries`只限制单次请求和原子事务，不限制logical plan、Whole-Index或Managed Scope。`remaining`非零时，在当前批次成功Apply后重新调用Maintain并从新preimage继续；绝不能为满足transport上限缩减Index覆盖或自行截取返回批次。

   没有足够证据且当前布局支持 `aoci_report` 时，使用它而不猜测、套用模板或为消除待办而生成缺乏证据的认知。

8. 必须遵守工具返回的结构化状态和安全边界：

   - `repair_required`：只修复明确命中的候选，再重新提交当前机器签发的完整批次；
   - `stopped`：结束当前写入尝试并检查 `failed_step`、错误、正式写入证据与Recovery。auto模式下，已证明零写入则记录closure并重新Plan；完整Intent和可证明postimage则Resume；策略要求Rollback且preimage可证明则精确恢复后重新Plan。只有证据不足、第三方正式字节冲突、需要审批或外部动作，或命中其他真实安全边界时，才停止整个用户任务；
   - 冲突、审批、人工裁决、权限和安全信号不得忽略；
   - 已经对齐后不得重复维护或重复写入；`refresh_ready_for_overview` 是checkpoint事实，由Agent决定是否为下一阶段请求普通完整Overview。

   维护完成后如果又修改了任何受管理对象，之前的维护结果失效，应在新的最终稳定状态重新完成收尾。

9. 用户只限制业务文件范围，但没有明确禁止仓库托管资产时，AOCI托管资产可以在收尾阶段为保持认知一致而更新，并应在审计和提交中与业务文件区分。

   用户明确禁止修改 `aoci.txt`、`.aoci`、元数据或任何额外文件时，以用户限制为准，不得写入，并如实报告剩余不一致。

### 专项流程

初始化、完整索引生成、Header生成、Entries生成、数据库结构索引、Curation、人工评审和故障恢复，只按当前AOCI Guide或工具在对应阶段返回的指令、命令和安全停点执行。

不预加载、不猜测，也不自行重建这些专项流程。平台调用方式、请求格式、批次上限、审批规则、索引格式细节和恢复步骤由对应Guide、工具说明、模型Prompt和CLI帮助按需提供。
<!-- aoci:end -->
