# IIMS —— 智能巡检管理系统

Intelligent Inspection Management System（简称 IIMS）：连上 VPN 后**一键巡检**：46 个 HTTPS 应用 + MySQL / Redis / Doris 数据库，
自动生成一份自包含的 HTML 日报，并可分享到飞书群或微信。

- 桌面端：PySide6 图形界面（HTTPS 巡检 / 数据库巡检 两个页签）
- 命令行：同一套核心引擎，**无需图形界面**，可在服务器 / cron / CI 里跑
- **多项目**：一套「项目 = 一套配置 + 一个报告目录」，启动先选项目，巡检后可随时切换
- **登录密码**：可选的使用门槛，防止他人随手打开工具（**不是**数据加密，详见下方安全提示）

> 面向改代码的代理与开发者的约定（分层边界、指标口径、测试写法等）在 [`AGENTS.md`](AGENTS.md)
> 及其子文档 [`docs/dev/`](docs/dev/)；本文档只讲**怎么用**。

---

## 功能

### HTTPS 巡检
- 并发探测（默认 8），逐项给出**结论 / 状态码 / 耗时**
- 四个检查维度：DNS 解析、HTTP 状态码、响应时间、TLS 证书有效期
- 证书临期预警（`CERT_WARN_DAYS`，默认 7 天）
- 内网自签名证书可**跳过证书链校验**，但仍读取证书到期时间做预警

### 数据库巡检（MySQL / Redis / Doris）
- **可用性与基础容量**：版本、连接数使用率、运行时长、数据容量、内存使用、命中率、节点存活等
- **慢 SQL Top10**：命中阈值的慢查询明细（SQL 模板、执行次数、平均/最大耗时、扫描行数、返回行数、首次/最近出现）
- 容量预警（黄标）**不改变「正常/异常」结论**，只提示接近阈值
- 连接信息存本地 JSON；**密码不进表格、不进报告**

### 数据存储目录
- **首次启动让你选数据放哪**：一个「数据存储根目录」同时收纳配置文件与每日报告
  - **默认位置**（推荐升级用户）：配置留在平台默认应用目录，报告留在 `~/Documents/巡检报告`，**不搬动任何已有数据**
  - **自定义目录**：配置放 `<根目录>/config`，报告放 `<根目录>/reports`
- 之后可随时在「选择项目」窗口点**存储目录…** 查看/修改（**重启程序后生效**）
- 更换目录**不会自动搬移**旧目录的数据，请先手动复制或在新区重新初始化

### 项目与登录
- **项目**：每个项目拥有独立的监控项、数据库实例、分享配置与报告目录；
  切换项目只影响当前作用域，互不干扰
- **初始数据按系统拆分**：首次启动自动按系统建好 3 个项目（各 8 / 19 / 19 项巡检项目）：

  | 项目 | 内置巡检项目数 |
  | --- | --- |
  | 海南日销品26版系统 | 8 |
  | 新零售平台26版系统 | 19 |
  | 新零售平台26版系统市内店 | 19 |

- **登录密码**（可选）：首次启动引导设置；连续输错 5 次退出程序；
  **忘记密码时删除 `auth.json` 即可重置**（`~/Library/Application Support/IIMS/auth.json`）

### 项目配置包（一键导出 / 一键导入）
- **一键导出**：把「项目信息 + 检查项（HTTPS + 数据库）」封装成**一个加密文件**
  （`<项目名>_IIMS配置_<日期>.iims.json`），可跨机器搬运；也支持「导出全部项目」成一个包
- **一键导入**：选包 → 输口令 → **预览** → 逐个项目选「新建 / 覆盖 / 合并」
  - `project_id` 命中（同一个项目）→ 预选**合并**；仅同名或全新 → 预选**新建**（最安全）
  - **覆盖**＝整组替换（本地独有条目会被删除，会先自动备份）；**合并**＝按名称增量
    （新增 / 以包为准更新同名 / **保留本地独有**，且不改本地项目名）
- **始终加密**：导出必填口令，数据库密码与飞书 webhook 可选择性剥离；
  **口令丢失 = 包永久打不开**（AES-256-GCM，没有后门）
