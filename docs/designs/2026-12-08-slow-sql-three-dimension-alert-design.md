# 慢 SQL 三维告警与聚合通知设计（方案 C）

> 日期：2026-12-08
> 触发：用户讨论「慢 SQL 判断是否按查询耗时 > 3s 通知」，选定**方案 C**——
> 规模 / 严重度 / 趋势三维并存，聚合为一次通知。
> 基线：`develop` @`0d5aee2d`（工作树干净）
> 关联：`2026-09-11-database-metrics-monitoring-design.md`（§6/§7 口径与阈值）、
> `2026-11-10-mysql-slow-sql-capability-assessment.md`（§2.1 G1 / §2.3 G3）、
> `2026-11-19-llm-aiops-gateway-design.md`（告警详情 AI 诊断消费快照）

---

## 0. 结论先行

在不改采集层、不加迁移、不动 verdict 的前提下，把慢 SQL 告警从单一 `slow_sql_count`
扩展为三个独立指标；三个指标各自按 `alert_rules` 判定与抑制，但**同一实例的一轮命中
合并为一封邮件**（企微本就按轮次聚合，无需改）。新增两个指标的默认阈值按既有先例
**派生**，避免同一数字多处落地；唯一新增字面量是突增档位的 1 / 3，按 AGENTS §4 挂号。

## 1. 为什么不是「耗时 > 3s」

1. **维度错位**：`slow_sql_count` 是规模指标（本轮 TopN 明细条数），耗时是严重度指标。
   大量 1–2s 慢查询堆积是连接池耗尽的前兆，3s 阈值会漏报。
2. **数字错配**：现有展示分档是 1s 黄 / 5s 红（`core/slow_sql_thresholds.py`），3s 落在黄档
   中间，既非边界也非采集门槛，会出现「报告标黄、却发告警」的质疑。
3. **口径陷阱**：MySQL `max_ms` 来自 `MAX_TIMER_WAIT`，是**实例启动以来累计窗口**内的
   最慢一次（`db_checkers._SLOW_SQL_TOP_SQL` 注释钉死）；Doris 是按天窗口的最慢一次。
   按累计峰值判 3s，一条历史尖峰会长期挂红。3s 作为告警阈值还会与 5s 红档语义冲突。
4. **通知链复刻**：Flink 设计 §6.2 的约定——同一现象不得两条通知链。三维必须分工明确：
   规模 / 严重度 / 趋势，且合并发送。

## 2. 四指标定义

> 2026-12-08 追加第四维**速率**（§3.5）：1d 频率下前三者都回答不了「条数没涨、耗时没破纪录，
> 但同一条 SQL 执行次数翻十倍」这种业务量型劣化。

| metric | 含义 | 值与口径 | 默认 warning / critical | 单位 | 上限 | 项目可配 |
| --- | --- | --- | --- | --- | --- | --- |
| `slow_sql_count` | 规模（已有） | 本轮 TopN 明细条数，受 `DB_SLOW_SQL_TOP_N=10` 约束 | 5 / 10 | 条 | 100 | 是 |
| `slow_sql_max_ms` | 严重度（新增） | **按库类型分叉**：MySQL 取「本轮新增峰值」（与上一轮同 digest 比较，仅在本轮刷新峰值时产出）；Doris 取本轮窗口峰值 | 1000 / 5000（**派生**） | 毫秒 | 3600000（1h） | 是 |
| `slow_sql_spike_digests` | 趋势（新增） | 本轮 `slow_sql_view._trend_of` 判 `spike=True` 的 digest 条数 | 1 / 3（新增字面量） | 条 | 100 | 是 |
| `slow_sql_exec_per_hour` | 速率（2026-12-08 追加） | 本轮窗口内 TopN 内 `window_count` 之和 ÷ 窗口小时数（**按小时归一**，1h / 1d 共用阈值） | 60 / 600（**新增字面量**） | 次/小时 | 3600000 | 是 |

