# tests/test_server_ops_todo.py
"""运维待办闭环（迁移 0029，设计 docs/designs/2026-11-13-ops-todo-closure-design.md）。

覆盖：DAO upsert / 状态机 / 部分唯一索引（AC1-AC3）、`sync_from_run` 各分区边界、
executor 集成（AC4：fail 轮次 → 待办自动生成 + 报告反链）、页面路由（AC5）。
全部离线（假引擎跑轮次，不碰真网络）。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from urllib.parse import unquote

import pytest

pytest.importorskip("fastapi")

from iims_server.core.db_models import DbCheck, DbInstance, DbInspectionReport  # noqa: E402
from iims_server.core.models import InspectionReport, Target, TargetCheck  # noqa: E402
from iims_server import (  # noqa: E402
    db,
    email_notify,
    executor,
    ops_todo_notify,
    paths,
)
from iims_server.dao import ops_todo as todos_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


def _fail_check(name: str, message: str = "连接超时") -> TargetCheck:
    return TargetCheck(
        target=Target(name=name, url=f"https://{name}.example.com"),
        verdict="fail",
        messages=[message],
    )


def _ok_report(checks: list[TargetCheck] | None = None) -> InspectionReport:
    now = datetime.now(timezone.utc)
    return InspectionReport(started_at=now, finished_at=now, checks=checks or [])


# ---------- AC1/AC2：DAO upsert 与部分唯一索引 --------------------------------------


class TestSyncFromRun:
    def test_upsert_same_key_updates_open_row(self, server_conn, server_project):
        """同键两轮 fail：仍一行未结，last_run 前进、认领人不动。"""
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 101,
            http_checks=_ok_report([_fail_check("门户", "超时")]),
        )
        todos_dao.claim(
            all_scope(), server_conn, server_project.slug, 1, user_id="u1"
        )
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 202,
            http_checks=_ok_report([_fail_check("门户", "仍然超时")]),
        )
        rows, total = todos_dao.list_todos(all_scope(), server_conn, server_project.slug)
        assert total == 1
        row = rows[0]
        assert row["status"] == "acknowledged" and row["claimed_by"] == "u1"
        assert row["last_run_id"] == 202 and row["first_run_id"] == 101
        assert "仍然超时" in row["detail"]

    def test_resolved_then_fail_creates_new_row(self, server_conn, server_project):
        """关闭后同一对象再 fail = 新一轮问题：新 pending 行，旧行不动。"""
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        todos_dao.resolve(
            all_scope(), server_conn, server_project.slug, 1,
            user_id="u1", note="已扩容",
        )
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 2,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        rows, total = todos_dao.list_todos(all_scope(), server_conn, server_project.slug)
        assert total == 2
        assert sorted(r["status"] for r in rows) == ["pending", "resolved"]
        new_row = next(r for r in rows if r["status"] == "pending")
        assert new_row["first_run_id"] == 2

    def test_all_partitions_collected(self, server_conn, server_project):
        """五个分区的 fail 都进待办；host 刻意不进（与整轮 verdict 口径一致）。"""
        inst = DbInstance(
            name="订单库", kind="mysql", host="127.0.0.1", port=3306,
            username="u", database="d", timeout_seconds=5.0,
        )
        db_report = DbInspectionReport(
            started_at=datetime.now(timezone.utc), finished_at=None,
            checks=[DbCheck(instance=inst, verdict="fail", messages=["连不上"])],
        )
        flink = [("订单链路", type("C", (), {"verdict": "fail"})(), None)]
        rocketmq = [("消息集群", type("C", (), {"verdict": "fail"})(), None)]
        k8s = [("生产集群", type("C", (), {"verdict": "fail"})(), None)]
        count, created = todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
            db_report=db_report,
            flink_results=flink, rocketmq_results=rocketmq, k8s_results=k8s,
        )
        assert count == 5 and len(created) == 5
        rows, _ = todos_dao.list_todos(all_scope(), server_conn, server_project.slug)
        assert {r["source_kind"] for r in rows} == set(todos_dao.SOURCE_KIND_LABELS)
        assert "连不上" in next(r for r in rows if r["source_kind"] == "db_instance")["detail"]

    def test_empty_run_no_rows(self, server_conn, server_project):
        assert todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report(),
        ) == (0, [])

    def test_partial_unique_index_blocks_duplicate_open_rows(self, server_conn, server_project):
        """并发兜底：同键两条未结行被部分唯一索引拒绝（AC2）。"""
        ts = "2026-11-13T10:00:00+08:00"
        server_conn.execute(
            "INSERT INTO ops_todo (project_id, source_kind, source_key, title, status,"
            " created_at, updated_at) VALUES (?, 'http_target', '门户', 't', 'pending', ?, ?)",
            (server_project.slug, ts, ts),
        )
        server_conn.commit()
        with pytest.raises(Exception):
            server_conn.execute(
                "INSERT INTO ops_todo (project_id, source_kind, source_key, title, status,"
                " created_at, updated_at) VALUES (?, 'http_target', '门户', 't',"
                " 'acknowledged', ?, ?)",
                (server_project.slug, ts, ts),
            )


# ---------- AC3：状态机与审计 --------------------------------------------------------


class TestStateMachine:
    def _make_todo(self, server_conn, server_project) -> int:
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        rows, _ = todos_dao.list_todos(all_scope(), server_conn, server_project.slug)
        return rows[0]["id"]

    def test_claim_then_resolve(self, server_conn, server_project):
        """状态机 + 落库字段；审计在路由层（见 TestTodosWeb.test_claim_and_resolve_flow_with_audit）。"""
        todo_id = self._make_todo(server_conn, server_project)
        assert todos_dao.claim(
            all_scope(), server_conn, server_project.slug, todo_id, user_id="u1"
        ) is True
        assert todos_dao.resolve(
            all_scope(), server_conn, server_project.slug, todo_id,
            user_id="u1", note="已处理",
        ) is True
        row = todos_dao.get(all_scope(), server_conn, server_project.slug, todo_id)
        assert row["resolve_note"] == "已处理" and row["resolved_by"] == "u1"

    def test_illegal_transitions_are_noop(self, server_conn, server_project):
        todo_id = self._make_todo(server_conn, server_project)
        # 已 pending 再认领一次（pending 状态下 claim 幂等？不——第二次仍是 pending→acknowledged，
        # 会成功并覆盖认领人；这里先 claim 再 claim：acknowledged 后 claim 必须 no-op）
        assert todos_dao.claim(
            all_scope(), server_conn, server_project.slug, todo_id, user_id="u1"
        ) is True
        assert todos_dao.claim(
            all_scope(), server_conn, server_project.slug, todo_id, user_id="u2"
        ) is False, "已认领的行不许换人（换人 = 关闭重开）"
        assert todos_dao.resolve(
            all_scope(), server_conn, server_project.slug, todo_id,
            user_id="u1", note="ok",
        ) is True
        assert todos_dao.resolve(
            all_scope(), server_conn, server_project.slug, todo_id,
            user_id="u1", note="再关一次",
        ) is False, "已关闭的行不许重复关闭"
        row = todos_dao.get(all_scope(), server_conn, server_project.slug, todo_id)
        assert row["resolve_note"] == "ok"

    def test_cross_project_is_noop(self, server_conn, server_project):
        todo_id = self._make_todo(server_conn, server_project)
        assert todos_dao.claim(
            all_scope(), server_conn, "另一个项目", todo_id, user_id="u1"
        ) is False
        assert todos_dao.get(
            all_scope(), server_conn, "另一个项目", todo_id
        ) is None


# ---------- 归档：默认过滤、幂等、归档后再失败 --------------------------------------


class TestArchive:
    def test_archive_batch_counts_only_real_changes(
        self, server_conn, server_project
    ):
        """批量归档：去重 + 跨项目 id 忽略 + 重复归档 no-op；默认列表不再出现。"""
        slug = server_project.slug
        for name in ("门户", "接口"):
            todos_dao.sync_from_run(
                all_scope(), server_conn, slug, 1,
                http_checks=_ok_report([_fail_check(name)]),
            )
        rows, _ = todos_dao.list_todos(all_scope(), server_conn, slug)
        ids = [r["id"] for r in rows]
        assert todos_dao.archive_batch(
            all_scope(), server_conn, slug, [*ids, ids[0], 99999]
        ) == 2

        default_rows, total = todos_dao.list_todos(all_scope(), server_conn, slug)
        assert (default_rows, total) == ([], 0)
        archived, total = todos_dao.list_todos(
            all_scope(), server_conn, slug, status="archived"
        )
        assert total == 2 and {r["id"] for r in archived} == set(ids)
        assert todos_dao.counts(all_scope(), server_conn, slug)["archived"] == 2
        assert todos_dao.archive_batch(
            all_scope(), server_conn, slug, ids
        ) == 0, "重复归档不应再计数"

    def test_fail_after_archive_creates_new_pending_row(
        self, server_conn, server_project
    ):
        """归档不是关闭：同键再 fail 必须插新 pending 行，不复活归档行。"""
        slug = server_project.slug
        todos_dao.sync_from_run(
            all_scope(), server_conn, slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        old_id = todos_dao.list_todos(all_scope(), server_conn, slug)[0][0]["id"]
        assert todos_dao.archive_batch(all_scope(), server_conn, slug, [old_id]) == 1
        todos_dao.sync_from_run(
            all_scope(), server_conn, slug, 2,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        rows, total = todos_dao.list_todos(all_scope(), server_conn, slug)
        assert total == 1 and rows[0]["status"] == "pending"
        assert rows[0]["id"] != old_id and rows[0]["first_run_id"] == 2

    def test_auto_close_skips_archived_row(self, server_conn, server_project):
        """归档行不该被巡检恢复流程自动关闭（否则 resolve_note 会被覆盖）。"""
        slug = server_project.slug
        todos_dao.sync_from_run(
            all_scope(), server_conn, slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        todo_id = todos_dao.list_todos(all_scope(), server_conn, slug)[0][0]["id"]
        todos_dao.archive_batch(all_scope(), server_conn, slug, [todo_id])
        todos_dao.sync_from_run(
            all_scope(), server_conn, slug, 2,
            http_checks=_ok_report([
                TargetCheck(
                    target=Target(name="门户", url="https://门户.example.com"),
                    verdict="ok",
                )
            ]),
        )
        row = todos_dao.get(all_scope(), server_conn, slug, todo_id)
        assert row["status"] == "archived" and row["resolve_note"] == ""


# ---------- AC4：executor 集成 -------------------------------------------------------

def _wait_status(run_id: int, conn, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT status FROM inspection_run WHERE id = ?", (run_id,)
        ).fetchone()
        if row is not None and row["status"] not in ("running",):
            return row
        time.sleep(0.05)
    raise AssertionError("轮次没有在时限内到达终态")


class TestExecutorIntegration:
    def test_fail_run_creates_todo_with_report_backlink(
        self, server_admin, monkeypatch
    ):
        """一轮含 HTTP fail 的巡检 → 待办自动生成，反链指向当轮 run（AC4）。

        `triggered_by` 有外键指向 **user.username**（不是 id），触发者必须真实存在
        （server_admin 夹具）。用例**只用 server_app 系夹具**（数据目录一致），
        项目自建、连接自开。
        """
        slug = _create_project()
        tester = server_admin[0].username

        def fake_run_core(kind, items, should_stop, **kw):
            now = datetime.now(timezone.utc)
            checks = [
                TargetCheck(target=item, verdict="fail", messages=["连接超时"])
                for item in items
            ]
            return executor.RunResults(
                kind=kind,
                http=InspectionReport(started_at=now, finished_at=now, checks=checks),
                db=None,
            )

        monkeypatch.setattr(
            executor, "_load_items",
            lambda slug, kind, conn: [Target(name="门户", url="https://p.example.com")],
        )
        monkeypatch.setattr(executor, "_run_core", fake_run_core)
        conn = db.connect(paths.db_file())
        try:
            run_id = executor.start_run(slug, "http", tester, conn=conn)
            assert _wait_status(run_id, conn)["status"] == "fail"
            rows, total = todos_dao.list_todos(all_scope(), conn, slug)
        finally:
            conn.close()
        assert total == 1
        row = rows[0]
        assert (row["source_kind"], row["source_key"]) == ("http_target", "门户")
        assert row["last_run_id"] == run_id and row["status"] == "pending"
        assert "连接超时" in row["detail"]


# ---------- AC5：页面路由 ------------------------------------------------------------

def _create_project() -> str:
    """在 server_app 的临时库里建一个演示项目（照 alert_rules_page 模式：
    Web 用例**不用** server_project/server_conn——server_app 会覆盖数据目录，
    两个夹具的库不是同一个文件）。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="待办演示项目")
    conn.close()
    return project.slug


