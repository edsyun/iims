# IIMS —— 智能巡检管理系统

Intelligent Inspection Management System（简称 IIMS）：连上 VPN 后**一键巡检**：46 个 HTTPS 应用 + MySQL / Redis / Doris 数据库，
自动生成一份自包含的 HTML 日报，并可分享到飞书群或微信。

- 桌面端：PySide6 图形界面（HTTPS 巡检 / 数据库巡检 两个页签）
- 命令行：同一套核心引擎，**无需图形界面**，可在服务器 / cron / CI 里跑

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

### 报告与分享
- 同日重跑覆盖同一份报告：`YYYY-MM-DD.html`（唯一报告格式）
- 界面内预览 HTML，历史报告列表 + 一键分享到飞书 / 复制微信文案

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
.venv/bin/pip install -e .          # 运行依赖
.venv/bin/pip install -e '.[test]'  # 需要跑测试时（含 pytest）
```

依赖：`PySide6`、`requests`、`certifi`、`PyMySQL`（MySQL/Doris）、`redis`。

安装后会同时得到一个 `iims` 命令（等价于下面的 `python -m iims`）。

> 若你新增了 Python 子包，记得同步 `pyproject.toml` 的 `[tool.setuptools] packages`
> ——根目录的 `assets/` 会被 setuptools 自动发现误认为顶层包，导致 `pip install -e .` 失败。

---

## 使用

### 桌面界面

```bash
.venv/bin/python -m iims        # 不带参数 → 启动图形界面
```

1. 连上 VPN，在「HTTPS 巡检」页签确认监控项（首次可用内置默认清单）
2. 在「数据库巡检」页签**新增实例**（选类型会自动填默认端口：3306 / 6379 / 9030）
3. 点顶部**一键巡检** —— 先跑 HTTPS 再跑数据库，进度条按总量推进
4. 结束后自动落盘**一份合并报告**（不弹窗；在「历史报告」里按需预览）

> 数据库实例需先在页签里配置；未启用任何实例时，一键巡检只跑 HTTPS。

### 命令行

```bash
.venv/bin/python -m iims --help          # 带参数 → 命令行模式
```

| 参数 | 说明 |
| --- | --- |
| `--list-targets` | 仅打印本次将巡检的目标后退出 |
| `-t, --targets FILE` | 指定目标清单 JSON（默认读已配置清单或内置默认项） |
| `-o, --output-dir DIR` | 报告输出目录（默认 `~/Documents/巡检报告`） |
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

---

## 数据文件位置

| 内容 | 路径 |
| --- | --- |
| 监控项目标 | `~/Library/Application Support/IIMS/targets.json`（Windows：`%APPDATA%\IIMS`；Linux：`$XDG_DATA_HOME/IIMS`） |
| 数据库实例 | 同目录 `db_instances.json` |
| 分享配置 | 同目录 `share.json` |
| 巡检报告 | `~/Documents/巡检报告/YYYY-MM-DD.html` |

- 配置文件**损坏时自动改名备份**（`*.corrupt-<时间戳>.json`）并重置为空列表，界面会提示；
- 保存采用「写临时文件 + 原子替换」，中途失败不会损坏原配置。

> **安全提示**：`db_instances.json` 以**明文**保存数据库连接信息（含密码），仅存放在本机用户目录下。
> 设计上通过「表格不显示密码列、报告不输出密码」缩小泄露面，未做加密。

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
scripts\build_app_windows.bat                     # Windows → dist\智能巡检管理系统.exe
```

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
- **阈值是常量**，不支持按实例个性化配置。
