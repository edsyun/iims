"""python -m iims 入口。

- 带命令行参数：进入命令行模式（无 Qt 依赖，可在无图形界面的 Linux 服务器运行）；
- 不带参数：启动桌面图形界面。
"""

from __future__ import annotations

import sys

__all__ = ["main"]


def main() -> int:
    """按是否携带参数分发到命令行或图形界面。"""
    argv = sys.argv[1:]
    if argv:
        from .cli import main as cli_main

        return cli_main(argv)

    from .main import main as gui_main

    return gui_main()


if __name__ == "__main__":
    raise SystemExit(main())
