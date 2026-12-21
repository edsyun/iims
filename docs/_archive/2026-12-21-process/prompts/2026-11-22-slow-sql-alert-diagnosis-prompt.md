# 告警详情慢 SQL 增强（语句快照 + AI 深度诊断）——实现提示词（2026-11-22）

> **状态：已实现**（2026-11-22）。D1–D8 按建议值拍板落地；实现形态见 AGENTS.md 能力表
> 「告警详情慢 SQL 增强」条目。**与提示词的差异（均已回写本文档对应小节语义）**：
> 1. D1 快照表按原案落地（迁移 0037，FK 级联随 `alert_records` 删、不登记 retention），
>    与诊断缓存表合成**一个迁移**（0037 `alert_slow_sql_diagnosis`）；
> 2. 采集器真实 SQL 取法收敛：MySQL 按 `DIGEST_TEXT` 精确匹配
>    `events_statements_history_long` → `events_statements_current` 两级（不做
>    PROCESSLIST 采样——命中率低且噪声大）；Doris 的 `audit_log` `MAX_BY(stmt)` 本身
>    即真实语句，直接取快照条目原文（§5.2 第 3 条照此理解）；
> 3. **digest 出网前也要脱敏**（实现期新增）：Doris 的 digest 兜底形态是 SQL 原文，
>    字面量在 digest 里——`llm.diagnosis.prompt_digest()` 对 digest 统一 `redact`，
>    脱敏后 digest 兼作缓存键与 `validate_diagnosis` 校验锚（redact 确定性，读写同键）；
> 4. 证据采集的表名解析带**边界 lookahead**：`bad-table` 这类剥反引号后含特殊字符的
>    标识符整段放弃，绝不把截断出的错误表名拿去代查（§5.2 第 2 条加固）；
> 5. 数据规模证据按 D4 只进提示词与展示（标「估算」），未新增任何阈值。
> 本文件是投给编码代理（或实现方 AI）的完整提示词，按「无人值守可执行」标准编写。
> **与 2026-11-19 慢 SQL 专题提示词的关系**：那是「采集 → 归档 → 归因 → 建议」的主链路（已实现）；
> 本专题是它沿着**告警通道**的增强——把告警详情页从"只有元数据"升级为"能看到具体语句、
> 能拿到证据级优化建议"，对应其 §4.6 B 形态（按钮一键）的深化。
> **核心架构判断（先读 §3）**：「AI 连接数据库给优化建议」在本仓库的正确形态是
> **系统代查证据（只读白名单），模型保持不连库、不拿凭据**——这既满足需求（EXPLAIN、索引、数据规模
> 都进 AI 视野），又不突破「模型只收脱敏文本」的既有红线。
> **不含任何凭据**；实现产物（代码 / 日志 / 报告 / 提示词）中不得出现实例地址、账号、密码。

---

## 0. 一句话目标

在告警详情页上补两件事：

1. **慢 SQL 告警能看到具体语句**：`slow_sql_count` 告警触发时把当轮 TopN 明细**快照**进库，
   详情页按 digest 展示语句、次数、耗时、扫描行与归因标签（现状只有"N 条"一个数字）。
2. **AI 深度诊断**：详情页新增「AI 深度诊断」点按——系统用该实例的既有凭据**只读代查**
   执行计划（`EXPLAIN`）、表结构与索引（`SHOW CREATE TABLE` / `SHOW INDEX`）、数据规模
   （`information_schema` 估算行数与体量），连同语句快照一并脱敏后交给 `llm_gateway`，
   产出带证据的优化建议（索引优化 / SQL 改写 / 数据规模排查 / 分区归档），缓存复用、失败降级。

## 1. 为什么做 / 不做什么

**现状（已核实，勿重复实现）**
- 告警指标：`slow_sql_count`（`dao/alert_rules.py` DEFAULT_THRESHOLDS：warning 5 / critical 10，
  METRIC_LABELS「慢 SQL 条数（本轮明细）」）；检测在 `alert_engine._slow_sql_metric_values`
  （`len(check.slow_queries)`），对象标识 `ip = "host:port"`。
- 告警落库点：`executor.py` 的 `_worker` → `alert_engine.process_alerts_for_run(conn, slug,
  run_id, hosts, db_report=…)`——**run_id 与 `DbCheck.slow_queries` 都在内存现场**（快照零成本）。
