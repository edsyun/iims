# iims_server/db_tools/diff.py
"""结构差异的**纯函数**实现：吃两个 `Snapshot`，吐 `SchemaDiff`。

**核心不变量**（spec §6.2）：``SchemaDiff.changed`` / ``only_in_source`` /
``only_in_target`` 里的每一条都会生成 SQL；凡是不生成的差异一律在 ``manual`` 里。
"某类差异一律不生成"的判定**只在本模块发生**，``sqlgen`` 只消费结果——所以不存在
"生成器绕过清单"的可能。

只依赖 ``models`` 与标准库：不碰网络、不碰文件、不碰 SQLite。
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import ForeignKey, Index, IndexPart, Snapshot, Table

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


# ---------- 值 → 可显示文本 ----------


def _text(value) -> str | None:
    """把快照里的值转成可显示文本；``None`` 保持 ``None``（页面渲染成「无」）。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value)


def _part_text(part: IndexPart) -> str:
    text = part.column or "(表达式)"
    if part.sub_part:
        text += f"({part.sub_part})"
    if part.descending:
        text += " DESC"
    return text


def _table_text(table: Table, field: str) -> str | None:
    return _text(getattr(table, field))


def _is_ignored(field: str, ignore: IgnoreOptions) -> bool:
    """该字段是否被当前开关忽略（不在 `_IGNORABLE` 里的字段永不可忽略）。"""
    switch = _IGNORABLE.get(field)
    return bool(switch) and bool(getattr(ignore, switch))


def _table_option_changes(source: Table, target: Table, ignore: IgnoreOptions):
    """返回 ``(option_changes, ignored)``：逐字段比较，被开关命中的进 ignored。"""
    changes: list[FieldChange] = []
    ignored: list[IgnoredItem] = []
    for field in _TABLE_FIELDS:
        left = _table_text(source, field)
        right = _table_text(target, field)
        if left == right:
            continue
        if _is_ignored(field, ignore):
            ignored.append(IgnoredItem(table=source.name, where="表选项", field=field,
                                       source=left, target=right))
            continue
        changes.append(FieldChange(field=field, source=left, target=right))
    return changes, ignored


def _diff_table(source: Table, target: Table, ignore: IgnoreOptions):
    """返回 ``(TableDiff | None, ignored, manual)``。

    ``TableDiff`` 为 ``None`` = 这张表除了 manual/ignored 之外没有需要生成 SQL 的差异
    （调用方据此决定要不要放进 ``changed``）。
    """
    option_changes, ignored = _table_option_changes(source, target, ignore)
    manual: list[ManualItem] = []

    if source.partitioned != target.partitioned:
        manual.append(ManualItem(table=source.name, kind="partition",
                                 detail="分区定义不同（本工具不生成分区变更）"))

    if _column_order_differs(source, target):
        manual.append(ManualItem(table=source.name, kind="column_order",
                                 detail="列的次序与基准库不同（改列序需重建表）"))

    if not option_changes:
        return None, ignored, manual
    return TableDiff(name=source.name, option_changes=tuple(option_changes)), ignored, manual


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
        if table_diff is not None:
            changed.append(table_diff)

    for name in only_in_target:
        manual.append(ManualItem(table=name, kind="table_only_in_target",
                                 detail="该表只存在于待改库（删表不可逆，本工具不生成）"))

    if (source.default_collation != target.default_collation
            or source.default_charset != target.default_charset):
        manual.append(ManualItem(
            table="", kind="database_default",
            detail=(f"库默认字符集/排序规则不同：{_text(source.default_charset)}/"
                    f"{_text(source.default_collation)} → "
                    f"{_text(target.default_charset)}/{_text(target.default_collation)}"),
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
