# tests/test_db_tools_diff.py
"""`diff_snapshots` 是纯函数：快照字面量进、`SchemaDiff` 出（spec §5）。

**核心不变量**（spec §6.2）：`changed` / `only_in_source` / `only_in_target` 里的每一条
都会生成 SQL；凡是不生成的一律在 `manual` 里。所以本文件对"某类差异该进哪个字段"
逐条下断言，而不是只断言"N 条差异"。
"""

from __future__ import annotations

import pytest

from iims_server.db_tools.diff import (
    ColumnDiff,
    FieldChange,
    FkDiff,
    IgnoreOptions,
    IndexDiff,
    TableDiff,
    diff_snapshots,
)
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


def index(name, parts, *, unique=False, index_type="BTREE") -> Index:
    return Index(name=name, unique=unique, index_type=index_type,
                 parts=tuple(IndexPart(column=part[0], sub_part=part[1] if len(part) > 1 else None,
                                       descending=part[2] if len(part) > 2 else False)
                             for part in parts))


def foreign_key(name="fk_a", columns=("A_ID",), ref_table="t_a", ref_columns=("ID",),
                on_delete="RESTRICT", on_update="RESTRICT") -> ForeignKey:
    return ForeignKey(name=name, columns=tuple(columns), ref_table=ref_table,
                      ref_columns=tuple(ref_columns), on_delete=on_delete, on_update=on_update)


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

    # `_plain()` 的直接断言：有一侧读不到默认字符集时，detail 里**不许**漏出英文 `None`
    # （否则"面向用户文案一律中文"这条会以最不起眼的方式破掉）。
    missing = diff_snapshots(
        snapshot(tables=[table()], charset=None, collation=None),
        snapshot(tables=[table()], charset="utf8mb4", collation="utf8mb4_bin"),
    )
    detail = missing.manual[0].detail
    assert [item.kind for item in missing.manual] == ["database_default"]
    assert "None" not in detail
    assert "无" in detail


def test_snapshot_notes_are_merged_and_deduplicated():
    """两边的降级说明都要带上（spec §4.3：降级不许静默），同名只留一条。"""
    result = diff_snapshots(
        snapshot(tables=[table()], notes=["该实例不支持生成列对比"]),
        snapshot(tables=[table()], notes=["该实例不支持生成列对比", "该实例不支持函数索引"]),
    )
    assert result.notes == ("该实例不支持生成列对比", "该实例不支持函数索引")


def test_has_generated_changes_covers_every_category():
    """四类差异**各自**都能让表进 `changed`——新增第五类时忘了登记，这里会红。

    这是那条核心不变量在 diff 侧的**唯一真守卫**：`changed` 是 `has_generated_changes`
    过滤出来的，所以"断言 changed 里的元素都有该属性"是**恒真式**（Task 4 复审实测：
    把属性强制成"所有类别都漏登记"，那条旧用例仍绿）。逐类别断言才有鉴别力。
    """
    empty = TableDiff(name="t")
    assert empty.has_generated_changes is False

    assert TableDiff(name="t", option_changes=(FieldChange("engine", "InnoDB", "MyISAM"),)
                     ).has_generated_changes is True
    assert TableDiff(name="t", column_diffs=(ColumnDiff(name="c", kind="added"),)
                     ).has_generated_changes is True
    assert TableDiff(name="t", index_diffs=(IndexDiff(name="i", kind="added"),)
                     ).has_generated_changes is True
    assert TableDiff(name="t", fk_diffs=(FkDiff(name="f", kind="added"),)
                     ).has_generated_changes is True

    # 登记表必须与 TableDiff 的字段**逐一对应**：新增第五类差异却不登记进
    # `has_generated_changes` 时，这一行会红（前四条断言抓不住那种漏登记）。
    assert {name for name in TableDiff.__dataclass_fields__ if name != "name"} == {
        "option_changes", "column_diffs", "index_diffs", "fk_diffs",
    }


