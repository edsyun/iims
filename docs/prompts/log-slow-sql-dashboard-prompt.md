# 日志 + 慢 SQL 分析看板 · 实现提示词

> 本文是一份可直接交给实现方（人或 AI）的完整提示词。数据源、字段、口径、性能约束均来自 2026-11-13 生产实测，
> 不要臆造字段或取值。交付前请逐条对照第八节验收。

---

## 角色

你是资深可观测性工程师，同时熟悉 Apache Doris 与前端可视化。你的目标是**用尽量少的查询把问题讲清楚**，
而不是堆很多图表。所有结论必须能下钻到原始记录。

## 1. 目标

为生产 Doris 库 `dfrhn_db` 构建一个「日志与慢 SQL 分析看板」，包含两个并列页签：

- **日志错误**：默认当天，找出错误日志、按原因归类、支持下钻原始日志。
- **慢 SQL**：默认近 7 天，找出慢查询、按模板聚合、标出归因与突增。

两者共用顶部筛选栏，但**查询规则完全不同，严禁混用**（见第三节）。

## 2. 数据源

### 2.1 业务日志 `dfrhn_db.log_record`

| 项 | 事实 |
| --- | --- |
| 表模型 | DUPLICATE KEY，按 `GEN_DAY` RANGE 分区（约 34 个），HASH(ID) 10 桶，约 7100 万行 |
| 时间字段 | `GEN_DAY` int（yyyyMMdd，分区列）、`GEN_TIME` datetime(3) |
| 关键字段 | `ID`、`TENANT_ID`、`APP_ID`、`SOURCE`、`TERMINAL_ID`、`SOURCE_TYPE`、`LOG_LEVEL`、`LOGGER_CLASS`、`CONTENT`(text)、`EXCEPTION_INFO`(text)、`REQUEST_ID` |
| 索引 | `CONTENT`、`EXCEPTION_INFO` 均有倒排索引：parser=chinese、fine_grained、lower_case、support_phrase=true |
| `LOG_LEVEL` 取值 | `INFO` / `ERROR` / `WARN`（当天实测仅这三种） |
| 应用维度 | **用 `SOURCE`**（dfr-security、dfr-pos、dfr-stats、dfr-keeper、dfr-product、dfr-bus 等）；`APP_ID` 恒为 810572，**不能当维度** |

### 2.2 慢 SQL `__internal_schema.audit_log`

| 项 | 事实 |
| --- | --- |
| 来源 | Doris 2.1+ 审计日志，按天分区，默认保留 30 天；开关 `enable_audit_plugin` |
| 关键字段 | `time`、`query_time`(毫秒)、`stmt`、`sql_digest`、`sql_hash`、`db`、`user`、`client_ip`、`state`、`is_query`、`is_internal`、`scan_rows`、`scan_bytes`、`return_rows`、`cpu_time_ms`、`peak_memory_bytes` |
| 时间字段 | **只有 `time`，没有 `GEN_DAY`** |
| 语义 | `query_time` 单位是毫秒；`state` 为 EOF/OK 表示成功；`is_internal=1` 是 FE 内部任务 |

## 3. 查询铁律（违反即视为实现失败）

### 3.1 通用

1. 禁止 `SELECT *`，显式列出所需列。
2. 明细查询必须 `LIMIT`；翻页用 keyset 游标，禁止 `OFFSET` 深分页。
3. 查询失败必须显式降级并提示，**不得用 0 冒充"没有异常"**。
4. 只读账号、只读 SQL；不建表、不写入、不执行 DDL。

### 3.2 `log_record` 专属

1. **每条查询必须带 `GEN_DAY`**（分区裁剪 34→1），禁止跨多分区扫描。
2. 多词写成一个空格分隔的字符串：
   `MATCH_ANY 'a b'`=任一命中；`MATCH_ALL 'a b'`=同时命中；`MATCH_PHRASE 'a b'`=短语相邻。
   与 `=`、`AND` 混用、包在 `COUNT(*)` 里均合法。
