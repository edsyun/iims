# tests/test_server_migration_rate_limit.py
"""迁移 0050（匿名页限流账本持久化）：schema 形状钉扩与 DAO 行为。

覆盖（Issue #6 A1 验收口径）：

- ``rate_limit_hit`` 表形状：四列契约（id/kind/key/hit_at）与两个索引；
- ``dao.rate_limit``：记账 → 窗口内计数 → 窗口外不计数（滑动窗口边界与迁移前
  deque 弹出语义对齐）；维度间互不干扰（kind 与 key 都参与区分）；
- 惰性清理分批删除、只删窗口外旧行；账本行数被"窗口 × 被放行请求数"封顶（被拒不
  记账是调用方职责，DAO 层用例只钉"清不删窗口内存活行"）；键数上限按首次出现顺序
  淘汰最旧整个键（审查修复 P2-①，与原进程内 ``_MAX_RATE_KEYS`` 同语义）。

全部离线：只开临时目录里的 SQLite，不连真实数据库、不发网络请求。
"""

from __future__ import annotations

import sqlite3
import time

import pytest

from iims_server import db
from iims_server.dao import rate_limit as rate_limit_dao

#: 固定的"当前时刻"（time.time() 纪元秒域内的代表值）：结果可复现。
_T0 = 1_800_000_000.0


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    """已迁移到最新版本的临时库连接（用完关闭）。"""
    c = db.connect(tmp_path / "iims.db")
    db.migrate(c)
    yield c
    c.close()


# ---------- 迁移 0050：schema 形状 ----------


def test_migration_creates_rate_limit_hit_table_with_pinned_shape(conn):
    """表存在且四列契约钉死：id 自增主键、kind/key 文本、hit_at 实数（纪元秒）。"""
    columns = {row["name"]: row for row in conn.execute("PRAGMA table_info(rate_limit_hit)")}
    assert set(columns) == {"id", "kind", "key", "hit_at"}
    assert columns["id"]["pk"] == 1 and columns["id"]["type"].upper() == "INTEGER"
    assert columns["kind"]["type"].upper() == "TEXT" and columns["kind"]["notnull"] == 1
    assert columns["key"]["type"].upper() == "TEXT" and columns["key"]["notnull"] == 1
    assert columns["hit_at"]["type"].upper() == "REAL" and columns["hit_at"]["notnull"] == 1
    # id 省略时自动分配（记账路径不需要调用方生成主键）
    conn.execute(
        "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES ('ip','1.2.3.4',?)", (_T0,)
    )
    row = conn.execute("SELECT id, kind, key, hit_at FROM rate_limit_hit").fetchone()
    assert row["id"] == 1 and row["hit_at"] == _T0


def test_migration_creates_key_and_time_indexes(conn):
    """两个索引都在：维度查询走 (kind,key,hit_at)，惰性清理走 hit_at。"""
    names = {row["name"] for row in conn.execute("PRAGMA index_list(rate_limit_hit)")}
    assert {"idx_rate_limit_hit_key", "idx_rate_limit_hit_time"} <= names
    # 列序钉扩：维度查询的三列前缀顺序不能变（COUNT 按 kind+key+hit_at 过滤）
    key_cols = [
        row["name"]
        for row in conn.execute("PRAGMA index_info(idx_rate_limit_hit_key)")
    ]
    assert key_cols == ["kind", "key", "hit_at"]
    time_cols = [
        row["name"]
        for row in conn.execute("PRAGMA index_info(idx_rate_limit_hit_time)")
    ]
    assert time_cols == ["hit_at"]


def test_schema_version_reaches_50(tmp_path):
    """迁移后 schema 版本 = 50（降级保护的上界随之抬升）。"""
    conn = db.connect(tmp_path / "iims.db")
    try:
        assert db.migrate(conn, target=50) == 50
    finally:
        conn.close()


# ---------- dao.rate_limit：记账 / 计数 / 清理 ----------


def test_record_then_count_within_window(conn):
    """记账后窗口内计数逐次累加；不同维度互不干扰（kind 与 key 都参与区分）。"""
    rate_limit_dao.record_hits(conn, [("ip", "1.2.3.4"), ("email", "a@x.com")], now=_T0)
    rate_limit_dao.record_hits(conn, [("ip", "1.2.3.4")], now=_T0 + 1)

    assert (
        rate_limit_dao.count_hits(
            conn, ("ip", "1.2.3.4"), window_seconds=900, now=_T0 + 2
        )
        == 2
    )
    assert (
        rate_limit_dao.count_hits(
            conn, ("email", "a@x.com"), window_seconds=900, now=_T0 + 2
        )
        == 1
    )
    # 同值不同 kind（reset_ip vs ip）、同 kind 不同值：都是别的维度
    assert (
        rate_limit_dao.count_hits(
            conn, ("reset_ip", "1.2.3.4"), window_seconds=900, now=_T0 + 2
        )
        == 0
    )
    assert (
        rate_limit_dao.count_hits(
            conn, ("ip", "5.6.7.8"), window_seconds=900, now=_T0 + 2
        )
        == 0
    )


