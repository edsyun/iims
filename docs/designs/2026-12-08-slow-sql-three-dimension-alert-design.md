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

## 2. 三指标定义

| metric | 含义 | 值与口径 | 默认 warning / critical | 单位 | 上限 | 项目可配 |
| --- | --- | --- | --- | --- | --- | --- |
| `slow_sql_count` | 规模（已有） | 本轮 TopN 明细条数，受 `DB_SLOW_SQL_TOP_N=10` 约束 | 5 / 10 | 条 | 100 | 是 |
| `slow_sql_max_ms` | 严重度（新增） | 本轮 TopN 中 `max(entries.max_ms)`；MySQL 为累计峰值，Doris 为窗口峰值 | 1000 / 5000（**派生**） | 毫秒 | 3600000（1h） | 是 |
| `slow_sql_spike_digests` | 趋势（新增） | 本轮 `slow_sql_view._trend_of` 判 `spike=True` 的 digest 条数 | 1 / 3（新增字面量） | 条 | 100 | 是 |

**阈值单源**：

- `slow_sql_max_ms` 的默认值从 `core/slow_sql_thresholds.SLOW_SQL_WATCH_MS` /
  `SLOW_SQL_SEVERE_MS` **派生**登记到 `dao/alert_rules.DEFAULT_THRESHOLDS`，照 Flink / K8s
  的先例（两处刻意同值、字面量只写一份）。改展示红档时告警红线必须跟着变，两侧等值守卫。
- `slow_sql_spike_digests` 的 1 / 3 是**告警判定的新字面量**，唯一来源是
  `dao/alert_rules.DEFAULT_THRESHOLDS`，并在 `metric-invariants.md` §4 第 4 条挂号。
  它与 `core/config.py` 的 `DB_SLOW_SQL_SPIKE_RATIO`（3.0）/ `DB_SLOW_SQL_SPIKE_MIN_DELTA`（5）
  **不是同一类数字**：后者决定「某条 digest 算不算突增」，前者决定「几条突增值得通知」，
  两者不得互相推导，也不得混用。
- `slow_sql_count` 维持原默认值与上限，语义不变（critical=10 意为明细打满，非真实总数）。

## 3. 关键口径决策

### 3.1 严重度：沿用采集口径，显式标注差异

不碰采集层，不引入「本轮窗口内最慢」的新字段——那需要改 `performance_schema` 查询与
`SlowSqlEntry` 形状，违反既有「采集层单源」与最小改动原则。已知局限写进文案与本报告：

- MySQL：`max_ms` = 实例启动以来累计最慢一次，窗口只淘汰 `LAST_SEEN` 过期的 digest；
- Doris：`max_ms` = 按天窗口内最慢一次；
- 两者**不横比**；历史尖峰导致的长期挂红由 12h 抑制窗口控噪，通知正文必须写清口径，
  不得暗示是「本轮最慢」。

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
`slow_sql_max_ms` / `slow_sql_spike_digests` 的 `snapshot_entries` 恒为空。告警详情的
AI 诊断输入（`slow_sql_diagnostics`）只读 `slow_sql_count` 那条记录，行为不变。

## 4. 改动清单

| 文件 | 改动 |
| --- | --- |
| `iims_server/alert_engine.py` | 扩展 `_SLOW_SQL_METRICS` 与 `_slow_sql_metric_values`（新增两指标，接 trend_map）；`_format_alert_value` 补毫秒/条文案；`snapshots` 只挂 `slow_sql_count`；`process_alerts_for_run` 内把慢 SQL trigger 分组，走聚合邮件 |
| `iims_server/dao/alert_rules.py` | `DEFAULT_THRESHOLDS` 派生登记两指标；`METRIC_LABELS` 补中文名（含口径）；`METRIC_MAX_THRESHOLDS` 补上限 |
| `iims_server/email_notify.py` | 新增 `send_slow_sql_grouped_email`（复用 `load_smtp_config` / `_send_via_smtp` / `ALERT_LEVEL_STYLES`，异常收敛为 outcome）与对应 HTML builder |
| `iims_server/web/routes_alert_pages.py` | `_RULE_METRICS` 扩为 7 指标；保存端点新增 4 个可选表单字段（缺省回落默认、不报错，兼容旧表单） |
| `docs/dev/agent-notes/metric-invariants.md` | §4 第 4 条挂号两指标的来源与边界，更新突增「只写展示」的旧表述为「判定单源、告警只计数」 |
| `docs/designs/2026-09-11-...md` | §6.1 补三维指标行 |
| `tests/` | 新增 `test_slow_sql_three_dimension_alerts.py`（边界 / 聚合 / 抑制 / 兼容 / 快照去重） |

**不涉及**：数据库迁移、配置包（bundle）边界、`SlowSqlEntry` 形状、采集层 SQL、verdict。

## 5. 兼容与降级

1. **旧规则页表单**：新增的 4 个字段设为可选；缺失时保留默认阈值、不写规则行、不报错。
   现有 10 字段表单提交行为逐字不变。
2. **阈值缺档**：新指标走 `get_threshold_or_none`，项目未覆盖且默认未登记时整档跳过；
   绝不吃 `get_threshold` 的 80.0 兜底。
3. **无趋势数据**：`slow_sql_spike_digests` 不产出；邮件正文注明「突增：无历史可比」，
   而不是显示 0。
4. **SMTP / 企微失败**：只更新通知字段，不影响告警落库与 verdict（既有约定）。
5. **邮件发送异常**：`send_slow_sql_grouped_email` 返回 outcome，不向上抛。

## 6. 测试边界（必须覆盖）

- 阈值等值：新增两指标的 warning / critical 边界含等号；`slow_sql_max_ms` 与
  `SLOW_SQL_SEVERE_MS` 的等值守卫。
- 三维独立：`count` 达标但耗时未达标只出一条；耗时达标但无突增只出两条；三者全中出三条。
- 聚合：三维同时命中时 SMTP 发送**一次**；企微仍一条；`result` 计数按 trigger。
- 抑制：单指标被抑制不影响其余两指标的聚合与通知；快照只写一条。
- 兼容：旧 10 字段表单提交成功且不覆盖新指标；新表单可保存。
- 口径：Doris / MySQL 的 `max_ms` 文案各自标注，不出现「本轮最慢」措辞。

## 7. 风险与开放项

- **已知局限**：MySQL 累计峰值会让一条历史尖峰长期触发严重度告警，靠抑制窗口控噪。
  若后续确需「本轮窗口内最慢」，属采集层改造，另立议题（不改本方案的口径）。
- **规则页宽度**：指标从 5 行扩到 7 行，模板若使用固定列宽需复核；不改 CSS 契约。
- **G1 逐实例阈值**：仍未立项，本方案不引入该能力；三维阈值均为项目级，与既有
  `alert_rules` 一致。
