# 运维待办闭环设计（规格）

- 状态：**设计稿（待审阅）**——审阅通过后才进入实现
- 日期：2026-11-13
- 来源：v1.2+ 路线图规划（`../_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md`） §3 第 1 项 / §5 中期验收判据
  （路线图把它排在 v1.3 中期，本次由任务指派提前实施；不改变路线图其它条目的档位）
- 决策：D1-D5 于 2026-11-13 拍板，记录见 §4

> **⚠️ 实现状态注记（2026-11-13，提交时补）**：运维待办的**核心闭环已按另一份设计实现并合入
> develop**（`3ddaa2b4`，规格见 [2026-11-13-ops-todo-closure-design.md](2026-11-13-ops-todo-closure-design.md)）：
> 迁移 0029 `ops_todo`（状态机 pending/acknowledged/resolved）、executor 内存对象挂钩、
> 二级导航第 12 入口、认领/关闭审计。**本稿与已实现版本存在四处实质差异，作为演进提案保留**，
> 差异点采纳与否待拍板（采纳即按本稿增补迭代，不推翻既有表结构的前提下逐项评估）：
> ① **自动关闭**（本轮 ok → closed，`close_note='巡检已恢复'`）——已实现版本刻意人工闭环；
> ② **新建/重开时双通道通知**（飞书 + SMTP，12h 抑制）——已实现版本无通知（自监控链路只覆盖
> 系统级）；③ 数据源走 **`item_result` 行**（kind 仅 http/db）vs 内存对象（五分区含
> flink/rocketmq/k8s）；④ 四元组去重键（含 check_key / occurrence 列）vs 二元组（对象级）。
> 两稿的表结构不兼容，**采纳任一差异项前先定迁移策略**。

---

## 1. 背景（现状事实，均已对照代码核实）

| # | 事实 | 证据 |
| --- | --- | --- |
| F1 | 「运维待办」目前是首页的**派生只读展示**：`overview._watch(projects, hosts)` 纯内存算出异常项目 / 超阈值主机 / 从未巡检，输出 `{level,kind,object,detail,href}`；服务端没有人工待办表，无状态、无认领、无持久化 | `iims_server/web/overview.py:6-8, 326-366` |
| F2 | 巡检逐项结果已完整落 `item_result`，一行 = 一个检查项；`verdict` 只有 `ok` / `fail`；`kind ∈ http/db/hosts`，其中 `hosts` 是快照行不是检查项 | `migrations.py:278-289`（`_M0010_ITEM_RESULT`）、`executor.py:1119-1160`（`_result_row`）、`dao/item_results.py:36-60` |
| F3 | `executor._worker` 在报告落盘后调用 `store_run_results(...)`，把逐项结果与轮次终态写在**同一事务**；此前已有告警检测与时序写入两个「失败绝不拖垮巡检」的单向降级钩子 | `executor.py:270, 394-411, 420-434, 1038-1101` |
| F4 | 写 `RUN_INSPECTION` / 读 `VIEW_REPORTS`；`require_project(cap)` 只从 `request.path_params["project_id"]` 取值，越权抛 `PermissionError` → 全仓统一 **404**（不是 403） | `rbac.py:33-51, 66-78`、`web/deps.py:218-280`、`web/app.py:289-295` |
| F5 | 项目级通知凭据都是密文（AAD 绑 slug）：飞书 `project.feishu_webhook_enc`、SMTP 配置经 `email_notify.load_smtp_config` 读取；`notify.py` 已有「只报忧 / 连续失败升级 / 轮次抑制 / 只推最新轮」策略 | `notify.py:1-42, 188-207, 238-270`、`email_notify.py:77-90, 235-250` |
| F6 | 告警抑制是「per key 12h + 落行留痕 + 发送失败不写 `notified_at`」，但 SQL 绑死 `alert_records` 且依赖 `notified=1`，**不可直接复用**，只借鉴语义 | `dao/alert_records.py:82-89, 217-258`、`alert_engine.py:721-756`、`self_check.py:201-230` |
| F7 | 带 `project_id` 的审计行必须凑齐 `user_id` + `ip`；定时轮次以 `detail.scheduled=True` 作为**唯一例外**。新增审计动作必须同步 `ACTION_LABELS`（AST 双向守卫）与 `DETAIL_KEYS` | `AGENTS.md:380-383`、`dao/audit.py:58-80, 213-240`、`tests/test_server_audit_labels.py`、`tests/test_server_audit_secrets.py:82-115, 1161-1185` |
| F8 | 导航宏是**权威 11 入口**，由 `tests/test_server_web_project_entries.py::_CAPABILITY_PATHS` 钉死；迁移只在 `MIGRATIONS` 末尾追加（当前最新 28）；`test_server_db.py:267-329` 有**表集合与索引集合精确相等**断言；新增追加型表漏登记 `retention._TABLES` 即只增不减 | `_project_nav_macro.html:1-45`、`migrations.py:899-999`、`tests/test_server_db.py:267-329`、`retention.py:53-70, 99+` |

