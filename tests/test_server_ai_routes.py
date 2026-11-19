# tests/test_server_ai_routes.py
"""`/projects/{id}/ai/interpret` 端点（S2）Web 冒烟：认证 / CSRF / 降级 / 缓存。

约束：不连真实数据库与大模型——TestClient + 临时 SQLite + monkeypatch 假 chat。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, llm_gateway, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.alert_records import create_record
from iims_server.dao.ops_todo import sync_from_run
from iims_server.dao.scope import all_scope, internal_scope
from tests.conftest import extract_csrf


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _create_project() -> str:
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="AI解读演示项目")
    conn.close()
    return project.slug


def _seed_alert(slug: str) -> int:
    conn = db.connect(paths.db_file())
    alert_id = create_record(
        all_scope(), conn, slug, ip="10.0.0.5", metric="disk_usage",
        value=93.5, threshold=85.0, level="critical",
        notified=True, notify_channel="email",
    )
    conn.close()
    return alert_id


def _seed_todo(slug: str) -> int:
    from types import SimpleNamespace

    conn = db.connect(paths.db_file())
    http = SimpleNamespace(checks=[
        SimpleNamespace(target=SimpleNamespace(name="门户首页"),
                        verdict="fail", messages=["连接超时"]),
    ])
    _total, created = sync_from_run(internal_scope(), conn, slug, 1, http_checks=http)
    conn.close()
    return created[0]["id"]


def _configure(monkeypatch):
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://llm.internal:8000")
    monkeypatch.setenv(llm_gateway.MODEL_ENV, "qwen2.5-7b")


def _post(client, slug, *, kind="alert", ref_id=1, csrf=None, json_body=None):
    body = json_body if json_body is not None else {"kind": kind, "ref_id": ref_id}
    headers = {}
    if csrf:
        headers["X-CSRF-Token"] = csrf
    return client.post(
        f"/projects/{slug}/ai/interpret", json=body, headers=headers,
        follow_redirects=False,
    )


class TestAuthAndCsrf:
    def test_requires_login(self, server_client):
        resp = _post(server_client, "some-project", csrf="x")
        assert resp.status_code == 303
        assert "/login" in resp.headers["location"]

    def test_missing_csrf_is_400(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        resp = _post(server_client, slug)
        assert resp.status_code == 400


class TestInterpretFlow:
    def test_admin_generates_alert_interpretation(self, server_client, server_admin, login, monkeypatch):
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _configure(monkeypatch)
        monkeypatch.setattr(
            llm_gateway, "chat",
            lambda system, user, *, config_override=None: ("磁盘接近写满，建议扩容。", None),
        )
        login("root", "RootSecret123")
        page = server_client.get(f"/projects/{slug}/alerts")
        csrf = extract_csrf(page.text)
        resp = _post(server_client, slug, ref_id=alert_id, csrf=csrf)
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["ok"] is True and data["status"] == "ok"
        assert "扩容" in data["content"] and data["cached"] is False

    def test_cached_second_call(self, server_client, server_admin, login, monkeypatch):
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _configure(monkeypatch)
        calls = []

        def fake_chat(system, user, *, config_override=None):
            calls.append(user)
            return "文本", None

        monkeypatch.setattr(llm_gateway, "chat", fake_chat)
        login("root", "RootSecret123")
        csrf = extract_csrf(server_client.get(f"/projects/{slug}/alerts").text)
        _post(server_client, slug, ref_id=alert_id, csrf=csrf)
        resp = _post(server_client, slug, ref_id=alert_id, csrf=csrf)
        assert resp.json()["cached"] is True
        assert len(calls) == 1

    def test_unconfigured_degrades_to_unavailable(self, server_client, server_admin, login):
        slug = _create_project()
        alert_id = _seed_alert(slug)
        login("root", "RootSecret123")
        csrf = extract_csrf(server_client.get(f"/projects/{slug}/alerts").text)
        resp = _post(server_client, slug, ref_id=alert_id, csrf=csrf)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is True and data["status"] == "unavailable"
        assert "未配置" in data["reason"]

    def test_todo_kind_flow(self, server_client, server_admin, login, monkeypatch):
        slug = _create_project()
        todo_id = _seed_todo(slug)
        _configure(monkeypatch)
        monkeypatch.setattr(
            llm_gateway, "chat",
            lambda system, user, *, config_override=None: ("按预案处理。", None),
        )
        login("root", "RootSecret123")
        csrf = extract_csrf(server_client.get(f"/projects/{slug}/todos").text)
        resp = _post(server_client, slug, kind="ops_todo", ref_id=todo_id, csrf=csrf)
        assert resp.status_code == 200
        assert resp.json()["ok"] is True

    def test_unknown_kind_folds_to_reason(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        csrf = extract_csrf(server_client.get(f"/projects/{slug}/todos").text)
        resp = _post(server_client, slug, kind="bogus", csrf=csrf)
        assert resp.status_code == 200
        data = resp.json()
        assert data["ok"] is False and "合法值" in data["reason"]

    def test_gateway_failure_folds_to_unavailable(self, server_client, server_admin, login, monkeypatch):
        slug = _create_project()
        alert_id = _seed_alert(slug)
        _configure(monkeypatch)
        monkeypatch.setattr(
            llm_gateway, "chat",
            lambda system, user, *, config_override=None: (None, "模型服务不可达（ConnectionError）"),
        )
        login("root", "RootSecret123")
        csrf = extract_csrf(server_client.get(f"/projects/{slug}/alerts").text)
        resp = _post(server_client, slug, ref_id=alert_id, csrf=csrf)
        data = resp.json()
        assert data["ok"] is True and data["status"] == "unavailable"
        assert "不可达" in data["reason"]

    def test_unknown_project_no_existence_oracle_for_admin(self, server_client, server_admin, login):
        """无权限者 404（require_project 依赖期拦截）；超管对未知项目拿到的是
        「对象不存在」而不是存在性 oracle——与待办/告警的 404 口径互补。"""
        login("root", "RootSecret123")
        resp = _post(server_client, "no-such-project", csrf="x")
        assert resp.status_code == 400  # CSRF 先于业务（依赖期校验已通过超管）
        # 用合法 csrf 再试：对象查询返回 None → ok=False 的中文原因，不是 500
        page = server_client.get("/projects")
        csrf = extract_csrf(page.text)
        resp = _post(server_client, "no-such-project", csrf=csrf)
        assert resp.status_code == 200
        assert resp.json()["ok"] is False
