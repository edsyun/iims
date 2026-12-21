# 慢 SQL 深度分析专题（监控 + 统计 + AI 归因与优化建议）——实现提示词（2026-11-19）

> **状态：已实现**（2026-11-19）。决策点 D1–D13 已拍板并落地；实现形态见 AGENTS.md 能力表
> 「慢 SQL 深度分析专题」条目。**与提示词的差异（均已回写本文）**：
> 1. D2「不建新表」改为**建一张轻量结果表** `ai_slow_sql_advice`（0034，带 `(scope,digest,input_hash)`
>    幂等键 + retention）——因为 C 形态需要跨轮缓存与留痕，纯 `detail_json` 无法承担；
> 2. D10 拍板为 **C 巡检自动**，但**默认关闭**（`IIMS_AI_ADVICE_ENABLED=0`）：每轮出网须显式开启
>    才启用，未配置则零出网、只跑规则化归因；
>    **2026-11-22 更新**：provider 配置已统一收编进 `llm_gateway` 的 `IIMS_LLM_*` 五变量
>    （`IIMS_AI_ADVICE_ENDPOINT/_API_KEY/_MODEL/_TIMEOUT` 已删除），HTTP 出口唯一走
>    `llm_gateway.chat`，本包只保留提示词 / 脱敏 / JSON 校验与独立闸门；
> 3. 归因证据字段只在近期 `detail_json` 通道透传，未给 `slow_sql_history` 表加列——远期归档缺信号
>    按「不可得」降级（符合 D2 少改表精神）；
> 4. 新增 HTTP/LLM 依赖**只在** `iims_server/llm/`，`core` 全程纯净可离线单测。
> 本文件是投给编码代理（或实现方 AI）的完整提示词，按「无人值守可执行」标准编写。
> **前提已确认**：连接用户对 MySQL 实例的 `performance_schema`、`sys`、`information_schema` 及业务库具备只读访问权限；
> 因此**专题不依赖 `slow.log` 文件**，全部走在线只读查询。权限缺失时按「不可得」降级，绝不用 0 冒充。
> **不含任何凭据**；实现产物（代码 / 日志 / 报告）中不得出现实例地址、账号、密码。
> **设计前提**：iims 已有完整的慢 SQL 链路，本专题是**增强**，严禁另起炉灶重做采集 / 归档 / 报告框架。

---

## 0. 一句话目标

在 iims 数据库巡检既有的慢 SQL 链路上，增加一个「**慢 SQL 深度分析专题**」：把现有的 TopN 明细升级为
**可统计、可归因、可给出优化建议**的专题，产出可离线转发的自包含 HTML 报告；并沉淀一份可直接用于
AI 深度分析的提示词模板（喂 SQL + DDL + EXPLAIN + 执行频率 → 输出归因与优化建议）。

## 1. 为什么做 / 不做什么

**现状（已核实，勿重复实现）**
- 采集：`iims/core/db_checkers.py` 的 `_collect_mysql_slow_queries` / `_collect_doris_slow_queries`，
  走 `performance_schema.events_statements_summary_by_digest`（MySQL 累计快照）与
  `__internal_schema.audit_log`（Doris 近 7 天窗口，按最慢一次降序）。
- 归档：`iims_server/dao/slow_sql_history.archive_entries()` → SQLite `slow_sql_history` 表。
- 聚合：`_aggregate_by_digest()` 按 digest 折叠，计数字段走**窗口增量口径**；`trend_for_digest()` 取上一轮。
- 展示：`iims_server/reporter/slow_sql_special.py:render_special_report()` 自包含 HTML 专项报告；
  `iims_server/web/routes_slow_sql.py` 项目页 / 审计页 / 单实例页；`core/report.py` 日报慢 SQL 区块。
- 突增：`core/slow_sql_view.py` 跨轮突增（×3 且 ≥5 条）+ Doris 按天突增，只写展示文案。

