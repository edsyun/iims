# tests/test_server_migration_email_tokens.py
"""迁移 0049（邮箱绑定 + 邮件令牌 + 系统级 SMTP）：列契约、唯一约束与 DAO 行为。

覆盖（任务 D1 验收口径）：

- 迁移后 ``user`` 表新列存在、历史用户两列为空；重复邮箱在 SQLite 层被唯一索引拒绝；
- ``user_email_token`` 全生命周期：创建 → 按哈希查 → 消费 → 重放失败；替换旧令牌后
  旧令牌不可用；过期令牌不可消费；过期清理只删该删的行；
- ``system_smtp``：保存后读取一致；密码密文不以明文出现；系统级 AAD 与项目级互不相通；
- users DAO：``set_email`` 规范化、``get_by_email`` 大小写不敏感、``clear_email``。

SMTP 全程不发真实邮件（本模块只到 DAO 层，连 fastapi 都不 import）；主密钥用
``core_secrets.generate_key()`` 现造（不写文件——``token_digest`` /
``encrypt_password`` 都按字节收密钥），符合"测试绝不连真实网络/数据库"的约束。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

from iims_server import db
from iims_server.core import secrets as core_secrets
from iims_server.dao import system_smtp as system_smtp_dao
from iims_server.dao import tokens as tokens_dao
from iims_server.dao import users as users_dao
from iims_server.models import SystemSmtp, User, UserEmailToken, now_text

#: 固定的"当前时刻"（带本地时区）：写入与判期都用它，结果可复现。
_T0 = datetime(2026, 12, 19, 10, 0, 0).astimezone()
_STAMP = now_text(_T0)


def _migrated(tmp_path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "iims.db")
    db.migrate(conn)
    return conn


def _insert_user(conn, user_id: str = "u1") -> None:
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES (?,?,?,?)",
        (user_id, f"user-{user_id}", "{}", "2026-09-14T00:00:00"),
    )


# ---------- 迁移 0049：列契约与唯一约束 ----------


def test_migration_adds_nullable_email_columns_and_leaves_history_empty(tmp_path):
    """v48 库升到最新：user 新列存在、**可空**，历史用户两列为空（NULL = 未绑定/未核验）。"""
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=db.SCHEMA_VERSION - 1) == db.SCHEMA_VERSION - 1
    _insert_user(conn, "u1")

    assert db.migrate(conn) == db.SCHEMA_VERSION

    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(user)")}
    assert "email" in columns and "email_verified_at" in columns
    # "未绑定"是合法状态：列必须可空（NOT NULL + DEFAULT '' 会把"没填"与"空串"搅在一起）
    assert columns["email"]["notnull"] == 0
    assert columns["email_verified_at"]["notnull"] == 0
    row = conn.execute(
        "SELECT email, email_verified_at FROM user WHERE id = 'u1'"
    ).fetchone()
    assert row["email"] is None and row["email_verified_at"] is None
    user = users_dao.get(conn, "u1")
    assert user.email is None and user.email_verified_at is None


def test_user_email_columns_are_read_defensively_by_from_row():
    """历史快照 dict 没有新列时 ``User.from_row`` 不炸、收敛成"未绑定"
    （与 default_project / mfa 列的防御式读取同一口径）。"""
    user = User.from_row(
        {
            "id": "u1",
            "username": "alice",
            "display_name": "",
            "password_json": "{}",
            "must_change_password": 0,
            "is_superadmin": 0,
            "enabled": 1,
            "failed_attempts": 0,
            "locked_until": None,
            "last_login_at": None,
            "created_at": "2026-09-14T00:00:00",
        }
    )
    assert user.email is None and user.email_verified_at is None


def test_duplicate_email_rejected_by_unique_index(tmp_path):
    """唯一索引真的生效：规范化值相同（含大小写变体）插不进去；多个 NULL 互不冲突。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    _insert_user(conn, "u2")
    conn.execute("UPDATE user SET email = 'alice@example.com' WHERE id = 'u1'")
    # 应用层永远写规范化值；这里故意用大小写变体验证 lower(email) 表达式索引的兜底
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE user SET email = 'Alice@Example.com' WHERE id = 'u2'")
    # 多个未绑定邮箱的用户可以共存（唯一索引视 NULL 为互异，且索引本身带 IS NOT NULL 谓词）
    conn.execute("UPDATE user SET email = NULL WHERE id = 'u1'")
    conn.execute("UPDATE user SET email = NULL WHERE id = 'u2'")
    assert (
        conn.execute("SELECT COUNT(*) AS c FROM user WHERE email IS NULL").fetchone()["c"]
        == 2
    )


