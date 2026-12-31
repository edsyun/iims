# iims_server/dao/rate_limit.py
"""匿名页限流账本（迁移 0050）：滑动窗口记账的持久化存储。

**本模块只做 SQL 与事务边界**，窗口长度、阈值与键数上限是策略、留在调用方
（``web.routes_email`` 和 ``web.rate_limit``）——与 ``dao.tokens`` "策略在调用方"的模块分工一致。
密码重置沿用迁移前的 deque 账本语义。登录在同一事务内检查并占用来源额度：

- **一次记账一行**（滑动窗口记录，不是计数器）：窗口内是否满格 = 数窗口内的行数；
  行存活条件 ``hit_at > now - 窗口``（与原 `_prune_bucket` 的 ``>=`` 弹出条件对齐）；
- **只给被放行的请求记账**：重置申请通过后才记账。登录用 :func:`reserve_hit`
  原子检查并占用额度，超限请求不追加，窗口滑走后配额恢复；
- **行只活在窗口内**：闸前检查顺手删掉窗口外的旧行（:func:`prune_older_than`，
  惰性清理、分批删除，没有后台任务）——限流是防滥用闸门不是审计账本，不登记
  retention._TABLES（短生命周期状态，与 MFA 挑战/许可同一类别，见 retention.py
  的先例注释）；读预检没有旧行时不进写事务（审查修复 P3-3）；
- **重置键数上限**（审查 H）：调用方在记账**引入新键**时调 :func:`trim_to_max_keys`
  （:func:`record_hits` 返回新增键数，追加已有键不改变键数、可跳过），按「键首次出现
  顺序」淘汰最旧的整个键，与进程内 ``_MAX_RATE_KEYS`` 的 dict 插入序淘汰同语义
  （被淘汰的键重新从 0 计数）；键数未超限时只读预检、不进写事务（审查修复 P3-3）。
  登录单独设键上限，满载时拒绝新键，避免淘汰窗口内仍有效的来源计数。

为什么落库（Issue #6 A1）：进程内账本重启清零，"重启"就成了重置计数的口子；
落库后窗口内计数跨重启保留。服务端单 worker（AGENTS §2 禁多 worker），SQLite
即全局账本，不需要内存缓存层（匿名页流量低，本地库读写微秒级，缓存是过度设计）。

**墙钟（time.time()）跳变风险（审查 P2-②，仅注释说明、不改行为）**：
``hit_at`` 是 ``time.time()`` 纪元秒（monotonic 不跨进程、重启后无意义，持久化必须
用墙钟）。代价是系统时钟被人为/异常校正时窗口语义会漂移——
- **向后校正 Δ**（NTP 手动回拨、VM 从快照恢复、运维改时间）：已有行的 ``hit_at``
  比新 ``now`` 还"未来"，``hit_at > now - 窗口`` 持续成立，且 ``prune_older_than``
  也删不掉它们；这些计数会多活约 Δ（最坏情形是时钟回拨多久，窗口就被延长多久、
  对应键的配额就多久不释放）。例如回拨 1 小时，已满格的键会继续 429 约 1 小时 15
  分，而不是 15 分钟；
- **向前校正 Δ**：旧行立刻落出窗口、被提前清理，已累计的次数一次性清零（限流在
  这一次被放宽，最多放宽一个窗口的累计量；之后按新时刻重新累计）。
- 缓解思路（本次不做）：NTP 正常只做小幅 slew，运维应避免生产机大幅改时钟；若将来
  要求强一致，可在库里另存"已见最大 now"并拒绝倒退的基准（或用单调的数据库侧时间
  / 启动代际标记），或向前跳变超过阈值时记运行日志告警。当前按最小实现保留墙钟
  语义，明确记录该边界。

**``key`` 明文与 PII 边界（审查 P2-③）**：``key`` 列明文存放维度取值——规范化邮箱、
来源 IP、HMAC 令牌哈希（同 ``user_email_token.token_hash``）。匿名
``/forgot-password`` 的限流**先于资格判定与格式校验**，所以匿名访客可以提交任意
邮箱输入（包括不存在或格式不合法的地址）并写进 ``rate_limit_hit.key``。这是新增的
持久化 PII 面，但当前可接受，边界如下：
- **写入有界**：只有被 IP 维度放行的请求才记账（同 IP 15 分钟 ≤ 5 次），每请求至多
  两行（ip + email），无法用单请求放大；
- **保留期极短**：行只在 15 分钟窗口内存活，下一次闸前检查即被
  ``prune_older_than`` 清掉；不登记 retention、不提供任何页面/API 读取该表；
- **暴露面与存量同级**：``user.email`` 本就明文存已注册邮箱；该表只多出匿名输入里
  的任意邮箱，且靠数据目录文件权限（与库文件其他内容同一道边界）保护，响应体不回显、
  审计红线不涉及此功能表；
- 若将来把"库文件可读"视为不可接受，可把 ``key`` 改成主密钥 HMAC 摘要（同令牌哈希）
  或加密列——代价是计数查询仍可等值比较、但换密钥/轮换时旧行会失效，当前不做。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

from .. import db

__all__ = [
    "record_hits",
    "count_hits",
    "reserve_hit",
    "prune_older_than",
    "trim_to_max_keys",
    "clear",
]

#: 单批清理行数（审查 P2-①）：避免一次 DELETE 扫掉大量旧行时长时间持有写锁。
_PRUNE_BATCH_SIZE = 1000


def record_hits(
    conn: sqlite3.Connection,
    keys: Iterable[tuple[str, str]],
    *,
    now: float,
) -> int:
    """给每个维度记一行（**只记不判**：放行决定由调用方先做）。

    ``keys`` 是 ``(维度名, 取值)`` 二元组序列（如 ``("ip", "1.2.3.4")``）；同一请求
    的多个维度在同一事务里落库。``now`` 是 ``time.time()`` 纪元秒（调用方取一次传
    进来，保证"查"与"记"用同一时刻基准）。

    返回本次记账里**首次出现**的键数（同一请求里重复键只算一次，原已有键追加不算）：
    调用方据此只在 ``new_keys > 0`` 时执行 :func:`trim_to_max_keys`——追加已有键不可能
    突破键数上限，可跳过封顶检查（审查修复 P3-3）。``SELECT 1 ... LIMIT 1`` 走
    ``idx_rate_limit_hit_key``，比每次放行都整表 ``GROUP BY`` 计数便宜。
    """
    pairs = [(kind, value) for kind, value in keys]
    if not pairs:
        return 0
    new_keys = 0
    with db.transaction(conn):
        for kind, value in set(pairs):
            exists = conn.execute(
                "SELECT 1 FROM rate_limit_hit WHERE kind = ? AND key = ? LIMIT 1",
                (kind, value),
            ).fetchone()
            if exists is None:
                new_keys += 1
        conn.executemany(
            "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES (?,?,?)",
            [(kind, value, now) for kind, value in pairs],
        )
    return new_keys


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


def reserve_hit(
    conn: sqlite3.Connection,
    *,
    kind: str,
    key: str,
    now: float,
    window_seconds: int,
    limit: int,
    max_keys: int,
) -> bool:
    """原子占用一次额度。当前维度满载时拒绝新键，保留窗口内已有键的计数。"""
    cutoff = now - window_seconds
    with db.transaction(conn):
        hits = count_hits(conn, (kind, key), window_seconds=window_seconds, now=now)
        if hits >= limit:
            return False
        if hits == 0:
            active_keys = conn.execute(
                "SELECT COUNT(DISTINCT key) FROM rate_limit_hit WHERE kind = ? AND hit_at > ?",
                (kind, cutoff),
            ).fetchone()[0]
            if active_keys >= max_keys:
                return False
        conn.execute(
            "INSERT INTO rate_limit_hit(kind, key, hit_at) VALUES (?,?,?)", (kind, key, now)
        )
    return True


def _kind_filter(kinds: tuple[str, ...] | None) -> str:
    if kinds is None:
        return ""
    return " AND kind IN (" + ",".join("?" for _ in kinds) + ")"


def prune_older_than(
    conn: sqlite3.Connection,
    *,
    cutoff: float,
    batch_size: int | None = None,
    kinds: tuple[str, ...] | None = None,
) -> int:
    """删掉指定维度 ``cutoff`` 之前的记账行，返回删除行数。

    惰性清理：调用方在闸前检查时顺带调（cutoff = now - 窗口），表里只留窗口内的
    行；久不访问的旧行留在库里无害，下次访问即清。走 ``hit_at`` 索引，不需要全表扫。

    **分批删除**（审查 P2-①）：每批 ``batch_size``（默认 ``_PRUNE_BATCH_SIZE``）
    行、独立事务，循环到没有可删行为止；避免积压大量旧行时一条 DELETE 长时间持有
    写锁。SQLite 默认构建不一定带 ``DELETE ... LIMIT``，所以用 ``id IN (SELECT id
    ... LIMIT ?)`` 的子查询写法。

    **空清理不进写事务**（审查修复 P3-3）：每批前先做只读 EXISTS 预检（走
    ``idx_rate_limit_hit_time``），没有旧行直接返回——绝大多数请求账本里只有窗口内
    行，省掉一次 ``BEGIN IMMEDIATE`` 写锁/提交。
    """
    batch = _PRUNE_BATCH_SIZE if batch_size is None else batch_size
    if batch <= 0:
        raise ValueError("batch_size 必须为正整数")
    condition = "WHERE hit_at <= ?" + _kind_filter(kinds)
    params = (cutoff, *(kinds or ()))
    total = 0
    while True:
        has_stale = conn.execute(
            f"SELECT 1 FROM rate_limit_hit {condition} LIMIT 1", params
        ).fetchone()
        if has_stale is None:
            return total
        with db.transaction(conn):
            cursor = conn.execute(
                "DELETE FROM rate_limit_hit WHERE id IN ("
                f"SELECT id FROM rate_limit_hit {condition} LIMIT ?)",
                (*params, batch),
            )
        deleted = cursor.rowcount
        total += deleted
        if deleted < batch:
            return total


def trim_to_max_keys(
    conn: sqlite3.Connection, *, max_keys: int, kinds: tuple[str, ...] | None = None
) -> int:
    """把指定维度的键数压回 ``max_keys`` 以内，返回被淘汰的**键数**（审查 P2-①）。

    与原进程内 ``_evict_overflow_locked`` 同语义：键数超过上限时按「键首次出现
    的先后」淘汰最旧的整个键——``ORDER BY MIN(id)``，因为 ``id`` 自增主键的首次
    出现顺序与 dict 插入序等价（向已有键追加不会改变其插入位置）；同一键在窗口内
    的全部记账行一起删，该键重新从 0 计数。键数未超限时只读不写（不删任何行）。

    读预检（审查修复 P3-3）：先只读计数，未超限直接返回 0、不进 ``BEGIN IMMEDIATE``
    写事务；确需淘汰时再在单事务内复查并删除（调用方单 worker + 进程锁串行，事务内
    复查兜底并发）。

    ``max_keys`` 是调用方策略常量（``routes_email._MAX_RATE_KEYS = 4096``）。
    """
    selected_keys = (
        "SELECT kind, key FROM rate_limit_hit WHERE 1=1"
        + _kind_filter(kinds)
        + " GROUP BY kind, key"
    )
    params = kinds or ()

    def key_count() -> int:
        row = conn.execute(f"SELECT COUNT(*) AS c FROM ({selected_keys})", params).fetchone()
        return int(row["c"])

    if key_count() <= max_keys:
        return 0
    with db.transaction(conn):
        overflow = key_count() - max_keys
        if overflow <= 0:
            return 0
        victims = conn.execute(
            f"{selected_keys} ORDER BY MIN(id) ASC LIMIT ?", (*params, overflow)
        ).fetchall()
        conn.executemany(
            "DELETE FROM rate_limit_hit WHERE kind = ? AND key = ?",
            [(row["kind"], row["key"]) for row in victims],
        )
    return len(victims)


def clear(conn: sqlite3.Connection) -> int:
    """清空账本（**测试辅助**）。账本随测试库隔离；返回删除行数。"""
    with db.transaction(conn):
        cursor = conn.execute("DELETE FROM rate_limit_hit")
    return cursor.rowcount
