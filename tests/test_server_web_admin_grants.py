# tests/test_server_web_admin_grants.py
"""项目授权页与审计页：能力门槛（GET 与 POST）、授权/改授/收回、审计查询与分页。

口径（Task 14/15 已定，本模块与之一致）：

- CSRF 失败 → **400**（表单已过期，重试没用，必须先刷新页面）；
- 表单内容不合法 → **200** 原地重渲染并显示中文原因；
- 无能力 → 全局统一 **404**（不暴露"存在但无权"），GET 与 POST 都要覆盖。

两个页面都要把裸 UUID 解析成用户名：``audit_log`` 没有外键（只有 membership / session 是
CASCADE），用户删掉后审计行还在、``users_dao.list_all()`` 查不到它，所以解析不到时必须
逐级回退（detail 里留下的用户名 → 「已删除用户」），绝不能把裸 id 当主显示。

token 一律从页面**隐藏域**取（``tests.conftest.extract_csrf``，全仓唯一实现）：
从 cookie 取会让"隐藏域渲染成空值"这类真 bug 在测试里隐身。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


def _token(client) -> str:
    """授权页隐藏域里的 csrf_token（= 真实浏览器提交的值）。"""
    return extract_csrf(client.get("/admin/grants").text)


def _all_grants() -> list:
    conn = db.connect(paths.db_file())
    rows = grants.list_all(conn)
    conn.close()
    return rows


def _post_grant(client, user_id: str, *, project_id: str = "p-0001", role_code: str = "viewer"):
    """以当前登录超管的身份授权（每次现取隐藏域 token）。"""
    return client.post(
        "/admin/grants",
        data={
            "csrf_token": _token(client),
            "user_id": user_id,
            "project_id": project_id,
            "role_code": role_code,
        },
        follow_redirects=False,
    )


def _create_user(client, username: str, password: str = "BobSecret123"):
    """以当前登录超管的身份建一个用户并返回它（多个用例要造"随后会被删的用户"）。"""
    response = client.post(
        "/admin/users",
        data={
            "csrf_token": extract_csrf(client.get("/admin/users").text),
            "username": username,
            "display_name": "",
            "password": password,
            "confirm_password": password,
            "is_superadmin": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    created = users_dao.get_by_username(conn, username)
    conn.close()
    return created


# ---------- 能力门槛 ----------


def test_grants_page_requires_superadmin(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    assert server_client.get("/admin/grants").status_code == 404


def test_audit_page_requires_superadmin(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    assert server_client.get("/admin/audit").status_code == 404


def test_all_write_routes_require_superadmin(server_client, server_user, login):
    """**每条**写路由都要过能力门槛：页面隐藏只是体验，不是安全措施。

    token 刻意从 ``/me`` 取一个**有效**的会话 CSRF：否则请求会被 CSRF 的 400 挡下，
    用例就"靠别的机制侥幸通过"了（Task 15 同一先例）。
    """
    user, password = server_user
    login(user.username, password)
    token = extract_csrf(server_client.get("/me").text)
    for url in ("/admin/grants", f"/admin/grants/{user.id}/revoke"):
        response = server_client.post(
            url,
            data={
                "csrf_token": token,
                "user_id": user.id,
                "project_id": "p-0001",
                "role_code": "viewer",
            },
            follow_redirects=False,
        )
        assert response.status_code == 404, f"{url} 没校验能力，返回 {response.status_code}"
    assert _all_grants() == []  # 越权写入没有生效


# ---------- 授权 / 改授 / 收回 ----------


def test_grant_form_offers_only_project_roles(server_client, server_admin, login):
    """下拉里只有三个**项目**角色：超管是用户级标志，库层还有 CHECK 兜底。"""
    admin, password = server_admin
    login(admin.username, password)
    page = server_client.get("/admin/grants").text
    assert 'value="superadmin"' not in page
    for code in ("project_admin", "operator", "viewer"):
        assert f'value="{code}"' in page


def test_grant_then_see_it_on_page(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={
            "csrf_token": _token(server_client),
            "user_id": user.id,
            "project_id": "p-0001",
            "role_code": "operator",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, user.id, "p-0001") == "operator"
    conn.close()
    page = server_client.get("/admin/grants").text
    assert "p-0001" in page
    # 「用户」列必须是用户名，不是裸 UUID（id 退到 title 里）；选择框的 option 是 value=id，
    # 所以这里连同标签一起断言，避免被"下拉里本来就有 alice"蒙混过去
    assert f'title="{user.id}">alice<' in page


def test_regrant_changes_role(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    for role in ("viewer", "project_admin"):
        response = server_client.post(
            "/admin/grants",
            data={
                "csrf_token": _token(server_client),
                "user_id": user.id,
                "project_id": "p-0001",
                "role_code": role,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, user.id, "p-0001") == "project_admin"
    assert len(grants.list_for_user(conn, user.id)) == 1
    conn.close()


def test_grant_rejects_superadmin_role_and_bad_project(
    server_client, server_admin, server_user, login
):
    """校验失败 → 200 原地重渲染（400 只留给 CSRF），且一行授权都没写进去。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    for payload, message in (
        ({"user_id": user.id, "project_id": "p-0001", "role_code": "superadmin"}, "项目角色只能是"),
        ({"user_id": user.id, "project_id": "", "role_code": "viewer"}, "项目标识不能为空"),
    ):
        response = server_client.post(
            "/admin/grants",
            data={"csrf_token": _token(server_client), **payload},
        )
        assert response.status_code == 200
        assert message in response.text
    assert _all_grants() == []


