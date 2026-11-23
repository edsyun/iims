# Doris 慢 SQL 纳入 IIMS 日常巡检的可行性评估

> 日期：2026-11-10
> 对象：腾讯云 Doris 生产环境（`203.0.113.10:9030` / `demo_db`）
> 触发：一次专项慢 SQL 排查后，评估是否将分析能力固化进 IIMS 巡检
> 凭据来源：仓库根目录 `.env` 的 `PROD_DORIS_*_TENCENT`（本文不记录明文）

---

## 0. 结论先行

**不需要"新增"——Doris 慢 SQL 自 v0.x 起已在 IIMS 日常巡检链路里**，从采集、落库、历史归档、
趋势对比、日报 TopN、Web 页面到分级展示全部打通。因此本次评估的真实命题应改写为：

> 现有实现在这套生产环境上**是否可信**，以及这次专项分析里哪些增量值得回灌。

生产实测给出的答案是：**当前采集口径存在一个 P0 级失效**（`sql_digest` 全为空，聚合退化），
导致日报展示的"慢 SQL 模板"与真实慢查询错配。因此建议顺序为：

1. **先修口径**（不新增表、不新增路由，纯采集层改动）；
2. **再回灌维度**（用现有 `SlowSqlEntry.sources` 承载，零 schema 迁移）；
3. **专项分析作为"呈现形态"保留**，数据仍走同一条采集链路；
4. **不建议新建独立专项巡检系统**——与既有链路重复建模，违反 `AGENTS.md §2.4`
   （"以精简并删除历史冗余代码为荣，以堆砌重复实现为耻"）。

---

## 1. 现状盘点：链路已完整（代码证据）

| 环节 | 位置 | 事实 |
| --- | --- | --- |
| 采集分派 | `iims/core/db_checkers.py:70` | `instance.kind == "doris"` → `_check_doris` |
| Doris 检查主体 | `db_checkers.py:1064` `_check_doris` | 1110 行调用 `_collect_doris_slow_queries` |
| 慢 SQL 采集 | `db_checkers.py:824` / `895` | 查 `__internal_schema.audit_log`，按 `sql_digest, db` 聚合，Top 10 |
| 降级保护 | `db_checkers.py:883` `_doris_audit_disabled` | 审计日志关闭时跳过并写 messages，不影响 verdict |
| 引擎入口 | `iims/core/db_engine.py:26` `run_db_inspection` | `check_one=db_checkers.check_db_instance` |
| 服务端每轮执行 | `iims_server/executor.py:456` | 一键巡检 / 定时巡检都会跑 |
| 结果落库 | `executor.py:834` | `item_result.detail_json["slow_queries"]` |
| 历史归档 | `executor.py:1132` + `dao/slow_sql_history.py:30` | 异步线程写 `slow_sql_history` |
| 趋势对比 | `executor.py:967` + `dao/slow_sql_history.trend_for_digest` | 按 digest 与上轮比涨跌 |
| 日报渲染 | `core/report.py:1909` | 「慢 SQL TopN」区，含不可得说明与 `<details>` 折叠 |
| Web 页面 | `iims_server/web/routes_slow_sql.py:42` | `/projects/{id}/slow-sql`，7d / 30d / all + 实例筛选 |
| 展示分档 | `core/slow_sql_thresholds.py` | 1s 黄 / 5s 红，全站唯一来源 |
| 共享装配层 | `core/slow_sql_view.py` | 日报与 Web 共用同一份分档/趋势/TopN 逻辑 |
| 桌面端 / CLI | `iims/ui/worker.py:102`、`core/db_engine.py` | 同一条链路 |

**结论**：日常巡检、报告、Web、历史、趋势均已覆盖。「增加独立专项巡检」会与上述 13 处能力重叠。

**唯一尚未打通的链路**：告警。`alert_engine.check_db_alerts`（`alert_engine.py:250`）只读
`DbCheck.prometheus_metrics`，慢 SQL 分档明确"只影响展示、不参与 verdict"，也不进告警。
这是一个可选的增量点，而非缺口。

> **【2026-11-10 校准】** 上段已过时：`slow_sql_count` 档位已于当日接入告警引擎
> （`iims_server/alert_engine.py:134` `_SLOW_SQL_METRICS = ("slow_sql_count",)`、
> `dao/alert_rules.py:77` 默认阈值黄 5 / 红 10、`web/routes_alert_pages.py:228` 有注释为证），
> 即本稿 §6 的期次 5 已完成，§9.4 相应回填。口径裁决见
> `docs/designs/2026-11-10-mysql-slow-sql-capability-assessment.md` §2.5。

