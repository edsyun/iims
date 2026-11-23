"""`/api/agent/*`：令牌鉴权、线协议往返、错误码与"不认 cookie 会话"。

**本模块不调 `check_csrf`**：它只有令牌鉴权、不读 cookie，所以没有 CSRF 面。
下面的 `test_cookie_session_is_ignored_by_the_agent_api` 是这条的护栏——
一旦有人给这些路由加了会话回退，浏览器就能被第三方站点借道。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import agent_collect, agent_protocol as proto, db, paths  # noqa: E402
from iims_server.dao import host_agent as agent_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

_IP = "10.0.0.9"


@pytest.fixture
def world(server_app, server_admin):
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="上报项目")
    host_dao.upsert_asset(all_scope(), conn, project.slug, _IP, "应用服务器", "腾讯云", "")
    token = agent_collect.generate_token(all_scope(), conn, project.slug, _IP).token
    conn.close()
    return {"slug": project.slug, "token": token}


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _heartbeat_body(version="1"):
    return (
        f"agent_version\t{version}\n"
        f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
        "host_time\t2026-09-25T10:00:00+08:00\n"
    )


def test_heartbeat_requires_a_bearer_token(server_client, world):
    response = server_client.post("/api/agent/heartbeat", content=_heartbeat_body())
    assert response.status_code == 401
    assert "令牌" in response.text
    assert server_client.post(
        "/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth("iims_agent_bogus")
    ).status_code == 401


def test_heartbeat_round_trip_collects_and_reports(server_client, server_admin, world):
    slug, token = world["slug"], world["token"]
    first = server_client.post("/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth(token))
    assert first.status_code == 200
    assert first.headers["content-type"].startswith("text/plain")
    assert "COLLECT\tno" in first.text and "no_request" in first.text

    # 服务端下发一次采集请求（模拟页面上的「立即采集」）
    conn = db.connect(paths.db_file())
    agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")
    conn.close()

    plan = server_client.post("/api/agent/heartbeat", content=_heartbeat_body(), headers=_auth(token))
    lines = [line.split("\t") for line in plan.text.strip().splitlines()]
    assert lines[0] == ["COLLECT", "yes"]
    request_id = dict((line[0], line[1]) for line in lines if len(line) > 1)["REQUEST_ID"]
    metrics = [line[1] for line in lines if line[0] == "METRIC"]
    assert len(metrics) == len(agent_collect.COLLECTION_COMMANDS)

    body = f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n"
    for spec in agent_collect.COLLECTION_COMMANDS:
        out = "8" if spec.is_numeric else "x"
        body += f"RESULT\t{spec.name}\t0\t{proto.b64_encode(out.encode())}\t\n"
    report = server_client.post("/api/agent/metrics", content=body, headers=_auth(token))
    assert report.status_code == 200
    assert "SAVED" in report.text

    conn = db.connect(paths.db_file())
    summary = host_dao.get_metrics_summary(all_scope(), conn, slug, _IP)
    conn.close()
    assert len(summary) == len(agent_collect.COLLECTION_COMMANDS)


def test_report_rejects_unknown_metrics_and_duplicates(server_client, world):
    slug, token = world["slug"], world["token"]
    conn = db.connect(paths.db_file())
    _request_id = agent_collect.issue_requests(all_scope(), conn, slug, [_IP], kind="manual")[0]
    state = agent_dao.get_agent(all_scope(), conn, slug, _IP)
    conn.close()

    bogus = (
        f"REQUEST_ID\t{state.request_id}\n"
        f"RESULT\tnot_a_metric\t0\t{proto.b64_encode(b'1')}\t\n"
    )
    assert server_client.post(
        "/api/agent/metrics", content=bogus, headers=_auth(token)
    ).status_code == 400

    good = (
        f"REQUEST_ID\t{state.request_id}\nAGENT_VERSION\t1\n"
        f"RESULT\tcpu_cores\t0\t{proto.b64_encode(b'8')}\t\n"
    )
    assert server_client.post(
        "/api/agent/metrics", content=good, headers=_auth(token)
    ).status_code == 200
    # 第二次同 request_id ⇒ 409（幂等；不重复落库）
    assert server_client.post(
        "/api/agent/metrics", content=good, headers=_auth(token)
    ).status_code == 409


def test_report_rejects_a_too_large_body(server_client, world):
    huge = "x" * (agent_collect.AGENT_MAX_BODY_BYTES + 1)
    response = server_client.post(
        "/api/agent/metrics", content=huge, headers=_auth(world["token"])
    )
    assert response.status_code == 413


def test_malformed_bodies_are_400_with_chinese_reason(server_client, world):
    response = server_client.post(
        "/api/agent/metrics", content="REQUEST_ID\tr1\nRESULT\tcpu_cores\tx\t\t\n",
        headers=_auth(world["token"]),
    )
    assert response.status_code == 400
    assert "退出码" in response.text


def test_cookie_session_is_ignored_by_the_agent_api(server_client, server_admin, world, login):
    """**没有会话回退**：登录态打这些路由也必须 401（否则 CSRF 面立刻回来）。"""
    login("root", "RootSecret123")
    response = server_client.post("/api/agent/heartbeat", content=_heartbeat_body())
    assert response.status_code == 401
