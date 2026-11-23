# MySQL 慢 SQL 检测能力补充 IIMS 的评估与增强设计

> 日期：2026-11-10
> 触发：评估「将 MySQL 慢 SQL 检测能力补充到 IIMS」；经两路并行调研（代码侧 + 文档侧）后改写命题
> 性质：只读调研，未连任何真实数据库、未改生产
> 关联：`docs/designs/2026-11-10-doris-slow-sql-inspection-assessment.md`（Doris 同题评估）、
> `docs/designs/2026-09-27-server-slow-sql-design.md`、
> `docs/designs/2026-09-27-slow-sql-presentation-design.md`、
> `docs/designs/2026-09-11-database-metrics-monitoring-design.md`

---

## 0. 结论先行

**不需要「新增」——MySQL 慢 SQL 检测已经是 IIMS 的一等公民**，采集、落库、90 天归档、
日报 TopN、Web 两页、专项报告导出、告警档位全链路在线（证据见 §1）。因此本稿把命题改写为：

> 在既有链路上，**四个真实缺口**（§2）各自要不要补、怎么补，以及**五处文档漂移**（§6）怎么清理。

对四个缺口的建议（细节与备选见 §3）：

| # | 缺口 | 建议 | 性质 |
| --- | --- | --- | --- |
| G1 | 按实例粒度的阈值 / 窗口 / TopN 配置 | **一期不做**，维持「借用实例自身 `long_query_time` + 全局兜底」 | 待拍板（有真实需求再排期） |
| G2 | 慢日志文件 / `mysql.slow_log` 表兜底通道 | **明确不做**——两条路都违反「系统只读，绝不代改库」红线 | 设计决策（可即刻关闭） |
| G3 | MySQL 侧突增检测 | **做跨轮突增提示**，复用 `slow_sql_history` 轮次对比，Doris 的 `SPIKE_RATIO` 数字不横搬 | 增量开发（推荐排期） |
| G4 | 明细不可得时的三态文案 | 已实现，无需改动 | 确认项 |

另有一条重要的事实修正：Doris 评估稿 §1 所说「唯一尚未打通的链路：告警」**已过时**——
`slow_sql_count` 档位已于 2026-11-10 接入告警引擎（`alert_engine.py:134`，`routes_alert_pages.py:228`
有注释为证），见 §2.5。

---

## 1. 现状盘点：链路已完整（代码证据）

| 环节 | 位置 | 事实 |
| --- | --- | --- |
| 采集分派 | `iims/core/db_checkers.py` `_check_mysql` | 按实例分派，`_collect_mysql_slow_queries` 查 `performance_schema.events_statements_summary_by_digest` |
| 阈值口径 | `db_checkers.py:532` 一带 | 优先取**实例自身** `SHOW GLOBAL VARIABLES LIKE 'long_query_time'`，读不到兜底 `DB_SLOW_SQL_DEFAULT_SECONDS=1.0`（`core/config.py`） |
| TopN | `core/config.py` | `DB_SLOW_SQL_TOP_N = 10`，MySQL/Doris 通用 |
| 计数器差分 | `db_checkers._collect_mysql_slow_counter` | `Slow_queries` 5 分钟增量（`DB_METRICS_LOOKBACK_SECONDS=300`），JSONL 基线 `db_metrics_history` |
| 结果落库 | `iims_server/executor.py` `_result_row` | `item_result.detail_json["slow_queries"]`，白名单式往返（`_db_report_from_rows` 重建） |
| 历史归档 | `executor.py:351/1132` + `dao/slow_sql_history.py` | 独立线程异步归档；保留 90 天（`retention.py`，每日 02:30 清理） |
| 趋势对比 | `executor.py:967` `_build_slow_sql_trend` → `trend_for_digest` | 按 digest 与上轮比涨跌%；**不进** `metric_timeseries`（§2.5 裁决） |
| 日报渲染 | `core/report.py` 「慢 SQL TopN」区 | 分档唯一来源 `core/slow_sql_thresholds.py`（≥1s 黄 / ≥5s 红）；「明细不可得」照常渲染分区 |
| Web 页面 | `web/routes_slow_sql.py`（4 条路由，`app.py:240` 注册） | 汇总页 / JSON / 专项报告导出 / 单实例明细页 + JSON；模板 `_slow_sql_macro.html` 共用 |
| 专项报告 | `reporter/slow_sql_special.py` | 自包含 HTML，共享分档逻辑、不共享 markup |
| 告警 | `alert_engine.py:134/137/330` | `_slow_sql_metric_values` 从 `slow_queries` 条数派生 `slow_sql_count`；`dao/alert_rules.py:77` 默认黄 5 / 红 10，上限 100，支持按项目自定义（v1.1.2） |
| 展示契约 | `web/static/app.css:588-596` | `slow-<tier>` 类名是展示契约，守卫 `tests/test_server_slow_sql_api.py::TestSlowSqlCssContract` |
| 桌面端 / CLI | `iims/ui/db_models.py`、`core/db_engine.py` | 同一条链路；桌面端 v1.0 起冻结 |

