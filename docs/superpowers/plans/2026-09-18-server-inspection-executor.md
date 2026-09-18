# 服务端 HTTP+DB 巡检执行器（项目页立即巡检）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 HTTP 巡检与数据库巡检的执行搬到服务端 `iims_server/executor.py`，并在项目详情页加「HTTP 立即巡检 / 数据库立即巡检」两个按钮，复用 `iims.core` 引擎，按 v1.0 §2 D12/D13/D20 落地。

**Architecture:** 后台线程 + 进程内锁（全局并发 1）+ `inspection_run` 轮次表 + 路由 `/projects/<slug>/inspect/{http,db}` + `/runs/<id>` 详情页（轮询 3s 进度）。不引入新依赖；只动 `iims_server/`、`tests/` 与文档。

**Tech Stack:** FastAPI / SQLite / Jinja2 / threading / `iims/core`（复用的同步引擎）。

**Spec:** `docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`

**铁律**（实施时任何一条违反都会响亮失败）：

1. `executor.py` / `routes_inspection.py` **不** import Qt；只允许 stdlib + `iims.core` + `iims_server.*`（AGENTS.md §2 第 1 条）
2. 测试与冒烟绝不连真实数据库/网络（AGENTS.md §2 第 2 条）；用 monkeypatch 注入 `executor._load_items` / `executor._run_core`
3. 行级 DAO 的 `scope` 必须是第一个位置参数、没有默认值（AGENTS.md §2 第 9 条）；由 `tests/test_server_memberships.py` 守卫
4. `INTERNAL` 哨兵只许 `executor.py` / `scheduler.py` 引用（`tests/test_server_scope.py::INTERNAL_ALLOWED` **已**含 `iims_server/executor.py`），本计划**不**改白名单
5. 单 worker 是硬约束（AGENTS.md §2 第 9 条末尾）；锁只在进程内，已知限制
6. 路径按**现值**读取，不在模块顶层固化（AGENTS.md §2 第 5 条）
7. 报告文件名只走 `iims.core.report.report_filename()`（AGENTS.md §5）；落盘走 `iims.core.report.write_html_report()`

---

## 0. 修订记录（2026-09-18 评审）

原稿（commit `39431cd`）在**核心机制**上有若干会直接跑不通、或会破既有测试守卫的地方。
本版逐条修正，**代码块是可直接抄写的最终形态**；实施时若本文与设计 spec 冲突，以本文为准
（冲突点即 F1/F2/F3，spec §5.0 / §5.4 / §5.5 已过时，Task 6 一并回修）。

| # | 原稿写法 | 实际后果（读码确认） | 本版修正 |
| --- | --- | --- | --- |
| **F1** | worker 复用请求线程的 `conn`：`thread._iims_conn = conn` + `_LOAD_CONN` ContextVar + `executor._set_load_conn(conn)` | `iims_server/db.py::connect()` **没有** `check_same_thread=False`（`sqlite3.connect` 默认 True）→ worker 里第一次 `conn.execute` 抛 `ProgrammingError: SQLite objects created in a thread can only be used in that same thread`；而且 `deps.get_conn` 是**每请求**连接、响应结束即 `close()`，daemon worker 比请求活得久。`_set_load_conn` 原稿根本没定义 | worker **自开连接** `db.connect(paths.db_file())`，`finally` 关。删掉 `_LOAD_CONN` / `thread._iims_conn` / `_set_load_conn` 三样（ContextVar 本来就只为递连接） |
| **F2** | `_write_report` 调 `report.report_filename(project_name=…)` / `report.write_report(path)` | `InspectionReport` / `DbInspectionReport` **没有**这两个方法。真实 API 是模块级函数 `report_filename(started_at, project_name)` 与 `write_html_report(report, db_report=None, reports_dir=None, project_name="")` | 改用模块级函数；`reports_dir` 传**调用时**的 `paths.reports_dir() / slug` |
| **F3** | DB 巡检把 `list_for_project(...)` 的行直接塞进 `run_db_inspection`；并计划在 `dao/targets.py` / `dao/instances.py` 新加 `row_to_core_*` | 服务端 `DbInstance.password_enc` 是**密文**，core 要明文 `password`。两个映射器**已经存在**：`iims_server/models.py::as_core_target(row)` / `as_core_instance(row, plaintext_password)` | DB 路径逐条 `secretstore.decrypt_secret(row.password_enc, key, record_id=row.id, project_id=slug)`（AAD 必须是 `(行主键, slug)`）；删掉「新增映射器」那一步 |
| **F4** | 无 enabled 项 → `_finish_ok(run_id, report_path="")` | 用户点完「立即巡检」后详情页既没报告也没说明，`ok` 是**无证据的成功** | 与有项时**同一路径**：照渲染并落盘一份 `total=0` 的自包含 HTML，`status='ok'`、`report_path` 是真相对路径 |
| **F5** | `audit_dao.record(...)` 不传 `ip`；`object_type="run"` 无标签 | `test_server_audit_secrets.py::test_project_scoped_audit_rows_carry_project_user_and_ip` 要求带 `project_id` 的行必须同时有非空 `user_id` 与 `ip` → 一旦被审计流程覆盖就红；审计页 `_OBJECT_LABELS` 没有 `run` 会显示英文码 | 两条审计都带 `user_id` + `ip=deps.client_ip(request)`；`routes_admin.py::_OBJECT_LABELS` 加 `"run": "巡检轮次"` |
| **F6** | 报告链接 `/{{ run.report_path }}` | **没有任何路由或静态挂载**服务 `/reports/...`（`app.py` 只挂了 `/static`）→ 链接必然 404。v1.0 设计 §8.1 已定 `GET /runs/{id}/report`「供链接/下载/追溯」并写明「报告下载要审计」 | 新增 `GET /runs/{run_id}/report`：`FileResponse` 附件 + **路径必须落在报告根之内**的包含性校验 + `download_report` 审计；模板只链这个路由 |
| **F7** | 三个 POST 路由**不校验 CSRF** | 项目里**每一条** POST 写路由都 `deps.check_csrf(...)`；漏掉等于开一个 CSRF 洞 | 三个 POST 都收 `csrf_token: str = Form("")` 并调 `deps.check_csrf` |
| **F8** | `_current_run_id` 的 `global` 声明与清理位置 | 逻辑能跑但读起来危险（`global` 放在 `finally` 里、且判断与清理不在同一锁内） | `global` 只在 `start_run` 声明；worker 的清理放进同一个 `with INSPECTION_LOCK` 块 |
| **F9** | 注释称「`list_for_project` 已带 `enabled=1` 过滤」 | 假的：DAO 的 SQL 只有 `WHERE project_id = ? ORDER BY system, name`。core 引擎自己过滤 `enabled`（但仍把停用项放进报告） | 注释改成「DAO 返回全量（含停用）；启用过滤在 core 引擎里」，**不**再过滤一遍 |
| **F10** | 测试桩用 `server_admin[0]` 当 `triggered_by`、用 `_EmptyOkReport` 桩报告对象 | `triggered_by` 有 `FK → user(username)`，而 `server_conn` 与 `server_app` 是**两个库**（`conftest` 各自用 `tmp_path`）→ `FOREIGN KEY constraint failed`；报告桩的方法在 F2 后也不存在 | 测试用**本模块的 `_seed_user(server_conn)`** 造 user（Task 1 已入库的写法），报告断言改成「磁盘上真有 1 个 .html」 |
| **F11** | `_EXPECTED_WRITE_PATHS` 加 3 条、其余测试基建不动 | 会同时挂 4 处守卫：派生集合来自 `_S2_ROUTERS`（不含新 router）、`_form_for` 没有新条目（**直接断言失败**）、`_fill` 不认 `{run_id}`、`_all_get_pages` 不认 `{run_id}`；另外 `routes_*.py` 是 glob 扫的 → 新文件的**渲染型 GET** `/runs/{run_id}` 必须进 `_PAGE_TEMPLATES` | Task 5 一次补齐 6 处基建（含 `_SNAP_TABLES` 加 `inspection_run`，让越权零副作用断言真的看得见这张表） |
| **F12** | 只加 `ACTION_LABELS` | `test_server_audit_secrets.py::test_every_action_detail_has_the_expected_keys` 要求 `DETAIL_KEYS` 里每个动作在流程里**被触发过** → 只加标签不触发就红 | `download_report` 的 `DETAIL_KEYS` + 在 `_run_every_write` 里真走一次「启动巡检 + 下载报告」；标签与调用点**同一次提交**落地 |
| **F13** | 轮询端点 `GET /runs/{run_id}.json` | `{run_id}` 段在 Starlette 里是 `[^/]+`，`/runs/12.json` 会与详情路由抢匹配，能否命中取决于注册顺序（靠顺序侥幸） | 改成无歧义路径 `GET /runs/{run_id}/status.json` |
| **F14** | Task 1 标「待做」 | Task 1 **已实现并提交**（`b58ad69`：v9 迁移 + DAO + 8 条用例） | Task 1 记为已完成（含实际偏差），本计划从 Task 2 起 |

---

## File Structure

**新建**
- `iims_server/executor.py` —— 执行器主体（`start_run` / `request_stop` / `get_run` / `_worker` + 内部助手；`INSPECTION_LOCK` / `_current_run_id` / `_stop_events`）
- `iims_server/web/routes_inspection.py` —— 启动（http/db）+ 停止 + 详情 + `status.json` + 报告下载
- `iims_server/web/templates/run_detail.html` —— 轮次详情页（含进度轮询 JS）
- `iims_server/web/templates/_run_status_macro.html` —— 项目页内嵌的小卡片宏

**修改**
- `iims_server/web/app.py`（`include_router` + lifespan 孤儿清理）、`iims_server/web/static/app.css`（进度条）、`iims_server/web/templates/project_detail.html`、`iims_server/web/routes_projects.py`（详情页上下文）、`iims_server/web/routes_admin.py`（`_OBJECT_LABELS`）、`iims_server/dao/audit.py`（`ACTION_LABELS`）
- `tests/test_server_inspection.py`、`tests/test_server_projects_isolation.py`（6 处基建）、`tests/test_server_web_nested_forms.py`、`tests/test_server_audit_secrets.py`
- `AGENTS.md` §3、`docs/2026-09-14-v1.0-server-web-multi-user-design.md` §3.2、`docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`（§5.0/§5.4/§5.5/§8）

**复用（不动）**
- `iims.core.engine.run_inspection` / `iims.core.db_engine.run_db_inspection`
- `iims.core.report.report_filename` / `write_html_report`（**不是**报告对象的方法）
- `iims_server.models.as_core_target` / `as_core_instance`（**已存在**，别再造一份）
- `iims_server.dao.inspection_runs.*` / `dao.scope.internal_scope` / `iims_server.secretstore.decrypt_secret`
- `iims_server.web.deps.*`（`require_project` / `get_conn` / `get_current_user` / `get_scope` / `check_csrf` / `client_ip`）
- `iims_server.host_collect.COLLECTION_LOCK` —— **不**复用；新加 `executor.INSPECTION_LOCK`

---

## Task 1: v9 迁移 + `dao/inspection_runs.py` —— ✅ 已完成（`b58ad69`）

