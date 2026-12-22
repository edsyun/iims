"""iims_server/dao/host_agent.py — 主机上报通道的 DAO（``host_agent`` 一行一机的令牌与状态）。

三条约定（与 ``host_monitor`` 同源，改这块前先读）：

1. **``scope`` 是第一个位置参数且无默认值**（漏传即 ``TypeError``，而不是静默返回全部数据）；
   **唯一的例外**是 :func:`find_by_token_hash`——鉴权时还不知道项目，它按唯一索引跨项目查，
   且**只回 ``(scope, ip)``**，调用方随后自己造受限 ``Scope``（见 ``web/deps.py``）。
2. **时间戳一律 ``models.now_text()``**（本地时区 + 偏移）：``request_expires_at`` 与 ``now`` 的
   比较是**字符串比较**，两套口径混存会让过期判定悄悄出错。
3. **只存令牌的 sha256**：本模块任何函数都不接受、不返回明文令牌；明文只活在
   ``agent_collect.generate_token`` 的返回值里（一次性，页面刷新即不可再见）。

``host_agent`` 的主键是 ``(scope, ip)``（与 ``host_assets`` 一致，**没有 id 列**）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Sequence

from .. import db
from ..models import now_text
from .host_monitor import insert_metrics_rows
from .scope import Scope

__all__ = [
    "LAST_ERROR_MAX_CHARS",
    "AgentState",
    "ReportConflict",
    "get_agent",
    "find_by_token_hash",
    "upsert_token",
    "restore_token",
    "clear_token",
    "set_heartbeat",
    "set_request",
    "finish_report",
    "list_agents",
    "list_pending",
]

#: ``last_error`` 入库前的截断上限：一条超长多指标错误不该把行撑大（与
#: ``project.schedule_last_error`` 的 500 同口径）。
LAST_ERROR_MAX_CHARS = 500

_COLUMNS = (
    "scope", "ip", "token_hash", "token_created_at", "token_used_at", "agent_version",
    "last_heartbeat_at", "last_report_at", "last_error",
    "request_id", "request_kind", "request_at", "request_expires_at",
)


class ReportConflict(Exception):
    """待采请求不存在 / 不匹配 / 已过期 / 已消费；``str(err)`` 是中文原因（路由映射成 409）。"""


class AgentState:
    """``host_agent`` 的一行。唯一预期构造入口是 :meth:`from_row`（逐列显式取值）。"""

    __slots__ = _COLUMNS

    def __init__(self, **values: str) -> None:
        for name in _COLUMNS:
            setattr(self, name, values[name])

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AgentState":
        return cls(**{name: row[name] or "" for name in _COLUMNS})

    @property
    def pending(self) -> bool:
        """是否挂着未消费的待采请求（页面「待上报」用它）。"""
        return bool(self.request_id)


def _ts(now: datetime | None) -> str:
    return now_text(now)


def get_agent(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> AgentState | None:
    """取一台主机的上报状态；没生成过令牌时返回 ``None``（稀疏，不是错误）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    return AgentState.from_row(row) if row is not None else None


def find_by_token_hash(conn: sqlite3.Connection, token_hash: str) -> AgentState | None:
    """按令牌哈希查一行（**本模块唯一没有 scope 的函数**，理由见模块 docstring）。

    空哈希一律返回 ``None``——否则会命中所有"还没生成令牌"的行（它们的 token_hash 是空串）。

    SQL 里那个 ``token_hash <> ''`` 是**承重的**（不只是防御）：``idx_host_agent_token`` 是
    **部分**唯一索引，而 SQLite 的蕴含证明器不认 ``token_hash = ?`` 能推出 ``token_hash <> ''``
    （实测 ``EXPLAIN QUERY PLAN``：不带这个条件时是 ``SCAN host_agent``，带上才是
    ``SEARCH … USING INDEX idx_host_agent_token``）。所以这个索引既是写约束、也只在这条查询里
    才真的被当查找路径用。
    """
    if not token_hash:
        return None
    row = conn.execute(
        "SELECT * FROM host_agent WHERE token_hash = ? AND token_hash <> ''", (token_hash,)
    ).fetchone()
    return AgentState.from_row(row) if row is not None else None