**阈值单源**：

- `slow_sql_max_ms` 的默认值从 `core/slow_sql_thresholds.SLOW_SQL_WATCH_MS` /
  `SLOW_SQL_SEVERE_MS` **派生**登记到 `dao/alert_rules.DEFAULT_THRESHOLDS`，照 Flink / K8s
  的先例（两处刻意同值、字面量只写一份）。改展示红档时告警红线必须跟着变，两侧等值守卫。
- `slow_sql_spike_digests` 的 1 / 3 是**告警判定的新字面量**，唯一来源是
  `dao/alert_rules.DEFAULT_THRESHOLDS`，并在 `metric-invariants.md` §4 第 4 条挂号。
  它与 `core/config.py` 的 `DB_SLOW_SQL_SPIKE_RATIO`（3.0）/ `DB_SLOW_SQL_SPIKE_MIN_DELTA`（5）
  **不是同一类数字**：后者决定「某条 digest 算不算突增」，前者决定「几条突增值得通知」，
  两者不得互相推导，也不得混用。
- `slow_sql_exec_per_hour` 的 60 / 600 同为告警判定字面量（依据见 §附录 A）。
- `slow_sql_count` 维持原默认值与上限，语义不变（critical=10 意为明细打满，非真实总数）。

## 3. 关键口径决策

### 3.1 严重度：MySQL 用「本轮新增峰值」，Doris 用窗口值

不碰采集层，不引入新字段——那需要改 `performance_schema` 查询与 `SlowSqlEntry` 形状，
违反既有「采集层单源」与最小改动原则。改为**在告警侧补偿口径差异**（2026-12-08 路径 A）：

- **MySQL**：`MAX_TIMER_WAIT` 是实例启动（或上次 truncate）以来的**累计值、只增不减**，
  直接判阈值会让一条历史尖峰长期挂红。与上一轮同 digest 的 `max_ms`（`slow_sql_history`）
  比较，只有三种结果：
  - 严格变大 → 该峰值必产生于上一轮采集之后，`cur` 就是本轮窗口内的最慢值（**精确**）；
  - 持平 → 本轮最慢 ≤ 历史峰值，**不产出该指标**（消除长期挂红）；
  - 变小 → 实例重启 / digest 表被 truncate，基线失效，按「无基线」放行。
- **Doris**：`MAX(query_time)` 自带 `time >= 窗口起点`，本来就是**真窗口值**，原样产出。
  对它套「变大才报」会吞掉「本轮依然很慢但未刷新上轮峰值」的真实劣化，因此**不套**。
- 两者**不横比**；无上轮记录（首轮 / 新 digest / 上轮不在 TopN / 历史过保留期）按无基线
  放行，这是本策略唯一的假阳性来源，通知正文必须注明「无上轮基线」。
- 实施点：`alert_engine._mysql_new_peak_ms` / `_slow_sql_metric_values`（按 `instance.kind`
  分叉）；不涉及采集层、不加迁移。等值边界与分叉行为由
  `tests/test_slow_sql_three_dimension_alerts.py::TestMysqlNewPeakSemantics` 钉住。

### 3.2 趋势：复用展示层判定，不重算

突增判定的唯一实现保持在 `core/slow_sql_view._trend_of`（R=3.0 且 Δ≥5）。告警侧**只统计
命中条数**，不重写倍数与增量逻辑。`trend_map` 通过 `dao/slow_sql_history.trend_for_digest`
逐条取（TopN ≤ 10，N+1 次本地 SQLite 查询可接受；不新增 DAO 批量接口）。无历史 /
上轮不可得 → `spike=False` → 该指标不产出，遵循「拿不到的指标不冒充」（AGENTS §4 第 2 条）。

### 3.3 通知聚合

