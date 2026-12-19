# tests/test_server_system_smtp.py
"""系统级 SMTP 邮件通道（`routes_system_smtp.py` + `system_mailer.py`，迁移 0049 D2）。

全部离线：SMTP 一律 monkeypatch（绝不连真实网络/真实 SMTP，AGENTS §2.2），不起浏览器。

覆盖：
- RBAC：``MANAGE_SETTINGS``（= system_admin）之外的访问一律 404（普通用户 /
  project_admin / security_admin），不暴露存在性；未近期再鉴别 → 303 到 /reauth；
- CSRF：缺失/错误 → 400；
- 保存：密码留空沿用旧密文、新密码加密落库（明文不出现在响应/审计/库里）、
  clear-password 后读取为空；表单校验（host 空 / 端口越界 / 邮箱非法）→ 200
  原地重渲染 + 中文错误；
- 页面：密码永不回显（只有「已设置/未设置」语义的 placeholder）；
- send_system_mail：未配置/未启用不发信（SMTP mock 零调用）；port 465/587/25 的
  连接方式选择（SMTP_SSL / STARTTLS / 明文）；超时参数传递；归类中文失败消息
  不含异常原文；审计动作与 detail 键集合规。
"""

from __future__ import annotations

import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths, secretstore
from iims_server.core import auth as core_auth
from iims_server.dao import memberships as grants
from iims_server.dao import system_smtp as system_smtp_dao
from iims_server.dao import users as users_dao
from iims_server.dao.scope import all_scope
from iims_server.smtp_settings import smtp_connection_plan
from iims_server.system_mailer import (
    REASON_NOT_CONFIGURED,
    REASON_NOT_ENABLED,
    send_system_mail,
    valid_base_url,
)
from tests.conftest import extract_csrf

PASSWORD = "Secret123456"
SMTP_PASSWORD = "FAKE-Smtp-1-8f3c1d9a4b6e2f70"


# ---------- 假 SMTP 与夹具 ----------


class _FakeSMTP:
    """假 SMTP 入口：记录实例化参数与 sendmail 调用（patch 的是模块属性）。

    ``context``（审查 N1，2026-12-20）：发送端必须把校验型 SSL context 显式传给
    SMTP_SSL 构造器（隐式 TLS）或 ``starttls()``（显式升级），这里原样记录供断言。
    """

    calls: list[dict] = []
    #: 非 None 时 sendmail 抛这个异常（模拟发送失败）。
    exc: Exception | None = None
    #: 非 None 时 starttls 抛这个异常（模拟 TLS 协商失败，审查 A 的回归）。
    starttls_exc: Exception | None = None

    def __init__(self, host, port, timeout=30, context=None):
        _FakeSMTP.calls.append(
            {"op": "connect", "host": host, "port": port, "timeout": timeout,
             "context": context}
        )
        self._host = host

    def starttls(self, context=None):
        """记录 TLS 协商（顺序断言的承重点：必须在 login/sendmail 之前）。"""
        _FakeSMTP.calls.append({"op": "starttls", "context": context})
        if _FakeSMTP.starttls_exc is not None:
            raise _FakeSMTP.starttls_exc

    def login(self, user, password):
        _FakeSMTP.calls.append({"op": "login", "user": user})

    def sendmail(self, from_addr, to_addrs, msg):
        if _FakeSMTP.exc is not None:
            raise _FakeSMTP.exc
        _FakeSMTP.calls.append(
            {"op": "sendmail", "from": from_addr, "to": list(to_addrs), "msg": msg}
        )

    def quit(self):
        pass


