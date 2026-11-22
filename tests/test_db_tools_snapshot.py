# tests/test_db_tools_snapshot.py
"""`snapshot` 是唯一碰网络的模块：全部用例走假连接（AGENTS §2 第 2 条）。

假连接只要实现 ``cursor()`` / ``close()``；假游标实现 ``execute()`` / ``fetchall()`` /
``close()``。**行一律用元组**——PyMySQL 默认 cursor 返回元组，这才是生产形态。
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from iims_server.core.db_models import DbInstance
from iims_server.db_tools import snapshot as snapshot_module


class FakeCursor:
    """按 SQL 前缀返回预置行；记录执行过的 SQL 供断言。"""

    def __init__(self, rows_by_marker):
        self._rows_by_marker = rows_by_marker
        self.executed: list[tuple[str, object]] = []
        self._rows: list = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for marker, rows in self._rows_by_marker.items():
            if marker in sql:
                self._rows = list(rows)
                return
        self._rows = []

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConnection:
    def __init__(self, rows_by_marker):
        #: 原样留一份：子类要换游标实现时必须能拿到同一批预置行
        #: （`test_generation_expression_is_degraded_when_column_missing` 的 `Degrading`）。
        self._rows_by_marker = rows_by_marker
        self.cursor_obj = FakeCursor(rows_by_marker)
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


class FakeDriverError(Exception):
    """驱动形状的错误：``args[0]`` 是 MySQL 错误码，``str`` 里带原文。

    刻意不用 `pymysql.err.OperationalError`：测试环境不保证装了驱动，
    而降级判据看的是 ``args[0] == 1054`` 与消息文本，不是异常类本身。
    """

    def __init__(self, code, message):
        super().__init__(code, message)


class GeneratedColumnDegradingConnection(FakeConnection):
    """在带 ``GENERATION_EXPRESSION`` 的列查询上抛预置错误，其余查询照常返回。

    与基类不同，所有游标**共享同一个 ``executed`` 列表**——`read_snapshot` 每次都新开
    游标，只有共享才能断言"降级查询到底发没发出去"（这正是 Fix 2 要钉的东西）。
    """

    def __init__(self, rows_by_marker, error):
        super().__init__(rows_by_marker)
        self._error = error
        self.executed: list[tuple[str, object]] = []

    def cursor(self):
        outer = self

        class _Cur(FakeCursor):
            def __init__(self, rows_by_marker):
                super().__init__(rows_by_marker)
                self.executed = outer.executed

            def execute(self, sql, params=None):
                if "information_schema.COLUMNS" in sql and "GENERATION_EXPRESSION" in sql:
                    raise outer._error
                return super().execute(sql, params)

        return _Cur(outer._rows_by_marker)


def instance(name="生产库", database="") -> DbInstance:
    return DbInstance(name=name, kind="mysql", host="10.0.0.1", port=3306, username="u",
                      password="p", database=database, timeout_seconds=5.0)


def snapshot_rows(**extra) -> dict:
    """一份最小的正常库（一张表、一列）；U1/U2/U4/U7/U9 共用，避免每处重抄预置行。"""
    rows = {
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_order", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [
            ("t_order", "ID", 1, "bigint", "NO", None, "", "", None, None, ""),
        ],
    }
    rows.update(extra)
    return rows


def executed_sql(conn, marker: str) -> str:
    """取出执行记录里含 `marker` 的那条 SQL 文本（每条查询只应命中一条）。"""
    return next(sql for sql, _ in conn.cursor_obj.executed if marker in sql)


def test_list_databases_filters_system_schemas_and_honours_prefix():
    """系统库一律不列（列出来只会让人误选）；前缀过滤在 SQL 里做（下划线要转义）。"""
    conn = FakeConnection({"information_schema.SCHEMATA": [
        ("information_schema",), ("mysql",), ("performance_schema",), ("sys",),
        ("dfrhn_pos_test",), ("dfrhn_member_test",),
    ]})
    names = snapshot_module.list_databases(instance(), prefix="dfrhn_",
                                           _connect=lambda item: conn)

    assert names == ["dfrhn_pos_test", "dfrhn_member_test"]
    sql, params = conn.cursor_obj.executed[-1]
    assert "LIKE %s" in sql
    assert params == ["dfrhn!_%"]
    assert conn.closed is True


def test_list_databases_without_prefix_lists_all():
    """不传 `prefix` 是生产默认路径：**不加 WHERE、不传参数**，系统库照样滤掉。"""
    conn = FakeConnection({"information_schema.SCHEMATA": [
        ("information_schema",), ("mysql",), ("performance_schema",), ("sys",),
        ("dfrhn_pos_test",),
    ]})
    names = snapshot_module.list_databases(instance(), _connect=lambda item: conn)

    assert names == ["dfrhn_pos_test"]
    sql, params = conn.cursor_obj.executed[-1]
    assert "WHERE" not in sql
    assert params is None
    assert conn.closed is True


def test_list_databases_treats_backslash_prefix_as_literal():
    """前缀必须以**字面量**参与匹配，转义字符是 ``!`` 所以反斜杠是普通字符。

    曾经用 ``ESCAPE '\\'``：那时末尾的反斜杠会吞掉追加的 ``%``，"前缀过滤"静默变成
    "以 `abc%` 开头的全表匹配"；但那个写法在 ``sql_mode=NO_BACKSLASH_ESCAPES`` 下
    直接报 1210（``'\\'`` 变成两个字符）。改用 ``!`` 后反斜杠不必再转，
    它只是普通字符——下面钉住"原样出现在参数里"。
    """
    conn = FakeConnection({"information_schema.SCHEMATA": [("abc\\d",)]})
    snapshot_module.list_databases(instance(), prefix="abc\\", _connect=lambda item: conn)

    sql, params = conn.cursor_obj.executed[-1]
    assert params == ["abc\\%"]
    assert "ESCAPE '!'" in sql


def test_list_databases_doubles_bang_prefix_as_literal():
    """``!`` 是转义字符自己：前缀里的它必须翻倍，否则会把后一个字符"吞"成字面量。

    例如前缀 ``ab!c`` 原样拼进 ``LIKE 'ab!c%' ESCAPE '!'``，MySQL 读成 ``ab`` + 字面 ``c``，
    于是匹配的是"以 abc 开头"——用户输入的字面量前缀承诺又断了。
    """
    conn = FakeConnection({"information_schema.SCHEMATA": [("ab!c_d",)]})
    snapshot_module.list_databases(instance(), prefix="ab!c_", _connect=lambda item: conn)

    sql, params = conn.cursor_obj.executed[-1]
    assert params == ["ab!!c!_%"]
    assert "ESCAPE '!'" in sql


def test_read_snapshot_reads_tables_and_columns():
    """表与列走两条批量查询（**不逐表查**），列保序、逐列字符集/排序规则都读进来。"""
    conn = FakeConnection({
        "information_schema.SCHEMATA": [("dfrhn_pos_test", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_order", "InnoDB", "utf8mb4_general_ci", "订单", 100, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [
            ("t_order", "ID", 1, "bigint", "NO", None, "", "主键", None, None, ""),
            ("t_order", "CODE", 2, "varchar(20)", "YES", "1", "", "编码", "utf8mb4",
             "utf8mb4_bin", ""),
            ("t_order", "TOTAL", 3, "int", "YES", None, "STORED GENERATED", "", None, None,
             "(`A` + `B`)"),
        ],
    })
    snap = snapshot_module.read_snapshot(instance(), "dfrhn_pos_test",
                                         _connect=lambda item: conn)

    assert snap.database == "dfrhn_pos_test"
    assert [item.name for item in snap.tables] == ["t_order"]
    table = snap.tables[0]
    assert (table.engine, table.collation, table.comment) == ("InnoDB", "utf8mb4_general_ci", "订单")
    assert table.auto_increment == 100
    assert table.partitioned is False
    assert [column.name for column in table.columns] == ["ID", "CODE", "TOTAL"]
    code = table.columns[1]
    assert (code.column_type, code.nullable, code.default) == ("varchar(20)", True, "1")
    assert (code.charset, code.collation) == ("utf8mb4", "utf8mb4_bin")
    assert table.columns[2].is_generated is True
    assert table.columns[2].generation_expression == "(`A` + `B`)"
    assert snap.notes == ()


def test_partitioned_table_is_flagged():
    """`CREATE_OPTIONS` 里带 partitioned ⇒ `Table.partitioned`（差异时进 manual）。"""
    conn = FakeConnection({
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_log", "InnoDB", "utf8mb4_general_ci", "", None, "partitioned", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [],
    })
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)
    assert snap.tables[0].partitioned is True


def test_generation_expression_is_degraded_when_column_missing():
    """MySQL 5.7 之前没有 `GENERATION_EXPRESSION` ⇒ 单向降级 + **如实写进 notes**。

    这条是从 `docs/exports/ddl/` 那批 dump 的教训来的：头部宣称的东西实际一个都没有，
    而看的人无从知道。所以降级必须留字，绝不静默当成"没有生成列"。

    降级判据是 **1054 且消息点名该列**（`FakeDriverError` 是驱动形状，不依赖 PyMySQL）；
    假行给满 **11** 列、末尾是字面 `''`——那才是 `_COLUMNS_SQL_NO_GENERATED` 的真实形状，
    也才走得到 `_column_of` 的 `'' → None` 哨兵（给 10 列只测到短元组容忍，测不到哨兵）。
    """
    conn = GeneratedColumnDegradingConnection(
        {
            "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
            "information_schema.TABLES": [
                ("t_a", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
            ],
            "information_schema.COLUMNS": [
                ("t_a", "ID", 1, "bigint", "NO", None, "", "", None, None, ""),
            ],
        },
        FakeDriverError(1054, "Unknown column 'GENERATION_EXPRESSION' in 'field list'"),
    )
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert [column.name for column in snap.tables[0].columns] == ["ID"]
    assert snap.tables[0].columns[0].generation_expression is None
    assert any("生成列" in note for note in snap.notes)

    #: 降级确实换了 SQL：发出去的只有不带 `GENERATION_EXPRESSION` 的那条（参数照旧是库名）。
    fallback = [stmt for stmt, _ in conn.executed if "information_schema.COLUMNS" in stmt]
    assert fallback == [snapshot_module._COLUMNS_SQL_NO_GENERATED]
    assert "GENERATION_EXPRESSION" not in fallback[0]
    assert conn.executed[-1] == (snapshot_module._TABLES_SQL, ["db1"])


def test_non_1054_error_while_reading_columns_propagates_without_degradation():
    """**不是** 1054 的失败必须原样抛，绝不当成"该实例不支持生成列对比"降级。

    `_read_columns` 早先是裸 `except Exception`：判据成了"第一条查询失败了"，于是
    KILL QUERY / 代理超时 / `max_execution_time` 这类**重试就能过**的瞬时故障、
    或者 `_COLUMNS_SQL` 将来被改错，都会被伪装成"老版本 MySQL 降级成功"——
    快照静默少比一个维度，还配一句"该实例不支持"的假说明。权限错（1045）是最好举的例子：
    它带着一句看起来"很数据库"的消息，但显然不是"缺列"。
    """
    conn = GeneratedColumnDegradingConnection(
        snapshot_rows(),
        FakeDriverError(1045, "Access denied for user 'u'@'10.0.0.1' (using password: YES)"),
    )
    with pytest.raises(FakeDriverError) as caught:
        snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert caught.value.args[0] == 1045
    #: 没发降级查询 ⇒ 不存在"降级说明"这种东西。
    assert not any(
        "information_schema.COLUMNS" in stmt and "GENERATION_EXPRESSION" not in stmt
        for stmt, _ in conn.executed
    )
    assert conn.closed is True


def test_read_snapshot_emits_immutable_tuples():
    """构造器出口必须是**元组**：`frozen=True` 只挡重新赋值，不挡可变字段。

    Task 3 的评审 I2 指出"塞 list 后 `==` 仍然成立"，所以值语义只能靠 `hash` 来钉——
    而 `hash` 要求上游构造器真的产出元组。这条断言把"构造器出口"与"模型值语义"
    接起来，缺了它，Task 3 补的 hash 断言只覆盖测试自己的字面量。
    """
    conn = FakeConnection({
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_a", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [("t_a", "ID", 1, "bigint", "NO", None, "", "", None, None, "")],
    })
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert isinstance(snap.tables, tuple)
    assert isinstance(snap.tables[0].columns, tuple)
    assert isinstance(snap.notes, tuple)
    assert isinstance(hash(snap), int)          # 有 list 字段就会 TypeError


def test_read_snapshot_reads_indexes_and_foreign_keys():
    """索引按 SEQ_IN_INDEX 拼成 parts（含前缀长度与 DESC）；外键带 ON DELETE/ON UPDATE。"""
    conn = FakeConnection({
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_order", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [],
        "information_schema.STATISTICS": [
            ("t_order", "PRIMARY", 0, 1, "ID", None, "BTREE", "A"),
            ("t_order", "idx_code", 0, 1, "CODE", 20, "BTREE", "D"),
            ("t_order", "idx_code", 0, 2, "TENANT_ID", None, "BTREE", "A"),
        ],
        "information_schema.KEY_COLUMN_USAGE": [
            ("fk_tenant", "t_order", "TENANT_ID", 1, "t_tenant", "ID"),
        ],
        "information_schema.REFERENTIAL_CONSTRAINTS": [
            ("fk_tenant", "RESTRICT", "CASCADE"),
        ],
    })
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)
    table = snap.tables[0]

    assert [index.name for index in table.indexes] == ["PRIMARY", "idx_code"]
    primary = table.indexes[0]
    assert (primary.unique, primary.index_type, primary.parts[0].column) == (True, "BTREE", "ID")
    code = table.indexes[1]
    assert [(part.column, part.sub_part, part.descending) for part in code.parts] == [
        ("CODE", 20, True), ("TENANT_ID", None, False)
    ]

    assert len(table.fks) == 1
    fk = table.fks[0]
    assert (fk.name, fk.columns, fk.ref_table, fk.ref_columns) == (
        "fk_tenant", ("TENANT_ID",), "t_tenant", ("ID",))
    assert (fk.on_delete, fk.on_update) == ("CASCADE", "RESTRICT")


def test_read_create_table_returns_verbatim_ddl():
    """`SHOW CREATE TABLE` 的第二列就是原文（逐字保留，**不**由信息模式重建）。"""
    conn = FakeConnection({"SHOW CREATE TABLE": [
        ("t_order", "CREATE TABLE `t_order` (\n  `ID` bigint NOT NULL\n) ENGINE=InnoDB"),
    ]})
    ddl = snapshot_module.read_create_table(instance(), "db1", "t_order",
                                            _connect=lambda item: conn)

    assert ddl.startswith("CREATE TABLE `t_order`")
    assert conn.closed is True


# ---------------------------------------------------------------------------
# 回修 10：以下九处行为经变异测试确认**完全无守卫**（删掉它们 9 条老用例全绿）。
# 它们的共同点是"不报错、只是静默走样"，所以只能靠契约/默认值断言钉住。
# ---------------------------------------------------------------------------


def test_tables_sql_only_lists_base_tables_and_orders_by_name():
    """`_TABLES_SQL` 的两条约定都是承重的（发出去的 SQL 是契约，不是实现细节）。

    - `TABLE_TYPE = 'BASE TABLE'`：漏了就**把视图也当表**快照下来，于是"只在源库存在的
      视图"会被生成 `CREATE TABLE`——把视图建成表，比漏掉更糟；
    - `ORDER BY TABLE_NAME`：顺序稳定才谈得上"两次快照可比"（缺了它顺序随实例而变，
      差异报告会冒出纯由顺序引起的噪声）。

    排序确实发生在数据库里（Python 侧不排），所以只能盯 SQL 文本。
    """
    conn = FakeConnection(snapshot_rows())
    snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    sql = executed_sql(conn, "information_schema.TABLES")
    assert "TABLE_TYPE = 'BASE TABLE'" in sql
    assert "ORDER BY TABLE_NAME" in sql


def test_columns_sql_orders_by_table_then_ordinal_position():
    """列查询的 `ORDER BY TABLE_NAME, ORDINAL_POSITION` 是"列序"的**唯一**来源。

    列序对 `sqlgen` 是承重的：重建的 `CREATE TABLE` 里列序错了不报错，只是静默走样
    （`AFTER` / 位置索引全都对不上）。生产代码自己不排序——它把顺序托付给这句 SQL。
    """
    conn = FakeConnection(snapshot_rows())
    snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    sql = executed_sql(conn, "information_schema.COLUMNS")
    assert "ORDER BY TABLE_NAME, ORDINAL_POSITION" in sql


def test_read_snapshot_raises_when_database_is_invisible():
    """`_SCHEMA_SQL` 查不到行 ⇒ `LookupError`（"库不存在/不可见"必须响亮失败）。

    否则默认字符集/排序规则会静默变成 `None`，快照看起来"读到了"，差异全是假的。
    连接也必须关掉——报错路径同样是泄漏点。

    **`match` 是必需的**：`IndexError` / `KeyError` 都是 `LookupError` 的子类，
    只写 `pytest.raises(LookupError)` 会连"顺手 `schema_rows[0]` 越界"一起放过——
    那正是把这条守卫删掉后发生的事（变异测试实测：漏了 `match` 这一格是绿的）。
    """
    conn = FakeConnection({"information_schema.SCHEMATA": []})
    with pytest.raises(LookupError, match="看不到数据库"):
        snapshot_module.read_snapshot(instance(), "gone", _connect=lambda item: conn)
    assert conn.closed is True


def test_read_snapshot_closes_connection_on_success():
    """成功路径也必须关连接（`finally`）：漏了它，每建一次快照就漏一个连接。"""
    conn = FakeConnection(snapshot_rows())
    snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert conn.closed is True


def test_read_create_table_rejects_backtick_in_database_before_connecting():
    """库名带反引号 ⇒ `ValueError`，并且**在 `_open` 之前**就拒绝。

    反引号是标识符定界符：拼进 ``SHOW CREATE TABLE `{db}`.`{t}` `` 会提前闭合标识符，
    构造出注入形状的语句。校验若排在 open 之后，等于白建一个连接——下面这个 `_connect`
    一旦被调用就报错，正是为了钉住"顺序"（守卫必须先于 `_open`）。
    """
    def _must_not_connect(item):
        raise AssertionError("反引号守卫必须在 `_open` 之前生效")

    with pytest.raises(ValueError):
        snapshot_module.read_create_table(instance(), "db`1", "t_order",
                                          _connect=_must_not_connect)


def test_read_create_table_rejects_backtick_in_table_before_connecting():
    """表名带反引号同样是 `ValueError`，且同样先于 `_open`（库名合法不代表表名合法）。"""
    def _must_not_connect(item):
        raise AssertionError("反引号守卫必须在 `_open` 之前生效")

    with pytest.raises(ValueError):
        snapshot_module.read_create_table(instance(), "db1", "t`order",
                                          _connect=_must_not_connect)


def test_read_create_table_raises_when_show_returns_nothing():
    """`SHOW CREATE TABLE` 返回空 ⇒ `LookupError`（表在读快照与取 DDL 之间被删了）。

    静默返回空串会让 `sqlgen` 生成 `CREATE TABLE ... ()` 这样的废语句；连接同样要关。
    同 U3：`IndexError` 也是 `LookupError`，所以必须用 `match` 钉住**是这条**显式抛错。
    """
    conn = FakeConnection({"SHOW CREATE TABLE": []})
    with pytest.raises(LookupError, match="取不到建表语句"):
        snapshot_module.read_create_table(instance(), "db1", "t_order",
                                          _connect=lambda item: conn)
    assert conn.closed is True


def test_index_type_falls_back_to_btree_when_null():
    """`INDEX_TYPE` 为 NULL ⇒ 落成 `"BTREE"` 而**不是空串**。

    只有老版本/异常行才走得到这个默认值，但走错一次，差异比对就会把同一个索引判成
    "变了"，生成毫无意义的 DROP/ADD INDEX；所以默认值本身要有守卫。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.STATISTICS": [
            ("t_order", "idx_code", 0, 1, "CODE", None, None, "A"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert snap.tables[0].indexes[0].index_type == "BTREE"


def test_foreign_key_rules_fall_back_to_restrict_when_constraint_missing():
    """外键在 `KEY_COLUMN_USAGE` 里、却不在 `REFERENTIAL_CONSTRAINTS` 里 ⇒ 两个动作都 `RESTRICT`。

    MySQL 的默认就是 `RESTRICT`；默认成 `CASCADE` 之类，差异比对会把它当成"已明确配置"，
    从而静默改掉删改行为——这是数据安全事故。所以**两个方向都断言**，别只断一个。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.KEY_COLUMN_USAGE": [
            ("fk_tenant", "t_order", "TENANT_ID", 1, "t_tenant", "ID"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    fk = snap.tables[0].fks[0]
    assert (fk.on_delete, fk.on_update) == ("RESTRICT", "RESTRICT")


def test_multi_column_foreign_key_keeps_ordinal_position_order():
    """多列外键的列序（含引用列序）来自 `ORDINAL_POSITION` 的顺序。

    生产代码自己不排序——它把顺序**托付给** `_KEY_COLUMN_SQL` 末尾那句
    `ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION`。所以两件事一起钉：
    装配出来的行内顺序，以及那句 ORDER BY 契约本身（删掉它，顺序就变成运气）。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.KEY_COLUMN_USAGE": [
            ("fk_tenant", "t_order", "TENANT_ID", 1, "t_tenant", "ID"),
            ("fk_tenant", "t_order", "USER_ID", 2, "t_user", "USER_ID"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    fk = snap.tables[0].fks[0]
    assert fk.columns == ("TENANT_ID", "USER_ID")
    assert fk.ref_columns == ("ID", "USER_ID")
    assert "ORDER BY TABLE_NAME, CONSTRAINT_NAME, ORDINAL_POSITION" in executed_sql(
        conn, "information_schema.KEY_COLUMN_USAGE")


# ---------------------------------------------------------------------------
# 评审回修：函数索引降级留字 + 索引按 (表, 索引名) 分组。
# ---------------------------------------------------------------------------


def test_functional_index_is_surfaced_in_notes():
    """函数索引（`COLUMN_NAME = NULL`）⇒ 必须在 `notes` 里留字（计划 §4.3 的"不支持"桶）。

    `_STATISTICS_SQL` 刻意不选 `STATISTICS.EXPRESSION`（那需要按实例版本门控），
    于是两边**同名但表达式不同**的函数索引都落成 `IndexPart(column=None, ...)`：
    dataclass 值相等 ⇒ 差异比对静默报"没变"、变更脚本也不生成。工具的看家本领出现盲区
    却毫无提示，比"少比一个维度"更糟。所以照生成列降级的先例**如实留字**。

    夹具给**两个**函数索引：`count == 1` 才钉得住"一次，不按索引重复"——
    只给一个的话"每索引追加一次"也能过。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.STATISTICS": [
            ("t_order", "idx_fn_a", 0, 1, None, None, "BTREE", "A"),
            ("t_order", "idx_fn_b", 0, 1, None, None, "BTREE", "A"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert snapshot_module._NOTE_FUNCTIONAL_INDEX in snap.notes
    assert snap.notes.count(snapshot_module._NOTE_FUNCTIONAL_INDEX) == 1


def test_named_columns_do_not_emit_functional_index_note():
    """只有具名列的普通索引 ⇒ **不**留函数索引说明（别把正常库也标成降级）。

    这是上一条的**反向守卫**：没有它，"无条件往 notes 里塞一句"也能让上一条变绿，
    而那种实现会让每份快照都带一句假降级——单向降级可以少比，但绝不能撒谎。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.STATISTICS": [
            ("t_order", "idx_code", 0, 1, "CODE", None, "BTREE", "A"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert snapshot_module._NOTE_FUNCTIONAL_INDEX not in snap.notes
    assert snap.notes == ()


def test_non_unique_parses_driver_shapes_without_losing_uniqueness():
    """`NON_UNIQUE` 必须按**整数**解析，覆盖 `b"0"` / `0.0` / `Decimal(0)` 这些驱动形状。

    早先是 `str(value) in ("0", "False", "false")`：PyMySQL 给 int `0` 时对，但换成
    `b"0"`（`str(b"0") == "b'0'"`）或 `0.0` 就静默把**唯一**索引判成普通索引——
    差异比对凭空冒出无意义的 DROP/ADD INDEX，且全程不报错。取不到值（`None`）保守判
    **不唯一**（宁可多报也不漏报）。反向语义相对 `_as_bool`：这里 `0` = 唯一。
    """
    conn = FakeConnection(snapshot_rows(**{
        "information_schema.STATISTICS": [
            ("t_order", "uniq_bytes", b"0", 1, "CODE", None, "BTREE", "A"),
            ("t_order", "nonuniq_bytes", b"1", 1, "CODE", None, "BTREE", "A"),
            ("t_order", "uniq_float", 0.0, 1, "CODE", None, "BTREE", "A"),
            ("t_order", "uniq_decimal", Decimal(0), 1, "CODE", None, "BTREE", "A"),
            ("t_order", "missing", None, 1, "CODE", None, "BTREE", "A"),
        ],
    }))
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert {index.name: index.unique for index in snap.tables[0].indexes} == {
        "uniq_bytes": True,
        "nonuniq_bytes": False,
        "uniq_float": True,
        "uniq_decimal": True,
        "missing": False,
    }


def test_indexes_are_grouped_per_table_not_merged_by_index_name():
    """索引分组的键必须是 `(TABLE_NAME, INDEX_NAME)`，不能只用索引名。

    每张表都有 `PRIMARY`，所以**单表夹具看不见**这个 bug：只用索引名分组时，
    两张表的 `PRIMARY` 会合成一条、parts 串台，而单表夹具里恰好没有第二张表来暴露它。
    后果不是报错，是差异报告与变更脚本双双走样（同名索引比错对象）。
    """
    conn = FakeConnection({
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_order", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
            ("t_user", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [],
        "information_schema.STATISTICS": [
            ("t_order", "PRIMARY", 0, 1, "ID", None, "BTREE", "A"),
            ("t_order", "idx_code", 0, 1, "CODE", None, "BTREE", "A"),
            ("t_user", "PRIMARY", 0, 1, "USER_ID", None, "BTREE", "A"),
            ("t_user", "idx_name", 0, 1, "NAME", None, "BTREE", "A"),
        ],
    })
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)
    order, user = snap.tables

    #: 连 parts 一起断：只用索引名分组时，t_order 的 PRIMARY 会是 ("ID", "USER_ID")。
    assert [(index.name, tuple(part.column for part in index.parts))
            for index in order.indexes] == [("PRIMARY", ("ID",)), ("idx_code", ("CODE",))]
    assert [(index.name, tuple(part.column for part in index.parts))
            for index in user.indexes] == [("PRIMARY", ("USER_ID",)), ("idx_name", ("NAME",))]
