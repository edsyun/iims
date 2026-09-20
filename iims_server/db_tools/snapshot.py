# iims_server/db_tools/snapshot.py
"""结构快照：**唯一**碰网络/驱动的模块（spec §3 分工铁律）。

三件事：

1. ``list_databases``：列实例上可见的库（系统库过滤掉、支持前缀）；
2. ``read_snapshot``：一个库的结构快照（4 条批量查询，绝不逐表查）；
3. ``read_create_table``：单表的 ``SHOW CREATE TABLE`` 原文——**只**给 `only_in_source`
   里那几张要新建的表用，取出来作为入参交给纯函数 `sqlgen`（这样 sqlgen 不用碰网络）。

连接一律复用 `core.db_checkers.open_mysql_connection`（唯一那份连库实现），并且
``_connect`` 透传——离线测试的全部依据。

取行统一走 `core.db_checkers.cell`（**按名优先；行不是字典时自动回退位置索引**）：
PyMySQL 默认 cursor 返回**元组**，`row_field` 只认字典，而"要不要回退"绝不能靠
`value is None` 判断（`None` 有三种来源）。这条规则只在 core 实现一次，服务端**不要**
再写一遍 `isinstance(row, dict)`（AGENTS §4 第 7 条）。
"""

from __future__ import annotations

from iims.core import db_checkers
from iims.core.db_models import DbInstance

from .models import Column, ForeignKey, Index, IndexPart, Snapshot, Table

__all__ = ["list_databases", "read_create_table", "read_snapshot"]

#: 永远不列出来的系统库。
_SYSTEM_SCHEMAS = frozenset({"information_schema", "performance_schema", "mysql", "sys"})

#: ``LIKE`` 里的通配符转义（用户输入的前缀必须当字面量）。
_LIKE_ESCAPE = str.maketrans({"%": r"\%", "_": r"\_"})


#: 取行：按名优先，**行不是字典**（元组/序列）时自动回退到位置索引。
#:
#: 这条规则**只在 core 实现一次**（`iims/core/db_checkers.cell`）——服务端**不要**再写一遍
#: `isinstance(row, dict)` 判断。`row_field` 的 `None` 有三种来源（行不是字典 / 没这一列 /
#: 值是 NULL），只凭 `None` 决定回退是错的：对字典行用 `row[index]` 会 KeyError。
#: （Task 1 的代码评审 I2 就是因为这一点，才要求把 `cell` 一并提升为公开 API。）
_cell = db_checkers.cell


def _as_int(value) -> int | None:
    try:
        return None if value is None else int(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value) -> bool:
    return str(value).upper() in ("YES", "1", "TRUE")


def _fetch(conn, sql: str, params=None) -> list:
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return list(cur.fetchall() or [])
    finally:
        cur.close()


def _open(instance: DbInstance, _connect):
    return db_checkers.open_mysql_connection(instance, _connect)


def list_databases(instance: DbInstance, *, prefix: str = "", _connect=None) -> list[str]:
    """实例上可见的库名（去掉系统库，按名排序；``prefix`` 是**字面量**前缀）。

    刻意不缓存（spec §2.2）：派生状态现算，避免"落盘那份与现查那份分叉"。
    """
    sql = "SELECT SCHEMA_NAME FROM information_schema.SCHEMATA"
    params: list[str] = []
    if prefix:
        sql += " WHERE SCHEMA_NAME LIKE %s"
        params.append(prefix.translate(_LIKE_ESCAPE) + "%")
    sql += " ORDER BY SCHEMA_NAME"

    conn = _open(instance, _connect)
    try:
        rows = _fetch(conn, sql, params)
    finally:
        conn.close()
    return [name for name in (_cell(row, 0, "SCHEMA_NAME") for row in rows)
            if name and name not in _SYSTEM_SCHEMAS]
