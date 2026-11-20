# iims_server/dao/sync_check.py
"""数据同步对账（迁移 0033）的读写：`sync_pair` 链路配置 + 对账轮次与表级明细。

scope 约定与其它 DAO 同款：项目作用域查询 **scope 第一参数、无默认值**（漏传即
TypeError，tests/test_server_memberships.py 自动扫描本模块）。

四条一直要守住的约定：

1. **目标库口令只存密文**（AAD 绑 slug，``record_id`` = 链路行 id）：行 id 先算出来
   再加密（``db_instance`` 同款——AAD 的 record_id 必须在加密前确定，所以主键用
   uuid hex 而不是 AUTOINCREMENT）；``update`` 的 ``target_password=None`` =
   该列不进 SET（"留空不修改"），``""`` = 显式清空。读接口只返回 ``password_enc``，
   **没有任何"顺手解密"的读函数**（解密只发生在连库那一刻）。
2. **链路删除不带走历史轮次**：``sync_check_run.pair_id`` 刻意无外键（与
   ``ops_todo.last_run_id`` 同款取舍），run 行冗余 ``pair_name``——链路删除后
   历史轮次仍可追溯。两表都是追加型，已登记 `retention`（漏登记就是只增不减）。
3. **`tables_json` 只由本模块序列化**：结构校验在领域层（`sync_check.parse_tables_text`），
   本模块只保证"存进去的结构体 round-trip 一致"；读到的坏 JSON 折成空清单并留给
   跑批时的"无可对账表"文案，不在 DAO 层静默修复。
4. **project 表的第四组调度列**（``sync_check_enabled`` / ``sync_check_time`` /
   ``sync_check_last_run_at`` / ``sync_check_last_error``）：与采集/巡检/周报/接口跑批
   各记各的（AGENTS §4.4）；``set_project_state`` 是调度器/编排层共用写回，
   "尝试后总是写 run_at"，项目被删时静默 no-op。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Sequence

from .. import db, secretstore
from ..models import now_text
from .projects import ProjectNotFoundError, SCHEDULE_TIME_RE
from .scope import Scope

__all__ = [
    "DuplicateSyncPairError",
    "PairNotFoundError",
    "SyncPair",
    "create_pair",
    "update_pair",
    "delete_pair",
    "list_pairs",
    "get_pair",
    "list_enabled_pairs",
    "insert_run",
    "finish_run",
    "insert_table_results",
    "list_results",
    "list_recent_runs",
    "latest_run_by_pair",
    "latest_run_any",
    "get_run",
    "list_sync_check_projects",
    "set_project_config",
    "set_project_state",
    "project_state_view",
]


class DuplicateSyncPairError(Exception):
    """同一项目里已有同名同步链路（``UNIQUE (scope, name)``）。"""


class PairNotFoundError(PermissionError):
    """同步链路不存在（或不在可见范围内）。刻意继承 ``PermissionError``：
    与"项目不存在"一致地走路由层"越权 → 404"通道，没有存在性 oracle。"""


# 与 `dao/projects.py` 的同名函数一字不差（入库值最多 501 字）。刻意各自保留一份：
# 跨 DAO 模块 import 私有助手会让"改 projects 顺手影响 sync_check"（instances.py 同款决定）。
_MAX_ERROR_CHARS = 500


def _truncate_error(text: str) -> str:
    if len(text) <= _MAX_ERROR_CHARS:
        return text
    return text[:_MAX_ERROR_CHARS] + "…"


@dataclass(frozen=True)
class SyncPair:
    """一条同步链路（`sync_pair` 表一行）；目标库口令在库里只存密文。

    ⚠️ ``project_id`` 存的是 **slug**（FK → ``project(slug)``），不是 uuid。
    ``tables`` 是解析后的表清单（list[dict]，结构见模块 docstring 与领域层）。
    """

    id: str
    project_id: str  # slug，不是 Project.project_id
    name: str
    source_instance_id: str
    source_database: str
    target_host: str
    target_port: int
    target_user: str
    #: ``repr=False``：密文与密码同一条硬边界。``""`` 表示"未设置"。
    password_enc: str = field(default="", repr=False)
    target_database: str = ""
    tables: tuple[dict[str, Any], ...] = ()
    enabled: bool = True
    created_at: str = ""
    updated_at: str = ""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "SyncPair":
        try:
            tables = json.loads(row["tables_json"] or "[]")
        except (TypeError, ValueError):
            tables = []
        if not isinstance(tables, list):
            tables = []
        return cls(
            id=row["id"],
            project_id=row["scope"],
            name=row["name"],
            source_instance_id=row["source_instance_id"] or "",
            source_database=row["source_database"] or "",
            target_host=row["target_host"] or "",
            target_port=int(row["target_port"] or 3306),
            target_user=row["target_user"] or "",
            password_enc=row["target_password_enc"] or "",
            target_database=row["target_database"] or "",
            tables=tuple(item for item in tables if isinstance(item, dict)),
            enabled=bool(row["enabled"]),
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


# ---------- 内部助手 ----------

def _fetch(conn: sqlite3.Connection, project_id: str, pair_id: str) -> sqlite3.Row | None:
    """按 (项目, id) 取行：``id`` 是全局主键，**必须**同时按 project 过滤（IDOR，见
    `dao/instances.py` 约定 2）。"""
    return conn.execute(
        "SELECT * FROM sync_pair WHERE scope = ? AND id = ?", (project_id, pair_id)
    ).fetchone()


def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")


def _encrypt(password: str, master_key: bytes, pair_id: str, project_id: str) -> str:
    return secretstore.encrypt_secret(
        password, master_key, record_id=pair_id, project_id=project_id
    )


# ---------- 链路配置 ----------

def create_pair(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    source_instance_id: str,
    source_database: str,
    target_host: str,
    target_port: int,
    target_user: str,
    target_password: str,
    target_database: str,
    tables: Sequence[dict[str, Any]],
    enabled: bool,
    master_key: bytes,
    now: datetime | None = None,
) -> SyncPair:
    """新增一条同步链路；重名 → `DuplicateSyncPairError`，项目不存在 → `ProjectNotFoundError`。

    ``target_password`` 是**明文**，只存在于本次调用的内存里：行 id 先算出来，
    再用它当 AAD 的 ``record_id`` 加密；空串按"未设置"落库为 ``""``。
    """
    scope.require(project_id)
    pair_id = uuid.uuid4().hex
    ts = now_text(now)
    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO sync_pair"
                "(id, scope, name, source_instance_id, source_database, target_host,"
                " target_port, target_user, target_password_enc, target_database,"
                " tables_json, enabled, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    pair_id,
                    project_id,
                    name,
                    source_instance_id,
                    source_database,
                    target_host,
                    int(target_port),
                    target_user,
                    _encrypt(target_password, master_key, pair_id, project_id),
                    target_database,
                    json.dumps(list(tables), ensure_ascii=False),
                    1 if enabled else 0,
                    ts,
                    ts,
                ),
            )
            row = _fetch(conn, project_id, pair_id)
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise DuplicateSyncPairError(f"同名同步链路已存在：{name}") from exc
        if "FOREIGN KEY" in str(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return SyncPair.from_row(row)


def update_pair(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    pair_id: str,
    *,
    name: str,
    source_instance_id: str,
    source_database: str,
    target_host: str,
    target_port: int,
    target_user: str,
    target_password: str | None,
    target_database: str,
    tables: Sequence[dict[str, Any]],
    enabled: bool,
    master_key: bytes,
    now: datetime | None = None,
) -> SyncPair:
    """整体覆盖一条链路；``id`` / ``created_at`` 永不变。

    ``target_password`` 三态与 `db_instance.update` 同款：``None`` → 不修改
    （密文逐字节不变）；``""`` → 显式清空；非空 → 用**既有行 id** 重新加密。
    """
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        row = _fetch(conn, project_id, pair_id)
        if row is None:
            raise PairNotFoundError(f"同步链路不存在：{pair_id}")
        password_enc = (
            None if target_password is None
            else _encrypt(target_password, master_key, pair_id, project_id)
        )
        conn.execute(
            "UPDATE sync_pair SET name=?, source_instance_id=?, source_database=?,"
            " target_host=?, target_port=?, target_user=?, target_database=?,"
            " tables_json=?, enabled=?, updated_at=? WHERE scope=? AND id=?",
            (
                name,
                source_instance_id,
                source_database,
                target_host,
                int(target_port),
                target_user,
                target_database,
                json.dumps(list(tables), ensure_ascii=False),
                1 if enabled else 0,
                ts,
                project_id,
                pair_id,
            ),
        )
        if password_enc is not None:
            conn.execute(
                "UPDATE sync_pair SET target_password_enc=? WHERE scope=? AND id=?",
                (password_enc, project_id, pair_id),
            )
        row = _fetch(conn, project_id, pair_id)
    return SyncPair.from_row(row)


def delete_pair(scope: Scope, conn: sqlite3.Connection, project_id: str, pair_id: str) -> str:
    """删除一条链路，返回被删的 ``name``（审计用）；历史轮次**保留**（约定 2）。

    未命中（不存在/越权）→ `PairNotFoundError`——删除按钮对"已被并发删掉"的链路
    给 flash 而不是静默 303（与 targets 的删除口径不同：链路配置是低频动作，响亮更好）。
    """
    scope.require(project_id)
    with db.transaction(conn):
        row = _fetch(conn, project_id, pair_id)
        if row is None:
            raise PairNotFoundError(f"同步链路不存在：{pair_id}")
        conn.execute("DELETE FROM sync_pair WHERE scope = ? AND id = ?", (project_id, pair_id))
    return str(row["name"])


def list_pairs(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[SyncPair]:
    """项目的全部同步链路（按名称升序）。只返回密文；没有解密参数。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM sync_pair WHERE scope = ? ORDER BY name", (project_id,)
    ).fetchall()
    return [SyncPair.from_row(row) for row in rows]