## 2. 目标

1. 巡检 `item_result` 中 `verdict='fail'` 的逐项行 → **自动生成项目级待办**，同一问题重复巡检不重复建。
2. 待办可**认领 → 关闭**，`audit_log` 全程可查；同一键下次巡检通过时**自动关闭**。
3. 新建 / 重开待办时按 12h 抑制窗口推**飞书 + SMTP 双通道**通知，发送失败绝不拖垮巡检。
4. 项目导航新增第 12 个入口；首页现有派生「需要关注」**并存不替换**。

### 非目标（明确不做）

跨项目待办矩阵（路线图 §3 第 3 项另立）、SLA 超时升级、指派/转派、评论流、待办与 `alert_records` 合并、物理删除待办。

## 3. 方案权衡（选型记录）

| 方案 | 优点 | 代价 / 否决理由 |
| --- | --- | --- |
| **A. 状态表 `ops_todo`（选用）** | 每问题一行 upsert，去重语义直白；非追加型不进 retention；列表查询无聚合 | 单行的历史流转靠 `audit_log` + `occurrence` 承载，不保留逐次快照 |
| B. 追加型事件表 + 现算状态 | 全历史可追 | 必须登记 `retention._TABLES`；与 180 天轮次清理耦合；列表需聚合；状态机实现复杂度翻倍 |
| C. 复用 `alert_records` 加待办字段 | 零迁移 | 污染告警 12h 抑制语义，违反「主动告警 / 轮次异常通知两条独立链路」的刻意设计（`AGENTS.md:175-181`） |

## 4. 决策记录（2026-11-13 拍板）

| # | 议题 | 结论 |
| --- | --- | --- |
| D1 | 状态机与恢复语义 | `open → claimed → closed`；巡检通过由执行器**自动关闭**，人工亦可提前关闭；恢复后再失败**重开同一行**（不新建） |
| D2 | 去重键与 fail 范围 | 四元组 `project_slug + source_kind + target_key + check_key`；只取 `item_result` 的 `verdict='fail'` 逐项行，`hosts` 快照行与 flink/rocketmq/k8s 采集失败**不纳入**；`run_id` 只作溯源 |
| D3 | 与首页派生展示 | 并存：`_watch` 逻辑不动，项目导航加第 12 入口，首页增加「未关闭待办」聚合区与跳转 |
| D4 | 通知 | 新建 / 重开时通知，12h 抑制；**飞书 + SMTP 双通道**（项目级密文），通道风险与缓解见 §8.4 |
| D5 | 凭据存储 | 不新增全局凭据；复用项目级密文。为避免重复实现，抽公共发送层 `project_notify.py`（§8.3） |

## 5. 数据模型（迁移 0029）

