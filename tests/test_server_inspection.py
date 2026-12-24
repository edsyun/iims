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

from urllib.parse import quote

import pytest

from iims_server.core import auth as core_auth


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

    _rid_running = runs_dao.create(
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


def test_inspection_runs_recent_completed_returns_history_summary(
    server_conn, server_project,
):
    """recent_completed_runs: 返回最近 N 次完成的轮次统计摘要（按 started_at DESC）。"""
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope

    # 造 2 条 ok/fail 状态（用 SQL 直接覆盖 status）
    run1 = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    server_conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=? WHERE id=?",
        ("2026-09-28 10:00:00", run1),
    )
    run2 = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    server_conn.execute(
        "UPDATE inspection_run SET status='fail', finished_at=? WHERE id=?",
        ("2026-09-29 10:00:00", run2),
    )
    server_conn.commit()

    history = runs_dao.recent_completed_runs(
        all_scope(), server_project.slug, limit=10, conn=server_conn,
    )
    assert len(history) == 2
    # 倒序：run2 在前
    assert history[0]["status"] == "fail"
    assert history[1]["status"] == "ok"
    # 检查每个 entry 的板块统计字段都存在
    for entry in history:
        assert "http_ok" in entry
        assert "http_fail" in entry
        assert "db_ok" in entry
        assert "host_fail" in entry
    # 这两行是**旧数据回退**（一条 item_result 都没写）：粗粒度映射仍要成立，
    # 且 `*_total` 记 1——否则老轮次会变成"0 个目标、0 个失败"的假话。
    assert history[0]["http_fail"] == 1 and history[0]["http_ok"] == 0
    assert history[0]["http_total"] == 1
    assert history[1]["http_ok"] == 1 and history[1]["http_fail"] == 0
    assert history[1]["db_total"] == 1 and history[1]["host_total"] == 1


def _result_row(kind, ordinal, name, verdict, *, detail=None):
    """造一行 `item_result`（形状与执行器 `_result_row` 落库的一致）。"""
    return {
        "kind": kind, "ordinal": ordinal, "name": name, "system": "",
        "verdict": verdict, "elapsed_ms": 1.0, "detail": detail or {},
    }


def test_recent_completed_runs_counts_real_item_results(server_conn, server_project):
    """**回归**：板块计数取自 `item_result` 的真实裁决，不是 `status` 的粗粒度占位。

    旧实现只看 ``inspection_run.status``，于是"2 ok + 1 fail + 1 证书预警"被压成
    ``http_ok=1/http_fail=0/http_warn=0``，``*_total`` 更是压根没有——趋势区的
    「新增/减少 N 个目标」只能拿 ``ok+fail+warn`` 求和，必错（warn 与 ok 重叠）。
    """
    from iims_server.dao import item_results as results_dao
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope

    run_id = _seed_completed_run(server_conn, server_project.slug, status="ok")
    results_dao.replace_for_run(
        run_id,
        [
            _result_row("http", 0, "应用-首页", "ok"),
            _result_row("http", 1, "应用-收银台", "fail"),
            # 证书预警：verdict 仍是 ok，但 warning 为真 → 同时计入 ok 与 warn
            _result_row("http", 2, "应用-接口", "ok", detail={"warning": True}),
            _result_row("db", 0, "交易库", "ok"),
            # 容量预警：verdict 仍是 ok，warnings 非空 → 同时计入 ok 与 warn
            _result_row("db", 1, "分析库", "ok",
                        detail={"warnings": ["BE 存活 2/3，低于预警线 100%"]}),
            _result_row("db", 2, "报表库", "fail"),
            # 主机是**单行快照**：逐台按 `host_verdict` 现算（UNKNOWN→fail、BAD→warn）。
            # 形状按**真实落库**来：`store_run_results` 把 `collect_hosts_for_report()` 的
            # 整份返回包进 `{"hosts": …}`，所以是嵌套的（`read_run_report` 也这么读）。
            {"kind": "hosts", "ordinal": 0, "name": "", "system": "", "verdict": "ok",
             "elapsed_ms": None,
             "detail": {"hosts": {
                 "hosts": [
                     {"ip": "10.0.0.1", "summary": {"memory_usage": 30, "disk_usage": 10}},
                     {"ip": "10.0.0.2"},                       # 没指标 → unknown → fail
                     {"ip": "10.0.0.3", "summary": {"memory_usage": 86}},  # ≥80% → bad → warn
                 ],
                 "total": 3, "ok": 1, "warn": 1, "unseen": 1, "note": "",
             }}},
        ],
        conn=server_conn,
    )

    entry = runs_dao.recent_completed_runs(
        all_scope(), server_project.slug, limit=10, conn=server_conn,
    )[0]
    assert (entry["http_ok"], entry["http_fail"], entry["http_warn"],
            entry["http_total"]) == (2, 1, 1, 3)
    assert (entry["db_ok"], entry["db_fail"], entry["db_warn"],
            entry["db_total"]) == (2, 1, 1, 3)
    assert (entry["host_ok"], entry["host_fail"], entry["host_warn"],
            entry["host_total"]) == (1, 1, 1, 3)


def test_recent_completed_runs_host_snapshot_only_does_not_fall_back(
    server_conn, server_project,
):
    """只有主机快照、没有 http/db 行时**不触发**粗粒度回退（三个板块各自独立）。

    回退的判据是"这一轮**一行 item_result 都没有**"——有快照就说明逐项结论是可得的，
    此时 http/db 照实给 0（那一轮确实没跑应用/数据库），不能凭空记成 1。

    这里顺手钉住快照的**简化形状**（`hosts` 直接是列表）也被认：手工造行会这么写。
    """
    from iims_server.dao import item_results as results_dao
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao.scope import all_scope

    run_id = _seed_completed_run(server_conn, server_project.slug, status="ok")
    results_dao.replace_for_run(
        run_id,
        [{"kind": "hosts", "ordinal": 0, "name": "", "system": "", "verdict": "ok",
          "elapsed_ms": None,
          "detail": {"hosts": [{"ip": "10.0.0.1", "summary": {"memory_usage": 30}}]}}],
        conn=server_conn,
    )

    entry = runs_dao.recent_completed_runs(
        all_scope(), server_project.slug, limit=10, conn=server_conn,
    )[0]
    assert entry["http_total"] == 0 and entry["db_total"] == 0
    assert entry["host_ok"] == 1 and entry["host_total"] == 1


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

import re
import threading
import time

from iims_server import executor, paths
from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao.scope import all_scope, internal_scope


class _FakeTarget:
    """``core.Target`` 的最小替身：HTTP 引擎只读这些字段。

    **必须带 `to_dict()`**：执行器把逐项结果落库时用它序列化（真 `Target` 是 dataclass，
    本来就带这个方法）。替身少一个真实现有的方法，会让"落库"这条路径整轮兜底成 fail。
    """

    name = "t1"
    url = "https://example.com/"
    expected_status = None
    timeout_seconds = 5.0
    enabled = True
    note = ""
    skip_verify = True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "expected_status": self.expected_status,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "note": self.note,
            "skip_verify": self.skip_verify,
        }


def _wrap(kind: str, http, db=None):
    """按执行器的契约把结果包成 `RunResults`（`_run_core` 的返回值）。"""
    from iims_server.executor import RunResults

    return RunResults(kind=kind, http=http, db=db)


def _db_items_in(kw) -> bool:
    """这一轮是否带数据库实例（`db_items` 是关键字参数）。"""
    return bool(kw.get("db_items"))


def _empty_db_report():
    """0 条结果的**数据库**报告（`RunResults.db` 那一半）。"""
    from datetime import datetime

    from iims_server.core.db_models import DbInspectionReport

    return DbInspectionReport(started_at=datetime.now().astimezone())


def _empty_report():
    """0 条结果的报告对象（引擎在「没有 enabled 项」时也会返回它）。"""
    from datetime import datetime

    from iims_server.core.models import InspectionReport

    return InspectionReport(started_at=datetime.now().astimezone())


def _ok_report(items, *, with_finished_at: bool = False):
    """把每个 item 都判成 ok 的报告。

    ``with_finished_at=True`` 用来模拟**真引擎**：``inspection_runner`` 收尾时会设
    ``report.finished_at``（假引擎默认不设，于是库里那列保持 NULL —— 这是既有用例
    刻意依赖的口径，别改默认值）。
    """
    from datetime import datetime

    from iims_server.core.models import InspectionReport, TargetCheck

    now = datetime.now().astimezone()
    return InspectionReport(
        started_at=now,
        finished_at=now if with_finished_at else None,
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

    tester = _seed_user(server_conn)
    _username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, _ok_report(items))
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    # `finished_at` 忠实反映**引擎自己记的完成时刻**（报告页脚用的就是它）：
    # 这个假引擎不设它，所以行上保持 NULL（重建报告才能与落盘那份逐字一致）。
    # 真引擎会设（`inspection_runner` 收尾时 `report.finished_at = now`）。
    assert row["finished_at"] is None
    # 进度由 worker 写库（不是引擎回调写库——回调可能在别的线程里）：
    # 跑之前写 `0 / N`，收尾时把 done 推到最后。
    # ⚠️ `total` = HTTP 检查项 + 数据库实例（一键巡检**两个引擎都跑**）；本用例没建数据库实例，
    # 但空项目那次 DB 引擎调用仍会被记成一项（0 台实例 ⇒ total 含它）。
    assert row["progress_done"] == row["progress_total"] >= 1
    assert row["report_path"].startswith(f"reports/{server_project.slug}/")
    files = list((paths.reports_dir() / server_project.slug).glob("*.html"))
    assert len(files) == 1
    assert "<html" in files[0].read_text(encoding="utf-8").lower()


def test_executor_persists_engine_finished_at(
    server_conn, server_project, tmp_path, monkeypatch
):
    """守卫 C2：引擎记了完成时刻，``inspection_run.finished_at`` 就必须落下来。

    回归背景：这里曾经读 ``getattr(result, "finished_at", None)``，而 ``RunResults``
    **根本没有这个字段**（只有 ``kind/http/db``）⇒ 恒为 NULL。三条连锁后果：
    ``archive_entries`` 的 ``collected_at`` 撞 NOT NULL、被归档线程静默吞掉 ⇒
    ``slow_sql_history`` 永久为空；DAO 的 ``finished_at >= cutoff`` 对 NULL 恒假 ⇒
    慢 SQL 汇总/详情页在生产上永远渲染空页。**测试全绿但功能是死的**那种 bug。
    """
    tester = _seed_user(server_conn)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(
        executor,
        "_run_core",
        lambda kind, items, should_stop, **kw: _wrap(
            kind, _ok_report(items, with_finished_at=True)
        ),
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)

    assert row["status"] == "ok"
    assert row["finished_at"] is not None, (
        "引擎记了 finished_at，库列却仍是 NULL —— 归档会撞 NOT NULL 被静默吞掉，"
        "慢 SQL 两页也会因此永远为空"
    )


