# iims_server/db_tools/__init__.py
"""数据库结构对比工具（**只读**：不执行任何变更，脚本交 DBA）。

分工铁律（spec §3）：
- ``snapshot`` 是唯一碰网络/驱动的模块；
- ``diff`` / ``sqlgen`` 是纯函数（不碰网络、不碰文件、不碰 SQLite）；
- ``artifacts`` 是唯一碰文件系统的模块，路径一律按**调用时**取。

本文件只做再导出，不放逻辑。
"""

from __future__ import annotations

from .diff import IgnoreOptions, SchemaDiff, diff_snapshots
from .models import Column, ForeignKey, Index, IndexPart, Snapshot, Table

__all__ = [
    "Column",
    "ForeignKey",
    "IgnoreOptions",
    "Index",
    "IndexPart",
    "SchemaDiff",
    "Snapshot",
    "Table",
    "diff_snapshots",
]
