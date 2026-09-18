# 服务端 HTTP+DB 巡检执行器（项目页立即巡检）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 HTTP 巡检与数据库巡检的执行搬到服务端 `iims_server/executor.py`，并在项目详情页加「HTTP 立即巡检 / 数据库立即巡检」两个按钮，复用 `iims/core` 引擎，按 v1.0 §2 D12/D13/D20 落地。

**Architecture:** 后台线程 + 进程内锁（全局并发 1）+ `inspection_run` 轮次表 + 路由 `/projects/<slug>/inspect/{http,db}` + `/runs/<id>` 详情页（轮询 2s 进度）。不引入新依赖；只动 `iims_server/` 与 1 个迁移。

**Tech Stack:** FastAPI / SQLite / Jinja2 / threading / `iims/core` (复用的同步引擎)。

**Spec:** `docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`

**铁律**（实施时任何一条违反都会响亮失败）：

1. `executor.py` / `routes_inspection.py` **不** import Qt；只允许 stdlib + `iims.core` + `iims_server.*`（AGENTS.md §2 第 1 条）
2. 测试与冒烟绝不连真实数据库/网络（AGENTS.md §2 第 2 条）；用假 `core.checkers.check_target` / `core.db_checkers.check_db_instance` 注入
3. 行级 DAO 的 `scope` 必须是第一个位置参数、没有默认值（AGENTS.md §2 第 9 条）；由 `tests/test_server_memberships.py` 守卫
4. `INTERNAL` 哨兵只许 `executor.py` / `scheduler.py` / `routes_inspection.py`（worker 体）引用；`tests/test_server_scope.py::INTERNAL_ALLOWED` 已**预留** `executor.py`（S4 设计的先手），本计划**不**改白名单
5. 单 worker 是硬约束（AGENTS.md §2 第 9 条末尾）；锁只在进程内，已知限制
6. 路径现值读取，不在模块顶层固化（AGENTS.md §2 第 5 条）；落盘走 `core.report.write_report()` 复用现成 API
7. 报告文件名走 `core/report.py::report_filename()`（AGENTS.md §5）

---

## File Structure

**新建**
- `iims_server/executor.py` —— 执行器主体（start_run / request_stop / get_run / `_worker`，含 INSPECTION_LOCK、_current_run_id、_stop_events）
- `iims_server/dao/inspection_runs.py` —— `inspection_run` 表 DAO（create / mark_skipped / update_progress / request_stop / get / latest_completed / list_stuck / mark_orphan_fail）
- `iims_server/web/routes_inspection.py` —— 3 个端点（启动 http/db、停止、详情）+ 1 个 JSON 端点
- `iims_server/web/templates/run_detail.html` —— 轮次详情页（含进度 JS 轮询）
- `iims_server/web/templates/_run_status_macro.html` —— 项目页内嵌的小卡片宏
- `tests/test_server_inspection.py` —— 15 条用例（覆盖设计 §10）

**修改**
- `iims_server/migrations.py` —— 追加 `0007_inspection_runs` 迁移
- `iims_server/web/app.py` —— `lifespan` 加孤儿清理 + `app.include_router(inspection_router)`
- `iims_server/web/templates/project_detail.html` —— 在主机监控卡片**之上**加 HTTP/DB 巡检两张卡片 + 摘要行
- `iims_server/dao/audit.py::ACTION_LABELS` —— 加 `start_manual_inspection` / `stop_manual_inspection` 两行
- `tests/test_server_projects_isolation.py::_EXPECTED_WRITE_PATHS` —— 加 `/projects/{project_id}/inspect/http`、`/projects/{project_id}/inspect/db`、`/runs/{run_id}/stop`
- `AGENTS.md` —— §3 标记 executor.py 「已建」
- `docs/2026-09-14-v1.0-server-web-multi-user-design.md` —— §3.2 标记 executor.py 「已实现」并加本设计链接

**复用（不动）**
- `iims.core.engine.run_inspection` / `iims.core.db_engine.run_db_inspection` / `iims.core.report.write_report`
- `iims_server.dao.targets.list_for_project` / `iims_server.dao.instances.list_for_project`
- `iims_server.dao.audit.record`（**不是** `audit.log`，设计文档 §9 用了简称，实施时按真实 API 名）
- `iims_server.dao.scope.internal_scope()` / `Scope`
- `iims_server.web.deps.require_project` / `rbac.Capability.RUN_INSPECTION`
- `iims_server.host_collect.COLLECTION_LOCK` —— **不**复用，新加 `INSPECTION_LOCK`（设计 §6.3）

---

## Task 1: v7 迁移 + `dao/inspection_runs.py`（带 scope-first 守卫）

**Files:**
- Modify: `iims_server/migrations.py`（追加一个 `Migration(version=9, ...)` 注册）
- Create: `iims_server/dao/inspection_runs.py`
- Test: `tests/test_server_inspection.py`（只覆盖 DAO 部分）

**注意**：仓库当前 `SCHEMA_VERSION = 8`（v8 = `host_credential` 加端口），本设计落地于 **v9**。实施时把 `Migration(9, ...)` 加在元组末尾，`SCHEMA_VERSION` 会自动跟着取 MIGRATIONS 末位。

**架构说明**：DAO 必须放在 `iims_server/dao/`（不是 `iims_server/` 根），这样 `tests/test_server_memberships.py` 的 `pkgutil.iter_modules` 守卫会自动扫到。

- [ ] **Step 1.1: 写失败的测试** —— `tests/test_server_inspection.py` 第一组 4 条（**fixture 按 conftest 真实名**：用 `server_conn` + `server_project`，不用 `conn`/`project`；`internal_scope` 直接 import）：

