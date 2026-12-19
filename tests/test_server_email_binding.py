# tests/test_server_email_binding.py
"""登录后 /me 的邮箱绑定与验证闭环（迁移 0049 D3：routes_home + routes_email）。

全部离线：SMTP 一律 monkeypatch（``send_system_mail`` 换成捕获参数的假实现，
绝不连真实网络/数据库，AGENTS §2.2），不起浏览器。

覆盖（任务 D3 验收口径）：

- 未登录访问 /me 与 ``POST /me/email`` 一律 303 到登录页；
- 绑定流程：格式错 / 重复邮箱 / 未配置 SMTP / 发信成功（断言收件人与链接含
  context_path）/ 令牌入库仅哈希（明文只出现在捕获的邮件正文里）；
- 验证确认：过期 / 已用 / 被替换 / 篡改 → **统一**失败文案；成功后
  ``email_verified_at`` 写入、重复消费失败；"并发只有一个成功"在 HTTP 层用
  顺序双消费近似（``dao.tokens.consume`` 的单事务原子性由
  ``tests/test_server_migration_email_tokens.py`` 的重放用例钉住，见对应测试注释）；
- 换绑需再鉴别：未再鉴别 303 到 /reauth、再鉴别后成功、旧邮箱收到变更通知
  （正文不含新地址）；
- 重发冷却 5 分钟生效（冷却过后可重发，旧令牌被替换）；
- 审计动作与 detail（email_bind_requested / email_verified），完整邮箱绝不进审计；
- 响应头 Cache-Control: no-store / Referrer-Policy: no-referrer；
- 打码 helper / 邮箱格式校验 / 链接 helper 的纯函数单测。

时间类用例（冷却、过期）用"把令牌行的 created_at / expires_at 拨到过去"模拟
时间流逝——比 monkeypatch 时钟侵入性小，且与真实读库路径一致。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import system_smtp as system_smtp_dao  # noqa: E402
from iims_server.dao import tokens as tokens_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.models import User  # noqa: E402
from iims_server.smtp_settings import email_domain, validate_email_address  # noqa: E402
from iims_server.system_mailer import SystemMailResult, absolute_site_link  # noqa: E402
from iims_server.web.rendering import mask_email  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
BASE_URL = "http://iims.test.example"


# ---------- 假发信与夹具 ----------


class _MailSpy:
    """捕获 send_system_mail 参数的假实现（替换 routes_home / routes_email 的符号）。"""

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

    def tokens(self) -> list[str]:
        """从捕获正文里抠出的令牌明文（链接 /email/verify?token=...）。"""
        found = []
        for call in self.calls:
            match = re.search(r"token=([A-Za-z0-9_\-]+)", call["body"])
            if match:
                found.append(match.group(1))
        return found


@pytest.fixture
def mail_spy(monkeypatch) -> _MailSpy:
    """把两个路由模块的 ``send_system_mail`` 换成同一个捕获器（邮件零真实发送）。"""
    import iims_server.web.routes_email as routes_email
    import iims_server.web.routes_home as routes_home

    spy = _MailSpy()
    monkeypatch.setattr(routes_home, "send_system_mail", spy)
    monkeypatch.setattr(routes_email, "send_system_mail", spy)
    return spy


@pytest.fixture
def channel(server_app):
    """经 DAO 直接配好**已启用**的系统 SMTP（绕开 Web 表单，给发送路径做前置）。"""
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


@pytest.fixture
def alice(server_app):
    """普通用户 alice（无项目授权——邮箱绑定是个人自助动作，不需要任何能力）。"""
    return _new_user("alice")


def _new_user(username: str) -> User:
    conn = db.connect(paths.db_file())
    try:
        return users_dao.create(
            conn, username=username, password_record=core_auth.make_password_record(PASSWORD)
        )
    finally:
        conn.close()


def _login(client, username: str, password: str, *, prefix: str = "") -> None:
    token = extract_csrf(client.get(f"{prefix}/login").text)
    response = client.post(
        f"{prefix}/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _reauth(client, password: str, next_path: str = "/me") -> None:
    """走一遍 /reauth（准备模式下无因子账号 = 仅密码）。"""
    page = client.get("/reauth", params={"next": next_path})
    response = client.post(
        "/reauth",
        data={
            "csrf_token": extract_csrf(page.text),
            "password": password,
            "next": next_path,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"] == next_path


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _bind(client, email: str):
    """走真实浏览器路径：GET /me 取表单 token → POST /me/email。"""
    return client.post(
        "/me/email",
        data={"csrf_token": _csrf(client, "/me"), "email": email},
        follow_redirects=False,
    )


def _verify(client, token: str):
    """走真实浏览器路径：GET 确认页取 CSRF（双提交 cookie 同源）→ POST 消费。"""
    page = client.get("/email/verify", params={"token": token})
    assert page.status_code == 200
    return client.post(
        "/email/verify",
        data={"csrf_token": extract_csrf(page.text), "token": token},
        follow_redirects=False,
    )


def _warp_cooldown_away() -> None:
    """把现存令牌的 created_at 拨回 6 分钟前（测试专用的"时间快进"，绕开重发冷却）。"""
    conn = db.connect(paths.db_file())
    try:
        past = (datetime.now().astimezone() - timedelta(minutes=6)).isoformat()
        conn.execute("UPDATE user_email_token SET created_at = ?", (past,))
    finally:
        conn.close()


def _warp_reauth_away(user_id: str) -> None:
    """把用户当前会话的 reauth_at 拨到过去（登录本身会计入再鉴别窗口，与
    test_server_system_smtp 的 test_requires_recent_reauth 同一模拟手法）。"""
    from iims_server.dao import sessions as sessions_dao

    conn = db.connect(paths.db_file())
    try:
        session = sessions_dao.list_for_user(conn, user_id)[0]
        conn.execute(
            "UPDATE session SET reauth_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+08:00", session.id),
        )
        conn.commit()
    finally:
        conn.close()


def _conn() -> sqlite3.Connection:
    return db.connect(paths.db_file())


def _token_rows() -> list[sqlite3.Row]:
    conn = _conn()
    try:
        return conn.execute("SELECT * FROM user_email_token ORDER BY id").fetchall()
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


# ---------- 纯函数：打码 / 格式校验 / 链接 ----------


def test_mask_email_keeps_first_char_and_domain():
    """打码保留首字符与域名（防肩窥：能对上号但读不出完整地址）。"""
    assert mask_email("alice@example.com") == "a***@example.com"
    assert mask_email("a@x.com") == "a***@x.com"
    assert mask_email("bob.smith@mail.corp.example.cn") == "b***@mail.corp.example.cn"


def test_mask_email_defensive_branches():
    """空值 = 未绑定（模板据此显示「未绑定」）；无 @ 的异常值整体打码。"""
    assert mask_email(None) == ""
    assert mask_email("") == ""
    assert mask_email("not-an-email") == "***"


def test_validate_email_address_rules():
    """单地址校验：空/超长/控制字符/格式四类中文错误；合法地址通过。"""
    assert validate_email_address(" Alice@Example.COM ") == ""
    assert "请输入邮箱地址" in validate_email_address("   ")
    assert "过长" in validate_email_address("a" * 250 + "@x.com")
    assert "非法字符" in validate_email_address("a@x.com\r")
    assert "格式不正确" in validate_email_address("not-an-email")
    assert "格式不正确" in validate_email_address("a@x.com b@y.com")


def test_email_domain_extracts_lowercased_domain():
    assert email_domain("Alice@Example.COM") == "example.com"
    assert email_domain("no-at-here") == ""
    assert email_domain("") == ""


def test_absolute_site_link_appends_context_path_once(monkeypatch):
    """链接 = base + context_path（缺前缀补一次且只补一次）+ path。"""
    monkeypatch.setenv("IIMS_BASE_URL", "http://h.example")
    assert (
        absolute_site_link("/email/verify?token=t", context_path="/iims")
        == "http://h.example/iims/email/verify?token=t"
    )
    # base 已带前缀（部署约定"子路径部署时包含前缀"）：原样保留，绝不双前缀
    monkeypatch.setenv("IIMS_BASE_URL", "http://h.example/iims/")
    assert (
        absolute_site_link("/email/verify?token=t", context_path="/iims")
        == "http://h.example/iims/email/verify?token=t"
    )


def test_absolute_site_link_rejects_missing_or_invalid_base(monkeypatch):
    """base_url 缺失/非法 → 空串（调用方拒发整封邮件、请求照常保存的拍板口径）。

    "非法"的判定与 ``valid_base_url``（= run_notice.absolute_link 的既有语义）一致：
    非 http(s)、协议相对、带 userinfo、主机名不合法都拒绝；base 的 path 部分不在
    校验范围（通知链接的既有口径如此，运维填错前缀属于配置问题而非安全问题，
    这里不另立一套更严的规则）。
    """
    monkeypatch.setenv("IIMS_BASE_URL", "")
    assert absolute_site_link("/email/verify?token=t") == ""
    monkeypatch.setenv("IIMS_BASE_URL", "not-a-url")
    assert absolute_site_link("/email/verify?token=t") == ""
    monkeypatch.setenv("IIMS_BASE_URL", "//h.example")
    assert absolute_site_link("/email/verify?token=t") == ""
    monkeypatch.setenv("IIMS_BASE_URL", "ftp://h.example")
    assert absolute_site_link("/email/verify?token=t") == ""
    monkeypatch.setenv("IIMS_BASE_URL", "http://user:pass@h.example")
    assert absolute_site_link("/email/verify?token=t") == ""


# ---------- 未登录行为 ----------


def test_me_and_bind_route_require_login(server_client, alice):
    """未登录：/me 与 POST /me/email 一律 303 到登录页。"""
    assert server_client.get("/me", follow_redirects=False).status_code == 303
    assert (
        server_client.post("/me/email", data={"email": "a@x.com"}, follow_redirects=False)
        .status_code
        == 303
    )
    # 匿名验证确认页**可达**（邮件链接消费端没有会话）——空 token 直接统一失败页
    response = server_client.get("/email/verify", follow_redirects=False)
    assert response.status_code == 200
    assert "链接无效或已失效" in response.text


# ---------- 绑定流程 ----------


def test_bind_rejects_bad_format_without_creating_token(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    _login(server_client, alice.username, PASSWORD)
    response = _bind(server_client, "not-an-email")
    assert response.status_code == 200
    assert "格式不正确" in response.text
    assert mail_spy.calls == []
    assert _token_rows() == []


def test_bind_rejects_duplicate_email_explicitly(
    server_client, server_admin, alice, login, channel, site_base_url, mail_spy
):
    """登录后页面**明确**提示重复（无匿名枚举面，主人拍板）——与匿名页的模糊化相反。

    占用者必须是**已核验**的：未核验占用不阻止他人申请（审查 F 的反死锁语义，
    见 test_bind_allows_request_when_holder_unverified）。"""
    admin, _ = server_admin
    conn = _conn()
    try:
        users_dao.set_email(conn, admin.id, "taken@example.com")
        users_dao.mark_email_verified(conn, admin.id)
    finally:
        conn.close()
    _login(server_client, alice.username, PASSWORD)
    response = _bind(server_client, "Taken@Example.com")  # 大小写变体也要挡住
    assert response.status_code == 200
    assert "已被其他账号绑定" in response.text
    assert mail_spy.calls == []
    assert _token_rows() == []


def test_bind_allows_request_when_holder_unverified(
    server_client, server_admin, alice, login, channel, site_base_url, mail_spy
):
    """未核验占用不阻止他人申请核验（审查 F，2026-12-20）：反"永久占用死锁"。

    占用者（未核验）只是"填过这个地址"，没有证明过控制权；真主人申请绑定必须
    能走下去（令牌照建、邮件照发）。占用记录是否被清除在**消费端**裁决
    （test_verify_takeover_clears_unverified_holder）。"""
    admin, _ = server_admin
    conn = _conn()
    try:
        users_dao.set_email(conn, admin.id, "shared@example.com")  # 未 mark_email_verified
    finally:
        conn.close()
    _login(server_client, alice.username, PASSWORD)
    response = _bind(server_client, "Shared@Example.com")
    assert response.status_code == 303, response.text
    assert "已被其他账号绑定" not in response.text
    assert len(mail_spy.calls) == 1, "未核验占用放行：令牌照建、邮件照发"
    rows = _token_rows()
    assert len(rows) == 1 and rows[0]["email_snapshot"] == "shared@example.com"


def test_verify_takeover_clears_unverified_holder(
    server_client, server_admin, alice, login, channel, site_base_url, mail_spy
):
    """核验消费端的所有权裁决（审查 F，2026-12-20）：

    - 后来者（alice）完成核验时，原占用者（admin，未核验）的记录被**清除**、
      其未消费令牌**作废**——"填了别人邮箱但一直不验证"锁不死真主人；
    - 原占用者手里那张旧核验链接随后消费 → 统一失败页（令牌已作废）；
    - 占用者**已核验**的场景由 test_bind_rejects_duplicate_email_explicitly 在
      申请端挡住，消费端的已核验冲突走 email_conflict 审计（另行覆盖）。"""
    admin, admin_password = server_admin
    conn = _conn()
    try:
        users_dao.set_email(conn, admin.id, "contested@example.com")  # 未核验占用
    finally:
        conn.close()

    # 占用者先申请（拿到旧链接 T1），再由真主人申请（T2，放行）并完成核验。
    _login(server_client, admin.username, admin_password)
    assert _bind(server_client, "contested@example.com").status_code == 303
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "contested@example.com").status_code == 303
    stale_token, fresh_token = mail_spy.tokens()[-2], mail_spy.tokens()[-1]
    assert _verify(server_client, fresh_token).status_code == 200

    conn = _conn()
    try:
        winner = users_dao.get(conn, alice.id)
        loser = users_dao.get(conn, admin.id)
        assert winner.email == "contested@example.com" and winner.email_verified_at
        assert loser.email is None and loser.email_verified_at is None, "原占用记录被清除"
        stale = tokens_dao.find_by_hash(
            conn, tokens_dao.token_digest(stale_token, secretstore.load_master_key())
        )
        assert stale is not None and stale.is_consumed, "原占用者的未消费令牌已作废"
    finally:
        conn.close()
    # 旧链接消费 → 统一失败页（原子消费已把它挡在门外，与成功页同码不同文案）
    stale_response = _verify(server_client, stale_token)
    assert stale_response.status_code == 200
    assert "链接无效或已失效" in stale_response.text


def test_bind_without_smtp_shows_admin_hint_and_creates_nothing(
    server_client, alice, login, mail_spy
):
    """未配置系统 SMTP：卡片级中文提示、**不创建令牌**、不发信。"""
    _login(server_client, alice.username, PASSWORD)
    page = server_client.get("/me")
    assert "邮件通道未配置，请联系系统管理员" in page.text
    response = _bind(server_client, "alice@example.com")
    assert response.status_code == 200
    assert "邮件通道未配置" in response.text
    assert mail_spy.calls == []
    assert _token_rows() == []


def test_bind_sends_mail_with_recipient_and_context_path(
    server_app, alice, channel, site_base_url, mail_spy
):
    """发信成功：收件人 = 规范化地址，链接含部署地址与 context_path（防双前缀/漏前缀）。"""
    app, master_key = server_app
    from iims_server.web.app import create_app

    # 同一数据目录再造一个带部署前缀的应用：链接必须恰好带一次 /iims
    prefixed = create_app(master_key=master_key, cookie_secure=False, context_path="/iims")
    with TestClient(prefixed) as client:
        _login(client, alice.username, PASSWORD, prefix="/iims")
        response = client.post(
            "/iims/me/email",
            data={"csrf_token": _csrf(client, "/iims/me"), "email": "  Alice@Example.COM "},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        assert response.headers["location"] == "/iims/me?email_sent=1"

    assert len(mail_spy.calls) == 1
    call = mail_spy.calls[0]
    assert call["to"] == ["alice@example.com"]  # 规范化（去空白 + 小写）后才进收件人
    assert call["purpose"] == "verify_email"
    # 正文含验证链接（context_path 恰好出现一次）与有效期、用户名
    assert f"{BASE_URL}/iims/email/verify?token=" in call["body"]
    assert call["body"].count("/iims/email/verify") == 1
    assert "15 分钟" in call["body"]
    assert alice.username in call["body"]
    # 页面成功提示（?email_sent=1 展示标记）
    with TestClient(prefixed) as client:
        _login(client, alice.username, PASSWORD, prefix="/iims")
        page = client.get("/iims/me", params={"email_sent": 1})
        assert "验证邮件已发送" in page.text


def test_bind_stores_only_hash_never_plaintext(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """令牌入库**仅哈希**：明文只出现在捕获的邮件正文里，绝不落库。"""
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303

    plaintexts = mail_spy.tokens()
    assert len(plaintexts) == 1
    rows = _token_rows()
    assert len(rows) == 1
    row = dict(rows[0])
    assert re.fullmatch(r"[0-9a-f]{64}", row["token_hash"]), "库里必须是 64 位 hex 哈希"
    assert plaintexts[0] not in str(row)
    # 邮件快照是规范化地址；user 表此刻**未**写邮箱（写入发生在核验成功之后）
    assert row["email_snapshot"] == "alice@example.com"
    conn = _conn()
    try:
        assert users_dao.get(conn, alice.id).email is None
        assert users_dao.get(conn, alice.id).email_verified_at is None
    finally:
        conn.close()


def test_bind_request_is_audited_without_full_address(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """申请动作写审计：detail 只记用途/域名/sent，完整邮箱与令牌明文绝不进。"""
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303

    rows = _audit_rows("email_bind_requested")
    assert len(rows) == 1
    detail = rows[0]["detail_json"]
    assert '"purpose": "bind"' in detail
    assert '"domain": "example.com"' in detail
    assert '"sent": true' in detail
    assert "alice@example.com" not in detail, "完整邮箱绝不进审计（PII 硬边界）"
    assert mail_spy.tokens()[0] not in detail, "令牌明文绝不进审计（凭据硬边界）"
    assert rows[0]["project_id"] == "", "账号级动作不得带 project_id"


# ---------- 验证确认 ----------


def test_verify_success_writes_email_and_timestamp(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303
    token = mail_spy.tokens()[0]

    response = _verify(server_client, token)
    assert response.status_code == 200
    assert "邮箱验证成功" in response.text

    conn = _conn()
    try:
        user = users_dao.get(conn, alice.id)
        assert user.email == "alice@example.com"
        assert user.email_verified_at, "核验时刻必须写入"
    finally:
        conn.close()
    # 成功也写审计（detail 不含完整邮箱）
    rows = _audit_rows("email_verified")
    assert len(rows) == 1
    assert "alice@example.com" not in rows[0]["detail_json"]
    assert '"domain": "example.com"' in rows[0]["detail_json"]
    assert '"rebind": false' in rows[0]["detail_json"]


def test_verify_fails_uniformly_for_expired_used_replaced_tampered_tokens(
    server_app, channel, site_base_url, mail_spy
):
    """过期 / 已用 / 被替换 / 篡改 → **同一张**失败页（不区分原因细节，防枚举）。

    四个原因各用一个独立用户走真链路（同一用户核验成功后就进入"换绑"状态，
    再申请会撞再鉴别闸门，与被测行为无关）；每个用户一个独立 TestClient。
    """
    cases: dict[str, tuple[TestClient, str]] = {}

    def _prepare(username: str, email: str) -> tuple[TestClient, str]:
        user = _new_user(username)
        client = TestClient(server_app[0])
        _login(client, user.username, PASSWORD)
        assert _bind(client, email).status_code == 303
        return client, mail_spy.tokens()[-1]

    # 篡改：明文加一位 → 哈希对不上
    client1, plain = _prepare("v-tampered", "t1@example.com")
    cases["tampered"] = (client1, plain + "x")
    # 过期：把行上的 expires_at 拨到过去（令牌本身没被碰过）
    client2, plain = _prepare("v-expired", "t2@example.com")
    conn = _conn()
    try:
        conn.execute(
            "UPDATE user_email_token SET expires_at = '2020-01-01T00:00:00+00:00' "
            "WHERE email_snapshot = 't2@example.com'",
        )
    finally:
        conn.close()
    cases["expired"] = (client2, plain)
    # 已用：签发 → 消费成功 → 再消费
    client3, plain = _prepare("v-used", "t3@example.com")
    assert _verify(client3, plain).status_code == 200
    cases["used"] = (client3, plain)
    # 被替换：同 user+purpose 冷却过后再签发，旧链接被 create 的替换语义作废
    client4, plain = _prepare("v-replaced", "t4@example.com")
    _warp_cooldown_away()
    assert _bind(client4, "t4b@example.com").status_code == 303
    cases["replaced"] = (client4, plain)

    texts = []
    for label, (client, token) in cases.items():
        response = _verify(client, token)
        assert response.status_code == 200, label
        assert "邮箱验证成功" not in response.text, label
        assert "链接无效或已失效" in response.text, label
        texts.append(response.text)
    # 四个原因的失败页逐字节一致（同一模板、同一文案 → 无法区分原因细节）
    assert len(set(texts)) == 1


def test_verify_double_consumption_only_first_wins(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """重复消费：第一个成功、第二个统一失败。

    "两个并发请求只有一个成功"在 TestClient 里不可真并发，这里以顺序双消费近似；
    原子性由 ``dao.tokens.consume`` 的单事务 + ``consumed_at IS NULL`` 守卫承担
    （``tests/test_server_migration_email_tokens.py`` 钉住重放失败），HTTP 层的
    语义等价于"第二次 POST 拿到统一失败页"。
    """
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303
    token = mail_spy.tokens()[0]

    first = _verify(server_client, token)
    assert "邮箱验证成功" in first.text
    second = _verify(server_client, token)
    assert "链接无效或已失效" in second.text
    assert "邮箱验证成功" not in second.text


def test_verify_rejects_forged_csrf(server_app, server_client, alice, login, channel, site_base_url, mail_spy):
    """确认页 CSRF（登录前双提交模式）：cookie 与表单对不上 → 回确认页提示重试。"""
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303
    token = mail_spy.tokens()[0]
    response = server_client.post(
        "/email/verify",
        data={"csrf_token": "forged", "token": token},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "表单已过期或校验失败" in response.text
    conn = _conn()
    try:
        fresh = users_dao.get(conn, alice.id)
        assert fresh.email is None, "CSRF 不过不得消费令牌"
        row = tokens_dao.find_by_hash(
            conn, tokens_dao.token_digest(token, server_app[1])
        )
        assert row is not None and row.is_consumed is False, "CSRF 不过不得消耗令牌"
    finally:
        conn.close()


def test_verify_page_sets_no_store_and_no_referrer(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """带令牌的页面必须 no-store + no-referrer（URL/页面里有令牌明文）。"""
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303
    token = mail_spy.tokens()[0]

    confirm = server_client.get("/email/verify", params={"token": token})
    assert confirm.headers["Cache-Control"] == "no-store"
    assert confirm.headers["Referrer-Policy"] == "no-referrer"
    consumed = _verify(server_client, token)
    assert consumed.headers["Cache-Control"] == "no-store"
    assert consumed.headers["Referrer-Policy"] == "no-referrer"
    failure = server_client.get("/email/verify")
    assert failure.headers["Cache-Control"] == "no-store"
    assert failure.headers["Referrer-Policy"] == "no-referrer"


# ---------- 换绑（再鉴别 + 旧邮箱通知） ----------


def _bind_and_verify(client, email: str, spy: _MailSpy) -> None:
    assert _bind(client, email).status_code == 303
    assert _verify(client, spy.tokens()[-1]).status_code == 200


def test_first_bind_requires_recent_reauth(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """审查 M6 回归：**首次绑定**（user.email 为空）未再鉴别同样被拒。

    首绑免再鉴别 = 被劫持的活跃会话可以绑上攻击者邮箱，再走 /forgot-password
    自助重置把会话劫持升级成账号接管——所以首绑与换绑走同一道闸门。未再鉴别
    → 303 到 /reauth（next 指回 /me），且**不**创建令牌、不发信。登录本身会计入
    再鉴别窗口（session.reauth_at = 登录时刻），把 reauth_at 拨回过去模拟窗口已过
    （既有手法见 test_server_system_smtp）。
    """
    _login(server_client, alice.username, PASSWORD)
    _warp_reauth_away(alice.id)

    response = _bind(server_client, "first@example.com")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reauth?next=")
    assert mail_spy.calls == [], "未再鉴别不得发信"
    assert _token_rows() == [], "未再鉴别不得创建令牌"
    assert _audit_rows("email_bind_requested") == [], "未再鉴别不落申请审计"


def test_first_bind_after_reauth_succeeds(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """审查 M6 回归：首绑在再鉴别（准备模式 = 仅密码）之后照常成功。"""
    _login(server_client, alice.username, PASSWORD)
    _warp_reauth_away(alice.id)
    assert _bind(server_client, "first@example.com").status_code == 303

    _reauth(server_client, PASSWORD)
    response = _bind(server_client, "first@example.com")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/me?email_sent=1")

    rows = _audit_rows("email_bind_requested")
    assert len(rows) == 1
    detail = rows[0]["detail_json"]
    assert '"purpose": "bind"' in detail, "首绑审计用途仍是 bind（M6 只动闸门不动口径）"
    assert "first@example.com" not in detail, "完整邮箱绝不进审计（PII 硬边界）"


def test_rebind_requires_recent_reauth(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """换绑未再鉴别 → 303 到 /reauth（next 指回 /me），且**不**创建令牌、不发信。

    登录本身会计入再鉴别窗口（session.reauth_at = 登录时刻），所以把会话的
    reauth_at 拨回过去模拟"窗口已过"（既有手法见 test_server_system_smtp）。
    """
    _login(server_client, alice.username, PASSWORD)
    _bind_and_verify(server_client, "old@example.com", mail_spy)
    _warp_reauth_away(alice.id)
    sent_before = len(mail_spy.calls)

    response = _bind(server_client, "new@example.com")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reauth?next=")
    assert len(mail_spy.calls) == sent_before, "未再鉴别不得发信"
    assert len(_token_rows()) == 1, "未再鉴别不得创建新令牌"


def test_rebind_after_reauth_succeeds_and_notifies_old_address(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """再鉴别（准备模式 = 仅密码）后换绑成功；**旧邮箱**收到不含新地址的变更通知。"""
    _login(server_client, alice.username, PASSWORD)
    _bind_and_verify(server_client, "old@example.com", mail_spy)

    # 第一次尝试：把再鉴别窗口拨过去 → 303 到 /reauth
    _warp_reauth_away(alice.id)
    response = _bind(server_client, "new@example.com")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/reauth?next=")
    # 冷却拨回（第一次绑定的令牌还在 5 分钟窗口内）+ 完成再鉴别
    _warp_cooldown_away()
    _reauth(server_client, PASSWORD)

    assert _bind(server_client, "new@example.com").status_code == 303
    assert _verify(server_client, mail_spy.tokens()[-1]).status_code == 200

    notice_calls = [c for c in mail_spy.calls if c["purpose"] == "email_change_notice"]
    assert len(notice_calls) == 1, "旧邮箱必须收到一封变更通知"
    notice = notice_calls[0]
    assert notice["to"] == ["old@example.com"]
    assert "如非本人操作" in notice["body"]
    assert "new@example.com" not in notice["body"], "变更通知不得包含新邮箱完整地址"

    conn = _conn()
    try:
        user = users_dao.get(conn, alice.id)
        assert user.email == "new@example.com" and user.email_verified_at
    finally:
        conn.close()
    # 审计标记 rebind
    rows = _audit_rows("email_verified")
    assert '"rebind": true' in rows[-1]["detail_json"]


def test_rebind_fails_when_reauth_password_wrong(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """再鉴别密码错：停在 /reauth（200），换绑依旧被闸门拦住。"""
    _login(server_client, alice.username, PASSWORD)
    _bind_and_verify(server_client, "old@example.com", mail_spy)
    _warp_reauth_away(alice.id)

    page = server_client.get("/reauth", params={"next": "/me"})
    response = server_client.post(
        "/reauth",
        data={
            "csrf_token": extract_csrf(page.text),
            "password": "WrongPassword123",
            "next": "/me",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "当前密码不正确" in response.text
    # 仍未在再鉴别窗口内：换绑依旧 303 到 /reauth
    assert _bind(server_client, "new@example.com").status_code == 303


# ---------- 重发冷却 ----------


def test_resend_cooldown_blocks_five_minutes_then_replaces(
    server_client, alice, login, channel, site_base_url, mail_spy
):
    """同 user+purpose 5 分钟内不可重复创建；冷却过后可重发（旧令牌被替换失效）。"""
    _login(server_client, alice.username, PASSWORD)
    assert _bind(server_client, "alice@example.com").status_code == 303
    first_token = mail_spy.tokens()[-1]

    blocked = _bind(server_client, "other@example.com")
    assert blocked.status_code == 200
    assert "5 分钟" in blocked.text
    assert len(mail_spy.calls) == 1, "冷却期内不得再发信"
    assert len(_token_rows()) == 1

    # 冷却结束（时间快进）→ 重发成功，且旧令牌被 create 的"替换旧链接"语义作废。
    _warp_cooldown_away()
    assert _bind(server_client, "other@example.com").status_code == 303
    assert len(mail_spy.calls) == 2
    rows = _token_rows()
    assert len(rows) == 2
    old_row = next(r for r in rows if r["email_snapshot"] == "alice@example.com")
    assert old_row["consumed_at"], "重发必须把旧令牌置 consumed_at（旧链接即失效）"
    response = _verify(server_client, first_token)
    assert "链接无效或已失效" in response.text, "被替换的旧令牌不可再消费"


# ---------- 管理员侧只读展示 ----------


def test_admin_users_page_shows_email_and_verification(
    server_client, server_admin, login
):
    """用户管理列表增加邮箱与核验状态列（只读；不做管理员代填）。"""
    conn = db.connect(paths.db_file())
    try:
        verified = users_dao.create(
            conn, username="vuser", password_record=core_auth.make_password_record(PASSWORD)
        )
        pending = users_dao.create(
            conn, username="puser", password_record=core_auth.make_password_record(PASSWORD)
        )
        users_dao.set_email(conn, verified.id, "verified@example.com")
        users_dao.mark_email_verified(conn, verified.id)
        users_dao.set_email(conn, pending.id, "pending@example.com")
    finally:
        conn.close()

    admin, password = server_admin
    _login(server_client, admin.username, password)
    page = server_client.get("/admin/users")
    assert page.status_code == 200
    assert "verified@example.com" in page.text
    assert "pending@example.com" in page.text
    assert "已核验" in page.text and "未核验" in page.text

    # 普通用户自己的 /me 只见打码形态（防肩窥）；换登录态 = 清 cookie 重登
    server_client.cookies.clear()
    _login(server_client, verified.username, PASSWORD)
    me = server_client.get("/me")
    assert "v***@example.com" in me.text
    assert "verified@example.com" not in me.text, "自助页只展示打码邮箱（防肩窥）"


def test_dao_latest_for_supports_cooldown_read(server_app, alice):
    """重发冷却的查询底座：latest_for 返回同 user+purpose 最近一条（含已消费）。"""
    conn = _conn()
    master = b"k" * 32
    try:
        assert tokens_dao.latest_for(
            conn, user_id=alice.id, purpose=tokens_dao.PURPOSE_VERIFY_EMAIL
        ) is None
        tokens_dao.create(
            conn, user_id=alice.id, email_snapshot="a@x.com",
            purpose=tokens_dao.PURPOSE_VERIFY_EMAIL,
            token_hash=tokens_dao.token_digest("t1", master), ttl_minutes=15,
        )
        tokens_dao.create(
            conn, user_id=alice.id, email_snapshot="b@x.com",
            purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
            token_hash=tokens_dao.token_digest("t2", master), ttl_minutes=15,
        )
        latest = tokens_dao.latest_for(
            conn, user_id=alice.id, purpose=tokens_dao.PURPOSE_VERIFY_EMAIL
        )
        assert latest is not None and latest.email_snapshot == "a@x.com"
        # 消费后仍是"最近一条"（冷却不看消费状态）
        tokens_dao.consume(conn, latest.token_hash)
        assert tokens_dao.latest_for(
            conn, user_id=alice.id, purpose=tokens_dao.PURPOSE_VERIFY_EMAIL
        ).is_consumed
        # 未知 purpose 响亮失败（闭集守卫）
        with pytest.raises(ValueError):
            tokens_dao.latest_for(conn, user_id=alice.id, purpose="login")
    finally:
        conn.close()
