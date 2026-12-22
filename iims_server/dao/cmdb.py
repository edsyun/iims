# iims_server/dao/cmdb.py
"""CMDB 资产台账 DAO：`cmdb_asset` / `cmdb_relation` 两张表的读写入口。

**行级防线**：带 scope 的函数把 ``scope`` 放在**第一个位置参数且无默认值**（防线 1，
`tests/test_server_memberships.py` 的通用守卫按包遍历自动覆盖本模块）。

**审计 object_id 语义**（`dao/audit.py` 第 3 条约定，新增 object_type 必须同时定义）：

- ``cmdb_asset`` → 台账行自己的 ``id``（uuid4().hex，**与源表 id 无关**）；
- ``cmdb_relation`` → ``from_id``（关系方向的主语，to 在 detail 里）。

**弱引用边界**：台账行对六类源资产是弱引用（`asset_key` 语义分型见
`cmdb_ledger.ASSET_TYPES`，全仓唯一实现）；本 DAO **不知道**源表的存在——同步、
悬空检测、名称解析全在 `cmdb_ledger.py` 装配层，谁都不许在这里偷偷 join 源表。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from .. import db
from ..models import now_text
from .scope import Scope

__all__ = [
    "ASSET_TYPES",
    "CRITICALITIES",
    "REL_KINDS",
    "CmdbAsset",
    "CmdbRelation",
    "list_assets",
    "get_asset",
    "create_asset",
    "create_assets",
    "update_asset",
    "delete_asset",
    "count_for_project",
    "list_relations",
    "create_relation",
    "delete_relation",
]

#: 资产类型闭集（CHECK 约束同款）；键语义分型（host=ip、其余=源表 id）的唯一权威在
#: `cmdb_ledger.ASSET_TYPES`，这里只管"哪些类型合法"。
ASSET_TYPES: tuple[str, ...] = (
    "http_target",
    "db_instance",
    "host",
    "flink_link",
    "rocketmq_cluster",
    "k8s_cluster",
)

#: 重要性闭集（CHECK 约束同款）。展示用中文名在 `web.routes_cmdb.CRITICALITY_LABELS`
#: （模板层职责），这里只管合法性。
CRITICALITIES: tuple[str, ...] = ("low", "normal", "high", "critical")

#: 关系类型闭集（CHECK 约束同款）：部署在（应用→主机）/ 连接（应用→数据库）/ 依赖（泛化）。
REL_KINDS: tuple[str, ...] = ("deployed_on", "connects_to", "depends_on")

_REL_KIND_LABELS: dict[str, str] = {
    "deployed_on": "部署在",
    "connects_to": "连接",
    "depends_on": "依赖",
}


def rel_kind_label(kind: str) -> str:
    """关系类型的中文名；未知码原样返回（与 audit.action_label 同一宽容策略）。"""
    return _REL_KIND_LABELS.get(kind, kind)


@dataclass(frozen=True)
class CmdbAsset:
    """一行台账（`cmdb_asset` 表一行）。**不含**资产名称——名称现算（装配层职责）。"""

    id: str
    scope: str
    asset_type: str
    asset_key: str
    environment: str
    owner: str
    department: str
    criticality: str
    note: str
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "CmdbAsset":
        return cls(
            id=row["id"],
            scope=row["scope"],
            asset_type=row["asset_type"],
            asset_key=row["asset_key"],
            environment=row["environment"] or "",
            owner=row["owner"] or "",
            department=row["department"] or "",
            criticality=row["criticality"] or "normal",
            note=row["note"] or "",
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
        )


@dataclass(frozen=True)
class CmdbRelation:
    """一条有向关系（`cmdb_relation` 表一行）：``from`` 依赖 ``to``。"""

    scope: str
    from_id: str
    to_id: str
    rel_kind: str
    note: str
    created_at: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "CmdbRelation":
        return cls(
            scope=row["scope"],
            from_id=row["from_id"],
            to_id=row["to_id"],
            rel_kind=row["rel_kind"],
            note=row["note"] or "",
            created_at=row["created_at"] or "",
        )


def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    """项目必须已存在：DAO 层给中文报错，不让裸 FK 错误漏到页面（targets/instances 同款）。"""
    row = conn.execute(
        "SELECT slug FROM project WHERE slug = ?", (project_id,)
    ).fetchone()
    if row is None:
        raise PermissionError(f"项目不存在：{project_id}")


def _check_criticality(criticality: str) -> None:
    if criticality not in CRITICALITIES:
        raise ValueError(
            f"重要性必须是 {'/'.join(CRITICALITIES)} 之一：{criticality}"
        )


# ---------- 读 ----------


def list_assets(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> list[CmdbAsset]:
    """项目的全部台账行（含悬空行——悬空与否是装配层现算的结论，DAO 不判定）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM cmdb_asset WHERE scope = ? ORDER BY asset_type, asset_key",
        (project_id,),
    ).fetchall()
    return [CmdbAsset.from_row(row) for row in rows]


