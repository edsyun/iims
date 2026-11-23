# 服务端慢 SQL 监控功能设计

> 本文是 `AGENTS.md` 的子文档。桌面端已有"慢 SQL Top10"可折叠面板（`iims/ui/main_window.py::_build_slow_sql_panel`），但服务端 Web 层对慢 SQL **零处理** — 数据藏在 `item_result.detail_json` 里但无处查看。本设计为服务端新增慢 SQL 监控页面与 API。

---

## 1. 现状分析

### 1.1 已有能力

- **采集层**：`iims/core/db_checkers.py` 已实现 MySQL（`performance_schema.events_statements_summary_by_digest`）和 Doris（`__internal_schema.audit_log`）慢 SQL 采集，结果存入 `SlowSqlEntry` 数据模型
- **持久化**：巡检轮次完成后，慢 SQL 明细作为 `detail_json` 中 `slow_queries` 数组的一部分写入 `item_result` 表
- **桌面端**：`main_window.py` 有完整的"慢 SQL Top10"可折叠面板，选中数据库实例后在下方显示

### 1.2 缺失能力

- **服务端 Web 层**：没有慢 SQL 相关的页面、API 或路由
- **历史浏览**：巡检报告 HTML 中可见慢 SQL，但无法在 Web 端按实例/轮次浏览历史
- **聚合分析**：无法跨轮次统计某条 SQL 的执行频率趋势

### 1.3 数据流现状

```
巡检执行 → core/db_checkers._collect_mysql_slow_queries()
         → SlowSqlEntry 列表
         → executor._save_results() 写入 item_result.detail_json['slow_queries']
         → 报告重建时从 item_result 还原（仅报告预览用）
```

**问题**：慢 SQL 数据在 `item_result.detail_json` 中，但没有独立查询入口。

---

## 2. 需求范围

- **数据库类型**：仅 MySQL（Doris 审计日志暂不暴露）
- **展示粒度**：项目级汇总 + 单实例历史明细（两者都要）
- **存储策略**：混合方案 — 近期轮次（30 天内）从 `item_result` 实时提取，超过 30 天的归档到独立表

---

## 3. 数据模型

### 3.1 新建表 `slow_sql_history`

```sql
CREATE TABLE slow_sql_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id),
    project_id    TEXT    NOT NULL,
    instance_id   INTEGER NOT NULL REFERENCES db_instance(id),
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

CREATE INDEX idx_ssh_run       ON slow_sql_history(run_id);
CREATE INDEX idx_ssh_instance  ON slow_sql_history(instance_id);
CREATE INDEX idx_ssh_digest    ON slow_sql_history(sql_digest);
```

### 3.2 字段说明

| 字段 | 类型 | 说明 |
|---|---|---|
| `sql_digest` | TEXT | 完整归一化 SQL 模板（不做截断），用于跨轮次聚合分析 |
| `sql_template` | TEXT | 截断后的可读 SQL 模板（≤200 字符，与 `core/db_checkers.py::_shorten()` 一致），用于列表展示 |
| `schema_name` | TEXT | 数据库 schema 名（可为空） |
| `count` | INTEGER | 执行次数（MySQL `COUNT_STAR`） |
| `avg_ms` | REAL | 平均耗时（毫秒；MySQL `AVG_TIMER_WAIT` 换算） |
| `max_ms` | REAL | 最慢耗时（毫秒；MySQL `MAX_TIMER_WAIT` 换算） |
| `rows_examined` | INTEGER | 扫描行数（MySQL `SUM_ROWS_EXAMINED`） |
| `rows_sent` | INTEGER | 返回行数（MySQL `SUM_ROWS_SENT`；Doris 不可用，保持 0） |
| `first_seen` | TEXT | 首次出现时间（ISO 时间戳文本） |
| `last_seen` | TEXT | 最近一次出现时间（ISO 时间戳文本） |
| `collected_at` | TEXT | 巡检完成时间戳（用于"30 天分界"判断） |

### 3.3 索引说明

- `idx_ssh_run`：按轮次查询（重建报告时用）
- `idx_ssh_instance`：按实例查询（单实例历史明细页用）
- `idx_ssh_digest`：按 SQL 模板聚合（汇总页去重用）

---

## 4. 数据库迁移

在 `iims_server/migrations.py` 末尾追加迁移：