**结论**：与 Doris 侧同构（Doris 走 `__internal_schema.audit_log`），13+ 处链路能力已建齐；
「另起炉灶建独立专项巡检」已被 Doris 评估稿 §5 否决（两套数据源口径必然漂移，违反 AGENTS §2.4），
本稿沿用该结论。

---

## 2. 命题改写：四个真实缺口

### 2.1 G1：按实例粒度的阈值 / 窗口 / TopN 配置

现状：三个配置量全部是 `core/config.py` 的进程级全局常量，`db_instance` 表（M0002）没有任何
慢 SQL 配置字段；阈值语义是「贴数据库自身配置」——优先读实例的 `long_query_time`，
读不到才兜底全局 1.0s。

- 备选 A（加列）：`db_instance` 增加 `slow_sql_threshold_seconds REAL NULL` 等列
  （NULL = 沿用实例自身 / 全局兜底）。改动面：`migrations.py`（只许末尾追加）、
  `dao/instances.py`、`core/db_models.py::DbInstance`、`db_checkers` 阈值解析顺序、表单与测试。
- 备选 B（维持现状）：不加列，理由是巡检口径贴近 DBA 语义（实例怎么配，巡检就按什么报），
  且当前生产没有「同一套环境里不同实例需要不同阈值」的证据。
- **建议**：一期维持 B；若运维提出「个别实例要收紧到 0.5s」之类的真实诉求，再按备选 A 排期。
  代价是 A 属于 schema 变更，需同时过配置包导出/导入边界检查（`bundle_export.py`/`bundle_import.py`，
  AGENTS §2.6）。

### 2.2 G2：慢日志文件 / `mysql.slow_log` 表兜底通道 —— 明确不做

performance_schema digest 表不可得（表满折叠、未启用、被清理）时，现有实现输出
「明细不可得（原因）」三态文案（`core/slow_sql_format.py` 唯一实现），**不设兜底通道**。
两条候选兜底路都撞红线：

1. `mysql.slow_log` 表需要 `SET GLOBAL log_output='TABLE'` + `slow_query_log=ON`——
   这是改库配置，违反「系统只读，绝不代改库」（`db_checkers.py` 采集函数注释里钉死的约定）；
2. 解析慢日志文件需要文件系统或 SSH 访问数据库主机——服务端没有这条车道
   （SSH 车道是主机监控专用，`host_collect.COLLECTION_LOCK`），引入等于为单一检测项开新通道。

**设计决策：不做。** 三态文案 + 告警不受影响的降级语义已满足「诚实降级」（AGENTS §4）。
若某环境长期拿不到 digest 数据，正确动作是 DBA 启用 performance_schema，而不是 IIMS 换数据源。

### 2.3 G3：MySQL 侧突增检测（推荐排期）

