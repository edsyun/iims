# 任务：把日志错误分析 + 慢 SQL 增强并入 IIMS，作为项目级日常运维监控入口

> 本提示词面向在本仓库工作的 AI 编码代理。前提是你已读过 `AGENTS.md` 与
> `docs/dev/architecture.md`；本文件只写**本次改动特有**的约束，与 `AGENTS.md` 冲突时以代码为准。
>
> 前序产物 `docs/prompts/log-slow-sql-dashboard-prompt.md` 是**独立单文件原型**的规格，
> 数据口径与实测基线仍然有效，但**交付形态作废**：不再产出 `docs/ui/*.html` 静态原型，
> 而是在 `iims_server/` 里落成真实路由 + 页面 + DAO。原型里的 `MOCK` 对象逐字段对应下文的数据层。

---

## 0. 结论先行：能并入，但有三个前提

**能。** 而且应当并入——它和"数据库巡检 / 主机巡检 / 告警管理"是同一类东西：按项目、按天、看健康度。
做成独立页面会立刻出现三份重复实现（权限、筛选、空态、趋势图各一套）。

但有三个前提，任一不满足就会退化成"外挂页面"：

1. **必须走双通道数据模型**，不能只用一种。
   巡检快照（SQLite）负责趋势、环比、历史回溯、告警；实时查询（Doris）负责"现在到底怎么了"。
   只用快照 → 数据滞后一个巡检周期，排查时没法用；只用实时 → 每次翻页都打生产库，单 worker 会被拖死。
2. **页面请求必须有过硬的闸门**。服务端 `workers=1` 是**写死**的（`iims_server/cli.py:489`），
   一条 30 秒的 Doris 查询会让整站所有用户一起转圈。所以：短超时 + TTL 缓存 + 行数硬上限 + 失败快速降级。
3. **指标口径必须单源**。快照和实时两条通道的"错误数""错误率""慢 SQL 次数"必须是**同一个纯函数**算出来的，
   否则页面上"快照说 3 个、实时说 652 个"，用户会当成 bug 报给你，而且他没错。

---

## 1. 必须复用的既有资产（不许重写）

先读这些，再动手。括号里是"为什么不能另起一套"。

| 资产 | 路径 | 说明 |
| --- | --- | --- |
| 项目级导航 | `iims_server/web/templates/_project_nav_macro.html` | **权威入口清单**，当前 10 个 tab。新增 tab 必须同时改这里与测试（见 §5.1） |
| 入口守卫测试 | `tests/test_server_web_project_entries.py` 的 `_CAPABILITY_PATHS` | 页面存在但导航没入口，这条测试会红——这正是它存在的意义 |
| 能力依赖 | `iims_server/web/deps.py::require_project` | 路径参数**必须叫 `project_id`**（值 = 项目 slug）。写成 `{pid}` 会让能力校验从查询串取值，产生静默越权 |
| Scope 防线 | `iims_server/dao/scope.py` + `dao/slow_sql_history.py` | 按项目取数的 DAO：`scope` 是**第一个位置参数、无默认值**，漏传即 `TypeError`，由 `tests/test_server_memberships.py` 自动扫描 |
| 迁移清单 | `iims_server/migrations.py` | **只在末尾追加**，当前最高 `Migration(25, "cmdb")`。`SCHEMA_VERSION = MIGRATIONS[-1].version`，不要硬编码 |
| 实时只读连库 | `iims_server/db_tools/snapshot.py`、`routes_db_tools.py` | 已有"解密凭据 → 打开实例 → 只发 SELECT/SHOW"的成熟通道，照它做，别自己写连接管理 |
| 渲染入口 | `iims_server/web/rendering.py::render` | 自动注入 `user` / `csrf_token` / `capabilities` / `context_path`；模板里拼站内 URL 一律用 `context_path` |
| **已有慢 SQL 全套** | `routes_slow_sql.py`(315 行)、`dao/slow_sql_history.py`、`templates/slow_sql.html`、`slow_sql_detail.html`、`_slow_sql_macro.html`、`core/slow_sql_view.py`、`slow_sql_thresholds.py`、`slow_sql_format.py` | **慢 SQL 不是新建，是增强**。见 §1.1 |
| Doris 采集实现 | `iims/core/db_checkers.py::_collect_doris_slow_queries` | 已有 `audit_log` 采集：`is_internal=0`、`state IN ('EOF','OK')`、`COALESCE(NULLIF(sql_digest,''), sql_hash)`、`MAX_BY(stmt, query_time)`、`_DORIS_AUDIT_COLUMNS` 前 8 列必需/后 6 列可选降级。**新增的实时查询必须复用同一份 SQL 常量与列序解包**，不许抄一份改改 |
| 视图层原则 | `iims/core/slow_sql_view.py` 模块注释 | "必须不分叉的是**逻辑**（阈值、涨跌、0→「-」语义），markup 本来就该不同"。日志看板照此拆：`iims/core/log_view.py` 出模型，Jinja 模板出 markup |

### 1.1 慢 SQL：改哪、不改哪

现有页面读的是 **SQLite 巡检快照**（近 30 天从 `item_result.detail_json` 实时提取，更早从 `slow_sql_history` 归档）。
它回答的是"这轮巡检看到的 Top N 慢 SQL"，**不回答**"审计表里到底有多少条、按模板怎么聚、为什么慢"。

