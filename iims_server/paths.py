# iims_server/paths.py
"""服务端路径：数据目录、数据库、报告目录、密钥文件。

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


def contained_report_file(rel_path: str):
    """把**相对**报告路径解析成绝对文件，并校验它落在报告根之内。

    两条硬要求（下载口共用这一份实现，安全逻辑绝不复制）：

    1. **包含性校验**：``rel_path`` 是不可信字符串，解析后必须落在 ``reports_dir()``
       之内，否则一个被篡改的路径（``../../etc/passwd``）会变成任意文件读取；
    2. **存在性先判**：``not target.is_file()`` 必须放在前面用 ``or`` 连——目标不是普通文件时
       （例如指向报告根目录本身）``root in target.parents`` 为假，先判存在性才不会漏。

    返回 ``Path | None``；``None`` = 不可用（调用方转 404，不泄露路径细节）。
    """
    if not rel_path:
        return None
    root = reports_dir().resolve()
    target = (data_dir() / rel_path).resolve()
    if not target.is_file() or root not in target.parents:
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