- **邮件**：同一实例同一轮的三个慢 SQL trigger 合并为**一封**。主题级别取三者最高
  （有 critical 即 critical），正文按 规模 → 严重度 → 趋势 顺序列出「指标 / 当前值 / 阈值 /
  口径说明」。
- **企微**：现有 `build_alert_markdown` 已按项目/轮次聚合成一条消息，本方案不改其
  结构与排序，三条慢 SQL 明细自然落在同一条里。
- **抑制**：仍按 `scope+ip+metric+level`，三维各自独立开窗口。被抑制的 trigger 不进聚合邮件。
- **计数语义**：`result["triggered"]` / `notified` 仍按 trigger 累计（一封邮件覆盖三个
  trigger 时三者都记 notified），`checked` 不变；不新增返回字段，避免破坏调用方契约。

### 3.4 快照去重（修正既有行为）

现有 `check_db_alerts` 给 `slow_sql_values` 里每个指标都带上同一组 `snapshot_entries`。
三维扩展后会写出三份重复明细快照。约定：**快照只在 `slow_sql_count` trigger 上写**，
`slow_sql_max_ms` / `slow_sql_spike_digests` / `slow_sql_exec_per_hour` 的
`snapshot_entries` 恒为空。告警详情的 AI 诊断输入（`slow_sql_diagnostics`）只读
`slow_sql_count` 那条记录，行为不变。

### 3.5 速率：窗口计数必须来自采集窗口，不能来自分析窗口

指标定义：`slow_sql_exec_per_hour = Σ 本轮窗口内执行次数 ÷ 窗口小时数`。

**分母**：窗口 = 「上一轮巡检开始时间 → 本轮巡检开始时间」，唯一来源是
`dao/inspection_runs.previous_started_at`（按 `id` 倒序取上一轮，不按时间比较，避免同秒并列）。
采集侧与告警侧共用这一个函数，杜绝「采集一套窗口、告警另一套」。
窗口 < 0.25 小时（手动补跑 / 重试）按**不可得**处理——分母太小会把噪声放大成告警。

**分子按库类型两条路径**（语义相同、来源不同）：

| 库类型 | 分子来源 | 原因 |
| --- | --- | --- |
| Doris | 采集侧 `SlowSqlEntry.window_count` = `SUM(CASE WHEN time >= since THEN 1 ELSE 0 END)` | 分析窗口的 `COUNT(*)` 带 today/7d/30d 起点，**分母随页面设置变化**——用它等于让一个展示选项改写告警口径，不可接受。采集层为此新增只读的一列（同一查询、同一过滤条件，不额外发 SQL） |
| MySQL | `slow_sql_history` 上一轮 `count` 与本轮 `COUNT_STAR` 差分 | summary 表只有累计值，差分即窗口增量；计数回落（重启 / truncate）或无上轮记录的 digest **跳过不参与求和**，宁可少算也不拿累计值冒充窗口值 |

**边界**：只统计 TopN 内的 digest（受 `DB_SLOW_SQL_TOP_N` 约束），因此指标语义是
「受跟踪慢 SQL 的速率」，不是全库慢查询总数——邮件口径说明必须写清这一点。
一个 digest 都算不出来（`found=False`）时整档不产出，不写 0。

## 4. 改动清单

