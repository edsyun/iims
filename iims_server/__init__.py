"""IIMS 服务端（v1.0）：Web 界面 + 多用户/多角色/多项目。

2.0.0 起本包是仓库**唯一可运行入口**（``iims-server`` / ``python -m iims_server``），
core 引擎位于 ``iims_server.core``，版本号唯一来源也迁移到本模块。

硬边界（AGENTS.md §2）：**本包与 core 绝不 import Qt**。
服务端在无图形环境运行；所有 Web/会话/DAO 概念只允许出现在本包内。

版本号规则 **``x.x.x.buildid``**（历史规则稿见 `docs/_archive/README.md`）：

- 前三段由**人**在发版时定：不兼容变更 / 新功能 / 修 bug；
- 第四段 `buildid` 由**机器**定：优先取 git 提交数；
- **`__version__` 是全仓库唯一的版本号来源**——`pyproject.toml` 用 dynamic 从这里读，
  `scripts/stamp_build.py` 也必须派生，不要再往别处写死。

发布产物里没有 `.git`，正式发布由 `scripts/stamp_build.py` 在构建前把构建信息写进
`iims_server/_buildinfo.py`（已 gitignore）。开发直跑时优先用 git 现算，
避免残留的 stamp 造成"版本号不动"。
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
#: 2.0.0：移除桌面 GUI 与独立 CLI，聚焦服务端运维形态（不兼容变更）。
#: 2.0.1：修复 context_path 部署下再鉴别成功后 303 双前缀 404（issue #1）。
#: 2.0.2：密码重置邮件链路（迁移 0049）、UI 主题改造、告警详情慢 SQL、GitLab CI 镜像构建。
#: 2.1.0：系统部署管理 + CMDB 扩展（迁移 0051）：部署台账/模板/需求单审批/执行与日志/回滚、
#:         部署后健康检查（复用巡检）、变更记录与 365 天保留清理、`RUN_DEPLOYMENT` 能力与
#:         「部署管理」项目导航、CMDB 五个部署页签。
__version__ = "2.1.0"

#: 构建信息：由 scripts/stamp_build.py 在构建前生成（该文件不提交）。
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
    """是否运行在无 `.git` 的冻结发布产物里。

    这种目录里跑 git 只会白费时间（甚至误取到用户自己仓库的提交数），
    因此只认构建时注入的值。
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
