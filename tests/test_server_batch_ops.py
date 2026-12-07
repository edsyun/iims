# tests/test_server_batch_ops.py
"""批量操作增强（迁移 0042/0043）：告警批量归档 + 系统消息批量已读/归档。

覆盖四层：
1. **告警批量归档**：`ALERT_STATUSES` 含 ``archived``；页面批量按钮目标闭集合含 archived；
   ``batch_update_status`` 接受 archived；迁移 0043 重建表后 CHECK 约束放行 archived。
2. **系统消息批量已读**：``self_check.mark_read`` 写 read_at；空 keys 返回 0；
   已归档行不受影响；API 路由 ``POST /api/system-messages/mark-read``（CSRF / 空 keys 400 /
   审计留痕 / 普通用户可用）。
3. **系统消息批量归档**：``self_check.mark_archived`` 置 archived=1；``list_active`` 排除
   已归档行；API 路由 ``POST /api/system-messages/archive``。
4. **迁移 0042/0043**：system_health 两列默认值正确；alert_records CHECK 约束放行 archived。

全部离线：告警走 DAO，消息行用 ``self_check.set_state`` 造，不碰真网络。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from tests.conftest import extract_csrf  # noqa: E402

from iims_server import db, paths, self_check  # noqa: E402
from iims_server.dao import (  # noqa: E402
    alert_records as alerts_dao,
    projects as projects_dao,
)
from iims_server.dao.alert_records import ALERT_STATUSES  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


def _create_project() -> str:
    """在 server_app 的临时库里建一个演示项目，返回 slug。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="批量操作演示项目")
    conn.close()
    return project.slug


def _seed_alert(slug: str, **overrides) -> int:
    """灌一条告警记录（走 DAO，status 走表默认 pending）。"""
    conn = db.connect(paths.db_file())
    alert_id = alerts_dao.create_record(
        all_scope(),
        conn,
        slug,
        ip=overrides.get("ip", "127.0.0.1"),
        metric=overrides.get("metric", "disk_usage"),
        value=overrides.get("value", 93.5),
        threshold=overrides.get("threshold", 85.0),
        level=overrides.get("level", "critical"),
        notified=overrides.get("notified", True),
        notify_channel=overrides.get("notify_channel", "email"),
        suppressed=overrides.get("suppressed", False),
        suppress_reason=overrides.get("suppress_reason", ""),
    )
    if "status" in overrides:
        alerts_dao.update_status(all_scope(), conn, slug, alert_id, overrides["status"])
    conn.close()
    return alert_id


def _login(client, login):
    login("root", "RootSecret123")


def _csrf_token(client) -> str:
    """从项目页取会话 CSRF 令牌（JSON 写路由走 X-CSRF-Token 头）。"""
    page = client.get("/projects")
    assert page.status_code == 200, "取 CSRF 令牌的页面打不开"
    token = extract_csrf(page.text)
    assert token, "项目页没有 csrf_token 隐藏域"
    return token


def _seed_message(conn, key: str, message: str = "磁盘空间不足") -> None:
    """造一条系统消息行（走 set_state，与自检 tick 同写入点）。"""
    self_check.set_state(conn, key, message)


# ---------- 1. 告警批量归档（DAO + 常量层） ----------


class TestAlertArchiveBasics:
    """归档状态在常量与 DAO 层的落地。"""

    def test_archived_in_alert_statuses(self):
        """``ALERT_STATUSES`` 含 archived（页面筛选与批量目标的闭集合依据）。"""
        assert "archived" in ALERT_STATUSES

    def test_batch_update_to_archived(self, server_conn, server_project):
        """``batch_update_status`` 接受 archived（批量归档主路径）。"""
        alert_id = _seed_alert(server_project.slug)
        updated = alerts_dao.batch_update_status(
            all_scope(), server_conn, server_project.slug, [alert_id], "archived"
        )
        assert updated == 1
        row = server_conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        assert row["status"] == "archived"

    def test_batch_update_rejects_unknown_status(self, server_conn, server_project):
        """未知状态仍被 DAO 拒绝（archived 扩集合不放松校验）。"""
        alert_id = _seed_alert(server_project.slug)
        with pytest.raises(ValueError):
            alerts_dao.batch_update_status(
                all_scope(), server_conn, server_project.slug, [alert_id], "closed"
            )

    def test_batch_update_empty_ids(self, server_conn, server_project):
        """空 ID 列表返回 0（页面空选择不产生写入）。"""
        assert (
            alerts_dao.batch_update_status(
                all_scope(), server_conn, server_project.slug, [], "archived"
            )
            == 0
        )

    def test_batch_update_out_of_scope(self, server_conn, server_project):
        """跨项目 ID 不被更新（scope 隔离保持）。"""
        alert_id = _seed_alert(server_project.slug)
        updated = alerts_dao.batch_update_status(
            all_scope(), server_conn, "no-such-project", [alert_id], "archived"
        )
        assert updated == 0


