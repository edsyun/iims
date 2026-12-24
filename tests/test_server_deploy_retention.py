"""D09 变更记录与保留清理的离线验收。

覆盖：`delete_terminal_older_than` 的有效终态矩阵（持久化终态/等效过期/已有终态运行）、
三类"永不删"（未过期单、可执行单、在途运行）、365 天边界、外键级联带走
运行/日志/健康行/目标快照、`run_retention_cleanup` 接线（计数只进服务日志、
不并入 `cleanup_retention` 审计 detail 键集）与 `deploy_health_requested` 审计契约。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import (  # noqa: E402
    db,
    deploy_executor,
    deploy_health,
    executor,
    retention,
)
from iims_server.dao import (  # noqa: E402
    deploy_assets,
    deploy_orders,
    deploy_runs,
    deploy_templates,
)
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.models import now_text  # noqa: E402


@pytest.fixture(autouse=True)
def _ensure_locks_free():
    for phase in ("before", "after"):
        if phase == "after":
            yield
        for lock in (deploy_executor.DEPLOY_LOCK, executor.INSPECTION_LOCK):
            if lock.locked():
                try:
                    lock.release()
                except RuntimeError:
                    pass


@pytest.fixture
def world(server_conn, server_project):
    """最小部署域：应用/环境/产物/模板齐全即可（订单行直接 SQL 造，精确控 updated_at）。"""
    conn = server_conn
    slug = server_project.slug
    from iims_server import paths
    from iims_server.dao import users
    from iims_server.core import auth as core_auth

    script = paths.deploy_root() / "scripts" / "deploy.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    user = users.create(
        conn, username="retention-user",
        password_record=core_auth.make_password_record("Secret123456"),
    )
    app_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["apps"],
        {"name": "保留应用", "kind": "application"}, user_id=user.id,
    )
    env_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["environments"],
        {"name": "保留环境", "kind": "test"}, user_id=user.id,
    )
    template_id = deploy_templates.save_template(
        all_scope(), conn, slug, app_id=app_id, name="保留模板",
        executor_kind="script",
        definition_json=json.dumps({"script": "deploy.sh", "args": []}, ensure_ascii=False),
        param_schema_json="[]",
        user_id=user.id,
    )
    return {"conn": conn, "slug": slug, "user_id": user.id,
            "app_id": app_id, "env_id": env_id, "template_id": template_id}


def _stamp(days: int) -> str:
    return now_text(datetime.now().astimezone() - timedelta(days=days))


def _order(
    world, *, status="expired", updated_days=400, expires_days=376, order_id=None,
    health_check=0,
) -> str:
    conn, slug = world["conn"], world["slug"]
    order_id = order_id or uuid.uuid4().hex
    conn.execute(
        "INSERT INTO deploy_order (scope, id, title, reason, status, app_id, environment_id,"
        " template_id, artifact_id, spec_json, spec_hash, health_check, requested_by,"
        " requested_at, expires_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (slug, order_id, f"清理用单 {order_id[:8]}", "保留清理验收", status,
         world["app_id"], world["env_id"], world["template_id"], "artifact-x",
         "{}", "0" * 64, health_check, world["user_id"], _stamp(updated_days),
         _stamp(expires_days), _stamp(updated_days), _stamp(updated_days)),
    )
    return order_id


def _add_run(world, order_id, *, status="succeeded", days=380):
    conn, slug = world["conn"], world["slug"]
    run_id = deploy_runs.create_in_tx(
        all_scope(), conn, slug,
        {"order_id": order_id, "app_id": world["app_id"], "environment_id": world["env_id"],
         "status": "queued", "executor_kind": "script", "requested_by": world["user_id"],
         "requested_ip": "127.0.0.1", "queued_at": _stamp(days)},
    )
    conn.execute(
        "UPDATE deploy_run SET status=?, finished_at=? WHERE scope=? AND id=?",
        (status, _stamp(days) if status != "queued" else None, slug, run_id),
    )
    return run_id


def _order_ids(world):
    rows = world["conn"].execute(
        "SELECT id FROM deploy_order WHERE scope = ?", (world["slug"],),
    ).fetchall()
    return {row["id"] for row in rows}


def test_delete_rules_matrix_and_365_boundary(world):
    conn = world["conn"]
    should_delete = {
        _order(world, status="rejected"),
        _order(world, status="cancelled"),
        _order(world, status="expired"),
        # 等效过期：审批态但有效期早于截止
        _order(world, status="pending_approval", expires_days=400),
        _order(world, status="approved", expires_days=400),
        # 已批准且已有终态运行
        _order(world, status="approved", updated_days=366),
        # 365 天边界外侧（updated_at 早于截止一天以上）
    }
    should_keep = {
        # 已批准未过期且无运行：还能被执行
        _order(world, status="approved", updated_days=400, expires_days=-10),
        # 待审批未过期
        _order(world, status="pending_approval", updated_days=400, expires_days=-10),
        # 365 天边界内侧（updated_at 晚于截止）
        _order(world, status="rejected", updated_days=364),
    }
    # 在途运行保护：等效过期单但仍有 queued 运行 → 永不删
    in_flight = _order(world, status="approved", updated_days=400, expires_days=400)
    _add_run(world, in_flight, status="running", days=0)

    deleted = deploy_orders.delete_terminal_older_than(conn, _stamp(365))
    remaining = _order_ids(world)
    assert deleted == len(should_delete)
    assert should_delete & remaining == set(), f"应删未删：{should_delete & remaining}"
    assert should_keep <= remaining, f"不应删的被删：{should_keep - remaining}"
    assert in_flight in remaining, "在途运行保护失效"

    # 幂等：再跑一遍不新增删除
    assert deploy_orders.delete_terminal_older_than(conn, _stamp(365)) == 0


def test_cascade_deletes_children_and_history_unreachable(world):
    conn, slug = world["conn"], world["slug"]
    order_id = _order(world, status="expired")
    run_id = _add_run(world, order_id, status="failed")
    conn.execute(
        "INSERT INTO deploy_order_target (scope, order_id, seq, target_id, asset_id,"
        " asset_type, asset_key, asset_name, role, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (slug, order_id, 0, None, "asset-1", "host", "10.9.9.9", "清理目标", "web", ""),
    )
    with db.transaction(conn):
        deploy_runs.append_logs_in_tx(
            all_scope(), conn, slug, run_id, [("stdout", "级联清理前日志")],
        )
    conn.execute(
        "INSERT INTO deploy_run_health (scope, run_id, asset_type, asset_key, status, verdict,"
        " inspection_run_id, checked_at, note) VALUES (?,?,?,?,?,?,?,?,?)",
        (slug, run_id, "host", "10.9.9.9", "ok", "ok", None, now_text(), ""),
    )

    assert deploy_orders.delete_terminal_older_than(conn, _stamp(365)) == 1
    assert deploy_runs.get_run(all_scope(), conn, slug, run_id) is None
    for table in ("deploy_order_target", "deploy_run", "deploy_run_log", "deploy_run_health"):
        count = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE scope = ?", (slug,),
        ).fetchone()["n"]
        assert count == 0, f"{table} 级联残留 {count} 行"


def test_retention_cleanup_wiring_keeps_audit_detail_keys(world, caplog):
    import logging

    caplog.set_level(logging.INFO)
    conn = world["conn"]
    order_id = _order(world, status="expired")
    _add_run(world, order_id)

    result = retention.run_retention_cleanup(conn)
    # 需求单被清理（本库其余表为空，deploy_order 计数即清理总数）
    assert order_id not in _order_ids(world)
    assert "deploy_order" not in result, "部署清理计数不得并入返回字典"
    # cleanup_retention 审计 detail 键集契约不漂移
    row = conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = 'cleanup_retention'"
        " ORDER BY id DESC LIMIT 1",
    ).fetchone()
    detail = json.loads(row["detail_json"])
    assert set(detail) == {"deleted", "retention_days"}
    assert "deploy_order" not in detail["deleted"]
    assert detail["retention_days"].keys().isdisjoint({"deploy_order"})
    # 服务日志记录了部署域清理计数
    assert any("部署需求单" in message for message in caplog.messages)

    # 幂等：二次清理不重复删
    assert retention.run_retention_cleanup(conn) is not None
    assert _order_ids(world) == set()


def test_deploy_health_requested_audit_contract(world, monkeypatch):
    conn, slug = world["conn"], world["slug"]
    order_id = _order(
        world, status="approved", updated_days=0, expires_days=1, health_check=1,
    )
    run_id = _add_run(world, order_id, status="succeeded", days=0)
    with db.transaction(conn):
        deploy_runs.register_health_rows_in_tx(
            all_scope(), conn, slug, run_id, [("host", "10.0.0.1")],
        )

    def fake_start(project, kind, user, *, conn, ip="", triggered_by="manual"):
        return executor.RunStart(321, "")

    monkeypatch.setattr(executor, "start_run_with_status", fake_start)
    from iims_server.dao import users

    user = users.get(conn, world["user_id"])
    triggered, message = deploy_health.trigger_inspection(
        for_projects((slug,)), run_id, conn, user=user, ip="203.0.113.10",
    )
    assert triggered is True and message == ""
    rows = [dict(r) for r in conn.execute(
        "SELECT * FROM audit_log WHERE action = 'deploy_health_requested'",
    ).fetchall()]
    assert len(rows) == 1
    audit = rows[0]
    assert audit["project_id"] == slug
    assert audit["object_type"] == "deploy_run"
    assert audit["object_id"] == str(run_id)
    assert audit["user_id"] == world["user_id"]
    assert json.loads(audit["detail_json"]) == {"inspection_run_id": 321, "target_count": 1}

    # 忙路径：inspection_run_id 为 null（skipped 轮次绝不写入审计）
    def busy_start(project, kind, user, *, conn, ip="", triggered_by="manual"):
        return executor.RunStart(0, "巡检执行器正忙，本轮已跳过")

    monkeypatch.setattr(executor, "start_run_with_status", busy_start)
    triggered, message = deploy_health.trigger_inspection(
        for_projects((slug,)), run_id, conn, user=user, ip="203.0.113.10",
    )
    assert triggered is False and message == deploy_health.MSG_INSPECTOR_BUSY
    rows = [dict(r) for r in conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = 'deploy_health_requested'"
        " ORDER BY id",
    ).fetchall()]
    assert json.loads(rows[-1]["detail_json"])["inspection_run_id"] is None
