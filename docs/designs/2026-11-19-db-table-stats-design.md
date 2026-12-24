# 数据库表记录数与表存储空间统计——设计（2026-11-19）

> 状态：**已实现**（2026-11-19 合入 develop）。需求来源与决策记录：
> `docs/_archive/2026-12-21-process/prompts/2026-11-18-db-table-stats-prompt.md`（`../_archive/2026-12-21-process/prompts/2026-11-18-db-table-stats-prompt.md`）
> （决策点 D1–D8 已拍板；实现差异见本文 §8）。

## 1. 背景与目标

数据库巡检此前只有实例级「数据容量」一个聚合数字（`_collect_capacity` 对
`information_schema.TABLES` 求 `SUM(DATA_LENGTH + INDEX_LENGTH)`），磁盘涨了定位不到具体
表。本设计给 **MySQL / Doris** 增加「表记录数 + 表存储空间」统计，**随巡检一并采集**，
只读、不改 verdict，按两个维度呈现：

- **维度一（实例/库级汇总）**：表总数、估算总记录数、数据/索引/总占用空间——一句中文
  汇总 `metrics["表统计"]` 进实例卡片指标网格；
- **维度二（表级明细）**：逐表的记录数（估算）与数据 / 索引 / 总占用 / 碎片空间，
  按总占用降序取 TopN，进报告「表空间明细」区。

## 2. 统计口径

### 2.1 范围与 SQL（只发一条明细查询）

- 统计范围 = 实例所配 `database`，**与 `_collect_capacity` 完全同 WHERE 分支**
  （`instance.database` 为空则不筛 schema）——不引入第二份范围口径（提示词 D1）。
- **一条表级明细查询**（原始字节），汇总在 Python 内求和、TopN 在 Python 内切片——
  一次往返，汇总与明细口径恒一致；不照抄需求方的 GROUP BY 汇总 SQL（会二次扫
  information_schema）。
- 不在 SQL 里 `ROUND(…/1024/1024)`：PyMySQL 对 ROUND 返回 Decimal，统一取原始字节、
  Python 换算 MB，避免两套单位换算分叉。
- `TABLE_TYPE = 'BASE TABLE'` 过滤视图（视图的长度/行数列是 NULL，不进统计；
  `db_tools/snapshot.py` 先例）。
- Doris 无 `DATA_FREE` 碎片空间口径，**两份 SQL 常量分开定义、不抹平**（D6）：

```sql
-- MySQL（含碎片列）                          -- Doris（无碎片列，其余同构）
SELECT TABLE_NAME, TABLE_ROWS,               SELECT TABLE_NAME, TABLE_ROWS,
       DATA_LENGTH, INDEX_LENGTH, DATA_FREE         DATA_LENGTH, INDEX_LENGTH
FROM information_schema.TABLES               FROM information_schema.TABLES
WHERE TABLE_TYPE = 'BASE TABLE'              WHERE TABLE_TYPE = 'BASE TABLE'
  [AND TABLE_SCHEMA = %s]                      [AND TABLE_SCHEMA = %s]
ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC, TABLE_NAME   -- 表名兜底稳定排序
```

### 2.2 None ≠ 0（三态语义）

`TABLE_ROWS` / `DATA_FREE` 等列取到 NULL 就保持 `None`，明细显示「-」，**绝不 0 冒充**
（AGENTS §4 第 3 条 / `LogErrorEntry` 三态先例）。汇总求和时 None 按 0 计（记录数本就是
估算值），全部行都 None 则汇总行数写「-」。0 是真实测量值（如碎片空间 0），照常显示。
Doris 的 information_schema 兼容层各列是 FE 估算值且可能为 NULL，同样按 None 降级。

### 2.3 结果口径（三类互斥）

| 情形 | `metrics["表统计"]` | `table_stats` / `table_stats_total` |
| --- | --- | --- |
| 采集成功且有表 | `"<N> 张表 · 约 X 行 · 数据 A + 索引 B · 共 C"`（`_format_bytes` 同款格式） | TopN 明细 / 表总数 |
| 查询成功但无 BASE TABLE | `"无表"` | `[]` / `0`（真实测量值） |
| 查询失败（单向降级） | `"明细不可得：原因"` | `[]` / `None`（未采集） |

失败路径同时记 messages（`"表统计查询失败：{exc}"`，与 `_guard` 同文案）**并**写 metrics
显式说明——`_db_notes` 对 ok 实例不渲染 messages，只写 messages 分区会静默消失（慢 SQL
「明细不可得」评审同款教训）。verdict 与其余指标不受影响。

## 3. 数据模型（`iims/core/db_models.py`）

```python
@dataclass
class TableStatEntry:
    table_name: str = ""
    table_rows: int | None = None       # 引擎估算行数（TABLE_ROWS）
    data_bytes: int | None = None       # 数据空间（DATA_LENGTH，字节）
    index_bytes: int | None = None      # 索引空间（INDEX_LENGTH，字节）
    data_free_bytes: int | None = None  # 碎片空间（DATA_FREE）；Doris 恒 None
```

