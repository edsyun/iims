# tests/test_server_password_reset.py
"""忘记密码与重置密码的匿名闭环（迁移 0049 D4：routes_email 的 /forgot-password 与
/reset-password）。

全部离线：SMTP 一律 monkeypatch（``send_system_mail`` 换成捕获参数的假实现，绝不连
真实网络/数据库，AGENTS §2.2），不起浏览器、不跑 browser 车道。

覆盖（任务 D4 验收口径）：

- 登录页有「忘记密码？」链接；
- 申请：命中发信（链接含 context_path 与令牌、正文含 15 分钟与"仅打开链接不会重置
  密码"）；未命中/停用/高权限**不发信且响应逐字节一致**（防枚举）；格式错误只附加
  无账号信息的提示；5 分钟冷却内不发第二封；第 6 次申请被限流（429）；
  base_url 未配置时不发信且响应仍统一；限流账本落库（迁移 0050）后**重启保留**
  （新解释器子进程 + 同一数据目录真实验证，申请页与重置提交失败两条线各自覆盖，
  并直接查 ``rate_limit_hit`` 有落行）、窗口外旧行被分批惰性清理、窗口内键数上限、
  DB 故障（OperationalError）fail-closed 500；
- 打开链接：GET 不消耗令牌（可重复 GET）；无效/过期/已用/被替换统一失败页；
  停用账号 GET 与 POST 都按统一失败处理；
- 提交：成功改密 + 会话与 API Token 全吊销 + MFA 因子/恢复码保留 + 旧密码不能再用
  + 新密码策略不符被拒 + 与当前密码相同被拒 + 邮箱已变更失败 + 令牌重放（串行双
  POST）只有第一个成功；
- 改密通知邮件：内容不含密码/链接；发送失败不影响重置结果；
- 审计动作（password_reset_requested / password_reset_completed）有中文标签、detail
  键集与红线（不含完整邮箱/令牌/密码）；
- 响应头 no-store / no-referrer。

时间类用例（冷却、过期）用"把令牌行的 created_at / expires_at 拨到过去"模拟时间流逝
（与 test_server_email_binding 同一手法）。令牌行没有明文列，"被替换/已用"一律按
email_snapshot + created_at 定位再复核。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, paths  # noqa: E402
from iims_server import secretstore  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import api_tokens  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import sessions as sessions_dao  # noqa: E402
from iims_server.dao import system_smtp as system_smtp_dao  # noqa: E402
from iims_server.dao import tokens as tokens_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.models import now_text  # noqa: E402
from iims_server.system_mailer import SystemMailResult  # noqa: E402
from iims_server.web import routes_email  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
NEW_PASSWORD = "BrandNew123456"
BASE_URL = "http://iims.test.example"


# ---------- 假发信与夹具 ----------


class _MailSpy:
    """捕获 send_system_mail 参数的假实现（替换 routes_email 的符号）。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        #: 非 None 时返回发送失败结果（模拟通道故障）。
        self.fail_message: str | None = None

    def __call__(self, subject, body, recipients, *, purpose, conn) -> SystemMailResult:
        self.calls.append(
            {
                "subject": subject,
                "body": body,
                "to": list(recipients),
                "purpose": purpose,
            }
        )
        if self.fail_message is not None:
            return SystemMailResult(sent=False, error_code="send", message=self.fail_message)
        return SystemMailResult(
            sent=True, error_code="sent", message="邮件已发送到 1 个收件人"
        )

    def of_purpose(self, purpose: str) -> list[dict]:
        return [call for call in self.calls if call["purpose"] == purpose]

    def tokens(self) -> list[str]:
        """从捕获正文里抠出的令牌明文（链接 /reset-password?token=...）。"""
        found = []
        for call in self.calls:
            match = re.search(r"token=([A-Za-z0-9_\-]+)", call["body"])
            if match:
                found.append(match.group(1))
        return found


@pytest.fixture
def mail_spy(monkeypatch) -> _MailSpy:
    """把 routes_email 的 ``send_system_mail`` 换成捕获器（邮件零真实发送）。"""
    spy = _MailSpy()
    monkeypatch.setattr(routes_email, "send_system_mail", spy)
    return spy


@pytest.fixture
def channel():
    """经 DAO 直接配好**已启用**的系统 SMTP（发送路径的前置）。"""
    from iims_server import secretstore

    conn = db.connect(paths.db_file())
    try:
        master = secretstore.load_master_key()
        system_smtp_dao.save(
            conn, host="smtp.example.com", port=465, user="no-reply@example.com",
            password_enc=system_smtp_dao.encrypt_password("smtp-pass", master),
            from_addr="no-reply@example.com", use_tls=True, enabled=True,
        )
    finally:
        conn.close()


@pytest.fixture
def site_base_url(monkeypatch):
    """部署级 IIMS_BASE_URL（邮件链接必须用部署地址，缺失时拒绝发信）。

    夹具名刻意不叫 ``base_url``：``pytest-base-url`` 插件（pytest-playwright 的
    依赖）注册了同名 session 级夹具，函数级同名夹具会让插件的 autouse 校验器
    ``_verify_url`` 报 ``ScopeMismatch``（审查 C，2026-12-20）。"""
    monkeypatch.setenv("IIMS_BASE_URL", BASE_URL)
    return BASE_URL


def _conn() -> sqlite3.Connection:
    return db.connect(paths.db_file())


def _new_user(username: str, *, email: str | None = None, **kwargs):
    """建用户；给了 email 就同时绑定并标记已核验（自助重置的资格前置）。"""
    conn = _conn()
    try:
        created = users_dao.create(
            conn, username=username, password_record=core_auth.make_password_record(PASSWORD),
            **kwargs,
        )
        if email:
            users_dao.set_email(conn, created.id, email)
            users_dao.mark_email_verified(conn, created.id)
        return users_dao.get(conn, created.id)
    finally:
        conn.close()


def _user_by_name(username: str):
    conn = _conn()
    try:
        return users_dao.get_by_username(conn, username)
    finally:
        conn.close()


def _user_row(user_id: str):
    conn = _conn()
    try:
        return users_dao.get(conn, user_id)
    finally:
        conn.close()


def _token_rows() -> list[sqlite3.Row]:
    conn = _conn()
    try:
        return conn.execute("SELECT * FROM user_email_token ORDER BY id").fetchall()
    finally:
        conn.close()


def _token_row_by_snapshot(email: str) -> sqlite3.Row:
    conn = _conn()
    try:
        return conn.execute(
            "SELECT * FROM user_email_token WHERE email_snapshot = ? ORDER BY id DESC",
            (email,),
        ).fetchone()
    finally:
        conn.close()