- 告警详情：`web/routes_alert_pages.py` 的 `alert_detail`（`GET /projects/{id}/alerts/{alert_id}`）
  + `templates/alert_detail.html`；已有「AI 解读」卡片（`POST /projects/{id}/ai/interpret`，
  kind=alert，`ai_advisor.interpret_alert`，24h 同键缓存，`VIEW_REPORTS`，不写审计、不进通知）。
- 慢 SQL 明细归档：`dao/slow_sql_history.archive_entries()`；Web 侧已有单实例明细页
  （`routes_slow_sql.py` + `templates/slow_sql_detail.html` / `_slow_sql_macro.html` 宏）。
- AI 建议既有链路：`iims_server/llm/`（generator / client / config）+ `ai_slow_sql_advice` 表
  （迁移 0034，幂等键 scope+digest+input_hash，retention 90 天）+ executor `_schedule_ai_advice`
  守护线程；模型只收脱敏文本行，**不连库、不读凭据**。
- 连库先例：`iims_server/db_tools/snapshot.py`（服务端碰网络模块复用
  `core.db_checkers.open_mysql_connection` + `cell` 取行）。
- 标识符引用白名单先例：`sync_check.quote_ident`（表名 / 列名白名单转义）。

**缺口（本专题要补的）**
1. `alert_records` 表**没有 run_id、没有明细快照**——告警详情页只能看到"值 10 / 阈值 10"，
   看不到是哪 10 条语句慢；事后想回查只能靠人工对时间猜轮次。
2. 既有 AI 建议（C 形态）面向**每轮巡检的 TopN 全量**，与告警无关；告警详情页的「AI 解读」
   只解读告警元数据（值 / 阈值 / 对象），**拿不到执行计划、索引与数据规模**，给不出
   "加什么索引、这张表是不是该归档了"级别的证据级结论。

**明确不做**
- 不改告警检测口径：`slow_sql_count` 阈值（5/10）不动；数据规模**不新增告警阈值、不定级**
  （要加必须按 AGENTS §4 第 4 条挂号）。
- 不改既有「AI 解读」（alert 元数据级）与既有 AI 建议（巡检轮次级）的行为与缓存键。
- 不重做采集 / 归档 / 报告框架；不读 `slow.log`。
- 不让模型连库、不让模型执行 SQL、不做任何 DDL / DML；**绝不使用 `EXPLAIN ANALYZE`**
  （它会真实执行语句，破坏只读红线）。
- 不做 `SELECT COUNT(*)`（业务表真查询可能很重）；数据规模一律走 `information_schema` 估算口径。

## 2. 已核实事实（实现期直接依据，无需重探）

### 2.1 挂点与文件（**行号会漂移，以函数名为准**）

| 能力 | 文件 | 关键符号 |
| --- | --- | --- |
| 告警检测（slow_sql_count） | `iims_server/alert_engine.py` | `_SLOW_SQL_METRICS`、`_slow_sql_metric_values`、`check_db_alerts`（对象 `ip=f"{host}:{port}"`） |
| 告警流水线（run_id 在场） | `iims_server/executor.py` + `alert_engine.process_alerts_for_run` | 落库点 = `_worker` 内（告警检测在时序写入之前） |
| 告警记录 DAO | `iims_server/dao/alert_records.py` | `AlertRecord`（无 run_id / 无明细）、`create_record`、抑制窗口 |
| 告警详情页 | `iims_server/web/routes_alert_pages.py` + `templates/alert_detail.html` | `alert_detail()`；「AI 解读」卡片已有 |
| AI 解读端点（点按先例） | `iims_server/web/routes_ai.py` + `ai_advisor.py` | `interpret_alert`、24h 同键缓存（ok/unavailable 同样生效）、`VIEW_REPORTS` |
| 慢 SQL 明细 / 宏 | `iims_server/dao/slow_sql_history.py` + `templates/_slow_sql_macro.html` | `SlowSqlEntry` 序列化展示已有实现可参照 |
| AI 建议链路 | `iims_server/llm/{generator,client,config}.py` | `redact()`、`build_prompt`、`validate_advice`、`CATEGORIES`（五类）、`PROMPT_VERSION` |
| AI 建议缓存表 | `iims_server/dao/ai_advice.py`（0034） | `get_cached` / `save_advice`，幂等键 scope+digest+input_hash |
| LLM HTTP 出口 | `iims_server/llm_gateway.py` | `config()`（`IIMS_LLM_*` 现读）、`chat()`、`_TRANSPORT` 测试注入点 |
| 连库唯一实现 | `iims/core/db_checkers.py` | `open_mysql_connection`、`cell`（元组行按名回退位置索引） |
| 标识符白名单 | `iims_server/sync_check.py` | `quote_ident`（表名 / 列名只允许白名单字符） |
| 阈值 / 条数常量 | `iims/core/config.py` | `DB_SLOW_SQL_TOP_N=10`（critical 10 = 打满上限语义） |
| 展示分档 | `iims/core/slow_sql_thresholds.py` | `slow_query_tier()`（1s 黄 / 5s 红，详情页照用，不自写阈值） |

