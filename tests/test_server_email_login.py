"""Issue #6 B8：登录页可用已核验邮箱替代用户名。"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.web import deps  # noqa: E402


def _bind_verified_email(user, email="alice@example.com"):
    conn = db.connect(paths.db_file())
    try:
        users_dao.set_email(conn, user.id, email)
        users_dao.mark_email_verified(conn, user.id)
    finally:
        conn.close()
    return email


def test_login_page_says_username_or_email(server_client):
    response = server_client.get("/login")
    assert response.status_code == 200
    assert "用户名或邮箱" in response.text


def test_login_by_email_success_matches_username_session_and_audit(
    server_client, server_user, login
):
    """邮箱登录签发的会话与审计，和用户名登录落到同一用户与同一对象口径。"""
    user, password = server_user
    email = _bind_verified_email(user)

    by_name = login(user.username, password)
    assert by_name.status_code == 303
    assert deps.SESSION_COOKIE in server_client.cookies
    server_client.cookies.clear()

    by_email = login(email, password)
    assert by_email.status_code == 303
    assert by_email.headers["location"] == "/"
    assert deps.SESSION_COOKIE in server_client.cookies
    assert server_client.get("/").status_code == 200

    conn = db.connect(paths.db_file())
    try:
        session_rows = conn.execute(
            "SELECT user_id FROM session WHERE user_id = ?", (user.id,)
        ).fetchall()
        login_entries = [
            entry
            for entry in audit_dao.list_recent(conn)
            if entry.action == "login" and entry.user_id == user.id
        ]
    finally:
        conn.close()
    assert len(session_rows) == 2
    assert len(login_entries) == 2
    assert {
        (
            entry.object_type,
            entry.object_id,
            tuple(entry.detail.items()),
            entry.ip,
        )
        for entry in login_entries
    } == {("user", user.id, (), "testclient")}


def test_login_by_unverified_email_keeps_unified_failure(server_client, server_user, login):
    """未核验邮箱不能登录，也不给区别于“无此用户”的页面信号。"""
    user, password = server_user
    conn = db.connect(paths.db_file())
    try:
        users_dao.set_email(conn, user.id, "alice@example.com")
    finally:
        conn.close()

    unverified = login("alice@example.com", password)
    unknown = login("nobody@example.com", password)
    assert unverified.status_code == unknown.status_code == 200
    assert "用户名或密码错误" in unverified.text
    assert "用户名或密码错误" in unknown.text

    conn = db.connect(paths.db_file())
    try:
        assert users_dao.get(conn, user.id).failed_attempts == 0
    finally:
        conn.close()


def test_login_by_verified_email_wrong_password_counts_failure(
    server_client, server_user, login
):
    """邮箱命中但密码错：页面文案与用户名路径一致，并推进既有失败计数。"""
    user, password = server_user
    _bind_verified_email(user)

    wrong = login("alice@example.com", "WrongPass123")
    username_wrong = login(user.username, "WrongPass123")
    assert wrong.status_code == username_wrong.status_code == 200
    assert "用户名或密码错误" in wrong.text
    assert "用户名或密码错误" in username_wrong.text

    conn = db.connect(paths.db_file())
    try:
        assert users_dao.get(conn, user.id).failed_attempts == 2
    finally:
        conn.close()