```sql
CREATE TABLE IF NOT EXISTS ops_todo (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug  TEXT NOT NULL,           -- = 路由里的 project_id（服务端项目主键即 slug）
    source_kind   TEXT NOT NULL CHECK(source_kind IN ('http','db')),
    target_key    TEXT NOT NULL,
    check_key     TEXT NOT NULL,
    title         TEXT NOT NULL,           -- 展示用中文标题，取 item_result.name
    system        TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'open'
                  CHECK(status IN ('open','claimed','closed')),
    claimed_by    TEXT NOT NULL DEFAULT '',  -- user_id；不设外键，账号停用/删除不影响历史
    claimed_at    TEXT NOT NULL DEFAULT '',
    closed_at     TEXT NOT NULL DEFAULT '',
    close_note    TEXT NOT NULL DEFAULT '',
    occurrence    INTEGER NOT NULL DEFAULT 1,-- 第几次出现；重开时 +1
    first_run_id  INTEGER,                  -- 溯源；**刻意不设外键**
    last_run_id   INTEGER,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    detail_json   TEXT NOT NULL DEFAULT '{}',-- 最近一次 fail 摘要；白名单字段，绝不含口令
    notified_at   TEXT NOT NULL DEFAULT '', -- 12h 抑制依据；发送失败不写
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ops_todo_key
    ON ops_todo(project_slug, source_kind, target_key, check_key);  -- 供 ON CONFLICT
CREATE INDEX IF NOT EXISTS idx_ops_todo_list
    ON ops_todo(project_slug, status, last_seen_at DESC);
```

**口径声明**：

- **非追加型状态表**（每问题一行 upsert）：**不登记** `retention._TABLES`，与 `system_health` / `cmdb_asset` 同一理由；历史诉求由 `audit_log`（365 天）承载。
- `first_run_id` / `last_run_id` **不设外键**：`inspection_run` 180 天清理会级联带走待办，而待办是人工闭环状态，不能随轮次消失（`log_error_snapshot` 已有同款取舍，见 `retention.py:58-59`）。轮次被清理后字段退化为历史编号，页面不据此跳转。
- `detail_json` 只写 `item_result.detail_json` 的展示白名单（`messages` / `http_status` / `dns_ok` / `cert_days_left` / 实例 `name`、`kind`、`host`），**绝不写** `username`、口令、密文或 webhook。

## 6. 去重键与状态机

### 6.1 四元组的精确取法（实现即口径）

| 分量 | `kind='http'` | `kind='db'` |
| --- | --- | --- |
| `project_slug` | `executor._worker` 的 `slug` | 同左 |
| `source_kind` | `item_result.kind`（`http`） | `item_result.kind`（`db`） |
| `target_key` | `detail.target.url`，取不到退化 `detail.target.name` | `detail.instance.id`（uuid），取不到退化 `detail.instance.name` |
| `check_key` | `item_result.name` | `item_result.name` |

- 当前数据模型下**一行 = 一个目标的一项检查**，`target_key` 与 `check_key` 常同时出现；分开存是为了让「目标地址/实例换了」与「检查项改名」的去重后果可分别定义，并为未来同目标多项检查留位。
- **目标改名或 URL/实例 id 变更 ⇒ 键变化 ⇒ 视为新待办**；旧键因不再出现在后续轮次而**保持原状态**（见 §7 的「本轮未出现的键不动」），由人工关闭。这是刻意取舍：自动关闭未再出现的键会把「检查项被禁用/删除」误判为「问题已恢复」。
- `run_id` **不进键**，只写 `first_run_id` / `last_run_id` 供溯源。

### 6.2 状态转移

| 触发 | 前置状态 | 后置 | 附带动作 |
| --- | --- | --- | --- |
| 本轮该键 `fail` | 无此行 | `open` | 插行、`occurrence=1`、**通知候选** |
| 本轮该键 `fail` | `open` / `claimed` | 保持原状态 | 只更新 `last_seen_at` / `last_run_id` / `detail_json`；**不通知**、不重置认领人 |
| 本轮该键 `fail` | `closed` | `open`（重开） | `occurrence+1`、清 `claimed_by/claimed_at/closed_at/close_note`、**通知候选**；`notified_at` 保留作抑制依据 |
| 本轮该键 `ok` | `open` / `claimed` | `closed` | `close_note='巡检已恢复'`、写 `closed_at`、**不通知** |
| 人工认领 | `open` | `claimed` | 写 `claimed_by/claimed_at`、审计 |
| 人工关闭 | `open` / `claimed` | `closed` | 写 `closed_at/close_note`、审计 |
| 本轮未出现的键 | 任意 | **不动** | — |

