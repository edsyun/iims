# iims_server/db.py
"""SQLite 连接、schema 版本与迁移驱动。

单 worker（规格 D1）→ 不需要连接池：每个请求开一个连接，WAL 让读写不互相阻塞。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .migrations import MIGRATIONS, SCHEMA_VERSION

__all__ = [
    "SCHEMA_VERSION",
    "DatabaseError",
    "SchemaTooNewError",
    "connect",
    "schema_version",
    "migrate",
    "transaction",
    "composable_transaction",
]


class DatabaseError(Exception):
    """本模块所有错误的基类。"""


class SchemaTooNewError(DatabaseError):
    """库的 schema 比本程序新（降级保护）：拒绝启动，别带着半懂的 schema 跑。"""


def connect(path: Path | str) -> sqlite3.Connection:
    """打开连接并设好 pragma；父目录不存在时自动创建。

    ``isolation_level=None`` 关掉 sqlite3 的隐式事务管理，改由 ``transaction()``
    显式控制——隐式事务在 DDL 与批量写入混用时行为很意外。
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=5.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务：``BEGIN IMMEDIATE`` 先拿写锁，避免读→写升级时的死锁。

    **不可嵌套**：里面再开一层会直接 ``OperationalError: cannot start a transaction
    within a transaction``，而且异常穿出外层时会把外层事务一起回滚。约定是
    "一个 DAO 函数一层事务"。配置包导入中需要组合的 DAO 写入使用
    :func:`composable_transaction` 显式设定保存点。

    另外：**不要在事务里调用 ``migrate()``**——``executescript`` 会先把挂起事务提交掉，
    于是外层事务被悄悄提前提交（这与上面那个"迁移失败要显式回滚"的坑同源）。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


@contextmanager
def composable_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """供配置包导入复用选定的 DAO 写入方法；外层事务仍掌握提交权。"""
    if not conn.in_transaction:
        with transaction(conn):
            yield conn
        return
    conn.execute("SAVEPOINT dao_write")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK TO dao_write")
        raise
    finally:
        conn.execute("RELEASE dao_write")


def schema_version(conn: sqlite3.Connection) -> int:
    """当前库的 schema 版本；库还是空的（没有 schema_version 表）时返回 0。"""
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    except sqlite3.OperationalError:
        return 0
    return int(row["v"]) if row and row["v"] is not None else 0


def migrate(conn: sqlite3.Connection, *, target: int | None = None) -> int:
    """把库升到 ``target``（默认最新），返回最终版本。

    降级保护：库版本高于目标版本时抛 ``SchemaTooNewError``（规格 §9.5）。
    """
    target = SCHEMA_VERSION if target is None else target
    current = schema_version(conn)
    if current > target:
        raise SchemaTooNewError(
            f"数据库 schema 版本为 {current}，高于本程序支持的 {target}；"
            "请升级程序，或恢复与该程序匹配的备份（降级保护）"
        )
    for migration in MIGRATIONS:
        if not (current < migration.version <= target):
            continue
        try:
            conn.executescript(migration.script)
        except BaseException:
            # 事务写在脚本里（BEGIN/COMMIT），但 executescript **不会**替你回滚：
            # 中途失败时事务悬挂在连接上、写锁不释放，而且下一次 executescript
            # 会先把这份"半成品迁移"隐式提交掉（实测：in_transaction 仍为 True，
            # 另一连接取不到写锁）。这里显式回滚，让"中途失败整段回滚"真正成立，
            # 也避免后续非幂等迁移（如 ALTER TABLE ADD COLUMN）被半提交后重跑必挂。
            if conn.in_transaction:
                conn.rollback()
            raise
    return schema_version(conn)