# ---------- 2. 系统消息批量已读（self_check + API） ----------


class TestMarkReadDao:
    """``self_check.mark_read`` 的 DAO 行为。"""

    def test_mark_read_sets_read_at(self, server_conn):
        """标记已读写 read_at 时间戳，返回更新行数。"""
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        updated = self_check.mark_read(server_conn, ["p-x:collect_fail"])
        assert updated == 1
        row = server_conn.execute(
            "SELECT read_at FROM system_health WHERE key = ?", ("p-x:collect_fail",)
        ).fetchone()
        assert row["read_at"], "read_at 应写入非空时间戳"

    def test_mark_read_empty_keys(self, server_conn):
        """空 keys 直接返回 0，不产生写入。"""
        _seed_message(server_conn, "p-x:collect_fail")
        assert self_check.mark_read(server_conn, []) == 0

    def test_mark_read_unknown_key_updates_zero(self, server_conn):
        """未知键不产生更新（rowcount=0），不报错。"""
        assert self_check.mark_read(server_conn, ["p-x:no-such-key"]) == 0

    def test_mark_read_skips_archived(self, server_conn):
        """已归档行不受已读影响（归档优先于已读）。"""
        _seed_message(server_conn, "p-x:collect_fail")
        self_check.mark_archived(server_conn, ["p-x:collect_fail"])
        assert self_check.mark_read(server_conn, ["p-x:collect_fail"]) == 0
        row = server_conn.execute(
            "SELECT read_at FROM system_health WHERE key = ?", ("p-x:collect_fail",)
        ).fetchone()
        assert not row["read_at"], "已归档行的 read_at 不应被写"

    def test_mark_read_idempotent(self, server_conn):
        """重复标记已读不报错（read_at 前进，rowcount 仍为 1）。"""
        _seed_message(server_conn, "p-x:collect_fail")
        assert self_check.mark_read(server_conn, ["p-x:collect_fail"]) == 1
        assert self_check.mark_read(server_conn, ["p-x:collect_fail"]) == 1


class TestMarkReadApi:
    """``POST /api/system-messages/mark-read`` 路由。"""

    def test_requires_login(self, server_client):
        """匿名访问被重定向到登录页（TestClient 默认跟随重定向，须显式关掉）。"""
        resp = server_client.post(
            "/api/system-messages/mark-read",
            json={"keys": ["k"]},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/login" in resp.headers["location"]

    def test_requires_csrf(self, server_client, server_admin, login):
        """缺 CSRF token → 400。"""
        _login(server_client, login)
        resp = server_client.post(
            "/api/system-messages/mark-read", json={"keys": ["k"]}
        )
        assert resp.status_code == 400

    def test_empty_keys_is_400(self, server_client, server_admin, login):
        """空 keys → 400 INVALID_PARAMETER（不猜默认值）。"""
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            "/api/system-messages/mark-read",
            json={"keys": [], "csrf_token": token},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"

    def test_marks_read_and_writes_audit(self, server_client, server_admin, login, server_conn):
        """带 CSRF 的批量已读 → 200 + updated_count + 审计留痕。"""
        _login(server_client, login)
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        token = _csrf_token(server_client)

        before = server_conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'system_messages_mark_read'"
        ).fetchone()["c"]

        resp = server_client.post(
            "/api/system-messages/mark-read",
            json={"keys": ["p-x:collect_fail"], "csrf_token": token},
        )
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "updated_count": 1}

        after = server_conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'system_messages_mark_read'"
        ).fetchone()["c"]
        assert after == before + 1

    def test_regular_user_can_mark_read(self, server_client, server_admin, login):
        """普通登录用户即可标记已读（个人视角，不需要特殊能力）。"""
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            "/api/system-messages/mark-read",
            json={"keys": ["any-key"], "csrf_token": token},
        )
        assert resp.status_code == 200