- 人工**不提供重开**操作（只有执行器能重开），避免绕过巡检结论制造悬空待办；YAGNI。
- 关闭备注 `close_note` **非必填**：自动关闭写固定文案，人工关闭可留空。

## 7. 执行器钩子与数据流

**钩子位置**：`executor._worker` 在 `store_run_results(...)` **之后**（`executor.py:431-434` 同事务提交完成、报告已落盘），新增一次 `ops_todo.reconcile_for_run(run_id, slug, conn)` 调用，照 `alert_engine` / `timeseries` 先例包 `try/except` + `logger.exception` 全兜底——**待办生成失败绝不拖垮巡检**，且不改变轮次终态。

**为什么在事务之后**：待办 upsert 与 `item_result` 不要求原子一致（前者是尽力而为的旁路），放进 `store_run_results` 的事务会扩大事务面、让一次通知侧的异常回滚整轮结果；分开写符合既有三个钩子的单向降级模式。

`reconcile_for_run` 的算法：

1. 用 `dao/item_results.list_for_run(run_id, conn)` 取本轮全部行，过滤 `kind IN ('http','db')`。
2. 每行按 §6.1 算出四元组 → 与 `ops_todo` 现有行比对，按 §6.2 生成 `insert / update / reopen / auto_close` 动作集（**一次事务**内批量 upsert）。
3. 收集「新建」与「重开」的行作为通知候选，交给 `ops_todo_notify`（§8），通知在事务**提交后**执行。
4. 本轮未出现的键不动；`hosts` 快照行与 flink/rocketmq/k8s 采集失败（它们计入整轮 `verdict` 但不写逐项行）**不生成待办**——D2 已拍板，边界如实声明。

**scope 口径**：`reconcile_for_run` 由执行器（后台、无当前用户）调用，参照 `dao/item_results.replace_for_run` 的既有例外**不接 scope**；对外可见的列表/统计/状态流转函数一律 `def f(scope: Scope, conn, project_id, ...)`，`scope` 为首个位置参数且无默认值，并在函数体内 `scope.require(project_id)`。守卫 `test_every_scoped_dao_function_puts_scope_first_without_default` 只检查「参数里出现 scope 的函数」，不接 scope 的执行器侧写函数不违规。若新模块需要 `internal_scope()`，须同步 `tests/test_server_scope.py::INTERNAL_ALLOWED` 白名单。

## 8. 通知

### 8.1 时机与抑制

- **只在新建 / 重开时通知**；`open`/`claimed` 行的每轮 upsert **绝不通知**（这是「不刷屏」的第一道闸）。
- **per key 12h 抑制**，与 `alert_records.DEFAULT_SUPPRESS_HOURS` 同默认：候选行 `now - notified_at < 12h` 则跳过发送；重开沿用旧 `notified_at`，所以「恢复后立刻复现」不会因同一问题二次刷屏；超过 12h 才允许再发。
- **发送失败不写 `notified_at`**（F-04 / `self_check.py:225-230` 同款），下一个通知候选会重试；双通道中任一通道成功即视为「已发出」并写 `notified_at`，两个都失败才不写。
- 自动关闭 **不通知**（「只报忧」：恢复不是需要人处理的事件）。
- **任何异常全兜底**：解密失败、SMTP 不可达、webhook 未配置、密钥不可读，一律记日志并返回结构化 `Outcome`，绝不外抛到 `_worker`。

### 8.2 文案

中文、以「运维待办」开头明确区分于轮次异常通知，含项目名、检查项名、失败摘要、待办页直链（`IIMS_BASE_URL` 按调用时读环境变量，与 `notify.py:BASE_URL_ENV` 同款约定），不含任何凭据。

### 8.3 公共发送层（避免重复实现）

新增 `iims_server/project_notify.py`，提供：

