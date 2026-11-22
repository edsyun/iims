# iims_server/cmdb_ledger.py
"""CMDB 资产台账的装配层：类型注册表（**唯一实现**）+ 同步补缺 + 展示装配。

为什么要有这个模块（设计见 `docs/designs/2026-11-12-cmdb-asset-management-design.md` §2/§3）：

1. **`asset_key` 的语义分型**（`host` 存 ip、其余五类存源表 `id`）是本功能最容易走错的
   地方——它只在 `ASSET_SOURCES` 这里写一份，同步、装配、校验三方共用，谁都不许
   另写一份 if/else（同「`COLLECTION_COMMANDS` 是指标清单唯一权威」的纪律）；
2. **名称与一切结论现算不落库**：台账行不存资产名称，列表 / 详情 / API 的名称、启停、
   悬空标记全部在读六类源表的当场解析（AGENTS.md §4.2「结论一律现算」同一纪律）；
3. **同步只补缺**：对既有台账行一个字段都不碰（用户填的元数据是用户的数据），
   悬空行绝不自动删——现算标记 + 显式清理。

本模块是服务端模块，**不进** `iims_server/core`（core 不许知道服务端表）；对六类源表
只读不写（`dao/cmdb.py` 是台账自己的 DAO，同样不知道源表存在）。
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

from .dao import cmdb as cmdb_dao
from .dao import flink_links as flink_dao
from .dao import host_monitor as host_dao
from .dao import instances as instances_dao
from .dao import k8s_clusters as k8s_dao
from .dao import rocketmq_clusters as rocketmq_dao
from .dao import targets as targets_dao
from .dao.scope import Scope

__all__ = [
    "ASSET_SOURCES",
    "TYPE_LABELS",
    "CRITICALITY_LABELS",
    "sync_from_sources",
    "build_ledger_view",
    "filter_rows",
    "build_asset_view",
    "sort_rows",
]

#: 重要性中文名（页面展示用；合法闭集的唯一来源是 `dao.cmdb.CRITICALITIES`）。
CRITICALITY_LABELS: dict[str, str] = {
    "low": "低",
    "normal": "普通",
    "high": "重要",
    "critical": "核心",
}


@dataclass(frozen=True)
class AssetSource:
    """一类源资产的适配器：怎么取数、键是什么、名称怎么解析。

    ``env_fn`` 只有 host 有（同步**首次创建**台账行时把采集侧环境预填一次作初始值，
    此后两处独立、互不回写——设计 §3.3）。
    """

    type_code: str
    label: str
    #: 台账 → 源配置页的跳转尾段（拼在 /projects/{project_id} 后面）。
    href_tail: str
    list_fn: Callable[[Scope, sqlite3.Connection, str], list[Any]]
    key_fn: Callable[[Any], str]
    name_fn: Callable[[Any], str]
    env_fn: Callable[[Any], str] | None = None


#: 六类源资产的类型分派——**全仓唯一一份**。顺序即台账列表的类型展示顺序。
ASSET_SOURCES: tuple[AssetSource, ...] = (
    AssetSource(
        "http_target", "应用", "/targets",
        targets_dao.list_for_project, lambda r: r.id, lambda r: r.name,
    ),
    AssetSource(
        "db_instance", "数据库", "/instances",
        instances_dao.list_for_project, lambda r: r.id, lambda r: r.name,
    ),
    AssetSource(
        "host", "主机", "/monitoring",
        host_dao.list_assets, lambda r: r.ip, lambda r: r.ip, lambda r: r.environment,
    ),
    AssetSource(
        "flink_link", "Flink 链路", "/flink",
        flink_dao.list_links, lambda r: r.id, lambda r: r.name,
    ),
    AssetSource(
        "rocketmq_cluster", "RocketMQ 集群", "/rocketmq",
        rocketmq_dao.list_clusters, lambda r: r.id, lambda r: r.name,
    ),
    AssetSource(
        "k8s_cluster", "K8s 集群", "/k8s",
        k8s_dao.list_clusters, lambda r: r.id, lambda r: r.name,
    ),
)

#: 类型 → 中文标签（来自注册表，别处不许复刻字面量）。
TYPE_LABELS: dict[str, str] = {s.type_code: s.label for s in ASSET_SOURCES}

#: 类型 → 列表展示序（注册表顺序）。
_TYPE_ORDER: dict[str, int] = {s.type_code: i for i, s in enumerate(ASSET_SOURCES)}


def sync_from_sources(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, now: datetime | None = None
) -> dict:
    """从六类源表补缺纳管：**只新增缺失行，绝不更新 / 删除**既有台账行。

    幂等（跑两遍第二遍 ``created=0``）；host 行首次创建时 ``environment`` 预填采集侧
    环境一次。返回 ``{"created": N, "by_type": {type: n}}``（审计 detail 直接可用）。
    """
    scope.require(project_id)
    existing = {
        (asset.asset_type, asset.asset_key)
        for asset in cmdb_dao.list_assets(scope, conn, project_id)
    }
    missing: list[dict] = []
    by_type: dict[str, int] = {}
    for source in ASSET_SOURCES:
        for row in source.list_fn(scope, conn, project_id):
            key = source.key_fn(row)
            if (source.type_code, key) in existing:
                continue
            entry: dict[str, str] = {"asset_type": source.type_code, "asset_key": key}
            if source.env_fn is not None:
                entry["environment"] = source.env_fn(row) or ""
            missing.append(entry)
            by_type[source.type_code] = by_type.get(source.type_code, 0) + 1
    if missing:
        cmdb_dao.create_assets(scope, conn, project_id, missing, now=now)
    return {"created": len(missing), "by_type": by_type}


def _source_index(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> tuple[dict[tuple[str, str], dict], set[tuple[str, str]]]:
    """六类源表现算索引：``(type, key) → 展示信息`` 与全集（未纳管差集的基准）。

    停用资产也进台账（``list_*`` 全部是列表页口径、含停用）——停用 = 不巡检，
    但它仍然是资产（与配置包导出"主机清单含停用全导"同一口径）。
    """
    index: dict[tuple[str, str], dict] = {}
    all_keys: set[tuple[str, str]] = set()
    for source in ASSET_SOURCES:
        for row in source.list_fn(scope, conn, project_id):
            key = source.key_fn(row)
            all_keys.add((source.type_code, key))
            index[(source.type_code, key)] = {
                "name": source.name_fn(row),
                "enabled": bool(row.enabled),
                "href": f"/projects/{project_id}{source.href_tail}",
                "type_label": source.label,
            }
    return index, all_keys


def _asset_row(
    asset: cmdb_dao.CmdbAsset,
    sources: dict[tuple[str, str], dict],
    out_count: int,
    in_count: int,
) -> dict:
    """一行台账 → 展示 dict：名称现算、悬空现算，模板零解析。"""
    src = sources.get((asset.asset_type, asset.asset_key))
    return {
        "id": asset.id,
        "asset_type": asset.asset_type,
        "type_label": TYPE_LABELS.get(asset.asset_type, asset.asset_type),
        "type_order": _TYPE_ORDER.get(asset.asset_type, 99),
        "asset_key": asset.asset_key,
        # 源已删时退回 asset_key：这一行总得有名字可认（悬空徽标另行红字提示）。
        "name": src["name"] if src else asset.asset_key,
        "enabled": src["enabled"] if src else None,
        "source_exists": src is not None,
        "source_href": src["href"] if src else "",
        "environment": asset.environment,
        "owner": asset.owner,
        "department": asset.department,
        "criticality": asset.criticality,
        "criticality_label": CRITICALITY_LABELS.get(asset.criticality, asset.criticality),
        "note": asset.note,
        "out_relations": out_count,
        "in_relations": in_count,
        "updated_at": asset.updated_at,
        "created_at": asset.created_at,
    }


def build_ledger_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> dict:
    """台账列表页 / JSON API 共用的装配（**唯一实现**）。

    返回 ``{"rows": [...], "unmanaged": [...], "total": N}``：

    - ``rows``：台账行（含悬空行，``source_exists=False`` 现算标记）；
    - ``unmanaged``：反向差集——源表有、台账无（「有 N 项资产未纳管」提示的数据源）。
    """
    scope.require(project_id)
    ledger = cmdb_dao.list_assets(scope, conn, project_id)
    relations = cmdb_dao.list_relations(scope, conn, project_id)
    sources, all_keys = _source_index(scope, conn, project_id)

    out_counts: Counter[str] = Counter(r.from_id for r in relations)
    in_counts: Counter[str] = Counter(r.to_id for r in relations)
    rows = [
        _asset_row(asset, sources, out_counts[asset.id], in_counts[asset.id])
        for asset in ledger
    ]
    sort_rows(rows)

    managed_keys = {(a.asset_type, a.asset_key) for a in ledger}
    unmanaged = [
        {
            "asset_type": type_code,
            "type_label": TYPE_LABELS.get(type_code, type_code),
            "asset_key": key,
            "name": sources[(type_code, key)]["name"],
            "href": sources[(type_code, key)]["href"],
        }
        for (type_code, key) in sorted(all_keys - managed_keys)
        if (type_code, key) in sources
    ]
    return {"rows": rows, "unmanaged": unmanaged, "total": len(rows)}


def sort_rows(rows: list[dict]) -> None:
    """就地排序：类型按注册表顺序 → 名称 → 键（悬空行名称退化为键后仍稳定）。"""
    rows.sort(key=lambda r: (r["type_order"], r["name"], r["asset_key"]))


def filter_rows(
    rows: list[dict],
    *,
    asset_type: str = "",
    environment: str = "",
    criticality: str = "",
    q: str = "",
) -> list[dict]:
    """列表筛选（纯函数）：类型 / 重要性精确匹配，环境与关键词包含匹配（不区分大小写）。

    关键词匹配解析后的名称、源键与负责人——台账量级是数百~数千行，内存过滤足够
    （设计 §10 第 4 条：真超了再上 SQL 侧过滤，改造局部）。
    """
    out = rows
    if asset_type:
        out = [r for r in out if r["asset_type"] == asset_type]
    if environment:
        needle = environment.strip().lower()
        out = [r for r in out if needle in r["environment"].lower()]
    if criticality:
        out = [r for r in out if r["criticality"] == criticality]
    if q:
        needle = q.strip().lower()
        out = [
            r for r in out
            if needle in r["name"].lower()
            or needle in r["asset_key"].lower()
            or needle in r["owner"].lower()
        ]
    return out


def build_asset_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str, asset_id: str
) -> dict | None:
    """详情页装配：资产行 + 出入关系（对端解析好）+ 关系表单候选。不存在返回 ``None``。"""
    scope.require(project_id)
    asset = cmdb_dao.get_asset(scope, conn, project_id, asset_id)
    if asset is None:
        return None
    sources, _all_keys = _source_index(scope, conn, project_id)
    ledger = {a.id: a for a in cmdb_dao.list_assets(scope, conn, project_id)}
    relations = cmdb_dao.list_relations(scope, conn, project_id)

    def _counterpart(other_id: str) -> dict:
        other = ledger.get(other_id)
        if other is None:
            # 复合外键级联保证了几乎不可能发生；真发生（库被外部改过）也优雅降级。
            return {
                "other_id": other_id, "other_label": other_id,
                "other_detail_href": "", "other_exists": False,
            }
        src = sources.get((other.asset_type, other.asset_key))
        name = src["name"] if src else other.asset_key
        return {
            "other_id": other.id,
            "other_label": f"{TYPE_LABELS.get(other.asset_type, other.asset_type)} · {name}",
            "other_detail_href": (
                f"/projects/{project_id}/cmdb/assets/{other.id}"
            ),
            "other_exists": True,
        }

    def _relation_row(rel: cmdb_dao.CmdbRelation) -> dict:
        return {
            "from_id": rel.from_id,
            "to_id": rel.to_id,
            "rel_kind": rel.rel_kind,
            "rel_label": cmdb_dao.rel_kind_label(rel.rel_kind),
            "note": rel.note,
            **_counterpart(rel.to_id if rel.from_id == asset.id else rel.from_id),
        }

    out_relations = [
        _relation_row(r) for r in relations if r.from_id == asset.id
    ]
    in_relations = [
        _relation_row(r) for r in relations if r.to_id == asset.id
    ]
    candidates = [
        {"id": a.id, "label": f"{TYPE_LABELS.get(a.asset_type, a.asset_type)} · "
                              f"{sources.get((a.asset_type, a.asset_key), {}).get('name', a.asset_key)}"}
        for a in ledger.values() if a.id != asset.id
    ]
    candidates.sort(key=lambda c: c["label"])
    return {
        "asset": _asset_row(
            asset, sources,
            len(out_relations), len(in_relations),
        ),
        "out_relations": out_relations,
        "in_relations": in_relations,
        "rel_kind_options": [
            {"kind": kind, "label": cmdb_dao.rel_kind_label(kind)}
            for kind in cmdb_dao.REL_KINDS
        ],
        "candidates": candidates,
    }
