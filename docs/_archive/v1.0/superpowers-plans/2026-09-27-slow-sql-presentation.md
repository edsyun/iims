# 慢 SQL 展示重构（Sub-A）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修好慢 SQL 数据链路（当前归档永久为空、实例详情页必然 404），并把巡检日报 HTML 与 Web 监控页的慢 SQL 展示重设计为「分档配色 + 汇总条 + 趋势列 + TopN 折叠」。

**Architecture:** 逻辑与 markup 分离。新增 `iims/core/slow_sql_thresholds.py`（分档阈值唯一来源）与 `iims/core/slow_sql_view.py`（纯 stdlib 展示模型）作为**两端唯一共享物**；`core/report.py` 用内联 CSS 渲染它，`iims_server` 用 Jinja2/Tailwind 渲染它。**不引入任何新依赖**（否决 Jinja2 进 core：`iims/core/__init__.py:28` 会 import `report.py`，而 jinja2 只在 `server` extra，会让桌面端/CLI 的 `import iims.core` 直接 ImportError）。

**Tech Stack:** Python 3.11、SQLite、FastAPI + Jinja2（仅服务端）、pytest；`iims/core` 只允许标准库。

**Spec:** `docs/superpowers/specs/2026-09-27-slow-sql-presentation-design.md`

---

## 环境说明（先读这条）

本 checkout **没有** `.venv`（桌面端环境），只有 `.venv311`（服务端 3.11）。因此**所有命令一律用 `.venv311/bin/python`**：

```bash
.venv311/bin/python -m pytest tests/test_slow_sql_view.py -q
```

若你本地有 `.venv`，`iims/core` 的纯逻辑用例也可以在它下面跑（AGENTS.md §6）。**新增 Python 子包必须同步 `pyproject.toml` 的 `[tool.setuptools] packages`** —— 本计划不新增子包，故不动。

---

## 文件结构

| 文件 | 职责 |
|---|---|
| `iims/core/slow_sql_thresholds.py` | **新增**：分档阈值唯一来源（1000ms/5000ms），只有阈值与 `slow_query_tier()` |
| `iims/core/slow_sql_view.py` | **新增**：`build_slow_sql_view()` 把 `SlowSqlEntry` 列表装配成两端共用的展示模型；纯函数，不碰 DB/网络 |
| `iims/core/report.py` | **修改**：慢 SQL 段消费展示模型 + 分档 CSS class + `<details>` 折叠 |
| `iims_server/executor.py` | **修改**：`_db_instance_detail()` 补 `id` |
| `iims_server/migrations.py` | **修改**：追加 v16，`slow_sql_history.instance_id` INTEGER → TEXT |
| `iims_server/dao/slow_sql_history.py` | **修改**：按 `sql_digest` 聚合、补 `instance_name`、新增 `trend_for_digest()` |
| `iims_server/web/routes_slow_sql.py` | **修改**：去 `int()`、按 uuid 校验实例、传展示模型 |
| `iims_server/web/templates/slow_sql.html.j2` | **修改**：汇总页重设计 |
| `iims_server/web/templates/slow_sql_detail.html.j2` | **修改**：明细页重设计 |
| `tests/test_slow_sql_thresholds.py` | **新增**：分档边界 |
| `tests/test_slow_sql_view.py` | **新增**：展示模型口径 |
| `tests/test_report_slow_sql.py` | **新增**：报告 HTML 快照 |
| `tests/test_server_slow_sql_history.py` | **修改**：fixture 真实化 + 归档守卫 |
| `tests/test_server_slow_sql_api.py` | **修改**：三列/聚合/详情页回归守卫 |
| `docs/2026-09-11-database-metrics-monitoring-design.md` | **修改**：§7 登记 5s 展示阈值 |

---

# Phase W1 —— 数据链路修复（前置，必须先做完）

## Task 1: `_db_instance_detail()` 补 `id`

**为什么**：生产者不吐 `id`，消费者 `archive_entries` 却要求 `instance.get("id")` —— 导致 `slow_sql_history` 永久为空。这是**一切趋势数据的地基**。

**Files:**
- Modify: `iims_server/executor.py:690-702`
- Test: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 写失败用例**

在 `tests/test_server_slow_sql_history.py` 末尾追加：

```python
class TestInstanceDetailShape:
    """守卫：`_db_instance_detail()` 必须吐 `id`。

    真实生产者不吐 `id` ⇒ `archive_entries` 永远 `continue` ⇒ `slow_sql_history` 永久为空。
    这条用例是那个 bug 的回归守卫（fixture 曾用**手造**的 detail 掩盖了它）。
    """

    def test_db_instance_detail_includes_id(self):
        from iims_server.executor import _db_instance_detail

        class _Stub:
            id = "a" * 32
            name = "MySQL-订单库"
            kind = "mysql"
            host = "10.0.0.1"
            port = 3306
            username = "u"
            database = "orders_db"
            timeout_seconds = 5.0
            enabled = True
            note = ""

        detail = _db_instance_detail(_Stub())
        assert detail["id"] == "a" * 32

    def test_db_instance_detail_has_no_secret(self):
        """`id` 加进去了，但口令相关字段一个都不许有（该函数是白名单）。"""
        from iims_server.executor import _db_instance_detail

        class _Stub:
            id = "b" * 32
            name = "n"
            kind = "mysql"
            host = "h"
            port = 3306
            username = "u"
            database = "d"
            timeout_seconds = 5.0
            enabled = True
            note = ""
            password = "SuperSecret"
            password_enc = "enc-blob"

        detail = _db_instance_detail(_Stub())
        assert "password" not in detail
        assert "password_enc" not in detail
        assert "SuperSecret" not in json.dumps(detail, ensure_ascii=False)
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py::TestInstanceDetailShape -q
```

Expected: `test_db_instance_detail_includes_id` FAIL（`KeyError: 'id'`）；第二条 PASS。

- [ ] **Step 3: 改实现**

`iims_server/executor.py` 的 `_db_instance_detail()` 改为（在 docstring 里补一句为什么带 id）：

```python
def _db_instance_detail(instance) -> dict:
    """数据库实例的**展示字段**（白名单，绝不含口令）。

    `id` 是承重的：`dao/slow_sql_history.archive_entries()` 靠它把慢 SQL 挂到实例上，
    缺了它归档会**静默跳过所有行**（`slow_sql_history` 永远为空）。它是 uuid，不是秘密。
    """
    return {
        "id": instance.id,
        "name": instance.name,
        "kind": instance.kind,
        "host": instance.host,
        "port": instance.port,
        "username": instance.username,
        "database": instance.database,
        "timeout_seconds": instance.timeout_seconds,
        "enabled": instance.enabled,
        "note": instance.note,
    }
```

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -q
```

Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add iims_server/executor.py tests/test_server_slow_sql_history.py
git commit -m "fix: _db_instance_detail 补 id —— 慢 SQL 归档此前永远跳过所有行"
```

---

## Task 2: 迁移 v16 —— `slow_sql_history.instance_id` INTEGER → TEXT

**为什么**：`db_instance.id` 是 `TEXT`（uuid4 hex），而 `slow_sql_history.instance_id` 声明为 `INTEGER` —— 类型矛盾。生产表为空（Task 1 之前归档从未成功），所以迁移安全。

**Files:**
- Modify: `iims_server/migrations.py`（在 `_M0015_SLOW_SQL_HISTORY` 之后加 `_M0016_...`，并在 `MIGRATIONS` 元组末尾注册）
- Test: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 写失败用例**

```python
class TestMigrationV16:
    """守卫：`slow_sql_history.instance_id` 必须是 TEXT（与 `db_instance.id` 的 uuid 同型）。"""

    def test_instance_id_column_is_text(self, server_conn):
        rows = server_conn.execute("PRAGMA table_info(slow_sql_history)").fetchall()
        col_type = {r[1]: r[2] for r in rows}
        assert col_type["instance_id"] == "TEXT"

    def test_uuid_instance_id_round_trips(self, server_conn, server_project):
        """写入一个 32 位 uuid 实例 id，读回来必须**逐字相等**（INTEGER 亲和性会把它变味）。"""
        uuid_hex = "0123456789abcdef0123456789abcdef"
        server_conn.execute(
            "INSERT INTO slow_sql_history(run_id, project_id, instance_id, sql_digest, "
            "sql_template, collected_at) VALUES (?, ?, ?, ?, ?, ?)",
            (1, server_project.slug, uuid_hex, "SELECT 1", "SELECT 1", "2026-09-27T01:00:00"),
        )
        got = server_conn.execute(
            "SELECT instance_id FROM slow_sql_history WHERE sql_digest = 'SELECT 1'"
        ).fetchone()[0]
        assert got == uuid_hex

    def test_migrate_is_idempotent(self, server_conn):
        from iims_server import db

        assert db.migrate(server_conn) == db.SCHEMA_VERSION
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py::TestMigrationV16 -q
```

