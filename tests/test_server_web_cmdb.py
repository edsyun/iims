# tests/test_server_web_cmdb.py
"""CMDB 资产台账页面 / 写操作 / JSON API 的离线 Web 测试。

覆盖（设计 §9）：页面渲染与未纳管提示、同步幂等与结果消息、筛选、详情 / 编辑 /
元数据保存、关系增删与重复回显、权限矩阵（viewer 只读、无 EDIT 写路由 404）、
CSRF 400、JSON API、悬空标记与显式清理、审计行凑齐 user_id + ip。

全部离线：不连真实目标；HTTP 走 TestClient，造数走 DAO（表为唯一权威）。
入口可达性由 `tests/test_server_web_project_entries.py`（`_CAPABILITY_PATHS` 权威清单）守护，
本模块不重复。
"""

from __future__ import annotations

import json

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import db, paths
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import memberships as memberships_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import all_scope
from tests.conftest import extract_csrf


@pytest.fixture
def project_slug():
    """一个真实项目（走 ``projects_dao.create`` 单一写入点）。"""
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="台账测试项目").slug
    finally:
        conn.close()


@pytest.fixture
def seeded(project_slug):
    """一条检查项 + 一台主机当源资产（走 DAO 造数，不手写 SQL）。"""
    conn = db.connect(paths.db_file())
    try:
        targets_dao.create(
            all_scope(), conn, project_slug,
            name="门户", url="https://portal.example.com", expected_status=None,
            timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        host_dao.upsert_asset(
            all_scope(), conn, project_slug, "10.0.0.8", "应用服务器", "生产", ""
        )
    finally:
        conn.close()
    return project_slug


@pytest.fixture
def admin_client(server_client, login, server_admin):
    """已登录超管的 TestClient（超管对所有项目不受限）。"""
    _, password = server_admin
    assert login("root", password).status_code in (200, 303), "超管登录失败"
    return server_client


@pytest.fixture
def viewer_client(server_client, login, server_user, project_slug):
    """viewer 角色（对该项目有授权）的 TestClient：能看不能写。"""
    user, password = server_user
    conn = db.connect(paths.db_file())
    try:
        memberships_dao.grant(
            conn, user_id=user.id, project_id=project_slug, role_code="viewer"
        )
    finally:
        conn.close()
    assert login("alice", password).status_code in (200, 303), "viewer 登录失败"
    return server_client


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _sync(client, slug: str) -> None:
    """用页面上的表单口径执行一次同步（带 csrf）。"""
    resp = client.post(
        f"/projects/{slug}/cmdb/sync",
        data={"csrf_token": _csrf(client, f"/projects/{slug}/cmdb")},
        follow_redirects=False,
    )
    assert resp.status_code == 303


def _audit_rows(action: str) -> list[dict]:
    conn = db.connect(paths.db_file())
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
            ).fetchall()
        ]
    finally:
        conn.close()


def _asset_ids(slug: str) -> dict[str, str]:
    conn = db.connect(paths.db_file())
    try:
        rows = conn.execute(
            "SELECT asset_type, id FROM cmdb_asset WHERE scope = ?", (slug,)
        ).fetchall()
        return {row["asset_type"]: row["id"] for row in rows}
    finally:
        conn.close()


# ---------- 列表页 ----------


def test_list_page_shows_unmanaged_hint_only(admin_client, seeded):
    """未同步前：未纳管资产只计数提示，不出现在台账主表。"""
    page = admin_client.get(f"/projects/{seeded}/cmdb")
    assert page.status_code == 200
    assert "尚未纳管" in page.text
    assert "门户" not in page.text
    assert "10.0.0.8" not in page.text


def test_sync_creates_rows_with_prefill_and_message(admin_client, seeded):
    _sync(admin_client, seeded)
    page = admin_client.get(f"/projects/{seeded}/cmdb?created=2")
    assert page.status_code == 200
    assert "同步完成：新增 2 项台账" in page.text
    assert "门户" in page.text and "10.0.0.8" in page.text
    assert "生产" in page.text                      # host 环境预填一次
    assert "源已删除" not in page.text
    # 幂等：再同步一次 → 0 新增的中文结果。
    _sync(admin_client, seeded)
    page = admin_client.get(f"/projects/{seeded}/cmdb?created=0")
    assert "台账已与巡检配置一致（0 项新增）" in page.text


def test_audit_rows_carry_project_user_ip(admin_client, seeded):
    _sync(admin_client, seeded)
    rows = _audit_rows("sync_cmdb")
    assert len(rows) == 1
    row = rows[0]
    assert row["project_id"] == seeded
    assert row["user_id"] and row["ip"], "带 project_id 的审计行必须凑齐 user_id + ip"
    detail = json.loads(row["detail_json"])
    assert detail["created"] == 2 and set(detail["by_type"]) == {"http_target", "host"}


def test_list_filters(admin_client, seeded):
    _sync(admin_client, seeded)
    page = admin_client.get(f"/projects/{seeded}/cmdb?type=host")
    assert "10.0.0.8" in page.text and "门户" not in page.text
    page = admin_client.get(f"/projects/{seeded}/cmdb?q=门户")
    assert "门户" in page.text and "10.0.0.8" not in page.text


# ---------- 详情 / 编辑 / 元数据 ----------