**Files:**
- Modified: `iims_server/migrations.py`（`Migration(9, "inspection_run", _wrap(9, ...))` 已加在元组末尾；`SCHEMA_VERSION = MIGRATIONS[-1].version` 自动变成 9）
- Created: `iims_server/dao/inspection_runs.py`（`create` / `mark_skipped` / `update_progress` / `request_stop` / `get` / `latest_completed` / `list_stuck` / `mark_orphan_fail`）
- Created: `tests/test_server_inspection.py`（DAO 部分 8 条）

**实际实现的偏差（与首版计划不同，后续任务依赖这些事实）**：
1. `get(scope, run_id, *, conn)`：行不存在或越权都 → `PermissionError`（路由统一 404，无存在性 oracle）。
2. `latest_completed(scope, slug, *, conn)`：先 `scope.require(slug)`，再取 `status IN ('ok','fail')` 的最新一条。
3. 测试用**本模块自带的** `_seed_user(server_conn)` 造 user（`server_conn` 与 `server_app` 是两个库，`triggered_by` 有外键）。
4. `tests/test_server_db.py` / `tests/test_server_projects_isolation.py` 里被 v9 影响的断言已同步改过。

- [x] 验证：`pytest tests/test_server_inspection.py tests/test_server_memberships.py tests/test_server_scope.py tests/test_server_db.py -q` 全过

---

## Task 2: 执行器 `executor.py`（start_run / _worker / request_stop / get_run） —— ✅ 已完成（`e24c4f9`）

**Files:**
- Create: `iims_server/executor.py`
- Modify: `iims_server/dao/audit.py`（`ACTION_LABELS` 加两行）
- Modify: `iims_server/web/routes_admin.py`（`_OBJECT_LABELS` 加 `"run"`）
- Test: `tests/test_server_inspection.py`（追加执行器用例）

**架构说明（三条，实施时别改回去）**：
1. **同步路径**（`start_run` / `request_stop` / 审计）只走**形参 `conn`**（路由注入的每请求连接）。
2. **异步路径**（worker 线程体）**自己开连接** `db.connect(paths.db_file())`，`finally` 关（见 §0 F1）。
3. `_run_core` 是**模块级可替换函数**（形参 `(kind, items, should_stop)`），测试用 `monkeypatch.setattr(executor, "_run_core", ...)` 注入假引擎——**绝不**发真实网络/数据库请求。

- [x] **Step 2.1: 写失败的测试** —— 在 `tests/test_server_inspection.py` 末尾追加（文件顶部已有的 `_seed_user` 继续用）：

> ⚠️ **本 Step 的代码块是"首版草稿"，已按实施结果过时**——以
> `tests/test_server_inspection.py`（`e24c4f9` 之后的版本）为唯一准则。已修正的差别：
> `_seed_user` 返回带 `id`/`username` 的 `_SeededUser`（审计断言要 `user_id`）；DAO 用例
> 写 `triggered_by=_seed_user(server_conn).username`；不再 `monkeypatch.setenv("IIMS_DATA_DIR")`，
> 报告路径断言改成 `paths.reports_dir()` / `paths.data_dir()` 的现值。见下面「Task 2 实施偏差记录」。

```python
# ---------- Task 2：执行器 ----------

import threading
import time

from iims_server import executor, paths
from iims_server.dao.scope import all_scope, internal_scope


class _FakeTarget:
    """core.Target 的最小替身：HTTP 引擎只读这些字段。"""

    name = "t1"
    url = "https://example.com/"
    expected_status = None
    timeout_seconds = 5.0
    enabled = True
    note = ""
    skip_verify = True


def _empty_report():
    """0 条结果的报告对象（引擎在「没有 enabled 项」时也会返回它）。"""
    from datetime import datetime

    from iims.core.models import InspectionReport

    return InspectionReport(started_at=datetime.now().astimezone())


def _ok_report(items):
    """把每个 item 都判成 ok 的报告。"""
    from datetime import datetime

    from iims.core.models import InspectionReport, TargetCheck

    return InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=item, verdict="ok") for item in items],
    )


def _wait_status(run_id, conn, *, timeout=3.0):
    """等 worker 退出 running；返回最终那一行。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = runs_dao.get(internal_scope(), run_id, conn=conn)
        if row["status"] != "running":
            return row
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 在 {timeout}s 内没有退出 running")


def test_executor_http_run_persists_report_and_marks_ok(
    server_conn, server_project, tmp_path, monkeypatch
):
    """HTTP：落盘 1 份 HTML + status='ok' + report_path 是 reports/<slug>/ 下的相对路径。"""
    import pathlib

    username = _seed_user(server_conn)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _ok_report(items)
    )

    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert row["finished_at"] is not None
    assert row["progress_done"] == 0  # 假引擎不回调进度；进度由真引擎的 on_progress 驱动
    assert row["report_path"].startswith(f"reports/{server_project.slug}/")
    files = list((paths.reports_dir() / server_project.slug).glob("*.html"))
    assert len(files) == 1
    assert "<html" in files[0].read_text(encoding="utf-8").lower()


def test_executor_db_run_passes_plaintext_password(
    server_conn, server_project, tmp_path, monkeypatch
):
    """DB：`_load_items('db')` 交给引擎的实例必须带**明文**口令（由 secretstore 解出）。"""
    import pathlib

    from iims.core import secrets as core_secrets

    from iims_server.dao import instances as instances_dao

    key = core_secrets.generate_key()
    key_path = paths.secret_key_file()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(key_path, key)
    username = _seed_user(server_conn)
    instances_dao.create(
        all_scope(), server_conn, server_project.slug,
        name="缓存系统-甲", kind="redis", host="10.0.0.1", port=None,
        username="root", password="SecretPw1", database="", timeout_seconds=5.0,
        enabled=True, note="", master_key=key,
    )

    seen = {}

    def fake_run_core(kind, items, should_stop):
        seen["items"] = list(items)
        return _empty_report()

    monkeypatch.setattr(executor, "_run_core", fake_run_core)
    run_id = executor.start_run(server_project.slug, "db", username, conn=server_conn)
    assert _wait_status(run_id, server_conn)["status"] == "ok"
    assert seen["items"][0].password == "SecretPw1"


def test_executor_run_with_no_items_still_writes_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """没有 enabled 项：仍落一份 total=0 的报告，report_path **不是**空串。"""
    import pathlib

    username = _seed_user(server_conn)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )
    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert row["progress_total"] == 0
    assert row["report_path"], "空轮次也要有报告路径（详情页要能点击）"
    assert (paths.data_dir() / row["report_path"]).is_file()


def test_executor_second_run_is_skipped_with_first_run_id(
    server_conn, server_project, tmp_path, monkeypatch
):
    """全局并发 1：第一轮还在跑时点第二次 → 第二轮 skipped，skip_reason 含第一轮 id。"""
    username = _seed_user(server_conn)
    started, release = threading.Event(), threading.Event()

    def blocking_load(slug, kind, conn):
        started.set()
        release.wait(timeout=3)
        return []

    monkeypatch.setattr(executor, "_load_items", blocking_load)
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )
    first = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    assert started.wait(timeout=3), "worker 没进 _load_items"
    second = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    second_row = runs_dao.get(internal_scope(), second, conn=server_conn)
    assert second_row["status"] == "skipped"
    assert str(first) in second_row["skip_reason"]
    release.set()
    assert _wait_status(first, server_conn)["status"] == "ok"


def test_executor_stop_marks_stopped_and_keeps_no_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """中途停止：status='stopped' + report_path 为空 + 报告目录里没有该轮的文件。"""
    import pathlib

    username = _seed_user(server_conn)
    entered, release = threading.Event(), threading.Event()
    seen_stop = {}

    def stop_aware_run_core(kind, items, should_stop):
        entered.set()
        release.wait(timeout=3)
        seen_stop["value"] = should_stop()
        return _empty_report()

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", stop_aware_run_core)
    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    assert entered.wait(timeout=3)
    executor.request_stop(run_id, conn=server_conn)
    release.set()
    row = _wait_status(run_id, server_conn)
    assert seen_stop["value"] is True, "worker 没把 stop_event.is_set 交给引擎"
    assert row["status"] == "stopped"
    assert not row["report_path"]
    reports_dir = paths.reports_dir() / server_project.slug
    assert not reports_dir.exists() or not list(reports_dir.glob("*.html"))


def test_executor_failed_run_keeps_report_and_marks_fail(
    server_conn, server_project, tmp_path, monkeypatch
):
    """跑完了但有 fail → status='fail'（与 stopped 的区别：跑完就要落盘）。"""
    from datetime import datetime

    from iims.core.models import InspectionReport, TargetCheck

    username = _seed_user(server_conn)
    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=_FakeTarget(), verdict="fail", messages=["连不上"])],
    )
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: report
    )
    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    assert row["report_path"]


def test_executor_engine_crash_marks_fail_without_leaking(
    server_conn, server_project, tmp_path, monkeypatch
):
    """引擎抛异常 → worker 兜底写 status='fail'，异常不外泄、线程不挂。"""
    username = _seed_user(server_conn)

    def boom(kind, items, should_stop):
        raise RuntimeError("假装引擎炸了")

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", boom)
    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    assert row["finished_at"] is not None


def test_executor_audits_start_with_project_user_and_ip(
    server_conn, server_project, tmp_path, monkeypatch
):
    """审计：start_manual_inspection 带 user_id / project_id / ip，detail 记 kind 与触发者。"""
    import json

    username = _seed_user(server_conn)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )
    run_id = executor.start_run(
        server_project.slug, "http", username, conn=server_conn, ip="127.0.0.1",
    )
    _wait_status(run_id, server_conn)
    row = server_conn.execute(
        "SELECT * FROM audit_log WHERE action='start_manual_inspection'"
    ).fetchone()
    assert row is not None
    assert row["user_id"], "审计必须有 user_id（带 project_id 的行必须凑齐）"
    assert row["project_id"] == server_project.slug
    assert row["ip"] == "127.0.0.1"
    assert row["object_type"] == "run" and row["object_id"] == str(run_id)
    assert json.loads(row["detail_json"]) == {"kind": "http", "triggered_by": username}


def test_executor_request_stop_rejects_finished_run(
    server_conn, server_project, tmp_path, monkeypatch
):
    """已结束的轮次再 stop → RunNotStoppableError（路由转 409）。"""
    username = _seed_user(server_conn)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )
    run_id = executor.start_run(server_project.slug, "http", username, conn=server_conn)
    _wait_status(run_id, server_conn)
    try:
        executor.request_stop(run_id, conn=server_conn)
    except executor.RunNotStoppableError:
        pass
    else:
        raise AssertionError("已结束的轮次不该允许停止")
```

> `_seed_user` 返回 **username 字符串**（不是 `User` 对象），所以 `start_run` 的 `user` 形参要接受两者
> （实现里用 `getattr(user, "username", user)`）。`server_project` 的 `slug` 是真实项目，`FK` 能过。

- [x] **Step 2.2: 跑测试确认失败** —— `pytest tests/test_server_inspection.py -k executor -v`，期望 `ModuleNotFoundError: No module named 'iims_server.executor'`

- [x] **Step 2.3: 写执行器** —— `iims_server/executor.py`（完整文件，照抄）：

