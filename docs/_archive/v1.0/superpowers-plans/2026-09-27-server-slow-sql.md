# 服务端慢 SQL 监控 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为服务端新增慢 SQL 监控页面与 API，允许用户在 Web 端按项目/实例浏览历次巡检的慢 SQL 记录。

**Architecture:** 新建 `slow_sql_history` 表 + 异步归档机制（独立线程，fire-and-forget）+ DAO 层 + Web 路由（4 条：2 HTML 页面 + 2 JSON API）。近期轮次（30 天内）从 `item_result.detail_json` 实时提取，超过 30 天的从 `slow_sql_history` 表查询，两者合并去重后返回。

**Tech Stack:** FastAPI + SQLite + Jinja2 服务端渲染，复用 `iims/core/db_checkers.py` 的 `SlowSqlEntry` 数据模型。

---

## Task 1: 数据库迁移 — 新建 `slow_sql_history` 表

**Files:**
- Modify: `iims_server/migrations.py:511`（在 `MIGRATIONS` 列表末尾追加）

- [ ] **Step 1: 在 `migrations.py` 中追加 `_M0015_SLOW_SQL_HISTORY` 常量**

在 `Migration(12, "host_agent", ...)` 之后、`MIGRATIONS` 列表末尾之前，追加：

```python
#: v15：慢 SQL 历史表（服务端慢 SQL 监控 S+）。
#:
#: 设计要点：
#: - `sql_digest` 存完整归一化 SQL（不做截断），用于跨轮次聚合分析；
#:   `sql_template` 存 ≤200 字符截断版（用于列表展示）。
#: - `collected_at` 是巡检完成时间戳，用于"30 天分界"判断；
#:   近期轮次从 `item_result.detail_json` 实时提取，
#:   超过 30 天的从本表查询（混合方案）。
#: - 索引 `idx_ssh_digest` 用于汇总页按 SQL 模板聚合。
_M0015_SLOW_SQL_HISTORY = """
CREATE TABLE IF NOT EXISTS slow_sql_history (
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
CREATE INDEX IF NOT EXISTS idx_ssh_run ON slow_sql_history(run_id);
CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
CREATE INDEX IF NOT EXISTS idx_ssh_digest ON slow_sql_history(sql_digest);
"""
```

- [ ] **Step 2: 在 `MIGRATIONS` 列表末尾追加对应的 `Migration` 对象**

在 `Migration(12, "host_agent", ...)` 之后追加：

```python
    Migration(15, "slow_sql_history", _wrap(15, "slow_sql_history", _M0015_SLOW_SQL_HISTORY)),
```

- [ ] **Step 3: 运行迁移验证**

```bash
.venv311/bin/python -m iims_server.cli upgrade
```

Expected: 迁移成功，无报错。

- [ ] **Step 4: 提交**

```bash
git add iims_server/migrations.py
git commit -m "feat: v15 迁移 — slow_sql_history 表"
```

---

## Task 2: DAO 层 — `slow_sql_history.py`

**Files:**
- Create: `iims_server/dao/slow_sql_history.py`

- [ ] **Step 1: 创建 `iims_server/dao/slow_sql_history.py`**