def test_slow_sql_archive_chain_end_to_end(
    server_conn, server_project, tmp_path, monkeypatch
):
    """端到端守卫 C2：一轮成功的含慢 SQL 巡检必须让 ``slow_sql_history`` **真的有行**。

    这是整个慢 SQL 特性的地基。C2 曾经让这条链**每一环看起来都对**：
    引擎记了时刻 → executor 读不到（``RunResults`` 没这个字段）→ 库列 NULL →
    ``collected_at`` 撞 NOT NULL → 归档线程 ``except Exception: pass`` 吞掉 →
    ``slow_sql_history`` 永久为空、两个页面永远空。而当时新加的 HTML 用例
    自己往库里手插 ``finished_at``，所以测试全绿。

    本用例刻意**不插** ``finished_at``：让它由真实执行路径写出来，再断言归档落库。
    """
    import time as _time
    from datetime import datetime

    from iims_server.core.db_models import (
        DbCheck,
        DbInstance,
        DbInspectionReport,
        SlowSqlEntry,
    )
    from iims_server.core.models import InspectionReport, TargetCheck
    from iims_server.dao import item_results as results_dao
    from iims_server.models import now_text

    tester = _seed_user(server_conn)

    # 实例必须是**库里真实存在的行**：`slow_sql_history.instance_id` 有 FK 指向
    # `db_instance(id)`，凭空造的 uuid 会让归档撞 `IntegrityError: FOREIGN KEY constraint failed`
    # 并被归档线程吞掉（症状同样是"页面永远为空"）。生产里执行器就是从这张表取的实例。
    # 这里**直接插行**而不是走 `instances_dao.create`：本用例不碰凭据（`_run_core` 被替换），
    # 而 create 需要已初始化的主密钥，与本用例的夹具无关。
    instance_id = "c" * 32
    ts = now_text()
    server_conn.execute(
        "INSERT INTO db_instance(id, project_id, name, kind, host, port, username, "
        "password_enc, database, timeout_seconds, enabled, note, created_at, updated_at) "
        "VALUES (?, ?, ?, 'mysql', '10.0.0.1', 3306, 'u', '', 'orders_db', 5.0, 1, '', ?, ?)",
        (instance_id, server_project.slug, "订单系统-端到端库", ts, ts),
    )
    server_conn.commit()

    def _fake_run_core(kind, items, should_stop, **kw):
        from iims_server.executor import RunResults

        now = datetime.now().astimezone()
        # 真实数据类（`_result_row` 用 `asdict(entry)` 序列化，替身类不行）
        inst = DbInstance(
            name="订单系统-端到端库", kind="mysql", host="10.0.0.1", port=3306,
            username="u", database="orders_db", timeout_seconds=5.0,
            enabled=True, note="",
        )
        # 生产里 `id` 由 `db_instance` DAO 行带出来（core 的 DbInstance 没这个字段）
        inst.id = instance_id
        check = DbCheck(
            instance=inst,
            verdict="ok",
            elapsed_ms=12.0,
            version="8.0.0",
            slow_queries=[
                SlowSqlEntry(
                    sql_template="SELECT * FROM orders WHERE id = 1",
                    schema="orders_db",
                    count=42,
                    avg_ms=2500.0,
                    max_ms=9000.0,
                    rows_examined=1000,
                    rows_sent=7,
                )
            ],
        )
        http = InspectionReport(
            started_at=now, finished_at=now,
            checks=[TargetCheck(target=item, verdict="ok") for item in items],
        )
        db = DbInspectionReport(started_at=now, finished_at=now, checks=[check])
        return RunResults(kind=kind, http=http, db=db)

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", _fake_run_core)

    run_id = executor.start_run(server_project.slug, "db", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert row["finished_at"] is not None, "地基第一环：库列必须拿到引擎的结束时刻"

    # 归档在独立守护线程里跑，轮询等它落库（不 mock 线程，测真实路径）
    deadline = _time.monotonic() + 5.0
    n = 0
    while _time.monotonic() < deadline:
        n = server_conn.execute(
            "SELECT COUNT(*) FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        if n:
            break
        _time.sleep(0.05)

    assert n == 1, (
        "归档必须真的写进 slow_sql_history（C2 的症状就是这里恒为 0，"
        "而异常被归档线程静默吞掉）"
    )
    archived = server_conn.execute(
        "SELECT collected_at, max_ms, count FROM slow_sql_history WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    assert archived["collected_at"] == row["finished_at"], (
        "collected_at 必须等于本轮的 finished_at（口径同源）"
    )
    assert archived["max_ms"] == 9000.0
    assert archived["count"] == 42

    # 地基最后一环：归档出来的行必须能在页面的数据源里查到
    from iims_server.dao.slow_sql_history import list_by_instance, list_by_project
    from iims_server.dao.scope import all_scope

    assert list_by_project(all_scope(), server_project.slug, conn=server_conn)["total"] >= 1
    assert (
        list_by_instance(all_scope(), server_project.slug, instance_id, conn=server_conn)["total"]
        >= 1
    )
    # item_result 里那条 db 行也必须带 id（否则归档会 continue 跳过）
    db_rows = [
        r for r in results_dao.list_for_run(run_id, conn=server_conn) if r["kind"] == "db"
    ]
    assert db_rows, "本轮必须有一条 db 结果行"


def test_slow_sql_datetime_first_seen_survives_store(
    server_conn, server_project, tmp_path, monkeypatch
):
    """慢 SQL `first_seen` / `last_seen` 是 datetime 时落库**不能**炸（2026-11-20 事故回归）。

    真实驱动（PyMySQL）返回的 FIRST_SEEN 列就是 `datetime`，而 `json.dumps` 不认
    datetime——事故版 `_result_row` 直接 `asdict(entry)` 落库，`store_run_results`
    整个事务失败 → item_result 一行不落、轮次标 fail、表空间 / 慢 SQL / 日报全空态。
    旧端到端用例的 `SlowSqlEntry` 恰好没传 first_seen（默认 None），所以测试全绿、
    生产每轮必炸——本用例专门补上带 datetime 的形状。
    """
    import json
    import time as _time
    from datetime import datetime

    from iims_server.core.db_models import (
        DbCheck,
        DbInstance,
        DbInspectionReport,
        SlowSqlEntry,
    )
    from iims_server.core.models import InspectionReport, TargetCheck
    from iims_server.dao import item_results as results_dao
    from iims_server.models import now_text

    tester = _seed_user(server_conn)

    instance_id = "d" * 32
    ts = now_text()
    server_conn.execute(
        "INSERT INTO db_instance(id, project_id, name, kind, host, port, username, "
        "password_enc, database, timeout_seconds, enabled, note, created_at, updated_at) "
        "VALUES (?, ?, ?, 'mysql', '10.0.0.2', 3306, 'u', '', 'orders_db', 5.0, 1, '', ?, ?)",
        (instance_id, server_project.slug, "时间形状库", ts, ts),
    )
    server_conn.commit()

    seen_at = datetime(2026, 11, 20, 10, 30, 0)

    def _fake_run_core(kind, items, should_stop, **kw):
        from iims_server.executor import RunResults

        now = datetime.now().astimezone()
        inst = DbInstance(
            name="时间形状库", kind="mysql", host="10.0.0.2", port=3306,
            username="u", database="orders_db", timeout_seconds=5.0,
            enabled=True, note="",
        )
        inst.id = instance_id
        check = DbCheck(
            instance=inst,
            verdict="ok",
            elapsed_ms=9.0,
            slow_queries=[
                SlowSqlEntry(
                    sql_template="SELECT 1",
                    schema="orders_db",
                    count=1,
                    avg_ms=100.0,
                    max_ms=100.0,
                    rows_examined=1,
                    rows_sent=1,
                    first_seen=seen_at,
                    last_seen=seen_at,
                )
            ],
        )
        http = InspectionReport(
            started_at=now, finished_at=now,
            checks=[TargetCheck(target=item, verdict="ok") for item in items],
        )
        db = DbInspectionReport(started_at=now, finished_at=now, checks=[check])
        return RunResults(kind=kind, http=http, db=db)

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", _fake_run_core)

    run_id = executor.start_run(server_project.slug, "db", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok", (
        "落库失败会把整轮标 fail（事故版症状），修复后必须正常收尾"
    )

    db_rows = [
        r for r in results_dao.list_for_run(run_id, conn=server_conn) if r["kind"] == "db"
    ]
    assert db_rows, "本轮必须有一条 db 结果行"
    detail = json.loads(db_rows[0]["detail_json"])
    entry = (detail.get("slow_queries") or [])[0]
    # 落库形状 = ISO 文本（读侧 slow_sql_view._as_datetime 按 fromisoformat 归一）
    assert isinstance(entry["first_seen"], str), "落库的 first_seen 必须是文本（JSON 安全）"
    assert datetime.fromisoformat(entry["first_seen"]) == seen_at
    assert datetime.fromisoformat(entry["last_seen"]) == seen_at

    # 归档线程读的就是这份 detail_json——同样必须活着并拿到时间列
    deadline = _time.monotonic() + 5.0
    archived = None
    while _time.monotonic() < deadline:
        archived = server_conn.execute(
            "SELECT first_seen FROM slow_sql_history WHERE run_id = ?", (run_id,)
        ).fetchone()
        if archived is not None:
            break
        _time.sleep(0.05)
    assert archived is not None, "归档必须真的写进 slow_sql_history"
    assert datetime.fromisoformat(archived["first_seen"]) == seen_at


def test_executor_run_with_no_items_still_writes_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """没有 enabled 项：仍落一份 total=0 的报告，report_path **不是**空串。

    空项目下"ok + 空路径"是无证据的成功：用户点完「立即巡检」既拿不到报告也看不到原因。
    """

    tester = _seed_user(server_conn)
    _username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, _empty_report())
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
    _username = tester.username
    started, release = threading.Event(), threading.Event()

    def blocking_load(slug, kind, conn):
        started.set()
        release.wait(timeout=3)
        return []

    monkeypatch.setattr(executor, "_load_items", blocking_load)
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, _empty_report())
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

    ⚠️ 一键巡检**两个引擎都跑**，所以这里必须把引擎换掉：否则真 DB 引擎会去连
    `10.0.0.1:6379`（测试绝不连真实目标，AGENTS.md §2 第 2 条）。
    """

    from iims_server.core import secrets as core_secrets

    from iims_server.dao import instances as instances_dao

    key = core_secrets.generate_key()
    key_path = paths.secret_key_file()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(key_path, key)
    tester = _seed_user(server_conn)
    _username = tester.username
    instances_dao.create(
        all_scope(), server_conn, server_project.slug,
        name="缓存系统-甲", kind="redis", host="10.0.0.1", port=None,
        username="root", password="SecretPw1", database="", timeout_seconds=5.0,
        enabled=True, note="", master_key=key,
    )

    seen = {}

    def fake_run_core(kind, items, should_stop, **kw):
        # 一键巡检把数据库实例走 `db_items` 关键字传给引擎（HTTP 检查项才是 `items`）
        seen["items"] = list(kw.get("db_items") or [])
        return _wrap(kind, _empty_report(), db=_empty_db_report())

    monkeypatch.setattr(executor, "_run_core", fake_run_core)
    run_id = executor.start_run(server_project.slug, "db", tester, conn=server_conn)
    assert _wait_status(run_id, server_conn)["status"] == "ok"
    assert seen["items"], "DB 引擎没拿到实例（`_load_items('db')` 的路径断了？）"
    assert seen["items"][0].password == "SecretPw1"


def test_executor_stop_marks_stopped_and_keeps_no_report(
    server_conn, server_project, tmp_path, monkeypatch
):
    """中途停止：status='stopped' + report_path 为空 + 报告目录里没有该轮的文件。

    停止 = 用户主动放弃，落一份"跑了一半"的报告会误导人（设计 D20）。
    """

    tester = _seed_user(server_conn)
    _username = tester.username
    entered, release = threading.Event(), threading.Event()
    seen_stop = {}

    def stop_aware_run_core(kind, items, should_stop, **kw):
        entered.set()
        release.wait(timeout=3)
        seen_stop["value"] = should_stop()
        return _wrap(kind, _empty_report())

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


@pytest.mark.parametrize("failure_at", ["thread_start", "worker_connect"])
def test_executor_releases_slot_after_startup_failure(server_conn, server_project, monkeypatch, failure_at):
    import sqlite3

    tester = _seed_user(server_conn)
    slug = server_project.slug
    monkeypatch.setattr(executor, "_load_items", lambda *a: [])
    monkeypatch.setattr(executor, "_run_core", lambda kind, *a, **kw: _wrap(kind, _empty_report()))
    monkeypatch.setattr(executor, "_notify", lambda *a: None)
    real_connect = executor.db.connect
    failed = False

    def fail_once(path):
        nonlocal failed
        if not failed:
            failed = True
            raise sqlite3.OperationalError("模拟 worker 首次连接失败")
        return real_connect(path)

    def cannot_start(self):
        raise RuntimeError("模拟线程启动失败")

    def start():
        return executor.start_run(slug, "http", tester, conn=server_conn, ip="127.0.0.1")

    with monkeypatch.context() as patch:
        if failure_at == "thread_start":
            patch.setattr(threading.Thread, "start", cannot_start)
            with pytest.raises(RuntimeError, match="线程启动失败"):
                start()
            run_id = server_conn.execute("SELECT max(id) FROM inspection_run").fetchone()[0]
        else:
            patch.setattr(executor.db, "connect", fail_once)
            run_id = start()
        assert _wait_status(run_id, server_conn)["status"] == "fail"
        _await_registry_cleared(run_id)
    assert not executor.INSPECTION_LOCK.locked()
    assert executor.current_run_id() is None
    assert run_id not in executor._stop_events
    next_run = start()
    assert _wait_status(next_run, server_conn)["status"] == "ok"
    _await_registry_cleared(next_run)


@pytest.mark.parametrize("stage", ["host", "finalize"])
def test_executor_stop_respects_finalize_boundary(server_conn, server_project, monkeypatch, stage):
    tester = _seed_user(server_conn)
    entered, release = threading.Event(), threading.Event()
    calls = []
    monkeypatch.setattr(executor, "_load_items", lambda *a: [])
    monkeypatch.setattr(executor, "_run_core", lambda kind, *a, **kw: _wrap(kind, _empty_report()))
    monkeypatch.setattr(executor, "_notify", lambda *a: None)

    def hosts(*a, should_stop):
        if stage == "host":
            entered.set()
            assert release.wait(5)
            assert should_stop()
        return {"hosts": [], "total": 0, "ok": 0, "warn": 0, "unseen": 0, "note": ""}

    def alerts(*a, **kw):
        calls.append("alerts")
        entered.set()
        assert release.wait(5)
        return {"triggered": 0}

    monkeypatch.setattr(executor, "collect_hosts_for_report", hosts)
    monkeypatch.setattr(executor.alert_engine, "process_alerts_for_run", alerts)
    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn, ip="127.0.0.1")
    try:
        assert entered.wait(3)
        if stage == "host":
            executor.request_stop(run_id, conn=server_conn, user=tester, ip="127.0.0.1")
        else:
            # 收尾阶段：worker 已 pop 掉停止条目 ⇒ 停止入口整条关闭。
            # 页面"给不给按钮"用的就是这个判据（``can_stop``），所以在这里一并钉住，
            # 否则改坏了只会表现成"详情页少个按钮"，不如直接断言事实来源。
            assert not executor.can_stop(run_id)
            with pytest.raises(executor.RunNotStoppableError, match="收尾"):
                executor.request_stop(run_id, conn=server_conn, user=tester, ip="127.0.0.1")
    finally:
        release.set()
    row = _wait_status(run_id, server_conn)
    _await_registry_cleared(run_id)
    if stage == "host":
        assert row["status"] == "stopped" and not row["report_path"]
        assert calls == []
        assert not list((paths.reports_dir() / server_project.slug).glob("*.html"))
    else:
        assert row["status"] == "ok" and row["report_path"]
        assert calls == ["alerts"]
    assert row["stop_requested"] == 0


def test_executor_failed_run_keeps_report_and_marks_fail(
    server_conn, server_project, tmp_path, monkeypatch
):
    """跑完了但有 fail → status='fail'（与 stopped 的区别：跑完就要落盘）。"""
    from datetime import datetime

    from iims_server.core.models import InspectionReport, TargetCheck

    tester = _seed_user(server_conn)
    _username = tester.username
    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=_FakeTarget(), verdict="fail", messages=["连不上"])],
    )
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, report))

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    assert row["report_path"], "跑完了就该落盘，哪怕是异常报告"


def test_executor_engine_crash_marks_fail_without_leaking(
    server_conn, server_project, tmp_path, monkeypatch
):
    """引擎抛异常 → worker 兜底写 status='fail'，异常不外泄、线程不挂。"""
    tester = _seed_user(server_conn)
    _username = tester.username

    def boom(kind, items, should_stop, **kw):
        raise RuntimeError("假装引擎炸了")

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", boom)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "fail"
    # 引擎抛异常 ⇒ 走兜底终态：`finished_at` 由 SQL 兜成当前时间（同 `_finish` 的口径）
    assert row["finished_at"] is not None


def test_executor_audits_start_with_project_user_and_ip(
    server_conn, server_project, tmp_path, monkeypatch
):
    """审计：start_manual_inspection 带 user_id / project_id / ip，detail 记 kind 与触发者。

    带 ``project_id`` 的审计行必须同时有 ``user_id`` 与 ``ip``
    （``test_server_audit_secrets.py::_check_project_scoped_audit_rows_carry_project_user_and_ip``）。
    """
    import json

    tester = _seed_user(server_conn)
    username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, _empty_report())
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
    _username = tester.username
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(
        executor, "_run_core", lambda kind, items, should_stop, **kw: _wrap(kind, _empty_report())
    )

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    _wait_status(run_id, server_conn)
    try:
        executor.request_stop(run_id, conn=server_conn)
    except executor.RunNotStoppableError:
        pass
    else:
        raise AssertionError("已结束的轮次不该允许停止")


# ==================== Task 3：路由（走 server_app / server_client） ====================
#
# ⚠️ 这一组用例的库与 Task 2 的 ``server_conn`` **不是同一个**：路由走 ``server_app``
# （``route_world`` 在那个库里造项目/用户/授权），轮次行通过**真 POST** 产生。
#
# 「空项目」= monkeypatch 掉 ``executor._load_items`` 返回 ``[]``：``route_world``
# 的两个项目都配了真 URL / 真实例，**绝不能**让 core 引擎去连它们（AGENTS.md §2 第 2 条）。

from iims_server import db  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402

from tests.conftest import extract_csrf  # noqa: E402

_ALICE_PASSWORD = "Secret123456"


@pytest.fixture
def route_world(server_app):
    """一个专属"路由用例"的世界：alice@p-alpha(project_admin) 与 bob@p-beta(project_admin)。

    **刻意在本模块自建**（不 import ``tests/test_server_projects_isolation.py`` 的
    ``route_world``）：那是另一个测试模块的私有夹具，跨模块 import 夹具会把两个
    模块的生命周期、夹具名与将来改动绑死（Task 3 的评审发现计划里假设它在 conftest，
    其实没有）。这里只要"两个项目 + 两个互不可见的 project_admin"，最小即可。

    两个项目都**不配**检查项/实例：路由用例只要"启动 → 跑完（空报告）→ 下载/越权"，
    配了真 URL 反而会给"忘了 monkeypatch"留下发真实请求的机会。
    """
    conn = db.connect(paths.db_file())
    try:
        record = core_auth.make_password_record(_ALICE_PASSWORD)
        alice = users_dao.create(conn, username="alice", password_record=record)
        bob = users_dao.create(conn, username="bob", password_record=record)
        # carol 是 p-alpha-r 的**只读访客**：有 VIEW_REPORTS、没有 RUN_INSPECTION。
        carol = users_dao.create(conn, username="carol", password_record=record)
        alpha = projects_dao.create(all_scope(), conn, name="甲项目", slug="p-alpha-r")
        beta = projects_dao.create(all_scope(), conn, name="乙项目", slug="p-beta-r")
        grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="project_admin")
        grants.grant(conn, user_id=bob.id, project_id=beta.slug, role_code="project_admin")
        grants.grant(conn, user_id=carol.id, project_id=alpha.slug, role_code="viewer")
    finally:
        conn.close()
    return {"alpha_slug": alpha.slug, "beta_slug": beta.slug}


def _login(client, username: str, password: str = _ALICE_PASSWORD) -> str:
    """登录并返回从 ``/me`` 取的 csrf（真浏览器提交表单时用的那个值）。"""
    token = extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    token = extract_csrf(client.get("/me").text)
    assert token, "/me 没有可提交的 csrf_token"
    return token


def _start(client, slug: str, kind: str, token: str):
    """POST 启动一轮，返回 ``(响应, run_id)``（不跟随重定向，便于断言 303 与 location）。"""
    resp = client.post(
        f"/projects/{slug}/inspect/{kind}", data={"csrf_token": token}, follow_redirects=False,
    )
    if resp.status_code != 303:
        return resp, None
    return resp, int(resp.headers["location"].rsplit("/", 1)[-1])


def _wait_done(client, run_id: int, *, timeout: float = 3.0) -> dict:
    """轮询状态端点直到轮次不再是 running；返回最后一次的 JSON。

    轮询**状态端点**而不是详情页：详情页 200 只说明路由通了，状态端点才回答"跑完没有"。
    """
    deadline = time.monotonic() + timeout
    payload = {}
    while time.monotonic() < deadline:
        resp = client.get(f"/runs/{run_id}/status.json")
        assert resp.status_code == 200, resp.text
        payload = resp.json()
        if payload["status"] != "running":
            return payload
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 在 {timeout}s 内没有跑完：{payload}")


def _seed_run(server_app_slug: str, username: str, *, status: str = "ok") -> int:
    """在 **server_app 的库**里直接插一行轮次（测"非 running"这类状态用，避免竞态）。"""
    conn = db.connect(paths.db_file())
    try:
        run_id = runs_dao.create(
            slug=server_app_slug, kind="http", triggered_by=username, conn=conn,
        )
        conn.execute(
            "UPDATE inspection_run SET status=?, finished_at='2026-09-18T10:00:00+08:00' "
            "WHERE id=?",
            (status, run_id),
        )
        conn.commit()
        return run_id
    finally:
        conn.close()


def test_route_start_http_redirects_to_run_detail(
    server_client, route_world, monkeypatch
):
    """POST 启动 → 303 /runs/<id>；详情页 200 且渲染该轮次。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")

    resp, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == f"/runs/{run_id}"

    page = server_client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    assert f"巡检轮次 #{run_id}" in page.text
    assert route_world["alpha_slug"] in page.text
    # 等后台执行线程收尾，避免它跨用例写入下一个用例的临时目录（目录占用冲突）
    assert _wait_done(server_client, run_id)["status"] == "ok"


