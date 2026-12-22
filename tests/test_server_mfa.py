# tests/test_server_mfa.py
"""组合鉴别（M1）：登录判定、受限态、绑定、验证、恢复码、许可与重置。

覆盖 PRD v4 §11 的 A01–A08 中可离线验证的核心路径。三条本文件刻意钉住、
且"看着像绿"的测试最容易放过的东西：

1. **受限态不是会话**：第二步没完成时 ``/me`` 必须 303 回登录页。只断言
   "登录响应是 303" 是不够的——那可能是 303 到 ``/me``（登录成功）。
   所以每条断言都区分 **Location 指向** 与 **会话 cookie 是否存在**。
2. **密码正确不清第二因子失败计数**：先连续输错 TOTP 若干次，再重新提交正确密码，
   计数必须仍然累计。这条是 MFA-05 的实现约束，也是本设计里"列隔离"的唯一证据。
3. **时间步不能重放**：同一个验证码第二次提交必须失败，即使还在 30 秒窗口内。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
pytest.importorskip("pyotp")

import pyotp  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, mfa, paths, secretstore, totp  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server.dao import api_tokens, mfa as mfa_dao  # noqa: E402
from iims_server.dao import sessions as sessions_dao  # noqa: E402
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.web import deps  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


# ---------- 工具 ----------


def _conn():
    return db.connect(paths.db_file())


def _set_policy(**values) -> None:
    conn = _conn()
    try:
        for key, value in values.items():
            settings_dao.set(conn, key, str(value))
    finally:
        conn.close()


def _secret_of(user_id: str, master_key: bytes) -> str:
    """读该用户**已确认**的种子（测试专用后门：生产代码没有任何回读入口）。"""
    conn = _conn()
    try:
        factor = mfa_dao.get_factor(conn, user_id)
        assert factor is not None and factor.secret_enc, "该用户尚未绑定验证器"
        return secretstore.decrypt_user_secret(
            factor.secret_enc, master_key, user_id=user_id, purpose="totp"
        )
    finally:
        conn.close()


def _code(user_id: str, master_key: bytes, *, offset_steps: int = 0) -> str:
    secret = _secret_of(user_id, master_key)
    totp_obj = pyotp.TOTP(secret, digits=6, interval=30)
    from datetime import datetime, timedelta

    moment = datetime.now().astimezone() + timedelta(seconds=30 * offset_steps)
    return totp_obj.at(moment)


def _bind_user(
    client: TestClient, app, user, password: str, *, admin, confirm_offset_steps: int = -1
) -> tuple[list[str], str]:
    """走完整绑定流程，返回 ``(恢复码明文, 确认绑定时用掉的那个验证码)``。

    许可由 ``admin`` 签发：``issue_permit`` 拒绝"本人给自己发"，而 M1 没有任何
    自助绑定入口——这正是"独立交付渠道"的含义。测试若用 ``actor=user`` 会直接被拒，
    那不是测试环境的将就，而是设计在生效。

    ``confirm_offset_steps`` 默认 ``-1``：用**上一个**时间步的码确认绑定。
    绑定会把它写进 ``last_used_step``（防"绑定完的码立刻拿去登录"），若默认用当前步，
    后续所有登录用例都会撞上重放防线。用 -1 等价于"用户绑定后过了 30 秒才登录"，
    真实且确定。要专门验证那条防线的用例传 ``0``。
    """
    master_key = app.state.master_key
    conn = _conn()
    try:
        token, _row = mfa.issue_permit(
            conn, actor=admin, target=user, purpose="initial_bind"
        )
    finally:
        conn.close()

    page = client.get("/login")
    csrf = extract_csrf(page.text)
    resp = client.post(
        "/login",
        data={"username": user.username, "password": password, "csrf_token": csrf, "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login/step-up/bind")

    bind_page = client.get("/login/step-up/bind")
    csrf = extract_csrf(bind_page.text)
    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": csrf, "action": "permit", "permit": token},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert "otpauth" not in resp.text  # 种子只以二维码/手输密钥出现，不出现 URI

    # 绑定页显示的是**候选**种子，确认时要用它算码
    conn = _conn()
    try:
        factor = mfa_dao.get_factor(conn, user.id)
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose="totp"
        )
    finally:
        conn.close()
    from datetime import datetime, timedelta

    moment = datetime.now().astimezone() + timedelta(seconds=30 * confirm_offset_steps)
    code = pyotp.TOTP(secret, digits=6, interval=30).at(moment)

    csrf = extract_csrf(client.get("/login/step-up/bind").text)
    resp = client.post(
        "/login/step-up/bind",
        data={"csrf_token": csrf, "action": "confirm", "code": code},
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    assert "恢复码" in resp.text
    assert deps.SESSION_COOKIE in resp.cookies

    import re

    # 10 字节 → 20 个十六进制字符 → 按 4 位分组共 **5** 组
    codes = re.findall(r"<li>([0-9A-F]{4}(?:-[0-9A-F]{4}){4})</li>", resp.text)
    assert len(codes) == mfa.RECOVERY_CODE_COUNT
    return codes, code


def _login(client: TestClient, username: str, password: str):
    page = client.get("/login")
    csrf = extract_csrf(page.text)
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": csrf, "next": "/"},
        follow_redirects=False,
    )


# ---------- 准备模式：存量兼容 ----------


def test_prepare_mode_unbound_user_still_logs_in_with_password(server_client, server_app, server_user):
    """升级当天不能把所有人锁在门外：准备模式 + 从未绑定 → 沿用密码登录。"""
    user, password = server_user
    resp = _login(server_client, user.username, password)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/")
    assert deps.SESSION_COOKIE in resp.cookies
    # 完整会话可用
    assert server_client.get("/me").status_code == 200


def test_verified_email_login_still_requires_mfa(
    server_client, server_app, server_user, server_admin
):
    """B8 邮箱登录只替换第一因子标识：已绑定用户仍先进第二因子挑战。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    conn = _conn()
    try:
        users_dao.set_email(conn, user.id, "alice@example.com")
        users_dao.mark_email_verified(conn, user.id)
    finally:
        conn.close()

    _bind_user(server_client, server_app[0], user, password, admin=server_admin[0])
    server_client.cookies.clear()

    resp = _login(server_client, "alice@example.com", password)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login/step-up")
    assert deps.SESSION_COOKIE not in server_client.cookies
    assert deps.STEPUP_COOKIE in server_client.cookies