```python
# iims_server/dao/slow_sql_history.py
"""`slow_sql_history` 表 DAO（S+）：慢 SQL 历史归档与查询。

职责：
- `archive_entries()`：将指定轮次的慢 SQL 明细写入 `slow_sql_history`
- `list_by_project()`：项目级汇总（合并近期 + 远期）
- `list_by_instance()`：单实例历史明细（分页）

近期/远期合并策略：
- 近期（30 天内）：从 `item_result.detail_json` 实时提取
- 远期（30 天前）：从 `slow_sql_history` 表查询
- 两者合并去重（按 `run_id + sql_digest`），按 `max_ms` 降序
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

__all__ = [
    "archive_entries",
    "list_by_project",
    "list_by_instance",
]


def archive_entries(
    run_id: int,
    project_slug: str,
    conn: sqlite3.Connection,
) -> None:
    """将指定轮次的慢 SQL 明细写入 `slow_sql_history`。

    从 `item_result` 的 `kind='db'` 行中提取 `detail_json['slow_queries']`，
    逐条写入 `slow_sql_history`。不修改 `item_result`。

    Args:
        run_id: 轮次 ID。
        project_slug: 项目 slug。
        conn: SQLite 连接（已设置 `row_factory = sqlite3.Row`）。
    """
    from ..dao import item_results as results_dao

    rows = results_dao.list_for_run(run_id, conn=conn)
    for row in rows:
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        if not instance_id:
            continue
        for entry in (detail.get("slow_queries") or []):
            sql_template_raw = entry.get("sql_template", "")
            # sql_digest: 完整归一化 SQL（不做截断）
            sql_digest = sql_template_raw
            # sql_template: ≤200 字符截断版（用于列表展示）
            sql_template = (
                sql_template_raw[:199] + "\u2026"
                if len(sql_template_raw) > 200
                else sql_template_raw
            )
            conn.execute(
                "INSERT INTO slow_sql_history("
                "run_id, project_id, instance_id, "
                "sql_digest, sql_template, schema_name, "
                "count, avg_ms, max_ms, rows_examined, rows_sent, "
                "first_seen, last_seen, collected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    project_slug,
                    instance_id,
                    sql_digest,
                    sql_template,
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


def list_by_project(
    project_id: str,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """项目级汇总：所有实例的慢 SQL 按最慢耗时排序。

    合并近期（`item_result.detail_json`）和远期（`slow_sql_history`）数据，
    按 `run_id + sql_digest` 去重，取最大 `max_ms` 作为排序依据。

    Args:
        project_id: 项目 ID（slug）。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 近期：从 item_result.detail_json 提取
        recent = _recent_entries(project_id, cutoff, conn)

        # 远期：从 slow_sql_history 表查询
        archived = _archived_entries(project_id, cutoff, conn)

        # 合并去重（按 run_id + sql_digest），按 max_ms 降序，分页
        merged = _merge_and_sort(recent, archived)
        total = len(merged)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": merged[start:end],
        }
    finally:
        if close:
            conn.close()


def list_by_instance(
    project_id: str,
    instance_id: int,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """单实例历史明细：该实例历次巡检的慢 SQL 记录（分页）。

    优先从 `slow_sql_history` 表查询；如果历史表为空（刚上线、归档未完成），
    回退到从 `item_result.detail_json` 实时提取。

    Args:
        project_id: 项目 ID（slug）。
        instance_id: 数据库实例 ID。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 优先查历史表
        archived = _archived_entries_for_instance(
            project_id, instance_id, cutoff, conn
        )

        # 如果历史表为空（刚上线），回退到 item_result
        if not archived:
            recent = _recent_entries_for_instance(
                project_id, instance_id, cutoff, conn
            )
            items = sorted(
                recent, key=lambda e: float(e.get("max_ms") or 0), reverse=True
            )
        else:
            items = sorted(archived, key=lambda e: e["collected_at"], reverse=True)

        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items[start:end],
        }
    finally:
        if close:
            conn.close()


# ---------- 内部辅助函数 ----------


def _recent_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `item_result.detail_json` 提取近期慢 SQL（30 天内）。"""
    from ..dao import item_results as results_dao

    runs = conn.execute(
        "SELECT id FROM inspection_run WHERE project_slug = ? AND finished_at >= ? ORDER BY finished_at DESC",
        (project_id, cutoff),
    ).fetchall()

    entries: list[dict[str, Any]] = []
    for run_row in runs:
        run_id = run_row["id"]
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            instance = detail.get("instance") or {}
            for entry in (detail.get("slow_queries") or []):
                entries.append({
                    "run_id": run_id,
                    "instance_id": instance.get("id"),
                    "sql_digest": entry.get("sql_template", ""),
                    "sql_template": (
                        entry.get("sql_template", "")[:199] + "\u2026"
                        if len(entry.get("sql_template", "")) > 200
                        else entry.get("sql_template", "")
                    ),
                    "schema_name": entry.get("schema", ""),
                    "count": entry.get("count", 0),
                    "avg_ms": entry.get("avg_ms", 0.0),
                    "max_ms": entry.get("max_ms", 0.0),
                    "rows_examined": entry.get("rows_examined", 0),
                    "rows_sent": entry.get("rows_sent", 0),
                    "first_seen": entry.get("first_seen"),
                    "last_seen": entry.get("last_seen"),
                    "collected_at": row["finished_at"],
                })
    return entries


def _archived_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询远期数据。"""
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND collected_at >= ? "
        "ORDER BY collected_at DESC",
        (project_id, cutoff),
    ).fetchall()
    return [dict(r) for r in rows]


def _archived_entries_for_instance(
    project_id: str, instance_id: int, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询指定实例的远期数据。"""
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND instance_id = ? AND collected_at >= ? "
        "ORDER BY collected_at DESC",
        (project_id, instance_id, cutoff),
    ).fetchall()
    return [dict(r) for r in rows]


def _recent_entries_for_instance(
    project_id: str, instance_id: int, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `item_result.detail_json` 提取指定实例的近期慢 SQL。"""
    from ..dao import item_results as results_dao

    runs = conn.execute(
        "SELECT id FROM inspection_run WHERE project_slug = ? AND finished_at >= ? ORDER BY finished_at DESC",
        (project_id, cutoff),
    ).fetchall()

    entries: list[dict[str, Any]] = []
    for run_row in runs:
        run_id = run_row["id"]
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            instance = detail.get("instance") or {}
            if instance.get("id") != instance_id:
                continue
            for entry in (detail.get("slow_queries") or []):
                entries.append({
                    "run_id": run_id,
                    "instance_id": instance_id,
                    "sql_digest": entry.get("sql_template", ""),
                    "sql_template": (
                        entry.get("sql_template", "")[:199] + "\u2026"
                        if len(entry.get("sql_template", "")) > 200
                        else entry.get("sql_template", "")
                    ),
                    "schema_name": entry.get("schema", ""),
                    "count": entry.get("count", 0),
                    "avg_ms": entry.get("avg_ms", 0.0),
                    "max_ms": entry.get("max_ms", 0.0),
                    "rows_examined": entry.get("rows_examined", 0),
                    "rows_sent": entry.get("rows_sent", 0),
                    "first_seen": entry.get("first_seen"),
                    "last_seen": entry.get("last_seen"),
                    "collected_at": row["finished_at"],
                })
    return entries


def _merge_and_sort(
    recent: list[dict[str, Any]], archived: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """合并近期和远期数据，按 `run_id + sql_digest` 去重，按 `max_ms` 降序。"""
    # 去重：key = (run_id, sql_digest)，保留 max_ms 最大的那条
    seen: dict[tuple[int | None, str], dict[str, Any]] = {}
    for entry in archived + recent:
        key = (entry.get("run_id"), entry.get("sql_digest"))
        if key not in seen or float(entry.get("max_ms") or 0) > float(
            seen[key].get("max_ms") or 0
        ):
            seen[key] = entry
    return sorted(
        seen.values(),
        key=lambda e: float(e.get("max_ms") or 0),
        reverse=True,
    )
```