- `decrypt_webhook(slug, *, conn) -> tuple[str, str]`：把 `notify.py:188-207` 的 `_webhook_for` 逻辑上移为公开 API；`notify.py` 改为薄调用，**其「只报忧 / 连续失败升级 / 轮次抑制 / 只推最新轮」策略不移入公共层**。
- `send_project_notice(slug, *, conn, subject, text, html_body, send=None) -> ProjectNoticeOutcome`：
  飞书走 `core.share.send_feishu_webhook`；SMTP 走 `email_notify.load_smtp_config(slug, conn=conn)` 组合新增的公开函数 `email_notify.send_plain_notice(config, subject, text, html_body)`（内部仍走既有 `_send_via_smtp`，不复用 `send_alert_email` / `send_threshold_alert_email`——那两者绑死告警专用格式与重试语义）；返回 `{feishu_sent, email_sent, reasons}`，双通道独立失败、互不阻断。

`iims_server/ops_todo_notify.py` 只负责「候选行 → 抑制判定 → 组装文案 → 调 `send_project_notice` → 回写 `notified_at`」，不碰凭据解密与 SMTP 细节。测试注入假 `send`，**绝不发真实 webhook / 真实邮件**（`AGENTS.md` §2 第 2 条）。

### 8.4 已知代价（D4 选双通道，如实声明）

同一个 `fail` 项现在可能同时惊动三条链路：轮次异常通知（飞书 + SMTP，24h 抑制）、主动告警邮件（仅阈值类，12h 抑制）、待办通知（新建/重开，12h 抑制）。缓解措施：

1. 待办通知**只在新建/重开**时发，不是每轮；
2. 待办按自身的 12h 窗口抑制，不沿用轮次通知的窗口；
3. 文案前缀与直链明确标识「运维待办」，与轮次通知可区分；
4. 三条链路的抑制状态**互不读写**，保持 `AGENTS.md:175-181` 的独立性，不合并、不互相置位。

上线后若实测刷屏，优先调待办抑制窗口（单个常量），不改链路结构。

## 9. 权限、审计与页面

### 9.1 权限

| 操作 | 能力 | 说明 |
| --- | --- | --- |
| 列表 / 详情 / 筛选 / 统计 | `VIEW_REPORTS` | viewer 不断链 |
| 认领 / 关闭 / 批量关闭 | `RUN_INSPECTION` | 与告警状态流转同权限（`routes_alerts.py:40-41, 156-190`） |

所有 POST 走 `deps.check_csrf`；越权由 `require_project` 统一转 **404**（不泄露存在性，`tests/test_server_web_alerts.py:462-486`）。不提供删除接口。

### 9.2 审计动作

| action | 触发 | `user_id` / `ip` | detail 键 |
| --- | --- | --- | --- |
| `ops_todo_generated` | 执行器新建 | 空 + `scheduled=True` | `todo_id, run_id, source_kind, target_key, check_key` |
| `ops_todo_reopened` | 执行器重开 | 空 + `scheduled=True` | `todo_id, run_id, occurrence` |
| `ops_todo_auto_closed` | 执行器恢复关闭 | 空 + `scheduled=True` | `todo_id, run_id` |
| `ops_todo_claimed` | 人工认领 | 真实用户 + `client_ip` | `todo_id` |
| `ops_todo_closed` | 人工关闭 | 真实用户 + `client_ip` | `todo_id, close_note` |

- 五个动作均写 `project_id=slug`（待办是项目级事实，审计行不能丢项目归属）。自动生成/重开/自动关闭属**定时轮次同一例外**：`user_id`、`ip` 留空、`detail.scheduled=True`，由 `test_server_audit_secrets.py:1178-1183` 的守卫按该标记放行；**绝不伪造系统用户**（会破坏首个超管创建逻辑）。人工认领/关闭则必须凑齐真实 `user_id` + `client_ip`，且不带 `scheduled` 标记。
- 必须同步 `dao/audit.py::ACTION_LABELS` 中文标签与 `tests/test_server_audit_secrets.py::DETAIL_KEYS`；AST 双向守卫既查缺失也查孤儿标签。

### 9.3 页面与导航

