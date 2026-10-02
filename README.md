# IIMS —— 智能巡检系统

**Intelligent Inspection Management System**：连上 VPN 后一键巡检 HTTPS 应用、
MySQL / Redis / Doris 数据库与 Linux 主机，产出自包含 HTML 日报与 Excel 周报，
可分享到飞书群或微信。

> **面向改代码的代理与开发者** 的约定（分层边界、指标口径、测试写法、报告布局等）在
> [`AGENTS.md`](AGENTS.md) 及其子文档 [`docs/dev/`](docs/dev/)；**用户操作手册**在
> [`docs/user-guide/`](docs/user-guide/)。本文只讲**怎么用**。

---

## 形态与版本

IIMS v1.0 有三种**可独立部署**的形态。日常推荐**服务端**，桌面端已冻结。

| 形态 | 入口 | 状态 | 用途 |
| --- | --- | --- | --- |
| **服务端**（v1.0 唯一主线） | `iims-server` / `python -m iims_server` | 主动维护 | Web 多用户 / 多项目 / 4 角色 / 项目级隔离；一键巡检 + 主机 SSH/agent 采集 + 飞书通知 + 周报 Excel + 数据库结构对比 |
| **桌面端** | `python -m iims`（不带参数） | **v1.0 起冻结，只修 bug** | PySide6 单机 GUI，登录 + 选项目 + 两个页签 + 链式一键巡检 |
| **命令行** | `iims` / `python -m iims --help` | 跟随核心 | 同一套 `core` 引擎，无图形环境可跑（服务器 / cron / CI）；**不校验登录密码**，用 `--project` 指定项目 |

v1.0 起**多项目**（一个项目 = 一套检查项 + 数据库实例 + 主机 + 报告目录）。
桌面端从 v0.3 起有本地登录门槛（密码哈希，**不是加密边界**；忘记可在数据目录删 `auth.json` 重置）。
服务端自带多用户 + 角色鉴权，详见 [`docs/user-guide/`](docs/user-guide/)。

---

## 功能

### HTTPS 应用巡检

- 并发探测（默认 8），逐项给出**结论 / 状态码 / 耗时**
- 四个检查维度：DNS 解析、HTTP 状态码、响应时间、TLS 证书有效期
- 证书临期预警（`CERT_WARN_DAYS`，默认 7 天）
- 内网自签名证书可**跳过证书链校验**，但仍读取证书到期时间做预警

### 数据库巡检（MySQL / Redis / Doris）

- **可用性与基础容量**：版本、连接数使用率、运行时长、数据容量、内存使用、命中率、节点存活等
- **慢 SQL Top10**：命中阈值的慢查询明细（SQL 模板、执行次数、平均 / 最大耗时、扫描行数、
  返回行数、首次 / 最近出现）。MySQL 与 Doris 的窗口与口径不同——见
  [`AGENTS.md §4.1`](AGENTS.md)
- **容量预警（黄标）不改变「正常 / 异常」结论**，只提示接近阈值
- **连接信息存本地（桌面端明文 / 服务端密文）**；密码不进表格、不进报告

### 主机巡检（S5，服务端独有）

- 默认 **SSH**（服务端主动连），或 **agent 上报**（主机侧脚本每分钟心跳领指令、自己跑命令、
  把原始输出回传；SSH 不到的内网机器也覆盖）
- **14 个 OS 指标**（CPU / 内存 / 磁盘 / inode / 分区 / 负载 / 自启服务 等），存入 SQLite 时序表
- 主机**启用 / 停用**、**项目级默认凭据 + 主机级稀疏覆盖**、**端口可改**
  ——口径与阈值见 [`AGENTS.md §4.2`](AGENTS.md)

### 报告

- 自包含 HTML 日报（V2 概览区：报头 → 三栏概览卡片 → 加权健康评分 → 趋势对比 → 元信息 → 三栏详情）
- **Excel 周报**（上一个完整自然周）：装配 + 纯渲染 + `?week=YYYY-MM-DD` 选周
- **预览与下载分列**：预览 = 沙箱 iframe（不执行脚本）；下载 = 原始文件
- 飞书 / 微信分享（按日报告自动复制）

### 通知与定时

- **飞书通知**：只报忧 + 只推最新 + 连续 3 次失败升级
- **项目级定时**：每天到点跑一次采集 + 一键巡检（HTTP + DB + 主机，产出一份合并报告），
  错过不补跑