def test_counts_and_containers_agree_and_keys_are_fixed():
    """`counts` 六个键**一个不多一个不少**，且与容器长度一致（页面概览直接吃这些数字）。

    `tables_scanned` 是**源表数**（源有 `a` 与 `gone` 两张）：`a` 有差异进 changed、
    `gone` 进 only_in_source，所以这里恰好 = `len(changed) + len(only_in_source)`；
    没有"两边都有、但只有 manual 差异"的表参与这个等式。
    """
    result = diff_snapshots(
        snapshot(tables=[table("a"), table("gone")]),
        snapshot(tables=[table("a", engine="MyISAM"), table("extra")]),
    )
    assert set(result.counts) == {
        "tables_scanned", "tables_changed", "tables_created",
        "tables_only_in_target", "manual", "ignored",
    }
    assert result.counts["tables_scanned"] == 2
    assert result.counts["tables_created"] == 1
    assert result.counts["tables_changed"] == len(result.changed)
    assert result.counts["tables_scanned"] == len(result.changed) + len(result.only_in_source)
    assert result.counts["tables_created"] == len(result.only_in_source)
    assert result.counts["tables_only_in_target"] == len(result.only_in_target)
    assert result.counts["manual"] == len(result.manual)
    assert result.counts["ignored"] == len(result.ignored)


def test_partitioned_difference_is_manual():
    """`partitioned` 不同 ⇒ manual，且**不改 changed**（这条分支原本零用例覆盖）。"""
    result = diff_snapshots(
        snapshot(tables=[table(partitioned=True)]),
        snapshot(tables=[table(partitioned=False)]),
    )
    assert result.changed == ()
    assert [(item.table, item.kind) for item in result.manual] == [("t_order", "partition")]


def test_schema_diff_is_deliberately_unhashable():
    """`SchemaDiff` 刻意不可哈希（spec §5.2）——`isinstance` 就该是 False，不是"调用才炸"。"""
    from collections.abc import Hashable

    result = diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()]))
    assert not isinstance(result, Hashable)
    with pytest.raises(TypeError):
        hash(result)


# ---------- Task 5：列级差异 + 忽略开关 + 两类整列下沉 ----------


def test_added_column_is_reported_and_removed_column_is_manual():
    """源有目标无的列 ⇒ ColumnDiff('added')；目标多出的列 ⇒ 只进 manual。"""
    source = snapshot(tables=[table(columns=[column("ID"), column("NEW_COL", "varchar(10)")])])
    target = snapshot(tables=[table(columns=[column("ID"), column("OLD_COL", "varchar(10)")])])
    result = diff_snapshots(source, target)

    kinds = {item.name: item.kind for item in result.changed[0].column_diffs}
    assert kinds == {"NEW_COL": "added"}
    assert [(item.kind) for item in result.manual] == ["column_only_in_target"]
    assert "OLD_COL" in result.manual[0].detail


def test_column_changes_are_field_level_and_merged():
    """同一列的多项差异要在一条 ColumnDiff 里逐字段给出（sqlgen 才能合并成一条 MODIFY）。"""
    source = snapshot(tables=[table(columns=[column("NAME", "varchar(20)", nullable=False, comment="新名")])])
    target = snapshot(tables=[table(columns=[column("NAME", "varchar(10)", nullable=True, comment="旧名")])])
    result = diff_snapshots(source, target)

    assert len(result.changed[0].column_diffs) == 1
    diff = result.changed[0].column_diffs[0]
    assert diff.kind == "changed"
    assert [(c.field, c.source, c.target) for c in diff.changes] == [
        ("column_type", "varchar(20)", "varchar(10)"),
        ("nullable", "否", "是"),
        ("comment", "新名", "旧名"),
    ]


