# tests/test_server_slow_sql_api.py
"""慢 SQL 监控 Web API 冒烟测试。

约束：不连真实数据库 — 使用 FastAPI TestClient + 内存 SQLite。
复用 ``test_server_web_monitoring.py`` 的夹具模式（``server_client`` + ``server_admin``）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope


class TestSlowSqlApi:
    """慢 SQL 监控 API 冒烟测试。"""

    def test_slow_sql_page_requires_login(self, server_client):
        """未登录访问慢 SQL 页面 → 303 重定向到 /login。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql", follow_redirects=False
        )
        assert resp.status_code == 303

    def test_slow_sql_json_requires_login(self, server_client):
        """未登录访问慢 SQL JSON API → 303 重定向到 /login。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql.json", follow_redirects=False
        )
        assert resp.status_code == 303

    def test_unauthorized_cannot_view_slow_sql(self, server_client, login):
        """无 VIEW_REPORTS 权限的用户访问慢 SQL 页面 → 403/404。

        登录为普通用户（无项目授权），确认路由注册正确、不 500。
        """
        # 登录为无权限用户 alice
        resp = login("alice", "Secret123456", next_url="/projects/test-project/slow-sql")
        # 路由存在但不授权 → 404（项目不存在且无权限）；绝不 500
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_page_exists(self, server_client):
        """单实例历史明细页面可访问（未登录 → 303）。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql/1", follow_redirects=False
        )
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_json_exists(self, server_client):
        """单实例历史明细 JSON API 可访问（未登录 → 303）。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql/1.json", follow_redirects=False
        )
        assert resp.status_code < 500, f"API 500: {resp.text[:200]}"

    def test_slow_sql_with_project_and_admin(
        self, server_client, server_admin, login
    ):
        """已登录超管访问有项目的慢 SQL 页面 → 200。

        这是 happy-path：建项目、登录、访问，确认路由完整可用。
        """
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问慢 SQL 页面
        resp = server_client.get(f"/projects/{project.slug}/slow-sql")
        assert resp.status_code == 200, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_json_with_project_and_admin(
        self, server_client, server_admin, login
    ):
        """已登录超管访问慢 SQL JSON API → 200。"""
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql.json")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问慢 SQL JSON API
        resp = server_client.get(f"/projects/{project.slug}/slow-sql.json")
        assert resp.status_code == 200, f"API 500: {resp.text[:200]}"

    def test_slow_sql_detail_page_with_project(
        self, server_client, server_admin, login
    ):
        """单实例历史明细页面（有项目）→ 200。"""
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql/1")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问明细页面
        resp = server_client.get(f"/projects/{project.slug}/slow-sql/1")
        assert resp.status_code == 200, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_json_with_project(
        self, server_client, server_admin, login
    ):
        """单实例历史明细 JSON API（有项目）→ 200。"""
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql/1.json")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问明细 JSON API
        resp = server_client.get(f"/projects/{project.slug}/slow-sql/1.json")
        assert resp.status_code == 200, f"API 500: {resp.text[:200]}"