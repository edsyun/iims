#!/usr/bin/env python3
"""版本一致性门禁：三处版本串必须一致（AGENTS.md §2 第 7 条「版本号唯一来源」的延伸）。

- ``iims_server/__version__``（x.x.x.buildid，取前三段比对）
- ``CHANGELOG.md`` 最新条目标题（``## X.Y.Z``）
- ``docker-compose.yml`` 的 ``IIMS_VERSION`` 默认值

pyproject 用 ``dynamic`` 读 ``__version__``，不单独落版本号，无需核对。
退出码：0 = 一致；1 = 不一致（打印三处现值）。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    sys.path.insert(0, str(ROOT))
    from iims_server import __version__  # noqa: PLC0415 —— 门禁脚本，动态取唯一来源

    code_version = ".".join(__version__.split(".")[:3])

    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    m = re.search(r"^## (\d+\.\d+\.\d+)", changelog, re.MULTILINE)
    changelog_version = m.group(1) if m else None

    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    m = re.search(r"IIMS_VERSION:-(\d+\.\d+\.\d+)", compose)
    compose_version = m.group(1) if m else None

    ok = True
    print(f"iims_server.__version__ 前三段: {code_version}")
    for label, value in (("CHANGELOG 最新条目", changelog_version), ("compose IIMS_VERSION 默认值", compose_version)):
        status = "一致" if value == code_version else "不一致"
        print(f"{label}: {value} [{status}]")
        if value != code_version:
            ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