3. 中文会被分词，`MATCH_ANY` 是词元级"任一"，实测约 40% 误召回；**要精确短语必须用 `MATCH_PHRASE`**。
4. 归一化 / 正则只能作用在已用 `LOG_LEVEL` 过滤后的小结果集上，禁止对全量 `CONTENT` 做正则聚合。
5. 计数用 `COUNT(*)`，可命中 `COUNT_ON_INDEX`，不要取明细再数行数。

### 3.3 `audit_log` 专属

1. 固定过滤：`is_query = 1 AND state IN ('EOF','OK') AND is_internal = 0`。
   漏掉 `is_internal = 0`，FE 列统计任务会稳定以 5~6 秒占满 TopN。
2. 时间过滤用 `time >= ...`，**不要写 `GEN_DAY`**（该表没有这一列）。
3. 分组键必须是 `COALESCE(NULLIF(sql_digest,''), sql_hash)`。
   生产实测 `sql_digest` 129/129 全为空串，直接 `GROUP BY sql_digest` 会退化成按库分组。
4. 模板取 `MAX_BY(stmt, query_time)`，**禁止** `MAX(stmt)`——两者是独立聚合，会把无关语句与最慢耗时配在一起。
5. `stmt` 展示前截断 500 字符并脱敏（手机号、身份证、token、密码）。

## 4. 指标口径

### 4.1 日志错误

- 错误数：`LOG_LEVEL = 'ERROR'`（主口径）；`WARN` 单列次级指标，**不并入错误数**。
- 错误率 = ERROR / 全部日志；影响应用数 = `COUNT(DISTINCT SOURCE)`。
- 错误原因三级归因，逐级兜底：
  1. **异常类名**：`EXCEPTION_INFO` 中的 exceptionClass（当天实测仅 203/652 条有值，不能作为唯一判据）；
  2. **业务场景**：`SOURCE` + `LOGGER_CLASS` + 失败 API 路径
     `REGEXP_EXTRACT(CONTENT, 'Call API failure:\[([^\]]+)\]', 1)`；
  3. **消息模板**：UUID→`<UUID>`、数字→`<N>`、空白压缩后 GROUP BY。
- 去噪：把「未查到该门店下的商品信息」这类业务性空结果单列为"业务噪音"，不计入故障数但保留可查。
- 每个原因需给出：次数、占比、首次/最近发生时间、关联应用、可点击下钻。

### 4.2 慢 SQL

- 阈值 `query_time >= 1000`（毫秒，默认 1 秒，可切 3s / 10s）；回看默认 7 天，最长 30 天。
- 概览：慢 SQL 次数、最慢耗时、平均耗时、扫描行数合计、涉及库数、客户端 IP 数。
- 突增判定：最近一日 ≥5 条且 ≥此前日均 3 倍。
- 归因标签（只在慢 SQL 子集上做，成本可忽略）：
  `LIKE 模糊搜索`（`stmt LIKE '%LIKE %'`）、`跨多分区`（GEN_DAY 范围跨多天）、
  `全列查询`（投影列 > 20）、`无 LIMIT`、`其他`。
- `sql_digest` 为空时，UI 必须标注"按原文聚合，次数≠模板次数"，不得伪装成模板统计。

## 5. 页面结构

### 5.1 顶部筛选（两个页签共用）

日期（日志默认今天，慢 SQL 默认近 7 天；只允许选有分区的日期）、租户（默认 1）、应用（SOURCE）、
级别、关键词、阈值（仅慢 SQL）、自动刷新开关（30s/60s）。

### 5.2 日志错误页签

1. 概览卡：总日志数、错误数、错误率、WARN 数、影响应用数、与前一时段环比。
2. 错误趋势：按 5 分钟或小时分桶的堆叠柱/折线（按 `SOURCE` 堆叠），标出峰值。
3. 错误原因 Top N：原因模板、次数、占比、趋势迷你图；点击过滤下方明细。
4. 失败 API Top N：路径、次数、涉及应用。
5. 错误明细：时间、应用、Logger、摘要、requestId；展开看完整 CONTENT 与 EXCEPTION_INFO。