def _audit_rows(action: str) -> list[sqlite3.Row]:
    conn = _conn()
    try:
        return conn.execute(
            "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
    finally:
        conn.close()


def _warp_tokens_created_at(minutes_ago: int) -> None:
    """把现存令牌的 created_at 拨回过去（测试专用的"时间快进"，绕开重发冷却）。"""
    conn = _conn()
    try:
        past = (datetime.now().astimezone() - timedelta(minutes=minutes_ago)).isoformat()
        conn.execute("UPDATE user_email_token SET created_at = ?", (past,))
    finally:
        conn.close()


# ---------- 浏览器路径助手（登录前 CSRF 双提交：表单值 == cookie 值） ----------


def _anon_csrf(client: TestClient) -> str:
    """从任意匿名表单页取 CSRF token（双提交绑在 cookie 上，不绑具体页面）。"""
    return extract_csrf(client.get("/forgot-password").text)


def _request_reset(client: TestClient, email: str):
    """申请：GET /forgot-password 取表单 token → POST。"""
    page = client.get("/forgot-password")
    assert page.status_code == 200, page.text
    return client.post(
        "/forgot-password",
        data={"csrf_token": extract_csrf(page.text), "email": email},
        follow_redirects=False,
    )


def _open_form(client: TestClient, token: str):
    return client.get("/reset-password", params={"token": token}, follow_redirects=False)


def _submit_reset(client: TestClient, token: str, new_password: str, *, confirm: str | None = None):
    """提交新密码：GET 表单页取 CSRF → POST（表单页存在 = 令牌当前可用）。"""
    page = _open_form(client, token)
    assert page.status_code == 200, page.text
    assert 'name="csrf_token"' in page.text, "表单页必须带 CSRF 隐藏域"
    return client.post(
        "/reset-password",
        data={
            "csrf_token": extract_csrf(page.text),
            "token": token,
            "new_password": new_password,
            "confirm_password": confirm if confirm is not None else new_password,
        },
        follow_redirects=False,
    )


def _post_reset_raw(client: TestClient, token: str, new_password: str, *, confirm: str | None = None):
    """不走表单页直接 POST（CSRF 取自申请页）：GET 已是失败页时的提交路径。"""
    return client.post(
        "/reset-password",
        data={
            "csrf_token": _anon_csrf(client),
            "token": token,
            "new_password": new_password,
            "confirm_password": confirm if confirm is not None else new_password,
        },
        follow_redirects=False,
    )


# ---------- 登录页入口 ----------


def test_login_page_links_to_forgot_password(server_client):
    """登录页底部有「忘记密码？」链接，指向 /forgot-password；原提示保留。"""
    page = server_client.get("/login")
    assert page.status_code == 200
    assert "忘记密码" in page.text
    assert "/forgot-password" in page.text
    assert "遇到问题请联系系统管理员" in page.text


# ---------- 申请：命中发信 ----------


def test_request_sends_mail_with_context_path_and_ttl(server_app, site_base_url, channel, mail_spy):
    """命中资格：发信收件人 = 规范化地址，链接含部署地址与 context_path，正文含 15 分钟。"""
    _new_user("alice", email="  Alice@Example.COM ")
    app, master_key = server_app
    from iims_server.web.app import create_app

    # 同一数据目录再造一个带部署前缀的应用：链接必须恰好带一次 /iims
    prefixed = create_app(master_key=master_key, cookie_secure=False, context_path="/iims")
    with TestClient(prefixed) as client:
        page = client.get("/iims/forgot-password")
        assert page.status_code == 200, page.text
        response = client.post(
            "/iims/forgot-password",
            data={"csrf_token": extract_csrf(page.text), "email": "alice@example.com"},
            follow_redirects=False,
        )
        assert response.status_code == 200, response.text
        assert "如果该邮箱符合重置条件，你将收到一封邮件" in response.text

    assert len(mail_spy.calls) == 1
    call = mail_spy.calls[0]
    assert call["to"] == ["alice@example.com"]  # 规范化（去空白 + 小写）后才进收件人
    assert call["purpose"] == "password_reset"
    assert f"{BASE_URL}/iims/reset-password?token=" in call["body"]
    assert call["body"].count("/iims/reset-password") == 1, "context_path 恰好出现一次"
    assert "15 分钟" in call["body"]
    assert "仅打开链接不会重置密码" in call["body"]
    assert "如果这不是你本人的操作" in call["body"]
    # 令牌明文只出现在邮件正文里，库里只存哈希
    plaintext = mail_spy.tokens()[0]
    rows = _token_rows()
    assert len(rows) == 1
    assert re.fullmatch(r"[0-9a-f]{64}", rows[0]["token_hash"])
    assert plaintext not in str(dict(rows[0]))
    assert rows[0]["purpose"] == "password_reset"
    assert rows[0]["email_snapshot"] == "alice@example.com"
    # 审计：资格命中才写，detail 不含完整邮箱与令牌
    rows = _audit_rows("password_reset_requested")
    assert len(rows) == 1
    detail = rows[0]["detail_json"]
    assert '"sent": true' in detail and '"domain": "example.com"' in detail
    assert "alice@example.com" not in detail, "完整邮箱绝不进审计（PII 硬边界）"
    assert plaintext not in detail, "令牌明文绝不进审计（凭据硬边界）"


def test_request_uniform_response_for_hit_and_miss(server_client, site_base_url, channel, mail_spy):
    """命中与未命中：状态码相同、响应**逐字节一致**（防枚举承重墙）。"""
    _new_user("alice", email="alice@example.com")
    hit = _request_reset(server_client, "alice@example.com")
    miss = _request_reset(server_client, "nobody@example.com")
    assert hit.status_code == miss.status_code == 200
    assert hit.text == miss.text, "命中与否的响应必须逐字节一致"
    assert "账号不存在" not in hit.text and "未核验" not in hit.text
    assert len(mail_spy.of_purpose("password_reset")) == 1, "未命中不发信"


def test_request_format_error_note_without_account_info(
    server_client, site_base_url, channel, mail_spy
):
    """格式错误：统一文案 + 无账号信息的格式提示，不发信、不建令牌。"""
    _new_user("alice", email="alice@example.com")
    response = _request_reset(server_client, "not-an-email")
    assert response.status_code == 200
    assert "如果该邮箱符合重置条件，你将收到一封邮件" in response.text
    assert "邮箱格式不正确" in response.text
    assert "账号不存在" not in response.text and "未核验" not in response.text
    assert mail_spy.calls == []
    assert _token_rows() == []


def test_request_resend_cooldown_blocks_second_mail(
    server_client, site_base_url, channel, mail_spy
):
    """5 分钟冷却内不重复发信；响应仍是统一文案（提示"太频繁"会泄露资格）。"""
    _new_user("alice", email="alice@example.com")
    first = _request_reset(server_client, "alice@example.com")
    assert len(mail_spy.calls) == 1
    old_row_id = _token_rows()[0]["id"]

    second = _request_reset(server_client, "alice@example.com")
    assert second.status_code == 200
    assert second.text == first.text, "冷却挡住时响应与统一文案逐字节一致"
    assert len(mail_spy.calls) == 1, "冷却期内不得再发信"
    assert len(_token_rows()) == 1, "冷却期内不得创建新令牌"

    # 冷却结束（时间快进）→ 重发成功，旧令牌被 create 的"替换旧链接"语义作废
    _warp_tokens_created_at(minutes_ago=6)
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    assert len(mail_spy.calls) == 2
    rows = _token_rows()
    assert len(rows) == 2
    replaced = next(row for row in rows if row["id"] == old_row_id)
    assert replaced["consumed_at"], "重发必须把旧令牌置 consumed_at（旧链接即失效）"


def test_request_rate_limit_sixth_request_rejected(server_client, site_base_url, channel, mail_spy):
    """限流：同 IP + 同邮箱 15 分钟内最多 5 次，第 6 次 429（与邮箱是否命中资格无关）。"""
    _new_user("alice", email="alice@example.com")
    for _ in range(5):
        response = _request_reset(server_client, "alice@example.com")
        assert response.status_code == 200, response.text
    sixth = _request_reset(server_client, "alice@example.com")
    assert sixth.status_code == 429
    assert "请求太频繁" in sixth.text
    # 换一个邮箱也仍被限（IP 维度已满）：限流不泄露"哪个邮箱有资格"
    other = _request_reset(server_client, "other@example.com")
    assert other.status_code == 429
    assert len(mail_spy.calls) == 1, "限流期间不发信"


def test_request_without_base_url_still_uniform_and_sends_nothing(
    server_client, site_base_url, channel, mail_spy, monkeypatch
):
    """base_url 未配置：不发信，响应与正常命中逐字节一致；审计如实记 sent=false。"""
    _new_user("alice", email="alice@example.com")
    reference = _request_reset(server_client, "alice@example.com")  # 正常命中（有 base_url）
    assert len(mail_spy.calls) == 1

    monkeypatch.delenv("IIMS_BASE_URL", raising=False)
    _warp_tokens_created_at(minutes_ago=6)  # 绕开冷却，让 base_url 分支真的走到
    no_base = _request_reset(server_client, "alice@example.com")
    assert no_base.status_code == 200
    assert no_base.text == reference.text, "base_url 缺失时响应仍统一"
    assert len(mail_spy.calls) == 1, "base_url 缺失不发信"
    rows = _audit_rows("password_reset_requested")
    assert rows and '"sent": false' in rows[-1]["detail_json"]


# ---------- 打开链接：GET 不消费 / 统一失败 ----------


def test_open_link_get_does_not_consume_token(server_client, site_base_url, channel, mail_spy):
    """GET 只展示表单，不消耗令牌：可重复 GET，之后 POST 仍能成功。"""
    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]

    first = _open_form(server_client, token)
    second = _open_form(server_client, token)
    assert first.status_code == second.status_code == 200
    assert "新密码" in first.text and "重置密码" in first.text
    assert _token_rows()[0]["consumed_at"] is None, "GET 绝不消耗令牌"
    # 重复 GET 之后 POST 仍成功
    done = _submit_reset(server_client, token, NEW_PASSWORD)
    assert done.status_code == 200 and "密码已重置" in done.text


