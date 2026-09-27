# 慢 SQL 巡检结果展示重构 设计

- 日期：2026-09-27
- 主题：优化慢 SQL 巡检结果在**巡检日报 HTML** 与**服务端 Web 监控页**中的展示方式
- 状态：设计已确认，待实现计划
- 关联：[服务端慢 SQL 监控功能设计](2026-09-27-server-slow-sql-design.md)（本设计的前序；本文修复并重构它的展示层）
- 拆分说明：本文是 **Sub-A（展示重构 + 链路修复）**；**Sub-B（Doris 慢 SQL 指标补全，采集层）** 另起一轮，见 §13

---

## 1. 背景与目标

慢 SQL 已有采集与落库（`core/db_checkers.py` → `item_result.detail_json['slow_queries']` → `slow_sql_history` 表），
日报 HTML 与 Web 监控页也已各自渲染，但**展示质量差**，且审计中发现**数据链路本身是坏的**。

用户提出的四个痛点（全部确认）：

1. **信息密度低** —— 单条慢 SQL 9 列，宽表难扫读，关键信息被淹没；
2. **难以一眼看轻重缓急** —— 报告里所有慢 SQL 行**统一** `row-warn` 黄标（`report.py:913`），没有严重度区分；
3. **看不出趋势** —— 只能看本轮，不知道"上轮也有""比上轮更慢"；
4. **SQL 模板长、看不懂** —— 只靠 `title` 属性 hover，无法展开、无法复制。

**目标**：在不改采集口径的前提下，重构两端展示，使"最该优化的那几条"一眼可见，并补上跨轮次趋势。

### 1.1 范围（已确认决策）

| 决策项 | 结论 |
|---|---|
| 展示范围 | **巡检日报 HTML + 服务端 Web 监控页**（桌面端 `_build_slow_sql_panel` 不动，v1.0 起冻结） |
| 总体策略 | **重型重构**（重设计，非增量调整） |
| 列结构 | 保留原列；「扫描/返回行数」合并为一列、「首次/最近出现」合并为一列；**新增趋势列** |
| 排序 | **保持按 `max_ms` 降序**（不改排序依据） |
| 视觉重点 | 指标阶梯色（青/黄/红）+ 顶部汇总条 + Top10 展开其余折叠 + SQL 折叠/hover/复制 |
| 两端一致性 | **共享展示模型**（不共享 markup）——见 §4 |
| 报告兼容 | **重建为准**，旧报告不需布局兼容（数据口径保持一致） |
| 分档阈值 | 新建 `iims/core/slow_sql_thresholds.py`（仿 `host_thresholds.py` 先例），3 档 |
| 分档数字 | `1s` / `5s`（见 §7.2） |
| 数据链路 | **包含 W1 修复**（含 v16 schema 迁移）——见 §3、§6 |

---

## 2. 现状分析

### 2.1 已有能力

- **采集**：`core/db_checkers.py` 采集 MySQL（`performance_schema.events_statements_summary_by_digest`）与
  Doris（`__internal_schema.audit_log`）慢 SQL → `SlowSqlEntry`。
- **限流**：单实例最多取 `DB_SLOW_SQL_TOP_N` / `DB_DORIS_SLOW_SQL_TOP_N` = **10 条**（`config.py:136,139`；`db_checkers.py:310` 实为 `LIMIT`）。
- **持久化**：写入 `item_result.detail_json['slow_queries']`；另有 `slow_sql_history` 表（迁移 M0015）。
- **日报**：`core/report.py:887-932` 渲染「慢 SQL TopN」，按实例分块，**全部行统一 `row-warn`**。
- **Web**：`routes_slow_sql.py` 4 条路由（2 HTML + 2 JSON）+ `slow_sql.html` / `slow_sql_detail.html`。

### 2.2 格式化纯函数（既有，复用）

`iims/core/slow_sql_format.py`：`format_millis` / `format_rows` / `format_count` / `format_first_seen`，
统一 **`0` = 不可得 → 显示「-」** 的约定（AGENTS.md §4.3）。**本设计不改这个约定**。

---

## 3. 现状缺陷（实测复现，非推测）