字段存**原始字节**，MB / 可读格式一律渲染层换算。`DbCheck` 新增两个字段（放在字段列表
末尾 `log_errors` 之后，不改既有字段位置顺序）：

- `table_stats: list[TableStatEntry]`——TopN 明细（`DB_TABLE_STATS_TOP_N`）；
- `table_stats_total: int | None`——统计到的表总数（**含 TopN 外**），供报告折叠块
  「还有 N 张」（汇总行是给人读的文本，不能机器解析出余量）。

## 4. 采集实现（`iims/core/db_checkers.py`）

- SQL 常量 `_TABLE_STATS_SQL_MYSQL` / `_TABLE_STATS_SQL_DORIS` + 排序尾巴
  `_TABLE_STATS_ORDER_TAIL`（紧挨 `_collect_capacity` 定义）。
- `_collect_table_stats(cur, instance, metrics, messages, sql) -> (TopN, 总数)`：
  try/except 包住查询（`_guard` 同款单向降级 + 同文案 messages），Python 求和出汇总、
  切 TopN；行解析 `_table_stat_entry`（None 保持 None）。
- 挂点：`_check_mysql` / `_check_doris` 中 `_collect_capacity` 调用之后——`metrics` 是
  保序 dict，「表统计」排「数据容量」后即报告展示顺序（两个容量口径相邻可对照）。
- 查询超时随实例 `timeout_seconds`（与既有 information_schema 查询同款），不为表统计
  单开超时常量。

## 5. 报告展示（`iims/core/report.py`）

- **汇总**：`metrics["表统计"]` 由 `_db_card_rows` 自动铺排进实例卡片（长文本独占整行），
  报告层零硬编码（report-layout.md §2 口径不变）。
- **明细区**：数据库分区底部、慢 SQL 区块之后新增 `<h3>表空间明细</h3>`，与慢 SQL 区块
  同构——按实例分组 `<h4 class="sys-title">`（`app_of`）+ 表格 + CSS-only `<details>`
  折叠块；复用 `.grid` / `.slow-sql` 既有 CSS，零新增样式。渲染条件：任一 check 的
  `table_stats` 非空（失败实例的说明已在卡片网格可见，本区只对有明细的实例出块）。
- **列集动态**：表名 / 记录数(估算) / 数据空间(MB) / 索引空间(MB) / 总空间(MB)，
  本实例有任一表的 `DATA_FREE` 才追加「碎片空间(MB)」列（Doris → 五列；报告层不看 kind）。
- **折叠块**：`table_stats_total` > 存储明细数时渲染「还有 N 张未列出」，展开是说明段
  （明细只存 TopN，余下均为更小的表，占用已计入汇总值）；`table_stats_total` 缺失或
  坏形状时不渲染。
- **口径说明**：分区底部既有资源指标说明段补一句——记录数为存储引擎**估算值**
  （information_schema 统计含缓存延迟），表级总占用与「数据容量」同口径
  （DATA_LENGTH + INDEX_LENGTH）。

## 6. 落库与重建（`iims_server/executor.py`）

- `_result_row` db 分支 detail dict 增加 `"table_stats": [asdict(entry)…]` 与
  `"table_stats_total"`——随 `item_result.detail_json` 落库（随 `inspection_run` 保留
  180 天），**不建新表、无迁移、不登记 retention**（提示词 D5）。
- `_db_report_from_rows` 成对还原：`TableStatEntry` 按**类定义派生的字段白名单**取键
  （未知键 / 非 dict 项直接忽略），`table_stats_total` 非 int（含 bool）按未采集处理
  ——detail_json 是磁盘上的任意形状，重建报告页绝不能因为一个坏行 500。

## 7. 配置常量（`iims/core/config.py`）

- `DB_TABLE_STATS_TOP_N = 20`（进 `__all__`）：单实例最多采集展示的表数量（按总占用
  降序）。这是**展示条数不是阈值**——不进 `alert_rules`、不接告警引擎、不写
  `warnings`、不进时序（不填 `prometheus_metrics`，提示词 D4；将来要空间趋势曲线再按
  AGENTS §4 第 4 条挂号）。

## 8. 实现与提示词的差异（均已回写）

1. `DbCheck` 新增**伴生字段** `table_stats_total: int | None`（提示词 D2 只定义了
   `table_stats`）：TopN 外折叠块需要表总数数字，汇总行是给人读的文本无法机器解析；
   该字段随 detail_json 落库 / 还原。
2. 提示词「已核实的事实」里 MySQL 挂点行号笔误（`:547` 为 `_collect_capacity` 内部行），
   实际调用点 MySQL `:278` 附近、Doris `:1472`——不影响实现。