```python
# iims_server/executor.py
"""巡检执行器（S3）：复用 `iims.core` 引擎，全局并发 1，重入跳过，停止不落盘。

线程模型（**两条路别混**）：

- **同步路径**（`start_run` / `request_stop` / 审计）：只走形参 ``conn``——它是路由注入的
  每请求连接，在本调用线程内合法。
- **异步路径**（worker 线程体）：worker **自己开一条连接**（``db.connect(paths.db_file())``），
  ``finally`` 里关。为什么不复用请求连接：``sqlite3.connect()`` 的 ``check_same_thread``
  默认 True（``iims_server/db.py`` 没关它），跨线程 execute 会抛 ``ProgrammingError``；
  而且 ``deps.get_conn`` 是每请求连接、响应结束就 ``close()``，daemon worker 比请求活得久。
  连接自持之后就不需要 ContextVar 了（它本来就只是为了把连接递进 worker）。

分工：

- ``start_run`` 同步插行、非阻塞抢锁、起 daemon 线程，返回 ``run_id``；
- ``_worker`` 载入检查项 → 跑 core 引擎 → 落盘 → 写终态；**任何异常都兜底成 fail**；
- ``request_stop`` 置 ``stop_requested`` 并 set 轮次级 Event，worker 在**下一个**检查点退出。

秘密边界：DB 实例口令只在 worker 内存里解密存活，**不进日志、不进审计、不进报告路径**。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime

from iims.core import db_engine, engine
from iims.core import report as core_report

from . import db, paths, secretstore
from .dao import audit as audit_dao
from .dao import inspection_runs as runs_dao
from .dao import instances as instances_dao
from .dao import targets as targets_dao
from .dao.scope import Scope, internal_scope
from .models import as_core_instance, as_core_target

__all__ = [
    "INSPECTION_LOCK",
    "RunNotStoppableError",
    "start_run",
    "request_stop",
    "get_run",
    "current_run_id",
]

logger = logging.getLogger(__name__)

#: 全局并发 1（设计 D12）：同一时刻只允许一个巡检轮次在跑。
#:
#: ⚠️ **只有 `start_run` 碰这把锁**（非阻塞抢一次，抢到就一直持有到 `_worker` 收尾时释放）。
#: 为什么不让 worker 自己 `with INSPECTION_LOCK:`：`threading.Lock` **不可重入**，请求线程
#: 抢到之后 worker 再抢同一把会**永久死锁**——worker 卡在 `acquire`，行永远停在 ``running``
#: （实测踩到过）。所以"谁能跑"的判定与"谁去跑"必须在同一个调用点完成。
#:
#: **进程内**锁；多副本不挡（已知限制，见设计 §6.3）。刻意与
#: `host_collect.COLLECTION_LOCK` **分开**：主机采集不该被一轮巡检长时间堵住，反之亦然
#: （两者写的是不同的表，没有互斥需求）。
INSPECTION_LOCK = threading.Lock()

#: 保护下面两个模块级变量的**元数据锁**（与 `INSPECTION_LOCK` 是两码事）。
_META_LOCK = threading.Lock()

#: 正在跑的 run_id（诊断 / 错误文案用）；worker 退出时清回 None。
_current_run_id: int | None = None
#: run_id → 停止信号；worker 退出即 pop。
_stop_events: dict[int, threading.Event] = {}


class RunNotStoppableError(RuntimeError):
    """轮次不在 running 状态，无法停止（路由转 409）。"""


# ---------- 同步路径 ----------


def start_run(
    slug: str,
    kind: str,
    user,
    *,
    conn: sqlite3.Connection,
    ip: str = "",
) -> int:
    """启动一轮巡检；返回 ``run_id``（抢不到锁时返回**被跳过**那一行的 id）。

    Args:
        slug: 项目 slug。
        kind: ``'http'`` 或 ``'db'``。
        user: 触发者 ``User``（或直接给 username 字符串——DAO 级测试就这么用）；
            这里取 ``getattr(user, "username", user)`` 写 ``triggered_by``。
        conn: 路由注入的每请求连接（同步路径专用）。
        ip: 客户端 IP，进审计（带 ``project_id`` 的审计行必须同时有 ``user_id`` 与 ``ip``）。
    """
    if kind not in ("http", "db"):
        raise ValueError(f"kind 必须是 'http' 或 'db'，收到 {kind!r}")
    username = getattr(user, "username", user)

    run_id = runs_dao.create(slug=slug, kind=kind, triggered_by=username, conn=conn)

    # "抢执行权"与"登记正在跑的轮次"必须在**同一个临界区**里：否则两个并发请求可能都看到
    # 锁是空的、各自起一个 worker（一个跑、一个阻塞），就破了"全局并发 1"。
    global _current_run_id
    user_id, detail = _audit_fields(user, kind)
    with _META_LOCK:
        if not INSPECTION_LOCK.acquire(blocking=False):
            # 重入：上一轮还在跑 → 本轮立刻收尾成 skipped（详情页会显示原因）。
            busy = _current_run_id
            reason = (
                f"上一轮巡检还在跑（run_id={busy}），本轮已跳过"
                if busy is not None
                else "巡检执行器正忙，本轮已跳过"
            )
            runs_dao.mark_skipped(run_id, reason, conn=conn)
            audit_dao.record(
                conn,
                action="start_manual_inspection",   # ← 必须是字面量（AST 守卫）
                user_id=user_id,
                object_type="run",
                object_id=str(run_id),
                project_id=slug,
                detail=detail,
                ip=ip,
            )
            return run_id

        _current_run_id = run_id
        stop_event = threading.Event()
        _stop_events[run_id] = stop_event
        threading.Thread(
            target=_worker,
            args=(run_id, slug, kind, stop_event),
            name=f"inspection-run-{run_id}",
            daemon=True,
        ).start()

    audit_dao.record(
        conn,
        action="start_manual_inspection",
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=slug,
        detail=detail,
        ip=ip,
    )
    return run_id


def request_stop(
    run_id: int,
    *,
    conn: sqlite3.Connection,
    user=None,
    ip: str = "",
) -> None:
    """协同停止：置 ``stop_requested`` + set Event。

    Raises:
        RunNotStoppableError: 轮次不在 ``running``（路由转 409）。
    """
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    if row["status"] != "running":
        raise RunNotStoppableError(f"轮次 #{run_id} 当前状态是 {row['status']}，不能停止")
    runs_dao.request_stop(run_id, conn=conn)
    event = _stop_events.get(run_id)
    if event is not None:
        event.set()
    _audit(conn, "stop_manual_inspection", user, run_id, row["project_slug"], row["kind"], ip)


def get_run(run_id: int, scope: Scope, *, conn: sqlite3.Connection) -> sqlite3.Row:
    """轮次详情；越权/不存在 → ``PermissionError``（路由统一 404，无存在性 oracle）。"""
    return runs_dao.get(scope, run_id, conn=conn)


def current_run_id() -> int | None:
    """正在跑的 run_id；没有则 ``None``（诊断 / 测试用）。"""
    return _current_run_id


# ---------- 异步路径（worker 线程体） ----------


def _worker(run_id: int, slug: str, kind: str, stop_event: threading.Event) -> None:
    """后台线程体：自开连接、跑引擎、落盘、写终态。**绝不**把异常抛出线程。

    ⚠️ **不碰 `INSPECTION_LOCK`**：那是请求线程抢的（见模块级锁的说明；worker 再抢会死锁）。
    """
    conn = db.connect(paths.db_file())
    try:
        items = _load_items(slug, kind, conn)
        result = _run_core(kind, items, stop_event.is_set)
        if stop_event.is_set():
            # 停止 = 用户主动放弃：**不落盘**（设计 D20：停止后不产生误导性报告）
            _finish(run_id, "stopped", "", conn)
            return
        rel_path = _write_report(result, slug, _project_name(slug, conn))
        verdict = "ok" if result.fail_count() == 0 else "fail"
        _finish(run_id, verdict, rel_path, conn)
    except Exception:  # noqa: BLE001 —— worker 绝不把异常抛出线程之外
        logger.exception("巡检轮次 #%s 执行失败", run_id)
        _finish_safely(run_id, "fail")
    finally:
        global _current_run_id
        with _META_LOCK:
            if _current_run_id == run_id:
                _current_run_id = None
            _stop_events.pop(run_id, None)
            # 执行权必须**无条件**还回去：即使终态写入也失败了，也不能让锁永远锁着。
            if INSPECTION_LOCK.locked():
                INSPECTION_LOCK.release()
        conn.close()


def _finish_safely(run_id: int, status: str) -> None:
    """异常路径的终态写入：**再开一条连接**，失败也只记日志（绝不再抛）。"""
    try:
        conn = db.connect(paths.db_file())
        try:
            _finish(run_id, status, "", conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        logger.exception("巡检轮次 #%s 的终态写入也失败了", run_id)


def _finish(run_id: int, status: str, report_path: str, conn: sqlite3.Connection) -> None:
    """写终态（只在行仍是 running 时生效，避免覆盖并发写下的状态）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status=?, finished_at=?, report_path=?, "
            "stop_requested=0 WHERE id=? AND status='running'",
            (
                status,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                report_path or None,
                run_id,
            ),
        )


# ---------- 载入 / 执行 / 落盘 ----------


def _load_items(slug: str, kind: str, conn: sqlite3.Connection) -> list:
    """项目下的全部检查项 → core 模型。

    ⚠️ ``list_for_project`` 返回**全量（含停用）**：过滤 ``enabled`` 是 core 引擎自己的事
    （`inspection_runner` 会跳过 disabled，但仍把它们放进报告）。这里**不**再过滤一遍，
    否则"停用项显示成从未巡检过"会与桌面端口径不一致。

    DB 路径要逐条解密口令：AAD 必须是 ``(行主键 id, 项目 slug)``——与 ``instances_dao``
    写入时用的完全一致，写错会抛"密钥不匹配"这种极具误导性的错误。
    """
    scope = internal_scope()
    if kind == "http":
        rows = targets_dao.list_for_project(scope, conn, slug)
        return [as_core_target(row) for row in rows]

    rows = instances_dao.list_for_project(scope, conn, slug)
    master_key = secretstore.load_master_key()
    if master_key is None:
        raise RuntimeError(
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），"
            "无法解密数据库实例口令"
        )
    return [
        as_core_instance(
            row,
            secretstore.decrypt_secret(
                row.password_enc, master_key, record_id=row.id, project_id=slug,
            ),
        )
        for row in rows
    ]


def _run_core(kind: str, items: list, should_stop):
    """跑 core 引擎；返回 ``InspectionReport`` 或 ``DbInspectionReport``。

    **模块级函数**：测试用 ``monkeypatch.setattr(executor, "_run_core", ...)`` 注入假引擎，
    从而**绝不**连真实目标（AGENTS.md §2 第 2 条）。
    """
    if kind == "http":
        return engine.run_inspection(items, should_stop=should_stop)
    return db_engine.run_db_inspection(items, should_stop=should_stop)


def _write_report(result, slug: str, project_name: str) -> str:
    """落盘自包含 HTML；返回库里的**相对路径**（数据目录搬家后链接仍有效）。

    文件名与标题都走 `iims.core.report` 的唯一实现（AGENTS.md §5）：
    ``<项目名>_<当地日>.html``，当天重跑**覆盖同一份**（与桌面端一致）。
    """
    abs_path = core_report.write_html_report(
        result, reports_dir=paths.reports_dir() / slug, project_name=project_name,
    )
    return f"reports/{slug}/{abs_path.name}"


def _project_name(slug: str, conn: sqlite3.Connection) -> str:
    """报告标题/文件名用的项目名；查不到就退回 slug（不抛）。"""
    row = conn.execute("SELECT name FROM project WHERE slug=?", (slug,)).fetchone()
    return (row["name"] if row else "") or slug


# ---------- 审计 ----------


def _audit(
    conn: sqlite3.Connection,
    action: str,
    user,
    run_id: int,
    slug: str,
    kind: str,
    ip: str,
) -> None:
    """写一条轮次审计。

    ``user_id`` 取 ``user.id``（UUID，审计行必须有它）；触发者 username 另放 ``detail``
    （审计页在用户被删后要能显示是谁触发的）。``object_type='run'`` 的 ``object_id`` = run_id。
    """
    user_id = getattr(user, "id", "") if user is not None else ""
    username = getattr(user, "username", user) if user is not None else ""
    audit_dao.record(
        conn,
        action=action,
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=slug,
        detail={"kind": kind, "triggered_by": username},
        ip=ip,
    )
```

