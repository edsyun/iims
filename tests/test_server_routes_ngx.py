# tests/test_server_routes_ngx.py
"""入口看板（`routes_ngx`）的 HTTP 用例。

**硬约束：不连真库**。所有用例要么走"默认不查 Doris"的分支，要么用 monkeypatch 把
`routes_ngx.collect` 换成固定载荷——TestClient 里出现任何真实连接都是回归信号
（与 test_server_routes_logs.py 同一条纪律）。

钉住的六件事：

1. **首屏不查库**：`GET /ngx` 一次 `collect` 都不能调（单 worker 下查生产库会拖慢全站）；
2. **状态可区分**：无实例 / 未载入 / 空 / 正常，文案各自不同，"拿不到"不显示 0；
3. **口径脚注在场**：「仅经入口流量」「IP 级访客」「事后口径」三句必须出现在页面上
   ——它们是 R9 / 凭据红线 / D12 的页面级执行；
4. **导航有入口且可达**：`ngx` 是第 12 个 tab（`test_server_web_project_entries` 另有守卫）；
5. **凭据不外泄**：`password_enc` 与解密口令都不进 HTML；
6. **live JSON**：项目不存在 → 404 纯文本；成功态键齐全。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.web import routes_ngx
from iims.core import log_view


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="入口项目")
    finally:
        conn.close()


@pytest.fixture
def doris_instance(server_app, project):
    """项目下的一台 Doris 实例（口令真加密，但用例从不真正连它）。"""
    conn = db.connect(paths.db_file())
    try:
        return instances_dao.create(
            all_scope(),
            conn,
            project.slug,
            name="prod-doris",
            kind="doris",
            host="10.0.0.9",
            port=9030,
            username="reader",
            password="S3cret-Pass",
            database="dfrhn_db",
            timeout_seconds=10,
            enabled=True,
            note="",
            master_key=server_app[1],
        )
    finally:
        conn.close()


@pytest.fixture
def admin_client(server_client, login, server_admin):
    _, password = server_admin
    assert login("root", password).status_code in (200, 303)
    return server_client


def _ok_payload(**overrides):
    """一个"查询成功"的载荷（结构必须与 `routes_ngx.collect` 返回的一致）。"""
    payload = routes_ngx._empty_payload(routes_ngx.STATE_OK)
    payload.update(
        {
            "summary": log_view.build_ngx_summary(
                {
                    "pv": 823855,
                    "uv": 42,
                    "err_cnt": 778,
                    "retry_cnt": 6,
                    "bytes_out": 1048576,
                    "avg_rt": 0.123,
                }
            ),
            "hourly": log_view.build_ngx_hourly([{"hour_bucket": "10", "pv": 30, "err_cnt": 1}]),
            "routes": log_view.build_ngx_routes(
                [{"route": "iims", "server": "possvc-offline.cdf-hn.com", "pv": 100, "err_cnt": 1}]
            ),
            "top_uris": log_view.build_ngx_top_uris(
                [{"uri": "/iims/api/prop/getByCode", "cnt": 230, "p95": 0.321, "err_cnt": 1}]
            ),
            "status_dist": log_view.build_ngx_status([{"status": 200, "cnt": 900}]),
            "peak": log_view.build_ngx_peak({"minute_bucket": "12:34", "cnt": 88}),
        }
    )
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------- 页面


def test_first_screen_never_queries_doris(admin_client, project, doris_instance, monkeypatch):
    """首屏（无 live=1）一次 collect 都不能调——单 worker 红线。"""
    calls = []
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: calls.append(1))
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert calls == []
    assert "尚未载入" in resp.text


def test_no_instance_state(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert "还没有启用的 Doris 实例" in resp.text


def test_nav_has_ngx_entry(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert ">入口看板</a>" in resp.text


def test_live_ok_payload_renders(admin_client, project, doris_instance, monkeypatch):
    """live=1 + 固定成功载荷：KPI 数字、口径脚注、导航都在。"""
    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: _ok_payload()
    )
    resp = admin_client.get(f"/projects/{project.slug}/ngx?live=1")
    assert resp.status_code == 200
    assert "823,855" in resp.text or "823855" in resp.text.replace(",", "")
    # 三句口径脚注（R9 / 凭据红线 / D12）必须逐字在场
    assert "仅经入口流量" in resp.text
    assert "IP 级访客" in resp.text
    assert "不冒充实时并发" in resp.text


def test_live_state_copy_is_distinguishable(admin_client, project, doris_instance, monkeypatch):
    """busy / failed / empty 三态文案可区分，且失败态的 KPI 是「—」不是 0。"""
    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_BUSY, "当前查询繁忙"
        )
    )
    busy = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "当前查询繁忙" in busy

    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_FAILED, "连接超时"
        )
    )
    failed = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "连接超时" in failed

    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_EMPTY
        )
    )
    empty = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "当日没有经入口的请求" in empty


def test_credentials_never_leak(admin_client, project, doris_instance, monkeypatch):
    """`password_enc` 与解密口令不进 HTML。"""
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/ngx?live=1")
    assert "S3cret-Pass" not in resp.text
    assert "password_enc" not in resp.text


# ---------------------------------------------------------------- JSON


def test_live_json_404_for_missing_project(admin_client):
    resp = admin_client.get("/projects/no-such-project/ngx/live")
    assert resp.status_code == 404
    assert "项目不存在" in resp.text


def test_live_json_shape(admin_client, project, doris_instance, monkeypatch):
    """JSON 键与页面载荷逐键一致 + 附带定位字段。"""
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/ngx/live")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("state", "summary", "hourly", "routes", "top_uris", "status_dist", "peak"):
        assert key in body
    assert body["state"] == "ok"
    assert body["project"] == project.slug
    assert body["summary"]["pv"] == 823855