**缺口（本专题要补的）**
1. **统计维度单一**：专项报告只有 KPI 四卡 + 按天分布，缺按实例 / 库 / 分档 / SQL 类型的横向统计与多视角 TopN。
2. **无归因**：报告里的「排查建议」是固定文案，没有针对每条 SQL 的归因标签（缺索引 / 全表扫描 / 高扫描返回比 / 无 LIMIT 等）。
3. **无优化建议**：没有把「SQL 模板 + DDL + 索引 + EXPLAIN + 频率」组织成 AI 可消费的分析输入，也没有可复用的分析提示词。

**明确不做**
- 不重做采集 / 归档 / 报告框架；不改 `verdict`、不写 `warnings`（慢 SQL 是性能问题，非容量预警）。
- 不读 `slow.log` 文件、不在运行时代码里集成任何 LLM SDK / 网络调用（项目惯例：AI 产物是离线 HTML）。
- 不新增展示型阈值；不把派生结论落进时序或告警，除非按 AGENTS.md §4 第 4 条挂号。
- 不执行任何 DDL / DML；系统全程只读。

## 2. 已核实事实（实现期直接依据，无需重探）

### 2.1 挂点与文件（**行号会漂移，以函数名为准**）

| 能力 | 文件 | 关键符号 |
| --- | --- | --- |
| 采集入口 | `iims/core/db_checkers.py` | `check_db_instance()` → `_check_mysql()` / `_check_doris()` |
| MySQL 明细 SQL | 同上 | `_SLOW_SQL_COLUMNS`、`_DIGEST_SCAN_SQL`、`_DIGEST_LOST_SQL`、`_SLOW_SQL_TOP_SQL` |
| 单向降级 | 同上 | `_guard(messages, label, func)`：失败写 messages 并返回 None，不动 verdict |
| 数据模型 | `iims/core/db_models.py` | `SlowSqlEntry`（字段见 2.2）、`DbCheck.slow_queries` |
| 落库 / 还原 | `iims_server/executor.py` | `_result_row()` 写 detail_json ↔ `_db_report_from_rows()` 还原，**必须成对改** |
| 归档 / 聚合 | `iims_server/dao/slow_sql_history.py` | `archive_entries()`、`_aggregate_by_digest()`、`trend_for_digest()` |
| 专项报告 | `iims_server/reporter/slow_sql_special.py` | `render_special_report()`（自包含 HTML，共享逻辑不共享 markup） |
| 路由 | `iims_server/web/routes_slow_sql.py` | `slow_sql_special_report()`（**注册顺序承重**：必须排在 `/slow-sql/{instance_id}` 之前） |
| 日报区块 | `iims/core/report.py` | `_slow_sql_summary_bar()`、`_slow_sql_table()`、`_slow_sql_rest_block()` |
| 三态 / 不可得 | `iims/core/slow_sql_format.py` | `slow_sql_unavailable_note()`（只认「明细不可得」前缀） |
| 展示分档 | `iims/core/slow_sql_thresholds.py` | `slow_query_tier()`（1s 黄 / 5s 红 / 青，**唯一来源**） |
| 阈值常量 | `iims/core/config.py` | `DB_SLOW_SQL_DEFAULT_SECONDS=1.0`、`DB_SLOW_SQL_TOP_N=10`、`DB_SLOW_SQL_SPIKE_RATIO=3.0`、`DB_SLOW_SQL_SPIKE_MIN_DELTA=5` |
| 表结构 | `iims_server/migrations.py` | `slow_sql_history`（迁移 0016 起 `instance_id` 为 **TEXT**） |

### 2.2 `SlowSqlEntry` 现有字段（不可改名，新增字段只能追加在末尾）

```
sql_template, schema, count, avg_ms, max_ms, rows_examined, rows_sent,
first_seen, last_seen, sources: dict[str, str]
```
计时统一为**毫秒**；`sql_template` 是已归一模板，不含真实参数。Doris 的 `avg_ms` / `rows_sent`
在旧版审计表缺列时为 0，报告显示「-」。