def test_route_start_db_redirects_to_run_detail(
    server_client, route_world, monkeypatch
):
    """数据库巡检的启动端点同样 303 到详情页。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")

    resp, run_id = _start(server_client, route_world["alpha_slug"], "db", token)
    assert resp.status_code == 303, resp.text
    assert _wait_done(server_client, run_id)["kind"] == "db"


def test_route_start_without_csrf_is_rejected(
    server_client, route_world, monkeypatch
):
    """缺 csrf_token 的启动请求 → 400（每条写路由都必须过 CSRF 比对）。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    _login(server_client, "alice")

    resp = server_client.post(
        f"/projects/{route_world['alpha_slug']}/inspect/http",
        data={},
        follow_redirects=False,
    )
    assert resp.status_code == 400, resp.text


def test_route_stop_returns_409_when_not_running(server_client, route_world):
    """已结束的轮次再 stop → 409（路由与轮次都存在，只是状态不对）。"""
    token = _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="ok")

    resp = server_client.post(
        f"/runs/{run_id}/stop", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 409, resp.text


def test_route_status_json_reports_progress(server_client, route_world, monkeypatch):
    """状态端点：空项目跑完后 status='ok'、total=0、kind 正确。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")

    _, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    payload = _wait_done(server_client, run_id)
    assert payload["status"] == "ok"
    assert payload["kind"] == "http"
    assert payload["total"] == 0
    assert "done" in payload


def test_route_report_download_serves_written_html(
    server_client, route_world, monkeypatch
):
    """跑完的轮次：GET /runs/<id>/report → 200 text/html 附件（就是执行器落盘那份）。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")

    _, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    assert _wait_done(server_client, run_id)["status"] == "ok"

    resp = server_client.get(f"/runs/{run_id}/report")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/html")
    assert ".html" in resp.headers["content-disposition"]
    assert "<html" in resp.text.lower()


def test_route_report_download_404_when_no_report(server_client, route_world):
    """没有报告的轮次（停止/失败）→ 404，而不是 500 或空文件。"""
    _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="stopped")

    resp = server_client.get(f"/runs/{run_id}/report")
    assert resp.status_code == 404, resp.text


def test_route_outsider_cannot_start_or_read_run(
    server_client, route_world, monkeypatch
):
    """越权（bob 打 alpha 的轮次）：启动 / 详情 / 状态 / 报告 / 停止全 404。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")
    _, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    assert _wait_done(server_client, run_id)["status"] == "ok"

    # 换成 bob（只对 p-beta 有 project_admin）
    bob_token = _login(server_client, "bob")
    alpha = route_world["alpha_slug"]

    start = server_client.post(
        f"/projects/{alpha}/inspect/http",
        data={"csrf_token": bob_token},
        follow_redirects=False,
    )
    assert start.status_code == 404, start.text

    for url in (
        f"/runs/{run_id}",
        f"/runs/{run_id}/status.json",
        f"/runs/{run_id}/report",
    ):
        assert server_client.get(url).status_code == 404, url
    stop = server_client.post(
        f"/runs/{run_id}/stop", data={"csrf_token": bob_token}, follow_redirects=False,
    )
    assert stop.status_code == 404, stop.text


def test_route_missing_run_is_404(server_client, route_world):
    """不存在的轮次 → 404（与越权同一个字节口径）。"""
    _login(server_client, "alice")
    assert server_client.get("/runs/999999").status_code == 404


def test_rbac_viewer_cannot_start_inspection(server_client, route_world, monkeypatch):
    """viewer 有 VIEW_REPORTS 但无 RUN_INSPECTION → 404（无存在性 oracle）。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "carol")

    resp, _ = _start(server_client, route_world["alpha_slug"], "http", token)
    assert resp.status_code == 404, resp.text