所以：

- **保留** `routes_slow_sql.py` 的现有路由与页面，作为"巡检快照"页签，一个字都不改行为；
- **新增**一个页签"实时审计"，走 Doris 实时查询（下文 §3.2 通道 B），用 `_collect_doris_slow_queries` 的那套过滤条件；
- **不要**新建第二个 `/slow-sql` 路由，也不要把现有页面推倒重写。两个页签共用一个 `render` 调用。

---

## 2. 页面挂载点决策（已定，不要重新讨论）

在项目级导航新增**第 11 个 tab**：

```
/projects/{project_id}/logs        → 日志监控（默认当天）
/projects/{project_id}/logs/{log_id}  → 单条详情（可选，弹层优先）
```

理由：这是**每天都要看**的东西，藏进"数据库巡检 → 某个实例 → 详情 → 慢 SQL"这种四级路径里，
实际结果就是没人用（现有慢 SQL 页面就吃了这个亏，它刻意不在 tab 条里）。

必须同步改的三处：

1. `_project_nav_macro.html` 的 `entries` 列表加 `('logs', '日志监控')`，
   并把模块注释里"**权威 10 入口**"改成 11，注释中的入口清单同步；
2. `tests/test_server_web_project_entries.py::_CAPABILITY_PATHS` 加 `"logs"`；
3. `docs/dev/architecture.md` 的模块清单与路由注册顺序一节。

tab 顺序建议插在 `instances`（数据库巡检）之后——它俩看的是同一个库的两面。

---

## 3. 数据架构：双通道

### 3.1 通道 A · 快照（SQLite，随巡检轮次落库）

**用途**：趋势、环比、历史回溯、告警评估。数据延迟 = 巡检周期（当前按天），这是可接受的。

新增迁移 `Migration(26, "log_monitor", ...)`，追加在 `migrations.py` 末尾：

```sql
-- 每轮巡检每个项目的日志错误摘要（趋势与告警的唯一数据源）
CREATE TABLE IF NOT EXISTS log_error_snapshot (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id        INTEGER NOT NULL,
  project_slug  TEXT    NOT NULL,
  instance_uuid TEXT    NOT NULL,          -- 哪个 Doris 实例采的
  gen_day       TEXT    NOT NULL,          -- 'YYYYMMDD'，对应 log_record.GEN_DAY
  tenant_id     INTEGER NOT NULL,
  total_count   INTEGER,                   -- NULL = 不可得，不是 0
  error_count   INTEGER,
  warn_count    INTEGER,
  error_rate    REAL,
  affected_apps INTEGER,
  reason_json   TEXT,                      -- [{"reason":..,"count":..,"app":..,"api":..}]
  collected_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_log_snap_proj_day ON log_error_snapshot(project_slug, gen_day);
CREATE UNIQUE INDEX IF NOT EXISTS idx_log_snap_run ON log_error_snapshot(run_id, instance_uuid, gen_day);
```

**关键约定**：

- `NULL` 表示"取不到"，`0` 表示"确实是 0"。**不许用 0 冒充不可得**（`AGENTS.md` §4.3 同款要求）。
- `reason_json` 存已归一化的原因模板（UUID→`<UUID>`、数字→`<N>`），不存原始正文。
- 幂等：同一 `(run_id, instance_uuid, gen_day)` 重复采集用 `INSERT ... ON CONFLICT DO UPDATE`，不产生重复行。

**采集入口**：复用 `_collect_doris_slow_queries` 的调用位置（`check_db_instance` 的 doris 分支，见 `db_checkers.py:73`），
新增 `_collect_doris_log_errors(cur, metrics, messages, params)`，同样的 `_guard` 包裹——**采集失败只写 messages，不影响巡检结论**。

新增配置（放 `iims/core/config.py`，与 `DB_DORIS_SLOW_SQL_*` 并列，环境变量可覆盖）：

| 常量 | 默认 | 说明 |
| --- | --- | --- |
| `DB_LOG_ERROR_LOOKBACK_DAYS` | 1 | 只采当天（`GEN_DAY = 当天`），跨多天请显式加大 |
| `DB_LOG_ERROR_REASON_TOP_N` | 20 | 原因模板条数 |
| `DB_LOG_ERROR_ENABLED` | True | 关闭时**不查库也不写指标**，与 `DB_DORIS_SLOW_SQL_TOP_N<=0` 的语义一致 |

### 3.2 通道 B · 实时（Doris，按需查询）

**用途**：用户点"实时刷新"、或当天快照尚未生成时兜底。**不作为默认路径**。

**必须走连接池**，不能每次新建连接。实测（`docs/designs/2026-11-13-log-query-cache-pool-assessment.md`）：

```
TCP 握手 4.2ms  |  完整建连 243ms（认证+会话初始化 238.8ms，占 98%）
建连 + 聚合查询 322ms  |  复用连接 + 聚合查询 65ms   → 池化省 79.9%
```

**瓶颈是建连，不是 SQL**。任何"优化 SQL"的努力在这里都是白费——之前用 `mysql -e`
命令行测出的"0.3~0.6 秒"是 CLI 进程启动 + 建连 + 查询，**真实查询只要 65ms**。