- 覆盖/合并前会把注册表与被改动项目的配置复制到 `<数据目录>/backups/<时间戳>/`
- **导入即替代默认初始化**：首次启动会先按系统建好 3 个默认项目；若你在随后的项目选择器里
  导入了配置包，这些**默认项目会自动让位**（只保留导入的项目，成功提示会写明数量）。
  用「覆盖/合并」写进某个默认项目时，那个项目不会被让位（它就是导入目标）；含内容的报告目录也不会被删。
- 入口：**项目选择器**工具栏「导出…／导入…」（首次启动也能直接导入，不必先建项目）

### 报告与分享
- 报告文件名 = **`<项目名>_<日期>.html`**（例：`海南日销品26版系统_2026-09-14.html`），
  存放在该项目自己的目录下；同一项目当天重跑**覆盖**同一份报告
- 报告标题、所属项目行与页脚标注项目名；分享文案的标题与「完整报告」也带出「项目名_日期」
- 界面内预览 HTML，历史报告列表（仅当前项目，显示「项目名_日期」）+ 一键分享到飞书 / 复制微信文案
- 未选择项目 / CLI 指定输出目录时退化为 `YYYY-MM-DD.html`（向后兼容，旧报告仍能被识别）
- **项目改名**当天可能同时存在新旧两份报告（旧文件不会被删除）；历史列表只列一条，
  优先展示与当前项目名一致的那份，其次是带项目名的新命名，最后取最近修改的

---

## 版本号

版本规则 **`x.x.x.buildid`**：

| 段 | 含义 | 谁来定 |
| --- | --- | --- |
| `x.x.x` | 不兼容变更 / 新功能 / 修 bug | **人**（发版时改，只改一处） |
| `buildid` | 构建序号（git 提交数） | **机器**（构建时自动生成） |

- **唯一来源是 `iims/__init__.py` 的 `__version__`**：`pyproject.toml` 用 dynamic 从这里读，
  三个构建脚本由 `scripts/stamp_build.py` 派生，**不要再往别处写死**。
- 打包前 `scripts/stamp_build.py` 会把构建信息写进 `iims/_buildinfo.py`（已 gitignore）——
  打包产物里没有 `.git`，构建号必须"烤"进产物；开发直跑则优先用 git 现算
  （所以残留的 stamp 不会让版本号卡住不动）。
- **哪里能看到**：报告页脚末尾（`… · IIMS v0.4.0.6`）、主窗口页头副标题、状态栏右侧、
  首次启动的每个窗口（存储目录／登录／选择项目）页脚、「帮助 → 关于」（含构建时间、提交号、
  Python/Qt 版本，可一键复制）、命令行 `iims --version`。
- **文件属性**：Windows 写满 4 段（`FILEVERSION` 原生格式，构建号超 65535 自动取模）；
  macOS 只写 3 段——`CFBundleShortVersionString` 不允许 4 段，应用内仍显示完整版本。
- 比较版本请用 `iims.version_tuple()`（按数字逐段比）；按字符串比会得出
  `"0.4.0.10" < "0.4.0.9"` 这种错误结论。

---

## 界面预览

`docs/ui/` 下是三个自包含的静态视觉稿，**用浏览器直接打开**即可查看（不依赖任何构建）：

| 文件 | 内容 |
| --- | --- |
| `docs/ui/index.html` | 巡检管理 |
| `docs/ui/database.html` | 数据库巡检 |
| `docs/ui/database-slow-sql.html` | 慢 SQL 监控（Top10） |

---

## 安装

需要 **Python 3.11+**。

```bash
python3 -m venv .venv
# 只运行桌面端
.venv/bin/pip install -e '.[desktop]'
# 参与开发（含测试依赖）
.venv/bin/pip install -e '.[desktop,test]'
# 服务端（无 Qt，需 3.11）
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'
```

依赖：`requests`、`certifi`、`PyMySQL`（MySQL/Doris）、`redis`、`cryptography`（配置包口令加密）
是公共依赖；桌面界面所需的 `PySide6` 只随 `desktop` extra 安装，FastAPI / uvicorn 等服务端依赖
只随 `server` extra 安装。

安装后会同时得到两个命令：`iims`（桌面 / 命令行巡检，等价于下面的 `python -m iims`）与
`iims-server`（服务端入口）。