Expected: `test_instance_id_column_is_text` FAIL（实际是 `INTEGER`）；`test_uuid_instance_id_round_trips` FAIL（被存成数字/变味）。

- [ ] **Step 3: 加迁移**

`iims_server/migrations.py`：在 `_M0015_SLOW_SQL_HISTORY` 定义之后追加：

```python
# 0016：`slow_sql_history.instance_id` 的类型修正（INTEGER → TEXT）。
#
# 背景：0015 把 `instance_id` 声明成 INTEGER，但 `db_instance.id` 是 TEXT（`uuid.uuid4().hex`）。
# 类型对不上导致两件事：写入端存进去的值变味、读取端 `int(instance_id)` 对 uuid 抛 ValueError。
#
# 生产环境该表**必为空**（0015 归档因缺 id 从未成功过），所以 `INSERT ... SELECT` 实际是空操作。
# 两条 SQLite 约束决定了这里的写法（写错会静默出错或让升级回滚）：
# 1. **不能在迁移里改 `PRAGMA foreign_keys`** —— `db.connect` 设了 ON，而 `_wrap` 把每个迁移
#    包在 BEGIN/COMMIT 里，SQLite 规定事务中改该 pragma 是**静默 no-op**；
# 2. 因此重建表时外键**始终生效**，`INSERT` 必须自带**孤儿过滤**：让解析不到实例的行被丢掉，
#    而不是让整个升级事务回滚。
_M0016_SLOW_SQL_INSTANCE_TEXT = """
CREATE TABLE slow_sql_history_v16 (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES inspection_run(id),
    project_id    TEXT    NOT NULL,
    instance_id   TEXT    NOT NULL REFERENCES db_instance(id),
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
    WHERE instance_id IN (SELECT id FROM db_instance);
DROP TABLE slow_sql_history;
ALTER TABLE slow_sql_history_v16 RENAME TO slow_sql_history;
CREATE INDEX IF NOT EXISTS idx_ssh_run      ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest   ON slow_sql_history(sql_digest);
"""
```

在 `MIGRATIONS` 元组**末尾**（`Migration(15, ...)` 之后）追加：

```python
    Migration(
        16,
        "slow_sql_instance_text",
        _wrap(16, "slow_sql_instance_text", _M0016_SLOW_SQL_INSTANCE_TEXT),
    ),
```

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -q
.venv311/bin/python -m pytest tests/test_server_db.py tests/test_server_cli.py -q
```

Expected: 全部 PASS（`SCHEMA_VERSION` 自动变 16，既有用例读的是 `db.SCHEMA_VERSION` 而非硬编码 15）。

- [ ] **Step 5: 提交**

```bash
git add iims_server/migrations.py tests/test_server_slow_sql_history.py
git commit -m "fix: 迁移 v16 —— slow_sql_history.instance_id 改 TEXT，与 db_instance.id 的 uuid 同型"
```

---

## Task 3: 路由去 `int(instance_id)`，改按 uuid 校验实例

**为什么**：`routes_slow_sql.py:88` 的 `int(instance_id)` 对 32 位 uuid 抛 `ValueError` ⇒ 每个真实实例的详情页都 404。

**Files:**
- Modify: `iims_server/web/routes_slow_sql.py:74-137`
- Test: `tests/test_server_slow_sql_api.py`

- [ ] **Step 1: 写失败用例**

在 `tests/test_server_slow_sql_api.py` 追加（该文件已有 FastAPI 夹具模式，沿用其 `prepared` 风格）：

```python
class TestInstanceDetailRouteWithUuid:
    """守卫：真实 uuid 实例 id 的详情页必须 200（此前 `int(uuid)` 必然 404）。"""

    def test_detail_page_accepts_uuid(self, prepared):
        client, slug, instance_ids = prepared
        resp = client.get(f"/projects/{slug}/slow-sql/{instance_ids[0]}")
        assert resp.status_code == 200

    def test_detail_json_accepts_uuid(self, prepared):
        client, slug, instance_ids = prepared
        resp = client.get(f"/projects/{slug}/slow-sql/{instance_ids[0]}.json")
        assert resp.status_code == 200
        assert resp.json()["total"] >= 0

    def test_unknown_uuid_is_404(self, prepared):
        client, slug, _ = prepared
        resp = client.get(f"/projects/{slug}/slow-sql/{'f' * 32}")
        assert resp.status_code == 404
```

> `prepared` 夹具若该文件尚未定义，从 `tests/test_server_db_tools.py:37-68` 照搬其形状
> （`server_app` 给 `(app, master_key)`，`all_scope()` 建项目与实例，返回 `(client, slug, [实例 id])`）。

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py::TestInstanceDetailRouteWithUuid -q
```

Expected: 前两条 FAIL（404，因为 `int(uuid)` 抛错）；第三条 PASS。

- [ ] **Step 3: 改路由**

`iims_server/web/routes_slow_sql.py`：删掉两处 `int(instance_id)` 解析，改为按字符串校验。

`slow_sql_detail_page` 函数体改为：

```python
@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_page(
    request: Request,
    project_id: str,
    instance_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """单实例历史明细页面。

    实例 id 是 **uuid 字符串**（`db_instance.id` 是 TEXT），**不做 int() 解析**。
    越权（`PermissionError` → app 层全局 404）与"不存在"必须是**同一张页**
    （约定见 `routes_instances.py:123-125`）。
    """
    from ..dao.slow_sql_history import list_by_instance

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    instance = instances_dao.get(scope, conn, project_id, instance_id)
    if instance is None:
        return render(request, "404.html", status=404)

    instances = instances_dao.list_for_project(scope, conn, project_id)
    data = list_by_instance(project_id, instance_id, conn=conn)
    return render(
        request,
        "slow_sql_detail.html",
        project=project,
        projects=projects,
        instances=instances,
        selected_instance_id=instance_id,
        data=data,
    )
```

`slow_sql_detail_json` 同样去掉 `int()`：

```python
@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}.json", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_json(
    project_id: str,
    instance_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """单实例历史明细 JSON API（实例 id 是 uuid 字符串）。"""
    from ..dao.slow_sql_history import list_by_instance

    if instances_dao.get(scope, conn, project_id, instance_id) is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=404, detail="实例不存在")

    return list_by_instance(
        project_id, instance_id, since=since, page=page, page_size=page_size, conn=conn
    )
```

- [ ] **Step 4: 同步 DAO 签名**

`iims_server/dao/slow_sql_history.py` 中 `list_by_instance(project_id, instance_id, ...)` 与
`_archived_entries_for_instance` / `_recent_entries_for_instance` 的 `instance_id: int` 类型注解改为 `str`，
且 `_recent_entries_for_instance` 的过滤 `if instance.get("id") != instance_id: continue` 现在能命中真实值
（Task 1 已让 detail 带 `id`）。