@pytest.fixture
def fake_smtp(monkeypatch):
    """把 system_mailer 的两个连接类换成假入口，并清空调用记录。"""
    import iims_server.system_mailer as mailer

    _FakeSMTP.calls = []
    _FakeSMTP.exc = None
    _FakeSMTP.starttls_exc = None
    monkeypatch.setattr(mailer.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", _FakeSMTP)
    return _FakeSMTP


@pytest.fixture
def world(server_app):
    """alice（甲项目 project_admin）+ secadmin（security_admin）；超管由 server_admin 另给。"""
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="alice", password_record=record)
    alpha = projects_dao_create(conn)
    grants.grant(conn, user_id=alice.id, project_id=alpha, role_code="project_admin")
    # security_admin：有全局职责但不是 system_admin（拍板口径的反例角色）。
    # 走离线授予入口（测试场景下等价，且不跟 user_global_role 的列约束手搓 SQL）。
    from iims_server import global_roles

    sec = users_dao.create(conn, username="secadmin", password_record=record)
    global_roles.grant_duty_offline(conn, username="secadmin", role_code="security_admin")
    conn.close()
    return {"alice": alice, "alpha": alpha, "sec": sec}


def projects_dao_create(conn: sqlite3.Connection) -> str:
    from iims_server.dao import projects as projects_dao

    return projects_dao.create(all_scope(), conn, name="甲项目").slug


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


def _conn() -> sqlite3.Connection:
    return db.connect(paths.db_file())


def _audit_rows(action: str | None = None) -> list:
    conn = _conn()
    try:
        if action:
            return conn.execute(
                "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
            ).fetchall()
        return conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()
    finally:
        conn.close()


def _save_config(
    conn: sqlite3.Connection, *, enabled: bool = True, port: int = 465,
    use_tls: bool = True, password: str = SMTP_PASSWORD,
) -> None:
    """直接经 DAO 造一份系统配置（绕开 Web 表单，给发送路径做前置）。"""
    master = secretstore.load_master_key()
    system_smtp_dao.save(
        conn, host="smtp.example.com", port=port, user="no-reply@example.com",
        password_enc=system_smtp_dao.encrypt_password(password, master),
        from_addr="no-reply@example.com", use_tls=use_tls, enabled=enabled,
    )


# ---------- RBAC：只有 system_admin（经 MANAGE_SETTINGS）能进 ----------


