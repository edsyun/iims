"""Task 4：服务端密文存取层（`iims_server/secretstore.py`）。

测的是**服务端**那一层的三条语义（规格 §8.4 / §11 / §12）：AAD 绑定到"记录 + 项目"、
空串 = 没有这个秘密、解密失败降级成中文原因而**绝不抛到页面**。

本模块只依赖 `iims_server.core.secrets`（复用，不重写 AES-GCM）与 `iims_server.paths`（纯标准库），
**刻意不写** `pytest.importorskip("fastapi")`——它连 fastapi 都不 import，加跳过只会让
"密文绑记录"这条口径在桌面端 `.venv` 里永远不被检查（与 `tests/test_server_models.py` 同款判断）。
密钥路径由 `tests/conftest.py` 的 autouse 夹具统一重定向到 tmp_path，本模块再按用例显式覆盖，
**任何用例都不会写到真实用户目录 / `/etc/iims`**。
"""

from __future__ import annotations

import logging

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import secretstore

#: 密文是**文本**（`"v1.<base64url(nonce||ct+tag)>"`），不是 bytes。
_CIPHER_PREFIX = "v1."

#: uuid4().hex 形状的记录 id（检查项主键）；两条不同记录 = 同项目不同行。
ITEM_A = "0123456789abcdef0123456789abcdef"
ITEM_B = "fedcba9876543210fedcba9876543210"
#: `core.projects.make_slug()` 形状的 slug——**AAD 的 project_id 一律是 slug**（§0.2 第 13 条）。
PROJECT_X = "p-0001"
PROJECT_Y = "p-0002"
#: 项目 webhook 的固定 record_id（Task 5/6 照抄模块 docstring 的约定）。
WEBHOOK_RECORD = "feishu_webhook"


@pytest.fixture
def key() -> bytes:
    return core_secrets.generate_key()


def test_encrypt_decrypt_roundtrip(key):
    """往返得到原文；密文以 `v1.` 开头、不等于原文；页面路径也能拿到明文。"""
    token = secretstore.encrypt_secret("SmokeP@ss123", key, record_id=ITEM_A, project_id=PROJECT_X)

    assert token.startswith(_CIPHER_PREFIX)
    assert token != "SmokeP@ss123"
    assert (
        secretstore.decrypt_secret(token, key, record_id=ITEM_A, project_id=PROJECT_X)
        == "SmokeP@ss123"
    )
    assert secretstore.decrypt_or_reason(
        token, key, record_id=ITEM_A, project_id=PROJECT_X
    ) == (True, "SmokeP@ss123")


def test_ciphertext_is_bound_to_its_record(key):
    """**本任务最关键的一条**：A 行（item A + 项目 X）的密文，换记录 id 或换项目 id 都必须解不开。

    AAD 的唯一构造点是 `core.secrets.record_aad(record_id, project_id)`，任一分量不同
    就应当认证失败 → `DecryptError`。末尾的"反向对照"同时排除了"密钥本身就错"这种假绿。
    """
    token = secretstore.encrypt_secret("A 行的密码", key, record_id=ITEM_A, project_id=PROJECT_X)

    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(token, key, record_id=ITEM_B, project_id=PROJECT_X)
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(token, key, record_id=ITEM_A, project_id=PROJECT_Y)

    # 页面路径同样只是"读不到"，而不是把异常抛出去
    assert secretstore.decrypt_or_reason(
        token, key, record_id=ITEM_B, project_id=PROJECT_X
    ) == (False, secretstore.DECRYPT_FAILED)
    assert secretstore.decrypt_or_reason(
        token, key, record_id=ITEM_A, project_id=PROJECT_Y
    ) == (False, secretstore.DECRYPT_FAILED)

    # 反向对照：原记录 + 原项目照常解开（证明上面两条失败不是"密钥本身就不对"）
    assert (
        secretstore.decrypt_secret(token, key, record_id=ITEM_A, project_id=PROJECT_X)
        == "A 行的密码"
    )


def test_webhook_identity_uses_the_documented_record_id(key):
    """项目 webhook 用 `record_aad("feishu_webhook", <slug>)`——字符串常量也是记录身份，绑 slug。"""
    webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/abc"
    token = secretstore.encrypt_secret(
        webhook, key, record_id=WEBHOOK_RECORD, project_id=PROJECT_X
    )

    assert (
        secretstore.decrypt_secret(token, key, record_id=WEBHOOK_RECORD, project_id=PROJECT_X)
        == webhook
    )
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(token, key, record_id=WEBHOOK_RECORD, project_id=PROJECT_Y)