- 新模块 `iims_server/web/routes_ops_todo.py`，路径 `/projects/{project_id}/todos`；模块内静态段先于动态段（`/todos` 列表、`/todos/{todo_id}/claim`、`/todos/{todo_id}/close`）。
- 模板 `iims_server/web/templates/ops_todo.html`：`{% extends "base.html" %}` + `project_nav` 宏 + CSRF 隐藏域 + `flash`；列表 `_PAGE_SIZE=20`、按状态/来源筛选、303 重定向带 `flash`（照 `routes_alert_pages.py:185-261, 553-621`）。
- `app.py` 在 `alert_pages_router` 之前 `include_router`（`web/app.py:270-273` 附近；`bundle` 必须先于 `projects` 的既有顺序不动）。
- `_project_nav_macro.html` 的 `entries` 追加 `('todos', '运维待办')`，注释「权威 11 入口」改 12；同步 `tests/test_server_web_project_entries.py::_CAPABILITY_PATHS`。新入口仍是 `VIEW_REPORTS`，与其余 11 个一致。

### 9.4 首页（D3 并存）

- `overview._watch(projects, hosts)` **一行不改**，派生「需要关注」区块保持原样。
- 在其上方新增「未关闭待办」聚合区：按**当前用户可见项目**（`for_projects(...)` 的 Scope，绝不用 `internal_scope()`）查 `dao/ops_todo.count_open_by_project(scope, conn)`，逐项目显示 `未关闭 N` 与待办页链接。这要求首页装配层把 `conn` 与当前 Scope 传给 overview（一处小改动，不改 `_watch` 纯函数签名）。
- 两区块**各自独立**，不做并集、不统一 href 语义。

## 10. 模块改动清单

| # | 文件 | 改动 |
| --- | --- | --- |
| 1 | `iims_server/migrations.py` | 追加 `_M0029_OPS_TODO` + `MIGRATIONS` 末尾一条（§5）；`SCHEMA_VERSION` 自动取末条，不手写 |
| 2 | `iims_server/dao/ops_todo.py`（新） | `reconcile_for_run`（执行器侧，不接 scope）、`list_by_filter` / `count_by_filter` / `count_open_by_project` / `claim` / `close`（scope 首参无默认值 + `require(project_id)`） |
| 3 | `iims_server/executor.py` | `store_run_results` 之后新增 `ops_todo.reconcile_for_run` 钩子，全兜底 |
| 4 | `iims_server/project_notify.py`（新） | 公开 `decrypt_webhook` / `send_project_notice`（§8.3） |
| 5 | `iims_server/notify.py` | `_webhook_for` 改薄调用 `project_notify.decrypt_webhook`；策略逻辑不动 |
| 6 | `iims_server/email_notify.py` | 新增公开 `send_plain_notice`（纯文本/HTML 发送包装，内部复用 `_send_via_smtp`），供 `send_project_notice` 调用；既有告警/周报路径不动 |
| 7 | `iims_server/ops_todo_notify.py`（新） | 抑制判定 + 文案 + 双通道 + `notified_at` 回写，全兜底 |
| 8 | `iims_server/web/routes_ops_todo.py`（新）+ `templates/ops_todo.html`（新） | §9.3 |
| 9 | `iims_server/web/app.py`、`templates/_project_nav_macro.html`、`web/overview.py` | 路由注册、第 12 入口、首页聚合区 |
| 10 | `iims_server/dao/audit.py` | `ACTION_LABELS` 补 5 个中文标签 |
| 11 | `tests/` | 见 §12；`test_server_db.py` 表/索引集合、`test_server_web_project_entries.py` 12 入口、`test_server_audit_labels.py` / `test_server_audit_secrets.py` 新动作、`test_server_scope.py` 白名单（如需） |
| 12 | `AGENTS.md`、`docs/dev/architecture.md`、`docs/_archive/2026-12-21-process/plans/2026-11-13-v1.2-roadmap-planning.md` | 索引同步、模块清单、§3.1 状态改「已实现」并指向本设计稿；**仅在实现合入时同步**，设计稿阶段不改这三处 |