def test_open_link_uniform_failure_for_invalid_expired_used_replaced(
    server_app, site_base_url, channel, mail_spy
):
    """无效 / 过期 / 已用 / 被替换 → 同一张失败页（不区分原因细节，防枚举）。"""
    cases: dict[str, tuple[TestClient, str]] = {}

    def _prepare(username: str, email: str) -> tuple[TestClient, str]:
        _new_user(username, email=email)
        client = TestClient(server_app[0])
        assert _request_reset(client, email).status_code == 200
        return client, mail_spy.tokens()[-1]

    # 篡改：明文加一位 → 哈希对不上
    client1, plain = _prepare("r-tampered", "t1@example.com")
    cases["tampered"] = (client1, plain + "x")
    # 过期：把行上的 expires_at 拨到过去（令牌本身没被碰过）
    client2, plain = _prepare("r-expired", "t2@example.com")
    conn = _conn()
    try:
        conn.execute(
            "UPDATE user_email_token SET expires_at = '2020-01-01T00:00:00+00:00' "
            "WHERE email_snapshot = 't2@example.com'",
        )
    finally:
        conn.close()
    cases["expired"] = (client2, plain)
    # 已用：提交成功一次后重开链接
    client3, plain = _prepare("r-used", "t3@example.com")
    assert _submit_reset(client3, plain, NEW_PASSWORD).status_code == 200
    cases["used"] = (client3, plain)
    # 被替换：冷却过后再申请，旧链接被 create 的替换语义作废
    client4, plain = _prepare("r-replaced", "t4@example.com")
    _warp_tokens_created_at(minutes_ago=6)
    assert _request_reset(client4, "t4@example.com").status_code == 200
    cases["replaced"] = (client4, plain)

    texts = []
    for label, (client, token) in cases.items():
        response = _open_form(client, token)
        assert response.status_code == 200, label
        assert "链接无效或已过期" in response.text, label
        assert "重新申请" in response.text, label
        assert "新密码" not in response.text, label
        texts.append(response.text)
    # 四个原因的失败页逐字节一致（同一模板、同一文案 → 无法区分原因细节）
    assert len(set(texts)) == 1


def test_disabled_account_uniform_failure_on_get_and_post(
    server_client, site_base_url, channel, mail_spy
):
    """停用账号：GET 与 POST 都按统一失败处理（不暴露账号状态），密码不变。"""
    user = _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]

    conn = _conn()
    try:
        users_dao.set_enabled(conn, user.id, False)
    finally:
        conn.close()

    page = _open_form(server_client, token)
    assert page.status_code == 200
    assert "链接无效或已过期" in page.text, "停用账号的 GET 与无效令牌同一失败页"
    response = _post_reset_raw(server_client, token, NEW_PASSWORD)
    assert response.status_code == 200
    assert "链接无效或已过期" in response.text
    assert "密码已重置" not in response.text
    fresh = _user_row(user.id)
    assert core_auth.verify_password_record(PASSWORD, fresh.password), "密码未被修改"


# ---------- 提交：成功与各种拒绝 ----------