def test_per_column_collation_difference_is_detected():
    """逐列 collation 是真实数据里的**常态**（`docs/exports/ddl/` 实测），必须报出来。"""
    source = snapshot(tables=[table(columns=[column("CODE", "varchar(20)", charset="utf8mb4",
                                                   collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("CODE", "varchar(20)", charset="utf8mb4",
                                                   collation="utf8mb4_general_ci")])])
    result = diff_snapshots(source, target)

    fields = [change.field for change in result.changed[0].column_diffs[0].changes]
    assert fields == ["collation"]


def test_ignore_switch_moves_difference_to_ignored_not_away():
    """忽略 ≠ 丢弃：被忽略的差异要出现在 `ignored` 里，且带源值/目标值。"""
    source = snapshot(tables=[table(comment="新注释", auto_increment=100,
                                    columns=[column(comment="新列注释")])])
    target = snapshot(tables=[table(comment="旧注释", auto_increment=500,
                                    columns=[column(comment="旧列注释")])])

    strict = diff_snapshots(source, target)
    assert len(strict.changed[0].option_changes) == 2      # comment + auto_increment
    assert len(strict.changed[0].column_diffs) == 1
    assert strict.ignored == ()

    lenient = diff_snapshots(source, target,
                             ignore=IgnoreOptions(comments=True, auto_increment=True))
    assert lenient.changed == ()
    assert lenient.manual == ()
    fields = {(item.where, item.field) for item in lenient.ignored}
    assert fields == {("表选项", "comment"), ("表选项", "auto_increment"),
                      ("列 `ID`", "comment")}
    assert lenient.counts["ignored"] == 3


def test_ignore_charset_only_affects_charset_and_collation():
    """开关是**字段级**的：忽略字符集不会顺手把类型差异也吞掉。"""
    source = snapshot(tables=[table(columns=[column("CODE", "varchar(20)", collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("CODE", "varchar(10)", collation="utf8mb4_general_ci")])])
    result = diff_snapshots(source, target, ignore=IgnoreOptions(charset=True))

    fields = [change.field for change in result.changed[0].column_diffs[0].changes]
    assert fields == ["column_type"]
    assert [item.field for item in result.ignored] == ["collation"]


def test_primary_key_type_change_sinks_whole_column_into_manual():
    """主键列的类型变更**整列**下沉到 manual：不进 changed（否则"页面列了但脚本没有"）。

    ⚠️ 计划原文此处断言 `result.changed[0].column_diffs == ()`：整列下沉后该表**一条可生成
    的差异都没有**，`changed` 本就是空的，取 `[0]` 直接 IndexError（计划笔误）。这里改成
    **更强**的 `changed == ()`——"连表都不许进 changed"，与 spec §6.2 例外 1 一致。
    """
    source = snapshot(tables=[table(columns=[column("ID", "bigint")],
                                    indexes=[Index(name="PRIMARY", unique=True, index_type="BTREE",
                                                   parts=(IndexPart(column="ID"),))])])
    target = snapshot(tables=[table(columns=[column("ID", "int")],
                                    indexes=[Index(name="PRIMARY", unique=True, index_type="BTREE",
                                                   parts=(IndexPart(column="ID"),))])])
    result = diff_snapshots(source, target)

    kinds = [(item.table, item.kind) for item in result.manual]
    assert ("t_order", "pk_type") in kinds
    assert result.changed == ()


def test_primary_key_comment_change_still_generates_modify():
    """主键列的**其它**变更照常生成（只有 `column_type` 触发整列下沉）。"""
    pk = [Index(name="PRIMARY", unique=True, index_type="BTREE", parts=(IndexPart(column="ID"),))]
    source = snapshot(tables=[table(columns=[column("ID", "bigint", comment="新")], indexes=pk)])
    target = snapshot(tables=[table(columns=[column("ID", "bigint", comment="旧")], indexes=pk)])
    result = diff_snapshots(source, target)

    assert [(c.name, c.kind) for c in result.changed[0].column_diffs] == [("ID", "changed")]
    assert [item.kind for item in result.manual] == []


def test_generated_column_expression_change_sinks_whole_column_into_manual():
    """生成列表达式变更整列下沉（spec §6.2 例外 2）。"""
    source = snapshot(tables=[table(columns=[
        column("TOTAL", "int", extra="STORED GENERATED", generation_expression="(`A` + `B`)")])])
    target = snapshot(tables=[table(columns=[
        column("TOTAL", "int", extra="STORED GENERATED", generation_expression="(`A` - `B`)")])])
    result = diff_snapshots(source, target)

    assert result.changed == ()
    assert [item.kind for item in result.manual] == ["generated_column"]


def test_column_order_difference_is_manual():
    """列集合相同、次序不同 ⇒ manual（不生成）。"""
    source = snapshot(tables=[table(columns=[column("A"), column("B")])])
    target = snapshot(tables=[table(columns=[column("B"), column("A")])])
    result = diff_snapshots(source, target)

    assert [item.kind for item in result.manual] == ["column_order"]


def test_mysql8_default_generated_marker_is_not_a_difference():
    """MySQL 8 的 `DEFAULT_GENERATED` 是内部标记，**不是**结构差异（Task 3 评审 M6）。

    源库 5.7 / 目标库 8.0 时，每个 `DEFAULT CURRENT_TIMESTAMP` 列都会带上它；
    按原值比会让这些列全部报假的 `extra` 差异，把真差异淹掉。
    """
    source = snapshot(tables=[table(columns=[
        column("CREATED_AT", "datetime", extra="on update CURRENT_TIMESTAMP")])])
    target = snapshot(tables=[table(columns=[
        column("CREATED_AT", "datetime",
               extra="DEFAULT_GENERATED on update CURRENT_TIMESTAMP")])])
    result = diff_snapshots(source, target)

    assert result.changed == ()
    assert result.manual == ()
    assert result.ignored == ()


# ---------- Task 5 评审回修（I1/I2/I3 + Q4 第二缺口）----------


def _primary_key(column_name: str) -> list[Index]:
    return [Index(name="PRIMARY", unique=True, index_type="BTREE",
                  parts=(IndexPart(column=column_name),))]


def test_primary_key_on_target_only_still_sinks_column_type_change():
    """**目标有 PK、源无 PK** 且该列类型不同 ⇒ 仍整列下沉（评审 I2）。

    SQL 在**目标库**执行，风险来自目标库当前的主键状态；spec §6.5 的语句顺序是
    "表选项 → 列变更 → 索引"，MODIFY 执行时目标的主键约束**还在**。只看源表会漏掉这种
    情形，直接生成 `column_type bigint→int` 的 MODIFY——正是 §6.3 称为"值域/数据风险
    最高"的那一类。

    ⚠️ **Task 6 修正了一处断言**（本夹具的行为变了，I2 的守卫没变）：本夹具里"目标有 PK、
    源无 PK"**本身**就是一条可生成的索引差异——`IndexDiff('PRIMARY', 'removed')`，Task 10
    会生成 `DROP PRIMARY KEY`（计划 Task 10 `_drop_index_sql` 明写）。所以这张表**理应**进
    `changed`，原断言 `result.changed == ()` 在索引级差异落地后必然不成立。
    I2 真正要守的是"该列**一条 MODIFY 都不生成**"，故改为钉 `column_diffs` 为空：
    它比 `changed == ()` 更**精确**（既不放过该列的任何列差异，也不被索引维度误伤）。
    """
    source = snapshot(tables=[table(columns=[column("ID", "bigint")])])
    target = snapshot(tables=[table(columns=[column("ID", "int")], indexes=_primary_key("ID"))])
    result = diff_snapshots(source, target)

    # 该表进 changed 的唯一原因是索引差异（PRIMARY removed）；列维度**一条都不能有**
    assert all(not item.column_diffs for item in result.changed)
    # 钉住"这张表为什么进 changed"：只有目标多出的 PRIMARY（会生成 DROP PRIMARY KEY）。
    # 少了这句，`all()` 在 `changed` 为空时会空真通过（上面那句索引维度被弄丢的回归就抓不住）。
    assert [(t.name, [(d.name, d.kind) for d in t.index_diffs]) for t in result.changed] == [
        ("t_order", [("PRIMARY", "removed")])]
    assert [(item.table, item.kind) for item in result.manual] == [("t_order", "pk_type")]


def test_virtual_stored_switch_sinks_whole_column():
    """`VIRTUAL ↔ STORED`、表达式与类型都不变 ⇒ 仍整列下沉（评审 I3）。

    MySQL 不支持把 Virtual 生成列改成 Stored（反之亦然），只能 DROP + ADD；若放进
    `changed`，Task 10 会生成一条**必然被拒**的 MODIFY。
    """
    source = snapshot(tables=[table(columns=[
        column("TOTAL", "int", extra="VIRTUAL GENERATED",
               generation_expression="(`A` + `B`)")])])
    target = snapshot(tables=[table(columns=[
        column("TOTAL", "int", extra="STORED GENERATED",
               generation_expression="(`A` + `B`)")])])
    result = diff_snapshots(source, target)

    assert result.changed == ()
    assert [item.kind for item in result.manual] == ["generated_column"]


def test_generated_primary_key_column_reports_both_reasons():
    """既是生成列又是主键的列（STORED 生成列可做 PK）⇒ 两条下沉原因**都要报**（评审 Q4）。

    first-match-wins 会吞掉 `pk_type`，DBA 就看不到"它还是主键"（意味着要先 DROP PK 再 ADD）。
    顺序固定为"生成列 → 主键类型"。
    """
    source = snapshot(tables=[table(
        columns=[column("TOTAL", "bigint", extra="STORED GENERATED",
                        generation_expression="(`A` + `B`)")],
        indexes=_primary_key("TOTAL"),
    )])
    target = snapshot(tables=[table(
        columns=[column("TOTAL", "int", extra="STORED GENERATED",
                        generation_expression="(`A` - `B`)")],
        indexes=_primary_key("TOTAL"),
    )])
    result = diff_snapshots(source, target)

    assert result.changed == ()
    assert [item.kind for item in result.manual] == ["generated_column", "pk_type"]


def test_sunk_column_detail_lists_every_unsent_change():
    """下沉列同时有**其它**差异时，`manual` 的 detail 必须列出**全部**未生成差异（评审 I1）。

    否则 DBA 会以为"只差类型"，而 `comment` 的"旧 → 新"在任何出口都不存在。
    夹具里 `default=None → "5"` 是**鉴别 `_plain`** 用的：detail 里 `None` 必须显示成「无」，
    不能漏出英文 `None`（N1 的修法此前无任何用例钉住，换回 `_render` 全部用例仍绿）。
    """
    source = snapshot(tables=[table(columns=[column("ID", "bigint", default=None, comment="新注释")],
                                    indexes=_primary_key("ID"))])
    target = snapshot(tables=[table(columns=[column("ID", "int", default="5", comment="旧注释")],
                                    indexes=_primary_key("ID"))])
    result = diff_snapshots(source, target)

    assert result.changed == ()
    assert [item.kind for item in result.manual] == ["pk_type"]
    detail = result.manual[0].detail
    assert "comment" in detail
    assert "新注释" in detail and "旧注释" in detail
    assert "None" not in detail          # `None` 必须走 `_plain` 显示成「无」
    assert "无" in detail


def test_sunk_column_still_reports_ignored_field_level_differences():
    """下沉列 + 忽略开关：`comment` 进 `ignored`，**同时**该列仍因 `pk_type` 下沉（评审 I1）。

    "忽略 ≠ 丢弃"与"整列下沉"两条口径各管各的：忽略是**字段级**的，与整列是否下沉无关。
    """
    source = snapshot(tables=[table(columns=[column("ID", "bigint", comment="新注释")],
                                    indexes=_primary_key("ID"))])
    target = snapshot(tables=[table(columns=[column("ID", "int", comment="旧注释")],
                                    indexes=_primary_key("ID"))])
    result = diff_snapshots(source, target, ignore=IgnoreOptions(comments=True))

    assert result.changed == ()
    assert [(item.where, item.field, item.source, item.target) for item in result.ignored] == [
        ("列 `ID`", "comment", "新注释", "旧注释"),
    ]
    assert [item.kind for item in result.manual] == ["pk_type"]


# ---------- Task 6：索引级 + 外键级差异 ----------


def test_index_added_removed_and_changed():
    """索引：新增/删除/变更都**会生成 SQL**，所以都进 changed（`removed` 生成 DROP INDEX）。"""
    source = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",)]),
                                             index("idx_new", [("NEW",)]),
                                             index("idx_code", [("CODE", 20)])])])
    target = snapshot(tables=[table(indexes=[index("PRIMARY", [("ID",)]),
                                             index("idx_old", [("OLD",)]),
                                             index("idx_code", [("CODE",)])])])
    result = diff_snapshots(source, target)
    diffs = {item.name: item for item in result.changed[0].index_diffs}

    assert diffs["idx_new"].kind == "added"
    assert diffs["idx_old"].kind == "removed"
    assert diffs["idx_code"].kind == "changed"
    assert [(c.field, c.source, c.target) for c in diffs["idx_code"].changes] == [("parts", "CODE(20)", "CODE")]


