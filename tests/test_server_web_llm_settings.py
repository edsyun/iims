# tests/test_server_web_llm_settings.py
"""模型设置页（`routes_llm_settings.py`，迁移 0038）Web 测试（全部离线）。

覆盖：
- RBAC：``MANAGE_SETTINGS`` 只有超管能过（项目管理员 / 访客 404，不暴露存在性）；
- CSRF：全部写路由无令牌 → 400；
- 供应商 / 模型生命周期（创建 → 配置 → 添加模型 → 设默认 → 删除）；
- API Key 绝不回显（明文与密文都不出现在任何页面 HTML）；密文落库；
- 表单校验失败 → 200 原地重渲染 + 中文错误 + 提交值回显（key 除外）；
- 测试连接（``_TRANSPORT`` 假传输，成功 / 失败两态，绝不 500）；
- 项目页「AI 大模型」卡片：生效来源展示 + 选择/清除 + EDIT_PROJECT 门槛；
- 审计动作落库（键集契约由 test_server_audit_secrets.py 的流程走查钉住）。
"""

from __future__ import annotations

import json
from urllib.parse import unquote

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth
from iims_server import db, paths, secretstore
from iims_server import llm_gateway
from iims_server.dao import audit as audit_dao
from iims_server.dao import llm_settings as dao
from iims_server.dao import memberships as grants
from iims_server.dao import projects as projects_dao
from iims_server.dao import users as users_dao
from iims_server.dao.scope import all_scope, internal_scope
from tests.conftest import extract_csrf

PASSWORD = "Secret123456"
API_KEY = "FAKE-Sk-web-1-8f3c1d9a4b6e2f70"


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def world(server_app):
    """alice（甲项目 project_admin）+ 乙项目；超管由 server_admin 夹具另给。"""
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="alice", password_record=record)
    alpha = projects_dao.create(all_scope(), conn, name="甲项目")
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="project_admin")
    conn.close()
    return {"alice": alice, "alpha": alpha.slug}


def _login_as(client, username: str, password: str) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _rows(action: str | None = None) -> list:
    conn = db.connect(paths.db_file())
    try:
        if action:
            return conn.execute(
                "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
            ).fetchall()
        return conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    finally:
        conn.close()