```python
_M0015_SLOW_SQL_HISTORY = """
CREATE TABLE IF NOT EXISTS slow_sql_history (
    ...  -- 见 §3.1
);
CREATE INDEX IF NOT EXISTS idx_ssh_run ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest ON slow_sql_history(sql_digest);
"""
```

注册到 `_MIGRATIONS` 列表末尾，执行 `iims-server upgrade` 时自动应用。

---

## 5. 异步写入机制

### 5.1 写入时机

巡检轮次完成后，通过 FastAPI 的 `BackgroundTasks` 将慢 SQL 明细异步写入 `slow_sql_history` 表。

```python
# executor.py 中，_save_results() 完成后：
background_tasks.add_task(_archive_slow_sql, run_id, project_slug)
```

### 5.2 写入逻辑

```python
def _archive_slow_sql(run_id: int, project_slug: str) -> None:
    """从 item_result 提取慢 SQL 明细，写入 slow_sql_history。"""
    conn = sqlite3.connect(paths.data_dir() / "iims.db")
    try:
        conn.row_factory = sqlite3.Row
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            instance_id = detail.get("instance", {}).get("id")
            if not instance_id:
                continue
            for entry in (detail.get("slow_queries") or []):
                conn.execute(
                    "INSERT INTO slow_sql_history(run_id, project_id, instance_id, "
                    "sql_digest, sql_template, schema_name, count, avg_ms, max_ms, "
                    "rows_examined, rows_sent, first_seen, last_seen, collected_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id, project_slug, instance_id,
                        entry.get("sql_template", ""),  # sql_digest: 完整归一化 SQL（不做截断）
                        (lambda t: t[:199] + "…" if len(t) > 200 else t)(entry.get("sql_template", "")),  # sql_template: ≤200 字符截断版
                        entry.get("schema", ""),
                        entry.get("count", 0),
                        entry.get("avg_ms", 0.0),
                        entry.get("max_ms", 0.0),
                        entry.get("rows_examined", 0),
                        entry.get("rows_sent", 0),
                        entry.get("first_seen"),
                        entry.get("last_seen"),
                        row["finished_at"] or datetime.now().isoformat(),
                    ),
                )
        conn.commit()
    except Exception:  # noqa: BLE001 — 写入失败静默忽略，不影响巡检结果
        pass
    finally:
        conn.close()
```

### 5.3 容错策略

- 写入失败**静默忽略**（不影响巡检结果和报告生成）
- 不重试（异步写入是"尽力而为"，失败就跳过）
- 巡检接口正常返回后执行，不阻塞主流程

---

## 6. DAO 层

新建 `iims_server/dao/slow_sql_history.py`：

| 函数 | 参数 | 返回值 | 说明 |
|---|---|---|---|
| `archive_entries(run_id, project_slug, conn)` | 轮次 ID、项目 slug、连接 | `None` | 将指定轮次的慢 SQL 明细写入 `slow_sql_history` |
| `list_by_project(project_id, since=None, conn)` | 项目 ID、可选起始时间、连接 | `list[dict]` | 项目级汇总：所有实例的慢 SQL 按最慢耗时排序 |
| `list_by_instance(project_id, instance_id, since=None, page=1, page_size=50, conn)` | 项目 ID、实例 ID、分页参数、连接 | `list[dict]` | 单实例历史明细（分页） |
| `recent_entries_from_item_result(run_id, conn)` | 轮次 ID、连接 | `list[dict]` | 从 `item_result.detail_json` 提取近期慢 SQL（30 天内） |
| `archived_entries_from_history(project_id, since=None, conn)` | 项目 ID、可选起始时间、连接 | `list[dict]` | 从 `slow_sql_history` 表查询远期数据 |

### 6.1 近期/远期合并策略

```python
def list_by_project(project_id, since=None, conn):
    """项目级汇总：合并近期（item_result）和远期（slow_sql_history）数据。"""
    cutoff = (datetime.now() - timedelta(days=30)).isoformat()

    # 近期：从 item_result 实时提取
    recent = _recent_entries_from_item_result(project_id, since or cutoff, conn)

    # 远期：从 slow_sql_history 表查询
    archived = _archived_entries_from_history(project_id, since or cutoff, conn)

    # 合并去重（按 run_id + sql_digest 去重），按 max_ms 降序
    return _merge_and_sort(recent, archived)
```

**去重键**：`(run_id, sql_digest)` — 同一轮次同一条 SQL 只保留一份。