def test_grant_rejects_unknown_user(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={
            "csrf_token": _token(server_client),
            "user_id": "no-such-user",
            "project_id": "p-0001",
            "role_code": "viewer",
        },
    )
    assert response.status_code == 200
    # 不能只断言 "用户"——页面标签里本来就有这两个字，那种断言恒真
    assert "用户不存在" in response.text
    assert _all_grants() == []


def test_grant_survives_user_deleted_between_check_and_write(
    server_client, server_admin, server_user, login, monkeypatch
):
    """查到的用户在**写入那一刻**已被删掉（外键冲突）→ 200 + 中文原因，不是 500。

    两个超管并发（一个删号、一个授权）就会撞上；这里用 monkeypatch 把"查"固定在删号之前，
    做成**确定性**用例，不依赖真并发。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)

    real_get = users_dao.get

    def stale_get(conn, user_id):
        if user_id == user.id:
            return user  # 假装"查到了"，但这个用户已经从库里删掉了
        return real_get(conn, user_id)

    conn = db.connect(paths.db_file())
    users_dao.delete(conn, user.id)
    conn.close()
    monkeypatch.setattr(users_dao, "get", stale_get)

    response = _post_grant(server_client, user.id)
    assert response.status_code == 200
    assert "用户不存在" in response.text
    assert _all_grants() == []


def test_revoke_removes_grant(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-0001", role_code="viewer")
    conn.close()

    login(admin.username, password)
    response = server_client.post(
        f"/admin/grants/{user.id}/revoke",
        data={"csrf_token": _token(server_client), "project_id": "p-0001"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert _all_grants() == []


def test_grant_and_revoke_are_audited(server_client, server_admin, server_user, login):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert (
        server_client.post(
            "/admin/grants",
            data={
                "csrf_token": _token(server_client),
                "user_id": user.id,
                "project_id": "p-0001",
                "role_code": "viewer",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/admin/grants/{user.id}/revoke",
            data={"csrf_token": _token(server_client), "project_id": "p-0001"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    conn = db.connect(paths.db_file())
    actions = [entry.action for entry in audit_dao.list_recent(conn)]
    conn.close()
    assert "grant_project" in actions and "revoke_project" in actions


def test_grants_require_csrf(server_client, server_admin, server_user, login):
    """授权是风险最高的操作，CSRF 必须挡住（400，且不落库）。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={"csrf_token": "bad", "user_id": user.id, "project_id": "p-0001", "role_code": "viewer"},
    )
    assert response.status_code == 400
    assert _all_grants() == []


# ---------- 审计查询 ----------


def test_audit_page_lists_entries_newest_first(server_client, server_admin, login):
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    audit_dao.record(conn, action="first_action")
    audit_dao.record(conn, action="second_action")
    conn.close()
    page = server_client.get("/admin/audit").text
    assert page.index("second_action") < page.index("first_action")


def test_audit_page_paginates(server_client, server_admin, login):
    admin, password = server_admin
    conn = db.connect(paths.db_file())
    for index in range(60):
        audit_dao.record(conn, action=f"action_{index:02d}")
    conn.close()
    login(admin.username, password)
    first = server_client.get("/admin/audit").text
    second = server_client.get("/admin/audit?offset=50").text
    assert "action_59" in first  # 第一页是最新的 50 条
    assert "action_00" not in first  # 更早的在第二页
    assert "下一页" in first
    assert "上一页" not in first  # 第一页没有上一页
    assert "action_00" in second  # 第二页是更早的
    assert "上一页" in second
    assert "下一页" not in second  # 最后一页没有下一页


