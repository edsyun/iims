# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）。它记录的是**当前代码里真实成立的约定**，
不是理想设计。改动代码时若与本文冲突，以代码为准，并顺手更新本文。

本文件只保留**必须知道、且不该被漏掉**的约定；深度内容拆到子文档：

| 子文档 | 内容 |
| --- | --- |
| [`docs/dev/testing.md`](docs/dev/testing.md) | 测试怎么写、假驱动模式、报告断言、离屏冒烟 |
| [`docs/dev/pitfalls.md`](docs/dev/pitfalls.md) | 易踩的坑全表（都真实发生过） |
| [`docs/dev/server-ops.md`](docs/dev/server-ops.md) | 服务端运维要点（目录布局、密钥、备份、nginx 反代契约；S1 骨架，S6 补全） |
| [`docs/dev/design-workbench.md`](docs/dev/design-workbench.md) | `docs/ui/` 设计稿约定与工作台重建 |
| [`docs/2026-09-11-database-metrics-monitoring-design.md`](docs/2026-09-11-database-metrics-monitoring-design.md) | 数据库巡检设计文档（指标口径、阈值、边界） |

---

## 1. 这个仓库是什么

**IIMS（Intelligent Inspection Management System / 智能巡检管理系统）**：连上 VPN 后一键巡检
HTTPS 应用与 MySQL / Redis / Doris 数据库，产出自包含 HTML 日报，可分享到飞书群或微信。

| 形态 | 位置 | 说明 |
| --- | --- | --- |
| 桌面应用（现状主体；v1.0 起冻结，只修 bug） | `iims/` | PySide6 界面：登录 + 选项目 + 两个页签 + 链式「一键巡检」 |
| 命令行 | `iims/cli.py` | 同一套 `core` 引擎，无图形环境可跑（服务器 / cron / CI）；**不校验登录密码**，用 `--project` 指定项目 |
| 服务端（v1.0 起，进行中） | `iims_server/` | FastAPI + SQLite + 服务端渲染：多用户 / 4 角色 / 项目级隔离；**S2 起可在 Web 上配项目与检查项、导入桌面端配置包**，巡检执行在 S3 |
| 设计稿（静态 HTML） | `docs/ui/` | 3 个自包含视觉稿，浏览器直接打开即可看 |

v0.3 起支持**多项目**（一个项目 = 一套 `targets/db_instances/share` 配置 + 一个报告目录）
与**登录门槛**（本地密码哈希；不是加密边界，忘记可在数据目录删除 `auth.json` 重置）。
首次运行会先让用户选**数据存储目录**（`core/storage.py`：配置与每日报告放哪；
选「默认位置」则保持历史布局、不搬动老数据），再由 `projects.initialize_projects()`
**按系统把初始数据拆成多个项目**（内置清单 → 3 个项目，各带自己的巡检项目；
旧配置同样按系统分发，旧文件不删除）。
设计依据：[`docs/2026-09-14-v0.3-implementation-design.md`](docs/2026-09-14-v0.3-implementation-design.md)。

远程 `origin` = `https://git.tcc-cloud.com/tccpsp/psp-iims.git`，**日常提交在 `develop`**（见 §7）。

---

## 2. 硬性边界（违反即视为 bug）

1. **`iims/core` 与 `iims_server` 绝不 import Qt**——只允许标准库 + `requests`/`certifi` + **函数内延迟导入**的
   数据库驱动，因为 `core` 必须能在无图形环境的 Linux / cron / CI 里跑；服务端同理（离线包靠它瘦身）。

   ```bash
   # 提交前自检：应为空输出。规则与 tests/test_server_package.py 的 _QT_IMPORT_RE 一一对应
   # （同一条正则的 grep 版；改了一处就要改另一处，否则文档会教人用更弱的规则）
   grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
     iims/core/ iims_server/ --include=*.py
   ```

   > 为什么不能写成简单的 `^\s*(import|from)\s+.*\b(PySide6|PyQt)\b`：那样既**漏掉**
   > `from iims import ui`（最可能的间接破口），又会把 `from iims.core import auth  # 供 iims.ui 调用`
   > 这种只在行尾注释里提到 Qt 的合法代码**误判**为违规。

   `pymysql` / `redis` 只在 `_open_mysql` / `_open_redis` 内部 import，失败时抛
   `DbDriverMissingError` 并转成中文 `fail`；顶层 import 会让**未装驱动的环境连 `import iims.core` 都挂**。