### 2.2 关键语义（误读即 bug）

1. **`slow_sql_count` 的值是"本轮 TopN 明细条数"**，受 `DB_SLOW_SQL_TOP_N=10` 约束；
   critical=10 的语义是"明细打满"，**不是真实慢 SQL 总数**。快照区与诊断结论里都必须带这个
   口径脚注，防止运维把它读成"全实例只有 10 条慢 SQL"。
2. **`digest` 是参数化模板，不能直接 EXPLAIN**（既有坑 #8）：MySQL 须从
   `events_statements_history_long`（需 consumer 开启）或 PROCESSLIST 采样取代表性真实 SQL；
   Doris 的 `audit_log.stmt` 本身即真实 SQL。取不到 → 诊断对该条降级为"无执行计划证据"。
3. **`AlertRecord.ip` 是文本列**，DB 侧形态 `host:port`；诊断端点按 (scope, host, port) 回查
   `db_instance` 表（唯一权威）拿凭据密文与 kind。解析 host:port 时注意 IPv6 形态（按最后一个
   `:` 切，或优先用快照里冗余的 instance 标识回查）。
4. MySQL 明细是**累计快照**按平均耗时、Doris 是**近 7 天窗口**按最慢一次——两口径不横比，
   诊断提示词里必须带上 kind 与口径说明。
5. `information_schema.TABLES` 的 `TABLE_ROWS` / `DATA_LENGTH` 是**存储引擎估算值**
   （InnoDB 偏差可达数十个百分点），所有结论必须标「估算」，绝不冒充精确值。

## 3. 核心架构口径：「AI 连接数据库」的正确形态

需求原话是"通过 AI，连接数据库给出具体的优化建议"。在本仓库这必须落成
**「系统代查证据，模型保持不连库」**的两段式：

```
[点按] → [系统代查] EXPLAIN / SHOW CREATE TABLE / SHOW INDEX / information_schema 规模
              │  连接复用 open_mysql_connection；凭据 AAD 解密只在内存用一次；
              │  只读白名单 + quote_ident + 逐查询超时；证据先 redact()
              ▼
         [证据包（脱敏文本）] ──► llm_gateway.chat ──► JSON schema 校验 ──► 缓存落库 ──► 渲染
```

- **模型侧**：只收脱敏后的文本证据包；签名里没有 connection / cursor；没有凭据。
  这是既有红线「模型只收脱敏后查询文本不连库」的**证据面扩展**，不是突破。
- **系统侧**：连库动作由系统代码完成且**白名单化**——只允许 `EXPLAIN`（非 ANALYZE）、
  `SHOW CREATE TABLE` / `SHOW INDEX`、`information_schema` 只读 SELECT；表名 / 列名经
  `quote_ident` 式白名单；每条查询设超时；任何采集失败该证据项标「不可得」并继续
  （单向降级，同 AGENTS §4 第 2 条）。
- **为什么不让模型直连**：模型输出不可信，提示词注入可能触发写库（2026-11-19 提示词已知坑 #11）；
  凭据出网即失控；llm_gateway 也没有工具调用循环。这条不许改判。

## 4. 决策点（**建议值，待拍板；改判请先改本表再开工**）

