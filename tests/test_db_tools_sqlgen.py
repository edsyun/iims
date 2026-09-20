# tests/test_db_tools_sqlgen.py
"""`render_sql` 是纯函数：给定 diff + 源快照，逐字产出脚本。

两类断言同样重要：
1. **该生成的**：逐字比对（DBA 要照着执行，一个反引号都不能错）；
2. **不该生成的**：反断言 `DROP TABLE` / `DROP COLUMN` / `TRUNCATE` /
   `FOREIGN_KEY_CHECKS` / `CONVERT TO CHARACTER SET` 一律不出现（spec §6.4）。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from iims_server.db_tools.diff import IgnoreOptions, diff_snapshots
from iims_server.db_tools.models import Column, ForeignKey, Index, IndexPart, Snapshot, Table
from iims_server.db_tools.sqlgen import ScriptMeta, render_sql

WHEN = datetime(2026, 9, 20, 15, 30, 0, tzinfo=timezone.utc)


def column(name="ID", column_type="bigint", nullable=False, default=None, extra="",
           comment="", charset=None, collation=None, generation_expression=None) -> Column:
    return Column(name=name, column_type=column_type, nullable=nullable, default=default,
                  extra=extra, comment=comment, charset=charset, collation=collation,
                  generation_expression=generation_expression)


def table(name="t_order", *, engine="InnoDB", collation="utf8mb4_general_ci", comment="",
          auto_increment=None, partitioned=False, columns=None, indexes=None, fks=None) -> Table:
    return Table(name=name, engine=engine, collation=collation, comment=comment,
                 auto_increment=auto_increment, partitioned=partitioned,
                 columns=tuple(columns if columns is not None else (column(),)),
                 indexes=tuple(indexes or ()), fks=tuple(fks or ()))


def snapshot(database="target_db", tables=()) -> Snapshot:
    return Snapshot(database=database, default_charset="utf8mb4",
                    default_collation="utf8mb4_general_ci", tables=tuple(tables))


def meta(ignore=None) -> ScriptMeta:
    return ScriptMeta(project_name="演示项目", source_label="生产库 / source_db",
                      target_label="测试库 / target_db", generated_at=WHEN,
                      ignore=ignore or IgnoreOptions())


def statements_only(sql: str) -> str:
    """只留**可执行语句**（丢掉 `--` 注释行），反断言一律扫它。

    头部那句"本脚本不含 DROP TABLE / DROP COLUMN / …"是**给 DBA 看的声明**——spec §6.1
    把它定成固定格式，§6.4 也明确要求"头部提示"。它必然**逐字**包含禁令里的关键词，所以
    直接对整份脚本文本做 `not in` 是假阳性：挡住的不是"生成了危险语句"，而是"头部写了声明"。
    （计划原文在这条用例下方两行就讨论过同类假阳性——`ON UPDATE RESTRICT` 撞 `UPDATE`
    ——显然意图是"不生成"，而不是"连注释都不许提"。）
    """
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_header_states_direction_and_warning():
    """头部必须写清方向与"不由 IIMS 执行"——这是给 DBA 的唯一上下文。"""
    sql = render_sql(diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()])),
                     snapshot(tables=[table()]), meta=meta())

    assert "-- IIMS 数据库结构变更脚本" in sql
    assert "不由 IIMS 执行" in sql
    assert "演示项目" in sql
    assert "生产库 / source_db" in sql
    assert "测试库 / target_db" in sql
    assert "把「待改库」改成「基准库」的样子" in sql
    assert "忽略项：无" in sql
    assert "2026-09-20" in sql


def test_ignore_options_are_listed_in_header():
    sql = render_sql(
        diff_snapshots(snapshot(tables=[table()]), snapshot(tables=[table()])),
        snapshot(tables=[table()]),
        meta=meta(IgnoreOptions(comments=True, charset=True)),
    )
    assert "忽略项：表与列注释、字符集与排序规则" in sql


def test_added_table_uses_verbatim_ddl():
    """新建表用源库 `SHOW CREATE TABLE` 原文（不重建），并且**排在所有 ALTER 之前**。"""
    source = snapshot(tables=[table("t_new"), table("t_other")])
    target = snapshot(tables=[table("t_other")])
    diff = diff_snapshots(source, target)
    sql = render_sql(diff, source, meta=meta(),
                     create_sql={"t_new": "CREATE TABLE `t_new` (\n  `ID` bigint NOT NULL\n) ENGINE=InnoDB"})

    assert "CREATE TABLE `t_new` (\n  `ID` bigint NOT NULL\n) ENGINE=InnoDB;" in sql
    # 新建表必须排在所有 ALTER 之前（顺序由 `test_created_tables_are_ordered_by_reference` 细钉）
    assert "-- 新建表：`t_new`" in sql


def test_missing_create_sql_degrades_to_a_loud_comment():
    """取不到建表语句时**不静默省略**：留一条提示，DBA 才知道要手工补（spec §10）。"""
    source = snapshot(tables=[table("t_new")])
    diff = diff_snapshots(source, snapshot(tables=[]))
    sql = render_sql(diff, source, meta=meta(), create_sql={})

    assert "未能从源库取到 `t_new` 的建表语句" in sql


def test_added_column_carries_position():
    """新增列带 `AFTER`/`FIRST` 对齐位置；定义写的是**源库那份完整定义**。

    计划原文把"新增带位置"与"变更写完整定义"塞进同一条用例，但那个夹具（两侧都有 `NAME`）
    在 `diff_snapshots` 里只会产出**一条** `kind="changed"` 的列差异，`ADD COLUMN` 根本不会生成
    ——断言恒不成立。这里拆成两条：本用例只钉新增路径。
    """
    source = snapshot(tables=[table(columns=[column("ID"), column("NAME", "varchar(20)",
                                                      nullable=True, default="", comment="名称",
                                                      charset="utf8mb4",
                                                      collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("ID")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert ("ALTER TABLE `t_order` ADD COLUMN `NAME` "
            "varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT '' "
            "COMMENT '名称' AFTER `ID`;") in sql


def test_modified_column_carries_full_definition():
    """变更列合并成**一条** `MODIFY COLUMN`，且写全源库定义（不是只写变化的字段）。"""
    source = snapshot(tables=[table(columns=[column("ID"), column("NAME", "varchar(20)",
                                                      nullable=True, default="", comment="名称",
                                                      charset="utf8mb4",
                                                      collation="utf8mb4_bin")])])
    target = snapshot(tables=[table(columns=[column("ID"),
                                             column("NAME", "varchar(10)", nullable=False)])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert ("ALTER TABLE `t_order` MODIFY COLUMN `NAME` "
            "varchar(20) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NULL DEFAULT '' "
            "COMMENT '名称';") in sql


def test_added_first_column_uses_first_keyword():
    source = snapshot(tables=[table(columns=[column("NEW"), column("ID")])])
    target = snapshot(tables=[table(columns=[column("ID")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "ADD COLUMN `NEW` bigint NOT NULL COMMENT '' FIRST;" in sql


def test_table_options_use_default_charset_not_convert_to():
    """表默认排序规则变更用 `DEFAULT CHARACTER SET`——**绝不**生成 `CONVERT TO`。"""
    source = snapshot(tables=[table(collation="utf8mb4_bin", engine="InnoDB", comment="订单")])
    target = snapshot(tables=[table(collation="utf8mb4_general_ci", engine="MyISAM", comment="旧")])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    assert "ALTER TABLE `t_order` ENGINE=InnoDB;" in sql
    assert "ALTER TABLE `t_order` DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;" in sql
    assert "ALTER TABLE `t_order` COMMENT='订单';" in sql
    assert "CONVERT TO CHARACTER SET" not in statements_only(sql)


def test_auto_increment_only_generated_when_not_ignored():
    source = snapshot(tables=[table(auto_increment=900)])
    target = snapshot(tables=[table(auto_increment=100)])
    strict = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "ALTER TABLE `t_order` AUTO_INCREMENT=900;" in strict

    lenient = render_sql(diff_snapshots(source, target,
                                        ignore=IgnoreOptions(auto_increment=True)),
                         source, meta=meta(IgnoreOptions(auto_increment=True)))
    assert "AUTO_INCREMENT=900" not in lenient
    assert "忽略项：AUTO_INCREMENT 起点" in lenient


def test_single_quote_in_comment_is_escaped():
    source = snapshot(tables=[table(comment="it's fine")])
    target = snapshot(tables=[table(comment="old")])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())
    assert "COMMENT='it''s fine';" in sql


def test_forbidden_statements_never_appear():
    """反断言：四条"刻意不生成"一个都不许出现（含目标独有的表与列的场景）。"""
    source = snapshot(tables=[table(columns=[column("ID")])])
    target = snapshot(tables=[table("t_gone"), table(columns=[column("ID"), column("EXTRA_COL")])])
    sql = render_sql(diff_snapshots(source, target), source, meta=meta())

    # 只扫可执行语句：头部声明里逐字列着这几条禁令（spec §6.1），扫全文是假阳性
    generated = statements_only(sql)
    for forbidden in ("DROP TABLE", "DROP COLUMN", "TRUNCATE", "FOREIGN_KEY_CHECKS",
                      "CONVERT TO CHARACTER SET"):
        assert forbidden not in generated
    # `UPDATE`/`DELETE` 不在此列：本模块没有任何路径能产出 DML，而 `ON UPDATE RESTRICT`
    # 这种合法片段会让"包含 UPDATE 就失败"的断言变成假阳性。
    assert "INSERT INTO" not in generated
