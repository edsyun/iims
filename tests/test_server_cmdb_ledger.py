# tests/test_server_cmdb_ledger.py
"""CMDB 装配层（`cmdb_ledger`）的离线单测。

钉住设计最容易走错的四处（`docs/designs/2026-11-12-cmdb-asset-management-design.md`）：

1. **键形态分型**：`host` 用 ip、其余五类用源表 `id`——注册表唯一实现 + 逐类验证；
2. **同步幂等且只补缺**：跑两遍第二遍 0 新增；已填元数据一个字段都不碰；
3. **悬空 / 未纳管现算**：源删除后台账行标记悬空、名称退化为源键；反向差集正确；
4. **同键复用**：主机删了再以同 IP 加回，元数据保留、悬空标记消失。
"""

from __future__ import annotations

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import cmdb_ledger
from iims_server.dao import cmdb as cmdb_dao
from iims_server.dao import flink_links as flink_dao
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import instances as instances_dao
from iims_server.dao import k8s_clusters as k8s_dao
from iims_server.dao import rocketmq_clusters as mq_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import all_scope


def _seed_all(conn, project) -> None:
    """六类源资产各建一条（全部走既有 DAO，绝不手写 SQL——表为唯一权威）。"""
    slug = project.slug
    targets_dao.create(
        all_scope(), conn, slug,
        name="门户", url="https://portal.example.com", expected_status=None,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    instances_dao.create(
        all_scope(), conn, slug,
        name="订单库", kind="mysql", host="10.0.0.9", port=None, username="root",
        password="", database="", timeout_seconds=5.0, enabled=True, note="",
        master_key=core_secrets.generate_key(),
    )
    host_dao.upsert_asset(all_scope(), conn, slug, "10.0.0.8", "应用服务器", "生产", "")
    flink_dao.create_link(all_scope(), conn, slug, name="同步链路", rest_urls="http://jm:8081")
    mq_dao.create_cluster(all_scope(), conn, slug, name="消息集群", ks_api_url="http://ks:30880")
    k8s_dao.create_cluster(all_scope(), conn, slug, name="容器集群", base_url="https://api:6443")


def _target_id(conn, project) -> str:
    row = conn.execute(
        "SELECT id FROM http_target WHERE project_id = ?", (project.slug,)
    ).fetchone()
    return row["id"]


# ---------- 注册表（键形态分型的唯一权威） ----------


def test_registry_covers_dao_closed_set():
    assert tuple(s.type_code for s in cmdb_ledger.ASSET_SOURCES) == cmdb_dao.ASSET_TYPES
    assert set(cmdb_ledger.TYPE_LABELS) == set(cmdb_dao.ASSET_TYPES)


# ---------- 同步：补缺、幂等、不覆盖 ----------


def test_sync_creates_all_six_types_with_key_dispatch(server_conn, server_project):
    _seed_all(server_conn, server_project)
    result = cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    assert result["created"] == 6
    assert set(result["by_type"]) == set(cmdb_dao.ASSET_TYPES)
    rows = {r.asset_type: r for r in cmdb_dao.list_assets(all_scope(), server_conn, server_project.slug)}
    # host 的键是 ip（host_assets 是 (scope, ip) 自然键）；其余五类是源表 id。
    assert rows["host"].asset_key == "10.0.0.8"
    assert rows["http_target"].asset_key == _target_id(server_conn, server_project)
    assert len(rows["db_instance"].asset_key) == 32      # uuid4().hex
    assert len(rows["flink_link"].asset_key) == 32
    assert len(rows["rocketmq_cluster"].asset_key) == 32
    assert len(rows["k8s_cluster"].asset_key) == 32
    # host 首次创建预填采集侧环境一次；其余类型无 env_fn、留空。
    assert rows["host"].environment == "生产"
    assert rows["http_target"].environment == ""


def test_sync_is_idempotent(server_conn, server_project):
    _seed_all(server_conn, server_project)
    cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    again = cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    assert again == {"created": 0, "by_type": {}}
    assert cmdb_dao.count_for_project(all_scope(), server_conn, server_project.slug) == 6


def test_sync_never_touches_existing_metadata(server_conn, server_project):
    """已填元数据是用户的数据：同步只补缺，一个字段都不碰（含 host 环境不回填）。"""
    _seed_all(server_conn, server_project)
    cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    host_row = next(
        r for r in cmdb_dao.list_assets(all_scope(), server_conn, server_project.slug)
        if r.asset_type == "host"
    )
    cmdb_dao.update_asset(
        all_scope(), server_conn, server_project.slug, host_row.id,
        environment="台账环境", owner="张三", department="调度", criticality="critical", note="",
    )
    # 采集侧环境后来变了：同步**不回填**（两处独立、互不回写，设计 §3.1）。
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "应用服务器", "测试", "")
    # 新增一台源资产：同步只补它。
    targets_dao.create(
        all_scope(), server_conn, server_project.slug,
        name="新应用", url="https://new.example.com", expected_status=None,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    result = cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    assert result["created"] == 1 and result["by_type"] == {"http_target": 1}
    rows = {r.asset_key: r for r in cmdb_dao.list_assets(all_scope(), server_conn, server_project.slug)}
    host_row = rows["10.0.0.8"]
    assert (host_row.environment, host_row.owner, host_row.criticality) == ("台账环境", "张三", "critical")


# ---------- 装配：名称现算、悬空 / 未纳管现算 ----------


def test_ledger_view_resolves_names_and_flags(server_conn, server_project):
    _seed_all(server_conn, server_project)
    cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    view = cmdb_ledger.build_ledger_view(all_scope(), server_conn, server_project.slug)
    assert view["total"] == 6 and view["unmanaged"] == []
    by_type = {r["asset_type"]: r for r in view["rows"]}
    assert by_type["http_target"]["name"] == "门户"
    assert by_type["host"]["name"] == "10.0.0.8"
    assert all(r["source_exists"] for r in view["rows"])


def test_dangling_and_unmanaged_are_computed(server_conn, server_project):
    _seed_all(server_conn, server_project)
    cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    targets_dao.delete(
        all_scope(), server_conn, server_project.slug, _target_id(server_conn, server_project)
    )
    view = cmdb_ledger.build_ledger_view(all_scope(), server_conn, server_project.slug)
    target_row = next(r for r in view["rows"] if r["asset_type"] == "http_target")
    assert target_row["source_exists"] is False
    assert target_row["enabled"] is None
    assert target_row["name"] == target_row["asset_key"]   # 名称退化为源键，行仍可认
    assert view["unmanaged"] == []                          # 同步不删行，也没有新增源
    # 反向差集：源表有、台账无。
    targets_dao.create(
        all_scope(), server_conn, server_project.slug,
        name="新应用", url="https://new.example.com", expected_status=None,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    view = cmdb_ledger.build_ledger_view(all_scope(), server_conn, server_project.slug)
    assert [(u["asset_type"], u["name"]) for u in view["unmanaged"]] == [("http_target", "新应用")]


def test_same_key_reuse_keeps_metadata(server_conn, server_project):
    """主机删了再以同 IP 加回：台账行自动「复活」，元数据保留（设计 §2.3）。"""
    _seed_all(server_conn, server_project)
    cmdb_ledger.sync_from_sources(all_scope(), server_conn, server_project.slug)
    host_row = next(
        r for r in cmdb_dao.list_assets(all_scope(), server_conn, server_project.slug)
        if r.asset_type == "host"
    )
    cmdb_dao.update_asset(
        all_scope(), server_conn, server_project.slug, host_row.id,
        environment="生产", owner="李四", department="", criticality="high", note="",
    )
    host_dao.delete_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8")
    view = cmdb_ledger.build_ledger_view(all_scope(), server_conn, server_project.slug)
    assert next(r for r in view["rows"] if r["asset_type"] == "host")["source_exists"] is False
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.8", "应用服务器", "生产", "")
    view = cmdb_ledger.build_ledger_view(all_scope(), server_conn, server_project.slug)
    host_view = next(r for r in view["rows"] if r["asset_type"] == "host")
    assert host_view["source_exists"] is True
    assert host_view["owner"] == "李四" and host_view["criticality"] == "high"


# ---------- 筛选与详情装配 ----------


def _synced_with_metadata(conn, project) -> dict:
    _seed_all(conn, project)
    cmdb_ledger.sync_from_sources(all_scope(), conn, project.slug)
    host_row = next(
        r for r in cmdb_dao.list_assets(all_scope(), conn, project.slug)
        if r.asset_type == "host"
    )
    cmdb_dao.update_asset(
        all_scope(), conn, project.slug, host_row.id,
        environment="生产", owner="王五", department="", criticality="high", note="",
    )
    return {r["asset_type"]: r for r in cmdb_ledger.build_ledger_view(all_scope(), conn, project.slug)["rows"]}


def test_filter_rows(server_conn, server_project):
    rows = list(_synced_with_metadata(server_conn, server_project).values())
    assert len(cmdb_ledger.filter_rows(rows, asset_type="host")) == 1
    assert len(cmdb_ledger.filter_rows(rows, criticality="high")) == 1
    assert len(cmdb_ledger.filter_rows(rows, environment="生")) == 1     # 只有 host 有环境（预填后 update 仍为生产）
    assert len(cmdb_ledger.filter_rows(rows, q="王五")) == 1
    assert len(cmdb_ledger.filter_rows(rows, q="门户")) == 1
    assert len(cmdb_ledger.filter_rows(rows, asset_type="host", criticality="low")) == 0


def test_build_asset_view_resolves_relations(server_conn, server_project):
    rows = _synced_with_metadata(server_conn, server_project)
    host = rows["host"]
    target = rows["http_target"]
    cmdb_dao.create_relation(
        all_scope(), server_conn, server_project.slug,
        from_id=target["id"], to_id=host["id"], rel_kind="deployed_on", note="门户部署在 8 号机",
    )
    view = cmdb_ledger.build_asset_view(
        all_scope(), server_conn, server_project.slug, host["id"]
    )
    assert view is not None
    assert view["asset"]["name"] == "10.0.0.8"
    assert len(view["in_relations"]) == 1 and view["out_relations"] == []
    rel = view["in_relations"][0]
    assert rel["rel_label"] == "部署在"
    assert "门户" in rel["other_label"]
    assert rel["other_detail_href"].endswith(f"/cmdb/assets/{target['id']}")
    # 候选清单排除自己、包含其余五项。
    assert len(view["candidates"]) == 5
    assert all(c["id"] != host["id"] for c in view["candidates"])
    assert cmdb_ledger.build_asset_view(
        all_scope(), server_conn, server_project.slug, "no-such-id"
    ) is None
