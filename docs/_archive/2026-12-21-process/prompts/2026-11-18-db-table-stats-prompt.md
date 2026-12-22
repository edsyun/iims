# 数据库表记录数与表存储空间统计（MySQL / Doris）——实现提示词（2026-11-18）

> **状态：已实现**（2026-11-19 合入 develop）。实现后的真实形态（模块清单 / 架构 /
> 刻意取舍）以设计稿为准：[`docs/designs/2026-11-19-db-table-stats-design.md`](../designs/2026-11-19-db-table-stats-design.md)。
> 与本提示词的实现差异（均已回写设计稿 §8）：
> 1. `DbCheck` 新增**伴生字段** `table_stats_total: int | None`（D2 只定义了
>    `table_stats`）——TopN 外折叠块需要表总数数字，汇总行是给人读的文本无法机器解析；
>    随 detail_json 落库 / 还原；
> 2. 「已核实的事实」里 MySQL 挂点行号笔误（`:547` 是 `_collect_capacity` 内部行），
>    实际调用点 MySQL 在 `_check_mysql` 的 `_collect_capacity` 之后、Doris 同位
>    （`:1472`）——不影响实现；
> 3. 顺手修复的两个**与本特性无关**的既有失败（git 对照验证）：日志快照 DAO 测试的
>    硬编码播种日期滑出 `daily_series(days=7)` 滑动窗口（改相对今天播种）；
>    smoke_ui 总览断言钉 V1 文案「共 N 个目标」（V2 已撤该页脚，改钉健康评分
>    一句话总结「共检查 4 个目标」）。
> 4. **D7 改判扩展（2026-11-19 当日追加）**：新增 Web 一览页「表空间一览」（二级导航
>    第 16 入口，`routes_table_stats.py` 页面 + JSON 两段、GET-only 无写操作段，
>    读 `latest_completed` 的 item_result 快照、**首屏零真库**；还原 / 格式化与日报
>    单源共用）——D5 维持不建历史表（页面只读最近一轮）。
> **用途**：投给编码代理的实现提示词，按「无人值守可执行」标准编写——决策点 D1–D8
> 已拍板（见下表，本文件即拍板记录，无配套规划稿），若决策人改判，先改本提示词对应
> 条目再开工。
> **本文件不含任何凭据**；实现产物（代码/日志/测试）中也不得出现实例密码等敏感信息。
> **实现后回写**：已回写——设计稿落 `docs/designs/2026-11-19-db-table-stats-design.md`；
> AGENTS.md 能力表新增条目、§4.1 补表统计口径。

---

# 需求：MySQL / Doris 表记录数与表存储空间统计——巡检时一并采集

## 背景与目标

数据库巡检目前只有实例级「数据容量」一个聚合数字（`_collect_capacity` 对
`information_schema.TABLES` 求 `SUM(DATA_LENGTH + INDEX_LENGTH)`）。磁盘涨了、空间吃紧时
**定位不到是哪张表**，也看不到各库的记录规模。目标：巡检一轮时顺带按**两个维度**统计，
只读、不改 verdict：

- **维度一（实例/库级汇总）**：所配库的表总数、估算总记录数、总数据空间、总索引空间、
  总占用空间——一句中文汇总进实例卡片指标网格（`metrics["表统计"]`）；
- **维度二（表级明细）**：逐表的记录数（估算）与数据 / 索引 / 总占用 / 碎片空间，
  按总占用降序取 TopN，进报告明细区。

需求方原始 SQL（口径来源，实现按下面「统计 SQL 口径」的适配版照抄，不要原样执行）：
库级 `SELECT TABLE_SCHEMA, SUM(TABLE_ROWS), SUM(DATA_LENGTH), SUM(INDEX_LENGTH),
SUM(DATA_LENGTH+INDEX_LENGTH) FROM information_schema.TABLES WHERE TABLE_SCHEMA=… GROUP BY
TABLE_SCHEMA`；表级 `SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, DATA_FREE
FROM information_schema.TABLES ORDER BY (DATA_LENGTH+INDEX_LENGTH) DESC`。

