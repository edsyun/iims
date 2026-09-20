# tests/test_db_tools_snapshot.py
"""`snapshot` 是唯一碰网络的模块：全部用例走假连接（AGENTS §2 第 2 条）。

假连接只要实现 ``cursor()`` / ``close()``；假游标实现 ``execute()`` / ``fetchall()`` /
``close()``。**行一律用元组**——PyMySQL 默认 cursor 返回元组，这才是生产形态。
"""

from __future__ import annotations

from iims.core.db_models import DbInstance
from iims_server.db_tools import snapshot as snapshot_module


class FakeCursor:
    """按 SQL 前缀返回预置行；记录执行过的 SQL 供断言。"""

    def __init__(self, rows_by_marker):
        self._rows_by_marker = rows_by_marker
        self.executed: list[tuple[str, object]] = []
        self._rows: list = []

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        for marker, rows in self._rows_by_marker.items():
            if marker in sql:
                self._rows = list(rows)
                return
        self._rows = []

    def fetchall(self):
        return list(self._rows)

    def close(self):
        pass


class FakeConnection:
    def __init__(self, rows_by_marker):
        self.cursor_obj = FakeCursor(rows_by_marker)
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


def instance(name="生产库", database="") -> DbInstance:
    return DbInstance(name=name, kind="mysql", host="10.0.0.1", port=3306, username="u",
                      password="p", database=database, timeout_seconds=5.0)


def test_list_databases_filters_system_schemas_and_honours_prefix():
    """系统库一律不列（列出来只会让人误选）；前缀过滤在 SQL 里做（下划线要转义）。"""
    conn = FakeConnection({"information_schema.SCHEMATA": [
        ("information_schema",), ("mysql",), ("performance_schema",), ("sys",),
        ("dfrhn_pos_test",), ("dfrhn_member_test",),
    ]})
    names = snapshot_module.list_databases(instance(), prefix="dfrhn_",
                                           _connect=lambda item: conn)

    assert names == ["dfrhn_pos_test", "dfrhn_member_test"]
    sql, params = conn.cursor_obj.executed[-1]
    assert "LIKE %s" in sql
    assert params == ["dfrhn\\_%"]
    assert conn.closed is True
