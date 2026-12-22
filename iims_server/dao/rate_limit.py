# iims_server/dao/rate_limit.py
"""匿名页限流账本（迁移 0050）：滑动窗口记账的持久化存储。

**本模块只做 SQL 与事务边界**，窗口长度与阈值是策略、留在调用方（``routes_email``
的常量）——与 ``dao.tokens`` "策略在调用方"的模块分工一致。语义与迁移前的进程内
deque 账本逐字一致：

- **一次记账一行**（滑动窗口记录，不是计数器）：窗口内是否满格 = 数窗口内的行数；
  行存活条件 ``hit_at > now - 窗口``（与原 `_prune_bucket` 的 ``>=`` 弹出条件对齐）；
- **只给被放行的请求记账**：先查后记是调用方的职责（被拒的不追加，窗口滑走配额
  自然恢复），本模块的记与查互相独立；
- **行只活在窗口内**：闸前检查顺手删掉窗口外的旧行（:func:`prune_older_than`，惰性
  清理，没有后台任务）——限流是防滥用闸门不是审计账本，行数被
  "窗口 × 被放行请求数"自然封顶，不登记 retention._TABLES（短生命周期状态，
  与 MFA 挑战/许可同一类别，见 retention.py 的先例注释）。

为什么落库（Issue #6 A1）：进程内账本重启清零，"重启"就成了重置计数的口子；
落库后窗口内计数跨重启保留。服务端单 worker（AGENTS §2 禁多 worker），SQLite
即全局账本，不需要内存缓存层（匿名页流量低，本地库读写微秒级，缓存是过度设计）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from .. import db

__all__ = ["record_hits", "count_hits", "prune_older_than", "clear"]


def record_hits(
    conn: sqlite3.Connection,
    keys: Iterable[tuple[str, str]],
    *,
    now: float,
) -> None:
    """给每个维度记一行（**只记不判**：放行决定由调用方先做）。

    ``keys`` 是 ``(维度名, 取值)`` 二元组序列（如 ``("ip", "1.2.3.4")``）；同一请求
    的多个维度在同一事务里落库。``now`` 是 ``time.time()`` 纪元秒（调用方取一次传
    进来，保证"查"与"记"用同一时刻基准）。
    """
    rows = [(kind, value, now) for kind, value in keys]
    if not rows:
        return
    with db.transaction(conn):
        conn.executemany(
            "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES (?,?,?)", rows
        )


def count_hits(
    conn: sqlite3.Connection,
    key: tuple[str, str],
    *,
    window_seconds: int,
    now: float,
) -> int:
    """窗口内该维度的记账行数（纯读；窗口边界与原 deque 弹出语义对齐：
    ``hit_at > now - window_seconds`` 的行才算存活）。"""
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM rate_limit_hit "
        "WHERE kind = ? AND key = ? AND hit_at > ?",
        (key[0], key[1], now - window_seconds),
    ).fetchone()
    return int(row["c"])


def prune_older_than(conn: sqlite3.Connection, *, cutoff: float) -> int:
    """删掉 ``cutoff`` 之前的全部记账行，返回删除行数。

    惰性清理：调用方在闸前检查时顺带调（cutoff = now - 窗口），表里只留窗口内的
    行；久不访问的旧行留在库里无害，下次访问即清。走 ``hit_at`` 索引，不需要全表扫。
    """
    with db.transaction(conn):
        cursor = conn.execute("DELETE FROM rate_limit_hit WHERE hit_at <= ?", (cutoff,))
    return cursor.rowcount


def clear(conn: sqlite3.Connection) -> int:
    """清空账本。**测试专用**：账本随测试库隔离，仅老用例兼容保留。"""
    with db.transaction(conn):
        cursor = conn.execute("DELETE FROM rate_limit_hit")
    return cursor.rowcount
