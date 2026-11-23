# tests/test_server_api_token.py
"""OpenAPI Token（迁移 0031，设计 docs/designs/2026-11-14-openapi-token-design.md）。

覆盖：DAO（AC1）、Bearer 双模式（AC2-AC5：头在场即切换、写路由不接令牌、属主派生）、
/me 自助管理（AC6/AC7：明文一次、前缀列表、审计）。全部离线。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, paths  # noqa: E402
from iims_server.dao import api_tokens  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

BEARER = {"Authorization": "Bearer iims_api_x"}


def _create_project() -> str:
    """在 server_app 的临时库里建一个演示项目（照 alert_rules_page 模式）。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="令牌演示项目")
    finally:
        conn.close()
    return project.slug


# ---------- AC1：DAO -----------------------------------------------------------------


class TestDao:
    """`api_token.user_id` 有外键指向 user 表——用例先建真实用户再用其 id。

    DAO 层直接建行（不碰路由/凭据），照 `ops_todo` 用例的 server_conn 模式。
    """

    def _owner(self, server_conn) -> str:
        from iims_server.core import auth as core_auth

        user = users_dao.create(
            server_conn,
            username=f"token-owner-{id(self) % 10000}",
            password_record=core_auth.make_password_record("Owner123456"),
        )
        server_conn.commit()
        return user.id

    def test_issue_returns_plaintext_once_and_stores_hash(self, server_conn, server_project):
        owner = self._owner(server_conn)
        issued = api_tokens.issue(server_conn, owner, "看板")
        assert issued["token"].startswith(api_tokens.TOKEN_PREFIX)
        row = server_conn.execute(
            "SELECT * FROM api_token WHERE id = ?", (issued["id"],)
        ).fetchone()
        assert row["token_hash"] == api_tokens.hash_token(issued["token"])
        assert row["token_hash"] != issued["token"]
        assert row["token_prefix"] == issued["token"][:12]

    def test_authenticate_valid_revoked_missing(self, server_conn, server_project):
        owner = self._owner(server_conn)
        issued = api_tokens.issue(server_conn, owner, "a")
        row = api_tokens.authenticate(server_conn, issued["token"])
        assert row is not None and row["id"] == issued["id"]
        # 吊销后 → None
        api_tokens.revoke(server_conn, owner, issued["id"])
        assert api_tokens.authenticate(server_conn, issued["token"]) is None
        # 伪造 / 空 → None
        assert api_tokens.authenticate(server_conn, "iims_api_fake") is None
        assert api_tokens.authenticate(server_conn, "") is None

    def test_limit_five_active(self, server_conn, server_project):
        owner = self._owner(server_conn)
        for i in range(api_tokens.MAX_ACTIVE_PER_USER):
            api_tokens.issue(server_conn, owner, f"t{i}")
        with pytest.raises(api_tokens.TokenLimitError) as excinfo:
            api_tokens.issue(server_conn, owner, "t9")
        assert "上限" in str(excinfo.value)
        # 吊销一条后可再建
        rows = api_tokens.list_for_user(server_conn, owner)
        api_tokens.revoke(server_conn, owner, rows[0]["id"])
        api_tokens.issue(server_conn, owner, "t10")  # 不再抛

    def test_revoke_owner_only(self, server_conn, server_project):
        owner = self._owner(server_conn)
        issued = api_tokens.issue(server_conn, owner, "a")
        assert api_tokens.revoke(server_conn, "someone-else", issued["id"]) is False
        row = api_tokens.authenticate(server_conn, issued["token"])
        assert row is not None  # 别人吊不掉
        assert api_tokens.revoke(server_conn, owner, issued["id"]) is True

    def test_touch_updates_last_used(self, server_conn, server_project):
        owner = self._owner(server_conn)
        issued = api_tokens.issue(server_conn, owner, "a")
        api_tokens.touch(server_conn, issued["id"])
        row = server_conn.execute(
            "SELECT last_used_at FROM api_token WHERE id = ?", (issued["id"],)
        ).fetchone()
        assert row["last_used_at"]


# ---------- AC2-AC5：Bearer 双模式 ---------------------------------------------------