现状：突增检测**只有 Doris 有**——`_collect_doris_spike_note`（`db_checkers.py:975`）依赖
audit_log 按天分区才能算「最近一日 vs 此前日均」，数字登记在 `config.py:147-148`
（`SPIKE_RATIO=3.0` / `SPIKE_MIN_COUNT=5`，AGENTS §4.4 已挂号）。MySQL 的 digest 表是
**启动以来累计快照**，单轮内没有时间维度，不能横搬这套数字——「累计快照差值」与「按天窗口均值」
是两种口径（pitfalls.md 已明确禁止 Doris 与 MySQL 慢 SQL 数字横比）。

**推荐方案：跨轮突增提示，数据源用 `slow_sql_history`。**

- 判据（示意，数字待拍板）：本轮某 digest 的 `count` 相对上轮（或近 N 轮均值）涨幅 ≥ R 倍
  且绝对增量 ≥ M 条 → 写 `metrics["慢SQL突增"]` + messages；只影响展示，不改 verdict、
  不写 warnings（对齐 AGENTS §4.1 Doris 突增的口径）。
- 实现位置：`executor._build_slow_sql_trend` 一带已拿到 `trend_for_digest` 的轮次对比数据，
  突增判定应放**服务端装配层**（而非 core 采集层——core 单轮内拿不到上一轮数据），
  产出回填进 `slow_sql_trend` / 日报分区；`core/slow_sql_view.py` 只加纯函数判定。
- 新阈值数字 R / M 必须登记进唯一来源并挂 AGENTS §4.4（当前唯一相关来源是
  `core/slow_sql_thresholds.py` + `config.py`，不许在 executor 里散落新常量）。
- 可选联动：突增命中时写一条展示提示即可，**不建议**再开告警档位——告警已有
  `slow_sql_count`（条数）兜底，同一现象两条通知链违反 Flink 设计 §6.2 的「不许复刻」约定。

### 2.4 G4：明细不可得三态 —— 已实现，确认即可

digest 表满 / 未启用 / 被清理三态 + `Slow_queries` 计数器 >0 但明细缺失时必须写
「明细不可得（原因）」的口径已全链路落地（采集、日报、Web 共用
`slow_sql_format.slow_sql_unavailable_note` 唯一实现）。无动作。

### 2.5 告警链路的事实修正与趋势口径裁决

- **事实修正**：Doris 评估稿 §1「唯一尚未打通的链路：告警」已过时。代码事实：
  `alert_engine.py:134` `_SLOW_SQL_METRICS = ("slow_sql_count",)`、`alert_rules.py:77`
  默认阈值（黄 5 / 红 10）、`routes_alert_pages.py:228` 注明「2026-11-10 接入的慢 SQL 条数档位」。
  该评估稿 §9.4 的「期次 5 慢 SQL 接入告警引擎」**实际已完成**，其分期清单应回填实施记录
  （见 §6 文档同步）。
- **口径裁决（建议）**：AGENTS §4.5「慢 SQL 不拆时序」与 `v1.1-api-spec.md` §B9 把
  `slow_sql_count` 列为趋势指标看似矛盾，实际不冲突——「不拆时序」针对的是**明细/分档数据**
  （累计快照与瞬时指标混一条曲线是口径混合）；`slow_sql_count` 是从本轮明细条数派生的
  **float 计数口径**，与 `Slow_queries` 5 分钟差分一样属于可时序化的派生量。
  建议裁决为：**§B9 保留 `slow_sql_count`，AGENTS §4.5 补一句**
  「慢 SQL 明细/分档不拆进时序；派生 float 量（条数类）不受此限」。需按 AGENTS §8.2 走文档同步。

---

## 3. 推荐组合与排期