3. 顺手修复的两个**与本特性无关**的既有失败（均有 git 对照验证）：
   - `tests/test_server_dao_log_snapshot.py::test_daily_series_sums_latest_per_instance`
     硬编码播种日期 `2026-11-12`，`daily_series(days=7)` 窗口随今天滑动，2026-11-19 起
     正好滑出——改为相对今天播种（昨天 / 前天）；
   - `scripts/smoke_ui.py` 总览断言钉的是 V1 文案「共 2 个目标」，V2 报告改版已撤掉该
     页脚、健康评分一句话总结刻意统计全部板块（2 HTTP + 2 DB = 4）——断言随行更新为
     「共检查 4 个目标」。
4. **D7 改判扩展（2026-11-19 当日追加）**：新增 **Web 一览页**（提示词 D7 只拍板了
   日报展示）——见 §10；D5 维持不建历史表（页面只读最近一轮快照）。

## 9. 测试策略（全部离线，不连真库）

- checker：`tests/test_db_checkers.py` 表统计专属段（8 例）——共享 handler 补
  `"table_rows"` 分支（既有 250+ 用例默认「无表」，分支必须在
  `information_schema.tables` 之前，否则撞容量查询的 1 元组兜底行）；覆盖全可得 /
  TopN 截断 / 查询失败降级 / 无表 / schema 参数下推（含 ORDER BY 位置断言）/
  全 NULL 行数 / Doris 无碎片列 / 展示顺序紧跟数据容量。
- 落库往返：`tests/test_server_slow_sql_history.py` 两例——detail_json 往返保 None/0
  语义；坏形状（非 dict 项 / 未知键 / 值类型坏 / total 非 int）不 500。
- 报告渲染：`tests/test_report_table_stats.py`（8 例）——汇总行进卡片网格、六列 / 五列
  动态列集、折叠块余量、无明细分区不渲染、口径说明句、坏形状单元格降级「-」。
- Web 一览页：`tests/test_server_web_table_stats.py`（7 例）——见 §10。

## 10. Web 一览页（2026-11-19 增补：提示词 D7 改判扩展）

仿主机资源监控一览表（v1.1.3）的「装配单源 + Web 页」形态，给表统计加一个**项目级只读
一览页**：不翻报告预览就能看到最近一轮巡检的表级明细。

### 10.1 数据与纪律

- 数据 = `item_result`（kind='db'）的 `detail_json.table_stats` 快照；
  `inspection_runs.latest_completed(scope, slug)` 取最近完成轮次（scope 第一参数，
  内部 `scope.require`——**先验项目、再取结果**，与轮次可见性同一防线）。
- **首屏零真库**：只查 SQLite，绝不连 MySQL / Doris（与慢 SQL 汇总页 / 接口调用分析
  同款硬约束）；采集口径单源在 `core/db_checkers._collect_table_stats`，本页不重复实现。
- **单源复用**：坏形状还原走 `db_models.table_stats_from_detail` /
  `table_stats_total_from_detail`（executor 重建报告与 Web 页共用同一份实现，
  executor 的 inline 版本已删除）；值→文本走 `core/table_stats_format.format_mb` /
  `format_table_rows`（日报 `_table_stats_table` 同源，私有版已删）。
- 采集时刻兜底链与 slow_sql_history 同款：`finished_at → started_at`。

### 10.2 模块清单

| 模块 | 职责 |
| --- | --- |
| `iims/core/table_stats_format.py` | 「值 → 文本」单源（MB 两位小数 / 行数千分位 / None→「-」，0 是真实值照常显示） |
| `iims/core/db_models.py` | + `table_stats_from_detail` / `table_stats_total_from_detail`（坏形状守卫，两处共用） |
| `iims_server/web/routes_table_stats.py` | 页面 `GET /projects/{id}/table-stats` + JSON `.../table-stats.json` 两段（GET-only、`VIEW_REPORTS`、**无写操作段**）；载荷投影掉 `detail_json` 里的 instance 密文位 |
| `iims_server/web/templates/table_stats.html` | 每实例一段（`.pill` verdict 徽标 + `.tbl-wrap`/`table.compact`，列集动态同日报）；口径脚注逐字（估算值 / 与「数据容量」同口径 / TopN 余量） |
| `iims_server/web/app.py` | `table_stats_router` 注册（sync_check 之后） |
| 二级导航 | 「表空间一览」第 16 入口（instances 之后；宏 entries + 注释清单与计数 + `_CAPABILITY_PATHS` 三处同步） |
| `test_server_projects_isolation.py` | `_PAGE_TEMPLATES` 登记（密文扫描覆盖，清单计数 58 → 59） |

### 10.3 页面契约

- 无完成轮次 / 最近一轮无 db 行 → 中文空态（不显示 0、不白屏）；
- 失败实例的「明细不可得：原因」在实例段汇总行**如实出声**（分区不静默消失）；
- TopN 余量给条数不给明细（明细只存 TopN，余下均为更小的表）；
- JSON 契约与页面逐键一致（`state / run_id / collected_at / instances[]`，
  项目不存在 → 404 `{"error": {...}}`）。