2. **测试与冒烟绝不连真实数据库、不发真实网络请求**——用
   `check_db_instance(instance, _connect=lambda i: fake_conn)` 注入假连接，或 monkeypatch
   `pymysql.connect` / `redis.Redis`。不要用 SSH、真实实例、真实 webhook 做"验证"。
3. **会落盘的测试必须先重定向数据目录**，否则污染真实用户数据：

   ```python
   config.DATA_DIR = tmp / "data"
   config.REPORTS_DIR = tmp / "reports"
   report_module.REPORTS_DIR = tmp / "reports"   # report 导入期已绑定，需单独改
   db_config.DATA_DIR = tmp / "data"             # db_config 按现值计算路径
   ```

4. **实现规则**：以精简并删除历史冗余代码为荣，以堆砌重复实现为耻。注释用中文。
5. **路径必须按"现值"计算，绝不模块级固化**——所有路径函数在**调用时**读取
   `config.DATA_DIR` / `config.ACTIVE_PROJECT` / `config.REPORTS_DIR`（如 `config.active_root()`、
   `config.scoped_root(base)`、`config.reports_dir()`）。这是**项目作用域**与**测试重定向**共同依赖的约定：
   一旦在模块顶层写死路径，切换项目就会读写旧目录（表现为"切了但数据没变"），测试也无法隔离。
   注意 `db_config.DATA_DIR` / `report.REPORTS_DIR` 是刻意保留的 monkeypatch 点，改动时别删。
6. **配置包写只写加密、口令不进 argv**——`core/project_bundle.py` 的导出**只有加密一种形态**
   （scrypt + AES-256-GCM，信封头作为 AAD），读取端才兼容明文包；CLI 的口令只从
   `IIMS_BUNDLE_PASSPHRASE` 或 `getpass` 取，**绝不接受命令行参数**（argv 在 `ps` 里可见）。
   导入必须走 `projects.create_project()` 落库（唯一写入点；它显式拒绝"已被注册表**或**磁盘上的
   项目/报告目录占用"的 slug），覆盖/合并前必须先备份，`projects.json` 最后一步才写。
   **slug 沿用只有一处收窄例外**：桌面端 / CLI 导入按原约定**重新分配** slug（包里的 slug
   只写进 `source_slug` 供参考）；**服务端导入适配器**（`iims_server/bundle_import.py`）在
   `new` 且 `source_slug` 安全、未被"注册表 ∪ 项目目录 ∪ 报告目录"占用时**沿用**它，否则仍
   重新分配——目的是让从桌面端迁过来的历史报告目录 `reports/<slug>/` 不变成孤儿。它只改适配器、
   不改 `core` 行为。边界与理由见服务端设计 §10.1；**冲突时宁可目录不对齐，也绝不覆盖/继承**。
7. **版本号只有一个来源：`iims/__init__.py` 的 `__version__`**（规则 `x.x.x.buildid`）——
   前三段人定、第四段 buildid 由 `scripts/stamp_build.py` 从 git 提交数派生。
   `pyproject.toml` 用 `dynamic = ["version"]` 读它，三个构建脚本由 stamp 脚本导出变量；
   **不许在构建脚本/文档/其它模块里再写死版本号**。打包产物没有 `.git`，构建号靠
   `iims/_buildinfo.py`（gitignore）注入；开发直跑优先用 git 现算，所以残留的 stamp 不会让版本卡住。
   比较版本一律走 `iims.version_tuple()`（按数字逐段比，字符串比较是错的）。
   平台元数据：Windows 用 4 段（buildid 超 65535 取模）；**macOS 只能 3 段**
   （`CFBundleShortVersionString` 不允许 4 段），应用内仍显示完整版本。
