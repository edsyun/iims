"""服务端认证：用户名规范化、密码策略、登录（含锁定）、fail-closed、令牌签名。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

# iims_server.auth 依赖 itsdangerous（server extra）：桌面端的 .venv 没装，
# 所以在没有 server extra 的环境里整模块跳过，而不是让 pytest -q 整体失败。
pytest.importorskip("itsdangerous")

from iims_server import auth as server_auth  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402


def _make_user(conn, username="alice", password="Secret123456", **kwargs):
    return users_dao.create(
        conn,
        username=username,
        password_record=server_auth.make_password_record(password, min_length=10),
        **kwargs,
    )


# ---------- 用户名与密码策略 ----------

def test_normalize_username_lowercases_and_strips():
    assert server_auth.normalize_username("  Alice ") == "alice"


@pytest.mark.parametrize("bad", ["", "ab", "a" * 33, "has space", "1", "中文名", "-leading"])
def test_validate_username_rejects_bad(bad):
    with pytest.raises(server_auth.UsernameError):
        server_auth.validate_username(bad)


@pytest.mark.parametrize("ok", ["abc", "alice", "a.b_c-d", "user01", "a" * 32])
def test_validate_username_accepts_good(ok):
    assert server_auth.validate_username(ok) == ok


def test_password_policy_errors_explains_each_rule():
    assert server_auth.password_policy_errors("short1", min_length=10) == [
        "密码至少 10 位"
    ]
    errors = server_auth.password_policy_errors("onlylettersx", min_length=10)
    assert errors == ["密码必须同时包含字母与数字"]
    assert server_auth.password_policy_errors("Secret123456", min_length=10) == []
    assert server_auth.password_policy_errors(" Secret12345 ", min_length=10) == [
        "密码首尾不能有空格"
    ]


def test_make_password_record_enforces_policy():
    with pytest.raises(server_auth.PasswordPolicyError):
        server_auth.make_password_record("weak", min_length=10)
    record = server_auth.make_password_record("Secret123456", min_length=10)
    assert set(record) == {"version", "algorithm", "iterations", "salt", "hash"}


def test_make_password_record_can_skip_letter_digit_rule():
    """策略可配（规格 U4）：关掉复杂度要求后只校验长度。"""
    record = server_auth.make_password_record(
        "aaaaaaaaaa", min_length=10, require_letter_digit=False
    )
    assert record["algorithm"] == "pbkdf2_sha256"


def test_password_policy_defaults_come_from_settings_defaults(monkeypatch):
    """默认值只能有一个来源：``settings_dao.DEFAULTS`` 一改，未显式传参的策略就跟着改。

    Task 15（管理员建号）与 Task 14（/me 改密码）都显式传 ``settings_dao.get_int/get_bool``；
    但只要漏传一处，策略就会静默退回写死的 10 位——运维按规格 U4 把下限调大后，
    这条路径仍然放行短密码，且没有任何报错。所以默认值必须是"读 DEFAULTS 现值"。
    """
    monkeypatch.setitem(settings_dao.DEFAULTS, "password_min_length", "12")
    monkeypatch.setitem(settings_dao.DEFAULTS, "password_require_letter_digit", "0")
    assert server_auth.password_policy_errors("short1") == ["密码至少 12 位"]
    # 12 位纯字母：按新的默认值（长度 12、不要求字母数字混合）应当通过
    assert server_auth.password_policy_errors("a" * 12) == []
    assert server_auth.make_password_record("a" * 12)["algorithm"] == "pbkdf2_sha256"
    # 显式传参仍然优先于默认值（Task 14/15 的调用形态）
    assert server_auth.password_policy_errors(
        "short1", min_length=6, require_letter_digit=False
    ) == []


# ---------- 登录 ----------

def test_authenticate_success_updates_last_login(server_conn):
    user = _make_user(server_conn)
    base = datetime(2026, 9, 14, 10, 0, 0)
    authenticated = server_auth.authenticate(
        server_conn, "alice", "Secret123456", now=base
    )
    assert authenticated.id == user.id
    assert users_dao.get(server_conn, user.id).last_login_at is not None


def test_authenticate_accepts_case_insensitive_username(server_conn):
    _make_user(server_conn)
    assert server_auth.authenticate(server_conn, " ALICE ", "Secret123456").username == "alice"


def test_authenticate_wrong_password_raises_and_counts(server_conn):
    user = _make_user(server_conn)
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate(server_conn, "alice", "wrong-password")
    assert users_dao.get(server_conn, user.id).failed_attempts == 1


def test_authenticate_accepts_verified_email_login(server_conn):
    """邮箱兜底只在用户名未命中时生效，且按已核验邮箱命中同一账号。"""
    user = _make_user(server_conn)
    users_dao.set_email(server_conn, user.id, "alice@example.com")
    users_dao.mark_email_verified(server_conn, user.id)
    assert (
        server_auth.authenticate(
            server_conn, "  ALICE@EXAMPLE.COM ", "Secret123456"
        ).id
        == user.id
    )


def test_authenticate_email_login_requires_verified_email(server_conn):
    """未核验邮箱不是登录标识：必须回到统一失败，且不推进失败计数。"""
    user = _make_user(server_conn)
    users_dao.set_email(server_conn, user.id, "alice@example.com")
    with pytest.raises(server_auth.InvalidCredentials) as excinfo:
        server_auth.authenticate(server_conn, "alice@example.com", "Secret123456")
    assert str(excinfo.value) == "用户名或密码错误"
    assert users_dao.get(server_conn, user.id).failed_attempts == 0


def test_authenticate_verified_email_wrong_password_counts(server_conn):
    """邮箱命中但密码错，失败计数与用户名登录完全同路。"""
    user = _make_user(server_conn)
    users_dao.set_email(server_conn, user.id, "alice@example.com")
    users_dao.mark_email_verified(server_conn, user.id)
    with pytest.raises(server_auth.InvalidCredentials) as excinfo:
        server_auth.authenticate(server_conn, "alice@example.com", "wrong-password")
    assert str(excinfo.value) == "用户名或密码错误"
    assert users_dao.get(server_conn, user.id).failed_attempts == 1


def test_email_login_failures_each_run_one_password_derivation(server_conn, monkeypatch):
    """用户名与邮箱都未命中、邮箱未核验、邮箱密码错，都只做一次同代价派生。

    A3（auth 计时护栏）尚未合入；这里先钉调用次数。A3 合入后应把本用例
    扩展为真实墙钟计时对比，覆盖本条注释引用的场景。
    """
    user = _make_user(server_conn)
    users_dao.set_email(server_conn, user.id, "alice@example.com")
    original = core_auth.verify_password_record
    calls: list[str] = []

    def counted(candidate: str, record: dict) -> bool:
        calls.append(candidate)
        return original(candidate, record)

    monkeypatch.setattr(core_auth, "verify_password_record", counted)
    identifiers = (
        "nobody",
        "nobody@example.com",
        "alice@example.com",  # 已绑定但未核验
    )
    for identifier in identifiers:
        with pytest.raises(server_auth.InvalidCredentials):
            server_auth.authenticate(server_conn, identifier, "wrong-password")
    assert calls == ["wrong-password"] * len(identifiers)

    users_dao.mark_email_verified(server_conn, user.id)
    calls.clear()
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate(server_conn, "alice@example.com", "wrong-password")
    assert calls == ["wrong-password"]


def test_authenticate_locks_after_threshold(server_conn):
    _user = _make_user(server_conn)
    base = datetime(2026, 9, 14, 10, 0, 0)
    for index in range(5):
        with pytest.raises(server_auth.InvalidCredentials):
            server_auth.authenticate(
                server_conn, "alice", "wrong", now=base + timedelta(seconds=index)
            )
    # 第 6 次（即使密码正确）应该报"已锁定"
    with pytest.raises(server_auth.AccountLocked) as excinfo:
        server_auth.authenticate(server_conn, "alice", "Secret123456", now=base)
    assert "锁定" in str(excinfo.value)


def test_lock_message_carries_unlock_time(server_conn):
    user = _make_user(server_conn)
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        with pytest.raises(server_auth.InvalidCredentials):
            server_auth.authenticate(server_conn, "alice", "wrong", now=base)
    with pytest.raises(server_auth.AccountLocked) as excinfo:
        server_auth.authenticate(server_conn, "alice", "Secret123456", now=base)
    assert users_dao.get(server_conn, user.id).locked_until in str(excinfo.value)


def test_login_succeeds_again_after_lock_expires(server_conn):
    user = _make_user(server_conn)
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        with pytest.raises(server_auth.InvalidCredentials):
            server_auth.authenticate(server_conn, "alice", "wrong", now=base)
    assert (
        server_auth.authenticate(
            server_conn, "alice", "Secret123456", now=base + timedelta(minutes=16)
        ).id
        == user.id
    )


def test_authenticate_disabled_account(server_conn):
    user = _make_user(server_conn)
    users_dao.set_enabled(server_conn, user.id, False)
    with pytest.raises(server_auth.AccountDisabled):
        server_auth.authenticate(server_conn, "alice", "Secret123456")


def test_unknown_user_error_matches_wrong_password_error(server_conn):
    """不区分"用户不存在"与"密码错"——否则等于送了个用户名枚举接口。"""
    _make_user(server_conn)
    with pytest.raises(server_auth.InvalidCredentials) as unknown:
        server_auth.authenticate(server_conn, "nobody", "whatever123")
    with pytest.raises(server_auth.InvalidCredentials) as wrong:
        server_auth.authenticate(server_conn, "alice", "whatever123")
    assert str(unknown.value) == str(wrong.value)


def test_corrupt_password_record_fails_closed(server_conn):
    """服务端与桌面端相反：记录坏了 = 拒绝登录（桌面端是放行）。"""
    user = users_dao.create(
        server_conn, username="alice", password_record={"algorithm": "broken"}
    )
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate(server_conn, "alice", "Secret123456")
    assert server_conn is not None and user.id


def test_unparsable_password_record_also_fails_closed(server_conn):
    """连 JSON 都不是的 ``password_json`` 同样 fail-closed，而不是 500。

    上面那条只钉了"能解析、算法不对"的坏记录；这种坏记录在 ``User.from_row`` 的
    ``json.loads`` 就炸（``JSONDecodeError`` ⊂ ``ValueError``），登录路径会变成 500——
    既不是 fail-closed 的语义，也不该让库里的坏行决定登录接口的返回码。
    """
    user = _make_user(server_conn)
    server_conn.execute(
        "UPDATE user SET password_json = '{not json' WHERE id = ?", (user.id,)
    )
    with pytest.raises(server_auth.InvalidCredentials) as excinfo:
        server_auth.authenticate(server_conn, "alice", "Secret123456")
    # 措辞必须与"用户不存在/密码错"完全一致，否则坏行本身成了枚举信号
    assert str(excinfo.value) == "用户名或密码错误"


# ---------- 会话令牌 ----------

def test_session_token_roundtrip():
    key = server_auth.generate_master_key()
    token = server_auth.sign_session_id("sid-123", key)
    assert server_auth.unsign_session_id(token, key, max_age_seconds=3600) == "sid-123"


def test_session_token_rejects_tampering_and_wrong_key():
    key = server_auth.generate_master_key()
    token = server_auth.sign_session_id("sid-123", key)
    assert server_auth.unsign_session_id(token + "x", key, max_age_seconds=3600) is None
    other = server_auth.generate_master_key()
    assert server_auth.unsign_session_id(token, other, max_age_seconds=3600) is None


def test_session_token_rejects_expired():
    key = server_auth.generate_master_key()
    token = server_auth.sign_session_id("sid-123", key)
    assert server_auth.unsign_session_id(token, key, max_age_seconds=-1) is None


def test_signing_key_is_derived_not_the_master_key():
    """同一把密钥不跨用途：签名密钥必须是派生出来的，不能直接用主密钥。"""
    key = server_auth.generate_master_key()
    assert server_auth.signing_key(key) != key
    assert server_auth.signing_key(key) == server_auth.signing_key(key)


def test_csrf_tokens_match_constant_time():
    assert server_auth.csrf_matches("abc", "abc") is True
    assert server_auth.csrf_matches("abc", "abd") is False
    assert server_auth.csrf_matches("", "") is False  # 空 token 一律不通过