def test_detail_and_update_flow(admin_client, seeded):
    _sync(admin_client, seeded)
    asset_id = _asset_ids(seeded)["http_target"]
    page = admin_client.get(f"/projects/{seeded}/cmdb/assets/{asset_id}")
    assert page.status_code == 200
    assert "元数据" in page.text and "资产关系" in page.text

    edit = admin_client.get(f"/projects/{seeded}/cmdb/assets/{asset_id}/edit")
    assert edit.status_code == 200
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/assets/{asset_id}/update",
        data={
            "csrf_token": _csrf(admin_client, f"/projects/{seeded}/cmdb/assets/{asset_id}/edit"),
            "environment": "生产",
            "owner": "张三",
            "department": "调度",
            "criticality": "high",
            "note": "核心门户",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = admin_client.get(f"/projects/{seeded}/cmdb/assets/{asset_id}")
    assert "张三" in page.text and "核心门户" in page.text
    rows = _audit_rows("update_cmdb_asset")
    assert rows and rows[0]["project_id"] == seeded and rows[0]["user_id"]
    changed = json.loads(rows[0]["detail_json"])["changed"]
    assert set(changed) == {"environment", "owner", "department", "criticality", "note"}


def test_update_rejects_bad_criticality_in_place(admin_client, seeded):
    """校验失败 200 原地回显（表单口径），已填内容原样带回。"""
    _sync(admin_client, seeded)
    asset_id = _asset_ids(seeded)["host"]
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/assets/{asset_id}/update",
        data={
            "csrf_token": _csrf(admin_client, f"/projects/{seeded}/cmdb"),
            "environment": "生产", "owner": "张三", "department": "",
            "criticality": "urgent", "note": "",
        },
    )
    assert resp.status_code == 200
    assert "重要性" in resp.text and "张三" in resp.text   # 错误提示 + 回显


# ---------- 关系 ----------


def test_relation_create_duplicate_and_delete(admin_client, seeded):
    _sync(admin_client, seeded)
    ids = _asset_ids(seeded)
    form = {
        "csrf_token": _csrf(admin_client, f"/projects/{seeded}/cmdb"),
        "from_id": ids["http_target"], "to_id": ids["host"],
        "rel_kind": "deployed_on", "note": "",
    }
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/relations", data=form, follow_redirects=False
    )
    assert resp.status_code == 303
    page = admin_client.get(f"/projects/{seeded}/cmdb/assets/{ids['http_target']}")
    assert "部署在" in page.text and "10.0.0.8" in page.text
    # 重复 → 200 原地回显 + 中文错误。
    dup = admin_client.post(f"/projects/{seeded}/cmdb/relations", data=form)
    assert dup.status_code == 200 and "已存在" in dup.text
    # 删除 → 回详情页，关系消失。
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/relations/delete",
        data={
            "csrf_token": _csrf(admin_client, f"/projects/{seeded}/cmdb"),
            "from_id": ids["http_target"], "to_id": ids["host"],
            "rel_kind": "deployed_on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = admin_client.get(f"/projects/{seeded}/cmdb/assets/{ids['http_target']}")
    assert "还没有任何关系" in page.text   # 空态标记（关系行已清；空态提示文案里也含「部署在」字样）
    deleted = _audit_rows("delete_cmdb_relation")
    assert deleted and json.loads(deleted[0]["detail_json"])["kind"] == "deployed_on"


# ---------- 权限 / CSRF ----------


def test_viewer_can_read_but_write_is_404(viewer_client, seeded):
    slug = seeded
    page = viewer_client.get(f"/projects/{slug}/cmdb")
    assert page.status_code == 200
    assert "从巡检配置同步" not in page.text          # 无编辑权限不渲染写按钮
    resp = viewer_client.post(
        f"/projects/{slug}/cmdb/sync", data={"csrf_token": "x"}, follow_redirects=False
    )
    assert resp.status_code == 404
    api = viewer_client.get(f"/projects/{slug}/cmdb/api/assets")
    assert api.status_code == 200


def test_missing_csrf_is_400(admin_client, seeded):
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/sync", data={"csrf_token": ""}, follow_redirects=False
    )
    assert resp.status_code == 400


# ---------- JSON API ----------


def test_json_api_shape_and_filter(admin_client, seeded):
    _sync(admin_client, seeded)
    data = admin_client.get(f"/projects/{seeded}/cmdb/api/assets").json()
    assert data["total"] == 2 and data["shown"] == 2
    types = {asset["asset_type"] for asset in data["assets"]}
    assert types == {"http_target", "host"}
    host = next(a for a in data["assets"] if a["asset_type"] == "host")
    assert host["name"] == "10.0.0.8" and host["source_exists"] is True
    filtered = admin_client.get(f"/projects/{seeded}/cmdb/api/assets?type=host").json()
    assert filtered["total"] == 2 and filtered["shown"] == 1


# ---------- 悬空与清理 ----------


def test_dangling_flag_and_explicit_cleanup(admin_client, seeded):
    _sync(admin_client, seeded)
    conn = db.connect(paths.db_file())
    try:
        target_id = conn.execute(
            "SELECT id FROM http_target WHERE project_id = ?", (seeded,)
        ).fetchone()["id"]
        targets_dao.delete(all_scope(), conn, seeded, target_id)
    finally:
        conn.close()
    page = admin_client.get(f"/projects/{seeded}/cmdb")
    assert "源已删除" in page.text
    asset_id = _asset_ids(seeded)["http_target"]
    resp = admin_client.post(
        f"/projects/{seeded}/cmdb/assets/{asset_id}/delete",
        data={"csrf_token": _csrf(admin_client, f"/projects/{seeded}/cmdb")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert admin_client.get(f"/projects/{seeded}/cmdb").status_code == 200
    rows = _audit_rows("delete_cmdb_asset")
    assert rows and json.loads(rows[0]["detail_json"])["asset_type"] == "http_target"
