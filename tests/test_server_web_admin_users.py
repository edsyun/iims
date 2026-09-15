# tests/test_server_web_admin_users.py
"""用户管理页：能力门槛（GET 与 POST）、增删改、重置密码、自锁守卫、全程审计。

口径（Task 14 已定，本模块与之一致）：

- CSRF 失败 → **400**（表单已过期，重试没用，必须刷新页面）；
- 表单内容不合法 / 自锁守卫命中 → **200** 原地重渲染并显示中文原因；
- 无能力 → 全局统一 **404**（不暴露"存在但无权"），GET 与 POST 都要覆盖。

token 一律从页面**隐藏域**取（``tests.conftest.extract_csrf``，全仓唯一实现）：
从 cookie 取会让"隐藏域渲染成空值"这类真 bug 在测试里隐身。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims.core import auth as core_auth  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


def _token(client) -> str:
    """当前管理页隐藏域里的 csrf_token（= 真实浏览器提交的值）。"""
    return extract_csrf(client.get("/admin/users").text)


# ---------- 能力门槛 ----------


def test_admin_users_requires_superadmin(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    # 无权限 → 统一 404（不暴露"存在但无权"）
    assert server_client.get("/admin/users").status_code == 404


def test_all_write_routes_require_superadmin(server_client, server_user, login):
    """**每条**写路由都要过能力门槛：页面隐藏只是体验，不是安全措施。

    计划只测了 GET。五条写路由共享同一个门槛常量，漏挂一条就是一条越权写入路径，
    所以这里逐条打一遍。token 刻意从 ``/me`` 表单取一个**有效**的会话 CSRF：否则
    请求会被 CSRF 的 400 挡下，用例就"靠别的机制侥幸通过"了。
    """
    user, password = server_user
    login(user.username, password)
    token = extract_csrf(server_client.get("/me").text)
    for url in (
        "/admin/users",
        f"/admin/users/{user.id}/enable",
        f"/admin/users/{user.id}/disable",
        f"/admin/users/{user.id}/reset-password",
        f"/admin/users/{user.id}/delete",
    ):
        response = server_client.post(
            url,
            data={
                "csrf_token": token,
                "username": "mallory",
                "password": "Mallory12345",
                "confirm_password": "Mallory12345",
            },
            follow_redirects=False,
        )
        assert response.status_code == 404, f"{url} 没校验能力，返回 {response.status_code}"

    conn = db.connect(paths.db_file())
    assert users_dao.get_by_username(conn, "mallory") is None  # 建号没生效
    refreshed = users_dao.get(conn, user.id)
    conn.close()
    assert refreshed is not None and refreshed.enabled is True  # 停用/删除没生效
    assert core_auth.verify_password_record(password, refreshed.password) is True  # 重置没生效


# ---------- 列表与新建 ----------


def test_list_shows_users(server_client, server_admin, server_user, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.get("/admin/users")
    assert response.status_code == 200
    assert "root" in response.text and "alice" in response.text


def test_create_user(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/users",
        data={
            "csrf_token": _token(server_client),
            "username": "bob",
            "display_name": "鲍勃",
            "password": "BobSecret123",
            "confirm_password": "BobSecret123",
            "is_superadmin": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    created = users_dao.get_by_username(conn, "bob")
    conn.close()
    assert created is not None and created.display_name == "鲍勃"
    assert core_auth.verify_password_record("BobSecret123", created.password) is True
    # 别人代设的密码一律要求首登改密（这条路由的语义，草稿只写在注释里）
    assert created.must_change_password is True
    # 没勾的复选框（浏览器根本不会送这个字段）不能变成超管
    assert created.is_superadmin is False


def test_create_superadmin_flag_is_exact_not_truthy(server_client, server_admin, login):
    """``is_superadmin`` 只有真的送了 ``"1"`` 才算超管。

    ``bool(表单值)`` 会把 ``"0"`` 判成 True——那正是"复选框没勾却建成超管"。
    """
    admin, password = server_admin
    login(admin.username, password)
    token = _token(server_client)
    for username, flag in (("root2", "1"), ("carol", "0")):
        response = server_client.post(
            "/admin/users",
            data={
                "csrf_token": token,
                "username": username,
                "password": "Whatever12345",
                "confirm_password": "Whatever12345",
                "is_superadmin": flag,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert users_dao.get_by_username(conn, "root2").is_superadmin is True
    assert users_dao.get_by_username(conn, "carol").is_superadmin is False
    conn.close()


def test_create_user_rejects_duplicate(server_client, server_admin, server_user, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/users",
        data={
            "csrf_token": _token(server_client),
            "username": "alice",
            "display_name": "",
            "password": "Whatever12345",
            "confirm_password": "Whatever12345",
            "is_superadmin": "",
        },
    )
    # 校验失败 = 请重填 → 200 重渲染（400 只留给 CSRF）
    assert response.status_code == 200
    assert "已存在" in response.text


def test_create_user_rejects_weak_password(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/users",
        data={
            "csrf_token": _token(server_client),
            "username": "weakling",
            "display_name": "",
            "password": "weak",
            "confirm_password": "weak",
            "is_superadmin": "",
        },
    )
    assert response.status_code == 200
    assert "至少" in response.text


def test_create_user_rejects_bad_username(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/users",
        data={
            "csrf_token": _token(server_client),
            "username": "Bad Name",
            "display_name": "",
            "password": "Whatever12345",
            "confirm_password": "Whatever12345",
            "is_superadmin": "",
        },
    )
    assert response.status_code == 200
    # 不能只断言 "用户名"——表格表头与表单标签里本来就有这三个字，那样这条用例永远为真
    assert "只能是 3~32 位" in response.text


# ---------- 启停 / 重置密码 ----------


def test_disable_and_enable_user(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)

    assert server_client.post(
        f"/admin/users/{user.id}/disable",
        data={"csrf_token": _token(server_client)},
        follow_redirects=False,
    ).status_code == 303
    conn = db.connect(paths.db_file())
    assert users_dao.get(conn, user.id).enabled is False

    assert server_client.post(
        f"/admin/users/{user.id}/enable",
        data={"csrf_token": _token(server_client)},
        follow_redirects=False,
    ).status_code == 303
    assert users_dao.get(conn, user.id).enabled is True
    conn.close()


def test_reset_password_forces_change_on_next_login(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        f"/admin/users/{user.id}/reset-password",
        data={"csrf_token": _token(server_client), "password": "ResetSecret123"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    refreshed = users_dao.get(conn, user.id)
    conn.close()
    assert refreshed.must_change_password is True
    assert core_auth.verify_password_record("ResetSecret123", refreshed.password) is True


# ---------- 自锁守卫 ----------


def test_cannot_remove_self_by_disable_or_delete(server_client, server_admin, login):
    """自锁守卫：不能停用/删除自己（否则手滑一次就再也进不去）。"""
    admin, password = server_admin
    login(admin.username, password)
    for action in ("disable", "delete"):
        response = server_client.post(
            f"/admin/users/{admin.id}/{action}",
            data={"csrf_token": _token(server_client)},
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert "不能" in response.text
    conn = db.connect(paths.db_file())
    still_there = users_dao.get(conn, admin.id)
    conn.close()
    assert still_there is not None and still_there.enabled is True


def test_no_promote_or_demote_entry_so_lockout_is_structurally_impossible(
    server_client, server_admin, server_user, login
):
    """S1 没有"提升/取消超管"入口 → 超管只增不减，「最后一个超管消失」不可能发生。

    这就是本阶段不需要 last-superadmin 守卫的原因（守卫需要能触达它的操作存在）。
    **S2+ 一旦增加授予/取消超管，必须补上该守卫**——这条用例是那个提醒的落脚点。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    for action in ("promote", "demote"):
        response = server_client.post(
            f"/admin/users/{user.id}/{action}",
            data={"csrf_token": _token(server_client)},
            follow_redirects=False,
        )
        assert response.status_code == 404
    conn = db.connect(paths.db_file())
    assert users_dao.get(conn, user.id).is_superadmin is False
    conn.close()


