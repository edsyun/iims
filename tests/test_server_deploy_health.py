"""D08 部署后健康检查的离线验收。

覆盖：登记规则（终态/健康开关/空目标/幂等/中断备注）、触发（忙时 skipped 轮次
不入健康行、发起人停用/删除降级、真启动才关联轮次、两锁顺序）、结果映射
（HTTP 名称匹配与同名多义、DB 按 id、主机快照复用 host_verdict、Flink/RocketMQ
两态、K8s derive_status、无启用巡检项、轮次缺失/失败/进行中、同步幂等）、
Web 路由（权限/CSRF/重复触发/拒绝文案/按钮可见性）与 lifespan 启动核对的登记。
"""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import (  # noqa: E402
    db,
    deploy_executor,
    deploy_health,
    deploy_workflow,
    executor,
    paths,
)
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server.dao import (  # noqa: E402
    cmdb,
    deploy_assets,
    deploy_runs,
    deploy_templates,
    instances as instances_dao,
    inspection_runs,
    memberships,
    projects,
    targets as targets_dao,
    users,
)
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.models import now_text  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
OK_SUMMARY = {"memory_usage": 42.0, "disk_usage": 42.0, "disk_capacity_tb": 1.0}
BAD_SUMMARY = {"memory_usage": 99.0, "disk_usage": 42.0, "disk_capacity_tb": 1.0}


@pytest.fixture(autouse=True)
def _ensure_locks_free():
    """每个用例前后保证部署锁与巡检锁空闲（busy 用例与失败用例的兜底）。"""
    for phase in ("before", "after"):
        if phase == "after":
            yield
        for lock in (deploy_executor.DEPLOY_LOCK, executor.INSPECTION_LOCK):
            if lock.locked():
                try:
                    lock.release()
                except RuntimeError:
                    pass


def _make_user(conn, username: str):
    return users.create(
        conn, username=username, password_record=core_auth.make_password_record(PASSWORD),
    )


