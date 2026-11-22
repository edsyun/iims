"""``python -m iims`` 入口：始终进入命令行模式（无 Qt 依赖）。

2.0.0 起桌面 GUI 已移除，本入口不再做「有参数走 CLI / 无参数走 GUI」的分发，
而是统一交给 :mod:`iims.cli`。命令行可在无图形环境的服务器、cron 与 CI 中运行。
"""

from __future__ import annotations

import sys

__all__ = ["main"]


def main() -> int:
    """把全部命令行参数交给 CLI 入口。

    在**调用时**才 import：既让顶层导入保持零成本，也让测试能 monkeypatch
    ``iims.cli.main``（在导入期绑定函数引用会让 patch 失效）。
    """
    from .cli import main as cli_main

    return cli_main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
