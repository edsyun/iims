# IIMS —— 智能巡检系统

**Intelligent Inspection Management System**：连上 VPN 后一键巡检 HTTPS 应用、
MySQL / Redis / Doris 数据库与 Linux 主机（外加 Flink CDC / RocketMQ / K8s 三类中间件），
产出自包含 HTML 日报与 Excel 周报，可分享到飞书群或微信；服务端另有指标时序、
主动告警、邮件通知与大模型 AI 解读。

> **面向改代码的代理与开发者** 的约定（分层边界、指标口径、测试写法、报告布局等）在
> [`AGENTS.md`](AGENTS.md) 及其子文档 [`docs/dev/`](docs/dev/)；**用户操作手册**在
> [`docs/user-guide/`](docs/user-guide/)。本文只讲**怎么用**。

---

## 形态与版本

IIMS（当前 v1.1.6，版本号唯一来源 `iims/__init__.py`）有三种**可独立部署**的形态。
日常推荐**服务端**，桌面端已冻结。

| 形态 | 入口 | 状态 | 用途 |
| --- | --- | --- | --- |
| **服务端**（v1.0 起唯一主线） | `iims-server` / `python -m iims_server` | 主动维护 | Web 多用户 / 多项目 / 4 角色 / 项目级隔离：一键巡检（HTTP + DB + 主机 + 中间件）+ 主机 SSH/agent 采集 + 飞书/邮件通知 + 指标时序与主动告警 + 周报 Excel + 结构对比 + 日志/慢 SQL/入口/接口看板 + 数据对账 + 资产台账 + 运维待办 + 大模型 AI 解读 |
| **桌面端** | `python -m iims`（不带参数） | **v1.0 起冻结，只修 bug** | PySide6 单机 GUI，登录 + 选项目 + 两个页签 + 链式一键巡检 |
| **命令行** | `iims` / `python -m iims --help` | 跟随核心 | 同一套 `core` 引擎，无图形环境可跑（服务器 / cron / CI）；**不校验登录密码**，用 `--project` 指定项目 |

v1.0 起**多项目**（一个项目 = 一套检查项 + 数据库实例 + 主机 + 中间件对象 + 报告目录）。
桌面端从 v0.3 起有本地登录门槛（密码哈希，**不是加密边界**；忘记可在数据目录删 `auth.json` 重置）。
服务端自带多用户 + 角色鉴权，详见 [`docs/user-guide/`](docs/user-guide/)。

---

## 功能（服务端）

### 巡检执行（一键三合一 + 中间件）

- **一键巡检**：HTTP + 数据库 + 主机一次跑齐，产出一份合并报告；运行中可看
  **实时明细进度**（七段阶段 + 逐项完成数），历史轮次可按日筛选回看
- **HTTPS 应用巡检**：并发探测，DNS / 状态码 / 响应时间 / TLS 证书四维；证书临期预警；
  内网自签名可跳过链路校验；`expected_status=0` 为**链路通口径**（任意 HTTP 响应即算通）
- **数据库巡检（MySQL / Redis / Doris）**：可用性 + 容量 + 慢 SQL（含归因与可选 AI 建议）+
  表空间统计（TopN 明细 + 记录数估算）；**容量黄标不改变结论**；连接信息密文落库、
  密码不进表格不进报告
- **主机巡检（S5）**：SSH 主动采集或 **agent 上报**（主机侧脚本每分钟心跳领指令、
  原始输出回传，SSH 不到的机器也覆盖）；16 个 OS 指标；项目级默认凭据 + 主机级覆盖；
  CSV 批量导入；**主机资源监控一览表**报告与 Web 页共用同一份行装配
- **Flink CDC 链路巡检**（v1.1.4）：REST + binlog + ZooKeeper 探测，IIMS 二值结论 + 卡片三色
- **RocketMQ 集群巡检**（v1.1.5）：KubeSphere 资源 + NodePort 探测 + 跨轮派生（重启增量 / 事件连击）
- **K8s 集群巡检**：清单快照（K 码判据）+ apiserver 服务代理查集群内 Prometheus；
  结论一律**现算**、不入库
- **数据同步对账**：MySQL → 腾讯云 TDSQL-C（DTS）每日库侧校验和比对（滚动 24h 窗口、
  `BIT_XOR(CRC32(...))` 行序无关、全程只读），水位差告警走只报忧通知

### 监控看板（只读，首屏零真库）

- **日志监控**：错误率 / 趋势 / 原因 Top / 失败 API（Doris 快照通道 + 手动载入实时）
- **入口看板**：OpenResty 访问日志的 PV / 接口性能 / 并发（Doris 主链路 + 无 Doris 时
  lite 数据源兜底，两版互核）
- **接口调用分析**：夜间跑批聚合 Call API 日志的调用排名（含 P95 档）、失败分类
- **慢 SQL 监控**：项目级汇总 + 单实例历史明细 + **实时审计**；`Slow_queries` 跨轮增量、
  展示分档（1s 黄 / 5s 红）、跨轮突增提示；分析窗口全局可配（今天 / 7 天 / 30 天）
