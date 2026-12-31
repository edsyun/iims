# AGENTS.md

本文件面向在本仓库工作的 AI 编码代理（以及新加入的人）：记录**当前代码里真实成立的约定**（不是理想设计），
改动代码时若与本文冲突，以代码为准并顺手更新本文。

**仓库形态**：2.0.0 起只保留服务端，唯一入口 `iims-server`；仓库只有 `iims_server` 一个 Python 包
（无 GUI / 无独立 CLI）。历史过程稿见 `docs/_archive/`。

**IIMS**：一键巡检 HTTPS 应用、MySQL/Redis/Doris、Linux 主机与 Flink CDC/RocketMQ/K8s 中间件，
产出 HTML 日报与 Excel 周报；服务端另有趋势分析、主动告警、邮件/企微通知、大模型 AI 解读、
项目级部署管理（v2.1：CMDB 部署台账/模板/需求单审批/执行与日志/回滚/部署后健康检查，
迁移 0051，`RUN_DEPLOYMENT` 能力 + 「部署管理」导航；设计见
[`docs/designs/2026-12-23-v2.1-deployment-management-design.md`](docs/designs/2026-12-23-v2.1-deployment-management-design.md)）。
FastAPI + SQLite + 服务端渲染；多用户、3 项目角色 + 3 全局职责、项目级隔离、组合鉴别（MFA）。
多项目（v0.3 起）：一个项目 = 一套 targets/db_instances/share + 一个报告目录；登录是本地密码哈希
（不是加密边界，删数据目录 `auth.json` 可重置）；首次运行选存储目录后按系统拆 3 个项目。
许可证 Apache-2.0（`LICENSE`/`NOTICE` 唯一权威）。

---

## 1. 硬性边界（违反即视为 bug）

1. **绝不 import Qt**：`core` 必须能在无图形环境跑。`pymysql`/`redis` 只在
   `open_mysql_connection`/`_open_redis` 内部延迟 import，失败抛 `DbDriverMissingError`。
   提交前自检（应为空输出；正则与 `tests/test_server_package.py::_QT_IMPORT_RE` 一一对应，改一处改两处）：

   ```bash
   grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims(_server)?\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims(_server)?\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b)|from\s+iims_server\s+import\s+(\(\s*(ui|main)\b|(ui|main)\b))" \
     iims_server/ --include=*.py
   ```

   > 别简化成 `^\s*(import|from)\s+.*\b(PySide6|PyQt)\b`：会漏 `from iims_server import ui`，
   > 又误判合法代码。
2. **测试与冒烟绝不连真实数据库、不发真实网络请求**——注入假连接
   （`check_db_instance(instance, _connect=lambda i: fake_conn)`）或 monkeypatch
   `pymysql.connect`/`redis.Redis`；不用真实 SSH/实例/webhook 做验证。
3. **会落盘的测试必须先重定向数据目录**：`config.DATA_DIR`、`config.REPORTS_DIR`、
   `report_module.REPORTS_DIR`（导入期绑定，需单独改）、`db_config.DATA_DIR`。
4. **实现规则**：以精简并删除历史冗余代码为荣，以堆砌重复实现为耻。注释用中文。
5. **路径按"现值"计算，绝不模块级固化**——调用时读 `config.active_root()` / `config.scoped_root(base)` /
   `config.reports_dir()`；写死顶层会"切项目后数据没变"。`db_config.DATA_DIR`/`report.REPORTS_DIR`
   是刻意保留的 monkeypatch 点，别删。
6. **配置包写只写加密、口令不进 argv**：`core/project_bundle.py` 导出只有加密形态
   （scrypt + AES-256-GCM，信封头作 AAD）；口令只从 `IIMS_BUNDLE_PASSPHRASE` 或 `getpass` 取。
   导入唯一写入点 `projects.create_project()`；slug 沿用仅服务端适配器一处收窄例外
   （详见服务端设计 §10.1；冲突时宁可目录不对齐，绝不覆盖/继承）。
   **主机清单的"存在性"是承重语义**（导出设计 §6.4）：`host_assets` 键存在 = 整组替换；
   键缺失 = 历史包，一个本地主机都不许动。主机整组写入只走 `host_dao.replace_assets()`
   （单事务，**绝不删 `host_metrics`**）；导入备份必须含 `host_credential_override` 与 `host_agent`。