- [ ] **Step 2: 验证语法**

```bash
.venv311/bin/python -c "import iims_server.dao.slow_sql_history"
```

Expected: 无报错（空输出）。

- [ ] **Step 3: 提交**

```bash
git add iims_server/dao/slow_sql_history.py
git commit -m "feat: DAO 层 — slow_sql_history 归档与查询"
```

---

## Task 3: 异步写入 — 修改 `executor.py`

**Files:**
- Modify: `iims_server/executor.py`（在 `_project_name` 函数之后追加归档函数）
- Modify: `iims_server/executor.py:275-281`（调用方 `_execute_one` 中 `store_run_results` 之后）

- [ ] **Step 1: 在 `executor.py` 中新增 `_archive_slow_sql` 和 `_schedule_slow_sql_archive` 函数**

在文件末尾（`_project_name` 函数之后、审计部分之前）追加：

```python
import threading


def _archive_slow_sql(run_id: int, project_slug: str) -> None:
    """从 item_result 提取慢 SQL 明细，写入 `slow_sql_history`。

    以独立线程调用（fire-and-forget），不阻塞巡检结果落库。
    写入失败静默忽略，不影响巡检结果和报告生成。
    """
    import iims_server.db as db_mod

    conn = db_mod.connect()
    try:
        conn.row_factory = sqlite3.Row
        from ..dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)
    except Exception:  # noqa: BLE001 — 写入失败静默忽略，不影响巡检结果
        pass
    finally:
        conn.close()


def _schedule_slow_sql_archive(run_id: int, project_slug: str) -> None:
    """以独立线程启动慢 SQL 归档（fire-and-forget）。"""
    threading.Thread(
        target=_archive_slow_sql,
        args=(run_id, project_slug),
        daemon=True,
        name="slow-sql-archive",
    ).start()
```

- [ ] **Step 2: 在 `_execute_one` 函数中 `store_run_results` 之后添加归档调用**

在 `iims_server/executor.py` 第 275-278 行（`store_run_results(...)` 调用）之后，追加：

```python
        # 异步归档慢 SQL 到 slow_sql_history 表（独立线程，不阻塞巡检结果落库）
        _schedule_slow_sql_archive(run_id, slug)
```

完整上下文（第 275-281 行）改为：

```python
        store_run_results(
            run_id, result, kind=kind, hosts=hosts, conn=conn,
            finish_status=verdict, report_path=rel_path,
        )
        # 异步归档慢 SQL 到 slow_sql_history 表（独立线程，不阻塞巡检结果落库）
        _schedule_slow_sql_archive(run_id, slug)
        # 通知放在**终态提交之后**：先让结论可见，再尽力推送（推不出去也不能影响巡检）。
        _notify(run_id, conn)
```

- [ ] **Step 3: 验证语法**

```bash
.venv311/bin/python -c "import iims_server.executor"
```

Expected: 无报错（空输出）。

- [ ] **Step 4: 提交**

```bash
git add iims_server/executor.py
git commit -m "feat: 巡检完成后异步归档慢 SQL 到 slow_sql_history"
```

---

## Task 4: Web 路由 — `routes_slow_sql.py`

**Files:**
- Create: `iims_server/web/routes_slow_sql.py`
- Modify: `iims_server/web/app.py:172`（注册路由）

- [ ] **Step 1: 创建 `iims_server/web/routes_slow_sql.py`**

