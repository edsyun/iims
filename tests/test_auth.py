"""auth 模块离线测试：登录密码哈希、启用状态与重置语义。

约定：仅重定向 config.DATA_DIR 到临时目录，不触碰真实用户配置。
auth 定位是"使用门槛"，因此损坏/缺失配置一律 fail-open（视为未启用）。
"""

import json
from pathlib import Path

import pytest

import iims_server.core.auth as auth
import iims_server.core.config as config


@pytest.fixture
def auth_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    return tmp_path / "cfg"


# ============ 启用状态 ============

def test_missing_file_is_not_configured_and_not_enabled(auth_dir):
    assert auth.is_configured() is False
    assert auth.is_enabled() is False
    # 未启用时校验恒为真（fail-open，调用方通常先问 is_enabled）
    assert auth.verify_password("任意") is True


def test_set_password_enables_login(auth_dir):
    auth.set_password("s3cret")

    assert auth.is_configured() is True
    assert auth.is_enabled() is True
    assert auth.verify_password("s3cret") is True
    assert auth.verify_password("wrong") is False


def test_password_file_never_stores_plaintext(auth_dir):
    auth.set_password("plain-text-secret")

    raw = (auth_dir / auth.AUTH_FILENAME).read_text(encoding="utf-8")

    assert "plain-text-secret" not in raw
    payload = json.loads(raw)
    assert payload["algorithm"] == "pbkdf2_sha256"
    assert payload["iterations"] >= 100_000
    assert payload["enabled"] is True
    assert payload["salt"] and payload["hash"]


def test_salt_is_regenerated_each_time(auth_dir):
    """每次设密都换新盐：同一个密码两次落盘内容不同。"""
    auth.set_password("same")
    first = json.loads((auth_dir / auth.AUTH_FILENAME).read_text(encoding="utf-8"))

    auth.set_password("same")
    second = json.loads((auth_dir / auth.AUTH_FILENAME).read_text(encoding="utf-8"))

    assert first["salt"] != second["salt"]
    assert first["hash"] != second["hash"]
    assert auth.verify_password("same") is True


def test_empty_password_rejected(auth_dir):
    with pytest.raises(ValueError):
        auth.set_password("")
    with pytest.raises(ValueError):
        auth.set_password("   ")
    assert auth.is_enabled() is False


def test_password_policy_errors(auth_dir):
    assert auth.password_policy_errors("") == ["密码不能为空"]
    assert auth.password_policy_errors("   ") == ["密码不能为空"]
    assert auth.password_policy_errors("x") == []


# ============ 重置与"暂不启用" ============

def test_clear_password_resets_and_allows_reset_again(auth_dir):
    auth.set_password("first")
    auth.clear_password()

    assert auth.is_configured() is False
    assert auth.is_enabled() is False

    auth.set_password("second")
    assert auth.verify_password("second") is True


def test_clear_password_is_noop_when_missing(auth_dir):
    auth.clear_password()  # 不应抛异常


def test_disable_marks_configured_but_not_enabled(auth_dir):
    """「暂不启用」：记录标记，使后续启动不再引导设密。"""
    auth.disable()

    assert auth.is_configured() is True
    assert auth.is_enabled() is False
    assert auth.verify_password("任意") is True


# ============ 容错（fail-open） ============

def test_corrupt_file_treated_as_not_enabled(auth_dir):
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / auth.AUTH_FILENAME).write_text("{ 不是 json", encoding="utf-8")

    assert auth.is_enabled() is False
    assert auth.verify_password("任意") is True


def test_unknown_algorithm_treated_as_not_enabled(auth_dir):
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / auth.AUTH_FILENAME).write_text(
        json.dumps(
            {"version": 1, "algorithm": "plaintext", "salt": "a", "hash": "b",
             "iterations": 1, "enabled": True}
        ),
        encoding="utf-8",
    )
    assert auth.is_enabled() is False