> 若你新增了 Python 子包，记得同步 `pyproject.toml` 的 `[tool.setuptools] packages`
> ——根目录的 `assets/` 会被 setuptools 自动发现误认为顶层包，导致 `pip install -e .` 失败。

---

## 使用

### 桌面界面

```bash
.venv/bin/python -m iims        # 不带参数 → 启动图形界面
```

1. 启动：首次运行会依次引导
   **① 选择数据存储目录**（配置与每日报告放哪，可「使用默认位置」）→
   **② 设置登录密码**（可「暂不启用」）；
   之后按系统自动初始化好 3 个项目，进入**选择项目**（也可「新建…」自建）
2. 连上 VPN，在「HTTPS 巡检」页签确认监控项（首次进入即已带好本系统的内置清单）
3. 在「数据库巡检」页签**新增实例**（选类型会自动填默认端口：3306 / 6379 / 9030）
4. 点顶部**一键巡检** —— 先跑 HTTPS 再跑数据库，进度条按总量推进
5. 结束后自动落盘**一份合并报告**（不弹窗；在「历史报告」里按需预览）
6. 需要换个项目？点页头**切换项目**（巡检进行中不可切换）

> 数据库实例需先在页签里配置；未启用任何实例时，一键巡检只跑 HTTPS。

### 命令行

```bash
.venv/bin/python -m iims --help          # 带参数 → 命令行模式
```

| 参数 | 说明 |
| --- | --- |
| `--list-targets` | 仅打印本次将巡检的目标后退出 |
| `-t, --targets FILE` | 指定目标清单 JSON（默认读已配置清单或内置默认项） |
| `--project SLUG` | 指定项目（默认用上次打开的项目；无项目时按旧布局读取） |
| `--export-projects FILE` | 导出配置包（需配合 `--project SLUG` 或 `--all`） |
| `--import-projects FILE` | 导入配置包（默认新建；`--mode` 可选 overwrite / merge） |
| `--all` / `--no-secrets` | 导出全部项目 / 导出时不包含密码与 webhook |
| `--mode {new,overwrite,merge}` | 导入冲突处理，默认 `new` |
| `--storage-dir DIR` | 数据存储目录（配置放 `DIR/config`、报告放 `DIR/reports`）；不传则用桌面端保存的设置 |
| `-o, --output-dir DIR` | 报告输出目录（默认当前项目的报告目录，无项目时为 `~/Documents/巡检报告`） |
| `-c, --concurrency N` | 并发数，默认 8 |
| `--timeout SECONDS` | 覆盖每个目标的超时秒数 |
| `--share-feishu` / `--webhook URL` | 生成后分享到飞书群 |
| `-q, --quiet` | 精简输出：仅打印报告文件路径 |

**退出码**：`0` 全部正常 · `1` 存在异常项 · `2` 参数/配置/写入/分享失败（便于调度系统判断）。

示例：

```bash
# 每天 7:30 巡检并分享到飞书
30 7 * * * cd /opt/iims && .venv/bin/python -m iims -q --share-feishu
```

> ⚠️ **数据库巡检目前只在桌面界面提供**，命令行版本只跑 HTTPS 巡检。
>
> ⚠️ **命令行不校验登录密码**：密码只是桌面端的使用门槛，不应阻塞 cron / CI。
> 命令行也**不会写入**存储目录设置，只读地用桌面端保存的设置（可用 `--storage-dir` 临时覆盖）。
>
> 导出/导入的口令只从环境变量 `IIMS_BUNDLE_PASSPHRASE` 或终端交互读取，**不接受命令行参数**
> （argv 在 `ps` 里对所有本机用户可见）：`IIMS_BUNDLE_PASSPHRASE=… iims --import-projects 包.iims.json`
> 需要指定项目时用 `--project <slug>`；不带参数则用上次打开的项目。

---

## 服务器版（v1.0，进行中）

**为什么要做**：很多现场得**先连 VPN** 才能巡检。把巡检放到**内网那台机器**上跑——服务端在网内，
人就不必为了看一眼结果先进 VPN；多用户共用一套配置与报告，也不必每台电脑各配一份。