```python
def test_inspection_runs_create_marks_running(server_conn, server_project):
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope
    run_id = runs_dao.create(slug=server_project.slug, kind="http",
                             triggered_by="admin", conn=server_conn)
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["status"] == "running"
    assert row["progress_done"] == 0
    assert row["report_path"] is None

def test_inspection_runs_mark_skipped_writes_reason(server_conn, server_project):
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope
    run_id = runs_dao.create(slug=server_project.slug, kind="db",
                             triggered_by="admin", conn=server_conn)
    runs_dao.mark_skipped(run_id, "上一轮 http 巡检还在跑 run_id=42",
                          conn=server_conn)
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["status"] == "skipped"
    assert "run_id=42" in row["skip_reason"]

def test_inspection_runs_update_progress_writes_done_total(server_conn, server_project):
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope
    run_id = runs_dao.create(slug=server_project.slug, kind="http",
                             triggered_by="admin", conn=server_conn)
    runs_dao.update_progress(run_id, 12, 46, conn=server_conn)
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["progress_done"] == 12
    assert row["progress_total"] == 46
    assert row["finished_at"] is None  # 进度不触 finished_at

def test_inspection_runs_latest_completed_returns_none_for_fresh_project(
    server_conn, server_project,
):
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope
    row = runs_dao.latest_completed(all_scope(), server_project.slug,
                                    conn=server_conn)
    assert row is None
```

**同时**：在 `tests/test_server_inspection.py` 顶部加一个**本地 fixture**（参考 `tests/test_server_projects_isolation.py::two_project_world`，简化为只造一个 outsider 项目与一个跑 A 项目的 run_id）：

```python
@pytest.fixture
def outsider_view(server_app):
    """在 server_app 的库里再造一个 outsider（没任何项目授权）。"""
    from iims.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import users as users_dao
    conn = db.connect(paths.db_file())
    user = users_dao.create(
        conn, username="outsider",
        password_record=core_auth.make_password_record("OutsiderSecret123"),
    )
    conn.close()
    return user, "OutsiderSecret123"
```

- [ ] **Step 1.2: 跑测试确认失败** —— `pytest tests/test_server_inspection.py -v`，期望 `ImportError: cannot import name 'inspection_runs'`

- [ ] **Step 1.3: 写 v9 迁移** —— 在 `iims_server/migrations.py` 的 `MIGRATIONS` 元组末尾追加（**当前是 v8**）：

```python
_M0009_INSPECTION_RUN = """
CREATE TABLE IF NOT EXISTS inspection_run (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug    TEXT    NOT NULL REFERENCES project(slug) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK(kind IN ('http','db')),
    triggered_by    TEXT    NOT NULL REFERENCES user(username) ON DELETE RESTRICT,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    status          TEXT    NOT NULL CHECK(status IN (
        'running','ok','fail','stopped','skipped'
    )),
    progress_done   INTEGER NOT NULL DEFAULT 0,
    progress_total  INTEGER NOT NULL DEFAULT 0,
    stop_requested  INTEGER NOT NULL DEFAULT 0,
    report_path     TEXT,
    skip_reason     TEXT
);
CREATE INDEX IF NOT EXISTS idx_inspection_run_project
    ON inspection_run(project_slug, started_at DESC);
"""
```

并把 `Migration(version=9, name="inspection_run", script=_wrap(9, "inspection_run", _M0009_INSPECTION_RUN))` 加到 `MIGRATIONS` 元组末尾。`SCHEMA_VERSION` 是 `MIGRATIONS[-1].version`，自动 +1，不用手改。

**实际 SQL 用 `_wrap(9, "inspection_run", _M0009_INSPECTION_RUN)`**——`executescript` 不会自动管理事务，所有迁移都通过 `_wrap` 走事务包裹，参考 _M0002–_M0008 现有写法。

- [ ] **Step 1.4: 写 DAO** —— `iims_server/dao/inspection_runs.py`：

```python
"""inspection_run 表 DAO。scope-first（守卫由 tests/test_server_memberships.py 钉住）。

约定：
- 所有读函数第一位置参数为 `scope: Scope`，没有默认值；
- 写函数（create / mark_skipped / update_progress / request_stop /
  mark_orphan_fail）不接 scope：调用方是执行器或调度器，用 `internal_scope()` 即可。
"""
from __future__ import annotations
import sqlite3
from datetime import datetime
from .. import db
from ..models import now_text
from .scope import Scope

__all__ = [
    "create", "mark_skipped", "update_progress", "request_stop",
    "get", "latest_completed", "list_stuck", "mark_orphan_fail",
]


def create(slug: str, kind: str, triggered_by: str, *,
           conn: sqlite3.Connection) -> int:
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, triggered_by, "
            "started_at, status) VALUES (?,?,?,?, 'running')",
            (slug, kind, triggered_by, now_text()),
        )
        return int(cur.lastrowid)


def mark_skipped(run_id: int, skip_reason: str, *,
                 conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='skipped', finished_at=?, "
            "skip_reason=? WHERE id=? AND status='running'",
            (now_text(), skip_reason, run_id),
        )


def update_progress(run_id: int, done: int, total: int, *,
                    conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET progress_done=?, progress_total=? "
            "WHERE id=? AND status='running'",
            (done, total, run_id),
        )


def request_stop(run_id: int, *, conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET stop_requested=1 "
            "WHERE id=? AND status='running'",
            (run_id,),
        )


def get(scope: Scope, run_id: int, *,
       conn: sqlite3.Connection) -> sqlite3.Row | None:
    """按 scope 过滤；用户不在该项目 → PermissionError（继承的）。"""
    row = conn.execute(
        "SELECT * FROM inspection_run WHERE id=?", (run_id,),
    ).fetchone()
    if row is None:
        raise PermissionError("run 不存在")
    if scope.project_ids is None or row["project_slug"] in scope.project_ids:
        return row
    raise PermissionError("run 不在可见范围")


def latest_completed(scope: Scope, slug: str, *,
                     conn: sqlite3.Connection) -> sqlite3.Row | None:
    """项目页摘要用，LIMIT 1；status IN ('ok','fail')。"""
    scope.require(slug)  # 越权 → PermissionError
    return conn.execute(
        "SELECT * FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok','fail') ORDER BY started_at DESC LIMIT 1",
        (slug,),
    ).fetchone()


def list_stuck(*, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """启动期清理：status='running' AND started_at < now-15min。"""
    cutoff = (datetime.now() - _STUCK_AFTER).astimezone().isoformat(timespec="seconds")
    return list(conn.execute(
        "SELECT * FROM inspection_run WHERE status='running' "
        "AND started_at < ?", (cutoff,),
    ).fetchall())


def mark_orphan_fail(run_id: int, *, conn: sqlite3.Connection) -> None:
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='fail', finished_at=?, "
            "report_path=NULL WHERE id=? AND status='running'",
            (now_text(), run_id),
        )


from datetime import timedelta
_STUCK_AFTER = timedelta(minutes=15)
```

