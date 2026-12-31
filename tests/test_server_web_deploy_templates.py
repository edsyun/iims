"""部署模板的四类入口、敏感字段和引用保护。"""

import json
from datetime import datetime, timedelta, timezone

import pytest

from iims_server import paths
from iims_server.dao import deploy_assets, deploy_templates, memberships, projects
from iims_server.dao.scope import all_scope
from iims_server.deploy_ledger import BUILTIN_MODELS
from iims_server.models import now_text
from tests.conftest import extract_csrf


@pytest.fixture
def world(server_client, server_conn, server_project, server_admin, login):
    user, password = server_admin
    assert login(user.username, password).status_code in (200, 303)
    slug = server_project.slug
    app = deploy_assets.save_entry(
        all_scope(), server_conn, slug, BUILTIN_MODELS["apps"],
        {"name": "模板应用", "kind": "application"}, user_id=user.id,
    )
    base = f"/projects/{slug}/deploy/templates"
    token = extract_csrf(server_client.get(base).text)
    root = paths.deploy_root()
    for name in ("scripts", "playbooks", "charts", "manifests"):
        (root / name).mkdir(parents=True)
    (root / "scripts" / "run").touch(mode=0o700)
    (root / "playbooks" / "web.yml").touch()
    (root / "charts" / "web").mkdir()
    (root / "manifests" / "web.yml").touch()
    return server_client, server_conn, slug, base, token, app, user.id


def _form(world, kind, definition, **extra):
    return {
        "csrf_token": world[4], "name": f"交付模板 {kind}", "app_id": world[5], "executor_kind": kind,
        "definition_json": json.dumps(definition), "param_schema_json": "[]", **extra,
    }


@pytest.mark.parametrize(("kind", "definition"), [
    ("script", {"script": "./run", "args": ["run", "{{artifact.version}}"]}),
    ("ansible", {"playbook": "web.yml"}),
    ("helm", {"chart": "web", "release": "web", "namespace": "test"}),
    ("kubectl", {"manifest": "web.yml", "namespace": "test"}),
])
def test_templates_are_persisted_edited_and_scoped(world, kind, definition):
    client, conn, slug, base, token, _, _ = world
    form = _form(world, kind, definition)
    assert client.post(base, data={**form, "csrf_token": ""}).status_code == 400
    assert client.post(base, data=form, follow_redirects=False).status_code == 303
    [template] = deploy_templates.list_templates(all_scope(), conn, slug)
    item = template["id"]
    edit = f"{base}/{item}/edit"
    assert client.get(edit).status_code == 200
    assert client.post(f"{base}/{item}/update", data={**form, "note": "版本说明"},
                       follow_redirects=False).status_code == 303
    after = deploy_templates.get_template(all_scope(), conn, slug, item)
    assert after["note"] == "版本说明" and after["executor_kind"] == kind
    expected = {**definition, "script": "run"} if kind == "script" else definition
    assert json.loads(after["definition_json"]) == expected
    assert token and "交付模板" in client.get(base).text
    assert client.post(f"{base}/{item}/delete", data={"csrf_token": token}, follow_redirects=False).status_code == 303
    assert not deploy_templates.list_templates(all_scope(), conn, slug)


def test_rejected_template_does_not_echo_or_store_secret(world):
    client, conn, slug, base, _, _, _ = world
    probe = "synthetic-secret-probe-1"
    for changes in (
        {"definition_json": json.dumps({"script": "run", "args": [f"token={probe}"]})},
        {"param_schema_json": json.dumps([{"name": "flag", "label": f"api_key={probe}",
                                          "required": False, "type": "boolean"}])},
        {"definition_json": '{"script":"run","script":"bad","args":[]}'},
    ):
        response = client.post(base, data=_form(world, "script", {"script": "run", "args": []}, **changes))
        assert response.status_code == 200 and 'role="alert"' in response.text
        assert probe not in response.text
    assert not deploy_templates.list_templates(all_scope(), conn, slug)
    assert not conn.execute("SELECT 1 FROM audit_log WHERE action='change_deploy_template'").fetchone()


def test_template_deletion_protects_active_orders(world, server_user, login):
    client, conn, slug, base, token, app, user_id = world
    form = _form(world, "kubectl", {"manifest": "web.yml"})
    assert client.post(base, data=form, follow_redirects=False).status_code == 303
    [item] = deploy_templates.list_templates(all_scope(), conn, slug)
    stamp = datetime.now(timezone.utc)
    other = projects.create(all_scope(), conn, name="外部模板项目")
    assert client.get(f"/projects/{other.slug}/deploy/templates/{item['id']}/edit").status_code == 404
    conn.execute(
        "INSERT INTO deploy_order(scope,id,title,reason,app_id,environment_id,template_id,artifact_id,"
        "spec_json,spec_hash,requested_by,requested_at,expires_at,created_at,updated_at) "
        "VALUES(?,'ord','需求','原因',?,'env',?,'artifact','{}','hash',?,?,?,?,?)",
        (slug, app, item["id"], user_id, now_text(stamp), now_text(stamp + timedelta(hours=24)),
         now_text(stamp), now_text(stamp)),
    )
    delete = f"{base}/{item['id']}/delete"
    blocked = client.post(delete, data={"csrf_token": token})
    assert blocked.status_code == 200 and "未完成" in blocked.text
    conn.execute("UPDATE deploy_order SET status='approved' WHERE scope=?", (slug,))
    conn.execute(
        "INSERT INTO deploy_run(scope,order_id,app_id,environment_id,status,executor_kind,requested_by,queued_at) "
        "VALUES(?,'ord',?,'env','running','kubectl',?,?)", (slug, app, user_id, now_text(stamp)),
    )
    assert "未完成" in client.post(delete, data={"csrf_token": token}).text
    conn.execute("UPDATE deploy_run SET status='succeeded' WHERE scope=?", (slug,))

    viewer, password = server_user
    memberships.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
    assert login(viewer.username, password).status_code in (200, 303)
    assert client.get(base).status_code == 200
    assert client.get(f"{base}/{item['id']}/edit").status_code == 404
    assert client.post(delete, data={}).status_code == 404
    deploy_templates.delete_template(all_scope(), conn, slug, item["id"], user_id=user_id)
    assert conn.execute("SELECT spec_json FROM deploy_order WHERE id='ord'").fetchone()[0] == "{}"
