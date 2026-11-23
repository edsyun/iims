#!/usr/bin/env python3
"""生成 `iims_server/_buildinfo.py`（镜像构建前调用），把构建号"烤"进发布产物。

发布产物里没有 `.git`，运行期算不出 buildid，因此构建时把值写进这个被 gitignore 的模块。
开发直跑（有 git）时优先现算提交数，残留的 stamp 不会让版本号"卡住不动"；两者都没有则退化为三段版本。

buildid 来源：默认 `git rev-list --count HEAD`；可用环境变量 `BUILD_ID` 覆盖；
都拿不到时写空串（产物显示三段版本）。历史规则稿见 `docs/_archive/README.md`。

用法：
    .venv/bin/python scripts/stamp_build.py                 # 生成 iims_server/_buildinfo.py
    .venv/bin/python scripts/stamp_build.py --clean         # 删掉它（回到开发直跑）
    .venv/bin/python scripts/stamp_build.py --shell-vars    # 打印 BUILD_ID / FULL_VERSION
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from iims_server import __version__, build_id, git_revision  # noqa: E402  需先插入 ROOT

BUILDINFO_PATH = ROOT / "iims_server" / "_buildinfo.py"

#: 生成的模块内容模板（中文注释说明来源，避免有人以为可以手改）
_TEMPLATE = '''"""构建信息（由 scripts/stamp_build.py 生成，请勿手工编辑、也不要提交）。

本文件用于把构建号"烤"进发布产物：镜像里没有 .git，运行期算不出 buildid。
开发直跑时 `iims_server/__init__.py` 会优先用 git 现算，因此这个文件存在也不会让版本号卡住。
"""

BUILD_ID = {build_id!r}
BUILD_TIME = {build_time!r}
GIT_REVISION = {revision!r}
'''


def _display(path: Path) -> str:
    """尽量显示相对仓库的路径；不在仓库下时退回绝对路径（不要为此报错）。"""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _resolve_build_id() -> str:
    """确定 buildid：环境变量 > git 提交数 > 空串。"""
    from_env = (os.environ.get("BUILD_ID") or "").strip()
    if from_env:
        return from_env
    return build_id()


def full_version() -> str:
    """完整版本号 `x.x.x.buildid`（界面、报告、关于对话框用这个）。"""
    identifier = _resolve_build_id()
    return f"{__version__}.{identifier}" if identifier else __version__


def write_buildinfo() -> Path:
    BUILDINFO_PATH.write_text(
        _TEMPLATE.format(
            build_id=_resolve_build_id(),
            build_time=datetime.now().astimezone().isoformat(timespec="seconds"),
            revision=git_revision(),
        ),
        encoding="utf-8",
    )
    return BUILDINFO_PATH


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成/清理构建注入信息")
    parser.add_argument("--clean", action="store_true", help="删除 iims_server/_buildinfo.py")
    parser.add_argument("--shell-vars", action="store_true",
                        help="打印 sh 可 eval 的 BUILD_ID / FULL_VERSION")
    args = parser.parse_args(argv)

    if args.shell_vars:
        print(f"BUILD_ID={_resolve_build_id() or 0}")
        print(f"FULL_VERSION={full_version()}")
        return 0

    if args.clean:
        BUILDINFO_PATH.unlink(missing_ok=True)
        print(f"已删除 {_display(BUILDINFO_PATH)}（回到开发直跑模式）")
        return 0

    path = write_buildinfo()
    identifier = _resolve_build_id() or "（无，产物将显示三段版本）"
    print(f"已写入 {_display(path)}")
    print(f"  构建号   : {identifier}")
    print(f"  完整版本 : {full_version()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