def test_empty_token_is_not_an_error(key):
    """空串 `""` = 没有这个秘密：不加密、不报错、页面显示"未设置"。"""
    assert (
        secretstore.encrypt_secret("", key, record_id=ITEM_A, project_id=PROJECT_X) == ""
    )
    assert secretstore.decrypt_secret("", key, record_id=ITEM_A, project_id=PROJECT_X) == ""
    assert secretstore.decrypt_or_reason(
        "", key, record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.NOT_SET)

    # 密钥不可得时，空串仍然是"未设置"：没有秘密要读，轮不到密钥
    assert secretstore.decrypt_or_reason(
        "", None, record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.NOT_SET)


def test_wrong_key_raises_decrypt_error(key):
    """换一把密钥 → `decrypt_secret` 抛 `DecryptError`；页面路径收敛成"密文无法解密"。"""
    token = secretstore.encrypt_secret("secret", key, record_id=ITEM_A, project_id=PROJECT_X)
    other_key = core_secrets.generate_key()

    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(token, other_key, record_id=ITEM_A, project_id=PROJECT_X)
    assert secretstore.decrypt_or_reason(
        token, other_key, record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.DECRYPT_FAILED)


def test_missing_key_is_reported_not_raised(monkeypatch, tmp_path):
    """密钥缺失（`None` 或文件不存在）→ `(False, "密钥不可读")`，**不抛**。"""
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))
    assert secretstore.load_master_key() is None

    token = "v1.AAAA"  # 密文是什么不重要：密钥先不可得，就不该去解
    assert secretstore.decrypt_or_reason(
        token, None, record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.KEY_UNREADABLE)
    # 页面降级路径的真实形状：load_master_key() 的返回值（None）直接喂回去，同样不抛
    assert secretstore.decrypt_or_reason(
        token, secretstore.load_master_key(), record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.KEY_UNREADABLE)


def test_corrupt_key_bytes_are_reported_as_unreadable(key):
    """密钥不是 `None` 但内容不合法（长度/类型错）→ 同样算"密钥不可读"，不抛。"""
    token = secretstore.encrypt_secret("secret", key, record_id=ITEM_A, project_id=PROJECT_X)

    for bad_key in (b"too-short", "not-bytes"):
        assert secretstore.decrypt_or_reason(
            token, bad_key, record_id=ITEM_A, project_id=PROJECT_X
        ) == (False, secretstore.KEY_UNREADABLE)


@pytest.mark.parametrize(
    "token",
    ["not-a-token", "v2.AAAA", "v1.", "v1.!!!!", b"v1.AAAA", None],
)
def test_decrypt_or_reason_never_raises_on_broken_ciphertext(key, token):
    """格式坏 / 版本不支持 / 非字符串 / None → 一律 `(False, 原因)`，**绝不抛异常**。"""
    assert secretstore.decrypt_or_reason(
        token, key, record_id=ITEM_A, project_id=PROJECT_X
    ) == (False, secretstore.DECRYPT_FAILED)


class _ExplodingEq(str):
    """`__eq__` 抛异常的 token：任何"先比较、后进 try"的写法都会让它逃到页面上。

    `str` 子类因此仍然是合法 token 类型（不是蓄意构造的恶意对象），用来把
    "绝不抛到页面"这条硬契约钉在**字面**层面，而不只是"现实输入下成立"。
    """

    def __eq__(self, other: object) -> bool:  # type: ignore[override]
        raise RuntimeError("token.__eq__ 抛异常")


def test_token_with_exploding_equality_is_still_contained(key, caplog):
    """空串判断在 `try` 内 → `token == ""` 自己抛异常时也被兜住（（False, 原因)，不逃）。"""
    token = _ExplodingEq("v1.AAAA")

    with caplog.at_level(logging.ERROR, logger="iims_server.secretstore"):
        assert secretstore.decrypt_or_reason(
            token, key, record_id=ITEM_A, project_id=PROJECT_X
        ) == (False, secretstore.DECRYPT_FAILED)
    assert "RuntimeError" in caplog.text  # 走的是兜底分支，不是别的 except