def test_audit_page_offset_is_bounded(server_client, server_admin, login):
    """``offset`` 必须夹在 ``[0, total]``。

    超大值会在绑 SQLite 参数时 ``OverflowError``（生产即 500，不是 400/200）；负数等价于
    首页。越界页看到的是"没有记录"，而不是整页崩掉。
    """
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    audit_dao.record(conn, action="offset_marker")
    total = audit_dao.count(conn)
    conn.close()

    for query in (f"offset={total + 5}", "offset=99999999999999999999"):
        response = server_client.get(f"/admin/audit?{query}")
        assert response.status_code == 200, query
        assert "没有记录" in response.text

    # 负数等价于首页：最新的那条（offset_marker）应该看得见
    response = server_client.get("/admin/audit?offset=-5")
    assert response.status_code == 200
    assert "offset_marker" in response.text


def test_audit_page_survives_broken_detail_json(server_client, server_admin, login):
    """一行手改坏/半写的 ``detail_json`` 不能让整页 500。

    与 ``User.from_row`` 兜住坏 ``password_json`` 是**同一个决定**：读取路径 fail-soft，
    别让库里的脏数据决定接口返回 500。这里直接用 SQL 插一行坏数据。
    """
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    conn.execute(
        "INSERT INTO audit_log(at, user_id, action, object_type, object_id, project_id, "
        "detail_json, ip) VALUES (?,?,?,?,?,?,?,?)",
        ("2026-09-14T10:00:00+08:00", "", "broken_detail_marker", "", "", "", "{bad", ""),
    )
    conn.close()
    response = server_client.get("/admin/audit")
    assert response.status_code == 200
    assert "broken_detail_marker" in response.text  # 坏数据那一行照常显示


def test_audit_page_shows_usernames_not_bare_ids(server_client, server_admin, server_user, login):
    """审计行的裸 UUID 必须解析成用户名，id 退到 title 里（排障用）。

    ``reset_password`` 的 detail 里**没有**名字，所以「用户 · alice」只可能来自 users 表解析。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        f"/admin/users/{user.id}/reset-password",
        data={
            "csrf_token": extract_csrf(server_client.get("/admin/users").text),
            "password": "ResetSecret123",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    page = server_client.get("/admin/audit").text
    assert f'title="{user.id}">用户 · alice<' in page  # 对象列
    assert f'title="{admin.id}">root<' in page  # 操作者列


def test_audit_page_falls_back_when_user_is_gone(server_client, server_admin, login):
    """用户被删后审计里的 id 解析不到（没有外键），逐级回退：
    本行 detail 里留下的用户名 → 「已删除用户」。"""
    admin, password = server_admin
    login(admin.username, password)
    bob = _create_user(server_client, "bob")
    # 先重置（detail 为空）再删除（detail 记了用户名）：删号后这两行的 id 都解析不到了
    assert (
        server_client.post(
            f"/admin/users/{bob.id}/reset-password",
            data={
                "csrf_token": extract_csrf(server_client.get("/admin/users").text),
                "password": "ResetSecret123",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/admin/users/{bob.id}/delete",
            data={"csrf_token": extract_csrf(server_client.get("/admin/users").text)},
            follow_redirects=False,
        ).status_code
        == 303
    )
    page = server_client.get("/admin/audit").text
    assert "用户 · bob" in page  # delete_user 的 detail 里留了用户名
    assert "用户 · 已删除用户" in page  # reset_password 没有名字可回退


def test_audit_page_membership_falls_back_to_detail_username(server_client, server_admin, login):
    """``membership`` 审计的 object_id 也是**用户** id（项目在 ``project_id`` 列）：
    用户被删后同样按 detail 回退到用户名——既不显示裸 id，也不该是「已删除用户」。"""
    admin, password = server_admin
    login(admin.username, password)
    bob = _create_user(server_client, "bob")
    assert _post_grant(server_client, bob.id).status_code == 303
    conn = db.connect(paths.db_file())
    users_dao.delete(conn, bob.id)  # membership 行随之 CASCADE，但审计行还在
    conn.close()
    page = server_client.get("/admin/audit").text
    assert "授权 · bob" in page


def test_audit_page_shows_chinese_action_labels(server_client, server_admin, server_user, login):
    """「操作」列显示中文（AGENTS §2：面向用户的文案一律中文），英文动作码不出现在页面上。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert _post_grant(server_client, user.id).status_code == 303
    page = server_client.get("/admin/audit").text
    assert "授予项目角色" in page
    assert "grant_project" not in page


def test_audit_page_shows_source_ip(server_client, server_admin, server_user, login):
    """「来源 IP」列必须有真实数据：授权/收回的审计漏了 ``ip=`` 时它是空串。

    TestClient 的对端名就是 ``testclient``。只断言"页面里有 testclient"不够（登录审计本身
    也带 IP），所以先定位到「授予项目角色」所在的那一行再断言。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert _post_grant(server_client, user.id).status_code == 303
    page = server_client.get("/admin/audit").text
    row = page.split("授予项目角色", 1)[1].split("</tr>", 1)[0]
    assert "testclient" in row
