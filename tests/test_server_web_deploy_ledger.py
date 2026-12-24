"""项目部署台账正常入口、引用控制和拓扑的离线验收。"""

import json

import pytest

from iims_server import paths
from iims_server.dao import cmdb, host_monitor, memberships, projects
from iims_server.dao import deploy_assets as assets
from iims_server.dao.scope import all_scope, for_projects
from iims_server.deploy_ledger import BUILTIN_MODELS
from iims_server.models import now_text
from tests.conftest import extract_csrf


@pytest.fixture
def world(server_client, server_conn, server_project, server_admin, login):
    slug = server_project.slug
    root, password = server_admin
    assert login("root", password).status_code in (200, 303)
    base = f"/projects/{slug}/cmdb"
    token = extract_csrf(server_client.get(base).text)
    scope = all_scope()
    host_monitor.upsert_asset(scope, server_conn, slug, "192.0.2.3", "应用服务器", "预发", "")
    asset = cmdb.create_asset(scope, server_conn, slug, asset_type="host", asset_key="192.0.2.3")
    return server_client, server_conn, slug, base, token, asset.id, root.id


def _add(world, kind, data):
    client, conn, slug, base, token, *_ = world
    model = BUILTIN_MODELS[kind]
    original = {row["id"] for row in assets.list_entries(all_scope(), conn, slug, model)}
    response = client.post(f"{base}/{kind}", data={**data, "csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    return next(row["id"] for row in assets.list_entries(all_scope(), conn, slug, model) if row["id"] not in original)


def _create_catalog(world):
    app = _add(world, "apps", {"name": "门户应用", "kind": "application"})
    service = _add(world, "apps", {"name": "门户服务", "kind": "service", "parent_id": app})
    env = _add(world, "environments", {"name": "预发环境", "kind": "staging"})
    artifact = _add(world, "artifacts", {"app_id": service, "version": "1.2.3", "kind": "package",
                                        "reference": "repo://repo.test/web/1.2.3.tar.gz"})
    binding = _add(world, "targets", {"app_id": service, "environment_id": env, "asset_id": world[5]})
    return app, service, env, artifact, binding


def test_catalog_crud_and_existing_cmdb_asset_protection(world):
    client, conn, slug, base, token, asset_id, _ = world
    app, service, env, artifact, binding = _create_catalog(world)
    for kind, entry_id, data in (
        ("apps", service, {"name": "门户服务更新", "kind": "service", "parent_id": app}),
        ("environments", env, {"name": "预发环境更新", "kind": "staging"}),
        ("artifacts", artifact, {"app_id": service, "version": "1.2.3", "kind": "image",
                                 "reference": "registry.test/web:1.2.3", "note": "更新证据"}),
        ("targets", binding, {"app_id": service, "environment_id": env, "asset_id": asset_id, "role": "web"}),
    ):
        page = client.get(f"{base}/{kind}/{entry_id}/edit")
        assert page.status_code == 200 and "编辑" in page.text
        assert client.post(f"{base}/{kind}/{entry_id}/update", data=data).status_code == 400
        assert client.post(f"{base}/{kind}/{entry_id}/update", data={**data, "csrf_token": token},
                           follow_redirects=False).status_code == 303
        assert client.post(f"{base}/{kind}/{entry_id}/delete", data={}).status_code == 400
    blocked = client.post(f"{base}/assets/{asset_id}/delete", data={"csrf_token": token})
    assert blocked.status_code == 200 and assets.ASSET_REFERENCED in blocked.text
    assert cmdb.get_asset(all_scope(), conn, slug, asset_id) is not None
    child = client.post(f"{base}/apps/{app}/delete", data={"csrf_token": token})
    assert "仍有子服务" in child.text
    change_kind = client.post(
        f"{base}/apps/{app}/update", data={"csrf_token": token, "name": "门户应用", "kind": "service"},
    )
    assert "解除子服务" in change_kind.text
    for kind, entry_id in (("targets", binding), ("artifacts", artifact), ("environments", env),
                           ("apps", service), ("apps", app)):
        response = client.post(f"{base}/{kind}/{entry_id}/delete", data={"csrf_token": token}, follow_redirects=False)
        assert response.status_code == 303
        assert assets.get_entry(all_scope(), conn, slug, BUILTIN_MODELS[kind], entry_id) is None
    details = conn.execute(
        "SELECT action,detail_json FROM audit_log WHERE action LIKE 'change_deploy_%'",
    ).fetchall()
    assert {json.loads(row["detail_json"])["op"] for row in details} == {"create", "update", "delete"}
    assert all("reference" not in json.loads(row["detail_json"]) for row in details)


def test_history_blocks_deletion_and_topology_is_derived(world):
    client, conn, slug, base, token, asset_id, user_id = world
    _, service, env, artifact, binding = _create_catalog(world)
    stamp = now_text()
    for index, version in enumerate(("0.9.7", "2.3.9")):
        order = f"order-{index}"
        conn.execute(
            "INSERT INTO deploy_order(scope,id,title,reason,status,app_id,environment_id,template_id,artifact_id,"
            "spec_json,spec_hash,requested_by,requested_at,expires_at,created_at,updated_at) "
            "VALUES(?,?, '历史订单','既有变更','approved',?,?, 'template',?,?,?,?,?,?,?,?)",
            (slug, order, service, env, artifact, json.dumps({"artifact": {"version": version}}),
             "fixture-hash", user_id, stamp, stamp, stamp, stamp),
        )
        conn.execute(
            "INSERT INTO deploy_order_target(scope,order_id,seq,target_id,asset_id,asset_type,asset_key,asset_name) "
            "VALUES(?,?,0,?,?,'host','192.0.2.3','预发服务器')", (slug, order, binding, asset_id),
        )
        conn.execute(
            "INSERT INTO deploy_run(scope,order_id,app_id,environment_id,status,executor_kind,requested_by,"
            "queued_at,finished_at) VALUES(?,?,?,?,'succeeded','script',?,?,?)",
            (slug, order, service, env, user_id, stamp, stamp),
        )
    for kind, entry_id in (("apps", service), ("environments", env), ("artifacts", artifact), ("targets", binding)):
        page = client.post(f"{base}/{kind}/{entry_id}/delete", data={"csrf_token": token})
        assert page.status_code == 200 and "被部署需求单引用" in page.text
    conn.execute("DELETE FROM host_assets WHERE scope = ?", (slug,))
    graph = client.get(f"{base}/topology")
    assert graph.status_code == 200
    assert "来源已删除" in graph.text and "门户服务" in graph.text and "预发环境" in graph.text
    assert "2.3.9" in graph.text and "0.9.7" not in graph.text


def test_scope_role_and_sensitive_artifact(world, server_user, login):
    client, conn, slug, base, token, _, _ = world
    app = _add(world, "apps", {"name": "合法应用", "kind": "application"})
    sibling = projects.create(all_scope(), conn, name="其他项目")
    with pytest.raises(PermissionError):
        assets.list_entries(for_projects([slug]), conn, sibling.slug, BUILTIN_MODELS["apps"])
    page = client.post(
        f"{base}/artifacts", data={"csrf_token": token, "app_id": app, "version": "1.2.3",
                                  "kind": "package", "reference": "https://user:fake-secret@repo.test/p"},
    )
    assert page.status_code == 200 and "凭据" in page.text and "fake-secret" not in page.text
    assert not assets.list_entries(all_scope(), conn, slug, BUILTIN_MODELS["artifacts"])
    assert "fake-secret" not in "\n".join(row[0] for row in conn.execute("SELECT detail_json FROM audit_log"))
    package_dir = paths.deploy_root() / "artifacts" / "packages"
    package_dir.mkdir(parents=True)
    (package_dir / "web.jar").touch()
    entry = _add(world, "artifacts", {"app_id": app, "version": "1.2.4", "kind": "jar",
                                     "reference": "./packages//web.jar"})
    assert assets.get_entry(all_scope(), conn, slug, BUILTIN_MODELS["artifacts"], entry)["reference"] == "packages/web.jar"
    user, password = server_user
    memberships.grant(conn, user_id=user.id, project_id=slug, role_code="viewer")
    assert login(user.username, password).status_code in (200, 303)
    assert client.get(f"{base}/apps").status_code == 200
    assert client.get(f"{base}/apps/{app}/edit").status_code == 404
    assert client.post(f"{base}/apps", data={}).status_code == 404
    assert client.get(f"/projects/{sibling.slug}/cmdb/apps").status_code == 404