def _extract_csrf(html: str) -> str:
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    return ""


class TestTodosWeb:
    """页面用例**只用 server_app 系夹具**（server_client/server_admin/login）：
    server_app 会把数据目录覆盖到 ``tmp_path/data``，server_conn 连的是另一个文件——
    两族夹具混用 = 读写两个库（本项目踩过，见 _create_project 注释）。"""

    def _make_todo(self, slug: str, name: str = "门户") -> int:
        conn = db.connect(paths.db_file())
        try:
            todos_dao.sync_from_run(
                all_scope(), conn, slug, 1,
                http_checks=_ok_report([_fail_check(name, "连接超时")]),
            )
            rows, _ = todos_dao.list_todos(all_scope(), conn, slug)
        finally:
            conn.close()
        return next(r["id"] for r in rows if r["source_key"] == name)

    def test_page_renders_with_nav_and_counts(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        self._make_todo(slug)
        login("root", "RootSecret123")
        html = server_client.get(f"/projects/{slug}/todos").text
        assert "运维待办" in html and "待办概览" in html
        assert "门户" in html and "连接超时" in html
        assert ">运维待办</a>" in html  # 二级导航第 12 入口在场

    def test_claim_and_resolve_flow_with_audit(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        todo_id = self._make_todo(slug)
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/todos")
        token = _extract_csrf(page.text)
        base = f"/projects/{slug}/todos"

        resp = server_client.post(
            f"{base}/{todo_id}/claim",
            data={"csrf_token": token}, follow_redirects=False,
        )
        assert resp.status_code == 303
        resp = server_client.post(
            f"{base}/{todo_id}/resolve",
            data={"csrf_token": token, "resolve_note": "已重启服务"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        conn = db.connect(paths.db_file())
        try:
            row = todos_dao.get(all_scope(), conn, slug, todo_id)
            assert row["status"] == "resolved" and row["resolve_note"] == "已重启服务"
            actions = [
                r["action"] for r in conn.execute(
                    "SELECT action FROM audit_log WHERE project_id = ? ORDER BY id",
                    (slug,),
                ).fetchall()
            ]
        finally:
            conn.close()
        assert actions == ["ops_todo_generated", "claim_ops_todo", "resolve_ops_todo"]

    def test_resolve_requires_note(self, server_client, server_admin, login):
        slug = _create_project()
        todo_id = self._make_todo(slug)
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/todos")
        token = _extract_csrf(page.text)
        resp = server_client.post(
            f"/projects/{slug}/todos/{todo_id}/resolve",
            data={"csrf_token": token, "resolve_note": "   "},
        )
        assert resp.status_code == 200
        assert "处置说明" in resp.text
        conn = db.connect(paths.db_file())
        try:
            row = todos_dao.get(all_scope(), conn, slug, todo_id)
            assert row["status"] == "pending"
        finally:
            conn.close()

    def test_missing_csrf_rejected(self, server_client, server_admin, login):
        slug = _create_project()
        todo_id = self._make_todo(slug)
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/todos/{todo_id}/claim",
            data={}, follow_redirects=False,
        )
        assert resp.status_code == 400

    def test_bad_status_filter_falls_back(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/todos?status=evil")
        assert resp.status_code == 200
        assert 'value="all" selected' in resp.text

    def test_status_flow_flash_on_stale_claim(
        self, server_client, server_admin, login
    ):
        """已被他人认领后再点认领：flash 提示状态变化，不报错（设计 §6）。"""
        slug = _create_project()
        todo_id = self._make_todo(slug)
        conn = db.connect(paths.db_file())
        try:
            todos_dao.claim(all_scope(), conn, slug, todo_id, user_id="别人")
        finally:
            conn.close()
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/todos")
        token = _extract_csrf(page.text)
        resp = server_client.post(
            f"/projects/{slug}/todos/{todo_id}/claim",
            data={"csrf_token": token},
        )
        assert resp.status_code == 200
        assert "状态已变化" in resp.text

    def test_batch_select_ui_and_archive_flow(
        self, server_client, server_admin, login
    ):
        """全选控件渲染 + 批量归档落库/审计 + 默认列表隐藏、筛选可见。"""
        slug = _create_project()
        first = self._make_todo(slug, "门户")
        second = self._make_todo(slug, "接口")
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/todos")
        assert 'id="checkAll"' in page.text and 'id="selectedCount"' in page.text
        assert "批量归档" in page.text and "/todos/batch-archive" in page.text
        # 字段名必须与路由的 todo_ids 逐字一致：不一致时浏览器提交空列表，
        # 服务端回「请先勾选」而不是报错——HTTP 层直造 todo_ids 的用例抓不到。
        assert 'name="todo_ids"' in page.text
        assert f'value="{first}"' in page.text and f'value="{second}"' in page.text

        token = _extract_csrf(page.text)
        resp = server_client.post(
            f"/projects/{slug}/todos/batch-archive?status=all",
            data={"csrf_token": token, "todo_ids": [first, second, first]},
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = db.connect(paths.db_file())
        try:
            statuses = [
                todos_dao.get(all_scope(), conn, slug, todo_id)["status"]
                for todo_id in (first, second)
            ]
            actions = [
                r["action"] for r in conn.execute(
                    "SELECT action FROM audit_log WHERE project_id = ? ORDER BY id",
                    (slug,),
                ).fetchall()
            ]
        finally:
            conn.close()
        assert statuses == ["archived", "archived"]
        assert actions[-1] == "archive_ops_todo_batch"

        listed = server_client.get(f"/projects/{slug}/todos").text
        assert 'class="mono">门户<' not in listed
        assert 'class="mono">接口<' not in listed
        archived = server_client.get(f"/projects/{slug}/todos?status=archived").text
        assert 'class="mono">门户<' in archived
        assert 'class="mono">接口<' in archived

    def test_batch_archive_no_selection_and_csrf(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        todo_id = self._make_todo(slug)
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/todos")
        token = _extract_csrf(page.text)
        url = f"/projects/{slug}/todos/batch-archive"

        empty = server_client.post(
            url, data={"csrf_token": token}, follow_redirects=False
        )
        assert empty.status_code == 303
        assert "请先勾选要归档的待办" in unquote(empty.headers["location"])
        no_csrf = server_client.post(
            url, data={"todo_ids": [todo_id]}, follow_redirects=False
        )
        assert no_csrf.status_code == 400

        conn = db.connect(paths.db_file())
        try:
            assert todos_dao.get(all_scope(), conn, slug, todo_id)["status"] == "pending"
        finally:
            conn.close()

    def test_viewer_has_no_batch_controls_and_cannot_archive(
        self, server_client, server_admin, login
    ):
        """只读访客能看到列表，但既没有全选/归档入口，POST 也被能力守卫挡下。"""
        from iims_server.core import auth as core_auth
        from iims_server.dao import memberships as grants
        from iims_server.dao import users as users_dao

        slug = _create_project()
        todo_id = self._make_todo(slug)
        conn = db.connect(paths.db_file())
        try:
            viewer = users_dao.create(
                conn, username="todos-viewer",
                password_record=core_auth.make_password_record("Viewer123456"),
            )
            grants.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
        finally:
            conn.close()
        login("todos-viewer", "Viewer123456")
        page = server_client.get(f"/projects/{slug}/todos")
        assert page.status_code == 200
        assert "批量归档" not in page.text and 'id="checkAll"' not in page.text
        assert 'name="todo_ids"' not in page.text
        resp = server_client.post(
            f"/projects/{slug}/todos/batch-archive",
            data={"todo_ids": [todo_id]}, follow_redirects=False,
        )
        assert resp.status_code == 404


# ---------- 增量（2026-11-13）：自动关闭 + 双通道通知 + 跨行抑制 ----------------------


def _ok_report_for(name: str) -> InspectionReport:
    return _ok_report([
        TargetCheck(
            target=Target(name=name, url=f"https://{name}.example.com"),
            verdict="ok",
        )
    ])


class TestAutoClose:
    def test_ok_auto_closes_open_row_with_audit(self, server_conn, server_project):
        """本轮 ok → 同键未结行自动 resolved（note=「巡检已恢复」、resolved_by 空）
        + 审计 ops_todo_auto_closed（scheduled 放行标记，AC1）。"""
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        count, _ = todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 2,
            http_checks=_ok_report_for("门户"),
        )
        assert count == 0
        row = todos_dao.get(all_scope(), server_conn, server_project.slug, 1)
        assert row["status"] == "resolved"
        assert row["resolve_note"] == "巡检已恢复" and row["resolved_by"] == ""
        audits = [
            r["action"] for r in server_conn.execute(
                "SELECT action FROM audit_log WHERE project_id = ? ORDER BY id",
                (server_project.slug,),
            ).fetchall()
        ]
        assert audits == ["ops_todo_generated", "ops_todo_auto_closed"]

    def test_already_resolved_row_untouched(self, server_conn, server_project):
        """人工关闭的行（note 已写）不被自动关闭覆盖（已 resolved 不动，AC1）。"""
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        todos_dao.resolve(
            all_scope(), server_conn, server_project.slug, 1,
            user_id="u1", note="人工处置",
        )
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 2,
            http_checks=_ok_report_for("门户"),
        )
        row = todos_dao.get(all_scope(), server_conn, server_project.slug, 1)
        assert row["resolve_note"] == "人工处置"

    def test_missing_key_untouched(self, server_conn, server_project):
        """本轮未出现的键不动（禁用/删除 ≠ 恢复，AC2）。"""
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 1,
            http_checks=_ok_report([_fail_check("门户")]),
        )
        # 第二轮清单里根本没有"门户"（checks 空）
        todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, 2,
            http_checks=_ok_report(),
        )
        row = todos_dao.get(all_scope(), server_conn, server_project.slug, 1)
        assert row["status"] == "pending"


class TestNotifyNewTodos:
    def _configure_channels(self, server_conn, server_project):
        """配 webhook + SMTP：假 send 只替换**发送实现**，解密/配置读取走真路径
        （通道全被"未配置"跳过的话，sent=False、notified 永远是 0）。"""
        from iims_server.core import secrets as core_secrets
        from iims_server import secretstore

        core_secrets.write_key(paths.secret_key_file(), core_secrets.generate_key())
        key = secretstore.load_master_key()
        projects_dao.set_webhook_enc(
            all_scope(), server_conn, server_project.slug,
            "https://open.feishu.cn/hook/todo-test", master_key=key,
        )
        projects_dao.set_smtp_config(
            all_scope(), server_conn, server_project.slug,
            host="smtp.example.com", port=465, user="u",
            password="p", from_addr="u@example.com", use_tls=True,
            recipients="ops@example.com",
        )

    def _run_sync(self, server_conn, server_project, report, run_id):
        return todos_dao.sync_from_run(
            all_scope(), server_conn, server_project.slug, run_id,
            http_checks=report,
        )

    def test_insert_notifies_aggregated(self, server_conn, server_project):
        """insert 事件 → 聚合成一条双通道通知（假 send 捕获文案与对象，AC3）。"""
        self._configure_channels(server_conn, server_project)
        report = _ok_report([_fail_check("门户", "超时"), _fail_check("接口", "500")])
        _, created = self._run_sync(server_conn, server_project, report, 1)
        assert len(created) == 2

        feishu_calls: list[str] = []
        _email_calls: list[str] = []
        result = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1,
            base_url="",
            send_feishu=lambda url, text: feishu_calls.append(text),
            send_email=lambda config, subject, html: email_notify.EmailNotifyOutcome(
                sent=True),
        )
        assert result["candidates"] == 2 and result["notified"] == 2 and result["sent"]
        assert len(feishu_calls) == 1  # 聚合一条，不逐行刷屏
        assert "门户" in feishu_calls[0] and "接口" in feishu_calls[0]
        assert "【运维待办】" in feishu_calls[0]
        rows, _ = todos_dao.list_todos(all_scope(), server_conn, server_project.slug)
        assert all(r["notified_at"] for r in rows)

    def test_update_open_row_never_notifies(self, server_conn, server_project):
        """更新未结行绝不通知（不刷屏的第一道闸，AC3）。"""
        self._configure_channels(server_conn, server_project)
        _, created = self._run_sync(
            server_conn, server_project,
            _ok_report([_fail_check("门户")]), 1,
        )
        feishu_calls: list[str] = []
        result = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1, base_url="",
            send_feishu=lambda url, text: feishu_calls.append(text),
        )
        assert result["notified"] == 1
        # 第二轮同对象仍 fail：更新分支 → created 为空 → 零通知
        _, created2 = self._run_sync(
            server_conn, server_project,
            _ok_report([_fail_check("门户", "仍然超时")]), 2,
        )
        assert created2 == []
        result2 = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created2, run_id=2, base_url="",
            send_feishu=lambda url, text: feishu_calls.append(text),
        )
        assert result2["candidates"] == 0 and len(feishu_calls) == 1

    def test_suppression_inherited_across_autoclose(self, server_conn, server_project):
        """AC4：fail → 自动关 → 12h 内再 fail 新行 → 继承 notified_at 不再通知。"""
        from datetime import timedelta

        self._configure_channels(server_conn, server_project)
        now = datetime.now().astimezone()
        # 第一轮 fail + 通知
        _, created = self._run_sync(
            server_conn, server_project, _ok_report([_fail_check("门户")]), 1,
        )
        ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1,
            now=now, base_url="",
            send_feishu=lambda url, text: None,
            send_email=lambda config, subject, html: email_notify.EmailNotifyOutcome(
                sent=True),
        )
        # 第二轮 ok → 自动关闭
        self._run_sync(
            server_conn, server_project, _ok_report_for("门户"), 2,
        )
        # 第三轮（12h 内）再 fail：新行继承 notified_at → 通知候选被抑制
        _, created3 = self._run_sync(
            server_conn, server_project,
            _ok_report([_fail_check("门户")]), 3,
        )
        assert len(created3) == 1
        assert created3[0]["notified_at"], "新行必须继承同键上一行的 notified_at"
        feishu_calls: list[str] = []
        result = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created3, run_id=3,
            now=now + timedelta(hours=1), base_url="",
            send_feishu=lambda url, text: feishu_calls.append(text),
        )
        assert result["suppressed"] == 1 and result["notified"] == 0
        assert feishu_calls == []
        # 12h 后：抑制窗口出窗，照常通知
        result4 = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created3, run_id=4,
            now=now + timedelta(hours=13), base_url="",
            send_feishu=lambda url, text: feishu_calls.append(text),
            send_email=lambda config, subject, html: email_notify.EmailNotifyOutcome(
                sent=True),
        )
        assert result4["notified"] == 1 and len(feishu_calls) == 1

    def test_card_format_sends_one_card_when_switch_is_on(
        self, server_conn, server_project, monkeypatch,
    ):
        """开关打开 + 有绝对地址 ⇒ 发一条**卡片**（不再发纯文本）。"""
        self._configure_channels(server_conn, server_project)
        monkeypatch.setenv(
            ops_todo_notify.FEISHU_FORMAT_ENV, "card",
        )
        report = _ok_report([_fail_check("门户", "超时"), _fail_check("接口", "500")])
        _, created = self._run_sync(server_conn, server_project, report, 1)

        cards: list[dict] = []
        texts: list[str] = []
        result = ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1,
            base_url="https://iims.example",
            send_feishu=lambda url, text: texts.append(text),
            send_feishu_card=lambda url, card: cards.append(card),
            send_email=lambda config, subject, html: email_notify.EmailNotifyOutcome(
                sent=True),
        )
        assert result["sent"] and len(cards) == 1 and texts == []
        card = cards[0]
        assert card["header"]["title"]["content"] == "演示项目 · 运维待办"
        content = "\n".join(
            element.get("content", "") for element in card["body"]["elements"]
            if element.get("tag") == "markdown"
        )
        assert "门户" in content and "接口" in content
        buttons = [e for e in card["body"]["elements"] if e.get("tag") == "button"]
        assert buttons[0]["behaviors"][0]["default_url"] == (
            f"https://iims.example/projects/{server_project.slug}/todos"
        )

    def test_card_needs_absolute_base_url(self, server_conn, server_project, monkeypatch):
        """没有绝对地址 ⇒ 不发卡片（相对路径在群里点不开），走纯文本。"""
        self._configure_channels(server_conn, server_project)
        monkeypatch.setenv(ops_todo_notify.FEISHU_FORMAT_ENV, "card")
        report = _ok_report([_fail_check("门户", "超时")])
        _, created = self._run_sync(server_conn, server_project, report, 1)

        cards: list[dict] = []
        texts: list[str] = []
        ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1,
            base_url="",
            send_feishu=lambda url, text: texts.append(text),
            send_feishu_card=lambda url, card: cards.append(card),
        )
        assert cards == [] and len(texts) == 1
        assert "/todos" in texts[0]

    def test_card_switch_off_keeps_plain_text(self, server_conn, server_project, monkeypatch):
        """默认（开关未开）⇒ 纯文本，行为不变。"""
        self._configure_channels(server_conn, server_project)
        monkeypatch.delenv(ops_todo_notify.FEISHU_FORMAT_ENV, raising=False)
        report = _ok_report([_fail_check("门户", "超时")])
        _, created = self._run_sync(server_conn, server_project, report, 1)

        cards: list[dict] = []
        texts: list[str] = []
        ops_todo_notify.notify_new_todos(
            server_conn, server_project.slug, "演示项目", created, run_id=1,
            base_url="https://iims.example",
            send_feishu=lambda url, text: texts.append(text),
            send_feishu_card=lambda url, card: cards.append(card),
        )
        assert cards == [] and len(texts) == 1
        assert "【运维待办】" in texts[0]
