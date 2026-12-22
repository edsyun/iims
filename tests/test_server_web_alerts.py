# tests/test_server_web_alerts.py
"""告警状态管理（B8）与趋势数据（B9）JSON API 的 Web 层测试。

覆盖：契约路径 / RBAC（viewer 只读、operator 可写）/ CSRF（写路由必须带令牌）/
参数校验（400 错误信封）/ 多指标趋势聚合。

约束（AGENTS.md §2）：全部走 TestClient + 临时目录库，不连真实网络。
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import alert_records as records_dao  # noqa: E402
from iims_server.dao import metric_timeseries as ts_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


@pytest.fixture
def world(server_app, server_admin):
    """一个项目 + 一条告警记录 + 一批时序数据；用超管 ``root`` 操作。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="告警项目")
    alert_id = records_dao.create_record(
        all_scope(), conn, project.slug, "10.0.0.1", "disk_usage",
        value=95.0, threshold=90.0, level="critical", notified=True,
    )
    ts_dao.create_records(
        all_scope(), conn, project.slug,
        [
            {"scope": "host", "scope_id": "10.0.0.1",
             "metric_name": "cpu_usage", "metric_value": 10.0},
            {"scope": "host", "scope_id": "10.0.0.1",
             "metric_name": "cpu_usage", "metric_value": 30.0},
        ],
    )
    conn.close()
    return {"slug": project.slug, "alert_id": alert_id}


def _login(client, login):
    login("root", "RootSecret123")


def _csrf_token(client) -> str:
    """从任意一个带表单的页面取会话 CSRF 令牌（JSON 写路由走 X-CSRF-Token 头）。"""
    page = client.get("/projects")
    assert page.status_code == 200, "取 CSRF 令牌的页面打不开"
    from tests.conftest import extract_csrf

    token = extract_csrf(page.text)
    assert token, "项目页没有 csrf_token 隐藏域"
    return token


# ---------- B8：列表 / 详情 ----------