def test_submit_success_revokes_sessions_and_api_tokens_keeps_mfa(
    server_client, site_base_url, channel, mail_spy
):
    """成功改密：会话与 API Token 全吊销；MFA 因子/恢复码与邮箱核验状态保留；
    旧密码不能再用。"""
    user = _new_user("alice", email="alice@example.com")
    conn = _conn()
    try:
        sessions_dao.create(conn, user_id=user.id, ttl_hours=1, ip="1.2.3.4", user_agent="pytest")
        issued = api_tokens.issue(conn, user.id, "CI")
        # MFA 因子与恢复码：离线直插（不跑真绑定流程），只验证"重置不动它们"
        conn.execute(
            "INSERT INTO user_mfa_factor(user_id, state, secret_enc, pending_secret_enc, "
            "created_at) VALUES (?, 'active', 'enc-secret', '', ?)",
            (user.id, now_text()),
        )
        conn.execute(
            "INSERT INTO mfa_recovery_code(user_id, code_hash, created_at) "
            "VALUES (?, 'hash-x', ?)",
            (user.id, now_text()),
        )
    finally:
        conn.close()
    verified_at = user.email_verified_at

    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]
    response = _submit_reset(server_client, token, NEW_PASSWORD)
    assert response.status_code == 200
    assert "密码已重置，请使用新密码登录" in response.text
    assert "两步验证" in response.text
    assert "/login" in response.text

    fresh = _user_row(user.id)
    assert not core_auth.verify_password_record(PASSWORD, fresh.password), "旧密码不能再用"
    assert core_auth.verify_password_record(NEW_PASSWORD, fresh.password)
    assert fresh.failed_attempts == 0 and fresh.locked_until is None
    assert fresh.must_change_password is False
    assert fresh.email_verified_at == verified_at, "邮箱核验状态保持"

    conn = _conn()
    try:
        assert conn.execute(
            "SELECT COUNT(*) AS c FROM session WHERE user_id = ? AND revoked = 0", (user.id,)
        ).fetchone()["c"] == 0, "全部会话被吊销"
        token_row = conn.execute(
            "SELECT revoked_at FROM api_token WHERE id = ?", (issued["id"],)
        ).fetchone()
        assert token_row["revoked_at"], "API Token 被吊销"
        factor = conn.execute(
            "SELECT state, secret_enc FROM user_mfa_factor WHERE user_id = ?", (user.id,)
        ).fetchone()
        assert factor["state"] == "active" and factor["secret_enc"] == "enc-secret", (
            "MFA 因子保留（自助重置不动第二因子）"
        )
        assert conn.execute(
            "SELECT used_at FROM mfa_recovery_code WHERE user_id = ?", (user.id,)
        ).fetchone()["used_at"] is None, "恢复码保留"
    finally:
        conn.close()
    # 成功写审计，detail 不含令牌/密码
    rows = _audit_rows("password_reset_completed")
    assert len(rows) == 1
    detail = rows[0]["detail_json"]
    assert NEW_PASSWORD not in detail and token not in detail
    assert rows[0]["object_id"] == user.id and rows[0]["project_id"] == ""


def test_submit_rejects_reuse_policy_and_mismatch_without_consuming(
    server_client, site_base_url, channel, mail_spy
):
    """两次不一致 / 与当前密码相同 / 策略不符：都回表单提示，**不消耗令牌**。"""
    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]

    mismatch = _submit_reset(server_client, token, NEW_PASSWORD, confirm="Other999999")
    assert "两次输入的新密码不一致" in mismatch.text
    same = _submit_reset(server_client, token, PASSWORD)
    assert "新密码不能与当前密码相同" in same.text
    weak = _submit_reset(server_client, token, "short1a")
    assert "密码至少" in weak.text
    no_digit = _submit_reset(server_client, token, "onlyletters")
    assert "字母与数字" in no_digit.text

    assert _token_row_by_snapshot("alice@example.com")["consumed_at"] is None, (
        "表单校验失败绝不消耗令牌"
    )
    # 令牌还在：同一链接直接提交合法新密码仍然成功
    done = _submit_reset(server_client, token, NEW_PASSWORD)
    assert done.status_code == 200 and "密码已重置" in done.text


def test_submit_fails_after_email_changed(server_client, site_base_url, channel, mail_spy):
    """邮箱已变更（快照对不上当前地址）：GET 与 POST 都统一失败，密码不变。"""
    user = _new_user("alice", email="old@example.com")
    assert _request_reset(server_client, "old@example.com").status_code == 200
    token = mail_spy.tokens()[0]

    conn = _conn()
    try:
        users_dao.set_email(conn, user.id, "new@example.com")  # 换绑（同时清核验时刻）
    finally:
        conn.close()

    page = _open_form(server_client, token)
    assert "链接无效或已过期" in page.text, "换绑后的链接 GET 即统一失败"
    response = _post_reset_raw(server_client, token, NEW_PASSWORD)
    assert "链接无效或已过期" in response.text
    fresh = _user_row(user.id)
    assert core_auth.verify_password_record(PASSWORD, fresh.password), "密码未被修改"


def test_submit_token_replay_fails_serial_double_post(
    server_client, site_base_url, channel, mail_spy
):
    """并发/重放（串行双 POST 近似）：同一个令牌只有第一次提交成功。"""
    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]

    first = _submit_reset(server_client, token, NEW_PASSWORD)
    assert first.status_code == 200 and "密码已重置" in first.text
    # 第二次 POST：令牌已被消费，GET 已是失败页 → 直接 POST（CSRF 取自申请页）
    second = _post_reset_raw(server_client, token, "Another999999")
    assert second.status_code == 200
    assert "链接无效或已过期" in second.text and "密码已重置" not in second.text
    fresh = _user_by_name("alice")
    assert core_auth.verify_password_record(NEW_PASSWORD, fresh.password), (
        "第二次提交不得再次改密"
    )


# ---------- 改密通知邮件 ----------


def test_notification_mail_has_no_password_or_link(server_client, site_base_url, channel, mail_spy):
    """改密通知：发到已核验地址，正文不含密码、不含链接、不含令牌。"""
    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]
    assert _submit_reset(server_client, token, NEW_PASSWORD).status_code == 200

    notices = mail_spy.of_purpose("password_changed")
    assert len(notices) == 1
    notice = notices[0]
    assert notice["to"] == ["alice@example.com"]
    assert "alice" in notice["body"]  # 用户名，便于本人辨认
    assert NEW_PASSWORD not in notice["body"], "通知正文绝不含新密码"
    assert PASSWORD not in notice["body"]
    assert "http" not in notice["body"], "通知正文不含链接"
    assert token not in notice["body"], "通知正文不含令牌"


def test_notification_failure_does_not_break_reset(server_client, site_base_url, channel, mail_spy):
    """通知发送失败：只影响通知本身，重置结果照常成功。"""
    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]
    mail_spy.fail_message = "SMTP 不可达"

    response = _submit_reset(server_client, token, NEW_PASSWORD)
    assert response.status_code == 200
    assert "密码已重置" in response.text, "通知失败不影响重置结果"
    fresh = _user_by_name("alice")
    assert core_auth.verify_password_record(NEW_PASSWORD, fresh.password)


# ---------- 响应头 / 高权限 / 审计登记 ----------