- [ ] **Step 5: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py -q
```

Expected: 全部 PASS。

- [ ] **Step 6: 提交**

```bash
git add iims_server/web/routes_slow_sql.py iims_server/dao/slow_sql_history.py tests/test_server_slow_sql_api.py
git commit -m "fix: 慢 SQL 详情路由按 uuid 取实例，去掉 int() 解析导致的必然 404"
```

---

## Task 4: 测试 fixture 真实化 + 归档守卫

**为什么**：现有 fixture 手造 `{"id": <int>}` 且插 `db_instance` 不传 id，断言了一个**生产不存在的世界**（16 passed 的假信心）。

**Files:**
- Modify: `tests/test_server_slow_sql_history.py:85-156`（`_insert_test_data`）

- [ ] **Step 1: 改写 fixture**

把 `_insert_test_data` 改为**用真实生产者**产出 detail、并给实例一个**真实 uuid**：

```python
def _insert_test_data(conn: sqlite3.Connection) -> tuple[str, str, int]:
    """插入测试数据，返回 (project_slug, instance_id, run_id)。

    实例 id 用**真实形状**（32 位 uuid hex），detail 用**真实生产者** `_db_instance_detail()` 产出
    —— 不再手造 `{"id": ...}`。手造会掩盖"生产者不吐 id"这个 bug（历史上正是如此）。
    """
    from iims_server.executor import _db_instance_detail

    project_slug = "test-project"
    instance_id = "0123456789abcdef0123456789abcdef"

    conn.execute(
        "INSERT INTO project(id, slug, name) VALUES (?, ?, ?)",
        ("proj-001", project_slug, "测试项目"),
    )
    conn.execute(
        "INSERT INTO db_instance(id, project_id, name, kind, host, port, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (instance_id, project_slug, "MySQL-订单库", "mysql", "10.0.0.1", 3306,
         "2026-09-27T00:00:00", "2026-09-27T00:00:00"),
    )

    now = datetime.now().isoformat(timespec="seconds")
    recent = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")

    conn.execute(
        "INSERT INTO inspection_run(project_slug, status, started_at, finished_at) VALUES (?, ?, ?, ?)",
        (project_slug, "ok", recent, now),
    )
    run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    slow_queries = [
        {
            "sql_template": "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'",
            "schema": "orders_db", "count": 567, "avg_ms": 8500.0, "max_ms": 12300.0,
            "rows_examined": 890000, "rows_sent": 100,
            "first_seen": recent, "last_seen": now,
        },
        {
            "sql_template": "SELECT id FROM users WHERE email = 'test@example.com'",
            "schema": "users_db", "count": 234, "avg_ms": 3200.0, "max_ms": 5600.0,
            "rows_examined": 345000, "rows_sent": 50,
            "first_seen": recent, "last_seen": now,
        },
    ]

    class _Stub:
        id = instance_id
        name = "MySQL-订单库"
        kind = "mysql"
        host = "10.0.0.1"
        port = 3306
        username = "u"
        database = "orders_db"
        timeout_seconds = 5.0
        enabled = True
        note = ""

    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, "db", 0, "MySQL-订单库", "订单系统", "ok",
            json.dumps(
                {"instance": _db_instance_detail(_Stub()), "slow_queries": slow_queries},
                ensure_ascii=False,
            ),
        ),
    )
    return project_slug, instance_id, run_id
```

- [ ] **Step 2: 加归档守卫用例**

```python
class TestArchiveEndToEnd:
    """守卫：**真实形状**的 item_result 必须能被归档出 ≥1 行。

    这条用例钉死"生产者不吐 id ⇒ 归档永远为空"这个 bug（此前用手造 detail 掩盖了它）。
    """

    def test_real_shape_is_archived(self):
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()
        assert len(rows) == 2, "真实形状下归档必须写出 2 行（此前恒为 0）"
        assert {r["instance_id"] for r in rows} == {instance_id}
        conn.close()
```

- [ ] **Step 3: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -q
```

Expected: 全部 PASS（Task 1/2 已修好链路，故真实形状现在能归档）。

- [ ] **Step 4: 提交**

```bash
git add tests/test_server_slow_sql_history.py
git commit -m "test: 慢 SQL fixture 改用真实 uuid 与真实生产者形状，加归档守卫"
```

---

## Task 5: DAO 聚合修复（三列恒 `-` + 跨轮次重复）

**为什么**：`slow_sql.html:56-58` 读 `total_count` / `total_rows_examined` / `instance_name`，DAO 从不产出这三个键 ⇒ 三列恒为 `-`；且 `list_by_project` 未按 `sql_digest` 聚合 ⇒ 同一条 SQL 跨轮次重复成多行。

**Files:**
- Modify: `iims_server/dao/slow_sql_history.py`（`list_by_project`、`_merge_and_sort`）
- Test: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 写失败用例**

```python
class TestListByProjectAggregation:
    """守卫：项目级汇总必须按 sql_digest 聚合，并补齐模板要读的键。"""

    def test_same_digest_across_runs_collapses_to_one_row(self):
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        # 第二轮：同一条 SQL 再出现一次
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "SELECT run_id, kind, ordinal, name, system, verdict, detail_json FROM item_result"
        )
        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, conn=conn)
        digests = [it["sql_digest"] for it in result["items"]]
        assert len(digests) == len(set(digests)), "同一 digest 不许出现多行"
        assert len(result["items"]) == 2            # 两条不同的 SQL
        conn.close()

    def test_rows_carry_keys_the_template_reads(self):
        from iims_server.dao.slow_sql_history import archive_entries, list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        item = list_by_project(project_slug, conn=conn)["items"][0]
        for key in ("total_count", "total_rows_examined", "instance_name", "sql_digest", "max_ms"):
            assert key in item, f"模板要读 {key}，DAO 必须产出（此前缺失 ⇒ 页面恒显示 '-'）"
        assert item["instance_name"] == "MySQL-订单库"
        assert item["total_count"] > 0
        conn.close()
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py::TestListByProjectAggregation -q
```

Expected: 两条都 FAIL（`total_count` 缺失 / 同一 digest 出现多行）。

- [ ] **Step 3: 改实现**

`list_by_project()` 里把 `_merge_and_sort` 的调用换成聚合；新增两个私有函数：

```python
def _aggregate_by_digest(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 `sql_digest` 聚合成汇总行（跨轮次折叠）。

    口径：
    - `max_ms` 取 **MAX**（最慢一次，排序依据）；
    - `total_count` / `total_rows_examined` 取 **SUM**（窗口内累计）；
    - `avg_ms` 取**出现次数加权**的平均（各轮的 avg_ms 是各自窗口的均值，直接平均会失真）；
    - `instance_name` / `instance_id` 取**最慢那条**所属的实例（汇总行只能挂一个实例）。
    """
    grouped: dict[str, dict[str, Any]] = {}
    weights: dict[str, float] = {}
    for entry in entries:
        digest = entry.get("sql_digest") or ""
        if not digest:
            continue
        row = grouped.get(digest)
        if row is None:
            grouped[digest] = {
                **entry,
                "total_count": int(entry.get("count") or 0),
                "total_rows_examined": int(entry.get("rows_examined") or 0),
                "avg_ms": float(entry.get("avg_ms") or 0.0),
            }
            weights[digest] = float(entry.get("count") or 1)
            continue
        weight = float(entry.get("count") or 1)
        total_weight = weights[digest] + weight
        row["avg_ms"] = (
            row["avg_ms"] * weights[digest] + float(entry.get("avg_ms") or 0.0) * weight
        ) / total_weight
        weights[digest] = total_weight
        row["total_count"] += int(entry.get("count") or 0)
        row["total_rows_examined"] += int(entry.get("rows_examined") or 0)
        if float(entry.get("max_ms") or 0) > float(row.get("max_ms") or 0):
            row.update({
                "max_ms": entry.get("max_ms"),
                "sql_template": entry.get("sql_template"),
                "instance_id": entry.get("instance_id"),
                "instance_name": entry.get("instance_name"),
                "collected_at": entry.get("collected_at"),
            })
    return sorted(grouped.values(), key=lambda e: float(e.get("max_ms") or 0), reverse=True)
```

`list_by_project()` 的 `merged = _merge_and_sort(recent, archived)` 改为：

```python
        merged = _aggregate_by_digest(_merge_and_sort(recent, archived))
```

`_recent_entries()` / `_archived_entries()` 产出的每条 entry 补 `instance_name`：

```python
            "instance_name": (instance.get("name") or ""),
```

（`_archived_entries` 侧从 `slow_sql_history` 取不到实例名，需在 `list_by_project` 里回填。）

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -q
```

Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add iims_server/dao/slow_sql_history.py tests/test_server_slow_sql_history.py
git commit -m "fix: 慢 SQL 汇总按 digest 聚合并补齐模板读取的键（修三列恒为 '-'）"
```

---

# Phase W2 —— 展示模型（纯 stdlib，两端共享）

## Task 6: `iims/core/slow_sql_thresholds.py`

**Files:**
- Create: `iims/core/slow_sql_thresholds.py`
- Test: `tests/test_slow_sql_thresholds.py`

- [ ] **Step 1: 写失败用例**

```python
"""slow_sql_thresholds 测试：分档边界必须精确（这是全站唯一来源）。"""

import pytest

from iims.core.slow_sql_thresholds import (
    KIND_FINE,
    KIND_NOTICE,
    KIND_SEVERE,
    KIND_UNKNOWN,
    SLOW_SQL_SEVERE_MS,
    SLOW_SQL_WATCH_MS,
    slow_query_tier,
)


@pytest.mark.parametrize(
    "max_ms, expected",
    [
        (0, KIND_UNKNOWN),          # 不可得
        (None, KIND_UNKNOWN),
        ("", KIND_UNKNOWN),
        ("abc", KIND_UNKNOWN),
        (0.4, KIND_FINE),           # 低于 1s
        (999.9, KIND_FINE),
        (1000.0, KIND_NOTICE),      # 下边界含
        (4999.9, KIND_NOTICE),
        (5000.0, KIND_SEVERE),      # 下边界含
        (12300.0, KIND_SEVERE),
    ],
)
def test_tier_boundaries(max_ms, expected):
    assert slow_query_tier(max_ms) == expected


def test_constants_are_the_documented_numbers():
    """阈值本身也钉住：改数字必须是有意识的（AGENTS.md §4.4）。"""
    assert SLOW_SQL_WATCH_MS == 1000.0
    assert SLOW_SQL_SEVERE_MS == 5000.0
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_slow_sql_thresholds.py -q
```

