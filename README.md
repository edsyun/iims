# IIMS —— 智能巡检管理系统

Intelligent Inspection Management System（简称 IIMS）：连上 VPN 后**一键巡检**：46 个 HTTPS 应用 + MySQL / Redis / Doris
数据库，自动生成一份自包含的 HTML 日报，并可分享到飞书群或微信。

- 桌面端（**v1.0 起冻结**，只修 bug）：PySide6 图形界面，HTTPS 巡检 / 数据库巡检两个页签
- 命令行：同一套核心引擎，**无需图形界面**，可在服务器 / cron / CI 里跑
- 服务端（**v1.0 主线**）：FastAPI + SQLite 的 Web 版，多用户 / 4 角色 / 项目级隔离，进度见「服务器版」
- **多项目**：一套「项目 = 一套配置 + 一个报告目录」，启动先选项目，之后可随时切换
- **登录密码**：可选的使用门槛，防止他人随手打开（**不是**数据加密，见「安全提示」）

> 改代码的约定（分层边界、指标口径、测试写法）在 [`AGENTS.md`](AGENTS.md) 及其 [`docs/dev/`](docs/dev/)；
> 本文只讲**怎么用**。

---

## 功能

### HTTPS 巡检
- 并发探测（默认 8），逐项给出**结论 / 状态码 / 耗时**
- 检查维度：DNS 解析、HTTP 状态码、响应时间、TLS 证书有效期；证书临期预警（默认 7 天）
- 内网自签名证书可**跳过证书链校验**，但仍读取证书到期时间做预警

### 数据库巡检（MySQL / Redis / Doris）
- **可用性与基础容量**：版本、连接数使用率、运行时长、数据容量、内存使用、命中率、节点存活等
- **慢 SQL Top10**：SQL 模板、执行次数、平均/最大耗时、扫描行数、返回行数、首次/最近出现
- 容量预警（黄标）**不改变「正常/异常」结论**；连接信息存本地 JSON，**密码不进表格、不进报告**

### 数据存储目录
- **首次启动让你选数据放哪**：一个「数据存储根目录」同时收纳配置文件与每日报告
  - **默认位置**（推荐升级用户）：配置留在平台默认应用目录，报告留在 `~/Documents/巡检报告`，**不搬动任何已有数据**
  - **自定义目录**：配置放 `<根目录>/config`，报告放 `<根目录>/reports`
- 之后可在「选择项目」窗口点**存储目录…** 查看/修改（**重启后生效**）；换目录**不会自动搬移**旧数据

### 项目与登录
- **项目**：每个项目拥有独立的监控项、数据库实例、分享配置与报告目录，切换只影响当前作用域
- **初始数据按系统拆分**：首次启动自动按系统建好 3 个项目：

  | 项目 | 内置巡检项目数 |
  | --- | --- |
  | 海南日销品26版系统 | 8 |
  | 新零售平台26版系统 | 19 |
  | 新零售平台26版系统市内店 | 19 |

- **登录密码**（可选）：首次启动引导设置，连续输错 5 次退出程序；
  **忘记密码时删除 `auth.json` 即可重置**（`~/Library/Application Support/IIMS/auth.json`）

### 项目配置包（一键导出 / 一键导入）
- **导出**：把「项目信息 + 检查项（HTTPS + 数据库）」封装成**一个加密文件**
  （`<项目名>_IIMS配置_<日期>.iims.json`）；也可「导出全部项目」
- **导入**：选包 → 输口令 → **预览** → 逐个项目选「新建 / 覆盖 / 合并」
  - `project_id` 命中（同一个项目）→ 预选**合并**；仅同名或全新 → 预选**新建**（最安全）
  - **覆盖**＝整组替换（本地独有条目会删除，先自动备份）；**合并**＝按名称增量（新增 / 以包为准更新同名 / **保留本地独有**）
- **始终加密**：导出必填口令，数据库密码与飞书 webhook 可选择性剥离；**口令丢失 = 包永久打不开**（AES-256-GCM，无后门）
- 覆盖/合并前把注册表与被改动项目复制到 `<数据目录>/backups/<时间戳>/`
- **导入即替代默认初始化**：首次启动先建好 3 个默认项目，随后导入配置包时这些默认项目**自动让位**
  （被本次覆盖/合并的那个除外；含内容的报告目录不删）。入口：**项目选择器**工具栏「导出…／导入…」