- **当前进度**：**S1** 身份与权限（登录 / 会话 / CSRF、用户管理、项目授权（4 角色）、审计日志、
  项目级隔离）；**S2** 把配置搬上了 Web——可以在页面上**新建 / 改名 / 启停项目**、按项目配置
  **HTTP 检查项**与**数据库实例**（密码与飞书 webhook 以**密文**落库、页面只显示「已设置 / 未设置」、
  不回显）、**导入桌面端导出的加密配置包**（新建 / 覆盖 / 合并三种模式，覆盖前自动备份）。
  服务端复用 `iims/core` 的纯 Python 能力（密码哈希、字段加密、版本号），
  巡检引擎在 S3 接入时同样复用、不另写一套。
- **巡检执行尚未接入（S3）**：现在 Web 上**还不能跑巡检**，只能配项目与检查项。
  这是分阶段计划的一部分，不是遗漏。
- **与桌面端的关系**：桌面版**冻结**（只修 bug、不加功能），服务端是唯一主线。

服务端跑在 Python **3.11** 上（`.[server]` extra，无 Qt；安装见「安装」一节），入口是 `iims-server`
（等价于 `.venv311/bin/python -m iims_server`；`iims_server/web/` 是 FastAPI 应用本体）：

```bash
iims-server init            # 初始化数据目录、数据库与密钥，并创建首个超级管理员
iims-server init-admin      # 只创建首个超管（仅当库里还没有用户时可用）
iims-server migrate         # 升级 schema（降级会被拒绝）
iims-server doctor          # 自检：Python / 依赖 / 目录 / 库 / 密钥 / 时区

# 真 uvicorn + 真 HTTP 的端到端冒烟（临时目录，不碰真实数据）
.venv311/bin/python scripts/smoke_server.py
```

- 管理员初始密码只从环境变量 `IIMS_ADMIN_PASSWORD` 或终端交互读取，**不接受命令行参数**
  （argv 在 `ps` 里所有本机用户都看得到）：`IIMS_ADMIN_PASSWORD=… iims-server init`。
- 目录布局、密钥与备份、nginx 反代契约见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)；
  服务端测试与冒烟的分工见 [`docs/dev/testing.md`](docs/dev/testing.md)。

---

## 数据文件位置

| 内容 | 路径 |
| --- | --- |
| 存储目录设置 | `~/Library/Application Support/IIMS/settings.json`（**固定位置**；Windows：`%APPDATA%\IIMS`；Linux：`$XDG_DATA_HOME/IIMS`） |
| 默认位置的配置 | `~/Library/Application Support/IIMS/`（同上；`<数据目录>` 见下行） |
| 自定义位置的配置 | `<存储根目录>/config/`（含 `projects.json`、`auth.json`、`last_project`、`projects/<slug>/…`） |
| 项目清单 | `<数据目录>/projects.json` |
| 每个项目的配置 | `<数据目录>/projects/<slug>/{targets.json, db_instances.json, share.json}` |
| 登录密码 | `<数据目录>/auth.json`（只存 PBKDF2 哈希，**明文密码不落盘**；删除即重置） |
| 上次打开的项目 | `<数据目录>/last_project` |
| 配置包备份 | `<数据目录>/backups/<时间戳>/{projects.json, projects/<slug>/…}`（覆盖/合并前自动生成） |
| 巡检报告（默认位置） | `~/Documents/巡检报告/<项目目录>/<项目名>_<日期>.html` |
| 巡检报告（自定义目录） | `<存储根目录>/reports/<项目目录>/<项目名>_<日期>.html` |

- 选择「默认位置」时 `<数据目录>` = 平台默认应用目录，报告仍在 `~/Documents/巡检报告`（升级用户不动数据）；
  选择自定义目录时 `<数据目录>` = `<存储根目录>/config`。
- 报告文件名里的项目名会**自动清洗**（替换 `<>:"/\|?*` 与控制字符、去掉结尾的点、限长 60 字），
  因此项目名可以放心用中文；报告按**项目目录（slug）**分目录，同一天同一项目只保留一份。
- 存储目录设置本身**必须放固定位置**（否则会出现"要先读设置才知道设置在哪"）；
  删掉 `settings.json` 会在下次启动重新引导选择。