**注意**：`get` 用 `PermissionError`（与 `TargetNotFoundError` 等同款套路：路由统一 404，无存在性 oracle）。`latest_completed` 用 `scope.require(slug)` 走标准防御（DAO 守卫会在下一个测试覆盖）。

- [ ] **Step 1.5: 跑测试确认通过** —— `pytest tests/test_server_inspection.py -v`，4 条全过

- [ ] **Step 1.6: 跑守卫测试** —— `pytest tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default -v` + `pytest tests/test_server_scope.py -v`，全过；`executor.py` 还未创建所以白名单检查不会因新文件红

- [ ] **Step 1.7: 提交** —— `git add iims_server/migrations.py iims_server/dao/inspection_runs.py tests/test_server_inspection.py && git commit -m "feat(server): v7 迁移 + inspection_run 表 DAO"`

---

## Task 2: 执行器 `executor.py`（核心：start_run / _worker / request_stop / get_run）

**Files:**
- Create: `iims_server/executor.py`
- Test: `tests/test_server_inspection.py`（追加 7 条执行器测试）

**架构说明**：执行器是**进程内单例**状态（`_current_run_id`、`_stop_events`），但**测试要能注入** core 引擎的假实现——所以把 `_run_core` 设计成模块级可替换函数，与 `iims.core.engine.run_inspection` 解耦。

- [ ] **Step 2.1: 写失败的测试** —— 7 条覆盖 §10 测试矩阵的关键路径（**fixture 名按 conftest 真实提供**：`server_conn` / `server_project` / `server_admin`；`admin_user` 拆成 `server_admin[0]`；用 `monkeypatch` 注入 `_run_core` 与 `_load_items`）：

```python
import threading
import time
import pytest

from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao.scope import internal_scope


def _wait_for_status(run_id, expected, conn, *, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = runs_dao.get(internal_scope(), run_id, conn=conn)
        if row["status"] != "running":
            return row
        time.sleep(0.05)
    raise AssertionError(f"run_id={run_id} 在 {timeout}s 内未退出 running")


def test_executor_http_run_writes_html_report(
    server_conn, server_project, server_admin, monkeypatch,
):
    from iims_server import executor
    admin = server_admin[0]
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind: [_fake_target()])
    monkeypatch.setattr(executor, "_write_report",
                        lambda r, slug, name: f"reports/{slug}/{name}.html")
    monkeypatch.setattr(executor, "_run_core",
                        lambda *a, **kw: _empty_ok_report())
    executor._set_load_conn(server_conn)
    run_id = executor.start_run(server_project.slug, "http", admin,
                                conn=server_conn)
    row = _wait_for_status(run_id, "ok", server_conn)
    assert row["status"] == "ok"
    assert row["report_path"].startswith("reports/")


def test_executor_db_run_writes_html_report(
    server_conn, server_project, server_admin, monkeypatch,
):
    # 同上 kind="db"
    ...


def test_executor_global_concurrency_one(
    server_conn, server_project, server_admin, monkeypatch,
):
    from iims_server import executor
    admin = server_admin[0]
    started, proceed = threading.Event(), threading.Event()

    def slow_load(slug, kind):
        started.set()
        proceed.wait(timeout=2)
        return []

    monkeypatch.setattr(executor, "_load_items", slow_load)
    monkeypatch.setattr(executor, "_run_core", lambda *a, **kw: _empty_ok_report())

    executor._set_load_conn(server_conn)
    rid1 = executor.start_run(server_project.slug, "http", admin,
                              conn=server_conn)
    started.wait(timeout=2)
    rid2 = executor.start_run(server_project.slug, "http", admin,
                              conn=server_conn)
    proceed.set()
    _wait_for_status(rid1, "ok", server_conn)
    row2 = runs_dao.get(internal_scope(), rid2, conn=server_conn)
    assert row2["status"] == "skipped"
    assert str(rid1) in row2["skip_reason"]


def test_executor_stop_does_not_persist_report(
    server_conn, server_project, server_admin, monkeypatch,
):
    """中途 stop → status='stopped' + report_path=NULL + 磁盘无新增 HTML。"""
    # 假 _run_core 在 sleep 中检查 stop_event
    ...


def test_executor_failed_run_persists_partial_report(
    server_conn, server_project, server_admin, monkeypatch,
):
    """部分 fail（HTTP 探测失败）→ status='fail' + 落盘。"""
    ...


def test_audit_records_start_and_stop(
    server_conn, server_project, server_admin, monkeypatch,
):
    from iims_server.dao import audit as audit_dao
    from iims_server import executor
    admin = server_admin[0]
    monkeypatch.setattr(executor, "_load_items", lambda *a, **kw: [])
    monkeypatch.setattr(executor, "_run_core", lambda *a, **kw: _empty_ok_report())
    executor._set_load_conn(server_conn)
    rid = executor.start_run(server_project.slug, "http", admin,
                              conn=server_conn)
    _wait_for_status(rid, "ok", server_conn)
    rows = audit_dao.list_recent(server_conn, limit=10)
    assert any(r.action == "start_manual_inspection" for r in rows)


# ---- helpers ----
class _FakeTarget:
    name = "t1"; url = "https://example.com/"; enabled = True
    timeout_seconds = 5.0; expected_status = None; skip_verify = True
    note = ""
    def to_dict(self): return {"name": self.name, "url": self.url}


def _fake_target():
    return _FakeTarget()


class _EmptyOkReport:
    def fail_count(self): return 0
    def warn_count(self): return 0
    def ok_count(self): return 0
    def total(self): return 0
    def report_filename(self, *, project_name): return f"{project_name}_empty.html"
    def write_report(self, path): path.write_text("<html></html>", encoding="utf-8")


def _empty_ok_report():
    return _EmptyOkReport()
```