def test_page_requires_system_admin(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    assert server_client.get("/settings/system-smtp").status_code == 200
    _login_as(server_client, world["alice"].username, PASSWORD)
    # project_admin 没有全局能力 → 与"不存在"同一个 404 形态
    assert server_client.get("/settings/system-smtp").status_code == 404
    _login_as(server_client, world["sec"].username, PASSWORD)
    # security_admin 也不是 system_admin → 同样 404（主人拍板：只授予 system_admin）
    assert server_client.get("/settings/system-smtp").status_code == 404


def test_save_and_test_require_system_admin(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    assert server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "u", "password": SMTP_PASSWORD, "from_addr": "f@example.com",
              "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    ).status_code == 303
    _login_as(server_client, world["alice"].username, PASSWORD)
    # 越权者拿自己的 CSRF 打写路由 → 404（依赖解析期已拦，轮不到路由体）
    own_token = _csrf(server_client, "/")
    assert server_client.post(
        "/settings/system-smtp", data={"csrf_token": own_token, "host": "evil.example.com"},
        follow_redirects=False,
    ).status_code == 404
    assert server_client.post(
        "/settings/system-smtp/test",
        data={"csrf_token": own_token, "test_recipients": "a@example.com"},
        follow_redirects=False,
    ).status_code == 404


def test_requires_recent_reauth(server_client, server_admin, login, world):
    """未近期再鉴别（reauth_at 太旧）→ 303 到 /reauth，配置不落库。"""
    from iims_server.dao import sessions as sessions_dao

    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    conn = _conn()
    try:
        session = sessions_dao.list_for_user(conn, admin.id)[0]
        conn.execute(
            "UPDATE session SET reauth_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+08:00", session.id),
        )
        conn.commit()
    finally:
        conn.close()
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "u", "password": SMTP_PASSWORD, "from_addr": "f@example.com"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "/reauth" in response.headers["location"]
    conn = _conn()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM system_smtp").fetchone()["c"] == 0
    finally:
        conn.close()


# ---------- CSRF ----------


def test_missing_csrf_is_400(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    assert server_client.post(
        "/settings/system-smtp", data={"host": "smtp.example.com"},
        follow_redirects=False,
    ).status_code == 400
    assert server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": "wrong-token", "host": "smtp.example.com"},
        follow_redirects=False,
    ).status_code == 400
    assert server_client.post(
        "/settings/system-smtp/test",
        data={"csrf_token": "wrong-token", "test_recipients": "a@example.com"},
        follow_redirects=False,
    ).status_code == 400


# ---------- 保存：密码三分支与校验 ----------


def test_save_sets_encrypted_password(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "587",
              "user": "no-reply@example.com", "password": SMTP_PASSWORD,
              "from_addr": "no-reply@example.com", "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM system_smtp WHERE id = 'system'").fetchone()
        assert row["host"] == "smtp.example.com" and row["port"] == 587
        assert row["enabled"] == 1
        # 明文绝不落库（密文 + AAD 绑 system:smtp）
        assert SMTP_PASSWORD not in (row["password_enc"] or "")
        master = secretstore.load_master_key()
        assert system_smtp_dao.decrypt_password(row["password_enc"], master) == SMTP_PASSWORD
    finally:
        conn.close()
    # 页面不回显密码（placeholder 只说"已设置"）
    page = server_client.get("/settings/system-smtp").text
    assert SMTP_PASSWORD not in page
    assert "已设置" in page
    # 审计：动作 + detail 形状（不含密码任何形态）
    rows = _audit_rows("system_smtp_set")
    assert len(rows) == 1
    import json

    detail = json.loads(rows[0]["detail_json"])
    assert set(detail) == {"state", "host", "port", "use_tls", "enabled", "password_state"}
    assert detail["password_state"] == "set"
    assert SMTP_PASSWORD not in rows[0]["detail_json"]


def test_save_empty_password_keeps_old(server_client, server_admin, login, world):
    """密码留空 = 沿用旧密文（password_state=kept）；响应与审计都不含明文。"""
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "u", "password": SMTP_PASSWORD, "from_addr": "f@example.com",
              "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    conn = _conn()
    try:
        old_enc = conn.execute(
            "SELECT password_enc FROM system_smtp WHERE id = 'system'"
        ).fetchone()["password_enc"]
    finally:
        conn.close()
    # 第二次保存：改 host、密码留空
    token2 = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token2, "host": "smtp2.example.com", "port": "465",
              "user": "u", "password": "", "from_addr": "f@example.com",
              "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM system_smtp WHERE id = 'system'").fetchone()
        assert row["host"] == "smtp2.example.com"
        assert row["password_enc"] == old_enc  # 原密文原样保留
    finally:
        conn.close()
    detail = [
        row["detail_json"] for row in _audit_rows("system_smtp_set")
    ][-1]
    assert '"password_state": "kept"' in detail or "'password_state': 'kept'" in detail


def test_save_clear_password_empties_it(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "u", "password": SMTP_PASSWORD, "from_addr": "f@example.com",
              "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    token2 = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token2, "host": "smtp.example.com", "port": "465",
              "user": "u", "password": "", "clear_password": "1",
              "from_addr": "f@example.com", "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = _conn()
    try:
        row = conn.execute("SELECT password_enc FROM system_smtp WHERE id = 'system'").fetchone()
        assert row["password_enc"] == ""  # 清空后读取为空
    finally:
        conn.close()


def test_save_validation_errors_are_chinese(server_client, server_admin, login, world):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    # host 空 + 端口越界 + 发件人非法
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "", "port": "99999",
              "user": "u", "password": "", "from_addr": "not-an-email"},
        follow_redirects=False,
    )
    assert response.status_code == 200  # 校验失败 → 200 原地重渲染（不是 400）
    assert "SMTP 服务器不能为空" in response.text
    assert "端口必须是 1–65535 的整数" in response.text
    assert "发件人必须是邮箱地址" in response.text
    # 协议前缀同样是中文报错
    response2 = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp://smtp.example.com", "port": "465",
              "user": "u", "password": "", "from_addr": ""},
        follow_redirects=False,
    )
    assert "不要带 smtp:// 等协议前缀" in response2.text
    conn = _conn()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM system_smtp").fetchone()["c"] == 0
    finally:
        conn.close()


