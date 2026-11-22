"""敏感字段静态加密：往返、AAD 绑定、错密钥/篡改必须失败、密钥文件原子写与 0600。"""

from __future__ import annotations

import os

import pytest

from iims_server.core import secrets

#: 绝大多数用例只关心"能往返"，绑定内容本身无所谓；统一用这个显式 AAD。
TEST_AAD = "test"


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


def test_load_key_accepts_utf8_bom(tmp_path):
    """备份/恢复会把密钥文件带到别的机器，途经 Windows 编辑器会带 BOM——必须还能读。"""
    path = tmp_path / "secret.key"
    original = secrets.generate_key()
    path.write_bytes(b"\xef\xbb\xbf" + original.hex().encode("ascii") + b"\n")
    assert secrets.load_key(path) == original


def test_load_key_on_directory_raises_key_invalid(tmp_path):
    """目录是"内容不合法"，不是"什么都没有"：报 KeyMissingError 会误导调用方去创建它。"""
    with pytest.raises(secrets.KeyInvalidError):
        secrets.load_key(tmp_path)


def test_write_key_on_directory_raises_key_exists(tmp_path):
    with pytest.raises(secrets.KeyExistsError):
        secrets.write_key(tmp_path, secrets.generate_key())


def test_roundtrip(key):
    assert secrets.decrypt(secrets.encrypt("p@ssw0rd", key, aad=TEST_AAD), key, aad=TEST_AAD) == "p@ssw0rd"


def test_empty_string_roundtrip(key):
    """空串也要能往返：DAO 决定"空值存不存"，加密层不做这个判断。"""
    token = secrets.encrypt("", key, aad=TEST_AAD)
    assert secrets.decrypt(token, key, aad=TEST_AAD) == ""


def test_empty_aad_roundtrip(key):
    """显式选择"不绑定记录"也必须能工作——只是不能靠默认值悄悄发生。"""
    token = secrets.encrypt("p@ss", key, aad="")
    assert secrets.decrypt(token, key, aad="") == "p@ss"


def test_unicode_roundtrip(key):
    value = "口令-中文-🔐-mixedCase-123"
    assert secrets.decrypt(secrets.encrypt(value, key, aad=TEST_AAD), key, aad=TEST_AAD) == value


def test_encrypt_is_nondeterministic(key):
    """同明文两次密文必须不同（随机 nonce），否则能从密文相等推出密码相等。"""
    assert secrets.encrypt("same", key, aad=TEST_AAD) != secrets.encrypt("same", key, aad=TEST_AAD)


def test_token_carries_version_prefix(key):
    assert secrets.encrypt("x", key, aad=TEST_AAD).startswith(f"v{secrets.VERSION}.")


def test_aad_is_required_on_encrypt_and_decrypt(key):
    """aad 没有默认值：漏传是 TypeError，而不是静默产出"没有记录绑定"的密文。"""
    with pytest.raises(TypeError):
        secrets.encrypt("x", key)
    token = secrets.encrypt("x", key, aad=TEST_AAD)
    with pytest.raises(TypeError):
        secrets.decrypt(token, key)


def test_aad_rejects_none(key):
    """显式传 None 同样不能被悄悄当成""（那等于绕过记录绑定）。"""
    with pytest.raises(TypeError):
        secrets.encrypt("x", key, aad=None)
    token = secrets.encrypt("x", key, aad=TEST_AAD)
    with pytest.raises(TypeError):
        secrets.decrypt(token, key, aad=None)


def test_record_aad_is_the_canonical_format():
    assert secrets.record_aad(7, 3) == "7:3"
    assert secrets.record_aad("inst-1", "proj-1") == "inst-1:proj-1"


def test_record_aad_order_matters():
    """顺序反了就是另一个 AAD：唯一构造点存在的意义就是不让调用点手拼格式。"""
    assert secrets.record_aad("a", "b") != secrets.record_aad("b", "a")


def test_decrypt_with_wrong_key_fails(key):
    token = secrets.encrypt("p@ss", key, aad=TEST_AAD)
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, secrets.generate_key(), aad=TEST_AAD)


def test_decrypt_with_wrong_aad_fails(key):
    """A 行的密文挪到 B 行必须失败——这是 AAD 的唯一目的。"""
    token = secrets.encrypt("p@ss", key, aad=secrets.record_aad("inst-1", "proj-1"))
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, key, aad=secrets.record_aad("inst-2", "proj-1"))


def test_decrypt_with_same_aad_succeeds(key):
    aad = secrets.record_aad("inst-1", "proj-1")
    token = secrets.encrypt("p@ss", key, aad=aad)
    assert secrets.decrypt(token, key, aad=aad) == "p@ss"


def test_decrypt_detects_tampering(key):
    token = secrets.encrypt("p@ss", key, aad=TEST_AAD)
    prefix, _, body = token.partition(".")
    tampered = f"{prefix}.{('A' if body[0] != 'A' else 'B')}{body[1:]}"
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(tampered, key, aad=TEST_AAD)


