# tests/test_server_global_roles.py
"""职责分离（M2）验收：R01–R07 + 再鉴别窗口。

覆盖三组：

1. **纯函数**：严格模式下旧超管不再产生能力/范围；三职责能力矩阵；
2. **服务层**：自授/自批拒绝、最后一名有效职责人员、审批幂等/过期/参数篡改；
3. **路由**：职责/审计/审批/项目注册页的能力守卫、再鉴别拦截、导入边界。
"""

from __future__ import annotations

import sqlite3
import threading
import types

import pytest

from iims_server import db, global_roles, paths, rbac
from iims_server import auth as server_auth
from iims_server.dao import api_tokens
from iims_server.dao import global_roles as roles_dao
from iims_server.dao import sessions as sessions_dao
from iims_server.dao import users as users_dao
from iims_server.core import auth as core_auth
from iims_server.models import now_text
from iims_server.web import deps


def _make_user(username: str, *, superadmin: bool = False, enabled: bool = True):
    conn = db.connect(paths.db_file())
    try:
        user = users_dao.create(
            conn,
            username=username,
            password_record=core_auth.make_password_record("Secret123456"),
            is_superadmin=superadmin,
        )
        if not enabled:
            users_dao.set_enabled(conn, user.id, False)
        return users_dao.get(conn, user.id)
    finally:
        conn.close()


def _assign_duty(user_id: str, role_code: str, *, active_mfa: bool = False) -> None:
    conn = db.connect(paths.db_file())
    try:
        if active_mfa:
            conn.execute(
                "INSERT INTO user_mfa_factor"
                "(user_id, state, secret_enc, created_at, activated_at) "
                "VALUES (?, 'active', 'dummy-secret', ?, ?)",
                (user_id, now_text(), now_text()),
            )
            conn.commit()
        with db.transaction(conn):
            roles_dao.grant_in_tx(
                conn, user_id=user_id, role_code=role_code, granted_by="test"
            )
    finally:
        conn.close()


def _set_mfa_mode(mode: str) -> None:
    conn = db.connect(paths.db_file())
    try:
        from iims_server.dao import settings as settings_dao

        settings_dao.set(conn, "mfa_mode", mode)
    finally:
        conn.close()


def _force_session(server_client, server_app, user_id: str) -> None:
    """绕过登录直接放一个会话 cookie（强制模式下未绑定账号无法走登录流程）。"""
    _, master_key = server_app
    conn = db.connect(paths.db_file())
    try:
        session = sessions_dao.create(conn, user_id=user_id, ttl_hours=12)
    finally:
        conn.close()
    server_client.cookies.set(
        deps.SESSION_COOKIE, server_auth.sign_session_id(session.id, master_key)
    )


def _user(username: str):
    conn = db.connect(paths.db_file())
    try:
        return users_dao.get_by_username(conn, username)
    finally:
        conn.close()


def _csrf(client, path: str) -> str:
    from tests.conftest import extract_csrf

    return extract_csrf(client.get(path).text)


# ---------- R04：严格模式与旧超管 ----------


def test_strict_mode_ignores_legacy_superadmin(server_app):
    user = _make_user("legacy-root", superadmin=True)
    for capability in rbac.Capability:
        assert rbac.can(user, capability, roles={}, strict=False) is True
        # 强制模式：没有职责、没有项目角色 → 一律拒绝
        assert (
            rbac.can(user, capability, roles={}, global_role=None, strict=True) is False
        )
    # 范围也必须一起收敛：只改 can 不改 scope 是 M2 的头号回归风险
    assert rbac.scope_for_user(user, {}).is_unrestricted is True
    scope = rbac.scope_for_user(user, {}, strict=True)
    assert scope.is_unrestricted is False and scope.visible_ids() == frozenset()
    assert rbac.capabilities_for(user, roles={}, strict=True) == frozenset()


