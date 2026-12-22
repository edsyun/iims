# iims_server/db_tools/artifacts.py
"""变更脚本的落盘 / 命名 / 列举：**唯一**碰文件系统的模块（spec §8）。

落点刻意选 ``reports/<slug>/``（既有路径持有者）：零新目录 ⇒ 不动
``storage.apply(layout)``；备份与搬迁口径也不变（AGENTS §2 第 8 条）。
历史报告列表只 glob ``*.html``，所以放这里的 ``.sql`` 不会被它列出来。

文件名**带时分秒**：报告那套"同日同项目覆盖同一份"的语义在这里是错的——覆盖会静默
销毁 DBA 已经下载过的脚本。

库名清洗**真的会改字**（``pos-test`` → ``postest``；任何非 ASCII 库名 → ``db``），
所以两个不同的库对可能清洗成同一个文件名。规则：**只有清洗确实改了字**才在库对后面
补 6 位 SHA-1 摘要（摘要取原始 ``源库\\0目标库``），把撞名重新分开；没被改字的普通
ASCII 库名保持计划里那份可读名字，逐字不变。
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime
from pathlib import Path

from iims_server.core.projects import is_safe_slug
from iims_server.core.report import safe_name_component
from iims_server import paths

__all__ = ["list_scripts", "script_filename", "write_script"]

#: MySQL 库名的合法字符（其余一律过滤掉，防路径注入）。
_DB_NAME_RE = re.compile(r"[^0-9A-Za-z_$]")

#: 文件名后缀：`_<YYYY-MM-DD>_<HHMMSS>.sql`
_STAMP_FORMAT = "%Y-%m-%d_%H%M%S"

#: 撞名摘要长度（6 位十六进制 = 24 bit；同项目同秒内撞上的概率可忽略）。
_DIGEST_CHARS = 6


def _clean_db_name(name: str) -> str:
    cleaned = _DB_NAME_RE.sub("", name or "")
    return cleaned or "db"


def _was_cleaned(raw: str, cleaned: str) -> bool:
    """清洗是否**真的改了字**（含"空名回退成 db"）。"""
    return cleaned != (raw or "")


def _pair_digest(source_db: str, target_db: str) -> str:
    """原始库名对的短摘要：只为在清洗撞名时区分文件名，**不是**密码学用途。"""
    raw = f"{source_db}\x00{target_db}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:_DIGEST_CHARS]


def script_filename(project_name: str, source_db: str, target_db: str,
                    when: datetime) -> str:
    """`<项目名>_变更脚本_<源库>_to_<目标库>[_<摘要>]_<YYYY-MM-DD_HHMMSS>.sql`。

    ``_<摘要>`` 只在库名被 `_clean_db_name()` 改动时出现：普通 ASCII 库名逐字保持
    计划里的可读名字；被改动过的（``pos-test``、中文库名、空名）挂 6 位摘要，
    避免两个不同的库清洗成同一个文件名而**静默覆盖**。
    """
    label = safe_name_component(project_name)
    source = _clean_db_name(source_db)
    target = _clean_db_name(target_db)
    prefix = f"{label}_变更脚本" if label else "变更脚本"
    pair = f"{source}_to_{target}"
    if _was_cleaned(source_db, source) or _was_cleaned(target_db, target):
        pair = f"{pair}_{_pair_digest(source_db, target_db)}"
    return f"{prefix}_{pair}_{when.astimezone():{_STAMP_FORMAT}}.sql"


def _checked_slug(slug: str) -> str:
    """校验 slug 是 `reports/` 下的**单个**普通目录名（防目录穿越 / 任意建目录）。

    先走 `core.projects.is_safe_slug()`（真实 slug 的权威校验）；它只认 ASCII 字符集
    ``[A-Za-z0-9][A-Za-z0-9._-]*``，而本模块的既有用例用的是中文目录名（见
    ``tests/test_db_tools_artifacts.py``，该项已记为 out-of-scope），直接套会把那两条
    用例判红。于是它不过时再按**同一条结构规则**（单层、非空、≤64、不以点结尾、
    不是 ``.``/``..``）兜底，**只放宽字符集**——拼出来的目录必须仍是
    `reports_dir()` 的直接子层。
    """
    if is_safe_slug(slug):
        return slug
    if not slug or len(slug) > 64:
        raise ValueError(f"项目标识非法：{slug!r}")
    if "\x00" in slug or "/" in slug or "\\" in slug:
        raise ValueError(f"项目标识非法：{slug}")
    if slug in (".", "..") or slug.endswith("."):
        raise ValueError(f"项目标识非法：{slug}")
    return slug


def _script_dir(slug: str, *, create: bool) -> Path:
    """项目的脚本目录（`reports/<slug>/`）；``create=True`` 时不存在就建。

    先过 `_checked_slug()`——**先校验再 mkdir**，非法 slug 一个目录都不许建。
    """
    directory = paths.reports_dir() / _checked_slug(slug)
    if create:
        directory.mkdir(parents=True, exist_ok=True)
    return directory


def write_script(slug: str, filename: str, text: str) -> Path:
    """写脚本：**先写临时名再 replace**，失败不留半个文件（照 `executor._write_report`）。

    返回绝对路径。``filename`` 由本模块的 `script_filename()` 生成（不含路径分隔符），
    这里再挡一道：含分隔符、NUL、或空/``.``/``..`` 直接拒绝。NUL 必须显式挡：漏过去
    会在 ``write_text`` 里冒成英文的 ``ValueError: embedded null byte``。
    """
    if (not filename or filename in (".", "..")
            or "/" in filename or "\\" in filename or "\x00" in filename):
        raise ValueError(f"非法的脚本文件名：{filename!r}")
    directory = _script_dir(slug, create=True)
    target = directory / filename
    temporary = directory / f".{filename}.{uuid.uuid4().hex}.tmp"
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(target)
    return target


def list_scripts(slug: str) -> list[dict]:
    """列出项目报告目录下的 ``.sql``，**按修改时间倒序**（新的在前）。

    为什么按 mtime 而不是按文件名倒序：时间戳在名字的**最后**一段，库名对在它前面，
    所以字典序由库名对主导——``zdb_to_t_..._100000.sql`` 会排在
    ``adb_to_t_..._120000.sql`` 前面，把旧脚本报成"最新"。真实用法正是"一个项目、
    若干库对"，按 mtime 才是"最新在前"。mtime 并列时用文件名倒序兜底，保证确定性。

    ``slug`` 非法（含分隔符 / ``.`` / ``..`` / NUL）时**抛** ``ValueError`` 而不是返回
    ``[]``：那是调用方 bug 或探测，静默返回空列表会和"项目还没有脚本"混成一样。
    合法但不存在的目录照旧返回 ``[]``。
    """
    directory = _script_dir(slug, create=False)
    if not directory.is_dir():
        return []
    # 每个文件只 stat 一次，同时取 mtime 与大小；取不到的（竞态删除 / 权限）跳过。
    found: list[tuple[float, str, int]] = []
    for path in directory.glob("*.sql"):
        try:
            stat = path.stat()
        except OSError:
            continue
        # 向上取整：2560 B → 3 KB（`round` 会给出 2）。0 字节**如实显示 0**
        # ——旧实现的 `max(1, ...)` 会给空文件谎报 1 KB。
        found.append((stat.st_mtime, path.name, (stat.st_size + 1023) // 1024))
    found.sort(reverse=True)
    return [{"name": name, "size_kb": size_kb} for _mtime, name, size_kb in found]