**同时**（同一提交，`ACTION_LABELS` 守卫要求标签与调用点双向一致）：

```python
# iims_server/dao/audit.py::ACTION_LABELS 末尾追加
    # S3 巡检执行器（`executor.py`）：两动作都带 project_id ⇒ 必须同时有 user_id 与 ip。
    "start_manual_inspection": "启动手动巡检",
    "stop_manual_inspection": "停止手动巡检",
```

```python
# iims_server/web/routes_admin.py::_OBJECT_LABELS
_OBJECT_LABELS = {"user": "用户", "membership": "授权", "run": "巡检轮次"}
```

> `download_report` 的标签与调用点留到 Task 3 一起落地（`test_server_audit_secrets.py` 会检查
> "键表里的动作必须被触发过"，所以标签、调用点、测试流程必须同一步到位）。

- [x] **Step 2.4: 跑测试确认通过** ——
  - `pytest tests/test_server_inspection.py -k executor -v`（全过）
  - `pytest tests/test_server_audit_labels.py -q`（标签双向一致）
  - `pytest tests/test_server_scope.py -q`（`executor.py` 已在 `INTERNAL_ALLOWED`，且只用 `internal_scope`）

- [x] **Step 2.5: 提交**

```bash
git add iims_server/executor.py iims_server/dao/audit.py iims_server/web/routes_admin.py tests/test_server_inspection.py
git commit -m "feat(server): executor 主体（worker 自持连接 + core 引擎复用 + 审计）"
```

### Task 2 实施偏差记录（2026-09-18，已提交 `e24c4f9`）

实施时按 TDD 走，抓到三处本文档原来仍然写错/漏掉的地方，**代码以实际实现为准**：

1. **原计划的 worker 写法会永久死锁（比 §0 F1 更严重）**：本文档 Step 2.3 原文让
   `start_run` 非阻塞抢 `INSPECTION_LOCK`，worker 再 `with INSPECTION_LOCK:` ——
   `threading.Lock` **不可重入**，worker 会永远卡在 `acquire`，行停在 `running`。
   实际实现：**只有 `start_run` 碰这把锁**（一直持有到 worker 收尾时 `release()`），
   worker 完全不碰；"抢执行权 + 登记 `_current_run_id`"放进 `_META_LOCK` 同一临界区，
   否则两个并发请求可能都看到锁是空的、各起一个 worker（破了全局并发 1）。
2. **`_audit` 辅助函数必须让 `action=` 留在调用点当字面量**：`test_server_audit_labels.py`
   用 AST 扫 `audit_dao.record(...)`，`action=action` 会让它**响亮失败**（这条守卫刻意不静默跳过）。
   实际实现只有 `_actor()` / `_audit_fields()` 两个纯函数，`audit_dao.record(...)` 在两处各写一遍。
3. **`server_conn` 夹具的落点必须与执行器一致**：执行器 worker 按**现值**自开
   `paths.db_file()`，而原 `server_conn` 建在 `tmp_path/iims.db` —— **两个不同的库**，
   症状是 worker 报 `no such table: inspection_run`、而库级断言永远看不到它的写入。
   `tests/conftest.py::server_conn` 已改为 `db.connect(paths.db_file())`；
   `tests/test_server_scheduler.py::scheduled_db`（S4）随之改为**从连接本体读库路径**
   （`PRAGMA database_list`）而不是拼 `tmp_path`——它自己的前置断言先红了一次，
   正好证明那条护栏有效（**改夹具落点时必须跟着改它**）。
4. `tests/test_server_inspection.py::_seed_user` 现在返回带 `id` / `username` 的最小 User 替身
   （`_SeededUser`），因为审计断言要 `user_id`；DAO 用例改用 `.username`。

---

## Task 3: 路由 + 模板 + 启动期孤儿清理 —— ✅ 已完成（`92e0715`）

> **续做指引（2026-09-18）**：Task 1（`b58ad69`）与 Task 2（`e24c4f9`）已提交并推送。
> 从本 Task 的 Step 3.1 开始；动手前先读上面的「Task 2 实施偏差记录」——其中第 3 条
> （`server_conn` 落点）直接影响**路由用例该用哪套夹具**：路由用例走
> `server_app` + `server_client` + `two_project_world`（与执行器用例的 `server_conn`
> 是两套库），别把两套混在一起。

**Files:**
- Create: `iims_server/web/routes_inspection.py`
- Create: `iims_server/web/templates/run_detail.html`
- Modify: `iims_server/web/app.py`（`include_router` + lifespan 孤儿清理）
- Modify: `iims_server/web/static/app.css`（进度条两三条）
- Modify: `iims_server/dao/audit.py`（`download_report` 标签）
- Test: `tests/test_server_inspection.py`

- [x] **Step 3.1: 写失败的测试** —— 路由用例走**真 HTTP**（`server_client` + `two_project_world` 那套夹具，即 `server_app` 的库），**不要**用 `server_conn`（Task 2 的执行器用例才用它；两套是不同的临时库）：

```python
# ---------- Task 3：路由（走 server_client / two_project_world 的库） ----------

from tests.conftest import extract_csrf


def _login_as(client, username: str, password: str = "Secret123456") -> None:
    token = extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def test_route_start_http_redirects_to_run_detail(
    server_client, server_conn, server_project, server_admin, monkeypatch
):
    """POST 启动 → 303 /runs/<id>，且库里那一行由执行器插出（空项目也能跑完）。"""
    ...
```

> 完整 7 条（按下列断言写，每条都给出关键行）：
> 1. **启动 303**：登录 admin → `GET /me` 取 csrf → `POST /projects/{alpha}/inspect/http` →
>    `resp.status_code == 303` 且 `resp.headers["location"] == f"/runs/{run_id}"`；
>    随后 `GET /runs/{run_id}` **200** 且页面含「运行中」或「正常」。
> 2. **缺 CSRF → 400**：同一 POST 不带 `csrf_token` → `400`。
> 3. **停止已结束的轮次 → 409**：先让一轮跑完（项目下无检查项 → 空报告），再 POST
>    `/runs/{run_id}/stop` → `409`。
> 4. **进度轮询**：`GET /runs/{run_id}/status.json` → `200` 且 JSON 有 `status/done/total/kind`。
> 5. **报告下载**：轮次 `ok` 后 `GET /runs/{run_id}/report` → `200`、`content-type: text/html`、
>    `content-disposition` 含 `.html`；轮次 `stopped`（`report_path` 空）→ **404**。
> 6. **越权 404**：`two_project_world` 的 bob 打 alpha 的 `POST /inspect/http` → 404；
>    bob 打 alpha 轮次的 `GET /runs/{id}` 与 `GET /runs/{id}/status.json` → 404。
> 7. **不存在 404**：`GET /runs/999999` → 404（与越权字节一致）。

- [x] **Step 3.2: 跑测试确认失败** —— `pytest tests/test_server_inspection.py -k route -v`，期望 404（路由未注册）

- [x] **Step 3.3: 写路由** —— `iims_server/web/routes_inspection.py`（完整文件）：

```python
# iims_server/web/routes_inspection.py
"""巡检轮次路由（S3）：启动 / 停止 / 详情 / 状态轮询 / 报告下载。

RBAC 与项目口径（⚠️ 与 `/projects/{project_id}/...` 那批路由**不同**）：

- ``/runs/{run_id}`` 的路径里**没有** ``project_id``，所以 ``deps.require_project()`` 用不上。
  正确顺序是：先 ``executor.get_run(run_id, scope)``（DAO 行级过滤：越权/不存在 → 404），
  拿到行之后再用 ``row["project_slug"]`` 判项目能力。**先查行、后判能力**在这条路由上安全：
  行本身已经过 scope 过滤，不会泄露"存在但无权"的项目。
- ``get_run`` 抛的 ``PermissionError`` 由 app 的统一处理器转 404，与项目路由字节一致。

CSRF：三个 POST 都走 ``deps.check_csrf``（项目里每条写路由都这么做；漏掉就是 CSRF 洞）。
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse

from .. import executor, paths, rbac
from ..dao import audit as audit_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]


# ---------- 启动 ----------


@router.post("/projects/{project_id}/inspect/http", dependencies=_REQUIRE_RUN)
def start_http_inspection(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启动一轮 HTTP 巡检；返回的 run_id 可能是「已跳过」那一行（详情页会说明）。"""
    deps.check_csrf(request, csrf_token)
    run_id = executor.start_run(
        project_id, "http", user, conn=conn, ip=deps.client_ip(request),
    )
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


@router.post("/projects/{project_id}/inspect/db", dependencies=_REQUIRE_RUN)
def start_db_inspection(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启动一轮数据库巡检。"""
    deps.check_csrf(request, csrf_token)
    run_id = executor.start_run(
        project_id, "db", user, conn=conn, ip=deps.client_ip(request),
    )
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


# ---------- 停止 ----------


@router.post("/runs/{run_id}/stop", dependencies=_REQUIRE_RUN)
def stop_run(
    request: Request,
    run_id: int,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """协同停止；已结束的轮次 → **409**（路由与轮次都存在，只是状态不对）。"""
    deps.check_csrf(request, csrf_token)
    try:
        executor.request_stop(run_id, conn=conn, user=user, ip=deps.client_ip(request))
    except executor.RunNotStoppableError as exc:
        return PlainTextResponse(str(exc), status_code=409)
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


# ---------- 详情 / 轮询 / 报告 ----------


@router.get("/runs/{run_id}", dependencies=_REQUIRE_VIEW)
def run_detail(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """轮次详情页（轮询进度；状态一变就整页刷新以渲染终态）。"""
    row = executor.get_run(run_id, scope, conn=conn)
    roles = getattr(request.state, "roles", None) or {}
    return render(
        request,
        "run_detail.html",
        active="projects",
        run=dict(row),
        can_stop=(
            row["status"] == "running"
            and rbac.can(
                request.state.user,
                rbac.Capability.RUN_INSPECTION,
                project_id=row["project_slug"],
                roles=roles,
            )
        ),
    )


@router.get("/runs/{run_id}/status.json", dependencies=_REQUIRE_VIEW)
def run_status_json(
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> dict:
    """轮询用摘要。

    ⚠️ 路径刻意**不是** ``/runs/{run_id}.json``：``{run_id}`` 段在 Starlette 里是 ``[^/]+``，
    带点号的后缀会与详情路由抢匹配，能否命中取决于注册顺序（靠顺序侥幸）。
    """
    row = executor.get_run(run_id, scope, conn=conn)
    return {
        "status": row["status"],
        "done": row["progress_done"],
        "total": row["progress_total"],
        "kind": row["kind"],
    }


@router.get(
    "/runs/{run_id}/report",
    dependencies=_REQUIRE_VIEW,
    response_class=FileResponse,
)
def download_run_report(
    request: Request,
    run_id: int,
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """下载该轮落盘的 HTML 报告（v1.0 设计 §8.1 的 ``GET /runs/{id}/report``）。

    两条硬要求：

    1. **包含性校验**：``report_path`` 是库里的字符串，解析后必须落在报告根
       （``paths.reports_dir()``）之内。否则一个被篡改的 ``report_path``（``../../etc/passwd``）
       会变成任意文件读取。
    2. **下载要审计**（v1.0 §8.1）。审计只记 run_id 与 kind，**不记路径全文**。
    """
    row = executor.get_run(run_id, scope, conn=conn)
    report_path = row["report_path"]
    if not report_path:
        return PlainTextResponse("该轮次没有报告（已停止或执行失败）", status_code=404)

    root = paths.reports_dir().resolve()
    target = (paths.data_dir() / report_path).resolve()
    # 注意 `not target.is_file()` **必须**放在前面用 `or` 连：目标不是普通文件时
    # （例如指向报告根目录本身）`root in target.parents` 为假，先判存在性才不会漏。
    if not target.is_file() or root not in target.parents:
        # 库里记着路径但盘上没有 / 路径越界：都当「报告不可用」，不泄露路径细节。
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)

    audit_dao.record(
        conn,
        action="download_report",
        user_id=user.id,
        object_type="run",
        object_id=str(run_id),
        project_id=row["project_slug"],
        detail={"kind": row["kind"]},
        ip=deps.client_ip(request),
    )
    return FileResponse(
        target,
        media_type="text/html",
        filename=target.name,
        content_disposition_type="attachment",
    )
```