def test_global_role_capability_matrix(server_app):
    user = _make_user("matrix-user")
    cases = {
        "system_admin": {
            rbac.Capability.MANAGE_USERS,
            rbac.Capability.MANAGE_PROJECTS,
            rbac.Capability.MANAGE_SETTINGS,
            rbac.Capability.APPROVE_IDENTITY_REQUEST,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        },
        "security_admin": {
            rbac.Capability.MANAGE_GRANTS,
            rbac.Capability.MANAGE_IDENTITY_POLICY,
            rbac.Capability.APPROVE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        },
        "audit_admin": {
            rbac.Capability.VIEW_AUDIT,
            rbac.Capability.EXPORT_AUDIT,
            rbac.Capability.MANAGE_AUDIT_POLICY,
            rbac.Capability.VIEW_AUDIT_HEALTH,
        },
    }
    for role_code, allowed in cases.items():
        for capability in rbac.Capability:
            expected = capability in allowed
            assert (
                rbac.can(
                    user,
                    capability,
                    roles={},
                    global_role=role_code,
                    strict=True,
                )
                is expected
            ), f"{role_code} 对 {capability} 的判定不符"


def test_strict_mode_route_guards_use_duties(server_client, server_app):
    from iims_server.dao import projects as projects_dao
    from iims_server.dao.scope import for_projects

    conn = db.connect(paths.db_file())
    try:
        projects_dao.create(for_projects(()), conn, name="hidden-project")
    finally:
        conn.close()
    _set_mfa_mode("enforced")
    legacy = _make_user("legacy-root-2", superadmin=True)
    _force_session(server_client, server_app, legacy.id)
    # 旧超管标志在强制模式下不再放行任何管理页；项目列表也是空的（无项目角色）
    assert server_client.get("/admin/users").status_code == 404
    assert server_client.get("/admin/audit").status_code == 404
    projects_page = server_client.get("/projects")
    assert projects_page.status_code == 200
    assert "hidden-project" not in projects_page.text


# ---------- R01 / R05：页面能力守卫 ----------


def test_r01_duty_pages_require_their_own_capability(server_client, login):
    sysadmin = _make_user("sys")
    security = _make_user("sec")
    auditor = _make_user("aud")
    viewer = _make_user("plain")
    _assign_duty(sysadmin.id, "system_admin")
    _assign_duty(security.id, "security_admin")
    _assign_duty(auditor.id, "audit_admin")

    def as_user(user):
        server_client.cookies.clear()
        login(user.username, "Secret123456")

    as_user(viewer)
    for path in ("/admin/users", "/admin/grants", "/admin/duties", "/admin/approvals",
                 "/admin/projects", "/admin/audit", "/admin/identity"):
        assert server_client.get(path).status_code == 404, path

    as_user(sysadmin)
    assert server_client.get("/admin/users").status_code == 200
    assert server_client.get("/admin/approvals").status_code == 200
    assert server_client.get("/admin/projects").status_code == 200
    assert server_client.get("/admin/grants").status_code == 404
    assert server_client.get("/admin/audit").status_code == 404
    assert server_client.get("/admin/duties").status_code == 404

    as_user(security)
    assert server_client.get("/admin/grants").status_code == 200
    assert server_client.get("/admin/duties").status_code == 200
    assert server_client.get("/admin/identity").status_code == 200
    # 安全管理员可以"看"审批记录（自己提的申请进度），但不能审批
    assert server_client.get("/admin/approvals").status_code == 200
    assert server_client.get("/admin/users").status_code == 404
    assert server_client.get("/admin/audit").status_code == 404

    as_user(auditor)
    assert server_client.get("/admin/audit").status_code == 200
    assert server_client.get("/admin/users").status_code == 404
    assert server_client.get("/admin/grants").status_code == 404
    assert server_client.get("/admin/approvals").status_code == 404


# ---------- R02：自授 / 自批 / 冲突 ----------


def test_r02_self_grant_and_self_approve_are_rejected(server_client, login):
    security = _make_user("sec-self")
    target = _make_user("target")
    _assign_duty(security.id, "security_admin")
    conn = db.connect(paths.db_file())
    try:
        # 给自己申请 -> 拒绝
        with pytest.raises(global_roles.DutyError):
            global_roles.request(
                conn,
                actor=security,
                kind="grant_duty",
                target=security,
                payload={"role_code": "system_admin"},
            )
        _assign_duty(target.id, "system_admin", active_mfa=True)
        # 再补一名有效系统管理员：否则目标是"最后一名有效人员"，停用申请会被守卫拒绝，
        # 测不到"自批拒绝"这条。
        other = _make_user("other-sys")
        _assign_duty(other.id, "system_admin", active_mfa=True)
        row = global_roles.request(
            conn,
            actor=security,
            kind="disable_user",
            target=target,
        )
        # 自己审批自己提的申请 -> 拒绝
        with pytest.raises(global_roles.DutyError):
            global_roles.approve(conn, actor=security, approval_id=row.id)
    finally:
        conn.close()


