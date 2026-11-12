# tests/test_server_alert_pages.py
"""告警管理页 + 趋势分析页（v1.1 F1/F3）Web 冒烟测试。

约束：不连真实数据库 — 使用 FastAPI TestClient + 临时 SQLite。
复用 ``conftest.py`` 的 ``server_client`` / ``server_admin`` / ``login`` 夹具模式。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.alert_records import create_record
from iims_server.dao.scope import all_scope
from iims_server.web import deps as web_deps


def _create_project() -> str:
    """在 server_app 的临时库里建一个演示项目，返回 slug。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="告警演示项目")
    conn.close()
    return project.slug


def _seed_alert(slug: str, **overrides) -> int:
    """灌一条告警记录（走 DAO，status 走表默认 pending）。"""
    conn = db.connect(paths.db_file())
    alert_id = create_record(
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
        from iims_server.dao.alert_records import update_status

        update_status(all_scope(), conn, slug, alert_id, overrides["status"])
    conn.close()
    return alert_id


def _seed_metric_points(slug: str, *, days: int = 7, metric: str = "cpu_usage") -> None:
    """灌一段时序数据（每天一个点，数值递增，便于断言聚合）。

    ``create_records`` 是"一次调用 = 一个采集批次（共用一个时间戳）"的口径，
    所以按天循环调用，每天一批。
    """
    from iims_server.dao.metric_timeseries import create_records

    now = datetime.now()
    conn = db.connect(paths.db_file())
    scope = all_scope()
    scope.require(slug)
    for i in range(days):
        create_records(
            scope,
            conn,
            slug,
            records=[
                {
                    "scope": "host",
                    "scope_id": "127.0.0.1",
                    "metric_name": metric,
                    "metric_value": 50.0 + i,
                }
            ],
            collected_at=now - timedelta(days=days - i),
        )
    conn.close()


class TestAlertsPage:
    """告警列表页。"""

    def test_page_requires_login(self, server_client):
        """未登录 → 303 重定向到登录页。"""
        resp = server_client.get(
            "/projects/some-project/alerts", follow_redirects=False
        )
        assert resp.status_code == 303
        assert "/login" in resp.headers["location"]

    def test_page_renders_for_admin(self, server_client, server_admin, login):
        """超管 + 空数据 → 200，含筛选器、汇总卡与空态文案。"""
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/alerts")
        assert resp.status_code == 200
        html = resp.text
        assert "告警管理" in html
        assert "levelFilter" in html
        assert "statusFilter" in html
        assert "没有告警记录" in html
        # 批量操作入口对能跑巡检的用户可见（F3：改用 batchBar + fetch 调 REST API）
        assert "batchBar" in html
        assert "batchUpdate" in html

    def test_page_rows_and_badges(self, server_client, server_admin, login):
        """灌数据 → 行渲染 + 级别徽标 + 状态 tag。"""
        slug = _create_project()
        _seed_alert(slug, level="critical", metric="disk_usage", value=93.5)
        _seed_alert(
            slug, level="warning", metric="cpu_usage", value=74.1, threshold=70.0,
            status="acknowledged", suppressed=True, suppress_reason="窗口内已有告警",
        )
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/alerts")
        html = resp.text
        assert resp.status_code == 200
        assert "alert-badge critical" in html
        assert "alert-badge warning" in html
        assert "已确认" in html
        assert "已抑制" in html
        assert "93.5" in html

    def test_filter_by_level(self, server_client, server_admin, login):
        """级别筛选只留对应行。"""
        slug = _create_project()
        _seed_alert(slug, level="critical", metric="disk_usage")
        _seed_alert(slug, level="warning", metric="cpu_usage", threshold=70.0)
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/alerts?level=critical")
        html = resp.text
        assert "alert-badge critical" in html
        assert "alert-badge warning" not in html

    def test_filter_by_status(self, server_client, server_admin, login):
        """状态筛选只留对应行。"""
        slug = _create_project()
        _seed_alert(slug, level="critical", metric="disk_usage")
        _seed_alert(
            slug, level="warning", metric="cpu_usage", threshold=70.0,
            status="resolved",
        )
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/alerts?status=resolved")
        html = resp.text
        assert "tag-ok" in html  # 已处理
        assert "tag-warn" not in html  # 未处理的黄标不出现

    def test_pagination(self, server_client, server_admin, login):
        """超过一页的数据 → 分页控件出现，第二页可翻。"""
        slug = _create_project()
        for i in range(23):
            _seed_alert(slug, metric="cpu_usage", value=70.0 + i, threshold=70.0)
        login("root", "RootSecret123")
        page1 = server_client.get(f"/projects/{slug}/alerts").text
        assert "下一页" in page1
        page2 = server_client.get(f"/projects/{slug}/alerts?page=2").text
        assert "上一页" in page2
        assert "下一页" not in page2

    def test_unknown_project_404(self, server_client, server_admin, login):
        """不存在的项目 → 404 而不是 500。"""
        login("root", "RootSecret123")
        resp = server_client.get("/projects/no-such-slug/alerts")
        assert resp.status_code == 404


class TestAlertsBatchStatus:
    """批量状态更新。"""

    def test_post_requires_csrf(self, server_client, server_admin, login):
        """缺 CSRF token → 400。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status",
            data={"alert_ids": str(alert_id), "target_status": "acknowledged"},
        )
        assert resp.status_code == 400

    def test_post_updates_status(self, server_client, server_admin, login):
        """带 CSRF 的批量确认 → 303 回列表页 + 状态变成已确认 + 审计留痕。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")

        page = server_client.get(f"/projects/{slug}/alerts")
        token = next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines()
            if 'name="csrf_token"' in line
        )
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status"
            f"?level=all&status=all&range=7d",
            data={
                "alert_ids": str(alert_id),
                "target_status": "acknowledged",
                "csrf_token": token,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert f"/projects/{slug}/alerts" in resp.headers["location"]
        assert "flash=" in resp.headers["location"]

        # 库里状态已变
        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        conn.close()
        assert row["status"] == "acknowledged"

        # 审计留痕
        conn = db.connect(paths.db_file())
        audit = conn.execute(
            "SELECT action, user_id, ip, project_id FROM audit_log "
            "WHERE action = 'alerts_batch_status'"
        ).fetchone()
        conn.close()
        assert audit is not None
        assert audit["user_id"] and audit["ip"] and audit["project_id"] == slug

    def test_rejects_unknown_target(self, server_client, server_admin, login):
        """未知目标状态 → 303 回列表页带提示，不改数据。"""
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status",
            data={"alert_ids": str(alert_id), "target_status": "bogus"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT status FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        conn.close()
        assert row["status"] == "pending"

    def test_empty_selection_redirects(self, server_client, server_admin, login):
        """空选择 → 303 回列表页带提示（不 500、不写库）。"""
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.post(
            f"/projects/{slug}/alerts/batch-status",
            data={"alert_ids": [], "target_status": "resolved"},
            follow_redirects=False,
        )
        assert resp.status_code == 303


class TestTrendPage:
    """趋势分析页。"""

    def test_page_requires_login(self, server_client):
        """未登录 → 303。"""
        resp = server_client.get(
            "/projects/some-project/trend", follow_redirects=False
        )
        assert resp.status_code == 303

    def test_empty_state(self, server_client, server_admin, login):
        """无对象 → 引导文案；有对象无数据 → 空态文案。"""
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/trend")
        assert resp.status_code == 200
        assert "还没有主机" in resp.text

        # 有主机但无时序数据
        conn = db.connect(paths.db_file())
        conn.execute(
            "INSERT INTO host_assets (scope, ip, updated_at) VALUES (?, ?, ?)",
            (slug, "127.0.0.1", datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        resp = server_client.get(f"/projects/{slug}/trend")
        assert resp.status_code == 200
        assert "没有采集到时序数据" in resp.text

    def test_renders_charts_and_aggregation(self, server_client, server_admin, login):
        """灌时序数据 → SVG 图 + 聚合统计渲染。"""
        slug = _create_project()
        conn = db.connect(paths.db_file())
        conn.execute(
            "INSERT INTO host_assets (scope, ip, updated_at) VALUES (?, ?, ?)",
            (slug, "127.0.0.1", datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        _seed_metric_points(slug, metric="cpu_loadavg")
        _seed_metric_points(slug, metric="memory_usage")

        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/trend")
        html = resp.text
        assert resp.status_code == 200
        assert "trend-chart" in html
        # 2026-11-12 起主机趋势：cpu_usage 下线，负载三键上线
        assert "CPU 负载（1 分钟）" in html
        assert "CPU 使用率" not in html
        assert "内存使用率" in html
        # 聚合统计（均值/最高/最低）
        assert "均值" in html

    def test_granularity_daily_aggregates(self, server_client, server_admin, login):
        """granularity=daily → 每天一个点（7 天灌 7 点 = 7 点输出）。"""
        slug = _create_project()
        conn = db.connect(paths.db_file())
        conn.execute(
            "INSERT INTO host_assets (scope, ip, updated_at) VALUES (?, ?, ?)",
            (slug, "127.0.0.1", datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        _seed_metric_points(slug, metric="disk_usage")

        login("root", "RootSecret123")
        resp = server_client.get(
            f"/projects/{slug}/trend?scope=host&scope_id=127.0.0.1"
            f"&metrics=disk_usage&range=7d&granularity=daily"
        )
        html = resp.text
        assert resp.status_code == 200
        assert "7 个数据点" in html

    def test_unknown_metrics_fall_back_to_defaults(self, server_client, server_admin, login):
        """乱填指标名 → 回默认指标集（闭集合，不 500）。"""
        slug = _create_project()
        conn = db.connect(paths.db_file())
        conn.execute(
            "INSERT INTO host_assets (scope, ip, updated_at) VALUES (?, ?, ?)",
            (slug, "127.0.0.1", datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
        conn.close()
        _seed_metric_points(slug, metric="cpu_loadavg")

        login("root", "RootSecret123")
        resp = server_client.get(
            f"/projects/{slug}/trend?scope=host&scope_id=127.0.0.1&metrics=evil,not_a_metric"
        )
        assert resp.status_code == 200
        # 默认勾选含负载三键（cpu_usage 已下线）；乱填的指标名不出现
        assert "CPU 负载（1 分钟）" in resp.text
        assert "not_a_metric" not in resp.text

    def test_unknown_project_404(self, server_client, server_admin, login):
        """不存在的项目 → 404。"""
        login("root", "RootSecret123")
        resp = server_client.get("/projects/no-such-slug/trend")
        assert resp.status_code == 404