7. **版本号唯一来源 `iims_server/__init__.py` 的 `__version__`**（`x.x.x.buildid`，buildid 由
   `scripts/stamp_build.py` 从 git 提交数派生）；别处不许写死版本号；比较一律走
   `iims_server.version_tuple()`（数字逐段比，字符串比较是错的）。
8. **换存储目录唯一入口 `storage.apply(layout)`**（同步 config/db_config/report 三处路径；
   新增"路径持有者"必须一起加）。`storage.SETTINGS_DIR` 由 `tests/conftest.py` autouse 夹具重定向。
9. **行级过滤只在 DAO 层，`scope` 必须是项目作用域查询的第一个位置参数、无默认值**
   （守卫 `tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default`）。
   `INTERNAL` 哨兵只许执行器/调度器引用（守卫 `tests/test_server_scope.py`）。
   已登记 scope 豁免（显式 `project_slug: str`，行级过滤靠表内 `scope` 列；调用方须挂
   `VIEW_REPORTS` 能力兜底）：`dao/ai_advice.py` 与 `dao/ai_diagnosis.py` 的 `get_cached` 起各函数。
   **服务端单 worker + 进程内调度，禁止多 worker**（定时任务会重复触发）。

## 2. 分层与职责

```
iims_server/
  __init__.py   版本号唯一来源
  core/         纯 Python 巡检层（无图形依赖）
  其余模块      服务端（FastAPI + SQLite + 服务端渲染）
```

- **模块清单、路由注册顺序、五条跨切约定见 [`docs/dev/architecture.md`](docs/dev/architecture.md)**；
  能力级明细见 [`docs/dev/agent-notes/capabilities.md`](docs/dev/agent-notes/capabilities.md)。
- **「表为唯一权威」**：不读不写每项目 `targets.json`/`db_instances.json`（权威是
  `http_target`/`db_instance` 表）；主机清单权威是 `host_assets` 表；16 个 OS 指标清单唯一权威是
  `collector.COLLECTION_COMMANDS`。这条最容易被新代理走错。
- **`http_target.expected_status` 三种合法值**：`NULL`=任意 2xx；`ANY_HTTP_STATUS(0)`=链路通
  （任意 HTTP 响应即 ok，只有拿不到状态码才 fail）；100~599 整数=精确匹配。
  **0 是约定值不是脏数据**，别用 `or 0` 收敛；链路模式下证书/超时问题只记 `messages` 不改 `verdict`；
  `op=link_off` 回落成「任意 2xx」不保留旧精确码。
- **容易踩错的三件事**：① `start_run` 抢全局锁，worker 自己开数据库连接（worker 再抢会死锁）；
  ② `INTERNAL` 哨兵路由层不许碰；③ `/api/agent/*` 是全仓唯一不调 `check_csrf` 的写路由
  （无 cookie 会话，**绝不**回退到 cookie）。
- **通知口径**（明细见设计稿）：`notify.py` 只报忧 / 只推最新一轮 / 连续失败升级
  （`ESCALATE_AFTER=3`）；上次失败通知后 24h 抑制（飞书与 SMTP 共用，不计入失败计数）；
  webhook/SMTP 密码是项目级密文（AAD 绑 slug），**发送失败绝不影响巡检**。
  飞书卡片统一走 `feishu_card.py`（schema 2.0，三条链路不各自手拼 JSON；无合法绝对地址降级纯文本；
  动态文本过 `escape_md`；构建/发送失败不回退重投）。
  项目级推送场景开关（迁移 0048）：`notify_policy.scene_enabled()` 判定 **fail-open**，
  `[]` 是合法配置（判空须 `is not None`）。
  主动告警邮件 + 企微两条；慢 SQL 四维是邮件侧唯一合并例外
  （同问题在抑制窗口 1h/6h/12h/24h 默认 12h 内只通知一次，只认 `notified=1`）。
- **主机主动上报（agent 通道）**：分流只在 `host_collect.dispatch_collection`（SSH 走 `collect_hosts`；
  agent 只写"待采槽"不碰 `host_metrics`）；`COLLECTION_COMMANDS` 是指标清单唯一权威、
  `parse_metric_output` 是输出解析唯一权威（两通道共用，不许另写一份）。
- **报告安全边界**：HTML 内容路由的 iframe 沙箱**不带 `allow-scripts`** + CSP `default-src 'none'`
  （历史报告是磁盘任意 HTML，刻意如此）；布局见 [`docs/dev/report-layout.md`](docs/dev/report-layout.md)。

