# tests/test_server_package.py
"""服务端包骨架：可离线 import，且与 core 同款硬边界——绝不 import Qt。"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from iims_server import version_string

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOT = REPO_ROOT / "iims_server"
CORE_ROOT = REPO_ROOT / "iims_server" / "core"

#: Qt 导入的识别规则——**只此一处**，两个用例共用同一个已编译对象（就地复制一份
#: 会让"自检"变成自说自话：改了生产规则它照样通过）。
#:
#: 三种形态都要挡住：
#:   ① 直接导入          import PySide6 / from PySide6.QtCore import QObject / import os, PySide6
#:   ② 直接导入界面包    from iims_server.ui.x import y / import iims_server.main
#:   ③ 经包根间接导入      from iims_server import ui / from iims_server import (main)
#: ③ 是最容易被忽略也最可能发生的破口（服务端为了复用界面层的小工具而 import）；
#: 旧包名 iims.ui / iims.main 也一并挡住，防止历史写法回流。
#: ③ 只挡显式写出 ui/main 的写法（`from iims_server import (ui, main)`）；
#: 单独一行的 `from iims_server import (` 是合法多行导入（见 scheduler.py），不能误报。
#:
#: 刻意**不**用 `.*\b…\b`：那会把「from iims_server.core import auth  # 供 iims.ui 调用」
#: 这种只在行尾注释里提到 Qt 的合法代码误判为违规。
#: 已知取舍：文档字符串里逐字引用导入语句仍会命中——宁可误报，也不要漏报
#: （漏报等于这条硬边界形同虚设）。
_QT_IMPORT_RE = re.compile(
    r"""^\s*(?:
        import\s+(?:[A-Za-z0-9_.]+,\s*)*(?:PySide6|PyQt[0-9]?|(?:iims(?:_server)?)\.(?:ui|main))\b
      | from\s+(?:PySide6|PyQt[0-9]?|(?:iims(?:_server)?)\.(?:ui|main))\b
      | from\s+iims\s+import\s+(?:\(|(?:ui|main)\b)
      | from\s+iims_server\s+import\s+(?:\(\s*(?:ui|main)\b|(?:ui|main)\b)
    )""",
    re.M | re.X,
)


def _qt_offenders(root: Path) -> list[str]:
    return [
        path.relative_to(REPO_ROOT).as_posix()
        for path in sorted(root.rglob("*.py"))
        if _QT_IMPORT_RE.search(path.read_text(encoding="utf-8"))
    ]


def test_package_imports():
    import iims_server

    assert iims_server.__doc__  # 包必须有说明（硬边界写在这里）


def test_qt_scan_regex_matches_every_shape_we_care_about():
    """自检规则本身：这些写法都必须被命中，否则它就是个永远为真的假守卫。"""
    for line in [
        "import PySide6",
        "from PySide6.QtCore import QObject",
        "from PyQt5 import QtWidgets",
        "import os, PySide6",
        "from iims.ui.about_dialog import version_label",
        "import iims.main",
        "from iims_server import ui",
        "from iims_server import main",
        "from iims_server import (ui, main)",
        # 注意：单独的 `from iims_server import (` 是合法的多行导入（scheduler.py 就这么写），
        # 不能当违规——守卫必须能区分「导入包根」与「导入 UI 符号」。
    ]:
        assert _QT_IMPORT_RE.search(line), f"扫描规则漏掉了：{line}"


def test_qt_scan_regex_ignores_legitimate_lines():
    """反向自检：允许的写法不能被误判（注释里提到、以及 iims.ui_* 这类前缀）。"""
    for line in [
        "import iims_server.core",
        "from iims_server.core import auth",
        "from iims_server import (",
        "from iims_server import version_string",
        "from iims_server.core import auth  # 供 iims.ui 调用",  # 只在行尾注释里提到 Qt
        "from iims.ui_models import X",
        "import iims.main_window",
        "# 服务端不许 import iims.ui",
    ]:
        assert not _QT_IMPORT_RE.search(line), f"扫描规则误报了：{line}"


def test_server_package_never_imports_qt():
    assert list(SERVER_ROOT.rglob("*.py")), "iims_server/ 不存在或没有 .py：这个扫描会变成空跑"
    assert _qt_offenders(SERVER_ROOT) == []


def test_core_never_imports_qt():
    """core 的边界是同一条（AGENTS.md §2 第 1 条），顺手一起守。"""
    assert list(CORE_ROOT.rglob("*.py")), "iims_server/core/ 不存在或没有 .py：这个扫描会变成空跑"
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