- **趋势分析**：多指标折线（7 / 30 天），HTML 日报内嵌主机趋势 SVG

### 资产与台账

- **表空间一览**：随巡检采集的表记录数 / 存储空间 TopN（估算口径，不进时序不接告警）
- **CMDB 资产台账**：对主机 / 实例 / 检查项 / 链路 / 集群等六类源资产**弱引用、只读零侵入**，
  悬空 / 未纳管现算

### 运营闭环

- **主动告警**：每轮巡检后检测主机磁盘 / 内存 / CPU、数据库主从延迟、HTTPS 证书剩余天数、
  慢 SQL 条数与三类中间件的纯阈值指标，warning / critical 两档；默认阈值之外可
  **按项目自定义**；同一问题抑制窗口（默认 12h）内只通知一次；**告警详情**带触发轮次
  慢 SQL 明细快照与 AI 深度诊断（系统代查证据、模型不连库）
- **运维待办闭环**：巡检发现异常自动生成待办（同对象至多一行未结）、本轮恢复自动关闭、
  新行飞书 + 邮件双通道通知（12h 抑制跨行继承）
- **告警与轮次通知**：飞书 + SMTP 双通道，只报忧 + 只推最新 + 连续 3 次失败升级；
  发送失败绝不影响巡检；**周报定时邮件**（上一个完整自然周 Excel）
- **服务端自监控**：采集失败 / 巡检未成功 / 周报失败等系统异常每 5 分钟自检，
  推环境变量配置的飞书 webhook（未配置则降级为纯落库）

### 大模型 AI 能力（默认关闭，页面或 env 启用）

- **报告 AI 摘要**：巡检轮次报告写盘前生成解读区块（带「AI 生成」标识与免责脚注）
- **页面点按解读**：告警 / 运维待办一键解读（24h 同键缓存，同键历史作语料）
- **慢 SQL AI 建议**：巡检轮次后 fire-and-forget 生成规则化建议的 AI 增强
- **慢 SQL AI 深度诊断**：告警详情页对单条 digest 系统代查 EXPLAIN / DDL / 索引证据，
  脱敏后交模型出诊断结论（只读白名单，绝不代改库）
- **模型设置页**（仅超管）：多供应商 / 模型清单管理，**页面配置优先、`IIMS_LLM_*` 环境变量兜底**；
  OpenAI 兼容与 Anthropic Messages 双协议，项目可从全局模型清单里选择所用模型
- **AI 红线**：只做解读层——不参与 verdict / 阈值判定、不写回任何判定字段、输出照常转义

### 报告与分享

- 自包含 HTML 日报（V2 概览区 / 加权健康评分 / 三个 `<details>` 详情区 / 主机趋势图 /
  主机资源一览表 / K8s·Flink·RocketMQ 分区，启用 AI 时附解读区块）
- **Excel 周报**：装配 + 纯渲染 + `?week=YYYY-MM-DD` 选周
- 预览 = 沙箱 iframe（不执行脚本）；下载 = 原始文件；飞书 / 微信分享

### 首页门户与工作台

待办 / 告警 / 系统消息三张行动卡跨项目聚合 + 默认项目聚焦工作区；下半屏保留全局总览
（KPI 卡 / 结论环形图 / 主机水位，全部 inline SVG，零第三方 JS）；侧栏可收缩、深浅主题切换。

### 数据库结构对比（只读）

选两个 MySQL 库比结构、生成变更脚本（`.sql`）交给 DBA 执行；系统全程只读、绝不代改库。

### 开放接口

只读 REST API（告警列表 / 详情、趋势数据），**OpenAPI Token**（Bearer）或 cookie 会话认证；
令牌只存 sha256、能力随属主派生、结构上发不出写请求。契约见
[`docs/designs/v1.1-api-spec.md`](docs/designs/v1.1-api-spec.md)。

---

## 界面预览

`docs/ui/` 下是自包含的静态视觉稿，**用浏览器直接打开**即可查看（不依赖任何构建）：

| 文件 | 内容 |
| --- | --- |
| `docs/ui/index.html` | 巡检管理（桌面端） |
| `docs/ui/database.html` | 数据库巡检（桌面端） |
| `docs/ui/database-slow-sql.html` | 慢 SQL 监控 Top10（桌面端） |
| `docs/ui/host-resource-overview-web.html` | 主机资源监控一览表（Web 版） |
| `docs/ui/host-resource-overview-report.html` | 主机资源监控一览表（报告版） |
| `docs/ui/log-dashboard.html` | 日志监控看板 |
| `docs/ui/ops-platform-home.html` | 运维统一门户首页（调研稿） |

服务端管理界面截图见 [`docs/user-guide/`](docs/user-guide/)（28 张实拍）。

---

## 安装

需要 **Python 3.11+**（服务端强制；桌面端 / CLI 也建议 3.11+）。