def test_rbac_viewer_can_see_own_run_but_not_others(
    server_client, route_world, monkeypatch
):
    """viewer 能看**自己项目**的轮次，看别人的 → 404（DAO 行级过滤 + 统一处理器）。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    alice_token = _login(server_client, "alice")
    _, own_run = _start(server_client, route_world["alpha_slug"], "http", alice_token)
    assert _wait_done(server_client, own_run)["status"] == "ok"

    viewer_token = _login(server_client, "carol")
    assert viewer_token, "carol 登录失败"   # 换成只读访客，会话随之切换
    assert server_client.get(f"/runs/{own_run}").status_code == 200
    assert server_client.get(f"/runs/{own_run}/status.json").status_code == 200
    assert server_client.get(f"/runs/{own_run}/report").status_code == 200
    # carol 不在 p-beta-r 里
    other = _seed_run(route_world["beta_slug"], "bob", status="ok")
    assert server_client.get(f"/runs/{other}").status_code == 404


def test_internal_scope_allowlist_covers_executor_only():
    """S3 的 executor 在哨兵白名单里；路由层**不**该引用哨兵（它走 deps/scope）。"""
    from tests.test_server_scope import INTERNAL_ALLOWED

    assert "iims_server/executor.py" in INTERNAL_ALLOWED
    assert "iims_server/web/routes_inspection.py" not in INTERNAL_ALLOWED


def test_stuck_run_marked_orphan_on_startup(server_app, server_client, route_world):
    """lifespan：启动期把 15 分钟前的 running 行改写成 fail（孤儿清理）。

    用 `with TestClient(...)` 再进一次应用生命周期来触发（`server_client` 本身已经
    进过一次，这次是"重启进程"的等价物）。
    """
    from datetime import datetime, timedelta

    from fastapi.testclient import TestClient

    from iims_server import db, paths
    from iims_server.web.app import create_app

    conn = db.connect(paths.db_file())
    try:
        run_id = runs_dao.create(
            slug=route_world["alpha_slug"], kind="http", triggered_by="alice", conn=conn,
        )
        stale = (datetime.now() - timedelta(minutes=20)).astimezone().isoformat(
            timespec="seconds"
        )
        conn.execute("UPDATE inspection_run SET started_at=? WHERE id=?", (stale, run_id))
        conn.commit()
    finally:
        conn.close()

    with TestClient(create_app(
        master_key=server_app[1], cookie_secure=False,
    )):
        pass

    conn = db.connect(paths.db_file())
    try:
        row = runs_dao.get(internal_scope(), run_id, conn=conn)
    finally:
        conn.close()
    assert row["status"] == "fail", "启动期没把 20 分钟前的 running 行清成 fail"
    assert row["report_path"] is None


# ==================== Task 4：项目详情页的巡检卡片 ====================


def _grant_viewer_to(server_app, username: str, slug: str) -> None:
    """给一个已存在的用户授 ``viewer``（"按钮隐藏"用例要一个真只读访客）。"""
    conn = db.connect(paths.db_file())
    try:
        user = users_dao.get_by_username(conn, username)
        grants.grant(conn, user_id=user.id, project_id=slug, role_code="viewer")
    finally:
        conn.close()


def test_project_detail_shows_inspect_buttons_for_project_admin(
    server_client, route_world
):
    """项目管理员看到三张卡片与**一个**「一键巡检」按钮（跑齐三项、产出合并报告）。"""
    _login(server_client, "alice")
    html = server_client.get(f"/projects/{route_world['alpha_slug']}").text
    assert "应用巡检" in html and "数据库巡检" in html and "主机巡检" in html
    # 现在是**一个**「一键巡检」按钮：跑齐三项、产出一份合并报告（用户拍板的形态）。
    # 注意别用 `html.count("一键巡检")`：卡片说明文字里也提到它多次，
    # 要数的是**提交表单**（一个 form + 一个 primary 按钮）。
    assert html.count('action="/projects/' + route_world['alpha_slug'] + '/inspect/http"') == 1
    assert html.count('class="btn primary">一键巡检</button>') == 1
    assert "立即巡检" not in html, "旧的三按钮形态应已合并成一个「一键巡检」"
    slug = route_world["alpha_slug"]
    assert f"/projects/{slug}/inspect/http" in html      # 一键巡检的提交端点
    # 主机卡片不再单独给采集按钮，但保留「采集详情」入口
    assert f"/projects/{slug}/monitoring/collect-all" not in html
    assert f"/projects/{slug}/monitoring/collect" in html
    assert "还没有" in html, "没有历史轮次时要说明「还没有记录」，不能留白"


def test_project_detail_hides_inspect_buttons_for_viewer(
    server_client, server_app, route_world
):
    """只读访客：不渲染按钮/端点，但保留「没有立即巡检权限」的说明（不假装功能不存在）。"""
    _grant_viewer_to(server_app, "carol", route_world["alpha_slug"])

    _login(server_client, "carol")
    html = server_client.get(f"/projects/{route_world['alpha_slug']}").text
    assert "/inspect/http" not in html and "/inspect/db" not in html
    assert "没有立即巡检权限" in html
    # 卡片本身仍在（说明为什么不给按钮），只是没有表单
    assert "应用巡检" in html and "数据库巡检" in html


def test_project_detail_shows_latest_run_summary(
    server_client, route_world, monkeypatch
):
    """跑过一轮之后：卡片显示「上次：正常 · <时间>」并链到该轮报告。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    token = _login(server_client, "alice")
    _, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    assert _wait_done(server_client, run_id)["status"] == "ok"

    html = server_client.get(f"/projects/{route_world['alpha_slug']}").text
    # 三张卡片共用同一轮 ⇒ 措辞统一为「上次巡检：」（不再是各卡片自己的「上次：」）
    assert "上次巡检：" in html
    # ⚠️ 卡片上的「查看报告」必须指向**预览**路由并新开窗口 —— 别用 `f"/runs/{run_id}/report" in html`
    # 那种子串断言：它会被 `/runs/{run_id}/report/preview` 顺带满足，于是"链接指回下载路由"
    # 这个 bug 照样绿（实测踩过）。
    assert (
        f'href="/runs/{run_id}/report/preview" target="_blank" rel="noopener"' in html
    ), "卡片上的「查看报告」应指向预览页并新开窗口"


# ==================== 回归：页面渲染出来的表单必须带**非空** csrf ====================
#
# 为什么单独立一组：`/projects/{id}/inspect/*` 的卡片是**宏**渲染的，而
# `{% from "…" import … %}`（默认不带 `with context`）导入的宏**看不到调用方上下文** ——
# 宏体里直接写 `{{ csrf_token }}` 会静默渲染成空串，提交时得到
# `{"detail":"表单已过期，请刷新页面重试"}`。上面那些"从 /me 取 token 再 POST"的用例
# **抓不到**这个问题（它们验证的是路由的 CSRF 校验，不是**页面渲染出来的表单**）。
# 下面的用例一律用"页面里那个表单自己带的 token"去提交。

_CSRF_INPUT_RE = re.compile(r'name="csrf_token" value="([^"]*)"')


def _forms_with_action(html: str) -> list[tuple[str, str]]:
    """页面里每个 ``<form method="post">`` 的 ``(action, 该表单的 csrf_token)``。"""
    return [
        (action, (_CSRF_INPUT_RE.search(body).group(1) if _CSRF_INPUT_RE.search(body) else ""))
        for action, body in re.findall(
            r'<form method="post" action="([^"]*)"[^>]*>(.*?)</form>', html, re.S
        )
    ]


def test_project_page_forms_carry_non_empty_csrf(server_client, route_world):
    """项目详情页每个 POST 表单都带非空 csrf（宏渲染的巡检卡片最容易漏）。"""
    _login(server_client, "alice")
    html = server_client.get(f"/projects/{route_world['alpha_slug']}").text

    forms = _forms_with_action(html)
    assert len(forms) >= 2, f"项目页应当至少有 2 个 POST 表单，实际 {forms}"
    empty = [action for action, token in forms if not token]
    assert not empty, f"这些表单的 csrf_token 渲染成了空串（提交必然 400）：{empty}"

    # 「一键巡检」那一条必须在，且 token 非空（它现在是**唯一**的巡检表单）
    inspect_forms = {a: t for a, t in forms if "/inspect/" in a}
    assert set(inspect_forms) == {
        f"/projects/{route_world['alpha_slug']}/inspect/http"
    }, f"一键巡检表单缺失或不止一个：{forms}"
    assert all(inspect_forms.values()), f"巡检表单 csrf 为空：{inspect_forms}"