## 决策点（已拍板）

| # | 决策 | 拍板 | 理由 / 改判点 |
| --- | --- | --- | --- |
| D1 | 统计范围 | 实例所配 `database`，与 `_collect_capacity` **完全同 WHERE 分支**（`instance.database` 为空则不筛 schema） | 与既有「数据容量」口径一致，不引入第二份范围口径；跨库统计属改判，需加 TABLE_SCHEMA 列并回写本表 |
| D2 | 数据模型 | 新 `TableStatEntry` dataclass + `DbCheck.table_stats` 新字段（放字段列表**末尾**）+ `metrics["表统计"]` 一句中文汇总 | 照抄慢 SQL 先例（`slow_queries` + `metrics["慢SQL"]` 汇总并存）；只加 1 个 metrics key，桌面端拼接列影响最小 |
| D3 | TopN | `DB_TABLE_STATS_TOP_N = 20`（`core/config.py` 新常量 + `__all__`） | 表的数量级远大于慢 SQL 条数，20 张覆盖「哪张表占空间」的绝大多数场景；TopN 之外的行进报告折叠块 |
| D4 | 时序 / 告警 | **首版不进时序**（不填 `prometheus_metrics`）、不接告警引擎、不写 `warnings` | 展示型指标，无阈值无定级（AGENTS §4 第 4 条原则）；将来要空间趋势曲线再登记，别顺手填 |
| D5 | 历史落库 | **不建新表**，只随 `item_result.detail_json` 落库（随 `inspection_run` 保留 180 天） | 明细随轮次可重建即可，避免新增追加型表与 retention 登记；趋势由将来 D4 改判承担 |
| D6 | 碎片空间列 | MySQL 明细含 `DATA_FREE`；**Doris 不含**（无此口径），两份 SQL 常量分开 | 抹平口径差异即 bug（AGENTS §4 第 6 条） |
| D7 | 报告展示 | 汇总行进实例卡片指标网格（自动铺排）；明细区放数据库分区底部、慢 SQL 区块之后，按实例分组 + `<details>` 折叠 | 与慢 SQL 明细区完全同构（分组 / 折叠 / 口径说明三件套照抄）。**2026-11-19 改判扩展**：加 Web 一览页（第 16 入口，只读最近一轮快照） |
| D8 | 桌面端 | **零新增功能**（v1.0 冻结只修 bug）：不读 `table_stats`、不加面板；仅新 metrics key 自动出现在「关键指标」列 | 桌面端 `_format_metrics` 全量拼接 metrics，加 1 个 key 可接受；明细不进桌面 |

## 已核实的事实（实现期直接依据，无需重探）

### 代码事实（先例与行号）

