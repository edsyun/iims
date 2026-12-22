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

from iims_server.core import db_checkers
from iims_server.core.db_models import DbInstance

from .models import Column, ForeignKey, Index, IndexPart, Snapshot, Table

__all__ = ["list_databases", "read_create_table", "read_snapshot"]

#: 永远不列出来的系统库。
_SYSTEM_SCHEMAS = frozenset({"information_schema", "performance_schema", "mysql", "sys"})

#: ``LIKE`` 里的通配符转义（用户输入的前缀必须当字面量）。
#:
#: 三样都要转：``%`` / ``_`` 是通配符，``!`` 是**转义字符自己**——不翻倍的话，
#: 前缀里的 ``!`` 会把紧随其后的那个字符"吞"成字面量，"字面量前缀"的承诺同样断掉。
#:
#: **转义字符选 ``!`` 而不是反斜杠，是为了模式无关**：``sql_mode=NO_BACKSLASH_ESCAPES``
#: 下 SQL 字面量 ``'\\'`` 是**两个**字符，MySQL 直接报 1210（ESCAPE 参数只允许一个字符），
#: `list_databases(prefix=...)` 在那种实例上会整条失败；``!`` 不受该模式影响。
#: SQL 侧配套 ``ESCAPE '!'``（显式声明，不依赖默认值）。
_LIKE_ESCAPE = str.maketrans({"%": "!%", "_": "!_", "!": "!!"})


#: 取行：按名优先，**行不是字典**（元组/序列）时自动回退到位置索引。
#:
#: 这条规则**只在 core 实现一次**（`iims_server/core/db_checkers.cell`）——服务端**不要**再写一遍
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
        sql += " WHERE SCHEMA_NAME LIKE %s ESCAPE '!'"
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

#: 索引 / 外键的三条批量查询（同样**不逐表查**）。
_STATISTICS_SQL = (
    "SELECT TABLE_NAME, INDEX_NAME, NON_UNIQUE, SEQ_IN_INDEX, COLUMN_NAME, SUB_PART,"
    " INDEX_TYPE, COLLATION"
    " FROM information_schema.STATISTICS WHERE TABLE_SCHEMA = %s"
    " ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX"
)
_KEY_COLUMN_SQL = (
    "SELECT CONSTRAINT_NAME, TABLE_NAME, COLUMN_NAME, ORDINAL_POSITION,"
    " REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME"
    " FROM information_schema.KEY_COLUMN_USAGE"
    " WHERE TABLE_SCHEMA = %s AND REFERENCED_TABLE_NAME IS NOT NULL"
    " ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION"
)
_REFERENTIAL_SQL = (
    "SELECT CONSTRAINT_NAME, UPDATE_RULE, DELETE_RULE"
    " FROM information_schema.REFERENTIAL_CONSTRAINTS WHERE CONSTRAINT_SCHEMA = %s"
)

#: 降级说明（spec §4.3）。
_NOTE_GENERATED = "该实例不支持生成列对比（information_schema.COLUMNS 里没有 GENERATION_EXPRESSION）"

#: 函数索引（MySQL 8.0.13+）的**表达式**降级说明（spec §4.3）。
#:
#: `_STATISTICS_SQL` 不选 `STATISTICS.EXPRESSION`，所以函数索引的 `COLUMN_NAME` 是 NULL，
#: 落成 `IndexPart(column=None, ...)`：两边**同名但表达式不同**的索引于是 dataclass 值相等，
#: 差异比对静默报"没变"、变更脚本也不生成——工具的看家本领出现盲区还不能让人知道。
#: 计划 §4.3 的选择是**如实留字**（而不是加 `EXPRESSION` 查询：那需要按实例版本门控）。
_NOTE_FUNCTIONAL_INDEX = "该实例存在函数索引（MySQL 8.0.13+），本工具不比较其表达式"


def _is_unknown_generated_column(exc: BaseException) -> bool:
    """是不是"该实例没有 GENERATION_EXPRESSION 这一列"（MySQL 1054）。

    只认这一种：其余错误（连接断、超时、权限、SQL 拼错）必须原样抛出——
    把瞬时故障降级成"该实例不支持生成列对比"会让运维以为比过了，实际少比一个维度。
    """
    text = str(exc).upper()
    if "GENERATION_EXPRESSION" not in text:
        return False
    code = (getattr(exc, "args", None) or (None,))[0]
    return code == 1054 or "1054" in text


def _read_columns(conn, database: str):
    """读列；`GENERATION_EXPRESSION` 缺失时**降级并留字**（不是静默当没有）。

    降级只认 MySQL 1054 且消息点名 `GENERATION_EXPRESSION`：其余错误原样抛出。
    把 KILL QUERY / 代理超时 / `max_execution_time` 这类瞬时故障降级成
    "该实例不支持生成列对比"，会让快照静默少比一个维度还配上一句假说明——
    单向降级可以少比，但绝不能撒谎（spec §4.3）。
    """
    try:
        rows = _fetch(conn, _COLUMNS_SQL, [database])
        return rows, None
    except Exception as exc:               # noqa: BLE001 - 先判后抛，见 `_is_unknown_generated_column`
        if not _is_unknown_generated_column(exc):
            raise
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