同时在 `iims_server/dao/audit.py::ACTION_LABELS` 追加：

```python
    "download_report": "下载巡检报告",
```

- [x] **Step 3.4: 注册路由 + lifespan 孤儿清理** —— `iims_server/web/app.py`：

```python
# 顶部 import 区（与其它 routes_* 并列、按字母序）
from .routes_inspection import router as inspection_router
```

```python
# create_app：紧跟在 app.include_router(monitoring_router) 之后
    # 巡检轮次（S3）：/projects/{project_id}/inspect/*、/runs/*。比 projects_router 的
    # `/projects/{project_id}` 多一段、不冲突；放在 monitoring 之后只为保持阅读顺序。
    app.include_router(inspection_router)
```

```python
# lifespan：同一个 `if db.schema_version(conn) == db.SCHEMA_VERSION:` 块内，
#          「对账 try」之后、「scheduler.start try」之前
                # S3：启动期把上次进程死掉留下的 running 轮次改写成 fail（心跳窗口 15 分钟）。
                # 与对账/调度器一样**尽力而为**：失败只记日志，绝不拒绝启动。
                try:
                    from ..dao import inspection_runs as runs_dao

                    for stuck in runs_dao.list_stuck(conn=conn):
                        runs_dao.mark_orphan_fail(stuck["id"], conn=conn)
                except Exception as exc:  # noqa: BLE001 —— 启动期绝不因为清理失败而拒绝服务
                    _logger.exception("巡检轮次孤儿清理已跳过（不影响启动）：%s", exc)
```

> 位置很关键：必须在 schema 门控**之内**（schema 不符时表可能还不存在），且**在
> `scheduler.start(...)` 之前**（先把脏状态清掉，再让后台动起来）。

- [x] **Step 3.5: 模板 + 样式** —— `iims_server/web/templates/run_detail.html`：

```html
{% extends "base.html" %}
{% block title %}巡检轮次 #{{ run.id }} · IIMS 服务器版{% endblock %}
{% block content %}
<h1>巡检轮次 #{{ run.id }}</h1>
<p class="muted">
  项目：<span class="mono">{{ run.project_slug }}</span> ·
  类型：{{ 'HTTP 巡检' if run.kind == 'http' else '数据库巡检' }} ·
  发起人：<span class="mono">{{ run.triggered_by }}</span> ·
  开始：<span class="mono">{{ run.started_at }}</span>
</p>

<section class="card">
  <h2>状态</h2>
  <p>
    {% if run.status == 'running' %}<span class="warn-text">运行中</span>
    {% elif run.status == 'ok' %}<span class="ok-text">正常</span>
    {% elif run.status == 'fail' %}<span class="fail-text">异常</span>
    {% elif run.status == 'stopped' %}<span class="muted">已停止</span>
    {% else %}<span class="muted">已跳过</span>
    {% endif %}
    <span id="progress-text" class="muted">（{{ run.progress_done }} / {{ run.progress_total }}）</span>
  </p>

  <div class="progress">
    <div class="bar" id="progress-bar"
         style="width: {{ (run.progress_done * 100 // run.progress_total) if run.progress_total else 0 }}%"></div>
  </div>

  {% if run.skip_reason %}<p class="muted">跳过原因：{{ run.skip_reason }}</p>{% endif %}
  {% if run.finished_at %}<p class="muted">完成时间：{{ run.finished_at }}</p>{% endif %}
</section>

{% if run.report_path %}
<section class="card">
  <h2>报告</h2>
  <p><a class="btn primary" href="/runs/{{ run.id }}/report">下载本轮报告（HTML）</a></p>
</section>
{% endif %}

{% if can_stop %}
<section class="card">
  <h2>停止</h2>
  <form method="post" action="/runs/{{ run.id }}/stop"
        onsubmit="return confirm('确定停止本轮巡检？停止后不会落盘报告。');">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <button type="submit" class="btn">停止本轮</button>
  </form>
</section>
{% endif %}

{% if run.status == 'running' %}
<script>
// 轮询进度：3s 一次；状态一变就刷新整页（让模板渲染终态与报告链接）。
(function () {
  var url = "/runs/{{ run.id }}/status.json";
  function tick() {
    fetch(url, {credentials: "same-origin"})
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (j.status !== "running") { location.reload(); return; }
        var text = document.getElementById("progress-text");
        if (text) { text.textContent = "（" + j.done + " / " + j.total + "）"; }
        var bar = document.getElementById("progress-bar");
        if (bar) { bar.style.width = (j.total ? Math.floor(j.done * 100 / j.total) : 0) + "%"; }
        setTimeout(tick, 3000);
      })
      .catch(function () { setTimeout(tick, 6000); });
  }
  setTimeout(tick, 3000);
})();
</script>
{% endif %}
{% endblock %}
```

`iims_server/web/static/app.css` 末尾追加：

```css
/* 巡检轮次的进度条（run_detail.html；项目页卡片只用文字进度，不画条） */
.progress { background: #e5e7eb; border-radius: 999px; height: 8px; overflow: hidden; margin: 8px 0; }
.progress .bar { background: var(--brand); height: 100%; transition: width .3s ease; }
.actions .btn { width: auto; }
```

- [x] **Step 3.6: 跑测试确认通过** ——
  - `pytest tests/test_server_inspection.py -q`
  - `pytest tests/test_server_audit_labels.py tests/test_server_scope.py -q`
  - `pytest tests/test_server_web_nested_forms.py -q`（此时 `/runs/{run_id}` 还没进 `PAGES`，只扫既有页面）

- [x] **Step 3.7: 提交**

```bash
git add iims_server/web/routes_inspection.py iims_server/web/templates/run_detail.html \
        iims_server/web/app.py iims_server/web/static/app.css iims_server/dao/audit.py \
        tests/test_server_inspection.py
git commit -m "feat(server): 巡检路由（启动/停止/详情/轮询/报告）+ 启动期孤儿清理"
```

---

## Task 4: 项目详情页加 HTTP/DB 巡检卡片 —— ✅ 已完成（`6aa84a1`）

**Files:**
- Create: `iims_server/web/templates/_run_status_macro.html`
- Modify: `iims_server/web/templates/project_detail.html`
- Modify: `iims_server/web/routes_projects.py::_detail_page`
- Test: `tests/test_server_inspection.py`

- [x] **Step 4.1: 写失败的测试** —— 2 条（走 `server_client` + `two_project_world`）：

```python
def test_project_detail_shows_inspect_buttons_for_project_admin(
    server_client, two_project_world, login
):
    """项目管理员在详情页看到两个「立即巡检」按钮与两个端点。"""
    login("alice", "Secret123456")
    html = server_client.get(f"/projects/{two_project_world['alpha_slug']}").text
    assert "HTTP 巡检" in html and "数据库巡检" in html
    assert html.count("立即巡检") == 2
    assert f"/projects/{two_project_world['alpha_slug']}/inspect/http" in html
    assert f"/projects/{two_project_world['alpha_slug']}/inspect/db" in html


def test_project_detail_hides_inspect_buttons_for_viewer(
    server_client, two_project_world, login, server_user
):
    """只读访客：不渲染按钮，但保留「没有权限」的说明（页面不假装功能不存在）。"""
    ...
```

> `two_project_world` 只造 alice/bob（都是 `project_admin`）。viewer 用例请用 `server_user`
> 夹具的用户 + `memberships_dao.grant(...)` 授 `viewer` 到 alpha 项目（或按夹具真实提供的角色，
> 以能真正登录并授权成功的写法为准；**别改夹具的既有用户**）。

- [x] **Step 4.2: 跑测试确认失败** —— `pytest tests/test_server_inspection.py -k project_detail -v`，期望页面里没有按钮

- [x] **Step 4.3: routes 层塞上下文** —— `iims_server/web/routes_projects.py::_detail_page` 的 `render(...)` 调用里追加：

```python
        # S3 巡检卡片：最近一次**已完成**（ok/fail）的轮次；scope 用**当前用户**的，
        # 不用 internal_scope（页面只该看到自己有权项目的数据）。
        latest_http_run=_latest_run(scope, conn, project.slug, "http"),
        latest_db_run=_latest_run(scope, conn, project.slug, "db"),
        can_run=rbac.can(
            request.state.user,
            rbac.Capability.RUN_INSPECTION,
            project_id=project.slug,
            roles=_roles(request),
        ),
```

模块级助手（放在 `_detail_page` 附近）：

```python
def _latest_run(scope: Scope, conn: sqlite3.Connection, slug: str, kind: str):
    """该项目该类型最近一条已完成轮次；没有（或最近那条是另一类）则 None。"""
    from ..dao import inspection_runs as runs_dao

    row = runs_dao.latest_completed(scope, slug, conn=conn)
    return dict(row) if row is not None and row["kind"] == kind else None
```