### 2.3 不可违反的口径（AGENTS.md §4）

1. MySQL 慢 SQL = `performance_schema` **累计快照**、按**平均耗时**降序；Doris = audit_log **近 7 天窗口**、按**最慢一次**降序。两者语义不同，**不横比、不抹平**。
2. `performance_schema_digests_size` 用尽后新语句折叠进 `DIGEST IS NULL`；「0 条明细」**≠「没有慢 SQL」**。只有「表正常记录 + 无折叠 + 实例 `Slow_queries` 计数器为 0」才写「无」，否则写「明细不可得：原因」。
3. 拿不到的指标**不输出该 key**，不用 0 或假值冒充；展示统一走 `slow_sql_format`（0 = 不可得 → 「-」）。
4. 阈值唯一来源：`slow_sql_thresholds.py`（展示分档）/ `core/config.py`（采集与突增）。**新增数字必须先在唯一来源挂号**，别处不许复刻。
5. 面向用户文案一律**中文且可操作**；处置建议（如 `TRUNCATE ...` / 调大 digests_size）必须写进报告可见文案，但系统**绝不代改库**。
6. 报告布局：顶部只放汇总 / 趋势，不放原始指标（见 `docs/dev/report-layout.md`）；指标网格按 `metrics.items()` 顺序**自动铺排，不许硬编码清单**。

### 2.4 AI 分析所需数据的可得性（第一轮结论，已用权限确认坐实）

| 输入 | MySQL 来源（只读） | Doris 来源 |
| --- | --- | --- |
| 慢 SQL 模板 + 次数 / 耗时 / 扫描行 | `events_statements_summary_by_digest` | `audit_log`（按 digest / hash 分组） |
| 索引使用信号 | 同表 `SUM_NO_INDEX_USED` / `SUM_NO_GOOD_INDEX_USED` / `SUM_SELECT_SCAN` / `SUM_SELECT_FULL_JOIN` | 无对应列 → 标「不可得」 |
| 排序 / 临时表信号 | 同表 `SUM_SORT_ROWS` / `SUM_CREATED_TMP_TABLES` / `SUM_CREATED_TMP_DISK_TABLES` | 无对应列 → 标「不可得」 |
| 代表性真实 SQL（跑 EXPLAIN 用） | `events_statements_history_long.SQL_TEXT`（需该 consumer 开启）或 `PROCESSLIST` 采样；**digest 是参数化模板，不能直接 EXPLAIN** | `audit_log.stmt` 本身即真实 SQL |
| 表结构 / 索引 | `SHOW CREATE TABLE`、`information_schema.STATISTICS` / `COLUMNS` | 同左（FE 兼容层） |
| 执行计划 | `EXPLAIN FORMAT=JSON <真实SQL>`（**只读，不执行**；禁止用 `EXPLAIN ANALYZE` 触碰数据） | `EXPLAIN <真实SQL>` |

> `sys` 视图（`statements_with_full_table_scans` / `statements_with_sorting` / `statements_with_temp_tables`）
> 依赖同一张 digest 表，可作为**交叉验证**使用；主口径仍以直接查 `performance_schema` 为准，避免两套口径分叉。

## 3. 决策点（**建议值，待决策人确认；改判请先改本表再开工**）