@pytest.mark.parametrize("token", ["", "not-a-token", "v9.abc", "v1.!!!", "v1."])
def test_decrypt_rejects_malformed_tokens(key, token):
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(token, key, aad=TEST_AAD)


@pytest.mark.parametrize("bad", [None, 42, b"v1.abc", 3.14])
def test_decrypt_rejects_non_str_token(key, bad):
    """"任何失败一律 DecryptError"必须名副其实：DAO / 调度器不该看到 AttributeError。"""
    with pytest.raises(secrets.DecryptError):
        secrets.decrypt(bad, key, aad=TEST_AAD)


@pytest.mark.parametrize("bad", [None, 42, b"bytes", 3.14, True])
def test_encrypt_rejects_non_str_plaintext(key, bad):
    """None 不能被静默加密成空串：NULL 还是"故意设空"由 DAO 决定。"""
    with pytest.raises(TypeError):
        secrets.encrypt(bad, key, aad=TEST_AAD)


def test_decrypt_rejects_bad_key_length():
    with pytest.raises(secrets.KeyInvalidError):
        secrets.decrypt("v1.abc", b"short", aad=TEST_AAD)


def test_key_fingerprint_is_stable_and_distinct():
    a, b = secrets.generate_key(), secrets.generate_key()
    assert secrets.key_fingerprint(a) == secrets.key_fingerprint(a)
    assert secrets.key_fingerprint(a) != secrets.key_fingerprint(b)
    assert len(secrets.key_fingerprint(a)) == secrets.FINGERPRINT_CHARS


# —— 以下用例超出计划的清单，每一条都对应评审时发现的一个具体缺口（见交付报告）——


def test_write_key_refuses_to_clobber_a_different_key(tmp_path):
    """默认拒绝覆盖内容不同的既有密钥：静默截断会让既有密文永久解不开，是无声的数据丢失。"""
    path = tmp_path / "secret.key"
    secrets.write_key(path, secrets.generate_key())
    original = secrets.load_key(path)
    with pytest.raises(secrets.KeyExistsError):
        secrets.write_key(path, secrets.generate_key())
    assert secrets.load_key(path) == original  # 拒绝之后文件必须原封不动


def test_write_key_refuses_to_clobber_a_corrupt_existing_key(tmp_path):
    """占用者已损坏时也要报 KeyExistsError：调用方只 except 这一个就能拦住所有"拒绝覆盖"。"""
    path = tmp_path / "bad.key"
    path.write_text("这不是密钥\n", encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    with pytest.raises(secrets.KeyExistsError):
        secrets.write_key(path, secrets.generate_key())
    assert path.read_text(encoding="utf-8") == before  # 原文件原封不动


def test_write_key_same_key_rewrite_is_idempotent(tmp_path):
    """配置管理重跑要能用：写入同一把密钥不算"覆盖"，必须成功。"""
    path = tmp_path / "secret.key"
    key = secrets.generate_key()
    secrets.write_key(path, key)
    secrets.write_key(path, key)
    assert secrets.load_key(path) == key


def test_write_key_overwrite_true_replaces_existing_key(tmp_path):
    """确实要换密钥（恢复 / 重建）时，只有显式传 overwrite=True 才允许。"""
    path = tmp_path / "secret.key"
    secrets.write_key(path, secrets.generate_key())
    replacement = secrets.generate_key()
    secrets.write_key(path, replacement, overwrite=True)
    assert secrets.load_key(path) == replacement


def test_write_key_failure_leaves_old_key_intact(tmp_path, monkeypatch):
    """回归：写入中途失败时，旧密钥与既有密文必须完好。

    对"就地 O_TRUNC 截断"的旧实现，这个用例会失败——它根本不调用 os.replace，
    于是新密钥被写了进去，``load_key`` 不再等于旧密钥、旧密文也解不开。
    """
    path = tmp_path / "secret.key"
    original = secrets.generate_key()
    secrets.write_key(path, original)
    token = secrets.encrypt("p@ss", original, aad=TEST_AAD)
    replacement = secrets.generate_key()

    def boom(src, dst, *args, **kwargs):
        raise OSError("模拟原子替换失败（掉电 / 进程被杀）")

    monkeypatch.setattr(secrets.os, "replace", boom)
    with pytest.raises(OSError):
        secrets.write_key(path, replacement, overwrite=True)

    assert secrets.load_key(path) == original
    assert secrets.decrypt(token, original, aad=TEST_AAD) == "p@ss"
    # 临时文件也必须清理干净，失败不能留下半成品
    assert [p.name for p in tmp_path.iterdir()] == ["secret.key"]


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


@pytest.mark.parametrize(
    "bad", [None, "十六进制文本", 42, object(), bytearray(b"x" * secrets.KEY_BYTES)]
)
def test_require_key_rejects_non_bytes(bad):
    """类型不对也必须是 KeyInvalidError：不该从错误消息里冒出 TypeError。

    bytearray 也在拒绝之列——密钥只来自 ``generate_key()`` / ``load_key()``，
    接受它就等于让类型标注 ``bytes`` 说谎。
    """
    with pytest.raises(secrets.KeyInvalidError):
        secrets.key_fingerprint(bad)