Expected: FAIL（`ModuleNotFoundError: iims.core.slow_sql_thresholds`）。

- [ ] **Step 3: 写实现**

```python
# iims/core/slow_sql_thresholds.py
"""慢 SQL 展示分档：**全站唯一来源**。

为什么放 `iims/core`：`iims/core/report.py`（巡检日报）与 `iims_server`（Web 页）都要这套分档，
而 `iims/core` **绝不允许 import `iims_server`**（AGENTS.md §2 第 1 条）。定义放这里，让两端单向引用
——与 `iims/core/host_thresholds.py` 同一先例。

三条口径：

1. **青/黄分界不引入新数字**：`SLOW_SQL_WATCH_MS` 就是采集侧的慢查询兜底阈值
   `DB_SLOW_SQL_DEFAULT_SECONDS`（1.0s）换算成毫秒。低于它的行正常**不该出现**在明细里。
2. **`5s` 是唯一新增数字**（`SLOW_SQL_SEVERE_MS`）：1s 以上「用户可感知」，5s 以上「可能触发
   超时 / 连接池耗尽」。按 AGENTS.md §4.4，新增展示阈值必须登记在唯一来源，
   并写进数据库巡检设计文档 §7。
3. **分档只影响展示**：**不参与** `verdict` 计算（慢 SQL 不影响实例红黄结论）。

⚠️ `max_ms` 在 MySQL 侧是 `MAX_TIMER_WAIT`，即**实例启动以来累计窗口**内的最慢一次
（AGENTS.md §4.6）：一条历史尖峰会让该 digest **长期挂红**。这正是趋势列存在的意义。
"""

from __future__ import annotations

__all__ = [
    "SLOW_SQL_WATCH_MS",
    "SLOW_SQL_SEVERE_MS",
    "KIND_FINE",
    "KIND_NOTICE",
    "KIND_SEVERE",
    "KIND_UNKNOWN",
    "slow_query_tier",
]

#: 青/黄分界（毫秒）= `config.DB_SLOW_SQL_DEFAULT_SECONDS`（1.0s）× 1000。
SLOW_SQL_WATCH_MS = 1000.0
#: 黄/红分界（毫秒）。
SLOW_SQL_SEVERE_MS = 5000.0

#: 展示分档词表（页面/报告的青/黄/红/灰由调用方映射到自己的 class）。
KIND_FINE = "fine"
KIND_NOTICE = "notice"
KIND_SEVERE = "severe"
KIND_UNKNOWN = "unknown"


def _number(value) -> float | None:
    """收敛成 float；拿不到 / 不是数 → `None`（`bool` 显式排除，它是 `int` 子类）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def slow_query_tier(max_ms) -> str:
    """按最慢耗时给出一条慢 SQL 的展示分档。

    `max_ms` <= 0 或不可解析 → `KIND_UNKNOWN`（拿不到 ≠ 0 毫秒；AGENTS.md §4.3）。
    """
    value = _number(max_ms)
    if value is None or value <= 0:
        return KIND_UNKNOWN
    if value >= SLOW_SQL_SEVERE_MS:
        return KIND_SEVERE
    if value >= SLOW_SQL_WATCH_MS:
        return KIND_NOTICE
    return KIND_FINE
```

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_slow_sql_thresholds.py -q
```

Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add iims/core/slow_sql_thresholds.py tests/test_slow_sql_thresholds.py
git commit -m "feat: 慢 SQL 展示分档唯一来源（1s/5s），仿 host_thresholds 先例"
```

---

## Task 7: `iims/core/slow_sql_view.py`（展示模型）

**Files:**
- Create: `iims/core/slow_sql_view.py`
- Test: `tests/test_slow_sql_view.py`

- [ ] **Step 1: 写失败用例**

```python
"""slow_sql_view 测试：两端共享的展示模型口径。"""

from datetime import datetime

from iims.core.db_models import SlowSqlEntry
from iims.core.slow_sql_view import build_slow_sql_view


def _entry(**kw):
    base = dict(sql_template="SELECT 1", schema="s", count=10, avg_ms=2000.0,
                max_ms=8000.0, rows_examined=1000, rows_sent=10,
                first_seen=datetime(2026, 9, 1, 10, 0), last_seen=datetime(2026, 9, 27, 10, 0))
    base.update(kw)
    return SlowSqlEntry(**base)


def test_tier_and_formatted_text():
    view = build_slow_sql_view([_entry()])
    row = view["top_n"][0]
    assert row["tier"] == "severe"          # 8000ms
    assert row["max_text"] == "8s"
    assert row["avg_text"] == "2s"
    assert row["count_text"] == "10"


def test_merged_columns():
    view = build_slow_sql_view([_entry(rows_examined=890000, rows_sent=100)])
    row = view["top_n"][0]
    assert row["rows_text"] == "890000 / 100"
    assert row["seen_text"] == "09-01 10:00 → 09-27 10:00"


def test_seen_column_accepts_iso_strings_from_db():
    """Web 侧来自 `slow_sql_history` 表的时间是 ISO 文本，必须也能格式化。

    否则「首次 → 最近」列在 Web 上恒为「-」（`format_first_seen` 只吃 datetime）。
    """
    view = build_slow_sql_view([
        _entry(first_seen="2026-09-01T10:00:00", last_seen="2026-09-27T10:00:00")
    ])
    assert view["top_n"][0]["seen_text"] == "09-01 10:00 → 09-27 10:00"


def test_seen_column_tolerates_garbage():
    view = build_slow_sql_view([_entry(first_seen="not-a-date", last_seen=None)])
    assert view["top_n"][0]["seen_text"] == "-"


def test_unavailable_metrics_show_dash_not_zero():
    """Doris 不提供 avg_ms / rows_sent —— 必须「-」，不许冒充 0（AGENTS.md §4.3）。"""
    view = build_slow_sql_view([_entry(avg_ms=0.0, rows_sent=0, rows_examined=0, count=0)])
    row = view["top_n"][0]
    assert row["avg_text"] == "-"
    assert row["rows_text"] == "- / -"
    assert row["count_text"] == "-"


def test_summary_counts_by_tier():
    entries = [_entry(max_ms=12000.0), _entry(max_ms=3000.0), _entry(max_ms=2000.0), _entry(max_ms=500.0)]
    summary = build_slow_sql_view(entries)["summary"]
    assert summary["severe"] == 1
    assert summary["notice"] == 2
    assert summary["fine"] == 1
    assert summary["worst_ms"] == 12000.0
    assert summary["total"] == 4
    assert summary["total_count"] == 40        # 4 × 10


def test_trend_up_down_new_same():
    entries = [_entry(sql_template="A"), _entry(sql_template="B"), _entry(sql_template="C")]
    trend_map = {
        "A": {"prev_max_ms": 4000.0},   # 8000 vs 4000 → up 100%
        "B": {"prev_max_ms": 16000.0},  # 8000 vs 16000 → down -50%
        # C 无历史 → new
    }
    view = build_slow_sql_view(entries, trend_map)
    by_sql = {r["sql_short"]: r["trend"] for r in view["top_n"]}
    assert by_sql["A"]["status"] == "up" and by_sql["A"]["delta_pct"] == 100.0
    assert by_sql["B"]["status"] == "down" and by_sql["B"]["delta_pct"] == -50.0
    assert by_sql["C"]["status"] == "new"
    assert by_sql["C"]["delta_pct"] is None


def test_top_n_split_and_rest():
    entries = [_entry(sql_template=f"SELECT {i}", max_ms=float(10000 - i)) for i in range(12)]
    view = build_slow_sql_view(entries, top_n=10)
    assert len(view["top_n"]) == 10
    assert len(view["rest"]) == 2
    assert view["total"] == 12


def test_instance_level_rest_is_empty_at_collector_cap():
    """采集端限流 10 条/实例 ⇒ 实例级 rest 恒空（TopN 折叠只对项目级汇总有意义）。"""
    entries = [_entry(sql_template=f"S{i}") for i in range(10)]
    view = build_slow_sql_view(entries)
    assert len(view["top_n"]) == 10 and view["rest"] == []


def test_empty_entries_is_safe():
    view = build_slow_sql_view([])
    assert view["total"] == 0 and view["top_n"] == [] and view["rest"] == []
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_slow_sql_view.py -q
```

Expected: FAIL（`ModuleNotFoundError`）。

- [ ] **Step 3: 写实现**

