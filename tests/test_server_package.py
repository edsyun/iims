"""服务端包骨架：可离线 import，且与 core 同款硬边界——绝不 import Qt。"""

from __future__ import annotations

import re
from pathlib import Path

from iims import version_string

SERVER_ROOT = Path(__file__).resolve().parents[1] / "iims_server"


def test_package_imports():
    import iims_server

    assert iims_server.__doc__  # 包必须有说明（硬边界写在这里）


def test_qt_scan_helper_matches_import_lines():
    """自检扫描函数本身有效：故意喂一行 Qt import 应被检出。"""
    assert re.search(r"^\s*(import|from)\s+(PySide6|PyQt)", "import PySide6\n", re.M)


def test_server_package_never_imports_qt():
    offenders = []
    for path in sorted(SERVER_ROOT.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*(import|from)\s+(PySide6|PyQt)", text, re.M):
            offenders.append(path.name)
    assert offenders == [], f"iims_server 不允许 import Qt：{offenders}"


def test_cli_version_command(capsys):
    from iims_server import cli

    assert cli.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"iims-server {version_string()}"


def test_cli_unknown_command_exits_2(capsys):
    from iims_server import cli

    assert cli.main([]) == 2
    assert "用法" in capsys.readouterr().err