## 11. 红线与错误处理

- **绝不连真实数据库 / 发真实 webhook / 发真实邮件**：测试用假连接与注入的 `send`（`AGENTS.md` §2 第 2 条）。
- **绝不导入 Qt**；`iims/core` 与 `iims_server` 边界不变。
- **通知、待办生成失败绝不拖垮巡检**：三个新旁路各自 `try/except` 收敛，轮次终态与报告不受影响（与 `alert_engine` / `timeseries` / `notify.run_completed` 同款）。
- **凭据绝不进日志、审计、页面、报告**：webhook / SMTP 密码只在内存解密一次；`detail_json` 用白名单。
- **单 worker + 进程内调度**不变；本特性不新增调度 job。
- **行级过滤只在 DAO 层**；首页聚合必须走 `for_projects` 的 Scope，不得用 `internal_scope()` 泄露其它项目数据。
- 路径与外链前缀**按调用时读环境变量**，不模块级固化（`AGENTS.md` §2 第 5 条、`notify.py:BASE_URL_ENV`）。

## 12. 验收标准（AC）与测试策略（全部离线）

| AC | 判据 | 测试落点 |
| --- | --- | --- |
| AC1 | `fail` 逐项行生成待办；`ok` 行、`hosts` 快照行、flink/rocketmq/k8s 采集失败不生成 | `tests/test_server_ops_todo_dao.py`（新，边界表） |
| AC2 | 同一四元组重复巡检不重复建；`last_seen_at`/`last_run_id` 前进；`occurrence` 不变 | 同上 |
| AC3 | 恢复自动关闭（写 `close_note`）；恢复后再失败重开同一行、`occurrence+1`、清认领人 | 同上 |
| AC4 | 目标改名/URL 变更产生新键；旧键保持原状态不被自动关闭；本轮未出现的键不动 | 同上 |
| AC5 | 所有对外 DAO 函数 `scope` 首参无默认值；`for_projects([])` 越权抛 `PermissionError` | 同上 + 既有 `test_server_memberships.py` 守卫 |
| AC6 | 新建/重开通知双通道各发一次；12h 内抑制；发送失败不写 `notified_at`；未配置/解密失败降级不抛 | `tests/test_server_ops_todo_notify.py`（新，假 send） |
| AC7 | viewer 读 200 / 写 404；缺 CSRF 400；认领/关闭 303 + flash + 审计行齐全 | `tests/test_server_ops_todo_pages.py`（新） |
| AC8 | 第 12 导航入口；首页聚合区只显示当前用户可见项目 | `tests/test_server_web_project_entries.py`、`tests/test_server_ops_todo_pages.py` |
| AC9 | 迁移幂等、表/索引集合断言同步；审计标签 AST 双向守卫绿；`INTERNAL` 白名单守卫绿 | `tests/test_server_db.py`、`test_server_audit_labels.py`、`test_server_scope.py` |
| AC10 | executor 钩子接入：monkeypatch `_load_items`/`_run_core` 跑一轮，断言待办落库；钩子抛异常时轮次仍为终态 | `tests/test_server_inspection.py` |
| AC11 | 全量离线测试通过 | `pytest`（用工作区内 `--basetemp`，避开沙箱对系统临时目录的代理） |

## 13. 刻意不做 / 已知边界

- 不做物理删除、指派/转派、评论、SLA 超时升级、跨项目矩阵。
- **flink / rocketmq / k8s 采集失败与 `hosts` 快照不生成待办**（D2）：它们计入整轮 `verdict='fail'` 但不写 `item_result` 逐项行，接入需要额外标识映射，留待后续条目。这是本期**已知覆盖缺口**，页面不宣称「所有失败项都有待办」。
- 「本轮未出现的键不动」意味着检查项被删除/禁用后，其待办需人工关闭；不做自动推断。
- 待办表不进趋势、不上 `/site`、不做历史曲线（状态表，历史由审计承载）。
- `notify.py` 的轮次通知策略与 `alert_engine` 的告警抑制**保持独立**，本特性不读写其抑制状态。