def get_pair(scope: Scope, conn: sqlite3.Connection, project_id: str, pair_id: str) -> SyncPair | None:
    """按 (项目, id) 取一条；越权抛 ``PermissionError``，不受限时不存在返回 ``None``。"""
    scope.require(project_id)
    row = _fetch(conn, project_id, pair_id)
    return SyncPair.from_row(row) if row is not None else None


def list_enabled_pairs(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[SyncPair]:
    """跑批用的启用链路子集。"""
    return [pair for pair in list_pairs(scope, conn, project_id) if pair.enabled]


# ---------- 对账轮次与表级明细 ----------

def insert_run(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    pair_id: str,
    pair_name: str,
    day: str,
    trigger_kind: str,
    now: datetime | None = None,
) -> int:
    """开一轮对账（status='running'），返回 run id。``trigger_kind`` ∈ {scheduled, manual}。"""
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO sync_check_run"
            "(scope, pair_id, pair_name, day, sync_check_trigger, started_at, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (project_id, pair_id, pair_name, day, trigger_kind, ts, ts),
        )
    return int(cursor.lastrowid or 0)


def insert_table_results(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    rows: Sequence[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> int:
    """写入一轮的表级明细（先清后写：同一 run 重跑同表集合不产生重复行）。"""
    scope.require(project_id)
    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM sync_check_table_result WHERE scope=? AND run_id=?",
            (project_id, int(run_id)),
        )
        for row in rows:
            conn.execute(
                "INSERT INTO sync_check_table_result"
                "(scope, run_id, table_name, source_rows, target_rows, row_diff,"
                " source_window_rows, target_window_rows, source_checksum, target_checksum,"
                " checksum_match, source_watermark, target_watermark, watermark_lag_seconds,"
                " excluded_columns, verdict, message, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    int(run_id),
                    str(row.get("table_name") or ""),
                    row.get("source_rows"),
                    row.get("target_rows"),
                    row.get("row_diff"),
                    row.get("source_window_rows"),
                    row.get("target_window_rows"),
                    str(row.get("source_checksum") or ""),
                    str(row.get("target_checksum") or ""),
                    row.get("checksum_match"),
                    str(row.get("source_watermark") or ""),
                    str(row.get("target_watermark") or ""),
                    row.get("watermark_lag_seconds"),
                    str(row.get("excluded_columns") or ""),
                    str(row.get("verdict") or "unknown"),
                    str(row.get("message") or ""),
                    ts,
                ),
            )
    return len(rows)