def test_inspect_form_token_from_the_page_actually_works(
    server_client, route_world, monkeypatch
):
    """**端到端**：用页面里那个表单自己的 token 提交 → 303（而不是 400）。

    这条是上面那个 bug 的回归钉：宏里 `{{ csrf_token }}` 渲染成空串时，本用例红，
    而"从 /me 取 token"的用例仍绿。
    """
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    _login(server_client, "alice")
    html = server_client.get(f"/projects/{route_world['alpha_slug']}").text
    page_token = dict(_forms_with_action(html))[
        f"/projects/{route_world['alpha_slug']}/inspect/http"
    ]

    resp = server_client.post(
        f"/projects/{route_world['alpha_slug']}/inspect/http",
        data={"csrf_token": page_token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, f"页面表单的 token 不生效：{resp.status_code} {resp.text[:120]}"
    run_id = int(resp.headers["location"].rsplit("/", 1)[-1])
    assert _wait_done(server_client, run_id)["status"] == "ok"


def test_run_detail_page_stop_form_carries_non_empty_csrf(
    server_client, route_world, monkeypatch
):
    """轮次详情页的「停止」表单也带非空 csrf（`running` 时才渲染）。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="running")
    # ``_seed_run`` 造的是**孤儿** running 行（没有执行器），而停止表单只在
    # ``executor.can_stop`` 为真时渲染（见 ``test_run_detail_hides_stop_form_for_orphan_running_run``）。
    # 这里只要 csrf 渲染正确，所以往 ``_stop_events`` 塞一个 Event 把它变成"真在跑"；
    # **不**起真 worker（本用例查的是模板，不是并发）。
    monkeypatch.setitem(executor._stop_events, run_id, threading.Event())

    html = server_client.get(f"/runs/{run_id}").text
    forms = {a: t for a, t in _forms_with_action(html)}
    assert f"/runs/{run_id}/stop" in forms, f"详情页没有停止表单：{forms}"
    assert forms[f"/runs/{run_id}/stop"], "停止表单的 csrf_token 是空串"


def test_run_detail_hides_stop_form_for_orphan_running_run(server_client, route_world):
    """孤儿 ``running`` 行（进程重启遗留）不该渲染停止表单——点了必然 409 纯文本页。

    ``_seed_run`` 直接在库里插 ``status='running'``，**进程内没有这一轮的执行器**，
    正对应用户实测的现场：重启后详情页照 ``running`` 渲染「停止本轮」，点下去
    ``request_stop`` 在 ``_stop_events`` 里找不到条目，路由把 ``RunNotStoppableError``
    转成 409 纯文本。判据就是"有没有活动执行器"，所以页面不该给这个按钮。

    POST 的 409 断言照样留着：路由行为**不变**，变的只是页面不再给入口。
    """
    token = _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="running")
    # 先钉死"这是真孤儿"：两个测试库的 id 会各自从 1 起，跨库同 id 撞车时
    # `_stop_events` 里可能残留别的用例的条目，不先断言会让本用例偶发不稳。
    assert run_id not in executor._stop_events, "seed 出来的行不该有活动执行器"

    page = server_client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    actions = [action for action, _token in _forms_with_action(page.text)]
    assert f"/runs/{run_id}/stop" not in actions, (
        f"孤儿 running 行不该有停止表单（点下去必然 409）：{actions}"
    )

    resp = server_client.post(
        f"/runs/{run_id}/stop", data={"csrf_token": token}, follow_redirects=False
    )
    assert resp.status_code == 409, f"路由行为不该改（仍是 409）：{resp.status_code} {resp.text[:120]}"


# ==================== 回归：数据库巡检的报告必须真渲染出来 ====================
#
# 背景（用户实测报"数据库巡检显示异常"）：`_write_report` 把 `DbInspectionReport` 当 HTTP 报告
# 传给 `core.report.write_html_report` 的第一个位置参数，渲染时抛
# `AttributeError: 'DbCheck' object has no attribute 'target'` —— 报告根本没写出来，
# worker 兜底把行标成 `fail`。**只注入假引擎的用例全都看不到**（假引擎返回的是空
# InspectionReport，渲染得出来），所以下面用**真** DbInspectionReport 走真渲染。

def _db_check(name: str = "DB回归-实例", verdict: str = "ok"):
    from iims_server.core.db_models import DbCheck, DbInstance

    instance = DbInstance(
        name=name, kind="mysql", host="127.0.0.1", port=3306, username="root",
        password="", database="", timeout_seconds=5.0, enabled=True, note="",
    )
    return DbCheck(instance=instance, verdict=verdict, messages=[])


def _db_report(checks=None):
    from datetime import datetime

    from iims_server.core.db_models import DbInspectionReport

    return DbInspectionReport(
        started_at=datetime.now().astimezone(),
        checks=list(checks if checks is not None else [_db_check()]),
    )


def test_write_report_renders_db_checks_section(
    server_conn, server_project, tmp_path, monkeypatch
):
    """`_write_report(..., kind='db')` 必须渲染出数据库分区，且文件名带 `_db_` 标记。

    直接测这个纯函数（不开线程、不打卡片）：它就是那个 AttributeError 的现场。
    """
    from iims_server.dao.scope import all_scope  # noqa: F401  （保持与本模块风格一致）

    rel = executor._write_report(
        _wrap("db", _empty_report(), db=_db_report()), server_project.slug, "演示项目", "db"
    )
    path = paths.data_dir() / rel
    assert path.is_file(), f"报告没落盘：{path}"
    html = path.read_text(encoding="utf-8")
    assert "数据库巡检" in html, "报告里没有数据库分区"
    # 报告里实例列渲染的是 `app_of(instance.name)`（去掉「系统-」前缀），所以查"实例"而不是全名
    assert "实例" in html, "报告里没有那台实例"
    assert "_db_" in path.name, f"DB 报告文件名应带 _db_ 标记（避免与 HTTP 报告同日互相覆盖）：{path.name}"
    # 文件名必须仍能被 core 的历史报告日期解析认出（前缀型命名）
    from iims_server.core.report import report_date_of

    assert report_date_of(path.name) is not None, f"文件名解析不出日期：{path.name}"


def test_db_run_report_download_contains_db_section(
    server_client, route_world, monkeypatch
):
    """端到端：DB 轮次跑完 → `status='ok'`（不是 fail）且下载的报告含数据库分区。"""
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_db_check()])
    monkeypatch.setattr(
        executor, "_run_core",
        lambda kind, items, should_stop, **kw: _wrap(
            kind, _empty_report(), db=_db_report() if kind == "db" else None
        ),
    )
    token = _login(server_client, "alice")
    resp, run_id = _start(server_client, route_world["alpha_slug"], "db", token)
    assert resp.status_code == 303, resp.text

    payload = _wait_done(server_client, run_id)
    assert payload["status"] == "ok", f"DB 轮次被兜底成 fail（报告渲染失败？）：{payload}"
    report = server_client.get(f"/runs/{run_id}/report")
    assert report.status_code == 200, report.text
    assert "数据库巡检" in report.text and "实例" in report.text


def test_http_and_db_reports_do_not_overwrite_each_other(
    server_client, route_world, monkeypatch
):
    """同一天先跑 DB 再跑 HTTP：两份报告各留各的，互相不覆盖。

    这是"文件名只带项目名 + 日期"会踩的坑：后跑的那轮会把先跑的那份覆盖掉，
    于是 HTTP 卡片上的「查看报告」链到的是 DB 报告（或反过来）。
    """
    monkeypatch.setattr(
        executor, "_load_items",
        lambda slug, kind, conn: [] if kind == "http" else [_db_check()],
    )
    monkeypatch.setattr(
        executor, "_run_core",
        lambda kind, items, should_stop, **kw: _wrap(
            kind,
            _ok_report(items),
            db=_db_report() if _db_items_in(kw) else None,
        ),
    )
    token = _login(server_client, "alice")
    slug = route_world["alpha_slug"]

    _, db_run = _start(server_client, slug, "db", token)
    assert _wait_done(server_client, db_run)["status"] == "ok"
    _, http_run = _start(server_client, slug, "http", token)
    assert _wait_done(server_client, http_run)["status"] == "ok"

    db_report = server_client.get(f"/runs/{db_run}/report")
    http_report = server_client.get(f"/runs/{http_run}/report")
    assert db_report.status_code == 200 and http_report.status_code == 200
    # 一键巡检是**三合一**（HTTP + 数据库 + 主机都在一份报告里），所以两份都含数据库分区；
    # 这条用例要钉的是"各自下载到**自己那一轮**的报告"（见 content-disposition 的 `_run<id>`）。
    for resp in (db_report, http_report):
        assert "数据库巡检" in resp.text, "报告里缺数据库分区（三合一被拆了？）"
    assert f"_run{db_run}.html" in db_report.headers["content-disposition"]
    assert f"_run{http_run}.html" in http_report.headers["content-disposition"]

    reports_dir = paths.reports_dir() / slug
    files = sorted(p.name for p in reports_dir.glob("*.html"))
    assert len(files) >= 2, f"同一天的 HTTP/DB 报告应各留一份，实际只有 {files}"


# ==================== 趋势对比数据接入（Task 7）：执行器把历史喂给报告 ====================
#
# 契约（与 plan 的偏差，刻意为之）：「本次」那半边由 `core.report` 用 `_overview_panel_state`
# 现算，**执行器只提供历史列表** —— 两边各数一遍必然漂移（AGENTS.md §4 唯一权威）。


def _seed_completed_run(
    conn, slug: str, *, status: str = "ok",
    started_at: str = "2026-09-18T10:00:00+08:00",
) -> int:
    """在给定连接里造一行**已完成**轮次（趋势对比的历史来源）。"""
    run_id = runs_dao.create(
        slug=slug, kind="http", triggered_by=_seed_user(conn).username, conn=conn,
    )
    conn.execute(
        "UPDATE inspection_run SET status=?, started_at=?, finished_at=? WHERE id=?",
        (status, started_at, started_at, run_id),
    )
    conn.commit()
    return run_id


def test_trend_history_excludes_current_run_on_rebuild(server_conn, server_project):
    """重建报告时排除当前轮次（否则自己跟自己比 → 永远"无变化"）。"""
    first = _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-17T10:00:00+08:00",
    )
    second = _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-18T10:00:00+08:00",
    )

    # 写盘路径：本轮此刻还是 running，天然不在历史里 → 两条都在（倒序，最新在前）
    assert [
        h["id"] for h in executor._trend_history_for_run(server_project.slug, server_conn)
    ] == [second, first]

    # 重建路径：当前轮已是终态、会被查出来，必须显式排除
    rebuild = executor._trend_history_for_run(
        server_project.slug, server_conn, exclude_run_id=second,
    )
    assert [h["id"] for h in rebuild] == [first]


def test_trend_history_before_drops_runs_newer_than_the_rebuilt_one(
    server_conn, server_project,
):
    """重建**旧**轮次时，比它更新的轮次不许进历史。

    不切 `before` 的话，「与最近一次巡检」标题下的对比对象会是一个**未来**的轮次
    （重建路径上 `exclude_run_id` 只排得掉自己，排不掉排在后面的轮次）。
    """
    early = _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-17T10:00:00+08:00",
    )
    rebuilt = _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-18T10:00:00+08:00",
    )
    newer = _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-19T10:00:00+08:00",
    )

    # 缺 `before` = 要修的旧行为：更新的那一轮混了进来
    without_before = executor._trend_history_for_run(
        server_project.slug, server_conn, exclude_run_id=rebuilt,
    )
    assert [h["id"] for h in without_before] == [newer, early]

    # 带上 `before`：只剩比本轮早的那一条（自己与更新的一起被切掉）
    history = executor._trend_history_for_run(
        server_project.slug, server_conn, exclude_run_id=rebuilt,
        before="2026-09-18T10:00:00+08:00",
    )
    assert [h["id"] for h in history] == [early]


def test_trend_history_before_skips_entries_without_started_at(
    server_conn, server_project, monkeypatch,
):
    """拿不到 `started_at` 的条目一律丢弃（判断不了先后，不能当"上一次"）。"""
    _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-17T10:00:00+08:00",
    )
    real = runs_dao.recent_completed_runs

    def _with_broken_row(scope, slug, *, limit, conn):
        rows = real(scope, slug, limit=limit, conn=conn)
        return [{"id": 999, "started_at": None}, *rows]

    monkeypatch.setattr(runs_dao, "recent_completed_runs", _with_broken_row)
    history = executor._trend_history_for_run(
        server_project.slug, server_conn, before="2026-09-18T10:00:00+08:00",
    )
    assert 999 not in [h["id"] for h in history]
    assert len(history) == 1


def test_trend_history_ignores_running_and_skipped(server_conn, server_project):
    """未完成的轮次不是"上一次巡检"，不许进历史（否则对比对象是个半成品）。"""
    done = _seed_completed_run(server_conn, server_project.slug)
    running = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    skipped = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    runs_dao.mark_skipped(skipped, "已有轮次在跑", conn=server_conn)

    history = executor._trend_history_for_run(server_project.slug, server_conn)
    assert [h["id"] for h in history] == [done]
    assert running not in [h["id"] for h in history]


def test_write_report_includes_trend_section_when_history_exists(
    server_conn, server_project,
):
    """写盘路径接到历史 → 报告里出现趋势对比区（Task 7 的接线）。"""
    _seed_completed_run(
        server_conn, server_project.slug, started_at="2026-09-17T10:00:00+08:00",
    )
    rel = executor._write_report(
        _wrap("http", _empty_report()), server_project.slug, "演示项目", "http",
        trend_history=executor._trend_history_for_run(server_project.slug, server_conn),
    )
    html = (paths.data_dir() / rel).read_text(encoding="utf-8")
    assert '<div class="trend-section">' in html, "有历史却没渲染趋势对比区（接线断了？）"
    assert "趋势对比（与最近一次巡检）" in html
    # 本次 0 个目标 vs 上次 1 个（旧数据回退把 `*_total` 记为 1）→ 清单规模变了。
    # 断言**整句**：规模变化必须报出前后数字，否则读的人不知道"减少"是相对谁。
    assert "▼ 应用巡检减少 1 个目标（上次 1 → 本次 0）" in html


def test_write_report_omits_trend_section_without_history(server_conn, server_project):
    """全新项目（没有任何已完成轮次）→ 不渲染趋势对比区（与桌面端 / CLI 一致）。"""
    rel = executor._write_report(
        _wrap("http", _empty_report()), server_project.slug, "演示项目", "http",
        trend_history=executor._trend_history_for_run(server_project.slug, server_conn),
    )
    html = (paths.data_dir() / rel).read_text(encoding="utf-8")
    assert '<div class="trend-section">' not in html
    assert "趋势对比（与最近一次巡检）" not in html


def test_trend_section_with_dao_history_never_invents_new_targets(server_conn, server_project):
    """**回归**（实测缺陷）：历史由 DAO 现算时，绝不许凭空写出「新增 N 个目标」。

    场景：本次是 2 个数据库实例（都正常、其中一个带容量预警），历史那轮也是**同样 2 个
    实例、同一个预警**。粗粒度历史给的是 ``db_ok=1 / db_warn=0``，而"清单规模"若用
    ``ok+fail+warn`` 求和 → 历史 1 vs 本次 3 → 报告写出「数据库巡检新增 2 个目标」——
    根本没有新目标（预警与 ok 重叠，被数了两遍）。

    这条用例走**真实 DAO + 真实渲染**，同时钉住两半：逐项真实计数（Part A）
    与"比 ``*_total``"（Part B）。
    """
    from datetime import datetime

    from iims_server.core.db_models import DbCheck, DbInspectionReport, DbInstance
    from iims_server.core.report import render_html
    from iims_server.dao import item_results as results_dao

    history_run = _seed_completed_run(
        server_conn, server_project.slug, status="ok",
        started_at="2026-09-17T10:00:00+08:00",
    )
    results_dao.replace_for_run(
        history_run,
        [
            _result_row("db", 0, "交易库", "ok"),
            _result_row("db", 1, "分析库", "ok",
                        detail={"warnings": ["BE 存活 2/3，低于预警线 100%"]}),
        ],
        conn=server_conn,
    )

    history = executor._trend_history_for_run(server_project.slug, server_conn)
    assert history[0]["db_total"] == 2 and history[0]["db_warn"] == 1

    now = datetime.now().astimezone()
    db_report = DbInspectionReport(started_at=now, finished_at=now, checks=[
        DbCheck(instance=DbInstance(name="交易库", kind="mysql", host="10.0.0.1", port=3306),
                verdict="ok", elapsed_ms=1.0,
                metrics={"连接数使用率": "48/2500（2%）"}),
        DbCheck(instance=DbInstance(name="分析库", kind="doris", host="10.0.0.2", port=9030),
                verdict="ok", elapsed_ms=1.0, metrics={"BE 节点": "2/3"},
                warnings=["BE 存活 2/3，低于预警线 100%"]),
    ])
    html = render_html(_empty_report(), db_report=db_report, trend_history=history)
    # 只截趋势对比区：健康总结里也有「个目标」，整页断言会假红（V2 起页脚已无此串）。
    section = html.split('<div class="trend-section">', 1)[1].split('<div class="body">', 1)[0]
    assert "个目标" not in section, f"趋势区凭空写了目标数变化：{section}"
    assert "数据库巡检新增" not in section and "数据库巡检减少" not in section


# ==================== 主机巡检：项目页一键采集全部已启用主机（EDIT_PROJECT） ====================
#
# 形态（用户拍板）：点一下 = 对**全部已启用**主机采一轮 14 个 OS 指标（不能挑主机，挑主机去
# `/monitoring/collect`）；卡片摘要 = 上次采集时间 + 成功/失败台数；权限 = 与既有采集一致
# （EDIT_PROJECT，即项目管理员）。
#
# "成功台数"只能落在**已落库的事实**上：`host_metrics` 只存成功的指标（失败指标不落库），
# 所以口径是"该项目已启用主机里，最近一次采集写下了全部 14 个指标的有几台"——
# 主机级的失败明细不在这里（点「采集详情」去采集页看）。


def _grant_project_admin_to(server_app, username: str, slug: str) -> None:
    conn = db.connect(paths.db_file())
    try:
        user = users_dao.get_by_username(conn, username)
        grants.grant(conn, user_id=user.id, project_id=slug, role_code="project_admin")
    finally:
        conn.close()


def _fake_host_collector(hosts, credentials_by_ip, **kwargs):
    """假采集器：每台主机返回 14 条成功指标（**绝不真连 SSH**）。"""
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, MetricResult

    return {
        host.ip: [
            MetricResult(ip=host.ip, metric=spec.name, value=1.0, text_value=None)
            for spec in COLLECTION_COMMANDS
        ]
        for host in hosts
    }


def _add_host(server_app, slug: str, ip: str = "10.0.0.11") -> str:
    """在 **server_app 的库**里加一台**已启用**主机（`upsert_asset` 建的行默认 enabled=1）。

    `route_world` 刻意不配主机（见夹具说明），所以主机巡检的用例自己造。
    """
    from iims_server.dao import host_monitor as host_dao

    conn = db.connect(paths.db_file())
    try:
        host_dao.upsert_asset(all_scope(), conn, slug, ip, "应用服务器", "腾讯云", "")
    finally:
        conn.close()
    return ip


def _set_project_ssh_credential(server_app, slug: str, *, password: str = "fake-ssh-pw") -> None:
    """给项目配一条**项目级** SSH 凭据（`credential=master_key=None` 时按现值读密钥）。

    不连真 SSH：这里的凭据只是让 `collect_hosts` 能过"凭据装载"这一关，采集器本身被换成了
    假实现（`collect_all_hosts`）。
    """
    from iims_server import secretstore
    from iims_server.dao import host_monitor as host_dao

    conn = db.connect(paths.db_file())
    try:
        host_dao.upsert_credential(
            all_scope(), conn, slug, username="root", password=password, key_path=None,
            master_key=secretstore.load_master_key(),
        )
    finally:
        conn.close()


def _put_host_metric(server_app, slug: str, ip: str, *, at: str, metric: str = "cpu_usage") -> None:
    """直接写一行原始指标（造"上次采集"的时间戳，用于摘要口径测试）。"""
    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "INSERT INTO host_metrics(scope, ip, metric, value, text_value, collected_at) "
            "VALUES (?,?,?,?,?,?)",
            (slug, ip, metric, 1.0, None, at),
        )
        conn.commit()
    finally:
        conn.close()


def test_host_collect_now_collects_all_enabled_hosts(
    server_client, server_app, route_world, monkeypatch
):
    """POST /monitoring/collect-all → 303 到采集页，并给全部已启用主机各落 14 个指标。"""
    from iims_server import host_collect
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS

    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    _add_host(server_app, slug)
    _set_project_ssh_credential(server_app, slug)
    monkeypatch.setattr(host_collect, "collect_all_hosts", _fake_host_collector)
    token = _login(server_client, "alice")

    resp = server_client.post(
        f"/projects/{slug}/monitoring/collect-all",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    location = resp.headers["location"]
    assert location.startswith(f"/projects/{slug}/monitoring/collect"), location

    conn = db.connect(paths.db_file())
    try:
        rows = conn.execute(
            "SELECT ip, COUNT(*) AS n FROM host_metrics WHERE scope=? GROUP BY ip ORDER BY ip",
            (slug,),
        ).fetchall()
    finally:
        conn.close()
    assert {r["ip"]: r["n"] for r in rows} == {"10.0.0.11": len(COLLECTION_COMMANDS)}, (
        f"采集落库不对：{dict(rows)}"
    )


def test_host_collect_now_redirects_with_credential_error(
    server_client, server_app, route_world
):
    """凭据不可用 → 303 带**中文原因**去采集页，而不是 500、也不是静默成功。"""
    from iims_server import secretstore

    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)

    _add_host(server_app, slug)
    _set_project_ssh_credential(server_app, slug)
    # 把项目级凭据的密文锯坏（AAD/密文不匹配 ⇒ 解不开）
    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "UPDATE host_credential SET password_enc='v1.bogus' WHERE scope=?", (slug,)
        )
        conn.execute("DELETE FROM host_credential_override WHERE scope=?", (slug,))
        conn.commit()
    finally:
        conn.close()
    assert secretstore is not None  # 保持 import 有意义（本用例改的就是密文）

    token = _login(server_client, "alice")
    resp = server_client.post(
        f"/projects/{slug}/monitoring/collect-all",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert "error=" in resp.headers["location"], resp.headers["location"]

    page = server_client.get(resp.headers["location"])
    assert page.status_code == 200
    assert "凭据" in page.text, "采集页没显示出凭据原因"


def test_host_collect_now_requires_edit_project(
    server_client, server_app, route_world
):
    """viewer（有 VIEW_REPORTS、无 EDIT_PROJECT）打一键采集 → 404。

    刻意用 **viewer 而不是 outsider** 也要能过：`_REQUIRE_EDIT` 的能力校验发生在
    scope 之前，所以两者都是 404；但这条用例真正想钉的是"viewer 不被放行"。
    """
    slug = route_world["alpha_slug"]
    _grant_viewer_to(server_app, "carol", slug)
    token = _login(server_client, "carol")

    resp = server_client.post(
        f"/projects/{slug}/monitoring/collect-all",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 404, resp.text


def test_host_collect_now_without_csrf_is_rejected(
    server_client, server_app, route_world
):
    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")
    resp = server_client.post(
        f"/projects/{slug}/monitoring/collect-all", data={}, follow_redirects=False
    )
    assert resp.status_code == 400, resp.text


def test_project_page_shows_host_summary(server_client, server_app, route_world):
    """卡片摘要：上次采集时间 + 成功台数（按"已启用主机最近一次是否采全 14 个指标"算）。"""
    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    _add_host(server_app, slug)
    # 那台已启用主机只写 3 个指标 ⇒ "未能采全"
    for metric in ("cpu_usage", "mem_usage", "disk_usage"):
        _put_host_metric(server_app, slug, "10.0.0.11", at="2026-09-18T09:30:00+08:00", metric=metric)

    _login(server_client, "alice")
    html = server_client.get(f"/projects/{slug}").text
    assert "主机巡检" in html
    assert "上次采集" in html and "2026-09-18" in html
    assert "成功 0 台" in html and "未能采全 1 台" in html


def test_host_card_hidden_without_edit_project(server_client, server_app, route_world):
    """没有 EDIT_PROJECT（viewer）→ 卡片仍在（含摘要），但不渲染采集按钮。"""
    slug = route_world["alpha_slug"]
    _grant_viewer_to(server_app, "carol", slug)
    _login(server_client, "carol")

    html = server_client.get(f"/projects/{slug}").text
    assert "主机巡检" in html
    assert f"/projects/{slug}/monitoring/collect-all" not in html
    assert "没有主机采集权限" in html


# ==================== 历史报告只读页（v1.0 S5 收尾） ====================
#
# 桌面端历史报告的位置是 `reports/<slug>/<项目名>_<日期>.html`（与 v1.0 §10 的迁移路径一致：
# 整目录拷过来即可）。服务端此前没有任何"列历史报告"的入口，这一组钉住它。


def _archived_report(slug: str, name: str, text: str = "<html><body>历史报告</body></html>"):
    """在项目报告目录里放一份历史报告文件，返回相对路径。"""
    path = paths.reports_dir() / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return f"reports/{slug}/{name}"


def test_history_page_no_longer_lists_dated_reports(
    server_client, server_app, route_world
):
    """2026-12-07 起「按日归档报告」整段从巡检历史页移除（文件与下载口仍在）。"""
    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    _archived_report(slug, "甲项目_2026-09-17.html")
    _archived_report(slug, "2026-09-16.html")

    _login(server_client, "alice")
    resp = server_client.get(f"/projects/{slug}/reports")
    assert resp.status_code == 200, resp.text
    assert "巡检历史" in resp.text and "巡检轮次" in resp.text
    assert "按日归档报告" not in resp.text
    assert "甲项目_2026-09-17.html" not in resp.text
    assert "2026-09-16.html" not in resp.text
    # 下载口没删：老报告仍可按文件名取（守卫见下面的 HTTP 用例）
    assert server_client.get(
        f"/projects/{slug}/reports/{quote('甲项目_2026-09-17.html')}"
    ).status_code == 200


def test_historical_reports_page_is_empty_for_a_fresh_project(
    server_client, server_app, route_world
):
    """一个报告都没有 ⇒ 200 + 中文空态（不是 404、不是 500）。"""
    slug = route_world["beta_slug"]
    _grant_project_admin_to(server_app, "bob", slug)
    _login(server_client, "bob")

    resp = server_client.get(f"/projects/{slug}/reports")
    assert resp.status_code == 200
    assert "没有巡检轮次" in resp.text


def test_historical_report_download_serves_the_file(server_client, server_app, route_world):
    """按文件名下载历史报告：200 + 自包含 HTML + 附件名。"""
    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    _archived_report(slug, "甲项目_2026-09-17.html", "<html><body>ARCHIVED-MARK</body></html>")

    _login(server_client, "alice")
    resp = server_client.get(f"/projects/{slug}/reports/%E7%94%B2%E9%A1%B9%E7%9B%AE_2026-09-17.html")
    assert resp.status_code == 200, resp.text
    assert "ARCHIVED-MARK" in resp.text
    assert ".html" in resp.headers["content-disposition"]


def test_historical_report_download_refuses_escaping_paths(
    server_client, server_app, route_world
):
    """路径穿越/不存在的文件名一律 404 —— 但**不是**包含性校验的举证。

    这条钉的是**本层**的事实：这个 URL 拿不到报告目录之外的内容。真正先挡下它的是**路由段
    匹配**（`%2F` 在进路由前被解码成 `/`、`.` 段被规范化，多出的路径段让 `{filename}` 不匹配，
    404 是路由给出的，守卫收到的永远不是越界路径；普通文件名如 `不存在.html` 反而**会**让
    守卫被调用一次）。包含性校验本身的举证在
    `tests/test_server_report_preview.py::test_contained_report_file_rejects_escape_and_directories`
    （直接钉函数，越界向量指向真实存在的文件）与
    `::test_run_report_download_refuses_an_escaping_report_path`（轮次报告口，唯一能**带着越界
    路径**走到守卫的 HTTP 入口）。防御纵深仍值得保留：路由层哪天放宽了，文件层还在。
    """
    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    outside = paths.data_dir() / "secret.txt"
    outside.write_text("TOP-SECRET", encoding="utf-8")

    _login(server_client, "alice")
    for name in ("../secret.txt", "..%2Fsecret.txt", "sub/../../secret.txt", "不存在.html"):
        resp = server_client.get(f"/projects/{slug}/reports/{name}")
        assert resp.status_code == 404, f"{name} 没被挡：{resp.status_code}"
        assert "TOP-SECRET" not in resp.text


def test_historical_reports_page_requires_view_reports(
    server_client, server_app, route_world
):
    """**可见**项目但角色不够 / 不可见项目 → 404（与其它项目页同口径）。

    刻意用 viewer（看得见项目、有 `VIEW_REPORTS` ⇒ 应当 200）+ bob（看不见 alpha ⇒ 404），
    两条都钉住；如果只测"bob 打 alpha"，路由就算没实现也是 404，等于假绿。
    """
    slug = route_world["alpha_slug"]
    _grant_viewer_to(server_app, "carol", slug)
    _login(server_client, "carol")
    assert server_client.get(f"/projects/{slug}/reports").status_code == 200, (
        "viewer 有 VIEW_REPORTS，历史报告页应当可看"
    )

    _login(server_client, "bob")
    assert server_client.get(f"/projects/{slug}/reports").status_code == 404


# ==================== 巡检历史页：轮次表 + 按日筛选（2026-11-21） ====================
#
# 「历史报告」页升级为「巡检历史」：巡检轮次表（全部终态）+ 批量归档，共用 ?day= 筛选。
# 2026-12-07 起「按日归档报告」整段从本页移除；默认不显示已归档轮次。


def _seed_history_run(slug: str, *, status: str, started_at: str) -> int:
    """在 **server_app 的库**里造一行指定日期的轮次（巡检历史页用例的数据底座）。

    路由用例连的是 ``server_app`` 夹具那套库（与 DAO 用例的 ``server_conn`` 不是同一个），
    所以这里单独开连接；``_seed_completed_run`` 的触发者 user 走 ``INSERT OR IGNORE``，
    在这个库上同样幂等。
    """
    conn = db.connect(paths.db_file())
    try:
        return _seed_completed_run(conn, slug, status=status, started_at=started_at)
    finally:
        conn.close()


def test_inspection_runs_list_history_runs_all_statuses_and_day_window(
    server_conn, server_project,
):
    """``list_history_runs``：全部状态 + ``day`` 的左闭右开窗口。

    两条轮次跨午夜（23:59:59 / 次日 00:00:01）——窗口端点差一秒都不行；
    倒序按 ``started_at DESC, id DESC``（与 ``latest_completed`` 同款破并列口径）。
    """
    ok_id = _seed_completed_run(
        server_conn, server_project.slug, status="ok",
        started_at="2026-11-18T23:59:59+08:00",
    )
    skip_id = _seed_completed_run(
        server_conn, server_project.slug, status="skipped",
        started_at="2026-11-19T00:00:01+08:00",
    )

    all_runs = runs_dao.list_history_runs(
        all_scope(), server_project.slug, conn=server_conn,
    )
    ids = [row["id"] for row in all_runs]
    assert ok_id in ids and skip_id in ids, "skipped 轮也是历史，不能被滤掉"
    assert ids.index(skip_id) < ids.index(ok_id), "倒序：晚开始的在前"

    assert [row["id"] for row in runs_dao.list_history_runs(
        all_scope(), server_project.slug, day="2026-11-18", conn=server_conn,
    )] == [ok_id]
    assert [row["id"] for row in runs_dao.list_history_runs(
        all_scope(), server_project.slug, day="2026-11-19", conn=server_conn,
    )] == [skip_id]


def test_history_page_lists_runs_of_all_statuses(server_client, server_app, route_world):
    """巡检历史页的轮次表列**全部状态**的轮次（被跳过的也是历史，不能只看 ok/fail）。

    对照：首页「最近巡检动态」与趋势接口走 ``recent_completed_runs``（只取 ok/fail）；
    历史页走 ``list_history_runs``，两个口径刻意不同。ok 轮给「报告」链接、
    skipped 轮只给「详情」——下载口对 skipped 本来就是 404，不给死链。
    """
    slug = route_world["alpha_slug"]
    ok_id = _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    skipped_id = _seed_history_run(
        slug, status="skipped", started_at="2026-11-19T09:00:00+08:00",
    )
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    # 默认只查近 7 天，这两轮是历史日期 ⇒ 显式切「全部」
    resp = server_client.get(f"/projects/{slug}/reports?range=all")
    assert resp.status_code == 200, resp.text
    assert "巡检轮次" in resp.text
    # 两轮都在且倒序（晚开始的在前）；href 带引号断言，避免 run id 互为前缀时误命中
    assert resp.text.index(f'href="/runs/{skipped_id}"') < resp.text.index(
        f'href="/runs/{ok_id}"'
    )
    assert "已跳过" in resp.text
    assert f"/runs/{ok_id}/report/preview" in resp.text
    assert f"/runs/{skipped_id}/report/preview" not in resp.text


def test_history_page_day_filter_shows_only_that_day(server_client, server_app, route_world):
    """``?day=YYYY-MM-DD`` 只看那天的巡检轮次，输入框回填选中日期。"""
    slug = route_world["alpha_slug"]
    ok_id = _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    skipped_id = _seed_history_run(
        slug, status="skipped", started_at="2026-11-19T09:00:00+08:00",
    )
    _archived_report(slug, "甲项目_2026-11-18.html")
    _archived_report(slug, "甲项目_2026-11-19.html")
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    resp = server_client.get(f"/projects/{slug}/reports?day=2026-11-18")
    assert resp.status_code == 200, resp.text
    assert f'href="/runs/{ok_id}"' in resp.text
    assert f'href="/runs/{skipped_id}"' not in resp.text, "别天的轮次不该出现"
    assert "甲项目_2026-11-18.html" not in resp.text, "按日归档报告段已移除"
    assert "甲项目_2026-11-19.html" not in resp.text
    assert 'name="day" value="2026-11-18"' in resp.text, "输入框应回填筛选日期"


def test_history_day_invalid_falls_back_to_range(server_client, server_app, route_world):
    """``?day=`` 坏值不 500、也不静默变成别的日子——回落查询时间筛选，输入框按范围回填。"""
    slug = route_world["alpha_slug"]
    ok_id = _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    skipped_id = _seed_history_run(
        slug, status="skipped", started_at="2026-11-19T09:00:00+08:00",
    )
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    resp = server_client.get(f"/projects/{slug}/reports?range=all&day=not-a-date")
    assert resp.status_code == 200, resp.text
    assert f'href="/runs/{ok_id}"' in resp.text
    assert f'href="/runs/{skipped_id}"' in resp.text
    assert 'name="day" value=""' in resp.text
    assert 'value="all" selected' in resp.text


# ---------- 查询时间 / 分页（2026-12-07） ------------------------------------------


def test_history_count_and_offset_share_the_same_filter(server_conn, server_project):
    """分页总数与分页行必须共用一套过滤条件（近 N 天 + 归档排除）。"""
    from datetime import datetime, timedelta

    slug = server_project.slug
    today = datetime.now().astimezone().date()
    recent_id = _seed_completed_run(
        server_conn, slug, started_at=f"{today - timedelta(days=1)}T08:00:00+08:00",
    )
    _seed_completed_run(
        server_conn, slug, started_at=f"{today - timedelta(days=10)}T08:00:00+08:00",
    )
    start = (today - timedelta(days=7)).isoformat()
    assert runs_dao.count_history_runs(
        all_scope(), server_conn, slug, start_date=start
    ) == 1
    assert [r["id"] for r in runs_dao.list_history_runs(
        all_scope(), slug, conn=server_conn, start_date=start, limit=1, offset=0,
    )] == [recent_id]
    assert runs_dao.list_history_runs(
        all_scope(), slug, conn=server_conn, start_date=start, limit=1, offset=1
    ) == []


def test_history_page_defaults_to_last_seven_days(server_client, server_app, route_world):
    """默认「近 7 天」：日期框回填今天 -7 天，更早的轮次不出现。"""
    from datetime import datetime, timedelta

    slug = route_world["alpha_slug"]
    today = datetime.now().astimezone().date()
    recent_id = _seed_history_run(
        slug, status="ok", started_at=f"{today}T08:00:00+08:00",
    )
    old_id = _seed_history_run(
        slug, status="ok", started_at=f"{today - timedelta(days=10)}T08:00:00+08:00",
    )
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    resp = server_client.get(f"/projects/{slug}/reports")
    assert resp.status_code == 200, resp.text
    assert f'href="/runs/{recent_id}"' in resp.text
    assert f'href="/runs/{old_id}"' not in resp.text
    assert f'name="day" value="{(today - timedelta(days=7)).isoformat()}"' in resp.text
    assert 'value="7d" selected' in resp.text

    all_page = server_client.get(f"/projects/{slug}/reports?range=all").text
    assert f'href="/runs/{recent_id}"' in all_page
    assert f'href="/runs/{old_id}"' in all_page


def test_history_page_pagination(server_client, server_app, route_world):
    """``page_size=1``：共 3 页，第二页显示第二新的轮次，筛选参数随翻页保留。"""
    from datetime import datetime, timedelta

    slug = route_world["alpha_slug"]
    today = datetime.now().astimezone().date()
    ids = [
        _seed_history_run(
            slug, status="ok",
            started_at=f"{today - timedelta(days=i)}T08:00:00+08:00",
        )
        for i in range(3)
    ]
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    first = server_client.get(
        f"/projects/{slug}/reports?range=all&page_size=1"
    ).text
    assert "第 1 / 3 页（共 3 轮）" in first
    assert f'href="/runs/{ids[0]}"' in first
    assert f'href="/runs/{ids[1]}"' not in first
    assert 'page=2' in first
    assert 'range=all' in first and 'page_size=1' in first

    second = server_client.get(
        f"/projects/{slug}/reports?range=all&page_size=1&page=2"
    ).text
    assert "第 2 / 3 页（共 3 轮）" in second
    assert f'href="/runs/{ids[1]}"' in second
    assert f'href="/runs/{ids[0]}"' not in second


# ---------- 批量归档（2026-12-07） -------------------------------------------------


def test_archive_batch_runsDao_counts_only_final_states(server_conn, server_project):
    """终态行才归档；运行中 / 已归档 / 跨项目 id 不计数，默认历史列表隐藏归档行。"""
    slug = server_project.slug
    ok_id = _seed_completed_run(server_conn, slug, status="ok")
    fail_id = _seed_completed_run(server_conn, slug, status="fail")
    running_id = runs_dao.create(
        slug=slug, kind="http", triggered_by=_seed_user(server_conn).username,
        conn=server_conn,
    )
    assert runs_dao.archive_batch(
        all_scope(), server_conn, slug, [ok_id, fail_id, ok_id, running_id, 99999]
    ) == 2
    assert runs_dao.get(all_scope(), running_id, conn=server_conn)["status"] == "running"

    ids = [row["id"] for row in runs_dao.list_history_runs(
        all_scope(), slug, conn=server_conn,
    )]
    assert ok_id not in ids and fail_id not in ids and running_id in ids
    shown = [row["id"] for row in runs_dao.list_history_runs(
        all_scope(), slug, conn=server_conn, include_archived=True,
    )]
    assert ok_id in shown and fail_id in shown
    assert runs_dao.archive_batch(
        all_scope(), server_conn, slug, [ok_id, fail_id]
    ) == 0, "重复归档不应再计数"


def test_history_page_batch_archive_ui_and_flow(
    server_client, server_app, route_world
):
    """全选控件 + 批量归档落库/审计 + 默认隐藏、勾选显示已归档可见。"""
    slug = route_world["alpha_slug"]
    ok_id = _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    skipped_id = _seed_history_run(
        slug, status="skipped", started_at="2026-11-19T09:00:00+08:00",
    )
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")
    page = server_client.get(f"/projects/{slug}/reports?range=all")
    assert 'id="checkAll"' in page.text and 'id="selectedCount"' in page.text
    assert "批量归档" in page.text and "/reports/archive-batch" in page.text
    # 字段名必须与路由 run_ids 逐字一致，否则浏览器提交空列表只回 flash（避坑 24）
    assert 'name="run_ids"' in page.text
    assert f'value="{ok_id}"' in page.text and f'value="{skipped_id}"' in page.text

    resp = server_client.post(
        f"/projects/{slug}/reports/archive-batch",
        data={"csrf_token": extract_csrf(page.text), "run_ids": [ok_id, skipped_id, ok_id]},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    conn = db.connect(paths.db_file())
    try:
        statuses = [
            runs_dao.get(all_scope(), run_id, conn=conn)["status"]
            for run_id in (ok_id, skipped_id)
        ]
        actions = [
            row["action"] for row in conn.execute(
                "SELECT action FROM audit_log WHERE project_id = ? ORDER BY id", (slug,)
            ).fetchall()
        ]
    finally:
        conn.close()
    assert statuses == ["archived", "archived"]
    assert actions[-1] == "archive_runs_batch"

    listed = server_client.get(f"/projects/{slug}/reports").text
    assert f'href="/runs/{ok_id}"' not in listed
    assert f'href="/runs/{skipped_id}"' not in listed
    shown = server_client.get(f"/projects/{slug}/reports?range=all&show_archived=1").text
    assert f'href="/runs/{ok_id}"' in shown and "已归档" in shown
    assert 'name="show_archived" value="1" checked' in shown


def test_history_page_archive_rejects_viewer(server_client, server_app, route_world):
    slug = route_world["alpha_slug"]
    run_id = _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    _grant_viewer_to(server_app, "carol", slug)
    _login(server_client, "carol")
    page = server_client.get(f"/projects/{slug}/reports")
    assert page.status_code == 200
    assert "批量归档" not in page.text and 'id="checkAll"' not in page.text
    assert 'name="run_ids"' not in page.text
    resp = server_client.post(
        f"/projects/{slug}/reports/archive-batch",
        data={"run_ids": [run_id]}, follow_redirects=False,
    )
    assert resp.status_code == 404


def test_history_day_without_match_says_so(server_client, server_app, route_world):
    """筛了但没有那天的数据 → 中文空态（不是空白表、不是 500）。"""
    slug = route_world["alpha_slug"]
    _seed_history_run(slug, status="ok", started_at="2026-11-18T08:00:00+08:00")
    _archived_report(slug, "甲项目_2026-11-18.html")
    _grant_project_admin_to(server_app, "alice", slug)
    _login(server_client, "alice")

    resp = server_client.get(f"/projects/{slug}/reports?day=2026-11-01")
    assert resp.status_code == 200, resp.text
    assert "该日期没有巡检轮次" in resp.text
    assert "按日归档报告" not in resp.text


def test_route_reports_trend_returns_history_json(server_client, server_app, route_world):
    """GET /projects/{id}/reports/trend 返回最近 10 次巡检的 JSON 摘要。

    响应形状：``{"current": {}, "history": [...]}``（``current`` 由执行器在生成报告时填，
    路由层只负责把 ``history`` 查出来）。
    """
    from iims_server.dao import inspection_runs as runs_dao

    slug = route_world["alpha_slug"]
    _grant_project_admin_to(server_app, "alice", slug)
    # 顺手塞两条「已完成」轮次，确保 ``history`` 不是空数组
    # 第二条用 ``id DESC`` 排在前面（DAO 的 ORDER BY：``started_at DESC, id DESC``），
    # 所以后插的 id 更大的那条返回在 ``history[0]``。
    conn = db.connect(paths.db_file())
    try:
        ok_id = runs_dao.create(slug=slug, kind="http", triggered_by="alice", conn=conn)
        fail_id = runs_dao.create(slug=slug, kind="http", triggered_by="alice", conn=conn)
        conn.execute(
            "UPDATE inspection_run SET status=?, "
            "finished_at='2026-09-18T10:00:00+08:00' WHERE id=?",
            ("ok", ok_id),
        )
        conn.execute(
            "UPDATE inspection_run SET status=?, "
            "finished_at='2026-09-18T11:00:00+08:00' WHERE id=?",
            ("fail", fail_id),
        )
        conn.commit()
    finally:
        conn.close()

    _login(server_client, "alice")
    resp = server_client.get(f"/projects/{slug}/reports/trend")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "current" in data
    assert "history" in data
    assert isinstance(data["history"], list)
    # 至少能拿出我们刚才塞的那两条（按 started_at DESC, id DESC 排序）
    assert len(data["history"]) == 2
    assert data["history"][0]["id"] == fail_id  # 后插的 fail_id 排在前
    assert data["history"][0]["status"] == "fail"
    assert data["history"][1]["id"] == ok_id
    assert data["history"][1]["status"] == "ok"
    # 这两条是**旧数据回退**：raw SQL 造的轮次一条 item_result 都没有，只能按 status
    # 粗粒度映射（`*_total` 记 1），不许变成"0 个目标、0 个失败"。
    assert data["history"][0]["http_fail"] == 1
    assert data["history"][0]["http_ok"] == 0
    assert data["history"][0]["http_total"] == 1
    assert data["history"][1]["http_ok"] == 1
    assert data["history"][1]["http_total"] == 1


def test_loaded_db_instances_carry_id_for_archive(server_conn, server_project):
    """守卫：``_load_items`` 产出的 core 实例必须带 DAO 行的 id。

    回归背景（2026-11-22 发现）：``as_core_instance`` 转换会丢掉 DAO 行的 id
    （core ``DbInstance`` 无此字段），而 ``_db_instance_detail`` 落进 detail_json 的
    ``instance.id`` 是 ``slow_sql_history.archive_entries()`` 与周报趋势
    ``_build_db_trends`` 的关联键——缺了它这两条路径**静默跳过所有行**
    （症状：``slow_sql_history`` 自建库以来一直为空，慢 SQL 页面永远空页，
    且无任何告警或日志）。此前测试全绿，是因为测试直接手写 detail_json 的
    理想形状（``"instance": {"id": ...}``），与真实落库形状脱节——本用例钉住
    **真实链路**（DAO → _load_items → _result_row）的形状。
    """
    from types import SimpleNamespace

    from iims_server.core import secrets as core_secrets
    from iims_server import executor, paths as server_paths
    from iims_server.dao import instances as instances_dao
    from iims_server.dao.scope import all_scope

    core_secrets.write_key(
        server_paths.secret_key_file(), core_secrets.generate_key()
    )
    master_key = core_secrets.load_key(server_paths.secret_key_file())
    inst = instances_dao.create(
        all_scope(), server_conn, server_project.slug,
        name="MySQL-订单库", kind="mysql", host="10.0.0.9", port=3306,
        username="insp", password="pw", database="shop", timeout_seconds=3.0,
        enabled=True, note="", master_key=master_key,
    )

    items = executor._load_items(server_project.slug, "db", server_conn)
    assert len(items) == 1
    assert getattr(items[0], "id", None) == inst.id, (
        "_load_items 产出的 core 实例必须带 DAO 行 id（归档 / 周报趋势的关联键）"
    )

    check = SimpleNamespace(
        instance=items[0], verdict="ok", elapsed_ms=12.0, version="8.0.36",
        metrics={}, warnings=[], messages=[], slow_queries=[],
        prometheus_metrics={}, log_errors=[], table_stats=[],
        table_stats_total=None,
    )
    row = executor._result_row("db", check, 0)
    detail = row["detail"]
    assert detail["instance"]["id"] == inst.id, (
        "item_result.detail_json 的 instance.id 必须非空，"
        "否则 archive_entries / _build_db_trends 会静默跳过全部行"
    )


# ==================== 实时明细进度（2026-11-22，docs/_archive/2026-12-21-process/prompts/
# 2026-11-22-inspection-item-progress-prompt.md）====================
#
# 逐项明细进度只住内存（`executor._RUN_PROGRESS`，D1）：运行中经
# `/runs/{id}/status.json` 出去（旧键形状不变），终态由详情页从 `item_result`
# 渲染同一形状。本节钉：roster 口径 / 回调语义 / 中途推进 / 清理 / 转义 / DAO。


class _RosterItem:
    """明细注册表用例的最小 item 替身：`register_roster` 只读 name / enabled。"""

    def __init__(self, name: str, enabled: bool = True):
        self.name = name
        self.enabled = enabled


def _make_progress(server_conn, server_project):
    """造一行 running 轮次 + 挂在它上面的 `_Progress`（不真跑 worker）。"""
    run_id = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=_seed_user(server_conn).username, conn=server_conn,
    )
    return run_id, executor._Progress(run_id, server_conn)


def _await_registry_cleared(run_id: int, *, timeout: float = 3.0) -> None:
    """等 worker 的 finally 把注册表条目 pop 掉（终态落库与清理有毫秒级窗口）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if executor.live_progress(run_id) is None:
            return
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 终态后注册表条目未被清理（泄漏）")


def test_progress_registry_roster_counts_enabled_only(server_conn, server_project):
    """D8 口径：roster 只登记 enabled 项；停用项计入 disabled_count、不进清单。

    早先 `set_total` 传 `len(http_items) + len(db_items)`（含停用），与引擎回调的
    total（只数 enabled）对不上；现在两口径合一，停用数量单独展示。
    """
    run_id, progress = _make_progress(server_conn, server_project)
    total = progress.register_roster(
        [_RosterItem("t-ok"), _RosterItem("t-off", enabled=False)],
        [_RosterItem("d-ok")],
    )
    assert total == 2, "total 只数 enabled（与引擎回调口径一致）"
    snap = progress.snapshot()
    assert snap["total"] == 2
    assert snap["disabled_count"] == 1
    assert [(it["kind"], it["name"]) for it in snap["items"]] == [
        ("http", "t-ok"), ("db", "d-ok"),
    ], "清单顺序 = 应用在前、数据库在后；停用项不进清单"
    row = runs_dao.get(internal_scope(), run_id, conn=server_conn)
    assert (row["progress_done"], row["progress_total"]) == (0, 2), "0/N 已写库"


def test_progress_registry_records_verdicts_elapsed_and_phase(
    server_conn, server_project,
):
    """回调只认 check（忽略回调 done/total，D4）；两态流转 + 阶段随快照出。"""
    from iims_server.core.db_models import DbCheck
    from iims_server.core.models import TargetCheck

    _, progress = _make_progress(server_conn, server_project)
    progress.register_roster([_RosterItem("t1")], [_RosterItem("d1")])
    progress.set_phase("http")
    # 回调的 done/total 刻意给"错"的值：HTTP 与 DB 两引擎先后共用回调，
    # 这两个数字在合并场景语义已断裂，逐项进度只认 check 本身
    progress.callback(
        99, 1, TargetCheck(target=_RosterItem("t1"), verdict="ok", elapsed_ms=350.0)
    )
    progress.set_phase("db")
    progress.callback(
        1, 42, DbCheck(instance=_RosterItem("d1"), verdict="fail", elapsed_ms=1200.0)
    )
    snap = progress.snapshot()
    assert (snap["done"], snap["total"]) == (2, 2)
    assert snap["phase"] == "db"
    assert snap["phase_label"] == "数据库巡检"
    assert snap["items"][0]["state"] == "done"
    assert snap["items"][0]["verdict"] == "ok"
    assert snap["items"][0]["elapsed_ms"] == 350.0
    assert (snap["items"][1]["verdict"], snap["items"][1]["state"]) == ("fail", "done")
    progress.set_phase("host")
    # host 段的等待上限说明引用 AGENT_REPORT_WAIT_SECONDS 现算（不手抄数字）
    assert "90 秒" in progress.snapshot()["phase_label"]
    # 未知阶段键（不该出现）：标签空串，不抛
    assert executor._phase_label("no-such-phase") == ""


def test_executor_disabled_items_never_reach_roster_total(
    server_conn, server_project, tmp_path, monkeypatch
):
    """端到端：`_load_items` 返回含停用项的清单，total 只数 enabled、终态 1/1。"""
    from iims_server.core.models import TargetCheck

    tester = _seed_user(server_conn)
    enabled_t = _FakeTarget()
    disabled_t = _FakeTarget()
    disabled_t.name = "t-disabled"
    disabled_t.enabled = False

    def fake_run_core(kind, items, should_stop, **kw):
        # 真引擎只巡检 enabled、不回调停用项——假引擎保持同一契约
        progress = kw.get("progress")
        enabled = [item for item in items if item.enabled]
        for index, item in enumerate(enabled, 1):
            progress.callback(
                index, len(enabled), TargetCheck(target=item, verdict="ok", elapsed_ms=10.0)
            )
        return _wrap(kind, _ok_report(enabled))

    monkeypatch.setattr(
        executor, "_load_items",
        lambda slug, kind, conn: [enabled_t, disabled_t] if kind == "http" else [],
    )
    monkeypatch.setattr(executor, "_run_core", fake_run_core)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "ok"
    assert (row["progress_done"], row["progress_total"]) == (1, 1), (
        "停用项不计入 total（早先 0/2→2/2 的口径已经修正）"
    )
    _await_registry_cleared(run_id)


def test_route_status_json_streams_live_items(server_client, route_world, monkeypatch):
    """运行中轮询：done/total 实时推进（修复"中途恒 0/N"）+ 明细/阶段新键在场。

    终态后回到旧形状（明细键整组消失——详情页从 item_result 渲染），且注册表清理。
    """
    from iims_server.core.models import TargetCheck

    entered, release = threading.Event(), threading.Event()
    target = _FakeTarget()

    def fake_run_core(kind, items, should_stop, **kw):
        progress = kw.get("progress")
        progress.set_phase("http")
        progress.callback(1, 1, TargetCheck(target=target, verdict="ok", elapsed_ms=50.0))
        entered.set()
        release.wait(timeout=5)
        return _wrap(kind, _ok_report(items))

    monkeypatch.setattr(
        executor, "_load_items",
        lambda slug, kind, conn: [target] if kind == "http" else [],
    )
    monkeypatch.setattr(executor, "_run_core", fake_run_core)
    token = _login(server_client, "alice")

    _, run_id = _start(server_client, route_world["alpha_slug"], "http", token)
    assert entered.wait(timeout=5), "假引擎没有进入运行中状态"

    payload = server_client.get(f"/runs/{run_id}/status.json").json()
    assert payload["status"] == "running"
    # 旧键形状不变，但运行中的计数以内存注册表为准——中途就要推进
    assert payload["done"] == 1 and payload["total"] == 1
    assert payload["kind"] == "http"
    assert payload["phase"] == "http" and payload["phase_label"] == "应用巡检"
    assert payload["disabled_count"] == 0
    assert payload["items"][0]["name"] == "t1"
    assert payload["items"][0]["state"] == "done"
    assert payload["items"][0]["verdict"] == "ok"

    # 详情页初始渲染：运行中的明细区直接来自注册表快照（JS 接手后同一形状）
    page = server_client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    assert 'id="progress-items-body"' in page.text
    assert "应用巡检 1 项 · 完成 1" in page.text

    release.set()
    final = _wait_done(server_client, run_id)
    assert final["status"] == "ok"
    # 终态：旧形状（done/total/kind 仍在），明细键整组消失
    assert final["done"] == final["total"] == 1
    assert "items" not in final and "phase" not in final
    _await_registry_cleared(run_id)


def test_executor_stop_cleans_progress_registry(server_conn, server_project, monkeypatch):
    """停止路径：注册表条目随 worker 收尾清理（stopped 轮次不留泄漏）。"""
    tester = _seed_user(server_conn)
    entered, release = threading.Event(), threading.Event()

    def fake_run_core(kind, items, should_stop, **kw):
        entered.set()
        release.wait(timeout=5)
        return _wrap(kind, _empty_report())

    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [_FakeTarget()])
    monkeypatch.setattr(executor, "_run_core", fake_run_core)

    run_id = executor.start_run(server_project.slug, "http", tester, conn=server_conn)
    assert entered.wait(timeout=5)
    assert executor.live_progress(run_id) is not None
    executor.request_stop(run_id, conn=server_conn, user=tester)
    release.set()
    row = _wait_status(run_id, server_conn)
    assert row["status"] == "stopped"
    _await_registry_cleared(run_id)


def test_run_detail_terminal_page_renders_item_detail(server_client, route_world):
    """终态轮次：详情页从 item_result 渲染逐项明细；恶意名称被转义（Jinja 自动转义）。"""
    from iims_server.dao import item_results as results_dao

    _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="fail")
    conn = db.connect(paths.db_file())
    try:
        results_dao.replace_for_run(
            run_id,
            [
                {
                    "kind": "http", "ordinal": 0,
                    "name": "<script>alert(1)</script>",
                    "system": "", "verdict": "fail", "elapsed_ms": 1234.0,
                    "detail": {},
                },
                {
                    "kind": "db", "ordinal": 0, "name": "订单库",
                    "system": "", "verdict": "ok", "elapsed_ms": 800.0,
                    "detail": {},
                },
            ],
            conn=conn,
        )
    finally:
        conn.close()

    page = server_client.get(f"/runs/{run_id}")
    assert page.status_code == 200
    assert "应用巡检 1 项 · 异常 1" in page.text
    assert "数据库巡检 1 项" in page.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text, "名称必须转义"
    assert "<script>alert(1)</script>" not in page.text
    assert "1.2s" in page.text, "耗时走 format_millis（1234ms → 1.2s）"
    assert 'id="progress-items-body"' not in page.text, "终态页没有轮询 JS 的挂载点"


