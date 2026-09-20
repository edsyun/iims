# iims_server/db_tools/diff.py
"""结构差异的**纯函数**实现：吃两个 `Snapshot`，吐 `SchemaDiff`。

**核心不变量**（spec §6.2）：``SchemaDiff.changed`` / ``only_in_source`` /
``only_in_target`` 里的每一条都会生成 SQL；凡是不生成的差异一律在 ``manual`` 里。
"某类差异一律不生成"的判定**只在本模块发生**，``sqlgen`` 只消费结果——所以不存在
"生成器绕过清单"的可能。

只依赖 ``models`` 与标准库：不碰网络、不碰文件、不碰 SQLite。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .models import Column, ForeignKey, Index, IndexPart, Snapshot, Table

__all__ = [
    "ColumnDiff",
    "FieldChange",
    "FkDiff",
    "IgnoredItem",
    "IgnoreOptions",
    "IndexDiff",
    "ManualItem",
    "SchemaDiff",
    "TableDiff",
    "diff_snapshots",
]

#: 列级可比字段（顺序固定：页面按这个顺序显示，用例按这个顺序断言）。
_COLUMN_FIELDS = ("column_type", "nullable", "default", "extra", "comment", "charset", "collation")
#: 索引级可比字段。
_INDEX_FIELDS = ("parts", "unique", "index_type")
#: 外键级可比字段。
_FK_FIELDS = ("columns", "ref_table", "ref_columns", "on_delete", "on_update")
#: 表级可比字段。
_TABLE_FIELDS = ("engine", "collation", "comment", "auto_increment")

#: 字段 → 「管理它的忽略开关名」（不在表里的字段永不可忽略）。
_IGNORABLE = {
    "comment": "comments",
    "auto_increment": "auto_increment",
    "collation": "charset",
    "charset": "charset",
}


@dataclass(frozen=True)
class IgnoreOptions:
    """三个可勾选的忽略开关（spec §5.4）。默认全 False = 严格。"""

    comments: bool = False
    auto_increment: bool = False
    charset: bool = False


@dataclass(frozen=True)
class FieldChange:
    field: str
    source: str | None
    target: str | None


@dataclass(frozen=True)
class ColumnDiff:
    name: str
    kind: str                      # 'added' | 'changed'（没有 'removed'：删除列进 manual）
    changes: tuple[FieldChange, ...] = ()


@dataclass(frozen=True)
class IndexDiff:
    name: str
    kind: str                      # 'added' | 'removed' | 'changed'
    changes: tuple[FieldChange, ...] = ()


@dataclass(frozen=True)
class FkDiff:
    name: str
    kind: str
    changes: tuple[FieldChange, ...] = ()


@dataclass(frozen=True)
class TableDiff:
    name: str
    option_changes: tuple[FieldChange, ...] = ()
    column_diffs: tuple[ColumnDiff, ...] = ()
    index_diffs: tuple[IndexDiff, ...] = ()
    fk_diffs: tuple[FkDiff, ...] = ()

    @property
    def has_generated_changes(self) -> bool:
        """有没有需要生成 SQL 的差异（= 这张表该进 ``changed``）。

        **新增差异类别必须在这里登记**——漏登记 = 该表被静默丢出 ``changed``，
        页面看不到、脚本也不生成。`tests/test_db_tools_diff.py` 有一条不变量用例钉着它。
        """
        return bool(self.option_changes or self.column_diffs
                    or self.index_diffs or self.fk_diffs)


@dataclass(frozen=True)
class ManualItem:
    """**不生成 SQL** 的差异：只提示人工处理（spec §6.3）。"""

    table: str                     # 库级差异用空串（页面上渲染成「（库级）」）
    kind: str
    detail: str


@dataclass(frozen=True)
class IgnoredItem:
    """被开关忽略的差异：**从 changed/manual 移过来，不丢弃**（spec §5.4 第 2 条）。"""

    table: str
    where: str
    field: str
    source: str | None
    target: str | None


@dataclass(frozen=True)
class SchemaDiff:
    source_db: str
    target_db: str
    only_in_source: tuple[str, ...]
    only_in_target: tuple[str, ...]
    changed: tuple[TableDiff, ...]
    manual: tuple[ManualItem, ...]
    ignored: tuple[IgnoredItem, ...]
    notes: tuple[str, ...]
    counts: dict[str, int]

    #: `counts` 是 dict ⇒ 本类型**刻意不可哈希**（spec §5.2）：只有 `Snapshot` 需要值语义
    #: 与可哈希。显式置 None，免得看着能哈希、`hash()` 才炸。
    __hash__ = None            # type: ignore[assignment]


# ---------- 值 → 可显示文本 ----------


def _render(value) -> str | None:
    """把比较值渲染成**展示文本**；``None`` 保持 ``None``。

    ⚠️ **判等绝不走这里**：判等用结构化的原值（见 `_route_changes`）。若拿展示文本判等，
    将来任何一次"为了好看"的格式调整（大小写、空白、单位、i18n）都会**静默改变差异判定**，
    而这种故障排查起来极贵。展示与判等必须同源但不同路。

    刻意**不**收 `field` 参数（回修 6）：字段相关的格式化是"展示随字段分流"的入口，
    一旦留下，日后很容易在这里塞进与字段挂钩的判等分支，侵蚀上面那条分路。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, tuple):
        return "、".join(
            _part_text(item) if isinstance(item, IndexPart) else str(item) for item in value
        ) or None
    return str(value)