> 以下三条均在写 spec 前用**真实代码路径**复现（复现脚本已删除，结论见下）。
> 它们决定了 Sub-A 必须先做 W1，否则重设计建在空数据上。

### 3.1 缺陷 1：归档永远不写，`slow_sql_history` 永久为空

- 生产者 `executor.py:690 _db_instance_detail()` 返回
  `name / kind / host / port / username / database / timeout_seconds / enabled / note` —— **没有 `id`**。
- 消费者 `dao/slow_sql_history.py:58` 要求 `instance.get("id")`，取不到即 `continue`。
- **实测**：`archive_entries()` 后 `SELECT COUNT(*) FROM slow_sql_history` → **0**。

**后果**：趋势数据源为空；`list_by_instance()` 的"历史表优先"分支永不命中。

### 3.2 缺陷 2：实例 id 类型全线矛盾

| 位置 | 实际类型 |
|---|---|
| `db_instance.id`（`migrations.py:191`） | `TEXT PRIMARY KEY` |
| 实际生成（`dao/instances.py:203`） | `uuid.uuid4().hex`（32 位十六进制） |
| `slow_sql_history.instance_id`（M0015） | **`INTEGER`** |
| `routes_slow_sql.py:88` | **`int(instance_id)`** |

**后果**：即使缺陷 1 修好，`int("a3f9…")` 抛 `ValueError` → **每个真实实例的详情页都 404**。

### 3.3 缺陷 3：测试断言了一个生产不存在的世界（16 passed）

`tests/test_server_slow_sql_history.py`：

- `_insert_test_data`（96-99 行）插 `db_instance` 时**不传 `id`** → SQLite 自增整数；
- 148 行手工造 `"instance": {"id": <int>, "name": ...}` —— **真实生产者从不产出 `id`**。

**后果**：用例绿，是因为它断言了自己造的字段。**这正是"测试通过但功能是死的"的成因**。

### 3.4 缺陷 4：Web 汇总页三列永远是 `-`

`slow_sql.html:56-58` 读 `item.total_count` / `item.total_rows_examined` / `item.instance_name`，
而 DAO `_merge_and_sort()` 产出的键是 `count` / `rows_examined`，且**从不填 `instance_name`** → 三列恒为 `-`。
另外 `list_by_project()` 只按 `(run_id, sql_digest)` 去重、**未按 `sql_digest` 聚合**（前序设计 §6.2 要求聚合），
故同一条 SQL 跨轮次会重复成多行。

---

## 4. 方案选型

### 4.1 候选方案

| 方案 | 做法 | 结论 |
|---|---|---|
| **A′ 共享 Jinja2 macro** | 把慢 SQL 段抽成 `.j2` macro，报告 HTML 与 Web 页共用 | **否决**（见 §4.2） |
| **B core 吐 HTML 片段** | core 渲染静态 HTML，Web 用 `{{ html \| safe }}` 内联 | 否决：Web 页退化为静态块，筛选/分页/联动无处安放 |
| **C 共享展示模型**（采用） | 新增纯 stdlib 的 `slow_sql_view.py` 产出**展示模型**；两端各自渲染 markup | **采用** |

### 4.2 为什么否决方案 A′（实测证据）

- `iims/core/__init__.py:28` 有 `from .report import render_html, write_html_report` ——
  **`import iims.core` 会连带 import `report.py`**。
- `pyproject.toml:32` 的 `jinja2>=3.1` **只在 `server` extra**，base `dependencies`（8-18 行）没有它。
- 故顶层 `from jinja2 import ...` 会让 `import iims.core` 在 `.[desktop]` / CLI 安装上直接 **ImportError**，
  并迫使 Nuitka 打包额外捆 jinja2 + MarkupSafe + `.j2` 模板。

这违反 **AGENTS.md §2 第 1 条**（core 只允许标准库 + requests/certifi + 函数内延迟导入的驱动），
**拿硬边界换 markup 复用不划算**。

### 4.3 为什么方案 C 足够

**必须不分叉的是逻辑**，不是 markup：