def test_response_headers_no_store_no_referrer(server_client, site_base_url, channel, mail_spy):
    """带令牌的匿名页面必须 no-store + no-referrer（URL/页面里有令牌明文）。"""
    _new_user("alice", email="alice@example.com")
    forgot_get = server_client.get("/forgot-password")
    assert forgot_get.headers["Cache-Control"] == "no-store"
    assert forgot_get.headers["Referrer-Policy"] == "no-referrer"
    forgot_post = _request_reset(server_client, "alice@example.com")
    assert forgot_post.headers["Cache-Control"] == "no-store"
    assert forgot_post.headers["Referrer-Policy"] == "no-referrer"

    token = mail_spy.tokens()[0]
    form = _open_form(server_client, token)
    assert form.headers["Cache-Control"] == "no-store"
    assert form.headers["Referrer-Policy"] == "no-referrer"
    failure = _open_form(server_client, "forged-token")
    assert failure.headers["Cache-Control"] == "no-store"
    assert failure.headers["Referrer-Policy"] == "no-referrer"


def test_high_privilege_accounts_get_no_mail_and_uniform_response(
    server_client, site_base_url, channel, mail_spy
):
    """超管与持有全局职责的账号：申请不发信，响应与普通命中逐字节一致。"""
    _new_user("alice", email="alice@example.com")
    reference = _request_reset(server_client, "alice@example.com")
    assert len(mail_spy.calls) == 1, "普通命中应发信"

    _new_user("root2", email="root2@example.com", is_superadmin=True)
    _new_user("duty", email="duty@example.com")
    conn = _conn()
    try:
        conn.execute(
            "INSERT INTO user_global_role(user_id, role_code, granted_by, granted_at, "
            "updated_at) VALUES (?, 'system_admin', '', ?, ?)",
            (_user_by_name("duty").id, now_text(), now_text()),
        )
    finally:
        conn.close()

    super_response = _request_reset(server_client, "root2@example.com")
    duty_response = _request_reset(server_client, "duty@example.com")
    assert super_response.status_code == duty_response.status_code == 200
    assert super_response.text == reference.text, "高权限账号响应与普通命中逐字节一致"
    assert duty_response.text == reference.text
    assert len(mail_spy.calls) == 1, "高权限账号不发信"


def test_audit_actions_have_labels_and_safe_detail(server_client, site_base_url, channel, mail_spy):
    """两个新审计动作已登记中文标签；detail 键集与红线（无邮箱/令牌/密码）。"""
    assert audit_dao.action_label("password_reset_requested") == "申请自助重置密码"
    assert audit_dao.action_label("password_reset_completed") == "自助重置密码完成"

    _new_user("alice", email="alice@example.com")
    assert _request_reset(server_client, "alice@example.com").status_code == 200
    token = mail_spy.tokens()[0]
    assert _submit_reset(server_client, token, NEW_PASSWORD).status_code == 200

    requested = _audit_rows("password_reset_requested")
    assert len(requested) == 1
    detail = json.loads(requested[0]["detail_json"])
    assert set(detail) == {"user_id", "domain", "sent"}
    assert "alice@example.com" not in requested[0]["detail_json"] and token not in requested[0]["detail_json"]
    assert requested[0]["user_id"] == "", "匿名申请的操作者列为空（ip 是唯一归属）"
    assert requested[0]["ip"], "匿名申请必须带 ip 归属信息"
    completed = _audit_rows("password_reset_completed")
    assert len(completed) == 1
    assert set(json.loads(completed[0]["detail_json"])) == {"user_id"}
    assert NEW_PASSWORD not in completed[0]["detail_json"]
    assert token not in completed[0]["detail_json"]


# ---------- 审查轮回归（2026-12-20）：失败限流 / 改密即失效 / 拒绝审计 / 账本上限 ----------


def _login_session(client: TestClient, username: str, password: str) -> None:
    """登录一个**会话**客户端（/me 与管理端用例的前置；匿名用例不需要）。"""
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _make_verify_token(user_id: str, email: str) -> str:
    """经 DAO 直接签发一枚 ``verify_email`` 令牌（E 用例的"另一种在途凭据"）。"""
    import secrets as pysecrets

    plaintext = pysecrets.token_urlsafe(32)
    conn = _conn()
    try:
        tokens_dao.create(
            conn,
            user_id=user_id,
            email_snapshot=email,
            purpose=tokens_dao.PURPOSE_VERIFY_EMAIL,
            token_hash=tokens_dao.token_digest(plaintext, secretstore.load_master_key()),
            ttl_minutes=15,
        )
    finally:
        conn.close()
    return plaintext


def test_invalid_token_submissions_are_rate_limited(
    server_client, site_base_url, channel, mail_spy
):
    """审查 D 回归：无效令牌的提交失败也要计入限流，满格后**真令牌的合法提交同样被拦**。

    没有这一层，"仅提交才消费"的 GET 宽容就成了对同一令牌无成本暴力尝试的通道。
    被拦响应与统一失败页同文案（429）——"被限流"不得变成令牌有效性的 oracle。"""
    _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    real_token = mail_spy.tokens()[-1]

    for _ in range(5):
        response = _post_reset_raw(server_client, "garbage-token", NEW_PASSWORD)
        assert response.status_code == 200
        assert "链接无效或已过期" in response.text

    blocked = _submit_reset(server_client, real_token, NEW_PASSWORD)
    assert blocked.status_code == 429, blocked.text
    assert "链接无效或已过期" in blocked.text
    # 令牌未被消费、密码未被改动
    row = _token_row_by_snapshot("alice@example.com")
    assert row["consumed_at"] is None
    assert core_auth.verify_password_record(PASSWORD, _user_by_name("alice").password)


def test_policy_failure_submissions_are_rate_limited(
    server_client, site_base_url, channel, mail_spy
):
    """审查 D 回归：密码策略不符的提交失败同样记账，5 次后真合法提交被拦。"""
    _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    token = mail_spy.tokens()[-1]

    for _ in range(5):
        response = _submit_reset(server_client, token, "short")
        assert response.status_code == 200
        assert "至少" in response.text, "策略错误回表单页（不消耗令牌）"

    blocked = _submit_reset(server_client, token, NEW_PASSWORD)
    assert blocked.status_code == 429
    assert _token_row_by_snapshot("alice@example.com")["consumed_at"] is None
    # 表单校验类失败**不写**拒绝审计（提交者已持有效令牌，是填写问题非安全事件）
    assert _audit_rows("password_reset_failed") == []


def test_failed_consumption_is_audited_with_fixed_reason(
    server_client, site_base_url, channel, mail_spy
):
    """审查 I 回归：令牌消费失败写拒绝审计（与 login_failed 同粒度），detail 固定键。

    reason 是固定枚举串；令牌明文/哈希与邮箱地址绝不进审计。"""
    _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    token = mail_spy.tokens()[-1]

    # 无效令牌提交 → password_reset_failed / token_invalid
    _post_reset_raw(server_client, "garbage-token", NEW_PASSWORD)
    rows = _audit_rows("password_reset_failed")
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail_json"])
    assert set(detail) == {"reason"} and detail["reason"] == "token_invalid"
    assert "garbage" not in rows[0]["detail_json"]

    # 串行重放（消费后再次提交）→ 统一失败页 + token_invalid 审计
    assert _submit_reset(server_client, token, NEW_PASSWORD).status_code == 200
    replay = _post_reset_raw(server_client, token, NEW_PASSWORD)
    assert "链接无效或已过期" in replay.text
    rows = _audit_rows("password_reset_failed")
    assert len(rows) == 2
    assert json.loads(rows[1]["detail_json"])["reason"] == "token_invalid"
    # 令牌明文/哈希与邮箱绝不进审计行
    assert token not in rows[1]["detail_json"]
    assert "alice@example.com" not in rows[1]["detail_json"]