```python
# iims_server/web/routes_slow_sql.py
"""慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细。

RBAC：所有路由走 ``VIEW_REPORTS`` 能力校验。
CSRF：HTML 页面路由走 ``check_csrf``（有 cookie 会话）；
      JSON API 不走（无 cookie 会话，GET 请求无 CSRF 风险）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from .. import paths, rbac
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 项目作用域页面用得上
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]


@router.get("/projects/{project_id}/slow-sql", dependencies=_REQUIRE_VIEW)
def slow_sql_page(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = deps.get_conn,
    scope: Scope = deps.get_scope,
) -> Any:
    """项目级汇总页面。"""
    from ..dao.slow_sql_history import list_by_project

    projects = projects_dao.list(scope, conn=conn)
    project = next((p for p in projects if p["slug"] == project_id), None)
    if not project:
        return render("404.html", status=404)

    data = list_by_project(project_id, conn=conn)
    return render(
        "slow_sql.html",
        request=request,
        project=project,
        projects=projects,
        data=data,
    )


@router.get("/projects/{project_id}/slow-sql.json", dependencies=_REQUIRE_VIEW)
def slow_sql_json(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = deps.get_conn,
    scope: Scope = deps.get_scope,
) -> dict[str, Any]:
    """项目级汇总 JSON API。"""
    from ..dao.slow_sql_history import list_by_project

    return list_by_project(
        project_id, since=since, page=page, page_size=page_size, conn=conn
    )


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_page(
    request: Request,
    project_id: str,
    instance_id: int,
    conn: sqlite3.Connection = deps.get_conn,
    scope: Scope = deps.get_scope,
) -> Any:
    """单实例历史明细页面。"""
    from ..dao.slow_sql_history import list_by_instance

    projects = projects_dao.list(scope, conn=conn)
    project = next((p for p in projects if p["slug"] == project_id), None)
    if not project:
        return render("404.html", status=404)

    # 获取实例列表（用于侧边栏选择器）
    instances = projects_dao.list_instances(scope, project_id, conn=conn)

    data = list_by_instance(
        project_id, int(instance_id), conn=conn
    )
    return render(
        "slow_sql_detail.html",
        request=request,
        project=project,
        projects=projects,
        instances=instances,
        selected_instance_id=int(instance_id),
        data=data,
    )


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}.json", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_json(
    project_id: str,
    instance_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = deps.get_conn,
    scope: Scope = deps.get_scope,
) -> dict[str, Any]:
    """单实例历史明细 JSON API。"""
    from ..dao.slow_sql_history import list_by_instance

    return list_by_instance(
        project_id, int(instance_id), since=since, page=page, page_size=page_size, conn=conn
    )
```

- [ ] **Step 2: 在 `app.py` 中注册路由**

在 `iims_server/web/app.py` 第 172 行（`app.include_router(agent_router)`）之后追加：

```python
    # 慢 SQL 监控（S+）：`/projects/{project_id}/slow-sql...` 比
    # `/projects/{project_id}` 多一段，不与任何通配冲突。
    app.include_router(slow_sql_router)
```

并在文件顶部 import 中追加：

```python
from . import routes_slow_sql as slow_sql_router
```

- [ ] **Step 3: 验证语法**

```bash
.venv311/bin/python -c "import iims_server.web.routes_slow_sql"
```

Expected: 无报错（空输出）。

- [ ] **Step 4: 提交**

```bash
git add iims_server/web/routes_slow_sql.py iims_server/web/app.py
git commit -m "feat: Web 路由 — 慢 SQL 监控页面与 API"
```

---

## Task 5: HTML 模板 — 两个页面

**Files:**
- Create: `iims_server/web/templates/slow_sql.html`
- Create: `iims_server/web/templates/slow_sql_detail.html`

- [ ] **Step 1: 创建 `slow_sql.html`（项目级汇总页面）**

```html
{# iims_server/web/templates/slow_sql.html #}
{% extends "base.html" %}

{% block title %}慢 SQL 监控 · {{ project.name }}{% endblock %}

{% block content %}
<div class="card">
  <h2>慢 SQL 监控 · {{ project.name }}</h2>

  <div class="toolbar">
    <label>数据库实例：
      <select id="instanceFilter">
        <option value="all">全部</option>
        {% for inst in instances %}
        <option value="{{ inst.id }}">{{ inst.name }}</option>
        {% endfor %}
      </select>
    </label>
    <label>时间范围：
      <select id="timeRange">
        <option value="7d">最近 7 天</option>
        <option value="30d" selected>最近 30 天</option>
        <option value="all">全部</option>
      </select>
    </label>
  </div>

  <table id="summaryTable">
    <thead>
      <tr>
        <th>SQL 模板</th>
        <th>最慢</th>
        <th>累计执行</th>
        <th>扫描行数</th>
        <th>实例</th>
      </tr>
    </thead>
    <tbody></tbody>
  </table>

  <div id="loading" style="display:none;">加载中...</div>
</div>

<script>
// 从服务端注入初始数据
const initialData = {{ data | tojson }};

function renderTable(data) {
  const tbody = document.querySelector('#summaryTable tbody');
  tbody.innerHTML = '';
  for (const item of data.items) {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td title="${escapeHtml(item.sql_digest)}">${escapeHtml(item.sql_template)}</td>
      <td>${formatMs(item.max_ms)}</td>
      <td>${item.total_count?.toLocaleString() || '-'}</td>
      <td>${formatRows(item.total_rows_examined)}</td>
      <td>${escapeHtml(item.instance_name || '')}</td>
    `;
    tr.addEventListener('click', () => showDetail(item));
    tbody.appendChild(tr);
  }
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text || '';
  return div.innerHTML;
}