### 数据库结构对比（只读）

- 选两个 MySQL 库比结构、生成变更脚本（`.sql`）交给 DBA 执行
- 系统全程只读、绝不代改库

---

## 界面预览

`docs/ui/` 下是三个自包含的静态视觉稿（桌面端），**用浏览器直接打开**即可查看（不依赖任何构建）：

| 文件 | 内容 |
| --- | --- |
| `docs/ui/index.html` | 巡检管理 |
| `docs/ui/database.html` | 数据库巡检 |
| `docs/ui/database-slow-sql.html` | 慢 SQL 监控（Top10） |

服务端管理界面截图见 [`docs/user-guide/`](docs/user-guide/)（28 张实拍）。

---

## 安装

需要 **Python 3.11+**（服务端强制；桌面端 / CLI 也建议 3.11+）。

```bash
# 桌面端 + CLI（v1.0 起只修 bug）
python3 -m venv .venv
.venv/bin/pip install -e '.[desktop]'

# 服务端（**v1.0 唯一主线**，无 PySide6，离线包约 9.3 MB）
python3.11 -m venv .venv311
.venv311/bin/pip install -e '.[server]'

# 参与开发（含测试依赖）
.venv311/bin/pip install -e '.[desktop,server,test]'
```

> ⚠️ **新增 Python 子包必须同步 `pyproject.toml` 的 `[tool.setuptools] packages`**。
> 漏掉不会报错，只会让**非 editable** 安装（Docker 的 `pip install '.[server]'`、真实 wheel）
> 静默缺包，运行期才 ImportError（`iims_server.collector` / `.reporter` / `.db_tools` 都漏过一次）。

---

## 使用

### 服务端（推荐）

```bash
.venv311/bin/iims-server init                  # 创建数据目录、初始化 SQLite
.venv311/bin/iims-server run                   # 监听 0.0.0.0:8000（开发）
.venv311/bin/iims-server run --host 0.0.0.0 --port 8000
```

打开浏览器 → 登录（首次按提示创建超管）→ 进项目页配置检查项 / 数据库 / 主机 → 「一键巡检」。
完整操作流程与多用户管理见 [`docs/user-guide/`](docs/user-guide/)。

### 桌面端（已冻结）

```bash
.venv/bin/python -m iims        # 不带参数 → 启动图形界面
```

1. 连上 VPN，选数据存储目录（首次），按提示创建本地密码
2. 选 / 建项目 → 在「HTTPS 巡检」页签确认监控项
3. 在「数据库巡检」页签**新增实例**（选类型自动填默认端口：3306 / 6379 / 9030）
4. 点顶部**一键巡检** —— 先跑 HTTPS 再跑数据库，进度条按总量推进
5. 结束后自动落盘**一份合并报告**（不弹窗；在「历史报告」里按需预览）

> 未启用任何数据库实例时，一键巡检只跑 HTTPS。

### 命令行（无图形环境）

