"""链路通口径（``expected_status = ANY_HTTP_STATUS``）的离线测试。

判定的是「对端有没有回 HTTP 响应」而不是「服务好不好」：2xx/3xx/4xx/5xx 一律 ok，
只有 DNS / 连接 / TLS / 读超时导致拿不到状态码才 fail。全部通过注入点替换网络，
不访问任何真实地址（AGENTS §2 第 2 条）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

import pytest
import requests

import iims_server.core.checkers as checkers
from iims_server.core import models as core_models
from iims_server.core.models import ANY_HTTP_STATUS, Target

pytest.importorskip("fastapi")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.models import HttpTarget  # noqa: E402
from iims_server.web import routes_targets  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
           "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _not_after(dt: datetime) -> str:
    return (f"{_MONTHS[dt.month - 1]} {dt.day:02d} {dt.hour:02d}:"
            f"{dt.minute:02d}:{dt.second:02d} {dt.year} GMT")


def _dns_ok(host: str):
    return True, ["93.184.216.34"]


def _cert_ok(host: str, port: int = 443, timeout: float | None = None, verify: bool = True):
    return {"notAfter": _not_after(NOW + timedelta(days=400))}


def _link_target(**overrides) -> Target:
    data = dict(name="Third-链路测试", url="https://api.example.com/x",
                expected_status=ANY_HTTP_STATUS, timeout_seconds=5.0)
    data.update(overrides)
    return Target(**data)


def _run(target: Target, *, probe, cert=None, dns=None, now=NOW):
    return checkers.check_target(
        target, now=now, _dns=dns or _dns_ok, _probe=probe, _cert=cert or _cert_ok,
    )


# ---------- 1) core 判定：任意状态码都算链路通 ----------

@pytest.mark.parametrize("status", [200, 204, 301, 302, 307, 400, 401, 403,
                                    404, 405, 429, 500, 502, 503, 504])
def test_link_mode_accepts_every_http_status(status):
    probe = lambda url, timeout, verify=True: (status, 10.0)
    check = _run(_link_target(), probe=probe)
    assert check.verdict == "ok", check.messages
    assert check.http_status == status


@pytest.mark.parametrize("status", [301, 401, 404, 500, 503])
def test_default_mode_still_rejects_non_2xx(status):
    """原有「任意 2xx」口径不能被链路模式改坏。"""
    probe = lambda url, timeout, verify=True: (status, 10.0)
    target = _link_target(expected_status=None)
    check = _run(target, probe=probe)
    assert check.verdict == "fail"


def test_exact_status_still_matches_exactly():
    probe = lambda url, timeout, verify=True: (404, 10.0)
    assert _run(_link_target(expected_status=404), probe=probe).verdict == "ok"
    assert _run(_link_target(expected_status=200), probe=probe).verdict == "fail"


def test_link_mode_fails_when_no_http_response(monkeypatch):
    """拿不到状态码 = 链路不通；三次重试的 5 秒等待在测试里跳过。"""
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)

    def boom(url, timeout, verify=True):
        raise requests.Timeout("timed out")

    check = _run(_link_target(), probe=boom)
    assert check.verdict == "fail"
    assert check.http_status is None
    assert any("3 次尝试均失败" in m for m in check.messages)


def test_link_mode_cert_failure_is_only_a_message():
    """http:// 内网地址必然取不到证书，不能因此把 4xx 的链路通判成 fail。"""
    def bad_cert(*args, **kwargs):
        raise ValueError("not a TLS endpoint")

    probe = lambda url, timeout, verify=True: (404, 10.0)
    check = _run(_link_target(url="http://10.0.0.1:8080/x"), probe=probe, cert=bad_cert)
    assert check.verdict == "ok"
    assert any("链路通口径仅提示" in m for m in check.messages)


def test_link_mode_slow_response_is_only_a_message():
    probe = lambda url, timeout, verify=True: (503, 9999.0)
    check = _run(_link_target(), probe=probe)
    assert check.verdict == "ok"
    assert any("链路通口径仅提示" in m for m in check.messages)


# ---------- 2) 字段校验：三种口径 ----------

@pytest.mark.parametrize("value,valid", [
    (None, True), (ANY_HTTP_STATUS, True), (100, True), (200, True), (599, True),
    (99, False), (600, False), (999, False), (-1, False),
    (False, False), (True, False), ("200", False),
])
def test_validate_target_status_modes(value, valid):
    errors = core_models.validate_target("n", "https://x.example.com/", value, 5.0)
    assert bool(errors) is not valid