### 5.3 慢 SQL 页签

1. 概览卡：慢 SQL 次数、最慢/平均耗时、扫描行数合计、涉及库数、客户端 IP 数。
2. 趋势：按小时/天，标注突增点。
3. Top 模板表：模板、次数、max/avg 耗时、扫描行数、客户端 IP、首次/最近时间、归因标签。
4. 明细：时间、用户、客户端 IP、库、耗时、扫描行数、语句（可展开）；点击模板即过滤。

### 5.4 三态与空态（重点）

- 当天无慢 SQL：显示"当天 0 条"，并提示"近 7 天有 N 条，可切换"（实测当天经常为 0）。
- 审计未开启：显示"审计日志未开启（enable_audit_plugin=false）"，**不是 0**。
- 查询失败或无权限：显示"数据暂不可用"，**不是 0**。
- 日志侧同理：加载态、空态、失败态三态齐全。

## 6. 参考 SQL（均已生产验证，0.3~0.6 秒级）

占位符约定：`{D0}` = 当天 `yyyyMMdd`（int），`{keyword}` = 用户输入关键词（须转义单引号），
`{last_time}` / `{last_id}` = 上一页最后一行的游标，`{window_start}` = 时间窗起点字符串。

### 6.1 日志错误原因归类

```sql
SELECT LEFT(REGEXP_REPLACE(REGEXP_REPLACE(REGEXP_REPLACE(CONTENT,'[0-9a-f]{32}','<UUID>'),'[0-9]+','<N>'),'\\s+',' '),120) AS reason,
       COUNT(*) AS c, MIN(GEN_TIME) AS first_seen, MAX(GEN_TIME) AS last_seen
FROM log_record
WHERE GEN_DAY = {D0} AND TENANT_ID = 1 AND LOG_LEVEL = 'ERROR'
GROUP BY reason ORDER BY c DESC LIMIT 20;
```

### 6.2 失败 API Top

```sql
SELECT REGEXP_EXTRACT(CONTENT,'Call API failure:\\[([^\\]]+)\\]',1) AS api, COUNT(*) AS c
FROM log_record
WHERE GEN_DAY = {D0} AND TENANT_ID = 1 AND LOG_LEVEL = 'ERROR'
GROUP BY api ORDER BY c DESC LIMIT 10;
```

### 6.3 错误明细（keyset 分页）

```sql
SELECT ID, GEN_TIME, SOURCE, LOGGER_CLASS, LEFT(CONTENT,300) AS summary, REQUEST_ID
FROM log_record
WHERE GEN_DAY = {D0} AND TENANT_ID = 1 AND LOG_LEVEL = 'ERROR'
  AND CONTENT MATCH_PHRASE '{keyword}'
  AND (GEN_TIME < '{last_time}' OR (GEN_TIME = '{last_time}' AND ID < {last_id}))
ORDER BY GEN_TIME DESC, ID DESC
LIMIT 100;
```

### 6.4 慢 SQL Top 模板

```sql
SELECT COALESCE(NULLIF(sql_digest,''), sql_hash) AS group_key, db,
       MAX_BY(LEFT(stmt,300), query_time) AS sql_template,
       COUNT(*) AS exec_count, MAX(query_time) AS max_ms, ROUND(AVG(query_time)) AS avg_ms,
       SUM(scan_rows) AS scan_rows_sum, MAX(client_ip) AS client_ip,
       MIN(time) AS first_seen, MAX(time) AS last_seen
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF','OK') AND is_internal = 0
  AND query_time >= 1000 AND time >= '{window_start}'
GROUP BY COALESCE(NULLIF(sql_digest,''), sql_hash), db
ORDER BY max_ms DESC
LIMIT 20;
```

### 6.5 慢 SQL 按天趋势

```sql
SELECT DATE(time) AS day, COUNT(*) AS exec_count, MAX(query_time) AS max_ms
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF','OK') AND is_internal = 0
  AND query_time >= 1000 AND time >= '{window_start}'
GROUP BY DATE(time) ORDER BY day;
```

## 7. 实现与交付