@pytest.fixture
def world(server_conn, server_project):
    """健康检查域的台账与部署目标：覆盖六类资产（HTTP/DB 有真实源行供名称解析与 id 匹配）。"""
    conn = server_conn
    slug = server_project.slug
    root = paths.deploy_root()
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    script = root / "scripts" / "deploy.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    artifact_file = root / "artifacts" / "app" / "1.0.0.jar"
    artifact_file.parent.mkdir(parents=True, exist_ok=True)
    artifact_file.write_text("fixture", encoding="utf-8")

    requester = _make_user(conn, "health-requester")
    approver = _make_user(conn, "health-approver")
    operator = _make_user(conn, "health-operator")
    viewer = _make_user(conn, "health-viewer")
    memberships.grant(conn, user_id=requester.id, project_id=slug, role_code="project_admin")
    memberships.grant(conn, user_id=approver.id, project_id=slug, role_code="project_admin")
    memberships.grant(conn, user_id=operator.id, project_id=slug, role_code="operator")
    memberships.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
    other_project = projects.create(all_scope(), conn, name="健康检查外部项目")

    app_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["apps"],
        {"name": "健康应用", "kind": "application"}, user_id=requester.id,
    )
    env_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["environments"],
        {"name": "测试环境", "kind": "test"}, user_id=requester.id,
    )
    artifact_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["artifacts"],
        {"app_id": app_id, "version": "1.0.0", "kind": "jar",
         "reference": "./app/1.0.0.jar", "digest": ""},
        user_id=requester.id,
    )
    template_id = deploy_templates.save_template(
        all_scope(), conn, slug, app_id=app_id, name="健康脚本模板",
        executor_kind="script",
        definition_json=json.dumps({"script": "deploy.sh", "args": ["deploy"]}, ensure_ascii=False),
        param_schema_json="[]",
        user_id=requester.id,
    )

    master_key = core_secrets.generate_key()
    http = targets_dao.create(
        all_scope(), conn, slug, name="门户首页", url="https://portal.test/health",
        expected_status=None, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    inst_ok = instances_dao.create(
        all_scope(), conn, slug, name="订单库", kind="mysql", host="192.0.2.21", port=3306,
        username="inspector", password="Inspector-Password-1", database="orders",
        timeout_seconds=5.0, enabled=True, note="", master_key=master_key,
    )
    inst_fail = instances_dao.create(
        all_scope(), conn, slug, name="报表库", kind="mysql", host="192.0.2.22", port=3306,
        username="inspector", password="Inspector-Password-2", database="report",
        timeout_seconds=5.0, enabled=True, note="", master_key=master_key,
    )

    asset_specs = [
        ("http_target", http.id),
        ("db_instance", inst_ok.id),
        ("db_instance", inst_fail.id),
        ("host", "10.0.0.8"),
        ("host", "10.0.0.9"),
        ("host", "10.0.0.99"),
        ("flink_link", "link-001"),
        ("rocketmq_cluster", "rmq-001"),
        ("k8s_cluster", "k8s-001"),
        ("k8s_cluster", "k8s-404"),
    ]
    target_ids = []
    for asset_type, asset_key in asset_specs:
        asset = cmdb.create_asset(all_scope(), conn, slug, asset_type=asset_type, asset_key=asset_key)
        target_ids.append(deploy_assets.save_entry(
            all_scope(), conn, slug, BUILTIN_MODELS["targets"],
            {"app_id": app_id, "environment_id": env_id, "asset_id": asset.id,
             "role": "web", "note": ""},
            user_id=requester.id,
        ))

    return {
        "conn": conn,
        "slug": slug,
        "requester": requester,
        "approver": approver,
        "operator": operator,
        "viewer": viewer,
        "other_project": other_project,
        "app_id": app_id,
        "env_id": env_id,
        "artifact_id": artifact_id,
        "template_id": template_id,
        "http": http,
        "inst_ok": inst_ok,
        "inst_fail": inst_fail,
        "target_ids": target_ids,
    }


def _new_order(
    world, *, title="健康发布", health_check=True, target_ids=None, requester=None, now=None,
):
    requester = requester or world["requester"]
    return deploy_workflow.create_order(
        all_scope(), world["conn"], world["slug"],
        title=title, reason="健康检查验收", app_id=world["app_id"],
        environment_id=world["env_id"], template_id=world["template_id"],
        artifact_id=world["artifact_id"],
        target_ids=world["target_ids"] if target_ids is None else target_ids,
        params={}, health_check=health_check, user_id=requester.id, ip="127.0.0.1", now=now,
    )


def _approve_order(world, order_id):
    error = deploy_workflow.change_order(
        all_scope(), world["conn"], world["slug"], order_id,
        action="approve", note="同意", user_id=world["approver"].id,
        can_edit=True, can_run=True, reauthenticate=lambda: None, ip="127.0.0.1",
    )
    assert error == ""
    return order_id


def _insert_run(world, order_id, *, status="succeeded", requested_by=None):
    conn, slug = world["conn"], world["slug"]
    run_id = deploy_runs.create_in_tx(
        all_scope(), conn, slug,
        {"order_id": order_id, "app_id": world["app_id"], "environment_id": world["env_id"],
         "status": "queued", "executor_kind": "script",
         "requested_by": requested_by or world["requester"].id,
         "requested_ip": "198.51.100.7", "queued_at": now_text()},
    )
    conn.execute(
        "UPDATE deploy_run SET status=?, finished_at=? WHERE scope=? AND id=?",
        (status, now_text() if status != "queued" else None, slug, run_id),
    )
    return run_id


def _health_rows(world, run_id):
    return deploy_runs.list_health(all_scope(), world["conn"], world["slug"], run_id)


def _inspection_round(world, *, status="ok", finished=True) -> int:
    conn, slug = world["conn"], world["slug"]
    run_id = inspection_runs.create(
        slug=slug, kind="http", triggered_by=world["requester"].username, conn=conn,
    )
    conn.execute(
        "UPDATE inspection_run SET status=?, finished_at=? WHERE id=?",
        (status, now_text() if finished else None, run_id),
    )
    return run_id


def _add_item(world, run_id, kind, name, verdict, detail):
    world["conn"].execute(
        "INSERT INTO item_result (run_id, kind, ordinal, name, system, verdict, elapsed_ms, detail_json)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (run_id, kind, 0, name, "", verdict, None, json.dumps(detail, ensure_ascii=False)),
    )


def _link_all(world, run_id, inspection_run_id):
    with db.transaction(world["conn"]):
        deploy_runs.link_health_rows_in_tx(
            all_scope(), world["conn"], world["slug"], run_id, inspection_run_id,
        )


# ------------------------------------------------------------------ 登记


def test_register_rules_terminal_flag_empty_and_idempotent(world, monkeypatch):
    conn, slug = world["conn"], world["slug"]
    start_calls: list[dict] = []

    def fake_start(*args, **kwargs):
        start_calls.append({"args": args, "kwargs": kwargs})
        return executor.RunStart(0, "不应触发")

    monkeypatch.setattr(executor, "start_run_with_status", fake_start)

    # 健康开关关闭：不登记
    plain_order = _new_order(world, title="不开健康检查", health_check=False)
    plain_run = _insert_run(world, plain_order)
    result = deploy_health.register_after_run(for_projects((slug,)), plain_run, conn)
    assert result == {"registered": 0, "triggered": False, "reason": deploy_health.MSG_HEALTH_DISABLED}
    assert _health_rows(world, plain_run) == []

    # 非终态运行：不登记
    pending_order = _new_order(world, title="未批准单")
    queued_run = _insert_run(world, pending_order, status="queued")
    result = deploy_health.register_after_run(for_projects((slug,)), queued_run, conn)
    assert result["registered"] == 0 and result["reason"] == "运行未终态"

    # 终态 + 开启：登记去重后的 pending 行；自动触发因 skipped 未关联轮次
    order_id = _approve_order(world, _new_order(world))
    run_id = _insert_run(world, order_id)
    result = deploy_health.register_after_run(for_projects((slug,)), run_id, conn)
    assert result["registered"] == len(world["target_ids"])
    assert result["triggered"] is False
    assert result["reason"] == deploy_health.MSG_INSPECTOR_BUSY
    rows = _health_rows(world, run_id)
    assert len(rows) == len(world["target_ids"])
    assert all(row["status"] == "pending" and row["verdict"] == "" for row in rows)
    assert all(row["note"] == deploy_health.MSG_INSPECTOR_BUSY for row in rows)
    assert all(row["inspection_run_id"] is None for row in rows)
    call = start_calls[0]
    assert call["args"][0] == slug and call["args"][1] == "http"
    assert call["kwargs"]["triggered_by"] == "deployment"
    assert call["kwargs"]["ip"] == "198.51.100.7"

    # 幂等：重复登记不重复建行、也不再触发
    start_calls.clear()
    again = deploy_health.register_after_run(for_projects((slug,)), run_id, conn)
    assert again["registered"] == 0 and again["triggered"] is False
    assert start_calls == []
    assert len(_health_rows(world, run_id)) == len(world["target_ids"])

    # 空目标清单：0 行、不触发
    empty_order = _approve_order(world, _new_order(world, title="空目标单", target_ids=[]))
    empty_run = _insert_run(world, empty_order)
    result = deploy_health.register_after_run(for_projects((slug,)), empty_run, conn)
    assert result == {
        "registered": 0, "triggered": False, "reason": deploy_health.MSG_NO_TARGETS,
    }
    assert _health_rows(world, empty_run) == []


def test_register_interrupted_note_and_initiator_unavailable(world, monkeypatch):
    conn, slug = world["conn"], world["slug"]
    start_calls: list[dict] = []

    def fake_start(*args, **kwargs):
        start_calls.append(kwargs)
        return executor.RunStart(1, "")

    monkeypatch.setattr(executor, "start_run_with_status", fake_start)

    # 启动核对把遗留运行置为 interrupted 后登记：note 标明中断待复核，仍真触发关联
    order_id = _approve_order(world, _new_order(world, title="中断单"))
    run_id = _insert_run(world, order_id, status="queued")
    assert deploy_executor.reconcile_interrupted() >= 1
    rows = _health_rows(world, run_id)
    assert rows, "interrupted 运行同样登记健康行"
    assert all(row["status"] == "pending" for row in rows)
    assert all(row["note"] == deploy_health.MSG_INTERRUPTED for row in rows)
    assert all(row["inspection_run_id"] == 1 for row in rows)
    assert start_calls, "登记后应尝试自动触发"

    # 发起人被删除：只登记 pending + 提示，不触发
    ghost = _make_user(conn, "health-ghost")
    gone_order = _approve_order(world, _new_order(world, title="发起人删除单", requester=ghost))
    gone_run = _insert_run(world, gone_order, requested_by=ghost.id)
    users.delete(conn, ghost.id)
    start_calls.clear()
    result = deploy_health.register_after_run(for_projects((slug,)), gone_run, conn)
    assert result["triggered"] is False
    assert result["reason"] == deploy_health.MSG_INITIATOR_GONE
    rows = _health_rows(world, gone_run)
    assert rows and all(row["note"] == deploy_health.MSG_INITIATOR_GONE for row in rows)
    assert all(row["inspection_run_id"] is None for row in rows)
    assert start_calls == []

    # 发起人被停用：同样降级
    disabled = _make_user(conn, "health-disabled")
    conn.execute("UPDATE user SET enabled = 0 WHERE id = ?", (disabled.id,))
    disabled_order = _approve_order(
        world, _new_order(world, title="发起人停用单", requester=disabled),
    )
    disabled_run = _insert_run(world, disabled_order, requested_by=disabled.id)
    result = deploy_health.register_after_run(for_projects((slug,)), disabled_run, conn)
    assert result["triggered"] is False and result["reason"] == deploy_health.MSG_INITIATOR_GONE
    assert start_calls == []


# ------------------------------------------------------------------ 触发


def test_trigger_busy_real_executor_leaves_skipped_round_unlinked(world):
    """真执行器 + 巡检锁被占：留 skipped 轮次行但健康行绝不关联它。"""
    conn, slug = world["conn"], world["slug"]
    order_id = _approve_order(world, _new_order(world, title="巡检忙单"))
    run_id = _insert_run(world, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("host", "10.0.0.8")],
        )
    assert executor.INSPECTION_LOCK.acquire(blocking=False)
    try:
        triggered, message = deploy_health.trigger_inspection(
            for_projects((slug,)), run_id, conn, user=world["operator"], ip="127.0.0.1",
        )
        assert triggered is False and message == deploy_health.MSG_INSPECTOR_BUSY
        rows = _health_rows(world, run_id)
        assert rows[0]["status"] == "pending"
        assert rows[0]["inspection_run_id"] is None
        assert rows[0]["note"] == deploy_health.MSG_INSPECTOR_BUSY
        # 执行器确实留下了 skipped 轮次行，但它没有被写进健康行
        skipped = conn.execute(
            "SELECT id, status, skip_reason FROM inspection_run WHERE project_slug = ?"
            " ORDER BY id DESC LIMIT 1",
            (slug,),
        ).fetchone()
        assert skipped["status"] == "skipped" and skipped["skip_reason"]
        assert rows[0]["inspection_run_id"] != skipped["id"]
    finally:
        executor.INSPECTION_LOCK.release()