def test_r02_grant_requires_active_mfa_and_existing_duty_blocks_second(server_client):
    security = _make_user("sec-validate")
    target = _make_user("target-validate")
    _assign_duty(security.id, "security_admin")
    conn = db.connect(paths.db_file())
    try:
        # 没有 active 因子 -> 不能授予
        with pytest.raises(global_roles.DutyError):
            global_roles.request(
                conn,
                actor=security,
                kind="grant_duty",
                target=target,
                payload={"role_code": "system_admin"},
            )
        conn.execute(
            "INSERT INTO user_mfa_factor(user_id, state, secret_enc, created_at, activated_at) "
            "VALUES (?, 'active', 'dummy', ?, ?)",
            (target.id, now_text(), now_text()),
        )
        conn.commit()
        # 已有另一职责 -> 不能直接换
        _assign_duty(target.id, "system_admin")
        with pytest.raises(global_roles.DutyError):
            global_roles.request(
                conn,
                actor=security,
                kind="grant_duty",
                target=target,
                payload={"role_code": "audit_admin"},
            )
    finally:
        conn.close()


def test_r05_audit_admin_cannot_hold_operator_role(server_client):
    auditor = _make_user("aud-conflict")
    _assign_duty(auditor.id, "audit_admin", active_mfa=True)
    conn = db.connect(paths.db_file())
    try:
        from iims_server.dao import memberships as grants

        grants.grant(
            conn, user_id=auditor.id, project_id="p-test", role_code="operator"
        )
        # 项目角色侧拒绝：审计管理员不得兼任 operator/project_admin
        assert global_roles.project_role_conflict(
            conn, auditor.id, "operator"
        ), "审计管理员兼 operator 应被拒绝"
        assert global_roles.project_role_conflict(conn, auditor.id, "viewer") == ""
    finally:
        conn.close()


# ---------- R03 / R06：审批状态机与最后一人 ----------


def test_r03_approval_is_idempotent_and_binds_payload(server_client):
    security = _make_user("sec-approve")
    approver = _make_user("sys-approve")
    target = _make_user("target-approve")
    _assign_duty(security.id, "security_admin")
    _assign_duty(approver.id, "system_admin", active_mfa=True)
    _assign_duty(target.id, "system_admin", active_mfa=True)
    conn = db.connect(paths.db_file())
    try:
        row = global_roles.request(
            conn,
            actor=security,
            kind="disable_user",
            target=target,
        )
        # 参数被手改（payload 与摘要不一致）-> 拒绝
        conn.execute(
            "UPDATE approval_request SET payload_json = ? WHERE id = ?",
            ('{"role_code":"system_admin"}', row.id),
        )
        conn.commit()
        with pytest.raises(global_roles.DutyError):
            global_roles.approve(conn, actor=approver, approval_id=row.id)
        # 还原参数后正常执行
        conn.execute(
            "UPDATE approval_request SET payload_json = '{}' WHERE id = ?", (row.id,)
        )
        conn.commit()
        executed, already = global_roles.approve(
            conn, actor=approver, approval_id=row.id
        )
        assert executed.status == "executed" and already is False
        # 第二次审批 -> 幂等返回
        _, again = global_roles.approve(conn, actor=approver, approval_id=row.id)
        assert again is True
        # 停用动作真的生效
        assert users_dao.get(conn, target.id).enabled is False
    finally:
        conn.close()