| # | 决策 | 建议拍板 | 理由 / 改判点 |
| --- | --- | --- | --- |
| D1 | 数据来源 | 复用 `performance_schema` / `audit_log` / `sys`，**不读 slow.log** | 权限已确认；与第一轮结论一致。若改读文件，需重做解析链路并回写本表 |
| D2 | 统计层落点 | **不建新表**，统计与归因在报告渲染时由 `slow_sql_history` 汇总行**现算** | 明细已归档、可重建即可；避免新增追加型表与 retention 登记。若需跨月留存归因结果再改判 |
| D3 | 统计维度 | 分档分布、按实例 / 库、按 SQL 类型、多视角 TopN（最慢 / 平均 / 次数 / 扫描行）、持续 vs 偶发 | 全部可从现有汇总行派生，零新增采集查询 |
| D4 | 归因方式 | **规则化标签为主**（代码内，基于 SQL 模板 + perf_schema 信号字段）；AI 深度分析为辅（离线） | 项目无运行时 LLM；规则化可复现、可测试。改判引入 LLM 需先定离线 / 在线边界 |
| D5 | 优化建议 | 规则化**建议模板**（每类归因对应一条可执行建议）+ 附录 A 的 AI 深度分析模板 | 兼顾即时可用与深度分析；建议模板须标明「仅供参考，实施前评估」 |
| D6 | 采集字段增强 | 在 `_SLOW_SQL_COLUMNS` 追加索引 / 排序 / 临时表信号列，同步 `SlowSqlEntry` 末尾字段 + 落库 / 还原成对改 | 一次性拿到归因证据，避免二次连库；**None 保持不可得，不写 0** |
| D7 | 报告形态 | 扩展 `slow_sql_special.py`，加「统计总览 / 归因分布 / 优化建议」三段；保持自包含 HTML、无 JS 依赖 | 复用已打通的专项报告，可直接转发；**共享逻辑不共享 markup** |
| D8 | 阈值 / 告警 / 时序 | **均不新增、不接入**；归因标签不改变分档与 verdict | 展示型专题，遵守 AGENTS §4 第 4 条；将来要趋势再挂号 |
| D9 | AI 分析产物 | 附录 A 提示词驱动 AI 生成离线 HTML，存 `docs/reference/mysql/...` 与 `docs/reference/doris/...`（项目既有惯例） | 与 2026-11-18 两份分析报告同构，不进运行时链路 |
| D10 | 「一键」形态 | **首版 A 离线一键，B 手动按钮留接口；C 自动需改判** | 见 §4.6；C 与「运行时无 LLM」现状冲突且每轮出网，须单独评审 |
| D11 | LLM 依赖位置 | 只在 `iims_server/llm/` 引入 SDK / HTTP client；`core` 保持纯净 | AGENTS §2 硬边界：`core` 禁止 import `iims_server`，且 core 必须可离线单测 |
| D12 | 输出契约 | 结构化 JSON schema，代码校验后再渲染；不直接塞模型 markdown | 可测试、可缓存、可追溯；自由文本无法做回归测试 |
| D13 | 结果落库 | 轻量结果表或 `detail_json` 扩展字段，带缓存键，登记 retention | 按 `(digest, 输入摘要哈希)` 幂等，避免重复烧 token |

## 4. 功能需求

### 4.1 统计专题（报告渲染时现算，输入 = `list_by_project()` 的汇总行）

1. **分档分布**：红（≥5s）/ 黄（≥1s）/ 青，调用 `slow_query_tier()`，不得自写阈值。
2. **横向分布**：按 `instance_name`、按 `schema_name` 聚合模板数与最慢耗时；按 SQL 首词（SELECT / UPDATE / INSERT / DELETE / 其他）聚合。
3. **多视角 TopN**：同一批数据分别按 `max_ms`、`avg_ms`、`window_count`、`window_rows_examined` 排序取 TopN；表头标清排序口径，避免读者误以为是同一榜单。
4. **持续 vs 偶发**：跨轮次均出现（在 ≥N 轮归档里都有）的标「持续」，仅单轮出现的标「偶发」；N 建议取 3，写进提示词常量而非散落。
5. **突增**：直接复用 `core/slow_sql_view.py` 的既有判定，**不重算、不改口径**。

### 4.2 归因标签（规则化，纯函数，可单测）

对每条汇总行的 `sql_template` + 采集信号字段打标签，一条可多标签；**命中不足时给「其他 / 证据不足」，绝不臆断**：