```python
# iims/core/slow_sql_view.py
"""慢 SQL 展示模型：日报 HTML 与 Web 页**唯一共享**的装配层（纯函数，不碰 DB / 网络）。

设计要点（为什么不是"共享一份 Jinja2 macro"）：

- **必须不分叉的是逻辑**：分档阈值、趋势涨跌算法、`0 → 「-」` 语义、TopN 拆分口径 —— 这些单源。
- **markup 本来就该不同**：日报要自包含离线（内联 CSS、无 JS 依赖），Web 页有布局/筛选/分页。
- 共享 markup 会逼两端迁就最低公分母；共享模型不会。

依赖只允许标准库 + `iims.core` 内部（AGENTS.md §2 第 1 条）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from .config import DB_SLOW_SQL_TOP_N
from .slow_sql_format import (
    UNKNOWN_TEXT,
    format_count,
    format_first_seen,
    format_millis,
    format_rows,
)
from .slow_sql_thresholds import (
    KIND_FINE,
    KIND_NOTICE,
    KIND_SEVERE,
    KIND_UNKNOWN,
    slow_query_tier,
)

__all__ = ["build_slow_sql_view"]

#: 「首次 → 最近」合并列的连接符。
_SEEN_ARROW = " → "


def _trend_of(entry, trend_map: Mapping[str, Any] | None) -> dict[str, Any]:
    """趋势：与上轮同 digest 的 max_ms 比涨跌。

    无历史 / 上轮值不可用 → `new`；`prev_max_ms <= 0` 视为不可比（不许拿 0 当分母）。
    """
    if not trend_map:
        return {"status": "new", "delta_pct": None, "prev_max_ms": None}
    prev = (trend_map.get(entry.sql_template) or {}).get("prev_max_ms")
    try:
        prev_value = float(prev) if prev is not None else 0.0
    except (TypeError, ValueError):
        prev_value = 0.0
    if prev_value <= 0:
        return {"status": "new", "delta_pct": None, "prev_max_ms": None}

    current = float(entry.max_ms or 0.0)
    delta = (current - prev_value) / prev_value * 100.0
    if delta > 0:
        status = "up"
    elif delta < 0:
        status = "down"
    else:
        status = "same"
    return {"status": status, "delta_pct": delta, "prev_max_ms": prev_value}


def _merged_rows_text(entry) -> str:
    """「扫描 / 返回」合并列；两者都不可得时退化成单个「-」而不是「- / -」。"""
    examined = format_rows(entry.rows_examined)
    sent = format_rows(entry.rows_sent)
    if examined == UNKNOWN_TEXT and sent == UNKNOWN_TEXT:
        return UNKNOWN_TEXT
    return f"{examined} / {sent}"


def _as_datetime(value):
    """把 `datetime` 或 ISO 文本统一成 `datetime`；认不出返回 `None`。

    必要性：报告侧拿到的 `SlowSqlEntry.first_seen` 是 `datetime`，而 Web 侧来自
    `slow_sql_history` 表的是 **ISO 文本**。`format_first_seen` 只吃 `datetime`
    （对字符串会 `TypeError` → 显示「-」），所以这里必须先归一，
    否则 Web 的「首次 → 最近」列会**恒为「-」**。
    """
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _merged_seen_text(entry) -> str:
    """「首次 → 最近」合并列；两端都不可得时显示单个「-」。"""
    first = format_first_seen(_as_datetime(entry.first_seen))
    last = format_first_seen(_as_datetime(entry.last_seen))
    if first == UNKNOWN_TEXT and last == UNKNOWN_TEXT:
        return UNKNOWN_TEXT
    return f"{first}{_SEEN_ARROW}{last}"


def _to_row(entry, trend_map: Mapping[str, Any] | None) -> dict[str, Any]:
    """一条 `SlowSqlEntry` → 展示行（数值与格式化文本都给，两端各取所需）。"""
    return {
        "sql_short": entry.sql_template,
        "sql_full": entry.sql_template,
        "schema": entry.schema or UNKNOWN_TEXT,
        "tier": slow_query_tier(entry.max_ms),
        "max_ms": float(entry.max_ms or 0.0),
        "avg_ms": float(entry.avg_ms or 0.0),
        "count": int(entry.count or 0),
        "max_text": format_millis(entry.max_ms),
        "avg_text": format_millis(entry.avg_ms),
        "count_text": format_count(entry.count),
        "rows_text": _merged_rows_text(entry),
        "seen_text": _merged_seen_text(entry),
        "trend": _trend_of(entry, trend_map),
    }


def build_slow_sql_view(
    entries: Iterable[Any],
    trend_map: Mapping[str, Any] | None = None,
    *,
    top_n: int = DB_SLOW_SQL_TOP_N,
) -> dict[str, Any]:
    """把慢 SQL 列表装配成两端共用的展示模型。

    Args:
        entries: `SlowSqlEntry` 可迭代对象（可带 `instance_id` / `instance_name` 属性）。
        trend_map: `{sql_template: {"prev_max_ms": float}}`；缺省则趋势一律 `new`。
        top_n: 展开条数上限；默认**复用采集常量** `DB_SLOW_SQL_TOP_N`（=10），不引入新数字。

    Returns:
        `{"summary", "top_n", "rest", "total"}`；行按 `max_ms` 降序。
    """
    rows = [_to_row(entry, trend_map) for entry in entries]
    # 把 instance 身份带上（汇总页跳详情页 + 「实例」列要用）
    for row, entry in zip(rows, entries):
        row["instance_id"] = getattr(entry, "instance_id", None)
        row["instance_name"] = getattr(entry, "instance_name", "") or ""
    rows.sort(key=lambda r: r["max_ms"], reverse=True)

    by_tier = {KIND_SEVERE: 0, KIND_NOTICE: 0, KIND_FINE: 0, KIND_UNKNOWN: 0}
    for row in rows:
        by_tier[row["tier"]] = by_tier.get(row["tier"], 0) + 1

    summary = {
        "severe": by_tier[KIND_SEVERE],
        "notice": by_tier[KIND_NOTICE],
        "fine": by_tier[KIND_FINE],
        "unknown": by_tier[KIND_UNKNOWN],
        "total": len(rows),
        "worst_ms": max((r["max_ms"] for r in rows), default=0.0),
        "total_count": sum(r["count"] for r in rows),
    }

    limit = max(0, int(top_n))
    return {
        "summary": summary,
        "top_n": rows[:limit],
        "rest": rows[limit:],
        "total": len(rows),
    }
```

> **注意**：`getattr(entry, "instance_id", None)` 依赖 `SlowSqlEntry` 带这两个属性。
> 它是 core 的 dataclass，**没有**这两个字段；服务端侧在装配前用
> `dataclasses.replace` 或直接把 dict 传进来。为免歧义，**服务端调用前把 entry 转成**
> `SimpleNamespace(**asdict(entry), instance_id=..., instance_name=...)`（见 Task 10）。

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_slow_sql_view.py -q
```

Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add iims/core/slow_sql_view.py tests/test_slow_sql_view.py
git commit -m "feat: 慢 SQL 展示模型（分档/趋势/合并列/TopN 拆分），两端唯一共享物"
```

---

# Phase W3 —— 两端渲染

## Task 8: 日报 HTML 慢 SQL 段重构

**Files:**
- Modify: `iims/core/report.py`（`_HTML_STYLE` 加分档 CSS；`render_html` 的慢 SQL 段 887-932 行）
- Test: `tests/test_report_slow_sql.py`

- [ ] **Step 1: 写失败用例**

```python
"""报告 HTML 慢 SQL 段：分档 class、折叠结构、SQL 全文进 title。"""

from datetime import datetime

from iims.core.db_models import DbCheck, DbInstance, SlowSqlEntry
from iims.core.models import InspectionReport
from iims.core.report import render_html


def _db_check(max_ms, sql="SELECT * FROM orders WHERE id = 1"):
    instance = DbInstance(name="订单系统-订单库", kind="mysql", host="10.0.0.1", port=3306)
    return DbCheck(
        instance=instance, verdict="ok", elapsed_ms=12.0,
        slow_queries=[SlowSqlEntry(
            sql_template=sql, schema="orders_db", count=10, avg_ms=2000.0, max_ms=max_ms,
            rows_examined=1000, rows_sent=10,
            first_seen=datetime(2026, 9, 1, 10, 0), last_seen=datetime(2026, 9, 27, 10, 0),
        )],
    )


def _report():
    return InspectionReport(targets=[], started_at=datetime(2026, 9, 27, 10, 0))


def test_severe_row_gets_severe_class():
    from iims.core.db_models import DbInspectionReport

    html = render_html(_report(), DbInspectionReport(checks=[_db_check(12000.0)]))
    assert "slow-severe" in html


def test_notice_row_gets_notice_class():
    from iims.core.db_models import DbInspectionReport

    html = render_html(_report(), DbInspectionReport(checks=[_db_check(3000.0)]))
    assert "slow-notice" in html
    assert "slow-severe" not in html


def test_sql_full_text_in_title():
    from iims.core.db_models import DbInspectionReport

    html = render_html(_report(), DbInspectionReport(checks=[_db_check(12000.0)]))
    assert 'title="SELECT * FROM orders WHERE id = 1"' in html


def test_merged_columns_present():
    from iims.core.db_models import DbInspectionReport

    html = render_html(_report(), DbInspectionReport(checks=[_db_check(12000.0)]))
    assert "1000 / 10" in html          # 扫描 / 返回
    assert "09-01 10:00 → 09-27 10:00" in html
```