8. **换存储目录只有一个入口：`storage.apply(layout)`**——它同步 config / db_config / report 三处路径。
   新增任何"路径持有者"（新的模块级目录常量）都必须在这里一起同步，否则会出现
   "配置写新目录、报告还写旧目录"的半生效状态。`storage.SETTINGS_DIR`（设置文件的固定位置）
   由 `tests/conftest.py` 的 autouse 夹具统一重定向到临时目录——**新用例不必自己处理**，
   但也不要把它写死回真实用户目录。
9. **行级过滤只在 DAO 层，且 `scope` 必须是项目作用域查询的第一个位置参数、没有默认值**——
   漏传即 `TypeError`，而不是静默返回全部数据
   （`tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default`
   用 `pkgutil.iter_modules` **遍历 `iims_server/dao/` 下所有模块**（`scope.py` 除外——它定义
   `Scope` 本身）里的每个函数，凡带 `scope` 参数就要求"第一位 + 无默认值"——Task 6 起不再是
   只守 `memberships` 一个模块）；
   `INTERNAL` 哨兵只许执行器 / 调度器（S3/S4）引用，路由层不许碰
   （`tests/test_server_scope.py::test_internal_scope_only_referenced_by_allowed_files`
   扫描 `iims_server/` 源码，扫不到文件会响亮失败）。服务端**单 worker + 进程内调度**：
   多 worker 会让定时任务重复触发（S4 落地后尤其致命），**禁止多 worker**。

---

## 3. 分层与职责

```
iims/
  cli.py  命令行入口（不 import Qt）      main.py  GUI 入口
  core/   纯 Python 巡检层（边界见 §2）    ui/     PySide6 界面层
```

- `core`：`models`（数据模型）/ `checkers`（HTTP、DNS、证书）/ `engine`（HTTP 分批 10 + 批间休眠 1s）/
  `inspection_runner`（HTTP 与 DB **共用**的并发编排：分批、协作式停止、进度、顺序汇总）/
  `report`（自包含 HTML，**唯一报告格式**）/ `share`（分享文案 + 飞书 webhook）/
  `db_models`、`db_checkers`（按 `kind` 分派）、`db_engine`（并发 4，不分批不休眠）、`db_config` /
  `config`（路径与阈值常量、**项目作用域**）/ `projects`（项目注册表、按系统初始化与旧数据分发）/
  `storage`（**数据存储目录设置**：布局、校验、apply 到所有路径持有者）/
  `project_bundle`（**项目配置包**：加密导出/导入、三种冲突模式、备份）/
  `auth`（登录密码 PBKDF2 哈希）/ `slow_sql_format`（展示格式化，0 → 「-」）。
  版本号规则在包根 `iims/__init__.py`（`version_string()` / `version_tuple()`），
  构建信息由 `scripts/stamp_build.py` 注入。
- `ui`：`main_window`（页签 + 链式巡检 + 历史报告 + 分享 + 项目切换）/ `ui_models` / `db_models` /
  `grouped_table_model`（分组表格公共基类）/ 各对话框 / `project_picker` / `login_dialog` /
  `storage_dialog` / `bundle_dialogs`（导出/口令/导入预览）/ `about_dialog`（版本标签 + 关于）/
  `report_preview` / `worker`（QThread）/
  `theme`（QSS 令牌）/ `icons`（内联 SVG）。