| # | 决策 | 建议拍板 | 理由 / 改判点 |
| --- | --- | --- | --- |
| D1 | 明细快照形态 | **告警落库时同步快照**：新表 `alert_slow_sql_snapshot(alert_id PK REFERENCES alert_records(id) ON DELETE CASCADE, entries TEXT NOT NULL, created_at TEXT NOT NULL)`，entries = `check.slow_queries` 的 JSON 序列化（`asdict`） | 告警创建点（`process_alerts_for_run`）run_id 与明细都在内存现场，零额外采集；随告警行级联删除，**无需单独登记 retention**。改判点：给 `alert_records` 加 JSON 列（少一表，但污染通用表结构） |
| D2 | 诊断触发形态 | **详情页点按 + 同步端点**（镜像 `interpret_alert` 先例）：采集与模型各自超时（§5.2 常量），总时长与既有「AI 解读」同量级 | 实现最简、出网动作可控可追溯；改判点：后台化 + 前端轮询（若真机实测超 HTTP 上限） |
| D3 | 诊断证据白名单 | MySQL：`EXPLAIN FORMAT=JSON <真实SQL>`、`SHOW CREATE TABLE`、`SHOW INDEX FROM`、`information_schema.TABLES`（TABLE_ROWS / DATA_LENGTH / INDEX_LENGTH）；Doris：`EXPLAIN <stmt>`、FE 兼容层同款（失败标「不可得」） | 全部只读、覆盖"索引优化 + 数据规模排查"两个诉求；白名单外一律不执行 |
| D4 | 数据规模口径 | 只作**证据**进提示词与展示（标「估算」），**不设阈值、不定级、不进告警** | 遵守 AGENTS §4 第 4 条（新增展示型阈值必须挂号）；"该不该归档"交给 AI 结论 + 人工判断 |
| D5 | 输出契约 | 新诊断提示词与校验函数（新 `PROMPT_VERSION`），五分类 `CATEGORIES` **不变**；新增 `explain_findings` / `data_scale` 字段；独立 `validate_diagnosis()` | 不动既有 `validate_advice` 与其缓存行；分类是页面上色与过滤的契约，扩类会破坏既有渲染 |
| D6 | 诊断结果缓存落点 | **新表 `ai_slow_sql_diagnosis`**（幂等键 scope+instance_id+digest+input_hash，登记 retention 90 天，`retention._TABLES` 两处口径照 ai_slow_sql_advice） | input_hash 覆盖证据面（含 EXPLAIN 摘要），证据变了结论必须重算；改判点：复用 0034 表加 kind 列 |
| D7 | Doris 差异 | `audit_log.stmt` 即真实 SQL 可直接 EXPLAIN；perf_schema 信号列无 → 标「不可得」不臆断 | 与归因层同款口径（不抹平） |
| D8 | RBAC | `VIEW_REPORTS`（与既有「AI 解读」一致，viewer 可点按） | 解读/诊断都是巡检结果的衍生只读视图；出网闸门靠「IIMS_LLM_BASE_URL 空 = 全站 AI 关」+ 缓存兜底。改判点：收窄到 `RUN_INSPECTION`（若评审认为连真库动作应收紧） |

## 5. 功能需求

### 5.1 告警详情页「慢 SQL 明细快照」区（D1）

1. 迁移新表 `alert_slow_sql_snapshot`（见 D1；SQLite 新表可直接声明 FK CASCADE）。
2. `process_alerts_for_run` 在创建 `slow_sql_count` 告警记录的同一事务路径里写入快照
   （`json.dumps` `SlowSqlEntry` 列表；**抑制命中的后续触发不重复写**——快照语义 = "首条记录
   那一轮的明细"，与 `notified_at` 抑制记录同口径）。
3. `alert_detail` 路由多查一张快照表，模板在 `alert.metric == 'slow_sql_count'` 且有快照时
   渲染「触发轮次明细」区：digest（截断 + title）、SQL 模板（escape + 160 字符截断）、schema、
   次数 / 平均 / 最慢、扫描 / 返回行、归因标签（`core/slow_sql_attribution` 纯函数现算，
   信号不可得时不输出对应标签）、分档色（`slow_query_tier()`，不自写阈值）。
