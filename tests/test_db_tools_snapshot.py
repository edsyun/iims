# tests/test_db_tools_snapshot.py
"""`snapshot` 是唯一碰网络的模块：全部用例走假连接（AGENTS §2 第 2 条）。

假连接只要实现 ``cursor()`` / ``close()``；假游标实现 ``execute()`` / ``fetchall()`` /
``close()``。**行一律用元组**——PyMySQL 默认 cursor 返回元组，这才是生产形态。
"""

from __future__ import annotations

from iims.core.db_models import DbInstance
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


def instance(name="生产库", database="") -> DbInstance:
    return DbInstance(name=name, kind="mysql", host="10.0.0.1", port=3306, username="u",
                      password="p", database=database, timeout_seconds=5.0)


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
    assert params == ["dfrhn\\_%"]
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
    """`\\` 是 MySQL `LIKE` 的默认转义字符：前缀自身必须以**字面量**参与匹配。

    漏转 `\\` 的后果不是报错，而是前缀末尾的反斜杠把追加的 `%` 吞掉，
    于是"前缀过滤"静默变成"以 `abc%` 开头的全表匹配"。
    """
    conn = FakeConnection({"information_schema.SCHEMATA": [("abc\\d",)]})
    snapshot_module.list_databases(instance(), prefix="abc\\", _connect=lambda item: conn)

    sql, params = conn.cursor_obj.executed[-1]
    assert params == ["abc\\\\%"]
    assert "ESCAPE" in sql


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
    """
    class Degrading(FakeConnection):
        def cursor(self):
            outer = self

            class _Cur(FakeCursor):
                def execute(self, sql, params=None):
                    if "information_schema.COLUMNS" in sql and "GENERATION_EXPRESSION" in sql:
                        raise RuntimeError("Unknown column 'GENERATION_EXPRESSION'")
                    return super().execute(sql, params)

            return _Cur(outer._rows_by_marker)

    conn = Degrading({
        "information_schema.SCHEMATA": [("db1", "utf8mb4", "utf8mb4_general_ci")],
        "information_schema.TABLES": [
            ("t_a", "InnoDB", "utf8mb4_general_ci", "", None, "", "BASE TABLE"),
        ],
        "information_schema.COLUMNS": [("t_a", "ID", 1, "bigint", "NO", None, "", "", None, None)],
    })
    snap = snapshot_module.read_snapshot(instance(), "db1", _connect=lambda item: conn)

    assert [column.name for column in snap.tables[0].columns] == ["ID"]
    assert snap.tables[0].columns[0].generation_expression is None
    assert any("生成列" in note for note in snap.notes)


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