def test_trigger_success_links_round_then_resolved_blocks_repeat(world, monkeypatch):
    conn, slug = world["conn"], world["slug"]
    order_id = _approve_order(world, _new_order(world, title="触发成功单"))
    run_id = _insert_run(world, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("db_instance", world["inst_ok"].id)],
        )
    calls: list[dict] = []

    def fake_start(project, kind, user, *, conn, ip="", triggered_by="manual"):
        calls.append({
            "project": project, "kind": kind, "user": user, "ip": ip,
            "triggered_by": triggered_by,
            "deploy_locked": deploy_executor.DEPLOY_LOCK.locked(),
            "inspection_locked": executor.INSPECTION_LOCK.locked(),
        })
        return executor.RunStart(77, "")

    monkeypatch.setattr(executor, "start_run_with_status", fake_start)

    # 手动触发（页面入口语义：当前用户 + 请求 IP），真启动才关联轮次
    triggered, message = deploy_health.trigger_inspection(
        for_projects((slug,)), run_id, conn, user=world["operator"], ip="203.0.113.5",
    )
    assert triggered is True and message == ""
    assert calls == [{
        "project": slug, "kind": "http", "user": world["operator"], "ip": "203.0.113.5",
        "triggered_by": "deployment", "deploy_locked": False, "inspection_locked": False,
    }]
    rows = _health_rows(world, run_id)
    assert all(row["inspection_run_id"] == 77 for row in rows)

    # 全部解析完成 → 重复触发被拒绝，不再起新轮
    with db.transaction(conn):
        conn.execute(
            "UPDATE deploy_run_health SET status='ok', verdict='ok', checked_at=?"
            " WHERE scope=? AND run_id=?",
            (now_text(), slug, run_id),
        )
    calls.clear()
    triggered, message = deploy_health.trigger_inspection(
        for_projects((slug,)), run_id, conn, user=world["operator"], ip="203.0.113.5",
    )
    assert triggered is False and message == deploy_health.MSG_ALREADY_RESOLVED
    assert calls == []


