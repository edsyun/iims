"""登录密码：桌面端的使用门槛（v0.3）。

**定位：门槛，不是加密边界。** 它用于阻止"顺手打开工具"的误入，不能保护数据——
本机任何能运行本程序的人都能直接读取 DATA_DIR 下的配置（含明文数据库密码）与报告目录；
命令行入口 ``iims`` 也不校验密码（cron / CI 必须可用）。
忘记密码时删除 ``auth.json`` 即可重置。

存储：``<DATA_DIR>/auth.json``，只保存 PBKDF2-HMAC-SHA256 的 salt 与哈希，
盐随机、每次设置都重新生成；**明文密码永不落盘、不进日志**。
core 层不依赖 Qt，只用标准库。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path

from . import config

__all__ = [
    "AUTH_FILENAME",
    "ITERATIONS",
    "MIN_PASSWORD_LENGTH",
    "is_configured",
    "is_enabled",
    "disable",
    "set_password",
    "verify_password",
    "clear_password",
    "password_policy_errors",
]

#: 登录配置文件名（与 targets.json 同目录）
AUTH_FILENAME = "auth.json"
#: PBKDF2 迭代次数（默认值；文件里记录实际值，便于将来提升强度）
ITERATIONS = 260_000
#: 盐长度（字节）
_SALT_BYTES = 16
#: 派生密钥长度（字节）
_KEY_BYTES = 32
#: 建议的最短密码长度（仅 UI 提示用；是否强制由界面决定）
MIN_PASSWORD_LENGTH = 6

_ALGORITHM = "pbkdf2_sha256"


def _auth_path() -> Path:
    # 按 DATA_DIR 的现值计算，便于测试与项目作用域一致地重定向。
    return config.DATA_DIR / AUTH_FILENAME


def _load() -> dict | None:
    """读取并校验 auth.json；缺失/损坏/字段非法时返回 None（视为未启用）。"""
    try:
        data = json.loads(_auth_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("algorithm") != _ALGORITHM:
        return None
    if not isinstance(data.get("salt"), str) or not isinstance(data.get("hash"), str):
        return None
    iterations = data.get("iterations")
    if not isinstance(iterations, int) or iterations <= 0:
        return None
    return data


def is_configured() -> bool:
    """auth.json 是否存在（无论启用与否）。

    用于区分"首次运行"与"用户已明确选择不启用密码"：前者需要引导设密，
    后者不应每次启动都打扰用户。想重新设置密码，删除 auth.json 即可。
    """
    return _auth_path().exists()


def is_enabled() -> bool:
    """是否已启用登录密码。

    文件缺失或损坏一律按"未启用"处理（fail-open）：本功能是使用门槛，
    配置损坏时宁可放行也不要让用户被自己锁在门外。
    """
    data = _load()
    return bool(data) and bool(data.get("enabled", True))


def disable() -> None:
    """记录"用户明确选择不启用密码"，使得后续启动不再引导设密。

    写一个不含盐/哈希的标记文件：``is_configured()`` 为真而 ``is_enabled()`` 为假。
    """
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(
        _auth_path(), {"version": 1, "algorithm": _ALGORITHM, "enabled": False}
    )


def password_policy_errors(password: str) -> list[str]:
    """返回密码策略错误列表（空表示通过）；仅做最低限度校验。"""
    if not (password or "").strip():
        return ["密码不能为空"]
    return []


def set_password(password: str) -> None:
    """设置（或更换）登录密码；空密码抛 ValueError。

    每次都生成新的随机盐；写入走原子写，避免中途失败留下半个文件。
    """
    errors = password_policy_errors(password)
    if errors:
        raise ValueError(errors[0])
    salt = os.urandom(_SALT_BYTES)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, ITERATIONS, dklen=_KEY_BYTES
    )
    payload = {
        "version": 1,
        "algorithm": _ALGORITHM,
        "iterations": ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(digest).decode("ascii"),
        "enabled": True,
    }
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(_auth_path(), payload)


def verify_password(password: str) -> bool:
    """校验密码；未启用密码时恒为 True（调用方通常先问 is_enabled）。"""
    data = _load()
    if not data:
        return True
    try:
        salt = base64.b64decode(data["salt"], validate=True)
        expected = base64.b64decode(data["hash"], validate=True)
    except (ValueError, TypeError):
        return True  # 内容损坏：按未启用处理（fail-open）
    digest = hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), salt,
        int(data["iterations"]), dklen=len(expected) or _KEY_BYTES,
    )
    return hmac.compare_digest(digest, expected)


def clear_password() -> None:
    """删除 auth.json（= 重置登录密码）；文件不存在时无操作。"""
    try:
        _auth_path().unlink()
    except OSError:
        pass
