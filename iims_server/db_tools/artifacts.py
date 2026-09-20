# iims_server/db_tools/artifacts.py
"""变更脚本的落盘 / 命名 / 列举：**唯一**碰文件系统的模块（spec §8）。

落点刻意选 ``reports/<slug>/``（既有路径持有者）：零新目录 ⇒ 不动
``storage.apply(layout)``；备份与搬迁口径也不变（AGENTS §2 第 8 条）。
历史报告列表只 glob ``*.html``，所以放这里的 ``.sql`` 不会被它列出来。

文件名**带时分秒**：报告那套"同日同项目覆盖同一份"的语义在这里是错的——覆盖会静默
销毁 DBA 已经下载过的脚本。
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime

from iims.core.report import safe_name_component
from iims_server import paths

__all__ = ["list_scripts", "script_filename", "write_script"]

#: MySQL 库名的合法字符（其余一律过滤掉，防路径注入）。
_DB_NAME_RE = re.compile(r"[^0-9A-Za-z_$]")

#: 文件名后缀：`_<YYYY-MM-DD>_<HHMMSS>.sql`
_STAMP_FORMAT = "%Y-%m-%d_%H%M%S"


def _clean_db_name(name: str) -> str:
    cleaned = _DB_NAME_RE.sub("", name or "")
    return cleaned or "db"


def script_filename(project_name: str, source_db: str, target_db: str,
                    when: datetime) -> str:
    """`<项目名>_变更脚本_<源库>_to_<目标库>_<YYYY-MM-DD_HHMMSS>.sql`。"""
    label = safe_name_component(project_name)
    source = _clean_db_name(source_db)
    target = _clean_db_name(target_db)
    prefix = f"{label}_变更脚本" if label else "变更脚本"
    return f"{prefix}_{source}_to_{target}_{when.astimezone():{_STAMP_FORMAT}}.sql"


def _script_dir(slug: str):
    """项目的脚本目录（`reports/<slug>/`），不存在就建。"""
    directory = paths.reports_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def write_script(slug: str, filename: str, text: str):
    """写脚本：**先写临时名再 replace**，失败不留半个文件（照 `executor._write_report`）。

    返回绝对路径。``filename`` 由本模块的 `script_filename()` 生成（不含路径分隔符），
    这里再挡一道：含分隔符或 ``..`` 直接拒绝。
    """
    if "/" in filename or "\\" in filename or filename in ("", ".", ".."):
        raise ValueError(f"非法的脚本文件名：{filename}")
    directory = _script_dir(slug)
    target = directory / filename
    temporary = directory / f".{filename}.{uuid.uuid4().hex}.tmp"
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(target)
    return target


def list_scripts(slug: str) -> list[dict]:
    """列出项目报告目录下的 ``.sql``（文件名倒序 = 时间倒序，因为时间戳就在名字里）。"""
    directory = paths.reports_dir() / slug
    if not directory.is_dir():
        return []
    items: list[dict] = []
    for path in sorted(directory.glob("*.sql"), reverse=True):
        try:
            size = path.stat().st_size
        except OSError:
            continue
        items.append({"name": path.name, "size_kb": max(1, round(size / 1024))})
    return items