4. 区块底部固定口径脚注：「以上为本轮 TopN 明细（≤10 条）；条数打满 ≠ 慢 SQL 总数」。
5. 历史告警（快照表出现之前的行）显示「明细快照不可得：该告警早于快照功能上线」，不是空表。

### 5.2 只读诊断证据采集器（D3 / D4）

新模块 `iims_server/slow_sql_diagnostics.py`（编排层）+ 纯函数与编排分离，照
`db_tools/`（snapshot 碰网络 / 其余纯函数）分工铁律：

1. 入参：scope、实例行（`db_instance`，凭据解密复用巡检同款 AAD 路径，只在内存用一次）、
   快照 entries；出参：每条 entry 一份证据 dict（**不是**模型调用）。
2. 表名解析：从 `sql_template` 正则提取 `FROM/JOIN/UPDATE/INTO` 目标表（解析失败的表标
   「不可得」，不猜）；标识符过 `quote_ident` 式白名单。
3. 真实 SQL 获取：MySQL `events_statements_history_long` 按 digest 匹配 → 失败 PROCESSLIST
   采样 → 再失败标「不可得」；Doris 直接用 entry 里的原文（注意 Doris digest 兜底形态是
   "SQL 原文"，此时 stmt 即模板）。**模板绝不送 EXPLAIN**。
4. 每条查询独立 try/except + 超时；连接用 `open_mysql_connection`，行读取用 `cell`；
   整个采集有总预算超时（超预算的条目标「证据采集超时」并继续）。
5. `EXPLAIN FORMAT=JSON` 输出**提取关键字段**（query_cost / access_type / key /
   rows_examined_per_scan / filtered / Extra 里的 Using filesort / Using temporary）后截断，
   不把整坨 JSON 灌进提示词。
6. 超时常量登记 `core/config.py`：`SLOW_SQL_DIAG_QUERY_TIMEOUT_SECONDS`（单查询，建议 10）、
   `SLOW_SQL_DIAG_COLLECT_TIMEOUT_SECONDS`（采集总预算，建议 30）——照
   `SYNC_CHECK_QUERY_TIMEOUT_SECONDS` 先例挂号（AGENTS §4 第 4 条补一行）。
7. 证据先过 `llm/client.redact()` 再进提示词；真实 SQL 里的常量字面量被占位符替换。

### 5.3 AI 深度诊断端点（D2 / D5 / D6 / D8）

1. 端点：`POST /projects/{id}/alerts/{alert_id}/slow-sql-diagnosis`（`check_csrf`，
   `VIEW_REPORTS`；建议放 `routes_ai.py`，与「AI 解读」同文件同注释风格）。**GET-only 契约
   不受影响**——这是新的写端点（写缓存表），照 routes_ai 先例不写审计（纯缓存写入非状态变更）。
2. 流程：查快照 → 未配置 LLM（`llm_gateway.config()` 为 None）或未启用时返回中文原因的
   unavailable 结构（**不连实例、零出网**）→ 采集证据（§5.2）→ 组证据包 → `llm_gateway.chat`
   （temperature=0）→ `validate_diagnosis()` → 缓存落库 → 返回。
3. 幂等缓存：`(scope, instance_id, digest, input_hash)`；`input_hash` 覆盖语句字段 + 证据摘要 +
   PROMPT_VERSION（照 `generator._input_hash` 的字段集合法）。命中缓存直接返回（页面标注
   "缓存结果，生成于 …"）。
4. 单向降级（违反即 bug）：
   - 证据采集整体失败 → 返回"证据不可得：原因"，**可退化为仅语句快照的建议路径**
     （复用既有 `generate_advice` 的文本行形态）；
   - 模型失败 / 校验失败 → 返回 unavailable + 原因；**绝不渲染未校验输出**；
   - 端点任何异常不影响告警状态流转、不影响巡检、不写 `verdict` / `warnings`。
5. 测试注入：`llm_gateway._TRANSPORT`（模型）+ 采集器 `_connect` 透传（连库）——全部离线单测，
   绝不连真实例。

### 5.4 展示与降级

1. 详情页新增「AI 深度诊断」卡片，仅当 `metric == 'slow_sql_count'` 且快照存在时渲染；
   与既有「AI 解读」卡片并存（一个是告警元数据解读，一个是语句级证据诊断，页面上注明分工）。