- `iims_server/`：服务端（v1.0 S1 起，S2 起有项目/检查项/导入）。
  - `web/`：`app.py`（FastAPI 装配 + 横切关注点：会话解析、异常 → 303/404、静态、`/healthz`、`/readyz`）、
    `deps.py`（依赖：连接 / 当前用户 / `Scope` / 能力 / CSRF / `client_ip`）、`rendering.py`（Jinja2 装配），
    路由按页面拆成 `routes_home.py`（首页 `/`、`/me`、`/about`）、`routes_auth.py`（`/login`、`/logout`）、
    `routes_admin.py`（`/admin/*`：用户 / 授权 / 审计）、`routes_projects.py`、`routes_targets.py`、
    `routes_instances.py`、`routes_bundle.py`（配置包上传/预览/落库）；模板与本地 CSS 同目录。
  - `dao/`：**行级 scope 强制**（见 §2 第 9 条）。`audit` / `instances` / `memberships` / `projects` /
    `scope`（`Scope` 本身）/ `sessions` / `settings` / `targets` / `users`。
  - `coreenv.py`：装配期把 `core` 的路径全局（`DATA_DIR` / `REPORTS_DIR` / `TARGETS_PATH` / `SHARE_PATH` /
    `ACTIVE_PROJECT` …）绑到服务端数据目录——`core` 的默认值面向桌面端，不绑会写进运维的家目录。
  - `secretstore.py`：检查项口令与项目 webhook 的**密文存取**（复用 `core.secrets`；AAD 里的项目身份
    一律 slug）。`bundle_import.py`：配置包导入适配器（表口径落库 + 预览 + 备份，见 §2 第 6 条）。
  - `db.py`（SQLite 连接 + schema 版本 + 迁移驱动）、`migrations.py`（迁移清单，只在末尾追加）、
    `models.py`（与表一一对应的 dataclass）、`paths.py`（按调用时读 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH`）、
    `auth.py`（密码策略 / 登录锁定 / 会话令牌）、`rbac.py`（4 角色能力矩阵）、`cli.py`（`iims-server` 入口）。
  - **检查项以表为唯一权威**：服务端**不写也不读**每个项目的 `targets.json` / `db_instances.json`
    （SQLite 的 `http_target` / `db_instance` 表才是权威；导入也不落那两个文件）。看到桌面端的
    "项目 = 三个 json 文件"的写法时，别照搬进服务端。
  - `executor.py` / `scheduler.py` / `notify.py` 属 S3/S4，尚未创建。
  - 运维要点（目录布局、密钥、备份、导入临时目录、nginx 反代契约）见
    [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

**新增一种数据库（如 PostgreSQL）**：只需在 `db_checkers.check_db_instance` 加一个分支 +
`db_models.SUPPORTED_KINDS` / `KIND_LABELS` / `config.DB_DEFAULT_PORTS`，模型层、报告层、
界面层**无需改动**——这是刻意的设计（`DbCheck.metrics` 是通用 `dict[str, str]`）。

---

## 4. 数据与指标的不变量（改指标前必读）

1. **容量预警不改变 `verdict`**：`warnings` 只是黄标，`verdict='ok'` + 有 `warnings` 仍是「正常」；
   只有连接失败 / FE 节点不存活才 `fail`。
2. **单向降级**：单个指标查询失败只写 `messages` 并跳过该指标，**不影响可用性结论**
   （用 `_guard(messages, "指标名", gather)` 包住每个指标）。
3. **拿不到的指标不要输出该 key**，也不要用 `0` 或假值冒充；展示层统一走 `slow_sql_format`，
   约定 **0 = 不可得 → 显示「-」**。
4. **阈值只在 `core/config.py` 定义，不做逐实例覆盖**（YAGNI，阈值集合见设计文档 §7.2）：
   `DB_CONN_WARN_RATIO` / `DB_MEM_WARN_RATIO` / `DB_BE_ALIVE_WARN_RATIO`。
   新增展示型指标**不要**顺手引入新阈值——那属于设计变更，需先确认。
5. **面向用户的文案一律中文**，且要可操作（如「未安装 PyMySQL 驱动，请先安装：pip install PyMySQL」）。
6. **口径差异必须写进报告**，不要"抹平"：
   - MySQL 慢 SQL 是 `performance_schema` **自实例启动以来的累计快照**，按**平均耗时**降序；
     Doris 是 `audit_log` **近 7 天窗口**，按**最慢一次**降序，且不提供平均耗时与返回行数。
   - 资源指标一律是**数据库自带口径**（Doris 是 BE 数据盘余量与 BE 进程内存，**非整机**；
     Redis 的 CPU 是累计秒数**非占用率**）。主机级 CPU/内存/磁盘需 OS 侧采集，**当前不做**。
7. **行结果可能是字典也可能是元组**（PyMySQL 普通 cursor 返回元组、DictCursor 返回字典）：
   按列名取值用 `db_checkers._row_field` / `_row_number`，**不要**用 `row[index]`。

---

## 5. 界面层约定

- 表格统一**按系统分组**（`system_of`，名称格式「系统名-实例名」）：分组行插在每个系统之前，
  **只显示不可选中**（避免误触编辑/删除）。
- 行背景色语义：`ok` 绿 `#DFF0D8` / `fail` 红 `#F2DEDE` / 预警黄 `#FCF8E3` / 未巡检无色；分组行 `#E8EDF5`。
- **密码列绝不进入任何表格显示文本**（`db_instances.json` 是本地明文存储）。
- 耗时的跨线程更新只经 Qt 信号（队列连接），**不得阻塞主线程**；长耗时操作放 `worker.py` 的
  QThread 子类，停止一律**协作式**（`request_stop()` 置标志位，引擎在提交前/完成后检查）。