class TestBearerAuth:
    def _world(self, server_client, server_admin, login):
        """建项目 + 建一条 admin 的令牌，返回 (slug, plaintext)。"""
        slug = _create_project()
        login("root", "RootSecret123")
        conn = db.connect(paths.db_file())
        try:
            issued = api_tokens.issue(conn, server_admin[0].id, "大屏")
        finally:
            conn.close()
        return slug, issued["token"]

    def test_bearer_reads_alerts_list(
        self, server_client, server_admin, login
    ):
        slug, token = self._world(server_client, server_admin, login)
        resp = server_client.get(
            f"/api/projects/{slug}/alerts",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert "data" in body and "total" in body  # 契约字段

    def test_bearer_reads_trend(
        self, server_client, server_admin, login
    ):
        slug, token = self._world(server_client, server_admin, login)
        resp = server_client.get(
            f"/api/projects/{slug}/metrics/trend",
            params={"scope": "host", "scope_id": "10.0.0.1",
                    "metric_name": "disk_usage",
                    "start_date": "2026-11-01", "end_date": "2026-11-03"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        assert "series" in resp.json()

    def test_revoked_token_fails(self, server_client, server_admin, login):
        slug, token = self._world(server_client, server_admin, login)
        conn = db.connect(paths.db_file())
        try:
            rows = api_tokens.list_for_user(conn, server_admin[0].id)
            api_tokens.revoke(conn, server_admin[0].id, rows[0]["id"])
        finally:
            conn.close()
        resp = server_client.get(
            f"/api/projects/{slug}/alerts",
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        # 头在场即切换凭据体系：失效令牌 = 认证失败（303 登录页），**绝不回落 cookie**
        assert resp.status_code == 303

    def test_header_wins_over_valid_cookie(self, server_client, server_admin, login):
        """AC4：无效 Bearer + 有效会话 cookie → 仍认证失败（不静默切回 cookie）。"""
        slug, token = self._world(server_client, server_admin, login)
        # 令牌吊销，但浏览器 cookie 会话仍然有效（login 已登录）
        conn = db.connect(paths.db_file())
        try:
            rows = api_tokens.list_for_user(conn, server_admin[0].id)
            api_tokens.revoke(conn, server_admin[0].id, rows[0]["id"])
        finally:
            conn.close()
        resp = server_client.get(
            f"/api/projects/{slug}/alerts",
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )
        assert resp.status_code == 303  # 不是 200（cookie 没被当后备）

    def test_outsider_membership_404(self, server_client, server_admin, login):
        """令牌属主没有该项目授权 → 404（rbac 派生，行级防线复用）。"""
        from iims_server.core import auth as core_auth

        slug = _create_project()
        login("root", "RootSecret123")
        # 建一个普通用户（无任何项目授权）
        conn = db.connect(paths.db_file())
        try:
            outsider = users_dao.create(
                conn,
                username="token-outsider",
                password_record=core_auth.make_password_record("Outsider123456"),
            )
            issued = api_tokens.issue(conn, outsider.id, "外部")
        finally:
            conn.close()
        resp = server_client.get(
            f"/api/projects/{slug}/alerts",
            headers={"Authorization": f"Bearer {issued['token']}"},
        )
        assert resp.status_code == 404

    def test_write_route_ignores_bearer(
        self, server_app, server_client, server_admin, login
    ):
        """AC5：**纯机器客户端**（只有 Bearer、无 cookie）打写路由 → 未认证 303。

        必须自建无 cookie 的 TestClient：server_client 的 cookie jar 里已有 login()
        的会话，写路由会按 cookie 认证（然后 CSRF 400）——那是浏览器正常行为，
        不是"令牌能写"的证据。真正的 AC5 场景是"只有 Bearer 的机器"。
        """
        slug, token = self._world(server_client, server_admin, login)
        with TestClient(server_app[0]) as machine:
            resp = machine.patch(
                f"/api/projects/{slug}/alerts/1/status",
                json={"status": "acknowledged"},
                headers={"Authorization": f"Bearer {token}"},
                follow_redirects=False,
            )
        assert resp.status_code == 303  # 未认证（写路由走 cookie + CSRF，令牌不接）

    def test_anonymous_management_redirects(self, server_client):
        """匿名 POST /me/tokens → 303 /login（管理路由的匿名半边）。"""
        resp = server_client.post(
            "/me/tokens", data={"name": "x"}, follow_redirects=False
        )
        assert resp.status_code == 303
        assert resp.headers.get("location") == "/login"


# ---------- AC6/AC7：/me 管理与审计 ---------------------------------------------------


class TestMePageTokens:
    def test_create_shows_plaintext_once(self, server_client, server_admin, login):
        _slug = _create_project()
        login("root", "RootSecret123")
        page = server_client.get("/me")
        assert "API Token" in page.text
        csrf = next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines() if 'name="csrf_token"' in line
        )
        resp = server_client.post(
            "/me/tokens", data={"name": "大屏", "csrf_token": csrf}
        )
        assert resp.status_code == 200
        assert "只显示这一次" in resp.text
        # 明文在场、且是完整令牌
        assert "iims_api_" in resp.text
        # 清单只显示前缀（前 12 字符 + "…"），不显示完整明文
        assert "…" in resp.text
        # 审计一行（全局动作，project_id 空）
        conn = db.connect(paths.db_file())
        try:
            rows = conn.execute(
                "SELECT action, detail_json, user_id, project_id FROM audit_log"
                " WHERE action = 'api_token_created'"
            ).fetchall()
        finally:
            conn.close()
        assert len(rows) == 1
        assert rows[0]["project_id"] == "" and rows[0]["user_id"]
        assert '"prefix"' in rows[0]["detail_json"]
        # 哈希不等于审计里的任何字段——明文不落审计
        import json as _json

        detail = _json.loads(rows[0]["detail_json"])
        assert "token" not in detail and "hash" not in detail

    def test_revoke_updates_state_and_audits(self, server_client, server_admin, login):
        _slug = _create_project()
        login("root", "RootSecret123")
        conn = db.connect(paths.db_file())
        try:
            issued = api_tokens.issue(conn, server_admin[0].id, "临时")
            todo_id = issued["id"]
        finally:
            conn.close()
        page = server_client.get("/me")
        csrf = next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines() if 'name="csrf_token"' in line
        )
        resp = server_client.post(
            f"/me/tokens/{todo_id}/revoke", data={"csrf_token": csrf}
        )
        assert resp.status_code == 200
        assert "令牌已吊销" in resp.text
        conn = db.connect(paths.db_file())
        try:
            row = conn.execute(
                "SELECT revoked_at FROM api_token WHERE id = ?", (todo_id,)
            ).fetchone()
            audits = conn.execute(
                "SELECT action FROM audit_log WHERE action = 'api_token_revoked'"
            ).fetchall()
        finally:
            conn.close()
        assert row["revoked_at"]
        assert len(audits) == 1

    def test_limit_error_chinese(self, server_client, server_admin, login):
        _slug = _create_project()
        login("root", "RootSecret123")
        conn = db.connect(paths.db_file())
        try:
            for i in range(api_tokens.MAX_ACTIVE_PER_USER):
                api_tokens.issue(conn, server_admin[0].id, f"t{i}")
        finally:
            conn.close()
        page = server_client.get("/me")
        csrf = next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines() if 'name="csrf_token"' in line
        )
        resp = server_client.post(
            "/me/tokens", data={"name": "超出", "csrf_token": csrf}
        )
        assert resp.status_code == 200
        assert "上限" in resp.text

    def test_empty_name_rerender(self, server_client, server_admin, login):
        login("root", "RootSecret123")
        page = server_client.get("/me")
        csrf = next(
            line.split('value="')[1].split('"')[0]
            for line in page.text.splitlines() if 'name="csrf_token"' in line
        )
        resp = server_client.post("/me/tokens", data={"name": "", "csrf_token": csrf})
        assert resp.status_code == 200
        assert "用途名称" in resp.text

    def test_missing_csrf_rejected(self, server_client, server_admin, login):
        login("root", "RootSecret123")
        resp = server_client.post(
            "/me/tokens", data={"name": "x"}, follow_redirects=False
        )
        assert resp.status_code == 400
