#!/usr/bin/env python3
"""在全新虚拟环境中验证 wheel 包含可运行代码与包数据。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import venv
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("用法：python scripts/smoke_wheel.py dist/iims-*.whl", file=sys.stderr)
        return 2

    wheel = Path(args[0]).resolve()
    if not wheel.is_file() or wheel.suffix != ".whl":
        print(f"wheel 不存在或扩展名错误：{wheel}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="iims-wheel-") as temp:
        root = Path(temp)
        venv_dir = root / "venv"
        venv.EnvBuilder(with_pip=True, clear=True).create(venv_dir)
        python = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        subprocess.run(
            [str(python), "-m", "pip", "install", "--no-deps", "--disable-pip-version-check", str(wheel)],
            check=True,
        )
        probe = """
import iims_server
from pathlib import Path

assert iims_server.__version__
package_root = Path(iims_server.__file__).resolve().parent
assert (package_root / 'web/templates/base.html').is_file()
assert (package_root / 'reporter/templates/weekly_report_template.xlsx').is_file()
"""
        subprocess.run([str(python), "-c", probe], check=True)
    print(f"wheel smoke 通过：{wheel.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
