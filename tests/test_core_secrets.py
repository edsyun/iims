"""敏感字段静态加密：往返、AAD 绑定、错密钥/篡改必须失败、密钥文件 0600。"""

from __future__ import annotations

import os

import pytest

from iims.core import secrets


@pytest.fixture
def key() -> bytes:
    return secrets.generate_key()


def test_generate_key_is_32_bytes():
    assert len(secrets.generate_key()) == secrets.KEY_BYTES == 32


def test_write_then_load_key_roundtrip(tmp_path):
    path = tmp_path / "etc" / "secret.key"  # 父目录不存在也要能建
    original = secrets.generate_key()
    secrets.write_key(path, original)
    assert secrets.load_key(path) == original


@pytest.mark.skipif(os.name != "posix", reason="权限位只在 POSIX 上有意义")
def test_write_key_is_0600(tmp_path):
    path = tmp_path / "secret.key"
    secrets.write_key(path, secrets.generate_key())
    assert (path.stat().st_mode & 0o777) == 0o600


def test_write_key_rejects_wrong_length(tmp_path):
    with pytest.raises(secrets.KeyInvalidError):
        secrets.write_key(tmp_path / "k", b"too-short")


def test_load_key_missing_raises(tmp_path):
    with pytest.raises(secrets.KeyMissingError):
        secrets.load_key(tmp_path / "nope.key")


def test_load_key_garbage_raises(tmp_path):
    path = tmp_path / "bad.key"
    path.write_text("这不是十六进制\n", encoding="utf-8")
    with pytest.raises(secrets.KeyInvalidError):
        secrets.load_key(path)


def test_load_key_wrong_length_raises(tmp_path):
    path = tmp_path / "short.key"
    path.write_text("aabb\n", encoding="utf-8")
    with pytest.raises(secrets.KeyInvalidError):
        secrets.load_key(path)


def test_roundtrip(key):
    assert secrets.decrypt(secrets.encrypt("p@ssw0rd", key), key) == "p@ssw0rd"


def test_empty_string_roundtrip(key):
    """空串也要能往返：DAO 决定"空值存不存"，加密层不做这个判断。"""
    assert secrets.decrypt(secrets.encrypt("", key), key) == ""


def test_unicode_roundtrip(key):
    value = "口令-中文-🔐-mixedCase-123"
    assert secrets.decrypt(secrets.encrypt(value, key), key) == value


def test_encrypt_is_nondeterministic(key):
    """同明文两次密文必须不同（随机 nonce），否则能从密文相等推出密码相等。"""
    assert secrets.encrypt("same", key) != secrets.encrypt("same", key)


def test_token_carries_version_prefix(key):
    assert secrets.encrypt("x", key).startswith(f"v{secrets.VERSION}.")


def test_decrypt_with_wrong_key_fails(key):
    token = secrets.encrypt("p@ss", key)
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, secrets.generate_key())


def test_decrypt_with_wrong_aad_fails(key):
    """A 行的密文挪到 B 行必须失败——这是 AAD 的唯一目的。"""
    token = secrets.encrypt("p@ss", key, aad="inst-1:proj-1")
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, key, aad="inst-2:proj-1")


def test_decrypt_with_same_aad_succeeds(key):
    token = secrets.encrypt("p@ss", key, aad="inst-1:proj-1")
    assert secrets.decrypt(token, key, aad="inst-1:proj-1") == "p@ss"


def test_decrypt_detects_tampering(key):
    token = secrets.encrypt("p@ss", key)
    prefix, _, body = token.partition(".")
    tampered = f"{prefix}.{('A' if body[0] != 'A' else 'B')}{body[1:]}"
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(tampered, key)


@pytest.mark.parametrize("token", ["", "not-a-token", "v9.abc", "v1.!!!", "v1."])
def test_decrypt_rejects_malformed_tokens(key, token):
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, key)


def test_decrypt_rejects_bad_key_length():
    with pytest.raises(secrets.KeyInvalidError):
        secrets.decrypt("v1.abc", b"short")


def test_key_fingerprint_is_stable_and_distinct():
    a, b = secrets.generate_key(), secrets.generate_key()
    assert secrets.key_fingerprint(a) == secrets.key_fingerprint(a)
    assert secrets.key_fingerprint(a) != secrets.key_fingerprint(b)
    assert len(secrets.key_fingerprint(a)) == 16


# —— 以下用例超出计划的清单，每一条都对应评审时发现的一个具体缺口（见交付报告）——


def test_write_key_refuses_to_clobber_a_different_key(tmp_path):
    """默认拒绝覆盖内容不同的既有密钥：静默截断会让既有密文永久解不开，是无声的数据丢失。"""
    path = tmp_path / "secret.key"
    secrets.write_key(path, secrets.generate_key())
    original = secrets.load_key(path)
    with pytest.raises(secrets.KeyExistsError):
        secrets.write_key(path, secrets.generate_key())
    assert secrets.load_key(path) == original  # 拒绝之后文件必须原封不动


def test_write_key_same_key_rewrite_is_idempotent(tmp_path):
    """配置管理重跑要能用：写入同一把密钥不算"覆盖"，必须成功。"""
    path = tmp_path / "secret.key"
    key = secrets.generate_key()
    secrets.write_key(path, key)
    secrets.write_key(path, key)
    assert secrets.load_key(path) == key


def test_write_key_overwrite_true_replaces_existing_key(tmp_path):
    """确实要换密钥（轮换 / 重建）时，只有显式传 overwrite=True 才允许。"""
    path = tmp_path / "secret.key"
    secrets.write_key(path, secrets.generate_key())
    replacement = secrets.generate_key()
    secrets.write_key(path, replacement, overwrite=True)
    assert secrets.load_key(path) == replacement


def test_write_key_closes_fd_when_fdopen_fails(tmp_path, monkeypatch):
    """fdopen 失败时不能泄漏 fd：fd 的所有权只在 fdopen 成功那一刻才转移出去。"""
    opened = []

    def boom(fd, *args, **kwargs):
        opened.append(fd)
        raise OSError("模拟 fdopen 失败")

    monkeypatch.setattr(secrets.os, "fdopen", boom)
    with pytest.raises(OSError):
        secrets.write_key(tmp_path / "k", secrets.generate_key())
    assert opened, "用例自身没生效：fdopen 根本没被调用"
    with pytest.raises(OSError):
        os.fstat(opened[0])  # fd 已关闭 → EBADF


@pytest.mark.parametrize("bad", [None, "十六进制文本", 42, object()])
def test_require_key_rejects_non_bytes(bad):
    """类型不对也必须是 KeyInvalidError：不该从错误消息里冒出 TypeError。"""
    with pytest.raises(secrets.KeyInvalidError):
        secrets.key_fingerprint(bad)