def test_index_unique_and_type_differences_are_detected():
    """唯一性与索引类型（FULLTEXT 等）都要比——只比列会漏掉真正的差异。"""
    source = snapshot(tables=[table(indexes=[index("uk_a", [("A",)], unique=True, index_type="BTREE")])])
    target = snapshot(tables=[table(indexes=[index("uk_a", [("A",)], unique=False, index_type="FULLTEXT")])])
    result = diff_snapshots(source, target)

    fields = [c.field for c in result.changed[0].index_diffs[0].changes]
    assert fields == ["unique", "index_type"]


def test_foreign_key_rules_are_compared():
    """外键动作（ON DELETE/ON UPDATE）是真正的差异：只比列会漏掉 CASCADE → RESTRICT。"""
    source = snapshot(tables=[table(fks=[foreign_key(on_delete="CASCADE")])])
    target = snapshot(tables=[table(fks=[foreign_key(on_delete="RESTRICT")])])
    result = diff_snapshots(source, target)

    assert [(c.field, c.source, c.target) for c in result.changed[0].fk_diffs[0].changes] == [
        ("on_delete", "CASCADE", "RESTRICT")
    ]


def test_foreign_key_added_and_removed():
    source = snapshot(tables=[table(fks=[foreign_key("fk_new", ref_table="t_b")])])
    target = snapshot(tables=[table(fks=[foreign_key("fk_old", ref_table="t_c")])])
    result = diff_snapshots(source, target)
    kinds = {item.name: item.kind for item in result.changed[0].fk_diffs}

    assert kinds == {"fk_new": "added", "fk_old": "removed"}