- 阶梯分档阈值、趋势涨跌算法、`0 → 「-」` 语义、TopN 拆分口径 —— 这些**单源**（`slow_sql_view.py`）；
- markup **本来就应该不同**：日报要自包含离线（内联 CSS、无 JS 依赖），Web 页有布局/筛选/分页/联动。

硬套一个模板是让两端都迁就最低公分母。方案 C 达到"改一处生效两边"，且**零依赖变更、零打包风险**。

---

## 5. 架构与模块划分

```
iims/core/
  slow_sql_thresholds.py   # 新增：分档阈值唯一来源（仿 host_thresholds.py）
  slow_sql_view.py         # 新增：展示模型装配（纯 stdlib，两端唯一共享物）
  report.py                # 修改：慢 SQL 段消费 slow_sql_view，内联 CSS 渲染
                           #       （不引入新依赖，AGENTS.md §2.1 不动）

iims_server/
  executor.py              # 修改：_db_instance_detail 补 "id"
  migrations.py            # 修改：v16 —— slow_sql_history.instance_id INTEGER → TEXT
  dao/slow_sql_history.py  # 修改：按 sql_digest 聚合、补 instance_name、trend_for_digest()
  web/routes_slow_sql.py   # 修改：去 int() 解析、传展示模型
  web/templates/slow_sql.html.j2         # 修改：重设计
  web/templates/slow_sql_detail.html.j2  # 修改：重设计

tests/
  test_slow_sql_thresholds.py   # 新增：分档边界
  test_slow_sql_view.py         # 新增：展示模型口径
  test_server_slow_sql_history.py  # 修改：fixture 改真实形状 + 形状一致性守卫
  test_server_slow_sql_api.py      # 修改：三列不为 "-" 回归守卫
  test_report_slow_sql.py          # 新增：报告 HTML 快照
```

**分层铁律**：
- `slow_sql_thresholds.py` / `slow_sql_view.py` 只依赖标准库与 `core` 内部（**不 import `iims_server`**，不 import Qt）；
- `iims_server` **单向**引用 `core`（与 `host_thresholds.py` 的既有方向一致，AGENTS.md §2 第 1 条）。

---

## 6. W1 —— 数据链路修复（前置工作流）

### 6.1 补 `id` 到 detail

`executor.py::_db_instance_detail()` 增加 `"id": instance.id`。

该函数 docstring 已声明是"展示字段白名单，**绝不含口令**" —— `id` 是 uuid，不是秘密，加入合规。

### 6.2 迁移 v16：`instance_id` INTEGER → TEXT

`slow_sql_history.instance_id` 声明为 `INTEGER`，与真实 `db_instance.id`（TEXT uuid）矛盾。

**迁移 v16**（SQLite 不支持改列类型，需重建表）：

```sql
CREATE TABLE slow_sql_history_v16 (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id),
    project_id    TEXT    NOT NULL,
    instance_id   TEXT    NOT NULL REFERENCES db_instance(id),   -- 由 INTEGER 改为 TEXT
    sql_digest    TEXT    NOT NULL,
    sql_template  TEXT,
    schema_name   TEXT    DEFAULT '',
    count         INTEGER DEFAULT 0,
    avg_ms        REAL    DEFAULT 0,
    max_ms        REAL    DEFAULT 0,
    rows_examined INTEGER DEFAULT 0,
    rows_sent     INTEGER DEFAULT 0,
    first_seen    TEXT,
    last_seen     TEXT,
    collected_at  TEXT    NOT NULL
);
INSERT INTO slow_sql_history_v16
    SELECT * FROM slow_sql_history
    WHERE instance_id IN (SELECT id FROM db_instance);   -- 丢掉解析不到实例的孤儿行
DROP TABLE slow_sql_history;
ALTER TABLE slow_sql_history_v16 RENAME TO slow_sql_history;
CREATE INDEX IF NOT EXISTS idx_ssh_run      ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest   ON slow_sql_history(sql_digest);
```

**安全性**：缺陷 1 保证生产环境该表**行为 0**，`INSERT ... SELECT` 是空操作，迁移无数据风险。