### 报告与分享
- 报告文件名 = **`<项目名>_<日期>.html`**，存放在该项目自己的目录下；同一项目当天重跑**覆盖**同一份
- 界面内预览 HTML，历史报告列表（仅当前项目）+ 一键分享到飞书 / 复制微信文案
- 未选择项目 / CLI 指定输出目录时退化为 `YYYY-MM-DD.html`（向后兼容，旧报告仍可识别）；
  项目改名当天可能同时存在新旧两份（旧文件不删），历史列表只列一条

---

## 版本号

版本规则 **`x.x.x.buildid`**：`x.x.x` 由**人**在发版时改（只改一处），`buildid` 由**机器**从 git 提交数生成。
**唯一来源是 `iims/__init__.py` 的 `__version__`**（`pyproject.toml` 用 dynamic 读它，构建脚本由
`scripts/stamp_build.py` 派生，**不要再往别处写死**）。

- **哪里能看到**：报告页脚末尾、主窗口页头副标题、状态栏右侧、首次启动的每个窗口页脚、
  「帮助 → 关于」（含构建时间 / 提交号 / Python / Qt 版本，可一键复制）、`iims --version`。
- 比较版本请用 `iims.version_tuple()`（按数字逐段比）——按字符串比会得出 `"0.4.0.10" < "0.4.0.9"`。
- 完整约定（构建号注入产物、Windows 4 段 / macOS 3 段的平台差异）见 [`AGENTS.md`](AGENTS.md) §2 第 7 条。

---

## 界面预览

`docs/ui/` 下三个自包含静态视觉稿，**用浏览器直接打开**即可看：`index.html`（巡检管理）、
`database.html`（数据库巡检）、`database-slow-sql.html`（慢 SQL Top10）。

---

## 安装

需要 **Python 3.11+**。

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[desktop]'          # 只运行桌面端
.venv/bin/pip install -e '.[desktop,test]'     # 参与开发（含测试依赖）
python3.11 -m venv .venv311 && .venv311/bin/pip install -e '.[server,test]'   # 服务端（无 Qt，需 3.11）
```

公共依赖：`requests`、`certifi`、`PyMySQL`（MySQL/Doris）、`redis`、`cryptography`（配置包口令加密）。
`PySide6` 只随 `desktop` extra 安装，FastAPI / uvicorn 等服务端依赖只随 `server` extra 安装。
安装后得到两个命令：`iims`（桌面 / 命令行巡检）与 `iims-server`（服务端入口）。

> 新增 Python 子包时记得同步 `pyproject.toml` 的 `[tool.setuptools] packages`——根目录的 `assets/`
> 会被 setuptools 误认为顶层包，导致 `pip install -e .` 失败。

---

## 使用

### 桌面界面

```bash
.venv/bin/python -m iims        # 不带参数 → 启动图形界面
```

1. 首次运行依次引导 **① 选择数据存储目录** → **② 设置登录密码**（可「暂不启用」）；之后按系统自动
   初始化好 3 个项目，进入**选择项目**（也可「新建…」自建）
2. 连上 VPN，在「HTTPS 巡检」页签确认监控项（首次进入即已带好本系统的内置清单）
3. 在「数据库巡检」页签**新增实例**（选类型自动填默认端口：3306 / 6379 / 9030）
4. 点顶部**一键巡检**（先 HTTP 后数据库，进度条按总量推进）→ 结束后落盘**一份合并报告**
   （不弹窗；在「历史报告」里按需预览）；换项目点页头**切换项目**（巡检中不可切换）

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

```bash
# 每天 7:30 巡检并分享到飞书
30 7 * * * cd /opt/iims && .venv/bin/python -m iims -q --share-feishu
```

> ⚠️ **数据库巡检目前只在桌面界面提供**，命令行版本只跑 HTTPS 巡检。
>
> ⚠️ **命令行不校验登录密码**（密码只是桌面端的使用门槛，不应阻塞 cron / CI），也**不写入**存储目录设置，
> 只读地用桌面端保存的设置（可用 `--storage-dir` 临时覆盖）。
>
> 导出/导入的口令只从环境变量 `IIMS_BUNDLE_PASSPHRASE` 或终端交互读取，**不接受命令行参数**
> （argv 在 `ps` 里对所有本机用户可见）：`IIMS_BUNDLE_PASSPHRASE=… iims --import-projects 包.iims.json`。

---

## 服务器版（v1.0）

**为什么要做**：很多现场得**先连 VPN** 才能巡检。把巡检放到**内网那台机器**上跑——服务端在网内，
人不必为了看一眼结果先进 VPN；多用户共用一套配置与报告，也不必每台电脑各配一份。

- **S1**：身份与权限（登录 / 会话 / CSRF、用户管理、项目授权（4 角色）、审计日志、项目级隔离）。
- **S2**：把配置搬上 Web——页面上**新建 / 改名 / 启停项目**、按项目配置 **HTTP 检查项**与**数据库实例**
  （密码与飞书 webhook 以**密文**落库、页面只显示「已设置 / 未设置」、不回显）、**导入桌面端导出的加密
  配置包**（新建 / 覆盖 / 合并，覆盖前自动备份）。复用 `iims/core` 的纯 Python 能力。
- **巡检执行尚未接入（S3）**：现在 Web 上**还不能跑巡检**，只能配项目与检查项——这是分阶段计划的一部分。
- **与桌面端的关系**：桌面版**冻结**（只修 bug、不加功能），服务端是唯一主线。

服务端跑在 Python **3.11** 上（`.[server]` extra，无 Qt），入口是 `iims-server`
（等价于 `.venv311/bin/python -m iims_server`；`iims_server/web/` 是 FastAPI 应用本体）：

```bash
iims-server init            # 初始化数据目录、数据库与密钥，并创建首个超级管理员
iims-server init-admin      # 只创建首个超管（仅当库里还没有用户时可用）
iims-server migrate         # 升级 schema（降级会被拒绝）
iims-server doctor          # 自检：Python / 依赖 / 目录 / 库 / 密钥 / 时区