def test_save_allows_free_auth_relay_without_user(server_client, server_admin, login, world):
    """审查 B 回归：user/password 留空 = 免认证中继，可保存（表单契约与模板一致）。"""
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "relay.internal", "port": "25",
              "user": "", "password": "",
              "from_addr": "iims@relay.internal", "use_tls": "", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert "用户名不能为空" not in response.text
    conn = _conn()
    try:
        row = conn.execute("SELECT * FROM system_smtp WHERE id = 'system'").fetchone()
        assert row["user"] == "" and row["enabled"] == 1
    finally:
        conn.close()


def test_save_requires_from_addr(server_client, server_admin, login, world):
    """审查 B 回归：from_addr 必填（系统通道绝不回退发件人，保存口就拦下）。"""
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "no-reply@example.com", "password": SMTP_PASSWORD,
              "from_addr": "", "use_tls": "1", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "发件人地址不能为空" in response.text
    conn = _conn()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM system_smtp").fetchone()["c"] == 0
    finally:
        conn.close()


# ---------- send_system_mail：不发信路径 / 连接方式 / 超时 / 失败归类 ----------


def test_send_does_nothing_when_not_configured(server_app, fake_smtp):
    """未配置 → 明确的「未配置」结果，SMTP mock 零调用。"""
    conn = _conn()
    try:
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert outcome.message == REASON_NOT_CONFIGURED
        assert _FakeSMTP.calls == []  # 零调用：绝不能碰网络
    finally:
        conn.close()


def test_send_does_nothing_when_disabled(server_app, fake_smtp):
    conn = _conn()
    try:
        _save_config(conn, enabled=False)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert outcome.message == REASON_NOT_ENABLED
        assert _FakeSMTP.calls == []
    finally:
        conn.close()


def test_send_success_recipients_and_login(server_app, fake_smtp):
    conn = _conn()
    try:
        _save_config(conn, port=465, use_tls=True)
        outcome = send_system_mail(
            "主题", "正文", ["a@example.com", "b@example.com"], purpose="t", conn=conn,
        )
        assert outcome.sent is True
        ops = [c for c in _FakeSMTP.calls if c["op"] == "sendmail"]
        assert len(ops) == 1
        assert ops[0]["to"] == ["a@example.com", "b@example.com"]
        assert ops[0]["from"] == "no-reply@example.com"
        # 认证信息确实传给了服务器
        logins = [c for c in _FakeSMTP.calls if c["op"] == "login"]
        assert logins and logins[0]["user"] == "no-reply@example.com"
        # 主题进入邮件头（非 ASCII 主题是 RFC 2047 编码形态，解码后断言）
        from email.header import decode_header, make_header

        subject_line = next(
            line for line in ops[0]["msg"].splitlines() if line.startswith("Subject:")
        )
        subject = str(make_header(decode_header(subject_line.split("Subject:", 1)[1])))
        assert subject == "主题"
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("port", "use_tls", "expected_cls"),
    [
        (465, True, "SMTP_SSL"),   # 465 + TLS → 隐式 SSL
        (587, True, "SMTP"),       # 其他端口 + TLS → STARTTLS
        (25, False, "SMTP"),       # 不启用 TLS → 明文
    ],
)
def test_connection_plan_matches_email_notify(port, use_tls, expected_cls):
    """连接方式选择：465/587/25 的口径与 email_notify 逐字一致（同一份函数）。"""
    import smtplib

    cls, use_starttls, implicit_tls = smtp_connection_plan(port, use_tls)
    assert cls is getattr(smtplib, expected_cls)
    assert use_starttls == (use_tls and port != 465)
    assert implicit_tls == (use_tls and port == 465), "隐式 TLS（465）与 STARTTLS 必须可区分"


def _verifying_context_props(context):
    """审查 N1 的核心安全属性：校验型 SSLContext（证书链 + 主机名都开着）。"""
    import ssl

    assert isinstance(context, ssl.SSLContext), f"必须是真 SSLContext：{context!r}"
    assert context.check_hostname is True, "主机名校验必须开启"
    assert context.verify_mode == ssl.CERT_REQUIRED, "证书链校验必须开启（CERT_REQUIRED）"