# ------------------------------------------------------------------ 结果映射


def _full_mapping_world(world):
    """一轮 ok 巡检 + 六类结果行；返回 (run_id, inspection_run_id)。"""
    conn, slug = world["conn"], world["slug"]
    order_id = _approve_order(world, _new_order(world, title="映射单"))
    run_id = _insert_run(world, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id,
            sorted({(spec[0], spec[1]) for spec in (
                ("http_target", world["http"].id),
                ("db_instance", world["inst_ok"].id),
                ("db_instance", world["inst_fail"].id),
                ("host", "10.0.0.8"), ("host", "10.0.0.9"), ("host", "10.0.0.99"),
                ("flink_link", "link-001"), ("rocketmq_cluster", "rmq-001"),
                ("k8s_cluster", "k8s-001"), ("k8s_cluster", "k8s-404"),
            )}),
        )
    round_id = _inspection_round(world)
    _add_item(world, round_id, "http", "门户首页", "ok", {
        "target": {"name": "门户首页", "url": "https://portal.test/health"},
        "http_status": 200,
    })
    _add_item(world, round_id, "db", "订单库", "ok", {"instance": {"id": world["inst_ok"].id}})
    _add_item(world, round_id, "db", "报表库", "fail", {"instance": {"id": world["inst_fail"].id}})
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO item_result (run_id, kind, ordinal, name, system, verdict, elapsed_ms, detail_json)"
            " VALUES (?, 'hosts', 0, '', '', '', NULL, ?)",
            (round_id, json.dumps({
                "hosts": {"hosts": [
                    {"ip": "10.0.0.8", "summary": OK_SUMMARY},
                    {"ip": "10.0.0.9", "summary": BAD_SUMMARY},
                ]},
            }, ensure_ascii=False)),
        )
        conn.execute(
            "INSERT INTO flink_check (scope, link_id, run_id, collected_at, verdict, severity)"
            " VALUES (?,?,?,?,?,?)",
            (slug, "link-001", round_id, now_text(), "ok", "ok"),
        )
        conn.execute(
            "INSERT INTO rocketmq_check (scope, cluster_id, run_id, collected_at, verdict, severity)"
            " VALUES (?,?,?,?,?,?)",
            (slug, "rmq-001", round_id, now_text(), "fail", "critical"),
        )
        conn.execute(
            "INSERT INTO k8s_check (scope, cluster_id, run_id, collected_at, hits_json)"
            " VALUES (?,?,?,?,?)",
            (slug, "k8s-001", round_id, now_text(), json.dumps([
                {"key": "cluster_unreachable", "level": "critical"},
            ])),
        )
    _link_all(world, run_id, round_id)
    return run_id, round_id