def _read_indexes(conn, database: str) -> dict[str, list[Index]]:
    """把 STATISTICS 的逐列行拼回"一个索引一条"的形状（parts 按 SEQ_IN_INDEX 保序）。"""
    grouped: dict[tuple[str, str], dict] = {}
    order: dict[str, list[tuple[str, str]]] = {}
    for row in _fetch(conn, _STATISTICS_SQL, [database]):
        table_name = _cell(row, 0, "TABLE_NAME")
        index_name = _cell(row, 1, "INDEX_NAME")
        key = (table_name, index_name)
        if key not in grouped:
            grouped[key] = {
                #: `NON_UNIQUE` 与 `_as_bool` 是**反向**语义：0 = 唯一。
                #: 用 `_as_int` 而非 `str(...) in ("0", ...)`——驱动返回 `b"0"` / `0.0` /
                #: `Decimal(0)` 时后者会静默丢掉唯一性（`str(b"0") == "b'0'"`）；
                #: 取不到值时 `_as_int` 给 None，偏向"不唯一"这个保守结论。
                "unique": _as_int(_cell(row, 2, "NON_UNIQUE")) == 0,
                "index_type": _cell(row, 6, "INDEX_TYPE") or "BTREE",
                "parts": [],
            }
            order.setdefault(table_name, []).append(key)
        grouped[key]["parts"].append(IndexPart(
            column=_cell(row, 4, "COLUMN_NAME"),
            sub_part=_as_int(_cell(row, 5, "SUB_PART")),
            descending=str(_cell(row, 7, "COLLATION") or "").upper() == "D",
        ))

    by_table: dict[str, list[Index]] = {}
    for table_name, keys in order.items():
        by_table[table_name] = [
            Index(name=key[1], unique=grouped[key]["unique"],
                  index_type=grouped[key]["index_type"], parts=tuple(grouped[key]["parts"]))
            for key in keys
        ]
    return by_table


def _read_fks(conn, database: str) -> dict[str, list[ForeignKey]]:
    """外键：列与引用列来自 KEY_COLUMN_USAGE，动作来自 REFERENTIAL_CONSTRAINTS。

    `UPDATE_RULE` / `DELETE_RULE` **按真实列名**取（`_REFERENTIAL_SQL` 的选择顺序就是
    名字的来源）；写成 `(on_delete, on_update)` 会静默把两个动作对调。
    """
    rules = {_cell(row, 0, "CONSTRAINT_NAME"): (
        str(_cell(row, 1, "UPDATE_RULE") or "RESTRICT"),
        str(_cell(row, 2, "DELETE_RULE") or "RESTRICT"),
    ) for row in _fetch(conn, _REFERENTIAL_SQL, [database])}

    grouped: dict[tuple[str, str], dict] = {}
    order: dict[str, list[tuple[str, str]]] = {}
    for row in _fetch(conn, _KEY_COLUMN_SQL, [database]):
        table_name = _cell(row, 1, "TABLE_NAME")
        name = _cell(row, 0, "CONSTRAINT_NAME")
        key = (table_name, name)
        if key not in grouped:
            grouped[key] = {"columns": [], "ref_table": _cell(row, 4, "REFERENCED_TABLE_NAME"),
                            "ref_columns": []}
            order.setdefault(table_name, []).append(key)
        grouped[key]["columns"].append(_cell(row, 2, "COLUMN_NAME"))
        grouped[key]["ref_columns"].append(_cell(row, 5, "REFERENCED_COLUMN_NAME"))

    by_table: dict[str, list[ForeignKey]] = {}
    for table_name, keys in order.items():
        items = []
        for key in keys:
            data = grouped[key]
            on_update, on_delete = rules.get(key[1], ("RESTRICT", "RESTRICT"))
            items.append(ForeignKey(name=key[1], columns=tuple(data["columns"]),
                                    ref_table=data["ref_table"],
                                    ref_columns=tuple(data["ref_columns"]),
                                    on_delete=on_delete, on_update=on_update))
        by_table[table_name] = items
    return by_table


def read_snapshot(instance: DbInstance, database: str, *, _connect=None) -> Snapshot:
    """读一个库的结构快照：库默认字符集 + 表选项 + 列 + 索引 + 外键（4+2 条批量查询）。"""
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

        #: 索引/外键在 `tables` 循环**之前**整库读一次（逐表查是 N+1）。
        indexes_by_table = _read_indexes(conn, database)
        #: 函数索引的 `COLUMN_NAME` 是 NULL ⇒ 同名不同表达式会值相等（静默漏报）。
        #: 只要任意一个 part 无列名就留一次字（**不按索引重复**）：降级必须可见（spec §4.3）。
        if any(part.column is None
               for indexes in indexes_by_table.values()
               for index in indexes
               for part in index.parts):
            notes.append(_NOTE_FUNCTIONAL_INDEX)
        fks_by_table = _read_fks(conn, database)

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
                indexes=tuple(indexes_by_table.get(name, ())),
                fks=tuple(fks_by_table.get(name, ())),
            ))
    finally:
        conn.close()
    return Snapshot(database=database, default_charset=default_charset,
                    default_collation=default_collation, tables=tuple(tables),
                    notes=tuple(notes))


def read_create_table(instance: DbInstance, database: str, table: str, *, _connect=None) -> str:
    """取单表的 `SHOW CREATE TABLE` **原文**（只给要新建的表用，spec §4.2）。

    逐字保留：信息模式重建的建表语句会丢分区、生成列、索引细节。库名与表名都来自
    服务端自己的快照（不是用户输入），但仍走反引号包裹 + 名称校验。
    """
    for name in (database, table):
        if "`" in name:
            raise ValueError(f"非法的库/表名：{name}")
    conn = _open(instance, _connect)
    try:
        rows = _fetch(conn, f"SHOW CREATE TABLE `{database}`.`{table}`")
    finally:
        conn.close()
    if not rows:
        raise LookupError(f"取不到建表语句：{database}.{table}")
    return str(_cell(rows[0], 1, "Create Table") or "")