**注册方式**（与既有迁移一致）：模块内定义 `_M0016_SLOW_SQL_INSTANCE_TEXT`，在 `MIGRATIONS` 元组**末尾**追加
`Migration(16, "slow_sql_instance_text", _wrap(16, "slow_sql_instance_text", _M0016_SLOW_SQL_INSTANCE_TEXT))`。
`SCHEMA_VERSION = MIGRATIONS[-1].version`（`migrations.py:549`）随之自动变为 16 —— 既有用例读的是
`db.SCHEMA_VERSION` 而非硬编码 15，**不需要手改**。

**两个必须遵守的 SQLite 约束**（否则迁移会静默出错或回滚）：

1. **不能在迁移里切 `PRAGMA foreign_keys`** —— `db.py:46` 设了 `foreign_keys=ON`，而 `_wrap` 把每个迁移
   包在 `BEGIN; … COMMIT;` 里；SQLite 规定事务进行中修改该 pragma 是**静默 no-op**。
   所以不要写"先关外键再重建"的写法。
2. **重建后的表保留 `REFERENCES db_instance(id)`**（与 M0015 一致，只是类型从 INTEGER↔TEXT 变成
   TEXT↔TEXT、终于自洽）。因为外键在事务里始终生效，`INSERT` 必须**自带孤儿过滤**
   （上面那句 `WHERE instance_id IN (SELECT id FROM db_instance)`）：让无法解析的垃圾行被**丢掉**，
   而不是让整个升级事务**回滚**。生产表为空，这句过滤实际不丢任何数据。


### 6.3 路由去 `int()` 解析

`routes_slow_sql.py` 的 `slow_sql_detail_page` / `slow_sql_detail_json` 目前 `int(instance_id)`。
改为**直接用字符串**，并校验该实例在**本项目内存在**：

```python
instance = instances_dao.get(scope, conn, project_id, instance_id)   # scope 第一位置参数（AGENTS.md §2 第 9 条）
if instance is None:
    return render(request, "404.html", status=404)
```

`instances_dao.get` 的签名是 `get(scope, conn, project_id, instance_id: str)`（`instances.py:313`），
实例 id 本就是 `str`，**传 uuid 字符串是正确用法**。

**越权与"不存在"必须是同一张页**（`routes_instances.py:123-125` 的既有约定）：
`get()` 越权时抛 `PermissionError`，由 `app.py:188` 的全局处理器统一转 404；返回 `None` 时路由自己渲染
同一张 `404.html`。两条路径的页面**必须字节一致**（差别本身就是越权探测信号）。

### 6.4 测试修复与守卫

- `_insert_test_data` 改为：**显式**插入带 uuid 的 `db_instance.id`，并用**真实** `_db_instance_detail()` 产出 detail
  （不再手写 `id` 字段）；
- 新增**形状一致性守卫**用例：断言 `_db_instance_detail()` 的输出含 `id`，且 `archive_entries` 对真实形状
  能写出 ≥1 行 —— 直接钉住缺陷 1 不复发。

---

## 7. W2 —— 展示模型与分档

### 7.1 `iims/core/slow_sql_thresholds.py`（分档唯一来源）

仿 `host_thresholds.py` 的既有结构（模块 docstring 说明为何放 core + `KIND_*` 词表 + 唯一判据函数）：

```python
#: 青/黄分界（= DB_SLOW_SQL_DEFAULT_SECONDS * 1000）
SLOW_SQL_WATCH_MS = 1000.0
#: 黄/红分界
SLOW_SQL_SEVERE_MS = 5000.0

KIND_FINE = "fine"        # 青
KIND_NOTICE = "notice"    # 黄
KIND_SEVERE = "severe"    # 红
KIND_UNKNOWN = "unknown"  # 灰（max_ms 不可得）

def slow_query_tier(max_ms) -> str: ...
```

### 7.2 分档数字与理由

| 档 | 区间（按 `max_ms`） | 色 | 运维含义 |
|---|---|---|---|
| `fine` | `< 1000ms` | 青 | 低于慢查询阈值（`DB_SLOW_SQL_DEFAULT_SECONDS = 1.0`）；正常不该出现，出现说明实例 `long_query_time` 被调过 |
| `notice` | `[1000ms, 5000ms)` | 黄 | 慢，用户可感知 |
| `severe` | `≥ 5000ms` | 红 | 严重，可能触发超时 / 连接池耗尽 |

