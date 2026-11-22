# tests/test_server_alert_rules_page.py
"""告警规则设置页（v1.1.2）Web 测试。

覆盖 AC1–AC5、AC8：入口链接、默认展示、保存成功、校验失败、恢复默认、权限分支。

约束：不连真实数据库 — 使用 FastAPI TestClient + 临时 SQLite。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import memberships as grants_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope


def _create_project() -> str:
    """在 server_app 的临时库里建一个演示项目，返回 slug。"""
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="告警规则演示项目")
    conn.close()
    return project.slug


def _extract_csrf(html: str) -> str:
    """从 HTML 表单里提取 csrf_token 值。"""
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    return ""


class TestAlertRulesPageEntry:
    """AC1：入口链接与未登录重定向。"""

    def test_entry_link_visible_in_alerts_page(self, server_client, server_admin, login):
        """告警管理页出现「告警规则设置」链接。"""
        slug = _create_project()
        login("root", "RootSecret123")
        resp = server_client.get(f"/projects/{slug}/alerts")
        assert resp.status_code == 200
        assert "/alerts/rules" in resp.text
        assert "告警规则设置" in resp.text

    def test_unauthenticated_redirects_to_login(self, server_client):
        """未登录访问规则页 → 303 重定向到登录页。"""
        slug = _create_project()
        resp = server_client.get(
            f"/projects/{slug}/alerts/rules", follow_redirects=False
        )
        assert resp.status_code == 303
        assert "/login" in resp.headers["location"]


class TestAlertRulesPageDisplay:
    """AC2：无自定义数据时展示默认值。"""

    def test_default_display_when_no_custom_rules(
        self, server_client, server_admin, login
    ):
        """无自定义规则 → 页面展示三指标两档的代码默认值，来源标记为「默认」。"""
        slug = _create_project()
        login("root", "RootSecret123")

        resp = server_client.get(f"/projects/{slug}/alerts/rules")
        assert resp.status_code == 200
        html = resp.text
        assert "告警规则设置" in html
        # 默认值应该出现（disk_usage: 70/90, memory_usage: 80/90, cpu_usage: 70/85）
        assert "70" in html  # disk warning / cpu warning
        assert "90" in html  # disk critical / memory critical
        assert "80" in html  # memory warning
        assert "85" in html  # cpu critical
        # 来源标记
        assert "默认" in html
        # db_connections 不应该出现（本期非目标）
        assert "db_connections" not in html
        assert "数据库连接数" not in html


class TestAlertRulesPermissions:
    """AC8：权限分支。"""

    def test_viewer_can_see_but_not_edit(
        self, server_client, server_user, login
    ):
        """viewer 能看页面但看不到保存表单。"""
        user, password = server_user
        slug = _create_project()

        # 授予 viewer 角色
        conn = db.connect(paths.db_file())
        grants_dao.grant(conn, user_id=user.id, project_id=slug, role_code="viewer")
        conn.close()

        login(user.username, password)

        resp = server_client.get(f"/projects/{slug}/alerts/rules")
        assert resp.status_code == 200
        html = resp.text
        # 页面应该渲染
        assert "告警规则设置" in html
        # 但不应该有编辑表单
        assert "编辑阈值" not in html
        assert "没有编辑权限" in html

    def test_viewer_post_returns_404(
        self, server_client, server_user, login
    ):
        """viewer 直接 POST → 404（不泄露存在性）。"""
        user, password = server_user
        slug = _create_project()

        conn = db.connect(paths.db_file())
        grants_dao.grant(conn, user_id=user.id, project_id=slug, role_code="viewer")
        conn.close()

        login(user.username, password)

        page_resp = server_client.get(f"/projects/{slug}/alerts/rules")
        csrf_token = _extract_csrf(page_resp.text)

        resp = server_client.post(
            f"/projects/{slug}/alerts/rules",
            data={
                "csrf_token": csrf_token,
                "warn_disk_usage": "75",
                "crit_disk_usage": "92",
                "warn_memory_usage": "82",
                "crit_memory_usage": "95",
                "warn_cpu_usage": "72",
                "crit_cpu_usage": "88",
            },
            follow_redirects=False,
        )

        # 应该返回 404（PermissionError 统一转 404）
        assert resp.status_code == 404

    def test_cross_project_invisible_returns_404(
        self, server_client, server_user, login
    ):
        """跨项目不可见项目 → 404。"""
        user, password = server_user
        slug = _create_project()

        # 不授予任何角色 → 用户看不到这个项目

        login(user.username, password)

        resp = server_client.get(f"/projects/{slug}/alerts/rules")
        assert resp.status_code == 404


class TestAlertRulesReplicationLagMetric:
    """主从延迟档位（db_replication_lag，单位**秒**）：展示、保存、校验、恢复默认。

    8.4 适配设计 §5.2：四指标 × 两档；秒数指标的值域放宽到 0–86400（统一卡 0–100
    会让 critical 默认值 300 根本存不进去）。
    """

    @staticmethod
    def _post_rules(server_client, slug, csrf_token, **overrides):
        # 字段集与规则页渲染的五行输入（_RULE_METRICS × 两档）一致；
        # 漏 slow_sql_count 会被修复后的保存端点按「未填」拒绝（它现在是必填档位）。
        data = {
            "csrf_token": csrf_token,
            "warn_disk_usage": "70", "crit_disk_usage": "90",
            "warn_memory_usage": "80", "crit_memory_usage": "90",
            "warn_cpu_usage": "70", "crit_cpu_usage": "85",
            "warn_db_replication_lag": "60", "crit_db_replication_lag": "300",
            "warn_slow_sql_count": "5", "crit_slow_sql_count": "10",
        }
        data.update(overrides)
        return server_client.post(
            f"/projects/{slug}/alerts/rules", data=data, follow_redirects=False
        )

    def test_default_display_includes_lag_row(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        login("root", "RootSecret123")

        resp = server_client.get(f"/projects/{slug}/alerts/rules")
        html = resp.text
        assert "主从延迟（秒）" in html
        assert "60.0" in html    # 默认 warning
        assert "300.0" in html   # 默认 critical
        assert "0–86400" in html  # 秒数指标的范围提示
        assert 'name="warn_db_replication_lag"' in html
        assert 'name="crit_db_replication_lag"' in html

    def test_save_lag_thresholds(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf,
            warn_db_replication_lag="120", crit_db_replication_lag="600",
        )
        assert resp.status_code == 303
        assert "saved=ok" in resp.headers["location"]

        conn = db.connect(paths.db_file())
        rows = conn.execute(
            "SELECT threshold, level FROM alert_rules "
            "WHERE scope = ? AND metric = 'db_replication_lag' ORDER BY level",
            (slug,),
        ).fetchall()
        conn.close()
        assert [(r["threshold"], r["level"]) for r in rows] == [
            (600.0, "critical"), (120.0, "warning"),
        ]

    def test_save_slow_sql_count_thresholds(self, server_client, server_admin, login):
        """规则页渲染的 slow_sql_count 行必须真的能保存（2026-11-22 回归）。

        曾经：``_RULE_METRICS`` 加了 slow_sql_count（页面渲染五行），但保存端点的
        ``form_values`` 字面量停在四指标时代——用户改慢 SQL 阈值点保存被**静默丢弃**。
        """
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf,
            warn_slow_sql_count="3", crit_slow_sql_count="8",
        )
        assert resp.status_code == 303
        assert "saved=ok" in resp.headers["location"]

        conn = db.connect(paths.db_file())
        rows = conn.execute(
            "SELECT threshold, level FROM alert_rules "
            "WHERE scope = ? AND metric = 'slow_sql_count' ORDER BY level",
            (slug,),
        ).fetchall()
        conn.close()
        assert [(r["threshold"], r["level"]) for r in rows] == [
            (8.0, "critical"), (3.0, "warning"),
        ]

    def test_warn_must_be_below_crit(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf,
            warn_db_replication_lag="300", crit_db_replication_lag="60",
        )
        assert resp.status_code == 200
        assert "必须小于" in resp.text

    def test_out_of_range_rejected_with_metric_range(
        self, server_client, server_admin, login
    ):
        """秒数指标的上限是 86400：错误文案带各指标实际上限，不再硬编码 0–100。"""
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf, crit_db_replication_lag="100000",
        )
        assert resp.status_code == 200
        assert "0–86400" in resp.text

    def test_percentage_metric_still_capped_at_100(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf, crit_disk_usage="150",
        )
        assert resp.status_code == 200
        assert "0–100" in resp.text

    def test_reset_restores_lag_defaults(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = _extract_csrf(server_client.get(f"/projects/{slug}/alerts/rules").text)

        resp = self._post_rules(
            server_client, slug, csrf,
            warn_db_replication_lag="120", crit_db_replication_lag="600",
        )
        assert resp.status_code == 303

        reset_resp = server_client.post(
            f"/projects/{slug}/alerts/rules/reset",
            data={"csrf_token": csrf, "metric": "db_replication_lag"},
            follow_redirects=False,
        )
        assert reset_resp.status_code == 303
        assert "reset=ok" in reset_resp.headers["location"]

        conn = db.connect(paths.db_file())
        count = conn.execute(
            "SELECT COUNT(*) FROM alert_rules "
            "WHERE scope = ? AND metric = 'db_replication_lag'",
            (slug,),
        ).fetchone()[0]
        conn.close()
        assert count == 0