- 检查入口 `check_db_instance(instance, now=None, _connect=None) -> DbCheck`（`iims/core/db_checkers.py:55`），按 `instance.kind` 分派 `_check_mysql` / `_check_doris`；连库只有一份实现 `open_mysql_connection`（`:200`，Doris 复用 MySQL 协议，`_connect` 是离线测试用的连接工厂）。
- **单向降级模式** `_guard(messages, label, func)`（`db_checkers.py:1794-1800`）：失败写 `"{label}查询失败：{exc}"` 进 messages 并返回 None，不影响 verdict。
- **既有容量口径** `_collect_capacity`（`db_checkers.py:533-550`）：`SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) AS total FROM information_schema.TABLES`，`instance.database` 非空拼 `WHERE TABLE_SCHEMA=%s`；`database` 为空则**不筛**。新功能照抄这个 WHERE 分支；`_to_int` / `_fetch_rows` / `_format_bytes` 三个既有工具直接复用。
- **明细先例**：`SlowSqlEntry`（`iims/core/db_models.py:116-149`）+ `DbCheck.slow_queries`（`:188`）+ `metrics["慢SQL"]` 汇总并存；`DbCheck` 字段列表末尾是 `log_errors`（`:197`），注释明示「放在最后是有意的：不改变 dataclass 既有字段的位置顺序」——新字段 `table_stats` 加在它之后。
- **落库与重建必须成对改**：`executor._result_row`（`iims_server/executor.py:1138-1156`，db 分支 detail dict 里 `slow_queries: [asdict(entry) …]`）↔ `_db_report_from_rows`（`executor.py:1413-1430`，从 `detail_json` 还原 `DbCheck`）。漏改一边 = 历史轮次重建报告丢明细。
- **报告渲染**：指标网格 `_db_card_rows`（`iims/core/report.py:970-1004`）按 `metrics.items()` 顺序自动铺排，**不许硬编码指标清单**（`docs/dev/report-layout.md` §2，守卫钉着「每个 metric 必须出现在报告里」）；`_db_notes`（`:1428-1438`）warnings 恒渲染、messages 仅异常实例渲染；慢 SQL 明细区按实例分组 `<h4 class="sys-title">`（`app_of(check.instance.name)`，`:2189-2200`）+ TopN 表 `_slow_sql_table`（`:1479`）+ TopN 外折叠块 `_slow_sql_rest_block`（`:1533-1539`，CSS-only `<details>`，无 JS）。
- **桌面端**：`iims/ui/db_models.py:138-145 _format_metrics` 把 `check.metrics` 全量拼接进「关键指标」列；桌面端不读 `prometheus_metrics`、不读新字段（worker 只透传对象），core 加字段不破坏桌面端。
- 配置常量段在 `iims/core/config.py:140-179`（模块级常量 + 中文行注释），需同步进 `__all__`（`:24-68`）。
- 测试模式：`tests/test_db_checkers.py` 手写 `_FakeMysqlConn` / `_FakeMysqlCursor`，handler 按 SQL 片段分发假行、未预期 SQL `raise AssertionError`（`:111-187`），假 pymysql 经 `monkeypatch.setitem(sys.modules, "pymysql", fake)` 安装（`:190-194`），用 `check_db_instance(instance, _connect=lambda i: conn)` 注入。

### 统计 SQL 口径（直接照抄）

**只发一条明细查询**（表级全量行、原始字节），汇总在 Python 内求和、TopN 在 Python 内切片——
一次往返，汇总与明细口径恒一致；不照抄需求方 GROUP BY 汇总 SQL（那会第二次扫 information_schema）。
不在 SQL 里 `ROUND(…/1024/1024)`：PyMySQL 对 ROUND 返回 Decimal，统一取原始字节、Python 换算 MB，
避免两套单位换算分叉。

```sql
-- MySQL（D6：含碎片列）
SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, DATA_FREE
FROM information_schema.TABLES
WHERE TABLE_TYPE = 'BASE TABLE' [AND TABLE_SCHEMA = %s]   -- WHERE 分支照抄 _collect_capacity
ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC, TABLE_NAME     -- 加表名兜底，稳定排序可测

-- Doris（D6：无 DATA_FREE，其余同构）
SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH
FROM information_schema.TABLES
WHERE TABLE_TYPE = 'BASE TABLE' [AND TABLE_SCHEMA = %s]
ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC, TABLE_NAME
```

- `TABLE_TYPE = 'BASE TABLE'`：视图的长度/行数列是 NULL，不进统计（`iims_server/db_tools/snapshot.py:114-119 _TABLES_SQL` 先例）。
- SQL 常量分开定义（如 `_TABLE_STATS_SQL_MYSQL` / `_TABLE_STATS_SQL_DORIS`），D6 口径不共享。
- **None ≠ 0**（AGENTS §4 第 3 条 / `LogErrorEntry` 三态先例）：`TABLE_ROWS` / `DATA_FREE` 等列取到 NULL 就保持 `None`，明细显示「-」，**绝不 0 冒充**；汇总求和时 None 按 0 计（记录数本就是估算值），全部行都 None 则汇总行数写「-」。
- Doris 的 `information_schema.TABLES` 是 FE 兼容层，`TABLE_ROWS` / `DATA_LENGTH` 为估算且可能为 NULL——同样按 None 降级，查询整体失败走 `_guard`。

## 功能需求

### 1. core 采集（`iims/core/db_checkers.py`）