### 6.2 汇总页聚合逻辑

汇总页按 `sql_digest` 分组，取最大 `max_ms` 作为排序依据：

```sql
SELECT sql_digest, MAX(max_ms) AS max_ms, SUM(count) AS total_count, ...
FROM slow_sql_history
WHERE project_id = ? AND collected_at >= ?
GROUP BY sql_digest
ORDER BY max_ms DESC
LIMIT ? OFFSET ?
```

---

## 7. Web API 与页面

### 7.1 路由设计

| 路由 | 方法 | 功能 | 权限 |
|---|---|---|---|
| `/projects/{project_id}/slow-sql` | GET | 项目级汇总页面 | `VIEW_REPORTS` |
| `/projects/{project_id}/slow-sql.json` | GET | 项目级汇总 JSON API | `VIEW_REPORTS` |
| `/projects/{project_id}/slow-sql/{instance_id}` | GET | 单实例历史明细页面 | `VIEW_REPORTS` |
| `/projects/{project_id}/slow-sql/{instance_id}.json` | GET | 单实例历史明细 JSON API | `VIEW_REPORTS` |

### 7.2 路由注册

新建 `iims_server/web/routes_slow_sql.py`，在 `app.py` 中注册到路由列表末尾（不与现有路由冲突）。

### 7.3 项目级汇总页面

**布局：**

```
┌─────────────────────────────────────────────────────┐
│  慢 SQL 监控 · [项目名]                              │
├─────────────────────────────────────────────────────┤
│  [数据库实例下拉选择器]  [时间范围: 最近7天/30天/全部] │
├───────────────────────┬─────────────────────────────┤
│  汇总列表              │  右侧面板（选中后显示）      │
│                       │                              │
│  SQL 模板             │  实例: MySQL-订单库          │
│  ──────────────────   │  最慢: 12.3s               │
│  SELECT * FROM ...    │  累计执行: 1,234 次        │
│  最慢 12.3s           │                              │
│  执行 567 次          │  ────────────────────────   │
│  扫描 890K 行         │  历史明细:                   │
│                       │  ────────────────────────   │
│  SQL 模板             │  日期       最慢    次数    │
│  ──────────────────   │  2026-01-15  12.3s   567    │
│  SELECT id FROM ...   │  2026-01-14  8.7s    234    │
│  最慢 8.7s            │  2026-01-13  5.2s    123    │
│  ...                  │  ...                       │
│  (按最慢耗时降序)     │                              │
└───────────────────────┴─────────────────────────────┘
```

**交互：**
- 顶部：数据库实例下拉选择器（可选"全部"）、时间范围筛选器（最近 7 天 / 30 天 / 全部）
- 左侧：汇总列表，按最慢耗时降序排列
- 右侧：选中某条 SQL 后显示该实例的历史明细（按 `collected_at` 排序）

### 7.4 单实例历史明细页面

**布局：**

```
┌─────────────────────────────────────────────────────┐
│  慢 SQL 监控 · [项目名] · [实例名]                  │
├─────────────────────────────────────────────────────┤
│  [时间范围: 最近7天/30天/全部]                      │
├─────────────────────────────────────────────────────┤
│  历史明细（分页，每页 50 条）                         │
│                                                     │
│  日期         最慢     平均    次数    扫描行数      │
│  ────────────────────────────────────────────────   │
│  2026-01-15  12.3s    8.5s   567     890K          │
│  2026-01-14   8.7s    5.2s   234     345K          │
│  2026-01-13   5.2s    3.1s   123     178K          │
│  ...                                              │
│                                                     │
│  < 上一页  1  2  3  4  5  下一页 >                  │
└─────────────────────────────────────────────────────┘
```

**交互：**
- 点击左侧汇总列表中的某条 SQL，右侧面板显示该实例的历史明细

### 7.5 JSON API

**汇总 API 响应格式：**

```json
{
  "total": 42,
  "page": 1,
  "page_size": 50,
  "items": [
    {
      "sql_digest": "SELECT * FROM orders WHERE id = ?",
      "sql_template": "SELECT * FROM orders WHERE id = 12345",
      "max_ms": 12300.0,
      "avg_ms": 8500.0,
      "total_count": 1234,
      "total_rows_examined": 890000,
      "last_seen": "2026-01-15T14:30:00",
      "instance_name": "MySQL-订单库",
      "schema_name": "orders_db"
    }
  ]
}
```