def test_sync_maps_all_six_types(world):
    conn, slug = world["conn"], world["slug"]
    run_id, round_id = _full_mapping_world(world)
    changed = deploy_health.sync_for_deploy_run(for_projects((slug,)), run_id, conn)
    assert changed == len(world["target_ids"])
    rows = {row["asset_key"]: row for row in _health_rows(world, run_id)}
    assert rows[world["http"].id]["status"] == "ok"
    assert rows[world["inst_ok"].id]["status"] == "ok"
    assert rows[world["inst_fail"].id]["status"] == "fail"
    assert rows["10.0.0.8"]["status"] == "ok"          # host_verdict 复用现算
    assert rows["10.0.0.9"]["status"] == "fail"        # bad → fail（verdict 保留原档位）
    assert rows["10.0.0.9"]["verdict"] in ("bad", "watch")
    assert rows["10.0.0.99"]["status"] == "unknown"    # 快照无该 IP
    assert rows["link-001"]["status"] == "ok"
    assert rows["rmq-001"]["status"] == "fail"
    assert rows["k8s-001"]["status"] == "fail"         # derive_status：critical 命中 fail 口径
    assert rows["k8s-404"]["status"] == "unknown"      # 该轮无此集群结果
    assert all(row["inspection_run_id"] == round_id for row in rows.values())
    assert all(row["checked_at"] for row in rows.values() if row["status"] in ("ok", "fail"))

    # 幂等：第二次同步只重算仍为 unknown 的两行（同轮同结果，结论不变）
    before = _health_rows(world, run_id)
    assert deploy_health.sync_for_deploy_run(for_projects((slug,)), run_id, conn) == 2
    assert _health_rows(world, run_id) == before