def test_token_table_constraints_at_sql_layer(tmp_path):
    """purpose 闭集、user 外键、token_hash 唯一都在库层生效（不靠 DAO 自觉）。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    conn.execute(
        "INSERT INTO user_email_token"
        "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at) "
        "VALUES ('t1','u1','a@x.com','verify_email','h1',?,?)",
        (_STAMP, _STAMP),
    )
    with pytest.raises(sqlite3.IntegrityError):  # purpose CHECK 闭集
        conn.execute(
            "INSERT INTO user_email_token"
            "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at) "
            "VALUES ('t2','u1','a@x.com','login','h2',?,?)",
            (_STAMP, _STAMP),
        )
    with pytest.raises(sqlite3.IntegrityError):  # user_id 外键
        conn.execute(
            "INSERT INTO user_email_token"
            "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at) "
            "VALUES ('t3','nobody','a@x.com','verify_email','h3',?,?)",
            (_STAMP, _STAMP),
        )
    with pytest.raises(sqlite3.IntegrityError):  # token_hash 唯一
        conn.execute(
            "INSERT INTO user_email_token"
            "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at) "
            "VALUES ('t4','u1','a@x.com','password_reset','h1',?,?)",
            (_STAMP, _STAMP),
        )


def test_deleting_user_cascades_email_tokens(tmp_path):
    """删用户连带清掉他的全部邮件令牌（外键 ON DELETE CASCADE 真的生效）。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    conn.execute(
        "INSERT INTO user_email_token"
        "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at) "
        "VALUES ('t1','u1','a@x.com','password_reset','h1',?,?)",
        (_STAMP, _STAMP),
    )
    conn.execute("DELETE FROM user WHERE id = 'u1'")
    assert conn.execute("SELECT COUNT(*) AS c FROM user_email_token").fetchone()["c"] == 0


# ---------- dao.tokens：生命周期 ----------


def test_token_digest_is_deterministic_per_key_and_fails_closed():
    """同密钥同令牌 → 同哈希；换密钥/换令牌 → 不同；密钥不可读 → 拒绝（fail-closed）。"""
    master = core_secrets.generate_key()
    assert tokens_dao.token_digest("plain", master) == tokens_dao.token_digest("plain", master)
    assert tokens_dao.token_digest("plain", master) != tokens_dao.token_digest(
        "plain", core_secrets.generate_key()
    )
    assert tokens_dao.token_digest("plain", master) != tokens_dao.token_digest(
        "other", master
    )
    with pytest.raises(ValueError):
        tokens_dao.token_digest("plain", b"")
    with pytest.raises(ValueError):
        tokens_dao.token_digest("plain", None)  # type: ignore[arg-type]