| 标签 | 判据（MySQL） | Doris 处理 |
| --- | --- | --- |
| `疑似缺索引 / 未用索引` | `SUM_NO_INDEX_USED > 0` 或 `SUM_NO_GOOD_INDEX_USED > 0` | 信号列不可得 → 不输出此标签 |
| `全表扫描` | `SUM_SELECT_SCAN > 0`，或模板命中 `FROM <table>` 无 `WHERE` | 用 `stmt` 文本规则近似，标明「文本推断」 |
| `高扫描返回比` | `SUM_ROWS_EXAMINED / SUM_ROWS_SENT > 阈值`（阈值挂 D4 唯一来源，建议 100） | 用 `scan_rows / return_rows` 同规则 |
| `LIKE 前缀模糊` | 模板命中 `LIKE '%...%'` 形态（前导通配符） | 同左 |
| `无 LIMIT` | 模板不含 `LIMIT` | 同左 |
| `深分页` | 模板含 `LIMIT <大偏移>` | 同左 |
| `排序 / 临时表` | `SUM_SORT_ROWS > 0` 或 `SUM_CREATED_TMP_DISK_TABLES > 0` | 不可得 → 不输出 |
| `隐式转换 / 函数包裹索引列`（疑似） | 正则命中 `WHERE <列> = 字面量类型不符` 或 `WHERE DATE(<列>)=`；**只标疑似，须 EXPLAIN 确认** | 同左，同样标疑似 |

> 规则函数建议新建 `iims/core/slow_sql_attribution.py`（纯函数，不碰 DB / 网络 / Qt），
> 与 `slow_sql_thresholds.py` / `slow_sql_view.py` 并列；新增阈值必须登记进 `core/config.py` 并在 AGENTS.md §4 挂号。

### 4.3 优化建议生成

1. **规则化建议模板**：每个归因标签对应一条中文、可操作的建议（例：`疑似缺索引` → 「核对 `WHERE` / `JOIN` 条件列是否有合适复合索引，注意最左前缀；用 `EXPLAIN` 确认 `key` 是否命中」）。
2. 建议必须带**免责声明**：「以下建议基于只读快照推断，实施前请结合业务与执行计划评估；系统未执行任何变更」。
3. AI 深度分析走附录 A 模板，产物为离线 HTML，不进运行时。

### 4.4 专题报告展示（扩展 `slow_sql_special.py`）

在现有「KPI 四卡 → 按天分布 → 明细 → 排查建议」结构里**插入三段**，保持零外部依赖、零 JS：

1. **统计总览**：分档分布条 + 按实例 / 库 / SQL 类型小表（纯 CSS 条形，复用 `_CSS` 的 `.bar`）。
2. **归因分布**：标签 → 命中模板数 / 占比；点击跳转下方明细锚点（纯 HTML `href="#..."`，无 JS）。
3. **优化建议**：每行明细附归因徽标 + 建议摘要；完整建议与 AI 深度分析入口放折叠块。
4. 明细表每行增加「归因」列；**`sql_template` 展示前截断 160 字符并进 `title`，全文一律 `escape`**。
5. 空态 / 不可得三态齐全：无数据 / 审计未开启 / 查询失败，均不显示为 0（沿用 `slow_sql_format`）。

### 4.5 Web / API（可选，D6 确认后做）

在 `routes_slow_sql.py` 项目页 JSON 里追加 `attribution` / `stats` 两个只读字段，供页面复用；
GET-only，不新增写接口；`scope` 仍为项目作用域查询的首个位置参数。

### 4.6 接入 AI 模型实现「一键生成优化建议」

**结论**：可行，且比想象中简单——最难的提示词工程已在附录 A 完成。真正的门槛不是模型能力，
而是「分层边界 / 出网安全 / 结果可信度」三件事。是否接入模型**不改变**慢 SQL 专题的既有链路，
它只是 §4.3 优化建议的一个「增强生成器」，规则化建议始终作为兜底存在。

**三种「一键」形态（D10）**