## 3. 数据与指标的不变量（改指标前必读）

完整清单见 [`docs/dev/agent-notes/metric-invariants.md`](docs/dev/agent-notes/metric-invariants.md)。
常驻规则，违反任一都是 bug：

1. **容量预警只黄标、不改 `verdict`**；单指标查询失败单向降级（只写 `messages`）。
2. **拿不到的指标不要输出该 key**，不许用 0/假值冒充；展示统一走 `slow_sql_format`。
3. **每类阈值只有一个来源**（DB 容量 → `core/config.py`；主机 → `core/host_thresholds.py`；
   慢 SQL 分档 → `core/slow_sql_thresholds.py`；主动告警 → `dao/alert_rules.DEFAULT_THRESHOLDS`
   ——唯一支持项目级覆盖）。引擎读档走 `get_threshold_or_none`，缺档跳过、绝不 80.0 兜底；
   新阈值必须登记唯一来源并在清单挂号。
4. **面向用户的文案一律中文且可操作**；口径差异写进报告，不要"抹平"。
5. **安全策略常量不是指标阈值**（24h 审批 / 5 分钟再鉴别等不进 `alert_rules`）。

## 4. 常用命令

见 [`docs/dev/agent-notes/commands.md`](docs/dev/agent-notes/commands.md)；运维见
[`docs/dev/server-ops.md`](docs/dev/server-ops.md)。

## 5. 版本控制

**日常提交一律在 `develop`**（远程默认分支）；`master` 历史遗留不动。
远程仓库地址见 `git remote -v`。

```bash
git switch develop && git pull --rebase origin develop   # 开工先同步
# …改动…
.venv311/bin/python -m pytest -q                        # 提交前至少跑离线校验
git add -A && git commit -m "…" && git push origin develop
```

- 新增构建/缓存产物时同步补 `.gitignore`/`.dockerignore` 规则。
- `tests/fixtures/selfsigned.key` 是一次性自签测试私钥，允许入库；**真实凭据与
  `targets.json`/`db_instances.json`/`share.json`/`auth.json` 绝不能提交**（都在 `projects/<slug>/` 下）。

## 6. 安全约定

- 登录按可信来源 IP 原子记账，每 15 分钟最多 30 次有效 CSRF 提交。账号锁定、MFA 和邮件重置各有独立规则。
- 飞书 Webhook 保存与发送复用 `core.share.validate_feishu_webhook`。文本与卡片均禁止自动重定向。
- Linux 主机 SSH 指标采集在用户认证前核验 `host_key_trust`（迁移 0053），按项目、IP 和端口隔离。轮换使用修订号，更新和审计同事务。
- Compose 的数据、密钥使用独立绑定挂载，`tmpfs` 仅用于 `/tmp`。镜像按 `requirements-server.lock` 校验 Python 运行依赖。

## 7. 文档

### 7.1 目录与分类

五层组织：怎么用（`user-guide/`）→ 怎么改（`dev/`）→ 为什么（`designs/`）→ 生成物
（`dev/reference/`，**走 `scripts/docsgen/`，不手写**；改完代码重跑对应组并跑 `verify.py`）→
历史（`_archive/`，**只读、禁止新增**）。非 Markdown 资产（SQL/yml 等）进 `assets/`。
新增文档先按规则归位再动笔；失效文档归档不删除（移 `_archive/` 并在其 README 登记去向）。

**分类规则**：标题含"设计"或文件名含 `-design` → `designs/`；开发约定/运维口径 → `dev/`；
用户手册 → `user-guide/`。**过程稿、生成的 prompt、一次性 PoC 默认不入库**（结论沉淀进
`designs/` 或 `dev/`，过程留本地；确需入库先请示仓库主人）。已撤销目录（不要再放）：
`docs/reference/`、`req/`、`ui/`、`superpowers/`、`exports/`、`workbench/`。

**公开仓口径**：`_archive/` 整目录及含内部信息的文件不进公开仓，排除清单见
`docs/assets/2026-11-23-public-exclusions.yml`。提交前可跑 `python3 scripts/check_doc_links.py`
校验相对链接。

### 7.2 同步原则

实现与文档必须同步：改口径/边界时更新对应设计文档小节。细节一律写进子文档，本文只留约定与索引；
改了影响约定的代码就顺手改本文。