def test_enforced_mode_unbound_user_cannot_get_session(server_client, server_app, server_user):
    """强制模式 + 从未绑定：只能进绑定流程，**不签发**完整会话（A02 的前半）。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    resp = _login(server_client, user.username, password)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login/step-up/bind")
    assert deps.SESSION_COOKIE not in resp.cookies
    assert deps.STEPUP_COOKIE in resp.cookies
    # A01：受限态访问业务页必须被弹回登录页
    blocked = server_client.get("/me", follow_redirects=False)
    assert blocked.status_code == 303
    assert blocked.headers["location"].endswith("/login")


# ---------- 绑定 ----------


def test_binding_without_permit_does_not_create_seed(server_client, server_app, server_user):
    """MFA-01：没有许可就不生成种子——"仅掌握密码"不能抢绑。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    resp = _login(server_client, user.username, password)
    assert resp.headers["location"].endswith("/login/step-up/bind")

    csrf = extract_csrf(server_client.get("/login/step-up/bind").text)
    resp = server_client.post(
        "/login/step-up/bind",
        data={"csrf_token": csrf, "action": "permit", "permit": "not-a-real-permit"},
    )
    assert resp.status_code == 200
    assert "许可不可用" in resp.text
    conn = _conn()
    try:
        assert mfa_dao.get_factor(conn, user.id) is None
    finally:
        conn.close()


def test_full_binding_issues_recovery_codes_and_grants_session(
    server_client, server_app, server_user, server_admin
):
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    codes, _binding_code = _bind_user(
        server_client, server_app[0], user, password, admin=admin
    )
    assert len(set(codes)) == len(codes)  # 互不相同
    assert server_client.get("/me").status_code == 200

    conn = _conn()
    try:
        factor = mfa_dao.get_factor(conn, user.id)
        assert factor.state == "active"
        assert factor.pending_secret_enc == ""  # 候选种子已转正
        assert mfa_dao.count_unused_recovery_codes(conn, user.id) == len(codes)
        # 库里只有摘要，没有明文恢复码
        rows = conn.execute(
            "SELECT code_hash FROM mfa_recovery_code WHERE user_id = ?", (user.id,)
        ).fetchall()
        for row in rows:
            assert row["code_hash"] not in codes
    finally:
        conn.close()