def test_run_detail_skipped_and_old_runs_have_no_detail_section(
    server_client, route_world,
):
    """skipped / 老轮次（无逐项行）：明细区整段不出现，页面照常 200。"""
    _login(server_client, "alice")
    skipped = _seed_run(route_world["alpha_slug"], "alice", status="skipped")
    old_ok = _seed_run(route_world["alpha_slug"], "alice", status="ok")
    for run_id in (skipped, old_ok):
        page = server_client.get(f"/runs/{run_id}")
        assert page.status_code == 200
        assert "巡检明细" not in page.text


def test_inspection_runs_latest_running_returns_running_row(server_conn, server_project):
    """latest_running：只取 running 的最新一条；终态不算；scope 过滤走标准防御。"""
    from iims_server.dao.scope import for_projects

    tester = _seed_user(server_conn)
    finished = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=tester.username, conn=server_conn,
    )
    server_conn.execute(
        "UPDATE inspection_run SET status='ok' WHERE id=?", (finished,)
    )
    running = runs_dao.create(
        slug=server_project.slug, kind="http",
        triggered_by=tester.username, conn=server_conn,
    )
    server_conn.commit()
    row = runs_dao.latest_running(all_scope(), server_project.slug, conn=server_conn)
    assert row is not None and row["id"] == running
    server_conn.execute(
        "UPDATE inspection_run SET status='fail' WHERE id=?", (running,)
    )
    server_conn.commit()
    assert runs_dao.latest_running(
        all_scope(), server_project.slug, conn=server_conn
    ) is None
    with pytest.raises(PermissionError):
        runs_dao.latest_running(
            for_projects(["some-other-slug"]), server_project.slug, conn=server_conn,
        )