def test_target_dict_roundtrip_keeps_link_mode():
    target = _link_target()
    assert core_models.Target.from_dict(target.to_dict()).expected_status == ANY_HTTP_STATUS


# ---------- 3) Web 层的解析 / 展示 / 提示 ----------

@pytest.mark.parametrize("raw", ["any", "ANY", "link", "链路通"])
def test_form_accepts_link_mode_keyword(raw):
    assert routes_targets._parse_expected_status(raw) == (ANY_HTTP_STATUS, "")


def test_form_status_parsing_unchanged():
    assert routes_targets._parse_expected_status("") == (None, "")
    assert routes_targets._parse_expected_status("204") == (204, "")
    assert routes_targets._parse_expected_status("两百")[1]


def test_form_value_and_list_label():
    assert routes_targets._expected_form_value(None) == ""
    assert routes_targets._expected_form_value(ANY_HTTP_STATUS) == "any"
    assert routes_targets._expected_form_value(404) == "404"

    row = routes_targets._row(HttpTarget(id="t", project_id="p", name="Third-x",
                                        expected_status=ANY_HTTP_STATUS))
    assert row["expected_label"] == routes_targets.LINK_MODE_LABEL
    plain = routes_targets._row(HttpTarget(id="t", project_id="p", name="Third-y"))
    assert plain["expected_label"] == routes_targets.ANY_STATUS_LABEL


def test_batch_message_for_link_ops():
    assert "切为链路通口径" in routes_targets._batch_message("link_on", "3")
    assert "切回 2xx 口径" in routes_targets._batch_message("link_off", "3")
    assert "判定口径未变" in routes_targets._batch_message("link_on", "0")
    assert routes_targets._batch_message("unknown", "3") == ""  # 闭集合，不反射自由文本


# ---------- 4) DAO 批量切换 ----------

def _make(server_conn, slug: str, name: str, expected_status=None) -> str:
    return targets_dao.create(
        all_scope(), server_conn, slug, name=name,
        url=f"https://{name}.example.com/", expected_status=expected_status,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    ).id


def test_set_link_mode_many_roundtrip(server_conn, server_project):
    ids = [_make(server_conn, server_project.slug, f"Third-{i}") for i in range(3)]
    exact = _make(server_conn, server_project.slug, "Third-exact", expected_status=404)

    assert targets_dao.set_link_mode_many(
        all_scope(), server_conn, server_project.slug, ids, True
    ) == 3
    for tid in ids:
        assert targets_dao.get(all_scope(), server_conn, server_project.slug, tid).expected_status == ANY_HTTP_STATUS

    # 切回只影响链路模式的行，精确码的行不受影响
    assert targets_dao.set_link_mode_many(
        all_scope(), server_conn, server_project.slug, ids + [exact], False
    ) == 3
    for tid in ids:
        assert targets_dao.get(all_scope(), server_conn, server_project.slug, tid).expected_status is None
    assert targets_dao.get(all_scope(), server_conn, server_project.slug, exact).expected_status == 404


def test_set_link_mode_many_empty_ids_is_noop(server_conn, server_project):
    assert targets_dao.set_link_mode_many(
        all_scope(), server_conn, server_project.slug, [], True
    ) == 0


# ---------- 5) 端到端：批量表单一键切换（生产上就是靠这个 op） ----------

def test_batch_link_on_off_via_web(server_app, server_client, login, server_admin):
    user, password = server_admin
    response = login(user.username, password)
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="链路批量切换项目")
        slug = project.slug
        tid = _make(conn, slug, "Third-web")
    finally:
        conn.close()

    page = server_client.get(f"/projects/{slug}/targets")
    token = extract_csrf(page.text)
    resp = server_client.post(
        f"/projects/{slug}/targets/batch",
        data={"op": "link_on", "target_id": tid, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "batch=link_on&hits=1" in resp.headers["location"]

    conn = db.connect(paths.db_file())
    try:
        row = targets_dao.get(all_scope(), conn, slug, tid)
        assert row.expected_status == ANY_HTTP_STATUS
    finally:
        conn.close()

    token = extract_csrf(server_client.get(f"/projects/{slug}/targets").text)
    resp = server_client.post(
        f"/projects/{slug}/targets/batch",
        data={"op": "link_off", "target_id": tid, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert targets_dao.get(all_scope(), conn, slug, tid).expected_status is None
    finally:
        conn.close()