---

## 2. 生产实测（2026-11-10，近 7 天，query_time >= 1000ms）

采集方式：只读查询 `__internal_schema.audit_log`，凭据取自 `.env`，无写操作。

### 2.1 基础结果

```
enable_audit_plugin = true
慢查询总数 = 171 条
```

按现有 `_DORIS_SLOW_SQL_SQL` 聚合后得到 **2 组**：

| DB | 次数 | 最慢 | 扫描行数 | `MAX(stmt)` 取到的模板 |
| --- | --- | --- | --- | --- |
| `__internal_schema` | 32 | 6174 ms | 92,067,558 | `SELECT ... FROM __internal_schema.column_statistics ORDER BY update_time ...` |
| `demo_db` | 139 | 4865 ms | 5,722,761,046 | `select @@session.transaction_read_only` |

### 2.2 业务结论（专项分析的价值）

- **32 条 `__internal_schema`**：Doris FE 自动列统计采集（`is_internal=1`），对
  `data_audit_record`（约 1100 万行）/ `log_record`（约 7100 万行）做 `xxhash_64` + `GROUP BY`，
  每天 09:07~09:14 固定 3 次。属内部维护开销，**不是业务慢 SQL**。
- **139 条 `demo_db`**：真实业务查询。最慢一条（11-04 17:19，4865 ms，
  client `203.0.113.34:58709`）为：

  ```sql
  SELECT COUNT(*) AS total FROM LOG_RECORD
  WHERE (GEN_DAY = 20261104 AND GEN_TIME >= '...' AND GEN_TIME <= '...'
    AND CONTENT LIKE '%N100796%') AND TENANT_ID = 1
  ```

  `CONTENT LIKE '%xxx%'` 无法走索引，11-09 当天扫描 **57.09 亿行**。
- **突增**：11-09 业务侧慢查询 129 次（日常 1~4 次）。现有 TopN 汇总**看不出这个突增**，
  因为只看窗口内累计计数，没有时间分布维度。

---

## 3. P0 缺陷：`sql_digest` 全空导致聚合失效

### 3.1 实测证据

```
总行数                    = 171
sql_digest 为空           = 171   (100%)
sql_hash 为空             = 0     (100% 有值)
不同 sql_hash 数          = 170
不同 stmt 数              = 170
```

两个分组的 `sql_digest` 均为空字符串 `''`。这意味着现有 SQL 的
`GROUP BY sql_digest, db` 在这套环境上**退化为 `GROUP BY db`**：171 条慢查询被压成 2 行。

### 3.2 由此产生的三个错误

1. **模板与耗时错配**：`MAX(stmt)` 与 `MAX(query_time)` 是两个独立聚合，不保证来自同一行。
   实测 `demo_db` 组展示的 `select @@session.transaction_read_only`（连接池校验语句，
   本身应 <1ms）却是配着 4865 ms 一起出现的。运维按这个模板去优化会找错对象。
2. **执行次数失真**：139 次被算作同一个"SQL 模板"的执行次数，实际是 138 条不同 SQL。
3. **Top N 被内部噪声挤占**：32 条内部统计采集占据名额，真正需要优化的业务查询排名靠后。

### 3.3 修复方案（供选择）

| 方案 | 做法 | 优点 | 代价 |
| --- | --- | --- | --- |
| **A. 本地归一化兜底（推荐）** | `sql_digest` 为空时，在 Python 侧对 `stmt` 做轻量归一化（去字面量/数字/字符串、压缩空白）作为分组键 | 保留"模板"语义，与 MySQL 侧口径一致；`slow_sql_history` / 趋势链路无需改 | 需在 `core` 加一个纯函数 + 单测；归一化规则要覆盖参数化差异 |
| B. 改用 `sql_hash` | `GROUP BY COALESCE(NULLIF(sql_digest,''), sql_hash), db` | 一列 SQL 搞定 | `sql_hash` 是含字面量的原文哈希，170/171 几乎一对一，**退化为逐条列出**；Top 10 会全是内部统计采集 |
| C. 混合 | A 的归一化键 + 保留 `sql_hash` 作趋势锚点 | 模板聚合与稳定趋势兼得 | 改动最大 |

**无论选哪个，都必须同时做两件事**：