```
服务层：secretstore 解密 → as_core_instance 转 core 模型
        → log_query.fetch(name, params, pool=...)（白名单 + 缓存 + 只读）
        → doris_pool（复用连接）→ 只发 SELECT → 解包
```

**两层都已实现（2026-11-13），直接复用，不要重写**：

- `iims_server/doris_pool.py`：自建池（~100 行，**不引 DBUtils/SQLAlchemy**），24 个离线用例全绿，
  真库冒烟"20 次查询仅 1 次建连"。入口 `get_pool(key, factory)` / `run(key, factory, fn)` / `close_all()`；
  `run()` 已内建"断连换连接重试一次"，调用方不必再包 try/except。
- `iims_server/log_query.py`：9 条白名单查询 + TTL 缓存 + 只读守卫（42 个用例全绿）。
  入口 `fetch(name, *, pool, params)` → `QueryOutcome(state, rows, reason)`；
  **任何异常都不上抛**，路由层不需要写 try/except。查询名清单见该模块 `LOG_QUERIES` / `SLOW_QUERIES`。

设计要点（复用前必须知道）：

- 用 `queue.Queue` 存空闲连接，`size=4`（`IIMS_DORIS_POOL_SIZE` 可配），`acquire_timeout=2s`；
- factory **复用** `iims/core/db_checkers.py::open_mysql_connection`，不另写连库路径；
- factory 里显式 `charset`，但理由是"编码显式化"——**不是**因为不传就连不上（见附录 B 第 9 条）；
- 握手被服务端掐断（2006/2013）时 factory 重试一次；2003（连不上）不重试；
- 建连后立刻 `SET query_timeout = 3`（session 级，实测默认 900s）；
- 闲置 > 60s 才 `ping`（探活本身 61ms，不能每次做）；
- `ping(reconnect=True)` **已废弃**（pymysql 2.2.8 `DeprecationWarning`），必须"丢弃 + 重建 + 重设 session 变量"；
- `OperationalError` → 标记 broken → 用新连接**重试一次**（全只读，安全），二次失败才向上抛；
- 日志与慢 SQL **共用同一个池**（同实例同凭据），按 `(host, port, user, db)` 分键。

**闸门（四条，缺一不可）**：

1. **超时**：`connect_timeout=5`，会话 `query_timeout=3`。超时即返回"数据暂不可用"。
2. **TTL 缓存**：进程内 `dict + Lock`，key = `(project_slug, instance_uuid, kind, gen_day, tenant_id, filters_hash)`，
   TTL 30 秒，`maxsize=256` LRU 淘汰。**不用 `functools.lru_cache`**（不认 TTL）。
   实测 Doris **没有**结果缓存（同 SQL 连查 10 次仍 65~70ms），缓存是真收益；顺带抹平 126ms 级抖动。
   **明细与异常结果不缓存**。
3. **行数上限**：明细 `LIMIT <= 200`；`stmt` / `content` 出库前 `LEFT(col, 500)` 截断。
4. **并发**：靠池的 `acquire_timeout` 兜底（拿不到连接 2s 内返回"繁忙"），
   **不要**再用 `threading.Semaphore`——它只限流不省时，两套限流会让故障时更难定位。

**失败语义**（三态必须分开，这是最容易做错的地方）：

| 情况 | 页面显示 | 禁止 |
| --- | --- | --- |
| 连不上 / 超时 / 无权限 | "数据暂不可用（原因）" | 显示 0 |
| 审计未开启（`enable_audit_plugin=false`） | "审计日志未开启，需 DBA 开启" | 显示 0 |
| 查询成功但确实无数据 | "当天 0 条" + "近 7 天有 N 条，可切换" | 显示空白 |

### 3.3 口径单源

新建 `iims/core/log_view.py`（纯函数，标准库 + `iims.core` 内部，**不 import 任何驱动**）：

```python
def error_rate(error_count: int | None, total_count: int | None) -> float | None
def classify_reason(content: str, exception_info: str | None, source: str | None) -> str
def group_reasons(rows: Iterable[Mapping]) -> list[dict]      # 归一化 + 计数 + 首次/最近时间
def spike_note(daily_counts: Sequence[tuple[str, int]]) -> str  # 突增判定（复用 slow_sql 的阈值语义）
def build_log_view(snapshot_rows, live_rows=None) -> dict     # 两条通道共用
```

`classify_reason` 必须实现三级归因 + 业务噪音白名单（§4.2），**快照通道和实时通道都调它**。
单测覆盖：空输入、全空 digest、`0 vs None`、中文分词边界、噪音白名单命中。

---

## 4. 指标与查询铁律

### 4.1 两套数据源，规则不通用（写错必报错）

| | `log_record` | `__internal_schema.audit_log` |
| --- | --- | --- |
| 时间过滤 | **必须** `GEN_DAY = YYYYMMDD`（RANGE 分区 34→1） | **没有** `GEN_DAY`，只能 `time >= ... AND time < ...` |
| 分区 | 按天，约 34 个 | 按天，默认保留 30 天 |
| 库 | `dfrhn_db` | `__internal_schema` |
| 固定过滤 | `TENANT_ID = ?` | `is_query=1 AND state IN ('EOF','OK') AND is_internal=0` |

**通用铁律**：

