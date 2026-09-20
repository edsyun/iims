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
#:
#: **必须连反斜杠一起转**：MySQL 默认转义字符就是 ``\``，前缀末尾若是一个 ``\``
#: 会把紧跟着追加的 ``%`` 通配符吞掉（`"abc\"` 变成"以 `abc%` 开头"），
#: 于是"字面量前缀"的承诺就断了。SQL 侧配套 ``ESCAPE '\\'``（显式声明，不依赖默认值）。
_LIKE_ESCAPE = str.maketrans({"%": r"\%", "_": r"\_", "\\": r"\\"})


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
        sql += " WHERE SCHEMA_NAME LIKE %s ESCAPE '\\\\'"
        params.append(prefix.translate(_LIKE_ESCAPE) + "%")
    sql += " ORDER BY SCHEMA_NAME"

    conn = _open(instance, _connect)
    try:
        #: 无前缀时空列表要传 ``None``——PyMySQL 对 ``[]`` 也会走 ``%`` 格式化，
        #: 等哪天 SQL 里出现字面 ``%`` 就会炸（Task 7 评审 M3）。
        rows = _fetch(conn, sql, params or None)
    finally:
        conn.close()
    return [name for name in (_cell(row, 0, "SCHEMA_NAME") for row in rows)
            if name and name not in _SYSTEM_SCHEMAS]


#: 列查询的两套 SQL：带 / 不带生成列（后者是 MySQL 5.7 以下的降级路径）。
_COLUMNS_SQL = (
    "SELECT TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, COLUMN_TYPE, IS_NULLABLE,"
    " COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, CHARACTER_SET_NAME, COLLATION_NAME,"
    " GENERATION_EXPRESSION"
    " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s"
    " ORDER BY TABLE_NAME, ORDINAL_POSITION"
)
_COLUMNS_SQL_NO_GENERATED = (
    "SELECT TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION, COLUMN_TYPE, IS_NULLABLE,"
    " COLUMN_DEFAULT, EXTRA, COLUMN_COMMENT, CHARACTER_SET_NAME, COLLATION_NAME, ''"
    " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = %s"
    " ORDER BY TABLE_NAME, ORDINAL_POSITION"
)
_TABLES_SQL = (
    "SELECT TABLE_NAME, ENGINE, TABLE_COLLATION, TABLE_COMMENT, AUTO_INCREMENT,"
    " CREATE_OPTIONS, TABLE_TYPE"
    " FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE'"
    " ORDER BY TABLE_NAME"
)
_SCHEMA_SQL = (
    "SELECT SCHEMA_NAME, DEFAULT_CHARACTER_SET_NAME, DEFAULT_COLLATION_NAME"
    " FROM information_schema.SCHEMATA WHERE SCHEMA_NAME = %s"
)

#: 降级说明（spec §4.3）。
_NOTE_GENERATED = "该实例不支持生成列对比（information_schema.COLUMNS 里没有 GENERATION_EXPRESSION）"


def _read_columns(conn, database: str):
    """读列；`GENERATION_EXPRESSION` 缺失时**降级并留字**（不是静默当没有）。"""
    try:
        rows = _fetch(conn, _COLUMNS_SQL, [database])
        return rows, None
    except Exception:                      # noqa: BLE001 - 老版本 MySQL 没有该列
        rows = _fetch(conn, _COLUMNS_SQL_NO_GENERATED, [database])
        return rows, _NOTE_GENERATED


def _column_of(row) -> Column:
    return Column(
        name=_cell(row, 1, "COLUMN_NAME"),
        column_type=str(_cell(row, 3, "COLUMN_TYPE") or ""),
        nullable=_as_bool(_cell(row, 4, "IS_NULLABLE")),
        default=None if _cell(row, 5, "COLUMN_DEFAULT") is None
        else str(_cell(row, 5, "COLUMN_DEFAULT")),
        extra=str(_cell(row, 6, "EXTRA") or ""),
        comment=str(_cell(row, 7, "COLUMN_COMMENT") or ""),
        charset=_cell(row, 8, "CHARACTER_SET_NAME"),
        collation=_cell(row, 9, "COLLATION_NAME"),
        generation_expression=(
            None if _cell(row, 10, "GENERATION_EXPRESSION") in (None, "")
            else str(_cell(row, 10, "GENERATION_EXPRESSION"))
        ),
    )


def read_snapshot(instance: DbInstance, database: str, *, _connect=None) -> Snapshot:
    """读一个库的结构快照：库默认字符集 + 表选项 + 列（索引与外键在后续任务接上）。"""
    conn = _open(instance, _connect)
    notes: list[str] = []
    try:
        schema_rows = _fetch(conn, _SCHEMA_SQL, [database])
        if not schema_rows:
            raise LookupError(f"实例上看不到数据库：{database}")
        default_charset = _cell(schema_rows[0], 1, "DEFAULT_CHARACTER_SET_NAME")
        default_collation = _cell(schema_rows[0], 2, "DEFAULT_COLLATION_NAME")

        columns_by_table: dict[str, list[Column]] = {}
        column_rows, note = _read_columns(conn, database)
        if note:
            notes.append(note)
        for row in column_rows:
            columns_by_table.setdefault(_cell(row, 0, "TABLE_NAME"), []).append(_column_of(row))

        tables: list[Table] = []
        for row in _fetch(conn, _TABLES_SQL, [database]):
            name = _cell(row, 0, "TABLE_NAME")
            tables.append(Table(
                name=name,
                engine=_cell(row, 1, "ENGINE"),
                collation=_cell(row, 2, "TABLE_COLLATION"),
                comment=str(_cell(row, 3, "TABLE_COMMENT") or ""),
                auto_increment=_as_int(_cell(row, 4, "AUTO_INCREMENT")),
                partitioned="partitioned" in str(_cell(row, 5, "CREATE_OPTIONS") or "").lower(),
                columns=tuple(columns_by_table.get(name, ())),
                indexes=(),
                fks=(),
            ))
    finally:
        conn.close()
    return Snapshot(database=database, default_charset=default_charset,
                    default_collation=default_collation, tables=tuple(tables),
                    notes=tuple(notes))
