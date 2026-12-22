# tests/test_server_cmdb_dao.py
"""CMDB 台账 DAO 的离线单测：CRUD / UNIQUE 冲突 / scope 防线 / 关系校验 / 级联。

全部离线（`server_conn` 夹具已把数据目录重定向到临时目录，AGENTS.md §2 第 3 条），
不连任何真实目标。签名守卫（scope 第一参数无默认值）由
`tests/test_server_memberships.py::test_every_scoped_dao_function_puts_scope_first_without_default`
按包遍历自动覆盖，本模块不重复。
"""

from __future__ import annotations

import pytest

from iims_server.dao import cmdb as cmdb_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope, for_projects


def _create_asset(conn, project, asset_type="http_target", asset_key="t-1"):
    return cmdb_dao.create_asset(
        all_scope(), conn, project.slug, asset_type=asset_type, asset_key=asset_key
    )


# ---------- 台账行 CRUD ----------


def test_create_and_get_roundtrip(server_conn, server_project):
    asset = _create_asset(server_conn, server_project, asset_type="host", asset_key="10.0.0.8")
    got = cmdb_dao.get_asset(all_scope(), server_conn, server_project.slug, asset.id)
    assert got is not None
    assert got.asset_type == "host"
    assert got.asset_key == "10.0.0.8"
    assert got.criticality == "normal"      # 默认档
    assert got.environment == "" and got.owner == "" and got.note == ""
    assert cmdb_dao.count_for_project(all_scope(), server_conn, server_project.slug) == 1


def test_create_rejects_unknown_type(server_conn, server_project):
    with pytest.raises(ValueError, match="未知资产类型"):
        _create_asset(server_conn, server_project, asset_type="printer", asset_key="hp-1")


def test_duplicate_key_conflict_is_chinese(server_conn, server_project):
    """单条入口的 UNIQUE 冲突给中文 ValueError（设计 §9）；批量入口留给同步的响亮失败。"""
    _create_asset(server_conn, server_project, asset_type="host", asset_key="10.0.0.8")
    with pytest.raises(ValueError, match="已在台账中"):
        _create_asset(server_conn, server_project, asset_type="host", asset_key="10.0.0.8")


def test_batch_create_is_transactional(server_conn, server_project):
    count = cmdb_dao.create_assets(
        all_scope(), server_conn, server_project.slug,
        [
            {"asset_type": "http_target", "asset_key": "a"},
            {"asset_type": "db_instance", "asset_key": "b"},
            {"asset_type": "host", "asset_key": "10.0.0.8", "environment": "生产"},
        ],
    )
    assert count == 3
    rows = cmdb_dao.list_assets(all_scope(), server_conn, server_project.slug)
    host_row = next(r for r in rows if r.asset_type == "host")
    assert host_row.environment == "生产"   # host 同步预填通道


def test_scope_line_empty_scope_is_denied(server_conn, server_project):
    """空 scope = 什么都看不到；对按 slug 取数的 DAO 与其它模块同款：``require`` 直接拒。"""
    _create_asset(server_conn, server_project)
    empty = for_projects([])
    with pytest.raises(PermissionError):
        cmdb_dao.list_assets(empty, server_conn, server_project.slug)
    with pytest.raises(PermissionError):
        cmdb_dao.count_for_project(empty, server_conn, server_project.slug)


def test_scope_line_foreign_project_is_permission_error(server_conn, server_project):
    """其它项目的 scope 取不到本项目台账（防线 1 的行为面，不只是签名面）。"""
    asset = _create_asset(server_conn, server_project)
    other = projects_dao.create(all_scope(), server_conn, name="其它项目")
    foreign = for_projects([other.slug])
    with pytest.raises(PermissionError):
        cmdb_dao.get_asset(foreign, server_conn, server_project.slug, asset.id)
    with pytest.raises(PermissionError):
        cmdb_dao.list_assets(foreign, server_conn, server_project.slug)