def test_starttls_upgrades_with_verifying_ssl_context(server_app, fake_smtp):
    """审查 N1 回归：STARTTLS 升级必须显式传校验型 context（默认 context 不校验证书）。"""
    conn = _conn()
    try:
        _save_config(conn, port=587, use_tls=True)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        starttls_call = next(c for c in _FakeSMTP.calls if c["op"] == "starttls")
        _verifying_context_props(starttls_call["context"])
    finally:
        conn.close()


def test_smtp_ssl_connects_with_verifying_ssl_context(server_app, fake_smtp):
    """审查 N1 回归：465 隐式 TLS 的校验型 context 必须交给 SMTP_SSL 构造器。"""
    conn = _conn()
    try:
        _save_config(conn, port=465, use_tls=True)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        connect = _FakeSMTP.calls[0]
        assert connect["op"] == "connect"
        _verifying_context_props(connect["context"])
        # 明文升级不发生：starttls 一次都没调（隐式 TLS 在构造器里完成握手）
        assert not [c for c in _FakeSMTP.calls if c["op"] == "starttls"]
    finally:
        conn.close()


def test_plain_connection_passes_no_context(server_app, fake_smtp):
    """明文路径（25 不加密）：构造器不传 context（smtplib.SMTP 签名本就不收）。"""
    conn = _conn()
    try:
        _save_config(conn, port=25, use_tls=False)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        connect = _FakeSMTP.calls[0]
        assert connect["context"] is None
        assert not [c for c in _FakeSMTP.calls if c["op"] == "starttls"]
    finally:
        conn.close()


def test_send_passes_timeout(server_app, fake_smtp):
    """超时参数确实传给了 SMTP 连接构造（单次短超时，不重试）。"""
    from iims_server.system_mailer import SYSTEM_SMTP_TIMEOUT_SECONDS

    conn = _conn()
    try:
        _save_config(conn, port=587, use_tls=True)
        send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        connects = [c for c in _FakeSMTP.calls if c["op"] == "connect"]
        assert connects and connects[0]["timeout"] == SYSTEM_SMTP_TIMEOUT_SECONDS
        # 只有一次 connect：单次发送、绝不重试（密码重置请求在前台等着）
        assert len(connects) == 1
    finally:
        conn.close()


def test_starttls_negotiated_before_login_and_send(server_app, fake_smtp):
    """审查 A 回归：STARTTLS 模式必须**先协商、后认证、再发信**（顺序钉死）。"""
    conn = _conn()
    try:
        _save_config(conn, port=587, use_tls=True)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        ops = [c["op"] for c in _FakeSMTP.calls]
        assert ops == ["connect", "starttls", "login", "sendmail"], ops
    finally:
        conn.close()


def test_starttls_failure_stops_no_login_sendmail_and_classifies(server_app, fake_smtp):
    """审查 A 回归：TLS 协商失败 → 停止、**不降级明文**、归类成 TLS 错误。"""
    import ssl as ssl_module

    _FakeSMTP.starttls_exc = ssl_module.SSLError("certificate verify failed")
    conn = _conn()
    try:
        _save_config(conn, port=587, use_tls=True)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert "TLS" in outcome.message, outcome.message
        # 协商失败后绝不 login / sendmail（不降级明文把信发出去）
        ops = [c["op"] for c in _FakeSMTP.calls]
        assert "login" not in ops and "sendmail" not in ops, ops
        assert "starttls" in ops
    finally:
        conn.close()


def test_starttls_unsupported_classifies_as_tls_error(server_app, fake_smtp):
    """服务器不支持 STARTTLS：给 TLS 归类，不落到"连接失败"（问题在加密升级）。"""
    import smtplib

    _FakeSMTP.starttls_exc = smtplib.SMTPNotSupportedError("STARTTLS not supported")
    conn = _conn()
    try:
        _save_config(conn, port=587, use_tls=True)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert "STARTTLS" in outcome.message, outcome.message
        ops = [c["op"] for c in _FakeSMTP.calls]
        assert "login" not in ops and "sendmail" not in ops, ops
    finally:
        conn.close()