class TestListAndDetail:
    def test_list_returns_contract_fields(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(f"/api/projects/{world['slug']}/alerts")
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["total"] == 1
        record = payload["data"][0]
        for key in ("id", "scope", "ip", "metric", "value", "threshold", "level",
                    "triggered_at", "status", "notified", "suppressed"):
            assert key in record
        assert record["status"] == "pending"
        assert record["metric"] == "disk_usage"

    def test_list_filter_by_level(self, server_client, login, world):
        _login(server_client, login)
        ok = server_client.get(f"/api/projects/{world['slug']}/alerts?level=critical")
        assert ok.status_code == 200 and ok.json()["total"] == 1
        miss = server_client.get(f"/api/projects/{world['slug']}/alerts?level=warning")
        assert miss.status_code == 200 and miss.json()["total"] == 0
        bad = server_client.get(f"/api/projects/{world['slug']}/alerts?level=fatal")
        assert bad.status_code == 400
        assert bad.json()["error"]["code"] == "INVALID_PARAMETER"

    def test_detail_404_for_missing(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(f"/api/projects/{world['slug']}/alerts/99999")
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "NOT_FOUND"


# ---------- B8：状态更新（RBAC + CSRF） ----------


class TestStatusUpdate:
    def test_update_via_header_token(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "acknowledged"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "success": True, "alert_id": world["alert_id"], "status": "acknowledged",
        }

    def test_update_via_body_token(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "resolved", "csrf_token": token},
        )
        assert resp.status_code == 200

    def test_update_without_token_is_400(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "resolved"},
        )
        assert resp.status_code == 400

    def test_update_with_bad_token_is_400(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "resolved"},
            headers={"X-CSRF-Token": "not-the-token"},
        )
        assert resp.status_code == 400

    def test_invalid_status_is_400(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "closed"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"

    def test_missing_alert_is_404(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/99999/status",
            json={"status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 404

    def test_status_flow_persists(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        slug = world["slug"]
        for target in ("acknowledged", "resolved"):
            resp = server_client.patch(
                f"/api/projects/{slug}/alerts/{world['alert_id']}/status",
                json={"status": target},
                headers={"X-CSRF-Token": token},
            )
            assert resp.status_code == 200
        detail = server_client.get(f"/api/projects/{slug}/alerts/{world['alert_id']}")
        assert detail.json()["status"] == "resolved"


class TestBatchUpdate:
    def test_batch_updates_matching_rows(self, server_client, login, world):
        conn = db.connect(paths.db_file())
        second = records_dao.create_record(
            all_scope(), conn, world["slug"], "10.0.0.2", "memory_usage",
            value=91.0, threshold=90.0, level="critical", notified=True,
        )
        conn.close()
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            f"/api/projects/{world['slug']}/alerts/batch-update",
            json={"alert_ids": [world["alert_id"], second], "status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200
        assert resp.json()["updated_count"] == 2

    def test_batch_empty_ids_is_zero(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            f"/api/projects/{world['slug']}/alerts/batch-update",
            json={"alert_ids": [], "status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200
        assert resp.json()["updated_count"] == 0

    def test_batch_duplicates_rejected(self, server_client, login, world):
        _login(server_client, login)
        token = _csrf_token(server_client)
        resp = server_client.post(
            f"/api/projects/{world['slug']}/alerts/batch-update",
            json={"alert_ids": [world["alert_id"], world["alert_id"]], "status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 400


class TestRbac:
    def test_viewer_can_read_but_not_write(self, server_app, server_client, login, world):
        """viewer：读 200，写 404（统一 404 不泄露存在性）。"""
        from iims_server.core import auth as core_auth
        from iims_server.dao import memberships as memberships_dao

        conn = db.connect(paths.db_file())
        viewer = users_dao.create(
            conn, username="viewer",
            password_record=core_auth.make_password_record("ViewerPass123"),
        )
        memberships_dao.grant(
            conn, user_id=viewer.id, project_id=world["slug"], role_code="viewer",
        )
        conn.close()
        login("viewer", "ViewerPass123")  # 以 viewer 身份操作，不是超管

        read = server_client.get(f"/api/projects/{world['slug']}/alerts")
        assert read.status_code == 200

        write = server_client.post(
            f"/api/projects/{world['slug']}/alerts/batch-update",
            json={"alert_ids": [world["alert_id"]], "status": "resolved"},
            headers={"X-CSRF-Token": _csrf_token(server_client)},
        )
        assert write.status_code == 404

    def test_anonymous_is_redirected_to_login(self, server_client, world):
        resp = server_client.get(
            f"/api/projects/{world['slug']}/alerts", follow_redirects=False
        )
        assert resp.status_code in (302, 303)  # 未登录 → 登录页


# ---------- B9：趋势数据 ----------

from datetime import datetime, timedelta  # noqa: E402

#: 趋势查询窗口：数据以"当前时间"落库，窗口取昨天→明天（1-366 天上限内）
_WINDOW = {
    "start_date": (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds"),
    "end_date": (datetime.now() + timedelta(days=1)).isoformat(timespec="seconds"),
}


class TestTrend:
    def test_raw_series_and_aggregation(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/metrics/trend",
            params={
                "scope": "host", "scope_id": "10.0.0.1",
                "metric_name": "cpu_usage", **_WINDOW,
            },
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert [p["value"] for p in payload["series"]["cpu_usage"]] == [10.0, 30.0]
        agg = payload["aggregation"]["cpu_usage"]
        assert agg["avg"] == 20.0 and agg["max"] == 30.0 and agg["min"] == 10.0

    def test_multi_metric_query(self, server_client, login, world):
        conn = db.connect(paths.db_file())
        ts_dao.create_records(
            all_scope(), conn, world["slug"],
            [{"scope": "host", "scope_id": "10.0.0.1",
              "metric_name": "memory_usage", "metric_value": 55.0}],
        )
        conn.close()
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/metrics/trend",
            params={
                "scope": "host", "scope_id": "10.0.0.1",
                "metric_name": "cpu_usage,memory_usage", **_WINDOW,
            },
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert set(payload["series"]) == {"cpu_usage", "memory_usage"}
        assert payload["series"]["memory_usage"][0]["value"] == 55.0

    def test_daily_granularity_averages(self, server_client, login, world):
        """同一天两条记录 → daily 粒度一条平均值 (10+30)/2。"""
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/metrics/trend",
            params={
                "scope": "host", "scope_id": "10.0.0.1",
                "metric_name": "cpu_usage", "granularity": "daily", **_WINDOW,
            },
        )
        assert resp.status_code == 200
        points = resp.json()["series"]["cpu_usage"]
        assert len(points) == 1
        assert points[0]["value"] == 20.0

    def test_parameter_validation(self, server_client, login, world):
        _login(server_client, login)
        base = f"/api/projects/{world['slug']}/metrics/trend"
        ok_params = {
            "scope": "host", "scope_id": "10.0.0.1", "metric_name": "cpu_usage",
            **_WINDOW,
        }
        bad_scope = server_client.get(base, params={**ok_params, "scope": "router"})
        assert bad_scope.status_code == 400
        bad_granularity = server_client.get(
            base, params={**ok_params, "granularity": "hourly"}
        )
        assert bad_granularity.status_code == 400
        bad_dates = server_client.get(
            base, params={**ok_params, "end_date": "2019-01-01T00:00:00"}
        )
        assert bad_dates.status_code == 400
        bad_metric = server_client.get(base, params={**ok_params, "metric_name": " , "})
        assert bad_metric.status_code == 400

    def test_mixed_timezone_dates_are_normalized(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/metrics/trend",
            params={
                "scope": "host", "scope_id": "10.0.0.1", "metric_name": "cpu_usage",
                "start_date": "2026-01-01",
                "end_date": "2026-01-02T00:00:00+08:00",
            },
        )
        assert resp.status_code == 200

    def test_time_window_rejects_fractional_day_over_limit(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/metrics/trend",
            params={
                "scope": "host", "scope_id": "10.0.0.1", "metric_name": "cpu_usage",
                "start_date": "2026-01-01T00:00:00",
                "end_date": "2027-01-02T23:59:59",
            },
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"


class TestAlertDateFilters:
    def test_invalid_date_filter_is_rejected(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/alerts",
            params={"start_date": "not-a-date", "end_date": "also-not"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"

    def test_inverted_date_filter_is_rejected(self, server_client, login, world):
        _login(server_client, login)
        resp = server_client.get(
            f"/api/projects/{world['slug']}/alerts",
            params={"start_date": "2026-01-02", "end_date": "2026-01-01"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "INVALID_PARAMETER"


# ---------- G2 审计补漏：REST 端点必须写审计 ----------


class TestAuditLogging:
    """G2 验收标准：REST 端点的状态更新必须留审计。"""

    def test_patch_success_writes_audit(self, server_client, login, world, server_admin):
        """PATCH 成功 → 恰 1 条审计：action='alert_status'，detail 记 from/to。"""
        admin_user, _ = server_admin
        _login(server_client, login)
        token = _csrf_token(server_client)
        slug = world["slug"]
        alert_id = world["alert_id"]

        # 更新前审计数
        conn = db.connect(paths.db_file())
        _before = conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'alert_status'"
        ).fetchone()["c"]
        conn.close()

        resp = server_client.patch(
            f"/api/projects/{slug}/alerts/{alert_id}/status",
            json={"status": "acknowledged"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200

        # 审计 +1
        conn = db.connect(paths.db_file())
        audit = conn.execute(
            "SELECT * FROM audit_log WHERE action = 'alert_status' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()

        assert audit is not None
        assert audit["action"] == "alert_status"
        assert audit["object_type"] == "alert"
        assert audit["object_id"] == str(alert_id)
        assert audit["project_id"] == slug
        assert audit["user_id"] == admin_user.id
        assert audit["ip"]  # 非空
        detail = json.loads(audit["detail_json"])
        assert detail == {"from": "pending", "to": "acknowledged"}

    def test_batch_success_writes_audit(self, server_client, login, world, server_admin):
        """POST 批量成功 → 复用 'alerts_batch_status'，detail 与表单端点同形。"""
        admin_user, _ = server_admin
        conn = db.connect(paths.db_file())
        second = records_dao.create_record(
            all_scope(), conn, world["slug"], "10.0.0.2", "memory_usage",
            value=91.0, threshold=90.0, level="critical", notified=True,
        )
        conn.close()

        _login(server_client, login)
        token = _csrf_token(server_client)
        slug = world["slug"]
        ids = [world["alert_id"], second]

        resp = server_client.post(
            f"/api/projects/{slug}/alerts/batch-update",
            json={"alert_ids": ids, "status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 200
        assert resp.json()["updated_count"] == 2

        # 审计留痕
        conn = db.connect(paths.db_file())
        audit = conn.execute(
            "SELECT * FROM audit_log WHERE action = 'alerts_batch_status' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()

        assert audit is not None
        assert audit["object_type"] == "alert"
        assert audit["object_id"] == ""  # 批量操作无单一对象
        assert audit["project_id"] == slug
        assert audit["user_id"] == admin_user.id
        detail = json.loads(audit["detail_json"])
        assert detail["target_status"] == "resolved"
        assert detail["updated"] == 2
        assert detail["ids"] == ids  # 截到前 50 个（这里只有 2 个）

    def test_failure_paths_no_audit(self, server_client, login, world):
        """400/404/CSRF 失败 → 不写审计。"""
        _login(server_client, login)
        token = _csrf_token(server_client)
        slug = world["slug"]
        alert_id = world["alert_id"]

        # 400：无效状态
        resp = server_client.patch(
            f"/api/projects/{slug}/alerts/{alert_id}/status",
            json={"status": "closed"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 400

        # 404：告警不存在
        resp = server_client.patch(
            f"/api/projects/{slug}/alerts/99999/status",
            json={"status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        assert resp.status_code == 404

        # CSRF 失败
        resp = server_client.patch(
            f"/api/projects/{slug}/alerts/{alert_id}/status",
            json={"status": "resolved"},
            headers={"X-CSRF-Token": "bad-token"},
        )
        assert resp.status_code == 400

        # 以上失败路径都不应写审计
        conn = db.connect(paths.db_file())
        audit = conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'alert_status'"
        ).fetchone()["c"]
        conn.close()
        assert audit == 0  # 没有任何成功更新，所以审计为 0

    def test_viewer_cannot_write_no_audit(self, server_client, login, world):
        """viewer 调用 PATCH → 404（越权不泄露存在性），不写审计。"""
        # 创建 viewer 用户
        from iims_server.core import auth as core_auth
        conn = db.connect(paths.db_file())
        viewer_user = users_dao.create(
            conn,
            username="viewer",
            password_record=core_auth.make_password_record("ViewerPass123"),
            is_superadmin=False,
        )
        from iims_server.dao import memberships
        memberships.grant(conn, user_id=viewer_user.id, project_id=world["slug"], role_code="viewer")
        conn.close()

        # 用 viewer 登录
        login("viewer", "ViewerPass123")
        token = _csrf_token(server_client)

        resp = server_client.patch(
            f"/api/projects/{world['slug']}/alerts/{world['alert_id']}/status",
            json={"status": "resolved"},
            headers={"X-CSRF-Token": token},
        )
        # viewer 没有 RUN_INSPECTION 能力 → 404（PermissionError → 统一 404）
        assert resp.status_code == 404

        # 不写审计
        conn = db.connect(paths.db_file())
        audit = conn.execute(
            "SELECT COUNT(*) AS c FROM audit_log WHERE action = 'alert_status'"
        ).fetchone()["c"]
        conn.close()
        assert audit == 0