```bash
# 桌面端 + CLI（v1.0 起只修 bug）
python3 -m venv .venv
.venv/bin/pip install -e '.[desktop]'

# 服务端（**v1.0 唯一主线**，无 PySide6）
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

打开浏览器 → 登录（首次按提示创建超管）→ 进项目页配置检查项 / 数据库 / 主机 / 中间件对象 →
「一键巡检」。完整操作流程与多用户管理见 [`docs/user-guide/`](docs/user-guide/)。

运维子命令（节选）：`iims-server init` / `run` / `init-admin` / `smtp-set` / `smtp-test` /
`self-check`，完整清单见 `iims-server --help` 与 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

常用环境变量（均按调用时读）：`IIMS_DATA_DIR`（数据目录）、`IIMS_CONTEXT_PATH`（子路径部署）、
`IIMS_BASE_URL`（通知里的报告链接前缀）、`IIMS_SELF_NOTIFY_WEBHOOK`（自监控飞书）、
`IIMS_LLM_BASE_URL/_API_KEY/_MODEL/...`（大模型 env 兜底，页面配置优先）。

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

1. **报头** + 元信息表（启用 AI 时附「AI 解读」区块，带免责脚注）
2. **三栏概览卡片**：应用 / 数据库 / 主机各一张（无实例 / 无主机不出卡）
3. **加权健康评分**：100 − Σ(板块异常数 × 权重)，分档 优秀 ≥ 95 / 良好 ≥ 80 / 一般 ≥ 60 / 较差 < 60
4. **趋势对比**：与最近一次巡检的「新增 / 减少 N 个目标」
5. **各系统汇总** + 详情区（有异常 / 预警的自动展开）；中间件分区（Flink / RocketMQ / K8s）按需出现
6. **主机分区 / 应用 / 未自启服务**：按主机类型分组 + 每台一张卡片
7. **主机趋势图（inline SVG）与主机资源监控一览表**（一览表与 Web 监控页共用
   `core/host_overview` 行装配，缺值「未采集」与采到但空「无」分列）

完整布局与沙箱 / 预览口径见 [`docs/dev/report-layout.md`](docs/dev/report-layout.md)。

报告标注**指标口径**，避免误读：

- MySQL 慢 SQL：`performance_schema` **分析窗口快照**（窗口内仍在执行的 digest，计数值仍是
  实例启动以来累计），按**平均耗时**降序；digest 表用尽会「明细不可得」，处置建议写进报告文案
- Doris 慢 SQL：`__internal_schema.audit_log` **按自然日窗口**，按**最慢一次**降序；
  分组键在 `sql_digest` 全空时退到 SQL 原文粒度
- 数据库资源指标一律是**数据库自带口径**（Doris = BE 数据盘余量 + BE 进程内存，**非整机**；
  Redis CPU = 累计秒数，**非占用率**）
- 主机 CPU = `top -bn1` 的**开机以来均值**（非瞬时）；磁盘 / inode **只覆盖根分区**；
  表空间统计是存储引擎**估算口径**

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
见 [`docs/dev/browser-testing.md`](docs/dev/browser-testing.md)；功能用例清单与覆盖矩阵见
[`docs/dev/playwright-functional-testcases.md`](docs/dev/playwright-functional-testcases.md)。

```bash
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```

**Docker 部署**：

```bash
docker compose up -d --build                       # 构建并启动（首次 ~3min，再次 <1s）
docker compose ps                                  # 应 healthy
docker compose logs -f iims                        # 跟踪服务日志
docker compose exec -e IIMS_ADMIN_PASSWORD='YourPass' iims \
    iims-server init-admin --username admin        # 重置超管（仅当库里无用户时）
```

完整生产部署见 [`docs/dev/prod-deploy.md`](docs/dev/prod-deploy.md)；已上线环境的版本更新
（路线 / 备份 / 迁移 / 回滚）见 [`docs/dev/prod-release-update.md`](docs/dev/prod-release-update.md)；
运维（密钥 / 备份 / nginx）见 [`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

**现场连通性工具 [`tools/netcheck/`](tools/netcheck/README.md)**：独立的 Go 1.20 单文件命令行
工具（Win7 x64 / macOS），检测域名 / IP 的 DNS、TCP、TLS、HTTP 连通性并产出 HTML / CSV / JSON /
文本报告。**不参与 Python 包与 pytest**，构建走该目录的 `build.sh` / `build.bat`；
`dist/` 二进制与现场报告由目录内 `.gitignore` 排除，不入库。用法见其 README。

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
- **趋势与告警只覆盖已登记指标**：时序只写主机指标 / 数据库 Prometheus 指标 / 中间件裸值 /
  证书剩余天数；慢 SQL（累计 / 窗口口径）不进时序；主动告警只做阈值型检测（见上），
  指标突增 / 抖动只写展示文案、不走告警
- **告警通知渠道只有邮件**：主动告警走 SMTP；飞书通知跟巡检轮次异常与运维待办绑定
- **AI 能力默认关闭**：需在模型设置页或 `IIMS_LLM_*` 环境变量配置供应商后才生效；
  AI 只做解读层，不参与任何判定
- **不做数据库 / 主机的代改**：所有处置建议写在报告文案里，由 DBA / 运维执行
