"""IIMS（Intelligent Inspection Management System）—— 服务端智能巡检系统。

包结构（2.0.0 起只保留服务端一个形态，桌面 GUI 与独立 CLI 均已移除）：
- iims.core：巡检核心引擎（仅标准库 + requests，由 iims_server 复用）
- iims_server：服务端（FastAPI + SQLite + 服务端渲染）；唯一入口是 ``iims-server`` /
  ``python -m iims_server``。本包 ``iims`` 只承载版本号与 core 引擎，不再提供可运行入口。

版本号规则 **``x.x.x.buildid``**（见 docs/2026-09-14-v0.5-version-display-planning.md）：

- 前三段由**人**在发版时定：不兼容变更 / 新功能 / 修 bug；
- 第四段 `buildid` 由**机器**定：优先取 git 提交数；
- **`__version__` 是全仓库唯一的版本号来源**——`pyproject.toml` 用 dynamic 从这里读，
  三个构建脚本也必须派生（`scripts/stamp_build.py`），不要再往别处写死。

打包产物里没有 `.git`，所以正式发布的包由 `scripts/stamp_build.py` 在构建前把构建信息写进
`iims/_buildinfo.py`（已 gitignore）。开发直跑时优先用 git 现算，避免残留的 stamp 造成"版本号不动"。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

__all__ = [
    "__version__",
    "build_id",
    "build_time",
    "git_revision",
    "version_string",
    "version_tuple",
]

#: 发布版本（前三段，人定）。改这里就够了，其余全部派生。
#: 2.0.0：移除桌面 GUI，聚焦服务端运维形态（不兼容变更）。
__version__ = "2.0.0"

#: 构建信息：由 scripts/stamp_build.py 在打包前生成（该文件不提交）。
#: 缺失（开发直跑）时下面几个常量为空串，运行期再按 git 兜底。
try:  # pragma: no cover - 取决于是否已注入
    from ._buildinfo import (  # type: ignore[import-not-found]
        BUILD_ID as _STAMPED_BUILD_ID,
        BUILD_TIME as _STAMPED_BUILD_TIME,
        GIT_REVISION as _STAMPED_GIT_REVISION,
    )
except ImportError:  # pragma: no cover - 开发环境的常态
    _STAMPED_BUILD_ID = ""
    _STAMPED_BUILD_TIME = ""
    _STAMPED_GIT_REVISION = ""

_git_commit_count_cache: str | None = None
_git_revision_cache: str | None = None


def _is_packaged() -> bool:
    """是否运行在打包产物里（Nuitka 编译后 / PyInstaller 冻结后）。

    打包目录里没有 `.git`，此时去跑 git 只会白费时间（甚至误取到用户自己仓库的提交数），
    因此这种情形**只认构建时注入的值**。
    """
    return bool(globals().get("__compiled__")) or bool(getattr(sys, "frozen", False))


def _run_git(*args: str) -> str:
    """在包目录里跑一条 git 命令；失败（没装 git / 不是仓库 / 超时）返回空串。"""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def build_id() -> str:
    """构建序号（第四段）：打包产物用注入值，开发直跑优先用 git 提交数。

    拿不到（无 git、非仓库、无 stamp）时返回空串，此时 `version_string()` 退化为三段版本。
    """
    global _git_commit_count_cache
    if _is_packaged():
        return _STAMPED_BUILD_ID
    if _git_commit_count_cache is None:
        text = _run_git("rev-list", "--count", "HEAD")
        _git_commit_count_cache = text if text.isdigit() else ""
    return _git_commit_count_cache or _STAMPED_BUILD_ID


def build_time() -> str:
    """构建时间（仅打包产物有；开发直跑为空串）。"""
    return _STAMPED_BUILD_TIME


def git_revision() -> str:
    """短提交号：打包产物用注入值，开发直跑现算。"""
    global _git_revision_cache
    if _is_packaged():
        return _STAMPED_GIT_REVISION
    if _git_revision_cache is None:
        _git_revision_cache = _run_git("rev-parse", "--short", "HEAD")
    return _git_revision_cache or _STAMPED_GIT_REVISION


def version_string() -> str:
    """完整版本号：``x.x.x.buildid``；拿不到 buildid 时退化为 ``x.x.x``。"""
    identifier = build_id()
    return f"{__version__}.{identifier}" if identifier else __version__


def version_tuple(text: str | None = None) -> tuple[int, int, int, int]:
    """把版本字符串切成**四位定长**数字元组，供比较用。

    比较版本必须走这里——按字符串比会得到错误结果（`"1.0.0.10" < "1.0.0.9"`）。
    非数字段（如注入失败时的异常值）按 0 计；缺段补 0。
    传 `None`（默认）表示"用当前版本"；显式传空串表示"版本未知"，得到全 0。
    """
    parts = (version_string() if text is None else text).split(".")
    numbers: list[int] = []
    for part in parts[:4]:
        digits = "".join(char for char in part if char.isdigit())
        numbers.append(int(digits) if digits else 0)
    while len(numbers) < 4:
        numbers.append(0)
    return numbers[0], numbers[1], numbers[2], numbers[3]