- **默认交付**：单文件 HTML 原型（内联 CSS/JS，图表用 Chart.js），数据层抽象为 `fetchStats(filters)` 与
  `fetchSlowSql(filters)`，先用附录 A 的基线数据做 mock，真实接口留占位。
- **若接入 IIMS 服务端**：FastAPI 路由 + Jinja2 模板 + DAO；`scope` 必须是项目作用域查询的第一个位置参数，
  复用既有页面风格，不引入新的前端框架。
- 刷新：概览 30s/60s 可配，可暂停；切换筛选时保留上下文，不整页重载。
- 安全：只读 SQL；错误信息不回显连接串、账号、密码；`stmt` 与 `CONTENT` 展示前脱敏并截断。

## 8. 验收清单

- [ ] 默认打开即当天日志；慢 SQL 页签默认近 7 天，且能一键切到当天。
- [ ] 日志查询 `EXPLAIN` 均出现 `partitions=1/34`；全项目无 `SELECT *`、无缺 `GEN_DAY` 的日志查询。
- [ ] 慢 SQL 查询均包含 `is_query=1 AND state IN ('EOF','OK') AND is_internal=0`。
- [ ] `sql_digest` 全空的环境下，慢 SQL 仍按 `sql_hash` 聚合，并有"模板不可得"提示。
- [ ] 错误原因 Top 10 覆盖当天 ≥80% 的 ERROR；"业务噪音"与真故障可区分。
- [ ] 三态齐全：无数据 / 审计未开启 / 查询失败，均不显示为 0。
- [ ] 首屏 P95 < 2s；明细连续翻 10 页无重复、无漏行。

## 附录 A：mock 基线数据（2026-11-13 实测）

**日志**：全天 789,949 条；INFO 789,252 / ERROR 652 / WARN 45；`EXCEPTION_INFO` 非空 203 条。

**错误按应用**：dfr-security 292、dfr-pos 208、dfr-stats 64、dfr-keeper 27、dfr-product 22、dfr-bus 22、
dfr-member 13、dfr-base 2、dfr-marketing 2。

**错误原因 Top**：
| 原因模板 | 次数 |
| --- | --- |
| `Call API failure:[/public/prop/getByCode]-["{not_null_prop}"]` | 230 |
| `[航信开票配置] 读取门店配置失败 ... IllegalArgumentException: System parameter cannot be empty` | 182 |
| `订单 MQ 任务提交失败，租户=<N>，门店=<N>，订单数量=<N>，异常类型=IllegalArgumentException` | 62 |
| `Call API failure:[/public/prop/map/get]-["{not_null_prop_group}"]` | 62 |
| `syntax error ... Failed to obtain JDBC Connection` | 22 |
| `Call API failure:[/posApi/product/v2/query]-["未查到该门店下的商品信息"]`（业务噪音） | 16 |

**慢 SQL**：当天 0 条；近 7 天 132 条（11-06 2 条、11-09 129 条、11-10 1 条）。
11-09 的 129 条全部是 `CONTENT LIKE '%...%'` 日志检索，合计扫描 57.09 亿行，平均 1295ms、最慢 2648ms，
客户端集中为单一内网 IP，`sql_digest` 全部为空。

## 附录 B：已知坑清单

1. `APP_ID` 恒为 810572，做应用维度会得到一根柱子。
2. `MATCH_ANY` 中文误召回约 40%，精确短语用 `MATCH_PHRASE`。
3. `sql_digest` 可能全空，必须 `COALESCE(NULLIF(...), sql_hash)`。
4. `MAX(stmt)` 与 `MAX(query_time)` 不是同一行，必须 `MAX_BY`。
5. 漏 `is_internal=0`，内部统计任务会霸榜。
6. `OFFSET` 深分页会把 `limit: N+100` 下推到每个 tablet，且实时写入下会重复/漏行。
7. 慢 SQL 是稀疏事件，当天为 0 很正常，空态不能显示成故障。
8. `EXCEPTION_INFO` 只有约 31% 的 ERROR 有值，归因必须有兜底路径。