def test_invalid_base64_payload_treated_as_not_enabled(auth_dir):
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / auth.AUTH_FILENAME).write_text(
        json.dumps(
            {"version": 1, "algorithm": "pbkdf2_sha256", "salt": "!!!",
             "hash": "!!!", "iterations": 1000, "enabled": True}
        ),
        encoding="utf-8",
    )
    # 内容损坏：按未启用处理，而不是抛异常把用户挡在门外
    assert auth.verify_password("任意") is True


def test_unicode_password_roundtrip(auth_dir):
    auth.set_password("中文密码-2026")
    assert auth.verify_password("中文密码-2026") is True
    assert auth.verify_password("中文密码-2025") is False


# ============ 纯函数（服务端复用：记录 ↔ 校验） ============

def test_make_password_record_has_no_enabled_key():
    """记录只描述"密码是什么"，不含"是否启用"——启用与否是文件层的事。"""
    record = auth.make_password_record("Secret123")
    assert set(record) == {"version", "algorithm", "iterations", "salt", "hash"}


def test_make_password_record_is_verifiable():
    record = auth.make_password_record("Secret123")
    assert auth.verify_password_record("Secret123", record) is True
    assert auth.verify_password_record("wrong", record) is False


def test_make_password_record_accepts_fixed_salt_for_determinism():
    salt = b"0123456789abcdef"
    first = auth.make_password_record("Secret123", salt=salt)
    second = auth.make_password_record("Secret123", salt=salt)
    assert first == second


def test_make_password_record_rejects_empty_password():
    with pytest.raises(ValueError):
        auth.make_password_record("   ")


def test_verify_password_record_raises_on_malformed():
    """纯函数严格抛错；fail-open 由调用方决定（桌面端放行、服务端拒绝）。"""
    for bad in [None, "not-a-dict", {"algorithm": "md5"}, {"algorithm": "pbkdf2_sha256"}]:
        with pytest.raises(ValueError):
            auth.verify_password_record("x", bad)


def test_verify_password_record_rejects_bad_base64():
    bad = {
        "algorithm": "pbkdf2_sha256",
        "iterations": 1000,
        "salt": "!!!",
        "hash": "!!!",
    }
    with pytest.raises(ValueError):
        auth.verify_password_record("x", bad)


def test_verify_password_record_rejects_bool_iterations():
    bad = {
        "algorithm": "pbkdf2_sha256",
        "iterations": True,
        "salt": "YQ==",
        "hash": "YQ==",
    }
    with pytest.raises(ValueError):
        auth.verify_password_record("x", bad)


def test_bool_iterations_falls_open_on_desktop(auth_dir):
    """桌面端语义不变：记录非法 → 视为未启用（不把用户锁在门外）。"""
    auth_dir.mkdir(parents=True, exist_ok=True)
    (auth_dir / auth.AUTH_FILENAME).write_text(
        json.dumps(
            {
                "version": 1,
                "algorithm": "pbkdf2_sha256",
                "iterations": True,
                "salt": "YQ==",
                "hash": "YQ==",
                "enabled": True,
            }
        ),
        encoding="utf-8",
    )
    assert auth.verify_password("anything") is True


def test_make_password_record_reads_iterations_at_call_time(monkeypatch):
    """``iterations`` 默认取调用时的现值，而不是定义时绑定的常量。

    这不是洁癖：Task 9/10 的服务端用例需要把迭代次数调低来跑得快（否则每次登录 26 万次派生），
    若默认值在定义时就被绑死，monkeypatch ``auth.ITERATIONS`` 会静默失效——测试变慢且没人知道为什么。
    """
    monkeypatch.setattr(auth, "ITERATIONS", 1000)
    assert auth.make_password_record("Secret123")["iterations"] == 1000
    assert auth.verify_password_record("Secret123", auth.make_password_record("Secret123")) is True
    # 显式传入的值仍然优先
    assert auth.make_password_record("Secret123", iterations=2000)["iterations"] == 2000


def test_make_password_record_rejects_invalid_iterations():
    """不能生成一个自己都验不过的记录（与 verify_password_record 的判据对齐）。"""
    for bad in (True, 0, -5):
        with pytest.raises(ValueError):
            auth.make_password_record("Secret123", iterations=bad)
