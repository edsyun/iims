"""测试来源限流的真实登录入口，SQLite 与 ASGI 均使用临时环境。"""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import auth, db, paths  # noqa: E402
from iims_server.dao import rate_limit as ledger  # noqa: E402
from iims_server.web import rate_limit, routes_email  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


def _submit(client, *, csrf=None, username="nobody", password=""):
    if csrf is None:
        csrf = extract_csrf(client.get("/login").text)
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def test_login_limit_checks_csrf_and_stops_before_password_verification(server_client, monkeypatch):
    calls = []

    def deny(conn, username, password):
        assert not conn.in_transaction
        calls.append(username)
        raise auth.InvalidCredentials("用户名或密码错误")

    monkeypatch.setattr(auth, "authenticate_password", deny)
    assert _submit(server_client, csrf="").status_code == 400
    for index in range(30):
        assert _submit(server_client, username=f"unknown{index}").status_code == 200

    blocked = _submit(server_client, username="known")
    assert blocked.status_code == 429
    assert "登录请求过于频繁" in blocked.text
    assert len(calls) == 30
    with closing(db.connect(paths.db_file())) as conn:
        rows = conn.execute(
            "SELECT kind, key, COUNT(*) FROM rate_limit_hit GROUP BY kind, key"
        ).fetchall()
        assert [tuple(row) for row in rows] == [("login_ip", "unknown", 30)]


def test_successful_login_keeps_ip_usage_and_account_lock_remains_independent(
    server_client, server_user, monkeypatch
):
    user, password = server_user
    monkeypatch.setattr(rate_limit, "_LOGIN_IP_LIMIT", 6)
    assert _submit(server_client, username=user.username, password=password).status_code == 303
    for _ in range(5):
        assert _submit(server_client, username=user.username, password="wrong").status_code == 200
    assert _submit(server_client, username=user.username, password=password).status_code == 429

    with closing(db.connect(paths.db_file())) as conn:
        # 清理来源额度后仍无法登录，说明来源限流和账号锁定独立生效。
        ledger.prune_older_than(conn, cutoff=float("inf"), kinds=("login_ip",))
    locked = _submit(server_client, username=user.username, password=password)
    assert locked.status_code == 200
    assert "锁定" in locked.text


def test_login_window_survives_new_process_and_expires_at_boundary(server_app, monkeypatch):
    monkeypatch.setattr(rate_limit.time, "time", lambda: 2000.0)
    with closing(db.connect(paths.db_file())) as conn:
        for _ in range(30):
            assert rate_limit.allow_login(conn, "203.0.113.15")

    # 子进程没有当前进程的计数和时间替身，重新打开同一个临时数据库。
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from contextlib import closing\n"
            "from iims_server import db, paths\n"
            "from iims_server.web import rate_limit\n"
            "with closing(db.connect(paths.db_file())) as conn:\n"
            "    rate_limit.time.time = lambda: 2899.0\n"
            "    assert not rate_limit.allow_login(conn, '203.0.113.15')\n"
            "    rate_limit.time.time = lambda: 2900.0\n"
            "    assert rate_limit.allow_login(conn, '203.0.113.15')\n",
        ],
        check=True,
        timeout=20,
    )


def test_login_limit_reserves_concurrent_requests_atomically(server_app, monkeypatch):
    monkeypatch.setattr(rate_limit, "_LOGIN_IP_LIMIT", 4)
    start = Barrier(8, timeout=10)

    def take_slot(_):
        with closing(db.connect(paths.db_file())) as conn:
            start.wait()
            return rate_limit.allow_login(conn, "203.0.113.17")

    with ThreadPoolExecutor(max_workers=8) as workers:
        results = list(workers.map(take_slot, range(8)))
    assert results.count(True) == 4
    assert results.count(False) == 4


def test_login_and_reset_capacities_do_not_evict_each_others_keys(server_app, monkeypatch):
    monkeypatch.setattr(rate_limit, "_LOGIN_IP_LIMIT", 1)
    monkeypatch.setattr(rate_limit, "_LOGIN_IP_MAX_KEYS", 1)
    monkeypatch.setattr(routes_email, "_MAX_RATE_KEYS", 1)
    reset_source = ("reset_ip", "203.0.113.20")
    with closing(db.connect(paths.db_file())) as conn:
        ledger.record_hits(conn, [("email", "expired@example.invalid")], now=0)
        assert rate_limit.allow_login(conn, "203.0.113.19")
        assert conn.execute("SELECT 1 FROM rate_limit_hit WHERE kind = 'email'").fetchone()
        for _ in range(5):
            routes_email._rate_touch(conn, reset_source)

        assert not rate_limit.allow_login(conn, "203.0.113.19")
        assert not rate_limit.allow_login(conn, "203.0.113.20")
        assert routes_email._rate_blocked(conn, reset_source)

        routes_email._rate_touch(conn, ("reset_ip", "203.0.113.21"))
        assert not routes_email._rate_blocked(conn, reset_source)
        assert not rate_limit.allow_login(conn, "203.0.113.19")


def test_login_ledger_fault_does_not_call_authentication(server_app, monkeypatch):
    from fastapi.testclient import TestClient

    def broken_ledger(*args, **kwargs):
        raise db.DatabaseError("账本不可用")

    def unexpected_authentication(*args, **kwargs):
        pytest.fail("账本未占用配额时不能验证密码")

    monkeypatch.setattr(rate_limit, "allow_login", broken_ledger)
    monkeypatch.setattr(auth, "authenticate_password", unexpected_authentication)
    with TestClient(server_app[0], raise_server_exceptions=False) as client:
        assert _submit(client).status_code == 500