```bash
.venv/bin/iims --help          # 等价于 python -m iims.cli --help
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

**退出码**：`0` 全部正常 · `1` 存在异常项 · `2` 参数 / 配置 / 写入 / 分享失败。

```bash
# 每天 7:30 巡检并分享到飞书
30 7 * * * cd /opt/iims && .venv/bin/iims -q --share-feishu
```

---

## 数据文件位置

### 桌面端 / CLI

| 内容 | 路径 |
| --- | --- |
| 监控项目标 | `~/Library/Application Support/IIMS/targets.json`（Windows：`%APPDATA%\IIMS`；Linux：`$XDG_DATA_HOME/IIMS`） |
| 数据库实例 | 同目录 `db_instances.json` |
| 分享配置 | 同目录 `share.json` |
| 巡检报告 | `~/Documents/巡检报告/YYYY-MM-DD.html` |

- 配置文件**损坏时自动改名备份**（`*.corrupt-<时间戳>.json`）并重置为空列表，界面会提示；
- 保存采用「写临时文件 + 原子替换」，中途失败不会损坏原配置。
- `auth.json`（密码哈希）在该目录下；`db_instances.json` / `share.json` 是**明文**（缩小泄露面靠"不显示 / 不打印"，未做加密）。

### 服务端

```
$IIMS_DATA_DIR/                          # 默认 ~/.local/share/iims
├── iims.db                              # SQLite 主库（项目 / 用户 / 轮次 / 主机 / 指标 …）
├── auth/                                # 会话密钥 + 服务端登录密码哈希
├── reports/<slug>/                      # 每个项目一份报告目录
└── scheduler.lock                       # 调度器单副本锁
```

详见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)（目录布局 / 密钥 / 备份 / Docker）。

---

## 报告内容（HTML 日报）

1. **报头** + 元信息表
2. **三栏概览卡片**：应用 / 数据库 / 主机各一张（无实例 / 无主机不出卡）
3. **加权健康评分**：100 − Σ(板块异常数 × 权重)，分档 优秀 ≥ 95 / 良好 ≥ 80 / 一般 ≥ 60 / 较差 < 60
4. **趋势对比**：与最近一次巡检的「新增 / 减少 N 个目标」
5. **各系统汇总** + **三个 `<details>` 详情区**（有异常 / 预警的自动展开）
6. **主机分区 / 应用 / 未自启服务**：按主机类型分组 + 每台一张卡片

完整布局与沙箱 / 预览口径见 [`docs/dev/report-layout.md`](docs/dev/report-layout.md)。

报告标注**指标口径**，避免误读：

- MySQL 慢 SQL：`performance_schema` **累计快照**，按**平均耗时**降序；可能因 digest 表满而"明细不可得"
- Doris 慢 SQL：`__internal_schema.audit_log` **近 7 天**，按**最慢一次**降序，无平均耗时 / 返回行数
- 磁盘 / 内存 / CPU 一律是**数据库自带口径**（Doris = BE 数据盘余量 + BE 进程内存，**非整机**；
  Redis CPU = 累计秒数，**非占用率**）
- 主机 CPU = `top -bn1` 的**开机以来均值**（非瞬时）；磁盘 / inode **只覆盖根分区**

---

## 开发

```bash
.venv311/bin/python -m pytest -q                                      # 单元测试（全部离线：不连真实数据库 / 不发外部网络请求）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py            # 服务端测试（无 Qt）
QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py        # 桌面端离屏冒烟（不入 pytest）
.venv311/bin/python scripts/smoke_server.py                           # 服务端冒烟（真 uvicorn + 真 HTTP）
```

**浏览器自动化车道（opt-in）**：默认套件不含它，缺 Chromium 时用例 skip 而不是红。
真 Chromium 打真 uvicorn；四条硬约束（子进程 env / `IIMS_COOKIE_SECURE=0` / 绝不连真目标 …）
见 [`docs/dev/browser-testing.md`](docs/dev/browser-testing.md)。

**Docker 部署**：

```bash
docker compose up -d --build                       # 构建并启动（首次 ~3min，再次 <1s）
docker compose ps                                  # 应 healthy
docker compose logs -f iims                        # 跟踪服务日志
docker compose exec -e IIMS_ADMIN_PASSWORD='YourPass' iims \
    iims-server init-admin --username admin        # 重置超管（仅当库里无用户时）
```

完整生产部署见 [`docs/dev/prod-deploy.md`](docs/dev/prod-deploy.md)；运维（密钥 / 备份 / nginx）
见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

> 本仓库**没有**配置 linter / formatter，不要凭空发明 lint 命令。

---

## 打包

桌面端用 Nuitka 生成三平台应用；图标由 `assets/make_icon.py` 生成（打包脚本对图标是**可选**
的——图标缺失时构建照常进行）。
完整步骤、图标几何常量、三平台产物清单见 [`docs/dev/packaging.md`](docs/dev/packaging.md)。

---

## 已知限制

- **桌面端 v1.0 起冻结**：只修 bug、不加新功能；新功能只在服务端加
- **数据库支持**：MySQL / Redis / Doris；新增类型需在 `core/db_checkers.py` 加分支
- **主机采集**：只覆盖 Linux（命令用 `top -bn1` / `df -P` / `systemctl`）
- **不做趋势基线 / 不做 SLA**：慢 SQL 与资源指标都是单次快照，没有历史基线与告警阈值趋势
- **不做主动告警**：通知只在巡检结果异常时才推，不做指标突增 / 抖动检测
- **不做数据库 / 主机的代改**：所有处置建议写在报告文案里，由 DBA / 运维执行