2. 结果渲染：按 digest 分组——归因 / 证据摘要（EXPLAIN 关键字段 + 规模估算行）/ 建议
   （分类徽标 + 动作 + 预期收益 + 风险 + 验证方法）/ 免责脚注（照既有
   「基于只读快照推断……系统未执行任何变更」）。全部 escape；模型输出不进 innerHTML 原样拼接。
3. 失败 / 未配置 / 缓存未命中的提示文案一律中文且可操作
   （如「未配置大模型接口（IIMS_LLM_BASE_URL 为空）」）。
4. 通知链路**不接**（D6 先例：AI 产物不进通知）。

## 6. 安全红线（违反即 bug）

1. **模型绝不连库**：`iims_server/llm/` 全部模块签名里没有 connection / cursor / 凭据；
   证据由系统代查后以脱敏文本进入提示词。
2. **证据采集只读白名单**：只允许 `EXPLAIN`（**禁 `EXPLAIN ANALYZE`**）、`SHOW CREATE TABLE`、
   `SHOW INDEX`、`information_schema` SELECT；表名 / 列名过 `quote_ident` 式白名单；
   禁止 `SELECT COUNT(*)`、禁止任何 DDL / DML。
3. **凭据不出网、不进日志、不进证据包**：AAD 解密只在内存用一次；异常文本照既有
   `_describe_error` 风格不得夹带连接串。
4. **脱敏在出网前**：`redact()`（手机号 / 身份证 / IP / 口令赋值）对真实 SQL 与证据文本统一过一遍。
5. **模型输出必须过 `validate_diagnosis()`**（JSON 数组、digest 归属、五分类闭集、字段截断）
   才落库 / 渲染；前端一律 escape。
6. **单向降级**：采集失败 / 模型失败 / 校验失败都只降级为不可得文案；不改告警状态、
   不改 `verdict` / `warnings`、不重试风暴（点按触发天然限频）。
7. **不新增告警阈值**：数据规模证据不定级；将来要按行数告警必须先按 AGENTS §4 第 4 条挂号。
8. **缓存幂等**：同 `(scope, instance_id, digest, input_hash)` 不重复出网；证据变更 →
   input_hash 变更 → 重算。

## 7. 实现顺序（建议）

1. `core/config.py` 登记两个诊断超时常量 → AGENTS.md §4 第 4 条补挂号行。
2. 迁移 `alert_slow_sql_snapshot`（新表，FK CASCADE）→ `alert_engine` 落库点写快照
   → `dao/alert_snapshots.py`（scope 第一参数照 §2.9）→ 守卫测试更新。
3. 详情页快照区（路由 + 模板 + 宏复用）+ 历史行「不可得」文案。
4. `slow_sql_diagnostics.py` 采集器（纯函数 + 编排分离）+ 离线单测（假连接注入）。
5. `llm/diagnosis.py`（提示词构造 = 附录 A、`validate_diagnosis`、input_hash）+
   `dao/ai_diagnosis.py`（新缓存表 + retention 两处登记）。
6. `routes_ai.py` 新端点 + 详情页诊断卡片（fetch JSON + X-CSRF-Token，照既有 AI 解读同款通路）。
7. 验收清单逐项过 → 本文件状态改「已实现」并回写 AGENTS.md 能力表（一行）。

## 8. 验收清单

- [ ] 告警触发后，详情页能看到触发轮次的 TopN 明细（语句 / 次数 / 耗时 / 扫描行 / 归因 / 分档色），带 TopN 口径脚注。
- [ ] 抑制窗口内的后续触发不产生新记录、也不重复写快照；告警行删除后快照随级联消失。
- [ ] 历史告警（无快照）显示中文「不可得」文案，不是空表或 0。
- [ ] 诊断端点未配置 `IIMS_LLM_*` 时零连库、零出网，返回中文原因。
- [ ] 证据采集全程只读白名单；`EXPLAIN ANALYZE` / `COUNT(*)` / DDL / DML 在代码路径上不存在；标识符经白名单。
- [ ] digest 模板从不被 EXPLAIN；真实 SQL 取不到时该条标「不可得」并继续，其余条目不受影响。
- [ ] 证据与真实 SQL 出网前已脱敏（redact 单测覆盖手机号 / IP / 口令赋值样例）。
- [ ] 模型输出过 schema 校验后才落库 / 渲染；前端 escape；未校验文本绝不进 DOM。
- [ ] 相同输入命中缓存不重复出网；EXPLAIN 计划变化（input_hash 变）后重算。
- [ ] 全链路失败（连库失败 / 超时 / 模型失败）均降级为中文不可得文案；告警状态流转与巡检 verdict 不受影响。
- [ ] `core` 零新增 import（诊断只在 `iims_server/`）；Qt 红线 grep 自检为空。
- [ ] 单测全部离线（`llm_gateway._TRANSPORT` + 假连接注入）；守卫测试（scope 第一参数 / INTERNAL 引用面）通过。
- [ ] AGENTS.md §4 第 4 条已挂号两个诊断超时常量；能力表已补一行。

