"""配置导出功能测试（单项目）。

复用服务端库 + pytest 的同步 TestClient（`fastapi.testclient.TestClient`）。

服务端**导出**走 ``core_bundle.build_payload``，它从磁盘的 ``targets.json`` /
``db_instances.json`` / ``share.json`` 读数据；``targets_dao.create`` /
``instances_dao.create`` 只写表，**不**写盘。本测试夹具手工把 SQLite 行物化成
这三份 JSON（与 ``_seed_core`` 同源），保证 ``build_payload`` 能读到。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims.core import auth as core_auth  # noqa: E402
from iims.core import config as core_config  # noqa: E402
from iims.core import projects as core_projects  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
PP = "导出测试口令-123456"


@pytest.fixture
def export_world(server_app, server_admin):
    """两个项目（一个有 HTTP+DB，一个只有 HTTP）+ 两个用户（admin + viewer）。

    ``alice`` 是两个项目的项目管理员；``viewer`` 只对 ``proj`` 有 ``viewer`` 角色
    （无 ``EDIT_PROJECT``）。**所有 SQLite 行都同步写一份 JSON 到项目目录**，让
    ``core_bundle.build_payload`` 读得到。
    """
    # server_app 是 (app, master_key) 元组；先取出 app 拿其下的 TestClient
    app, master_key = server_app
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="export_alice", password_record=record)
    viewer = users_dao.create(conn, username="export_viewer", password_record=record)
    proj = projects_dao.create(all_scope(), conn, name="导出测试项目")
    proj2 = projects_dao.create(all_scope(), conn, name="导出测试项目2")

    # SQLite 行
    targets_dao.create(
        all_scope(), conn, project_id=proj.slug,
        name="测试HTTP", url="https://example.com", expected_status=200,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    instances_dao.create(
        all_scope(), conn, project_id=proj.slug,
        name="测试DB", kind="mysql", host="127.0.0.1", port=3306,
        username="root", password="secret123", database="testdb",
        timeout_seconds=5.0, enabled=True, note="",
        master_key=master_key,
    )
    targets_dao.create(
        all_scope(), conn, project_id=proj2.slug,
        name="HTTP2", url="https://example2.com", expected_status=200,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )

    # 镜像到磁盘 JSON（core_bundle.build_payload 读这里）
    _mirror_project_files(conn, proj.slug, master_key=master_key)
    _mirror_project_files(conn, proj2.slug, master_key=master_key)

    grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
    grants.grant(conn, user_id=alice.id, project_id=proj2.slug, role_code="project_admin")
    grants.grant(conn, user_id=viewer.id, project_id=proj.slug, role_code="viewer")
    conn.close()
    return {"alice": alice, "viewer": viewer, "proj": proj.slug, "proj2": proj2.slug}


def _mirror_project_files(conn: sqlite3.Connection, slug: str, *, master_key: bytes) -> None:
    """把 ``http_target`` / ``db_instance`` 表行序列化到项目目录的 JSON。

    与 ``core.config.load_targets_from`` / ``db_config.load_instances_from``
    的字段名一致；密码用**明文**（与桌面端约定相同：本地配置包导出=本地明文）。
    """
    targets = [
        dict(row) for row in conn.execute(
            "SELECT name, url, expected_status, timeout_seconds, skip_verify, enabled, note"
            " FROM http_target WHERE project_id = ? ORDER BY name",
            (slug,),
        ).fetchall()
    ]
    instances = []
    for row in conn.execute(
        "SELECT id, name, kind, host, port, username, password_enc, database,"
        " timeout_seconds, enabled, note"
        " FROM db_instance WHERE project_id = ? ORDER BY name",
        (slug,),
    ).fetchall():
        plain = _decrypt_password(row, master_key, slug)
        instances.append({
            "name": row["name"],
            "kind": row["kind"],
            "host": row["host"],
            "port": row["port"],
            "username": row["username"],
            "password": plain,
            "database": row["database"],
            "timeout_seconds": row["timeout_seconds"],
            "enabled": bool(row["enabled"]),
            "note": row["note"] or "",
        })
    directory = core_projects.project_dir(slug)
    directory.mkdir(parents=True, exist_ok=True)
    core_config.write_json_atomic(directory / "targets.json", targets)
    core_config.write_json_atomic(directory / "db_instances.json", instances)
    core_config.write_json_atomic(directory / "share.json", {})


def _decrypt_password(row: sqlite3.Row, master_key: bytes, project_id: str) -> str:
    """按行 id + slug 解密（与 ``instances_dao`` 写入时同源）。"""
    from iims_server import secretstore

    return secretstore.decrypt_secret(
        row["password_enc"], master_key,
        record_id=row["id"], project_id=project_id,
    )


def _login_as(client: TestClient, username: str) -> None:
    token = extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _csrf(client: TestClient, path: str) -> str:
    return extract_csrf(client.get(path).text)


class TestExportSingle:
    """单项目导出路由测试。"""

    def test_export_returns_json(self, export_world, server_app, tmp_path):
        """导出成功返回 JSON，包含 data 和 filename；包用同口令能解出 1 个项目。"""
        from iims.core import project_bundle as core_bundle

        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = _csrf(client, f"/projects/{export_world['proj']}")

        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "include_secrets": "1", "csrf_token": token},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "data" in body
        assert "filename" in body
        assert body["filename"].endswith(".iims.json")
        # 验证 envelope 合法：信封是加密的，写临时文件再走 core.read_bundle
        envelope = json.loads(body["data"])
        assert envelope["encrypted"] is True
        bundle_path = tmp_path / "roundtrip.iims.json"
        bundle_path.write_text(body["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
        assert len(bundle.projects) == 1

    def test_export_requires_passphrase(self, export_world, server_app):
        """空口令返回 200 + 中文错误。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = _csrf(client, f"/projects/{export_world['proj']}")

        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": "", "csrf_token": token},
        )
        assert resp.status_code == 200
        assert "口令" in resp.text

    def test_export_audit_record(self, export_world, server_app):
        """导出成功后审计表有记录，detail 含 include_secrets/project_count/item_count。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = _csrf(client, f"/projects/{export_world['proj']}")

        client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "include_secrets": "1", "csrf_token": token},
        )

        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT action, detail_json FROM audit_log WHERE action = 'export_bundle'"
            " ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        detail = json.loads(row["detail_json"])
        assert detail["include_secrets"] is True
        assert detail["project_count"] == 1
        assert detail["item_count"] >= 2  # HTTP + DB

    def test_export_strips_password_when_not_included(self, export_world, server_app):
        """不包含密码时，导出的包中数据库实例没有 password 字段（JSON key 不出现，不是空串）。"""
        from iims.core import project_bundle as core_bundle

        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = _csrf(client, f"/projects/{export_world['proj']}")

        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "include_secrets": "", "csrf_token": token},
        )
        body = resp.json()
        envelope = json.loads(body["data"])
        # 直接调 ``_open`` 解密 payload，**绕开** ``read_bundle`` 的 DbInstance.from_dict（它会把
        # 缺失的 password 回退成空串，覆盖掉"键被剥离"的语义）。
        payload = core_bundle._open(envelope, PP)
        project_entry = payload["projects"][0]
        for inst in project_entry.get("db_instances") or []:
            # ``core_bundle._instance_payload`` 在 include_secrets=False 时**直接删掉** key，
            # 所以这里是属性级的"不存在"，没有空串占位。
            assert "password" not in inst

    def test_export_viewer_returns_404(self, export_world, server_app):
        """viewer（无 EDIT_PROJECT）访问导出路由应返回 404。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_viewer")
        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "csrf_token": ""},
        )
        assert resp.status_code == 404
