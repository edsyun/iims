# tests/test_db_tools_models.py
"""快照数据类：**值语义**是硬要求。

`diff` 完全靠 `==` 比较两个快照，所以"同一个表读两次必须相等"这件事必须被钉住——
若哪天有人把 `frozen=True` 去掉、或往 `Table` 里塞一个 list，相等性就不再成立，
症状是"两库明明一样却报出满屏差异"。
"""

from __future__ import annotations

from iims_server.db_tools.models import Column, ForeignKey, Index, IndexPart, Snapshot, Table


def _column(name: str = "ID") -> Column:
    return Column(
        name=name, column_type="bigint", nullable=False, default=None, extra="",
        comment="主键", charset=None, collation=None,
    )


def _table(name: str = "t_order") -> Table:
    return Table(
        name=name, engine="InnoDB", collation="utf8mb4_general_ci", comment="订单",
        auto_increment=100, partitioned=False,
        columns=(_column(),),
        indexes=(Index(name="PRIMARY", unique=True, index_type="BTREE",
                       parts=(IndexPart(column="ID"),)),),
        fks=(),
    )


def test_identical_snapshots_compare_equal():
    """同一个库读两次必须相等（这是"同库自比 ⇒ 空 diff"的地基）。"""
    left = Snapshot(database="db1", default_charset="utf8mb4",
                    default_collation="utf8mb4_general_ci", tables=(_table(),))
    right = Snapshot(database="db1", default_charset="utf8mb4",
                     default_collation="utf8mb4_general_ci", tables=(_table(),))
    assert left == right
    assert left.notes == ()


def test_snapshot_table_lookup_by_name():
    snapshot = Snapshot(database="db1", default_charset=None, default_collation=None,
                        tables=(_table("a"), _table("b")))
    assert snapshot.table("b").name == "b"
    assert snapshot.table("nope") is None


def test_column_is_generated_flags_generated_columns():
    """`EXTRA` 里带 GENERATED 就是生成列（spec §6.2 例外 2 的判定依据）。"""
    base = _column()
    assert base.is_generated is False
    assert Column(**{**base.__dict__, "extra": "STORED GENERATED"}).is_generated is True
    assert Column(**{**base.__dict__, "extra": "VIRTUAL GENERATED"}).is_generated is True
