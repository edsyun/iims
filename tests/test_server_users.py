"""用户 DAO 与全局设置：往返、唯一性、失败计数与锁定、级联删除、设置默认值。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from iims_server.core import auth
from iims_server.dao import settings as settings_dao
from iims_server.dao import users as users_dao
from iims_server.models import SessionRow, User, now_text, parse_text


def _record(password: str = "Secret123456") -> dict:
    return auth.make_password_record(password)


def test_create_and_get_roundtrip(server_conn):
    created = users_dao.create(
        server_conn, username="alice", password_record=_record(), display_name="爱丽丝"
    )
    assert created.id and created.is_superadmin is False
    fetched = users_dao.get(server_conn, created.id)
    assert fetched is not None
    assert fetched.username == "alice" and fetched.display_name == "爱丽丝"
    assert auth.verify_password_record("Secret123456", fetched.password) is True


def test_create_first_superadmin(server_conn):
    user = users_dao.create(
        server_conn, username="root", password_record=_record(), is_superadmin=True
    )
    assert users_dao.get(server_conn, user.id).is_superadmin is True


def test_user_repr_does_not_leak_password():
    """``repr(user)`` 绝不带密码记录——"密码/密文绝不进日志"是硬边界（AGENTS §2 第 7 条）。

    没有这条，将来谁写 ``logger.info(user)`` 就把 PBKDF2 记录打进日志了（dataclass 默认把
    所有字段打进 repr）。用假记录，不烧一次 PBKDF2；断言用 ``password={`` 而不是
    ``password=``——后者会被 ``must_change_password=False`` 命中，是恒真的假断言。
    """
    user = User(id="u1", username="alice", display_name="", password={"hash": "SENSITIVE"})
    text = repr(user)
    assert "SENSITIVE" not in text
    assert "password={" not in text


def test_session_row_repr_does_not_leak_csrf_token():
    """``repr(session)`` 绝不带 CSRF token——它和密码一样是**凭据材料**（同一条硬边界）。

    会话 ``id`` 刻意**保留**在 repr 里：它只是数据库主键，真正的凭据是"签名后的 cookie"，
    没有主密钥伪造不出来；藏起来反而让排障时对不上号。
    """
    session = SessionRow(
        id="s1", user_id="u1", csrf_token="CSRF-SENSITIVE", expires_at=now_text()
    )
    text = repr(session)
    assert "CSRF-SENSITIVE" not in text
    assert "csrf_token=" not in text
    assert "s1" in text  # id 不是凭据，保留可读（见 docstring）


def test_create_duplicate_username_raises(server_conn):
    users_dao.create(server_conn, username="alice", password_record=_record())
    with pytest.raises(users_dao.UserExistsError):
        users_dao.create(server_conn, username="alice", password_record=_record())


def test_get_by_username_and_missing(server_conn):
    users_dao.create(server_conn, username="bob", password_record=_record())
    assert users_dao.get_by_username(server_conn, "bob").username == "bob"
    assert users_dao.get_by_username(server_conn, "nobody") is None
    assert users_dao.get(server_conn, "no-such-id") is None


def test_list_all_is_sorted_by_username(server_conn):
    for name in ("carol", "alice", "bob"):
        users_dao.create(server_conn, username=name, password_record=_record())
    assert [u.username for u in users_dao.list_all(server_conn)] == ["alice", "bob", "carol"]
    assert users_dao.count(server_conn) == 3


def test_set_enabled_toggles_and_reports_hit(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    assert users_dao.set_enabled(server_conn, user.id, False) is True
    assert users_dao.get(server_conn, user.id).enabled is False
    assert users_dao.set_enabled(server_conn, "no-such-id", False) is False


def test_set_password_replaces_record(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record("old-pass-1"))
    users_dao.set_password(server_conn, user.id, _record("new-pass-1"), must_change_password=True)
    fetched = users_dao.get(server_conn, user.id)
    assert auth.verify_password_record("new-pass-1", fetched.password) is True
    assert auth.verify_password_record("old-pass-1", fetched.password) is False
    assert fetched.must_change_password is True


def test_register_failure_locks_after_threshold(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    for index in range(4):
        updated = users_dao.register_failure(
            server_conn, user.id, threshold=5, lock_minutes=15, now=base + timedelta(minutes=index)
        )
        assert updated.is_locked(base + timedelta(minutes=index)) is False
    locked = users_dao.register_failure(
        server_conn, user.id, threshold=5, lock_minutes=15, now=base + timedelta(minutes=5)
    )
    assert locked.is_locked(base + timedelta(minutes=5)) is True
    assert locked.locked_until == now_text(base + timedelta(minutes=20))


def test_lock_counter_resets_when_locking(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    assert users_dao.get(server_conn, user.id).failed_attempts == 0


def test_lock_expires(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    fetched = users_dao.get(server_conn, user.id)
    assert fetched.is_locked(base + timedelta(minutes=14)) is True
    assert fetched.is_locked(base + timedelta(minutes=16)) is False  # 锁定自动过期


def test_register_success_clears_failures_and_unlocks(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    users_dao.register_success(server_conn, user.id, now=base + timedelta(minutes=1))
    fetched = users_dao.get(server_conn, user.id)
    assert fetched.failed_attempts == 0 and fetched.locked_until is None
    assert fetched.last_login_at == now_text(base + timedelta(minutes=1))


def test_delete_cascades_memberships_and_sessions(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    server_conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) VALUES (?,?,?,?)",
        (user.id, "p-0001", "viewer", "2026-09-14T00:00:00"),
    )
    server_conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) VALUES (?,?,?,?,?)",
        ("s1", user.id, "csrf", "2030-01-01T00:00:00", "2026-09-14T00:00:00"),
    )
    assert users_dao.delete(server_conn, user.id) is True
    assert server_conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 0
    assert server_conn.execute("SELECT COUNT(*) AS c FROM session").fetchone()["c"] == 0
    assert users_dao.delete(server_conn, "no-such-id") is False


# ---------- 时间口径：naive 入参不得让比较炸掉 ----------

def test_naive_now_stores_offset_and_survives_default_compare(server_conn):
    """用 naive ``now`` 写库后，``is_locked()`` 与默认（aware）的"现在"比较必须返回 bool。

    调用方传 naive 是常态（本文件的锁定用例自己就传 naive）。若 ``now_text`` 原样保留
    "没有偏移"的字符串，读取端再与 ``datetime.now().astimezone()`` 比就抛
    ``TypeError: can't compare offset-naive and offset-aware datetimes``——登录流程直接 500。
    """
    base = (datetime.now().astimezone() + timedelta(minutes=1)).replace(tzinfo=None)  # naive 未来
    user = users_dao.create(server_conn, username="alice", password_record=_record(), now=base)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    fetched = users_dao.get(server_conn, user.id)
    assert fetched.is_locked() is True  # 不传 now：与 aware 的"现在"比较
    assert fetched.can_login() is False
    assert fetched.is_locked(base + timedelta(minutes=16)) is False  # naive 入参同样可比
    assert parse_text(fetched.locked_until).tzinfo is not None  # 存储口径一律带偏移


def test_session_is_expired_survives_naive_and_legacy_rows(server_conn):
    """会话行：naive ``now`` 写入的、以及历史遗留的"无偏移"字符串，都不能让比较崩。"""
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    later = (datetime.now().astimezone() + timedelta(days=1)).replace(tzinfo=None)
    server_conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) VALUES (?,?,?,?,?)",
        ("s1", user.id, "csrf", now_text(later), now_text(later)),
    )
    # 历史遗留行：直接写不带偏移的文本（旧版本/手写 SQL 的形态）
    server_conn.execute(
        "INSERT INTO session(id, user_id, csrf_token, expires_at, created_at) VALUES (?,?,?,?,?)",
        ("s2", user.id, "csrf", "2030-01-01T00:00:00", "2026-09-14T00:00:00"),
    )
    naive_written = SessionRow.from_row(
        server_conn.execute("SELECT * FROM session WHERE id='s1'").fetchone()
    )
    legacy = SessionRow.from_row(
        server_conn.execute("SELECT * FROM session WHERE id='s2'").fetchone()
    )
    assert naive_written.is_expired() is False
    assert legacy.is_expired() is False
    assert naive_written.is_expired(later + timedelta(days=1)) is True  # naive 入参同样可比
    assert parse_text(naive_written.expires_at).tzinfo is not None
    assert parse_text(legacy.expires_at).tzinfo is not None


# ---------- 全局设置 ----------

def test_settings_defaults_when_unset(server_conn):
    """规格 §15 的未决项就是这些默认值；改动它们等于改行为，要被用例挡住。"""
    assert settings_dao.get(server_conn, "session_hours") == "12"
    assert settings_dao.get_int(server_conn, "session_hours") == 12
    assert settings_dao.get_int(server_conn, "retention_days") == 365
    assert settings_dao.get_int(server_conn, "login_max_failures") == 5
    assert settings_dao.get_int(server_conn, "login_lock_minutes") == 15
    assert settings_dao.get_int(server_conn, "password_min_length") == 10
    assert settings_dao.get_bool(server_conn, "password_require_letter_digit") is True
    assert settings_dao.get(server_conn, "timezone") == "Asia/Shanghai"


def test_settings_set_overrides_default(server_conn):
    settings_dao.set(server_conn, "session_hours", "8")
    assert settings_dao.get_int(server_conn, "session_hours") == 8
    assert settings_dao.all(server_conn)["session_hours"] == "8"


def test_settings_unknown_key_raises(server_conn):
    """拼错键名必须立刻炸，而不是静默返回空串。"""
    with pytest.raises(KeyError):
        settings_dao.get(server_conn, "sessoin_hours")


def test_settings_all_merges_defaults(server_conn):
    values = settings_dao.all(server_conn)
    assert values["timezone"] == "Asia/Shanghai"
    assert set(values) == set(settings_dao.DEFAULTS)


# ---------- 评审补的语义用例（此前只测了 get，没测 set 的未知键等） ----------


def test_set_password_clears_failures_and_lock(server_conn):
    """管理员重置密码就该把锁一起解开——原来只测了密码被换掉，没测这一条。"""
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    assert users_dao.get(server_conn, user.id).is_locked(base) is True

    assert users_dao.set_password(server_conn, user.id, _record("brand-new-1")) is True
    refreshed = users_dao.get(server_conn, user.id)
    assert refreshed.failed_attempts == 0 and refreshed.locked_until is None
    assert refreshed.is_locked(base) is False


def test_set_password_reports_miss(server_conn):
    assert users_dao.set_password(server_conn, "no-such-id", _record()) is False


def test_settings_set_rejects_unknown_key(server_conn):
    """写入路径也要挡住拼错的键名（原来只测了读取路径）。"""
    with pytest.raises(KeyError):
        settings_dao.set(server_conn, "sessoin_hours", "8")


def test_settings_all_ignores_unknown_rows_in_db(server_conn):
    """库里可能存在已废弃的键（升级残留）：all() 不能把它带进页面上下文。"""
    server_conn.execute("INSERT INTO app_setting(key, value) VALUES ('legacy_key', 'x')")
    values = settings_dao.all(server_conn)
    assert "legacy_key" not in values
    assert set(values) == set(settings_dao.DEFAULTS)


def test_register_failure_returns_none_for_missing_user(server_conn):
    assert users_dao.register_failure(server_conn, "no-such-id", threshold=5, lock_minutes=15) is None


def test_can_login_reflects_enabled_and_lock(server_conn):
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)
    assert users_dao.get(server_conn, user.id).can_login(base) is True

    users_dao.set_enabled(server_conn, user.id, False)
    assert users_dao.get(server_conn, user.id).can_login(base) is False

    users_dao.set_enabled(server_conn, user.id, True)
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    assert users_dao.get(server_conn, user.id).can_login(base) is False  # 锁着
    assert users_dao.get(server_conn, user.id).can_login(base + timedelta(minutes=16)) is True


def test_naive_written_row_survives_default_now_comparison(server_conn):
    """混合 naive/aware 曾经直接抛 TypeError（登录锁定与会话过期都会 500）。

    这条用例锁住"写入端一定带偏移 + 比较端归一"这条约定：
    用 naive 的 now 写入，再用默认的（aware）now 比较，必须给出 bool。
    """
    user = users_dao.create(server_conn, username="alice", password_record=_record())
    base = datetime(2026, 9, 14, 10, 0, 0)  # naive
    for _ in range(5):
        users_dao.register_failure(server_conn, user.id, threshold=5, lock_minutes=15, now=base)
    stored = users_dao.get(server_conn, user.id).locked_until
    parsed = parse_text(stored)
    assert parsed is not None and parsed.tzinfo is not None  # 写入端补了偏移，不是裸字符串
    # 关键断言：拿默认的（aware）now 去比，必须返回 bool 而不是抛 TypeError。
    # base 是过去时刻，所以现在的结论是"已经解锁"——方向也对。
    assert users_dao.get(server_conn, user.id).is_locked() is False
    assert users_dao.get(server_conn, user.id).is_locked(base) is True  # 回到当时：锁着


def test_legacy_offsetless_row_is_read_as_local(server_conn):
    """历史遗留的无偏移字符串也要能比较（读取端按本地补齐），不能抛 TypeError。"""
    from iims_server.models import SessionRow

    row = {"id": "s1", "user_id": "u1", "csrf_token": "c", "expires_at": "2030-01-01T00:00:00",
           "ip": "", "user_agent": "", "revoked": 0, "created_at": ""}
    session = SessionRow.from_row(row)
    assert session.is_expired() is False
    assert session.is_expired(datetime(2031, 1, 1)) is True


# ---------- 坏 password_json 的行不该让读取路径 500 ----------


def _insert_corrupt_password_row(conn, user_id="u-bad", name="baduser"):
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
        (user_id, name, "{not json", "2026-09-14T00:00:00"),
    )
    return user_id


def test_corrupt_password_json_does_not_break_user_reads(server_conn):
    """一行手改坏/迁移残留的 password_json 只该影响"能不能登录"，不该让列表与读取 500。

    登录侧由 Task 9 的 fail-closed 保证（空记录结构非法 → ValueError → 拒绝登录）；
    这里保证 users.get / list_all 仍能正常返回该行。
    """
    bad_id = _insert_corrupt_password_row(server_conn)
    fetched = users_dao.get(server_conn, bad_id)
    assert fetched is not None and fetched.username == "baduser"
    assert fetched.password == {}              # 退化为空记录，而不是抛异常
    assert [u.username for u in users_dao.list_all(server_conn)] == ["baduser"]
    assert users_dao.count(server_conn) == 1


def test_corrupt_json_password_record_still_fails_login_closed(server_conn):
    """连 JSON 都不是的记录必须让登录 fail-closed，而不是"空密码可登录"。

    注意这与 Task 9 那条不同：那条是"合法 JSON 但结构非法"（{"algorithm": "broken"}），
    这条走的是 json.loads 直接抛错的分支。
    """
    pytest.importorskip("itsdangerous")
    from iims_server import auth as server_auth

    _insert_corrupt_password_row(server_conn)
    with pytest.raises(server_auth.InvalidCredentials):
        server_auth.authenticate(server_conn, "baduser", "whatever123")


def test_sqlite_errors_still_propagate_from_user_reads(server_conn):
    """from_row 只吞 JSON 解析失败（ValueError/TypeError），不能把真正的库错误也吞掉。"""
    import sqlite3

    server_conn.close()
    with pytest.raises(sqlite3.ProgrammingError):
        users_dao.list_all(server_conn)


def test_lock_policy_is_read_from_db_not_only_defaults(server_conn):
    """锁定阈值/时长必须来自 app_setting（可配），而不是只认 DEFAULTS。

    这条用例存在的理由：把 authenticate 里的 get_int(conn, ...) 换成 default_int(...)
    会让现有全部用例照过——那样管理员改了设置却不生效，且没人会发现。
    """
    pytest.importorskip("itsdangerous")
    import dataclasses

    from iims_server import auth as server_auth

    user = users_dao.create(
        server_conn, username="alice", password_record=auth.make_password_record("Secret123456")
    )
    settings_dao.set(server_conn, "login_max_failures", "2")
    settings_dao.set(server_conn, "login_lock_minutes", "7")

    base = datetime(2026, 9, 14, 10, 0, 0)
    for _ in range(2):  # 阈值 2（库里配的），两次都锚在同一时刻，方便算解锁时间
        with pytest.raises(server_auth.InvalidCredentials):
            server_auth.authenticate(server_conn, "alice", "wrong", now=base)
    locked = users_dao.get(server_conn, user.id)
    assert locked.is_locked(base) is True
    # 时长取的是库里的 7 分钟（不是默认 15），且写入的时间戳是带偏移的 ISO 文本
    assert parse_text(locked.locked_until) == parse_text(now_text(base + timedelta(minutes=7)))
    assert dataclasses.is_dataclass(locked)


def test_settings_default_helpers_agree_with_get_and_reject_unknown(server_conn):
    """default/default_int/default_bool 是"无 conn 也能拿默认值"的入口（Task 13 的 CLI 用它）。

    必须与 get/get_int/get_bool 在空库上完全一致，并且同样拒绝拼错的键名。
    """
    # default* 刻意**不接 conn**：Task 13 的 CLI 在建库之前就要用默认策略校验密码
    numeric_keys = (
        "retention_days",
        "session_hours",
        "password_min_length",
        "login_max_failures",
        "login_lock_minutes",
    )
    for key in settings_dao.DEFAULTS:
        assert settings_dao.default(key) == settings_dao.get(server_conn, key)
        assert settings_dao.default_bool(key) == settings_dao.get_bool(server_conn, key)
    for key in numeric_keys:
        assert settings_dao.default_int(key) == settings_dao.get_int(server_conn, key)
    with pytest.raises(KeyError):
        settings_dao.default("sessoin_hours")


def test_slow_sql_window_setting_default_and_set(server_conn):
    """慢 SQL 分析窗口（2026-11-22）：默认近 7 天，set 闭集内任意值生效。"""
    assert settings_dao.get(server_conn, "slow_sql_window") == "7d"
    settings_dao.set(server_conn, "slow_sql_window", "today")
    assert settings_dao.get(server_conn, "slow_sql_window") == "today"
    settings_dao.set(server_conn, "slow_sql_window", "30d")
    assert settings_dao.get(server_conn, "slow_sql_window") == "30d"