def test_project_page_shows_running_banner_for_admin(
    server_client, route_world, monkeypatch
):
    """该项目有 running 轮次时：一键巡检卡片显示"正在巡检 → 查看明细进度"，不给提交按钮。"""
    _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="running")
    # ``_seed_run`` 造的是孤儿行；卡片只在 ``executor.can_stop`` 为真时才钉成"正在巡检"，
    # 所以塞一个 Event 把它变成"真在跑"（孤儿行的反向断言见下一条用例）。
    monkeypatch.setitem(executor._stop_events, run_id, threading.Event())

    page = server_client.get(f"/projects/{route_world['alpha_slug']}")
    assert page.status_code == 200
    assert "正在巡检" in page.text
    assert "查看明细进度" in page.text
    assert f"/runs/{run_id}" in page.text
    assert 'class="btn primary">一键巡检</button>' not in page.text, (
        "running 期间不得再给提交按钮（全局并发 1，再点只会吃一个 skipped 行）"
    )

    # 该项目没有 running 轮次的项目：按钮照旧（乙项目，bob 视角）
    _login(server_client, "bob")
    page = server_client.get(f"/projects/{route_world['beta_slug']}")
    assert 'class="btn primary">一键巡检</button>' in page.text


def test_project_page_shows_start_button_for_orphan_running_run(
    server_client, route_world
):
    """孤儿 ``running`` 行不该把一键巡检卡片钉成"正在巡检"——全局执行锁其实空闲。

    用户实测现场：进程重启后库里留着 ``running`` 行，内存里没有执行器，项目页却照
    ``latest_running()`` 渲染"正在巡检 → 查看明细进度"并顶掉提交按钮；用户于是
    点不动（以为还在跑），而新一轮其实完全起得来。判据是"进程内有没有活动执行器"。
    """
    _login(server_client, "alice")
    run_id = _seed_run(route_world["alpha_slug"], "alice", status="running")
    # 先钉死"这是真孤儿"（两个测试库各自从 id=1 起，跨库同 id 可能撞上别的用例的条目）
    assert run_id not in executor._stop_events, "seed 出来的行不该有活动执行器"

    page = server_client.get(f"/projects/{route_world['alpha_slug']}")
    assert page.status_code == 200
    assert 'class="btn primary">一键巡检</button>' in page.text, (
        "孤儿 running 行下必须给回提交按钮（锁空闲，新一轮起得来）"
    )
    assert "正在巡检" not in page.text