> 先确认 `DbInspectionReport` / `DbCheck` 的真实字段名（`iims/core/db_models.py`）；
> 若构造参数不同，按实际 dataclass 字段调整——**不要**改成跳过用例。

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_report_slow_sql.py -q
```

Expected: FAIL（无 `slow-severe` class）。

- [ ] **Step 3: 加 CSS**

`iims/core/report.py` 的 `_HTML_STYLE` 里追加（`<style>` 内联，**不依赖 JS**）：

```css
/* 慢 SQL 分档：青/黄/红（阈值唯一来源 iims/core/slow_sql_thresholds.py） */
.grid tbody tr.slow-fine   td:first-child { border-left: 4px solid #2f8f8f; }
.grid tbody tr.slow-notice td { background: #fdf7e8; }
.grid tbody tr.slow-notice td:first-child { border-left: 4px solid #a8761b; }
.grid tbody tr.slow-severe td { background: #fcf1f0; }
.grid tbody tr.slow-severe td:first-child { border-left: 4px solid #b03a2e; }
.slow-summary { margin: 8px 0 12px; font-size: 13.5px; color: #46505c; }
.slow-summary b { color: #1b2430; }
.slow-tier-severe { color: #b03a2e; font-weight: 700; }
.slow-tier-notice { color: #a8761b; font-weight: 700; }
.slow-tier-fine   { color: #2f8f8f; }
details.slow-sql { margin: 0; }
details.slow-sql > summary { cursor: pointer; color: #46505c; font-size: 13px; }
```

- [ ] **Step 4: 给 `render_html` 加趋势参数**

`render_html()` 与 `write_html_report()` 各加一个**关键字参数**（默认 `None`，保证旧调用与
`hosts=None` 时的逐字兼容不破）：

```python
def render_html(
    report: InspectionReport,
    db_report: DbInspectionReport | None = None,
    project_name: str = "",
    hosts: dict | None = None,
    slow_sql_trend: dict | None = None,
) -> str:
```

`slow_sql_trend` 的形状：`{实例名: {sql_template: {"prev_max_ms": float}}}`。

**为什么外层键是「实例名」**：`core` 不知道服务端的实例 uuid（core 的 `DbInstance` 没有 `id`），
但 `db_instance` 表有 `UNIQUE (project_id, name)`（`migrations.py:206`），所以**实例名在一个项目内唯一**，
而 core 恰好有 `check.instance.name`。趋势是**按实例**的事实，用实例名作键既准确又不需要给 core 加字段。

`write_html_report()` 同样透传该参数给 `render_html()`。

- [ ] **Step 5: 改慢 SQL 段**

`iims/core/report.py` 顶部 import 加：

```python
from .slow_sql_view import build_slow_sql_view
```

把 `render_html` 里 `if _db_has_slow_sql(db_checks):` 那一段（887-932 行）替换为：

```python
        if _db_has_slow_sql(db_checks):
            parts.append("<h3>慢 SQL TopN</h3>")
            parts.append(
                '<p class="section-empty">数据源：MySQL 取 performance_schema 累计快照'
                "（自实例启动以来）；Doris 取 __internal_schema.audit_log 近 "
                f"{DB_DORIS_SLOW_SQL_LOOKBACK_DAYS} 天（需开启审计日志）。"
                "SQL 已归一为模板（不含参数值）；「-」表示该数据库不提供该项指标。"
                "<br>分档（按最慢耗时）：青 &lt;1s · 黄 1–5s · 红 ≥5s。"
                "注意 MySQL 的「最慢」是<strong>实例启动以来</strong>的最慢一次，"
                "历史尖峰会长期挂红——请结合趋势判断。</p>"
            )
            for system, sys_checks in db_grouped:
                for check in sys_checks:
                    entries = getattr(check, "slow_queries", None) or []
                    if not entries:
                        continue
                    per_instance = (slow_sql_trend or {}).get(check.instance.name) or {}
                    view = build_slow_sql_view(entries, per_instance)
                    parts.append(
                        f'<h4 class="sys-title">{esc(app_of(check.instance.name))}</h4>'
                    )
                    parts.append(_slow_sql_summary_bar(view["summary"]))
                    parts.append(_slow_sql_table(view["top_n"]))
                    if view["rest"]:
                        parts.append(_slow_sql_rest_block(view["rest"]))
```

在 `_db_has_slow_sql` 之后加两个 helper：

```python
def _slow_sql_summary_bar(summary) -> str:
    """段内汇总条：红/黄/青条数与最慢耗时（一眼看轻重）。"""
    return (
        '<p class="slow-summary">本轮：'
        f'<span class="slow-tier-severe">红 {summary["severe"]}</span> · '
        f'<span class="slow-tier-notice">黄 {summary["notice"]}</span> · '
        f'<span class="slow-tier-fine">青 {summary["fine"]}</span> · '
        f'共 {summary["total"]} 条'
        f' · 最慢 <b>{esc(format_millis(summary["worst_ms"]))}</b></p>'
    )


def _slow_sql_table(rows) -> str:
    """慢 SQL 明细表：阶梯色 + 合并列 + SQL 全文进 title（离线报告无 JS）。"""
    out = [
        '<table class="grid"><thead><tr>'
        "<th>SQL 模板</th><th>库</th><th>执行次数</th><th>平均耗时</th><th>最大耗时</th>"
        "<th>扫描 / 返回</th><th>首次 → 最近</th><th>趋势</th>"
        "</tr></thead><tbody>"
    ]
    for row in rows:
        out.append(f'<tr class="slow-{esc(row["tier"])}">')
        out.append(
            f'<td title="{esc(row["sql_full"])}">'
            f'<details class="slow-sql"><summary>{esc(row["sql_short"])}</summary>'
            f'<pre>{esc(row["sql_full"])}</pre></details></td>'
        )
        out.append(f'<td>{esc(row["schema"])}</td>')
        out.append(f'<td>{esc(row["count_text"])}</td>')
        out.append(f'<td>{esc(row["avg_text"])}</td>')
        out.append(f'<td>{esc(row["max_text"])}</td>')
        out.append(f'<td>{esc(row["rows_text"])}</td>')
        out.append(f'<td>{esc(row["seen_text"])}</td>')
        out.append(f'<td>{esc(_slow_sql_trend_text(row["trend"]))}</td>')
        out.append("</tr>")
    out.append("</tbody></table>")
    return "".join(out)


def _slow_sql_trend_text(trend) -> str:
    """趋势三态：▲ 上升 N% / ▼ 下降 N% / · 首次出现（无历史）。"""
    status = trend.get("status")
    if status == "new":
        return "· 首次出现"
    delta = trend.get("delta_pct")
    if status == "up":
        return f"▲ 上升 {delta:.0f}%"
    if status == "down":
        return f"▼ 下降 {abs(delta):.0f}%"
    return "· 持平"


def _slow_sql_rest_block(rows) -> str:
    """其余条目：CSS-only 折叠（`<details>` 是原生 HTML5，无脚本也能展开）。"""
    return (
        '<details class="slow-sql"><summary>还有 '
        f"{len(rows)} 条（点击展开）</summary>{_slow_sql_table(rows)}</details>"
    )
```

- [ ] **Step 6: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_report_slow_sql.py -q
.venv311/bin/python -m pytest tests/test_server_report_rebuild.py -q
```

Expected: 全部 PASS。`test_server_report_rebuild.py` 必须继续绿 —— 报告既落盘也在 Web 端从 DB 重建，
两者都调 `render_html`，**必须逐字节一致**（既有不变量）。若它红了，说明慢 SQL 段引入了
渲染期的不确定性（如依赖 dict 顺序），必须修到一致。

- [ ] **Step 7: 提交**

```bash
git add iims/core/report.py tests/test_report_slow_sql.py
git commit -m "feat: 日报慢 SQL 段分档配色 + 汇总条 + 合并列 + 趋势 + CSS-only 折叠"
```

---

## Task 9: 趋势数据装配（`trend_for_digest` + 执行器接线）

**为什么**：Task 7/8/10 都消费 `trend_map`，但**没有任何任务产出它**。不接这条线，趋势列会恒显示
「首次出现」——装饰性假象。

**Files:**
- Modify: `iims_server/dao/slow_sql_history.py`（新增 `trend_for_digest`）
- Modify: `iims_server/executor.py`（重建报告时装配并传 `slow_sql_trend`）
- Test: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 写失败用例**

```python
class TestTrendForDigest:
    """趋势查询：取同 digest 的**上一轮** max_ms；查不到返回 None（单向降级）。"""

    def test_returns_previous_run_max_ms(self):
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        trend = trend_for_digest(digest, project_slug, instance_id, conn=conn)

        assert trend is not None
        assert trend["prev_max_ms"] == 12300.0
        conn.close()

    def test_unknown_digest_returns_none(self):
        from iims_server.dao.slow_sql_history import trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, _ = _insert_test_data(conn)

        assert trend_for_digest("SELECT 1", project_slug, instance_id, conn=conn) is None
        conn.close()

    def test_excludes_the_current_run(self):
        """趋势必须是**别的轮次**：本轮自己不能当自己的"上轮"。"""
        from iims_server.dao.slow_sql_history import archive_entries, trend_for_digest

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)
        archive_entries(run_id, project_slug, conn=conn)

        digest = "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'"
        trend = trend_for_digest(digest, project_slug, instance_id, conn=conn, exclude_run_id=run_id)

        assert trend is None
        conn.close()
```

- [ ] **Step 2: 跑用例，确认失败**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py::TestTrendForDigest -q
```

Expected: FAIL（`ImportError: cannot import name 'trend_for_digest'`）。

- [ ] **Step 3: 写实现**

`iims_server/dao/slow_sql_history.py` 追加：

```python
def trend_for_digest(
    sql_digest: str,
    project_id: str,
    instance_id: str,
    *,
    exclude_run_id: int | None = None,
    days: int = 30,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    """指定 digest 在指定实例上的**上一轮** `max_ms`。

    取窗口内**最近一次不等于 `exclude_run_id`** 的那条记录（`collected_at` 倒序）。
    查不到 → `None`（调用方降级为「首次出现」，绝不报错）。

    Args:
        sql_digest: 已归一的 SQL 模板（= `slow_sql_history.sql_digest`）。
        project_id: 项目 slug。
        instance_id: 实例 uuid 字符串。
        exclude_run_id: 要排除的轮次（就是"本轮"），避免自己跟自己比。
        days: 回看天数。
        conn: SQLite 连接。
    """
    cutoff = (datetime.now() - timedelta(days=days)).isoformat()
    params: list[Any] = [project_id, instance_id, sql_digest, cutoff]
    sql = (
        "SELECT max_ms, collected_at FROM slow_sql_history "
        "WHERE project_id = ? AND instance_id = ? AND sql_digest = ? AND collected_at >= ?"
    )
    if exclude_run_id is not None:
        sql += " AND run_id != ?"
        params.append(exclude_run_id)
    sql += " ORDER BY collected_at DESC LIMIT 1"

    try:
        row = conn.execute(sql, tuple(params)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "prev_max_ms": float(row["max_ms"] or 0.0),
        "prev_collected_at": row["collected_at"],
    }
```

`__all__` 加上 `"trend_for_digest"`。

- [ ] **Step 4: 接线到执行器**

`iims_server/executor.py` 的 `read_run_report()`（重建报告处）在调 `render_html(...)` 前装配趋势：

```python
def _build_slow_sql_trend(run_id: int, project_slug: str, conn: sqlite3.Connection) -> dict:
    """为本轮报告装配趋势：`{实例名: {sql_template: {"prev_max_ms": ...}}}`。

    键用**实例名**（`db_instance` 有 `UNIQUE (project_id, name)`，故项目内唯一），
    因为 `core.report.render_html` 只认实例名、不认 uuid。
    任何单个趋势查询失败都只让那一条退化为「首次出现」，不影响整份报告。
    """
    from .dao import item_results as results_dao
    from .dao import instances as instances_dao
    from .dao.slow_sql_history import trend_for_digest
    from .dao.scope import internal_scope

    names = {
        inst.id: inst.name
        for inst in instances_dao.list_for_project(internal_scope(), conn, project_slug)
    }
    trend: dict[str, dict] = {}
    for row in results_dao.list_for_run(run_id, conn=conn):
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        name = instance.get("name") or names.get(instance_id) or ""
        if not instance_id or not name:
            continue
        bucket = trend.setdefault(name, {})
        for entry in (detail.get("slow_queries") or []):
            digest = entry.get("sql_template") or ""
            if not digest or digest in bucket:
                continue
            found = trend_for_digest(
                digest, project_slug, instance_id, exclude_run_id=run_id, conn=conn
            )
            if found:
                bucket[digest] = found
    return trend
```

在 `read_run_report()` 里调 `render_html(...)` 的地方加上 `slow_sql_trend=_build_slow_sql_trend(run_id, slug, conn)`。

- [ ] **Step 5: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -q
.venv311/bin/python -m pytest tests/test_server_report_rebuild.py -q
```

Expected: 全部 PASS。

- [ ] **Step 6: 提交**

```bash
git add iims_server/dao/slow_sql_history.py iims_server/executor.py tests/test_server_slow_sql_history.py
git commit -m "feat: 慢 SQL 趋势数据装配（trend_for_digest + 报告接线）"
```

---

## Task 10: Web 汇总页重设计

**Files:**
- Modify: `iims_server/web/routes_slow_sql.py`（汇总页传展示模型）
- Modify: `iims_server/web/templates/slow_sql.html`
- Test: `tests/test_server_slow_sql_api.py`

- [ ] **Step 1: 写失败用例**

```python
class TestSummaryPageRendersViewFields:
    """守卫：汇总页三列不再是 '-'（模板键与 DAO 键此前对不上）。"""

    def test_summary_page_shows_instance_name(self, prepared):
        client, slug, instance_ids = prepared
        html = client.get(f"/projects/{slug}/slow-sql").text
        assert "慢 SQL" in html
        # 三列表头必须在（结构守卫）
        assert "累计执行" in html and "扫描行数" in html
```

- [ ] **Step 2: 路由传展示模型**

在 `iims_server/web/routes_slow_sql.py` 顶部加一个**显式适配器**（不要用 `**item` 直接展开：
`list_by_project` 的行里已经有 `instance_id` / `instance_name` / `sql_template` 这些键，
再以关键字重复传入会 `TypeError: got multiple values for keyword argument`）：

```python
def _view_input(item: dict):
    """`list_by_project` 的一行 → `build_slow_sql_view` 读的对象。

    `slow_sql_view` 读属性：`sql_template / schema / count / avg_ms / max_ms /
    rows_examined / rows_sent / first_seen / last_seen / instance_id / instance_name`。
    这里逐字段显式映射（含 `total_*` 优先），**不改 `slow_sql_view` 去迁就 DAO 命名**。
    """
    from types import SimpleNamespace

    return SimpleNamespace(
        sql_template=item.get("sql_digest") or item.get("sql_template") or "",
        schema=item.get("schema_name") or "",
        count=item.get("total_count", item.get("count", 0)),
        avg_ms=item.get("avg_ms", 0.0),
        max_ms=item.get("max_ms", 0.0),
        rows_examined=item.get("total_rows_examined", item.get("rows_examined", 0)),
        rows_sent=item.get("rows_sent", 0),
        first_seen=item.get("first_seen"),
        last_seen=item.get("last_seen"),
        instance_id=item.get("instance_id"),
        instance_name=item.get("instance_name", ""),
    )
```

`slow_sql_page()` 里把 `data = list_by_project(...)` 之后改为：

```python
    from iims.core.slow_sql_view import build_slow_sql_view
    from ..dao.slow_sql_history import trend_for_digest

    data = list_by_project(project_id, conn=conn)

    # 项目级汇总的趋势：键是 sql_template（汇总行已按 digest 跨实例折叠，
    # 所以"这条 SQL 模板的上轮最慢"正是这里要的语义）。
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        instance_id = item.get("instance_id")
        if not digest or not instance_id or digest in trend_map:
            continue
        found = trend_for_digest(digest, project_id, instance_id, conn=conn)
        if found:
            trend_map[digest] = found

    view = build_slow_sql_view([_view_input(i) for i in data["items"]], trend_map)
```

`render(...)` 的上下文加 `view=view`。

- [ ] **Step 2b: 跑用例确认当前状态**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py -q
```

Expected: 之前的用例仍 PASS（模板还没换，`view` 已可用）。

- [ ] **Step 3: 重写模板**

`iims_server/web/templates/slow_sql.html` 整体替换为（原生 Jinja2，沿用 `base.html`）：

```html
{# iims_server/web/templates/slow_sql.html #}
{% extends "base.html" %}

{% block title %}慢 SQL 监控 · {{ project.name }}{% endblock %}

{% block content %}
<div class="card">
  <h2>慢 SQL 监控 · {{ project.name }}</h2>

  <div class="toolbar">
    <label>数据库实例：
      <select id="instanceFilter" onchange="applyFilter()">
        <option value="all">全部</option>
        {% for inst in instances %}
        <option value="{{ inst.id }}">{{ inst.name }}</option>
        {% endfor %}
      </select>
    </label>
    <label>时间范围：
      <select id="timeRange" onchange="applyFilter()">
        <option value="7d">最近 7 天</option>
        <option value="30d" selected>最近 30 天</option>
        <option value="all">全部</option>
      </select>
    </label>
  </div>

  <p class="slow-summary">
    本轮：<b class="tier-severe">红 {{ view.summary.severe }}</b> ·
    <b class="tier-notice">黄 {{ view.summary.notice }}</b> ·
    <span class="tier-fine">青 {{ view.summary.fine }}</span> ·
    共 {{ view.total }} 条 · 最慢 <b>{{ view.summary.worst_ms | round(0) | int }}ms</b>
  </p>

  <table class="grid">
    <thead>
      <tr>
        <th>SQL 模板</th><th>最慢</th><th>累计执行</th><th>扫描行数</th><th>实例</th><th>趋势</th>
      </tr>
    </thead>
    <tbody>
      {% for row in view.top_n %}
      <tr class="slow-{{ row.tier }}" data-instance="{{ row.instance_id }}">
        <td title="{{ row.sql_full }}"><code>{{ row.sql_short }}</code></td>
        <td>{{ row.max_text }}</td>
        <td>{{ row.count_text }}</td>
        <td>{{ row.rows_text }}</td>
        <td>{{ row.instance_name or '-' }}</td>
        <td>
          {% if row.trend.status == 'new' %}· 首次出现
          {% elif row.trend.status == 'up' %}▲ {{ row.trend.delta_pct | round(0) | int }}%
          {% elif row.trend.status == 'down' %}▼ {{ (0 - row.trend.delta_pct) | round(0) | int }}%
          {% else %}· 持平{% endif %}
        </td>
      </tr>
      {% endfor %}
    </tbody>
  </table>

  {% if view.rest %}
  <details class="slow-rest">
    <summary>还有 {{ view.rest | length }} 条（点击展开）</summary>
    <table class="grid">
      <thead>
        <tr><th>SQL 模板</th><th>最慢</th><th>累计执行</th><th>扫描行数</th><th>实例</th><th>趋势</th></tr>
      </thead>
      <tbody>
        {% for row in view.rest %}
        <tr class="slow-{{ row.tier }}">
          <td title="{{ row.sql_full }}"><code>{{ row.sql_short }}</code></td>
          <td>{{ row.max_text }}</td><td>{{ row.count_text }}</td>
          <td>{{ row.rows_text }}</td><td>{{ row.instance_name or '-' }}</td>
          <td>{% if row.trend.status == 'new' %}· 首次出现{% else %}{{ row.trend.status }}{% endif %}</td>
        </tr>
        {% endfor %}
      </tbody>
    </table>
  </details>
  {% endif %}

  {% if not view.total %}
  <p class="section-empty">最近窗口内没有采集到慢 SQL。</p>
  {% endif %}
</div>

<script>
function applyFilter() {
  const inst = document.getElementById('instanceFilter').value;
  const range = document.getElementById('timeRange').value;
  const params = new URLSearchParams();
  if (inst !== 'all') params.set('instance', inst);
  if (range !== '30d') params.set('range', range);
  window.location.search = params.toString();
}
</script>
{% endblock %}
```

- [ ] **Step 4: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py -q
```

Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_slow_sql.py iims_server/web/templates/slow_sql.html tests/test_server_slow_sql_api.py
git commit -m "feat: Web 慢 SQL 汇总页重设计（汇总条/分档/TopN 折叠/筛选接上真实请求）"
```

---

## Task 11: Web 明细页重设计

**Files:**
- Modify: `iims_server/web/templates/slow_sql_detail.html`
- Test: `tests/test_server_slow_sql_api.py`

- [ ] **Step 1: 重写模板的分档与趋势列**

`iims_server/web/templates/slow_sql_detail.html`：表格行加 `class="slow-{{ row.tier }}"`，
新增「趋势」列，并把实例下拉改为 `onchange="location.href='...'"`（沿用现有 `instanceSelect` 逻辑，只需把
`selected_instance_id` 当**字符串**比较）：

```html
        <option value="{{ inst.id }}"
          {% if inst.id == selected_instance_id %}selected{% endif %}>
```

（`selected_instance_id` 现在是 uuid 字符串，`==` 直接成立；此前是 int 对 uuid，永不命中。）

- [ ] **Step 2: 跑用例，确认通过**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py tests/test_server_web_nested_forms.py -q
```

Expected: 全部 PASS。

- [ ] **Step 3: 提交**

```bash
git add iims_server/web/templates/slow_sql_detail.html
git commit -m "feat: Web 慢 SQL 明细页加趋势列与分档，实例下拉按 uuid 命中"
```

---

## Task 12: 文档同步

**Files:**
- Modify: `docs/2026-09-11-database-metrics-monitoring-design.md`（§7 阈值）

- [ ] **Step 1: 登记展示分档**

在 §7 阈值小节追加一段（与既有 `host_thresholds` 的登记方式一致）：

```markdown
### 7.x 慢 SQL 展示分档（唯一来源：`iims/core/slow_sql_thresholds.py`）

| 档 | 区间（按 `max_ms`） | 色 | 含义 |
| --- | --- | --- | --- |
| `fine` | `< 1000ms` | 青 | 低于慢查询兜底阈值（`DB_SLOW_SQL_DEFAULT_SECONDS = 1.0`） |
| `notice` | `[1000ms, 5000ms)` | 黄 | 慢，用户可感知 |
| `severe` | `≥ 5000ms` | 红 | 严重，可能触发超时 / 连接池耗尽 |

青/黄分界**不引入新数字**（就是 `DB_SLOW_SQL_DEFAULT_SECONDS` 的毫秒换算）；
`5000ms` 是唯一新增数字。**分档只影响展示，不参与 `verdict`**。
页面徽标与报告**一律**走 `slow_query_tier()`，任何地方都不许再写一套 1000/5000。
```

- [ ] **Step 2: 提交**

```bash
git add docs/2026-09-11-database-metrics-monitoring-design.md
git commit -m "docs: 登记慢 SQL 展示分档（1s/5s）到数据库巡检设计 §7"
```

---

## Task 13: 全量回归

- [ ] **Step 1: 跑离线全量**

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"
```

Expected: 全部 PASS。

- [ ] **Step 2: 跑 Qt 边界自检（AGENTS.md §2 第 1 条）**

```bash
grep -rnE "^\s*(import\s+([A-Za-z0-9_.]+,\s*)*(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+(PySide6|PyQt[0-9]?|iims\.(ui|main))\b|from\s+iims\s+import\s+(\(|(ui|main)\b))" \
  iims/core/ iims_server/ --include=*.py
```

Expected: **空输出**。

- [ ] **Step 3: 确认 core 没有新增第三方依赖**

```bash
grep -rn "^import \|^from " iims/core/slow_sql_view.py iims/core/slow_sql_thresholds.py \
  | grep -vE "from __future__|from typing|from \.|from iims"
```

Expected: 空输出（只允许标准库与 `iims.core` 内部）。

- [ ] **Step 4: 提交（如无改动则跳过）**

---

## 完成判据

1. `slow_sql_history` 在真实形状下**能写出行**（Task 4 守卫）。
2. 真实 uuid 的实例详情页返回 **200**，未知 uuid 返回 **404**（Task 3 守卫）。
3. 汇总页的「累计执行 / 扫描行数 / 实例」三列**不再恒为 `-`**（Task 5 守卫）。
4. 日报 HTML 出现 `slow-severe` / `slow-notice` 分档 class、合并列文本、趋势文本（Task 8 守卫）。
5. 趋势**真的接上了线**：`trend_for_digest()` 能取到上轮值，且报告/汇总页的趋势列不再恒为「首次出现」（Task 9 守卫）。
6. `iims/core` **零新增第三方依赖**，Qt 边界自检为空（Task 13）。
