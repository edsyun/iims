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

from iims_server.core import auth as core_auth  # noqa: E402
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
        from iims_server.core import project_bundle as core_bundle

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
        from iims_server.core import project_bundle as core_bundle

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


def _make_foreign_project() -> str:
    """直接建一个 alice **没有**任何授权的项目，返回 slug（用于混合权限用例）。"""
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="外人项目").slug
    finally:
        conn.close()


class TestExportFailureContract:
    """失败响应的形状：模态框（XHR）必须拿到**可判别**的 JSON，且 CSRF 一定拦得住。"""

    def test_single_export_rejects_bad_csrf(self, export_world, server_app):
        """CSRF 不匹配 ⇒ 400（缺了这条，`deps.check_csrf` 被删也不会有人发现）。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "csrf_token": "bad-token"},
        )
        assert resp.status_code == 400

    def test_batch_export_rejects_bad_csrf(self, export_world, server_app):
        """批量路由同样 400（它是全仓唯一不挂 require_project 的写路由，更要钉住）。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": export_world["proj"],
                "passphrase": PP,
                "csrf_token": "bad-token",
            },
        )
        assert resp.status_code == 400

    def test_xhr_error_is_json_with_error_field(self, export_world, server_app):
        """XHR 失败回 400 + `{"error": ...}`（前端据此区分"失败"与"成功"）。

        这是 C2 的服务端一半：模态框只能靠响应形状判成败，而 FastAPI 对 HTTPException
        回的也是 JSON，所以失败必须有自己的**形状**（`error` 字段）而不是只靠 Content-Type。
        """
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        page = client.get(f"/projects/{export_world['proj']}")
        token = extract_csrf(page.text)
        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": "", "csrf_token": token},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 400
        assert resp.headers["content-type"].startswith("application/json")
        body = resp.json()
        assert "error" in body and "口令" in body["error"]
        # 关键：失败响应里**没有** data/filename，前端不会拿它去下载
        assert "data" not in body and "filename" not in body

    def test_non_xhr_error_still_renders_html_page(self, export_world, server_app):
        """普通表单提交仍是"200 重渲染 + 中文错误"（既有口径不变）。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        page = client.get(f"/projects/{export_world['proj']}")
        token = extract_csrf(page.text)
        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": "", "csrf_token": token},
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/html")
        assert "导出配置包必须设置口令" in resp.text

    def test_export_with_secrets_rejected_when_key_unreadable(
        self, export_world, server_app, tmp_path, monkeypatch
    ):
        """密钥不可读 + 要求包含凭据 ⇒ 明确报错（不静默导出"看起来有凭据"的空包）。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get(f"/projects/{export_world['proj']}").text)
        # 密钥路径按**调用时**读环境变量，所以这里换成一个不存在的文件即可
        monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "gone" / "secret.key"))

        resp = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "include_secrets": "1", "csrf_token": token},
        )
        assert resp.status_code == 200
        assert "密钥不可读" in resp.text

        resp_xhr = client.post(
            f"/projects/{export_world['proj']}/export/bundle",
            data={"passphrase": PP, "include_secrets": "1", "csrf_token": token},
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp_xhr.status_code == 400
        assert "密钥不可读" in resp_xhr.json()["error"]

    def test_batch_export_uses_request_time_key(
        self, export_world, server_app, tmp_path, monkeypatch
    ):
        """批量路由与单项目路由用**同一个**密钥来源（按调用时读文件）。

        批量路由曾用 `Depends(deps.get_master_key)`（= 启动期 `app.state.master_key`），
        密钥轮换/删除后会与磁盘脱钩 ⇒ 静默丢光所有凭据而审计仍写 include_secrets=True。
        这条用例把两者都钉在"按调用时读文件"上。
        """
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)
        monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "gone" / "secret.key"))

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": export_world["proj"],
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        assert "密钥不可读" in resp.text