> `latest_completed(scope, slug)` 拿的是该项目**任意类型**最近一条；两个卡片各自只认自己的
> kind，所以另一类会被过滤成 None。这够本期需求（设计 §12 明确不做轮次历史），**不**新增 DAO
> 函数（YAGNI）；将来真要"按类型取最近一次"，再给 DAO 加 `kind` 参数并同步守卫测试。

- [x] **Step 4.4: 模板** —— 新建 `iims_server/web/templates/_run_status_macro.html`：

```html
{# 项目详情页的巡检卡片片段：HTTP 与数据库两条完全同构，只有文案/端点/latest 不同。
   刻意用 macro 而不是 `{% include %}` + 外层 `{% set %}`：include 的 set 会漏进调用方作用域，
   两个卡片用同一组变量名时会互相覆盖。 #}
{% macro inspect_card(kind, label, endpoint, latest, can_run) %}
<section class="card">
  <h2>{{ label }}</h2>
  <p class="muted">对项目下全部检查项跑一轮巡检（停用的项跳过，但会出现在报告里）。</p>
  {% if can_run %}
  <form method="post" action="{{ endpoint }}" class="actions"
        onsubmit="return confirm('确定立即启动{{ label }}？');">
    <input type="hidden" name="csrf_token" value="{{ csrf_token }}">
    <button type="submit" class="btn primary">立即巡检</button>
  </form>
  {% else %}
  <p class="muted">你在该项目里的角色没有立即巡检权限。</p>
  {% endif %}

  {% if latest %}
  <p class="muted">
    上次：
    {% if latest.status == 'ok' %}<span class="ok-text">正常</span>
    {% else %}<span class="fail-text">异常</span>{% endif %}
    · {{ latest.started_at }}
    {% if latest.report_path %}
    · <a href="/runs/{{ latest.id }}/report">查看报告</a>
    {% endif %}
  </p>
  {% else %}
  <p class="muted">该项目还没有{{ label }}记录。</p>
  {% endif %}
</section>
{% endmacro %}
```

`iims_server/web/templates/project_detail.html`：在 `{% block content %}` 里**「概览」卡片之后**插入：

```html
{% from "_run_status_macro.html" import inspect_card %}
{{ inspect_card('http', 'HTTP 巡检', '/projects/' ~ project.slug ~ '/inspect/http',
                latest_http_run, can_run) }}
{{ inspect_card('db', '数据库巡检', '/projects/' ~ project.slug ~ '/inspect/db',
                latest_db_run, can_run) }}
```

> 插在「概览」后而不是页尾：巡检是项目页的主操作。两张卡片与既有卡片保持**平级兄弟关系**
> （不嵌套 `<form>`，由 `test_no_page_nests_forms` 的长效扫描守着）。

- [x] **Step 4.5: 跑测试确认通过** ——
  - `pytest tests/test_server_inspection.py -k project_detail -q`
  - `pytest tests/test_server_web_projects.py tests/test_server_web_nested_forms.py -q`（既有页面用例不许红）

- [x] **Step 4.6: 提交**

```bash
git add iims_server/web/routes_projects.py iims_server/web/templates/project_detail.html \
        iims_server/web/templates/_run_status_macro.html tests/test_server_inspection.py
git commit -m "feat(server): 项目页加 HTTP/DB 巡检卡片与最近一次摘要"
```

---

## Task 5: 测试基建与出口守卫 —— ✅ 已完成（`92b4f85`）

**Files:**
- Modify: `tests/test_server_projects_isolation.py`（6 处）
- Modify: `tests/test_server_web_nested_forms.py`（`PAGES` + `_page_url`）
- Modify: `tests/test_server_audit_secrets.py`（`DETAIL_KEYS` + 流程里走一次巡检/下载）
- Modify: `tests/test_server_inspection.py`（RBAC 用例）

- [x] **Step 5.1: `tests/test_server_projects_isolation.py` 六处**

1. import 区把 `routes_inspection` 加进 `from iims_server.web import (...)` 那个元组。
2. `_S2_ROUTERS` 加 `routes_inspection`（名字不改，注释里说明它现在覆盖 S2+S3；若想改成
   `_SCOPED_ROUTERS`，**必须**同时改 `_s2_page_get_routes()` 与 `test_exit_criteria_pages_list_covers_every_s2_get_page`
   的说明，一次改干净）。
3. `_EXPECTED_WRITE_PATHS` 加三条：

```python
        # S3 巡检执行器（routes_inspection.py）：启动 HTTP / 启动 DB / 停止轮次。
        "/projects/{project_id}/inspect/http",
        "/projects/{project_id}/inspect/db",
        "/runs/{run_id}/stop",
```

4. `_fill()` 加模板替换：

```python
        .replace("{run_id}", str(world["run_id"]))
```

5. `_form_for()` 加条目（**不加就直接断言失败**）：

```python
        # S3：越权者提交一个"看起来会成功"的启动表单（csrf 由用例从 /me 取）。
        "/projects/{project_id}/inspect/http": {},
        "/projects/{project_id}/inspect/db": {},
        "/runs/{run_id}/stop": {},
```

6. `_SNAP_TABLES` 加 `"inspection_run"`（否则越权者真插了一行 running，零副作用断言看不见）；
   `two_project_world` 夹具里为 **beta** 项目造一条轮次行，并把 `run_id` 放进返回值：

```python
        # S3：beta 项目的一条轮次行——`/runs/{run_id}/stop` 的越权靶子（必须是**别人的** run）。
        run_id = runs_dao.create(
            slug=beta.slug, kind="http", triggered_by=alice.username, conn=conn,
        )
        ...
        return {..., "run_id": run_id}
```

- [x] **Step 5.2: `tests/test_server_web_nested_forms.py`**

1. `PAGES` 加 `("run_detail", "/runs/{rid}")`（详情页有「停止」表单，必须被嵌套扫描覆盖）。
2. `_page_url()` 里按需造一条轮次行并替换 `{rid}`：

```python
    run_row = conn.execute(
        "SELECT id FROM inspection_run WHERE project_slug=? ORDER BY id LIMIT 1",
        (world["slug"],),
    ).fetchone()
    if run_row is None:
        from iims_server.dao import inspection_runs as runs_dao
        from iims_server.dao.scope import internal_scope

        admin = users_dao.get_by_username(conn, "root")   # 真实函数名以代码为准
        run_id = runs_dao.create(
            slug=world["slug"], kind="http", triggered_by=admin.username, conn=conn,
        )
    else:
        run_id = run_row["id"]
    ...
    return template.format(
        pid=world["slug"], tid=target_id, iid=instance_id, hip=host_ip, rid=run_id,
    )
```

> 需要给该文件加 `users_dao` / `internal_scope` 的 import（若不想加，直接硬编码
> `triggered_by="root"`——`server_admin` 夹具建的用户名就是 `root`，外键能过）。

- [x] **Step 5.3: `tests/test_server_audit_secrets.py`**

1. `DETAIL_KEYS` 加两行：

```python
    # S3 巡检执行器：启动与下载报告。两条都带 project_id ⇒ 必须同时有 user_id 与 ip。
    "start_manual_inspection": {"kind", "triggered_by"},
    "download_report": {"kind"},
```

2. `written` 夹具加 `monkeypatch` 并透传：
   `def written(server_client, server_admin, login, world, tmp_path, monkeypatch):`
   → `_run_every_write(server_client, world, bundle, tmp_path, monkeypatch)`。
3. `_run_every_write()` 里加一段（用假引擎，**不发真请求**）：

```python
    # ---------- S3：启动一轮 HTTP 巡检（假引擎，不连真目标）+ 下载报告 ----------
    # ⚠️ **不要**改 IIMS_DATA_DIR：server_app 已把它设成自己的数据目录，worker 的
    # `paths.db_file()` 会读到同一个值（这正是路径按现值读取的意义）；另设一个目录会让
    # worker 写进另一个库、路由读不到。
    from iims_server import executor, paths

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )
    started = client.post(
        f"/projects/{slug}/inspect/http",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert started.status_code == 303, started.text
    run_id = int(started.headers["location"].rsplit("/", 1)[-1])
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:          # 等 worker 写完终态（进程内线程，几十毫秒）
        conn = db.connect(paths.db_file())
        try:
            status = conn.execute(
                "SELECT status FROM inspection_run WHERE id=?", (run_id,)
            ).fetchone()["status"]
        finally:
            conn.close()
        if status != "running":
            break
        time.sleep(0.05)
    assert status == "ok", status
    assert client.get(f"/runs/{run_id}/report").status_code == 200
```

   还需要在该文件顶部加 `import time` 与 `_empty_report()` 助手（可直接 import
   `tests.test_server_inspection._empty_report`，避免抄第二份）。

- [x] **Step 5.4: `tests/test_server_inspection.py` 补 RBAC / 守卫用例**

```python
def test_rbac_viewer_cannot_start_inspection(server_client, two_project_world, login):
    """viewer 有 VIEW_REPORTS 但无 RUN_INSPECTION → 404（无存在性 oracle）。"""
    ...  # 登录 viewer（按夹具真实用户名/授权方式）后 POST /inspect/http → 404


def test_rbac_viewer_cannot_see_other_projects_run(
    server_client, two_project_world, login
):
    """不可见项目的轮次 → 404（DAO 行级过滤 + 统一处理器）。"""
    ...  # GET /runs/{two_project_world['run_id']} → 404


def test_internal_scope_allowlist_covers_executor_only():
    """S3 的 executor 在哨兵白名单里；路由层**不**该引用哨兵（它走 deps/scope）。"""
    from tests.test_server_scope import INTERNAL_ALLOWED

    assert "iims_server/executor.py" in INTERNAL_ALLOWED
    assert "iims_server/web/routes_inspection.py" not in INTERNAL_ALLOWED
```

- [x] **Step 5.5: 跑全套** ——

```bash
.venv311/bin/python -m pytest tests/test_server_inspection.py -v
.venv311/bin/python -m pytest tests/test_server_projects_isolation.py -q
.venv311/bin/python -m pytest tests/test_server_web_nested_forms.py tests/test_server_web_projects.py -q
.venv311/bin/python -m pytest tests/test_server_audit_secrets.py tests/test_server_audit_labels.py -q
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py
```

期望：全过。**若 `test_every_action_detail_has_the_expected_keys` 报 `download_report` 没被触发**，
说明 Step 5.3 的下载没走通（多半 `report_path` 为空——回查 Task 2 的 F4 修正是否落地）。

- [x] **Step 5.6: 提交**

```bash
git add tests/
git commit -m "test(server): 巡检执行器出口守卫（写路由清单/页面扫描/审计键表/RBAC）"
```

---

## Task 6: 文档同步 —— ✅ 已完成（`ccaae32`）

**Files:**
- Modify: `AGENTS.md` §3
- Modify: `docs/2026-09-14-v1.0-server-web-multi-user-design.md` §3.2
- Modify: `docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`（§5.0 / §5.4 / §5.5 / §8）