| 文件 | 改动 |
| --- | --- |
| `iims_server/alert_engine.py` | 扩展 `_SLOW_SQL_METRICS` 与 `_slow_sql_metric_values`（新增三指标，接 trend_map）；新增 `_mysql_new_peak_ms`（按库类型分叉的严重度口径，路径 A）；新增 `_slow_sql_exec_per_hour`（速率，按库类型取窗口计数）；`_format_alert_value` 补毫秒/条/次每小时文案；`snapshots` 只挂 `slow_sql_count`；`process_alerts_for_run` 内把慢 SQL trigger 分组，走聚合邮件 |
| `iims_server/core/db_checkers.py` | Doris 慢 SQL 聚合 SQL 拆为「列元组 + builder」，按需在**末尾**追加 `window_exec_count` 列（占位符 `since`）；`check_db_instance` / `_check_doris` / `_collect_doris_slow_queries` 增 `slow_sql_since` |
| `iims_server/core/db_models.py` | `SlowSqlEntry` 增 `window_count`（None = 不可得，绝不写 0） |
| `iims_server/core/db_engine.py` | `run_db_inspection` 增 `slow_sql_since`，与 `slow_sql_window` 一起经 `functools.partial` 绑定，不扩散到 `run_concurrent_inspection` 契约 |
| `iims_server/dao/inspection_runs.py` | 新增 `previous_started_at` / `window_hours_for_run`（窗口的单一来源，采集与告警共用） |
| `iims_server/executor.py` | worker 取上一轮开始时间传给 `_run_core` → `run_db_inspection` |
| `iims_server/dao/alert_rules.py` | `DEFAULT_THRESHOLDS` 派生登记三指标；`METRIC_LABELS` 补中文名（含口径）；`METRIC_MAX_THRESHOLDS` 补上限 |
| `iims_server/email_notify.py` | 新增 `send_slow_sql_grouped_email`（复用 `load_smtp_config` / `_send_via_smtp` / `ALERT_LEVEL_STYLES`，异常收敛为 outcome）与对应 HTML builder |
| `iims_server/web/routes_alert_pages.py` | `_RULE_METRICS` 扩为 8 指标；保存端点新增 6 个可选表单字段（缺省回落默认、不报错，兼容旧表单） |
| `docs/dev/agent-notes/metric-invariants.md` | §4 第 4 条挂号三指标的来源与边界，更新突增「只写展示」的旧表述为「判定单源、告警只计数」 |
| `docs/designs/2026-09-11-...md` | §6.1 补四维指标行 |
| `tests/` | 新增 `test_slow_sql_three_dimension_alerts.py`（边界 / 聚合 / 抑制 / 兼容 / 快照去重 / 速率）；`test_db_checkers.py` 补 Doris 窗口计数列用例 |

**不涉及**：数据库迁移、配置包（bundle）边界、verdict。

## 5. 兼容与降级

1. **旧规则页表单**：新增的 4 个字段设为可选；缺失时保留默认阈值、不写规则行、不报错。
   现有 10 字段表单提交行为逐字不变。
2. **阈值缺档**：新指标走 `get_threshold_or_none`，项目未覆盖且默认未登记时整档跳过；
   绝不吃 `get_threshold` 的 80.0 兜底。
3. **无趋势数据**：`slow_sql_spike_digests` 不产出；邮件正文注明「突增：无历史可比」，
   而不是显示 0。
4. **SMTP / 企微失败**：只更新通知字段，不影响告警落库与 verdict（既有约定）。
5. **邮件发送异常**：`send_slow_sql_grouped_email` 返回 outcome，不向上抛。
6. **速率档降级**：首轮、窗口 < 0.25h、一个 digest 都算不出 → 该档不产出（不写 0），
   其余三维照常判定；`previous_started_at` 抛异常只记日志、不中断告警流程。

## 6. 测试边界（必须覆盖）

- 阈值等值：新增两指标的 warning / critical 边界含等号；`slow_sql_max_ms` 与
  `SLOW_SQL_SEVERE_MS` 的等值守卫。
- 三维独立：`count` 达标但耗时未达标只出一条；耗时达标但无突增只出两条；三者全中出三条。
- 聚合：三维同时命中时 SMTP 发送**一次**；企微仍一条；`result` 计数按 trigger。
- 抑制：单指标被抑制不影响其余两指标的聚合与通知；快照只写一条。
- 兼容：旧 10 字段表单提交成功且不覆盖新指标；新表单可保存。
- 口径：Doris / MySQL 的 `max_ms` 文案各自标注，不出现把累计值说成「本轮最慢」的措辞。
- 新增峰值语义（路径 A）：上轮同值 → 不报；上轮更低 → 报；上轮更高（重启/truncate）→ 报；
  无基线 → 报；**Doris 同值仍报**（窗口值不套该过滤）。