.venv311/bin/python scripts/smoke_server.py   # 真 uvicorn + 真 HTTP 的端到端冒烟（临时目录）
```

- 管理员初始密码只从环境变量 `IIMS_ADMIN_PASSWORD` 或终端交互读取，**不接受命令行参数**：
  `IIMS_ADMIN_PASSWORD=… iims-server init`。
- 目录布局、密钥与备份、nginx 反代契约见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

---

## 数据文件位置

| 内容 | 路径 |
| --- | --- |
| 存储目录设置 | `~/Library/Application Support/IIMS/settings.json`（**固定位置**；Windows `%APPDATA%\IIMS`；Linux `$XDG_DATA_HOME/IIMS`） |
| 数据目录（默认 / 自定义） | 默认：平台默认应用目录；自定义：`<存储根目录>/config/` |
| 项目清单 / 每项目配置 | `<数据目录>/projects.json`；`<数据目录>/projects/<slug>/{targets.json, db_instances.json, share.json}` |
| 登录密码 | `<数据目录>/auth.json`（只存 PBKDF2 哈希，**明文密码不落盘**；删除即重置） |
| 配置包备份 | `<数据目录>/backups/<时间戳>/{projects.json, projects/<slug>/…}`（覆盖/合并前自动生成） |
| 巡检报告 | 默认：`~/Documents/巡检报告/<项目目录>/<项目名>_<日期>.html`；自定义：`<存储根目录>/reports/…` |

- 选择「默认位置」时 `<数据目录>` = 平台默认应用目录，报告仍在 `~/Documents/巡检报告`（升级用户不动数据）；
  选择自定义目录时 `<数据目录>` = `<存储根目录>/config`。
- 报告文件名里的项目名会**自动清洗**（替换 `<>:"/\|?*` 与控制字符、去掉结尾的点、限长 60 字），
  报告按**项目目录（slug）**分目录，同一天同一项目只保留一份。
- 存储目录设置本身**必须放固定位置**（否则会出现"要先读设置才知道设置在哪"）；删掉 `settings.json`
  会在下次启动重新引导。配置**损坏时自动改名备份**（`*.corrupt-<时间戳>.json`）并重置为空列表；
  保存采用「写临时文件 + 原子替换」，中途失败不会损坏原配置。