def _plain(value) -> str:
    """给人看的**纯文本**（`detail` 文案用）：`None` → 「无」，绝不漏出英文 `None`。"""
    return "无" if value is None else str(value)


def _part_text(part: IndexPart) -> str:
    text = part.column or "(表达式)"
    if part.sub_part:
        text += f"({part.sub_part})"
    if part.descending:
        text += " DESC"
    return text


def _table_value(table: Table, field: str):
    return getattr(table, field)


def _column_value(column: Column, field: str):
    # `extra` 的归一**只在模型层**（`Column.extra_normalized`）：MySQL 8 的 DEFAULT_GENERATED
    # 是内部标记，5.7 的同一列没有它（见 models.py 与《实施回修·回修 4》）。
    if field == "extra":
        return column.extra_normalized
    return getattr(column, field)


def _index_value(index: Index, field: str):
    """索引的**结构化原值**（判等用；`parts` 直接给元组，展示由 `_render` 负责）。"""
    return getattr(index, field)


def _fk_value(fk: ForeignKey, field: str):
    """外键的**结构化原值**（判等用；`columns` / `ref_columns` 直接给元组）。"""
    return getattr(fk, field)


def _is_ignored(field: str, ignore: IgnoreOptions) -> bool:
    """该字段是否被当前开关忽略（不在 `_IGNORABLE` 里的字段永不可忽略）。"""
    switch = _IGNORABLE.get(field)
    return bool(switch) and bool(getattr(ignore, switch))


def _route_changes(value_of, source, target, fields, ignore: IgnoreOptions, *,
                   table: str, where: str):
    """把 ``fields`` 里的逐字段差异分流——**核心不变量的唯一执行点**。

    相等 → 丢弃；命中忽略开关 → ``ignored``（**仍然可见**）；其余 → ``changes``（会生成 SQL）。
    `value_of(obj, field)` 返回**结构化原值**（判等用），`_render` 负责展示文本。
    索引/外键的字段目前都不在 `_IGNORABLE` 里，忽略分支不会命中；保留它是为了
    "开关是字段级"这条在将来给它们新增字段时自动成立——否则会静默不遵守开关。
    """
    changes: list[FieldChange] = []
    ignored: list[IgnoredItem] = []
    for field in fields:
        left = value_of(source, field)
        right = value_of(target, field)
        if left == right:
            continue
        source_text = _render(left)
        target_text = _render(right)
        if _is_ignored(field, ignore):
            ignored.append(IgnoredItem(table=table, where=where, field=field,
                                       source=source_text, target=target_text))
            continue
        changes.append(FieldChange(field=field, source=source_text, target=target_text))
    return changes, ignored