1. 禁止 `SELECT *`，显式列名。
2. 明细必须 `LIMIT`；翻页用 keyset 游标 `(GEN_TIME, ID)`，**禁止 `OFFSET`**（`limit: N+100` 会下推到每个 tablet，随 N 线性放大）。
3. 无 `ORDER BY` 的 `LIMIT` 在 10 个 tablet 并行下**结果不确定**，且表在实时写入——必须显式排序。
4. 计数用 `COUNT(*)`（可走 `COUNT_ON_INDEX`），别用"查明细再数行数"。
5. 正则 / 归一化只作用在**已按 `LOG_LEVEL` 过滤后**的小结果集上。

**日志侧额外**：

6. 中文会被分词。`MATCH_ANY '电子价签增量推送'` 是**词元级任一命中**，实测约 40% 误召回。
   要精确短语用 `MATCH_PHRASE`，要"两个词都出现但不要求相邻"用 `MATCH_ALL`。
7. 多词写成一个空格分隔的字符串（`MATCH_ANY 'mallId timeout'`），不写逗号。
8. `APP_ID` 恒为 `810572`，**不能当应用维度**；应用维度用 `SOURCE`。

### 4.2 错误口径

- 错误数 = `LOG_LEVEL = 'ERROR'`；`WARN` 单列次级指标，**不计入**错误。
- 三级归因，逐级兜底：
  - L1 `EXCEPTION_INFO` 中的异常类名（`REGEXP_EXTRACT(EXCEPTION_INFO, '([A-Za-z0-9_.]+(?:Exception|Error))', 1)`）；
  - L2 `SOURCE` + `LOGGER_CLASS` + 失败 API（`REGEXP_EXTRACT(CONTENT, 'Call API failure:\[([^\]]+)\]', 1)`）；
  - L3 消息模板：UUID→`<UUID>`、数字→`<N>`、空白压缩后 `GROUP BY`。
- **业务噪音白名单**（单独标记、不计入故障数、但可查）：如「未查到该门店下的商品信息」这类
  被记成 ERROR 的**正常业务空结果**。白名单放 `iims/core/log_view.py` 常量，可配置。

### 4.3 慢 SQL 口径

沿用 `_collect_doris_slow_queries` 的既有语义，不重新定义：阈值 `DB_SLOW_SQL_DEFAULT_SECONDS`、
回看 `DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`、Top N `DB_DORIS_SLOW_SQL_TOP_N`。
新增的是**归因标签**（只在慢 SQL 子集上做，成本可忽略）：`LIKE 模糊搜索` / `跨多分区` / `全列查询` / `无 LIMIT` / `其他`。

---

## 5. 路由、模板、权限

### 5.1 路由表

| 方法 | 路径 | 能力 | 说明 |
| --- | --- | --- | --- |
| GET | `/projects/{project_id}/logs` | `VIEW_REPORTS` | 页面（默认当天、默认走快照通道） |
| GET | `/projects/{project_id}/logs/live` | `VIEW_REPORTS` | 实时刷新（JSON，供页面 XHR；只读 GET，无 CSRF） |
| GET | `/projects/{project_id}/logs/{log_id}` | `VIEW_REPORTS` | 单条详情（或降级为页面内弹层，二选一） |
| GET | `/projects/{project_id}/slow-sql` | `VIEW_REPORTS` | **已存在**（历史采集）；头部加页签导航切"实时审计"（✅ 实现用**独立路径**而非 `?tab=`，见下行） |
| GET | `/projects/{project_id}/slow-sql/audit` | `VIEW_REPORTS` | ✅ 已实现：审计表实时聚合页（必须排在 `/slow-sql/{instance_id}` 之前） |
| GET | `/projects/{project_id}/slow-sql/audit.json` | `VIEW_REPORTS` | ✅ 已实现：同上 JSON（原计划的 `/slow-sql/live` 改名 `audit`，避免与日志页 `live` 语义混淆） |

约定：

- 所有路由 `dependencies=[Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]`；
- 页面路由带 `deps.check_csrf`，无状态 GET JSON 不带（与 `routes_slow_sql.py` 头部注释一致）；
- 路由注册追加到 `web/app.py` 的 `include_router` 列表**末尾**（`routes_projects` 的 `/projects/{project_id}` 是通配，顺序错了会吞掉新路径）；
- 跨站重定向一律走 `deps.context_url`，模板拼 URL 一律用 `context_path`。

### 5.2 模板

- 新建 `templates/logs.html`，继承 `base.html`，首行 `{{ project_nav(...) }}`（参数显式传，宏体内读不到全局上下文）；
- 图表**不引 Chart.js CDN**——现有页面无外部 JS 依赖，内网部署拉不到 CDN 会白屏。
  趋势图用内联 SVG 或纯 CSS 柱状（参考 `docs/ui/database.html` 的做法），或复用 `core/trend_chart.py`（若已有）；
- 样式只加进 `static/app.css`，不引第二份样式表；深色主题必须可用（`:root[data-theme="dark"]`）。

### 5.3 权限与安全

- 能力一律 `VIEW_REPORTS`（viewer 不断链，与现状一致）；
- **页面不接受任何用户提交的 SQL**。`db_tools` 的先例是"落盘时重新对比，而不是接收客户端回传的 SQL"，
  这里同理：过滤条件只能是枚举/日期/关键词，SQL 由服务端白名单拼装 + 参数化；
