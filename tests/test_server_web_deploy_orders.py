"""部署需求单冻结快照、审批状态机、再鉴别与审计的离线验收。"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, deploy_workflow, paths  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import cmdb, deploy_assets, deploy_templates, memberships, projects  # noqa: E402
from iims_server.dao import host_monitor, users  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.models import now_text, parse_text  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
SCRIPT_DEFINITION = {
    "script": "deploy.sh",
    "args": ["deploy", "{{params.replicas}}", "{{artifact.version}}"],
}
PARAM_SCHEMA = [
    {
        "name": "replicas",
        "label": "副本数",
        "type": "number",
        "required": False,
        "default": 2,
        "min": 1,
        "max": 20,
    },
]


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


def _make_user(conn, username: str, *, project_id: str = "", role_code: str = ""):
    user = users.create(
        conn,
        username=username,
        password_record=core_auth.make_password_record(PASSWORD),
    )
    if project_id and role_code:
        memberships.grant(conn, user_id=user.id, project_id=project_id, role_code=role_code)
    return user


def _expire_reauth(conn, user_id: str) -> None:
    conn.execute(
        "UPDATE session SET reauth_at = ? WHERE user_id = ?",
        ("2000-01-01T00:00:00+08:00", user_id),
    )
    conn.commit()


def _reauth(client, password: str, next_url: str) -> None:
    page = client.get("/reauth")
    assert page.status_code == 200
    response = client.post(
        "/reauth",
        data={
            "csrf_token": extract_csrf(page.text),
            "password": password,
            "next": next_url,
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return extract_csrf(response.text)


def _order_form(env, **overrides):
    data = {
        "title": "发布门户 1.2.3",
        "reason": "常规版本发布",
        "app_id": env["app_id"],
        "environment_id": env["environment_id"],
        "template_id": env["template_id"],
        "artifact_id": env["artifact_id"],
        "target_ids": [env["target_id"]],
        "params_json": "{}",
        "health_check": "1",
    }
    data.update(overrides)
    return data


def _create_order(client, env, **overrides) -> str:
    token = _csrf(client, f"{env['base']}/orders/new")
    response = client.post(
        f"{env['base']}/orders",
        data={"csrf_token": token, **_order_form(env, **overrides)},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return response.headers["location"].rsplit("/", 1)[-1]


def _order_audits(conn, action: str, order_id: str = "") -> list[dict]:
    query = "SELECT * FROM audit_log WHERE action = ?"
    args: list = [action]
    if order_id:
        query += " AND object_id = ?"
        args.append(order_id)
    query += " ORDER BY id"
    return [dict(row) for row in conn.execute(query, args).fetchall()]


@pytest.fixture
def env(server_app, server_conn, server_project):
    app, _ = server_app
    conn = server_conn
    slug = server_project.slug
    root = paths.deploy_root()
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "manifests").mkdir(parents=True, exist_ok=True)
    script = root / "scripts" / "deploy.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    (root / "manifests" / "app.yml").touch()

    requester_admin = _make_user(conn, "req_admin", project_id=slug, role_code="project_admin")
    approver_admin = _make_user(conn, "approver_admin", project_id=slug, role_code="project_admin")
    peer_admin = _make_user(conn, "peer_admin", project_id=slug, role_code="project_admin")
    operator = _make_user(conn, "deploy_operator", project_id=slug, role_code="operator")
    viewer = _make_user(conn, "deploy_viewer", project_id=slug, role_code="viewer")
    other_project = projects.create(all_scope(), conn, name="外部部署项目")
    outsider = _make_user(conn, "outsider_admin", project_id=other_project.slug, role_code="project_admin")

    scope = all_scope()
    app_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["apps"],
        {"name": "门户应用", "kind": "application"}, user_id=requester_admin.id,
    )
    environment_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["environments"],
        {"name": "生产环境", "kind": "prod"}, user_id=requester_admin.id,
    )
    artifact_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["artifacts"],
        {
            "app_id": app_id, "version": "1.2.3", "kind": "image",
            "reference": "registry.test/portal:1.2.3", "digest": "",
        },
        user_id=requester_admin.id,
    )
    host_monitor.upsert_asset(scope, conn, slug, "192.0.2.10", "应用主机", "生产", "")
    asset = cmdb.create_asset(scope, conn, slug, asset_type="host", asset_key="192.0.2.10")
    target_id = deploy_assets.save_entry(
        scope, conn, slug, BUILTIN_MODELS["targets"],
        {
            "app_id": app_id, "environment_id": environment_id, "asset_id": asset.id,
            "role": "web", "note": "目标备注",
        },
        user_id=requester_admin.id,
    )
    template_id = deploy_templates.save_template(
        scope, conn, slug,
        app_id=app_id,
        name="门户部署模板",
        executor_kind="script",
        definition_json=json.dumps(SCRIPT_DEFINITION, ensure_ascii=False),
        param_schema_json=json.dumps(PARAM_SCHEMA, ensure_ascii=False),
        user_id=requester_admin.id,
        ip="127.0.0.1",
    )
    return {
        "app": app,
        "conn": conn,
        "slug": slug,
        "base": f"/projects/{slug}/deploy",
        "other_slug": other_project.slug,
        "ids": {
            "requester_admin": requester_admin.id,
            "approver_admin": approver_admin.id,
            "peer_admin": peer_admin.id,
            "operator": operator.id,
            "viewer": viewer.id,
            "outsider": outsider.id,
        },
        "app_id": app_id,
        "environment_id": environment_id,
        "artifact_id": artifact_id,
        "asset_id": asset.id,
        "target_id": target_id,
        "template_id": template_id,
    }


def test_create_order_freezes_snapshot_and_defaults(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _login_client(env["app"], "deploy_operator")
    order_id = _create_order(operator, env)
    detail = f"{base}/orders/{order_id}"

    order = conn.execute("SELECT * FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id)).fetchone()
    assert order["status"] == "pending_approval"
    assert order["requested_by"] == env["ids"]["operator"]
    assert order["title"] == "发布门户 1.2.3" and order["reason"] == "常规版本发布"
    assert order["health_check"] == 1
    requested_at = parse_text(order["requested_at"])
    expires_at = parse_text(order["expires_at"])
    assert expires_at - requested_at == timedelta(hours=deploy_workflow.DEPLOY_APPROVAL_TTL_HOURS)

    spec = json.loads(order["spec_json"])
    assert spec["app"]["name"] == "门户应用"
    assert spec["environment"]["name"] == "生产环境"
    assert spec["template"]["name"] == "门户部署模板"
    assert spec["template"]["executor_kind"] == "script"
    assert spec["template"]["definition"]["script"] == "deploy.sh"
    assert spec["template"]["param_schema"] == PARAM_SCHEMA
    assert spec["artifact"]["version"] == "1.2.3"
    assert spec["params"] == {"replicas": 2}
    targets = [dict(row) for row in conn.execute(
        "SELECT * FROM deploy_order_target WHERE scope = ? AND order_id = ? ORDER BY seq", (slug, order_id),
    ).fetchall()]
    assert [(row["asset_name"], row["role"], row["note"]) for row in targets] == [
        ("192.0.2.10", "web", "目标备注"),
    ]

    created = _order_audits(conn, "deploy_order_created", order_id)
    assert len(created) == 1
    detail_json = json.loads(created[0]["detail_json"])
    assert set(detail_json) == {
        "app_id", "environment_id", "template_id", "artifact_id",
        "executor_kind", "target_count", "spec_hash",
    }
    assert detail_json["executor_kind"] == "script"
    assert detail_json["target_count"] == 1
    assert detail_json["spec_hash"] == order["spec_hash"]
    assert created[0]["project_id"] == slug and created[0]["user_id"] == env["ids"]["operator"]
    assert created[0]["object_type"] == "deploy_order" and created[0]["object_id"] == order_id

    viewer = _login_client(env["app"], "deploy_viewer")
    page = viewer.get(detail)
    assert page.status_code == 200
    assert "发布门户 1.2.3" in page.text
    assert "门户部署模板" in page.text and "192.0.2.10" in page.text
    assert f"{detail}/approve" not in page.text and f"{detail}/cancel" not in page.text
    listing = viewer.get(f"{base}?status=pending_approval")
    assert listing.status_code == 200 and "发布门户 1.2.3" in listing.text
    assert viewer.get(f"{base}?status=expired").status_code == 200


def test_frozen_snapshot_survives_ledger_and_template_renames(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _login_client(env["app"], "deploy_operator")
    admin = _login_client(env["app"], "approver_admin")
    order_id = _create_order(operator, env)
    before = dict(conn.execute(
        "SELECT * FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id),
    ).fetchone())
    before_targets = [dict(row) for row in conn.execute(
        "SELECT * FROM deploy_order_target WHERE scope = ? AND order_id = ? ORDER BY seq", (slug, order_id),
    ).fetchall()]

    deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["apps"],
        {"name": "门户应用改名", "kind": "application"}, user_id=env["ids"]["requester_admin"],
        entry_id=env["app_id"],
    )
    deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["environments"],
        {"name": "生产环境改名", "kind": "prod"}, user_id=env["ids"]["requester_admin"],
        entry_id=env["environment_id"],
    )
    deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["artifacts"],
        {
            "app_id": env["app_id"], "version": "9.9.9", "kind": "image",
            "reference": "registry.test/portal:9.9.9", "digest": "",
        },
        user_id=env["ids"]["requester_admin"], entry_id=env["artifact_id"],
    )
    deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["targets"],
        {
            "app_id": env["app_id"], "environment_id": env["environment_id"],
            "asset_id": env["asset_id"], "role": "db", "note": "目标已改",
        },
        user_id=env["ids"]["requester_admin"], entry_id=env["target_id"],
    )
    deploy_templates.save_template(
        all_scope(), conn, slug,
        template_id=env["template_id"],
        app_id=env["app_id"],
        name="门户部署模板改名",
        executor_kind="script",
        definition_json=json.dumps({"script": "deploy.sh", "args": ["new"]}, ensure_ascii=False),
        param_schema_json="[]",
        user_id=env["ids"]["requester_admin"],
        ip="127.0.0.1",
    )
    after = dict(conn.execute(
        "SELECT * FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id),
    ).fetchone())
    after_targets = [dict(row) for row in conn.execute(
        "SELECT * FROM deploy_order_target WHERE scope = ? AND order_id = ? ORDER BY seq", (slug, order_id),
    ).fetchall()]
    assert after["spec_json"] == before["spec_json"] and after["spec_hash"] == before["spec_hash"]
    assert after_targets == before_targets
    spec, targets = deploy_workflow.frozen_snapshot(all_scope(), conn, slug, after)
    assert spec["app"]["name"] == "门户应用"
    assert spec["template"]["name"] == "门户部署模板"
    assert spec["params"] == {"replicas": 2}
    assert targets[0]["role"] == "web"

    detail = f"{base}/orders/{order_id}"
    page = admin.get(detail)
    assert page.status_code == 200
    assert "门户应用" in page.text and "门户部署模板" in page.text
    assert "门户应用改名" not in page.text and "门户部署模板改名" not in page.text

    token = extract_csrf(page.text)
    approved = admin.post(
        f"{detail}/approve", data={"csrf_token": token, "note": "改名不影响快照"},
        follow_redirects=False,
    )
    assert approved.status_code == 303
    row = conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id)).fetchone()
    assert row["status"] == "approved"


def test_sensitive_or_invalid_inputs_are_rejected_without_echo(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _login_client(env["app"], "deploy_operator")
    token = _csrf(operator, f"{base}/orders/new")
    probes = [
        {"params_json": json.dumps({"password": "ProbeSecretValue-001"})},
        {"params_json": json.dumps({"replicas": "password=ProbeSecretValue-002"})},
        {"title": "password=ProbeSecretValue-003"},
        {"params_json": json.dumps({"undeclared": 1})},
    ]
    for probe in probes:
        response = operator.post(
            f"{base}/orders",
            data={"csrf_token": token, **_order_form(env, **probe)},
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert 'role="alert"' in response.text
        assert any(message in response.text for message in ("不能", "不", "请"))
        for value in ("ProbeSecretValue-001", "ProbeSecretValue-002", "ProbeSecretValue-003"):
            assert value not in response.text
    assert conn.execute("SELECT COUNT(*) AS c FROM deploy_order WHERE scope = ?", (slug,)).fetchone()["c"] == 0
    assert not _order_audits(conn, "deploy_order_created")


def test_roles_scope_csrf_and_cross_project_404(env):
    conn, slug, base, other_slug = env["conn"], env["slug"], env["base"], env["other_slug"]
    operator = _login_client(env["app"], "deploy_operator")
    viewer = _login_client(env["app"], "deploy_viewer")
    admin = _login_client(env["app"], "approver_admin")
    outsider = _login_client(env["app"], "outsider_admin")
    order_id = _create_order(operator, env)
    detail = f"{base}/orders/{order_id}"

    assert viewer.get(f"{base}").status_code == 200
    assert viewer.get(detail).status_code == 200
    assert viewer.get(f"{base}/orders/new").status_code == 404
    assert viewer.post(f"{base}/orders", data=_order_form(env), follow_redirects=False).status_code == 404
    token = _csrf(viewer, detail)
    assert viewer.post(f"{detail}/approve", data={"csrf_token": token}, follow_redirects=False).status_code == 404
    assert viewer.post(f"{detail}/cancel", data={"csrf_token": token, "note": "越权"},
                       follow_redirects=False).status_code == 404

    assert operator.get(f"{base}/orders/new").status_code == 200
    assert operator.post(
        f"{base}/orders", data={**_order_form(env), "csrf_token": ""}, follow_redirects=False,
    ).status_code == 400
    op_token = _csrf(operator, detail)
    assert operator.post(
        f"{detail}/approve", data={"csrf_token": op_token}, follow_redirects=False,
    ).status_code == 404
    admin_order = _create_order(admin, env, title="管理员提交的需求单")
    admin_order_detail = f"{base}/orders/{admin_order}"
    assert operator.post(
        f"{admin_order_detail}/cancel",
        data={"csrf_token": _csrf(operator, admin_order_detail), "note": "非本人"},
        follow_redirects=False,
    ).status_code == 404

    admin_token = _csrf(admin, detail)
    assert admin.post(f"{detail}/approve", data={"note": "缺 CSRF"}, follow_redirects=False).status_code == 400
    assert admin.post(
        f"{base}/orders/does-not-exist/approve",
        data={"csrf_token": admin_token, "note": "不存在"}, follow_redirects=False,
    ).status_code == 404
    assert admin.get(f"{base}/orders/does-not-exist").status_code == 404

    assert outsider.get(f"{base}").status_code == 404
    assert outsider.get(detail).status_code == 404
    assert outsider.get(f"{base}/orders/new").status_code == 404
    outsider_token = _csrf(outsider, f"/projects/{other_slug}")
    assert outsider.post(
        f"{detail}/approve", data={"csrf_token": outsider_token, "note": "跨项目"},
        follow_redirects=False,
    ).status_code == 404
    assert outsider.post(
        f"{detail}/cancel", data={"csrf_token": outsider_token, "note": "跨项目"},
        follow_redirects=False,
    ).status_code == 404
    assert outsider.post(
        f"{base}/orders", data={**_order_form(env), "csrf_token": outsider_token},
        follow_redirects=False,
    ).status_code == 404

    # 本人提交的待审批单：operator 取消不需要再鉴别。
    _expire_reauth(conn, env["ids"]["operator"])
    cancelled = operator.post(
        f"{detail}/cancel", data={"csrf_token": op_token, "note": "本人撤回"},
        follow_redirects=False,
    )
    assert cancelled.status_code == 303 and cancelled.headers["location"].endswith(detail)
    row = conn.execute("SELECT status, cancelled_by FROM deploy_order WHERE scope = ? AND id = ?",
                       (slug, order_id)).fetchone()
    assert row["status"] == "cancelled" and row["cancelled_by"] == env["ids"]["operator"]


def test_approval_requires_other_admin_and_recent_reauth(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    requester = _login_client(env["app"], "req_admin")
    approver = _login_client(env["app"], "approver_admin")
    order_id = _create_order(requester, env)
    detail = f"{base}/orders/{order_id}"

    own_token = _csrf(requester, detail)
    for action, expected in (
        ("approve", "不能审批自己提交的部署需求单"),
        ("reject", "不能审批自己提交的部署需求单"),
    ):
        response = requester.post(
            f"{detail}/{action}",
            data={"csrf_token": own_token, "note": "自己审批" if action == "approve" else "自己拒绝"},
            follow_redirects=False,
        )
        assert response.status_code == 200 and expected in response.text
    row = conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id)).fetchone()
    assert row["status"] == "pending_approval"
    assert not _order_audits(conn, "deploy_order_approved", order_id)
    assert not _order_audits(conn, "deploy_order_rejected", order_id)

    _expire_reauth(conn, env["ids"]["approver_admin"])
    token = _csrf(approver, detail)
    blocked = approver.post(
        f"{detail}/approve", data={"csrf_token": token, "note": "再鉴别前"},
        follow_redirects=False,
    )
    assert blocked.status_code == 303 and "/reauth" in blocked.headers["location"]
    row = conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id)).fetchone()
    assert row["status"] == "pending_approval"
    assert not _order_audits(conn, "deploy_order_approved", order_id)

    _reauth(approver, PASSWORD, detail)
    token = _csrf(approver, detail)
    approved = approver.post(
        f"{detail}/approve", data={"csrf_token": token, "note": "同意发布"},
        follow_redirects=False,
    )
    assert approved.status_code == 303, approved.text
    row = conn.execute(
        "SELECT status, decided_by, decided_at, decision_note FROM deploy_order WHERE scope = ? AND id = ?",
        (slug, order_id),
    ).fetchone()
    assert row["status"] == "approved"
    assert row["decided_by"] == env["ids"]["approver_admin"]
    assert row["decided_at"] and row["decision_note"] == "同意发布"
    audits = _order_audits(conn, "deploy_order_approved", order_id)
    assert len(audits) == 1
    audit = audits[0]
    detail_json = json.loads(audit["detail_json"])
    assert set(detail_json) == {"spec_hash"}
    assert audit["project_id"] == slug and audit["user_id"] == env["ids"]["approver_admin"]
    assert audit["object_type"] == "deploy_order" and audit["object_id"] == order_id
    assert audit["ip"]

    again = approver.post(
        f"{detail}/reject", data={"csrf_token": token, "note": "重复操作"},
        follow_redirects=False,
    )
    assert again.status_code == 200 and "状态已变化" in again.text
    row = conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id)).fetchone()
    assert row["status"] == "approved"
    assert len(_order_audits(conn, "deploy_order_approved", order_id)) == 1
    assert not _order_audits(conn, "deploy_order_rejected", order_id)


def test_reject_cancel_reasons_permissions_and_existing_run(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _login_client(env["app"], "deploy_operator")
    admin = _login_client(env["app"], "approver_admin")

    # 拒绝必须填写说明；说明与状态、审计同事务。
    order1 = _create_order(operator, env)
    detail1 = f"{base}/orders/{order1}"
    token = _csrf(admin, detail1)
    missing_note = admin.post(f"{detail1}/reject", data={"csrf_token": token, "note": ""},
                              follow_redirects=False)
    assert missing_note.status_code == 200 and "请填写" in missing_note.text
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order1)).fetchone()["status"] == "pending_approval"
    rejected = admin.post(f"{detail1}/reject", data={"csrf_token": token, "note": "镜像校验失败"},
                          follow_redirects=False)
    assert rejected.status_code == 303
    row = conn.execute("SELECT status, decided_by, decision_note FROM deploy_order WHERE scope = ? AND id = ?",
                       (slug, order1)).fetchone()
    assert row["status"] == "rejected" and row["decided_by"] == env["ids"]["approver_admin"]
    assert row["decision_note"] == "镜像校验失败"
    audit = _order_audits(conn, "deploy_order_rejected", order1)
    assert len(audit) == 1 and json.loads(audit[0]["detail_json"]) == {
        "spec_hash": row_spec_hash(conn, slug, order1), "reason": True,
    }

    # 待审批取消：说明必填；本人 operator 免再鉴别。
    order2 = _create_order(operator, env)
    detail2 = f"{base}/orders/{order2}"
    op_token = _csrf(operator, detail2)
    no_note = operator.post(f"{detail2}/cancel", data={"csrf_token": op_token, "note": ""},
                            follow_redirects=False)
    assert no_note.status_code == 200 and "请填写" in no_note.text
    _expire_reauth(conn, env["ids"]["operator"])
    cancelled = operator.post(f"{detail2}/cancel", data={"csrf_token": op_token, "note": "撤销误提交"},
                              follow_redirects=False)
    assert cancelled.status_code == 303
    row = conn.execute("SELECT status, cancelled_by, cancel_note FROM deploy_order WHERE scope = ? AND id = ?",
                       (slug, order2)).fetchone()
    assert row["status"] == "cancelled" and row["cancelled_by"] == env["ids"]["operator"]
    assert row["cancel_note"] == "撤销误提交"
    audit = _order_audits(conn, "deploy_order_cancelled", order2)
    assert len(audit) == 1 and json.loads(audit[0]["detail_json"]) == {
        "spec_hash": row_spec_hash(conn, slug, order2), "reason": True,
    }

    # 已批准单取消：operator 即使能运行也无权；管理员须再鉴别。
    order3 = _create_order(operator, env)
    detail3 = f"{base}/orders/{order3}"
    admin_token = _csrf(admin, detail3)
    assert admin.post(f"{detail3}/approve", data={"csrf_token": admin_token, "note": "同意"},
                      follow_redirects=False).status_code == 303
    _expire_reauth(conn, env["ids"]["operator"])
    assert operator.post(f"{detail3}/cancel", data={"csrf_token": _csrf(operator, detail3), "note": "越权"},
                         follow_redirects=False).status_code == 404
    _expire_reauth(conn, env["ids"]["approver_admin"])
    admin_token = _csrf(admin, detail3)
    blocked = admin.post(f"{detail3}/cancel", data={"csrf_token": admin_token, "note": "取消已批准"},
                         follow_redirects=False)
    assert blocked.status_code == 303 and "/reauth" in blocked.headers["location"]
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order3)).fetchone()["status"] == "approved"
    assert not _order_audits(conn, "deploy_order_cancelled", order3)
    _reauth(admin, PASSWORD, detail3)
    token = _csrf(admin, detail3)
    cancelled3 = admin.post(f"{detail3}/cancel", data={"csrf_token": token, "note": "取消已批准"},
                            follow_redirects=False)
    assert cancelled3.status_code == 303
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order3)).fetchone()["status"] == "cancelled"
    audit = _order_audits(conn, "deploy_order_cancelled", order3)
    assert len(audit) == 1 and json.loads(audit[0]["detail_json"])["reason"] is True

    # 已有运行后不能取消。
    order4 = _create_order(operator, env)
    detail4 = f"{base}/orders/{order4}"
    token = _csrf(admin, detail4)
    assert admin.post(f"{detail4}/approve", data={"csrf_token": token, "note": "同意"},
                      follow_redirects=False).status_code == 303
    conn.execute(
        "INSERT INTO deploy_run(scope,order_id,app_id,environment_id,status,executor_kind,"
        "requested_by,queued_at) VALUES(?,?,?,?,?,?,?,?)",
        (slug, order4, env["app_id"], env["environment_id"], "running", "script",
         env["ids"]["operator"], now_text()),
    )
    conn.commit()
    _reauth(admin, PASSWORD, detail4)
    token = _csrf(admin, detail4)
    page = admin.get(detail4)
    assert page.status_code == 200 and "执行中" in page.text
    assert f"{detail4}/cancel" not in page.text
    blocked = admin.post(f"{detail4}/cancel", data={"csrf_token": token, "note": "运行中取消"},
                         follow_redirects=False)
    assert blocked.status_code == 200 and "已有部署运行" in blocked.text
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order4)).fetchone()["status"] == "approved"
    assert not _order_audits(conn, "deploy_order_cancelled", order4)


def row_spec_hash(conn, slug: str, order_id: str) -> str:
    return conn.execute(
        "SELECT spec_hash FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id),
    ).fetchone()["spec_hash"]


def test_expiry_boundary_lazy_read_and_single_audit(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator_user = env["ids"]["operator"]
    approver = _login_client(env["app"], "approver_admin")

    # 24h 边界：expires_at 恰好等于当前时刻即视为过期。
    moment = parse_text(now_text())
    base_order = {
        "status": "pending_approval", "run_id": None,
        "expires_at": now_text(moment),
    }
    assert deploy_workflow.effective_status(base_order, now=moment) == "expired"
    assert deploy_workflow.effective_status(
        {"status": "approved", "run_id": None, "expires_at": now_text(moment)},
        now=moment,
    ) == "expired"
    assert deploy_workflow.effective_status(
        base_order, now=moment - timedelta(seconds=1),
    ) == "pending_approval"

    old_now = datetime.now(timezone.utc) - timedelta(hours=25)
    order_id = deploy_workflow.create_order(
        all_scope(), conn, slug,
        title="过期前提交的需求单",
        reason="验证 24 小时过期读时展示",
        app_id=env["app_id"], environment_id=env["environment_id"],
        template_id=env["template_id"], artifact_id=env["artifact_id"],
        target_ids=[env["target_id"]], params={}, health_check=True,
        user_id=operator_user, ip="127.0.0.1", now=old_now,
    )
    detail = f"{base}/orders/{order_id}"
    stored = conn.execute("SELECT status, expires_at FROM deploy_order WHERE scope = ? AND id = ?",
                          (slug, order_id)).fetchone()
    assert stored["status"] == "pending_approval"
    assert parse_text(stored["expires_at"]) <= parse_text(now_text())

    viewer = _login_client(env["app"], "deploy_viewer")
    listing = viewer.get(f"{base}?status=expired")
    assert listing.status_code == 200 and "过期前提交的需求单" in listing.text
    pending_listing = viewer.get(f"{base}?status=pending_approval")
    assert "过期前提交的需求单" not in pending_listing.text
    page = viewer.get(detail)
    assert page.status_code == 200 and "已过期" in page.text
    assert f"{detail}/approve" not in page.text
    # 只读展示不落库、不补审计。
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order_id)).fetchone()["status"] == "pending_approval"
    assert not _order_audits(conn, "deploy_order_expired", order_id)

    token = _csrf(approver, detail)
    expired = approver.post(f"{detail}/approve", data={"csrf_token": token, "note": "撞上过期"},
                            follow_redirects=False)
    assert expired.status_code == 200 and "已过期" in expired.text
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, order_id)).fetchone()["status"] == "expired"
    audits = _order_audits(conn, "deploy_order_expired", order_id)
    assert len(audits) == 1
    detail_json = json.loads(audits[0]["detail_json"])
    assert set(detail_json) == {"spec_hash"}
    assert audits[0]["project_id"] == slug and audits[0]["user_id"] == env["ids"]["approver_admin"]
    assert audits[0]["ip"]

    again = approver.post(f"{detail}/cancel", data={"csrf_token": token, "note": "重复触发"},
                          follow_redirects=False)
    assert again.status_code == 200 and "状态已变化" in again.text
    assert len(_order_audits(conn, "deploy_order_expired", order_id)) == 1
    assert not _order_audits(conn, "deploy_order_approved", order_id)
    assert not _order_audits(conn, "deploy_order_cancelled", order_id)


def test_tampered_snapshot_refused_and_hash_mismatch(env):
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _login_client(env["app"], "deploy_operator")
    admin = _login_client(env["app"], "approver_admin")

    spec_tampered = _create_order(operator, env, title="篡改规格的需求单")
    target_tampered = _create_order(operator, env, title="篡改目标的需求单")
    detail_a = f"{base}/orders/{spec_tampered}"
    detail_b = f"{base}/orders/{target_tampered}"
    conn.execute("UPDATE deploy_order SET spec_json = '{}' WHERE scope = ? AND id = ?", (slug, spec_tampered))
    conn.execute(
        "UPDATE deploy_order_target SET asset_name = '篡改目标' WHERE scope = ? AND order_id = ?",
        (slug, target_tampered),
    )
    conn.commit()

    for order_id, detail in ((spec_tampered, detail_a), (target_tampered, detail_b)):
        order = dict(conn.execute(
            "SELECT * FROM deploy_order WHERE scope = ? AND id = ?", (slug, order_id),
        ).fetchone())
        with pytest.raises(ValueError, match=deploy_workflow.SNAPSHOT_MISMATCH):
            deploy_workflow.frozen_snapshot(all_scope(), conn, slug, order)
        page = admin.get(detail)
        assert page.status_code == 200
        assert deploy_workflow.SNAPSHOT_MISMATCH in page.text
        assert f"{detail}/approve" not in page.text and f"{detail}/reject" not in page.text
        assert "冻结快照" not in page.text

    token = _csrf(admin, detail_a)
    refused = admin.post(f"{detail_a}/approve", data={"csrf_token": token, "note": "尝试审批"},
                         follow_redirects=False)
    assert refused.status_code == 200 and deploy_workflow.SNAPSHOT_MISMATCH in refused.text
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, spec_tampered)).fetchone()["status"] == "pending_approval"
    audits = _order_audits(conn, "deploy_snapshot_refused", spec_tampered)
    assert len(audits) == 1
    audit = audits[0]
    assert json.loads(audit["detail_json"]) == {"reason": "spec_hash_mismatch"}
    assert audit["project_id"] == slug and audit["user_id"] == env["ids"]["approver_admin"]
    assert audit["object_type"] == "deploy_order" and audit["object_id"] == spec_tampered
    assert audit["ip"]
    assert not _order_audits(conn, "deploy_order_approved", spec_tampered)
    assert not _order_audits(conn, "deploy_order_rejected", spec_tampered)

    token = _csrf(admin, detail_b)
    refused_b = admin.post(f"{detail_b}/reject", data={"csrf_token": token, "note": "尝试拒绝"},
                           follow_redirects=False)
    assert refused_b.status_code == 200 and deploy_workflow.SNAPSHOT_MISMATCH in refused_b.text
    assert conn.execute("SELECT status FROM deploy_order WHERE scope = ? AND id = ?",
                        (slug, target_tampered)).fetchone()["status"] == "pending_approval"
    assert len(_order_audits(conn, "deploy_snapshot_refused", target_tampered)) == 1
    assert not _order_audits(conn, "deploy_order_rejected", target_tampered)


def test_concurrent_approval_only_one_wins(env):
    conn, slug = env["conn"], env["slug"]
    operator = _login_client(env["app"], "deploy_operator")
    order_id = _create_order(operator, env, title="并发审批需求单")
    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []

    def worker(user_id: str) -> None:
        worker_conn = db.connect(paths.db_file())
        try:
            barrier.wait(timeout=10)
            result = deploy_workflow.change_order(
                all_scope(), worker_conn, slug, order_id,
                action="approve", note="并发同意", user_id=user_id,
                can_edit=True, can_run=True, reauthenticate=lambda: None,
                ip="127.0.0.1",
            )
            results.append(result)
        except BaseException as exc:  # pragma: no cover - 失败信息里要看原异常
            errors.append(exc)
        finally:
            worker_conn.close()

    threads = [
        threading.Thread(target=worker, args=(env["ids"]["approver_admin"],)),
        threading.Thread(target=worker, args=(env["ids"]["peer_admin"],)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not errors, errors
    assert len(results) == 2
    assert sum(1 for result in results if result == "") == 1
    assert any("状态已变化" in result for result in results if result)
    audits = _order_audits(conn, "deploy_order_approved", order_id)
    assert len(audits) == 1
    row = conn.execute("SELECT status, decided_by FROM deploy_order WHERE scope = ? AND id = ?",
                       (slug, order_id)).fetchone()
    assert row["status"] == "approved"
    assert row["decided_by"] in {env["ids"]["approver_admin"], env["ids"]["peer_admin"]}
    assert audits[0]["user_id"] == row["decided_by"]