# ---------- 3. 系统消息批量归档（self_check + API + 首页排除） ----------


class TestMarkArchivedDao:
    """``self_check.mark_archived`` 与 ``list_active`` 的排除行为。"""

    def test_mark_archived_sets_flag(self, server_conn):
        """归档置 archived=1，返回更新行数。"""
        _seed_message(server_conn, "p-x:collect_fail")
        assert self_check.mark_archived(server_conn, ["p-x:collect_fail"]) == 1
        row = server_conn.execute(
            "SELECT archived FROM system_health WHERE key = ?", ("p-x:collect_fail",)
        ).fetchone()
        assert row["archived"] == 1

    def test_mark_archived_empty_keys(self, server_conn):
        """空 keys 返回 0。"""
        _seed_message(server_conn, "p-x:collect_fail")
        assert self_check.mark_archived(server_conn, []) == 0

    def test_mark_archived_idempotent(self, server_conn):
        """重复归档 rowcount=0（只归档未归档的行）。"""
        _seed_message(server_conn, "p-x:collect_fail")
        assert self_check.mark_archived(server_conn, ["p-x:collect_fail"]) == 1
        assert self_check.mark_archived(server_conn, ["p-x:collect_fail"]) == 0

    def test_list_active_excludes_archived(self, server_conn):
        """``list_active`` 不返回已归档行（首页隐藏但库里保留）。"""
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        _seed_message(server_conn, "p-x:slow_sql", "慢 SQL 聚集")
        self_check.mark_archived(server_conn, ["p-x:collect_fail"])

        keys = {item["key"] for item in self_check.list_active(server_conn)}
        assert keys == {"p-x:slow_sql"}

    def test_list_active_includes_read_only(self, server_conn):
        """仅标记已读（未归档）仍出现在 list_active。"""
        _seed_message(server_conn, "p-x:collect_fail")
        self_check.mark_read(server_conn, ["p-x:collect_fail"])
        keys = {item["key"] for item in self_check.list_active(server_conn)}
        assert "p-x:collect_fail" in keys

    def test_list_active_read_at_field(self, server_conn):
        """list_active 返回 read_at 字段（首页渲染已读态用）。"""
        _seed_message(server_conn, "p-x:collect_fail")
        self_check.mark_read(server_conn, ["p-x:collect_fail"])
        item = next(
            i for i in self_check.list_active(server_conn) if i["key"] == "p-x:collect_fail"
        )
        assert item["read_at"]


