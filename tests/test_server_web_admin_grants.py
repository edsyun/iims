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

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

#: 本模块默认项目的 slug。**显式指定**而不是让 ``core`` 分配 ``p-000N``：
#: 断言里到处写这个字面量，自动生成的 slug 会随夹具里先建了几个项目而漂移。
DEFAULT_SLUG = "p-0001"


@pytest.fixture
def world(server_app, server_admin):
    """授权页的基本世界：一个真实项目 + 一个造项目的工厂。

    授权页的项目下拉来自 ``project`` 表，所以用例必须先有项目行——只 POST 一个
    字符串 slug 的时代（S1）结束了。

    刻意**不**预建普通用户（``alice`` / ``bob`` 由需要它们的用例自己建）：
    用户下拉里"有哪些用户"是本模块好几条用例的断言对象，多一个就多一处噪声。
    """

    def make_project(name: str, *, slug: str | None = None, enabled: bool = True):
        conn = db.connect(paths.db_file())
        try:
            project = projects_dao.create(all_scope(), conn, name=name, slug=slug)
            if not enabled:
                project = projects_dao.update_metadata(
                    all_scope(), conn, project.slug, enabled=False
                )
            return project
        finally:
            conn.close()

    return {"project": make_project("演示项目", slug=DEFAULT_SLUG), "make_project": make_project}


def _make_user(username: str, *, is_superadmin: bool = False):
    """直接走 DAO 建用户（本模块只关心下拉里有什么，不走建号页面）。"""
    conn = db.connect(paths.db_file())
    try:
        return users_dao.create(
            conn,
            username=username,
            password_record=core_auth.make_password_record("Secret123456"),
            is_superadmin=is_superadmin,
        )
    finally:
        conn.close()


def _token(client) -> str:
    """授权页隐藏域里的 csrf_token（= 真实浏览器提交的值）。"""
    return extract_csrf(client.get("/admin/grants").text)


def _all_grants() -> list:
    conn = db.connect(paths.db_file())
    rows = grants.list_all(conn)
    conn.close()
    return rows


def _post_grant(client, user_id: str, *, project_id: str = DEFAULT_SLUG, role_code: str = "viewer"):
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


def test_grant_form_offers_only_project_roles(server_client, server_admin, login, world):
    """下拉里只有三个**项目**角色：超管是用户级标志，库层还有 CHECK 兜底。"""
    admin, password = server_admin
    login(admin.username, password)
    page = server_client.get("/admin/grants").text
    assert 'value="superadmin"' not in page
    for code in ("project_admin", "operator", "viewer"):
        assert f'value="{code}"' in page


# ---------- Task 14：项目标识改成下拉 + 用户下拉过滤超管 ----------