def test_r03_target_and_expiry_are_bound_into_digest(server_client):
    """P2-4：审批摘要必须绑定 kind/target/expires_at，不只是 payload。"""
    security = _make_user("sec-bind")
    approver = _make_user("sys-bind")
    target = _make_user("target-bind")
    other = _make_user("target-bind-other")
    _assign_duty(security.id, "security_admin")
    _assign_duty(approver.id, "system_admin", active_mfa=True)
    _assign_duty(target.id, "system_admin", active_mfa=True)
    _assign_duty(other.id, "system_admin", active_mfa=True)
    conn = db.connect(paths.db_file())
    try:
        row = global_roles.request(
            conn, actor=security, kind="disable_user", target=target
        )
        original_expiry = row.expires_at
        # 把审批目标改成另一个人（payload 不变）-> 摘要必须对不上
        conn.execute(
            "UPDATE approval_request SET target_user_id = ? WHERE id = ?",
            (other.id, row.id),
        )
        conn.commit()
        with pytest.raises(global_roles.DutyError):
            global_roles.approve(conn, actor=approver, approval_id=row.id)
        # 恢复目标，改为延长到期时间 -> 摘要同样必须对不上
        conn.execute(
            "UPDATE approval_request SET target_user_id = ?, expires_at = ? WHERE id = ?",
            (target.id, "2099-01-01T00:00:00+08:00", row.id),
        )
        conn.commit()
        with pytest.raises(global_roles.DutyError):
            global_roles.approve(conn, actor=approver, approval_id=row.id)
        # 恢复原始到期时间后正常执行
        conn.execute(
            "UPDATE approval_request SET expires_at = ? WHERE id = ?",
            (original_expiry, row.id),
        )
        conn.commit()
        executed, already = global_roles.approve(
            conn, actor=approver, approval_id=row.id
        )
        assert executed.status == "executed" and already is False
    finally:
        conn.close()


def test_r03_expired_request_is_rejected(server_client):
    security = _make_user("sec-expire")
    approver = _make_user("sys-expire")
    target = _make_user("target-expire")
    _assign_duty(security.id, "security_admin")
    _assign_duty(approver.id, "system_admin", active_mfa=True)
    _assign_duty(target.id, "system_admin", active_mfa=True)
    conn = db.connect(paths.db_file())
    try:
        row = global_roles.request(
            conn, actor=security, kind="disable_user", target=target
        )
        conn.execute(
            "UPDATE approval_request SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+08:00", row.id),
        )
        conn.commit()
        with pytest.raises(global_roles.DutyError):
            global_roles.approve(conn, actor=approver, approval_id=row.id)
    finally:
        conn.close()


def test_r03_execution_recheck_happens_under_write_lock(server_client, monkeypatch):
    """P1-3：`_verify_execution` 必须在 `BEGIN IMMEDIATE` 之后执行。

    用一个独立连接尝试 `BEGIN IMMEDIATE`：如果复核时已经持有写锁，第二个连接
    必然拿到 "database is locked"；旧实现（复核在事务外）不会。
    """
    security = _make_user("sec-lock")
    approver = _make_user("sys-lock")
    target = _make_user("target-lock")
    _assign_duty(security.id, "security_admin")
    _assign_duty(approver.id, "system_admin", active_mfa=True)
    _assign_duty(target.id, "system_admin", active_mfa=True)

    conn = db.connect(paths.db_file())
    try:
        row = global_roles.request(
            conn, actor=security, kind="disable_user", target=target
        )
        original = global_roles._verify_execution
        saw_write_lock = {"value": False}

        def wrapper(conn_arg, *, actor, row):
            other = sqlite3.connect(paths.db_file(), timeout=0)
            try:
                with pytest.raises(sqlite3.OperationalError):
                    other.execute("BEGIN IMMEDIATE")
                saw_write_lock["value"] = True
            finally:
                other.close()
            return original(conn_arg, actor=actor, row=row)

        monkeypatch.setattr(global_roles, "_verify_execution", wrapper)
        executed, already = global_roles.approve(
            conn, actor=approver, approval_id=row.id
        )
        assert saw_write_lock["value"] is True
        assert executed.status == "executed" and already is False
    finally:
        conn.close()


