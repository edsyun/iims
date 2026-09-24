# tests/test_db_tools_models.py
"""快照数据类：**值语义**是硬要求。

`diff` 完全靠 `==` 比较两个快照，所以"同一个表读两次必须相等"这件事必须被钉住——
若哪天有人把 `frozen=True` 去掉、或往 `Table` 里塞一个 list，相等性就不再成立，
症状是"两库明明一样却报出满屏差异"。
"""

from __future__ import annotations

from dataclasses import replace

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
    """同一个库读两次必须相等（这是"同库自比 ⇒ 空 diff"的地基）。

    光有 `==` 不够：`==` 不看容器类型，把 `columns=(...)` 换成 list 仍然相等；
    团队真正还需要的是**可哈希**（快照要能放进 `set`/`dict`）——list 场景下
    `hash()` 会抛 `TypeError`，所以下面几条才有鉴别力。
    """
    left = Snapshot(database="db1", default_charset="utf8mb4",
                    default_collation="utf8mb4_general_ci", tables=(_table(),))
    right = Snapshot(database="db1", default_charset="utf8mb4",
                     default_collation="utf8mb4_general_ci", tables=(_table(),))
    assert left == right
    assert left.notes == ()
    assert hash(left) == hash(right)
    assert len({left, right}) == 1
    assert isinstance(left.tables, tuple)
    assert isinstance(left.tables[0].columns, tuple)


def test_snapshot_table_lookup_by_name():
    snapshot = Snapshot(database="db1", default_charset=None, default_collation=None,
                        tables=(_table("a"), _table("b")))
    assert snapshot.table("b").name == "b"
    assert snapshot.table("nope") is None


def test_column_is_generated_flags_generated_columns():
    """只认 `VIRTUAL/STORED GENERATED`（MySQL 8 的 `DEFAULT_GENERATED` 是**普通列**）。

    完整的正负例在 `test_is_generated_only_matches_real_generated_columns`。
    """
    base = _column()
    assert base.is_generated is False
    assert replace(base, extra="STORED GENERATED").is_generated is True
    assert replace(base, extra="VIRTUAL GENERATED").is_generated is True


def test_is_generated_only_matches_real_generated_columns():
    """只认 `VIRTUAL/STORED GENERATED`；MySQL 8 的 `DEFAULT_GENERATED` 是**普通列**。"""
    base = _column()

    def with_extra(value: str) -> Column:
        return replace(base, extra=value)

    assert with_extra("VIRTUAL GENERATED").is_generated is True
    assert with_extra("STORED GENERATED").is_generated is True
    # 下面这些都是**普通列**：误判的后果是变更脚本静默漏掉它们的 MODIFY
    assert with_extra("DEFAULT_GENERATED").is_generated is False
    assert with_extra("DEFAULT_GENERATED on update CURRENT_TIMESTAMP").is_generated is False
    assert with_extra("on update CURRENT_TIMESTAMP").is_generated is False
    assert with_extra("auto_increment").is_generated is False
    assert with_extra("").is_generated is False


def test_extra_normalized_strips_only_the_mysql8_internal_marker():
    """5.7 与 8.0 的同一列不该因为 `DEFAULT_GENERATED` 被报成差异。"""
    base = _column()

    assert replace(base, extra="DEFAULT_GENERATED").extra_normalized == ""
    assert replace(base, extra="DEFAULT_GENERATED on update CURRENT_TIMESTAMP"
                   ).extra_normalized == "on update CURRENT_TIMESTAMP"
    assert replace(base, extra="on update CURRENT_TIMESTAMP"
                   ).extra_normalized == "on update CURRENT_TIMESTAMP"
    assert replace(base, extra="auto_increment").extra_normalized == "auto_increment"