def test_token_create_find_consume_then_replay_fails(tmp_path):
    """创建 → 按哈希查 → 消费 → 重放失败（任务验收主链路）。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()
    digest = tokens_dao.token_digest("plain-token-1", master)

    created = tokens_dao.create(
        conn,
        user_id="u1",
        email_snapshot="alice@example.com",
        purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
        token_hash=digest,
        ttl_minutes=30,
        ip="10.0.0.9",
        now=_T0,
    )
    assert created.created_at == _STAMP
    assert created.expires_at == now_text(_T0 + timedelta(minutes=30))
    assert created.consumed_at is None and created.is_expired(_T0) is False

    found = tokens_dao.find_by_hash(conn, digest)
    assert found == created  # frozen dataclass 的相等性 = 逐字段一致
    assert found.email_snapshot == "alice@example.com"
    # 别的令牌哈希查不到
    assert (
        tokens_dao.find_by_hash(conn, tokens_dao.token_digest("other", master)) is None
    )

    consumed = tokens_dao.consume(conn, digest, now=_T0 + timedelta(minutes=5))
    assert consumed is not None and consumed.consumed_at is not None
    # 重放：同一哈希第二次消费必须失败
    assert tokens_dao.consume(conn, digest, now=_T0 + timedelta(minutes=6)) is None
    # 不存在的哈希同样返回 None（消费端不区分"没有"与"不可用"）
    assert tokens_dao.consume(conn, "no-such-hash") is None


def test_new_token_replaces_old_one_for_same_user_and_purpose(tmp_path):
    """同 user+purpose 再签发：旧令牌被置 consumed_at（替换旧链接），新令牌可用；
    **不同 purpose 互不影响**。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()

    def _issue(purpose: str, plaintext: str, now: datetime) -> str:
        digest = tokens_dao.token_digest(plaintext, master)
        tokens_dao.create(
            conn,
            user_id="u1",
            email_snapshot="alice@example.com",
            purpose=purpose,
            token_hash=digest,
            ttl_minutes=30,
            now=now,
        )
        return digest

    reset_1 = _issue(tokens_dao.PURPOSE_PASSWORD_RESET, "reset-1", _T0)
    verify = _issue(tokens_dao.PURPOSE_VERIFY_EMAIL, "verify-1", _T0 + timedelta(minutes=1))
    reset_2 = _issue(tokens_dao.PURPOSE_PASSWORD_RESET, "reset-2", _T0 + timedelta(minutes=2))

    # reset_1 被替换作废；verify（另一用途）不受影响；reset_2 可用
    old = tokens_dao.find_by_hash(conn, reset_1)
    assert old is not None and old.consumed_at is not None
    assert tokens_dao.consume(conn, reset_1, now=_T0 + timedelta(minutes=3)) is None
    live = tokens_dao.find_by_hash(conn, verify)
    assert live is not None and live.consumed_at is None
    assert (
        tokens_dao.consume(conn, verify, now=_T0 + timedelta(minutes=3)) is not None
    )
    assert (
        tokens_dao.consume(conn, reset_2, now=_T0 + timedelta(minutes=3)) is not None
    )


def test_expired_token_cannot_be_consumed(tmp_path):
    """过期令牌：is_expired 判真、consume 拒绝；但**删除只走 purge**——行还在库里。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()
    digest = tokens_dao.token_digest("plain-expired", master)
    tokens_dao.create(
        conn,
        user_id="u1",
        email_snapshot="alice@example.com",
        purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
        token_hash=digest,
        ttl_minutes=30,
        now=_T0,
    )
    assert tokens_dao.consume(conn, digest, now=_T0 + timedelta(minutes=31)) is None
    row = tokens_dao.find_by_hash(conn, digest)
    assert row is not None
    assert row.is_expired(_T0 + timedelta(minutes=31)) is True
    assert row.is_expired(_T0) is False
    # 消费拒绝 ≠ 删除：排障还要看这条行
    assert tokens_dao.find_by_hash(conn, digest) is not None


def test_purge_expired_only_removes_expired_rows(tmp_path):
    """清理只删 expires_at 已过的行：未过期的、已消费但未过期的都保留。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    _insert_user(conn, "u2")
    master = core_secrets.generate_key()

    def _issue(user_id: str, purpose: str, plaintext: str, ttl: int) -> str:
        digest = tokens_dao.token_digest(plaintext, master)
        tokens_dao.create(
            conn,
            user_id=user_id,
            email_snapshot="a@x.com",
            purpose=purpose,
            token_hash=digest,
            ttl_minutes=ttl,
            now=_T0,
        )
        return digest

    expired = _issue("u1", tokens_dao.PURPOSE_VERIFY_EMAIL, "expired", 30)
    live = _issue("u1", tokens_dao.PURPOSE_PASSWORD_RESET, "live", 60)
    consumed = _issue("u2", tokens_dao.PURPOSE_VERIFY_EMAIL, "consumed", 60)
    assert tokens_dao.consume(conn, consumed, now=_T0 + timedelta(minutes=1)) is not None

    # _T0+31m：expired（30 分钟寿命）已过期，另两条（60 分钟）未过期
    removed = tokens_dao.purge_expired(
        conn, now=_T0 + timedelta(minutes=31), grace_days=0
    )
    assert removed == 1
    assert tokens_dao.find_by_hash(conn, expired) is None
    assert tokens_dao.find_by_hash(conn, live) is not None
    assert tokens_dao.find_by_hash(conn, consumed) is not None


