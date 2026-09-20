# tests/test_db_tools_diff.py
"""`diff_snapshots` 是纯函数：快照字面量进、`SchemaDiff` 出（spec §5）。

**核心不变量**（spec §6.2）：`changed` / `only_in_source` / `only_in_target` 里的每一条
都会生成 SQL；凡是不生成的一律在 `manual` 里。所以本文件对"某类差异该进哪个字段"
逐条下断言，而不是只断言"N 条差异"。
"""

from __future__ import annotations

from iims_server.db_tools.diff import IgnoreOptions, diff_snapshots
from iims_server.db_tools.models import Column, ForeignKey, Index, IndexPart, Snapshot, Table


def column(name="ID", column_type="bigint", nullable=False, default=None, extra="",
           comment="", charset=None, collation=None, generation_expression=None) -> Column:
    return Column(name=name, column_type=column_type, nullable=nullable, default=default,
                  extra=extra, comment=comment, charset=charset, collation=collation,
                  generation_expression=generation_expression)


def table(name="t_order", *, engine="InnoDB", collation="utf8mb4_general_ci", comment="订单",
          auto_increment=100, partitioned=False, columns=None, indexes=None, fks=None) -> Table:
    return Table(
        name=name, engine=engine, collation=collation, comment=comment,
        auto_increment=auto_increment, partitioned=partitioned,
        columns=tuple(columns if columns is not None else (column(),)),
        indexes=tuple(indexes if indexes is not None else ()),
        fks=tuple(fks if fks is not None else ()),
    )


def snapshot(database="dfrhn_pos_test", tables=(), *, charset="utf8mb4",
             collation="utf8mb4_general_ci", notes=()) -> Snapshot:
    return Snapshot(database=database, default_charset=charset,
                    default_collation=collation, tables=tuple(tables), notes=tuple(notes))


def test_identical_snapshots_produce_empty_diff():
    """同库自比必须一条差异都没有（golden 用例的地基）。"""
    result = diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()]))
    assert result.only_in_source == ()
    assert result.only_in_target == ()
    assert result.changed == ()
    assert result.manual == ()
    assert result.ignored == ()
    assert result.counts["tables_scanned"] == 1
    assert result.counts["tables_changed"] == 0


def test_table_only_in_source_is_reported_and_not_manual():
    """源有目标无 ⇒ 进 only_in_source（会生成 CREATE TABLE），不进 manual。"""
    result = diff_snapshots(
        snapshot(tables=[table("a"), table("b")]), snapshot(tables=[table("a")])
    )
    assert result.only_in_source == ("b",)
    assert result.only_in_target == ()
    assert [item.kind for item in result.manual] == []
    assert result.counts["tables_created"] == 1


def test_table_only_in_target_goes_to_manual():
    """目标有源无 ⇒ 只进 manual（删表不可逆，绝不生成 DROP）。"""
    result = diff_snapshots(snapshot(tables=[table("a")]), snapshot(tables=[table("a"), table("b")]))
    assert result.only_in_target == ("b",)
    assert [(item.table, item.kind) for item in result.manual] == [("b", "table_only_in_target")]


def test_table_option_change_is_reported():
    """表引擎/表注释不同 ⇒ 进 changed 的 option_changes，逐字段给出源值与目标值。"""
    result = diff_snapshots(
        snapshot(tables=[table(engine="InnoDB", comment="订单")]),
        snapshot(tables=[table(engine="MyISAM", comment="订单表")]),
    )
    assert len(result.changed) == 1
    fields = {change.field: (change.source, change.target) for change in result.changed[0].option_changes}
    assert fields["engine"] == ("InnoDB", "MyISAM")
    assert fields["comment"] == ("订单", "订单表")


def test_database_default_collation_difference_is_manual():
    """库级默认字符集/排序规则不同 ⇒ manual（要改得用 ALTER DATABASE，超出本脚本定位）。"""
    result = diff_snapshots(
        snapshot(tables=[table()], collation="utf8mb4_general_ci"),
        snapshot(tables=[table()], collation="utf8mb4_bin"),
    )
    assert result.changed == ()
    assert [item.kind for item in result.manual] == ["database_default"]
    assert result.manual[0].table == ""


def test_snapshot_notes_are_merged_and_deduplicated():
    """两边的降级说明都要带上（spec §4.3：降级不许静默），同名只留一条。"""
    result = diff_snapshots(
        snapshot(tables=[table()], notes=["该实例不支持生成列对比"]),
        snapshot(tables=[table()], notes=["该实例不支持生成列对比", "该实例不支持函数索引"]),
    )
    assert result.notes == ("该实例不支持生成列对比", "该实例不支持函数索引")
