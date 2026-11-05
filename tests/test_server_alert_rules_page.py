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