def test_create_rejects_unknown_purpose_and_empty_hash(tmp_path):
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    with pytest.raises(ValueError):
        tokens_dao.create(
            conn, user_id="u1", email_snapshot="a@x.com", purpose="login",
            token_hash="h", ttl_minutes=30,
        )
    with pytest.raises(ValueError):
        tokens_dao.create(
            conn, user_id="u1", email_snapshot="a@x.com",
            purpose=tokens_dao.PURPOSE_VERIFY_EMAIL, token_hash="", ttl_minutes=30,
        )


# ---------- dao.system_smtp：读写与密文 ----------


def test_system_smtp_save_then_read_roundtrip(tmp_path):
    """保存后读取一致（含 enabled / use_tls / updated_at）；未配置时 get 返回 None。"""
    conn = _migrated(tmp_path)
    assert system_smtp_dao.get(conn) is None  # 行不存在 = 未配置
    master = core_secrets.generate_key()
    enc = system_smtp_dao.encrypt_password("SmtpPass!42", master)

    saved = system_smtp_dao.save(
        conn,
        host="smtp.example.com",
        port=465,
        user="no-reply@example.com",
        password_enc=enc,
        from_addr="no-reply@example.com",
        use_tls=True,
        enabled=True,
        now=_T0,
    )
    loaded = system_smtp_dao.get(conn)
    assert loaded == saved  # frozen dataclass 相等性 = 逐字段一致
    assert (loaded.host, loaded.port, loaded.user) == (
        "smtp.example.com", 465, "no-reply@example.com",
    )
    assert (loaded.from_addr, loaded.use_tls, loaded.enabled) == (
        "no-reply@example.com", True, True,
    )
    assert loaded.password_enc == enc
    assert loaded.updated_at == _STAMP
    # 密文可逆：同一个主密钥解回明文
    assert system_smtp_dao.decrypt_password(loaded.password_enc, master) == "SmtpPass!42"