- 配置**损坏时自动改名备份**（`*.corrupt-<时间戳>.json`）并重置为空列表，界面会提示；
- 保存采用「写临时文件 + 原子替换」，中途失败不会损坏原配置。
- **首次启动初始化**：按系统把初始数据拆成多个项目（默认清单 → 3 个项目，各带自己的巡检项目）。
  若数据目录发现旧布局的 `targets.json` / `db_instances.json`，同样**按系统分发**到对应项目，
  并询问是否把旧报告归档（旧报告是跨系统的一份合并报告，统一归入第一个项目）。
  **旧文件保留在原处不删除**，便于人工核对。
- **未选择项目**（例如命令行未指定且没有任何项目）时，全部路径退回旧布局——保证旧脚本与 cron 不受影响。

> **安全提示（务必读完）**：
> ① `db_instances.json` 以**明文**保存数据库连接信息（含密码），仅存放在本机用户目录下，
> 设计上通过「表格不显示密码列、报告不输出密码」缩小泄露面，**未做加密**。
> ② **登录密码是"使用门槛"，不是加密边界**：它只阻止他人随手打开本工具，
> 无法阻止能登录本机的人直接读取上述 JSON 或报告文件；命令行入口也不校验密码。
> 需要真正的保密，请依赖操作系统账户与磁盘加密。

---

## 报告内容

1. **HTTP 总览**：目标数 / 正常 / 异常 / 证书预警（仅统计 HTTPS 目标）
2. **HTTP 明细**：按系统分组，含结论、状态码、耗时、DNS、证书到期、说明
3. **证书预警**：临期证书清单
4. **数据库巡检**：按系统汇总（实例数 / 正常 / 异常 / 容量预警）+ 逐实例明细（关键指标、说明）
5. **慢 SQL TopN**：命中的慢查询明细（按实例分块）

报告会标注**指标口径**，避免误读：

- MySQL 慢 SQL 来自 `performance_schema` 的**累计快照**（自实例启动以来），按**平均耗时**降序；
- Doris 慢 SQL 来自 `__internal_schema.audit_log` 的**近 7 天窗口**，按**最慢一次**降序，
  且**不提供平均耗时与返回行数**（这两列显示为 `-`，需要 `set global enable_audit_plugin = true` 才有数据）；
- 磁盘 / 内存 / CPU 一律是**数据库自带口径**（Doris 为 BE 数据盘余量与 BE 进程内存，**非整机**；
  Redis 的 CPU 是累计秒数，**非占用率**）。**主机级** CPU/内存/磁盘需要 OS 侧采集，本工具不提供。

---

## 开发

```bash
# 单元测试（全部离线：不连真实数据库、不发外部网络请求）
.venv/bin/python -m pytest -q

# 界面离屏冒烟（真实 QThread 跨线程信号 + 假驱动，不入 pytest 集合）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py
```

改动代码前请先读 [`AGENTS.md`](AGENTS.md)（分层边界、指标不变量、界面约定、分支与提交约定）；
测试写法见 [`docs/dev/testing.md`](docs/dev/testing.md)，易踩的坑见 [`docs/dev/pitfalls.md`](docs/dev/pitfalls.md)。

---

## 打包

用 Nuitka 生成桌面应用（macOS / Windows / Linux），**会自动带上 `assets/` 里的应用图标**：

```bash
scripts/build_app.sh                              # macOS → dist/智能巡检管理系统.app
BUILD_TARGET=both scripts/build_app_linux.sh      # Linux → dist/iims + dist/iims-gui
scripts\build_app_windows.bat                     # Windows → dist\智能巡检管理系统.exe（图形界面）
```

Windows 与 Linux 都支持 `BUILD_TARGET` 选择构建目标（如命令行版放进计划任务）：

| 脚本 | `BUILD_TARGET` | 产物 |
| --- | --- | --- |
| `build_app_windows.bat` | `gui`（默认） | `dist\智能巡检管理系统.exe`（无控制台窗口） |
| | `cli` | `dist\iims.exe`（保留控制台，可放进计划任务） |
| | `both` | 两者都产出 |
| `build_app_linux.sh` | `cli`（默认）/ `gui` / `both` | `dist/iims` / `dist/iims-gui` |

```bat
:: Windows 上同时产出图形界面与命令行版
set BUILD_TARGET=both
scripts\build_app_windows.bat
```

其余可调项：`BUILD_MODE=standalone`（目录模式，启动更快、体积更大）、`PYTHON=<解释器路径>`。