def _select_options(page: str, name: str) -> list[tuple[str, str]]:
    """页面里某个 ``<select name="…">`` 的 ``[(value, 显示文本), …]``。

    用标准库 ``html.parser`` 而不是正则：``admin_grants.html`` 的表格里也有 ``<option>``
    之外的同形文本，且转义过的属性值会让 ``[^>]*`` 之类的正则跨标签匹配（Task 11 的
    转义护栏已经吃过这个亏）。只收**目标 select 内部**的 option。
    """
    from html.parser import HTMLParser

    class _Collector(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.in_target = False
            self.options: list[tuple[str, str]] = []
            self._current: str | None = None
            self._text: list[str] = []

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == "select":
                self.in_target = attrs.get("name") == name
            elif tag == "option" and self.in_target:
                self._current = attrs.get("value", "")
                self._text = []

        def handle_data(self, data):
            if self._current is not None:
                self._text.append(data)

        def handle_endtag(self, tag):
            if tag == "select" and self.in_target:
                self.in_target = False
            elif tag == "option" and self._current is not None:
                self.options.append((self._current, "".join(self._text).strip()))
                self._current = None

    parser = _Collector()
    parser.feed(page)
    parser.close()
    return parser.options


def test_project_select_lists_all_projects_for_superadmin(server_client, server_admin, login, world):
    """项目下拉必须来自 ``project`` 表：显示「项目名（slug）」、``value`` 是 **slug**。

    三个要点一次钉住：

    1. ``value`` 是 **slug**（``membership.project_id`` 的口径），**不是** ``Project.project_id``
       （uuid4 hex）——两者都在 ``Project`` 上，写错会"页面看着对、授权落到另一个项目"；
    2. **停用项目仍在**：停用是"不再巡检"，不是"不能再授权"，过滤掉会让运维没法给停用项目
       补人；
    3. 显示文本同时含项目名与 slug（只显示 uuid / 只显示名字都不是本计划的口径）。
    """
    admin, password = server_admin
    project = world["project"]
    disabled = world["make_project"]("停用项目", enabled=False)
    login(admin.username, password)

    page = server_client.get("/admin/grants").text
    options = _select_options(page, "project_id")
    values = [value for value, _ in options]
    assert project.slug in values, f"项目下拉里没有 {project.slug}：{options}"
    assert disabled.slug in values, f"停用项目被过滤掉了：{options}"
    assert project.project_id not in values, (
        f"下拉的 value 用了 project_id（uuid）而不是 slug：{options}"
    )

    labels = dict(options)
    assert labels[project.slug] == f"{project.name}（{project.slug}）", labels
    assert labels[disabled.slug] == f"停用项目（{disabled.slug}）", labels


def test_grant_still_works_with_a_project_from_the_table(
    server_client, server_admin, server_user, login, world
):
    """**端到端**口径：把下拉里的 slug POST 上去，被授权人必须**真的看得见**那个项目。

    只断言 303 / 表里有行不够——那两种断言在"下拉 value 换成 uuid"时照样绿（会写进一行
    ``project_id=<uuid>`` 的授权），而对那个用户毫无作用。所以这里三段都钉：

    1. 提交的值**来自页面上真实存在的 option**（下拉没做/口径换了 → 立刻红）；
    2. ``membership.project_id`` 存的就是它；
    3. 被授权人自己的会话里，``/projects`` 列表真的出现这个项目（**端到端**）。
    """
    admin, password = server_admin
    user, user_password = server_user
    project = world["project"]
    login(admin.username, password)
    option_values = [value for value, _ in _select_options(server_client.get("/admin/grants").text, "project_id")]
    assert project.slug in option_values, f"下拉里没有这个项目：{option_values}"
    assert project.project_id not in option_values, (
        f"下拉的 value 用了 project_id（uuid）而不是 slug：{option_values}"
    )
    assert _post_grant(server_client, user.id, project_id=project.slug, role_code="viewer").status_code == 303

    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, user.id, project.slug) == "viewer"
    conn.close()

    # 退出超管、以被授权人身份登录：项目必须出现在他的项目列表里
    logout_token = extract_csrf(server_client.get("/me").text)
    assert (
        server_client.post(
            "/logout", data={"csrf_token": logout_token}, follow_redirects=False
        ).status_code
        == 303
    )
    login(user.username, user_password)
    listing = server_client.get("/projects")
    assert listing.status_code == 200
    assert project.slug in listing.text, "授权后该用户仍看不到这个项目——slug 口径对不上？"


def test_superusers_are_not_offered_in_the_user_select(server_client, server_admin, login, world):
    """用户下拉里没有超管（超管可见全部项目，给项目角色是冗余且误导）。

    但这只是"不给无效选项"：**路由仍接受任何合法 user_id**（服务端语义不变）——
    下面紧接着断言"给超管授权仍会成功"，把这条分工钉在用例里，而不是只写在偏差记录。
    """
    admin, password = server_admin
    extra_super = _make_user("root2", is_superadmin=True)
    normal = _make_user("bob")
    login(admin.username, password)

    options = _select_options(server_client.get("/admin/grants").text, "user_id")
    values = [value for value, _ in options]
    assert normal.id in values, f"普通用户没出现在下拉里：{options}"
    assert admin.id not in values, f"超管 {admin.username} 出现在用户下拉里：{options}"
    assert extra_super.id not in values, f"超管 {extra_super.username} 出现在用户下拉里：{options}"

    # 路由本身不按 is_superadmin 过滤：POST **另一个**超管 id 仍然成功（只是页面不给这个选项）。
    # M2 起禁止"给自己授权"（PRD v4 §5.1），所以这里刻意不用登录者自己的 id——
    # 自授拒绝由 `test_server_global_roles.py` 单独钉住。
    assert _post_grant(server_client, extra_super.id).status_code == 303
    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, extra_super.id, DEFAULT_SLUG) == "viewer"
    conn.close()


