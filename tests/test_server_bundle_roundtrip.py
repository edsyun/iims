"""Task 5：配置包导出 → 导入闭环测试。

验证"服务端导出 → 服务端导入"的完整往返：导出加密包，解密后与原始 SQLite 表数据逐字段比对。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from iims.core import project_bundle as core_bundle
from iims_server import db, paths  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims.core import auth as core_auth  # noqa: E402
from iims_server import secretstore  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
PP = "闭环测试口令-987654"


@pytest.fixture
def roundtrip_world(server_app, server_admin):
    """一个项目（含 HTTP + DB + webhook）+ alice（project_admin）。

    返回 ``{"alice": User, "proj_slug": str}``。
    """
    app, master_key = server_app
    conn = db.connect(paths.db_file())
    try:
        record = core_auth.make_password_record(PASSWORD)
        alice = users_dao.create(conn, username="rt_alice", password_record=record)
        proj = projects_dao.create(all_scope(), conn, name="闭环测试项目")

        targets_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="闭环HTTP", url="https://roundtrip.example.com",
            expected_status=200, timeout_seconds=5.0, skip_verify=True,
            enabled=True, note="roundtrip test",
        )
        instances_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="闭环DB", kind="mysql", host="10.0.0.99", port=3306,
            username="admin", password="roundtrip_pw_123",
            database="rtdb", timeout_seconds=10.0, enabled=True,
            note="roundtrip db", master_key=master_key,
        )
        # 设置 webhook（密文）
        projects_dao.set_webhook_enc(
            all_scope(), conn, project_id=proj.slug,
            token="https://open.feishu.cn/open-apis/bot/v2/hook/roundtrip",
            master_key=master_key,
        )
        # 主机资产：两台（启用 / 停用各一）
        host_dao.upsert_asset(
            all_scope(), conn, project_id=proj.slug,
            ip="10.0.0.10", type="linux", environment="production",
            notes="web 节点 1", collection_method="ssh",
        )
        host_dao.upsert_asset(
            all_scope(), conn, project_id=proj.slug,
            ip="10.0.0.11", type="linux", environment="staging",
            notes="web 节点 2", collection_method="agent",
        )
        host_dao.set_enabled_many(
            all_scope(), conn, proj.slug, ["10.0.0.11"], enabled=False,
        )
        grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
        conn.close()
        return {"alice": alice, "proj_slug": proj.slug}
    except Exception:
        conn.close()
        raise


def _login_as(client, username):
    token = extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _csrf(client, path):
    return extract_csrf(client.get(path).text)


class TestExportImportRoundtrip:
    """导出 → 导入闭环：导出加密包，解密后与原始数据逐字段比对。"""

    def test_roundtrip_includes_http_and_db(self, roundtrip_world, server_app, tmp_path):
        """导出包含 HTTP 检查项与数据库实例，解密后字段与原始 SQLite 一致。"""
        app, master_key = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        # 1. 导出
        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "data" in body
        assert "filename" in body

        # 2. 解密验证
        envelope = json.loads(body["data"])
        assert envelope["encrypted"] is True

        bundle_path = tmp_path / "roundtrip.iims.json"
        bundle_path.write_text(body["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
        assert len(bundle.projects) == 1

        project = bundle.projects[0]
        http_targets = [t for t in project.targets if t.enabled]
        db_instances = [d for d in project.db_instances if d.enabled]

        assert len(http_targets) == 1
        assert http_targets[0].name == "闭环HTTP"
        assert http_targets[0].url == "https://roundtrip.example.com"

        assert len(db_instances) == 1
        assert db_instances[0].name == "闭环DB"
        assert db_instances[0].host == "10.0.0.99"
        assert db_instances[0].password == "roundtrip_pw_123"

    def test_roundtrip_includes_webhook(self, roundtrip_world, server_app, tmp_path):
        """导出包含飞书 webhook 密文，解密后与原始 SQLite 一致。"""
        app, master_key = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        envelope = json.loads(resp.json()["data"])
        bundle_path = tmp_path / "webhook_roundtrip.iims.json"
        bundle_path.write_text(resp.json()["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)

        project = bundle.projects[0]
        share = project.share or {}
        webhook = share.get("feishu_webhook")
        assert webhook is not None, "导出包中应包含飞书 webhook"
        assert "roundtrip" in webhook

    def test_roundtrip_strips_passwords_when_not_included(self, roundtrip_world, server_app, tmp_path):
        """不包含密码时，导出的包中数据库实例没有 password 字段。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        envelope = json.loads(resp.json()["data"])
        payload = core_bundle._open(envelope, PP)
        project_entry = payload["projects"][0]
        for inst in project_entry.get("db_instances") or []:
            assert "password" not in inst

    def test_roundtrip_import_to_new_project(self, roundtrip_world, server_app, server_admin, tmp_path):
        """导出的包可以成功上传到导入页面（第1步：预览）——用超管账号执行导入。"""
        app, _ = server_app
        admin_user, _ = server_admin

        # 1. 用 alice 导出
        client = TestClient(app)
        _login_as(client, "rt_alice")

        export_resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": _csrf(client, f"/projects/{roundtrip_world['proj_slug']}"),
            },
        )
        assert export_resp.status_code == 200

        # 2. 将导出包写入临时文件
        envelope_data = export_resp.json()["data"]
        bundle_path = tmp_path / "import_test.iims.json"
        bundle_path.write_text(envelope_data, encoding="utf-8")

        # 3. 用超管登录并上传到导入页面（第1步：预览）
        ADMIN_PASSWORD = "RootSecret123"
        admin_client = TestClient(app)
        admin_token = extract_csrf(admin_client.get("/login").text)
        admin_client.post(
            "/login",
            data={
                "username": "root",
                "password": ADMIN_PASSWORD,
                "csrf_token": admin_token,
            },
            follow_redirects=False,
        )

        upload_resp = admin_client.post(
            "/projects/import",
            data={
                "passphrase": PP,
                "csrf_token": _csrf(admin_client, "/projects/import"),
            },
            files={"file": ("import_test.iims.json", bundle_path.read_text(encoding="utf-8"), "application/json")},
        )
        assert upload_resp.status_code == 200, f"导入预览返回 {upload_resp.status_code}: {upload_resp.text[:500]}"
        # 预览页面应显示项目信息
        assert "闭环测试项目" in upload_resp.text or "导入预览" in upload_resp.text

    def test_roundtrip_no_password_on_server_when_export_excluded(self, roundtrip_world, server_app):
        """服务端不导出密码时，响应 envelope 中不包含密码信息。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        envelope = json.loads(resp.json()["data"])
        payload = core_bundle._open(envelope, PP)
        project_entry = payload["projects"][0]

        for inst in project_entry.get("db_instances") or []:
            assert "password" not in inst, "不包含密码时不应有 password 字段"

    def test_roundtrip_includes_host_assets(self, roundtrip_world, server_app, tmp_path):
        """导出包含主机资产（启用 / 停用各一），解密后字段与原始 SQLite 一致。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        bundle_path = tmp_path / "host_roundtrip.iims.json"
        bundle_path.write_text(resp.json()["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)

        project = bundle.projects[0]
        hosts = list(project.host_assets)
        assert len(hosts) == 2, f"应有两台主机（启用 + 停用），实际 {len(hosts)}"

        by_ip = {h.ip: h for h in hosts}
        assert "10.0.0.10" in by_ip
        assert "10.0.0.11" in by_ip

        h1 = by_ip["10.0.0.10"]
        assert h1.type == "linux"
        assert h1.environment == "production"
        assert h1.notes == "web 节点 1"
        assert h1.enabled is True
        assert h1.collection_method == "ssh"

        h2 = by_ip["10.0.0.11"]
        assert h2.environment == "staging"
        assert h2.enabled is False, "停用主机的 enabled 应为 False"
        assert h2.collection_method == "agent"

    def test_roundtrip_import_writes_hosts(self, roundtrip_world, server_app, tmp_path):
        """导出包导入后，主机资产被正确写入项目的 host_assets 表。

        用 ``overwrite`` 模式：先把项目存在的事实抛开，重置 host_assets 表再写。
        """
        from iims_server import bundle_import

        app, master_key = server_app
        # 用 alice 导出
        client = TestClient(app)
        _login_as(client, "rt_alice")
        export_resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": _csrf(client, f"/projects/{roundtrip_world['proj_slug']}"),
            },
        )
        assert export_resp.status_code == 200

        envelope_data = export_resp.json()["data"]
        bundle_path = tmp_path / "import_with_hosts.iims.json"
        bundle_path.write_text(envelope_data, encoding="utf-8")

        conn = db.connect(paths.db_file())
        try:
            from iims_server.dao.scope import all_scope
            # 先清空本地主机，再 overwrite 导入 —— 直接走 adapter 验证落库语义
            existing = host_dao.list_assets(all_scope(), conn, roundtrip_world['proj_slug'])
            for asset in existing:
                host_dao.delete_asset(
                    all_scope(), conn, roundtrip_world['proj_slug'], asset.ip,
                )
            bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
            bundle_key = core_bundle.bundle_key(bundle.projects[0])

            report = bundle_import.apply(
                bundle_path, passphrase=PP,
                modes={bundle_key: "overwrite"},
                scope=all_scope(), conn=conn, master_key=master_key, backup=False,
            )
            assert len(report.overwritten) >= 1, "应当 overwrite 命中已有项目"

            rows = host_dao.list_assets(all_scope(), conn, roundtrip_world['proj_slug'])
            ips = sorted(r.ip for r in rows)
            assert ips == ["10.0.0.10", "10.0.0.11"], f"导出的主机资产应被落库，实际 {ips}"
            # 停用状态保留
            enabled_map = {r.ip: r.enabled for r in rows}
            assert enabled_map["10.0.0.10"] is True
            assert enabled_map["10.0.0.11"] is False
        finally:
            conn.close()