- 用 `is_internal = 0` 过滤（或单独分组标注）内部统计采集，别让它占业务 Top N；
- 模板改为「与 `max_query_time` **同一行**的 `stmt`」，可用窗口函数
  （`ROW_NUMBER() OVER (PARTITION BY ... ORDER BY query_time DESC)`）或先取明细再在 Python 侧聚合，
  杜绝 `MAX(stmt)` 与耗时错配。

---

## 4. 可回灌的增量维度（均有实测填充率支撑）

现有 `SlowSqlEntry`（`core/db_models.py:117`）对 Doris 的注释里有两处**过时假设**，
本次实测证明可以补上：

| audit_log 列 | 实测填充 | 现有状态 | 建议 |
| --- | --- | --- | --- |
| `return_rows` | 162/171 | 注释称"不记录返回行数"，`rows_sent` 恒 0 | 填入 `rows_sent`，报告「扫描/返回」合并列不再单腿 |
| `AVG(query_time)` | 可算 | `avg_ms` 恒 0 | 填入 `avg_ms`；注意 TopN 排序口径是 max 还是 avg 要写清 |
| `is_internal` | 32 内部 / 139 业务 | 未使用 | 过滤噪声；或写入 `sources` 供报告标注 |
| `client_ip` | 139/171 | 未使用 | 定位来源应用（本次直接定位到 `203.0.113.34`） |
| `cpu_time_ms` | 168/171 | 未使用 | 新增资源消耗维度 |
| `peak_memory_bytes` | 170/171 | 未使用 | 新增内存峰值维度 |
| `scan_bytes` | 有列 | 仅用 `scan_rows` | 比行数更真实反映 IO 压力 |
| `query_from` / `user` | 有列 | 未使用 | 区分应用来源与帐号 |

**零迁移承载方式**：以上新增维度一律写进已有的 `SlowSqlEntry.sources: dict[str, str]`
（当前只放了 `类型` / `来源`）。这样 `asdict()`、`detail_json`、
`slow_sql_history.archive_entries()`、`slow_sql_view` 都不用改表结构，也不会破坏
桌面端（v1.0 冻结）与既有测试快照。只有确实需要进入历史表做趋势的字段，才考虑加列 + migration。

---

## 5. 两条路径对比

### 路径 A：增强现有数据库巡检（推荐）

- **改动面**：`core/db_checkers.py` 的 Doris 分支（SQL + 归一化兜底 + `is_internal` 过滤）、
  `core/db_models.py` 注释与 `sources` 填充、对应单测。可选：`report.py` 增加按天分布小图。
- **收益**：修完口径即自动惠及日报、Web 页、历史归档、趋势、分级、桌面端、CLI，零重复建设。
- **风险**：`SlowSqlEntry` 若新增字段会牵动归档、趋势、桌面端与测试快照，故**优先用 `sources`**；
  改动 `_DORIS_SLOW_SQL_SQL` 需同步 `tests/test_db_checkers.py` 的假驱动用例
  （`AGENTS.md §2.2`：测试绝不连真实库）。
- **符合项目约定**：`AGENTS.md §2.4`（精简、不堆重复实现）、§3「表为唯一权威」。

### 路径 B：独立专项巡检

- **优点**：可做重分析（按天分布、突增检测、索引建议），不撑大日报；可独立设低频调度。
- **代价**：需要新表 / 新路由 / 新权限 / 新调度项 / 新报告模板 / 新测试；
  与 `db_instance`、`slow_sql_history`、`routes_slow_sql`、趋势、分级形成**两套慢 SQL 数据源**，
  口径必然漂移（这正是 `core/slow_sql_view.py` 开头明确要避免的分叉）。
- **结论**：不建议作为首选。

### 推荐折中：A 为主，B 只保留"呈现形态"

把本次生成的专项 HTML 分析结构（概览卡片、按天分布、归因、P0~P3 建议）做成
**慢 SQL Web 页上的「导出专项报告」**，数据仍从同一条 `slow_sql_history` 取。
这样既拿到深度分析的表达力，又不引入第二套数据链路。

> 本次专项分析的生产样例与工具包已归档至 `原 docs/reference/（2026-11-23 已撤销）`：
> `slow_sql_report.html`（MySQL / TDSQL-C 生产环境样例）、`slow_sql_report_doris.html`
> （Doris 生产环境样例）、`mysql-slow-sql-analysis.zip`（分析用 Agent Skill 包，
> 含 P0-P3 诊断规则与采集脚本）。三者均为独立原型 / 样例，**未接入运行时**。

---

## 6. 分期落地清单