- 凭据绝不进日志、不进 URL、不下发前端；`stmt` / `content` 展示前脱敏（手机号、身份证、token）；
- 采集/查询失败记 `messages`，不写 `warnings`（后者是容量预警徽标口径专用）。

---

## 6. 性能红线（单 worker 场景，必须逐条自检）

基线（实测，见 `docs/designs/2026-11-13-log-query-cache-pool-assessment.md`）：
**复用连接查询 65ms，新建连接 + 查询 322ms，缓存命中 <1ms。**

1. 首屏不查 Doris。实时查询由用户动作触发（P3 实现为"默认不查，点『载入实时数据』才发"；
   P4 会加 SQLite 快照，届时首屏读快照、仍然不碰 Doris）。
2. 实时查询 **P95 < 1.2s，硬超时 1.5s**。超时直接降级文案，**不重试、不排队**。
   阈值不能放到 3s——真实查询只要 65ms，3s 会把"建连退化 / 网络劣化"掩盖成正常。
3. 一次实时请求最多 **5 条** Doris 查询（概览 / 趋势 / 原因 Top / 失败 API / 明细），**串行**，
   全部打在同一个分区上，实测合计 **312ms**（概览 63 + 趋势 66 + 原因 73 + API 85 + 明细 103 级）。
   - **不要**为了"只发一条"把四个聚合 UNION 起来：Doris 的 `UNION ALL` 每个分支各扫一遍表，
     扫描量完全一样，还失去了"每条各自 30s TTL 缓存"的能力（命中率反而降）。
   - 空态会多一条 `log.recent`（近 7 天分布，实测 115ms、`partitions=8/34`），只在 `total=0` 时发。
   - 上限的目的不是"数越少越好"，而是**别把十几次查询挂在一次页面渲染里**。
4. **必须走连接池**；同一进程连续 20 次查询，建连总次数应 ≤ 4（这是池生效的硬证据）。
5. 缓存 TTL 30s + `maxsize=256`；缓存 key 必须含 `project_slug`，否则跨项目串数据；明细与异常不缓存。
6. 明细 `LIMIT <= 200`；大文本列出库前 `LEFT(..., 500)`。
7. 慢查询看门狗：单条执行 > 1s 记一条 WARNING（含 `project_slug`、`kind`、耗时、是否命中缓存），便于事后定位。
8. 进程退出时 `pool.close_all()`，不留残留会话。

---

## 7. 测试要求（不连真库是硬约束）

- **绝不连真实 Doris**（`AGENTS.md` §2.2）：用 `_connect=lambda i: fake_conn` 注入假连接，或 monkeypatch 驱动；
- 会落盘的测试先重定向 `config.DATA_DIR` / `config.REPORTS_DIR` / `report_module.REPORTS_DIR` / `db_config.DATA_DIR`（§2.3）；
- 新增守卫测试（照 `test_server_web_project_entries.py` 的写法）：
  1. 导航里有 `logs` tab，且 href 可达（`_CAPABILITY_PATHS` 加 `"logs"`）；
  2. **`/projects/{slug}/logs` 必须登记进 `test_server_projects_isolation.py` 的 `_PAGE_TEMPLATES`**，
     并同步末尾的 `len(pages) == len(_PAGE_TEMPLATES) == N` 计数断言。
     不登记会被 `test_page_scan_list_covers_every_rendering_get_route` 抓出来——那条护栏就是为了
     "新页面不许成为密文扫描盲区"。日志页登记是安全的：本例走首屏（无 `live=1`）⇒ `not_loaded`，
     **一条查询都不发、也不建连**，不违反"绝不连真库"；
  3. 未登录访问 `/projects/x/logs` → 303 `/login`；无权限 → 403；
  4. 实时查询超时时页面返回"数据暂不可用"且 HTTP 200（不 500）；
  5. 审计未开启时返回"审计日志未开启"，**断言不出现 "0 条"**；
  6. 所有新 DAO 函数的第一个位置参数是 `scope` 且无默认值（`test_server_memberships.py` 自动扫描，确保被覆盖）；
  7. 迁移从头跑到 26 幂等（跑两遍不报错）。
- 单测覆盖 `iims/core/log_view.py` 全部纯函数，含 `0 vs None` 语义。

---

## 8. 交付清单（文件级，带实现状态）

> 状态截至 **2026-11-13 P3**：日志监控主链路（导航 → 页面 → 实时查询 → 连接池 → 缓存）已落地，
> 4 个新测试文件共 **110 例全绿**。
> **快照通道未做**（`log_snapshot` DAO / `Migration(26)` / `db_checkers` 采集 / `config` 常量），属 P4。
> 先做实时通道的理由：日志页的第一需求是"看当天到底错在哪"，实时查到就能用；
> 快照只是把"首屏默认不查"升级成"首屏读缓存"，是体验优化，不是功能前提。

**新增**