def test_sync_http_duplicate_names_empty_round_and_gone_target(world):
    conn, slug = world["conn"], world["slug"]
    # 同名两行 → 无法唯一匹配 → unknown
    order_id = _approve_order(world, _new_order(world, title="同名多义单"))
    dup_run = _insert_run(world, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, dup_run,
            [("http_target", world["http"].id)],
        )
    dup_round = _inspection_round(world)
    for verdict in ("ok", "fail"):
        _add_item(world, dup_round, "http", "门户首页", verdict, {"target": {"name": "门户首页"}})
    _link_all(world, dup_run, dup_round)
    deploy_health.sync_for_deploy_run(for_projects((slug,)), dup_run, conn)
    dup_rows = [row for row in _health_rows(world, dup_run) if row["asset_type"] == "http_target"]
    assert dup_rows[0]["status"] == "unknown"
    assert dup_rows[0]["note"] == "同名目标存在多个结果，无法唯一匹配"

    # 空轮次（项目未启用巡检项）：全部 unknown + 专用文案，绝不 ok
    empty_order = _approve_order(world, _new_order(world, title="空轮次单"))
    empty_run = _insert_run(world, empty_order)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, empty_run, [("host", "10.0.0.8")],
        )
    empty_round = _inspection_round(world)
    _link_all(world, empty_run, empty_round)
    deploy_health.sync_for_deploy_run(for_projects((slug,)), empty_run, conn)
    for row in _health_rows(world, empty_run):
        assert row["status"] == "unknown"
        assert row["note"] == "项目未启用巡检项"

    # HTTP 目标被删除：名称解析不到 → unknown
    gone_order = _approve_order(world, _new_order(world, title="目标删除单"))
    gone_run = _insert_run(world, gone_order)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, gone_run,
            [("http_target", world["http"].id)],
        )
    gone_round = _inspection_round(world)
    _add_item(world, gone_round, "http", "门户首页", "ok", {"target": {"name": "门户首页"}})
    _link_all(world, gone_run, gone_round)
    conn.execute(
        "DELETE FROM http_target WHERE project_id = ? AND id = ?", (slug, world["http"].id),
    )
    deploy_health.sync_for_deploy_run(for_projects((slug,)), gone_run, conn)
    gone_rows = [row for row in _health_rows(world, gone_run) if row["asset_type"] == "http_target"]
    assert gone_rows[0]["status"] == "unknown"
    assert gone_rows[0]["note"] == "目标已不存在，无法匹配巡检结果"


def test_sync_round_lifecycle_states(world):
    conn, slug = world["conn"], world["slug"]
    order_id = _approve_order(world, _new_order(world, title="轮次状态单"))
    run_id = _insert_run(world, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("host", "10.0.0.8")],
        )

    # 轮次还在跑：保持 pending
    round_id = _inspection_round(world, status="running", finished=False)
    _link_all(world, run_id, round_id)
    deploy_health.sync_for_deploy_run(for_projects((slug,)), run_id, conn)
    rows = _health_rows(world, run_id)
    assert rows[0]["status"] == "pending" and rows[0]["note"] == "巡检进行中"

    # skipped / fail → unknown + 中文原因
    for status, note in (
        ("skipped", "巡检轮次未执行（被跳过）"),
        ("fail", "巡检轮次未正常完成，无法判定"),
    ):
        with db.transaction(conn):
            conn.execute(
                "UPDATE deploy_run_health SET status='pending', note='待巡检'"
                " WHERE scope=? AND run_id=?", (slug, run_id),
            )
            conn.execute(
                "UPDATE inspection_run SET status=?, finished_at=? WHERE id=?",
                (status, None if status == "skipped" else now_text(), round_id),
            )
        deploy_health.sync_for_deploy_run(for_projects((slug,)), run_id, conn)
        row = _health_rows(world, run_id)[0]
        assert row["status"] == "unknown" and row["note"] == note

    # 轮次被删（retention 清理/归档）→ unknown，绝不冒充 ok
    conn.execute("DELETE FROM inspection_run WHERE id = ?", (round_id,))
    with db.transaction(conn):
        conn.execute(
            "UPDATE deploy_run_health SET status='pending', note='待巡检'"
            " WHERE scope=? AND run_id=?", (slug, run_id),
        )
    deploy_health.sync_for_deploy_run(for_projects((slug,)), run_id, conn)
    row = _health_rows(world, run_id)[0]
    assert row["status"] == "unknown" and row["note"] == "巡检轮次已不存在"


# ------------------------------------------------------------------ Web 路由


def _web_login(app, username: str) -> TestClient:
    client = TestClient(app)
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


def _csrf(client, path):
    page = client.get(path)
    assert page.status_code == 200, page.text
    return extract_csrf(page.text)


class _FakeProc:
    """最小假进程：执行器读 stdout/stderr 到 EOF、退出码 0。"""

    def __init__(self) -> None:
        self.stdout = iter([])
        self.stderr = iter([])
        self.returncode = 0
        self.pid = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode

    def close(self):
        pass


