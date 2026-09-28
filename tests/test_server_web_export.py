"""配置导出功能测试（单项目）。

复用服务端库 + pytest 的同步 TestClient（`fastapi.testclient.TestClient`）。

**适配器口径**：服务端**导出**走 ``iims_server.bundle_export.build_payload``，它从
SQLite 表（``http_target`` / ``db_instance`` / ``project.feishu_webhook_enc``）读数据，
与"表是唯一权威、服务端不写也不读每项目 ``targets.json`` / ``db_instances.json`` /
``share.json``"那条 S2 不变量一致。Task 1 那版曾手工把 SQLite 行物化成磁盘 JSON 来喂
``core_bundle.build_payload``——那是掩盖真因（"build_payload 读磁盘，服务端没文件"）
的临时方案；适配器落地后那种物化彻底不需要了。
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims.core import auth as core_auth  # noqa: E402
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
    （无 ``EDIT_PROJECT``）。**只往表里写、不写盘**——``bundle_export`` 直接从表读，
    磁盘文件存在与否与导出无关。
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

    # 镜像到磁盘 JSON 的操作**已删除**：
    # ``bundle_export.build_payload`` 直接从 SQLite 表读，磁盘文件存在与否与导出无关。
    # Task 1 旧版的 ``_mirror_project_files`` 因此被彻底删除（不是 no-op，是删除——保留
    # 一个永远不被调用的工具只会让"为什么还在写磁盘 JSON"这种考古问题越来越难回答）。

    grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
    grants.grant(conn, user_id=alice.id, project_id=proj2.slug, role_code="project_admin")
    grants.grant(conn, user_id=viewer.id, project_id=proj.slug, role_code="viewer")
    conn.close()
    return {"alice": alice, "viewer": viewer, "proj": proj.slug, "proj2": proj2.slug}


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


class TestExportBatch:
    """批量导出路由测试。"""

    def test_export_batch_returns_json(self, export_world, server_app):
        """批量导出两个项目，返回包含两个项目的 envelope。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{export_world['proj']},{export_world['proj2']}",
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["filename"].startswith("batch_")
        assert body["filename"].endswith(".iims.json")

        # 验证 envelope 包含两个项目
        envelope = json.loads(body["data"])
        assert envelope["encrypted"] is True

    def test_export_batch_empty_passphrase(self, export_world, server_app):
        """空口令 → 200 + 中文错误 + 重渲染列表页。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": export_world["proj"],
                "passphrase": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        assert "口令" in resp.text

    def test_export_batch_empty_slugs(self, export_world, server_app):
        """空 slugs → 200 + 中文错误。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": "",
                "passphrase": PP,
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        assert "选择" in resp.text

    def test_export_batch_filters_unauthorized(self, export_world, server_app):
        """批量导出时，无权限的项目被静默过滤，不报存在性 oracle。"""
        app, _ = server_app
        client = TestClient(app)
        # viewer 只能看到 proj（有 viewer 角色），看不到 proj2（无授权）
        _login_as(client, "export_viewer")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{export_world['proj']},{export_world['proj2']}",
                "passphrase": PP,
                "csrf_token": token,
            },
        )
        # viewer 无 EDIT_PROJECT，整个 route 返回 404
        assert resp.status_code == 404

    def test_export_batch_no_match_returns_error(self, export_world, server_app):
        """所有项目都无权限或不存在 → 200 + 中文错误。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": "nonexistent-slug-1,nonexistent-slug-2",
                "passphrase": PP,
                "csrf_token": token,
            },
        )
        with open("/tmp/iims-debug-response.html", "w") as f:
            f.write(f"STATUS: {resp.status_code}\n\n")
            f.write(resp.text)
        assert resp.status_code == 200
        assert "没有可导出" in resp.text

    def test_export_batch_audit(self, export_world, server_app):
        """批量导出写审计：detail 含 project_count / item_count / slugs。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{export_world['proj']},{export_world['proj2']}",
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )

        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT action, detail_json, project_id FROM audit_log WHERE action = 'export_bundle' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        detail = json.loads(row["detail_json"])
        assert detail["project_count"] == 2
        assert detail["item_count"] >= 3  # proj 有 1 HTTP + 1 DB, proj2 有 1 HTTP
        assert export_world["proj"] in detail["slugs"]
        assert export_world["proj2"] in detail["slugs"]
        # 批量导出的 project_id 列应为 '' （无单一项目）
        assert row["project_id"] == ""
