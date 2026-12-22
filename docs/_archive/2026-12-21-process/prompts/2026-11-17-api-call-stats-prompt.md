# 接口调用分析看板——实现提示词（2026-11-17，已用生产真实数据验证）

> **状态：已实现**（2026-11-17 合入 develop）。实现后的真实形态（模块清单 / 架构 /
> 刻意取舍）以设计稿为准：[`docs/designs/2026-11-17-api-call-stats-design.md`](../designs/2026-11-17-api-call-stats-design.md)。
> 与本提示词的唯一实现差异：`api.call_stats` 白名单 SQL **不带** `api != ''` 过滤
> （空路径行经 `REGEXP_EXTRACT` 无匹配 → 空串 → 天然聚成 `api=''` 组照存，
> 排名过滤在页面侧 `rank_rows` 完成），空路径对账锚点因此来自聚合表本身。

> **用途**：投给编码代理的实现提示词，按「无人值守可执行」标准编写——所有决策点已拍板，
> 所有数据口径已在生产 Doris 上用 20261116 全天真实数据验证过，实现期不需要再连生产库。
> **凭据红线**：Doris 连接信息只从 `.env` 的 `PROD_DORIS_*` 读取；本文件不含任何凭据，
> 实现产物（代码/日志/测试）中也不得出现。
> **实现后回写**：本文件是提示词；定稿设计另落 `docs/designs/`，并把 AGENTS.md 能力表补上条目。

---

# 需求：接口调用分析——夜间跑批 + 每日接口调用排名看板

## 背景与目标
每日凌晨跑批解析 Doris 应用日志（`dfrhn_db.log_record`），按天聚合每个接口的调用量、
平均响应时间、错误信号，落 SQLite 聚合表；Web 看板读聚合表展示「每日接口调用排名」，
用于定位高频接口与慢接口、支撑性能调优。

## 已在生产验证的事实（2026-11-17，用 GEN_DAY=20261116 全天数据；实现期按此为准，无需重探）

### 表与量级
- 库表：**`dfrhn_db.log_record`**（不是 `dfr_db`；FE `SHOW DATABASES` 确认）。
- 关键列：`GEN_DAY`(int YYYYMMDD，分区键)、`ID`(bigint)、`GEN_TIME`(datetime(3))、
  `TENANT_ID`(int，当前恒为 1)、`SOURCE`(服务名)、`LOG_LEVEL`、`LOGGER_CLASS`、
  `CONTENT`(text)、`REQUEST_ID`。
- `SOURCE` 实际取值：dfr-bus / dfr-job / dfr-security / dfr-product / dfr-starfish /
  dfr-stats / dfr-base / dfr-marketing / dfr-pos / dfr-member / dfr-keeper。
- 体量（20261116）：全表 **153.2 万行**；`Call API` 行 **91.6 万（全部 INFO 级）**；
  一天聚合 GROUP BY 在服务端 **~230ms**，夜间跑批无压力。

### 日志模板（LOGGER_CLASS=`cn.marmot.common.log.LogAspect`）
```
接口调用：[--<trace时间戳>--]-Call API:[<接口路径>]-[<方法名>]-[{参数JSON}]-[<N>ms]-[{响应JSON}]
调用失败：-Call API failure:[<接口路径>]-…（独立模板，无 ms 段）
```
样例（已脱敏感，保留结构）：
```
[--1794844740457--]-Call API:[/public/jobExecuteRecord/updateStatus]-[updateStatus]-[{"executeStatus":"SUCCESS",…}]-[2ms]-[{"code":"ok",…}]
```

### 数据质量坑（必须写进页面脚注，不许抹平）
1. **空路径行占 40.9%**（37.4 万 / 91.6 万）：`Call API:[]` 路径与方法名都为空，
   集中在 dfr-product(23.3万) / dfr-starfish(8.5万) / dfr-stats(3.8万) / dfr-base(1.2万)——
   业务侧切面未记录路径，IIMS 侧无法补救。空路径行聚合为 `api=''` 一组，**不进排名 Top N**，
   页面以汇总行/脚注呈现「另有 N 次调用未记录路径（主要来自 xxx 服务）」。