| 期 | 内容 | 优先级 | 是否需改表 |
| --- | --- | --- | --- |
| 1 | 修 `sql_digest` 为空时的归一化兜底 + 模板/耗时同行 + `is_internal` 过滤 | **P0，必修** | 否 |
| 2 | 补 `return_rows` / `AVG(query_time)` / `client_ip` / `cpu_time_ms` / `peak_memory_bytes` 到 `sources` | P1 | 否 |
| 3 | 按天分布 + 突增检测（如"某日次数 > 近 7 日均值的 3 倍"），写进 `metrics` 或 messages | P1 | 否 |
| 4 | 审计日志未开启时从"静默跳过"升级为显式预警（现仅 messages） | P2 | 否 |
| 5 | 慢 SQL 接入告警引擎（当前 `check_db_alerts` 只读 prometheus 指标） | P2 | 视规则配置而定 |
| 6 | Web 页「导出专项报告」，复用本次 HTML 版式与 `slow_sql_history` | P3 | 否 |

> 第 3 项的突增检测需要跨轮次数据，可复用 `slow_sql_history` 而非新建采集，
> 与 v1.1 趋势能力同源。

---

## 7. 约束与风险

1. **测试边界**：`AGENTS.md §2.2` —— 测试与冒烟绝不连真实数据库。修复必须配套假驱动用例
   （构造 `sql_digest=''` 的假行验证兜底路径），不能拿生产库当回归环境。
2. **不 import Qt**：归一化纯函数放 `core`，只用标准库。
3. **不改变 verdict**：慢 SQL 分档只影响展示（`slow_sql_thresholds.py` 口径），
   过滤 `is_internal` 不应把实例判成 fail。
4. **版本与配置**：阈值 1.0s / 回看 7 天 / Top 10 仍以 `core/config.py` 为唯一来源，
   不要在采集函数里另写常量。
5. **凭据**：审计日志查询只读；凭据继续从 `.env` 读取，不进日志、不进报告、不进 argv。
6. **桌面端已冻结**：改动需保证 `SlowSqlEntry` 的既有字段位置顺序不变
   （`db_models.py:167` 明确 `prometheus_metrics` 放在最后是有意的）。

---

## 8. 验收建议

- 用假数据构造三类场景：`sql_digest` 正常、`sql_digest` 全空、审计日志关闭，
  断言日报模板与 `max_ms` 来自同一行、内部统计采集不占 Top N。
- 在预发或下一次生产巡检后，对比专项分析结果与日报「慢 SQL TopN」：
  业务侧应能看到 `LOG_RECORD` 的 `LIKE` 查询及其真实耗时，而非
  `select @@session.transaction_read_only`。
- 检查 `slow_sql_history` 归档数量与轮次明细一致，趋势列不因分组键变化而全部变成"首次出现"
  （`slow_sql_view._trend_key` 已提示过截断模板查不到趋势的坑，改键时要一并核对）。

---

## 附：本次评估使用的核心只读查询

```sql
-- 现有实现（问题复现）
SELECT sql_digest, db, MAX(stmt), COUNT(*), MAX(query_time), SUM(scan_rows), MIN(time), MAX(time)
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF', 'OK')
  AND query_time >= 1000 AND time >= '<7天前>'
GROUP BY sql_digest, db ORDER BY MAX(query_time) DESC LIMIT 10;

-- 列填充率验证
SELECT COUNT(*),
       SUM(CASE WHEN sql_digest IS NULL OR sql_digest = '' THEN 1 ELSE 0 END),
       SUM(CASE WHEN sql_hash   IS NULL OR sql_hash   = '' THEN 1 ELSE 0 END),
       COUNT(DISTINCT sql_hash), COUNT(DISTINCT stmt),
       SUM(CASE WHEN is_internal = 1 THEN 1 ELSE 0 END),
       SUM(CASE WHEN return_rows > 0 THEN 1 ELSE 0 END)
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF','OK') AND query_time >= 1000 AND time >= '<7天前>';

-- 按天分布（突增检测所需）
SELECT DATE(time), db, COUNT(*), MAX(query_time), AVG(query_time), SUM(scan_rows)
FROM __internal_schema.audit_log
WHERE is_query = 1 AND state IN ('EOF','OK') AND query_time >= 1000 AND time >= '<7天前>'
GROUP BY DATE(time), db ORDER BY DATE(time) DESC;
```

---

## 9. 实施记录（2026-11-10）

### 9.1 已实现范围

本期落地第 1 期（P0 口径修复）与第 2 期（P1 维度补充），**全部集中在采集层，零表结构迁移**：

