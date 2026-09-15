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
from typing import Mapping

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
    "make_password_record",
    "verify_password_record",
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


def _derive(password: str, salt: bytes, iterations: int, key_bytes: int) -> bytes:
    """PBKDF2-HMAC-SHA256 派生（纯函数；桌面端与服务端共用同一份实现）。"""
    return hashlib.pbkdf2_hmac(
        "sha256", (password or "").encode("utf-8"), salt, iterations, dklen=key_bytes
    )


def make_password_record(
    password: str, *, iterations: int | None = None, salt: bytes | None = None
) -> dict:
    """生成可入库的密码记录（**不含** enabled）；不读写文件、不依赖全局路径。

    ``salt`` 可显式传入以得到确定性结果（测试用）；默认每次随机。
    服务端把它整份存进 ``user.password_json`` 列。

    ``iterations`` 默认取**调用时**的 ``ITERATIONS`` 现值（不是定义时绑定的常量）：
    与 AGENTS.md §2 第 5 条"按现值计算"同一条约定——用例可以把 ``ITERATIONS`` 调低来跑得快，
    Task 9/10 的服务端用例正需要这一点。显式传入的值优先。
    """
    if not (password or "").strip():
        raise ValueError("密码不能为空")
    iterations = ITERATIONS if iterations is None else iterations
    # 与 verify_password_record 的判据保持一致：不能生成一个自己都验不过的记录
    if not isinstance(iterations, int) or isinstance(iterations, bool) or iterations <= 0:
        raise ValueError("PBKDF2 迭代次数非法")
    salt = os.urandom(_SALT_BYTES) if salt is None else salt
    return {
        "version": 1,
        "algorithm": _ALGORITHM,
        "iterations": iterations,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(
            _derive(password, salt, iterations, _KEY_BYTES)
        ).decode("ascii"),
    }


def verify_password_record(password: str, record: Mapping) -> bool:
    """校验密码记录；记录结构非法时抛 ``ValueError``。

    **刻意不在这里决定 fail-open / fail-closed**：桌面端把损坏的配置当"未启用"放行，
    服务端必须当"拒绝登录"。两边语义不同，所以纯函数只回答两件事：
    结构对不对（抛错）、密码对不对（返回 bool）。
    """
    if not isinstance(record, Mapping):
        raise ValueError("密码记录不是映射")
    if record.get("algorithm") != _ALGORITHM:
        raise ValueError(f"不支持的密码算法：{record.get('algorithm')!r}")
    iterations = record.get("iterations")
    if not isinstance(iterations, int) or isinstance(iterations, bool) or iterations <= 0:
        raise ValueError("PBKDF2 迭代次数非法")
    salt_text, hash_text = record.get("salt"), record.get("hash")
    if not isinstance(salt_text, str) or not isinstance(hash_text, str):
        raise ValueError("密码记录缺少 salt/hash")
    try:
        salt = base64.b64decode(salt_text, validate=True)
        expected = base64.b64decode(hash_text, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("salt/hash 不是合法 base64") from exc
    digest = _derive(password or "", salt, iterations, len(expected) or _KEY_BYTES)
    return hmac.compare_digest(digest, expected)


def set_password(password: str) -> None:
    """设置（或更换）登录密码；空密码抛 ValueError。

    每次都生成新的随机盐；写入走原子写，避免中途失败留下半个文件。
    """
    errors = password_policy_errors(password)
    if errors:
        raise ValueError(errors[0])
    payload = {"version": 1, "enabled": True, **make_password_record(password)}
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(_auth_path(), payload)


def verify_password(password: str) -> bool:
    """校验密码；未启用密码时恒为 True（调用方通常先问 is_enabled）。

    文件缺失/损坏一律 fail-open：本功能是使用门槛，配置坏了宁可放行，
    也不要把用户锁在门外（原有语义，保持不变）。
    """
    data = _load()
    if not data:
        return True
    try:
        return verify_password_record(password, data)
    except ValueError:
        return True


def clear_password() -> None:
    """删除 auth.json（= 重置登录密码）；文件不存在时无操作。"""
    try:
        _auth_path().unlink()
    except OSError:
        pass
