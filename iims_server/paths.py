# iims_server/paths.py
"""服务端路径：数据目录、数据库、报告目录、密钥文件。

它还承担**报告路径包含性校验**（:func:`contained_report_file`）：用户可控 / 库里存着的
``report_path`` 是不可信字符串，必须在读文件前判定它落在报告根之内 —— 这是下载口与预览口
共用的安全判定，不是普通的路径拼接工具。

**全部按调用时读取环境变量**（AGENTS.md §2.5：路径绝不模块级固化）——
测试用 ``monkeypatch.setenv`` 重定向，不需要去 patch 模块内部符号。

默认值取规格 §9.2 的部署布局：
  /var/lib/iims/   数据（iims.db + reports/）
  /etc/iims/       密钥与 env（**与数据分开放**，见规格 §6.2）
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from pathlib import Path

__all__ = [
    "DATA_DIR_ENV",
    "SECRET_KEY_ENV",
    "data_dir",
    "reports_dir",
    "contained_report_file",
    "db_file",
    "secret_key_file",
    "deploy_root",
    "deploy_tmp_dir",
    "has_control_chars",
    "deploy_input_path",
]

#: 数据目录环境变量（部署时由 systemd 注入，开发/测试用它重定向）
DATA_DIR_ENV = "IIMS_DATA_DIR"
#: 密钥文件环境变量（覆盖默认的 /etc/iims/secret.key）
SECRET_KEY_ENV = "IIMS_SECRET_KEY_PATH"

_DEFAULT_DATA_DIR = "/var/lib/iims"
_DEFAULT_SECRET_KEY = "/etc/iims/secret.key"


def data_dir() -> Path:
    """数据目录（默认 ``/var/lib/iims``）。"""
    return Path(os.environ.get(DATA_DIR_ENV) or _DEFAULT_DATA_DIR)


def reports_dir() -> Path:
    """报告目录：``<数据目录>/reports``（与桌面端 ``reports/<slug>/`` 结构一致）。"""
    return data_dir() / "reports"


def contained_report_file(rel_path: str) -> Path | None:
    """把**相对**报告路径解析成绝对文件，并校验它落在报告根之内。

    两条硬要求（下载口共用这一份实现，安全逻辑绝不复制）：

    1. **包含性校验**：``rel_path`` 是不可信字符串，``resolve()`` 后必须落在
       ``reports_dir()`` 之内，否则一个被篡改的路径（``../../etc/passwd``）会变成任意文件读取；
    2. **畸形输入失败即关闭**：NUL 字节（``embedded null byte``）、超长路径段
       （``File name too long``）、编码失败等会让 ``resolve()`` / ``is_file()`` 抛
       ``ValueError`` / ``OSError`` 的输入，以及**符号链接环**（``resolve()`` 抛
       ``RuntimeError``，不是 ``OSError`` —— 见下方 ``except`` 的注释）——所有这些
       一律**返回 ``None`` 而不是抛**，契约就是 "``None`` = 不可用"，调用方转 404，
       异常不许冒成 500。

    判定顺序：先短路判存在性（``not target.is_file()`` —— 目标是目录时包含性自然也不成立），
    再做包含性校验；两者任一不成立都返回 ``None``。

    返回**绝对、已 resolve** 的 ``Path``；``None`` = 不可用（调用方 404，不泄露路径细节）。
    """
    if not rel_path:
        return None
    root = reports_dir().resolve()
    try:
        target = (data_dir() / rel_path).resolve()
        if not target.is_file():
            return None
    except (ValueError, OSError, RuntimeError):
        # ValueError：NUL 字节等非法路径；OSError：路径过长 / 权限 / ELOOP；
        # RuntimeError：Python 3.11 的 `Path.resolve()` 在**符号链接环**上抛的就是它
        # （`pathlib._raise_symlink_loop`）——**不是 OSError**，漏掉它会让守门函数抛 500。
        return None
    if root not in target.parents:
        return None
    return target


def db_file() -> Path:
    """SQLite 数据库文件：``<数据目录>/iims.db``。"""
    return data_dir() / "iims.db"


def secret_key_file() -> Path:
    """密钥文件：默认 ``/etc/iims/secret.key``，**刻意不在数据目录里**。

    这样"拷走数据目录"或"恢复一份数据备份"都拿不到密钥——正是规格 §6.2 想要的边界。
    """
    return Path(os.environ.get(SECRET_KEY_ENV) or _DEFAULT_SECRET_KEY)


def deploy_root() -> Path:
    """运维预置的服务级部署配置根，按当前数据目录计算。"""
    from .core import config

    return config.DATA_DIR / "deploy"


def deploy_tmp_dir() -> Path:
    """部署运行私有临时目录的父目录。"""
    return deploy_root() / "tmp"


def has_control_chars(value: str) -> bool:
    return any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in value)


def deploy_input_path(
    subtree: str, value: str, *, kind: str = "file", executable: bool = False,
    root: Path | None = None,
) -> tuple[str, Path]:
    """返回留在快照的相对路径和实际使用的绝对路径。失败只报固定中文原因。"""
    if (
        not isinstance(value, str) or not value.strip() or value != value.strip()
        or value.startswith("/") or "\\" in value or has_control_chars(value)
        or re.match(r"^[a-zA-Z]:", value)
    ):
        raise ValueError("请填写部署目录下的相对路径")
    parts = value.split("/")
    if ".." in parts:
        raise ValueError("部署路径不能包含上级目录")
    relative = "/".join(part for part in parts if part not in ("", "."))
    if not relative or re.match(r"^[a-zA-Z]:", relative):
        raise ValueError("请填写部署目录下的相对路径")
    try:
        base = (root if root is not None else deploy_root()).resolve(strict=True)
        allowed = (base / subtree).resolve(strict=True)
        target = (allowed / relative).resolve(strict=True)
        if base not in allowed.parents or allowed not in target.parents:
            raise ValueError("部署路径超出允许目录")
        mode = target.stat().st_mode
    except (OSError, RuntimeError):
        raise ValueError("部署路径不存在或无法读取，请联系运维检查") from None
    regular = stat.S_ISREG(mode)
    directory = stat.S_ISDIR(mode)
    if not (regular and kind in ("file", "either") or directory and kind in ("directory", "either")):
        raise ValueError("部署路径指向的文件类型不符合要求")
    if not (mode & 0o444) or not os.access(target, os.R_OK):
        raise ValueError("部署路径不可读取，请联系运维检查")
    if directory and not os.access(target, os.X_OK):
        raise ValueError("部署目录不可访问，请联系运维检查")
    if executable and (not mode & 0o111 or not os.access(target, os.X_OK)):
        raise ValueError("部署脚本不可执行，请联系运维检查")
    return relative, target