## 9. 已知坑（照抄既有教训 + 本专题新增）

1. `digest` 是参数化模板，**不能直接 EXPLAIN**；MySQL 取代表性真实 SQL 的两级来源都失败时
   必须「不可得」，绝不拿模板凑数。
2. `EXPLAIN FORMAT=JSON` 输出可达数十 KB → 只提取关键字段 + 截断再进提示词，否则烧 token 且
   模型容易复制噪声进建议。
3. `information_schema.TABLES` 的行数 / 体量是**估算值**（InnoDB 统计延迟），结论必须标「估算」；
   不要把它与表空间统计（`DB_TABLE_STATS_TOP_N` 那套）口径混写。
4. PyMySQL 普通 cursor 返回**元组行** → 取值一律 `core.db_checkers.cell`，别写 `row[index]`
   或 `isinstance(row, dict)`（AGENTS §4 第 7 条，`_row_number` 是 core 内部名）。
5. `host:port` 文本回查实例时注意「同主机多实例」与 IPv6 形态；优先用快照里冗余的 instance
   标识，`host:port` 只作兜底。
6. 抑制语义：`create_record` 只在窗口首触发生效——快照写入必须挂在"记录真正创建"分支上，
   挂在触发检测上会给被抑制的触发反复写快照。
7. 诊断是**同步点按**：连接 + 逐查询超时 + 模型超时都要有上限，总时长对齐既有「AI 解读」
   （约数十秒量级）；超预算条目标「不可得」继续，绝不无限等待。
8. 模型输出不是可信数据（既有坑 #10/#11）：schema 校验 + 转义后才渲染；模型永远拿不到连接。
9. Doris 侧 `SHOW CREATE TABLE` / `information_schema` 走 FE 兼容层，部分列可能缺 →
   按列降级「不可得」，不抹平为 MySQL 口径。
10. `slow_sql_count` 告警可能由"明细打满"（10 条）触发而真实总量远超 10——诊断结论与脚注必须
    表达这一口径，防止"只有 10 条不严重"的误读。

---

## 附录 A：AI 深度诊断提示词模板（系统组包后交给模型，可直接复制）

> 用途：`iims_server/llm/diagnosis.py` 的 `build_diagnosis_prompt()` 按此模板组包。
> 输入全部为系统代查并脱敏后的证据文本；模型无连接、无凭据。

