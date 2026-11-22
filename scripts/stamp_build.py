#!/usr/bin/env python3
"""生成 `iims_server/_buildinfo.py`（打包前调用），把构建号"烤"进产物。

为什么需要它：打包后的 exe/app 里没有 `.git`，运行期算不出 buildid。
`iims_server/__init__.py` 的运行期规则是：

- **打包产物**（Nuitka/PyInstaller）→ 只认这里注入的值；
- **开发直跑**（有 git）→ 优先现算 git 提交数，避免残留的 stamp 让版本号"卡住不动"；
- 两者都没有 → 退化为三段版本 `x.x.x`。

buildid 来源（见 docs/2026-09-14-v0.5-version-display-planning.md §2）：

- 默认 `git rev-list --count HEAD`（单调、可重现、不需要 CI）；
- 可用环境变量 `BUILD_ID` 覆盖（例如从压缩包构建、或由 CI 注入）；
- 都拿不到时写空串（产物显示三段版本）。

用法：
    .venv/bin/python scripts/stamp_build.py                 # 生成 iims_server/_buildinfo.py
    .venv/bin/python scripts/stamp_build.py --clean         # 删掉它（回到开发直跑）
    .venv/bin/python scripts/stamp_build.py --shell-vars    # 打印 sh 可 eval 的变量
    .venv/bin/python scripts/stamp_build.py --bat-vars F    # 写 Windows 可 call 的变量文件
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

#: Windows 的 FILEVERSION 是 4×16bit，每段必须 ≤65535
WINDOWS_FIELD_MAX = 65536

BUILDINFO_PATH = ROOT / "iims_server" / "_buildinfo.py"

#: 生成的模块内容模板（中文注释说明来源，避免有人以为可以手改）
_TEMPLATE = '''"""构建信息（由 scripts/stamp_build.py 生成，请勿手工编辑、也不要提交）。

本文件用于把构建号"烤"进打包产物：打包后没有 .git，运行期算不出 buildid。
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


def file_version() -> str:
    """Windows 文件版本：`x.x.x.<buildid % 65536>`（每段 ≤65535，超出按取模处理）。"""
    identifier = _resolve_build_id()
    number = int(identifier) % WINDOWS_FIELD_MAX if identifier.isdigit() else 0
    return f"{__version__}.{number}"


def app_version() -> str:
    """应用内展示的版本（macOS 的 CFBundleShortVersionString 只允许 1–3 段，故这里是三段）。"""
    return __version__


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
    parser = argparse.ArgumentParser(description="生成/清理打包用的构建信息")
    parser.add_argument("--clean", action="store_true", help="删除 iims_server/_buildinfo.py")
    parser.add_argument("--shell-vars", action="store_true",
                        help="打印 sh 可 eval 的变量（APP_VERSION/BUILD_ID/FILE_VERSION/FULL_VERSION）")
    parser.add_argument("--bat-vars", metavar="FILE",
                        help="把 set \"VAR=...\" 写进文件，供 Windows 批处理 call")
    args = parser.parse_args(argv)

    if args.shell_vars:
        print(f"APP_VERSION={app_version()}")
        print(f"BUILD_ID={_resolve_build_id() or 0}")
        print(f"FILE_VERSION={file_version()}")
        print(f"FULL_VERSION={full_version()}")
        return 0

    if args.bat_vars:
        lines = [
            f'set "APP_VERSION={app_version()}"',
            f'set "BUILD_ID={_resolve_build_id() or 0}"',
            f'set "FILE_VERSION={file_version()}"',
            f'set "FULL_VERSION={full_version()}"',
        ]
        Path(args.bat_vars).write_text("\r\n".join(lines) + "\r\n", encoding="utf-8")
        return 0

    if args.clean:
        BUILDINFO_PATH.unlink(missing_ok=True)
        print(f"已删除 {_display(BUILDINFO_PATH)}（回到开发直跑模式）")
        return 0

    path = write_buildinfo()
    identifier = _resolve_build_id() or "（无，产物将显示三段版本）"
    print(f"已写入 {_display(path)}")
    print(f"  发布版本 : {app_version()}")
    print(f"  构建号   : {identifier}")
    print(f"  完整版本 : {full_version()}")
    print(f"  Windows 文件版本 : {file_version()}")
    if _resolve_build_id().isdigit() and int(_resolve_build_id()) >= WINDOWS_FIELD_MAX:
        print(f"  提示：构建号 ≥ {WINDOWS_FIELD_MAX}，Windows 文件版本已按取模处理")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