**青/黄分界不引入新数字**（直接沿用 `DB_SLOW_SQL_DEFAULT_SECONDS`）；**`5s` 是唯一新增数字**，
按 AGENTS.md §4.4「新增展示型指标不要顺手引入新阈值」的要求，登记在**唯一来源模块**并写入
[数据库巡检设计文档](../2026-09-11-database-metrics-monitoring-design.md) §7。

### 7.3 两条必须写进口径说明的警告

1. **MySQL 的 `max_ms` 是 `MAX_TIMER_WAIT`** —— 实例**启动以来累计窗口**内的最慢一次（AGENTS.md §4.6）。
   故一条历史尖峰会让该 digest **长期挂红**。**这正是趋势列存在的意义**：区分"老尖峰、现已恢复"与"正在变坏"。
2. **Doris 的窗口是 `audit_log` 近 7 天**（`DB_DORIS_SLOW_SQL_LOOKBACK_DAYS`），且**不提供 `avg_ms` / `rows_sent`** ——
   报告如实显示 `-`，**不冒充 `0`**（AGENTS.md §4.3）。

### 7.4 `iims/core/slow_sql_view.py`（展示模型，两端唯一共享物）

```python
def build_slow_sql_view(entries, trend_map=None, *, top_n=DB_SLOW_SQL_TOP_N) -> dict:
    """把 SlowSqlEntry 列表装配成两端共用的展示模型（纯函数，不碰 DB / 网络）。
    ...
    """
    return {
        "summary": {"severe": 3, "notice": 5, "worst_ms": 12300.0, "total_count": 1234},
        "top_n": [...],          # 前 top_n 条（默认 10）—— 展开
        "rest":  [...],          # 其余 —— 折叠
        "total": 8,
    }
```

单行（`top_n` / `rest` 中的元素）契约：

| 键 | 说明 |
|---|---|
| `instance_id` | 实例 id（**uuid 字符串**）—— 汇总页跳详情页用 |
| `instance_name` | 实例名 —— 汇总页「实例」列（修缺陷 4；`list_by_project` 侧填充） |
| `sql_short` | 列表里显示的截断模板 |
| `sql_full` | 完整模板（tooltip / 复制按钮用） |
| `schema` | 库名，空则为 `-` |
| `tier` | `slow_query_tier(max_ms)` 的结果 |
| `max_ms` / `avg_ms` / `count` | 原始数值（供两端各自格式化，**不预格式化数字**） |
| `max_text` / `avg_text` / `count_text` | `slow_sql_format` 的格式化结果（`0 → "-"`） |
| `rows_text` | **合并列**：`"890K / 100"`（扫描 / 返回） |
| `seen_text` | **合并列**：`"09-01 → 09-27"`（首次 → 最近） |
| `trend` | `{"status": "up"\|"down"\|"new"\|"same", "delta_pct": 30.0, "prev_max_ms": 9461.0}` |

**`trend` 判定**（纯函数，唯一口径）：取 `trend_map[sql_digest]` 的 `prev_max_ms`；
无历史 → `new`；`delta_pct = (max_ms - prev_max_ms) / prev_max_ms * 100`；`> 0` → `up`，`< 0` → `down`，`== 0` → `same`。

> **TopN 说明**：采集端已限流 10 条/实例（§2.1），故**实例级**的 `rest` 恒为空；
> "Top10 展开、其余折叠"实际作用于**项目级汇总**（跨实例聚合后才可能 >10），见 §8.2。
>
> `top_n` 的默认值**复用**采集常量 `DB_SLOW_SQL_TOP_N`（=10），**不引入新的展示数字** ——
> 与 §7.2 只新增 `5s` 一个数字的口径一致（AGENTS.md §4.4）。

---

## 8. W3 —— 两端渲染

### 8.1 巡检日报 HTML（`iims/core/report.py`）