- 速率（§3.5）：1h 与 1d 窗口归一到同一阈值；MySQL 计数回落 / 无上轮 → 跳过；Doris 只用
  `window_count`（分析窗口 `count` 再大也不参与）；窗口过短 / 全不可得 → 整档不产出。

## 7. 风险与开放项

- **MySQL 假阳性**：无上轮基线时（首轮、新 digest、上轮不在 TopN、历史过 30 天保留期）
  按放行处理，可能多报一次；这是「宁可多报也不吞首现尖峰」的刻意取舍。
- **速率是 TopN 口径**：只覆盖受跟踪的前 10 条 digest，长尾慢 SQL 不计入；若后续要全库速率，
  需给 MySQL 加一条 `SUM(COUNT_STAR)` 的全表聚合（另一议题）。
- **1d 项目的 `slow_sql_count` 阈值**：默认 5 / 10 按「单轮 TopN」设计，24 小时窗口更容易
  打满。**属配置项而非代码**：daily 项目建议把 warning 调到 10、critical 调到 15–20。

## 附录 A：速率阈值测算（2026-12-08）

**定义**：`slow_sql_exec_per_hour` = 本轮 TopN 内执行次数之和 ÷ 窗口小时数。按小时归一，
因此 1h 与 1d 两种巡检频率共用同一套阈值（1h 窗口直接是次数，1d 窗口是次数 ÷ 24）。

| 档位 | 次/小时 | 1h 窗口表现 | 1d 窗口表现 | 判据含义 |
| --- | --- | --- | --- | --- |
| warning | 60 | 每小时 60 次 | 每天 1440 次 | 平均每分钟 1 次慢查询，开始持续占用连接 |
| critical | 600 | 每小时 600 次 | 每天 14400 次 | 平均每分钟 10 次，容量风险明确 |

**推导依据**：慢 SQL 阈值取实例 `long_query_time`（默认 1s）。1 次/分是「偶发转持续」的
经验分界；10 次/分在 1s 以上的单条语句上，已足以在高峰期耗尽连接池。上限按
`METRIC_MAX_THRESHOLDS = 3600000`（1000 次/秒的理论天花板）登记，避免默认 100 卡死合理档位。

**本地样本校验**（`.devdata` 的 `slow_sql_history`，92 行 / 6 轮 / 3 实例）：

| 观测项 | 数值 |
| --- | --- |
| Doris 每轮 TopN 执行次数合计 | 45 – 164 次 |
| 单条 digest 每轮次数分布 | p50 = 1，p90 = 10，max = 69 |
| 折算速率（7 天分析窗口） | 约 0.98 次/小时 → 远低于 warning 60，不会误报 |
| MySQL 样本 | 仅 1 轮 4 条（count 2 / 77 / 95 / 130，**累计值**），无法算增量 |

这是低流量测试环境，只能证明「不误报」，不能当生产锚点。

**上线后校准**（跑满 1–2 周）：

```sql
-- 相邻两轮求差 → 除以小时差 → 得到每轮速率，取 p50 / p90 作为档位锚点
SELECT h.instance_id, h.collected_at, SUM(h.count) AS exec_total
FROM slow_sql_history h JOIN db_instance i ON i.id = h.instance_id
WHERE i.kind = 'mysql' ORDER BY h.instance_id, h.collected_at;
```

定档原则：warning 取 **p90**（约 10% 的轮次触发），critical 取 **p99 或 3×p90**。
- **规则页宽度**：指标从 5 行扩到 7 行，模板若使用固定列宽需复核；不改 CSS 契约。
- **G1 逐实例阈值**：仍未立项，本方案不引入该能力；三维阈值均为项目级，与既有
  `alert_rules` 一致。
