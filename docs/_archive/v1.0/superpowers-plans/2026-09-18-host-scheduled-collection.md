# 主机监控定时采集 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让"已启用主机"的 OS 指标采集能按**项目级配置的每天时刻**自动跑一次，复用现有 `host_collect.collect_hosts`，并把"上次/下次"呈现在主机监控列表页。

**Architecture:** 进程内 `apscheduler` `BackgroundScheduler` 只注册**一个每分钟 tick**；tick 是**纯函数 `due_projects` 判断 + `run_due` 执行**——"该不该跑"由数据库行（`project.schedule_*` 六列）+ 当前时间算出，不给每个项目注册 cron job。到期判定用 `(now-10min, now]` **窗口**，而窗口基于**今天**的 `fire_at`，所以"上一轮采集把 tick 挤掉"不会漏、"服务器晚起"也**不会补跑**。

**Tech Stack:** Python 3.11、SQLite（`iims_server/db.py` 显式事务，不可嵌套）、FastAPI + Jinja2 服务端渲染、`apscheduler 3.11.3`（已是 `[server]` 依赖）、pytest（`.venv311/bin/python -m pytest -q -p no:randomly`）。

**设计依据:** `docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`（已提交 `2f85784`）。

---

## 文件结构

| 文件 | 动作 | 职责 |
| --- | --- | --- |
| `iims_server/migrations.py` | 改 | 追加 v6：`project` 表加 6 个 `schedule_*` 列 |
| `iims_server/dao/projects.py` | 改 | 调度配置的读/写（scope-first）：`list_schedules` / `schedule_view` / `set_schedule_config` / `set_schedule_state` |
| `iims_server/host_collect.py` | 改 | 加 `COLLECTION_LOCK`（手动与定时共用） |
| `iims_server/scheduler.py` | 建 | 唯一新模块：`due_projects` / `next_run_at`（纯函数）+ `run_due` + `start` / `stop`（含文件锁） |
| `iims_server/web/app.py` | 改 | `lifespan` 里按 schema 版本决定是否启动调度器 |
| `iims_server/web/routes_monitoring.py` | 改 | 新写路由 `POST …/monitoring/schedule`；列表页上下文加 `schedule`；手动采集接锁 |
| `iims_server/web/templates/project_monitoring.html` | 改 | 顶部加"定时采集"卡片（**顶层表单**，不嵌套） |
| `iims_server/dao/audit.py` | 改 | `ACTION_LABELS` 加 `set_collect_schedule` |
| `tests/test_server_db.py` | 改 | 三处版本断言 5 → 6；加默认值守卫用例 |
| `tests/test_server_dao_projects.py` | 改 | 四个新 DAO 函数的用例 |
| `tests/test_server_scheduler.py` | 建 | 纯函数 + `run_due` + 启动门控的用例 |
| `tests/test_server_web_monitoring.py` | 改 | 新写路由的页面/校验/审计用例 |
| `tests/test_server_projects_isolation.py` | 改 | `_EXPECTED_WRITE_PATHS` 加一条 |
| `AGENTS.md`、`docs/dev/architecture.md`、`docs/dev/server-ops.md`、`docs/req/主机监控Web界面-实施规划.md` | 改 | 文档同步（Task 9） |

**任务顺序上的两处调整（相对设计文档 §11，都是为了"每一步都能独立跑通"）**：
1. **DAU 的调度配置先于调度器**（设计 §11 把 DAO 排在第 2，这里保持一致）。
2. **共享锁（本计划 Task 4）排在 `run_due`（Task 5）之前**——`run_due` 要用这把锁，先建锁才可能让 Task 5 的测试一次跑绿。

---

## Task 1: v6 迁移 + 列默认值守卫

**Files:**
- Modify: `iims_server/migrations.py`（`_M0006_SCHEDULE` 常量 + `MIGRATIONS` 元组）
- Test: `tests/test_server_db.py`

- [ ] **Step 1: 先把测试改成期望 6（这一步必然红）**

`tests/test_server_db.py` 里有三处写死了 5，逐个改：

```python
# 第 159 行附近
    assert sorted(versions) == [1, 2, 3, 4, 5, 6]
```

```python
# 第 174 行附近 与 第 481 行附近（两处都改）
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == 6
```

- [ ] **Step 2: 在新的用例里钉住 6 个新列的存在与默认值**

追加到 `tests/test_server_db.py` 末尾（**行为断言**，而不是去比对 `PRAGMA` 的 `dflt_value` 字符串——那种断言会因为引号写法的差异假红）：

```python
def test_project_schedule_columns_have_safe_defaults(server_app):
    """v6 的 6 个调度列：**存在**且默认是"没配置"（默认关，不补跑）。

    用户升级完不该有任何项目突然开始跑 SSH，所以 `schedule_enabled` 必须是 0；
    `schedule_time` 给个 02:00 只是"打开开关时的初值"，不是"已经排上了"。
    """
    from iims_server.dao import projects as projects_dao
    from iims_server.dao.scope import all_scope

    conn = db.connect(paths.db_file())
    try:
        names = {row["name"] for row in conn.execute("PRAGMA table_info(project)")}
        assert {
            "schedule_enabled",
            "schedule_time",
            "schedule_last_run_at",
            "schedule_last_ok",
            "schedule_last_failed",
            "schedule_last_error",
        } <= names

        project = projects_dao.create(all_scope(), conn, name="默认值项目")
        row = conn.execute(
            "SELECT * FROM project WHERE slug = ?", (project.slug,)
        ).fetchone()
    finally:
        conn.close()

    assert row["schedule_enabled"] == 0
    assert row["schedule_time"] == "02:00"
    assert row["schedule_last_run_at"] == ""
    assert row["schedule_last_ok"] == 0
    assert row["schedule_last_failed"] == 0
    assert row["schedule_last_error"] == ""
```