def _diff_named(source_items, target_items, diff_cls, *, fields, value_of, ignore,
                table: str, label: str,
                ignored: list[IgnoredItem], manual: list[ManualItem],
                sink=None, removed_sink=None) -> list:
    """按 ``name`` 精确配对算一类差异；返回 ``diffs``。

    ``ignored`` / ``manual`` 由调用方（`_diff_table`）建好后**直接传进来**，本函数往里 append
    ——这样"新增一类差异时忘了把 ignored/manual 汇总上去"在结构上不可能发生（不再有人工 extend 那一步）。

    - ``diff_cls``：``ColumnDiff`` / ``IndexDiff`` / ``FkDiff``（三者同形：``name`` / ``kind`` /
      ``changes`` 三个字段，由 `test_named_diff_classes_are_isomorphic` 钉住）。
    - **先逐字段比较**（`_route_changes`）**再**调 ``sink``：这样"下沉项照样收集 `ignored`、
      照样看得到其余差异"由骨架保证，不靠调用方自觉。
    - ``sink(item, other, changes) -> list[ManualItem]``：非空即**整项下沉**（不进 ``diffs``）。
    - ``removed_sink(name) -> ManualItem``：给 None 时目标多出的项构造
      ``diff_cls(name=name, kind="removed")``（**会生成语句**，索引/外键走这条）；
      给了就收进 ``manual``（列走这条——删列不生成）。
    """
    diffs: list[ColumnDiff | IndexDiff | FkDiff] = []
    target_by_name = {item.name: item for item in target_items}
    source_names = {item.name for item in source_items}

    for item in source_items:
        other = target_by_name.get(item.name)
        if other is None:
            diffs.append(diff_cls(name=item.name, kind="added"))
            continue
        changes, item_ignored = _route_changes(value_of, item, other, fields, ignore,
                                               table=table, where=f"{label} `{item.name}`")
        # `ignored` **无条件**收集：忽略是字段级的，与整项是否下沉无关
        ignored.extend(item_ignored)
        # `sink` **即使 changes 为空也要调用**：`generation_expression` 不在 `_COLUMN_FIELDS` 里，
        # 纯生成列表达式变更靠的就是这一条（别"优化"成 `if changes: sink(...)`）。
        reasons = sink(item, other, changes) if sink is not None else None
        if reasons:
            manual.extend(reasons)
            continue
        if changes:
            diffs.append(diff_cls(name=item.name, kind="changed", changes=tuple(changes)))

    for item in target_items:
        if item.name in source_names:
            continue
        if removed_sink is not None:
            manual.append(removed_sink(item.name))
        else:
            # 没传 `removed_sink` ⇒ 目标多出的项**会生成语句**（索引 DROP INDEX / 外键 DROP FOREIGN KEY），
            # 走 diffs；列走 `removed_sink`（删列不生成）。
            diffs.append(diff_cls(name=item.name, kind="removed"))
    return diffs


def _table_option_changes(source: Table, target: Table, ignore: IgnoreOptions):
    """返回 ``(option_changes, ignored)``。"""
    return _route_changes(_table_value, source, target, _TABLE_FIELDS, ignore,
                          table=source.name, where="表选项")


def _diff_table(source: Table, target: Table, ignore: IgnoreOptions):
    """返回 ``(TableDiff, ignored, manual)``。

    永远返回 ``TableDiff``（哪怕一条可生成的差异都没有）："这张表算不算数"由
    ``TableDiff.has_generated_changes`` 单点判定，不再由本函数用 ``None`` 哨兵表达。
    """
    option_changes, ignored = _table_option_changes(source, target, ignore)
    manual: list[ManualItem] = []

    if source.partitioned != target.partitioned:
        manual.append(ManualItem(table=source.name, kind="partition",
                                 detail="分区定义不同（本工具不生成分区变更）"))

    if _column_order_differs(source, target):
        manual.append(ManualItem(table=source.name, kind="column_order",
                                 detail="列的次序与基准库不同（改列序需重建表）"))

    # `ignored` / `manual` 只在这里建一次，**直接交给**三个 `_diff_named` 往里 append：
    # "新增一类差异时忘了汇总"在结构上不可能发生（没有人工 extend 那一步）。
    column_diffs = _diff_columns(source, target, ignore, ignored, manual)
    index_diffs = _diff_indexes(source, target, ignore, ignored, manual)
    fk_diffs = _diff_fks(source, target, ignore, ignored, manual)

    # 注意：不再返回 `None` 哨兵——"该不该进 changed"由 `TableDiff.has_generated_changes`
    # 一处说了算（回修 5 的 Q2），否则"哪些类别算数"那张清单会在 Task 5/6 各人工同步一遍。
    return TableDiff(
        name=source.name,
        option_changes=tuple(option_changes),
        column_diffs=tuple(column_diffs),
        index_diffs=tuple(index_diffs),
        fk_diffs=tuple(fk_diffs),
    ), ignored, manual


