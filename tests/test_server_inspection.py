# tests/test_server_inspection.py
"""S3 巡检执行器测试矩阵（设计 §10）。

Task 1 只覆盖 DAO（不依赖执行器）。后续 Task 2/3/4/5 追加执行器 / 路由 / 页面测试。

约定：
- 用 conftest 真实提供的 fixture：``server_conn`` / ``server_project``；
- ``internal_scope`` / ``all_scope`` 直接 import；
- 不连真实数据库（设计 §1 + AGENTS.md §2 第 2 条）。
- ``triggered_by`` 必须用真实存在的 username；本测试模块**自己造一个 user**
  （``server_admin`` 写的是 ``server_app`` 的库，与 ``server_conn`` 不是同一库）。
"""
from __future__ import annotations


class _SeededUser:
    """``server_conn`` 库里的用户：只带执行器/审计真正读的两个字段。

    刻意用最小替身而不是 ``iims_server.models.User``：本模块是 DAO/执行器层用例，不该为了
    造一个用户把密码哈希字段全填一遍。真实路由传进来的当然是完整 ``User``。
    """

    def __init__(self, user_id: str, username: str):
        self.id = user_id
        self.username = username


def _seed_user(server_conn, username: str = "tester") -> _SeededUser:
    """在 ``server_conn`` 库里直接造一个 user，绕开密码哈希（对 FK 约束够用）。

    user 表实际列：``id / username / display_name / password_json / must_change_password
    / is_superadmin / enabled / failed_attempts / locked_until / last_login_at / created_at``。
    ``user.username`` 有 UNIQUE 约束，重跑幂等。
    """
    user_id = f"u-{username}"
    server_conn.execute(
        "INSERT OR IGNORE INTO user(id, username, display_name, password_json, "
        "must_change_password, is_superadmin, enabled, created_at) "
        "VALUES (?, ?, ?, '{}', 0, 0, 1, "
        "strftime('%Y-%m-%dT%H:%M:%S','now'))",
        (user_id, username, username),
    )
    server_conn.commit()
    return _SeededUser(user_id, username)