def test_permit_issuance_refuses_self_and_disabled(server_app, server_user, server_admin):
    """A06：不得为本人签发；停用账号不能签发。"""
    user, _ = server_user
    admin, _ = server_admin
    conn = _conn()
    try:
        with pytest.raises(PermissionError):
            mfa.issue_permit(conn, actor=user, target=user, purpose="initial_bind")
        users_dao.set_enabled(conn, user.id, False)
        with pytest.raises(PermissionError):
            mfa.issue_permit(conn, actor=admin, target=user, purpose="initial_bind")
    finally:
        conn.close()


def test_reset_executor_cannot_issue_rebind_permit(server_app, server_user, server_admin):
    """A06 / PRD §5.2：重置人不得随后签发重绑许可，否则职责分离只剩形式。

    单人环境会因此死锁——**这是设计要的结果**：PRD §5.2 明确"此时明确拒绝并指向
    §5.3 受控离线恢复，禁止临时自批、兼任"。所以这里同时断言"换一个人就能签"，
    证明拒绝的是自环而不是整个重绑通道。
    """
    _set_policy(mfa_mode="enforced")
    user, _password = server_user
    admin, _ = server_admin
    master_key = server_app[1]
    conn = _conn()
    try:
        # 先走完整绑定，才有可重置的因子
        token, _ = mfa.issue_permit(conn, actor=admin, target=user, purpose="initial_bind")
        permit_row = mfa.resolve_permit(conn, user=user, token=token, purpose="initial_bind")
        mfa.start_binding(conn, user=user, permit=permit_row, master_key=master_key)
        factor = mfa_dao.get_factor(conn, user.id)
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose="totp"
        )
        mfa.confirm_binding(
            conn,
            user=user,
            code=pyotp.TOTP(secret).now(),
            permit_id=permit_row.id,
            master_key=master_key,
        )
        mfa.reset_factor(conn, actor=admin, target=user)
        assert mfa_dao.get_factor(conn, user.id).reset_by == admin.id

        with pytest.raises(PermissionError):
            mfa.issue_permit(conn, actor=admin, target=user, purpose="rebind")

        # 换一名管理员就可以——拒绝的是"同一个人又删又发"
        from iims_server.core import auth as core_auth

        other = users_dao.create(
            conn, username="sec", password_record=core_auth.make_password_record("Sec123456")
        )
        token2, _row2 = mfa.issue_permit(conn, actor=other, target=user, purpose="rebind")
        assert token2
    finally:
        conn.close()


# ---------- 登录第二步 ----------