def test_membership_with_unknown_project_still_renders_and_can_be_revoked(
    server_client, server_admin, server_user, login, world
):
    """兜底路径：membership 指向一个**项目表里没有**的 slug（历史/手工数据）。

    表格照原样显示那一行（收不回、改不了才是最糟的），下拉里补一个同名 option，
    收回按钮照常工作。直接走 DAO 造这行——路由已经不允许写未知项目了（见下一条）。
    """
    admin, password = server_admin
    user, _ = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-ghost", role_code="viewer")
    conn.close()

    login(admin.username, password)
    page = server_client.get("/admin/grants").text
    assert "p-ghost" in page, "未知项目的授权行没有渲染出来"
    values = [value for value, _ in _select_options(page, "project_id")]
    assert "p-ghost" in values, f"下拉里没有给未知项目补兜底 option：{values}"
    assert DEFAULT_SLUG in values, f"兜底 option 挤掉了真实项目：{values}"

    response = server_client.post(
        f"/admin/grants/{user.id}/revoke",
        data={"csrf_token": _token(server_client), "project_id": "p-ghost"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert _all_grants() == []


def test_unknown_project_fallback_option_is_not_duplicated(
    server_client, server_admin, server_user, login, world
):
    """两个用户的 membership 指向**同一个未知 slug** → 下拉里只补一个 option（评审 Minor-1）。

    实测过的症状：直接 ``extend`` 会渲染成 ``['p-0001','p-ghost','p-ghost']``，运维会以为
    有两个不同的项目。这里同时钉住**顺序**（真实项目在前、兜底项按首次出现）：
    用 list 记账而不是无序 set，正是为了"出现的顺序稳定"。
    """
    admin, password = server_admin
    user, _ = server_user
    second = _make_user("carol")
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-ghost", role_code="viewer")
    grants.grant(conn, user_id=second.id, project_id="p-ghost", role_code="operator")
    conn.close()

    login(admin.username, password)
    values = [
        value
        for value, _ in _select_options(
            server_client.get("/admin/grants").text, "project_id"
        )
    ]
    assert values.count("p-ghost") == 1, f"兜底 option 重复了：{values}"
    assert values == [DEFAULT_SLUG, "p-ghost"], f"兜底 option 的顺序/集合不对：{values}"


def test_grant_rejects_unknown_project_id(server_client, server_admin, server_user, login, world):
    """POST 一个项目表里没有的 slug → **200 中文错误**，且不写授权。

    下拉的约束只是体验（``required`` / option 集合），真实浏览器之外的客户端可以随便 POST，
    所以校验必须在服务端。刻意不用 404：S2 的 404 口径是"越权/不存在按字节一致"，
    而这里是**超管页面上的表单校验失败**，与"用户不存在"同一档 → 200 原地重渲染。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = _post_grant(server_client, user.id, project_id="p-nope")
    assert response.status_code == 200, response.status_code
    assert "项目不存在" in response.text
    assert _all_grants() == []


def test_grant_then_see_it_on_page(server_client, server_admin, server_user, login, world):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={
            "csrf_token": _token(server_client),
            "user_id": user.id,
            "project_id": DEFAULT_SLUG,
            "role_code": "operator",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, user.id, DEFAULT_SLUG) == "operator"
    conn.close()
    page = server_client.get("/admin/grants").text
    assert DEFAULT_SLUG in page
    # 「用户」列必须是用户名，不是裸 UUID（id 退到 title 里）；选择框的 option 是 value=id，
    # 所以这里连同标签一起断言，避免被"下拉里本来就有 alice"蒙混过去
    assert f'title="{user.id}">alice<' in page


def test_regrant_changes_role(server_client, server_admin, server_user, login, world):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    for role in ("viewer", "project_admin"):
        response = server_client.post(
            "/admin/grants",
            data={
                "csrf_token": _token(server_client),
                "user_id": user.id,
                "project_id": DEFAULT_SLUG,
                "role_code": role,
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
    conn = db.connect(paths.db_file())
    assert grants.role_of(conn, user.id, DEFAULT_SLUG) == "project_admin"
    assert len(grants.list_for_user(conn, user.id)) == 1
    conn.close()


def test_grant_rejects_superadmin_role_and_bad_project(
    server_client, server_admin, server_user, login, world
):
    """校验失败 → 200 原地重渲染（400 只留给 CSRF），且一行授权都没写进去。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    for payload, message in (
        (
            {"user_id": user.id, "project_id": DEFAULT_SLUG, "role_code": "superadmin"},
            "项目角色只能是",
        ),
        ({"user_id": user.id, "project_id": "", "role_code": "viewer"}, "项目标识不能为空"),
    ):
        response = server_client.post(
            "/admin/grants",
            data={"csrf_token": _token(server_client), **payload},
        )
        assert response.status_code == 200
        assert message in response.text
    assert _all_grants() == []


def test_grant_rejects_unknown_user(server_client, server_admin, login, world):
    admin, password = server_admin
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={
            "csrf_token": _token(server_client),
            "user_id": "no-such-user",
            "project_id": DEFAULT_SLUG,
            "role_code": "viewer",
        },
    )
    assert response.status_code == 200
    # 不能只断言 "用户"——页面标签里本来就有这两个字，那种断言恒真
    assert "用户不存在" in response.text
    assert _all_grants() == []


def test_grant_survives_user_deleted_between_check_and_write(
    server_client, server_admin, server_user, login, monkeypatch, world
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


def test_revoke_removes_grant(server_client, server_admin, server_user, login, world):
    admin, password = server_admin
    user, _ = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id=DEFAULT_SLUG, role_code="viewer")
    conn.close()

    login(admin.username, password)
    response = server_client.post(
        f"/admin/grants/{user.id}/revoke",
        data={"csrf_token": _token(server_client), "project_id": DEFAULT_SLUG},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert _all_grants() == []


def test_grant_and_revoke_are_audited(server_client, server_admin, server_user, login, world):
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert (
        server_client.post(
            "/admin/grants",
            data={
                "csrf_token": _token(server_client),
                "user_id": user.id,
                "project_id": DEFAULT_SLUG,
                "role_code": "viewer",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/admin/grants/{user.id}/revoke",
            data={"csrf_token": _token(server_client), "project_id": DEFAULT_SLUG},
            follow_redirects=False,
        ).status_code
        == 303
    )
    conn = db.connect(paths.db_file())
    actions = [entry.action for entry in audit_dao.list_recent(conn)]
    conn.close()
    assert "grant_project" in actions and "revoke_project" in actions


def test_grants_require_csrf(server_client, server_admin, server_user, login, world):
    """授权是风险最高的操作，CSRF 必须挡住（400，且不落库）。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    response = server_client.post(
        "/admin/grants",
        data={
            "csrf_token": "bad",
            "user_id": user.id,
            "project_id": DEFAULT_SLUG,
            "role_code": "viewer",
        },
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
    # 这行是历史日期，默认近 7 天看不到 ⇒ 显式切「全部」
    response = server_client.get("/admin/audit?range=all")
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


def test_audit_page_membership_falls_back_to_detail_username(
    server_client, server_admin, login, world
):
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


def test_audit_page_shows_chinese_action_labels(server_client, server_admin, server_user, login, world):
    """「操作」列显示中文（AGENTS §2：面向用户的文案一律中文），英文动作码不出现在页面上。"""
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert _post_grant(server_client, user.id).status_code == 303
    page = server_client.get("/admin/audit").text
    # 筛选下拉的 option value 必然是英文动作码；只扫表格正文（面向用户那一列）
    body = page.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert "授予项目角色" in body
    assert "grant_project" not in body


def test_audit_page_shows_source_ip(server_client, server_admin, server_user, login, world):
    """「来源 IP」列必须有真实数据：授权/收回的审计漏了 ``ip=`` 时它是空串。

    TestClient 的对端名就是 ``testclient``。只断言"页面里有 testclient"不够（登录审计本身
    也带 IP），所以先定位到「授予项目角色」所在的那一行再断言。
    """
    admin, password = server_admin
    user, _ = server_user
    login(admin.username, password)
    assert _post_grant(server_client, user.id).status_code == 303
    page = server_client.get("/admin/audit").text
    body = page.split("<tbody>", 1)[1]
    row = body.split("授予项目角色", 1)[1].split("</tr>", 1)[0]
    assert "testclient" in row


# ---------- 审计查询条件 / 默认近 7 天 / 分页（2026-12-07） ---------------------------


def test_audit_query_filters_share_count_and_rows(server_conn):
    """DAO 的筛选同时作用于总数与行；不传筛选时口径不变。"""
    from datetime import datetime, timedelta

    now = datetime.now().astimezone()
    for action, at, project, ip in (
        ("near_marker", now, "p-a", "10.0.0.1"),
        ("old_marker", now - timedelta(days=10), "p-a", "10.0.0.1"),
        ("other_marker", now, "p-b", "10.0.0.2"),
    ):
        audit_dao.record(
            server_conn, action=action, project_id=project, ip=ip, now=at
        )
    start = f"{(now.date() - timedelta(days=7)).isoformat()}T00:00:00"
    rows, total = audit_dao.query(server_conn, range_start=start, project="p-a")
    assert total == 1 and rows[0].action == "near_marker"
    rows, total = audit_dao.query(server_conn, action="other_marker", ip="10.0.0.2")
    assert total == 1 and rows[0].action == "other_marker"
    assert audit_dao.count(server_conn) == 3, "无筛选仍是全表计数"


def test_audit_page_defaults_to_last_seven_days(
    server_client, server_admin, login
):
    """默认只显示近 7 天；切「全部」才看到更早记录。"""
    from datetime import datetime, timedelta

    admin, password = server_admin
    login(admin.username, password)
    now = datetime.now().astimezone()
    conn = db.connect(paths.db_file())
    try:
        audit_dao.record(conn, action="recent_marker", now=now)
        audit_dao.record(
            conn, action="ancient_marker", now=now - timedelta(days=10)
        )
    finally:
        conn.close()

    default_page = server_client.get("/admin/audit").text
    assert "recent_marker" in default_page
    assert "ancient_marker" not in default_page
    assert 'value="7d" selected' in default_page
    all_page = server_client.get("/admin/audit?range=all").text
    assert "ancient_marker" in all_page


def test_audit_page_filters_by_action_project_and_ip(
    server_client, server_admin, login
):
    """查询条件挂在 GET 表单上，筛选后页面只见命中项。"""
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    try:
        audit_dao.record(conn, action="grant_project", project_id=DEFAULT_SLUG, ip="10.9.9.9")
        audit_dao.record(conn, action="revoke_project", project_id="p-别的项目", ip="10.1.1.1")
    finally:
        conn.close()

    resp = server_client.get(
        f"/admin/audit?action=grant_project&project={DEFAULT_SLUG}&ip=10.9.9.9"
    ).text
    body = resp.split("<tbody>", 1)[1].split("</tbody>", 1)[0]
    assert "授予项目角色" in body and "收回项目角色" not in body
    assert 'value="grant_project" selected' in resp
    assert 'value="10.9.9.9"' in resp


def test_audit_page_page_size_and_page_number(server_client, server_admin, login):
    """``page_size=20`` + ``page=2`` 显示第 21~40 条并给总页数。"""
    admin, password = server_admin
    login(admin.username, password)
    conn = db.connect(paths.db_file())
    try:
        for index in range(45):
            audit_dao.record(conn, action=f"paged_{index:02d}")
    finally:
        conn.close()

    first = server_client.get("/admin/audit?page_size=20").text
    assert "第 1 / 3 页" in first and "paged_44" in first
    assert "paged_24" not in first

    second = server_client.get("/admin/audit?page_size=20&page=2").text
    assert "第 2 / 3 页" in second and "paged_24" in second
    assert "paged_44" not in second