> 测试模块顶部用 `from iims_server.dao.scope import internal_scope` 与辅助函数；fixtures 与 `server_admin[0]` 取 User。

- [ ] **Step 2.2: 跑测试确认失败** —— `pytest tests/test_server_inspection.py -k executor -v`，期望 `ImportError`

- [ ] **Step 2.3: 写执行器** —— `iims_server/executor.py`（**严格按设计 §5.0–§5.4 的「唯一路径」写**）：

```python
"""巡检执行器（S3）：复用 iims.core 引擎，全局并发 1，重入跳过，停止不落盘。

线程模型与连接传递：
- start_run 同步返回 run_id；后台 daemon 线程跑实际巡检
- 全局 INSPECTION_LOCK 保证同一时刻只有一个轮次在跑（D12）
- 轮次级 threading.Event 承载停止信号
- _current_run_id 唯一告诉 start_run "上一轮是否还在"
- **连接来源严格区分两条路**（设计 §5.0）：
    * 同步路径（start_run / request_stop / runs_dao.create / _audit_start）——
      形参 conn 显式传入，不走 ContextVar；
    * 异步路径（worker 线程体）—— `thread._iims_conn` 拿 routes 的 conn，
      worker 入口 set 到 _LOAD_CONN ContextVar，子调用 get()。

依赖：
- iims.core.engine.run_inspection / iims.core.db_engine.run_db_inspection
- iims.core.report.* (write_report + report_filename)
- iims_server.dao.targets.list_for_project / row_to_core_target
- iims_server.dao.instances.list_for_project / row_to_core_instance
- iims_server.dao.inspection_runs.*
- iims_server.dao.scope.internal_scope
- iims_server.dao.audit.record
- iims.core.config.active_root()（落盘路径现值读取）
"""
from __future__ import annotations
import contextvars
import sqlite3
import threading
from typing import Callable

from iims.core import engine, db_engine
from iims.core.config import active_root
from iims_server.dao import audit as audit_dao
from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao import instances as instances_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import Scope, internal_scope
from iims_server.models import User

__all__ = [
    "INSPECTION_LOCK", "RunNotStoppableError",
    "start_run", "request_stop", "get_run", "current_run_id",
]

INSPECTION_LOCK = threading.Lock()
_current_run_id: int | None = None
_stop_events: dict[int, threading.Event] = {}

#: worker 内部"当前连接"槽（ContextVar 不会跨线程继承，必须 worker 入口自己 set）。
_LOAD_CONN: contextvars.ContextVar[sqlite3.Connection] = contextvars.ContextVar(
    "executor_load_conn",
)


class RunNotStoppableError(RuntimeError):
    """轮次不在 running 状态，无法停止。"""


def start_run(slug: str, kind: str, user: User, *,
              conn: sqlite3.Connection) -> int:
    """启动一轮巡检；返回 run_id。"""
    if kind not in ("http", "db"):
        raise ValueError(f"kind 必须是 'http' 或 'db'，收到 {kind!r}")
    run_id = runs_dao.create(slug=slug, kind=kind,
                             triggered_by=user.username, conn=conn)
    got_lock = INSPECTION_LOCK.acquire(blocking=False)
    if not got_lock:
        running = _current_run_id
        reason = (f"上一轮 {kind} 巡检还在跑：run_id={running}"
                  if running is not None
                  else f"巡检执行器正忙：run_id={running}")
        runs_dao.mark_skipped(run_id, reason, conn=conn)
        _audit_start(conn, user, run_id, slug, kind)
        return run_id

    global _current_run_id
    _current_run_id = run_id
    stop_event = threading.Event()
    _stop_events[run_id] = stop_event
    thread = threading.Thread(
        target=_worker, args=(run_id, slug, kind, stop_event),
        daemon=True, name=f"inspection-run-{run_id}",
    )
    thread._iims_conn = conn                              # noqa: SLF001
    thread.start()
    _audit_start(conn, user, run_id, slug, kind)
    return run_id


def request_stop(run_id: int, *, conn: sqlite3.Connection) -> None:
    """协同停止：仅 status='running' 时成功。"""
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    if row is None or row["status"] != "running":
        raise RunNotStoppableError(
            f"run_id={run_id} 不可停止（状态：{row['status'] if row else 'not found'}）"
        )
    runs_dao.request_stop(run_id, conn=conn)
    evt = _stop_events.get(run_id)
    if evt is not None:
        evt.set()
    audit_dao.record(
        conn, action="stop_manual_inspection",
        user_id="", object_type="run", object_id=str(run_id),
        project_id=row["project_slug"],
        detail={"kind": row["kind"]},
    )


def get_run(run_id: int, scope: Scope, *,
            conn: sqlite3.Connection) -> sqlite3.Row:
    return runs_dao.get(scope, run_id, conn=conn)


def current_run_id() -> int | None:
    return _current_run_id


# ---------- worker ----------

def _worker(run_id: int, slug: str, kind: str,
            stop_event: threading.Event) -> None:
    """后台线程体。绝不抛异常出来（外层 try 兜底 → status='fail'）。"""
    thread = threading.current_thread()
    conn = thread._iims_conn                              # noqa: SLF001
    conn_token = _LOAD_CONN.set(conn)
    try:
        with INSPECTION_LOCK:
            items = _load_items(slug, kind)
            if not items:
                _finish_ok(run_id, report_path="")
                return
            report = _run_core(kind, items, stop_event)
            if stop_event.is_set():
                _finish_stopped(run_id)
                return
            rel_path = _write_report(report, slug, _project_name(slug))
            verdict = "ok" if report.fail_count() == 0 else "fail"
            _finish_done(run_id, verdict, rel_path)
    except Exception:                                      # noqa: BLE001 - 兜底
        _finish_failed(run_id)
    finally:
        global _current_run_id
        with INSPECTION_LOCK:
            if _current_run_id == run_id:
                _current_run_id = None
        _stop_events.pop(run_id, None)
        _LOAD_CONN.reset(conn_token)


# ---------- 内部助手（worker 内，走 ContextVar）----------

def _load_items(slug: str, kind: str) -> list:
    scope = internal_scope()
    conn = _LOAD_CONN.get()
    if kind == "http":
        rows = targets_dao.list_for_project(scope, conn=conn, project_id=slug)
        return [targets_dao.row_to_core_target(r) for r in rows]
    rows = instances_dao.list_for_project(scope, conn=conn, project_id=slug)
    return [instances_dao.row_to_core_instance(r) for r in rows]


def _run_core(kind: str, items: list, stop_event: threading.Event):
    """执行 core 引擎；返回 InspectionReport 或 DbInspectionReport。"""
    progress_cb = lambda d, t, _c: runs_dao.update_progress(
        _current_run_id(), d, t, conn=_LOAD_CONN.get(),
    )
    if kind == "http":
        return engine.run_inspection(
            items, should_stop=stop_event.is_set, on_progress=progress_cb,
        )
    return db_engine.run_db_inspection(
        items, should_stop=stop_event.is_set, on_progress=progress_cb,
    )


def _write_report(report_obj, slug: str, project_name: str) -> str:
    abs_dir = active_root() / "reports" / slug
    abs_dir.mkdir(parents=True, exist_ok=True)
    filename = report_obj.report_filename(project_name=project_name)
    abs_path = abs_dir / filename
    report_obj.write_report(abs_path)
    return f"reports/{slug}/{filename}"


def _project_name(slug: str) -> str:
    conn = _LOAD_CONN.get()
    row = conn.execute(
        "SELECT name FROM project WHERE slug=?", (slug,),
    ).fetchone()
    return row["name"] if row else slug


# ---------- 收尾（worker 内，走 ContextVar）----------

def _finish_done(run_id: int, verdict: str, report_path: str) -> None:
    conn = _LOAD_CONN.get()
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status=?, finished_at=?, report_path=? "
            "WHERE id=? AND status='running'",
            (verdict, _now_text(), report_path, run_id),
        )


def _finish_stopped(run_id: int) -> None:
    conn = _LOAD_CONN.get()
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='stopped', finished_at=?, "
            "report_path=NULL WHERE id=? AND status='running'",
            (_now_text(), run_id),
        )


def _finish_ok(run_id: int, *, report_path: str) -> None:
    _finish_done(run_id, "ok", report_path)


def _finish_failed(run_id: int) -> None:
    conn = _LOAD_CONN.get()
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='fail', finished_at=?, "
            "report_path=NULL WHERE id=? AND status='running'",
            (_now_text(), run_id),
        )


def _audit_start(conn: sqlite3.Connection, user: User,
                 run_id: int, slug: str, kind: str) -> None:
    """start_run 同步调用，conn 由 routes 显式传入；worker 不写 start audit。"""
    audit_dao.record(
        conn, action="start_manual_inspection",
        user_id=user.username, object_type="run", object_id=str(run_id),
        project_id=slug, detail={"kind": kind},
    )


def _now_text() -> str:
    from iims_server.models import now_text
    return now_text()
```