- `_check_mysql` / `_check_doris` 各加一次表统计采集（可共用一个实现 + 两份 SQL 常量），挂点都在
  `_collect_capacity` 调用之后（MySQL `:547`、Doris `:1472`）、慢 SQL 之前——`metrics` 是保序 dict，
  key 顺序即报告展示顺序，「表统计」排「数据容量」之后。
- 整个采集包进 `_guard(messages, "表统计", gather)`；gather 内做：执行明细查询 → 逐行转
  `TableStatEntry`（取值复用 `_to_int`，None 保持 None）→ Python 求和出汇总 → 切 `DB_TABLE_STATS_TOP_N`。
- 成功路径：`metrics["表统计"] = "<N> 张表 · 约 X 行 · 数据 A + 索引 B · 共 C"`（空间数值复用
  `_format_bytes`，与「数据容量」同款格式）；`check.table_stats = [TopN 明细]`（带 TopN 外总数信息，
  供折叠块「还有 N 张」）。
- 失败路径（照抄慢 SQL「明细不可得」先例，AGENTS §4.1）：`metrics["表统计"] = "明细不可得：原因"`
  ——分区不静默消失；verdict 不动、其余指标不受影响（单向降级）。`table_stats` 保持空列表。
- 查询成功但无 BASE TABLE：`metrics["表统计"] = "无表"`，明细为空——这是真实测量值，不是失败。
- 查询超时随实例 `timeout_seconds`（与既有 information_schema 查询同款），**不为表统计单开超时常量**。

### 2. 数据模型（`iims/core/db_models.py`）

```python
@dataclass
class TableStatEntry:
    """一张表的记录数与存储空间快照（information_schema.TABLES，只读估算口径）。

    None 表示取不到（引擎不提供 / 列为 NULL），展示以「-」呈现，绝不 0 冒充
    （AGENTS §4 第 3 条 / LogErrorEntry 同款三态语义）。
    """

    table_name: str
    table_rows: int | None = None        # 引擎估算行数
    data_bytes: int | None = None        # 数据空间（原始字节）
    index_bytes: int | None = None       # 索引空间（原始字节）
    data_free_bytes: int | None = None   # 碎片空间；仅 MySQL 采集，Doris 恒 None（D6）
```

- 字段存**原始字节**，MB / 可读格式一律渲染层换算；`total = data + index` 由渲染层算（任一 None 则该行总空间按「-」，求和侧同规则）。
- `DbCheck.table_stats: list[TableStatEntry] = field(default_factory=list)` 加在 `log_errors` 之后
  （字段列表末尾，不改既有字段顺序）；注释写明「与 slow_queries 同模式：随 item_result.detail_json
  落库 → 报告重建可还原」。

### 3. 报告展示（`iims/core/report.py`）

- 汇总：`metrics["表统计"]` 由 `_db_card_rows` 自动铺排进实例卡片（含失败时的「明细不可得：原因」），
  **不改网格代码**；`metrics` 非 dict 的既有坏形状守卫不回归。
- 明细区（D7）：数据库分区底部、慢 SQL 区块之后新增「表空间明细」小节，复刻慢 SQL 区块三件套——
  按实例分组 `<h4 class="sys-title">`（`app_of`）→ TopN 表格 `_table_stats_table` → TopN 外
  `<details>` 折叠块（`_slow_sql_rest_block` 同款 CSS-only）。渲染条件：任一 check 的
  `table_stats` 非空。表格列：表名 / 记录数(估算) / 数据空间(MB) / 索引空间(MB) / 总空间(MB) /
  碎片空间(MB)（碎片列仅 MySQL 实例渲染，Doris 实例六列变五列）；MB 保留两位小数，None 显示「-」。
- 分区底部既有口径说明段补一句（逐字进报告）：记录数为存储引擎估算值（information_schema
  统计，含缓存延迟，可能与真实行数有偏差）；表级总占用与「数据容量」同口径
  （DATA_LENGTH + INDEX_LENGTH）。

### 4. 落库与重建（`iims_server/executor.py`）