def _create_provider(client, *, name="内网 vLLM", base_url="http://llm.internal:8000/v1",
                     api_format="openai", api_key=API_KEY, enabled="1") -> str:
    token = _csrf(client, "/settings/llm")
    response = client.post(
        "/settings/llm/providers",
        data={"csrf_token": token, "name": name},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    conn = db.connect(paths.db_file())
    try:
        provider_id = str(conn.execute(
            "SELECT id FROM llm_provider WHERE name = ?", (name,)
        ).fetchone()["id"])
    finally:
        conn.close()
    response = client.post(
        f"/settings/llm/providers/{provider_id}",
        data={
            "csrf_token": _csrf(client, f"/settings/llm?provider={provider_id}"),
            "name": name, "base_url": base_url, "api_format": api_format,
            "api_key": api_key, "enabled": enabled,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return provider_id


def _add_model(client, provider_id: str, *, model_id="qwen2.5-7b",
               context_window="", max_output_tokens="", enabled="1",
               input_image="", cap_structured="") -> str:
    response = client.post(
        f"/settings/llm/providers/{provider_id}/models",
        data={
            "csrf_token": _csrf(client, f"/settings/llm?provider={provider_id}"),
            "model_id": model_id, "context_window": context_window,
            "max_output_tokens": max_output_tokens,
            "input_image": input_image, "cap_structured": cap_structured,
            "enabled": enabled,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    conn = db.connect(paths.db_file())
    try:
        return str(conn.execute(
            "SELECT id FROM llm_model WHERE model_id = ?", (model_id,)
        ).fetchone()["id"])
    finally:
        conn.close()


# ---------- RBAC 与页面渲染 ----------


def test_page_requires_manage_settings(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    assert server_client.get("/settings/llm").status_code == 200
    _login_as(server_client, world["alice"].username, PASSWORD)
    # 项目管理员没有全局能力 → 与"不存在"同一个 404 形态
    assert server_client.get("/settings/llm").status_code == 404


def test_nav_entry_only_for_admin(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    assert "模型设置" in server_client.get("/").text
    _login_as(server_client, world["alice"].username, PASSWORD)
    assert "模型设置" not in server_client.get("/").text


def test_empty_page_renders_guidance(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    page = server_client.get("/settings/llm").text
    assert "还没有供应商" in page
    assert "IIMS_LLM_BASE_URL" in page  # env 兜底的提示路径


# ---------- 供应商 / 模型生命周期 ----------


def test_provider_lifecycle_and_key_secrecy(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="审计供应商")

    # 密文落库；页面绝不含明文 / 密文
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT api_key_enc FROM llm_provider WHERE id = ?", (provider_id,)
        ).fetchone()
        assert row["api_key_enc"].startswith("v1.")
    finally:
        conn.close()
    page = server_client.get(f"/settings/llm?provider={provider_id}").text
    assert API_KEY not in page
    # 密文本体（v1.<base64>）不回显——注意页脚版本号也含 "v1."，这里比对完整密文
    conn = db.connect(paths.db_file())
    try:
        ciphertext = conn.execute(
            "SELECT api_key_enc FROM llm_provider WHERE id = ?", (provider_id,)
        ).fetchone()["api_key_enc"]
    finally:
        conn.close()
    assert ciphertext not in page
    assert "已设置" in page

    # 校验失败 → 200 重渲染 + 中文错误 + 提交值回显（名称回显，key 永不回显）
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}",
        data={
            "csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}"),
            "name": "坏地址供应商", "base_url": "http://x/v1/chat/completions",
            "api_format": "openai", "api_key": API_KEY, "enabled": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "chat/completions" in response.text
    assert "坏地址供应商" in response.text  # 回显
    assert API_KEY not in response.text      # key 永不回显

    # 清除 key：三态里的显式清空
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}",
        data={
            "csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}"),
            "name": "审计供应商", "base_url": "http://llm.internal:8000/v1",
            "api_format": "openai", "api_key": "", "clear_api_key": "1", "enabled": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT api_key_enc FROM llm_provider WHERE id = ?", (provider_id,)
        ).fetchone()
        assert row["api_key_enc"] == ""
    finally:
        conn.close()

    # 删除供应商
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}/delete",
        data={"csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert conn.execute(
            "SELECT 1 FROM llm_provider WHERE id = ?", (provider_id,)
        ).fetchone() is None
    finally:
        conn.close()


def test_model_lifecycle_with_all_fields(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="供应商A")
    model_row_id = _add_model(
        server_client, provider_id, model_id="qwen2.5-7b",
        context_window="32768", max_output_tokens="512",
        input_image="1", cap_structured="1",
    )
    page = server_client.get(f"/settings/llm?provider={provider_id}").text
    assert "qwen2.5-7b" in page
    assert "图片" in page and "结构化输出" in page  # 输入类型 / 能力标签
    assert "32768" in page and "512" in page

    # 设为默认（页面出现「默认」徽标；再次设另一模型会换位）
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}/models/{model_row_id}/default",
        data={"csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "默认" in server_client.get(f"/settings/llm?provider={provider_id}").text

    # 数值字段留空更新 = 清空（显式 None）
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}/models/{model_row_id}",
        data={
            "csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}"),
            "model_id": "qwen2.5-7b", "context_window": "", "max_output_tokens": "",
            "enabled": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT context_window, max_output_tokens FROM llm_model WHERE id = ?",
            (model_row_id,),
        ).fetchone()
        assert row["context_window"] is None and row["max_output_tokens"] is None
    finally:
        conn.close()

    # 删除模型
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}/models/{model_row_id}/delete",
        data={"csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert conn.execute(
            "SELECT 1 FROM llm_model WHERE id = ?", (model_row_id,)
        ).fetchone() is None
    finally:
        conn.close()