| 期次 | 内容 | 改动面 | 风险 |
| --- | --- | --- | --- |
| 一期 | §2.5 口径裁决 + Doris 评估稿实施记录回填 + §6 文档漂移清理 | 纯文档 | 零（✅ 已执行，见 §8） |
| 二期（推荐开发项） | MySQL 跨轮突增提示（§2.3） | `core/slow_sql_view.py` 纯函数 + `executor._build_slow_sql_trend` 装配 + 日报/Web 渲染 + 新阈值挂号 + 测试 | 低（不碰采集层与 schema）（✅ 已落地，见 §9） |
| 三期（有需求才做） | 按实例阈值配置（§2.1 备选 A） | migration + DAO + core 模型 + 配置页 + bundle 两端 | 中（schema 变更） |
| 关闭 | 慢日志兜底通道（§2.2） | — | — |

G3 不需要新表、新路由、新迁移；G1 是唯一涉及 schema 的项，刻意后置。

---

## 4. 二期（突增提示）集成改动清单（按实际落地修订，见 §9）

1. `core/slow_sql_view.py::_trend_of`：跨轮突增判定并入趋势装配（**逻辑单源**，两端 markup
   各自渲染）；判定输入是趋势表里的 `prev_count`，输出 `spike` 标志与 `prev_count`/`count` 字段。
2. 阈值常量按 **Doris spike 的挂号先例**放 `core/config.py`（而非 §4 初稿写的
   `slow_sql_thresholds.py`——那是展示分档唯一来源，突增是判定阈值不是分档）：
   `DB_SLOW_SQL_SPIKE_RATIO=3.0` / `DB_SLOW_SQL_SPIKE_MIN_DELTA=5`，AGENTS §4.4 已挂号。
3. `iims_server/dao/slow_sql_history.py::trend_for_digest`：SELECT 补 `count`，
   返回值增加 `prev_count`（executor / Web 两条调用路径自动透传，无需改 executor）。
4. 渲染：`core/report.py::_slow_sql_trend_text`（日报趋势列追加「⚠ 次数突增（上轮 X → 本轮 Y 条）」）
   与 `web/templates/_slow_sql_macro.html::trend_cell`（Web 两页同款，措辞按先例各自维护）。
5. `tests/`：`test_slow_sql_view.py`（倍数/增量边界、无 trend_map、spike 与耗时涨跌独立）、
   `test_server_slow_sql_history.py`（`prev_count` 随趋势返回）、`test_report_slow_sql.py`
   （日报文案）。
6. 文档同步：AGENTS §4.4 挂号；`2026-09-11-database-metrics-monitoring-design.md` §6.1
   补 MySQL 跨轮突增口径行；本稿 §3/§7/§9 更新。

约束复核：全程只读；单 worker 不变；不新增 kind；DAO 查询若按项目取数 `scope` 必须首位无默认；
桌面端只消费 `DbCheck`/`SlowSqlEntry` 形状，本项不改形状，冻结不受影响。

## 5. 测试红线（沿用既有约定）

- 假驱动注入：`_FakeMysqlConn` + `_connect` 注入 / monkeypatch `pymysql.connect`，
  绝不连真实库（AGENTS §2 第 2 条）；
- 会落盘的测试先重定向数据目录（conftest autouse 已覆盖，不得写死真实目录）；
- executor 级用 `monkeypatch.setattr(executor, "_run_core", ...)` 注入假引擎；
- 报告断言用 `_flat()` 折叠空白；CSS 契约测试不得改坏 `slow-<tier>` 词表；
- migrations 用例只验证末尾追加语义。

## 6. 文档漂移清理清单（一期执行，✅ = 2026-11-10 已执行，见 §8）