def test_bound_user_must_complete_second_factor(
    server_client, server_app, server_user, server_admin
):
    """A01：已绑定用户只给密码 → 进受限态，业务页一律拒绝。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    server_client.cookies.clear()

    resp = _login(server_client, user.username, password)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login/step-up")
    assert deps.SESSION_COOKIE not in resp.cookies

    # 只用**真实存在的 GET** 业务页：``/me/tokens`` 是 POST-only，
    # 拿它当"被拦截"的证据只会测到 405，把"受限态能不能进业务页"这件事漏掉。
    for path in ("/me", "/"):
        blocked = server_client.get(path, follow_redirects=False)
        assert blocked.status_code == 303, path
        assert blocked.headers["location"].endswith("/login"), path


def test_valid_totp_grants_session_and_old_challenge_cannot_be_reused(
    server_client, server_app, server_user, server_admin
):
    """MFA-03：成功后换发新会话；同一挑战不能二次兑换。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    server_client.cookies.clear()

    resp = _login(server_client, user.username, password)
    assert resp.headers["location"].endswith("/login/step-up")

    csrf = extract_csrf(server_client.get("/login/step-up").text)
    step_cookie = server_client.cookies.get(deps.STEPUP_COOKIE)
    code = _code(user.id, server_app[1])
    ok = server_client.post(
        "/login/step-up",
        data={"csrf_token": csrf, "code": code},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    assert deps.SESSION_COOKIE in ok.cookies
    assert server_client.get("/me").status_code == 200

    # 重放同一个挑战：把受限态 cookie 塞回去再提交，必须被拒
    server_client.cookies.set(deps.STEPUP_COOKIE, step_cookie)
    replay = server_client.post(
        "/login/step-up",
        data={"csrf_token": csrf, "code": code},
        follow_redirects=False,
    )
    assert replay.status_code == 303
    assert replay.headers["location"].endswith("/login")


def test_binding_code_cannot_be_reused_to_log_in(
    server_client, server_app, server_user, server_admin
):
    """绑定那一步消耗的时间步必须落库：否则"刚绑定完的码"能立刻换一个会话。

    绑定路径本身没有"消费时间步"的语义（行还是 ``pending``，``consume_totp_step``
    只认 ``active``），防线完全依赖 ``activate_binding`` 写入 ``last_used_step``。
    少了这条，攻击者只要拿到一次绑定确认的码，就能在同一个 30 秒窗口里再登录一次。
    """
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    # 用**当前**时间步的码确认绑定，随后立刻拿同一个码去登录
    _codes, binding_code = _bind_user(
        server_client, server_app[0], user, password, admin=admin, confirm_offset_steps=0
    )
    server_client.cookies.clear()

    resp = _login(server_client, user.username, password)
    assert resp.headers["location"].endswith("/login/step-up")

    csrf = extract_csrf(server_client.get("/login/step-up").text)
    reused = server_client.post(
        "/login/step-up",
        data={"csrf_token": csrf, "code": binding_code},
        follow_redirects=False,
    )
    assert reused.status_code == 200  # 原地重渲染，不发会话
    assert deps.SESSION_COOKIE not in reused.cookies
    assert "已使用" in reused.text


def test_totp_step_cannot_be_replayed(server_client, server_app, server_user, server_admin):
    """MFA-04：同一时间步的验证码只能兑换一次（原子消费）。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    server_client.cookies.clear()

    resp = _login(server_client, user.username, password)
    assert resp.headers["location"].endswith("/login/step-up")
    csrf = extract_csrf(server_client.get("/login/step-up").text)
    code = _code(user.id, server_app[1])

    first = server_client.post(
        "/login/step-up", data={"csrf_token": csrf, "code": code}, follow_redirects=False
    )
    assert deps.SESSION_COOKIE in first.cookies

    # 再走一次登录流程（新挑战），用**同一个**验证码：必须失败
    server_client.cookies.clear()
    _login(server_client, user.username, password)
    csrf = extract_csrf(server_client.get("/login/step-up").text)
    second = server_client.post(
        "/login/step-up", data={"csrf_token": csrf, "code": code}, follow_redirects=False
    )
    assert second.status_code == 200  # 原地重渲染
    assert deps.SESSION_COOKIE not in second.cookies
    assert "已使用" in second.text


def test_wrong_codes_lock_account_and_password_success_does_not_clear_it(
    server_client, server_app, server_user, server_admin
):
    """A03 + MFA-05：连续错误锁定；**密码正确不清零第二因子计数**。"""
    _set_policy(mfa_mode="enforced", mfa_account_max_failures="3")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    server_client.cookies.clear()

    _login(server_client, user.username, password)
    for _ in range(2):
        csrf = extract_csrf(server_client.get("/login/step-up").text)
        resp = server_client.post(
            "/login/step-up", data={"csrf_token": csrf, "code": "000000"}, follow_redirects=False
        )
        assert resp.status_code == 200

    # 中间插入一次**正确的密码**：不得清零第二因子失败计数
    server_client.cookies.clear()
    again = _login(server_client, user.username, password)
    assert again.headers["location"].endswith("/login/step-up"), "密码正确应仍进受限态"

    csrf = extract_csrf(server_client.get("/login/step-up").text)
    locked = server_client.post(
        "/login/step-up", data={"csrf_token": csrf, "code": "000000"}, follow_redirects=False
    )
    # 第三次失败达阈值 → 回登录页并锁定
    assert locked.status_code == 303
    assert locked.headers["location"].endswith("/login")

    conn = _conn()
    try:
        row = users_dao.get(conn, user.id)
        assert row.mfa_locked_until is not None
        assert row.locked_until is None  # **不是**密码锁
    finally:
        conn.close()

    # 锁定后即使密码正确也不放行
    server_client.cookies.clear()
    blocked = _login(server_client, user.username, password)
    assert blocked.status_code == 200
    assert "已锁定" in blocked.text


def test_account_lock_invalidates_other_challenges_and_blocks_verify(
    server_client, server_app, server_user, server_admin
):
    """P1-1：账号锁必须拦在验证入口，且锁定时作废该用户其他挑战。

    只锁当前挑战会让攻击者预建 N 个挑战，把一次账号锁变成 N 倍尝试。
    """
    _set_policy(mfa_mode="enforced", mfa_account_max_failures="3")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    master_key = server_app[1]

    conn = _conn()
    try:
        first = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_LOGIN,
            csrf_token="csrf-first",
            ttl_minutes=5,
        )
        other = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_LOGIN,
            csrf_token="csrf-other",
            ttl_minutes=5,
        )
        current = users_dao.get(conn, user.id)
        result = None
        for _ in range(3):
            result = mfa.verify_factor(
                conn,
                user=current,
                challenge=first,
                code="000000",
                master_key=master_key,
            )
        assert result is not None and result.locked is True
        # 锁定事务把该用户其他挑战一起删掉，旧 cookie 不能再换出验证机会
        assert mfa_dao.get_challenge(conn, other.id) is None

        # 即使攻击者绕过删除、直接造一个新挑战，验证入口也必须按锁定拒绝
        late = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_LOGIN,
            csrf_token="csrf-late",
            ttl_minutes=5,
        )
        blocked = mfa.verify_factor(
            conn,
            user=current,
            challenge=late,
            code=_code(user.id, master_key),
            master_key=master_key,
        )
        assert blocked.ok is False
        assert "锁定" in blocked.reason
    finally:
        conn.close()


def test_permit_ttl_is_clamped(server_app):
    """P3-2：许可 TTL 虽无页面写入，库值被写成 0/超大时也要夹到安全区间。"""
    conn = _conn()
    try:
        _set_policy(mfa_permit_ttl_minutes="0")
        assert mfa.policy(conn).permit_ttl_minutes == 5
        _set_policy(mfa_permit_ttl_minutes="9999")
        assert mfa.policy(conn).permit_ttl_minutes == 120
    finally:
        conn.close()


def test_clear_failures_reports_active_lock(server_user):
    """P3-3：解锁是显式可审计事件，只有仍有效的锁才算“本次解锁”。"""
    from datetime import datetime, timedelta

    user, _password = server_user
    conn = _conn()
    try:
        conn.execute(
            "UPDATE user SET mfa_locked_until = ? WHERE id = ?",
            (
                (datetime.now().astimezone() + timedelta(minutes=5)).isoformat(),
                user.id,
            ),
        )
        conn.commit()
        assert mfa_dao.clear_failures(conn, user.id) is True
        assert mfa_dao.clear_failures(conn, user.id) is False
    finally:
        conn.close()


def test_recovery_code_is_single_use(server_client, server_app, server_user, server_admin):
    """A03：恢复码原子单次消费。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    codes, _binding_code = _bind_user(
        server_client, server_app[0], user, password, admin=admin
    )
    server_client.cookies.clear()

    _login(server_client, user.username, password)
    csrf = extract_csrf(server_client.get("/login/step-up").text)
    first = server_client.post(
        "/login/step-up", data={"csrf_token": csrf, "code": codes[0]}, follow_redirects=False
    )
    assert deps.SESSION_COOKIE in first.cookies

    server_client.cookies.clear()
    _login(server_client, user.username, password)
    csrf = extract_csrf(server_client.get("/login/step-up").text)
    second = server_client.post(
        "/login/step-up", data={"csrf_token": csrf, "code": codes[0]}, follow_redirects=False
    )
    assert second.status_code == 200
    assert deps.SESSION_COOKIE not in second.cookies


def test_recovery_regeneration_rotates_sessions_tokens_and_version(
    server_client, server_app, server_user, server_admin
):
    """A04/A07：重发恢复码必须吊销旧会话与 Token、提升版本并换发新会话。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    _bind_user(server_client, server_app[0], user, password, admin=admin)
    master_key = server_app[1]

    conn = _conn()
    try:
        before = users_dao.get(conn, user.id).credential_version
        old_session = sessions_dao.create(conn, user_id=user.id, ttl_hours=12)
        old_token = api_tokens.issue(conn, user.id, "旧令牌")
    finally:
        conn.close()

    csrf = extract_csrf(server_client.get("/me").text)
    resp = server_client.post(
        "/me/mfa/recovery",
        data={
            "current_password": password,
            "code": _code(user.id, master_key, offset_steps=1),
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    assert "恢复码已重新生成" in resp.text
    assert deps.SESSION_COOKIE in resp.cookies

    conn = _conn()
    try:
        assert sessions_dao.get(conn, old_session.id).revoked is True
        assert api_tokens.authenticate(conn, old_token["token"]) is None
        assert users_dao.get(conn, user.id).credential_version == before + 1
    finally:
        conn.close()
    # 换发的新会话可用（旧会话已全吊销）
    assert server_client.get("/me").status_code == 200


# ---------- 加密边界 ----------


def test_user_aad_rejects_cross_user_and_cross_purpose():
    """A05：换用户 / 换用途都解不开同一份密文。"""
    key = core_secrets.generate_key()
    token = secretstore.encrypt_user_secret(
        "JBSWY3DPEHPK3PXP", key, user_id="u1", purpose="totp"
    )
    assert (
        secretstore.decrypt_user_secret(token, key, user_id="u1", purpose="totp")
        == "JBSWY3DPEHPK3PXP"
    )
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_user_secret(token, key, user_id="u2", purpose="totp")
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_user_secret(token, key, user_id="u1", purpose="other")


def test_totp_window_is_fixed_and_rejects_outside():
    """窗口固定前后各一步；超出即拒绝（且不提供放宽入口）。"""
    secret = totp.generate_secret()
    from datetime import datetime, timedelta

    moment = datetime.now().astimezone()
    code_now = pyotp.TOTP(secret).at(moment)
    assert totp.verify(secret, code_now, now=moment) is not None
    # 两个时间步之前的码（-60s）不在窗口内
    old = pyotp.TOTP(secret).at(moment - timedelta(seconds=60))
    assert totp.verify(secret, old, now=moment) is None


# ---------- 凭据吊销 ----------


def test_forced_password_change_revokes_sessions_and_tokens(server_client, server_app):
    """P2-3：受限态首登改密必须吊销旧密码会话/Token（与 /me 改密同口径）。"""
    _set_policy(mfa_mode="enforced")
    conn = _conn()
    try:
        user = users_dao.create(
            conn,
            username="forced-change",
            password_record=core_auth.make_password_record("Temp123456"),
            must_change_password=True,
        )
        old_session = sessions_dao.create(conn, user_id=user.id, ttl_hours=12)
        old_token = api_tokens.issue(conn, user.id, "旧令牌")
    finally:
        conn.close()

    resp = _login(server_client, user.username, "Temp123456")
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login/step-up/password")
    csrf = extract_csrf(server_client.get("/login/step-up/password").text)
    changed = server_client.post(
        "/login/step-up/password",
        data={
            "current_password": "Temp123456",
            "new_password": "NewSecret123",
            "confirm_password": "NewSecret123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert changed.headers["location"].endswith("/login/step-up/bind")

    conn = _conn()
    try:
        assert sessions_dao.get(conn, old_session.id).revoked is True
        assert api_tokens.authenticate(conn, old_token["token"]) is None
        assert users_dao.get(conn, user.id).must_change_password is False
    finally:
        conn.close()


def test_binding_revokes_existing_sessions_and_tokens(
    server_client, server_app, server_user, server_admin
):
    """A04/A07：首次绑定即提升凭据版本，旧会话与旧令牌立即失效。

    **必须走路由**：早先这版在测试体里手动调 ``revoke_all_for_user``，那样断言的
    只是"我调了它所以它生效了"——即使路由忘了吊销，测试照样全绿。现在只负责
    预先埋好旧凭据，吊销与否完全由被测代码决定。
    """
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    conn = _conn()
    try:
        old_session = sessions_dao.create(conn, user_id=user.id, ttl_hours=12)
        old_token = api_tokens.issue(conn, user.id, "旧令牌")
    finally:
        conn.close()

    _bind_user(server_client, server_app[0], user, password, admin=admin)

    conn = _conn()
    try:
        assert sessions_dao.get(conn, old_session.id).revoked is True
        assert api_tokens.authenticate(conn, old_token["token"]) is None
        # 新会话是吊销**之后**才签发的，必须仍然可用
        assert server_client.get("/me").status_code == 200
        refreshed = users_dao.get(conn, user.id)
        assert refreshed.credential_version == user.credential_version + 1
    finally:
        conn.close()


def test_reset_puts_user_into_rebind_state_not_password_only(server_app, server_user, server_admin):
    """A07：重置后是"待重绑"，**不退化为**"仅密码可登录"。"""
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    master_key = server_app[1]
    conn = _conn()
    try:
        token, _row = mfa.issue_permit(conn, actor=admin, target=user, purpose="initial_bind")
        permit_row = mfa.resolve_permit(conn, user=user, token=token, purpose="initial_bind")
        mfa.start_binding(conn, user=user, permit=permit_row, master_key=master_key)
        factor = mfa_dao.get_factor(conn, user.id)
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose="totp"
        )
        mfa.confirm_binding(
            conn, user=user, code=pyotp.TOTP(secret).now(),
            permit_id=permit_row.id, master_key=master_key,
        )
        # 重置前留下一个旧挑战：重置必须在同一事务里把它作废
        stale = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_LOGIN,
            csrf_token="stale-reset",
            ttl_minutes=5,
        )
        mfa.reset_factor(conn, actor=admin, target=user)
        assert mfa_dao.get_challenge(conn, stale.id) is None
        assert mfa_dao.get_factor(conn, user.id).state == "reset"
        assert mfa.login_requirement(conn, users_dao.get(conn, user.id)) == mfa.REQUIRE_BIND
    finally:
        conn.close()


def test_binding_revokes_other_challenges_but_keeps_current(server_app, server_user, server_admin):
    """P2-2：首次绑定撤销其他受限挑战；当前挑战留给路由消费。"""
    _set_policy(mfa_mode="enforced")
    user, _password = server_user
    admin, _ = server_admin
    master_key = server_app[1]
    conn = _conn()
    try:
        token, _row = mfa.issue_permit(conn, actor=admin, target=user, purpose="initial_bind")
        permit_row = mfa.resolve_permit(conn, user=user, token=token, purpose="initial_bind")
        mfa.start_binding(conn, user=user, permit=permit_row, master_key=master_key)
        factor = mfa_dao.get_factor(conn, user.id)
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose="totp"
        )
        current = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_BIND,
            csrf_token="current-bind",
            ttl_minutes=5,
        )
        other = mfa_dao.create_challenge(
            conn,
            user_id=user.id,
            purpose=mfa_dao.PURPOSE_LOGIN,
            csrf_token="other-bind",
            ttl_minutes=5,
        )
        mfa.confirm_binding(
            conn,
            user=user,
            code=pyotp.TOTP(secret).now(),
            permit_id=permit_row.id,
            master_key=master_key,
            challenge_id=current.id,
        )
        assert mfa_dao.get_challenge(conn, current.id) is not None
        assert mfa_dao.get_challenge(conn, other.id) is None
    finally:
        conn.close()


def test_reset_refuses_self(server_app, server_user):
    user, _ = server_user
    conn = _conn()
    try:
        with pytest.raises(PermissionError):
            mfa.reset_factor(conn, actor=user, target=user)
    finally:
        conn.close()


def test_self_service_rebind_requires_password_and_current_factor(
    server_client, server_app, server_user, server_admin
):
    """PRD §4.3 第 2 条：自助换绑的门槛是"当前密码 + 当前因子"，不是管理员许可。

    这条用例的两个失败分支都要真的试一遍——只看成功分支，无法区分"校验生效"和
    "根本没校验"。最后一次成功提交顺带钉住：自助许可确实进了确认步骤（否则会停在
    "绑定许可不可用"）。
    """
    _set_policy(mfa_mode="enforced")
    user, password = server_user
    admin, _ = server_admin
    master_key = server_app[1]
    _bind_user(server_client, server_app[0], user, password, admin=admin)

    page = server_client.get("/me")
    assert page.status_code == 200
    csrf = extract_csrf(page.text)

    def submit(pwd: str, code: str):
        return server_client.post(
            "/me/mfa/rebind",
            data={"csrf_token": csrf, "password": pwd, "code": code},
            follow_redirects=False,
        )

    # ① 密码错：不签发许可，原地 200 重渲染
    denied = submit("肯定不是正确密码", _code(user.id, master_key))
    assert denied.status_code == 200
    assert "密码不正确" in denied.text
    conn = _conn()
    try:
        assert not _has_open_permit(conn, user.id, "rebind")
    finally:
        conn.close()

    # ② 密码对、验证码错：同样不签发
    denied = submit(password, "000000")
    assert denied.status_code == 200
    conn = _conn()
    try:
        assert not _has_open_permit(conn, user.id, "rebind")
    finally:
        conn.close()

    # ③ 两者都对：签发自助许可并进入绑定页
    ok = submit(password, _code(user.id, master_key))
    assert ok.status_code == 303, ok.text
    assert ok.headers["location"].endswith("/login/step-up/bind")
    conn = _conn()
    try:
        assert _has_open_permit(conn, user.id, "rebind")
    finally:
        conn.close()


def test_bind_started_detail_keys_are_identical_on_both_paths():
    """``mfa_bind_started`` 的 detail 键集合必须在**两条路径上完全一致**。

    两条路径是"本人提交管理员许可（首次绑定）"与"自助换绑"。前者写
    ``self_service=False``、后者写 ``True``——取值不同，**键必须相同**。

    为什么值得一条专门的用例：这条约束不在任何函数签名里，只在两处 ``audit_dao.record``
    的 ``detail=`` 字面量里。将来有人给自助路径"顺手多加一个键"（比如 ``factor_id``），
    导出与检索就会在首次绑定的行上拿到 ``KeyError``，而所有功能测试都是绿的。

    这里用**源码级**核对而不是跑流程：跑流程只能覆盖到其中一条（另一条要么需要
    受限态、要么需要管理员会话，与"键一致"这个性质无关），而这条性质对两处字面量
    是**静态成立的**，用 AST 读出来反而更直接、更快、更不会误报。
    """
    import ast
    from pathlib import Path

    source = Path(__file__).resolve().parents[1] / "iims_server/web/routes_home.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))

    found: list[set[str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "record"):
            continue
        kwargs = {kw.arg: kw.value for kw in node.keywords}
        action = kwargs.get("action")
        if not (isinstance(action, ast.Constant) and action.value == "mfa_bind_started"):
            continue
        detail = kwargs.get("detail")
        assert isinstance(detail, ast.Dict), "mfa_bind_started 的 detail 应是字面量字典"
        found.append({k.value for k in detail.keys if isinstance(k, ast.Constant)})

    assert len(found) == 2, f"预期两处 mfa_bind_started（首次绑定 / 自助换绑），实际 {len(found)}"
    assert found[0] == found[1], f"两条路径的 detail 键不一致：{found}"
    assert found[0] == {"purpose", "self_service"}, found[0]


def test_self_service_rebind_refused_when_factor_not_active(
    server_app, server_user, server_admin
):
    """从未绑定/已被重置的账号不能自助发钥匙，必须走管理员签发。"""
    user, _ = server_user
    admin, _ = server_admin
    conn = _conn()
    try:
        with pytest.raises(PermissionError):
            mfa.issue_self_service_permit(conn, user=user)
        mfa.reset_factor(conn, actor=admin, target=user)
        fresh = users_dao.get(conn, user.id)
        with pytest.raises(PermissionError):
            mfa.issue_self_service_permit(conn, user=fresh)
    finally:
        conn.close()


def _has_open_permit(conn, user_id: str, purpose: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM mfa_bind_permit WHERE user_id = ? AND purpose = ? "
        "AND consumed_at IS NULL",
        (user_id, purpose),
    ).fetchone()
    return row is not None