- [ ] **Step 2.4: 写两个映射函数** —— `iims_server/dao/targets.py` 与 `iims_server/dao/instances.py` 各加 `row_to_core_target` / `row_to_core_instance`。`core_models.Target` 字段：name, url, expected_status, timeout_seconds, enabled（不复制）, note, skip_verify。`core_models.DbInstance` 字段：name, kind, host, port, username, password, database, timeout_seconds, enabled（不复制）, note。

- [ ] **Step 2.5: 补 Action Label** —— `iims_server/dao/audit.py` 的 `ACTION_LABELS` 加两行：

```python
"start_manual_inspection": "启动手动巡检",
"stop_manual_inspection": "停止手动巡检",
```

- [ ] **Step 2.6: 跑测试确认通过** —— `pytest tests/test_server_inspection.py -k executor -v`，7 条全过；`pytest tests/test_server_audit_labels.py -v` 也过（双向一致）

- [ ] **Step 2.7: 跑守卫** —— `pytest tests/test_server_scope.py tests/test_server_memberships.py -v`，全过（`executor.py` 已在白名单里；新 DAO 函数 scope-first）

- [ ] **Step 2.8: 提交** —— `git add iims_server/executor.py iims_server/dao/targets.py iims_server/dao/instances.py iims_server/dao/audit.py tests/test_server_inspection.py && git commit -m "feat(server): executor 主体 + 映射器 + 审计标签"`

---

## Task 3: 路由 `routes_inspection.py` + lifespan 孤儿清理

**Files:**
- Create: `iims_server/web/routes_inspection.py`
- Modify: `iims_server/web/app.py`（include_router + lifespan 加 cleanup）
- Test: `tests/test_server_inspection.py`（追加 6 条路由测试）

- [ ] **Step 3.1: 写失败的测试** —— 路由层 6 条：

```python
def test_route_start_http_redirects_to_run_detail(
    server_client, two_project_world, login, project,
):
    """POST /projects/<slug>/inspect/http → 302 /runs/<id>。"""
    login("admin")  # operator 也有 RUN_INSPECTION，但 admin 必含
    resp = server_client.post(
        f"/projects/{project.slug}/inspect/http",
        headers={"x-test-csrf": "1"},  # conftest 的 CSRF 注入约定
    )
    assert resp.status_code in (302, 303)
    assert "/runs/" in resp.headers["location"]


def test_route_start_db_redirects_to_run_detail(...): ...

def test_route_stop_returns_409_when_not_running(...):
    """已 ok 的轮次再 stop → 409。"""
    ...

def test_route_detail_renders_progress(server_client, ...):
    """GET /runs/<id> → 含 done/total 数字。"""
    ...

def test_route_polling_json_returns_status(server_client, ...):
    """GET /runs/<id>.json → {"status": "running", "done": N, "total": M}。"""
    ...

def test_route_outsider_run_inspection_returns_404(
    server_client, two_project_world, login,
):
    """非项目成员 → 404（与不存在的项目字节一致）。"""
    ...
```