- 「一键巡检」是**链式**的：先 HTTP 后 DB，共用进度条与状态栏，整轮结束落**一份合并报告**；
  停止时同时向两个 worker 发请求，任一阶段 `stopped` 就**不落盘报告**。
- **报告文件名 = `<项目名>_<YYYY-MM-DD>.html`**（无项目名时退化为 `<YYYY-MM-DD>.html`）。
  命名与解析**只用** `core/report.py` 的 `report_filename()` / `report_date_of()`，
  不要在别处另写正则（改了名字就会列不出历史报告）；项目名拼进文件名前必须过
  `safe_name_component()`。历史列表只认零填充 `YYYY-MM-DD`，且同一天优先展示带项目名的那份。
- 整轮结束**不自动弹出预览窗口**：只写状态栏提示 + 刷新历史报告列表，预览必须由用户显式触发
  （`_preview_btn` / 双击 / 右键菜单）。**别再顺手加回自动预览。**
- **项目**：启动先选项目（`main.py` 装配），页头可**切换项目**；切换走 `MainWindow._load_project()`
  这**同一条**加载路径（启动与切换共用，别写两套）。巡检进行中**禁止**切换（`_running` 时按钮禁用）；
  切换不会丢改动——增删改本来就是即时落盘、没有内存缓冲区，**不要再引入脏标记/保存按钮**。
- **登录与选项目都在 `main.py`，不在 `MainWindow` 内部**：未通过登录时 `MainWindow` 根本不构造。
  把校验塞进 `MainWindow` 会让 `scripts/smoke_ui.py` 与 `tests/test_ui.py` 里直接构造窗口的用例全部失效。
- **项目配置包**：入口只在**项目选择器**工具栏（导出…／导入…），首次启动也能导入；
  导入预览里逐项目选「新建 / 覆盖 / 合并」，覆盖要二次确认。
- **导入即替代默认初始化**：`main.py` 把本轮 `initialize_projects()` 创建的 slug 传给选择器
  （`retire_on_import`）；导入**确实新建了项目**时，`retire_default_projects()` 让这些默认项目让位。
  两条安全边界不能破：**被本次覆盖/合并过的默认项目跳过**（它就是导入目标）；**含内容的报告目录保留**
  （用户可能已归档历史报告）。旧报告的归档提示因此**只在选完项目后问一次**（`main.py` 里单一调用点），
  否则报告会落进随后被移除的项目目录变成孤儿。
- 加/改这块 UI 时注意：离屏测试里**任何真弹的模态框都会阻塞整个测试进程**，必须桩住
  （见 `docs/dev/testing.md` §1.1）。
- **版本号显示位置**（v0.5 已定）：报告页脚末尾、主窗口页头副标题、状态栏右侧常驻、
  首次启动链路的每个窗口（存储目录／登录／选项目）页脚、「帮助 → 关于」。
  新增窗口若要放版本号，直接用 `iims.ui.about_dialog.version_label()`，别再手拼字符串。