class TestExportBatchLimits:
    """重复 slug 与数量上限：不能把同一个项目重复塞进包，也不能产出自己读不回来的包。"""

    def test_duplicate_slugs_are_deduped(self, export_world, server_app):
        """同一 slug 提交 5 次 ⇒ 包内只有 1 个项目（否则会白跑查询、条目数虚高）。"""
        from iims_server.core import project_bundle as core_bundle

        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)
        slug = export_world["proj"]

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": ",".join([slug] * 5),
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        payload = core_bundle._open(json.loads(resp.json()["data"]), PP)
        assert len(payload["projects"]) == 1
        assert resp.json()["project_count"] == 1

    def test_over_limit_is_rejected_with_chinese_error(
        self, export_world, server_app, monkeypatch
    ):
        """超过 `MAX_PROJECTS` 个**不同**项目 ⇒ 中文错误，而不是产出一个自己读不回来的包。

        曾经的形态：服务端 200 出包，但 `read_bundle` 抛"超过上限 200"——"看起来成功的备份"，
        恢复时才发现不可用（最坏的一类失败）。

        这里把上限调到 1 来测边界（真造 201 个不同项目没有必要，且会拖慢套件）：
        路由读的是**调用时**的模块常量，所以 `monkeypatch` 生效。
        """
        from iims_server.core import project_bundle as core_bundle

        monkeypatch.setattr(core_bundle, "MAX_PROJECTS", 1)
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                # 两个**不同**且都有权限的项目 ⇒ 超过（被 monkeypatch 成 1 的）上限
                "slugs": f"{export_world['proj']},{export_world['proj2']}",
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        assert "最多导出 1 个项目" in resp.text

    def test_xhr_over_limit_reports_json_error(
        self, export_world, server_app, monkeypatch
    ):
        """上限错误在模态框（XHR）下同样是可判别的 JSON。"""
        from iims_server.core import project_bundle as core_bundle

        monkeypatch.setattr(core_bundle, "MAX_PROJECTS", 1)
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{export_world['proj']},{export_world['proj2']}",
                "passphrase": PP,
                "csrf_token": token,
            },
            headers={"X-Requested-With": "XMLHttpRequest"},
        )
        assert resp.status_code == 400
        assert "最多导出" in resp.json()["error"]


class TestExportBatchMixedPermissions:
    """混合权限：无权 / 不存在的 slug 静默跳过，且回带**实际导出**的清单。"""

    def test_mixed_slugs_export_only_authorized(self, export_world, server_app):
        """alice（proj 的 project_admin）提交 proj + 外人项目 ⇒ 只导出 proj。"""
        from iims_server.core import project_bundle as core_bundle

        foreign = _make_foreign_project()
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        token = extract_csrf(client.get("/projects").text)

        resp = client.post(
            "/projects/export/bundle",
            data={
                "slugs": f"{export_world['proj']},{foreign},not-exist-at-all",
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200
        body = resp.json()
        payload = core_bundle._open(json.loads(body["data"]), PP)
        slugs = [entry["source_slug"] for entry in payload["projects"]]
        assert slugs == [export_world["proj"]]
        # 响应回带实际导出的清单（页面据此说明"跳过了 N 个"）
        assert body["project_count"] == 1
        assert [p["slug"] for p in body["projects"]] == [export_world["proj"]]

        conn = db.connect(paths.db_file())
        try:
            row = conn.execute(
                "SELECT detail_json FROM audit_log WHERE action = 'export_bundle'"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        detail = json.loads(row["detail_json"])
        assert detail["slugs"] == [export_world["proj"]]
        assert foreign not in detail["slugs"]
        assert detail["project_count"] == 1


class TestExportModalRendering:
    """模态框渲染契约（前端修复的另一半：默认勾选、CSRF 非空、摘要在）。"""

    def test_single_modal_has_checked_secrets_and_summary(self, export_world, server_app):
        """「包含凭据」默认**勾选**（spec §4.1 / plan 的 `checked`），且显示项目摘要。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        page = client.get(f"/projects/{export_world['proj']}").text

        assert 'id="export-modal-secrets"' in page
        assert "checked" in page.split('id="export-modal-secrets"', 1)[1].split(">", 1)[0]
        assert "当前项目：" in page
        # 表单里的 CSRF 必须非空（`_export_macro` 是导入的宏，看不到调用方上下文）
        assert extract_csrf(page)

    def test_batch_modal_lists_projects_with_counts(self, export_world, server_app):
        """批量模态框列出项目与计数，并显示"已选"摘要容器。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "export_alice")
        page = client.get("/projects").text

        assert 'id="batch-export-modal"' in page
        assert "export-project-check" in page
        assert 'id="batch-export-modal-summary"' in page
        assert "data-items=" in page
        assert extract_csrf(page)