- 慢 SQL 段改为调用 `build_slow_sql_view()`，按 `tier` 输出 CSS class（`slow-fine` / `slow-notice` / `slow-severe`）；
- 新增**段内汇总条**（`summary`：红 N 条 / 黄 N 条 / 最慢 X）；
- SQL 用 **CSS-only** 的 `<details>`/`<summary>` 折叠（**不依赖 JS** —— 日报要发飞书/邮件，脚本会被剥离）；
- SQL 全文放 `title` 属性（离线报告无法用 JS tooltip，`title` 是唯一可靠手段）；
- **合并列**按 §7.4 的 `rows_text` / `seen_text` 渲染；
- 保留既有的"数据源口径"说明段（`report.py:889-894`），并补 §7.3 的两条警告。

### 8.2 Web 监控页（`iims_server/web/templates/`）

- `slow_sql.html.j2`（项目级汇总）：顶部**汇总条** + 阶梯色 + **Top10 展开 / 其余折叠** + SQL hover/复制；
  实例下拉与时间范围筛选**接上真实请求**（现状是空事件监听器，`slow_sql.html:92-94`）；
- `slow_sql_detail.html.j2`（单实例明细）：阶梯色 + 趋势列 + 分页保留；
- 两页消费**同一份** `build_slow_sql_view()` 输出，markup 走 Tailwind 类，与日报 CSS class **语义同名**
  （`fine`/`notice`/`severe`）以便口径对照。

### 8.3 DAO 修复（`iims_server/dao/slow_sql_history.py`）

- `list_by_project()` **真正按 `sql_digest` 聚合**：`MAX(max_ms)` 作排序依据、`SUM(count)` 作累计、补 `instance_name`
  （从 `db_instance` 取，注意 scope 约束）—— 修掉 §3.4 的三列恒 `-` 与跨轮次重复；
- 新增 `trend_for_digest(sql_digest, project_id, days=30, conn)`：返回 `{"prev_max_ms": float | None}`，
  查询失败返回 `None`（单向降级）；
- 键名与模板**对齐并加回归用例**（§9）。

---

## 9. 错误处理（照抄仓库既有立场）

| 情形 | 处理 |
|---|---|
| `trend_map` 缺失 / 该 digest 无历史 | `trend.status = "new"`，**不报错** |
| `slow_sql_history` 为空（刚上线） | 趋势列整体退化为「首次出现」，报告照常出 |
| `trend_for_digest` 查询异常 | 捕获后返回 `None`，**不影响本轮结论**（AGENTS.md §4.2 单向降级） |
| 实例连不上 / 采不到慢 SQL | 现状不变：走 `messages`，整轮结论不受影响 |
| 某条 entry 字段缺失 | `slow_sql_format` 的 `-` 语义兜住（既有约定，不改） |
| 归档线程失败 | 现状不变：静默忽略（`executor.py:839`），不影响巡检结果 |

**不引入任何新失败路径**：趋势是**附加信息**，拿不到就少一列，绝不让报告渲染失败。

---

## 10. 测试策略（全部离线，AGENTS.md §2 第 2 条）

| 用例 | 内容 |
|---|---|
| `test_slow_sql_thresholds.py`（新） | 三档边界：999/1000/4999/5000ms 各命中哪档；`max_ms=0`/`None` → `unknown` |
| `test_slow_sql_view.py`（新） | 趋势 up/down/new/same 判定与 `delta_pct` 计算；合并列文本；`top_n`/`rest` 拆分（≤10 / >10）；`0 → "-"` 不被破坏 |
| `test_server_slow_sql_history.py`（改） | **形状一致性守卫**：`_db_instance_detail()` 含 `id`；真实形状下 `archive_entries` 写出 ≥1 行（钉死缺陷 1）；fixture 改真实 uuid |
| `test_server_slow_sql_api.py`（改） | **回归守卫**：汇总页三列不再渲染为 `-`；同一 digest 聚合后只出一行；uuid 实例的详情页 200（钉死缺陷 2） |
| `test_report_slow_sql.py`（新） | 报告 HTML 快照：分档 class 出现、`<details>` 折叠结构、SQL 全文在 `title` |

**不做**：不连真实数据库、不发真实网络请求、不用真实实例（AGENTS.md §2 第 2 条）。

---

## 11. 文件清单