| 形态 | 触发方式 | 数据出网 | 与现有架构的冲突 | 适用 |
| --- | --- | --- | --- | --- |
| A. 离线一键（首版推荐） | 报告页「导出分析包」→ 粘给 AI → 回灌 HTML | 人工、可控 | 无（不进运行时） | 合规严格、先跑通 |
| B. 按钮一键 | 专项报告页「AI 生成建议」按钮，点击后调模型 | 点击才出网 | 需给 `iims_server` 加依赖，`core` 仍纯 | 日常运维 |
| C. 巡检自动 | 每轮巡检后自动调模型并存档 | 每轮自动 | 同 B + 写库；与「运行时无 LLM」现状冲突 | 需单独改判评审 |

**必须守住的六条**（否则视为 bug）
1. **分层**：LLM 客户端只在 `iims_server/llm/`；`core` 不许 import 任何 LLM / HTTP 库，保持可离线单测（AGENTS §2）。
2. **只读**：模型只接收「查询结果文本」，不获得数据库连接本身；绝不让模型执行 SQL（防提示词注入导致写库）。
3. **脱敏**：出网前替换 IP / 账号 / 库表名 / SQL 中的常量字面量（手机号、身份证、token）；用占位符，关联键用 digest 而非真实参数。
4. **结构化输出**：模型返回固定 schema（见下），代码校验通过才渲染；不允许把模型输出直接当 HTML（XSS + 不可测）。
5. **降级**：模型不可用 / 超时 / 校验失败 → 只显示规则化建议，报告照常出、不动 `verdict`（对齐 AGENTS §4 单向降级）。
6. **留痕**：结果带模型名、时间、输入摘要哈希、提示词版本；可追溯、可回归比对。

**建议的 JSON 契约（D12）**

```json
{
  "digest": "...",
  "attribution": ["疑似缺索引", "高扫描返回比"],
  "evidence": ["SUM_NO_INDEX_USED=...", "扫描/返回=..."],
  "suggestions": [
    {"category": "索引", "action": "...", "expected_gain": "...", "risk": "...", "verify": "EXPLAIN ..."}
  ],
  "disclaimer": "基于只读快照推断，实施前请评估；系统未执行任何变更",
  "model": "name@version", "prompt_version": "A.1", "input_hash": "sha256:..."
}
```
分类固定为「索引 / SQL 改写 / 表结构分区 / 配置架构 / 业务侧」五类，与附录 A 一致。

**缓存与成本（D13）**：按 `(digest, input_hash)` 幂等缓存；TopN 上限复用 `DB_SLOW_SQL_TOP_N`，
不因接入模型而放大；并发与超时复用实例既有配置，不为 LLM 单开无上限参数。

**安全红线**：凭据不出网、不进报告、不进日志；建议文本不自动执行；任何情况下不改 `verdict` / `warnings` / 阈值。

## 5. 实现顺序（建议）

1. `core/config.py` 新增枚举常量（含 D3 持续轮次 N、D4 高扫描比阈值）→ AGENTS.md §4 挂号。
2. `core/db_checkers.py` 扩 `_SLOW_SQL_COLUMNS` → `SlowSqlEntry` 末尾加字段 → `executor.py` 落库 / 还原**成对改** → 测试假连接补列。
3. `core/slow_sql_attribution.py` 新模块 + 单测（每条标签的命中 / 不命中 / 不可得）。
4. `reporter/slow_sql_special.py` 加三段渲染 + 明细归因列；`report.py` 日报区块同步展示归因徽标（共享逻辑）。
5. `docs/reference/` 落一份 AI 深度分析样例报告；本提示词状态改为「已实现」并回写设计稿 / AGENTS 能力表。

## 6. 验收清单