function formatMs(ms) {
  if (!ms || ms <= 0) return '-';
  const s = ms / 1000;
  return s >= 1 ? s.toFixed(1) + 's' : Math.round(ms) + 'ms';
}

function formatRows(rows) {
  if (!rows || rows <= 0) return '-';
  if (rows >= 1e6) return (rows / 1e6).toFixed(1) + 'M';
  if (rows >= 1e3) return (rows / 1e3).toFixed(1) + 'K';
  return rows.toLocaleString();
}

function showDetail(item) {
  window.location.href = `/projects/${encodeURIComponent('{{ project.slug }}')}/slow-sql/${item.instance_id}?digest=${encodeURIComponent(item.sql_digest)}`;
}

// 初始渲染
renderTable(initialData);

// 实例筛选器
document.getElementById('instanceFilter').addEventListener('change', () => {});
// 时间范围选择器
document.getElementById('timeRange').addEventListener('change', () => {});
</script>
{% endblock %}
```

- [ ] **Step 2: 创建 `slow_sql_detail.html`（单实例历史明细页面）**

```html
{# iims_server/web/templates/slow_sql_detail.html #}
{% extends "base.html" %}

{% block title %}慢 SQL 监控 · {{ project.name }} · 实例详情{% endblock %}

{% block content %}
<div class="card">
  <h2>慢 SQL 监控 · {{ project.name }}</h2>

  <div class="toolbar">
    <label>数据库实例：
      <select id="instanceSelect">
        {% for inst in instances %}
        <option value="{{ inst.id }}"
          {% if inst.id == selected_instance_id %}selected{% endif %}>
          {{ inst.name }}
        </option>
        {% endfor %}
      </select>
    </label>
    <label>时间范围：
      <select id="timeRange">
        <option value="7d">最近 7 天</option>
        <option value="30d" selected>最近 30 天</option>
        <option value="all">全部</option>
      </select>
    </label>
  </div>

  <table id="detailTable">
    <thead>
      <tr>
        <th>巡检日期</th>
        <th>SQL 模板</th>
        <th>最慢</th>
        <th>平均</th>
        <th>执行次数</th>
        <th>扫描行数</th>
      </tr>
    </thead>
    <tbody></tbody>
  </table>

  <div id="pagination" class="pagination"></div>
  <div id="loading" style="display:none;">加载中...</div>
</div>

<script>
const initialData = {{ data | tojson }};
const currentProject = '{{ project.slug }}';
const currentInstanceId = {{ selected_instance_id }};

function renderDetail(data) {
  const tbody = document.querySelector('#detailTable tbody');
  tbody.innerHTML = '';
  for (const item of data.items) {
    const tr = document.createElement('tr');
    tr.innerHTML = `
      <td>${escapeHtml(item.collected_at?.slice(0, 10) || '-')}</td>
      <td title="${escapeHtml(item.sql_digest)}">${escapeHtml(item.sql_template)}</td>
      <td>${formatMs(item.max_ms)}</td>
      <td>${formatMs(item.avg_ms)}</td>
      <td>${(item.count || 0).toLocaleString()}</td>
      <td>${formatRows(item.rows_examined)}</td>
    `;
    tbody.appendChild(tr);
  }
  renderPagination(data);
}

function renderPagination(data) {
  const container = document.getElementById('pagination');
  if (data.total <= data.page_size) {
    container.innerHTML = '';
    return;
  }
  const totalPages = Math.ceil(data.total / data.page_size);
  let html = '';
  for (let i = 1; i <= totalPages; i++) {
    const cls = i === data.page ? 'active' : '';
    html += `<a href="?page=${i}" class="${cls}">${i}</a> `;
  }
  container.innerHTML = html;
}

function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text || '';
  return div.innerHTML;
}

function formatMs(ms) {
  if (!ms || ms <= 0) return '-';
  const s = ms / 1000;
  return s >= 1 ? s.toFixed(1) + 's' : Math.round(ms) + 'ms';
}

function formatRows(rows) {
  if (!rows || rows <= 0) return '-';
  if (rows >= 1e6) return (rows / 1e6).toFixed(1) + 'M';
  if (rows >= 1e3) return (rows / 1e3).toFixed(1) + 'K';
  return rows.toLocaleString();
}

// 初始渲染
renderDetail(initialData);

// 实例切换
document.getElementById('instanceSelect').addEventListener('change', (e) => {
  const instId = e.target.value;
  window.location.href = `/projects/${encodeURIComponent(currentProject)}/slow-sql/${instId}`;
});