def _primary_key_columns(table: Table) -> frozenset[str]:
    """表的主键列集合（`PRIMARY` 索引的列；没有主键时是空集）。"""
    for index in table.indexes:
        if index.name.upper() == "PRIMARY":
            return frozenset(part.column for part in index.parts if part.column)
    return frozenset()


def _pk_columns(source: Table, target: Table) -> frozenset[str]:
    """主键列集合取**源与目标的并集**：SQL 在目标库执行，风险来自目标库当前的主键状态，
    而语句顺序里列变更早于索引变更 ⇒ MODIFY 时目标的主键约束还在。"""
    return _primary_key_columns(source) | _primary_key_columns(target)


def _generated_kind(column: Column) -> str | None:
    """生成列的存储方式：``"VIRTUAL"`` / ``"STORED"`` / ``None``（非生成列）。

    刻意不看 `Column.is_generated`（那是布尔的"是不是生成列"）：这里要区分**哪一种**，
    因为 VIRTUAL ↔ STORED 在 MySQL 里不能靠 ALTER 改，只能 DROP + ADD。
    """
    extra = (column.extra or "").upper()
    if "VIRTUAL GENERATED" in extra:
        return "VIRTUAL"
    if "STORED GENERATED" in extra:
        return "STORED"
    return None


def _sink_column(table: str, column: Column, other: Column, pk_columns: frozenset[str],
                 changes: list[FieldChange]) -> list[ManualItem]:
    """该列是否必须**整列下沉**（不生成任何语句）；返回**全部**原因（可能不止一条）。

    两条规则（spec §6.2 例外）：
    1. **生成列的定义或存储方式变化**：`generation_expression` 变了，或 VIRTUAL ↔ STORED /
       生成 ↔ 非生成——MySQL 不支持这两种 ALTER，只能 DROP + ADD；
    2. **主键列的类型变更**：源或目标**任一侧**把它当主键都算（并集，见 I2）。

    **多条原因全部返回**：first-match-wins 会吞掉第二个原因，DBA 就看不到"它还是主键"
    （那意味着要先 DROP PK 再 ADD）。顺序固定为"生成列 → 主键类型"，便于用例断言。

    ⚠️ `generation_expression` 是**原值比较、无归一**（不同于 `extra_normalized`）：
    MySQL 版本间对同一表达式加括号/反引号的差异会造成**保守的**假 sink——方向安全，
    但别把它当精确判定。

    下沉原因之外，**"该列其余差异也都不生成"那段 detail 也由本函数拼**（N2：`changes` 形参
    的真实用途）——留在调用方会变成"传了参数却不用"，误导读者。
    """
    reasons: list[ManualItem] = []
    if (_generated_kind(column) != _generated_kind(other)
            or column.generation_expression != other.generation_expression):
        reasons.append(ManualItem(
            table=table, kind="generated_column",
            detail=(f"列 `{column.name}` 的生成列定义不同："
                    f"{_plain(column.generation_expression)}"
                    f"（{_plain(_generated_kind(column))}） → "
                    f"{_plain(other.generation_expression)}"
                    f"（{_plain(_generated_kind(other))}）"),
        ))
    if column.column_type != other.column_type and column.name in pk_columns:
        reasons.append(ManualItem(
            table=table, kind="pk_type",
            detail=(f"主键列 `{column.name}` 的类型不同："
                    f"{column.column_type} → {other.column_type}"),
        ))
    if reasons and changes:
        # 整列下沉 = 该列**一条语句都不生成**：把全部差异列出来，否则 DBA 会以为只差类型。
        # 值走 `_plain`（`None` → 「无」），**绝不漏出英文 `None`**。
        listed = "；".join(f"{c.field} {_plain(c.source)} → {_plain(c.target)}" for c in changes)
        # **只附在 `reasons[0]` 上**：同一条清单在两条原因上重复一遍没有任何信息量，
        # 而两条原因本来就并排出现在同一个 manual 里，DBA 一眼都看得到。
        reasons[0] = replace(reasons[0], detail=f"{reasons[0].detail}（该列其余差异也都不生成：{listed}）")
    return reasons