def test_unexpected_failure_is_logged_but_still_degrades(monkeypatch, key, caplog):
    """兜底分支**可观测**：core API 漂移（意外异常）→ 记 ERROR 日志 + 仍降级。

    对现实契约输入（`str|bytes|None`）这段兜底是**死代码**——core 自己已把 token 类型/格式/空串
    归一成 `DecryptError`、key 问题归一成 `KeyInvalidError`。只有 `core_secrets.decrypt` 行为漂移
    （这里 monkeypatch 成抛 `RuntimeError`）才命中；正因为它是死代码，才必须留痕，否则 core 一改
    就只会表现为"页面突然变成不可读"。
    """
    token = "v1.AAAA"

    def _boom(*args, **kwargs):
        raise RuntimeError("core API 漂移")

    monkeypatch.setattr(core_secrets, "decrypt", _boom)

    with caplog.at_level(logging.ERROR, logger="iims_server.secretstore"):
        assert secretstore.decrypt_or_reason(
            token, key, record_id=ITEM_A, project_id=PROJECT_X
        ) == (False, secretstore.DECRYPT_FAILED)

    records = [r for r in caplog.records if r.name == "iims_server.secretstore"]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].getMessage() == "decrypt_or_reason 意外失败：token 类型 str"
    # 硬要求：只打类型名与固定文案，**绝不**打 token 值（可能含密文）
    assert token not in caplog.text


def test_load_master_key_reads_env_path_at_call_time(monkeypatch, tmp_path):
    """`load_master_key` 按**调用时**的 `IIMS_SECRET_KEY_PATH` 读（路径绝不 import 期固化）。"""
    path = tmp_path / "etc" / "secret.key"
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(path))
    assert secretstore.load_master_key() is None  # 还没写 → None，不抛

    master = core_secrets.generate_key()
    core_secrets.write_key(path, master)
    assert secretstore.load_master_key() == master

    # 换一个路径立刻生效：证明读的是"现值"而不是快照
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "moved.key"))
    assert secretstore.load_master_key() is None


def test_load_master_key_swallows_invalid_content(monkeypatch, tmp_path):
    """密钥文件损坏（非法十六进制）→ `None`，页面降级而不是整页 500。"""
    path = tmp_path / "bad.key"
    path.write_text("这不是十六进制\n", encoding="utf-8")
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(path))

    assert secretstore.load_master_key() is None


def test_aad_identifiers_are_colon_free():
    """守 §0.2 第 13 条的**前提**：喂给 `record_aad` 的标识都不含冒号。

    `core.secrets.record_aad` 只负责拼 `"<记录id>:<项目id>"`，本身**不校验**冒号——
    所以这条钉住的是标识本身：slug 由 `is_safe_slug` 的正则保证，检查项 id 是 `uuid4().hex`，
    webhook 记录 id 是字符串常量。末尾的反证说明为什么这个前提不能破，以及为什么将来要改
    `record_aad` 的编码必须**全链路**一起改（否则既有密文全解不开）。
    """
    from uuid import uuid4

    from iims_server.core.projects import is_safe_slug

    assert is_safe_slug(PROJECT_X) is True
    assert is_safe_slug(PROJECT_Y) is True
    assert is_safe_slug("a:b") is False  # 含冒号的 slug 进不来
    assert ":" not in uuid4().hex
    assert ":" not in WEBHOOK_RECORD
    assert is_safe_slug("p-0001:hainan") is False

    # 反证：`record_aad` 的拼接没有长度前缀，含冒号时两组不同的身份会撞成同一个 AAD
    assert core_secrets.record_aad("a:b", "c") == core_secrets.record_aad("a", "b:c")


@pytest.mark.parametrize(
    "plaintext",
    [
        "第一行\n第二行",  # 换行
        "中文密码：巡检专用",  # 中文
        "!@#$%^&*()_+-=[]{}|;':\",./<>?`~\\",  # 特殊字符
        "SmokeP@ss123",
    ],
)
def test_plaintext_never_appears_in_ciphertext_field(key, plaintext):
    """密文串里搜不到明文（换行/中文/特殊字符各一组），且仍能解回原文。"""
    token = secretstore.encrypt_secret(
        plaintext, key, record_id=ITEM_A, project_id=PROJECT_X
    )

    assert plaintext not in token
    assert plaintext not in token.removeprefix(_CIPHER_PREFIX)
    assert (
        secretstore.decrypt_secret(token, key, record_id=ITEM_A, project_id=PROJECT_X)
        == plaintext
    )