def test_update_roundtrip_and_validation(server_conn, server_project):
    asset = _create_asset(server_conn, server_project)
    updated = cmdb_dao.update_asset(
        all_scope(), server_conn, server_project.slug, asset.id,
        environment="生产", owner="张三", department="调度", criticality="high", note="核心链路",
    )
    assert updated.environment == "生产" and updated.owner == "张三"
    assert updated.criticality == "high"
    with pytest.raises(ValueError, match="重要性"):
        cmdb_dao.update_asset(
            all_scope(), server_conn, server_project.slug, asset.id,
            environment="", owner="", department="", criticality="urgent", note="",
        )
    with pytest.raises(ValueError, match="不存在"):
        cmdb_dao.update_asset(
            all_scope(), server_conn, server_project.slug, "no-such-id",
            environment="", owner="", department="", criticality="low", note="",
        )


def test_delete_returns_row_then_none(server_conn, server_project):
    asset = _create_asset(server_conn, server_project)
    deleted = cmdb_dao.delete_asset(all_scope(), server_conn, server_project.slug, asset.id)
    assert deleted is not None and deleted.id == asset.id
    assert cmdb_dao.delete_asset(all_scope(), server_conn, server_project.slug, asset.id) is None


# ---------- 关系 ----------


def test_relation_create_and_duplicate(server_conn, server_project):
    a = _create_asset(server_conn, server_project, "http_target", "app-1")
    b = _create_asset(server_conn, server_project, "db_instance", "db-1")
    rel = cmdb_dao.create_relation(
        all_scope(), server_conn, server_project.slug,
        from_id=a.id, to_id=b.id, rel_kind="depends_on",
    )
    assert cmdb_dao.list_relations(all_scope(), server_conn, server_project.slug) == [rel]
    with pytest.raises(ValueError, match="已存在"):
        cmdb_dao.create_relation(
            all_scope(), server_conn, server_project.slug,
            from_id=a.id, to_id=b.id, rel_kind="depends_on",
        )


def test_relation_rejects_invalid_combinations(server_conn, server_project):
    a = _create_asset(server_conn, server_project, "http_target", "app-1")
    b = _create_asset(server_conn, server_project, "db_instance", "db-1")
    with pytest.raises(ValueError, match="同一资产"):
        cmdb_dao.create_relation(
            all_scope(), server_conn, server_project.slug,
            from_id=a.id, to_id=a.id, rel_kind="depends_on",
        )
    with pytest.raises(ValueError, match="关系类型"):
        cmdb_dao.create_relation(
            all_scope(), server_conn, server_project.slug,
            from_id=a.id, to_id=b.id, rel_kind="owns",
        )
    with pytest.raises(ValueError, match="不在台账中"):
        cmdb_dao.create_relation(
            all_scope(), server_conn, server_project.slug,
            from_id=a.id, to_id="ghost-id", rel_kind="depends_on",
        )


def test_delete_asset_cascades_relations(server_conn, server_project):
    """台账行是自己的数据：删除时关系级联清（与对源表的弱引用是两回事，设计 §3.1）。"""
    a = _create_asset(server_conn, server_project, "http_target", "app-1")
    b = _create_asset(server_conn, server_project, "db_instance", "db-1")
    cmdb_dao.create_relation(
        all_scope(), server_conn, server_project.slug,
        from_id=a.id, to_id=b.id, rel_kind="connects_to",
    )
    cmdb_dao.delete_asset(all_scope(), server_conn, server_project.slug, a.id)
    assert cmdb_dao.list_relations(all_scope(), server_conn, server_project.slug) == []


def test_delete_relation_returns_bool(server_conn, server_project):
    a = _create_asset(server_conn, server_project, "http_target", "app-1")
    b = _create_asset(server_conn, server_project, "db_instance", "db-1")
    kwargs = {"from_id": a.id, "to_id": b.id, "rel_kind": "depends_on"}
    cmdb_dao.create_relation(all_scope(), server_conn, server_project.slug, **kwargs)
    assert cmdb_dao.delete_relation(all_scope(), server_conn, server_project.slug, **kwargs) is True
    assert cmdb_dao.delete_relation(all_scope(), server_conn, server_project.slug, **kwargs) is False