- [ ] **Step 3: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py -q -p no:randomly -k "schedule or migrations or v1_to_v2"`
Expected: FAIL——版本列表里没有 6 / `no such column: schedule_enabled`。

- [ ] **Step 4: 加 v6 迁移**

在 `iims_server/migrations.py` 的 `_M0005_HOST_ENABLED_AND_OVERRIDE` 定义**之后**追加：

```python
#: v6：定时采集（S4 第一篇）。默认**关**——opt-in，升级完不会所有项目突然在半夜发 SSH。
#: `schedule_time` 是**本地墙钟时间**（容器 TZ=Asia/Shanghai），不做时区换算。
#: `schedule_last_*` 是调度器写回的上一轮结果（**不是用户动作，不记审计**）。
_M0006_SCHEDULE = """
ALTER TABLE project ADD COLUMN schedule_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_time TEXT NOT NULL DEFAULT '02:00';
ALTER TABLE project ADD COLUMN schedule_last_run_at TEXT NOT NULL DEFAULT '';
ALTER TABLE project ADD COLUMN schedule_last_ok INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_failed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE project ADD COLUMN schedule_last_error TEXT NOT NULL DEFAULT '';
"""
```

然后把 `MIGRATIONS` 元组改成（**追加在最后**，append-only）：

```python
MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "identity", _wrap(1, "identity", _M0001_IDENTITY)),
    Migration(2, "projects", _wrap(2, "projects", _M0002_PROJECTS)),
    Migration(3, "monitoring", _wrap(3, "monitoring", _M0003_MONITORING)),
    Migration(4, "host_credential", _wrap(4, "host_credential", _M0004_HOST_CREDENTIAL)),
    Migration(
        5,
        "host_enabled_and_override",
        _wrap(5, "host_enabled_and_override", _M0005_HOST_ENABLED_AND_OVERRIDE),
    ),
    Migration(6, "schedule", _wrap(6, "schedule", _M0006_SCHEDULE)),
)
```

- [ ] **Step 5: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_db.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 6: 全量回归（迁移是全局的，别只看一个文件）**

Run: `.venv311/bin/python -m pytest -q -p no:randomly --ignore=tests/test_ui.py`
Expected: PASS（若有个别用例写死了 schema 版本，在同一 Task 里一并改掉——**不要**为了让它绿去放松断言）。

- [ ] **Step 7: Commit**

```bash
git add iims_server/migrations.py tests/test_server_db.py
git commit -m "feat(server): v6 迁移给 project 加定时采集的 6 列（默认关）"
```

---

## Task 2: DAO——调度配置的读与写

**Files:**
- Modify: `iims_server/dao/projects.py`
- Test: `tests/test_server_dao_projects.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_dao_projects.py`（文件顶部已导入 `db` / `paths` / `projects_dao` / `all_scope` / `for_projects` / `now_text` / `pytest`，无需再加）：

```python
_TIME_RE_CASES = ("", "2:00", "24:00", "02:60", "0200", "aa:bb")


def test_schedule_defaults_and_config_roundtrip(server_app):
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="调度项目")

        view = projects_dao.schedule_view(all_scope(), conn, project.slug)
        assert view == {
            "enabled": False,
            "time": "02:00",
            "last_run_at": "",
            "last_ok": 0,
            "last_failed": 0,
            "last_error": "",
        }

        projects_dao.set_schedule_config(
            all_scope(), conn, project.slug, enabled=True, time="03:15"
        )
        view = projects_dao.schedule_view(all_scope(), conn, project.slug)
        assert view["enabled"] is True
        assert view["time"] == "03:15"
    finally:
        conn.close()


@pytest.mark.parametrize("bad", _TIME_RE_CASES)
def test_set_schedule_config_rejects_bad_time(server_app, bad):
    """非法时刻要被**响亮拒绝**（DAO 兜底；路由层也校验一次）。

    不挡的话，坏值会一直躺在库里，调度器 `due_projects` 每次都跳过它——
    "开关打开了但永远不跑"，是最难查的那种坏。
    """
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name=f"坏时刻 {bad!r}")
        with pytest.raises(ValueError):
            projects_dao.set_schedule_config(
                all_scope(), conn, project.slug, enabled=True, time=bad
            )
    finally:
        conn.close()


def test_set_schedule_config_requires_scope(server_app):
    conn = db.connect(paths.db_file())
    try:
        mine = projects_dao.create(all_scope(), conn, name="我的")
        other = projects_dao.create(all_scope(), conn, name="别人的")
        narrow = for_projects([mine.slug])
        with pytest.raises(PermissionError):
            projects_dao.set_schedule_config(
                narrow, conn, other.slug, enabled=True, time="02:00"
            )
    finally:
        conn.close()


def test_set_schedule_state_truncates_and_roundtrips(server_app):
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="状态项目")
        projects_dao.set_schedule_state(
            all_scope(), conn, project.slug, ok=3, failed=1, error="x" * 900
        )
        view = projects_dao.schedule_view(all_scope(), conn, project.slug)
        assert view["last_ok"] == 3
        assert view["last_failed"] == 1
        assert view["last_run_at"]  # 写回了时间戳
        assert len(view["last_error"]) < 900  # 截断过
        assert view["last_error"].endswith("…")
    finally:
        conn.close()


def test_list_schedules_respects_scope(server_app):
    """`visible_ids() is None` = 不过滤；**空集合是"什么都看不到"**（两者别搞混）。"""
    conn = db.connect(paths.db_file())
    try:
        a = projects_dao.create(all_scope(), conn, name="A")
        b = projects_dao.create(all_scope(), conn, name="B")

        all_slugs = {row["slug"] for row in projects_dao.list_schedules(all_scope(), conn)}
        assert {a.slug, b.slug} <= all_slugs

        assert [r["slug"] for r in projects_dao.list_schedules(for_projects([a.slug]), conn)] == [
            a.slug
        ]
        assert projects_dao.list_schedules(for_projects([]), conn) == []
    finally:
        conn.close()
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_dao_projects.py -q -p no:randomly -k schedule`
Expected: FAIL——`AttributeError: module ... has no attribute 'schedule_view'`。

- [ ] **Step 3: 实现四个函数**

在 `iims_server/dao/projects.py` 里、`webhook_enc()` 之后追加（`re` 若未导入则在文件顶部 `import re`）：

```python
#: `schedule_time` 的合法形态：`HH:MM` 24 小时制。**只在服务端定义一处**，
#: 路由层与 DAO 共用（两处各写一份正则迟早会漂移）。
SCHEDULE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

#: `schedule_last_error` 的入库上限。多主机失败时 `str(exc)` 可能很长，
#: 不截断会把 project 行撑大，而这一列只是给页面显示一行。
_MAX_ERROR_CHARS = 500


def _truncate_error(text: str) -> str:
    if len(text) <= _MAX_ERROR_CHARS:
        return text
    return text[:_MAX_ERROR_CHARS] + "…"


