# iims_server/db_tools/sqlgen.py
"""把 ``SchemaDiff`` + 源快照渲染成交给 DBA 的 SQL 脚本（**纯函数**）。

为什么渲染要**同时**吃 `diff` 与**源快照**：`diff` 只说"哪些东西不一样"，
而 `ADD MODIFY COLUMN` 要写的是**源库那份完整定义**——完整定义不在 `FieldChange` 里
（它只装变化的字段）。所以 `diff` 定"改哪些"，源快照定"改成什么样"。

三条刻意不生成（spec §6.4，本模块是最后一道闸）：
- 不生成 `CONVERT TO CHARACTER SET`（会重写整表数据）；
- 不生成 `SET FOREIGN_KEY_CHECKS=0`（会让本该失败的变更静默成功）；
- 不生成 `DROP TABLE` / `DROP COLUMN` / `TRUNCATE` / `DELETE` / `UPDATE`。
`DROP INDEX` 与 `DROP FOREIGN KEY` **要生成**——它们可逆、无数据损失。

**语句顺序（对 spec §6.5 的有意修订）**：同一张表内是
「表选项 → 列 → **外键 DROP** → 索引 DROP → 索引 ADD → **外键 ADD** → AUTO_INCREMENT」。
计划原文（§6.5）把索引放在外键之前，但 MySQL **拒绝 `DROP INDEX` 掉一个仍被外键需要的索引**
（ERROR 1553 `Cannot drop index …: needed in a foreign key constraint`）；而 MySQL 的 DDL **不是
事务性的**、头部又刻意不生成 `SET FOREIGN_KEY_CHECKS=0` ⇒ 顺序一旦反了，DBA 手上就是一份
**执行到一半**的脚本，且没有逃生口。先把外键拆掉再动索引，同一个坑就不存在；外键 ADD 仍然排在
索引 ADD 之后（索引先建好，外键才有索引可用）。此处已在《实施回修》里向协调人报备。

只依赖 `diff` / `models` 与标准库：不碰网络、不碰文件、不碰 SQLite。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

from .diff import IgnoreOptions, SchemaDiff, TableDiff
from .models import Column, ForeignKey, Index, IndexPart, Snapshot, Table

__all__ = ["ScriptMeta", "column_definition", "render_sql"]

#: manual 条目 kind → 中文（页面与脚本尾部共用；**唯一**一份，避免两处漂移）。
MANUAL_LABELS = {
    "table_only_in_target": "待改库独有的表",
    "column_only_in_target": "待改库多出的列",
    "column_order": "列次序不同",
    "partition": "分区定义不同",
    "generated_column": "生成列定义不同",
    "pk_type": "主键列类型不同",
    "database_default": "库默认字符集/排序规则不同",
}

#: 忽略开关 → 头部文案（顺序固定）。
_IGNORE_LABELS = (
    ("comments", "表与列注释"),
    ("auto_increment", "AUTO_INCREMENT 起点"),
    ("charset", "字符集与排序规则"),
)

#: 数值列类型（`COLUMN_TYPE` 去掉长度/`unsigned`/枚举值后的**基名**）。
_NUMERIC_TYPES = frozenset((
    "tinyint", "smallint", "mediumint", "int", "integer", "bigint",
    "decimal", "numeric", "float", "double", "real", "bit", "year",
))

#: 时间列类型：**只有**这两种能拿 `CURRENT_*` 当默认值。
_TEMPORAL_TYPES = frozenset(("timestamp", "datetime"))

#: 字符串（含 `date`）列类型：默认值**一律加引号**——哪怕是 `'NULL'` / `'007'` 这种
#: 看着像关键字或数字的值。少了这一条，`varchar` 的 `'007'` 会被写成裸 `007`（MySQL 存成 `'7'`）。
_STRING_TYPES = frozenset((
    "char", "varchar", "tinytext", "text", "mediumtext", "longtext",
    "enum", "set", "date",
))

#: 裸数值字面量（只有数值列才享受"不加引号"）。
_NUMERIC_LITERAL = re.compile(r"^-?\d+(?:\.\d+)?$")

#: 时间列的裸默认值（函数调用，不能加引号）。
_TEMPORAL_LITERAL = re.compile(
    r"^(?:CURRENT_TIMESTAMP(?:\(\d*\))?|CURRENT_DATE|CURRENT_TIME)$", re.IGNORECASE
)

#: `ignored` 清单里的字段名 → 中文（未知字段原样输出，绝不漏项）。
_FIELD_LABELS = {
    "comment": "注释",
    "auto_increment": "AUTO_INCREMENT 起点",
    "collation": "排序规则",
    "charset": "字符集",
    "engine": "引擎",
    "column_type": "类型",
    "nullable": "是否可空",
    "default": "默认值",
    "extra": "EXTRA",
    "parts": "索引列",
    "unique": "唯一",
    "index_type": "索引类型",
    "columns": "列",
    "ref_table": "引用表",
    "ref_columns": "引用列",
    "on_delete": "ON DELETE",
    "on_update": "ON UPDATE",
}


@dataclass(frozen=True)
class ScriptMeta:
    """脚本头部需要的元信息（都由路由层从请求上下文里算好，本模块不查任何东西）。"""

    project_name: str
    source_label: str          # 例如「生产库 / dfrhn_pos_test」
    target_label: str
    generated_at: datetime
    ignore: IgnoreOptions


# ---------- 小件 ----------


def _quote(text: str) -> str:
    """SQL 字符串字面量：反斜杠与单引号都要转义（MySQL 默认配置下两者都生效）。"""
    return "'" + str(text).replace("\\", "\\\\").replace("'", "''") + "'"


def _base_type(column_type: str) -> str:
    """`COLUMN_TYPE` 的基名：`bigint unsigned` → `bigint`、`varchar(20)` → `varchar`、
    `enum('a','b')` → `enum`。只取开头那段字母，小写。"""
    match = re.match(r"[a-z]+", column_type.strip().lower())
    return match.group(0) if match else ""


def _default_sql(column: Column) -> str:
    """把 `information_schema.COLUMNS.COLUMN_DEFAULT` 渲染成 `DEFAULT` 后面的那段 SQL。

    **必须按类型判定，不能只看文本**（回修 14 的 Fix B）：`COLUMN_DEFAULT` 里没有任何
    类型信息以外的线索，光看文本会把三类默认值渲染错：

    - `varchar` 的 `'007'` 写成裸 `007` ⇒ MySQL 存成 `'7'`（数值化，静默改值）；
    - MySQL 8 的表达式默认值 `(uuid())`（`EXTRA` 带 `DEFAULT_GENERATED`）被加引号
      ⇒ 变成常量字符串，**函数不再求值**；
    - 字面量 `'NULL'` 写成裸 `NULL` ⇒ 默认值整个丢失。

    决策顺序（前一条命中就不看后面的）：
    1. `EXTRA` **原文**含 `DEFAULT_GENERATED` ⇒ 表达式默认值，去掉首尾空白后**原样裸输出**
       （用 `extra` 而非 `extra_normalized`：归一后的那个已经把标记擦掉了）；
    2. `char`/`varchar`/`text`/`enum`/`set`/`date` 等字符串列 ⇒ **一律加引号**；
    3. 裸 `NULL` ⇒ 输出 `NULL`；
    4. 数值列 + 裸数值字面量 ⇒ 裸输出；
    5. `timestamp`/`datetime` + `CURRENT_TIMESTAMP[(n)]` / `CURRENT_DATE` / `CURRENT_TIME` ⇒ 裸输出；
    6. 其余 ⇒ 加引号（引号里是**未 strip** 的原值，前导/尾随空格是默认值的一部分）。

    残留歧义（information_schema 无法消解）：字符串列上的 `'NULL'` 与 SQL `NULL` 在
    `COLUMN_DEFAULT` 里都是 `NULL`。本函数对字符串列按"字面量 `'NULL'`"处理（加引号，保住
    默认值存在这件事）；真值是 SQL `NULL` 时 `column.default` 为 `None`，`column_definition`
    根本不会走到这里。两者不可同时被表达正确，这里选了**不静默丢默认值**的一侧。
    """
    value = column.default if column.default is not None else ""
    # 1. MySQL 8 的表达式默认值：COLUMN_DEFAULT 存的是表达式原文（可能带外层括号）。
    if "DEFAULT_GENERATED" in (column.extra or "").upper():
        return value.strip()
    base = _base_type(column.column_type)
    # 2. 字符串列永远加引号：`'007'` / `'NULL'` / 空串 / 带空格的值都要原样保留。
    if base in _STRING_TYPES:
        return _quote(value)
    text = value.strip()
    # 3. 裸 NULL（数值/时间等非字符串列）。
    if text.upper() == "NULL":
        return "NULL"
    # 4. 数值列 + 裸数值。
    if base in _NUMERIC_TYPES and _NUMERIC_LITERAL.match(text):
        return text
    # 5. 时间列的 CURRENT_* 函数。
    if base in _TEMPORAL_TYPES and _TEMPORAL_LITERAL.match(text):
        return text
    # 6. 其余一律加引号（原值、不 strip）。
    return _quote(value)


def _text(value: str | None) -> str:
    """给人看的纯文本：`None` → 「无」，绝不漏出英文 `None`。"""
    return "无" if value is None else str(value)


def _extra_sql(extra: str) -> str:
    """只做空白归一与大小写；`DEFAULT_GENERATED` 的剥离**不在这里**（见 `Column.extra_normalized`）。"""
    return " ".join(extra.split())


def _charset_of(collation: str) -> str:
    """`utf8mb4_general_ci` → `utf8mb4`（排序规则名的第一段就是字符集）。"""
    return collation.split("_", 1)[0]


def _generation_sql(column: Column) -> str | None:
    """生成列必须带的 `GENERATED ALWAYS AS (…) VIRTUAL|STORED` 子句；非生成列（或表达式读不到）→ None。

    为什么非带不可：`diff.py` 只在**表达式**或 **VIRTUAL/STORED** 变了时才把整列下沉，
    所以"生成列只改了注释/类型"会走普通 `kind="changed"` 路径；此时 `MODIFY COLUMN` 若不重申
    `AS` 子句，MySQL 直接**拒绝**该语句（生成列必须带生成表达式）。
    存储方式从 `extra` **原文**取（`extra_normalized` 也一样，但这里刻意与 `diff._generated_kind`
    同源，别拿 `is_generated` 那个布尔凑）。
    """
    if not (column.is_generated and column.generation_expression):
        return None
    kind = "STORED" if "STORED GENERATED" in (column.extra or "").upper() else "VIRTUAL"
    return f"GENERATED ALWAYS AS ({column.generation_expression}) {kind}"


def column_definition(column: Column) -> str:
    """一个列的**完整定义**（不含列名），用于 `ADD COLUMN` / `MODIFY COLUMN`。

    MySQL 的语法顺序：`类型 [字符集/排序规则] [GENERATED ALWAYS AS (…) VIRTUAL|STORED]`
    `[NULL|NOT NULL] [DEFAULT …] [EXTRA] COMMENT …`——`AS` 子句紧跟数据类型，且生成列
    **没有** DEFAULT、`EXTRA` 里的 `VIRTUAL/STORED GENERATED` 已由 `AS` 子句表达（不再重复拼）。
    """
    parts = [column.column_type]
    if column.charset and column.collation:
        parts.append(f"CHARACTER SET {column.charset} COLLATE {column.collation}")
    generation = _generation_sql(column)
    if generation is not None:
        parts.append(generation)
        parts.append("NULL" if column.nullable else "NOT NULL")
    else:
        parts.append("NULL" if column.nullable else "NOT NULL")
        if column.default is not None:
            parts.append(f"DEFAULT {_default_sql(column)}")
        extra = _extra_sql(column.extra_normalized)
        if extra:
            parts.append(extra.upper())
    parts.append(f"COMMENT {_quote(column.comment)}")
    return " ".join(parts)


def _header(diff: SchemaDiff, meta: ScriptMeta, source: Snapshot) -> list[str]:
    """头部元信息 + **降级说明**（`Snapshot.notes`）。

    `snapshot.py` 降级时（读不到生成列表达式 / 函数索引等）把原因写进 `Snapshot.notes`；
    这些说明**必须上脚本**：拿不到的维度不写出来，DBA 会把"没看到"当成"没差异"——
    正是本模块"缺项不静默省略"要挡的那件事。
    """
    ignored = [label for field, label in _IGNORE_LABELS if getattr(meta.ignore, field)]
    # `diff.notes` 已经把源+目标的 notes 合并去重；这里再并入 `source.notes` 只是为了
    # 手工构造的 diff（notes 为空）也不丢说明。
    notes = tuple(dict.fromkeys((*diff.notes, *source.notes)))
    lines = [
        "-- IIMS 数据库结构变更脚本 —— 本脚本由 IIMS 生成，但**不由 IIMS 执行**",
        f"-- 项目：{meta.project_name}",
        f"-- 基准库（源）：{meta.source_label}",
        f"-- 待改库（目标）：{meta.target_label}",
        f"-- 生成时间：{meta.generated_at:%Y-%m-%d %H:%M:%S%z}",
        "-- 方向：把「待改库」改成「基准库」的样子",
        f"-- 忽略项：{'、'.join(ignored) if ignored else '无'}",
        f"-- 待人工处理：{len(diff.manual)} 项（见文件末尾清单）",
        "-- 本脚本不含 DROP TABLE / DROP COLUMN / TRUNCATE /"
        " SET FOREIGN_KEY_CHECKS=0 / CONVERT TO CHARACTER SET",
    ]
    lines += [f"-- ⚠️ {note}" for note in notes]
    lines.append("")
    return lines


def _table_option_statements(diff: TableDiff, source: Table) -> list[str]:
    """表选项语句（engine / 默认字符集排序规则 / 注释）。AUTO_INCREMENT 起点**排在最后**。"""
    fields = {change.field for change in diff.option_changes}
    statements: list[str] = []
    if "engine" in fields and source.engine:
        statements.append(f"ALTER TABLE `{source.name}` ENGINE={source.engine};")
    if "collation" in fields and source.collation:
        statements.append(
            f"ALTER TABLE `{source.name}` DEFAULT CHARACTER SET "
            f"{_charset_of(source.collation)} COLLATE {source.collation};"
        )
    if "comment" in fields:
        statements.append(f"ALTER TABLE `{source.name}` COMMENT={_quote(source.comment)};")
    return statements


def _auto_increment_statement(diff: TableDiff, source: Table) -> list[str]:
    fields = {change.field for change in diff.option_changes}
    if "auto_increment" in fields and source.auto_increment is not None:
        return [f"ALTER TABLE `{source.name}` AUTO_INCREMENT={source.auto_increment};"]
    return []


def _column_statements(diff: TableDiff, source: Table) -> list[str]:
    """列语句：新增带 FIRST/AFTER 对齐位置，变更合并成**一条** MODIFY（含完整定义）。

    **字符集/排序规则变更的 MODIFY 会重写该列数据**（不可转换的字符可能丢失），在它前面留一条
    告警：头部那句"不含 CONVERT TO CHARACTER SET"说的是**表级**整表转换，逐列的 MODIFY 不在
    那句话的覆盖范围内，不点明就是一次"没打招呼的数据重写"。
    """
    columns = {column.name: column for column in source.columns}
    order = [column.name for column in source.columns]
    statements: list[str] = []
    for column_diff in diff.column_diffs:
        column = columns[column_diff.name]
        if column_diff.kind == "added":
            position_index = order.index(column.name)
            position = ("FIRST" if position_index == 0
                        else f"AFTER `{order[position_index - 1]}`")
            statements.append(
                f"ALTER TABLE `{source.name}` ADD COLUMN `{column.name}` "
                f"{column_definition(column)} {position};"
            )
        else:
            fields = {change.field for change in column_diff.changes}
            if fields & {"charset", "collation"}:
                statements.append(
                    f"-- ⚠️ 列 `{column.name}` 的字符集/排序规则变更会重写该列数据"
                    "（不可转换的字符可能丢失），执行前请先备份该表"
                )
            statements.append(
                f"ALTER TABLE `{source.name}` MODIFY COLUMN `{column.name}` "
                f"{column_definition(column)};"
            )
    return statements


def _index_keyword(index: Index) -> str:
    kind = index.index_type.upper()
    if index.name.upper() == "PRIMARY":
        return "PRIMARY KEY"
    if kind == "FULLTEXT":
        return "FULLTEXT KEY"
    if kind == "SPATIAL":
        return "SPATIAL KEY"
    return "UNIQUE KEY" if index.unique else "KEY"


def _part_sql(part: IndexPart) -> str:
    text = f"`{part.column}`" if part.column else "(表达式)"
    if part.sub_part:
        text += f"({part.sub_part})"
    if part.descending:
        text += " DESC"
    return text


def _add_index_sql(table: str, index: Index) -> str:
    keyword = _index_keyword(index)
    columns = ", ".join(_part_sql(part) for part in index.parts)
    if keyword == "PRIMARY KEY":
        return f"ALTER TABLE `{table}` ADD PRIMARY KEY ({columns});"
    return f"ALTER TABLE `{table}` ADD {keyword} `{index.name}` ({columns});"


def _drop_index_sql(table: str, name: str) -> str:
    if name.upper() == "PRIMARY":
        return f"ALTER TABLE `{table}` DROP PRIMARY KEY;"
    return f"ALTER TABLE `{table}` DROP INDEX `{name}`;"


def _index_statements(diff: TableDiff, source: Table) -> tuple[list[str], list[str]]:
    """索引语句，返回 ``(drops, adds)``——**分开返回**是因为调用方要把它们夹在外键之间
    （外键 DROP → 索引 DROP → 索引 ADD → 外键 ADD，理由见模块 docstring 的 1553）。

    同一索引"列变了"时两条都要（DROP 在前）。
    ``kind`` 是裸字符串（`diff` 里没有枚举），未知取值**必须响亮失败**：静默什么都不做正是
    "页面列了、脚本没有"那条不变量被击穿的路径（执行期要求第 2 条）。
    """
    indexes = {index.name: index for index in source.indexes}
    drops: list[str] = []
    adds: list[str] = []
    for item in diff.index_diffs:
        if item.kind in ("removed", "changed"):
            drops.append(_drop_index_sql(source.name, item.name))
        if item.kind in ("added", "changed"):
            adds.append(_add_index_sql(source.name, indexes[item.name]))
        if item.kind not in ("added", "removed", "changed"):
            raise ValueError(f"未知的差异类别：{item.kind}")
    return drops, adds


def _fk_sql(table: str, fk: ForeignKey) -> str:
    columns = ", ".join(f"`{name}`" for name in fk.columns)
    refs = ", ".join(f"`{name}`" for name in fk.ref_columns)
    return (f"ALTER TABLE `{table}` ADD CONSTRAINT `{fk.name}` FOREIGN KEY ({columns}) "
            f"REFERENCES `{fk.ref_table}` ({refs}) "
            f"ON DELETE {fk.on_delete} ON UPDATE {fk.on_update};")


def _fk_statements(diff: TableDiff, source: Table) -> tuple[list[str], list[str]]:
    """外键语句，返回 ``(drops, adds)``——调用方把 drops 提到**索引 DROP 之前**、
    adds 放到**索引 ADD 之后**（理由见模块 docstring 的 1553）。

    同一个表内 DROP 全在 ADD 之前（否则改动作时会撞已存在的约束名）。
    未知 `kind` 的处置同 `_index_statements`（执行期要求第 2 条）。
    """
    fks = {fk.name: fk for fk in source.fks}
    drops: list[str] = []
    adds: list[str] = []
    for item in diff.fk_diffs:
        if item.kind in ("removed", "changed"):
            drops.append(f"ALTER TABLE `{source.name}` DROP FOREIGN KEY `{item.name}`;")
        if item.kind in ("added", "changed"):
            adds.append(_fk_sql(source.name, fks[item.name]))
        if item.kind not in ("added", "removed", "changed"):
            raise ValueError(f"未知的差异类别：{item.kind}")
    return drops, adds


def create_table_order(names: list[str], source: Snapshot) -> tuple[list[str], bool]:
    """按**引用拓扑序**排要新建的表：被引用的先建。返回 ``(顺序, 是否成环)``。

    有环（互为外键）时无法排序 ⇒ 退化为名字典序，并让调用方写一条提示——**不假装**
    排对了（spec §6.5）。
    """
    pending = sorted(names)
    ordered: list[str] = []
    remaining = set(pending)
    while pending:
        placed = False
        for name in list(pending):
            table = source.table(name)
            refs = {fk.ref_table for fk in table.fks} if table else set()
            if not (refs & (remaining - {name})):
                ordered.append(name)
                remaining.discard(name)
                pending.remove(name)
                placed = True
                break
        if not placed:
            ordered.extend(sorted(pending))
            return ordered, True
    return ordered, False


def _table_block(diff: TableDiff, source: Table) -> list[str]:
    """一张表的完整语句块；顺序固定：

    表选项 → 列 → **外键 DROP** → 索引 DROP → 索引 ADD → **外键 ADD** → AUTO_INCREMENT 起点。

    外键 DROP 必须在索引 DROP **之前**：MySQL 拒绝 `DROP INDEX` 掉一个仍被外键需要的索引
    （ERROR 1553），而 DDL 非事务、头部又不生成 `SET FOREIGN_KEY_CHECKS=0` ⇒ 顺序反了就是
    一份执行到一半、且没有逃生口的脚本（对 spec §6.5 的有意修订，见模块 docstring）。
    外键 ADD 放最后：索引先建好，外键才有索引可用。

    表进了 `changed` 却一条语句都没生成，是"凡在 `changed` 里就一定生成了 SQL"被击穿的
    信号 ⇒ 留一条响亮注释（**降级不静默**），绝不返回空块（执行期要求第 1 条）。
    """
    fk_drops, fk_adds = _fk_statements(diff, source)
    index_drops, index_adds = _index_statements(diff, source)
    statements = _table_option_statements(diff, source)
    statements += _column_statements(diff, source)
    statements += fk_drops
    statements += index_drops
    statements += index_adds
    statements += fk_adds
    statements += _auto_increment_statement(diff, source)
    if not statements:
        return [f"-- 修改表：`{diff.name}`",
                f"-- ⚠️ 表 `{diff.name}` 的差异未能生成任何语句（请人工核对该表）",
                ""]
    return [f"-- 修改表：`{diff.name}`", *statements, ""]


def _manual_trailer(diff: SchemaDiff) -> list[str]:
    if not diff.manual:
        return []
    lines = ["-- ===========================================================",
             f"-- 需人工处理（{len(diff.manual)} 项，本工具不生成对应语句）",
             "-- ==========================================================="]
    for item in diff.manual:
        label = MANUAL_LABELS.get(item.kind, item.kind)
        where = item.table or "（库级）"
        lines.append(f"-- [{label}] {where}：{item.detail}")
    return lines


def _ignored_trailer(diff: SchemaDiff) -> list[str]:
    """被忽略开关略过的差异：**没生成语句，但一样要让 DBA 看得见**（spec §5.4 第 2 条）。

    `diff.ignored`（`IgnoredItem`）此前从不进脚本——开关一勾，这些差异就在脚本里彻底消失，
    与"缺项不静默省略"冲突。字段名走 `_FIELD_LABELS` 译成中文（未知字段原样输出，不漏项）。
    """
    if not diff.ignored:
        return []
    lines = ["-- ===========================================================",
             f"-- 按忽略开关略过（{len(diff.ignored)} 项，未生成语句；需要生成请关闭对应开关）",
             "-- ==========================================================="]
    for item in diff.ignored:
        table = f"表 `{item.table}`" if item.table else "（库级）"
        where = item.where or "—"
        label = _FIELD_LABELS.get(item.field, item.field)
        lines.append(f"-- [{table}] {where}：{label} {_text(item.source)} → {_text(item.target)}")
    return lines


def render_sql(
    diff: SchemaDiff,
    source: Snapshot,
    *,
    meta: ScriptMeta,
    create_sql: Mapping[str, str] | None = None,
) -> str:
    """渲染脚本。``create_sql`` = {表名: ``SHOW CREATE TABLE`` 原文}，只对 `only_in_source` 里的表。

    缺项**不静默省略**：留一条"未能取到建表语句"的注释（spec §10）。
    """
    ddl_by_table = dict(create_sql or {})
    lines = _header(diff, meta, source)

    order, has_cycle = create_table_order(list(diff.only_in_source), source)
    for name in order:
        lines.append(f"-- 新建表：`{name}`")
        ddl = ddl_by_table.get(name)
        if ddl:
            # 归一到**一条**以 `;` 结尾的语句：`SHOW CREATE TABLE` 原文通常不带 `;`，但接口
            # 不保证；先 rstrip 再 rstrip(';') 会漏掉"分号前还有换行"（`)\n;`）的情形 ⇒ 循环剥。
            text = ddl.rstrip()
            while text.endswith(";"):
                text = text[:-1].rstrip()
            lines.append(text + ";")
        else:
            lines.append(f"-- ⚠️ 未能从源库取到 `{name}` 的建表语句，请 DBA 手工导出该表结构")
        lines.append("")
    if order:
        lines.append("")
    if has_cycle:
        lines.append("-- 注意：新建表之间存在互相引用（外键成环），上面的顺序是字典序，"
                     "请按实际依赖调整")
        lines.append("")

    for table_diff in diff.changed:
        table = source.table(table_diff.name)
        if table is None:
            # 差异里说这张表变了、源快照里却没有 = 两个输入自相矛盾。静默 `continue` 会让
            # "页面列了、脚本没有"无声发生 ⇒ 先留一条注释再继续（执行期要求第 3 条）。
            lines.append(f"-- ⚠️ 表 `{table_diff.name}` 在源快照里找不到，"
                         "无法生成语句（源快照与差异不一致，请人工核对）")
            lines.append("")
            continue
        lines += _table_block(table_diff, table)

    lines += _manual_trailer(diff)
    ignored_lines = _ignored_trailer(diff)
    if ignored_lines:
        if lines and lines[-1] != "":
            lines.append("")
        lines += ignored_lines
    return "\n".join(lines).rstrip() + "\n"