def upsert_token(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    token_hash: str,
    now: datetime | None = None,
) -> None:
    """写入（或轮换）令牌，并在**同一个事务**里把该主机切到 ``agent`` 方式。

    两个写必须同事务：只写令牌不切方式 ⇒ 服务端永远走 SSH（装了 agent 也没数据）；
    只切方式不写令牌 ⇒ 服务端一直下发没人领的请求（页面永远"待上报"）。
    轮换时清空 ``token_used_at``：那是**旧**令牌的使用痕迹。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO host_agent (scope, ip, token_hash, token_created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(scope, ip) DO UPDATE SET"
            "   token_hash = excluded.token_hash,"
            "   token_created_at = excluded.token_created_at,"
            "   token_used_at = '',"
            "   agent_version = '',"
            "   last_error = ''",
            (project_id, ip, token_hash, ts),
        )
        conn.execute(
            "UPDATE host_assets SET collection_method = 'agent', updated_at = ?"
            " WHERE scope = ? AND ip = ?",
            (ts, project_id, ip),
        )


def restore_token(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    token_hash: str,
    token_created_at: str = "",
    overwrite: bool,
    now: datetime | None = None,
) -> str:
    """配置包导入用的令牌哈希还原（**只写哈希，绝不切采集方式**）；返回写入结果。

    返回值三态：

    - ``"written"``：哈希已写入（新建或轮换）；
    - ``"kept"``：没写——本地行已有**同一个**哈希（幂等重导，保留 ``token_used_at``
      等运行时痕迹），或 ``overwrite=False``（merge）且本地已有非空令牌（merge 只填空、
      绝不覆盖本地能用的令牌）；
    - ``"conflict"``：该哈希已被**别的** ``(scope, ip)`` 占用（同一包导两次成了两个新项目
      的边缘场景）。``idx_host_agent_token`` 是全表部分唯一索引，硬写会撞
      ``IntegrityError`` 把整轮导入打挂，所以先查后写跳过它，由调用方计数并提示。

    与 :func:`upsert_token` 的两处刻意差异：

    1. **不动 ``collection_method``**——包内主机条目自带该字段，``host_dao.replace_assets``
       已经按包写入；这里再切一次会出现两个权威。
    2. **接受包里的 ``token_created_at``**（主机详情页"令牌创建于"的显示连续性）；
       包里没有时回落到导入时刻。

    本模块"只存 sha256"的约定不变：入参就是哈希，没有明文形态。
    """
    scope.require(project_id)
    if not token_hash:
        return "kept"
    with db.composable_transaction(conn):
        owner = find_by_token_hash(conn, token_hash)
        if owner is not None and (owner.scope, owner.ip) != (project_id, ip):
            return "conflict"
        existing = get_agent(scope, conn, project_id, ip)
        if existing is not None and existing.token_hash == token_hash:
            return "kept"          # 幂等重导：哈希没变就别碰行，保住 token_used_at 等痕迹
        if existing is not None and existing.token_hash and not overwrite:
            return "kept"          # merge 只填空：本地已有令牌（哪怕与包不同）一律保留
        ts = _ts(now)
        conn.execute(
            "INSERT INTO host_agent (scope, ip, token_hash, token_created_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(scope, ip) DO UPDATE SET"
            "   token_hash = excluded.token_hash,"
            "   token_created_at = excluded.token_created_at,"
            "   token_used_at = '',"
            "   agent_version = '',"
            "   last_error = ''",
            (project_id, ip, token_hash, token_created_at or ts),
        )
    return "written"


def clear_token(scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str) -> bool:
    """吊销令牌，并把采集方式**切回 ssh**（同一事务）。返回是否命中一行。

    为什么吊销必须同时切回 SSH：留着 ``agent`` 方式而没人能上报，服务端会一直下发请求，
    页面上那台机器永远显示「待上报」——一个查不出原因的僵状态。
    """
    scope.require(project_id)
    ts = _ts(now=None)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET token_hash = '', token_used_at = '',"
            " request_id = '', request_kind = '', request_at = '', request_expires_at = ''"
            " WHERE scope = ? AND ip = ? AND token_hash <> ''",
            (project_id, ip),
        )
        if cur.rowcount:
            conn.execute(
                "UPDATE host_assets SET collection_method = 'ssh', updated_at = ?"
                " WHERE scope = ? AND ip = ?",
                (ts, project_id, ip),
            )
    return cur.rowcount > 0


def set_heartbeat(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    agent_version: str,
    now: datetime | None = None,
) -> None:
    """写心跳（**一次三个字段**）：高频道调用，拆成多次 DAO 调用就是多个事务。"""
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        conn.execute(
            "UPDATE host_agent SET last_heartbeat_at = ?, agent_version = ?, token_used_at = ?"
            " WHERE scope = ? AND ip = ?",
            (ts, agent_version, ts, project_id, ip),
        )


def set_request(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    request_id: str,
    kind: str,
    expires_at: str,
    now: datetime | None = None,
) -> bool:
    """写入单槽待采请求（**总是覆盖**旧的）。返回是否命中一行。

    ``token_hash <> ''`` 是承重条件：**没生成过令牌的行写不进去**，
    于是"方式被改成 agent 但没发令牌"这种半配置状态不会被下发（下发也没人领）。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET request_id = ?, request_kind = ?, request_at = ?,"
            " request_expires_at = ?"
            " WHERE scope = ? AND ip = ? AND token_hash <> ''",
            (request_id, kind, ts, expires_at, project_id, ip),
        )
    return cur.rowcount > 0