- [ ] 未读取 `slow.log`、未新增任何 LLM SDK 依赖、无任何运行时网络调用；全链路只读。
- [ ] 采集扩列后，历史轮次重建报告仍正常（落库 / 还原成对，未丢新字段）。
- [ ] 归因规则函数 100% 单测覆盖：命中 / 不命中 / 信号不可得三种情况；无臆断标签。
- [ ] Doris 侧不输出 MySQL 专属标签（索引 / 排序 / 临时表信号不可得时留空）。
- [ ] 「0 条明细」在 digest 表饱和 / 未启用 / 计数器 > 0 时显示为「明细不可得：原因」，不是「无」。
- [ ] MySQL 与 Doris 的排序口径差异（平均耗时 vs 最慢一次）在报告中明确标注，未抹平。
- [ ] 新增阈值全部在唯一来源，AGENTS.md §4 已挂号；无散落魔法数字。
- [ ] 专项报告自包含、可离线打开；无外部资源、无 JS；SQL 全文转义并截断；无凭据泄露。
- [ ] 三态齐全；`verdict` / `warnings` 未被慢 SQL 专题改动；告警 / 时序未被误接入。
- [ ] 附录 A 提示词能产出一份包含「归因 + 优化建议 + 证据」的完整分析报告样例。
- [ ] （若接 AI）`core` 无任何 LLM / HTTP 依赖，可被离线单测；LLM 客户端只在 `iims_server/llm/`。
- [ ] （若接 AI）模型只拿到查询结果文本，拿不到数据库连接；出网数据已脱敏，无凭据 / 真实参数值。
- [ ] （若接 AI）模型输出经 JSON schema 校验后才渲染，未经校验的原始文本不进报告；结果带模型名 / 提示词版本 / 输入哈希。
- [ ] （若接 AI）模型不可用 / 超时 / 校验失败时只显示规则化建议，报告照常生成，`verdict` 不变。
- [ ] （若接 AI）相同 `(digest, input_hash)` 命中缓存、不重复调用；TopN 未因接入模型放大。

## 7. 已知坑（照抄既有教训）

1. `sql_digest` 可全为空串 → 分组键必须 `COALESCE(NULLIF(sql_digest,''), sql_hash)`，此时是「SQL 原文」而非模板，`count` 多为 1。
2. `MAX(stmt)` 与 `MAX(query_time)` 不是同一行 → 用 `MAX_BY(stmt, query_time)`。
3. digest 表满时明细查询的 `DIGEST_TEXT IS NOT NULL` 会滤掉 catch-all 行 → 必须联合 `Performance_schema_digest_lost` 与实例 `Slow_queries` 计数器判「不可得」。
4. `PERFORMANCE_SCHEMA` 计时单位是**皮秒**（`1e12`），`audit_log.query_time` 是**毫秒**，单位不可混。
5. 身份字段（实例 / SQL 模板 / 时间）整组取「最慢那条」，只换其中几个会产生「混血行」（实测踩过）。
6. `TRUNCATE ...events_statements_summary_by_digest` 会清掉全部实例的统计，**只能写进报告文案，绝不自动执行**。
7. `EXPLAIN ANALYZE` 会真实执行 SQL → 专题一律只用 `EXPLAIN` / `EXPLAIN FORMAT=JSON`。
8. digest 是参数化模板，**不能直接拿去 EXPLAIN**；须先取代表性真实 SQL（history_long / PROCESSLIST 采样 / audit_log.stmt）。
9. 规则归因是「基于快照的推断」，不得写成确定结论；疑似类标签必须标「疑似 / 待 EXPLAIN 确认」。
10. **接 AI 时模型输出不是可信数据**：必须 schema 校验 + 转义后再渲染，直接拼 HTML 会引入 XSS 与不可测。
11. **绝不让模型连库执行 SQL**：只喂查询结果的文本快照；否则提示词注入可能触发写库，突破「全程只读」红线。
12. **AI 一键不能变成「每轮自动出网」**：C 形态须单独改判；默认 A/B，出网动作必须可控、可追溯。
13. **缓存键必须是输入摘要哈希而非仅 digest**：同一 SQL 的 DDL / 统计变了，建议需要重算，否则缓存的是过期结论。

---

## 附录 A：AI 深度分析提示词模板（可直接复制使用）