| 文件 | 改动 |
| --- | --- |
| `iims/core/db_checkers.py` | `_DORIS_SLOW_SQL_SQL` 重写；`_DORIS_AUDIT_COLUMNS` 扩展为 14 列并保留 8 列最小集合；`_doris_slow_sql_entry` 填充 `avg_ms` / `rows_sent` 与 `sources` 增强维度；相关 docstring 更新 |
| `iims/core/db_models.py` | 修正 `SlowSqlEntry` 里「Doris 不记录返回行数 / avg_ms 恒 0」两处过时注释 |
| `tests/test_db_checkers.py` | `_doris_audit_row` 支持可选增强列；新增 5 个假驱动用例 |

三处 P0 修复的具体实现：

1. 分组键 `COALESCE(NULLIF(sql_digest, ''), sql_hash)` —— 实测生产 `sql_digest` 全空时不再退化成按 DB 分组；
2. `MAX_BY(stmt, query_time)` —— 模板取自组内最慢那一行，`MAX(stmt)` 与耗时错配问题消失；
3. `WHERE ... AND is_internal = 0` —— 排除 Doris FE 内部列统计采集。

新增维度：`AVG(query_time)` → `avg_ms`、`SUM(return_rows)` → `rows_sent`、
`MAX(client_ip)` / `SUM(cpu_time_ms)` / `MAX(peak_memory_bytes)` / `SUM(scan_bytes)` → `sources`。
末尾 6 列对只返回前 8 列的老版本审计表 / 假驱动按「不可得」降级，**不拿 0 冒充真实值**。

> SQL 特性（`MAX_BY`、窗口无关、`COALESCE(NULLIF(...))`、`is_internal` 过滤）
> 已在生产库逐条只读探测通过后才写入代码。

### 9.2 验证结果

- `tests/test_db_checkers.py`：**117 passed**（含 5 个新增用例）。
- `test_report.py` + `test_report_slow_sql.py` + `test_server_slow_sql_history.py` + `test_server_package.py`：**91 passed, 1 skipped**。
- 全量套件（排除需 PySide6 的 `test_ui.py`、`-m "not browser"`）：**2813 passed, 1 skipped, 47 deselected, 2 failed**。
  两个失败均与本次改动无关：`test_doctor_all_green` 因本机 Python 3.13（服务端目标 3.11）；
  `test_executor_wires_notification_after_a_failed_run` 单独重跑即通过，属全量并发下的线程时序抖动。
- 生产库只读核对（新 SQL + 本地 `_doris_slow_sql_entry` 解析）：返回 10 行 × 14 列，
  Top 10 **全部是真实业务慢查询**，无 `select @@session.transaction_read_only` 错配、
  无 `__internal_schema` 内部噪声；`avg_ms` / `rows_sent` / `client_ip` 均 10/10 填充，
  第 1 条为 4865ms 的 `LOG_RECORD ... CONTENT LIKE '%N100796%'`，并带 CPU 225ms /
  内存峰值 8.5MB / 扫描字节 542.4MB。

### 9.3 已知限制（本次不处理）

digest 缺失退到 `sql_hash` 后，分组粒度是「SQL 原文」而非模板：
`count` 多为 1，且模板含字面量会让 `slow_sql_history` 的趋势键随参数漂移，
表现为趋势列经常显示「首次出现」。这是「拿不到模板就不冒充模板」的取舍——
**准确性优先于趋势连续性**。彻底解决需在归档侧引入稳定 digest 列（改
`SlowSqlEntry` schema 与 `dao/slow_sql_history.archive_entries`），属独立改动，
不塞进采集层修复（AGENTS.md §2.4）。

### 9.4 尚未实现（后续期次）

| 期次 | 内容 | 原因 |
| --- | --- | --- |
| 3 | 按天分布 + 突增检测 | 需额外审计表扫描，且会引入新阈值数字（AGENTS.md §4.4 要求登记唯一来源） |
| 4 | 审计日志关闭升级为显式预警 | 优先级低，现已有 messages 提示 |
| 6 | Web「导出专项报告」视图 | 呈现层改动，数据可复用 `slow_sql_history` |

> **期次 5（慢 SQL 接入告警引擎）已回填：已于 2026-11-10 落地**——`slow_sql_count`
> 条数档位接入告警引擎（`alert_engine.py:134`、`alert_rules.py:77` 默认黄 5 / 红 10），
> 本文 §1 的过时表述见该节【2026-11-10 校准】块。