| 文件 | 变更 | 说明 |
|---|---|---|
| `iims/core/slow_sql_thresholds.py` | 新增 | 分档阈值唯一来源 |
| `iims/core/slow_sql_view.py` | 新增 | 展示模型装配（纯 stdlib） |
| `iims/core/report.py` | 修改 | 慢 SQL 段消费展示模型 + CSS 分档 + 折叠 |
| `iims_server/executor.py` | 修改 | `_db_instance_detail` 补 `id` |
| `iims_server/migrations.py` | 修改 | v16：`instance_id` INTEGER → TEXT |
| `iims_server/dao/slow_sql_history.py` | 修改 | 聚合修复、补 `instance_name`、`trend_for_digest()` |
| `iims_server/web/routes_slow_sql.py` | 修改 | 去 `int()`、传展示模型、scope 校验 |
| `iims_server/web/templates/slow_sql.html.j2` | 修改 | 汇总页重设计 |
| `iims_server/web/templates/slow_sql_detail.html.j2` | 修改 | 明细页重设计 |
| `docs/2026-09-11-database-metrics-monitoring-design.md` | 修改 | §7 登记 5s 展示阈值；§6 补口径警告 |
| `tests/test_slow_sql_thresholds.py` | 新增 | 分档边界 |
| `tests/test_slow_sql_view.py` | 新增 | 展示模型口径 |
| `tests/test_report_slow_sql.py` | 新增 | 报告快照 |
| `tests/test_server_slow_sql_history.py` | 修改 | fixture 真实化 + 守卫 |
| `tests/test_server_slow_sql_api.py` | 修改 | 回归守卫 |

> **不需要**改 `pyproject.toml`（方案 C 零依赖变更），**不需要**改 `AGENTS.md` §2 第 1 条。

---

## 12. 边界与不变量

1. **不改采集口径** —— `core/db_checkers.py` 不动；MySQL 累计快照 / Doris 近 7 天窗口语义不变（AGENTS.md §4.6）。
2. **不改 `0 = 不可得 → 「-」`** —— 统一走 `slow_sql_format`（AGENTS.md §4.3）。
3. **不改 `verdict` 语义** —— 阶梯色只是**展示分档**，**不参与** `verdict` 计算；慢 SQL 不影响实例红黄结论。
4. **分档阈值唯一来源** —— 只许在 `slow_sql_thresholds.py` 定义；页面/报告**都不许**再写一套 1000/5000
   （同 AGENTS.md §4.4 对 `host_thresholds` 的要求）。
5. **core 不 import `iims_server`** —— 方向单向（AGENTS.md §2 第 1 条），**不引入 Jinja2 等新依赖**。
6. **scope 优先** —— 新增/修改的 DAO 查询若涉及项目作用域，`scope` 必须是**第一个位置参数且无默认值**
   （AGENTS.md §2 第 9 条）。
7. **报告自包含** —— 日报 HTML 内联 CSS、**不依赖 JS**（`<details>` 是原生 HTML5，无脚本也能折叠）。
8. **归档失败不影响巡检** —— 维持 `executor.py:839` 的静默忽略。

---

## 13. 非目标与后续（YAGNI）

### 13.1 本次不做

- **Sub-B：Doris 慢 SQL 指标补全**（采集层）—— 用户已确认另起一轮。
  范围：`audit_log` 侧补 `count` / 行数等可得指标，并同步采集口径设计文档 §6。
- **`sparkline` 曲线趋势** —— 用户明确选择"箭头 + 涨跌%"的 compact 方案。
- **SQL 语法高亮 / pygments** —— 用户选择"折叠 + tooltip + 复制"，不做高亮。
- **慢 SQL 导出 CSV / Excel** —— 不在本次范围。
- **桌面端 `_build_slow_sql_panel`** —— v1.0 起冻结，只修 bug。

### 13.2 后续可选

- 趋势告警（同一 digest 连续 N 轮上升 → 纳入飞书通知，复用 `notify.py` 的"只报忧"口径）；
- 跨实例 SQL 指纹聚类（当前 digest 是归一化模板文本，跨 MySQL 版本可能漂移）。
