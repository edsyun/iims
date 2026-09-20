# iims_server/db_tools/models.py
"""数据库结构快照的数据类（**不对应任何表**）。

为什么不放 ``iims_server/models.py``：那个模块的语义是"与表一一对应"
(``DbInstance`` / ``HostAsset`` …)，而快照与差异是**计算中间态**，不落任何表。

全部 ``frozen=True``：快照一旦读出就不该被改写；``diff`` 的相等性比较也依赖**值相等**
而不是同一对象。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["Column", "ForeignKey", "Index", "IndexPart", "Snapshot", "Table"]


@dataclass(frozen=True)
class Column:
    name: str
    column_type: str                      # COLUMN_TYPE（含 unsigned / 长度 / 枚举值）
    nullable: bool
    default: str | None                   # 保留 NULL 与 'NULL' 的区别
    extra: str                            # auto_increment / on update … / VIRTUAL GENERATED
    comment: str
    charset: str | None
    collation: str | None
    generation_expression: str | None = None

    @property
    def is_generated(self) -> bool:
        """是否是生成列（`EXTRA` 里的标记，MySQL 5.7+）。"""
        return "GENERATED" in (self.extra or "").upper()


@dataclass(frozen=True)
class IndexPart:
    column: str | None
    sub_part: int | None = None
    descending: bool = False


@dataclass(frozen=True)
class Index:
    name: str
    unique: bool
    index_type: str                       # BTREE / FULLTEXT / SPATIAL / HASH
    parts: tuple[IndexPart, ...]


@dataclass(frozen=True)
class ForeignKey:
    name: str
    columns: tuple[str, ...]
    ref_table: str
    ref_columns: tuple[str, ...]
    on_delete: str                        # CASCADE / RESTRICT / SET NULL / NO ACTION
    on_update: str


@dataclass(frozen=True)
class Table:
    name: str
    engine: str | None
    collation: str | None                 # 表默认排序规则
    comment: str
    auto_increment: int | None
    partitioned: bool
    columns: tuple[Column, ...]            # 保序（ORDINAL_POSITION）
    indexes: tuple[Index, ...]
    fks: tuple[ForeignKey, ...]


@dataclass(frozen=True)
class Snapshot:
    database: str
    default_charset: str | None
    default_collation: str | None
    tables: tuple[Table, ...]
    notes: tuple[str, ...] = ()

    def table(self, name: str) -> Table | None:
        """按名取表（线性扫描；表数量是几十~几百，够用）。"""
        for item in self.tables:
            if item.name == name:
                return item
        return None