def test_missing_from_addr_refuses_to_send(server_app, fake_smtp):
    """审查 B 回归：from_addr 缺失 → fail-closed 拒发（绝不回退收件人/SMTP user）。"""
    conn = _conn()
    try:
        _save_config(conn)
        conn.execute("UPDATE system_smtp SET from_addr = '' WHERE id = 'system'")
        conn.commit()
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert outcome.error_code == "incomplete"
        assert "发件人" in outcome.message, outcome.message
        assert _FakeSMTP.calls == [], "拒发路径绝不建立 SMTP 连接"
    finally:
        conn.close()


def test_free_auth_relay_skips_auth(server_app, fake_smtp):
    """审查 B 回归：免认证中继（user/password 为空）→ 不尝试 AUTH，直接发信。"""
    conn = _conn()
    try:
        _save_config(conn, port=25, use_tls=False, password="")
        conn.execute("UPDATE system_smtp SET user = '' WHERE id = 'system'")
        conn.commit()
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        ops = [c["op"] for c in _FakeSMTP.calls]
        assert ops == ["connect", "sendmail"], ops
        assert "login" not in ops
    finally:
        conn.close()


def test_user_without_password_skips_auth_not_fails(server_app, fake_smtp):
    """审查 B 回归：配了用户名但密码为空 → 跳过 AUTH（日志不误报认证失败）。"""
    conn = _conn()
    try:
        _save_config(conn, port=25, use_tls=False, password="")
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is True
        ops = [c["op"] for c in _FakeSMTP.calls]
        assert "login" not in ops and "sendmail" in ops, ops
    finally:
        conn.close()


def test_send_failure_message_is_classified_chinese(server_app, fake_smtp, monkeypatch):
    """失败 → 归类中文（绝不含异常原文）；审计动作 system_smtp_test 只记归类码。"""
    _FakeSMTP.exc = ConnectionRefusedError("refused 10.0.0.1:25 admin-secret-hostname")
    conn = _conn()
    try:
        _save_config(conn, port=25, use_tls=False)
        outcome = send_system_mail("s", "b", ["a@example.com"], purpose="t", conn=conn)
        assert outcome.sent is False
        assert "连接失败" in outcome.message
        # 异常原文里的主机名绝不进消息
        assert "admin-secret-hostname" not in outcome.message
    finally:
        conn.close()


def test_recipients_normalized_by_caller_not_mailer(server_app, fake_smtp):
    """mailer 不再去重（规范化职责在调用方）；空列表按配置缺陷拒绝。"""
    conn = _conn()
    try:
        _save_config(conn)
        outcome = send_system_mail("s", "b", [], purpose="t", conn=conn)
        assert outcome.sent is False and "收件人列表为空" in outcome.message
        assert _FakeSMTP.calls == []
    finally:
        conn.close()


# ---------- 测试发送路由：mock 成功 / 失败两路 + 审计 ----------


