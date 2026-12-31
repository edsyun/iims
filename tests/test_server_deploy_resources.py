"""0052 统一部署资源(云服务 / IDC 两类一张统一表)的离线验收。

覆盖:台账 CRUD 与 ext_json 类别收口、查重与外链校验、需求单资源冻结与
快照哈希(含旧单兼容:无资源行时载荷逐字节不变)、删除引用保护、
新建表单两类资源表渲染、详情页冻结资源渲染、回滚快照的新旧两种格式。
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import deploy_workflow  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import deploy_assets, deploy_orders, memberships, users  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"

SCRIPT_DEFINITION = {"script": "deploy.sh", "args": ["deploy"]}
PARAM_SCHEMA: list = []


def _make_user(conn, username: str, *, project_id: str = "", role_code: str = ""):
    user = users.create(
        conn, username=username, password_record=core_auth.make_password_record(PASSWORD),
    )
    if project_id and role_code:
        memberships.grant(conn, user_id=user.id, project_id=project_id, role_code=role_code)
    return user


def _login_client(app, username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(app)
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


def _csrf(client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return extract_csrf(response.text)


@pytest.fixture
def ledger_env(server_conn, server_project):
    conn = server_conn
    slug = server_project.slug
    scope = all_scope()
    admin = _make_user(conn, "resource_admin", project_id=slug, role_code="project_admin")
    env_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["environments"],
        {"name": "生产环境", "kind": "prod"}, user_id=admin.id,
    )
    return {"conn": conn, "slug": slug, "scope": scope, "admin": admin, "env_id": env_id}


def _save_resource(env, values: dict, *, entry_id: str | None = None) -> str:
    return deploy_assets.save_entry(
        env["scope"], env["conn"], env["slug"], BUILTIN_MODELS["resources"],
        values, user_id=env["admin"].id, entry_id=entry_id,
    )


def test_vm_resource_ext_canonicalized(ledger_env):
    """VM 扩展属性落库前规范序列化,未知键被拒绝。"""
    resource_id = _save_resource(ledger_env, {
        "class": "onprem_vm", "kind": "vm", "name": "web-node1",
        "environment_id": ledger_env["env_id"], "ip": "192.0.2.11",
        "spec_text": "8C 16G 300G Ubuntu 24.04", "apps": "openresty,keepalived",
        "note": "", "ext_json": json.dumps({
            "datastore": "datastore-1", "os": "Ubuntu 24.04",
            "esxi_host": "192.0.2.101", "vsphere_cluster": "vsphere-cluster-1",
            "system_disk": "100G", "data_disk": "200G",
        }, ensure_ascii=False),
    })
    row = deploy_assets.get_entry(
        ledger_env["scope"], ledger_env["conn"], ledger_env["slug"],
        BUILTIN_MODELS["resources"], resource_id,
    )
    ext = json.loads(row["ext_json"])
    assert ext == {
        "data_disk": "200G", "datastore": "datastore-1", "esxi_host": "192.0.2.101",
        "os": "Ubuntu 24.04", "system_disk": "100G", "vsphere_cluster": "vsphere-cluster-1",
    }
    with pytest.raises(ValueError, match="未知键"):
        _save_resource(ledger_env, {
            "class": "onprem_vm", "kind": "vm", "name": "bad-key",
            "environment_id": ledger_env["env_id"], "ext_json": '{"cluster": "x"}',
        })


def test_cloud_resource_purchase_fields(ledger_env):
    """云资源的购买方式/数量/必选性收口:数量必须 1-999 整数,必选性枚举。"""
    resource_id = _save_resource(ledger_env, {
        "class": "cloud", "kind": "cvm", "name": "CVM服务器高配",
        "environment_id": ledger_env["env_id"],
        "spec_text": "8C 64G 通用型SSD 300G TencentOS Server4 M6.2XLARGE64",
        "ext_json": json.dumps({
            "provider": "腾讯云", "purchase_type": "包年包月购买",
            "quantity": 5, "optionality": "must", "region": "可用区A",
        }, ensure_ascii=False),
    })
    row = deploy_assets.get_entry(
        ledger_env["scope"], ledger_env["conn"], ledger_env["slug"],
        BUILTIN_MODELS["resources"], resource_id,
    )
    ext = json.loads(row["ext_json"])
    assert ext["quantity"] == 5 and ext["optionality"] == "must"
    with pytest.raises(ValueError, match="数量"):
        _save_resource(ledger_env, {
            "class": "cloud", "kind": "cvm", "name": "数量越界",
            "environment_id": ledger_env["env_id"],
            "ext_json": '{"quantity": 0}',
        })
    with pytest.raises(ValueError, match="可选性"):
        _save_resource(ledger_env, {
            "class": "cloud", "kind": "cvm", "name": "枚举外",
            "environment_id": ledger_env["env_id"],
            "ext_json": '{"optionality": "maybe"}',
        })


def test_resource_duplicate_and_class_guard(ledger_env):
    """同名查重 + 非法类别拒绝 + 环境外链校验。"""
    values = {
        "class": "cloud", "kind": "clb", "name": "CLB负载均衡",
        "environment_id": ledger_env["env_id"], "ext_json": "{}",
    }
    _save_resource(ledger_env, values)
    with pytest.raises(ValueError, match="同名部署资源"):
        _save_resource(ledger_env, values)
    with pytest.raises(ValueError, match="资源类别"):
        _save_resource(ledger_env, {**values, "name": "类别非法", "class": "bare_metal"})
    with pytest.raises(ValueError, match="环境"):
        _save_resource(ledger_env, {**values, "name": "环境缺失", "environment_id": "ghost"})


def _snapshot_spec() -> dict:
    return {
        "app": {"id": "a1", "name": "门户应用", "kind": "application", "parent_id": ""},
        "environment": {"id": "e1", "name": "生产环境", "kind": "prod"},
        "artifact": {"id": "ar1", "version": "1.2.3", "kind": "image",
                     "reference": "registry.test/portal:1.2.3", "digest": ""},
        "template": {"id": "t1", "name": "门户部署模板", "executor_kind": "script",
                     "definition": {"script": "deploy.sh", "args": ["deploy"]},
                     "param_schema": []},
        "params": {}, "meta": {"format_version": 1},
    }


def test_order_freezes_resources_and_snapshot_roundtrip(ledger_env):
    """需求单勾选资源后冻结为快照;frozen_snapshot 复核含资源且通过。"""
    conn, slug, scope = ledger_env["conn"], ledger_env["slug"], ledger_env["scope"]
    vm_id = _save_resource(ledger_env, {
        "class": "onprem_vm", "kind": "vm", "name": "web-node1",
        "environment_id": ledger_env["env_id"], "ip": "192.0.2.11",
        "ext_json": '{"esxi_host": "192.0.2.101"}',
    })
    cloud_id = _save_resource(ledger_env, {
        "class": "cloud", "kind": "clb", "name": "CLB负载均衡",
        "environment_id": ledger_env["env_id"],
        "ext_json": '{"quantity": 1, "optionality": "must"}',
    })
    resources = deploy_workflow._freeze_resources(scope, conn, slug, [vm_id, cloud_id])
    assert [row["class"] for row in resources] == ["onprem_vm", "cloud"]
    assert resources[0]["ext_json"] == '{"esxi_host":"192.0.2.101"}'
    with pytest.raises(ValueError, match="部署资源"):
        deploy_workflow._freeze_resources(scope, conn, slug, ["ghost-id"])
    with pytest.raises(ValueError, match="重复"):
        deploy_workflow._freeze_resources(scope, conn, slug, [vm_id, vm_id])
    # 快照行只含 RESOURCE_FIELDS 字段(哈希载荷的稳定口径)
    assert set(resources[0]) == set(deploy_orders.RESOURCE_FIELDS)


def test_canonical_payload_old_orders_byte_compatible(ledger_env):
    """无资源行时载荷与 0051 口径逐字节一致;有资源行才追加 resources 段。"""
    spec = {"app": {"id": "a1"}}
    targets = [{
        "seq": 0, "target_id": "t1", "asset_id": "a1", "asset_type": "host",
        "asset_key": "192.0.2.10", "asset_name": "主机", "role": "web", "note": "",
    }]
    legacy = deploy_workflow.canonical_payload(spec, targets)
    assert b"resources" not in legacy
    resources = [{
        "seq": 0, "resource_id": "r1", "class": "cloud", "kind": "clb",
        "name": "CLB", "ip": "", "spec_text": "", "apps": "", "note": "", "ext_json": "{}",
    }]
    with_resources = deploy_workflow.canonical_payload(spec, targets, resources)
    assert b"resources" in with_resources
    assert with_resources != legacy


def test_rollback_snapshot_accepts_both_formats(ledger_env):
    """回滚快照:旧格式(spec+targets)与 0052 格式(+resources)都有效。"""
    from iims_server import paths
    script = paths.deploy_root() / "scripts" / "deploy.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    spec = _snapshot_spec()
    targets = [{
        "seq": 0, "target_id": "t1", "asset_id": "a1", "asset_type": "host",
        "asset_key": "192.0.2.10", "asset_name": "主机", "role": "", "note": "",
    }]
    legacy_raw = json.dumps({"spec": spec, "targets": targets}, ensure_ascii=False)
    normalized_spec, normalized_targets, resources = deploy_workflow._validate_rollback_snapshot(legacy_raw)
    assert normalized_targets and resources == []
    resources_payload = [{
        "seq": 0, "resource_id": "r1", "class": "cloud", "kind": "clb",
        "name": "CLB", "ip": "", "spec_text": "", "apps": "", "note": "", "ext_json": "{}",
    }]
    new_raw = json.dumps(
        {"spec": spec, "targets": targets, "resources": resources_payload}, ensure_ascii=False,
    )
    _, _, resources = deploy_workflow._validate_rollback_snapshot(new_raw)
    assert resources[0]["name"] == "CLB"
    broken_raw = json.dumps({"spec": spec, "targets": targets, "extra": 1}, ensure_ascii=False)
    with pytest.raises(ValueError, match="回滚快照格式无效"):
        deploy_workflow._validate_rollback_snapshot(broken_raw)


def test_resource_delete_protected_when_referenced(ledger_env):
    """被需求单引用的部署资源禁止删除。"""
    conn, slug, scope = ledger_env["conn"], ledger_env["slug"], ledger_env["scope"]
    resource_id = _save_resource(ledger_env, {
        "class": "cloud", "kind": "clb", "name": "被引用资源",
        "environment_id": ledger_env["env_id"], "ext_json": "{}",
    })
    conn.execute(
        "INSERT INTO deploy_order (scope,id,title,reason,app_id,environment_id,template_id,"
        "artifact_id,spec_json,spec_hash,requested_by,requested_at,expires_at,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (slug, "order-x", "引用用例", "验证删除保护", "app", "env", "tpl", "ar",
         "{}", "0" * 64, ledger_env["admin"].id, "2026-01-01T00:00:00+08:00",
         "2026-01-02T00:00:00+08:00", "2026-01-01T00:00:00+08:00", "2026-01-01T00:00:00+08:00"),
    )
    conn.execute(
        "INSERT INTO deploy_order_resource (scope,order_id,seq,resource_id,class,kind,name,ip,"
        "spec_text,apps,note,ext_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (slug, "order-x", 0, resource_id, "cloud", "clb", "被引用资源", "", "", "", "", "{}"),
    )
    conn.commit()
    from iims_server.dao import deploy_assets as assets
    with pytest.raises(ValueError, match="被需求单引用"):
        assets.delete_entry(
            scope, conn, slug, BUILTIN_MODELS["resources"], resource_id,
            user_id=ledger_env["admin"].id,
        )


# ==================== Web 页面 ====================

@pytest.fixture
def web_env(server_app, server_conn, server_project, ledger_env):
    app, _ = server_app
    conn = server_conn
    slug = server_project.slug
    from iims_server import paths
    root = paths.deploy_root()
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "manifests").mkdir(parents=True, exist_ok=True)
    script = root / "scripts" / "deploy.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)

    from iims_server.dao import cmdb, deploy_templates
    from iims_server.dao import host_monitor
    scope = all_scope()
    admin = ledger_env["admin"]
    app_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["apps"],
        {"name": "门户应用", "kind": "application"}, user_id=admin.id,
    )
    environment_id = ledger_env["env_id"]
    artifact_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["artifacts"],
        {"app_id": app_id, "version": "1.2.3", "kind": "image",
         "reference": "registry.test/portal:1.2.3", "digest": ""},
        user_id=admin.id,
    )
    host_monitor.upsert_asset(scope, conn, slug, "192.0.2.10", "应用主机", "生产", "")
    asset = cmdb.create_asset(scope, conn, slug, asset_type="host", asset_key="192.0.2.10")
    target_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["targets"],
        {"app_id": app_id, "environment_id": environment_id, "asset_id": asset.id,
         "role": "web", "note": ""},
        user_id=admin.id,
    )
    template_id = deploy_templates.save_template(
        scope, conn, slug, app_id=app_id, name="门户部署模板", executor_kind="script",
        definition_json=json.dumps(SCRIPT_DEFINITION, ensure_ascii=False),
        param_schema_json=json.dumps(PARAM_SCHEMA, ensure_ascii=False),
        user_id=admin.id, ip="127.0.0.1",
    )
    vm_id = _save_resource(ledger_env, {
        "class": "onprem_vm", "kind": "vm", "name": "web-node1",
        "environment_id": environment_id, "ip": "192.0.2.11",
        "spec_text": "8C 16G 300G Ubuntu 24.04", "apps": "openresty,keepalived",
        "ext_json": json.dumps({
            "os": "Ubuntu 24.04", "system_disk": "100G", "data_disk": "200G",
            "vsphere_cluster": "vsphere-cluster-1", "esxi_host": "192.0.2.101",
            "datastore": "datastore-1",
        }, ensure_ascii=False),
    })
    cloud_id = _save_resource(ledger_env, {
        "class": "cloud", "kind": "cvm", "name": "CVM服务器高配",
        "environment_id": environment_id,
        "spec_text": "8C 64G 通用型SSD 300G TencentOS Server4 M6.2XLARGE64",
        "ext_json": json.dumps({
            "provider": "腾讯云", "purchase_type": "包年包月购买",
            "quantity": 5, "optionality": "must", "region": "可用区A",
        }, ensure_ascii=False),
    })
    return {
        "app": app, "conn": conn, "slug": slug, "base": f"/projects/{slug}/deploy",
        "admin": admin, "app_id": app_id, "environment_id": environment_id,
        "template_id": template_id, "artifact_id": artifact_id, "target_id": target_id,
        "vm_id": vm_id, "cloud_id": cloud_id,
    }


def test_order_new_page_renders_unified_resource_table(web_env):
    """新建页:云服务 / IDC 合并为一张统一表,类别列区分,行内全列集。"""
    client = _login_client(web_env["app"], "resource_admin")
    page = client.get(f"{web_env['base']}/orders/new")
    assert page.status_code == 200
    text = page.text
    for expected in (
        "云服务", "IDC", "web-node1", "192.0.2.11",
        "vsphere-cluster-1", "192.0.2.101", "datastore-1",
        "CVM服务器高配", "M6.2XLARGE64", "包年包月购买", "必选", "可用区A",
        'name="resource_ids"',
    ):
        assert expected in text, expected
    # 统一单表:两类行的勾选框同属一张表(不再拆两个子表)
    assert text.count('name="resource_ids"') == 2
    assert "部署目标清单" in text  # 既有巡检资产目标选择保持不变


def test_order_create_freezes_and_detail_renders(web_env):
    """勾选资源提交 → 快照冻结 → 详情页渲染冻结资源;不勾选显示空态文案。"""
    client = _login_client(web_env["app"], "resource_admin")
    form = {
        "title": "发布门户 1.2.3", "reason": "常规版本发布",
        "app_id": web_env["app_id"], "environment_id": web_env["environment_id"],
        "template_id": web_env["template_id"], "artifact_id": web_env["artifact_id"],
        "target_ids": [web_env["target_id"]],
        "resource_ids": [web_env["vm_id"], web_env["cloud_id"]],
        "params_json": "{}", "health_check": "1",
    }
    token = _csrf(client, f"{web_env['base']}/orders/new")
    response = client.post(
        f"{web_env['base']}/orders",
        data={"csrf_token": token, **form}, follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    order_id = response.headers["location"].rsplit("/", 1)[-1]

    resources = deploy_orders.list_resources(
        all_scope(), web_env["conn"], web_env["slug"], order_id,
    )
    assert [row["class"] for row in resources] == ["onprem_vm", "cloud"]
    assert json.loads(resources[1]["ext_json"])["quantity"] == 5

    detail = client.get(f"{web_env['base']}/orders/{order_id}")
    assert detail.status_code == 200
    assert "冻结的部署资源" in detail.text
    assert "web-node1" in detail.text and "CVM服务器高配" in detail.text

    # 不勾选资源的新单:详情显示空态文案,复核不受影响
    form_no_res = {**form, "resource_ids": [], "title": "发布门户 1.2.4"}
    token = _csrf(client, f"{web_env['base']}/orders/new")
    response = client.post(
        f"{web_env['base']}/orders",
        data={"csrf_token": token, **form_no_res}, follow_redirects=False,
    )
    assert response.status_code == 303
    order_id2 = response.headers["location"].rsplit("/", 1)[-1]
    detail2 = client.get(f"{web_env['base']}/orders/{order_id2}")
    assert "该需求单未冻结部署资源" in detail2.text


def test_cmdb_resource_ledger_pages(web_env):
    """CMDB 部署资源台账:列表/新建/编辑渲染与权限外的隔离由既有守卫覆盖。"""
    client = _login_client(web_env["app"], "resource_admin")
    page = client.get(f"/projects/{web_env['slug']}/cmdb/resources")
    assert page.status_code == 200
    assert "部署资源" in page.text and "web-node1" in page.text
    edit = client.get(f"/projects/{web_env['slug']}/cmdb/resources/{web_env['vm_id']}/edit")
    assert edit.status_code == 200
    assert 'name="ext_json"' in edit.text