def test_inspection_runs_create_marks_running(server_conn, server_project):
    """INSERT 后行 status='running'、进度 0、report_path NULL。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    run_id = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["status"] == "running"
    assert row["progress_done"] == 0
    assert row["progress_total"] == 0
    assert row["report_path"] is None
    assert row["finished_at"] is None
    assert row["skip_reason"] is None
    assert row["stop_requested"] == 0


def test_inspection_runs_mark_skipped_writes_reason(server_conn, server_project):
    """UPDATE 同行为 skipped + skip_reason + finished_at。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    run_id = runs_dao.create(
        slug=server_project.slug, kind="db",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    runs_dao.mark_skipped(
        run_id, "上一轮 http 巡检还在跑 run_id=42",
        conn=server_conn,
    )
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["status"] == "skipped"
    assert row["finished_at"] is not None
    assert "run_id=42" in row["skip_reason"]


def test_inspection_runs_update_progress_writes_done_total(
    server_conn, server_project,
):
    """进度更新不动 finished_at。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    run_id = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    runs_dao.update_progress(run_id, 12, 46, conn=server_conn)
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert row["progress_done"] == 12
    assert row["progress_total"] == 46
    assert row["finished_at"] is None


def test_inspection_runs_latest_completed_returns_none_for_fresh_project(
    server_conn, server_project,
):
    """新项目没有已完成轮次 → None。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope

    row = runs_dao.latest_completed(
        all_scope(), server_project.slug, conn=server_conn,
    )
    assert row is None


def test_inspection_runs_latest_completed_filters_out_running_and_skipped(
    server_conn, server_project,
):
    """只返回 status IN ('ok','fail') 的最新一条；running/skipped/stopped 不算。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope

    rid_running = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    rid_skipped = runs_dao.create(
        slug=server_project.slug, kind="db",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    runs_dao.mark_skipped(rid_skipped, "跳", conn=server_conn)

    rid_ok = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    # 直接 UPDATE 到 ok（不走执行器，本测试只覆盖 DAO）
    server_conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=strftime('%Y-%m-%dT%H:%M:%S','now'), "
        "report_path='reports/x/y.html' WHERE id=?",
        (rid_ok,),
    )

    latest = runs_dao.latest_completed(
        all_scope(), server_project.slug, conn=server_conn,
    )
    assert latest is not None
    assert latest["id"] == rid_ok
    assert latest["status"] == "ok"


def test_inspection_runs_get_raises_permission_for_other_project(
    server_conn, server_project,
):
    """get：用户的 scope 不含该项目 → PermissionError（路由转 404）。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import for_projects, internal_scope

    rid = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    # 超管拿得到
    assert runs_dao.get(internal_scope(), rid, conn=server_conn)["id"] == rid
    # outsider 看不到
    outsider = for_projects(["some-other-slug"])
    try:
        runs_dao.get(outsider, rid, conn=server_conn)
    except PermissionError:
        pass
    else:
        raise AssertionError("outsider 应该被 PermissionError 挡")


def test_inspection_runs_get_raises_permission_for_missing_id(server_conn):
    """get：行不存在 → PermissionError（与 TargetNotFoundError 同款，无存在性 oracle）。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    try:
        runs_dao.get(internal_scope(), 999_999, conn=server_conn)
    except PermissionError:
        pass
    else:
        raise AssertionError("不存在的 run_id 应该被 PermissionError 挡")


def test_inspection_runs_stuck_listing_and_mark_orphan(
    server_conn, server_project,
):
    """list_stuck 找 15 分钟前的 running 行；mark_orphan_fail 改写成 fail。"""
    from datetime import datetime, timedelta

    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    rid = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    # 把 started_at 改成 20 分钟前
    old = (datetime.now() - timedelta(minutes=20)).astimezone().isoformat(timespec="seconds")
    server_conn.execute(
        "UPDATE inspection_run SET started_at=? WHERE id=?", (old, rid),
    )
    stuck = runs_dao.list_stuck(conn=server_conn)
    assert any(r["id"] == rid for r in stuck), "20 分钟前的 running 行应在孤儿列表中"

    runs_dao.mark_orphan_fail(rid, conn=server_conn)
    row = runs_dao.get(internal_scope(), rid, conn=server_conn)
    assert row["status"] == "fail"
    assert row["report_path"] is None
    assert row["finished_at"] is not None


# ==================== Task 2：执行器 ====================
#
# 约定（与 Task 1 的 DAO 用例同款）：
# - ``server_conn`` 是**本模块自己的**临时库，``server_app`` 那套夹具是另一个库；
#   所以触发者用本模块的 ``_seed_user(server_conn)``（不是 ``server_admin``），
#   否则 ``triggered_by`` 的外键会直接把 INSERT 拒掉。
# - **绝不**发真实网络/数据库请求：core 引擎与检查项装载都被 monkeypatch 换成假实现。

import threading
import time

from iims_server import executor, paths
from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao.scope import all_scope, internal_scope


class _FakeTarget:
    """``core.Target`` 的最小替身：HTTP 引擎只读这些字段。"""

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

    tester = _seed_user(server_conn)
    username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _ok_report(items)
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert row["finished_at"] is not None
    # 假引擎不回调进度（真引擎的 on_progress 才写进度），所以进度保持 0
    assert row["progress_done"] == 0
    assert row["report_path"].startswith(f"reports/{server_project.slug}/")
    files = list((paths.reports_dir() / server_project.slug).glob("*.html"))
    assert len(files) == 1
    assert "<html" in files[0].read_text(encoding="utf-8").lower()


def test_executor_run_with_no_items_still_writes_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """没有 enabled 项：仍落一份 total=0 的报告，report_path **不是**空串。

    空项目下"ok + 空路径"是无证据的成功：用户点完「立即巡检」既拿不到报告也看不到原因。
    """
    import pathlib

    tester = _seed_user(server_conn)
    username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert row["progress_total"] == 0
    assert row["report_path"], "空轮次也要有报告路径（详情页要能点击）"
    assert (paths.data_dir() / row["report_path"]).is_file()


def test_executor_second_run_is_skipped_with_first_run_id(
    server_conn, server_project, tmp_path, monkeypatch
):
    """全局并发 1：第一轮还在跑时点第二次 → 第二轮 skipped，skip_reason 含第一轮 id。"""
    tester = _seed_user(server_conn)
    username = tester.username
    started, release = threading.Event(), threading.Event()

    def blocking_load(slug, kind, conn):
        started.set()
        release.wait(timeout=3)
        return []

    monkeypatch.setattr(executor, "_load_items", blocking_load)
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )

    first = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    assert started.wait(timeout=3), "worker 没进 _load_items"
    second = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    second_row = runs_dao.get(internal_scope(), second, conn=server_conn)
    assert second_row["status"] == "skipped"
    assert str(first) in second_row["skip_reason"]
    release.set()
    assert _wait_status(first, server_conn)["status"] == "ok"


def test_executor_db_run_passes_plaintext_password(
    server_conn, server_project, tmp_path, monkeypatch
):
    """DB：`_load_items('db')` 交给引擎的实例必须带**明文**口令（由 secretstore 解出）。

    服务端读模型只存 ``password_enc``；AAD 是 ``(行主键 id, 项目 slug)``，写错就解不开。
    """
    import pathlib

    from iims.core import secrets as core_secrets

    from iims_server.dao import instances as instances_dao

    key = core_secrets.generate_key()
    key_path = paths.secret_key_file()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(key_path, key)
    tester = _seed_user(server_conn)
    username = tester.username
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
    run_id = executor.start_run(server_project.slug, "db", tester, conn=server_conn)
    assert _wait_status(run_id, server_conn)["status"] == "ok"
    assert seen["items"][0].password == "SecretPw1"


def test_executor_stop_marks_stopped_and_keeps_no_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """中途停止：status='stopped' + report_path 为空 + 报告目录里没有该轮的文件。

    停止 = 用户主动放弃，落一份"跑了一半"的报告会误导人（设计 D20）。
    """
    import pathlib

    tester = _seed_user(server_conn)
    username = tester.username
    entered, release = threading.Event(), threading.Event()
    seen_stop = {}

    def stop_aware_run_core(kind, items, should_stop):
        entered.set()
        release.wait(timeout=3)
        seen_stop["value"] = should_stop()
        return _empty_report()

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", stop_aware_run_core)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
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

    tester = _seed_user(server_conn)
    username = tester.username
    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=_FakeTarget(), verdict="fail", messages=["连不上"])],
    )
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", lambda kind, items, should_stop: report)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    assert row["report_path"], "跑完了就该落盘，哪怕是异常报告"


def test_executor_engine_crash_marks_fail_without_leaking(
    server_conn, server_project, tmp_path, monkeypatch
):
    """引擎抛异常 → worker 兜底写 status='fail'，异常不外泄、线程不挂。"""
    tester = _seed_user(server_conn)
    username = tester.username

    def boom(kind, items, should_stop):
        raise RuntimeError("假装引擎炸了")

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", boom)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    assert row["finished_at"] is not None


def test_executor_audits_start_with_project_user_and_ip(
    server_conn, server_project, tmp_path, monkeypatch
):
    """审计：start_manual_inspection 带 user_id / project_id / ip，detail 记 kind 与触发者。

    带 ``project_id`` 的审计行必须同时有 ``user_id`` 与 ``ip``
    （``test_server_audit_secrets.py::test_project_scoped_audit_rows_carry_project_user_and_ip``）。
    """
    import json

    tester = _seed_user(server_conn)
    username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )

    run_id = executor.start_run(
        server_project.slug, "http", tester, conn=server_conn, ip="127.0.0.1",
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
    tester = _seed_user(server_conn)
    username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop: _empty_report()
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    _wait_status(run_id, server_conn)
    try:
        executor.request_stop(run_id, conn=server_conn)
    except executor.RunNotStoppableError:
        pass
    else:
        raise AssertionError("已结束的轮次不该允许停止")