def test_eligibility_miss_is_audited_without_pii(
    server_client, site_base_url, channel, mail_spy
):
    """第二轮复核 L4 回归：忘记密码**资格未命中**写拒绝审计，且响应仍是统一文案。

    与 login_failed 同一粒度（匿名凭据尝试被拒必须留痕）：reason 固定枚举
    ``no_eligible_target``，刻意**不区分**未命中原因（不存在/停用/未核验/高权限
    在审计页也不可区分）；无资格目标可归属 → user_id/object_id 留空，ip 列是
    唯一归属。完整邮箱是 PII，任何一列都不许出现。"""
    _new_user("alice", email="alice@example.com")
    hit = _request_reset(server_client, "alice@example.com")
    miss = _request_reset(server_client, "nobody@example.com")
    assert miss.status_code == hit.status_code == 200
    assert miss.text == hit.text, "拒绝审计不得改变统一文案（防枚举承重墙）"

    rows = _audit_rows("password_reset_refused")
    assert len(rows) == 1, f"资格未命中恰好落一行拒绝审计：{rows}"
    row = rows[0]
    detail = json.loads(row["detail_json"])
    assert set(detail) == {"reason", "domain"}
    assert detail["reason"] == "no_eligible_target"
    assert detail["domain"] == "example.com", "只记域名（拍板允许的排障最低限度）"
    assert row["user_id"] == "" and row["object_id"] == "", "无资格目标可归属"
    assert row["project_id"] == "", "匿名动作不属于任何项目"
    assert row["ip"], "ip 列是匿名尝试的唯一归属信息"
    # PII 红线：被探测的完整地址不出现在审计行的任何一列
    for column, value in dict(row).items():
        assert "nobody@example.com" not in str(value), f"{column} 出现完整邮箱：{value}"
    # 命中的申请只写 requested，不写 refused（两个动作不重叠）
    assert audit_dao.action_label("password_reset_refused") == "自助重置申请未命中资格"


def test_eligibility_hit_and_format_error_write_no_refused_row(
    server_client, site_base_url, channel, mail_spy
):
    """第二轮复核 L4 回归：只有资格未命中写 refused——命中与格式非法都不写。

    格式非法属表单校验类（§7 既有口径：填写问题非安全事件）；命中属于正常申请
    （requested 已覆盖）。"""
    _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    assert _audit_rows("password_reset_refused") == []
    _request_reset(server_client, "not-an-email")
    assert _audit_rows("password_reset_refused") == []
    assert _audit_rows("password_reset_requested"), "命中路径照常写 requested"


