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
from pathlib import Path

__all__ = [
    "DATA_DIR_ENV",
    "SECRET_KEY_ENV",
    "data_dir",
    "reports_dir",
    "contained_report_file",
    "db_file",
    "secret_key_file",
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
