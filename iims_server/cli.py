"""服务端命令行入口：init / init-admin / migrate / doctor（+ --version）。

刻意与桌面端 ``iims`` 分开成两个入口：服务端不需要 Qt，装 ``[server]`` extra
的环境里根本没有 PySide6，两个入口混在一起会互相拖累。
"""

from __future__ import annotations

import sys

from iims import version_string

__all__ = ["main"]

_USAGE = """用法：iims-server <命令>

命令：
  init          初始化数据目录、数据库与密钥（并交互创建首个超级管理员）
  init-admin    仅创建首个超级管理员（数据库里必须还没有用户）
  migrate       执行数据库迁移
  doctor        环境自检（Python 版本、数据库、密钥、目录权限）

本版本仅提供入口骨架：以上命令尚未实现（见实施计划 Task 13）。

选项：
  -V, --version  打印版本并退出
  -h, --help     打印本帮助
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-V", "--version"):
        print(f"iims-server {version_string()}")
        return 0
    if args and args[0] in ("-h", "--help"):
        print(_USAGE)
        return 0
    if not args:
        print(_USAGE, file=sys.stderr)
        return 2
    print(f"未知命令：{args[0]}\n", file=sys.stderr)
    print(_USAGE, file=sys.stderr)
    return 2