def test_system_smtp_upsert_keeps_single_row(tmp_path):
    """重复保存 = 覆盖同一行（id='system'）；插入其他 id 被 CHECK 拒绝。"""
    conn = _migrated(tmp_path)
    master = core_secrets.generate_key()
    enc = system_smtp_dao.encrypt_password("x", master)
    system_smtp_dao.save(
        conn, host="old.example.com", port=587, user="u", password_enc=enc,
        from_addr="f", use_tls=False, enabled=False, now=_T0,
    )
    system_smtp_dao.save(
        conn, host="new.example.com", port=465, user="u2", password_enc=enc,
        from_addr="f2", use_tls=True, enabled=True, now=_T0,
    )
    assert conn.execute("SELECT COUNT(*) AS c FROM system_smtp").fetchone()["c"] == 1
    loaded = system_smtp_dao.get(conn)
    assert (loaded.host, loaded.port, loaded.user, loaded.enabled) == (
        "new.example.com", 465, "u2", True,
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO system_smtp(id, updated_at) VALUES ('other', ?)", (_STAMP,))


def test_smtp_password_ciphertext_never_contains_plaintext(tmp_path):
    """密码密文不以明文出现；空串 = "没有这个秘密"（secretstore 既有语义）。"""
    master = core_secrets.generate_key()
    enc = system_smtp_dao.encrypt_password("PlainVisible!", master)
    assert enc and enc != "PlainVisible!" and "PlainVisible!" not in enc
    assert system_smtp_dao.encrypt_password("", master) == ""
    assert system_smtp_dao.decrypt_password("", master) == ""
    # 换一把密钥解不开（不是空串语义，是 DecryptError）
    with pytest.raises(core_secrets.DecryptError):
        system_smtp_dao.decrypt_password(enc, core_secrets.generate_key())


def test_system_aad_differs_from_project_aad():
    """系统级 AAD 与项目级 AAD 互不相通（字节上不可能相撞，密文互不可解）。"""
    master = core_secrets.generate_key()
    # 构造点形状不同：system:smtp ≠ system_smtp:system（后者是"冒充项目"的反例）
    assert core_secrets.system_aad("smtp") != core_secrets.record_aad("system_smtp", "system")
    # 系统级密文用项目级 AAD 解不开，反之亦然
    system_enc = core_secrets.encrypt("s", master, aad=core_secrets.system_aad("smtp"))
    with pytest.raises(core_secrets.DecryptError):
        core_secrets.decrypt(system_enc, master, aad=core_secrets.record_aad("system_smtp", "system"))
    project_enc = core_secrets.encrypt(
        "p", master, aad=core_secrets.record_aad("inst-1", "demo")
    )
    with pytest.raises(core_secrets.DecryptError):
        core_secrets.decrypt(project_enc, master, aad=core_secrets.system_aad("smtp"))


def test_system_smtp_model_hides_password_from_repr():
    """密文不进 repr（与 Project.feishu_webhook_enc / User.password 同一条硬边界）。"""
    cipher = "v1:system-smtp-SENSITIVE"
    row = SystemSmtp(host="smtp.example.com", password_enc=cipher)
    text = repr(row)
    assert cipher not in text and "password_enc=" not in text


# ---------- dao.users：邮箱读写 ----------


def test_set_email_normalizes_before_store(tmp_path):
    """set_email 去首尾空格 + 转小写后存储；未核验状态如实为空。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    assert users_dao.set_email(conn, "u1", "  Alice@Example.COM ") is True
    row = conn.execute("SELECT email, email_verified_at FROM user WHERE id='u1'").fetchone()
    assert row["email"] == "alice@example.com"
    assert row["email_verified_at"] is None
    user = users_dao.get(conn, "u1")
    assert user.email == "alice@example.com" and user.email_verified_at is None


def test_set_email_rejects_taken_after_normalization(tmp_path):
    """规范化后撞上其他账号（含大小写变体）→ EmailTakenError；空邮箱明确拒绝。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    _insert_user(conn, "u2")
    assert users_dao.set_email(conn, "u1", "alice@example.com") is True
    with pytest.raises(users_dao.EmailTakenError):
        users_dao.set_email(conn, "u2", "ALICE@example.com")
    # 被拒后 u2 仍是未绑定（失败不留半截状态）
    assert users_dao.get(conn, "u2").email is None
    with pytest.raises(ValueError):
        users_dao.set_email(conn, "u1", "   ")


def test_get_by_email_is_case_insensitive(tmp_path):
    """get_by_email 大小写不敏感、容忍首尾空格；未绑定/查不到返回 None。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    users_dao.set_email(conn, "u1", "alice@example.com")
    assert users_dao.get_by_email(conn, "ALICE@Example.COM").id == "u1"
    assert users_dao.get_by_email(conn, "  alice@example.com  ").id == "u1"
    assert users_dao.get_by_email(conn, "nobody@example.com") is None
    assert users_dao.get_by_email(conn, "   ") is None


def test_set_email_resets_verification_only_on_change(tmp_path):
    """换地址清空核验状态（不能继承"对旧地址的控制权"）；同地址重复提交是幂等的。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    users_dao.set_email(conn, "u1", "alice@example.com")
    conn.execute(
        "UPDATE user SET email_verified_at = ? WHERE id = 'u1'", (_STAMP,)
    )
    # 同地址再提交：核验状态保留
    users_dao.set_email(conn, "u1", "ALICE@example.com")
    row = conn.execute(
        "SELECT email, email_verified_at FROM user WHERE id='u1'"
    ).fetchone()
    assert row["email"] == "alice@example.com"
    assert row["email_verified_at"] == _STAMP
    # 换地址：核验状态清空
    users_dao.set_email(conn, "u1", "alice@new.example.com")
    row = conn.execute(
        "SELECT email, email_verified_at FROM user WHERE id='u1'"
    ).fetchone()
    assert row["email"] == "alice@new.example.com"
    assert row["email_verified_at"] is None


def test_clear_email_also_clears_verification(tmp_path):
    """clear_email：地址与核验状态一起清；幂等；用户不存在返回 False。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    users_dao.set_email(conn, "u1", "alice@example.com")
    conn.execute("UPDATE user SET email_verified_at = ? WHERE id='u1'", (_STAMP,))
    assert users_dao.clear_email(conn, "u1") is True
    row = conn.execute(
        "SELECT email, email_verified_at FROM user WHERE id='u1'"
    ).fetchone()
    assert row["email"] is None and row["email_verified_at"] is None
    # 本来就没绑也照常成功（幂等）
    assert users_dao.clear_email(conn, "u1") is True
    assert users_dao.clear_email(conn, "nobody") is False


def test_email_token_model_hides_hash_from_repr():
    """令牌哈希不进 repr（凭据材料，与 User.password 同一条硬边界）。"""
    digest = "a" * 64
    row = UserEmailToken(
        id="t" * 32, user_id="u" * 32, email_snapshot="a@x.com",
        purpose="password_reset", token_hash=digest,
        created_at=_STAMP, expires_at=_STAMP,
    )
    text = repr(row)
    assert digest not in text and "token_hash=" not in text


# ---------- 审查轮回归（2026-12-20）：并发消费 / 改密即失效 / 惰性清理 ----------


def test_concurrent_consume_only_one_winner(tmp_path):
    """审查 G 回归：同一令牌两个**并发**消费恰有一个成功（SQLite 事务隔离无竞态）。

    ``consume_in_tx`` 的原子性由两层保证：事务以 ``BEGIN IMMEDIATE`` 拿写锁
    （两线程串行化），UPDATE 再带 ``WHERE consumed_at IS NULL`` 兜并发双击。
    本用例用两个独立连接 + 屏障同时开炮，断言结果恰为一真一假。"""
    import threading

    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()
    digest = tokens_dao.token_digest("race-token", master)
    tokens_dao.create(
        conn,
        user_id="u1",
        email_snapshot="a@x.com",
        purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
        token_hash=digest,
        ttl_minutes=15,
        now=_T0,
    )
    conn.close()

    results: list[bool] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def _worker() -> None:
        worker_conn = _migrated(tmp_path)
        try:
            barrier.wait(timeout=5)
            # 判期用与签发同一时刻基准（_T0 是固定时刻，真实墙钟已在 TTL 之外）
            with db.transaction(worker_conn):
                results.append(
                    tokens_dao.consume_in_tx(
                        worker_conn, digest, now=_T0 + timedelta(minutes=5)
                    )
                    is not None
                )
        except Exception as exc:  # pragma: no cover - 只为把线程内错误带回主线程
            errors.append(exc)
        finally:
            worker_conn.close()

    threads = [threading.Thread(target=_worker), threading.Thread(target=_worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert errors == []
    assert sorted(results) == [False, True], "同一令牌并发消费必须恰有一个赢家"
    check = _migrated(tmp_path)
    try:
        row = check.execute(
            "SELECT consumed_at FROM user_email_token WHERE token_hash = ?", (digest,)
        ).fetchone()
        assert row["consumed_at"] is not None
    finally:
        check.close()


def test_set_password_revokes_all_pending_email_tokens(tmp_path):
    """审查 E 回归（公共点）：``set_password`` 使该用户全部未消费邮件令牌失效。

    所有改密路径（/me 改密、受限登录态强制改密、管理员重置、邮件自助重置）都汇到
    ``set_password`` / ``set_password_in_tx``——在这里作废是单点保证，新增改密
    入口不可能忘记吊销。两个 purpose 一起作废（密码已随"可能泄露"存疑）。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()
    for purpose, plaintext in (
        (tokens_dao.PURPOSE_PASSWORD_RESET, "reset-link"),
        (tokens_dao.PURPOSE_VERIFY_EMAIL, "verify-link"),
    ):
        tokens_dao.create(
            conn,
            user_id="u1",
            email_snapshot="a@x.com",
            purpose=purpose,
            token_hash=tokens_dao.token_digest(plaintext, master),
            ttl_minutes=15,
            now=_T0,
        )
    # 别人的令牌不受影响
    _insert_user(conn, "u2")
    other_digest = tokens_dao.token_digest("other-user", master)
    tokens_dao.create(
        conn,
        user_id="u2",
        email_snapshot="b@x.com",
        purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
        token_hash=other_digest,
        ttl_minutes=15,
        now=_T0,
    )

    assert users_dao.set_password(conn, "u1", {"version": 1, "salt": "s", "hash": "h"}) is True

    rows = conn.execute(
        "SELECT user_id, purpose, consumed_at FROM user_email_token ORDER BY purpose"
    ).fetchall()
    by_user = {(row["user_id"], row["purpose"]): row["consumed_at"] for row in rows}
    assert by_user[("u1", "password_reset")] is not None
    assert by_user[("u1", "verify_email")] is not None
    assert by_user[("u2", "password_reset")] is None, "别的用户的令牌不动"


def test_create_lazy_purges_expired_rows(tmp_path):
    """审查 H 回归：签发时惰性清理——过期超过宽限期的旧行在**下一次签发**时被删。

    ``user_email_token`` 没有登记 retention（配置与凭据表不按巡检分级保留），
    ``purge_expired`` 也没有周期任务挂点；挂在唯一的高频写路径（签发）上，
    行数被"宽限期 × 签发频率"自然封顶，不需要专门的后台任务。"""
    conn = _migrated(tmp_path)
    _insert_user(conn, "u1")
    master = core_secrets.generate_key()

    def _issue(plaintext: str, now: datetime) -> None:
        tokens_dao.create(
            conn,
            user_id="u1",
            email_snapshot="a@x.com",
            purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
            token_hash=tokens_dao.token_digest(plaintext, master),
            ttl_minutes=15,
            now=now,
        )

    # 3 天前签发、寿命 15 分钟 → 已过期近 3 天（远超 1 天宽限期）
    _issue("stale-token", _T0 - timedelta(days=3))
    # 现在签发一条新令牌：惰性清理顺手删掉旧行
    _issue("fresh-token", _T0)
    rows = conn.execute("SELECT token_hash FROM user_email_token").fetchall()
    assert len(rows) == 1, "过期旧行应在签发新令牌时被惰性清理"
    assert rows[0]["token_hash"] == tokens_dao.token_digest("fresh-token", master)