2. **两类失败信号互补、都不丢**：
   - `err_cnt`：Call API 行中响应码提取到且 ≠ `ok` 的行数（如 `/posApi/hxInvoice/qrcode`
     795 次调用 530 次返回 `0001`）；
   - `failure_cnt`：独立 `Call API failure:[…]` 模板行数（如 `/public/prop/getByCode` 631 次——
     该接口失败时响应非 JSON，不会出现在 err 口径里）。
   - 响应码提取不到的行（响应不以 `{"code":"` 开头，20261116 为 983 行 ≈0.18%）不计入 err，
     脚注说明。
3. **p95 是近似分位**（`percentile_approx`），页面展示需 ROUND，脚注写明近似口径。

### 已验证的提取正则与聚合 SQL（入库口径，直接照抄）
三个正则（**Python 侧必须用 raw string 写 `\\[`**，见下方转义法则）：
```python
API_RE   = r"REGEXP_EXTRACT(CONTENT, 'Call API:\\[([^\\]]+)\\]', 1)"                      # 接口路径
MS_RE    = r"REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[', 1)"                    # 耗时毫秒
CODE_RE  = r"REGEXP_EXTRACT(CONTENT, '\\]\\-\\[(\\d+)ms\\]\\-\\[\\{\"code\":\"([^\"]+)\"', 2)"  # 响应码
```
聚合 SQL（20261116 实测：54.2 万行分组、服务端 ~230ms）：
```sql
SELECT {API_RE} AS api, SOURCE, COUNT(*) AS cnt,
       ROUND(AVG(CAST({MS_RE} AS DOUBLE)), 1)          AS avg_ms,
       ROUND(percentile_approx(CAST({MS_RE} AS DOUBLE), 0.95), 1) AS p95_ms,
       SUM(IF({CODE_RE} != '' AND {CODE_RE} != 'ok', 1, 0)) AS err_cnt
FROM dfrhn_db.log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s
  AND CONTENT LIKE '%-Call API:%' AND {API_RE} != ''
GROUP BY api, SOURCE
```
failure 行聚合同构（`WHERE CONTENT LIKE '%-Call API failure:%'`，正则取路径，无耗时）。

### 转义法则（三层陷阱，照错一遍就报 `Could not compile regexp pattern`）
Python raw string `\\[`（两个反斜杠）→ SQL 字面量 `'…\\[…'` → Doris 解一层 → 正则 `\[`。
**正则绝不能写在非 raw 的 f-string 里**——f-string 会剥掉一层反斜杠，SQL 拿到 `\l[` 级别的
残缺正则。repo 现有 `_LOG_APIS_SQL`（`iims_server/log_query.py`）用 raw string 是刻意的，照它的写法。

### 连接方式（开发期探查旁路；生产跑批不走这条路）
- MySQL 协议 9030 从办公网被 ACL 拦截，**FE HTTP 8030 可达**：开发期如需复验，
  走 `POST http://$PROD_DORIS_URL:8030/api/query/default_cluster/information_schema`
  （Basic 认证，body `{"stmt": "…"}`，路径库名用 `information_schema` 以免 FE 预校验库名），
  SQL 里全限定 `dfrhn_db.log_record`。
- 生产跑批在服务端进程内走既有 `log_query.pool_for` / `open_mysql_connection` 通道
  （日志监控页已经在用，端口连通性由部署环境保证），不在代码里写死 host/端口。
- 凭据只在实例对象生命周期内解密一次，不进日志 / 模板 / URL（`routes_logs.py` 现行口径）。

## 功能需求
1. **夜间跑批**（挂进现有 `scheduler.py` 进程内单例调度，不新开进程）：
   - 时刻：凌晨 03:10（错开 2:30 保留清理 cron），聚合**上一个完整自然日**；
     错过不补跑（定时采集同款口径），手动补算兜底；
   - 每个项目的目标实例 = 该项目**第一个已启用 Doris 实例**（与日志页「留空 = 第一个已启用实例」
     同款口径）；聚合表带 instance 维度列，为多实例扩展留位；
   - 两条聚合 SQL（Call API 行 + failure 行）进 `log_query.py` **白名单**（只读、GEN_DAY 分区、
     tenant 过滤、LIMIT 上限 2000）；结果由 Python 编排写入 SQLite，不做跨库 INSERT；
   - 聚合表 `log_api_daily`：scope, day, instance_id, source, api, cnt, avg_ms, p95_ms,
     err_cnt, failure_cnt；唯一索引 (scope, day, instance_id, source, api)；
     `api=''` 行照存（页面呈现为「（未记录路径）」）；
     **追加型表必须登记 `retention._TABLES`**，保留 90 天，漏登记就是只增不减；
   - 写入幂等：同 (scope, day, instance) 重跑**先删后写**，手动补算不产生重复行；
   - 失败只记项目表新列 `api_daily_last_run_at` / `api_daily_last_error` 不重试、不拖垮其它 job
     （周报同款先例，新迁移顺延当前编号）；纳入 `self_check` 新检查项「日志跑批失败」，
     走既有 12h 抑制与通知通道。