```
iims/core/log_view.py                     # ✅ 纯函数：日期解析/夹紧、错误率、趋势装配、原因归因、脱敏（466 行）
iims_server/doris_pool.py                 # ✅ 自建连接池：queue.Queue、零新依赖、1105 双义判读（453 行）
iims_server/log_query.py                  # ✅ 白名单 SQL（12 条）+ TTL 缓存 + 导入期只读守卫（846 行）
iims_server/web/routes_logs.py            # ✅ 页面 `/logs` + 实时 JSON `/logs/live`（474 行）
iims_server/web/templates/logs.html       # ✅ 页面：六种 state 分支 + 5 KPI + 纯 CSS 趋势 + keyset 翻页（318 行）
tests/test_server_doris_pool.py           # ✅ 24 例：复用/满额/探活/轮换/断连/1105/并发
tests/test_server_log_query.py            # ✅ 37 例：守卫/缓存/四态/建连重试
tests/test_core_log_view.py               # ✅ 28 例：纯函数 + `0 vs None` 语义
tests/test_server_routes_logs.py          # ✅ 25 例：权限/首屏快照与不查库/状态文案/脱敏/游标校验
--- 快照通道 P4 已完成（2026-11-13 同日） ---
iims_server/dao/log_snapshot.py           # ✅ 快照 DAO：archive upsert 幂等 / latest_for_day 每实例 MAX(id) / daily_series 和重算率
tests/test_server_dao_log_snapshot.py     # ✅ 13 例：迁移幂等/NULL 三态贯穿/每实例最新轮/scope 防线
iims_server/migrations.py                 # ✅ Migration(26, "log_monitor")：log_error_snapshot + 2 索引
iims/core/config.py                       # ✅ DB_LOG_ERROR_* 四常量（含租户单源 DB_LOG_ERROR_TENANT_ID）
iims/core/db_checkers.py                  # ✅ _collect_doris_log_errors：_guard 同款语义，部分失败条目照产
iims/core/db_models.py                    # ✅ LogErrorEntry + DbCheck.log_errors（字段尾部，零破坏）
iims_server/executor.py                   # ✅ detail_json["log_errors"] + 归档线程补 log 归档（独立 try）
--- 实时审计页签 P4 已完成（2026-11-13 同日） ---
iims_server/web/routes_slow_sql.py        # ✅ 「实时审计」页签：/slow-sql/audit 页 + /audit.json，历史通道行为未动
iims_server/web/templates/slow_sql_audit.html   # ✅ 审计页：页签导航 + KPI + Top 归因 + 明细翻页
iims_server/web/templates/slow_sql.html   # ✅ 头部加页签导航（历史采集高亮）
iims_server/web/templates/slow_sql_detail.html  # ✅ 同上
iims/core/slow_audit_view.py              # ✅ 审计纯函数层：窗口/阈值/趋势补零/语句脱敏（~330 行）
iims_server/web/doris_target.py           # ✅ 实例选择/解密从 routes_logs 提取共享（防两处复制漂移）
tests/test_core_slow_audit_view.py        # ✅ 窗口对齐/阈值夹紧/Top 归一/游标微秒
tests/test_server_routes_slow_sql_audit.py      # ✅ 20 例：路由顺序/404/五态/脱敏/游标回退
```

**修改**

```
iims_server/web/app.py                    # ✅ import + include_router；lifespan 收尾调 log_query.shutdown()
iims_server/web/templates/_project_nav_macro.html   # ✅ 第 11 个 tab「日志监控」（instances 之后）
iims_server/web/static/app.css            # ✅ `.log-*` 命名空间，配色走主题变量，深色自动成立
iims_server/web/rendering.py              # ✅ 新增 `num` 过滤器：None/空 → 「—」，否则千分位
tests/test_server_web_project_entries.py  # ✅ _CAPABILITY_PATHS 加 "logs"（11 入口守卫）
tests/test_server_projects_isolation.py   # ✅ _PAGE_TEMPLATES 加 logs、slow_sql_audit + 计数 52→54（密文扫描清单）
docs/dev/architecture.md                  # ✅ 模块清单 + 路由顺序（`/logs/live` 必须早于将来的 `/logs/{id}`）
docs/designs/2026-11-13-log-query-cache-pool-assessment.md   # ✅ 建连/池化实测、正则转义、1105 双义
```

**不产出**：`docs/ui/` 下的静态原型、任何 CDN 依赖、第二套权限校验、第二份慢 SQL 页面。

---

## 9. 验收标准（可勾选，按 P3 实测更新）

**已验收（P3，2026-11-13）**

- [x] 项目导航出现「日志监控」，点击直达；未登录 303 `/login`、无权限 403、项目不存在 404；
- [x] 首屏**不发任何 Doris 查询**：`live != "1"` 直接 `state=not_loaded`。测试把 `collect()` 与
      `log_query.fetch()` 同时 monkeypatch 成抛异常，页面仍返回 200 且渲染空态——
      这是"首屏不查库"的硬证据，比断言耗时更可靠；
- [x] 实时查询实测合计 **312ms**（5 条串行、同分区），远低于 P95 < 1.2s 红线。
      一次请求最多 5 条 + 空态多 1 条，不合并 UNION（理由见 §6 第 3 条）；
- [x] 状态 **六种 state**，其中"拿不到"的 5 种（`no_instance / not_loaded / busy / failed / empty`）
      与 `ok` **肉眼可分**，各带一句具体原因；
      `failed` 与 `busy` 渲染「—」而不是 `0`——**拿不到 ≠ 0** 是这一版最核心的语义；