def test_direct_disable_revokes_api_tokens(server_client, server_admin, login):
    """P2-1：直接停用与审批停用同口径，旧 Token 不能在重新启用后复活。"""
    admin, password = server_admin
    login(admin.username, password)
    target = _make_user("token-disable-target")
    conn = db.connect(paths.db_file())
    try:
        issued = api_tokens.issue(conn, target.id, "旧令牌")
    finally:
        conn.close()

    resp = server_client.post(
        f"/admin/users/{target.id}/disable",
        data={"csrf_token": _csrf(server_client, "/admin/users")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert users_dao.get(conn, target.id).enabled is False
        assert api_tokens.authenticate(conn, issued["token"]) is None
    finally:
        conn.close()

    resp = server_client.post(
        f"/admin/users/{target.id}/enable",
        data={"csrf_token": _csrf(server_client, "/admin/users")},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert users_dao.get(conn, target.id).enabled is True
        # 重新启用不能把停用前的 Token 复活
        assert api_tokens.authenticate(conn, issued["token"]) is None
    finally:
        conn.close()


def test_r03_concurrent_duplicate_requests_create_one_pending(server_client):
    """P2-5：同一逻辑申请并发提交只能有一条 pending（幂等闸门在写锁内）。"""
    security = _make_user("sec-dup")
    target = _make_user("target-dup")
    other = _make_user("target-dup-backup")
    _assign_duty(security.id, "security_admin")
    _assign_duty(target.id, "system_admin", active_mfa=True)
    _assign_duty(other.id, "system_admin", active_mfa=True)

    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []

    def submit() -> None:
        conn = db.connect(paths.db_file())
        try:
            barrier.wait(timeout=5)
            row = global_roles.request(
                conn, actor=security, kind="disable_user", target=target
            )
            results.append(row.id)
        except BaseException as exc:  # noqa: BLE001 —— 线程里要把异常带回主线程断言
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=submit) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors, errors
    assert len(results) == 2 and len(set(results)) == 1
    conn = db.connect(paths.db_file())
    try:
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM approval_request "
            "WHERE kind = 'disable_user' AND target_user_id = ? AND status = 'pending'",
            (target.id,),
        ).fetchone()["c"]
        assert count == 1
    finally:
        conn.close()


def test_r06_last_valid_duty_holder_cannot_be_removed(server_app):
    only = _make_user("only-security")
    _assign_duty(only.id, "security_admin", active_mfa=True)
    requester = _make_user("sec-requester")
    _assign_duty(requester.id, "security_admin")  # 无因子 = 无效人员，不算"另一根柱子"
    conn = db.connect(paths.db_file())
    try:
        with pytest.raises(global_roles.DutyError):
            global_roles.revoke_duty_offline(conn, username=only.username)
        # 删除同样会让职责失效：最后一名有效人员不能被删除
        with pytest.raises(global_roles.DutyError):
            global_roles.request(
                conn,
                actor=requester,
                kind="delete_user",
                target=only,
            )
        # 在线重置会让其暂时失去"有效"资格：同样拒绝，指向离线恢复
        with pytest.raises(global_roles.DutyError):
            global_roles.request(
                conn,
                actor=requester,
                kind="mfa_reset",
                target=only,
            )
    finally:
        conn.close()


def test_approvals_page_keeps_active_queue_separate_from_paginated_history(server_client, login):
    from datetime import datetime, timedelta

    from iims_server.dao import approvals
    from tests.conftest import extract_csrf

    reviewer = _make_user("queue-reviewer")
    _assign_duty(reviewer.id, "system_admin")
    now = datetime.now().astimezone()
    conn = db.connect(paths.db_file())
    try:
        def create(approval_id, created, note=""):
            return approvals.create_in_tx(
                conn, approval_id=approval_id, kind="enable_user", target_user_id="other",
                requested_by="requester", payload_json="{}", payload_hash="hash", note=note, now=created,
            )

        with db.transaction(conn):
            create("live-request", now - timedelta(hours=1))
            create("expired-request", now - timedelta(days=2), "较早过期的申请")
            for i in range(201):
                row = create(f"history-{i:03}", now, f"历史记录 {i:03}")
                approvals.mark_rejected_in_tx(conn, row.id, decided_by=reviewer.id, now=now)
    finally:
        conn.close()
    login(reviewer.username, "Secret123456")
    first = server_client.get("/admin/approvals")
    last = server_client.get("/admin/approvals?page=5")
    for page in (first, last):
        assert page.status_code == 200
        assert '/admin/approvals/live-request/approve' in page.text
        assert '/admin/approvals/expired-request/approve' not in page.text
        assert extract_csrf(page.text)
    assert 'href="?page_size=50&page=2"' in first.text
    assert "历史记录 200" in first.text and "历史记录 000" not in first.text
    assert "历史记录 000" in last.text and "历史记录 200" not in last.text
    assert "较早过期的申请" in last.text


# ---------- R07：最小管理投影与导入边界 ----------


def test_r07_management_directory_is_minimal(server_client, login, server_admin):
    from iims_server.dao import projects as projects_dao
    from iims_server.dao.scope import for_projects

    conn = db.connect(paths.db_file())
    try:
        projects_dao.create(for_projects(()), conn, name="目录项目")
    finally:
        conn.close()
    admin, password = server_admin
    login(admin.username, password)
    page = server_client.get("/admin/projects")
    assert page.status_code == 200
    # 目录页的现实字段只有三列；业务字段（检查项/报告/凭据）不出现在表头。
    assert "<th>标识</th>" in page.text
    assert "<th>名称</th>" in page.text
    assert "<th>状态</th>" in page.text
    assert "<th>检查项</th>" not in page.text
    assert "<th>报告</th>" not in page.text


def test_r07_import_boundary_rejects_without_edit(server_app):
    from iims_server.web.routes_bundle import _import_denied_reason

    user = _make_user("bundle-user")
    request = types.SimpleNamespace(
        state=types.SimpleNamespace(
            roles={"p-0001": "viewer"},
            global_role=None,
            strict=False,
            user=user,
        )
    )
    merge_plan = types.SimpleNamespace(
        matched_slug="p-0001", mode="merge", name="项目一"
    )
    new_plan = types.SimpleNamespace(matched_slug="", mode="new", name="新项目")
    assert _import_denied_reason(request, [merge_plan])
    assert _import_denied_reason(request, [new_plan]) == ""


# ---------- 离线运维命令 ----------


def test_cli_duty_grant_and_status(server_app, capsys):
    from iims_server import cli

    _make_user("cli-user")
    assert cli.main(["duty-grant", "--username", "cli-user", "--role", "system_admin"]) == 0
    conn = db.connect(paths.db_file())
    try:
        target = users_dao.get_by_username(conn, "cli-user")
        assert global_roles.current(conn, target.id) == "system_admin"
    finally:
        conn.close()
    assert cli.main(["duties-status"]) == 0
    out = capsys.readouterr().out
    assert "系统管理员" in out and "cli-user" in out
    assert cli.main(["duty-revoke", "--username", "cli-user"]) == 0


# ---------- 再鉴别窗口 ----------


def test_recent_reauth_blocks_high_risk_then_accepts(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    try:
        # 取签名前的会话 id：直接按 user 找最新会话
        sessions = sessions_dao.list_for_user(conn, admin.id)
        target_session = sessions[0]
        conn.execute(
            "UPDATE session SET reauth_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+08:00", target_session.id),
        )
        conn.commit()
    finally:
        conn.close()

    response = server_client.post(
        "/admin/users",
        data={
            "csrf_token": _csrf(server_client, "/admin/users"),
            "username": "blocked-user",
            "password": "Secret123456",
            "confirm_password": "Secret123456",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "/reauth" in response.headers["location"]

    # 准备模式下未绑定账号只验密码即可续窗
    assert server_client.get("/reauth").status_code == 200
    reauth = server_client.post(
        "/reauth",
        data={
            "csrf_token": _csrf(server_client, "/admin/users"),
            "password": password,
            "next": "/admin/users",
        },
        follow_redirects=False,
    )
    assert reauth.status_code == 303
    assert server_client.post(
        "/admin/users",
        data={
            "csrf_token": _csrf(server_client, "/admin/users"),
            "username": "blocked-user",
            "password": "Secret123456",
            "confirm_password": "Secret123456",
        },
        follow_redirects=False,
    ).status_code == 303


def test_reauth_wrong_password_counts_as_password_failure(server_client, server_admin, login):
    """再鉴别失败必须计入密码失败计数——否则被盗会话可以在 /reauth 上无限试密码。"""
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    try:
        sessions = sessions_dao.list_for_user(conn, admin.id)
        conn.execute(
            "UPDATE session SET reauth_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+08:00", sessions[0].id),
        )
        conn.commit()
    finally:
        conn.close()
    response = server_client.post(
        "/reauth",
        data={
            "csrf_token": _csrf(server_client, "/admin/users"),
            "password": "wrong-password",
            "next": "/admin/users",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    conn = db.connect(paths.db_file())
    try:
        fresh = users_dao.get(conn, admin.id)
        assert fresh.failed_attempts == 1
    finally:
        conn.close()
