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


def _seed_user(server_conn, username: str = "tester") -> str:
    """在 ``server_conn`` 库里直接造一个 user，绕开密码哈希（与 FK 约束同款够用）。

    user 表实际列：``id / username / display_name / password_json / must_change_password
    / is_superadmin / enabled / failed_attempts / locked_until / last_login_at / created_at``。
    返回 username；``user.username`` 有 UNIQUE 约束，重跑幂等。
    """
    server_conn.execute(
        "INSERT OR IGNORE INTO user(id, username, display_name, password_json, "
        "must_change_password, is_superadmin, enabled, created_at) "
        "VALUES (?, ?, ?, '{}', 0, 0, 1, "
        "strftime('%Y-%m-%dT%H:%M:%S','now'))",
        (f"u-{username}", username, username),
    )
    server_conn.commit()
    return username


def test_inspection_runs_create_marks_running(server_conn, server_project):
    """INSERT 后行 status='running'、进度 0、report_path NULL。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import internal_scope

    run_id = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
        triggered_by=_seed_user(server_conn), conn=server_conn,
    )
    rid_skipped = runs_dao.create(
        slug=server_project.slug, kind="db",
        triggered_by=_seed_user(server_conn), conn=server_conn,
    )
    runs_dao.mark_skipped(rid_skipped, "跳", conn=server_conn)

    rid_ok = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
        triggered_by=_seed_user(server_conn), conn=server_conn,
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