def _save_via_form(client, *, enabled: str = "1") -> None:
    token = _csrf(client, "/settings/system-smtp")
    response = client.post(
        "/settings/system-smtp",
        data={"csrf_token": token, "host": "smtp.example.com", "port": "465",
              "user": "no-reply@example.com", "password": SMTP_PASSWORD,
              "from_addr": "no-reply@example.com", "use_tls": "1", "enabled": enabled},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_route_test_send_success(server_client, server_admin, login, world, fake_smtp):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    _save_via_form(server_client)
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp/test",
        data={"csrf_token": token, "test_recipients": "me@example.com"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "flash=" in response.headers["location"]
    # 发送确实走了 mock
    assert any(c["op"] == "sendmail" for c in _FakeSMTP.calls)
    # 审计：system_smtp_test 一行、state=ok、只有白名单键
    import json

    rows = _audit_rows("system_smtp_test")
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail_json"])
    assert set(detail) == {"state", "error_code", "recipients_count"}
    assert detail["state"] == "ok" and detail["recipients_count"] == 1


def test_route_test_send_failure_writes_audit_with_classified_message(
    server_client, server_admin, login, world, fake_smtp
):
    """失败也写审计（与项目级刻意不同）；页面错误是归类中文、不含异常原文。"""
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    _save_via_form(server_client)
    _FakeSMTP.exc = smtplib_error()
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp/test",
        data={"csrf_token": token, "test_recipients": "me@example.com"},
        follow_redirects=False,
    )
    assert response.status_code == 200  # 失败 → 200 原地重渲染 + 中文原因
    assert "测试邮件发送失败" in response.text
    assert "认证失败" in response.text
    assert "FAKE-EXC-DETAIL" not in response.text  # 异常原文绝不进页面
    import json

    rows = _audit_rows("system_smtp_test")
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail_json"])
    assert detail["state"] == "failed" and detail["error_code"] == "send"
    assert "FAKE-EXC-DETAIL" not in rows[0]["detail_json"]  # 也不进审计
    assert SMTP_PASSWORD not in rows[0]["detail_json"]


def smtplib_error() -> Exception:
    """认证失败异常（SMTP 535）：带一段"异常原文"标记，用于断言它不外泄。"""
    import smtplib

    return smtplib.SMTPAuthenticationError(535, b"5.7.8 FAKE-EXC-DETAIL bad credentials")


def test_route_test_recipient_validation(server_client, server_admin, login, world, fake_smtp):
    admin, password = server_admin
    _login_as(server_client, admin.username, password)
    _save_via_form(server_client)
    token = _csrf(server_client, "/settings/system-smtp")
    response = server_client.post(
        "/settings/system-smtp/test",
        data={"csrf_token": token, "test_recipients": "not-an-email"},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "测试收件人非法" in response.text
    assert _FakeSMTP.calls == []  # 校验失败根本不发起连接


# ---------- 日志脱敏（红线）：发送日志不含密码与完整收件人列表 ----------
def test_send_logs_do_not_contain_password_or_recipient_addresses(
    server_app, fake_smtp, caplog
):
    import logging

    conn = _conn()
    try:
        _save_config(conn)
        with caplog.at_level(logging.INFO, logger="iims_server.system_mailer"):
            outcome = send_system_mail(
                "s", "b", ["alice@example.com", "bob@example.com"], purpose="t", conn=conn,
            )
        assert outcome.sent is True
        text = "\n".join(record.getMessage() for record in caplog.records)
        assert SMTP_PASSWORD not in text
        assert "alice@example.com" not in text  # 只记个数或域名，不逐个记地址
        assert "bob@example.com" not in text
        assert "example.com" in text  # 域名可以出现（运维排障需要）
    finally:
        conn.close()


# ---------- valid_base_url：IIMS_BASE_URL 配置校验（D2 helper，D4 完整链接在其上） ----------


def test_valid_base_url_accepts_and_normalizes():
    """合法地址 → 去尾斜杠；显式传入优先于环境变量。"""
    assert valid_base_url("https://iims.example.com") == "https://iims.example.com"
    assert valid_base_url("https://iims.example.com/") == "https://iims.example.com"
    assert valid_base_url("http://10.0.0.5:8642/iims") == "http://10.0.0.5:8642/iims"


@pytest.mark.parametrize(
    "bad",
    [
        "",  # 缺失
        None,  # 缺失（未配置环境变量时）
        "ftp://iims.example.com",  # 协议不对
        "https://user:pw@iims.example.com",  # 带凭据
        "https://iims.example.com/?x=1",  # 带查询串
        "not a url",  # 空白
        "//iims.example.com",  # 协议相对
    ],
)
def test_valid_base_url_rejects_illegal(bad, monkeypatch):
    """缺失或非法 → 空串（D4 据此拒绝发信，绝不发点不开的相对链接）。"""
    monkeypatch.delenv("IIMS_BASE_URL", raising=False)
    assert valid_base_url(bad) == ""


def test_valid_base_url_reads_environment(monkeypatch):
    monkeypatch.setenv("IIMS_BASE_URL", "https://iims.example.com/iims/")
    assert valid_base_url() == "https://iims.example.com/iims"