| # | 问题 | 处置 | 状态 |
| --- | --- | --- | --- |
| 1 | Doris 评估稿 §1「告警未打通」+ §9.4 期次 5 未回填 | 回填实施记录：期次 5 已于 2026-11-10 落地（引用 `alert_engine.py:134`、`alert_rules.py:77`）；§1 保留原判断 + 追加【2026-11-10 校准】块 | ✅ |
| 2 | `v1.1-api-spec.md` §B9 vs AGENTS §4.5 的表观矛盾 | 按 §2.5 裁决，两处各补一句边界说明（派生 float 量不受「不拆时序」限） | ✅ |
| 3 | `docs/user-guide/user-manual.md` §11.8 仍写「采集指标（14 项）」且含不存在的进程类指标 | 对齐 16 指标权威口径（`collector.COLLECTION_COMMANDS`），§11 引言与能力表同步改 | ✅ |
| 3a | 清理时新发现：`docs/dev/server-ops.md` §8.4「每台 14 行 `host_metrics`」 | 改为 16 行（行数派生自 `COLLECTION_COMMANDS`） | ✅ |
| 4 | `docs/dev/design-workbench.md` §1 写「3 个视觉稿」，实际 5 个 | 更新清单（补两个主机资源一览表视觉稿） | ✅ |
| 5 | 仓库根目录散落资产未被 docs 收编 | 已移入 `原 docs/reference/（2026-11-23 已撤销）`，并在 Doris 评估稿 §5「推荐折中」处挂归档说明；`pw_test.py` / `pw_shots/` 保持现状（一次性验收产物） | ✅ |
| 6 | 清理时新发现：4 个 HTML 衍生物仍是 14 指标旧口径——`docs/user-guide/user-manual.html`、`docs/user-guide/feature-list.html`、`docs/user-guide/IIMS-系统功能清单.html`、`docs/workbench/iims-workbench.html` | 属派生 / 发布型 HTML，整表重写量大；**待办**（建议随下次 user-guide 更新一并同步，或确认其生成方式后批量再生） | ⏳ |

## 7. 待拍板项

1. ~~G3 突增判据数字~~ **已定起步值并落地**（2026-11-10）：R=3.0 / Δ≥5 条，
   AGENTS §4.4 已挂号；评审可调，见 §9。
2. **G1 是否立项**：当前无逐实例阈值的真实诉求证据，默认不做；若拍板做，需连带确认配置包
   导出/导入是否携带该字段。
3. ~~§2.5 口径裁决是否按建议执行~~ **已拍板执行**（2026-11-10，AGENTS §4.5 与 v1.1-api-spec §B9
   已同步，见 §8）。
4. ~~根目录资产是否归档~~ **已拍板执行**（2026-11-10，三个文件移入 `原 docs/reference/（2026-11-23 已撤销）`，
   引用检查确认无外部引用，见 §8）。

---

## 8. 实施记录（一期：纯文档清理，2026-11-10）

全部改动均为文档，**零代码改动**：

| 文件 | 改动 |
| --- | --- |
| `docs/designs/2026-11-10-doris-slow-sql-inspection-assessment.md` | §1 追加【2026-11-10 校准】块（告警链路已打通，保留原判断可追溯）；§9.4 回填期次 5 已落地；§5 挂 `原 docs/reference/（2026-11-23 已撤销）` 归档说明 |
| `AGENTS.md` §4.5 | 「慢 SQL 不拆进时序」改为「慢 SQL **明细**不拆进时序；派生 float 量（条数类）不受此限」 |
| `docs/designs/v1.1-api-spec.md` §B9 | `slow_sql_count` 补派生量边界说明，两处口径矛盾消解 |
| `docs/user-guide/user-manual.md` | 能力表、§11 引言、§11.8 三处对齐 16 指标权威口径（§11.8 整表重写，标注旧指标不存在） |
| `docs/dev/server-ops.md` §8.4 | `host_metrics` 每台 14 行 → 16 行 |
| `docs/dev/design-workbench.md` §1 | 视觉稿 3 → 5 个，补两个主机资源一览表条目 |
| 仓库根目录 → `原 docs/reference/（2026-11-23 已撤销）` | `mysql-slow-sql-analysis.zip`、`slow_sql_report.html`、`slow_sql_report_doris.html` 归档（均为未跟踪新文件，`mv` 即可；全仓引用检查仅本稿提及） |