- 首次启动按系统把初始数据拆成多个项目；若发现旧布局的 `targets.json` / `db_instances.json`，同样
  **按系统分发**并询问是否归档旧报告；**旧文件保留在原处不删除**。未选择项目时全部路径退回旧布局
  （保证旧脚本与 cron 不受影响）。细节见 [v0.3 实施设计](docs/2026-09-14-v0.3-implementation-design.md)。

> **安全提示（务必读完）**：
> ① `db_instances.json` 以**明文**保存数据库连接信息（含密码），仅存放在本机用户目录下，
> 设计上通过「表格不显示密码列、报告不输出密码」缩小泄露面，**未做加密**。
> ② **登录密码是"使用门槛"，不是加密边界**：它只阻止他人随手打开本工具，无法阻止能登录本机的人
> 直接读取上述 JSON 或报告文件；命令行入口也不校验密码。需要真正的保密，请依赖操作系统账户与磁盘加密。

---

## 报告内容

1. **HTTP 总览**：目标数 / 正常 / 异常 / 证书预警（仅统计 HTTPS 目标）
2. **HTTP 明细**：按系统分组，含结论、状态码、耗时、DNS、证书到期、说明
3. **证书预警**：临期证书清单
4. **数据库巡检**：按系统汇总（实例数 / 正常 / 异常 / 容量预警）+ 逐实例明细（关键指标、说明）
5. **慢 SQL TopN**：命中的慢查询明细（按实例分块）

报告里会标注**指标口径**（MySQL 慢 SQL 来自 `performance_schema` 的累计快照；Doris 来自 `audit_log`
的近 7 天窗口且不提供平均耗时与返回行数；磁盘 / 内存 / CPU 一律是**数据库自带口径**、**非整机**）。
完整口径与阈值见 [`AGENTS.md`](AGENTS.md) §4 与[数据库巡检设计文档](docs/2026-09-11-database-metrics-monitoring-design.md)。

---

## 开发

```bash
.venv/bin/python -m pytest -q                                   # 单元测试（全部离线，不连真实库/不发网络请求）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py  # 界面离屏冒烟（不入 pytest 集合）
```

改动代码前请先读 [`AGENTS.md`](AGENTS.md)（分层边界、指标不变量、分支与提交约定）；测试写法见
[`docs/dev/testing.md`](docs/dev/testing.md)，易踩的坑见 [`docs/dev/pitfalls.md`](docs/dev/pitfalls.md)。

---

## 打包

用 Nuitka 生成桌面应用（macOS / Windows / Linux），**会自动带上 `assets/` 里的应用图标**：

```bash
scripts/build_app.sh                              # macOS → dist/智能巡检管理系统.app
BUILD_TARGET=both scripts/build_app_linux.sh      # Linux → dist/iims + dist/iims-gui
scripts\build_app_windows.bat                     # Windows → dist\智能巡检管理系统.exe
```

三平台构建目标（`BUILD_TARGET`）、`BUILD_MODE` 等可调项、应用图标（`assets/` 与重新生成方式）、
界面图标（**内联 SVG**，因为打包产物里没有 `assets/`）见 [`docs/dev/packaging.md`](docs/dev/packaging.md)。

---

## 已知限制

- **数据库巡检仅在桌面界面**，命令行版本不含（核心引擎已具备，缺 CLI 接线）；
- **不支持 PostgreSQL / MongoDB 等**：新增类型需在 `core/db_checkers.py` 加一个分支（见 `AGENTS.md` §3）；
- **不做趋势存储**：慢 SQL 与资源指标都是单次快照，没有历史基线与趋势图；
- **不做告警通知**：只在报告与界面里标注，不主动推送；**阈值是常量**，不支持按实例个性化配置；
- **更换数据存储目录不会自动搬移数据**：需要自己复制旧目录，或在新区重新初始化项目；
- **项目隔离不是权限隔离**：同一台机器、同一个系统账户下可在项目间自由切换；登录密码只挡"随手打开"，
  挡不住能读文件的人（见上文安全提示）；
- **登录密码改密/重置 = 删除 `auth.json` 后重启**（会重新引导设密），没有独立的改密界面；
- **报告同日覆盖**：同一项目当天重跑会覆盖当天的报告，不保留历史版本；
- **服务端（v1.0）尚不能跑巡检**：S1/S2 只到身份权限与项目/检查项配置，巡检执行在 S3；桌面端**已冻结**，
  在 S3 落地前仍是唯一能真正跑巡检的形态。