def _diff_columns(source: Table, target: Table, ignore: IgnoreOptions,
                  ignored: list[IgnoredItem], manual: list[ManualItem]) -> list:
    """列：新增进 ``changed``；目标多出的列进 ``manual``（删列不生成）；两类下沉走 ``sink``。

    两条**整列下沉**（spec §6.2 例外）：主键列的类型变更、生成列定义/存储方式变更——两者都
    **不进 changed**。大前提是"`changed` 里每一条都会生成 SQL"，所以一旦某类差异不生成，
    就必须整列搬走，不能让它留在 changed 里。判定集中在 `_sink_column`。
    """
    pk = _pk_columns(source, target)
    return _diff_named(
        source.columns, target.columns, ColumnDiff,
        fields=_COLUMN_FIELDS, value_of=_column_value, ignore=ignore,
        table=source.name, label="列", ignored=ignored, manual=manual,
        sink=lambda column, other, changes: _sink_column(source.name, column, other, pk, changes),
        removed_sink=lambda name: ManualItem(
            table=source.name, kind="column_only_in_target",
            detail=f"列 `{name}` 只存在于待改库（删列不可逆，本工具不生成）"),
    )


def _diff_indexes(source: Table, target: Table, ignore: IgnoreOptions,
                  ignored: list[IgnoredItem], manual: list[ManualItem]) -> list:
    """索引：三种 kind 都会生成 SQL，所以**不传** `removed_sink`。"""
    return _diff_named(
        source.indexes, target.indexes, IndexDiff,
        fields=_INDEX_FIELDS, value_of=_index_value, ignore=ignore,
        table=source.name, label="索引", ignored=ignored, manual=manual,
    )


def _diff_fks(source: Table, target: Table, ignore: IgnoreOptions,
              ignored: list[IgnoredItem], manual: list[ManualItem]) -> list:
    """外键：同 `_diff_indexes`。"""
    return _diff_named(
        source.fks, target.fks, FkDiff,
        fields=_FK_FIELDS, value_of=_fk_value, ignore=ignore,
        table=source.name, label="外键", ignored=ignored, manual=manual,
    )


def _column_order_differs(source: Table, target: Table) -> bool:
    """列的**集合**相同、**次序**不同。

    集合不同时不报（那由 added/removed 分支负责）：给新增列带 ``AFTER`` 已经能对齐位置，
    再报一条"次序不同"只会变成噪音。
    """
    left = [item.name for item in source.columns]
    right = [item.name for item in target.columns]
    return sorted(left) == sorted(right) and left != right


def diff_snapshots(
    source: Snapshot, target: Snapshot, *, ignore: IgnoreOptions | None = None
) -> SchemaDiff:
    """算两个快照的结构差异。方向：**以「源」为基准去改「目标」**（spec §5.3）。"""
    options = ignore or IgnoreOptions()
    source_names = [item.name for item in source.tables]
    target_names = [item.name for item in target.tables]
    source_set = set(source_names)
    target_set = set(target_names)

    only_in_source = tuple(name for name in source_names if name not in target_set)
    only_in_target = tuple(name for name in target_names if name not in source_set)

    changed: list[TableDiff] = []
    manual: list[ManualItem] = []
    ignored: list[IgnoredItem] = []
    for table in source.tables:
        other = target.table(table.name)
        if other is None:
            continue
        table_diff, table_ignored, table_manual = _diff_table(table, other, options)
        ignored.extend(table_ignored)
        manual.extend(table_manual)
        if table_diff.has_generated_changes:
            changed.append(table_diff)

    for name in only_in_target:
        manual.append(ManualItem(table=name, kind="table_only_in_target",
                                 detail="该表只存在于待改库（删表不可逆，本工具不生成）"))

    if (source.default_collation != target.default_collation
            or source.default_charset != target.default_charset):
        manual.append(ManualItem(
            table="", kind="database_default",
            detail=(f"库默认字符集/排序规则不同：{_plain(source.default_charset)}/"
                    f"{_plain(source.default_collation)} → "
                    f"{_plain(target.default_charset)}/{_plain(target.default_collation)}"),
        ))

    counts = {
        "tables_scanned": len(source.tables),
        "tables_changed": len(changed),
        "tables_created": len(only_in_source),
        "tables_only_in_target": len(only_in_target),
        "manual": len(manual),
        "ignored": len(ignored),
    }
    # 两边的降级说明都要带上、同名只留一条（顺序稳定：先源后目标）
    notes = tuple(dict.fromkeys((*source.notes, *target.notes)))
    return SchemaDiff(
        source_db=source.database,
        target_db=target.database,
        only_in_source=only_in_source,
        only_in_target=only_in_target,
        changed=tuple(changed),
        manual=tuple(manual),
        ignored=tuple(ignored),
        notes=notes,
        counts=counts,
    )