def test_count_respects_sliding_window_boundary(conn):
    """滑动窗口边界与迁移前 deque 弹出语义对齐：行存活条件 hit_at > now - 窗口。

    恰在边界上的行（now - t == 窗口）不算存活——原 ``_prune_bucket`` 的 ``>=``
    弹出条件；窗口随 now 滑动，出窗的行不会因窗口继续滑动而"回来"。"""
    rate_limit_dao.record_hits(conn, [("ip", "1.2.3.4")], now=_T0)
    window = 900
    # 窗口内（差 1 秒）：计数
    assert (
        rate_limit_dao.count_hits(conn, ("ip", "1.2.3.4"), window_seconds=window, now=_T0 + window - 1)
        == 1
    )
    # 恰在边界（now - t == 窗口）：出窗
    assert (
        rate_limit_dao.count_hits(conn, ("ip", "1.2.3.4"), window_seconds=window, now=_T0 + window)
        == 0
    )
    # 窗口外：不计数
    assert (
        rate_limit_dao.count_hits(conn, ("ip", "1.2.3.4"), window_seconds=window, now=_T0 + window + 100)
        == 0
    )


def test_prune_older_than_keeps_live_rows_only(conn):
    """惰性清理只删 cutoff 之前的行；窗口内存活行（含 cutoff 之后的）全保留。"""
    rate_limit_dao.record_hits(conn, [("ip", "1.2.3.4")], now=_T0 - 1800)
    rate_limit_dao.record_hits(conn, [("email", "a@x.com")], now=_T0 - 1)
    rate_limit_dao.record_hits(conn, [("email", "b@x.com")], now=_T0)

    removed = rate_limit_dao.prune_older_than(conn, cutoff=_T0 - 900)
    assert removed == 1
    remaining = conn.execute(
        "SELECT kind, key FROM rate_limit_hit ORDER BY key"
    ).fetchall()
    assert [(row["kind"], row["key"]) for row in remaining] == [
        ("email", "a@x.com"),
        ("email", "b@x.com"),
    ]
    # 幂等：再清一次删 0 行
    assert rate_limit_dao.prune_older_than(conn, cutoff=_T0 - 900) == 0


def test_record_hits_without_keys_is_noop(conn):
    """空键序列（如格式非法邮箱只计 IP 维的调用方少传一键）不写任何行。"""
    assert rate_limit_dao.record_hits(conn, [], now=_T0) == 0
    assert conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"] == 0


def test_record_hits_returns_count_of_new_keys(conn):
    """审查修复 P3-3：记账返回值 = 本次首次出现的键数（调用方据此仅在新键时 trim）。"""
    assert (
        rate_limit_dao.record_hits(
            conn, [("ip", "1.2.3.4"), ("email", "a@x.com")], now=_T0
        )
        == 2
    )
    # 已有键追加：新增键数为 0
    assert (
        rate_limit_dao.record_hits(
            conn, [("ip", "1.2.3.4"), ("email", "a@x.com")], now=_T0 + 1
        )
        == 0
    )
    # 同请求内重复键只算一个新键；新老混合只计新的
    assert (
        rate_limit_dao.record_hits(
            conn,
            [("ip", "1.2.3.4"), ("ip", "5.6.7.8"), ("ip", "5.6.7.8")],
            now=_T0 + 2,
        )
        == 1
    )


def test_ledger_survives_reopening_connection(tmp_path):
    """落库的账本跨连接（= 跨重启的等价物）保留：新连接读到同样的窗口内计数。"""
    path = tmp_path / "iims.db"
    writer = db.connect(path)
    db.migrate(writer)
    rate_limit_dao.record_hits(writer, [("ip", "1.2.3.4")], now=time.time())
    writer.close()

    reader = db.connect(path)
    try:
        assert (
            rate_limit_dao.count_hits(
                reader, ("ip", "1.2.3.4"), window_seconds=900, now=time.time()
            )
            == 1
        )
    finally:
        reader.close()