### 应用图标

`assets/` 下已随仓库提供三平台图标，无需自己准备：

| 文件 | 用途 |
| --- | --- |
| `app.icns` | macOS（含 16~1024 全部尺寸） |
| `app.ico` | Windows（含 16/24/32/48/64/128/256） |
| `app.png` | Linux（512×512） |
| `app-icon-1024.png` | 母版 |

图标含义：**连续曲率圆角方 + 蓝色对角渐变底 + 白色雷达波纹 + 白色对勾**——
波纹代表持续探测、对勾代表探测通过。网格与圆角按 Apple HIG 的 macOS 图标规范
（1024 画布、图形 824 居中、圆角半径 185.4、投影 28 模糊 / Y 偏移 12 / 黑色 50%），
配色沿用界面的设计令牌（primary `#3B82F6`）。

需要改图标时，编辑 `assets/make_icon.py` 里的绘制逻辑后重新生成：

```bash
.venv/bin/python assets/make_icon.py         # 覆盖生成上面四个文件
```

- **几何常量集中在文件顶部**，改它们不需要动任何坐标：`CANVAS`、`CONTENT`
  （留白自动推导）、`CORNER_RADIUS`、`SHADOW_BLUR`、`SHADOW_OFFSET_Y`、`SHADOW_ALPHA`；
- **圆角是 Apple「连续曲率」方形**（每角三段三次贝塞尔），不是圆弧也不是普通圆角矩形
  ——这正是 HIG 与「随手画圆角」的差异所在；
- **主图形按相对比例绘制**：同心圆环与对勾都以图形边长 `u` 为单位定位，缩放不走形；
- 只用 **PySide6**（已有依赖）+ macOS 自带 `iconutil` 绘制与打包，不需要 Xcode；
- Windows 的 `.ico` 需要 `Pillow`（可选，仅在生成图标时需要）：
  `.venv/bin/pip install Pillow`；
- 打包脚本对图标是**可选**的——图标缺失时构建照常进行，只是不带图标。

### 界面图标

窗口/任务栏图标与界面里的按钮、页签图标由 [`iims/ui/icons.py`](iims/ui/icons.py)
统一提供，不再从 `assets/` 按路径读取——三个 Nuitka 构建脚本都没有
`--include-data-files`，打包后 `assets/` 并不存在，所以界面图标以**内联 SVG** 形式
随代码发布：

```python
from iims.ui import icons

btn.setIcon(icons.button_icon(btn, "play"))   # 颜色随按钮 variant 自动取白/红/常规色
tab.addTab(page, icons.icon("database"), "数据库巡检")
```

- 图标是 **24×24 线性风格**（1.8 线宽、圆头圆角），配色只取 `theme.COLORS`；
- 每个图标同时登记 `Normal` 与 `Disabled` 两态，控件禁用时 Qt 自动取灰色那份；
- 应用启动时由 `iims/main.py` 调 `icons.apply_app_icon(app)` 设置窗口图标。

---

## 已知限制

- **数据库巡检仅在桌面界面**，命令行版本不含（核心引擎已具备，缺 CLI 接线）；
- **不支持 PostgreSQL / MongoDB 等**：新增类型需在 `core/db_checkers.py` 加一个分支（见 `AGENTS.md` §3）；
- **不做趋势存储**：慢 SQL 与资源指标都是单次快照，没有历史基线与趋势图；
- **不做告警通知**：只在报告与界面里标注，不主动推送；
- **阈值是常量**，不支持按实例个性化配置；
- **更换数据存储目录不会自动搬移数据**：需要自己复制旧目录，或在新区重新初始化项目；
- **项目隔离不是权限隔离**：同一台机器、同一个系统账户下可在项目间自由切换；
  登录密码只挡"随手打开"，挡不住能读文件的人（见上文安全提示）；
- **登录密码改密/重置 = 删除 `auth.json` 后重启**（会重新引导设密），没有独立的改密界面；
- **报告同日覆盖**：同一项目当天重跑会覆盖当天的报告，不保留历史版本；
- **服务端（v1.0）尚不能跑巡检**：S1/S2 只到身份权限与项目/检查项配置，巡检执行在 S3；桌面端**已冻结**，
  在 S3 落地前仍是唯一能真正跑巡检的形态。