def test_field_registries_stay_in_sync_with_the_models():
    """四个 `_*_FIELDS` 只登记**真实且有意比较**的字段——漏登记 = 该维度静默消失。

    第一句钉"登记的必须是真字段"；后两句守住**显式排除集的两个方向**：模型新增字段却不登记时
    会红，逼着做一次"要不要比这个字段"的决定；排除项写错名字时也会红。最后四句把当前登记
    内容钉成字面量。

    `_TABLE_FIELDS` 是第四个同形登记表（由 `_table_option_changes` 消费）：漏登记它同样会让
    表级维度静默消失（`changed` / `manual` / `ignored` 三个出口都没有），与本用例防的原始病灶同类。
    """
    import dataclasses

    from iims_server.db_tools.diff import _COLUMN_FIELDS, _FK_FIELDS, _INDEX_FIELDS, _TABLE_FIELDS
    from iims_server.db_tools.models import Column, ForeignKey, Index, Table

    for fields, model, excluded in (
        # `generation_expression` 走 `_sink_column` 单独判定，`name` 是配对键。
        (_COLUMN_FIELDS, Column, {"name", "generation_expression"}),
        (_INDEX_FIELDS, Index, {"name"}),
        (_FK_FIELDS, ForeignKey, {"name"}),
        # `columns` / `indexes` / `fks` 是独立结构（各由 `_diff_columns` / `_diff_indexes` /
        # `_diff_fks` 逐项比较）；`partitioned` 走 `_diff_table` 的 manual 分支。
        (_TABLE_FIELDS, Table, {"name", "columns", "indexes", "fks", "partitioned"}),
    ):
        available = {item.name for item in dataclasses.fields(model)}
        assert set(fields) <= available, f"{model.__name__} 里没有这些字段：{set(fields) - available}"
        missing = available - set(fields)
        # 漏登记 = 该维度静默消失：模型新增字段却没登记也没显式排除时这一句会红
        # （上一句只保证"登记的是真字段"，抓不住"漏登记"）。
        assert missing <= excluded, (
            f"{model.__name__} 有字段既没登记也没被显式排除：{missing - excluded}")
        # 反过来：`excluded` 里的名字必须是真实字段（拼错的排除项会让 `<=` 静默放过）
        assert excluded <= available, (
            f"{model.__name__} 的排除集里有不存在的字段：{excluded - available}")

    assert set(_COLUMN_FIELDS) == {
        "column_type", "nullable", "default", "extra", "comment", "charset", "collation"}
    assert set(_INDEX_FIELDS) == {"parts", "unique", "index_type"}
    assert set(_FK_FIELDS) == {"columns", "ref_table", "ref_columns", "on_delete", "on_update"}
    assert set(_TABLE_FIELDS) == {"engine", "collation", "comment", "auto_increment"}


def test_named_diff_classes_are_isomorphic():
    """`_diff_named` 靠"三个 diff 类同形"的隐式约定构造它们；把约定显式钉住。"""
    from iims_server.db_tools.diff import ColumnDiff, FkDiff, IndexDiff

    for cls in (ColumnDiff, IndexDiff, FkDiff):
        assert {"name", "kind", "changes"} <= set(cls.__dataclass_fields__)