def finish_run(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    *,
    status: str,
    table_total: int = 0,
    table_fail: int = 0,
    table_warn: int = 0,
    error: str = "",
    now: datetime | None = None,
) -> None:
    """收尾一轮：status ∈ {ok, fail, error}；``error`` 只在链路级失败（无法对账）时非空。"""
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE sync_check_run SET finished_at=?, status=?, table_total=?,"
            " table_fail=?, table_warn=?, error=? WHERE scope=? AND id=?",
            (
                now_text(now),
                status,
                int(table_total),
                int(table_fail),
                int(table_warn),
                _truncate_error(error),
                project_id,
                int(run_id),
            ),
        )


def list_results(scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int) -> list[sqlite3.Row]:
    """一轮的表级明细（按表名升序）。"""
    scope.require(project_id)
    return list(
        conn.execute(
            "SELECT * FROM sync_check_table_result WHERE scope=? AND run_id=?"
            " ORDER BY table_name",
            (project_id, int(run_id)),
        ).fetchall()
    )


def list_recent_runs(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    limit: int = 30,
    day: int | None = None,
) -> list[sqlite3.Row]:
    """最近的轮次（跨链路，新→旧；链路删除后行仍在，pair_name 冗余列保证可读）。

    ``day``（可选）= 按**对账目标日**（YYYYMMDD）过滤——页面按日期筛选查看时用；
    None = 不过滤。目标日是跑批写入的业务日期（对账哪天的数据），比 started_at
    更符合"看那天的对账"的语义。
    """
    scope.require(project_id)
    if day is None:
        return list(
            conn.execute(
                "SELECT * FROM sync_check_run WHERE scope=? ORDER BY id DESC LIMIT ?",
                (project_id, int(limit)),
            ).fetchall()
        )
    return list(
        conn.execute(
            "SELECT * FROM sync_check_run WHERE scope=? AND day=? ORDER BY id DESC LIMIT ?",
            (project_id, int(day), int(limit)),
        ).fetchall()
    )