def _wait_terminal(world, run_id, timeout=6.0):
    conn, slug = world["conn"], world["slug"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT status FROM deploy_run WHERE scope=? AND id=?", (slug, run_id),
        ).fetchone()
        if row is not None and row["status"] in ("succeeded", "failed", "interrupted"):
            return row["status"]
        time.sleep(0.005)
    raise AssertionError(f"运行 {run_id} 未在 {timeout}s 内进入终态")


def _fake_round_starter(world):
    """假巡检启动：真建一轮 ok 轮次并写入 HTTP 结果行（记录调用与轮次 id）。"""
    calls: list[dict] = []

    def fake_start(project, kind, user, *, conn, ip="", triggered_by="manual"):
        round_id = inspection_runs.create(
            slug=project, kind=kind, triggered_by=user.username, conn=conn,
        )
        with db.transaction(conn):
            conn.execute(
                "UPDATE inspection_run SET status='ok', finished_at=? WHERE id=?",
                (now_text(), round_id),
            )
            conn.execute(
                "INSERT INTO item_result (run_id, kind, ordinal, name, system, verdict,"
                " elapsed_ms, detail_json) VALUES (?,?,?,?,?,?,?,?)",
                (round_id, "http", 0, "门户首页", "", "ok", None,
                 json.dumps({"target": {"name": "门户首页"}}, ensure_ascii=False)),
            )
        calls.append({
            "project": project, "kind": kind, "ip": ip, "triggered_by": triggered_by,
            "deploy_locked": deploy_executor.DEPLOY_LOCK.locked(), "round_id": round_id,
        })
        return executor.RunStart(round_id, "")

    return fake_start, calls


@pytest.fixture
def web(server_app, world):
    app, _ = server_app
    return {**world, "app": app, "base": f"/projects/{world['slug']}/deploy"}