def get_asset(
    scope: Scope, conn: sqlite3.Connection, project_id: str, asset_id: str
) -> CmdbAsset | None:
    """按台账行 id 取一行；不存在返回 ``None``（越权由 scope.require 先拦成 PermissionError）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM cmdb_asset WHERE scope = ? AND id = ?", (project_id, asset_id)
    ).fetchone()
    return CmdbAsset.from_row(row) if row else None


def count_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> int:
    """项目的台账行数（首页 KPI「纳管资产」卡用，P1 接线）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM cmdb_asset WHERE scope = ?", (project_id,)
    ).fetchone()
    return int(row["c"])


# ---------- 写（台账行） ----------


def create_assets(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    entries: Sequence[Mapping[str, str]],
    *,
    now: datetime | None = None,
) -> int:
    """批量补缺建台账行（同步的唯一写入口）。

    ``entries`` 每项至少带 ``asset_type`` / ``asset_key``，可选 ``environment``（host
    同步预填采集侧环境的通道）。**调用方（cmdb_ledger）必须先算好缺失集**——重复键在
    这里是程序 bug，``IntegrityError`` 原样穿出，不做静默去重（同步幂等性由
    `tests/test_server_cmdb_ledger.py` 钉住）。
    """
    scope.require(project_id)
    ts = now_text(now)
    count = 0
    with db.transaction(conn):
        _require_project(conn, project_id)
        for entry in entries:
            asset_type = entry["asset_type"]
            asset_key = entry["asset_key"]
            if asset_type not in ASSET_TYPES:
                raise ValueError(f"未知资产类型：{asset_type}")
            if not asset_key:
                raise ValueError(f"资产键不能为空：{asset_type}")
            conn.execute(
                "INSERT INTO cmdb_asset (scope, id, asset_type, asset_key, environment,"
                " owner, department, criticality, note, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    project_id,
                    uuid.uuid4().hex,
                    asset_type,
                    asset_key,
                    entry.get("environment") or "",
                    entry.get("owner") or "",
                    entry.get("department") or "",
                    "normal",
                    entry.get("note") or "",
                    ts,
                    ts,
                ),
            )
            count += 1
    return count


def _find_by_key(
    scope: Scope, conn: sqlite3.Connection, project_id: str, asset_type: str, asset_key: str
) -> CmdbAsset | None:
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM cmdb_asset WHERE scope = ? AND asset_type = ? AND asset_key = ?",
        (project_id, asset_type, asset_key),
    ).fetchone()
    return CmdbAsset.from_row(row) if row else None


def create_asset(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    asset_type: str,
    asset_key: str,
    environment: str = "",
    now: datetime | None = None,
) -> CmdbAsset:
    """单条建台账行（测试与将来手工登记入口；业务同步走 `create_assets`）。"""
    if asset_type not in ASSET_TYPES:
        raise ValueError(f"未知资产类型：{asset_type}")
    try:
        create_assets(
            scope, conn, project_id,
            [{"asset_type": asset_type, "asset_key": asset_key, "environment": environment}],
            now=now,
        )
    except sqlite3.IntegrityError as exc:
        # 单条入口给中文报错（设计 §9）；批量入口（create_assets）的重复键是
        # 同步程序 bug，保持 IntegrityError 原样穿出、响亮失败。
        raise ValueError(f"该资产已在台账中：{asset_type}/{asset_key}") from exc
    asset = _find_by_key(scope, conn, project_id, asset_type, asset_key)
    if asset is None:
        raise RuntimeError(f"台账行写入后读取失败：{asset_type}/{asset_key}")
    return asset