def test_me_password_change_voids_pending_tokens(
    server_client, site_base_url, channel, mail_spy
):
    """审查 E 回归（/me 改密）：改密成功使在途的 password_reset 与 verify_email
    令牌全部失效——旧链接统一失败页。"""
    alice = _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    reset_token = mail_spy.tokens()[-1]
    verify_token = _make_verify_token(alice.id, "alice@example.com")

    _login_session(server_client, alice.username, PASSWORD)
    page = server_client.get("/me")
    changed = server_client.post(
        "/me",
        data={
            "csrf_token": extract_csrf(page.text),
            "current_password": PASSWORD,
            "new_password": "ChangedPass123",
            "confirm_password": "ChangedPass123",
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303, changed.text

    # 旧重置链接：GET 与 POST 都是统一失败页
    assert "链接无效或已过期" in _open_form(server_client, reset_token).text
    assert "链接无效或已过期" in _post_reset_raw(server_client, reset_token, NEW_PASSWORD).text
    # 在途核验链接同样失效
    verify_page = server_client.get("/email/verify", params={"token": verify_token})
    verify_post = server_client.post(
        "/email/verify",
        data={"csrf_token": extract_csrf(verify_page.text), "token": verify_token},
        follow_redirects=False,
    )
    assert "链接无效或已失效" in verify_post.text
    # 库里全部已消费
    assert all(row["consumed_at"] is not None for row in _token_rows())


def test_admin_reset_voids_pending_tokens(
    server_client, server_admin, site_base_url, channel, mail_spy
):
    """审查 E 回归（管理员重置）：代设密码同样作废该用户在途令牌。"""
    admin, admin_password = server_admin
    alice = _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    reset_token = mail_spy.tokens()[-1]

    _login_session(server_client, admin.username, admin_password)
    page = server_client.get("/admin/users")
    response = server_client.post(
        f"/admin/users/{alice.id}/reset-password",
        data={
            "csrf_token": extract_csrf(page.text),
            "password": "AdminSet123456",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text

    assert "链接无效或已过期" in _open_form(server_client, reset_token).text
    assert _token_row_by_snapshot("alice@example.com")["consumed_at"] is not None


def test_successful_email_reset_voids_other_purpose_tokens(
    server_client, site_base_url, channel, mail_spy
):
    """审查 E 回归（邮件自助重置）：单事务内改密即作废同用户其余在途令牌。"""
    alice = _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    reset_token = mail_spy.tokens()[-1]
    verify_token = _make_verify_token(alice.id, "alice@example.com")

    assert _submit_reset(server_client, reset_token, NEW_PASSWORD).status_code == 200

    verify_page = server_client.get("/email/verify", params={"token": verify_token})
    verify_post = server_client.post(
        "/email/verify",
        data={"csrf_token": extract_csrf(verify_page.text), "token": verify_token},
        follow_redirects=False,
    )
    assert "链接无效或已失效" in verify_post.text
    assert all(row["consumed_at"] is not None for row in _token_rows())


def test_rate_ledger_rows_outside_window_are_pruned(server_client, site_base_url, channel, mail_spy):
    """审查 H 回归（迁移 0050 后口径）：账本行只活在窗口内——窗口外的旧行在下一次
    闸前检查被分批惰性清理（审查修复 P2-①：清理分批 + 窗口内键数上限恢复，见下）。

    行数封顶：被拒请求不记账，放行又被 IP 维度封顶，行数 ≤ 窗口 × 被放行请求数。"""
    from iims_server.dao import rate_limit as rate_limit_dao

    stale = time.time() - (routes_email._RESET_RATE_WINDOW_SECONDS + 60)
    conn = _conn()
    try:
        rate_limit_dao.record_hits(
            conn, [("ip", "10.9.9.9"), ("email", "stale@example.com")], now=stale
        )
        assert conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"] == 2
    finally:
        conn.close()

    # 一次真实申请触发闸前检查：旧行被清理，计数从 0 重新开始（申请照常放行）
    _new_user("fresh", email="fresh@example.com")
    assert _request_reset(server_client, "fresh@example.com").status_code == 200
    conn = _conn()
    try:
        assert conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"] == 2, (
            "窗口外旧行被惰性清理，只剩本次申请的两个维度"
        )
    finally:
        conn.close()


def test_rate_ledger_keys_are_capped(server_app, monkeypatch):
    """审查修复 P2-①：恢复 ``_MAX_RATE_KEYS`` 语义（原 ``test_rate_ledger_is_capped``
    的落库版）——超限时按「键首次出现顺序」淘汰最旧整个键，被淘汰键重新从 0 计数。
    实际常量 4096；用例把上限压小到 3 以便可读地验证淘汰顺序。"""
    monkeypatch.setattr(routes_email, "_MAX_RATE_KEYS", 3)
    conn = _conn()
    try:
        for i in range(5):
            routes_email._rate_touch(conn, ("ip", f"10.0.0.{i}"))
        rows = conn.execute(
            "SELECT DISTINCT kind, key FROM rate_limit_hit ORDER BY key"
        ).fetchall()
        assert [row["key"] for row in rows] == ["10.0.0.2", "10.0.0.3", "10.0.0.4"]
    finally:
        conn.close()


def test_max_rate_keys_constant_restored():
    """审查修复 P2-①：窗口内键数上限常量恢复为 4096（与原进程内实现一致）。"""
    assert routes_email._MAX_RATE_KEYS == 4096


def test_rate_trim_only_runs_when_new_key_added(server_app, monkeypatch):
    """审查修复 P3-3：仅在记账引入新键时调 ``trim_to_max_keys``；已有键追加跳过，
    免掉每次放行请求的封顶写事务。"""
    from iims_server.dao import rate_limit as rate_limit_dao

    calls: list[int] = []
    real_trim = rate_limit_dao.trim_to_max_keys

    def counting_trim(conn, *, max_keys, kinds):
        calls.append(max_keys)
        return real_trim(conn, max_keys=max_keys, kinds=kinds)

    monkeypatch.setattr(rate_limit_dao, "trim_to_max_keys", counting_trim)
    conn = _conn()
    try:
        # 首次申请：两个键都是新键 → 记账后 trim 一次
        assert (
            routes_email._rate_limited(
                conn, ("ip", "10.1.1.1"), ("email", "new@example.com")
            )
            is False
        )
        assert len(calls) == 1
        # 同键再来：追加已有键，不调 trim
        assert (
            routes_email._rate_limited(
                conn, ("ip", "10.1.1.1"), ("email", "new@example.com")
            )
            is False
        )
        assert len(calls) == 1
        # 重置提交失败记账：已有键跳过、新键才 trim
        routes_email._rate_touch(conn, ("reset_ip", "10.1.1.1"))
        assert len(calls) == 2
        routes_email._rate_touch(conn, ("reset_ip", "10.1.1.1"))
        assert len(calls) == 2
    finally:
        conn.close()


# ---------- 真实重启保留（审查修复 P1-2）：新解释器子进程 + 直接查表 ----------

_REPO_ROOT = Path(__file__).resolve().parents[1]

#: 在**新解释器子进程**里跑：确认进程内没有任何限流账本残留（`_rate_hits` 已删），
#: 直接查 `rate_limit_hit` 表确实有落行，再用 `create_app` + TestClient 走一次真实
#: 请求确认窗口内计数跨进程保留（429）。两种模式：forgot（申请页）/ reset（重置
#: 提交失败）。发信换成假实现，绝不连真实 SMTP。
_RESTART_PROBE_SCRIPT = r'''
import json
import os

from fastapi.testclient import TestClient

from iims_server import db, paths
from iims_server.system_mailer import SystemMailResult
from iims_server.web import routes_email
from iims_server.web.app import create_app

assert not hasattr(routes_email, "_rate_hits"), "进程内限流账本必须已删除（全部落库）"
master = bytes.fromhex(os.environ["IIMS_TEST_MASTER_KEY"])
conn = db.connect(paths.db_file())
try:
    rows = {
        row["kind"]: int(row["c"])
        for row in conn.execute(
            "SELECT kind, COUNT(*) AS c FROM rate_limit_hit GROUP BY kind"
        )
    }
    total = int(
        conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"]
    )
finally:
    conn.close()

calls = []


def _fake_send(subject, body, recipients, *, purpose, conn):
    calls.append(purpose)
    return SystemMailResult(sent=True, error_code="sent", message="ok")


routes_email.send_system_mail = _fake_send
app = create_app(master_key=master, cookie_secure=False)
marker = 'name="csrf_token" value="'
mode = os.environ["IIMS_TEST_RESTART_MODE"]
with TestClient(app, raise_server_exceptions=False) as client:
    if mode == "forgot":
        html = client.get("/forgot-password").text
        start = html.index(marker) + len(marker)
        csrf = html[start : html.index('"', start)]
        response = client.post(
            "/forgot-password",
            data={"csrf_token": csrf, "email": os.environ["IIMS_TEST_EMAIL"]},
            follow_redirects=False,
        )
    else:
        token = os.environ["IIMS_TEST_TOKEN"]
        html = client.get(
            "/reset-password", params={"token": token}, follow_redirects=False
        ).text
        start = html.index(marker) + len(marker)
        csrf = html[start : html.index('"', start)]
        password = os.environ["IIMS_TEST_NEW_PASSWORD"]
        response = client.post(
            "/reset-password",
            data={
                "csrf_token": csrf,
                "token": token,
                "new_password": password,
                "confirm_password": password,
            },
            follow_redirects=False,
        )
print(
    "PROBE_JSON="
    + json.dumps(
        {
            "status": response.status_code,
            "rows": rows,
            "total_rows": total,
            "in_process_ledger": hasattr(routes_email, "_rate_hits"),
            "mail_calls": calls,
            "has_throttle_text": "请求太频繁" in response.text,
        },
        ensure_ascii=False,
    )
)
'''


def _run_restart_probe(
    *,
    mode: str,
    master_key: bytes,
    email: str = "",
    token: str = "",
    new_password: str = NEW_PASSWORD,
) -> dict:
    """在新解释器子进程里探测重启后的限流状态（同一数据目录/密钥，独立进程）。"""
    env = os.environ.copy()
    env.update(
        {
            "IIMS_TEST_RESTART_MODE": mode,
            "IIMS_TEST_MASTER_KEY": master_key.hex(),
            "IIMS_TEST_EMAIL": email,
            "IIMS_TEST_TOKEN": token,
            "IIMS_TEST_NEW_PASSWORD": new_password,
            "PYTHONPATH": os.pathsep.join(
                part for part in (str(_REPO_ROOT), env.get("PYTHONPATH", "")) if part
            ),
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", _RESTART_PROBE_SCRIPT],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, (
        f"重启子进程失败（rc={proc.returncode}）\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("PROBE_JSON="):
            return json.loads(line[len("PROBE_JSON="):])
    raise AssertionError(f"子进程未输出 PROBE_JSON：{proc.stdout!r}")


def test_rate_limit_persists_across_restart(
    server_client, server_app, site_base_url, channel, mail_spy
):
    """重启保留（迁移 0050 验收；审查修复 P1-2 改真实验证）：5 次申请后**直接查
    rate_limit_hit 表**确认有落行，再起**新解释器子进程**（无任何进程内账本残留）
    对同一数据目录新建 app，第 6 次申请仍被 429、且限流期间不发信。

    说明：原进程级 autouse 清账夹具（``_reset_rate_state``）不再需要——每个用例的
    账本随 ``server_app`` 的临时数据目录隔离，子进程也读同一临时库；本文件无
    脱离 ``server_app`` 的用例，故未恢复该夹具。"""
    _new_user("alice", email="alice@example.com")
    for _ in range(5):
        assert _request_reset(server_client, "alice@example.com").status_code == 200

    conn = _conn()
    try:
        rows = {
            row["kind"]: int(row["c"])
            for row in conn.execute(
                "SELECT kind, COUNT(*) AS c FROM rate_limit_hit GROUP BY kind"
            )
        }
    finally:
        conn.close()
    assert rows == {"email": 5, "ip": 5}, "5 次申请必须落 5+5 行（IP 与邮箱两维）"

    app, master_key = server_app
    probe = _run_restart_probe(
        mode="forgot", master_key=master_key, email="alice@example.com"
    )
    assert probe["in_process_ledger"] is False
    assert probe["rows"] == {"email": 5, "ip": 5}
    assert probe["status"] == 429, "重启后窗口内计数必须保留"
    assert probe["has_throttle_text"] is True
    assert probe["mail_calls"] == [], "限流期间不发信"
    assert len(mail_spy.calls) == 1


def test_reset_submit_rate_limit_persists_across_restart(
    server_client, server_app, site_base_url, channel, mail_spy
):
    """重置提交失败线的重启保留（审查修复 P1-2 第二条线）：5 次提交失败（密码策略
    不符）后直接查表确认 ``reset_ip`` / ``reset_token`` 两维各有 5 行；新解释器子
    进程提交同一有效令牌的合法新密码仍被 429（不区分令牌是否有效），令牌未消费、
    密码未改动、不发改密通知。"""
    _new_user("alice", email="alice@example.com")
    _request_reset(server_client, "alice@example.com")
    token = mail_spy.tokens()[-1]
    for _ in range(5):
        response = _submit_reset(server_client, token, "short")
        assert response.status_code == 200
        assert "至少" in response.text, "策略错误回表单页（不消耗令牌）"

    conn = _conn()
    try:
        rows = {
            row["kind"]: int(row["c"])
            for row in conn.execute(
                "SELECT kind, COUNT(*) AS c FROM rate_limit_hit GROUP BY kind"
            )
        }
    finally:
        conn.close()
    assert rows.get("reset_ip") == 5, "5 次提交失败必须落 5 行 reset_ip"
    assert rows.get("reset_token") == 5, "5 次提交失败必须落 5 行 reset_token"

    app, master_key = server_app
    probe = _run_restart_probe(
        mode="reset", master_key=master_key, token=token, new_password=NEW_PASSWORD
    )
    assert probe["in_process_ledger"] is False
    assert probe["rows"].get("reset_ip") == 5
    assert probe["rows"].get("reset_token") == 5
    assert probe["status"] == 429, "重启后重置提交失败计数必须保留"
    assert probe["mail_calls"] == []
    assert _token_row_by_snapshot("alice@example.com")["consumed_at"] is None
    assert core_auth.verify_password_record(PASSWORD, _user_by_name("alice").password)


# ---------- DB 故障注入（审查修复 P2-④）：OperationalError → fail-closed 500 ----------


def _raise_operational_error(*_args, **_kwargs):
    raise sqlite3.OperationalError("simulated database outage")


def test_forgot_password_rate_limit_read_error_fails_closed(
    server_app, site_base_url, channel, mail_spy, monkeypatch
):
    """限流闸门的 DB 读故障（OperationalError）**不降级放行**：异常上抛 → 500，
    不发信、不建令牌、不写申请审计（fail-closed；不回退进程内计数）。"""
    from iims_server.dao import rate_limit as rate_limit_dao

    _new_user("alice", email="alice@example.com")
    monkeypatch.setattr(
        rate_limit_dao, "prune_older_than", _raise_operational_error
    )
    app, _ = server_app
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _request_reset(client, "alice@example.com")
    assert response.status_code == 500
    assert mail_spy.calls == []
    assert _token_rows() == []
    assert _audit_rows("password_reset_requested") == []


def test_forgot_password_rate_limit_write_error_fails_closed(
    server_app, site_base_url, channel, mail_spy, monkeypatch
):
    """限流记账的 DB 写故障同样 fail-closed：500 且不发信（绝不在查完计数后跳过
    记账继续发信）。"""
    from iims_server.dao import rate_limit as rate_limit_dao

    _new_user("alice", email="alice@example.com")
    monkeypatch.setattr(rate_limit_dao, "record_hits", _raise_operational_error)
    app, _ = server_app
    with TestClient(app, raise_server_exceptions=False) as client:
        response = _request_reset(client, "alice@example.com")
    assert response.status_code == 500
    assert mail_spy.calls == []
    assert _token_rows() == []
    assert _audit_rows("password_reset_requested") == []


def test_reset_submit_rate_limit_db_error_fails_closed(
    server_app, site_base_url, channel, mail_spy, monkeypatch
):
    """重置提交的限流闸门 DB 故障 fail-closed：500；令牌未消费、密码未改、无改密
    通知、无拒绝审计（请求在闸前就失败，不进入消费路径）。"""
    from iims_server.dao import rate_limit as rate_limit_dao

    app, _ = server_app
    with TestClient(app, raise_server_exceptions=False) as client:
        _new_user("alice", email="alice@example.com")
        _request_reset(client, "alice@example.com")
        token = mail_spy.tokens()[-1]
        monkeypatch.setattr(
            rate_limit_dao, "prune_older_than", _raise_operational_error
        )
        response = _submit_reset(client, token, NEW_PASSWORD)
    assert response.status_code == 500
    assert _token_row_by_snapshot("alice@example.com")["consumed_at"] is None
    assert core_auth.verify_password_record(PASSWORD, _user_by_name("alice").password)
    assert mail_spy.of_purpose("password_changed") == []
    assert _audit_rows("password_reset_failed") == []