- [ ] **Step 6.1: `AGENTS.md` §3** —— 把「`executor.py` / `notify.py` 仍未创建」改成
  「**已建 S3 巡检执行器**（HTTP+DB，`iims_server/executor.py`），复用 `iims/core` 引擎与
  `core.report` 落盘；**worker 自持数据库连接**（sqlite 默认禁止跨线程）；`notify.py` 仍未创建」，
  并加设计链接。
- [ ] **Step 6.2: v1.0 设计 §3.2** —— `executor.py` 一行后加「（已实现 → `docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md`）」
- [ ] **Step 6.3: 设计 spec 回修**（**必做**，否则下一份计划会照错版本再犯一次）：
  - §5.0 连接传递：把 `thread._iims_conn` + ContextVar + `_set_load_conn` 整表换成
    「同步路径 = 形参 conn；异步路径 = worker 自开连接（`sqlite3` 的 `check_same_thread` 默认 True，
    且每请求连接会在响应结束时关闭）」；
  - §5.4 落盘：`report.report_filename()` / `report.write_report()` → `core_report.write_html_report(...)`；
  - §5.5：删掉「新增 `row_to_core_target` / `row_to_core_instance`」段，改成「复用**已存在**的
    `iims_server/models.py::as_core_target` / `as_core_instance`；DB 路径要按 `(row.id, slug)` 解密口令」；
  - §8.1 路由：轮询端点改 `/runs/{id}/status.json`；补 `GET /runs/{id}/report`（含包含性校验 + 下载审计）。
- [ ] **Step 6.4: 提交**

```bash
git add AGENTS.md docs/2026-09-14-v1.0-server-web-multi-user-design.md \
        docs/superpowers/specs/2026-09-18-server-inspection-executor-design.md
git commit -m "docs: 标记 executor 已实现并回修 S3 设计的连接/落盘/路由小节"
```

---

## Task 7: 端到端冒烟（**不连真机、不连真库**） —— ✅ 已完成（`ef0afc3`）

**Files:** 无（手动）

- [x] **Step 7.1: 服务端冒烟不回归** —— `.venv311/bin/python scripts/smoke_server.py`（期望 healthy 200）
- [x] **Step 7.2: 浏览器冒烟（可选但推荐）** —— 起临时数据目录的 dev 服务（**managed background job**），
  登录后打开 `/projects/<slug>`，点「立即巡检」：
  - 跳到 `/runs/<id>`；进度每 3s 刷新；结束后出现「下载本轮报告」；
  - **项目下不放任何检查项**即可全程不发网络请求（空项目 → 空报告，`total=0`）；
  - 测完 `job_kill` 并删掉临时目录。
- [x] **Step 7.3: 收尾核对** —— `git log --oneline -6`、`git status --short`（无残留），
  最后再跑一次 `.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py`

---

## 自检（self-review）

**1. Spec 覆盖**（设计 §13 的 7 步 → 本计划 Task）：

| 设计 §13 | 本计划 | 状态 |
| --- | --- | --- |
| 1. v9 迁移 + DAO + 守卫 | Task 1 | ✅ 已提交（`b58ad69`） |
| 2. `executor.py` 主体 | Task 2 | 待做（含 §0 的 F1–F14 修正） |
| 3. 路由 + 模板 + JSON | Task 3（`.json` → `status.json`；另加报告下载） | 待做 |
| 4. 项目页两张卡片 | Task 4 | 待做 |
| 5. lifespan 清理 | Task 3 Step 3.4（并入路由提交，因为孤儿清理只在表存在后才有意义） | 待做 |
| 6. 审计 / 标签 / 写路由登记 | Task 2 + Task 3 + Task 5 | 待做 |
| 7. 文档同步 | Task 6（+ 回修 spec §5/§8） | 待做 |

**2. 占位扫描**：无 TBD / TODO。Step 3.1 与 Step 5.1–5.3 是**既有测试文件的精确改动点**（给了要写什么与为什么），
不是"自己去想"；Step 5.4 的三条 RBAC 用例以"夹具真实提供的用户名/授权方式为准"收尾，
因为这个夹具的第三个用户角色在 Task 1 的提交里已被改动过，实施时应先 `grep` 一眼再落笔。

**3. 类型/签名一致**：
- `executor.start_run(slug, kind, user, *, conn, ip="")` ← Task 2 定义，Task 3 路由按关键字调用（`ip=` 有默认值）。
- `executor.request_stop(run_id, *, conn, user=None, ip="")` ← Task 3 路由按关键字调用。
- `executor.get_run(run_id, scope, *, conn)` ↔ `runs_dao.get(scope, run_id, *, conn)`（scope 在 executor 层摆到第一位）。
- `_load_items(slug, kind, conn)` / `_run_core(kind, items, should_stop)` ← Task 2 定义与所有测试桩签名一致。
- `_write_report(result, slug, project_name)` ↔ `core_report.write_html_report(report, db_report=None, reports_dir=None, project_name="")`。
- `as_core_target(row)` / `as_core_instance(row, plaintext_password)` ← `iims_server/models.py` 既有函数，Task 2 只调用不重写。

**已知取舍**（设计 §6.3 / §12 已记录）：`INSPECTION_LOCK` 只在进程内（多副本不挡）；
调度器本期不自动触发 HTTP/DB 巡检；不做检查项勾选子集；不做轮次历史列表/翻页；
不做飞书通知（`notify.py` 未建）；报告**按天覆盖**（同日重跑覆盖同一份文件，与桌面端口径一致，
`/runs/{id}/report` 读到的是"当天最后一份"）。

---

## Task 8（新增）：端到端冒烟抓到的两个真 bug —— ✅ 已修（`ef0afc3`）

`scripts/smoke_server.py` 扩到覆盖 S3 链路（启动 → 轮询 → 详情 → 报告下载 → 卡片摘要 →
不存在的轮次 404），真 uvicorn + 真 HTTP。它抓到两个**单元测试看不见**的问题：

1. **进度从未写库**：`_run_core` 没把 `on_progress` 传给引擎（只传了 `should_stop`），
   于是 `progress_total` 永远是 0 —— 浏览器上的进度条会是死的。单测没抓到是因为它们都
   monkeypatch 掉了 `_run_core`；冒烟用真引擎（`total` 应当反映检查项数）当场红。
   **修法**：新增 `executor._Progress` 汇总器——引擎回调**可能在 ThreadPoolExecutor 的
   工作线程里**触发，而 sqlite 连接禁止跨线程，所以回调只写内存（带锁），真正的
   `UPDATE inspection_run` 只在 worker 线程发生（开始时写 `0 / N`、收尾 `finish()` 推到最后）。
2. **冒烟断言本身错了一次**（不是代码 bug）：本冒烟项目里那个检查项的 URL 是内网地址、
   连不上，正确的终态就是 `fail`；最初断言 `status == 'ok' and total == 0` 把
   "连不上"误判成失败。现在钉的是"跑完 + 给出结论（ok/fail）+ total 非零"。

**给后来者的教训**：单元测试全部注入假引擎 ⇒ 真引擎的接线（`on_progress` / `concurrency` /
参数名）没有任何用例覆盖。这类"接线"必须由冒烟或一条"用真引擎但没检查项"的用例兜住。

---

## Task 9（新增）：用户实测的两个报告 bug —— ✅ 已修

1. **数据库巡检"一律异常"**：`_write_report` 把 `DbInspectionReport` 当 HTTP 报告传给
   `core.report.write_html_report(result)` 的**第一个位置参数**，渲染时读 `check.target.name`
   ⇒ `AttributeError: 'DbCheck' object has no attribute 'target'`，报告写不出来、worker 兜底成
   `fail`。**只注入假引擎的用例全都看不到**（假引擎返回空 `InspectionReport`，渲染得出来）。
   修法：照桌面端形状传 `write_html_report(空 HTTP 报告, db_report, …)`；数据库分区由
   `db_report` 的有无决定（`render_html` 一进来就算 `report.total()`，占位报告不能传 `None`）。
   验证：起了一台**临时 MySQL 8.4**（`/tmp` 数据目录、127.0.0.1:13306，验完即停即删），
   真跑一轮 DB 巡检 → `status='ok'`、报告含「数据库巡检」分区与实例行。

2. **同一天 HTTP / DB 报告互相覆盖**：报告文件名只含项目名 + 日期，先跑 DB 再跑 HTTP 时，
   `/runs/<db_run>/report` 打开的是 HTTP 那份。修法：文件名加类型标记且放在**日期之前**
   （`<项目名>_db_<日期>.html`，保住 `report_date_of()` 的历史列表识别）。踩坑细节：
   别拿 `report_filename()` 的结果按 `len(date)` 去切，那个日期段带着 `.html`。

回归用例（都在 `tests/test_server_inspection.py`）：`test_write_report_renders_db_checks_section`
（真 `DbInspectionReport` 走真渲染）、`test_db_run_report_download_contains_db_section`、
`test_http_and_db_reports_do_not_overwrite_each_other`。两条坑一并记进 `docs/dev/pitfalls.md` §7.3。

---

## Task 10（新增）：项目页「主机巡检」卡片（一键采集全部已启用主机）—— ✅ 已完成

用户要求：项目主页「数据库巡检」下面再加一张「主机巡检」。三个形态问题当面确认后：
**一键采集全部已启用主机** / 摘要 = **上次采集时间 + 成功·未能采全台数** / 权限 = **与既有采集一致（`EDIT_PROJECT`）**。

- 新路由 `POST /projects/{id}/monitoring/collect-all`（`routes_monitoring.py`）：`check_csrf` →
  取 `list_assets(only_enabled=True)` → 共用 `COLLECTION_LOCK` **阻塞**采集 → 审计
  （`collect_host_metrics`，只记计数）→ **303 回采集页**看逐台明细
  （`?ok=N&short=M`；凭据不可用 → `?error=<中文原因>`，采集页已有 `alert error/message` 块）。
  **不做**后台线程/进度轮询：主机采集本身同步且有总时间预算，多一层轮次状态只是多一份要维护的失败态。
- 卡片（`_run_status_macro.html::host_card`，`csrf_token` **显式传参**——宏看不到调用方上下文）：
  主按钮「立即巡检」+ 次入口「采集详情」（去 `/monitoring/collect` 挑单台）；无权限时给出说明。
- 摘要口径（`routes_projects._host_collect_summary`，**一条 SQL**，不按台数线性放大查询）：
  只统计**已启用**主机；**成功** = 最近一次采集写下了全部 `TOTAL_METRICS`（13）个指标；
  其余算"未能采全"；从没采过的单列一台数。**这是数据决定的边界**：`host_metrics` 只存成功的
  指标（失败不落库），所以页面**给不出**"哪台失败了"——逐台原因去采集页看。
- 测试基建：写路由清单 +`/monitoring/collect-all`、`_form_for` 加空表单；项目页"按钮数"断言
  2 → 3；冒烟加 4 项（卡片存在、页面 token 非空、303 带计数、采集页显示完成/原因），
  采集器换成假实现（**绝不真连 SSH**）。

---

## Task 11（新增）：每轮结果落库 + 报告从 DB 重建 —— ✅ 已完成

用户要求"继续实现未实现的内容"，按 v1.0 §8.1 的原始要求补上这块。