```
你是资深 MySQL / Doris 性能诊断专家。请基于巡检系统代查的只读证据，对本次慢 SQL 告警
命中的语句逐条给出优化建议。

【硬约束】
1. 你不持有任何数据库连接与凭据：输入中的执行计划、表结构、索引、规模统计，全部由巡检系统
   以只读方式代查并已脱敏。不要假设你能验证任何 SQL，验证方法只能写给运维人工执行。
2. 只做只读视角诊断：建议限于索引 / SQL 改写 / 表结构与分区 / 配置与架构 / 业务侧五类；
   禁止建议任何写库、改配置落地动作；验证方法只允许 EXPLAIN / SHOW / information_schema 只读查询。
3. 证据里写「不可得」的字段：直接承认不可得并说明该缺失对结论置信度的影响，禁止编造
   执行计划输出、行数或索引定义。
4. 口径：MySQL 明细是 performance_schema 累计快照（按平均耗时）、Doris 是 audit_log
   近 7 天窗口（按最慢一次），两者不横比。表行数与体量来自 information_schema，是估算值
   （偏差可达数十个百分点），所有引用必须标「估算」。
5. 告警值语义：告警条数受 TopN 上限约束（默认 10 条 = 打满），不代表实例慢 SQL 总数；
   严重度判断不得基于"只有 10 条"。
6. 输出只返回 JSON 数组，不要 Markdown 代码块、不要解释文字；schema 严格如下。

【输出 schema】
[{"digest":"...","attribution":["标签"],"evidence":["证据摘要"],
  "explain_findings":[{"aspect":"访问类型/索引命中/扫描量/排序与临时表/成本","finding":"...","evidence":"EXPLAIN 字段或不可得"}],
  "data_scale":{"rows_estimate":null,"data_mb":null,"comment":"规模结论，标注估算；不可得则整体 null"},
  "suggestions":[{"category":"索引","action":"...","expected_gain":"...","risk":"...","verify":"EXPLAIN ..."}],
  "priority":1,
  "disclaimer":"基于只读快照与代查证据推断，仅供参考；实施前请结合业务评估，系统未执行任何变更"}]

【输入证据包】
- 告警上下文：数据库类型与版本、告警值 / 阈值、口径说明
- 每条慢 SQL 一节，依次包含：
  digest（关联键）、脱敏模板、代表性真实 SQL（可能标「不可得」）、执行次数 / 平均 / 最慢耗时、
  扫描行 / 返回行、规则归因标签与信号列（可能「不可得」）、
  EXPLAIN 关键字段（或不可得原因）、SHOW CREATE TABLE / SHOW INDEX 摘要、
  information_schema 规模行（标注估算，可能不可得）

【分析步骤】
1. 逐条核对证据 → 归因：索引缺失 / 索引失效（隐式转换、函数包裹、最左前缀不满足）/
   全表扫描 / 高扫描返回比 / LIKE 前导通配符 / 无 LIMIT 或深分页 / 排序与临时表落盘 /
   JOIN 顺序不佳 / 数据规模超出索引设计临界。
2. EXPLAIN 重点读：type（ALL=index_missing 信号）、key、rows_examined_per_scan、filtered、
   Extra（Using filesort / Using temporary）、query_cost；与 SHOW INDEX 对照判断
   "有索引未命中"还是"无索引可命中"。
3. 数据规模排查：估算行数与体量是否已达该表索引与查询设计临界（如深分页随偏移线性恶化、
   单表估算行数与扫描比例、归档 / 分区 / 冷热分离的适用性）；规模结论写入 data_scale 并标「估算」。
4. 建议 = 分类 + 具体动作 + 预期收益 + 风险 + 可执行的只读验证语句（EXPLAIN / SHOW）。
5. priority 按「影响面 = 执行次数 × 单次耗时」给出 1 起的排名；证据不足的结论一律标
   「疑似，待 EXPLAIN 确认」。
```

## 附录 B：证据包 JSON 契约（采集器 → 提示词组包 → 校验 → 落库）

```jsonc
// 采集器输出（每条 entry 一份；全部字段可「不可得」）
{
  "digest": "…",
  "kind": "mysql",                      // mysql | doris
  "schema": "…",
  "count": 12, "avg_ms": 1820, "max_ms": 4300,
  "rows_examined": 1200000, "rows_sent": 42,
  "sql_template": "脱敏后模板",
  "real_sql": "脱敏后代表性真实 SQL | null",
  "explain": {                          // MySQL FORMAT=JSON 提取摘要；Doris 文本行
    "query_cost": 123.4, "access_type": "ALL", "key": null,
    "rows_examined_per_scan": 1200000, "filtered": 10.0,
    "extra": ["Using filesort"], "raw_truncated": false
  },
  "ddl": "SHOW CREATE TABLE 摘要 | null",
  "indexes": ["idx_a (col1,col2)", "…"],
  "scale": {"rows_estimate": 8500000, "data_mb": 1200.5, "index_mb": 300.1,
             "source": "information_schema.TABLES", "estimate": true}
}
// 校验后的落库行（ai_slow_sql_diagnosis）：scope, instance_id, digest, input_hash,
// diagnosis(JSON，附录 A schema 的单元素), model, prompt_version, status, created_at
```