- [x] 空态不只说"没数据"：会补一句「近 7 天有 N 条，最多 2026-11-12，切到那天 →」，
      附一天的 `log.recent`（115ms、`partitions=8/34`），仅在 `total=0` 时发；
- [x] 原因 Top 覆盖当天 ERROR；业务噪音（`/public/prop/getByCode` 等）只打 `is_business_noise` 标签，
      **不从计数里减**——减了就和真实错误率对不上；
- [x] 全部 SQL 满足：日志带 `GEN_DAY`、慢 SQL 带 `is_internal = 0`（少了会被 FE 列统计任务霸榜）、
      无 `SELECT *`、明细带 `LIMIT`；
      `guard()` 在**导入期**就校验（单条语句、只读、必须有 `GEN_DAY`），写错一个字母服务根本起不来；
- [x] 明细 **keyset** 翻页（`(GEN_TIME, ID)` 复合游标，毫秒精度 + 下标防重），不用 `OFFSET`；
      游标格式非法直接回退首屏，不 500；
- [x] 凭据不外泄：页面与 JSON 均不出现口令；`stmt` / `content` 展示前脱敏（身份证 → 手机号 → Bearer → 口令键值，
      顺序不可换，`Bearer` 必须早于键值替换，否则令牌会原样残留）；
- [x] 深色主题下图表/表格可读，**无 CDN 请求**（趋势图是纯 CSS 堆叠柱，断网可用）；
- [x] 查询失败只进 `messages`、不进 `warnings`（后者是容量预警徽标口径专用）；
- [x] `pytest` 全绿：4 个新文件 **110 例**；全量回归无新增失败
      （仅 `test_doctor_all_green` 失败，原因为本机 Python 3.13 vs 项目目标 3.11，与本次改动无关）。

**已验收（P4 实时审计页签，2026-11-13 同日）**

- [x] 慢 SQL 页出现「历史采集 / 实时审计」两页签，互相可达、`aria-current` 唯一；
      `audit` 路由排在 `{instance_id}` 之前（有专测钉住，防 UUID 吞路由）；
- [x] 审计页同样**首屏不查 Doris**（`live != "1"` → `not_loaded`），六态文案、脱敏、
      keyset 游标（`time` 微秒精度——截秒会丢同一秒的其余行）全部沿用日志页约定；
- [x] 未知项目：页面真 404、JSON 404 纯文本（`render()` 不收 status 参数，
      `status=404` 会静默变成模板上下文——这是本次踩到的坑，已写进 architecture.md）；
- [x] 语句脱敏补了**引号包裹**形态：`password='...'` / `token="..."`（慢 SQL 语句里
      字面量都是带引号的，旧规则只治 `key=value` 裸值）。

**已验收（P4 快照通道，2026-11-13 同日）**

- [x] 默认打开 = 当天 + **快照通道**：首屏读 `log_error_snapshot`（本轮巡检落库），
      一次 Doris 查询都不发（`collect` 与 `fetch` 被 monkeypatch 成炸也 200）；
      当天没快照 / 口径不符 / 计数全 NULL 时退回 `not_loaded` 并指路「载入实时数据」；
- [x] 快照与实时的"错误数"**数值一致是结构保证**：两边出自同一条 SQL
      （`log_view.LOG_SUMMARY_SQL` 单源，`log_query` 注册、采集器直用），
      日错误率同样用 `log_view.error_rate` 重算；
- [x] 迁移从头跑到 26 两遍幂等（`test_server_dao_log_snapshot.py` 首条用例）；
- [x] NULL 三态贯穿：条目内 None → 页面「—」；daily_series 聚合全 NULL 仍是 None 不塌缩；
      快照口径门：租户 ≠ 默认或级别 ≠ ERROR 时不用快照，宁可让用户点一次按钮。

**待后续验收**

- [ ] `EXPLAIN` 中日志查询显示 `partitions=1/34`、`MATCH_PHRASE` 谓词落在 `VOlapScanNode`
      （已人工实测确认，尚未固化成断言——EXPLAIN 必须连真库，离线测试做不了）。

---

## 附录 A · 生产实测基线（2026-11-13，`dfrhn_db`）

可直接作为 mock 与验收对照：

- `log_record` 约 7100 万行，34 个 RANGE 分区，`HASH(ID)` 10 桶；
  `CONTENT` / `EXCEPTION_INFO` 均有倒排索引（`parser=chinese`、`fine_grained`、`lower_case`、`support_phrase=true`）。
- 当天（`GEN_DAY=20261113`，`TENANT_ID=1`）：总计约 79 万条，`INFO` 789,252 / `ERROR` 652 / `WARN` 45；
  `EXCEPTION_INFO` 非空仅 203 条。
- 错误原因 Top：`/public/prop/getByCode` 230 次、开票配置缺失 182 次、MQ 提交失败 62 次。
- 慢 SQL：当天 0 条；近 7 天 132 条，其中 11-09 一天 129 条，**`sql_digest` 全为空串**，
  合计扫描 57.09 亿行，最慢 2648ms，客户端固定 `10.196.104.34`，语句形态全是 `CONTENT LIKE '%...%'`（日志检索）。