**单实例 API 响应格式：**

```json
{
  "total": 150,
  "page": 1,
  "page_size": 50,
  "items": [
    {
      "run_id": 42,
      "collected_at": "2026-01-15T14:30:00",
      "sql_template": "SELECT * FROM orders WHERE id = 12345",
      "max_ms": 12300.0,
      "avg_ms": 8500.0,
      "count": 567,
      "rows_examined": 890000,
      "rows_sent": 100
    }
  ]
}
```

---

## 8. 文件清单

| 文件 | 新增/修改 | 说明 |
|---|---|---|
| `iims_server/migrations.py` | 修改 | 追加 `_M0015_SLOW_SQL_HISTORY` 迁移 |
| `iims_server/dao/slow_sql_history.py` | 新增 | DAO 层：写入 + 查询（近期/远期合并） |
| `iims_server/web/routes_slow_sql.py` | 新增 | Web 路由：4 条路由（2 HTML + 2 JSON） |
| `iims_server/web/templates/slow_sql.html` | 新增 | 项目级汇总页面模板 |
| `iims_server/web/templates/slow_sql_detail.html` | 新增 | 单实例历史明细页面模板 |
| `iims_server/executor.py` | 修改 | `_save_results()` 后调用异步归档 |
| `iims_server/app.py` | 修改 | 注册 `routes_slow_sql` 路由 |
| `tests/test_server_slow_sql_history.py` | 新增 | DAO 层单元测试 |
| `tests/test_server_slow_sql_api.py` | 新增 | API 冒烟测试 |

---

## 9. 与现有代码的交互

### 9.1 与 `executor.py` 的关系

```python
# executor.py 中 _save_results() 完成后：
background_tasks = BackgroundTasks()
background_tasks.add_task(_archive_slow_sql, run_id, project_slug)
```

### 9.2 与 `item_results.py` 的关系

- `recent_entries_from_item_result()` 复用 `list_for_run()` 从 `item_result` 提取数据
- 不修改 `item_results.py` 的任何现有函数

### 9.3 与 `core/db_checkers.py` 的关系

- 不修改 `core/db_checkers.py`
- 直接使用已有的 `SlowSqlEntry` 数据模型和 `_shorten()` 函数

### 9.4 与 `AGENTS.md` §2 第 1 条的关系

- 新文件 `iims_server/dao/slow_sql_history.py` 和 `iims_server/web/routes_slow_sql.py` 不 import Qt
- 通过 `grep` 守卫检查（同 AGENTS.md §2 第 1 条的现有规则）

---

## 10. 测试策略

### 10.1 单元测试：`test_server_slow_sql_history.py`

- 使用内存 SQLite（`sqlite3.connect(":memory:")`）
- 测试 `archive_entries()` 正确写入
- 测试 `list_by_project()` 近期/远期合并逻辑
- 测试 `list_by_instance()` 分页功能

### 10.2 冒烟测试：`test_server_slow_sql_api.py`

- 使用 FastAPI `TestClient`
- 测试 4 条路由的权限校验（无权限 → 403）
- 测试数据返回格式

### 10.3 集成到现有冒烟脚本

- `smoke_server.py` 中增加慢 SQL 页面访问检查
- 不触发真实巡检，仅验证页面可访问

### 10.4 约束遵循

- 不连真实数据库
- 不发真实网络请求
- 复用 `test_server_web_monitoring.py` 的夹具模式

---

## 11. 边界与不变量

1. **写入失败静默忽略** — 不影响巡检结果和报告生成
2. **不修改 `core/db_checkers.py`** — 复用已有采集逻辑
3. **不新增新的数据模型到 `core/`** — `SlowSqlEntry` 已存在，直接使用
4. **SQL 模板截断** — `sql_template` 字段 ≤200 字符，与 `_shorten()` 一致
5. **权限** — 所有路由走 `VIEW_REPORTS` 能力校验
6. **CSRF** — HTML 页面路由走 `check_csrf`，JSON API 不走（无 cookie 会话）

---

## 12. 后续扩展（YAGNI：本次不实现）

- Doris 审计日志慢 SQL 监控（本次仅 MySQL）
- SQL 模板趋势分析（执行频率上升/下降告警）
- 慢 SQL 导出功能（CSV / Excel）
- 桌面端"慢 SQL Top10"面板与服务端数据同步