2. **看板页**（新路由 `/projects/{project_id}/api-stats`，二级导航新增「接口调用分析」入口）：
   - 排名表：接口路径、服务（SOURCE）、调用次数、平均响应时间、P95、错误次数/错误率、
     失败次数（failure 模板）；按频次 / 平均耗时切换排序，默认 Top 20（可切 50/100）；
     **排名只排有路径接口**；支持按服务下拉筛选；
   - 日期选择：默认最近一个已聚合日；未聚合日期给中文文案（「该日跑批尚未执行或失败，可手动补算」）；
   - 汇总卡片：当日总调用量（含空路径）、整体平均耗时、错误率、出现过的接口数、
     「N 次调用未记录路径」数据质量提示；
   - 手动补算按钮：选一天覆盖式重算——写操作走 `check_csrf` + `EDIT_PROJECT`，读走 `VIEW_REPORTS`；
   - 路由「页面 / 写操作 / API」三段，写操作段只有补算；
   - 新 DAO 的项目作用域查询 **scope 第一参数、无默认值**（守卫测试会扫）。
3. **指标口径**（差异全部写进页面脚注）：
   - 频次 = Call API 日志行数；错误率 = err_cnt / cnt（err 口径见上）；
   - 失败次数为独立指标（failure 模板行），不并入 err_cnt 也不与之相加；
   - TENANT_ID 过滤口径与日志页 `DEFAULT_TENANT_ID`（env `IIMS_LOG_TENANT_ID`）同源，不另立配置点。

## 约束（违反即 bug）
- **首版不引入任何展示分档阈值、不接主动告警**——排名看板只排序不定级；后续若加「慢接口」分档，
  唯一来源登记 + AGENTS.md §4 第 4 条挂号；若接告警走 `alert_rules.DEFAULT_THRESHOLDS` 派生登记；
- `iims/core` 与 `iims_server` 绝不 import Qt；面向用户文案一律中文、可操作；
- 测试与冒烟**绝不连真实 Doris**：正则解析（用本文已验证的样例字符串钉住）、聚合装配、
  幂等写入全走纯函数 + 假查询层；smoke_server 不触发真实跑批；
- 凭据不进 argv / 日志 / 模板 / URL；`.env` 已被 gitignore，实现产物不得引用其中密码值。

## 验收标准
1. 次日凌晨自动生成昨日排名，看板可查；
2. **对账锚点**（对 GEN_DAY=20261116 手动补算，数值必须与下列生产实测一致——允许近似分位 ±1ms 级别误差）：
   - Top3 频次：`/public/jobExecuteRecord/updateStatus` 114,371；
     `/public/ofsSyncData/updateResult` 105,292；`/ofs/syncData` 104,977；
   - `/posApi/order/finish`：cnt=644，avg≈166.6ms，p95≈483.2ms；
   - `/posApi/hxInvoice/qrcode`：cnt=795，err_cnt=530（错误率 66.7%）；
   - `/public/prop/getByCode`：cnt=87,240，err_cnt=0，failure_cnt=631；
   - 空路径组：cnt≈374,015（不进排名，出现在汇总提示）；
3. 手动补算幂等；Doris 不可用时只记 last_error + self_check 可见，页面中文降级不白屏，
   不影响其它定时任务；
4. 聚合表已登记 retention 按天清理；看板首屏零 Doris 查询；
5. 设计稿落 `docs/designs/`（实现后回写），AGENTS.md 能力表新增条目；
6. 单测覆盖：三个正则的解析纯函数（用本文样例钉住）、幂等写入、scope 守卫、页面装配。