def get_run(scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int) -> sqlite3.Row | None:
    scope.require(project_id)
    return conn.execute(
        "SELECT * FROM sync_check_run WHERE scope=? AND id=?",
        (project_id, int(run_id)),
    ).fetchone()


def latest_run_by_pair(scope: Scope, conn: sqlite3.Connection, project_id: str, pair_id: str) -> sqlite3.Row | None:
    scope.require(project_id)
    return conn.execute(
        "SELECT * FROM sync_check_run WHERE scope=? AND pair_id=? ORDER BY id DESC LIMIT 1",
        (project_id, pair_id),
    ).fetchone()


def latest_run_any(scope: Scope, conn: sqlite3.Connection, project_id: str) -> sqlite3.Row | None:
    """整个项目最近一轮（页面默认展示用；没有任何轮次返回 None）。"""
    scope.require(project_id)
    return conn.execute(
        "SELECT * FROM sync_check_run WHERE scope=? ORDER BY id DESC LIMIT 1",
        (project_id,),
    ).fetchone()


# ---------- 项目级调度配置（第四组，AGENTS §4.4） ----------

def list_sync_check_projects(scope: Scope, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """对账**跑批**的候选行（调度器用，``INTERNAL`` scope 调用）：

    候选 = 项目启用 ∧ 对账启用 ∧ 至少一条**启用**的链路——没有链路的项目不是候选
    （也不写 last_error，否则纯巡检项目会被记一条"失败"噪音；与
    `list_api_daily_candidates` 同一收口）。
    """
    base = (
        "SELECT DISTINCT p.slug AS slug, p.sync_check_time AS sync_check_time,"
        " p.sync_check_last_run_at AS sync_check_last_run_at"
        " FROM project p JOIN sync_pair s ON s.scope = p.slug AND s.enabled = 1"
        " WHERE p.enabled = 1 AND p.sync_check_enabled = 1"
    )
    ids = scope.visible_ids()
    if ids is None:
        return list(conn.execute(base + " ORDER BY p.slug").fetchall())
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return list(
        conn.execute(f"{base} AND p.slug IN ({marks}) ORDER BY p.slug", tuple(sorted(ids))).fetchall()
    )


def set_project_config(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    enabled: bool,
    time: str,
    now: datetime | None = None,
) -> None:
    """写「数据对账」的开关与时刻（用户动作，路由层记审计）。

    ``time`` 匹配 ``SCHEDULE_TIME_RE``（与定时采集/周报共用同一份时刻格式）——
    **在 DAO 再挡一次**（路由层也挡）：坏值落库的表现是"开关开着但永远不跑"，最难查。
    """
    scope.require(project_id)
    if not SCHEDULE_TIME_RE.match(time or ""):
        raise ValueError(f"时刻格式必须是 HH:MM（24 小时制）：{time!r}")
    with db.transaction(conn):
        _require_project(conn, project_id)
        conn.execute(
            "UPDATE project SET sync_check_enabled=?, sync_check_time=?, updated_at=?"
            " WHERE slug=?",
            (1 if enabled else 0, time, now_text(now), project_id),
        )


def set_project_state(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    error: str = "",
    now: datetime | None = None,
) -> None:
    """写回**上一次对账跑批**的结果（调度器/编排层共用，不记审计）。

    与 `set_weekly_report_state` 同一口径：``run_at`` 在**尝试后总是写入**（含失败）；
    ``error`` 只在**执行失败**（链路连不上/密钥不可读等"无法对账"）时非空——
    "发现差异"（fail）是 finding 不是执行失败，走通知与页面，不进这列；
    项目在两轮之间被删掉时静默 no-op、绝不抛。
    """
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET sync_check_last_run_at=?, sync_check_last_error=?"
            " WHERE slug=?",
            (now_text(now), _truncate_error(error), project_id),
        )


def project_state_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """对账调度配置 + 上次跑批结果的视图（页面用）：空 error = 上次尝试没有执行失败。

    **绝不返回任何密文**（本视图来自 project 表，天然无密文列）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT sync_check_enabled, sync_check_time, sync_check_last_run_at,"
        " sync_check_last_error FROM project WHERE slug=?",
        (project_id,),
    ).fetchone()
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return {
        "enabled": bool(row["sync_check_enabled"]),
        "time": row["sync_check_time"] or "03:30",
        "last_run_at": row["sync_check_last_run_at"] or "",
        "last_error": row["sync_check_last_error"] or "",
    }
