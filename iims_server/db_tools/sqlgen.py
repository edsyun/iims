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

#: 不加引号的默认值：函数调用与数值字面量。
_BARE_DEFAULT = re.compile(
    r"^(?:NULL|CURRENT_TIMESTAMP(?:\(\d*\))?|CURRENT_DATE|CURRENT_TIME"
    r"|CURRENT_TIMESTAMP\(\d*\)|-?\d+(?:\.\d+)?)$",
    re.IGNORECASE,
)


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


def _default_sql(value: str) -> str:
    text = value.strip()
    return text if _BARE_DEFAULT.match(text) else _quote(value)


def _extra_sql(extra: str) -> str:
    """只做空白归一与大小写；`DEFAULT_GENERATED` 的剥离**不在这里**（见 `Column.extra_normalized`）。"""
    return " ".join(extra.split())


def _charset_of(collation: str) -> str:
    """`utf8mb4_general_ci` → `utf8mb4`（排序规则名的第一段就是字符集）。"""
    return collation.split("_", 1)[0]


def column_definition(column: Column) -> str:
    """一个列的**完整定义**（不含列名），用于 `ADD COLUMN` / `MODIFY COLUMN`。"""
    parts = [column.column_type]
    if column.charset and column.collation:
        parts.append(f"CHARACTER SET {column.charset} COLLATE {column.collation}")
    parts.append("NULL" if column.nullable else "NOT NULL")
    if column.default is not None:
        parts.append(f"DEFAULT {_default_sql(column.default)}")
    extra = _extra_sql(column.extra_normalized)
    if extra:
        parts.append(extra.upper())
    parts.append(f"COMMENT {_quote(column.comment)}")
    return " ".join(parts)


def _header(diff: SchemaDiff, meta: ScriptMeta) -> list[str]:
    ignored = [label for field, label in _IGNORE_LABELS if getattr(meta.ignore, field)]
    return [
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
        "",
    ]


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
    """列语句：新增带 FIRST/AFTER 对齐位置，变更合并成**一条** MODIFY（含完整定义）。"""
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


def _index_statements(diff: TableDiff, source: Table) -> list[str]:
    """索引语句：**先 DROP 再 ADD**（同一索引"列变了"时两条都要）。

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
    return drops + adds


def _fk_sql(table: str, fk: ForeignKey) -> str:
    columns = ", ".join(f"`{name}`" for name in fk.columns)
    refs = ", ".join(f"`{name}`" for name in fk.ref_columns)
    return (f"ALTER TABLE `{table}` ADD CONSTRAINT `{fk.name}` FOREIGN KEY ({columns}) "
            f"REFERENCES `{fk.ref_table}` ({refs}) "
            f"ON DELETE {fk.on_delete} ON UPDATE {fk.on_update};")


def _fk_statements(diff: TableDiff, source: Table) -> list[str]:
    """外键语句：同一个表内 **DROP 全在 ADD 之前**（否则改动作时会撞已存在的约束名）。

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
    return drops + adds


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
    """一张表的完整语句块；顺序固定：表选项 → 列 → 索引（DROP 在前）→ 外键 → 起点。

    表进了 `changed` 却一条语句都没生成，是"凡在 `changed` 里就一定生成了 SQL"被击穿的
    信号 ⇒ 留一条响亮注释（**降级不静默**），绝不返回空块（执行期要求第 1 条）。
    """
    statements = _table_option_statements(diff, source)
    statements += _column_statements(diff, source)
    statements += _index_statements(diff, source)
    statements += _fk_statements(diff, source)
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
    lines = _header(diff, meta)

    order, has_cycle = create_table_order(list(diff.only_in_source), source)
    for name in order:
        lines.append(f"-- 新建表：`{name}`")
        ddl = ddl_by_table.get(name)
        if ddl:
            lines.append(ddl.rstrip().rstrip(";") + ";")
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
    return "\n".join(lines).rstrip() + "\n"
