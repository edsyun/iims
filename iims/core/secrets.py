# iims/core/secrets.py
"""敏感字段静态加密（服务端）：数据库密码、飞书 webhook 等。

威胁模型（规格 §6.1）——必须先说清，否则会被误读成"密码安全了"：

- 能防住：拷走 ``iims.db`` 或数据目录备份的人；
- 防不住：拿到服务器 **root** 的人（可读密钥文件与进程内存）。

与登录密码的关系（别混淆两者）：``core/auth.py`` 的登录密码哈希是**操作门槛**（删掉
``auth.json`` 即可重置），本模块才是**真正的静态加密边界**；但两者都不承诺
"服务器被攻破之后仍然安全"。

定时巡检必须无人值守 → 服务端必须能自动解密 → 密钥只能自动可得（本地文件）。
收益依然真实：明文密码从"散布在数据库文件与每份备份里"收敛到
"**一个 600 权限的密钥文件 + 进程内存**"。

**本模块刻意不读任何全局路径**：密钥路径由调用方传入（服务端读 ``/etc/iims/secret.key``，
测试传 tmp_path）——core 的路径约定是"按现值计算"，这里更进一步：它根本不知道路径。

只依赖标准库 + ``cryptography``（既有依赖，与 project_bundle.py 同款顶层 import）。
"""

from __future__ import annotations

import base64
import hashlib
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

__all__ = [
    "KEY_BYTES",
    "NONCE_BYTES",
    "VERSION",
    "SecretError",
    "KeyMissingError",
    "KeyInvalidError",
    "KeyExistsError",
    "DecryptError",
    "generate_key",
    "write_key",
    "load_key",
    "key_fingerprint",
    "encrypt",
    "decrypt",
]

#: 密钥长度（AES-256）
KEY_BYTES = 32
#: GCM nonce 长度（96 bit 是 GCM 的推荐值）
NONCE_BYTES = 12
#: 密文格式版本（写进 token 前缀，便于将来换算法时并存）
VERSION = 1


class SecretError(Exception):
    """本模块所有错误的基类。"""


class KeyMissingError(SecretError):
    """密钥文件不存在或读不到。"""


class KeyInvalidError(SecretError):
    """密钥内容非法（类型 / 长度不对，或不是十六进制）。"""


class KeyExistsError(SecretError):
    """密钥文件已存在且内容不同：拒绝静默覆盖（会让既有密文永久解不开）。"""


class DecryptError(SecretError):
    """解密失败：版本不支持、密文格式坏、密钥不匹配或被篡改。"""


def generate_key() -> bytes:
    """生成一个新的 32 字节随机密钥。"""
    return os.urandom(KEY_BYTES)


def _require_key(key: bytes) -> None:
    if not isinstance(key, (bytes, bytearray)):
        raise KeyInvalidError(f"密钥必须是 bytes，实际类型：{type(key).__name__}")
    if len(key) != KEY_BYTES:
        raise KeyInvalidError(f"密钥必须是 {KEY_BYTES} 字节，实际 {len(key)} 字节")


def _write_private(path: Path, text: str) -> None:
    """以 0600 写入：先按 0600 创建，再显式 chmod（避免 umask 放宽权限或修掉过宽的旧权限）。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        # fd 的所有权只在 fdopen 成功那一刻才转移；失败时仍归调用方，必须自己关，否则泄漏
        os.close(fd)
        raise
    try:
        with handle:
            handle.write(text)
    finally:
        os.chmod(path, 0o600)


def write_key(path: Path, key: bytes, *, overwrite: bool = False) -> None:
    """把密钥写成十六进制文本（便于备份与肉眼核对），权限 0600。

    **默认拒绝覆盖内容不同的既有密钥**：换掉密钥，库里所有密文立刻永久解不开，
    静默截断等于无声的数据丢失。同一把密钥重复写入是幂等的（配置管理重跑无副作用）；
    确实要轮换时显式传 ``overwrite=True``。
    """
    _require_key(key)
    path = Path(path)
    if path.exists() and not overwrite:
        existing = load_key(path)
        if existing != bytes(key):
            raise KeyExistsError(
                f"密钥文件已存在且内容不同：{path}；覆盖它会使既有密文永久无法解密，"
                "确认要换密钥请显式传 overwrite=True"
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_private(path, key.hex() + "\n")


def load_key(path: Path) -> bytes:
    """读取密钥；缺失抛 ``KeyMissingError``，内容非法抛 ``KeyInvalidError``。"""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise KeyMissingError(f"密钥文件不存在：{path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise KeyMissingError(f"密钥文件无法读取：{path}（{exc}）") from exc
    try:
        key = bytes.fromhex(text)
    except ValueError as exc:
        raise KeyInvalidError(f"密钥文件内容不是合法十六进制：{path}") from exc
    if len(key) != KEY_BYTES:
        raise KeyInvalidError(f"密钥长度应为 {KEY_BYTES} 字节，实际 {len(key)} 字节：{path}")
    return key


def key_fingerprint(key: bytes) -> str:
    """密钥指纹（16 位十六进制）：``doctor`` 用来确认"备份里的密钥是不是这一把"。"""
    _require_key(key)
    return hashlib.sha256(key).hexdigest()[:16]


def _aad(text: str) -> bytes:
    return (text or "").encode("utf-8")


def encrypt(plaintext: str, key: bytes, *, aad: str = "") -> str:
    """加密为 ``v1.<base64url(nonce || 密文+tag)>``。

    ``aad``（附加认证数据）**不加密但参与认证**：把 A 行的密文挪到 B 行时，
    只要两行的 ``aad`` 不同，解密就会失败。服务端约定传 ``"<记录id>:<项目id>"``。
    """
    _require_key(key)
    nonce = os.urandom(NONCE_BYTES)
    blob = AESGCM(key).encrypt(nonce, (plaintext or "").encode("utf-8"), _aad(aad))
    return f"v{VERSION}." + base64.urlsafe_b64encode(nonce + blob).decode("ascii")


def decrypt(token: str, key: bytes, *, aad: str = "") -> str:
    """解密 ``encrypt()`` 产出的 token；任何异常一律变成 ``DecryptError``（不泄露细节）。"""
    _require_key(key)
    prefix, _, body = (token or "").partition(".")
    if prefix != f"v{VERSION}":
        raise DecryptError(f"不支持的密文版本：{prefix or '（空）'}")
    try:
        raw = base64.urlsafe_b64decode(body.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise DecryptError("密文不是合法 base64") from exc
    if len(raw) <= NONCE_BYTES:
        raise DecryptError("密文长度不足")
    nonce, blob = raw[:NONCE_BYTES], raw[NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, blob, _aad(aad)).decode("utf-8")
    except InvalidTag as exc:
        raise DecryptError(
            "解密失败：密钥不匹配、密文被篡改，或该字段与当前记录不对应"
        ) from exc
    except UnicodeDecodeError as exc:
        raise DecryptError("解密结果不是合法 UTF-8") from exc