class TestMarkArchivedApi:
    """``POST /api/system-messages/archive`` 路由。"""

    def test_requires_login(self, server_client):
        """匿名访问被重定向到登录页（TestClient 默认跟随重定向，须显式关掉）。"""
        resp = server_client.post(
            "/api/system-messages/archive",
            json={"keys": ["k"]},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert "/login" in resp.headers["location"]

    def test_requires_csrf(self, server_client, server_admin, login):
        """缺 CSRF token → 400。"""
        _login(server_client, login)
        resp = server_client.post(
            "/api/system-messages/archive", json={"keys": ["k"]}
        )
        assert resp.status_code == 400

    def test_empty_keys_is_400(self, server_client, server_admin, login):
        """空 keys → 400 INVALID_PARAMETER。"""
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            "/api/system-messages/archive",
            json={"keys": [], "csrf_token": token},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"

    def test_archives_and_writes_audit(self, server_client, server_admin, login, server_conn):
        """带 CSRF 的批量归档 → 200 + updated_count + 审计留痕。"""
        _login(server_client, login)
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        token = _csrf_token(server_client)

        before = server_conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'system_messages_archive'"
        ).fetchone()["c"]

        resp = server_client.post(
            "/api/system-messages/archive",
            json={"keys": ["p-x:collect_fail"], "csrf_token": token},
        )
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "updated_count": 1}

        after = server_conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'system_messages_archive'"
        ).fetchone()["c"]
        assert after == before + 1

    def test_mark_read_then_archive_flow(self, server_client, server_admin, login, server_conn):
        """先批量已读再批量归档的组合流（真实用户操作顺序）。"""
        _login(server_client, login)
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        token = _csrf_token(server_client)

        resp_read = server_client.post(
            "/api/system-messages/mark-read",
            json={"keys": ["p-x:collect_fail"], "csrf_token": token},
        )
        assert resp_read.status_code == 200
        assert resp_read.json()["updated_count"] == 1

        resp_arch = server_client.post(
            "/api/system-messages/archive",
            json={"keys": ["p-x:collect_fail"], "csrf_token": token},
        )
        assert resp_arch.status_code == 200
        assert resp_arch.json()["updated_count"] == 1

        keys = {item["key"] for item in self_check.list_active(server_conn)}
        assert "p-x:collect_fail" not in keys, "归档后应从首页消息卡消失"

    def test_home_page_excludes_archived(self, server_client, server_admin, login, server_conn):
        """归档后首页系统消息卡不再渲染该行（端到端）。"""
        from iims_server.web import portal as portal_mod

        _login(server_client, login)
        _seed_message(server_conn, "p-x:collect_fail", "采集失败")
        _seed_message(server_conn, "p-x:slow_sql", "慢 SQL 聚集")

        box_before = portal_mod._message_box(all_scope(), server_conn, is_superadmin=True)
        assert box_before["total"] == 2

        token = _csrf_token(server_client)
        server_client.post(
            "/api/system-messages/archive",
            json={"keys": ["p-x:collect_fail"], "csrf_token": token},
        )

        box_after = portal_mod._message_box(all_scope(), server_conn, is_superadmin=True)
        assert box_after["total"] == 1
        assert box_after["rows"][0]["key"] == "p-x:slow_sql"


# ---------- 4. 迁移 0042 / 0043 ----------


class TestMigrations:
    """迁移落地的 schema 事实。"""

    def test_migration_0042_columns_default(self, server_conn):
        """system_health 两列存在：read_at 默认空串、archived 默认 0。"""
        cols = {
            r["name"]: r
            for r in server_conn.execute("PRAGMA table_info(system_health)").fetchall()
        }
        assert "read_at" in cols and "archived" in cols
        assert cols["read_at"]["dflt_value"] == "''"
        assert cols["archived"]["dflt_value"] == "0"

    def test_migration_0043_allows_archived_status(self, server_conn, server_project):
        """重建后的 CHECK 约束放行 archived（迁移 0043 的核心目的）。"""
        alert_id = _seed_alert(server_project.slug)
        alerts_dao.update_status(
            all_scope(), server_conn, server_project.slug, alert_id, "archived"
        )
        row = server_conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        assert row["status"] == "archived"

    def test_migration_0043_rejects_unknown_status(self, server_conn, server_project):
        """重建后仍拒绝未知状态（CHECK 约束没放松）。"""
        alert_id = _seed_alert(server_project.slug)
        with pytest.raises(Exception):
            server_conn.execute(
                "UPDATE alert_records SET status = 'closed' WHERE id = ?",
                (alert_id,),
            )


# ---------- 5. 告警页批量归档（页面路由端到端） ----------