def test_model_form_validation_rerenders(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="供应商V")
    response = server_client.post(
        f"/settings/llm/providers/{provider_id}/models",
        data={
            "csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}"),
            "model_id": "", "context_window": "abc",
            "reasoning_param_map": "not-json",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "模型 ID" in response.text
    assert "上下文窗口" in response.text
    assert "JSON 对象" in response.text


# ---------- CSRF 与写路由守卫 ----------


def test_writes_require_csrf(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    for path, data in (
        ("/settings/llm/providers", {"name": "x"}),
        ("/settings/llm/test", {"provider_id": "x"}),
    ):
        response = server_client.post(path, data=data, follow_redirects=False)
        assert response.status_code == 400, (path, response.status_code)


# ---------- 测试连接（假传输，离线） ----------


def test_llm_connection_test_ok_and_failed(server_client, server_admin, login,
                                           monkeypatch):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="测试供应商")
    model_row_id = _add_model(server_client, provider_id, model_id="m")

    class _FakeResponse:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        return _FakeResponse({"choices": [{"message": {"content": "OKOK"}}]})

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    response = server_client.post(
        "/settings/llm/test",
        data={"csrf_token": _csrf(server_client, "/settings/llm"),
              "provider_id": provider_id, "model_row_id": model_row_id},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "连接成功" in unquote(response.headers["location"])
    assert "llm.internal" in captured["url"]

    # 失败态：401 → 中文原因折进 flash，绝不 500
    class _Fake401:
        status_code = 401

        def json(self):
            return {}

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", lambda *a, **k: _Fake401())
    response = server_client.post(
        "/settings/llm/test",
        data={"csrf_token": _csrf(server_client, "/settings/llm"),
              "provider_id": provider_id, "model_row_id": model_row_id},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "连接失败" in unquote(response.headers["location"])
    assert API_KEY not in response.headers["location"]


# ---------- 审计 ----------


def test_llm_audit_rows_written(server_client, server_admin, login):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="审计A")
    model_row_id = _add_model(server_client, provider_id, model_id="m1")
    server_client.post(
        f"/settings/llm/providers/{provider_id}/models/{model_row_id}/default",
        data={"csrf_token": _csrf(server_client, f"/settings/llm?provider={provider_id}")},
        follow_redirects=False,
    )

    for action in ("llm_provider_created", "llm_provider_updated",
                   "llm_model_created", "llm_default_model_set"):
        rows = _rows(action)
        assert rows, f"缺少审计动作 {action}"
        detail = json.loads(rows[-1]["detail_json"])
        assert "API_KEY" not in json.dumps(detail)
        assert rows[-1]["project_id"] == ""  # 全局动作


# ---------- 项目页「AI 大模型」卡片 ----------


def test_project_card_shows_effective_source(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    provider_id = _create_provider(client=server_client, name="卡片供应商")
    model_row_id = _add_model(server_client, provider_id, model_id="card-model")

    page = server_client.get(f"/projects/{world['alpha']}").text
    assert "AI 大模型" in page
    assert "全局默认" in page
    assert "card-model" in page

    # 项目选择：303 回跳 + 卡片显示「项目选择」
    response = server_client.post(
        f"/projects/{world['alpha']}/llm",
        data={"csrf_token": _csrf(server_client, f"/projects/{world['alpha']}"),
              "model_row_id": model_row_id},
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = server_client.get(f"/projects/{world['alpha']}").text
    assert "项目选择" in page
    rows = _rows("set_project_llm")
    assert rows and rows[-1]["project_id"] == world["alpha"]
    detail = json.loads(rows[-1]["detail_json"])
    assert set(detail) == {"state", "model"}

    # 清除选择（跟随全局默认）
    response = server_client.post(
        f"/projects/{world['alpha']}/llm",
        data={"csrf_token": _csrf(server_client, f"/projects/{world['alpha']}"),
              "model_row_id": ""},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "跟随全局默认" in server_client.get(f"/projects/{world['alpha']}").text


def test_project_card_requires_edit(server_client, server_admin, login, world):
    """viewer 只读：卡片没有表单；POST 直接 404（EDIT_PROJECT 门槛）。"""
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    bob = users_dao.create(conn, username="bob", password_record=record)
    grants.grant(conn, user_id=bob.id, project_id=world["alpha"], role_code="viewer")
    conn.close()
    _login_as(server_client, bob.username, PASSWORD)
    page = server_client.get(f"/projects/{world['alpha']}").text
    assert "AI 大模型" in page and 'name="model_row_id"' not in page
    response = server_client.post(
        f"/projects/{world['alpha']}/llm",
        data={"csrf_token": _csrf(server_client, f"/projects/{world['alpha']}"),
              "model_row_id": ""},
        follow_redirects=False,
    )
    assert response.status_code == 404