def test_superadmin_can_disable_another_superadmin(server_client, server_admin, login):
    """只要操作者自己还是启用的超管，停用另一个超管是允许的（不是"最后一个"）。"""
    admin, password = server_admin
    conn = db.connect(paths.db_file())
    second = users_dao.create(
        conn,
        username="root2",
        password_record=core_auth.make_password_record("Root2Secret123"),
        is_superadmin=True,
    )
    conn.close()

    login(admin.username, password)
    response = server_client.post(
        f"/admin/users/{second.id}/disable",
        data={"csrf_token": _token(server_client)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert users_dao.get(conn, second.id).enabled is False
    conn.close()


# ---------- 删除级联 / 审计 / CSRF ----------


def test_delete_user_removes_their_grants(server_client, server_admin, server_user, login):
    from iims_server.dao import memberships as grants

    admin, password = server_admin
    user, _ = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-0001", role_code="viewer")
    conn.close()

    login(admin.username, password)
    assert server_client.post(
        f"/admin/users/{user.id}/delete",
        data={"csrf_token": _token(server_client)},
        follow_redirects=False,
    ).status_code == 303
    conn = db.connect(paths.db_file())
    assert users_dao.get(conn, user.id) is None
    assert grants.list_for_user(conn, user.id) == []
    conn.close()


def test_admin_actions_are_audited(server_client, server_admin, server_user, login):
    """五个写动作各留一条审计（"全程审计"得真的覆盖全程），且都带来源 IP。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    token = _token(server_client)

    def post(url: str, **fields):
        return server_client.post(
            url, data={"csrf_token": token, **fields}, follow_redirects=False
        )

    assert post(
        "/admin/users",
        username="bob",
        password="BobSecret123",
        confirm_password="BobSecret123",
        is_superadmin="",
    ).status_code == 303
    conn = db.connect(paths.db_file())
    bob = users_dao.get_by_username(conn, "bob")
    conn.close()

    assert post(f"/admin/users/{user.id}/disable").status_code == 303
    assert post(f"/admin/users/{user.id}/enable").status_code == 303
    assert post(f"/admin/users/{user.id}/reset-password", password="ResetSecret123").status_code == 303
    assert post(f"/admin/users/{bob.id}/delete").status_code == 303

    conn = db.connect(paths.db_file())
    entries = audit_dao.list_recent(conn)
    conn.close()
    actions = {entry.action for entry in entries}
    assert {"create_user", "disable_user", "enable_user", "reset_password", "delete_user"} <= actions
    # ip 必须真的写进去：忘了传 ip= 时它是空串（C7 的收口点）
    assert all(entry.ip for entry in entries if entry.action.endswith("_user"))


def test_admin_users_requires_csrf(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        f"/admin/users/{user.id}/delete", data={"csrf_token": "bad"}, follow_redirects=False
    )
    assert response.status_code == 400