def list_schedules(scope: Scope, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """全部项目的调度配置行（调度器用，`ORDER BY slug`）。

    `scope.visible_ids() is None`（不受限）⇒ **不过滤**，取全部；否则只取集合内的 slug。
    **空集合是"什么都看不到"，与 `None` 是两回事**——`Scope` 的 docstring 特意强调过这一点。
    """
    base = (
        "SELECT slug, schedule_enabled, schedule_time, schedule_last_run_at "
        "FROM project"
    )
    ids = scope.visible_ids()
    if ids is None:
        return list(conn.execute(base + " ORDER BY slug").fetchall())
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return list(
        conn.execute(
            f"{base} WHERE slug IN ({marks}) ORDER BY slug", tuple(sorted(ids))
        ).fetchall()
    )


def schedule_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> dict[str, Any]:
    """调度配置 + 上一轮结果的视图（页面与测试用）。**绝不返回任何密文/口令**。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return {
        "enabled": bool(row["schedule_enabled"]),
        "time": row["schedule_time"] or "02:00",
        "last_run_at": row["schedule_last_run_at"] or "",
        "last_ok": int(row["schedule_last_ok"] or 0),
        "last_failed": int(row["schedule_last_failed"] or 0),
        "last_error": row["schedule_last_error"] or "",
    }


def set_schedule_config(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    enabled: bool,
    time: str,
    now: datetime | None = None,
) -> None:
    """写"定时采集"的开关与时刻（用户动作，路由层会记审计）。

    `time` 必须匹配 `SCHEDULE_TIME_RE`：**在 DAO 再挡一次**（路由层也挡），
    因为坏值一旦落库，表现是"开关开着但永远不跑"，最难查。
    """
    scope.require(project_id)
    if not SCHEDULE_TIME_RE.match(time or ""):
        raise ValueError(f"时刻格式必须是 HH:MM（24 小时制）：{time!r}")
    if _fetch(conn, project_id) is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET schedule_enabled=?, schedule_time=?, updated_at=? "
            "WHERE slug=?",
            (1 if enabled else 0, time, now_text(now), project_id),
        )


def set_schedule_state(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    ok: int,
    failed: int,
    error: str,
    now: datetime | None = None,
) -> None:
    """调度器写回**上一轮定时采集**的结果（`INTERNAL` scope 调用，**不记审计**）。"""
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET schedule_last_run_at=?, schedule_last_ok=?, "
            "schedule_last_failed=?, schedule_last_error=? WHERE slug=?",
            (now_text(now), int(ok), int(failed), _truncate_error(error), project_id),
        )
```

> 若 `projects.py` 顶部没有 `from typing import Any` / `datetime` / `now_text` / `db`，按文件既有导入补齐（`now_text`、`db`、`ProjectNotFoundError`、`Scope` 本文件已在用）。

- [ ] **Step 4: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_dao_projects.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 5: 跑 scope-first 守卫（新函数必须合规）**

Run: `.venv311/bin/python -m pytest tests/test_server_memberships.py tests/test_server_scope.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 6: Commit**

```bash
git add iims_server/dao/projects.py tests/test_server_dao_projects.py
git commit -m "feat(server): 项目级定时采集配置的 DAO（scope-first）"
```

---

## Task 3: `scheduler.py` 纯函数——到期判定与下次时刻

**Files:**
- Create: `iims_server/scheduler.py`
- Test: `tests/test_server_scheduler.py`

- [ ] **Step 1: 写失败测试**

新建 `tests/test_server_scheduler.py`：

```python
# tests/test_server_scheduler.py
"""S4 调度器（第一篇：定时采集）。

**本文件只测纯函数与可注入的执行体**：不连网、不连 SSH、不碰真实时钟
（AGENTS.md §2 第 2 条）。apscheduler 本身不测内部，只测"注册了一个 job + stop 幂等"。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from iims_server import scheduler

TZ = timezone(timedelta(hours=8))


def _now(hh: int, mm: int) -> datetime:
    return datetime(2026, 9, 18, hh, mm, 30, tzinfo=TZ)


def _row(slug: str, time: str, *, enabled: int = 1, last: str = "") -> dict:
    return {
        "slug": slug,
        "schedule_enabled": enabled,
        "schedule_time": time,
        "schedule_last_run_at": last,
    }


def test_due_projects_matches_exact_minute():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_disabled():
    rows = [_row("p-a", "02:00", enabled=0)]
    assert scheduler.due_projects(rows, _now(2, 0)) == []


def test_due_projects_window_covers_a_late_tick():
    """tick 被上一轮采集挤掉（02:00 那轮还在跑）时，02:08 必须仍然认账。

    这是"窗口"存在的**唯一理由**：只匹配"当前分钟恰等"会让 02:05 该跑的
    项目被 02:00 那轮永久漏掉。
    """
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 8)) == ["p-a"]


def test_due_projects_window_closes_after_grace():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 11)) == []


def test_due_projects_does_not_catch_up_after_restart():
    """服务器 09:00 才起来：今天的 02:00 早已在窗口外 ⇒ **不补跑**。"""
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(9, 0)) == []