- **存储目录对话框只保存设置，不即时生效**：首次启动引导时保存后立即 `apply()`；
  之后从项目选择器改目录只写 `settings.json` 并提示"重启后生效"（避免会话中途换目录导致
  一半数据在旧目录、一半在新目录）。换目录**不做数据搬迁**，界面必须如实提示。

---

## 6. 常用命令

```bash
# 安装（可编辑）；新增 Python 子包时须同步 pyproject.toml 的 [tool.setuptools] packages，
# 否则根目录的 assets/ 会被 setuptools 自动发现当顶层包，install 直接失败
# 只运行桌面端
.venv/bin/pip install -e '.[desktop]'
# 参与开发（含测试依赖）
.venv/bin/pip install -e '.[desktop,test]'
# 服务端（无 Qt，需 3.11）
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'

.venv/bin/python -m pytest -q                                        # 单元测试（全部离线）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py           # 服务端（3.11，无 Qt）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py       # 界面离屏冒烟（不入 pytest）
.venv311/bin/python scripts/smoke_server.py                          # 服务端冒烟（真 uvicorn + 真 HTTP）
.venv/bin/python -m iims.cli --help                                  # 命令行巡检（无图形环境）
.venv/bin/python assets/make_icon.py                                 # 重新生成应用图标

# 打包（macOS / Linux / Windows，Nuitka）
scripts/build_app.sh
BUILD_TARGET=both scripts/build_app_linux.sh
scripts/build_app_windows.bat

# Docker：构建与起服（完整计划见 docs/2026-09-16-docker-deployment-plan.md）
docker build -t iims-server:dev .                                    # 构建镜像（< 300 MB）
docker compose up -d                                                # 单 service 起服（自动 init）
docker compose logs -f iims                                         # 查看容器日志
docker compose down                                                 # 停服（不删卷）
docker compose down -v                                              # **危险**：删卷（清 iims.db + secret.key）

# 容器内执行
docker compose exec iims python -m iims_server doctor               # 容器内自检
docker compose exec iims python -m iims_server migrate              # 容器内迁移 schema
```

本仓库**没有**配置 linter / formatter，不要凭空发明 lint 命令。

---

## 7. 版本控制（分支与提交约定）

**日常开发与提交一律在 `develop`**（该分支同时是远程默认分支）：

| 分支 | 用途 |
| --- | --- |
| `develop` | **默认工作分支**，已跟踪 `origin/develop`；所有提交都落在这里 |
| `master` | 历史遗留，与 `develop` 同源；**不要**在其上开发或提交 |
| ~~`main`~~ | 已删除，不要再使用 |

```bash
git switch develop                 # 开工前先确认在 develop 上
git pull --rebase origin develop   # 先同步再改，避免无谓的合并提交
# …改动…
.venv/bin/python -m pytest -q      # 提交前至少跑一遍离线校验（见 §6）
git add -A && git commit -m "…"
git push                           # 已设 upstream，直接推到 origin/develop
```

- `.gitignore` 已忽略 `dist/`、`build/`、`.venv/`、`__pycache__/`、`*.py[cod]`、`.pytest_cache/`、
  `.DS_Store`、`.idea/`；新增构建或缓存产物时同步补规则，别把垃圾文件提交进仓库。
- `tests/fixtures/selfsigned.key` 是**一次性自签测试私钥**（`CN=localhost`，供离线证书解析用例），
  允许入库；但**真实凭据与 `targets.json` / `db_instances.json` / `share.json`（含明文密码）、
  `auth.json`（密码哈希）绝不能提交**——它们都在用户数据目录（`projects/<slug>/`）下，正常不在仓库里。

---

## 8. 文档

- **实现与文档必须同步**：新增指标 / 改变口径 / 改变边界时，更新设计文档对应小节
  （§6 采集指标、§7 阈值、§10 界面、§12 测试策略）。
- 本文件（`AGENTS.md`）保持精炼：**细节写进 `docs/dev/` 子文档**，本文只留必须知道的约定与索引；
  改了影响约定的代码就顺手改本文，否则下一个代理会按过时约定行事。
