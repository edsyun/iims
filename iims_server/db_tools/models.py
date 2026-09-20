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
    generation_expression: str | None = None  # None = 不是生成列**或**该实例读不到该维度（§4.3 降级，事实在 Snapshot.notes）

    @property
    def is_generated(self) -> bool:
        """是否是**生成列**（MySQL 5.7+ 的 `VIRTUAL GENERATED` / `STORED GENERATED`）。

        刻意**不**用"`EXTRA` 里含 GENERATED 子串"：MySQL 8 会给表达式默认值列加
        `DEFAULT_GENERATED`（`DEFAULT CURRENT_TIMESTAMP` 就属此类），那种列是**普通列**。
        误判的后果不是报错，而是把普通列当成生成列、在变更脚本里静默漏掉它的 MODIFY。
        """
        extra = (self.extra or "").upper()
        return "VIRTUAL GENERATED" in extra or "STORED GENERATED" in extra

    @property
    def extra_normalized(self) -> str:
        """去掉 MySQL 8 的内部标记 `DEFAULT_GENERATED` 后的 `EXTRA`。

        比较与生成都用它：`DEFAULT_GENERATED` 是"表达式默认值"的内部记账，
        不是结构差异（5.7 的同一列不会有它）。**归一规则只此一份**，
        `diff` 与 `sqlgen` 都不要各写一遍。
        """
        return " ".join((self.extra or "").replace("DEFAULT_GENERATED", "").split())


@dataclass(frozen=True)
class IndexPart:
    column: str | None                    # 函数索引（8.0.13+）时为 None；见 spec §4.3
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
    partitioned: bool                     # CREATE_OPTIONS 含 partitioned；只用于进 manual（§6.3），不参与生成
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