- 查询耗时基线（**已用 PyMySQL 重测，纠正旧口径**）：
  聚合查询本身 **65ms**、`COUNT(*)` 同量级；**新建连接 243ms**（其中认证 238.8ms、TCP 仅 4.2ms）；
  「建连 + 查询」端到端 **322ms**；池化后 **65ms**。
  > 旧记录里的「0.36s / 0.32s / 0.30s」是 `mysql -e` 命令行测的，**含 CLI 进程启动 + 建连**，
  > 不是查询耗时。据此得出的"怎么优化都优化不动"是因为瓶颈根本不在 SQL。

## 附录 B · 已知坑（都真实发生过）

1. **`sql_digest` 全空**：直接 `GROUP BY sql_digest` 会把 129 条慢 SQL 压成 2 行。必须 `COALESCE(NULLIF(sql_digest,''), sql_hash)`。
2. **`is_internal=0` 漏写**：FE 列统计任务会稳定以 5~6 秒霸占 TopN。
3. **`MAX(stmt)` 配 `MAX(query_time)`**：两个独立聚合，会把无关语句和最慢耗时配在一起。必须 `MAX_BY(stmt, query_time)`。
4. **`MATCH_ANY` 当中文精确搜索用**：约 40% 误召回（抽样 20 条只有 11 条含完整短语）。
5. **实时查询直接上页面**：单 worker 下一条 30s 查询能拖死整站。
6. **用 0 表示"取不到"**：审计没开、连不上、真没数据，三者显示都是 0，运维会以为系统很健康。
7. **`APP_ID` 当应用维度**：它恒为 `810572`，按它分组永远只有一行。
8. **新页面不进导航**：页面存在但用户走不到，`test_server_web_project_entries` 就是为此存在的，别绕过它。
9. **以为握手 `2013` 是参数问题**：`database` / `charset` 怎么组合都会偶发失败（实测一批 6 次里 5 次挂，
   换一组参数又 8/8 成功）。报错栈停在 `_get_server_information`——那时参数**还没发出去**，
   不可能是参数导致的。对策是**建连重试**（只对 2006/2013 重试一次，2003 不重试），不是调参数。
   `open_mysql_connection` 一直传 `database`，它连 Doris 是**可用**的。
10. **`ping(reconnect=True)` 自愈**：pymysql 2.2.8 已 `DeprecationWarning`，且重连后 `query_timeout` 等
    session 变量会回默认值。池必须"丢弃 + 重建 + 重设变量"。
11. **拿 `mysql -e` 测出的耗时当查询耗时**：会把 CLI 进程启动 + 243ms 建连全算进去，高估约 4 倍。
12. **`1105` 一刀切当断连**：它既是 `Unknown thread id`（连接已废）也是
    `get result timeout`（查询超时但**连接可用**，紧接着 `SELECT 1` 正常）。判错会让每次超时
    都丢一条好连接再重试，把一次慢查询放大成两次，日志里只留一句"连接失效，重试一次"。
13. **Doris 正则少写一层反斜杠**：SQL 文本里必须写 `\\[` / `\\s`（Doris 先做 MySQL 反转义）。
    单份 `\[` 报 `Could not compile regexp pattern`；单份 `\s` 被折叠成 `s`，
    **`System` 变成 `Sy tem`**——不报错，静默改写数据。
    在 Python 源码里还要再算一层：必须用 **raw 字符串 + 两份反斜杠**（`r"...\\[..."`）。
14. **`SELECT *` 取日志正文**：约 9 万行 / 16MB，务必显式列 + `LEFT(col, 500)`。
15. **新页面只加导航、不登记密文扫描清单**：`_CAPABILITY_PATHS` 与 `_PAGE_TEMPLATES` 是**两张不同的表**，
    加一张不等于过另一张。本轮全量回归就红了这一条
    （`test_page_scan_list_covers_every_rendering_get_route`：`['/projects/{p}/logs']` 未覆盖）。
    正确做法是登记进 `_PAGE_TEMPLATES` 并同步 `len(pages) == 53` 的计数断言，
    **不是**往 `_PAGE_SCAN_EXCEPTIONS` 里塞豁免——豁免表另有精确集合断言（新增/删除都必须改那条断言和理由），
    塞进去只会红第二处。
16. **`render()` 不收 `status` 参数**：`render(request, "404.html", status=404)` 会把
    `status` 静默并进模板上下文，404 以 **200** 出门。必须 `response = render(...);
    response.status_code = 404`（与 `routes_logs._not_found` 同款）。本轮实时审计页
    的"未知项目 404"用例抓出来的。
17. **Jinja2 自动转义改页面文本**：断言页面内容要按转义后的形态写——
    `password='h***'` 在 HTML 里是 `password=&#39;h***&#39;`。按原样断言会"看似脱敏失败"，
    其实是断言写错了。
18. **macOS 的 BSD grep 不支持 BRE 交替 `\|`**：`grep "a\|b"` 会去找字面量 `a|b`，
    结果为空 ⇒ 三次误判"文件坏了/函数不存在"。要用 `grep -E "a|b"`。
19. **快照采集是"部分成功也要留痕"**：概览成功、原因查询失败时，条目照产
    （`reasons=[]` + messages 说明），不要让整个快照消失——KPI 还有用。
    对应地，读取层 daily_series 对"部分实例 NULL"取有值之和，"全部 NULL"才是 None。