def finish_report(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    request_id: str,
    metrics: Sequence[tuple[str, float | None, str | None]],
    error: str,
    now: datetime | None = None,
) -> int:
    """**原子地**消费待采请求并写入指标；返回写入的指标条数。

    为什么必须原子：``host_metrics`` **没有唯一索引**兜底，如果"写指标"与"清请求"分成两个事务，
    进程在中间挂掉时主机重试会把同一轮指标**再灌一遍**（图表同一时刻两条）。
    守卫是一条**条件 UPDATE**：``request_id`` 与过期时间都对得上才动；``rowcount == 0``
    ⇒ 抛 :class:`ReportConflict`，事务随即回滚，**指标一条都没写**。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cur = conn.execute(
            "UPDATE host_agent SET request_id = '', request_kind = '', request_at = '',"
            " request_expires_at = '', last_report_at = ?, last_error = ?, token_used_at = ?"
            " WHERE scope = ? AND ip = ? AND request_id = ? AND request_expires_at > ?",
            (ts, (error or "")[:LAST_ERROR_MAX_CHARS], ts, project_id, ip, request_id, ts),
        )
        if cur.rowcount == 0:
            raise ReportConflict("该采集请求不存在、已过期或已被受理：请等下一次心跳重新领取")
        insert_metrics_rows(conn, project_id, ip, metrics, ts)
    return len(metrics)


def list_agents(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[AgentState]:
    """本项目全部上报状态（页面列表用；没生成过令牌的主机不在里面）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? ORDER BY ip", (project_id,)
    ).fetchall()
    return [AgentState.from_row(row) for row in rows]


def list_pending(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[AgentState]:
    """本项目**未消费**的待采请求（采集页「待上报」与项目页摘要用它）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? AND request_id <> '' ORDER BY ip",
        (project_id,),
    ).fetchall()
    return [AgentState.from_row(row) for row in rows]