- `_result_row` db 分支 detail dict 增加 `"table_stats": [asdict(e) for e in (check.table_stats or [])]`
  （与 `slow_queries` 同款写法）。
- `_db_report_from_rows` 成对还原 `table_stats`（从 `detail.get("table_stats")` 重建
  `TableStatEntry`；坏形状不 500，照抄 slow_queries 既有还原的防御写法）。
- 无迁移、无新表、无 retention 登记（D5）。

### 5. 配置常量（`iims/core/config.py`）

- `DB_TABLE_STATS_TOP_N = 20`：单实例最多采集展示的表数量（按总占用降序，TopN 外进报告折叠块）。
  进 `__all__`；这是**条数不是阈值**，不进 `alert_rules`、不挂阈值号（D3/D4）。

## 约束（违反即 bug）

- 全程只读：只发 `SELECT`；`iims/core` 与 `iims_server` 绝不 import Qt（AGENTS §2.1）；
  面向用户文案一律中文、可操作。
- **测试与冒烟绝不连真实数据库**（AGENTS §2.2）：handler 分发式假连接（未预期 SQL
  `raise AssertionError`）+ `_connect` 注入，不装真驱动、不 mock 真网络。
- 单向降级（AGENTS §4 第 2 条）：表统计失败只影响本分区（显式「明细不可得」），verdict 与
  其余指标不动——**不许**把采集包进顶层 try 让整轮变 fail，也**不许**让分区静默消失。
- 不可得不用 0 冒充（AGENTS §4 第 3 条）：None → 「-」，`0` 只表示真实测量值。
- 不新增阈值、不进 `alert_rules`、不写 `warnings`、不进时序（D4 已拍板，展示型指标）；
  **不改** `_collect_capacity` 既有「数据容量」口径与 key，两个口径并存并在报告口径说明里写明关系。
- `_result_row` / `_db_report_from_rows` 必须成对改，漏一边 = 重建报告丢明细（测试钉住）。
- 报告指标网格不许硬编码指标清单（report-layout.md §2）；取行 / 换算复用 `_fetch_rows` /
  `_to_int` / `_format_bytes`，不另写字节换算或 float 解析（AGENTS §7 精简原则）。
- 周报 Excel、Web 路由、告警引擎、桌面端面板本版**零改动**（D4/D5/D7/D8 已拍板）。

## 验收标准

1. 离线单测全绿：`.venv/bin/python -m pytest -q`；动了 executor 后再跑
   `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py`（服务端 3.11 套件）。
2. checker 用例（假连接 + `_connect` 注入，全部不连真库）：MySQL 全可得（汇总四数字正确、
   TopN 排序 = 总占用降序、碎片列有值）；查询失败（messages 有「表统计查询失败」、
   `metrics["表统计"]` 以「明细不可得」开头、verdict=ok、其余指标不受影响）；Doris 明细无
   碎片列；`TABLE_ROWS` 为 NULL 的行明细显示「-」且汇总按 0 计；0 表写「无表」；
   `database` 为空走无 WHERE 分支（与 `_collect_capacity` 同分支）。
3. 落库往返：`store_run_results` 的 detail_json 含 `table_stats`；`_db_report_from_rows`
   重建后再渲染仍含明细（成对改断言钉住）；坏形状 detail（`table_stats` 非 list / 键缺失）不 500。
4. 报告渲染断言：汇总 key 进实例卡片网格；「表空间明细」区按实例分组、列头齐全、
   MySQL 行含碎片列而 Doris 行不含；TopN 外折叠块「还有 N 张」；口径说明含「估算」。
5. 桌面端回归：`QT_QPA_PLATFORM=offscreen .venv/bin/python scripts/smoke_ui.py` 通过；
   新 metrics key 在「关键指标」列可见、无面板新增（D8）。
6. 文档回写闭环：设计稿落 `docs/designs/`；AGENTS.md 能力表新增条目、§4.1 补表统计口径
   （估算值 / 与数据容量同口径 / 不进时序不接告警）；本文件「状态」改为已实现并列实现差异。