**问题**：报告文件按 `<项目名>_<日期>.html` 落盘（每天覆盖，与桌面端一致），同一天跑两轮时
第一轮的 `report_path` 指向的正是被覆盖后的内容 —— 设计文档原文就点名了这个事故：
"通知说异常 2 项、点开却是正常"。`GET /runs/{id}/report` 的要求是**从 DB 重建**，此前没做。

- **v10 迁移 + `item_result` 表**（`iims_server/dao/item_results.py`）：一行 = 该轮一个检查项
  （HTTP 检查项 / 数据库实例），`detail_json` 放类型特有字段；`kind='hosts'` 的单行是**快照**
  （该轮的主机指标摘 + 采集失败原因），避免再开一张只有一个用途的表。`verdict` 冗余成列，
  便于将来做轮次历史 / 连续失败升级。
- **执行器**：`store_run_results()` 把逐项结果 + 主机快照与**终态同一事务**写入；
  `read_run_report()` 从行重建 `InspectionReport` / `DbInspectionReport` 并渲染，
  文件名带 `_run<id>`；老轮次（无结果行）由路由回落到磁盘文件。
- **端点**：`/runs/{id}/report` 优先重建（RFC 5987 中文文件名），老轮次回落文件，都要审计。
- **顺带修**：主机采集/报告渲染/终态三者的**时序**——`finished_at` 现在忠实反映引擎记的时刻，
  这样重建与落盘逐字一致（`test_rebuild_is_byte_identical_to_the_written_file` 钉住）。
- **测试**：`tests/test_server_report_merge.py` +5 条（同日两轮各自正确、DB 逐项重建、
  逐字一致、老轮次回落、端点）；冒烟 +2 项（同日第二轮 → 两份报告的 disposition 各带自己的
  `_run<id>`）。全套 1715 passed、冒烟 59/59。

---

## Task 12（新增）：自动巡检调度（每天到点跑一键巡检）—— ✅ 已完成

v1.0 S4 的后半段。宿主机定时采集（S4 第一篇）已有，这里补"到点自动跑**一键巡检**"。

- `scheduler.runs_due()`：与定时采集**共用** `schedule_enabled` / `schedule_time`，
  但 last-run **各记各的**（v11 的 `inspect_last_run_at` / `inspect_last_error`）。
  复用纯函数 `due_projects(rows, now, last_run_field=...)`（每天一次、10 分钟宽限、不补跑）。
- 巡检走 `executor.start_run`，因此自动获得并发 1 / 进度 / 停止 / 逐项结果落库 / 报告重建。
  执行器正忙 → 这一轮**跳过并记原因**（不排队）；单项目失败不影响其它项目；
  `_tick` 里采集与巡检各自吞异常。
- **定时轮次没有操作者**：`inspection_run.triggered_by` 改**可空**（v11 表重建，历史数据不丢），
  审计 `user_id` / `ip` 留空 + `detail.scheduled=True`。这是"带 project_id 的审计行必须凑齐
  user_id + ip"的**唯一例外**，守卫按 detail 标记放行（且该分支由测试流程显式覆盖）。
  **不种假用户**：第一版种了个 `scheduler` 用户，`test_server_cli.py::test_init_rejects_bad_username`
  当场红——`init` 会以为库里已有用户而跳过首个超管创建。
- 监控页「定时采集」卡片改名「定时任务」，写明"到点各跑一次：一键巡检 + 主机采集"，
  并显示上次定时巡检与跳过/失败原因。
- 测试：`tests/test_server_report_merge.py` +6（v11 可空且无假用户、到点起一轮、忙则跳过记原因、
  同日不重复、未启用不跑、单项目隔离）；迁移期望 10→11。全套 1721 passed、冒烟 59/59。

---

## Task 13（新增）：一键巡检真的跑齐三项 + 三张卡片共用同一轮 —— ✅ 已完成

用户澄清："调度是，执行一键巡检，同时执行 http 巡检、数据库巡检和主机巡检"。核对后发现**两处不符**：

1. **执行器只跑了一个引擎**：`_worker` 按 `kind` 加载并只跑对应那一个（`inspect/http` ⇒ 只跑
   HTTP 检查项，**数据库实例压根没跑**）。实测证据：一轮跑完 `item_result` 里只有 `http` 与
   `hosts` 两行。修法：`_run_core` 一次调用跑**两个引擎**（`items` = HTTP、`db_items` = 数据库实例，
  关键字传参避免污染只接 4 个位置参数的假引擎），返回 `RunResults`（`http` / `db` +
  合计 `fail_count` + `run_report()` 给报告用占位）；进度总数改成两部分之和；
  逐项结果两部分都落库；重建时两部分都取（主视图由 `run.kind` 定）。主机部分不变。
2. **三张卡片各查各的轮次**：`_latest_run(..., kind)` 按 kind 过滤 ⇒ 一键巡检（kind=http）
   跑完后**数据库卡片不更新**、主机卡片还在看"上一次采集"。修法：新增
   `routes_projects._run_cards_context()`，三张卡片共用**同一轮** +
   `run_parts`（那一轮各部分各多少项，从 `item_result` 数出来）+ `host_summary` 改由
   `host_run_summary(run_id)` 从该轮主机快照还原（⚠️ 页面渲染**只读**，绝不触发 SSH）。
   卡片措辞统一为「上次巡检：」，并在该轮没有某部分时如实标注。

顺带修：`download_report` 审计的 `detail` 键集原来随分支变化（重建路径多一个 `rebuilt`），
现在两条路径都恒含 `{"kind", "rebuilt"}`，且测试流程**两条都走**。

测试：`tests/test_server_report_merge.py` +4（三卡同一轮、数据库卡片报数据库部分的结论、
一轮跑齐三项、数据库失败 ⇒ 整轮 fail）；既有用例的假引擎全部改成返回 `RunResults` 契约。
全套 1725 passed、冒烟 59/59。

## Task 14（新增）：定时调度也要"跑齐三项 + 多项目都跑" —— ✅ 已完成

用户澄清："定时调度也同时调度 HTTP / 数据库 / 主机 3 个定时巡检"。核对结论：

- **三项已经跑齐**：`runs_due` 走的就是 `start_run`（Task 13 之后一次运行跑两个引擎 + 主机），
  新增用例 `test_scheduled_run_covers_http_db_and_host` 用**真** `start_run` 钉住
  `item_result` 里同时有 `http` / `db` / `hosts` 三种行、且 `triggered_by` 为 NULL。
- **但多项目有个真 bug**：`busy()` 写在**每个项目之前**，而第一轮起跑后执行器的锁就归它了
  ⇒ 同一 tick 里后面的到期项目全被判"忙"跳过（每个项目每天只有一次机会，当天白丢）。
  修法：`busy_at_tick` 在循环外只算一次；tick 内逐个起，由执行器的非阻塞锁串行化
  （抢不到的那一轮由 `start_run` 记成 `skipped` 并写明原因）。
  守卫：`test_scheduler_starts_all_due_projects_in_one_tick`（用**有状态**的 `is_busy`
  模拟真锁：起第一轮后变忙 —— 这才是能抓住该 bug 的形状）+
  `test_scheduler_skips_all_due_projects_when_executor_is_already_busy`
  （开跑前就忙 ⇒ 全部跳过、各记原因，且**不写** `inspect_last_run_at`，当天还会重试）。

全套 1728 passed、冒烟 59/59。

---

## Task 15（新增）：飞书通知 `notify.py` —— ✅ 已完成

v1.0 S4 的最后一块。设计 §8.2 的口径全部落地：

- **只报忧**：只推 `status='fail'`；正常轮次每天一条会把群刷爆，停止/跳过（用户主动、重入）
  也不是"巡检发现问题"。
- **只推最新那一轮**：同一串失败里更早的已被取代（`_is_latest_completed`），避免刷屏；
  顺带让"服务停了一天、恢复后补推"只推一条。
- **连续失败升级**：`_consecutive_failures` 从该轮往前数连续 `fail`（按 `id` 倒序，
  同一秒内顺序才确定），达到 `ESCALATE_AFTER=3` 时文案前缀加"⚠️ 连续 N 次巡检异常"。
- **秘密边界**：webhook 是项目级密文（AAD 绑 slug），解密后只在内存用一次，
  绝不进日志/审计/页面；解不开时给中文原因且**不带密文**。
- **失败方向**：发送失败（网络/机器人报错）绝不拖垮巡检——`NotifyOutcome` 如实带回原因。
- **接线**：执行器在**终态提交之后**调用（正常路径写完成绩再推；兜底失败路径也推）。
- **可验证性**：新增「发送测试通知」（`POST /projects/{id}/webhook/test`，`EDIT_PROJECT`）——
  通知只在异常时才发，配错的 webhook（地址过期、机器人被移出群）平时看不出来。
- `notify.py` 用 `internal_scope()`（后台路径），已加入 `tests/test_server_scope.py` 的白名单。

**顺带修**：`inspection_runs.latest_completed` 原来只按 `started_at DESC` 排序——该列只到秒，
同一秒内的多轮会**任意**返回一条（实测三轮失败里返回了第 1 轮），于是"最新一轮"判断与
连续失败计数全错。加 `id DESC` 破并列。

测试 +13（`tests/test_server_notify.py`：只报忧/只推最新/连续升级/计数重置/发送失败收敛/
密文坏掉不泄露/执行器接线/测试通知端点四条）；全套 1739 passed、冒烟 59/59。

---

## Task 16（新增）：历史报告只读页 —— ✅ 已完成

v1.0 **S5 的最后一项**（至此 S1–S5 全部落地）。桌面端迁移过来的历史报告是按
`reports/<slug>/` 整目录拷的（v1.0 §10），此前服务端**没有任何入口能看到它们**。

- `GET /projects/{id}/reports`（`VIEW_REPORTS`）：列该目录下**认得出日期**的 `.html`
  ——`report_date_of()` 认 `<项目名>_<日期>.html`（新）与 `<日期>.html`（旧/桌面端），
  每轮重建的 `..._run<id>.html` 与随手丢进去的其它文件都不列（前者挂在轮次详情页上）。
  空态是 200 + 中文说明，不是 404。
- `GET /projects/{id}/reports/{filename}`：按文件名下载/预览。文件名**用户可控** ⇒
  一律走 `_contained_report_file()`（把原来的行内包含性校验抽成**唯一实现**，
  两处下载共用），越界/不存在/非普通文件都 404；中文名按 RFC 5987 编码。
- 项目页「概览」加入口链接。
- 测试基建：`_PAGE_TEMPLATES` +2（列表 + 下载）、`PAGES` +1（列表）；
  下载那条登记进 `_PAGES_EXCEPTIONS` 并写明理由——它**不是页面**（`render` 只在 404 分支），
  路径穿越防护由 `test_historical_report_download_refuses_escaping_paths` 覆盖。
- 冒烟 +3：列表页 200 且列出归档、按文件名下载 200、路径穿越 404。

**两个"弱用例"的教训**（当场修掉）：`_requires_view_reports` 与 `_refuses_escaping_paths`
最初用"看不见该项目的用户"打，路由**没实现**时也是 404 ⇒ 假绿。改成 viewer（看得见、
有 `VIEW_REPORTS`）先断言 200，再用越权者断言 404。

全套 1746 passed、冒烟 62/62。
