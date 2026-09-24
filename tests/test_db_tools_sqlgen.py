# tests/test_db_tools_sqlgen.py
"""`render_sql` 是纯函数：给定 diff + 源快照，逐字产出脚本。

两类断言同样重要：
1. **该生成的**：逐字比对（DBA 要照着执行，一个反引号都不能错）；
2. **不该生成的**：反断言 `DROP TABLE` / `DROP COLUMN` / `TRUNCATE` /
   `FOREIGN_KEY_CHECKS` / `CONVERT TO CHARACTER SET` 一律不出现（spec §6.4）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from iims_server.db_tools.diff import (
    ColumnDiff,
    FieldChange,
    FkDiff,
    IgnoreOptions,
    IndexDiff,
    ManualItem,
    SchemaDiff,
    TableDiff,
    diff_snapshots,
)
from iims_server.db_tools.models import Column, ForeignKey, Index, IndexPart, Snapshot, Table
from iims_server.db_tools.sqlgen import (
    MANUAL_LABELS,
    ScriptMeta,
    _quote,
    column_definition,
    render_sql,
)

WHEN = datetime(2026, 9, 20, 15, 30, 0, tzinfo=timezone.utc)


def column(name="ID", column_type="bigint", nullable=False, default=None, extra="",
           comment="", charset=None, collation=None, generation_expression=None) -> Column:
    return Column(name=name, column_type=column_type, nullable=nullable, default=default,
                  extra=extra, comment=comment, charset=charset, collation=collation,
                  generation_expression=generation_expression)


def table(name="t_order", *, engine="InnoDB", collation="utf8mb4_general_ci", comment="",
          auto_increment=None, partitioned=False, columns=None, indexes=None, fks=None) -> Table:
    return Table(name=name, engine=engine, collation=collation, comment=comment,
                 auto_increment=auto_increment, partitioned=partitioned,
                 columns=tuple(columns if columns is not None else (column(),)),
                 indexes=tuple(indexes or ()), fks=tuple(fks or ()))


def snapshot(database="target_db", tables=()) -> Snapshot:
    return Snapshot(database=database, default_charset="utf8mb4",
                    default_collation="utf8mb4_general_ci", tables=tuple(tables))


def meta(ignore=None) -> ScriptMeta:
    return ScriptMeta(project_name="演示项目", source_label="生产库 / source_db",
                      target_label="测试库 / target_db", generated_at=WHEN,
                      ignore=ignore or IgnoreOptions())


def statements_only(sql: str) -> str:
    """只留**可执行语句**（丢掉 `--` 注释行），反断言一律扫它。

    头部那句"本脚本不含 DROP TABLE / DROP COLUMN / …"是**给 DBA 看的声明**——spec §6.1
    把它定成固定格式，§6.4 也明确要求"头部提示"。它必然**逐字**包含禁令里的关键词，所以
    直接对整份脚本文本做 `not in` 是假阳性：挡住的不是"生成了危险语句"，而是"头部写了声明"。
    （计划原文在这条用例下方两行就讨论过同类假阳性——`ON UPDATE RESTRICT` 撞 `UPDATE`
    ——显然意图是"不生成"，而不是"连注释都不许提"。）
    """
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_header_states_direction_and_warning():
    """头部必须写清方向与"不由 IIMS 执行"——这是给 DBA 的唯一上下文。"""
    sql = render_sql(diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()])),
                     snapshot(tables=[table()]), meta=meta())

    assert "-- IIMS 数据库结构变更脚本" in sql
    assert "不由 IIMS 执行" in sql
    assert "演示项目" in sql
    assert "生产库 / source_db" in sql
    assert "测试库 / target_db" in sql
    assert "把「待改库」改成「基准库」的样子" in sql
    assert "忽略项：无" in sql
    assert "2026-09-20" in sql


def test_ignore_options_are_listed_in_header():
    sql = render_sql(
        diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()])),
        snapshot(tables=[table()]),
        meta=meta(IgnoreOptions(comments=True, charset=True)),
    )
    assert "忽略项：表与列注释、字符集与排序规则" in sql


def test_added_table_uses_verbatim_ddl():
    """新建表用源库 `SHOW CREATE TABLE` 原文（不重建），并且**排在所有 ALTER 之前**。"""
    source = snapshot(tables=[table("t_new"), table("t_other")])
    target = snapshot(tables=[table("t_other")])
    diff = diff_snapshots(source, target)
    sql = render_sql(diff, source, meta=meta(),
                     create_sql={"t_new": "CREATE TABLE `t_new` (\n  `ID` bigint NOT NULL\n) ENGINE=InnoDB"})

    assert "CREATE TABLE `t_new` (\n  `ID` bigint NOT NULL\n) ENGINE=InnoDB;" in sql
    # 新建表必须排在所有 ALTER 之前（顺序由 `test_created_tables_are_ordered_by_reference` 细钉）
    assert "-- 新建表：`t_new`" in sql


def test_missing_create_sql_degrades_to_a_loud_comment():
    """取不到建表语句时**不静默省略**：留一条提示，DBA 才知道要手工补（spec §10）。"""
    source = snapshot(tables=[table("t_new")])
    diff = diff_snapshots(source, snapshot(tables=[]))
    sql = render_sql(diff, source, meta=meta(), create_sql={})

    assert "未能从源库取到 `t_new` 的建表语句" in sql


def test_added_column_carries_position():
    """新增列带 `AFTER`/`FIRST` 对齐位置；定义写的是**源库那份完整定义**。

    计划原文把"新增带位置"与"变更写完整定义"塞进同一条用例，但那个夹具（两侧都有 `NAME`）
    在 `diff_snapshots` 里只会产出**一条** `kind="changed"` 的列差异，`ADD COLUMN` 根本不会生成
    ——断言恒不成立。这里拆成两条：本用例只钉新增路径。
    """
    source = snapshot(tables=[table(columns=[column("ID"), column("NAME", "varchar(20)",
                                                      nullable=True, default="", comment="名称",
                                                      charset="utf8mb4",
                                                      collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("ID")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert ("ALTER TABLE `t_order` ADD COLUMN `NAME` "
            "varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT '' "
            "COMMENT '名称' AFTER `ID`;") in sql


def test_modified_column_carries_full_definition():
    """变更列合并成**一条** `MODIFY COLUMN`，且写全源库定义（不是只写变化的字段）。"""
    source = snapshot(tables=[table(columns=[column("ID"), column("NAME", "varchar(20)",
                                                      nullable=True, default="", comment="名称",
                                                      charset="utf8mb4",
                                                      collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("ID"),
                                             column("NAME", "varchar(10)", nullable=False)])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert ("ALTER TABLE `t_order` MODIFY COLUMN `NAME` "
            "varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT '' "
            "COMMENT '名称';") in sql


def test_added_first_column_uses_first_keyword():
    source = snapshot(tables=[table(columns=[column("NEW"), column("ID")])])
    target = snapshot(tables=[table(columns=[column("ID")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "ADD COLUMN `NEW` bigint NOT NULL COMMENT '' FIRST;" in sql


def test_table_options_use_default_charset_not_convert_to():
    """表默认排序规则变更用 `DEFAULT CHARACTER SET`——**绝不**生成 `CONVERT TO`。"""
    source = snapshot(tables=[table(collation="utf8mb4_bin", engine="InnoDB", comment="订单")])
    target = snapshot(tables=[table(collation="utf8mb4_general_ci", engine="MyISAM", comment="旧")])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "ALTER TABLE `t_order` ENGINE=InnoDB;" in sql
    assert "ALTER TABLE `t_order` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;" in sql
    assert "ALTER TABLE `t_order` COMMENT='订单';" in sql
    assert "CONVERT TO CHARACTER SET" not in statements_only(sql)


def test_auto_increment_only_generated_when_not_ignored():
    source = snapshot(tables=[table(auto_increment=900)])
    target = snapshot(tables=[table(auto_increment=100)])
    strict = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "ALTER TABLE `t_order` AUTO_INCREMENT=900;" in strict

    lenient = render_sql(diff_snapshots(source, target,
                                        ignore=IgnoreOptions(auto_increment=True)),
                         source, meta=meta(IgnoreOptions(auto_increment=True)))
    assert "AUTO_INCREMENT=900" not in lenient
    assert "忽略项：AUTO_INCREMENT 起点" in lenient


def test_single_quote_in_comment_is_escaped():
    source = snapshot(tables=[table(comment="it's fine")])
    target = snapshot(tables=[table(comment="old")])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "COMMENT='it''s fine';" in sql


def test_forbidden_statements_never_appear():
    """反断言：四条"刻意不生成"一个都不许出现（含目标独有的表与列的场景）。"""
    source = snapshot(tables=[table(columns=[column("ID")])])
    target = snapshot(tables=[table("t_gone"), table(columns=[column("ID"), column("EXTRA_COL")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    # 只扫可执行语句：头部声明里逐字列着这几条禁令（spec §6.1），扫全文是假阳性
    generated = statements_only(sql)
    for forbidden in ("DROP TABLE", "DROP COLUMN", "TRUNCATE", "FOREIGN_KEY_CHECKS",
                      "CONVERT TO CHARACTER SET"):
        assert forbidden not in generated
    # `UPDATE`/`DELETE` 不在此列：本模块没有任何路径能产出 DML，而 `ON UPDATE RESTRICT`
    # 这种合法片段会让"包含 UPDATE 就失败"的断言变成假阳性。
    assert "INSERT INTO" not in generated


# ---------- Task 11：索引 / 外键 / 新建表依赖顺序 ----------


def index(name, parts, *, unique=False, index_type="BTREE") -> Index:
    return Index(name=name, unique=unique, index_type=index_type,
                 parts=tuple(IndexPart(column=part[0], sub_part=part[1] if len(part) > 1 else None)
                             for part in parts))


def foreign_key(name="fk_a", columns=("A_ID",), ref_table="t_a", ref_columns=("ID",),
                on_delete="RESTRICT", on_update="RESTRICT") -> ForeignKey:
    return ForeignKey(name=name, columns=tuple(columns), ref_table=ref_table,
                      ref_columns=tuple(ref_columns), on_delete=on_delete, on_update=on_update)


def test_index_added_removed_changed_statement_shapes():
    source = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",)]),
                                             index("idx_code", [("CODE", 20)]),
                                             index("uk_a", [("A",)], unique=True),
                                             index("ft_b", [("B",)], index_type="FULLTEXT")])])
    target = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",)]),
                                             index("idx_old", [("OLD",)]),
                                             index("idx_code", [("CODE",)]),
                                             index("uk_a", [("A",)]),
                                             index("ft_b", [("B",)])])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "ALTER TABLE `t_order` DROP INDEX `idx_old`;" in sql
    assert "ALTER TABLE `t_order` DROP INDEX `idx_code`;" in sql
    assert "ALTER TABLE `t_order` ADD KEY `idx_code` (`CODE`(20));" in sql
    assert "ALTER TABLE `t_order` ADD UNIQUE KEY `uk_a` (`A`);" in sql
    assert "ALTER TABLE `t_order` ADD FULLTEXT KEY `ft_b` (`B`);" in sql


def test_primary_key_index_change_uses_drop_primary_key():
    source = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",), ("TENANT_ID",)])])])
    target = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",)])])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "ALTER TABLE `t_order` DROP PRIMARY KEY;" in sql
    assert "ALTER TABLE `t_order` ADD PRIMARY KEY (`ID`, `TENANT_ID`);" in sql


def test_foreign_key_statements_and_ordering():
    """外键：DROP 在 ADD 之前，ADD 排在索引之后。"""
    source = snapshot(tables=[table(fks=[foreign_key("fk_tenant", ref_table="t_tenant",
                                                       on_delete="CASCADE")])])
    target = snapshot(tables=[table(fks=[foreign_key("fk_tenant", ref_table="t_tenant",
                                                       on_delete="RESTRICT")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    drop = "ALTER TABLE `t_order` DROP FOREIGN KEY `fk_tenant`;"
    add = ("ALTER TABLE `t_order` ADD CONSTRAINT `fk_tenant` FOREIGN KEY (`A_ID`) "
           "REFERENCES `t_tenant` (`ID`) ON DELETE CASCADE ON UPDATE RESTRICT;")
    assert drop in sql and add in sql
    assert sql.index(drop) < sql.index(add)


def test_created_tables_are_ordered_by_reference():
    """被引用的表先建；互相引用（成环）时退化为字典序并留提示。"""
    source = snapshot(tables=[table("t_child", fks=[foreign_key(ref_table="t_parent")]),
                              table("t_parent")])
    diff = diff_snapshots(source, snapshot(tables=[]))
    sql = render_sql(diff, source, meta=meta(),
                     create_sql={"t_child": "CREATE TABLE `t_child` (`ID` bigint);",
                                 "t_parent": "CREATE TABLE `t_parent` (`ID` bigint);"})
    assert sql.index("CREATE TABLE `t_parent`") < sql.index("CREATE TABLE `t_child`")

    cyclic = snapshot(tables=[table("a", fks=[foreign_key(ref_table="b")]),
                              table("b", fks=[foreign_key(ref_table="a")])])
    cyclic_sql = render_sql(diff_snapshots(cyclic, snapshot(tables=[])), cyclic, meta=meta(),
                            create_sql={"a": "CREATE TABLE `a` (`ID` bigint);",
                                        "b": "CREATE TABLE `b` (`ID` bigint);"})
    assert "外键成环" in cyclic_sql


def test_manual_trailer_lists_all_kinds_in_chinese():
    """需人工处理的清单要在脚本尾部逐条出现（不生成 ≠ 不告诉你）。"""
    source = snapshot(tables=[table(columns=[column("ID"), column("NEW_COL")])])
    target = snapshot(tables=[table("t_gone"),
                              table(columns=[column("ID"), column("OLD_COL")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "需人工处理（" in sql
    assert "[待改库独有的表] t_gone" in sql
    assert "[待改库多出的列] t_order" in sql


def test_every_changed_table_produces_a_modify_block():
    """**正向不变量**（执行期要求第 4 条）：凡在 `diff.changed` 里，就一定生成了 `-- 修改表：` 块。

    负向反断言（"脚本里没有 DROP TABLE"）挡不住"该生成而没生成"，所以守卫必须写成正向的：
    夹具刻意覆盖**四类**差异（表选项 / 列 / 索引 / 外键），且两张表都进了 `changed`。
    """
    source = snapshot(tables=[
        table(comment="新注释", engine="InnoDB",
              columns=[column("ID"), column("NAME", "varchar(20)")],
              indexes=[index("idx_new", [("NAME",)])],
              fks=[foreign_key("fk_a")]),
        table("t_other", indexes=[index("idx_other", [("ID",)])]),
    ])
    target = snapshot(tables=[
        table(comment="旧注释", engine="MyISAM",
              columns=[column("ID"), column("NAME", "varchar(10)")],
              indexes=[index("idx_old", [("ID",)])]),
        table("t_other"),
    ])
    diff = diff_snapshots(source, target)
    sql = render_sql(diff, source, meta=meta())

    assert {item.name for item in diff.changed} == {"t_order", "t_other"}
    for item in diff.changed:
        assert f"-- 修改表：`{item.name}`" in sql


# ---------- Task 11 执行期要求：三处静默路径各一条响亮出口 ----------


def diff_with(table_diff: TableDiff) -> SchemaDiff:
    """手工构造只含给定 `TableDiff` 的差异——用来打**运行期守卫**（`diff_snapshots` 产不出来）。"""
    return SchemaDiff(source_db="source_db", target_db="target_db",
                      only_in_source=(), only_in_target=(), changed=(table_diff,),
                      manual=(), ignored=(), notes=(), counts={})


def test_table_block_with_diffs_but_no_statements_warns_loudly():
    """出口 1：表进了 `changed` 却生不出任何语句 ⇒ 留响亮注释，**绝不**返回空块。"""
    diff = diff_with(TableDiff(name="t_order", option_changes=(
        FieldChange(field="engine", source="InnoDB", target="MyISAM"),)))
    # 源表 engine 为空 ⇒ `_table_option_statements` 生不出 ENGINE 语句，块里一条语句都没有
    sql = render_sql(diff, snapshot(tables=[table(engine=None)]), meta=meta())

    assert "-- 修改表：`t_order`" in sql
    assert "-- ⚠️ 表 `t_order` 的差异未能生成任何语句（请人工核对该表）" in sql


def test_unknown_index_kind_raises_loudly():
    """出口 2a：`kind` 是裸字符串、仓库没有类型检查器 ⇒ 未知取值必须运行期响亮失败。"""
    diff = diff_with(TableDiff(name="t_order", index_diffs=(
        IndexDiff(name="idx_a", kind="mystery"),)))

    with pytest.raises(ValueError, match="未知的差异类别：mystery"):
        render_sql(diff, snapshot(tables=[table(indexes=[index("idx_a", [("ID",)])])]), meta=meta())


def test_unknown_fk_kind_raises_loudly():
    """出口 2b：外键侧同一条守卫。"""
    diff = diff_with(TableDiff(name="t_order", fk_diffs=(
        FkDiff(name="fk_a", kind="mystery"),)))

    with pytest.raises(ValueError, match="未知的差异类别：mystery"):
        render_sql(diff, snapshot(tables=[table(fks=[foreign_key()])]), meta=meta())


def test_changed_table_missing_from_source_snapshot_warns_loudly():
    """出口 3：`changed` 里的表在源快照里找不到 = 快照与差异不一致，必须让 DBA 看见。"""
    diff = diff_with(TableDiff(name="t_ghost", column_diffs=(
        ColumnDiff(name="X", kind="added"),)))
    sql = render_sql(diff, snapshot(tables=[]), meta=meta())

    assert "-- ⚠️ 表 `t_ghost` 在源快照里找不到" in sql


# ---------- Fix A：外键 DROP 必须先于索引 DROP（MySQL ERROR 1553） ----------


def test_foreign_key_drop_precedes_index_drop():
    """Fix A：先拆外键、再动索引。

    MySQL 拒绝 `DROP INDEX` 掉一个仍被外键需要的索引（ERROR 1553），而 DDL 非事务、头部又
    刻意不生成 `SET FOREIGN_KEY_CHECKS=0` ⇒ 旧顺序（索引在外键之前）会让 DBA 拿到一份
    **执行到一半**的脚本。夹具：目标库在同一列上有外键 + 显式索引，源库的外键与索引定义都变了。
    """
    source = snapshot(tables=[table(indexes=[index("idx_a", [("A_ID",), ("B_ID",)])],
                                    fks=[foreign_key("fk_a", columns=("A_ID",),
                                                     on_delete="CASCADE")])])
    target = snapshot(tables=[table(indexes=[index("idx_a", [("A_ID",)])],
                                    fks=[foreign_key("fk_a", columns=("A_ID",),
                                                     on_delete="RESTRICT")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    drop_fk = "ALTER TABLE `t_order` DROP FOREIGN KEY `fk_a`;"
    drop_idx = "ALTER TABLE `t_order` DROP INDEX `idx_a`;"
    add_idx = "ALTER TABLE `t_order` ADD KEY `idx_a` (`A_ID`, `B_ID`);"
    add_fk = ("ALTER TABLE `t_order` ADD CONSTRAINT `fk_a` FOREIGN KEY (`A_ID`) "
              "REFERENCES `t_a` (`ID`) ON DELETE CASCADE ON UPDATE RESTRICT;")
    assert drop_fk in sql and drop_idx in sql and add_idx in sql and add_fk in sql
    # 1553：索引还被外键需要时不能先 DROP INDEX
    assert sql.index(drop_fk) < sql.index(drop_idx)
    # 同一类别内 DROP 在 ADD 之前；外键 ADD 排在索引 ADD 之后（索引先建好）
    assert sql.index(drop_idx) < sql.index(add_idx)
    assert sql.index(add_idx) < sql.index(add_fk)


def test_index_drops_precede_adds_within_the_category():
    """Fix A 附带的同类不变量：**同一索引**变了时 DROP 必须在 ADD 之前。"""
    source = snapshot(tables=[table(indexes=[index("idx_code", [("CODE", 20)])])])
    target = snapshot(tables=[table(indexes=[index("idx_code", [("CODE",)])])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert sql.index("DROP INDEX `idx_code`") < sql.index("ADD KEY `idx_code`")


# ---------- Fix B：默认值必须按列类型判定 ----------


@pytest.mark.parametrize(("col", "expected"), [
    # 数值列 + 裸数值 → 不加引号
    (column("C", "int", default="0"), "int NOT NULL DEFAULT 0 COMMENT ''"),
    (column("C", "bigint unsigned", default="10"), "bigint unsigned NOT NULL DEFAULT 10 COMMENT ''"),
    (column("C", "decimal(10,2)", default="-1.50"), "decimal(10,2) NOT NULL DEFAULT -1.50 COMMENT ''"),
    # 字符串列 → 永远加引号：'007' 裸写会被 MySQL 存成 '7'
    (column("C", "varchar(10)", default="007"), "varchar(10) NOT NULL DEFAULT '007' COMMENT ''"),
    (column("C", "char(4)", default="007"), "char(4) NOT NULL DEFAULT '007' COMMENT ''"),
    (column("C", "enum('a','b')", default="a"), "enum('a','b') NOT NULL DEFAULT 'a' COMMENT ''"),
    (column("C", "date", default="2020-01-01"), "date NOT NULL DEFAULT '2020-01-01' COMMENT ''"),
    # 字面量 'NULL' 必须加引号，否则默认值整个丢失
    (column("C", "varchar(10)", default="NULL"), "varchar(10) NOT NULL DEFAULT 'NULL' COMMENT ''"),
    # 空串与带空格的值：原样保留（引号里不 strip）
    (column("C", "varchar(10)", default=""), "varchar(10) NOT NULL DEFAULT '' COMMENT ''"),
    (column("C", "varchar(10)", default=" x "), "varchar(10) NOT NULL DEFAULT ' x ' COMMENT ''"),
    (column("C", "int", default=" 0 "), "int NOT NULL DEFAULT 0 COMMENT ''"),
    # 时间列的函数默认值 → 不加引号
    (column("C", "timestamp", default="CURRENT_TIMESTAMP"),
     "timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT ''"),
    (column("C", "timestamp(6)", default="CURRENT_TIMESTAMP(6)"),
     "timestamp(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) COMMENT ''"),
    (column("C", "datetime", default="CURRENT_TIMESTAMP"),
     "datetime NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT ''"),
    # MySQL 8 表达式默认值：EXTRA 原文带 DEFAULT_GENERATED ⇒ 原样裸输出
    (column("C", "varchar(36)", default="(uuid())", extra="DEFAULT_GENERATED"),
     "varchar(36) NOT NULL DEFAULT (uuid()) COMMENT ''"),
    (column("C", "timestamp", default="CURRENT_TIMESTAMP", extra="DEFAULT_GENERATED"),
     "timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT ''"),
    # 非字符串列上的裸 NULL（information_schema 无法与 'NULL' 区分，见 _default_sql docstring）
    (column("C", "int", nullable=True, default="NULL"), "int NULL DEFAULT NULL COMMENT ''"),
])
def test_default_sql_is_type_aware(col, expected):
    """Fix B：不看列类型就按文本判裸值，会把 `'007'` / `'(uuid())'` / `'NULL'` 渲染坏。"""
    assert column_definition(col) == expected


# ---------- Fix C：生成列的 MODIFY 必须重申 AS 子句 ----------


def test_generated_column_modify_restates_as_clause():
    """Fix C：生成列只改注释 ⇒ 走普通 `changed`，但 MODIFY 少了 AS 子句会被 MySQL 拒绝。"""
    source = snapshot(tables=[table(columns=[
        column("ID"), column("A"),
        column("G", "int", nullable=True, extra="VIRTUAL GENERATED",
               comment="新注释", generation_expression="(`A` + 1)"),
    ])])
    target = snapshot(tables=[table(columns=[
        column("ID"), column("A"),
        column("G", "int", nullable=True, extra="VIRTUAL GENERATED",
               comment="旧注释", generation_expression="(`A` + 1)"),
    ])])
    diff = diff_snapshots(source, target)
    # 夹具有效：只改了注释，没有下沉（下沉了就走 manual 不生成语句）
    kinds = {c.name: c.kind for td in diff.changed for c in td.column_diffs}
    assert kinds == {"G": "changed"}

    sql = render_sql(diff, source, meta=meta())
    # `information_schema.GENERATION_EXPRESSION` 本身就带 MySQL 的外层括号（如 `(`A` + 1)`），
    # 再套一层即 MySQL 自己 `SHOW CREATE TABLE` 的输出形态 `AS ((`A` + 1))`。
    assert ("ALTER TABLE `t_order` MODIFY COLUMN `G` int GENERATED ALWAYS AS ((`A` + 1)) VIRTUAL "
            "NULL COMMENT '新注释';") in sql
    # `EXTRA` 里的 VIRTUAL GENERATED 已由 AS 子句表达，不许重复拼
    assert "VIRTUAL GENERATED" not in sql


def test_generated_column_definition_stored_kind_and_add_column():
    """Fix C：STORED 生成列同样带子句；`ADD COLUMN` 路径共用 `column_definition`。"""
    assert column_definition(column(
        "G", "int", nullable=False, extra="STORED GENERATED",
        generation_expression="(`A` * 2)")) == (
        "int GENERATED ALWAYS AS ((`A` * 2)) STORED NOT NULL COMMENT ''")

    source = snapshot(tables=[table(columns=[column("ID"), column(
        "G", "int", nullable=True, extra="STORED GENERATED",
        generation_expression="(`ID` + 1)")])])
    target = snapshot(tables=[table(columns=[column("ID")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert ("ADD COLUMN `G` int GENERATED ALWAYS AS ((`ID` + 1)) STORED NULL "
            "COMMENT '' AFTER `ID`;") in sql


# ---------- Fix D：降级说明（Snapshot.notes）与忽略项（SchemaDiff.ignored）都要上脚本 ----------


def test_source_snapshot_notes_reach_the_script():
    """Fix D：`Snapshot.notes` 的降级说明必须写进脚本头——"没看到"不能被当成"没差异"。"""
    note = "该实例不支持生成列对比（information_schema.COLUMNS 里没有 GENERATION_EXPRESSION）"
    source = Snapshot(database="source_db", default_charset="utf8mb4",
                      default_collation="utf8mb4_general_ci", tables=(table(),), notes=(note,))
    sql = render_sql(diff_snapshots(source, snapshot(tables=[table()])), source, meta=meta())

    assert f"-- ⚠️ {note}" in sql


def test_ignored_items_are_listed_in_the_trailer():
    """Fix D：被忽略开关略过的差异**没生成语句，但也要让 DBA 看得见**（spec §5.4 第 2 条）。"""
    table_ignore = IgnoreOptions(comments=True)
    source = snapshot(tables=[table(comment="新注释")])
    target = snapshot(tables=[table(comment="旧注释")])
    diff = diff_snapshots(source, target, ignore=table_ignore)
    assert len(diff.ignored) == 1  # 夹具有效

    sql = render_sql(diff, source, meta=meta(table_ignore))
    assert "按忽略开关略过（1 项" in sql
    assert "[表 `t_order`] 表选项：注释" in sql
    assert "旧注释" in sql and "新注释" in sql

    column_ignore = IgnoreOptions(comments=True)
    source2 = snapshot(tables=[table(columns=[column("ID"),
                                              column("NAME", "varchar(20)", comment="新")])])
    target2 = snapshot(tables=[table(columns=[column("ID"),
                                              column("NAME", "varchar(20)", comment="旧")])])
    sql2 = render_sql(diff_snapshots(source2, target2, ignore=column_ignore), source2,
                      meta=meta(column_ignore))
    assert "[表 `t_order`] 列 `NAME`：注释" in sql2


# ---------- Fix E：字符集变更的 MODIFY 会重写数据，必须就地告警 ----------


def test_charset_changing_modify_carries_a_data_rewrite_warning():
    """Fix E：逐列 `MODIFY … CHARACTER SET` 会重写该列数据，头部那句"不含 CONVERT TO"盖不住它。"""
    source = snapshot(tables=[table(columns=[
        column("ID"),
        column("NAME", "varchar(20)", nullable=True, charset="utf8mb4",
               collation="utf8mb4_bin", comment="名称"),
    ])])
    target = snapshot(tables=[table(columns=[
        column("ID"),
        column("NAME", "varchar(20)", nullable=True, charset="utf8mb4",
               collation="utf8mb4_general_ci", comment="名称"),
    ])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    warning = "-- ⚠️ 列 `NAME` 的字符集/排序规则变更会重写该列数据"
    modify = ("ALTER TABLE `t_order` MODIFY COLUMN `NAME` varchar(20) "
              "CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL COMMENT '名称';")
    assert warning in sql and modify in sql
    assert sql.index(warning) < sql.index(modify)


def test_comment_only_change_has_no_rewrite_warning():
    """Fix E 的反面：只改注释（无 charset/collation 字段差异）不许多出数据重写告警。"""
    source = snapshot(tables=[table(columns=[column("ID"),
                                              column("NAME", "varchar(20)", nullable=True,
                                                     comment="新")])])
    target = snapshot(tables=[table(columns=[column("ID"),
                                              column("NAME", "varchar(20)", nullable=True,
                                                     comment="旧")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "会重写该列数据" not in sql


# ---------- 便宜的守卫补缺 ----------


def test_quote_escapes_backslash_and_single_quote():
    """`_quote` 的反斜杠转义此前只有单引号被钉；MySQL 默认配置下两者都要转义。"""
    assert _quote("a\\b'c") == "'a\\\\b''c'"
    assert _quote("尾\\") == "'尾\\\\'"


def test_extra_path_is_rendered_without_the_mysql8_marker():
    """`extra` 路径（此前没有用例传 `extra=`）：归一后的 EXTRA 要进定义，`DEFAULT_GENERATED` 不进。"""
    assert column_definition(column(
        "UPD", "timestamp", nullable=False, default="CURRENT_TIMESTAMP",
        extra="DEFAULT_GENERATED on update CURRENT_TIMESTAMP")) == (
        "timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP "
        "ON UPDATE CURRENT_TIMESTAMP COMMENT ''")
    assert column_definition(column("N", "int", extra="auto_increment")) == (
        "int NOT NULL AUTO_INCREMENT COMMENT ''")


def test_manual_trailer_labels_every_kind_and_library_level_item():
    """`MANUAL_LABELS` 的每个 kind 都要有中文标签；库级条目（table 为空）渲染成「（库级）」。"""
    manual = tuple(ManualItem(table="t_x", kind=kind, detail=f"d-{kind}")
                   for kind in MANUAL_LABELS)
    manual += (ManualItem(table="", kind="database_default", detail="库级差异"),
               ManualItem(table="t_y", kind="unknown_kind", detail="未知类别原样输出"))
    diff = SchemaDiff(source_db="source_db", target_db="target_db", only_in_source=(),
                      only_in_target=(), changed=(), manual=manual, ignored=(), notes=(),
                      counts={})
    sql = render_sql(diff, snapshot(), meta=meta())

    for kind, label in MANUAL_LABELS.items():
        assert f"[{label}] t_x：d-{kind}" in sql
    assert "[库默认字符集/排序规则不同] （库级）：库级差异" in sql
    assert "[unknown_kind] t_y：未知类别原样输出" in sql


def test_create_sql_trailing_semicolon_is_normalized_once():
    """`create_sql` 末尾的 `;` / 换行要归一成**一条**语句，不能出现 `;;` 或悬空换行。"""
    source = snapshot(tables=[table("t_new")])
    diff = diff_snapshots(source, snapshot(tables=[]))

    for raw in ("CREATE TABLE `t_new` (`ID` bigint)",
                "CREATE TABLE `t_new` (`ID` bigint);",
                "CREATE TABLE `t_new` (`ID` bigint);\n",
                "CREATE TABLE `t_new` (`ID` bigint);\n\n",
                "CREATE TABLE `t_new` (`ID` bigint)\n;\n"):
        sql = render_sql(diff, source, meta=meta(), create_sql={"t_new": raw})
        assert "CREATE TABLE `t_new` (`ID` bigint);" in sql
        assert ";;" not in sql