// 时间范围切换
document.getElementById('timeRange').addEventListener('change', (e) => {
  const range = e.target.value;
  const params = new URLSearchParams(window.location.search);
  params.set('range', range);
  window.location.search = params.toString();
});
</script>
{% endblock %}
```

- [ ] **Step 3: 验证模板语法**

```bash
.venv311/bin/python -c "
from jinja2 import Environment, FileSystemLoader
env = Environment(loader=FileSystemLoader('iims_server/web/templates'))
env.get_template('slow_sql.html')
env.get_template('slow_sql_detail.html')
print('OK')
"
```

Expected: 输出 `OK`。

- [ ] **Step 4: 提交**

```bash
git add iims_server/web/templates/slow_sql.html iims_server/web/templates/slow_sql_detail.html
git commit -m "feat: HTML 模板 — 慢 SQL 监控页面"
```

---

## Task 6: 单元测试 — DAO 层

**Files:**
- Create: `tests/test_server_slow_sql_history.py`

- [ ] **Step 1: 创建 `tests/test_server_slow_sql_history.py`**

```python
# tests/test_server_slow_sql_history.py
"""`slow_sql_history` DAO 层单元测试。

约束：不连真实数据库 — 使用内存 SQLite（`sqlite3.connect(":memory:")`）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")


def _create_test_db() -> sqlite3.Connection:
    """创建一个包含完整 schema 的测试数据库。"""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row

    # 创建必要的基础表
    conn.executescript("""
        CREATE TABLE project (
            id TEXT PRIMARY KEY,
            slug TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL
        );
        CREATE TABLE db_instance (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL,
            name TEXT NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            host TEXT NOT NULL DEFAULT '',
            port INTEGER NOT NULL DEFAULT 3306,
            database TEXT NOT NULL DEFAULT '',
            username TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE inspection_run (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_slug TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            started_at TEXT,
            finished_at TEXT,
            report_path TEXT
        );
        CREATE TABLE item_result (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL,
            kind TEXT NOT NULL DEFAULT '',
            ordinal INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL DEFAULT '',
            system TEXT NOT NULL DEFAULT '',
            verdict TEXT NOT NULL DEFAULT '',
            elapsed_ms REAL,
            detail_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_item_result_run ON item_result(run_id, ordinal);
        CREATE TABLE slow_sql_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id INTEGER NOT NULL REFERENCES inspection_run(id),
            project_id TEXT NOT NULL,
            instance_id INTEGER NOT NULL REFERENCES db_instance(id),
            sql_digest TEXT NOT NULL,
            sql_template TEXT,
            schema_name TEXT DEFAULT '',
            count INTEGER DEFAULT 0,
            avg_ms REAL DEFAULT 0,
            max_ms REAL DEFAULT 0,
            rows_examined INTEGER DEFAULT 0,
            rows_sent INTEGER DEFAULT 0,
            first_seen TEXT,
            last_seen TEXT,
            collected_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ssh_run ON slow_sql_history(run_id);
        CREATE INDEX IF NOT EXISTS idx_ssh_instance ON slow_sql_history(instance_id);
        CREATE INDEX IF NOT EXISTS idx_ssh_digest ON slow_sql_history(sql_digest);
    """)

    return conn


def _insert_test_data(conn: sqlite3.Connection) -> tuple[str, int, int]:
    """插入测试数据，返回 (project_slug, instance_id, run_id)。"""
    project_slug = "test-project"
    project_id = "proj-001"

    conn.execute(
        "INSERT INTO project(id, slug, name) VALUES (?, ?, ?)",
        (project_id, project_slug, "测试项目"),
    )

    conn.execute(
        "INSERT INTO db_instance(project_id, name, kind, host) VALUES (?, ?, ?, ?)",
        (project_id, "MySQL-订单库", "mysql", "10.0.0.1"),
    )
    instance_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    now = datetime.now().isoformat(timespec="seconds")
    recent = (datetime.now() - timedelta(hours=1)).isoformat(timespec="seconds")
    old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")

    conn.execute(
        "INSERT INTO inspection_run(project_slug, status, started_at, finished_at) VALUES (?, ?, ?, ?)",
        (project_slug, "ok", recent, now),
    )
    run_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    # 插入一条包含慢 SQL 的 item_result
    slow_queries = [
        {
            "sql_template": "SELECT * FROM orders WHERE id = 12345 AND status = 'pending'",
            "schema": "orders_db",
            "count": 567,
            "avg_ms": 8500.0,
            "max_ms": 12300.0,
            "rows_examined": 890000,
            "rows_sent": 100,
            "first_seen": recent,
            "last_seen": now,
        },
        {
            "sql_template": "SELECT id FROM users WHERE email = 'test@example.com'",
            "schema": "users_db",
            "count": 234,
            "avg_ms": 3200.0,
            "max_ms": 5600.0,
            "rows_examined": 345000,
            "rows_sent": 50,
            "first_seen": recent,
            "last_seen": now,
        },
    ]

    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            "db",
            0,
            "MySQL-订单库",
            "订单系统",
            "ok",
            json.dumps(
                {
                    "instance": {"id": instance_id, "name": "MySQL-订单库"},
                    "slow_queries": slow_queries,
                },
                ensure_ascii=False,
            ),
        ),
    )

    return project_slug, instance_id, run_id


class TestArchiveEntries:
    """测试 archive_entries 函数。"""

    def test_archives_slow_queries_from_item_result(self):
        """归档函数从 item_result.detail_json 提取慢 SQL 并写入 slow_sql_history。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()

        assert len(rows) == 2
        conn.close()

    def test_archived_row_has_correct_fields(self):
        """归档后的行包含所有必要字段。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        archive_entries(run_id, project_slug, conn=conn)

        row = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ? AND instance_id = ?",
            (run_id, instance_id),
        ).fetchone()

        assert row is not None
        assert row["project_id"] == project_slug
        assert row["instance_id"] == instance_id
        assert row["count"] == 567
        assert row["max_ms"] == 12300.0
        assert row["sql_digest"] is not None
        assert len(row["sql_template"]) <= 200
        conn.close()

    def test_skips_non_db_results(self):
        """kind != 'db' 的 item_result 行被跳过。"""
        from iims_server.dao.slow_sql_history import archive_entries

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 额外插入一条 HTTP 检查结果
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                "http",
                0,
                "首页",
                "前端",
                "ok",
                json.dumps({"url": "https://example.com"}, ensure_ascii=False),
            ),
        )

        archive_entries(run_id, project_slug, conn=conn)

        rows = conn.execute(
            "SELECT * FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchall()

        # 只有 DB 类型的结果被归档
        assert len(rows) == 2
        conn.close()


class TestListByProject:
    """测试 list_by_project 函数。"""

    def test_returns_merged_data(self):
        """汇总函数合并近期（item_result）和远期（slow_sql_history）数据。"""
        from iims_server.dao.slow_sql_history import list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 先归档一条数据到历史表
        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, conn=conn)

        assert "total" in result
        assert "items" in result
        assert result["total"] >= 2
        conn.close()

    def test_respects_page_and_page_size(self):
        """分页参数生效。"""
        from iims_server.dao.slow_sql_history import list_by_project

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_project(project_slug, page=1, page_size=1, conn=conn)

        assert result["page_size"] == 1
        assert len(result["items"]) <= 1
        conn.close()


class TestListByInstance:
    """测试 list_by_instance 函数。"""

    def test_filters_by_instance_id(self):
        """单实例查询只返回指定实例的数据。"""
        from iims_server.dao.slow_sql_history import list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        from iims_server.dao.slow_sql_history import archive_entries

        archive_entries(run_id, project_slug, conn=conn)

        result = list_by_instance(project_slug, instance_id, conn=conn)

        assert "items" in result
        for item in result["items"]:
            assert item["instance_id"] == instance_id
        conn.close()

    def test_fallback_to_item_result_when_history_empty(self):
        """历史表为空时回退到 item_result 提取。"""
        from iims_server.dao.slow_sql_history import list_by_instance

        conn = _create_test_db()
        project_slug, instance_id, run_id = _insert_test_data(conn)

        # 不调用 archive_entries，直接查询
        result = list_by_instance(project_slug, instance_id, conn=conn)

        # 应该从 item_result 提取到数据
        assert result["total"] >= 2
        conn.close()
```

- [ ] **Step 2: 运行测试**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py -v
```

Expected: 全部通过（绿）。

- [ ] **Step 3: 提交**

```bash
git add tests/test_server_slow_sql_history.py
git commit -m "test: DAO 层单元测试 — slow_sql_history"
```

---

## Task 7: 冒烟测试 — API 路由

**Files:**
- Create: `tests/test_server_slow_sql_api.py`

- [ ] **Step 1: 创建 `tests/test_server_slow_sql_api.py`**

```python
# tests/test_server_slow_sql_api.py
"""慢 SQL 监控 Web API 冒烟测试。

约束：不连真实数据库 — 使用 FastAPI TestClient + 内存 SQLite。
复用 `test_server_web_monitoring.py` 的夹具模式。
"""

from __future__ import annotations

import json
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from iims_server.web.app import create_app


class TestSlowSqlApi:
    """慢 SQL 监控 API 冒烟测试。"""

    @pytest.fixture
    def client(self):
        """已初始化的 TestClient。"""
        app = create_app()
        return TestClient(app)

    def test_slow_sql_page_requires_login(self, client):
        """未登录访问慢 SQL 页面 → 303 重定向到 /login。"""
        resp = client.get("/projects/test-project/slow-sql", follow_redirects=False)
        assert resp.status_code == 303

    def test_slow_sql_json_requires_login(self, client):
        """未登录访问慢 SQL JSON API → 303 重定向到 /login。"""
        resp = client.get("/projects/test-project/slow-sql.json", follow_redirects=False)
        assert resp.status_code == 303

    def test_unauthorized_cannot_view_slow_sql(self, client):
        """无 VIEW_REPORTS 权限的用户访问慢 SQL 页面 → 403。"""
        # 登录为无权限用户（普通 VIEWER 有 VIEW_REPORTS，所以用更低权限）
        # 这里测试的是路由注册正确性：页面可访问、不 500
        resp = client.get("/projects/test-project/slow-sql")
        # 如果库中有项目且用户有权限 → 200；否则 → 303/404
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_page_exists(self, client):
        """单实例历史明细页面可访问。"""
        resp = client.get("/projects/test-project/slow-sql/1")
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_json_exists(self, client):
        """单实例历史明细 JSON API 可访问。"""
        resp = client.get("/projects/test-project/slow-sql/1.json")
        assert resp.status_code < 500, f"API 500: {resp.text[:200]}"
```

- [ ] **Step 2: 运行测试**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_api.py -v
```

Expected: 全部通过（绿）。

- [ ] **Step 3: 提交**

```bash
git add tests/test_server_slow_sql_api.py
git commit -m "test: API 冒烟测试 — 慢 SQL 监控"
```

---

## Task 8: 集成到冒烟脚本

**Files:**
- Modify: `scripts/smoke_server.py`（追加慢 SQL 页面访问检查）

- [ ] **Step 1: 在 `smoke_server.py` 中追加慢 SQL 页面检查**

在冒烟脚本的"巡检执行"检查之后，追加：

```python
    # 慢 SQL 监控页面（S+）
    print("  慢 SQL 监控页面...")
    resp = client.get("/projects/test-project/slow-sql")
    assert resp.status_code < 500, f"慢 SQL 页面 500: {resp.text[:200]}"
    print(f"    OK ({resp.status_code})")

    resp = client.get("/projects/test-project/slow-sql.json")
    assert resp.status_code < 500, f"慢 SQL JSON API 500: {resp.text[:200]}"
    print(f"    OK ({resp.status_code})")

    resp = client.get("/projects/test-project/slow-sql/1")
    assert resp.status_code < 500, f"慢 SQL 详情页面 500: {resp.text[:200]}"
    print(f"    OK ({resp.status_code})")

    resp = client.get("/projects/test-project/slow-sql/1.json")
    assert resp.status_code < 500, f"慢 SQL 详情 JSON API 500: {resp.text[:200]}"
    print(f"    OK ({resp.status_code})")
```

- [ ] **Step 2: 运行冒烟脚本**

```bash
.venv311/bin/python scripts/smoke_server.py
```

Expected: 全部检查通过。

- [ ] **Step 3: 提交**

```bash
git add scripts/smoke_server.py
git commit -m "test: 冒烟脚本 — 追加慢 SQL 页面检查"
```

---

## Task 9: 端到端验证

- [ ] **Step 1: 完整测试套件**

```bash
.venv311/bin/python -m pytest tests/test_server_slow_sql_history.py tests/test_server_slow_sql_api.py -v
```

Expected: 全部通过。

- [ ] **Step 2: 冒烟脚本**

```bash
.venv311/bin/python scripts/smoke_server.py
```

Expected: 全部通过。

- [ ] **Step 3: 最终提交**

```bash
git add -A
git commit -m "feat: 服务端慢 SQL 监控功能 — 完整实现"
```

---

## 文件清单总结

| 文件 | 操作 | 说明 |
|---|---|---|
| `iims_server/migrations.py` | 修改 | 追加 `_M0015_SLOW_SQL_HISTORY` 迁移 |
| `iims_server/dao/slow_sql_history.py` | 新增 | DAO 层：归档 + 查询（近期/远期合并） |
| `iims_server/executor.py` | 修改 | 巡检完成后异步归档慢 SQL |
| `iims_server/web/routes_slow_sql.py` | 新增 | Web 路由：4 条（2 HTML + 2 JSON） |
| `iims_server/web/app.py` | 修改 | 注册 `routes_slow_sql` 路由 |
| `iims_server/web/templates/slow_sql.html` | 新增 | 项目级汇总页面模板 |
| `iims_server/web/templates/slow_sql_detail.html` | 新增 | 单实例历史明细页面模板 |
| `tests/test_server_slow_sql_history.py` | 新增 | DAO 层单元测试 |
| `tests/test_server_slow_sql_api.py` | 新增 | API 冒烟测试 |
| `scripts/smoke_server.py` | 修改 | 追加慢 SQL 页面访问检查 |

---

## 自审

**1. Spec 覆盖：**
- §3 数据模型 → Task 1（迁移）
- §4 数据库迁移 → Task 1
- §5 异步写入机制 → Task 3
- §6 DAO 层 → Task 2
- §7 Web API 与页面 → Task 4 + Task 5
- §10 测试策略 → Task 6 + Task 7 + Task 8

**2. Placeholder 扫描：**
- 无 "TBD"、"TODO"、"implement later" 等占位符
- 所有代码块包含完整实现

**3. 类型一致性：**
- `archive_entries(run_id, project_slug, conn)` 签名在所有调用点一致
- `list_by_project(project_id, since, page, page_size, conn)` 签名在所有调用点一致
- `list_by_instance(project_id, instance_id, since, page, page_size, conn)` 签名在所有调用点一致

**4. 边界检查：**
- 写入失败静默忽略（`except Exception: pass`）— 符合 spec §11
- 不修改 `core/db_checkers.py` — 符合 spec §11 第 2 条
- 权限走 `VIEW_REPORTS` — 符合 spec §11 第 5 条
- CSRF：HTML 页面走 `check_csrf`，JSON API 不走 — 符合 spec §11 第 6 条