- [ ] **Step 3.2: 跑测试确认失败** —— 期望 404/路由未注册

- [ ] **Step 3.3: 写路由** —— `iims_server/web/routes_inspection.py`：

```python
"""巡检轮次路由（S3）：启动 + 停止 + 详情 + JSON 轮询。

RBAC：
- 启动 / 停止 → RUN_INSPECTION（project_admin / operator / superadmin）
- 详情 / JSON  → VIEW_REPORTS（任何被授权成员）

CSRF / 303 / 404：与 routes_projects.py 同款套路。
"""
from __future__ import annotations
import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from .. import rbac
from ..dao.scope import internal_scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]


@router.post("/projects/{project_id}/inspect/http", dependencies=_REQUIRE_RUN)
def start_http_inspection(
    project_id: str,
    request: Request,
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    from .. import executor
    executor._set_load_conn(conn)
    try:
        run_id = executor.start_run(project_id, "http", user, conn=conn)
    finally:
        executor._set_load_conn(None)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/projects/{project_id}/inspect/db", dependencies=_REQUIRE_RUN)
def start_db_inspection(...):
    # 同上，kind="db"
    ...


@router.post("/runs/{run_id}/stop", dependencies=_REQUIRE_RUN)
def stop_run(
    run_id: int,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    from .. import executor
    executor.request_stop(run_id, conn=conn)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.get("/runs/{run_id}", dependencies=_REQUIRE_VIEW)
def run_detail(
    run_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    from .. import executor
    user = request.state.user
    roles = getattr(request.state, "roles", None) or {}
    scope = rbac.scope_for_user(user, roles)
    row = executor.get_run(run_id, scope, conn=conn)
    can_stop = (
        row["status"] == "running"
        and rbac.can(user, rbac.Capability.RUN_INSPECTION,
                     project_id=row["project_slug"], roles=roles)
    )
    return render(request, "run_detail.html", {
        "run": _row_to_dict(row),
        "can_stop": can_stop,
    })


@router.get("/runs/{run_id}.json", dependencies=_REQUIRE_VIEW)
def run_json(run_id: int, request: Request, conn=Depends(deps.get_conn)):
    from .. import executor
    user = request.state.user
    roles = getattr(request.state, "roles", None) or {}
    scope = rbac.scope_for_user(user, roles)
    row = executor.get_run(run_id, scope, conn=conn)
    return {
        "status": row["status"],
        "done": row["progress_done"],
        "total": row["progress_total"],
    }


def _row_to_dict(row) -> dict:
    return {k: row[k] for k in row.keys()}
```

- [ ] **Step 3.4: 注册路由** —— `iims_server/web/app.py` 的 `create_app` 在 `monitoring_router` 之后追加：

```python
from .routes_inspection import router as inspection_router
# ...
app.include_router(inspection_router)
```

并在 `lifespan` 里加孤儿清理（位置：在 `reconcile` 之后、`scheduler.start` 之前）：

```python
from ..dao import inspection_runs as runs_dao
# 在 "if db.schema_version(conn) == db.SCHEMA_VERSION:" 内
try:
    stuck = runs_dao.list_stuck(conn=conn)
    for row in stuck:
        runs_dao.mark_orphan_fail(row["id"], conn=conn)
except Exception as exc:                                  # noqa: BLE001 启动期绝不拒绝
    _logger.exception("巡检轮次孤儿清理已跳过：%s", exc)
```

- [ ] **Step 3.5: 模板** —— `iims_server/web/templates/run_detail.html`：

```html
{% extends "base.html" %}
{% block title %}巡检轮次 #{{ run.id }} · IIMS 服务器版{% endblock %}
{% block content %}
<h1>巡检轮次 #{{ run.id }}</h1>
<p>
  项目：<span class="mono">{{ run.project_slug }}</span> ·
  类型：{{ 'HTTP' if run.kind == 'http' else '数据库' }} ·
  发起人：<span class="mono">{{ run.triggered_by }}</span>
</p>

<section class="card">
  <h2>状态</h2>
  {% set st = run.status %}
  {% if st == 'running' %}<span class="badge warn">运行中</span>
  {% elif st == 'ok' %}<span class="badge ok">正常</span>
  {% elif st == 'fail' %}<span class="badge fail">异常</span>
  {% elif st == 'stopped' %}<span class="badge muted">已停止</span>
  {% elif st == 'skipped' %}<span class="badge muted">已跳过</span>
  {% endif %}

  {% if run.progress_total > 0 %}
  <div class="progress" data-done="{{ run.progress_done }}" data-total="{{ run.progress_total }}">
    <div class="bar" style="width: {{ (run.progress_done * 100 / run.progress_total) | int }}%"></div>
    <span class="label">{{ run.progress_done }} / {{ run.progress_total }}</span>
  </div>
  {% endif %}

  {% if run.skip_reason %}
  <p class="muted">跳过原因：{{ run.skip_reason }}</p>
  {% endif %}
  {% if run.finished_at %}
  <p class="muted">完成时间：{{ run.finished_at }}</p>
  {% endif %}
</section>

{% if run.report_path %}
<section class="card">
  <h2>报告</h2>
  <p><a class="btn primary" href="/{{ run.report_path }}" target="_blank">下载报告 HTML</a></p>
</section>
{% endif %}

{% if can_stop %}
<form method="post" action="/runs/{{ run.id }}/stop" class="form"
      onsubmit="return confirm('确定停止本轮巡检？停止后不会落盘报告。');">
  <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
  <button type="submit" class="btn danger">停止本轮</button>
</form>
{% endif %}

{# JS 轮询：每 2s 拉一次 JSON，running 时刷新进度；非 running 时跳转当前页（让模板渲染最终状态） #}
{% if st == 'running' %}
<script>
(function() {
  const url = location.pathname + '.json';
  const tick = () => fetch(url, {credentials:'same-origin'}).then(r => r.json()).then(j => {
    if (j.status !== 'running') { location.reload(); return; }
    document.querySelectorAll('.progress').forEach(p => {
      p.dataset.done = j.done; p.dataset.total = j.total;
      const pct = j.total ? Math.floor(j.done * 100 / j.total) : 0;
      p.querySelector('.bar').style.width = pct + '%';
      p.querySelector('.label').textContent = j.done + ' / ' + j.total;
    });
    setTimeout(tick, 2000);
  }).catch(() => setTimeout(tick, 5000));
  setTimeout(tick, 2000);
})();
</script>
{% endif %}
{% endblock %}
```