def test_due_projects_skips_when_already_ran_today():
    rows = [_row("p-a", "02:00", last="2026-09-18T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 3)) == []


def test_due_projects_runs_again_next_day():
    rows = [_row("p-a", "02:00", last="2026-09-17T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_bad_time_and_sorts():
    rows = [
        _row("p-z", "02:00"),
        _row("p-a", "02:00"),
        _row("p-bad", "25:00"),
        _row("p-empty", ""),
    ]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a", "p-z"]


def test_due_projects_midnight_wrap_is_not_late_arrival():
    """`fire_at` 用**今天**的日期 ⇒ `schedule_time` 落在 23:5x 的项目，
    在次日 00:0x 不会被当成"迟到的 23:58"补跑（与设计 §4.2 的已知边界一致）。"""
    rows = [_row("p-a", "23:58")]
    assert scheduler.due_projects(rows, datetime(2026, 9, 19, 0, 2, tzinfo=TZ)) == []


def test_next_run_at_today_and_tomorrow():
    assert scheduler.next_run_at("03:15", _now(2, 0)) == datetime(
        2026, 9, 18, 3, 15, tzinfo=TZ
    )
    assert scheduler.next_run_at("02:00", _now(2, 0)) == datetime(
        2026, 9, 19, 2, 0, tzinfo=TZ
    )


def test_next_run_at_none_for_bad_time():
    assert scheduler.next_run_at("25:00", _now(2, 0)) is None
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly`
Expected: FAIL——`ModuleNotFoundError: No module named 'iims_server.scheduler'`。

- [ ] **Step 3: 写最小实现**

新建 `iims_server/scheduler.py`：

```python
# iims_server/scheduler.py
"""S4 调度器（第一篇）：按项目定时采集主机 OS 指标。

设计见 `docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`。

**为什么是"一个每分钟 tick + 数据库驱动到期判断"，而不是"每个项目一个 cron job"**：
前者让"改配置"不需要管理 job 生命周期（下一个 tick 自动生效，没有"改了时刻但 job 没重排"
这类 bug），也让"不补跑"在**结构上**成立（窗口基于**今天**的 `fire_at`，晚起必然在窗口外）。

**为什么 `INTERNAL` 哨兵只在这里与 `executor.py` 出现**：调度器不是任何用户发起的，
但它要跨项目写 `host_metrics`，所以用 `internal_scope()`（`tests/test_server_scope.py`
的 `INTERNAL_ALLOWED` 早已为本文件预留了白名单）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, IO

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import internal_scope

__all__ = [
    "GRACE",
    "TICK_SECONDS",
    "ScheduleRun",
    "due_projects",
    "next_run_at",
    "run_due",
    "start",
    "stop",
]

_logger = logging.getLogger(__name__)

#: 迟到的 tick 还认账的窗口。存在的唯一理由是"上一轮采集把 tick 挤掉"
#: （`max_instances=1`）：只匹配"当前分钟恰等"会让后面的项目被永久漏掉。
GRACE = timedelta(minutes=10)

#: tick 间隔（秒）。
TICK_SECONDS = 60

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _hour_minute(text: str) -> tuple[int, int] | None:
    """`"HH:MM"` → `(hour, minute)`；不合法返回 `None`（调用方按"这个项目跳过"处理）。"""
    if not _TIME_RE.match(text or ""):
        return None
    hour, minute = text.split(":")
    return int(hour), int(minute)


def due_projects(rows: Iterable[Any], now: datetime) -> list[str]:
    """此刻该跑定时采集的项目 slug（**纯函数**：不碰库、不碰时钟）。

    三条同时成立才算到期：

    1. `schedule_enabled`；
    2. `schedule_time` 落在 `(now - GRACE, now]` 内（`fire_at` 用**今天**的日期）；
    3. `schedule_last_run_at` 的日期 ≠ 今天（今天还没跑过）。

    返回值**排序**，让同一 tick 内的执行顺序稳定（便于测试与看日志）。
    """
    today = now.date().isoformat()
    floor = now - GRACE
    due: list[str] = []
    for row in rows:
        if not row["schedule_enabled"]:
            continue
        parsed = _hour_minute(row["schedule_time"])
        if parsed is None:
            continue
        fire_at = now.replace(
            hour=parsed[0], minute=parsed[1], second=0, microsecond=0
        )
        if not (floor < fire_at <= now):
            continue
        last_run = row["schedule_last_run_at"] or ""
        # 比字符串前缀而不是做时区运算：`now_text()` 与本函数收到的 `now`
        # 都是**本地时间**表示，前缀就是本地日期，既简单又不会踩
        # "tz-aware 与 naive 相减"的坑。
        if last_run[:10] == today:
            continue
        due.append(row["slug"])
    return sorted(due)


def next_run_at(schedule_time: str, now: datetime) -> datetime | None:
    """下一次执行时刻（今天还没到就是今天，已过就是明天）；非法时刻返回 `None`。"""
    parsed = _hour_minute(schedule_time)
    if parsed is None:
        return None
    fire_at = now.replace(hour=parsed[0], minute=parsed[1], second=0, microsecond=0)
    if fire_at <= now:
        fire_at += timedelta(days=1)
    return fire_at
```

- [ ] **Step 4: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly`
Expected: PASS（11 个用例）。

- [ ] **Step 5: 跑 INTERNAL 守卫（新文件用了哨兵吗——本 Task 还没用，但文件已存在）**

Run: `.venv311/bin/python -m pytest tests/test_server_scope.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 6: Commit**

```bash
git add iims_server/scheduler.py tests/test_server_scheduler.py
git commit -m "feat(server): scheduler 到期判定与下次时刻（纯函数）"
```

---

## Task 4: 共享采集锁（手动与定时共用）

**Files:**
- Modify: `iims_server/host_collect.py`
- Modify: `iims_server/web/routes_monitoring.py`（手动采集路径）
- Test: `tests/test_server_scheduler.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_scheduler.py`：

```python
def test_collection_lock_is_a_shared_plain_lock():
    """锁必须是**模块级、可复用**的同一把：两路采集靠它互斥。

    这里只钉住"存在且是 threading 风格的锁"，不钉实现细节。
    """
    from iims_server import host_collect

    assert host_collect.COLLECTION_LOCK.acquire(blocking=False) is True
    try:
        assert host_collect.COLLECTION_LOCK.acquire(blocking=False) is False
    finally:
        host_collect.COLLECTION_LOCK.release()
    assert host_collect.COLLECTION_LOCK.acquire(blocking=False) is True
    host_collect.COLLECTION_LOCK.release()
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly -k lock`
Expected: FAIL——`AttributeError: module 'iims_server.host_collect' has no attribute 'COLLECTION_LOCK'`。

- [ ] **Step 3: 在 `host_collect.py` 加锁**

在 `iims_server/host_collect.py` 顶部导入区加 `import threading`，并在 `CredentialUnavailable` 定义**之前**加：

```python
#: 采集串行锁：**手动采集与定时采集共用同一把**。
#:
#: 为什么需要：两路采集会同时开 SSH 并同时写 `host_metrics`，而那张表**没有唯一索引兜底**
#: （重复行不会被挡，只会让图表出现同一个时间点的两条数据）。
#:
#: 为什么放在调用点而不是 `collect_hosts` 内部：`collect_hosts` 保持"纯干活、无隐式全局状态"，
#: 测试注入假采集器时不该被一把真锁影响。手动路径**阻塞获取**（用户多等一会儿），
#: 定时路径**非阻塞**、抢不到就跳过本轮。
COLLECTION_LOCK = threading.Lock()
```

- [ ] **Step 4: 手动采集路径接锁**

`iims_server/web/routes_monitoring.py` 的手动采集路由里，把 `host_collect.collect_hosts(...)` 那一次调用包进锁（**其余代码不动**）：

```python
    # 与定时采集共用一把锁：两路同时写 `host_metrics` 会灌重复行（该表没有唯一索引）。
    # 手动路径**阻塞获取**——用户点了「立即采集」就该等到结果，而不是被静默跳过。
    with host_collect.COLLECTION_LOCK:
        outcomes = host_collect.collect_hosts(scope, conn, project_id, selected)
```

- [ ] **Step 5: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py tests/test_server_web_monitoring.py -q -p no:randomly`
Expected: PASS（手动采集的既有用例必须仍然全绿——它们走的就是这条加了锁的路径）。

- [ ] **Step 6: Commit**

```bash
git add iims_server/host_collect.py iims_server/web/routes_monitoring.py tests/test_server_scheduler.py
git commit -m "feat(server): 手动与定时采集共用一把串行锁"
```

---

## Task 5: `run_due`——单轮执行与失败隔离

**Files:**
- Modify: `iims_server/scheduler.py`
- Test: `tests/test_server_scheduler.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_scheduler.py`（需要 `db` / `paths` / DAO / `host_collect`）：

```python
from iims_server import db, host_collect, paths  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


class _FakeOutcome:
    def __init__(self, ip: str, ok: bool, error: str | None = None):
        self.ip, self.ok, self.error = ip, ok, error


def _world(*, enabled: bool, time: str = "02:00", hosts: tuple[str, ...] = ("10.0.0.1",)):
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name=f"项目{time}{enabled}")
    for ip in hosts:
        host_dao.upsert_asset(all_scope(), conn, project.slug, ip, "应用服务器", "腾讯云", "")
    if enabled:
        projects_dao.set_schedule_config(
            all_scope(), conn, project.slug, enabled=True, time=time
        )
    conn.close()
    return project.slug


def test_run_due_only_collects_due_projects(server_app, monkeypatch):
    due_slug = _world(enabled=True, time="02:00")
    not_due_slug = _world(enabled=True, time="09:00")
    disabled_slug = _world(enabled=False, time="02:00")

    called: list[str] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return [_FakeOutcome(ips[0], True)]

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)

    assert called == [due_slug]
    assert not_due_slug not in called and disabled_slug not in called
    assert [(r.project_id, r.ok, r.failed) for r in results] == [(due_slug, 1, 0)]


def test_run_due_writes_last_run_state(server_app):
    slug = _world(enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        return [_FakeOutcome(ips[0], True), _FakeOutcome("10.0.0.9", False, "连不上")]

    scheduler.run_due(_now(2, 0), collect=fake_collect)

    conn = db.connect(paths.db_file())
    try:
        view = projects_dao.schedule_view(all_scope(), conn, slug)
    finally:
        conn.close()
    assert view["last_ok"] == 1
    assert view["last_failed"] == 1
    assert view["last_error"] == "连不上"
    assert view["last_run_at"].startswith("2026-09-18")


def test_run_due_records_credential_failure_without_crashing(server_app):
    """凭据缺失是**一个请求都不发**的失败方向：记成该项目的结果，不中断整轮。"""
    bad = _world(enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        raise host_collect.CredentialUnavailable("SSH 凭据未配置")

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    assert [(r.project_id, r.error) for r in results] == [(bad, "SSH 凭据未配置")]


def test_run_due_isolates_one_project_failure(server_app):
    first = _world(enabled=True, time="02:00")
    second = _world(enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        if project_id == first:
            raise RuntimeError("炸了")
        return [_FakeOutcome(ips[0], True)]

    results = {r.project_id: r for r in scheduler.run_due(_now(2, 0), collect=fake_collect)}
    assert "炸了" in results[first].error
    assert results[second].ok == 1


def test_run_due_records_no_enabled_hosts(server_app):
    slug = _world(enabled=True, time="02:00", hosts=())
    host_dao_conn = db.connect(paths.db_file())
    try:
        host_dao.upsert_asset(
            all_scope(), host_dao_conn, slug, "10.0.0.7", "应用服务器", "腾讯云", ""
        )
        host_dao.set_enabled_many(
            all_scope(), host_dao_conn, slug, ["10.0.0.7"], enabled=False
        )
    finally:
        host_dao_conn.close()

    def fake_collect(scope, conn, project_id, ips, **kwargs):  # pragma: no cover
        raise AssertionError("没有启用主机时不该调用采集器")

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    assert [r.error for r in results] == ["没有已启用的主机"]


def test_run_due_skips_without_writing_state_when_lock_is_held(server_app):
    """抢不到锁 ⇒ **不写 last-run**，这样 10 分钟窗口内后续 tick 还能补上。

    对设计 §4.4 的细化：原文只说"跳过"，但若同时写掉 last-run，一次与手动采集的
    撞车就会让**当天**的定时采集彻底作废；不写状态则窗口内还有机会。
    """
    slug = _world(enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):  # pragma: no cover
        raise AssertionError("抢不到锁时不该调用采集器")

    assert host_collect.COLLECTION_LOCK.acquire(blocking=False)
    try:
        results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    finally:
        host_collect.COLLECTION_LOCK.release()

    assert results == []
    conn = db.connect(paths.db_file())
    try:
        assert projects_dao.schedule_view(all_scope(), conn, slug)["last_run_at"] == ""
    finally:
        conn.close()
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly -k run_due`
Expected: FAIL——`AttributeError: module 'iims_server.scheduler' has no attribute 'run_due'`。

- [ ] **Step 3: 实现 `ScheduleRun` 与 `run_due` / `_run_one`**

在 `iims_server/scheduler.py` 里追加（`host_collect`、`host_dao` 也要导入）：

```python
from iims_server import host_collect
from iims_server.dao import host_monitor as host_dao


@dataclass(frozen=True)
class ScheduleRun:
    """一个项目这一轮定时采集的结果（只用于日志与测试断言，**不落库**）。"""

    project_id: str
    ok: int
    failed: int
    error: str


def run_due(
    now: datetime | None = None,
    *,
    master_key: bytes | None = None,
    conn_factory: Callable[[Path], Any] = db.connect,
    collect: Callable[..., list[Any]] | None = None,
) -> list[ScheduleRun]:
    """跑一轮"到期的"定时采集，返回本轮真跑过的项目结果。

    **不包外层事务**：`collect_hosts` 内部的每个 DAO 调用自带一层事务
    （`insert_metrics` 等），外面再包一层就是嵌套——`db.transaction` 明确不可嵌套。

    `collect` / `now` / `conn_factory` 都是为了测试可注入（假采集器 + 假时钟），
    生产路径全部走默认值。
    """
    moment = now or datetime.now().astimezone()
    scope = internal_scope()
    collector = collect or host_collect.collect_hosts

    conn = conn_factory(paths.db_file())
    try:
        due = due_projects(projects_dao.list_schedules(scope, conn), moment)
        results: list[ScheduleRun] = []
        for slug in due:
            result = _run_one(scope, conn, slug, moment, master_key, collector)
            if result is not None:
                results.append(result)
        return results
    finally:
        conn.close()


def _run_one(
    scope: Any,
    conn: Any,
    project_id: str,
    now: datetime,
    master_key: bytes | None,
    collect: Callable[..., list[Any]],
) -> ScheduleRun | None:
    """采一个项目。抢不到共享锁返回 `None`（**且不写 last-run**，留给窗口内后续 tick）。

    单项目的任何异常都在这里被吃掉并记进该项目的结果：**一轮里一个项目出问题
    绝不能让其他项目不跑**。
    """
    if not host_collect.COLLECTION_LOCK.acquire(blocking=False):
        _logger.info("定时采集：上一轮采集仍在运行，本轮跳过（%s）", project_id)
        return None
    try:
        ips = [
            asset.ip
            for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)
        ]
        if not ips:
            ok = failed = 0
            error = "没有已启用的主机"
        else:
            try:
                outcomes = collect(
                    scope, conn, project_id, ips, master_key=master_key, now=now
                )
            except host_collect.CredentialUnavailable as exc:
                # 凭据缺失/坏掉是"一个请求都不发"的失败方向，正是想要的
                ok = failed = 0
                error = str(exc)
            except Exception as exc:  # noqa: BLE001 —— 单项目失败不许让整轮挂掉
                _logger.exception("定时采集失败（%s）", project_id)
                ok = failed = 0
                error = f"采集失败：{exc}"
            else:
                ok = sum(1 for item in outcomes if item.ok)
                failed = len(outcomes) - ok
                error = next(
                    (item.error for item in outcomes if not item.ok and item.error), ""
                ) or ""

        projects_dao.set_schedule_state(
            scope, conn, project_id, ok=ok, failed=failed, error=error, now=now
        )
        return ScheduleRun(project_id, ok, failed, error)
    finally:
        host_collect.COLLECTION_LOCK.release()
```

- [ ] **Step 4: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add iims_server/scheduler.py tests/test_server_scheduler.py
git commit -m "feat(server): run_due 单轮定时采集（失败隔离 + 共享锁）"
```

---

## Task 6: `start` / `stop`——apscheduler 与多副本文件锁

**Files:**
- Modify: `iims_server/scheduler.py`
- Test: `tests/test_server_scheduler.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_scheduler.py`：

```python
def test_start_registers_one_tick_job_and_stop_is_idempotent(server_app):
    assert scheduler.start() is True
    try:
        jobs = scheduler._scheduler.get_jobs()  # noqa: SLF001 —— 测试要看真实注册结果
        assert [job.id for job in jobs] == ["host-collect-tick"]
    finally:
        scheduler.stop()
        scheduler.stop()  # 幂等：第二次不许抛
    assert scheduler._scheduler is None  # noqa: SLF001


def test_start_refuses_when_another_process_holds_the_lock(server_app, monkeypatch):
    """多副本防线：抢不到 `scheduler.lock` 的进程**不启动**调度器（返回 False）。

    这条是唯一能真正挡住"docker compose 起两个副本 → 定时任务跑两遍"的机制
    （`_cmd_serve` 只挡得住 `--workers`）。
    """
    monkeypatch.setattr(scheduler, "_acquire_process_lock", lambda: None)
    assert scheduler.start() is False
    assert scheduler._scheduler is None  # noqa: SLF001
    scheduler.stop()
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly -k "start or lock_the"`
Expected: FAIL——`AttributeError: module 'iims_server.scheduler' has no attribute 'start'`。

- [ ] **Step 3: 实现**

在 `iims_server/scheduler.py` 追加（顶部补 `from typing import IO`，`import os` 不需要）：

```python
_scheduler: Any = None
_lock_handle: IO[str] | None = None
_master_key: bytes | None = None


def _acquire_process_lock() -> IO[str] | None:
    """抢数据目录里的 `scheduler.lock`（排他、非阻塞）。抢不到返回 `None`。

    `fcntl` 是 Unix 的东西，而本模块只可能在 Linux/macOS（Docker / 开发机）上跑；
    万一在别的平台上 import 失败，**不静默降级**：记一条 warning 说明"多副本防线失效"，
    然后照常启动（宁可跑起来，也不要因为一个可选防线把服务卡住）。
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover —— 非 Unix 平台
        _logger.warning("定时采集：本平台没有 fcntl，多副本防线不生效（请确保只跑一个副本）")
        return None

    data_dir = paths.data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    handle = open(data_dir / "scheduler.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _tick() -> None:
    """apscheduler 调用的入口。**整体 try/except**：绝不让异常打断调度器。"""
    try:
        run_due(master_key=_master_key)
    except Exception:  # noqa: BLE001 —— 调度器必须活着，失败留给下一轮
        _logger.exception("定时采集这一轮整体失败（下一轮会照常尝试）")


def start(*, master_key: bytes | None = None) -> bool:
    """启动进程内调度器。抢不到文件锁（多副本）返回 `False` 且**不启动**。"""
    global _scheduler, _lock_handle, _master_key
    if _scheduler is not None:
        return True

    _lock_handle = _acquire_process_lock()
    if _lock_handle is None:
        _logger.warning(
            "定时采集调度器未启动：另一个进程已持有 scheduler.lock（多副本？只允许一个）"
        )
        return False

    from apscheduler.schedulers.background import BackgroundScheduler

    scheduler = BackgroundScheduler()
    scheduler.add_job(
        _tick,
        "interval",
        seconds=TICK_SECONDS,
        id="host-collect-tick",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    _scheduler = scheduler
    _master_key = master_key
    _logger.info("定时采集调度器已启动（每 %s 秒检查一次到期项目）", TICK_SECONDS)
    return True


def stop() -> None:
    """停止调度器（**幂等**：没启动、或重复调用都不许抛）。"""
    global _scheduler, _lock_handle
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:  # noqa: BLE001 —— 关停失败不该影响进程退出
            _logger.exception("定时采集调度器关停时出错（已忽略）")
        _scheduler = None
    if _lock_handle is not None:
        try:
            _lock_handle.close()
        except Exception:  # noqa: BLE001
            pass
        _lock_handle = None
```

> `master_key` 记在模块级 `_master_key` 里由 `_tick` 使用：调度器是**进程级单例**，
> 而 `create_app(master_key=...)` 的装配期那把 key 就是它该用的（与请求同源）。

- [ ] **Step 4: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add iims_server/scheduler.py tests/test_server_scheduler.py
git commit -m "feat(server): 调度器启停 + 多副本文件锁"
```

---

## Task 7: `lifespan` 接线（schema 不符就不启动）

**Files:**
- Modify: `iims_server/web/app.py`
- Test: `tests/test_server_scheduler.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_scheduler.py`：

```python
def test_lifespan_starts_scheduler_when_schema_matches(server_client):
    """`server_client` 用过 `with TestClient(...)` ⇒ 进过 lifespan ⇒ 调度器应当已启动。

    （`server_app` 夹具**不进** lifespan，只有 TestClient 的 `with` 才会——所以这条
    必须用 `server_client`，用 `server_app` 会永远看不到调度器。）
    """
    assert scheduler._scheduler is not None  # noqa: SLF001


def test_lifespan_skips_scheduler_when_schema_missing(server_app):
    """schema 版本不符 ⇒ **不启动调度器**，但应用照常起来（lifespan 的防御性硬要求）。

    照既有 `tests/test_server_web_skeleton.py::test_readyz_reports_not_ready_when_schema_missing`
    的做法：**删掉库 = 没跑过 init**，比手工造一个坏 schema 更简单也更贴近真实故障。
    """
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    app, _ = server_app
    paths.db_file().unlink()
    scheduler.stop()  # 夹具本身没进过 lifespan，先确保干净
    with TestClient(app) as client:
        assert scheduler._scheduler is None  # noqa: SLF001
        assert client.get("/readyz").status_code == 503
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py -q -p no:randomly -k lifespan`
Expected: 第一条 FAIL（调度器尚未接线）。

- [ ] **Step 3: 改 `lifespan`**

`iims_server/web/app.py`：把 `lifespan` 改成（**保留原有的对账逻辑与"绝不因启动期出错拒绝服务"的立场**）：

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    """启动期：数据对账 + 启动定时采集调度器。**两件事都是尽力而为**。

    **绝不在这里跑迁移**（迁移只由 ``iims-server migrate`` 显式执行）——所以 schema
    版本不符时**直接跳过**（对账与调度器都不做）。

    **防御性是硬要求**（S2 计划 §0.2 第 11 条）：库文件缺失、schema 不可用、对账或
    调度器自身出错，一律吞掉并照常启动，诊断交给 ``/readyz``。
    """
    try:
        conn = db.connect(paths.db_file())
        try:
            if db.schema_version(conn) == db.SCHEMA_VERSION:
                projects_dao.reconcile(conn)
                # 与对账同一个门控：schema 不符时连库都读不动，调度器起来只会每轮报错
                scheduler.start(master_key=app.state.master_key)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为对账失败而拒绝服务
        _logger.exception("启动对账已跳过（不影响启动）：%s", exc)
    yield
    scheduler.stop()
```

并在 `app.py` 顶部导入区加 `from iims_server import scheduler`（按该文件既有的绝对导入风格）。

- [ ] **Step 4: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_scheduler.py tests/test_server_web_skeleton.py -q -p no:randomly`
Expected: PASS（骨架用例里"删库后仍能启动并 503"必须仍然绿）。

- [ ] **Step 5: Commit**

```bash
git add iims_server/web/app.py tests/test_server_scheduler.py
git commit -m "feat(server): lifespan 按 schema 门控启动定时采集调度器"
```

---

## Task 8: 路由 + 模板卡片 + 两张守卫注册表

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`
- Modify: `iims_server/web/templates/project_monitoring.html`
- Modify: `iims_server/dao/audit.py`
- Modify: `tests/test_server_projects_isolation.py`
- Test: `tests/test_server_web_monitoring.py`

- [ ] **Step 1: 写失败测试**

追加到 `tests/test_server_web_monitoring.py`：

```python
def test_schedule_card_renders(server_client, server_admin, world, login):
    _login(server_client, login)
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    assert page.status_code == 200
    assert "定时采集" in page.text
    assert 'action="/projects/%s/monitoring/schedule"' % world["slug"] in page.text


def test_schedule_post_saves_and_audits(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    token = _csrf(server_client, slug)
    response = server_client.post(
        f"/projects/{slug}/monitoring/schedule",
        data={"csrf_token": token, "schedule_enabled": "1", "schedule_time": "03:15"},
        allow_redirects=False,
    )
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    try:
        view = projects_dao.schedule_view(all_scope(), conn, slug)
        actions = [
            row["action"]
            for row in conn.execute(
                "SELECT action FROM audit_log WHERE project_id = ? ORDER BY at", (slug,)
            )
        ]
    finally:
        conn.close()
    assert view["enabled"] is True and view["time"] == "03:15"
    assert "set_collect_schedule" in actions


def test_schedule_post_rejects_bad_time(server_client, server_admin, world, login):
    _login(server_client, login)
    slug = world["slug"]
    token = _csrf(server_client, slug)
    response = server_client.post(
        f"/projects/{slug}/monitoring/schedule",
        data={"csrf_token": token, "schedule_enabled": "1", "schedule_time": "25:99"},
    )
    assert response.status_code == 200
    assert "HH:MM" in response.text

    conn = db.connect(paths.db_file())
    try:
        assert projects_dao.schedule_view(all_scope(), conn, slug)["enabled"] is False
    finally:
        conn.close()


def test_schedule_form_is_top_level(server_client, server_admin, world, login):
    """新卡片必须是**顶层**表单（表格里的行内删除表单已经各自是顶层表单了）。

    `scan_form_nesting` 返回的是 `FormScan`（`max_depth` / `actions` …），
    **不是**字符串列表——所以要取 `.actions`，并顺带钉住 `max_depth == 1`。
    """
    from tests.test_server_web_nested_forms import scan_form_nesting

    _login(server_client, login)
    page = server_client.get(f"/projects/{world['slug']}/monitoring")
    scan = scan_form_nesting(page.text)
    assert scan.max_depth == 1
    assert f"/projects/{world['slug']}/monitoring/schedule" in scan.actions
```

- [ ] **Step 2: 跑测试确认红**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -p no:randomly -k schedule`
Expected: FAIL——页面上没有"定时采集"。

- [ ] **Step 3: 加审计标签**

`iims_server/dao/audit.py` 的 `ACTION_LABELS` 里（紧跟 `"collect_host_metrics"` 之后）加一行：

```python
    "set_collect_schedule": "设置定时采集",
```

- [ ] **Step 4: 路由 + 列表页上下文**

`iims_server/web/routes_monitoring.py`：

(a) 顶部导入区加 `from iims_server import scheduler`（`projects_dao`、`audit_dao` 本文件已在用）。

(b) 在 `_list_page` 的 `credential=...` 之后加一行：

```python
        schedule=_schedule_view(scope, conn, project.slug),
```

并在 `_list_page` 定义**之前**加这个薄封装：

```python
def _schedule_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """定时采集卡片的上下文：配置 + 上次结果 + 下次预计（**不含任何密文**）。"""
    view = projects_dao.schedule_view(scope, conn, project_id)
    view["next_run"] = (
        scheduler.next_run_at(view["time"], datetime.now().astimezone())
        if view["enabled"]
        else None
    )
    return view
```

(c) `monitoring_page` 的签名加一个查询参数并在 `_list_page` 之前把它变成提示语：

```python
def monitoring_page(
    request: Request,
    project_id: str,
    batch: str = "",
    hits: str = "",
    imported: str = "",
    added: str = "",
    updated: str = "",
    schedule: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
```

在其 `if batch ... elif imported ...` 链后面补一个分支：

```python
    elif schedule == "ok":
        message = "定时采集配置已保存"
```

(d) 在**手动采集路由之后**追加新写路由（放在同文件内、与其它写路由并列）：

```python
@router.post("/projects/{project_id}/monitoring/schedule", dependencies=_REQUIRE_EDIT)
def save_schedule(
    request: Request,
    project_id: str,
    schedule_enabled: str = Form(""),
    schedule_time: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存"定时采集"的开关与时刻（``EDIT_PROJECT``，与 role 表里 project_admin
    的"项目内的…调度…配置"一致）。

    时刻在这里**先校验一次**（DAO 还会再挡一次）：非法值要给用户一行中文说明，
    而不是把坏值写进库——坏值落库的表现是"开关开着但永远不跑"。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    enabled = schedule_enabled not in ("", "0", "false", "False")
    time_text = (schedule_time or "").strip() or "02:00"
    if not projects_dao.SCHEDULE_TIME_RE.match(time_text):
        return _list_page(
            request, conn, scope, project,
            error=f"时刻格式必须是 HH:MM（24 小时制）：{time_text}",
        )

    projects_dao.set_schedule_config(
        scope, conn, project_id, enabled=enabled, time=time_text
    )
    audit_dao.record(
        conn,
        action="set_collect_schedule",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        # 只记结构事实，绝不放任何凭据
        detail={"enabled": enabled, "time": time_text},
        ip=deps.client_ip(request),
    )
    return RedirectResponse(
        f"/projects/{project_id}/monitoring?schedule=ok", status_code=303
    )
```

> `Form` / `RedirectResponse` / `User` / `audit_dao` / `datetime` 若未在该文件导入，按既有导入区补齐（credential 那条路由已经在用 `Form` 与 `audit_dao`）。

- [ ] **Step 5: 模板卡片（顶层表单）**

`iims_server/web/templates/project_monitoring.html`：**插在「概览」那个 `</section>` 之后、「SSH 凭据」`<section>` 之前**（与其它表单平级，绝不嵌进任何 `<form>`）：

```html
<section class="card">
  <h2>定时采集</h2>
  {# ⚠️ 这是**顶层**表单：本页表格里每行都有自己的删除表单，任何嵌套都会被
     tests/test_server_web_nested_forms.py 的扫描抓到。 #}
  <form method="post" action="/projects/{{ project.slug }}/monitoring/schedule" class="form grid-form">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <label>
      <input type="checkbox" name="schedule_enabled" value="1" {% if schedule.enabled %}checked{% endif %}>
      启用每天定时采集
    </label>
    <label>
      执行时刻
      <input type="time" name="schedule_time" value="{{ schedule.time }}" required>
    </label>
    <button type="submit">保存</button>
  </form>
  <p class="muted">
    每天到点对<b>已启用</b>的主机采集一次；服务器在预定时刻没运行就<b>跳过那一次</b>（不补跑）。
  </p>
  <p class="muted">
    上次定时执行：
    {% if schedule.last_run_at %}
      {{ schedule.last_run_at }}（成功 {{ schedule.last_ok }} / 失败 {{ schedule.last_failed }}）
      {% if schedule.last_error %}<br>失败原因：{{ schedule.last_error }}{% endif %}
    {% else %}还没跑过{% endif %}
    {% if schedule.next_run %}<br>下次预计：{{ schedule.next_run.strftime("%Y-%m-%d %H:%M") }}{% endif %}
  </p>
</section>
```

- [ ] **Step 6: 登记写路由（否则隔离套件会红）**

`tests/test_server_projects_isolation.py` 的 `_EXPECTED_WRITE_PATHS` 里，S5 监控那组后面加：

```python
        "/projects/{project_id}/monitoring/schedule",
```

- [ ] **Step 7: 跑测试确认绿**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_projects_isolation.py tests/test_server_audit_labels.py -q -p no:randomly`
Expected: PASS（审计标签的 AST 守卫既查缺失也查孤儿，本 Task 两边都补了）。

- [ ] **Step 8: Commit**

```bash
git add iims_server/web/routes_monitoring.py iims_server/web/templates/project_monitoring.html iims_server/dao/audit.py tests/test_server_projects_isolation.py tests/test_server_web_monitoring.py
git commit -m "feat(server): 定时采集的页面配置与写路由（含审计与守卫登记）"
```

---

## Task 9: 文档同步 + 全量回归

**Files:**
- Modify: `AGENTS.md`（§3 模块说明、§4 口径）
- Modify: `docs/dev/architecture.md`（第 113 行那句"尚未创建"）
- Modify: `docs/dev/server-ops.md`（新增"定时采集"运维小节）
- Modify: `docs/req/主机监控Web界面-实施规划.md`（§14 第 1 项）

- [ ] **Step 1: 改掉"尚未创建"**

`AGENTS.md:112` 与 `docs/dev/architecture.md:113` 现在是：

> `executor.py` / `scheduler.py` / `notify.py` 属 S3/S4，尚未创建。

改成：

```
`iims_server/scheduler.py` **已建**（S4 第一篇：按项目定时采集主机 OS 指标，见
`docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`）；
`executor.py` / `notify.py` 仍未创建。
```

- [ ] **Step 2: `AGENTS.md` §4 补一条口径**

在 §4 第 6 条（主机指标口径）之后追加：

```
   主机的**定时采集**是项目级事实（`project.schedule_enabled` / `schedule_time`）：
   每天到点对**已启用**主机采一次，**服务器在预定时刻没运行就跳过那一次、不补跑**；
   手动采集与定时采集**共用一把 `host_collect.COLLECTION_LOCK`**（`host_metrics` 没有
   唯一索引兜底，两路并发会灌重复行）；调度器**只允许单副本**（靠数据目录里的
   `scheduler.lock` 挡，`--workers` 那层只管得住 uvicorn）。
```

- [ ] **Step 3: `server-ops.md` 加运维小节**

在 §7.8 之后、§8 之前插入：

```markdown
#### 7.8.5 定时采集（S4）

- **怎么开**：项目 →「主机监控」页顶部的「定时采集」卡片，勾启用 + 选时刻（`HH:MM`，服务器本地时区）。
  只有该项目管理员（`project_admin`）能改；改动记 `audit_log`（`set_collect_schedule`）。
- **跑什么**：每天到点对**该项目已启用**的主机采集一次（与手动点击同一套 `collect_hosts`）。
- **错过不补跑**：服务器在预定时刻没运行，那一次就跳过。想让当天有数据，用手动「立即采集」补。
- **单副本**：调度器启动时抢 `<数据目录>/scheduler.lock`；抢不到就**不启动**（并打一行中文日志）。
  `docker compose` 起多副本时只会有一个真正在跑——**但别依赖它**，本就该只跑一个副本。
- **怎么确认在跑**：`docker compose logs iims | grep 定时采集`；页面上「上次定时执行」有时间就说明跑过。
```

- [ ] **Step 4: §14 第 1 项标记完成**

`docs/req/主机监控Web界面-实施规划.md` §14：把第 1 项改为已完成（**保留原文作决策记录**，照第 4/5 项的写法）：

```markdown
1. ~~把"采集"挂到 S4 调度器每天定时~~ → **已完成（2026-09-18）**：按项目配开关与时刻、
   错过不补跑、手动与定时共用一把采集锁、单副本文件锁。设计见
   [`docs/superpowers/specs/2026-09-18-host-scheduled-collection-design.md`](../superpowers/specs/2026-09-18-host-scheduled-collection-design.md)。
   （`executor.py` / `notify.py` 仍未建，§14 第 2、6 项照旧待办。）
```

- [ ] **Step 5: 全量回归**

Run: `.venv311/bin/python -m pytest -q -p no:randomly --ignore=tests/test_ui.py`
Expected: PASS（在 1577 的基础上增加本计划的新用例）。

- [ ] **Step 6: 服务端冒烟（真 uvicorn + 真 HTTP，但**不跑真采集**）**

Run: `.venv311/bin/python scripts/smoke_server.py`
Expected: 全过、0 失败。

> ⚠️ 冒烟**不触发真实 SSH 采集**（AGENTS.md §2 第 2 条）。真机验证要人工在页面上点一次
> 「立即采集」，并确认定时到点后的「上次定时执行」。

- [ ] **Step 7: Commit**

```bash
git add AGENTS.md docs/dev/architecture.md docs/dev/server-ops.md docs/req/主机监控Web界面-实施规划.md
git commit -m "docs: 同步定时采集（S4 第一篇）的模块清单与运维说明"
```

---

## Self-Review（对照设计文档逐条核对）

| 设计 §  | 落点 |
| --- | --- |
| §3 数据模型 6 列 + 默认值守卫 | Task 1 |
| §4.1 对外接口 | Task 3（纯函数）、Task 5（`run_due`/`ScheduleRun`）、Task 6（`start`/`stop`） |
| §4.2 到期判定与"不补跑" | Task 3（含晚起不补跑、窗口、跨午夜边界三条用例） |
| §4.3 单轮执行与失败隔离（不包外层事务） | Task 5 |
| §4.4 共享采集锁 | Task 4（建锁 + 手动路径）、Task 5（定时非阻塞） |
| §4.5 lifespan 门控 + 多副本文件锁 | Task 6（文件锁）、Task 7（门控） |
| §5 页面与路由、RBAC、审计、两张注册表 | Task 8 |
| §6 边界与错误处理表 | Task 4/5/7 各自的用例 |
| §7 测试策略 | 每个 Task 的 Step 1/2/4 |
| §8 文档同步 | Task 9 |
| §9 YAGNI 清单 | 全计划未出现这些功能 |

**相对设计的一处细化（已在 Task 5 的测试 docstring 里写明理由）**：抢不到锁时**不写** `last-run`，
这样 10 分钟窗口内后续 tick 还能补上；设计 §4.4 原文只说"跳过"，若同时写掉状态，
一次与手动采集的撞车就会让当天的定时采集彻底作废。

**类型一致性自查**：`due_projects(rows, now)` / `next_run_at(schedule_time, now)` /
`run_due(now, *, master_key, conn_factory, collect)` / `ScheduleRun(project_id, ok, failed, error)` /
`schedule_view(...)→{enabled,time,last_run_at,last_ok,last_failed,last_error}` /
`set_schedule_config(*, enabled, time)` / `set_schedule_state(*, ok, failed, error)` —— 各 Task 用法一致；
`projects_dao.SCHEDULE_TIME_RE` 被 Task 2 定义、Task 8 使用。