清理中新发现的遗留（已登记 §6 第 6 行，未处理）：4 个 HTML 衍生物
（`user-manual.html` / `feature-list.html` / `IIMS-系统功能清单.html` / `iims-workbench.html`）
仍是 14 指标旧口径；历史 specs / plans 中的「14 个指标」为当时事实，**不改写历史**。

§7 第 1、2 项（G3 判据数字、G1 逐实例阈值）仍待拍板，属二期输入。

---

## 9. 实施记录（二期：MySQL 跨轮突增提示，2026-11-10）

判据起步值定稿（待评审可调）：**R=3.0 倍、Δ≥5 条**——R 语义量级对齐 Doris 已挂号的
`DB_DORIS_SLOW_SQL_SPIKE_RATIO`，M 对齐其小样本过滤语义，但**不横搬**（口径不同：按天分区
vs 轮次间对比），独立挂号为 `DB_SLOW_SQL_SPIKE_RATIO` / `DB_SLOW_SQL_SPIKE_MIN_DELTA`。

| 文件 | 改动 |
| --- | --- |
| `iims/core/config.py` | 新增 `DB_SLOW_SQL_SPIKE_RATIO=3.0` / `DB_SLOW_SQL_SPIKE_MIN_DELTA=5`（紧跟 Doris spike 常量，注释注明口径差异） |
| `iims/core/slow_sql_view.py` | `_trend_of` 并入跨轮突增判定（纯函数）：`prev_count>0` 且 `count ≥ R×prev` 且 `Δ ≥ M` 才置 `spike`；趋势字典新增 `prev_count` / `count` / `spike` 三个字段（无趋势 / 上轮不可得时为安全空值，形状恒齐全） |
| `iims_server/dao/slow_sql_history.py` | `trend_for_digest` SELECT 补 `"count"`（引号包裹防关键字歧义），返回 `prev_count`；docstring 更新 |
| `iims/core/report.py` | `_slow_sql_trend_text` 在涨跌文案后追加「；⚠ 次数突增（上轮 X → 本轮 Y 条）」；无 spike 时输出与旧版逐字一致 |
| `iims_server/web/templates/_slow_sql_macro.html` | `trend_cell` 同款追加，措辞独立维护（沿用「逻辑单源、markup 各写各的」先例） |
| `AGENTS.md` §4.4 | 挂号两个新数字，注明「与 Doris 按天口径不通用、不横比」 |
| `docs/designs/2026-09-11-database-metrics-monitoring-design.md` §6.1 | 补 MySQL 跨轮突增口径行 |
| 测试 | `test_slow_sql_view.py` +3（边界含等号 / 无 trend_map / spike 与耗时涨跌独立）、`test_server_slow_sql_history.py`（`prev_count == 567`）、`test_report_slow_sql.py` +1（日报文案） |

**验证**：慢 SQL 相关 5 文件 **145 passed**；executor/trend/spike 定向 **19 passed**；
隔离套件 `test_server_projects_isolation.py` **108 passed**；全量（排除 UI/browser）
**2828 passed, 1 skipped**。

**顺手修复的既有回归（与本特性无关）**：工作区里期次 6 的专项报告路由
`/projects/{p}/slow-sql/report` 已存在但未登记隔离扫描清单，
`test_page_scan_list_covers_every_rendering_get_route` 在 HEAD 上即失败——
已补进 `_PAGE_TEMPLATES`（计数 42→43），专项报告页同时通过密文泄漏扫描。

**设计取舍说明**：判定从 §4 初稿的「executor 装配层」上移到 `core/slow_sql_view`——
executor / Web 两条路径都经 `trend_map` 供数，判定放共享装配层才能真正单源；
executor 本身零改动。**不做 spike 专属告警档位**（§2.3 结论维持）：`slow_sql_count`
条数档已兜底同一现象，两条通知链违反「展示定级 vs 主动告警不许复刻」约定。