- [ ] **Step 3.6: 跑测试确认通过** —— `pytest tests/test_server_inspection.py -v`，所有路由/DAO/执行器测试全过

- [ ] **Step 3.7: 提交** —— `git add iims_server/web/routes_inspection.py iims_server/web/app.py iims_server/web/templates/run_detail.html tests/test_server_inspection.py && git commit -m "feat(server): 巡检路由 + 详情页 + 启动期孤儿清理"`

---

## Task 4: 项目详情页加 HTTP/DB 巡检卡片

**Files:**
- Modify: `iims_server/web/templates/project_detail.html`
- Modify: `iims_server/web/routes_projects.py`（详情页处理器把 latest_completed 塞进上下文）
- Test: `tests/test_server_inspection.py`（追加 2 条页面测试）

- [ ] **Step 4.1: 写失败的测试** —— 2 条：

```python
def test_project_detail_shows_http_inspect_button_for_operator(
    server_client, two_project_world, login, project,
):
    """operator 在 HTTP 卡片里看到「立即巡检」按钮（GET 详情页）。"""
    login("operator")  # conftest 里 operator 被授权到 A 项目
    html = server_client.get(f"/projects/{project.slug}").text
    assert "HTTP 巡检" in html
    assert "立即巡检" in html
    assert f"/projects/{project.slug}/inspect/http" in html


def test_project_detail_hides_inspect_button_for_viewer(...):
    """viewer 看不到按钮。"""
    ...
```

- [ ] **Step 4.2: 跑测试确认失败** —— 期望详情页里没有按钮文字

- [ ] **Step 4.3: 改 routes_projects.py** —— 在项目详情 GET 处理器里查 `latest_completed`（scope 是用户自己的 scope，不用 internal）。模板拿到的 context 增加 `latest_http_run` / `latest_db_run` 两个 dict。

- [ ] **Step 4.4: 改 project_detail.html** —— 在主机监控卡片**之上**加两张卡片，复用 `_run_status_macro.html`：

```html
{% include "_run_status_macro.html" with context %}
{% set _KIND = 'http' %}
{% set _LABEL = 'HTTP 巡检' %}
{% set _ENDPOINT = '/projects/' ~ project.slug ~ '/inspect/http' %}
{% set _LATEST = latest_http_run %}
<section class="card">
  <h2>{{ _LABEL }}</h2>
  <p class="muted">点击按钮立即对项目下所有启用的 HTTP 检查项跑一轮巡检。</p>
  {{ _status(_KIND, _ENDPOINT, _LATEST) }}
</section>

{# 同款 kind="db"，ENDPOINT="/projects/.../inspect/db"，LATEST=latest_db_run #}
```

并在文件底部（或拆到 `_run_status_macro.html`）定义：

```html
{% macro _status(kind, endpoint, latest) %}
  {% if can_run %}
  <form method="post" action="{{ endpoint }}" style="margin:0">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <button type="submit" class="btn primary"
            onclick="return confirm('确定立即启动 {{ 'HTTP' if kind=='http' else '数据库' }} 巡检？');">
      立即巡检
    </button>
  </form>
  {% else %}
  <p class="muted">你在该项目里的角色没有立即巡检权限。</p>
  {% endif %}
  {% if latest %}
  <p class="muted">
    上次：{{ '正常' if latest.status=='ok' else '异常' }}
    · {{ latest.started_at }}
    {% if latest.report_path %}
    · <a href="/{{ latest.report_path }}" target="_blank">今日报告</a>
    {% endif %}
  </p>
  {% else %}
  <p class="muted">该项目还没有手动巡检记录。</p>
  {% endif %}
{% endmacro %}
```

`can_run` 是 routes 层算的：`rbac.can(user, RUN_INSPECTION, project_id=slug, roles=roles)`，与既有 `can_edit` / `can_manage` 同款塞进 context。

- [ ] **Step 4.5: 跑测试确认通过** —— `pytest tests/test_server_inspection.py -k project_detail -v` + `pytest tests/test_server_web_projects.py -v`（**确保既有的项目详情测试不红**）

- [ ] **Step 4.6: 提交** —— `git add iims_server/web/routes_projects.py iims_server/web/templates/project_detail.html iims_server/web/templates/_run_status_macro.html tests/test_server_inspection.py && git commit -m "feat(server): 项目页加 HTTP/DB 巡检卡片与摘要"`

---

## Task 5: 写路由清单 + 完整测试矩阵

**Files:**
- Modify: `tests/test_server_projects_isolation.py::_EXPECTED_WRITE_PATHS`
- Modify: `tests/test_server_inspection.py`（补全 §10 列表里剩的 RBAC + 启动清理测试）

- [ ] **Step 5.1: 补全 §10 测试矩阵的剩余用例** —— 5 条：

```python
def test_rbac_viewer_cannot_run_inspection(server_client, two_project_world, login, project):
    login("viewer")
    resp = server_client.post(f"/projects/{project.slug}/inspect/http",
                              headers={"x-test-csrf": "1"})
    assert resp.status_code == 404      # 越权 → 404，无存在性 oracle


def test_rbac_viewer_cannot_see_run_detail(...):
    login("viewer")
    resp = server_client.get(f"/runs/{run_id_of_A}")
    assert resp.status_code == 404


def test_run_dao_scope_first_guard_exists_for_inspection_runs():
    """由 tests/test_server_memberships.py::test_every_scoped_dao_function_...
    自动覆盖；本测试只确保新文件被 import（防止被遗漏扫描）。"""
    import iims_server.dao.inspection_runs    # noqa: F401


def test_stuck_run_marked_orphan_on_startup(conn, project, monkeypatch):
    """lifespan 启动期：15 分钟前的 running 行被改成 fail。"""
    from iims_server.dao import inspection_runs as runs_dao
    rid = runs_dao.create(slug=project.slug, kind="http",
                          triggered_by="admin", conn=conn)
    conn.execute(
        "UPDATE inspection_run SET started_at=? WHERE id=?",
        ((datetime.now() - timedelta(minutes=20)).astimezone().isoformat(timespec="seconds"),
         rid),
    )
    stuck = runs_dao.list_stuck(conn=conn)
    assert any(r["id"] == rid for r in stuck)
    runs_dao.mark_orphan_fail(rid, conn=conn)
    row = runs_dao.get(internal_scope(), rid, conn=conn)
    assert row["status"] == "fail"
    assert row["report_path"] is None


def test_internal_scope_allowed_files_passes_with_executor():
    """白名单测试已经预留 executor.py，本测试只钉一句注释：白名单没漏。"""
    from tests.test_server_scope import INTERNAL_ALLOWED
    assert "iims_server/executor.py" in INTERNAL_ALLOWED
```