class TestAlertPageBatchArchive:
    """``/projects/{slug}/alerts/batch-status`` 的 archived 目标（页面按钮走这条路由）。"""

    def _page_token(self, client, slug: str) -> str:
        page = client.get(f"/projects/{slug}/alerts")
        assert page.status_code == 200
        return next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines()
            if 'name="csrf_token"' in line
        )

    def test_batch_archive_updates_status(self, server_client, server_admin, login):
        """带 CSRF 的批量归档 → 303 回列表页 + 状态变成 archived。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        token = self._page_token(server_client, slug)

        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status"
            "?level=all&status=all&range=7d",
            data={
                "alert_ids": str(alert_id),
                "target_status": "archived",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303

        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        conn.close()
        assert row["status"] == "archived"

    def test_batch_archive_requires_csrf(self, server_client, server_admin, login):
        """批量归档缺 CSRF → 400。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status",
            data={"alert_ids": str(alert_id), "target_status": "archived"},
        )
        assert resp.status_code == 400

    def test_batch_archive_empty_selection_redirects(self, server_client, server_admin, login):
        """空选择回列表页带中文提示（不猜默认值）。"""
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status",
            data={"alert_ids": [], "target_status": "archived"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "flash" in resp.headers["location"]

    def test_unknown_target_redirects(self, server_client, server_admin, login):
        """未知目标状态回列表页提示（闭集合外不放行）。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        token = self._page_token(server_client, slug)
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status"
            "?level=all&status=all&range=7d",
            data={
                "alert_ids": str(alert_id),
                "target_status": "closed",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "flash" in resp.headers["location"]

    def test_page_renders_batch_archive_button(self, server_client, server_admin, login):
        """告警列表页渲染「批量归档」按钮（新功能入口可见性）。"""
        slug = _create_project()
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/alerts")
        assert page.status_code == 200
        assert "批量归档" in page.text
        assert "batchArchive" in page.text

    def test_archived_filter_shows_archived_rows(self, server_client, server_admin, login):
        """``status=archived`` 筛选返回已归档行（新状态在筛选闭集合内）。"""
        slug = _create_project()
        alert_id = _seed_alert(slug, status="archived")
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/alerts?status=archived")
        assert page.status_code == 200
        assert str(alert_id) in page.text


# ---------- 6. 告警批量归档（REST API 端点，页面 JS 实际调用） ----------


class TestAlertRestBatchArchive:
    """``POST /api/projects/{slug}/alerts/batch-update`` 的 archived 目标。

    告警页「批量归档」按钮的 JS 走的是这条 REST 路由（不是表单路由），
    单独覆盖避免页面测试与 API 测试之间出现覆盖空洞。
    """

    def test_batch_update_to_archived(self, server_client, server_admin, login):
        """REST 批量归档 → 200 + updated_count + 状态落库。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _login(server_client, login)
        token = _csrf_token(server_client)

        resp = server_client.post(
            f"/api/projects/{slug}/alerts/batch-update",
            json={"alert_ids": [alert_id], "status": "archived", "csrf_token": token},
        )
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "updated_count": 1}

        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        conn.close()
        assert row["status"] == "archived"

    def test_batch_update_archived_rejects_unknown_status(self, server_client, server_admin, login):
        """REST 批量更新仍拒绝未知状态（闭集合外 400）。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            f"/api/projects/{slug}/alerts/batch-update",
            json={"alert_ids": [alert_id], "status": "closed", "csrf_token": token},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"


# ---------- 6. 告警批量归档（REST API 端点，页面 JS 实际调用） ----------


class TestAlertRestBatchArchive:
    """``POST /api/projects/{slug}/alerts/batch-update`` 的 archived 目标。

    告警页「批量归档」按钮的 JS 走的是这条 REST 路由（不是表单路由），
    单独覆盖避免页面测试与 API 测试之间出现覆盖空洞。
    """

    def test_batch_update_to_archived(self, server_client, server_admin, login):
        """REST 批量归档 → 200 + updated_count + 状态落库。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _login(server_client, login)
        token = _csrf_token(server_client)

        resp = server_client.post(
            f"/api/projects/{slug}/alerts/batch-update",
            json={"alert_ids": [alert_id], "status": "archived", "csrf_token": token},
        )
        assert resp.status_code == 200
        assert resp.json() == {"success": True, "updated_count": 1}

        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        conn.close()
        assert row["status"] == "archived"

    def test_batch_update_archived_rejects_unknown_status(self, server_client, server_admin, login):
        """REST 批量更新仍拒绝未知状态（闭集合外 400）。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            f"/api/projects/{slug}/alerts/batch-update",
            json={"alert_ids": [alert_id], "status": "closed", "csrf_token": token},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"