def update_asset(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    asset_id: str,
    *,
    environment: str,
    owner: str,
    department: str,
    criticality: str,
    note: str,
    now: datetime | None = None,
) -> CmdbAsset:
    """更新台账元数据（五个字段全量写——表单本来就五个一起提交）。"""
    scope.require(project_id)
    _check_criticality(criticality)
    ts = now_text(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE cmdb_asset SET environment = ?, owner = ?, department = ?,"
            " criticality = ?, note = ?, updated_at = ?"
            " WHERE scope = ? AND id = ?",
            (environment, owner, department, criticality, note, ts, project_id, asset_id),
        )
        if cursor.rowcount == 0:
            raise ValueError(f"台账行不存在：{asset_id}")
    asset = get_asset(scope, conn, project_id, asset_id)
    if asset is None:
        raise RuntimeError(f"台账行更新后读取失败：{asset_id}")
    return asset


def delete_asset(
    scope: Scope, conn: sqlite3.Connection, project_id: str, asset_id: str
) -> CmdbAsset | None:
    """删除台账行（关系随复合外键级联清）；返回被删的行（审计用），不存在返回 ``None``。"""
    scope.require(project_id)
    existing = get_asset(scope, conn, project_id, asset_id)
    if existing is None:
        return None
    with db.transaction(conn):
        conn.execute(
            "DELETE FROM cmdb_asset WHERE scope = ? AND id = ?", (project_id, asset_id)
        )
    return existing


# ---------- 关系 ----------


def list_relations(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> list[CmdbRelation]:
    """项目的全部关系（出入方向由装配层按 asset_id 分拣）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM cmdb_relation WHERE scope = ?"
        " ORDER BY from_id, rel_kind, to_id",
        (project_id,),
    ).fetchall()
    return [CmdbRelation.from_row(row) for row in rows]


def create_relation(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    from_id: str,
    to_id: str,
    rel_kind: str,
    note: str = "",
    now: datetime | None = None,
) -> CmdbRelation:
    """建一条有向关系；非法组合给中文 ``ValueError``（路由层原地回显）。"""
    scope.require(project_id)
    if rel_kind not in REL_KINDS:
        raise ValueError(f"关系类型必须是 {'/'.join(REL_KINDS)} 之一：{rel_kind}")
    if from_id == to_id:
        raise ValueError("关系的两端不能是同一资产")
    ts = now_text(now)
    with db.transaction(conn):
        for asset_id, role in ((from_id, "依赖方"), (to_id, "被依赖方")):
            exists = conn.execute(
                "SELECT 1 FROM cmdb_asset WHERE scope = ? AND id = ?",
                (project_id, asset_id),
            ).fetchone()
            if exists is None:
                raise ValueError(f"{role}的资产不在台账中：{asset_id}")
        try:
            conn.execute(
                "INSERT INTO cmdb_relation (scope, from_id, to_id, rel_kind, note, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (project_id, from_id, to_id, rel_kind, note.strip(), ts),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(
                f"这条关系已存在：{from_id} -{rel_kind}-> {to_id}"
            ) from exc
    return CmdbRelation(
        scope=project_id, from_id=from_id, to_id=to_id, rel_kind=rel_kind,
        note=note.strip(), created_at=ts,
    )


def delete_relation(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    from_id: str,
    to_id: str,
    rel_kind: str,
) -> bool:
    """删除一条关系；返回是否真的删了（审计只在删除成功时落）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM cmdb_relation WHERE scope = ? AND from_id = ?"
            " AND to_id = ? AND rel_kind = ?",
            (project_id, from_id, to_id, rel_kind),
        )
    return cursor.rowcount > 0