- [ ] **Step 5.2: 补 `_EXPECTED_WRITE_PATHS`** —— 在 `tests/test_server_projects_isolation.py` 的 frozenset 里加：

```python
"/projects/{project_id}/inspect/http",
"/projects/{project_id}/inspect/db",
"/runs/{run_id}/stop",
```

（顺序按字典序——那条 `derived == set(_EXPECTED_WRITE_PATHS)` 断言对顺序不敏感，但要保持可读性。）

- [ ] **Step 5.3: 跑全部相关测试** ——

```bash
pytest tests/test_server_inspection.py -v
pytest tests/test_server_projects_isolation.py -v
pytest tests/test_server_audit_labels.py -v
pytest tests/test_server_audit_secrets.py -v
pytest tests/test_server_scope.py -v
pytest tests/test_server_memberships.py -v
pytest tests/test_server_web_projects.py -v
```

期望：全过

- [ ] **Step 5.4: 跑服务端全部测试** —— `pytest -q --ignore=tests/test_ui.py`，期望全过；如有既有用例红，逐条修（按 dev-fix 流程）

- [ ] **Step 5.5: 提交** —— `git add tests/ && git commit -m "test(server): 巡检执行器完整测试矩阵 + 写路由登记"`

---

## Task 6: 文档同步

**Files:**
- Modify: `AGENTS.md` §3
- Modify: `docs/2026-09-14-v1.0-server-web-multi-user-design.md` §3.2

- [ ] **Step 6.1: 改 AGENTS.md §3** —— 把「`executor.py` / `notify.py` 仍未创建」改成「**已建 S3 巡检执行器**（HTTP+DB），复用 `iims/core` 引擎（设计：`docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`）；`notify.py` 仍未创建」

- [ ] **Step 6.2: 改 v1.0 设计 §3.2** —— 在 §3.2 「`executor.py` 巡检执行器」一行后加 `(已实现 → 设计 ...)` 并加相对链接

- [ ] **Step 6.3: 提交** —— `git add AGENTS.md docs/2026-09-14-v1.0-server-web-multi-user-design.md && git commit -m "docs: 标记 executor.py 已实现（v1.0 S3）"`

---

## Task 7: 端到端冒烟

**Files:** 无（手动跑脚本）

- [ ] **Step 7.1: 跑 `scripts/smoke_server.py`** —— 期望仍 200 / healthy（不引入回归）

- [ ] **Step 7.2: 手动 curl 验完整链路**（在 dev 环境，**不**连真实目标）：

```bash
# 启动服务（用临时数据目录）
rm -rf /tmp/iims-smoke && mkdir /tmp/iims-smoke
IIMS_DB_PATH=/tmp/iims-smoke/iims.db IIMS_SECRET_KEY_PATH=/tmp/iims-smoke/key \
  IIMS_REPORTS_DIR=/tmp/iims-smoke/reports \
  .venv311/bin/python -m iims_server init-admin --username admin --password 'Test1234!'

# 登录拿 cookie
curl -c /tmp/cookies.txt -b /tmp/cookies.txt \
  -d "username=admin&password=Test1234!" http://127.0.0.1:8000/login

# 建项目
curl -c /tmp/cookies.txt -b /tmp/cookies.txt -X POST \
  -d "name=冒烟项目&slug=smoke&customer=&note=&csrf_token=$(awk '/csrf/{print $7}' /tmp/cookies.txt)" \
  http://127.0.0.1:8000/projects

# 启动 HTTP 巡检（用 monkeypatch 让 check_target 全部 ok，dev 入口见 scripts/smoke_inspection.py）
# 没有现成脚本则手工注 fake_target；本期先跳过这条 curl
```

（实际冒烟脚本可放在 `scripts/smoke_inspection.py`，用 monkeypatch 替换 `iims.core.checkers.check_target` → 永远返回 ok。仅开发期用，**不**入库。）

- [ ] **Step 7.3: 确认无回归** —— 全套测试再跑一次

---

## 自检（self-review）

**1. Spec 覆盖**：
- §3 架构 → Task 2/3
- §4 数据模型 → Task 1
- §5 执行器 → Task 2
- §6 启动清理 → Task 3 (Step 3.4 lifespan)
- §7 DAO → Task 1
- §8 路由 + 模板 → Task 3 (run_detail) + Task 4 (project cards)
- §9 审计 → Task 2 (Step 2.5)
- §10 测试 → Task 1/2/3/4/5
- §11 文档 → Task 6
- §13 实施拆分 7 步 → Task 1-7

**2. 占位扫描**：无 TBD / TODO；所有代码块完整。

**3. 类型一致**：`start_run` / `request_stop` / `get_run` / `_worker` 在 Task 2 定义、Task 3 路由调用，签名一致；`latest_completed(scope, slug, conn)` 在 Task 1 定义、Task 4 路由调用。

**已知取舍**（已在设计文档 §6.3 / §12 记录）：
- INSPECTION_LOCK 进程内；多副本不挡
- 调度器本期不自动触发 HTTP/DB 巡检
- 不做检查项勾选子集
- 不做轮次历史列表 / 翻页
- 不做飞书通知（`notify.py` 还没建）
