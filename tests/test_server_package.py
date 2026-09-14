# tests/test_server_package.py
"""服务端包骨架：可离线 import，且与 core 同款硬边界——绝不 import Qt。"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from iims import version_string

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOT = REPO_ROOT / "iims_server"
CORE_ROOT = REPO_ROOT / "iims" / "core"

#: Qt 导入的识别规则——**只此一处**，两个用例共用同一个已编译对象（就地复制一份
#: 会让"自检"变成自说自话：改了生产规则它照样通过）。
#:
#: 除了直接 import PySide6/PyQt，还要挡住"经 iims.ui / iims.main 间接进来"——
#: 那才是最可能发生的破口（比如服务端为了复用版本号标签去 import iims.ui）。
#: 已知取舍：源码扫描会把文档字符串里逐字引用的示例也算命中；宁可误报，
#: 也不要漏报（漏报等于这条硬边界形同虚设）。
_QT_IMPORT_RE = re.compile(
    r"^\s*(?:import|from)\s+.*\b(PySide6|PyQt[0-9]?|iims\.ui|iims\.main)\b",
    re.M,
)


def _qt_offenders(root: Path) -> list[str]:
    return [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sorted(root.rglob("*.py"))
        if _QT_IMPORT_RE.search(path.read_text(encoding="utf-8"))
    ]


def test_qt_scan_regex_matches_every_shape_we_care_about():
    """自检规则本身：这些写法都必须被命中，否则它就是个永远为真的假守卫。"""
    for line in [
        "import PySide6",
        "from PySide6.QtCore import QObject",
        "from PyQt5 import QtWidgets",
        "import os, PySide6",
        "from iims.ui.about_dialog import version_label",
        "import iims.main",
    ]:
        assert _QT_IMPORT_RE.search(line), f"扫描规则漏掉了：{line}"


def test_qt_scan_regex_ignores_legitimate_lines():
    """反向自检：允许的写法不能被误判（注释里提到也不算命中）。"""
    for line in [
        "import iims.core",
        "from iims.core import auth",
        "from iims import version_string",
        "# 服务端不许 import iims.ui",
    ]:
        assert not _QT_IMPORT_RE.search(line), f"扫描规则误报了：{line}"


def test_server_package_never_imports_qt():
    assert _qt_offenders(SERVER_ROOT) == []


def test_core_never_imports_qt():
    """core 的边界是同一条（AGENTS.md §2 第 1 条），顺手一起守。"""
    assert _qt_offenders(CORE_ROOT) == []


def test_cli_version_command(capsys):
    from iims_server import cli

    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"iims-server {version_string()}"


def test_cli_help_goes_to_stdout_and_exits_0(capsys):
    from iims_server import cli

    assert cli.main(["--help"]) == 0
    captured = capsys.readouterr()
    assert "用法" in captured.out and captured.err == ""


def test_cli_no_args_prints_usage_to_stderr_and_exits_2(capsys):
    from iims_server import cli

    assert cli.main([]) == 2
    captured = capsys.readouterr()
    assert "用法" in captured.err and captured.out == ""


def test_cli_unknown_command_exits_2(capsys):
    """未知命令是**另一个分支**（会打印「未知命令」），必须单独覆盖。"""
    from iims_server import cli

    assert cli.main(["frobnicate"]) == 2
    captured = capsys.readouterr()
    assert "未知命令" in captured.err and "frobnicate" in captured.err


def test_module_entry_point_prints_version():
    """``python -m iims_server`` 必须与 console script 一样可用（__main__.py 的接线）。"""
    result = subprocess.run(
        [sys.executable, "-m", "iims_server", "--version"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == f"iims-server {version_string()}"