def test_web_execute_registers_and_page_syncs_health(web, monkeypatch):
    """全链路：health_check=1 的运行终态后自动登记并触发；详情页读取时同步结论。"""
    conn, slug, base = web["conn"], web["slug"], web["base"]
    fake_start, calls = _fake_round_starter(web)
    monkeypatch.setattr(executor, "start_run_with_status", fake_start)
    monkeypatch.setattr(deploy_executor, "spawn_process", lambda argv, env, cwd: _FakeProc())

    order_id = _approve_order(web, _new_order(web, title="健康全链路单"))
    operator = _web_login(web["app"], "health-operator")
    detail = f"{base}/orders/{order_id}"
    token = _csrf(operator, detail)
    resp = operator.post(
        f"{detail}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    run_id = int(resp.headers["location"].rsplit("/", 1)[-1])
    assert _wait_terminal(web, run_id) == "succeeded"

    # worker 收尾自动登记 + 自动触发（假巡检真建轮次），且触发发生在部署锁之外。
    # 终态写入与登记/触发之间存在微小窗口（_post_terminal 先落终态再登记），
    # 并行/高负载下轮询可能先看到终态——等触发记录出现再断言。
    deadline = time.monotonic() + 6.0
    while not calls and time.monotonic() < deadline:
        time.sleep(0.005)
    assert calls and calls[0]["deploy_locked"] is False
    rows = _health_rows(web, run_id)
    assert len(rows) == len(web["target_ids"])
    assert {row["inspection_run_id"] for row in rows} == {calls[0]["round_id"]}

    # 详情页读取时惰性同步：HTTP ok → 健康行 ok；仍有 unknown 行 → 按钮可见
    page = operator.get(f"{base}/runs/{run_id}")
    assert page.status_code == 200
    http_rows = [row for row in _health_rows(web, run_id) if row["asset_type"] == "http_target"]
    assert http_rows[0]["status"] == "ok"
    assert "正常" in page.text
    assert f"{base}/runs/{run_id}/health-check" in page.text

    # 全部解析后按钮消失，重复 POST 拿到中文提示
    with db.transaction(conn):
        conn.execute(
            "UPDATE deploy_run_health SET status='ok', verdict='ok'"
            " WHERE scope=? AND run_id=?", (slug, run_id),
        )
    page = operator.get(f"{base}/runs/{run_id}")
    assert "/health-check" not in page.text
    token = _csrf(operator, f"{base}/orders/{order_id}")
    resp = operator.post(
        f"{base}/runs/{run_id}/health-check", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 200
    assert deploy_health.MSG_ALREADY_RESOLVED in resp.text


def test_web_health_check_route_permissions_and_refusals(web, monkeypatch):
    conn, slug, base = web["conn"], web["slug"], web["base"]
    calls: list[dict] = []

    def fake_start(project, kind, user, *, conn, ip="", triggered_by="manual"):
        calls.append({"triggered_by": triggered_by, "ip": ip})
        return executor.RunStart(555, "")

    monkeypatch.setattr(executor, "start_run_with_status", fake_start)
    operator = _web_login(web["app"], "health-operator")
    viewer = _web_login(web["app"], "health-viewer")
    outsider_user = _make_user(conn, "health-outsider")
    memberships.grant(
        conn, user_id=outsider_user.id,
        project_id=web["other_project"].slug, role_code="project_admin",
    )
    outsider = _web_login(web["app"], "health-outsider")

    order_id = _approve_order(web, _new_order(web, title="路由拒绝单"))
    run_id = _insert_run(web, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("host", "10.0.0.8")],
        )

    # viewer 无按钮且 POST 404；缺 CSRF 400；不存在 404；外部项目成员 404
    page_v = viewer.get(f"{base}/runs/{run_id}")
    assert page_v.status_code == 200 and "/health-check" not in page_v.text
    token_v = _csrf(viewer, f"{base}/runs/{run_id}")
    assert viewer.post(
        f"{base}/runs/{run_id}/health-check", data={"csrf_token": token_v},
        follow_redirects=False,
    ).status_code == 404
    assert operator.post(
        f"{base}/runs/{run_id}/health-check", data={}, follow_redirects=False,
    ).status_code == 400
    token_o = _csrf(operator, f"{base}/runs/{run_id}")
    assert operator.post(
        f"{base}/runs/999999/health-check", data={"csrf_token": token_o}, follow_redirects=False,
    ).status_code == 404
    assert outsider.post(
        f"{base}/runs/{run_id}/health-check", data={"csrf_token": token_o}, follow_redirects=False,
    ).status_code == 404

    # 健康开关关闭的需求单：拒绝且不触发
    plain_order = _approve_order(web, _new_order(web, title="关闭健康单", health_check=False))
    plain_run = _insert_run(web, plain_order)
    token_plain = _csrf(operator, f"{base}/runs/{plain_run}")
    resp = operator.post(
        f"{base}/runs/{plain_run}/health-check",
        data={"csrf_token": token_plain}, follow_redirects=False,
    )
    assert resp.status_code == 200 and deploy_health.MSG_HEALTH_DISABLED in resp.text
    assert calls == []

    # 有 pending 行：触发成功 303 回详情；重复触发给中文提示
    resp = operator.post(
        f"{base}/runs/{run_id}/health-check", data={"csrf_token": token_o}, follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    assert resp.headers["location"] == f"{base}/runs/{run_id}"
    assert calls[0]["triggered_by"] == "deployment" and calls[0]["ip"]
    assert all(row["inspection_run_id"] == 555 for row in _health_rows(web, run_id))
    with db.transaction(conn):
        conn.execute(
            "UPDATE deploy_run_health SET status='ok', verdict='ok'"
            " WHERE scope=? AND run_id=?", (slug, run_id),
        )
    calls.clear()
    resp = operator.post(
        f"{base}/runs/{run_id}/health-check", data={"csrf_token": token_o}, follow_redirects=False,
    )
    assert resp.status_code == 200
    assert deploy_health.MSG_ALREADY_RESOLVED in resp.text
    assert calls == []


def test_web_page_empty_targets_and_pending_states(web):
    conn, slug, base = web["conn"], web["slug"], web["base"]
    operator = _web_login(web["app"], "health-operator")

    # 空目标 + 终态：健康区显示"本运行未登记部署目标"
    empty_order = _approve_order(web, _new_order(web, title="空目标页面单", target_ids=[]))
    empty_run = _insert_run(web, empty_order)
    page = operator.get(f"{base}/runs/{empty_run}")
    assert page.status_code == 200
    assert "本运行未登记部署目标，无健康检查" in page.text

    # 未终态：暂无登记、无触发按钮
    pending_order = _approve_order(web, _new_order(web, title="排队页面单"))
    queued_run = _insert_run(web, pending_order, status="queued")
    page = operator.get(f"{base}/runs/{queued_run}")
    assert page.status_code == 200
    assert "暂无健康检查登记" in page.text and "/health-check" not in page.text

    # pending 行（已登记未触发）：按钮可见，页面显示 待巡检
    order_id = _approve_order(web, _new_order(web, title="待巡检页面单"))
    run_id = _insert_run(web, order_id)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("host", "10.0.0.8")],
        )
    page = operator.get(f"{base}/runs/{run_id}")
    assert f"{base}/runs/{run_id}/health-check" in page.text
    assert "待巡检" in page.text