> 用途：把下面整段交给 AI，并附上采集到的慢 SQL 汇总数据（CSV / JSON）。AI 可按权限直连数据库补充 DDL 与 EXPLAIN。
> 这是第一轮的落地形态：**拿不到 slow.log、只有连接用户也能做分析与优化建议**。

```
你是资深 MySQL / Doris 性能诊断专家。请基于我提供的数据做慢 SQL 分析并给出优化建议。

【硬约束】
1. 全程只读：只允许 SELECT / SHOW / EXPLAIN，禁止 DDL / DML / EXPLAIN ANALYZE，
   禁止任何写库或改配置动作。
2. 不依赖 slow.log 文件。数据来源为 performance_schema.events_statements_summary_by_digest
   （MySQL 累计快照）、sys 视图（交叉验证）、__internal_schema.audit_log（Doris 近 7 天窗口）。
3. 拿不到的字段写「不可得」，禁止用 0 或猜测值冒充；区分「无慢 SQL」与「明细不可得」。
4. 所有结论必须给出证据（字段值 / SQL 片段 / EXPLAIN 输出），无证据的结论标「疑似，待确认」。
5. 报告用中文；建议须可操作，并声明「仅供参考，实施前结合业务与执行计划评估」。

【输入数据】
- 慢 SQL 汇总（每条含：SQL 模板、库、实例、执行次数、平均/最慢耗时、扫描行、返回行、分档、归因标签）
- 数据库类型与版本、长查询阈值 long_query_time、统计窗口
- 若可连库：对 Top N 慢 SQL 补充以下信息后再分析（拿不到就跳过并注明）
  a) SHOW CREATE TABLE <表> 与 SHOW INDEX FROM <表>
  b) 取一条代表性真实 SQL：MySQL 用 performance_schema.events_statements_history_long.SQL_TEXT
     或 PROCESSLIST 采样；Doris 用 audit_log.stmt。注意 digest 模板不能直接 EXPLAIN。
  c) EXPLAIN FORMAT=JSON <真实SQL>（只读，不执行）

【分析步骤】
1. 排序与范围：先确认口径——MySQL 按平均耗时、Doris 按最慢一次；两类不横比。
2. 优先级：按「影响面 = 执行次数 × 单次耗时」+ 分档 + 扫描行，给出 Top 3 优先处理清单。
3. 逐条诊断：对每条 Top SQL 判断归因——索引缺失 / 索引失效（隐式转换、函数包裹、最左前缀不满足）、
   全表扫描、高扫描返回比、LIKE 前导通配符、无 LIMIT / 深分页、排序或临时表落盘、 JOIN 顺序。
4. 结合 DDL / 索引 / EXPLAIN 验证归因；EXPLAIN 重点看 type、key、rows、filtered、Extra。
5. 给出建议：分「索引」「SQL 改写」「表结构 / 分区」「配置 / 架构」「业务侧」五类，
   每条注明预期收益、风险与验证方法。
6. 输出趋势与突增判断：持续出现 vs 偶发、是否新上线查询或批量任务。

【输出格式】
1. 摘要：一句话结论 + 优先处理 Top 3。
2. 关键指标表：模板、次数、平均/最慢、扫描/返回行、分档、归因。
3. 逐条诊断：证据 → 归因 → 建议（五类）→ 验证方法。
4. 全局建议：索引 / SQL / 结构 / 配置 / 业务。
5. 口径与不可得说明：写明数据来源、窗口、哪些字段不可得。
6. 免责声明：只读分析，未执行任何变更。
```

**配套数据导出建议**：从 `slow_sql_history` 导出 TopN 汇总行时，一并带出
`sql_template / schema_name / instance_name / window_count / avg_ms / max_ms /
window_rows_examined / window_rows_sent / first_seen / last_seen`，
并标注 `kind`（mysql / doris）——Doris 的 `avg_ms` 与 `rows_sent` 在旧版审计表可能为 0，
导出时按「不可得」标记，不要让 AI 误判为「没返回行」。