def test_clear_empties_ledger(conn):
    """clear 清空账本（测试兼容入口），返回删除行数。"""
    rate_limit_dao.record_hits(conn, [("ip", "1.2.3.4"), ("email", "a@x.com")], now=_T0)
    assert rate_limit_dao.clear(conn) == 2
    assert conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"] == 0


def test_prune_older_than_deletes_in_batches(conn, monkeypatch):
    """审查修复 P2-①：清理按批删除（每批独立事务）——批大小小于待删行数时循环
    多批删干净，返回总删除行数；窗口内存活行始终不动。"""
    # 7 条窗口外旧行 + 2 条窗口内存活行；批大小压到 2 强制跨 4 批（2+2+2+1）
    rate_limit_dao.record_hits(
        conn, [("ip", f"10.0.0.{i}") for i in range(7)], now=_T0 - 1800
    )
    rate_limit_dao.record_hits(
        conn, [("ip", "live-a"), ("ip", "live-b")], now=_T0 - 1
    )
    monkeypatch.setattr(rate_limit_dao, "_PRUNE_BATCH_SIZE", 2)
    removed = rate_limit_dao.prune_older_than(conn, cutoff=_T0 - 900)
    assert removed == 7
    remaining = [
        row["key"]
        for row in conn.execute("SELECT key FROM rate_limit_hit ORDER BY key")
    ]
    assert remaining == ["live-a", "live-b"]


def test_trim_to_max_keys_evicts_oldest_first_seen_whole_key(conn):
    """审查修复 P2-①：键数上限按「首次出现顺序」淘汰最旧整个键（含该键的全部
    窗口内行），被淘汰键重新从 0 计数；保留较新的键；未超限时不动表。"""
    # 4 个键依次首次出现：oldest / old-multi（2 行）/ mid / newest
    rate_limit_dao.record_hits(conn, [("ip", "oldest"), ("ip", "old-multi")], now=_T0)
    rate_limit_dao.record_hits(conn, [("ip", "old-multi"), ("ip", "mid")], now=_T0 + 1)
    rate_limit_dao.record_hits(conn, [("ip", "newest")], now=_T0 + 2)
    rate_limit_dao.record_hits(conn, [("ip", "oldest")], now=_T0 + 3)  # 老键追加不改变首次位置

    # 压到 2 个键：淘汰 oldest 与 old-multi（各自全部行），余 mid / newest
    assert rate_limit_dao.trim_to_max_keys(conn, max_keys=2) == 2
    remaining = [
        (row["kind"], row["key"], row["c"])
        for row in conn.execute(
            "SELECT kind, key, COUNT(*) AS c FROM rate_limit_hit GROUP BY kind, key ORDER BY key"
        )
    ]
    assert remaining == [("ip", "mid", 1), ("ip", "newest", 1)]
    # 幂等：再压一次不淘汰任何键
    assert rate_limit_dao.trim_to_max_keys(conn, max_keys=2) == 0
    # max_keys=0：清空全部键
    assert rate_limit_dao.trim_to_max_keys(conn, max_keys=0) == 2
    assert conn.execute("SELECT COUNT(*) AS c FROM rate_limit_hit").fetchone()["c"] == 0


def test_noop_prune_and_under_limit_trim_skip_write_transaction(conn, monkeypatch):
    """审查修复 P3-3：没有旧行时 prune、键数未超限时 trim 都不开写事务；
    确有旧行 / 确实超限时才开（每次一格）。"""
    rate_limit_dao.record_hits(conn, [("ip", "live")], now=_T0)
    calls: list[int] = []
    real_transaction = db.transaction

    def counting_transaction(c):
        calls.append(1)
        return real_transaction(c)

    monkeypatch.setattr(rate_limit_dao.db, "transaction", counting_transaction)

    # 只有窗口内行：prune 只读预检后直接返回，不开写事务
    assert rate_limit_dao.prune_older_than(conn, cutoff=_T0 - 900) == 0
    # 只有 1 个键、上限 2：trim 只读预检后直接返回，不开写事务
    assert rate_limit_dao.trim_to_max_keys(conn, max_keys=2) == 0
    assert calls == []

    # 插入一条窗口外旧行：prune 才开写事务
    conn.execute(
        "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES ('ip', 'stale', ?)",
        (_T0 - 1800,),
    )
    assert rate_limit_dao.prune_older_than(conn, cutoff=_T0 - 900) == 1
    assert len(calls) == 1

    # 再加一个键、上限压到 1：超限才开写事务淘汰
    conn.execute(
        "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES ('ip', 'second', ?)",
        (_T0,),
    )
    calls.clear()
    assert rate_limit_dao.trim_to_max_keys(conn, max_keys=1) == 1
    assert len(calls) == 1
