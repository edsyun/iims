# tests/test_server_web_projects.py
"""项目页面：``/projects``（列表 + 新建）与 ``/projects/{project_id}``（详情 + 改名 + 启停 + webhook + 删除）。

本模块是 S2 第一批**真实业务页面**，也是 ``deps.require_project`` 第一次被真正使用。
三条口径与 ``test_server_project_capability.py`` / ``test_server_web_admin_users.py`` 一致：

- 无能力 / 越权 → 统一 **404**（HTML 页，不暴露"存在但无权"）；越权与不存在的 slug **字节一致**
  （无存在性 oracle）；
- 表单内容不合法 → **200** 原地重渲染 + 中文 error（CSRF 才 400）；
- 成功 → **303**。

**权限（Task 10 表）**：看列表=登录即可（按 scope 过滤）；看详情=``VIEW_REPORTS``；
改名/改 customer/note、启停、webhook=``EDIT_PROJECT``；**新建/删除=全局 ``MANAGE_PROJECTS``**
（只有超管有）——这是 Task 5 评审的前向验收，非超管 POST 必须 404 且**零副作用**。

**密文**：webhook 只显示「已设置 / 未设置 / 密钥不可读」，明文（以及恰好等于状态文案的
"真口令"）永不回显。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims.core import auth as core_auth  # noqa: E402
from iims.core import config as core_config  # noqa: E402
from iims.core import projects as core_projects  # noqa: E402
from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
#: 一个长得像真 webhook 的串：页面/审计/日志里都不许出现它
WEBHOOK_URL = "https://open.feishu.cn/open-apis/bot/v2/hook/plain-secret-token-42"


# ---------- 夹具与助手 ----------


@pytest.fixture
def world(server_app, server_admin):
    """两用户两项目（超管 ``root`` 由 conftest 的 ``server_admin`` 另建）：

    - ``alice`` 是 ``alpha`` 的**项目管理员**（有 EDIT_PROJECT，但没有全局 MANAGE_PROJECTS）；
    - ``bob`` 是 ``beta`` 的只读访客（只能看）。

    ``alice`` 刻意**不**在 ``beta`` 里：越权用例才能同时覆盖"没授权"与"有授权但角色不够"
    两种失败（后者见 ``test_viewer_cannot_edit`` 用 bob）。
    """
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="alice", password_record=record)
    bob = users_dao.create(conn, username="bob", password_record=record)
    alpha = projects_dao.create(all_scope(), conn, name="甲项目")
    beta = projects_dao.create(all_scope(), conn, name="乙项目")
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="project_admin")
    grants.grant(conn, user_id=bob.id, project_id=beta.slug, role_code="viewer")
    conn.close()
    return {"alice": alice, "bob": bob, "alpha": alpha.slug, "beta": beta.slug}


def _login_as(client, username: str, password: str) -> None:
    """在同一个 client 上换身份（重新登录会覆盖会话 cookie）。"""
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str = "/me") -> str:
    """当前会话的有效 CSRF（从页面隐藏域取，与真实浏览器提交的值同源）。"""
    return extract_csrf(client.get(path).text)


def _project_snapshot() -> tuple:
    """`project` 表 / ``projects.json`` / 磁盘项目目录三处的全量快照。

    "非超管 POST 零副作用"要的是**三处都不动**：DAO 的 ``create`` 会先写 json 再插表
    （半失败自愈方向），只查表会漏掉"json 被写脏"。
    """
    conn = db.connect(paths.db_file())
    rows = [
        tuple(row)
        for row in conn.execute(
            "SELECT slug, name, project_id, enabled FROM project ORDER BY slug"
        ).fetchall()
    ]
    conn.close()
    json_text = (core_config.DATA_DIR / core_projects.PROJECTS_FILENAME).read_text(
        encoding="utf-8"
    )
    dirs = sorted(p.name for p in core_projects.projects_root().iterdir() if p.is_dir())
    return (rows, json_text, dirs)


def _audit_actions() -> list[str]:
    conn = db.connect(paths.db_file())
    rows = conn.execute("SELECT action FROM audit_log ORDER BY id").fetchall()
    conn.close()
    return [row["action"] for row in rows]


def _slug_of(name: str) -> str:
    conn = db.connect(paths.db_file())
    row = conn.execute("SELECT slug FROM project WHERE name = ?", (name,)).fetchone()
    conn.close()
    assert row is not None, f"库里没有名为 {name!r} 的项目"
    return row["slug"]


def _detail(client, slug: str, **kwargs):
    return client.get(f"/projects/{slug}", **kwargs)


# ---------- 1. 列表按 scope 过滤 ----------


def test_projects_list_only_contains_my_projects(server_client, world):
    """两用户两项目：各自只看到自己被授权的项目（S1 出口标准在 S2 新页面上的延续）。

    反向断言（bob 看不到甲）同样重要：只测一半时，"列表恒为空"也会绿。
    """
    _login_as(server_client, "alice", PASSWORD)
    alice_page = server_client.get("/projects")
    assert alice_page.status_code == 200
    assert "甲项目" in alice_page.text
    assert "乙项目" not in alice_page.text
    # 我的角色列：项目管理员（不是"超级管理员"）
    assert "项目管理员" in alice_page.text
    # 新建表单只对超管渲染（服务端仍然校验，见第 5 条）
    assert "新建项目" not in alice_page.text

    _login_as(server_client, "bob", PASSWORD)
    bob_page = server_client.get("/projects")
    assert bob_page.status_code == 200
    assert "乙项目" in bob_page.text
    assert "甲项目" not in bob_page.text
    assert "只读访客" in bob_page.text


def test_superadmin_list_shows_all_projects_and_create_form(server_client, world, server_admin, login):
    """超管：全部项目 + 「超级管理员」角色 + 新建表单；非超管没有新建表单（上一条已断言）。"""
    admin, password = server_admin
    login(admin.username, password)
    page = server_client.get("/projects")
    assert page.status_code == 200
    assert "甲项目" in page.text and "乙项目" in page.text
    assert "超级管理员" in page.text
    assert "新建项目" in page.text


# ---------- 2. 项目管理员：自己的项目能进、能改（反向：不能误 404） ----------


def test_project_admin_can_see_and_edit_own_project(server_client, world):
    """**反向断言：不能被误 404**——``require_project`` 若拿不到路径里的 ``project_id``
    （或退化成全局 ``require``），项目管理员会被自己的项目挡在门外。
    """
    _login_as(server_client, "alice", PASSWORD)
    detail = _detail(server_client, world["alpha"])
    assert detail.status_code == 200
    assert "甲项目" in detail.text
    # 详情页有编辑表单（体验层；权限仍由路由重校验）
    assert 'action="/projects/%s"' % world["alpha"] in detail.text

    response = server_client.post(
        f"/projects/{world['alpha']}",
        data={
            "csrf_token": _csrf(server_client),
            "name": "甲项目（改名）",
            "customer": "客户甲",
            "note": "备注甲",
            "enabled": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{world['alpha']}"
    assert "甲项目（改名）" in _detail(server_client, world["alpha"]).text
    assert "客户甲" in _detail(server_client, world["alpha"]).text


# ---------- 3. 只读访客：GET 200 / POST 404 ----------


def test_viewer_cannot_edit(server_client, world):
    """``viewer`` 有 VIEW_REPORTS（GET 200）但没有 EDIT_PROJECT（POST 404，含 webhook）。"""
    _login_as(server_client, "bob", PASSWORD)
    assert _detail(server_client, world["beta"]).status_code == 200

    token = _csrf(server_client)
    for url in (
        f"/projects/{world['beta']}",
        f"/projects/{world['beta']}/webhook",
    ):
        response = server_client.post(
            url, data={"csrf_token": token, "name": "x", "webhook": "x"}, follow_redirects=False
        )
        assert response.status_code == 404, f"{url} 没被能力拦下"

    # 零副作用：名字没变
    conn = db.connect(paths.db_file())
    row = conn.execute("SELECT name FROM project WHERE slug = ?", (world["beta"],)).fetchone()
    conn.close()
    assert row["name"] == "乙项目"


# ---------- 4. 非成员：404，且与不存在字节一致 ----------


def test_non_member_gets_404(server_client, world):
    """无授权者看别人的项目 → 404；与"根本不存在的 slug"**响应字节相同**（无存在性 oracle）。"""
    _login_as(server_client, "alice", PASSWORD)
    unauthorized = _detail(server_client, world["beta"])
    missing = _detail(server_client, "no-such-slug-at-all")
    assert unauthorized.status_code == missing.status_code == 404
    assert unauthorized.text == missing.text
    assert unauthorized.headers["content-type"].startswith("text/html")
    # 不泄露项目名
    assert "乙项目" not in unauthorized.text


# ---------- 5. 新建 / 删除：全局能力 MANAGE_PROJECTS ----------


def test_only_superadmin_can_create_and_delete_project(server_client, world, server_admin, login):
    """**Task 5 评审的前向验收**：``create`` 完全忽略 scope、``delete`` 只做项目级可见性，
    所以"新建/删除"的安全性**全**在全局能力 ``MANAGE_PROJECTS`` 上。

    非超管（这里用**对自己的项目有 EDIT_PROJECT 的项目管理员**，比"无授权用户"更强）
    POST → 404 且库/json/目录三处快照不变；超管 → 303 且真的生效。
    """
    _login_as(server_client, "alice", PASSWORD)
    before = _project_snapshot()
    token = _csrf(server_client)

    created = server_client.post(
        "/projects",
        data={"csrf_token": token, "name": "偷偷建的项目", "customer": "", "note": ""},
        follow_redirects=False,
    )
    assert created.status_code == 404
    assert _project_snapshot() == before

    deleted = server_client.post(
        f"/projects/{world['alpha']}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert deleted.status_code == 404
    assert _project_snapshot() == before
    assert "甲项目" in server_client.get("/projects").text  # 项目还在

    admin, password = server_admin
    login(admin.username, password)
    token = _csrf(server_client)
    created = server_client.post(
        "/projects",
        data={"csrf_token": token, "name": "新项目", "customer": "客户新", "note": ""},
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == "/projects"
    new_slug = _slug_of("新项目")
    assert "新项目" in server_client.get("/projects").text

    deleted = server_client.post(
        f"/projects/{new_slug}/delete",
        data={"csrf_token": token, "delete_reports": ""},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/projects"
    conn = db.connect(paths.db_file())
    assert conn.execute("SELECT 1 FROM project WHERE slug = ?", (new_slug,)).fetchone() is None
    conn.close()
    assert "新项目" not in server_client.get("/projects").text


# ---------- 6. 新建表单校验：200 + 中文 ----------


def test_create_project_form_validation_returns_200_with_chinese_error(
    server_client, world, server_admin, login
):
    """空名 / 重名 / 已占用 slug：**200 重渲染** + 中文 error，不建任何东西。"""
    admin, password = server_admin
    login(admin.username, password)
    token = _csrf(server_client)

    def post(**fields):
        return server_client.post(
            "/projects",
            data={"csrf_token": token, "customer": "", "note": "", **fields},
            follow_redirects=False,
        )

    blank = post(name="   ")
    assert blank.status_code == 200
    assert "项目名称不能为空" in blank.text

    duplicate = post(name="甲项目")
    assert duplicate.status_code == 200
    assert "项目名称已存在" in duplicate.text

    occupied = post(name="另一个项目", slug=world["alpha"])
    assert occupied.status_code == 200
    assert "项目标识已存在" in occupied.text

    # 三次都失败 ⇒ 一个新项目都没建（列表仍只有夹具建的两个）
    conn = db.connect(paths.db_file())
    names = sorted(row["name"] for row in conn.execute("SELECT name FROM project").fetchall())
    conn.close()
    assert names == ["乙项目", "甲项目"]


# ---------- 7. 改名保 slug 与 project_id ----------


def test_rename_keeps_slug_and_project_id(server_client, world):
    """端到端：改名后 URL（slug）不变、``project_id`` 不变（配置包导入靠它识别同一项目）。"""
    conn = db.connect(paths.db_file())
    before = conn.execute(
        "SELECT project_id FROM project WHERE slug = ?", (world["alpha"],)
    ).fetchone()["project_id"]
    conn.close()

    _login_as(server_client, "alice", PASSWORD)
    response = server_client.post(
        f"/projects/{world['alpha']}",
        data={"csrf_token": _csrf(server_client), "name": "改名后的甲", "enabled": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    # slug 不变 ⇒ 同一个 URL 仍然能打开
    detail = _detail(server_client, world["alpha"])
    assert detail.status_code == 200
    assert "改名后的甲" in detail.text

    conn = db.connect(paths.db_file())
    after = conn.execute(
        "SELECT slug, project_id FROM project WHERE slug = ?", (world["alpha"],)
    ).fetchone()
    conn.close()
    assert after["project_id"] == before
    assert after["slug"] == world["alpha"]


# ---------- 8. webhook 永不回显 ----------


def test_webhook_is_never_echoed(server_client, world):
    """设置一个真 webhook → 页面只出现「已设置」，响应体里搜不到明文串。"""
    _login_as(server_client, "alice", PASSWORD)
    response = server_client.post(
        f"/projects/{world['alpha']}/webhook",
        data={"csrf_token": _csrf(server_client), "webhook": WEBHOOK_URL},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert WEBHOOK_URL not in response.text

    detail = _detail(server_client, world["alpha"])
    assert detail.status_code == 200
    assert "已设置" in detail.text
    assert WEBHOOK_URL not in detail.text


# ---------- 9. 留空不修改 / 显式清空 ----------


def test_webhook_leaves_unchanged_when_blank_and_clears_when_explicit(server_client, world):
    """留空 = 不修改；勾「清空」= 置空（与 Task 12 的口令规则同款）。"""
    slug = world["alpha"]
    _login_as(server_client, "alice", PASSWORD)
    token = _csrf(server_client)
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": WEBHOOK_URL},
            follow_redirects=False,
        ).status_code
        == 303
    )
    conn = db.connect(paths.db_file())
    stored = projects_dao.webhook_enc(all_scope(), conn, slug)
    conn.close()
    assert stored and stored != WEBHOOK_URL  # 库里是密文

    # 留空（浏览器把空的 password 输入照原样提交）→ 不修改
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": ""},
            follow_redirects=False,
        ).status_code
        == 303
    )
    conn = db.connect(paths.db_file())
    assert projects_dao.webhook_enc(all_scope(), conn, slug) == stored
    conn.close()

    # 显式清空
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": "", "clear_webhook": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    conn = db.connect(paths.db_file())
    assert projects_dao.webhook_enc(all_scope(), conn, slug) == ""
    conn.close()
    assert "未设置" in _detail(server_client, slug).text


# ---------- 10. CSRF 400 ----------


def test_project_page_requires_csrf(server_client, world, server_admin, login):
    """POST 带错 token → **400**（不是 200、更不是 303），且没有任何写入。"""
    _login_as(server_client, "alice", PASSWORD)
    bad = server_client.post(
        f"/projects/{world['alpha']}",
        data={"csrf_token": "not-the-token", "name": "被 CSRF 挡下"},
        follow_redirects=False,
    )
    assert bad.status_code == 400

    admin, password = server_admin
    login(admin.username, password)
    before = _project_snapshot()
    for url, fields in (
        ("/projects", {"name": "CSRF 项目"}),
        (f"/projects/{world['alpha']}/webhook", {"webhook": WEBHOOK_URL}),
        (f"/projects/{world['alpha']}/delete", {}),
    ):
        response = server_client.post(
            url, data={"csrf_token": "not-the-token", **fields}, follow_redirects=False
        )
        assert response.status_code == 400, url
    assert _project_snapshot() == before


# ---------- 11. 四个写动作都有审计 ----------


def test_project_writes_are_audited(server_client, world, server_admin, login):
    """create / update / webhook / delete 各插一行；webhook 的 detail 里绝不放明文。"""
    _login_as(server_client, "alice", PASSWORD)
    token = _csrf(server_client)
    assert (
        server_client.post(
            f"/projects/{world['alpha']}",
            data={"csrf_token": token, "name": "甲项目改", "enabled": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/projects/{world['alpha']}/webhook",
            data={"csrf_token": token, "webhook": WEBHOOK_URL},
            follow_redirects=False,
        ).status_code
        == 303
    )

    admin, password = server_admin
    login(admin.username, password)
    token = _csrf(server_client)
    assert (
        server_client.post(
            "/projects",
            data={"csrf_token": token, "name": "审计项目", "customer": "", "note": ""},
            follow_redirects=False,
        ).status_code
        == 303
    )
    slug = _slug_of("审计项目")
    assert (
        server_client.post(
            f"/projects/{slug}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    actions = _audit_actions()
    for action in ("create_project", "update_project", "set_project_webhook", "delete_project"):
        assert action in actions, f"缺少审计动作：{action}"

    conn = db.connect(paths.db_file())
    rows = conn.execute(
        "SELECT action, project_id, detail_json FROM audit_log"
        " WHERE action IN ('create_project','update_project','set_project_webhook','delete_project')"
    ).fetchall()
    conn.close()
    assert rows
    for row in rows:
        # 项目作用域动作都要带 project_id；detail 里绝不出现 webhook 明文
        assert row["project_id"]
        assert WEBHOOK_URL not in row["detail_json"]
    webhook_detail = next(
        row["detail_json"] for row in rows if row["action"] == "set_project_webhook"
    )
    assert "set" in webhook_detail


# ---------- 12. 停用项目可见但有标记 ----------


def test_disabled_project_is_visible_but_marked(server_client, world):
    """停用 = 调度不跑，不是"看不见"：列表里仍在，只是标注「停用」（规格 S4 语义）。"""
    slug = world["alpha"]
    _login_as(server_client, "alice", PASSWORD)
    # 不勾 enabled（浏览器不会送这个字段）→ 停用
    response = server_client.post(
        f"/projects/{slug}",
        data={"csrf_token": _csrf(server_client), "name": "甲项目"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    enabled = conn.execute("SELECT enabled FROM project WHERE slug = ?", (slug,)).fetchone()[
        "enabled"
    ]
    conn.close()
    assert not enabled

    page = server_client.get("/projects")
    assert "甲项目" in page.text
    assert '<span class="fail-text">停用</span>' in page.text


# ---------- 附加：webhook 三态 ----------


def test_webhook_unreadable_when_key_missing(server_client, world):
    """密钥文件被删（或坏）：页面 **200** 且显示「密钥不可读」，绝不 500。

    路由必须**按调用时**读密钥文件（``secretstore.load_master_key()``），不能只用
    ``app.state.master_key``——后者在进程启动后就与磁盘脱钩，删文件也照样"解得开"。
    """
    slug = world["alpha"]
    _login_as(server_client, "alice", PASSWORD)
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": _csrf(server_client), "webhook": WEBHOOK_URL},
            follow_redirects=False,
        ).status_code
        == 303
    )
    paths.secret_key_file().unlink()

    detail = _detail(server_client, slug)
    assert detail.status_code == 200
    # 结构化的状态断言：只认状态格子里的文案，避免与页面说明文字撞车
    assert f'<span class="fail-text">{secretstore.KEY_UNREADABLE}</span>' in detail.text
    assert '<span class="ok-text">已设置</span>' not in detail.text
    assert WEBHOOK_URL not in detail.text


@pytest.mark.parametrize(
    "lookalike",
    [secretstore.NOT_SET, secretstore.KEY_UNREADABLE, secretstore.DECRYPT_FAILED],
)
def test_webhook_password_looking_like_the_status_text_still_shows_set(
    server_client, world, lookalike
):
    """**先判 ``ok``、再判原因**：一个恰好等于状态文案的**真口令**仍显示「已设置」。

    若页面反过来"看原因文案决定状态"，用户把 webhook 设成 ``"未设置"`` 就会被显示成
    "未设置"——看起来像没设成功，而且这条断言会红。
    """
    slug = world["alpha"]
    _login_as(server_client, "alice", PASSWORD)
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": _csrf(server_client), "webhook": lookalike},
            follow_redirects=False,
        ).status_code
        == 303
    )
    detail = _detail(server_client, slug)
    assert detail.status_code == 200
    assert '<span class="ok-text">已设置</span>' in detail.text
    # 真口令恰好等于状态文案时，**不能**被渲染成"不可读 / 未设置"
    assert f'<span class="fail-text">{lookalike}</span>' not in detail.text
    assert lookalike not in detail.text


def test_webhook_reason_is_not_confused_by_json_layout(server_client, world):
    """反向：真正"没设置"时不能因为别的原因显示成「已设置」（三态不是恒真）。"""
    _login_as(server_client, "alice", PASSWORD)
    detail = _detail(server_client, world["alpha"])
    assert detail.status_code == 200
    assert f'<span class="fail-text">{secretstore.NOT_SET}</span>' in detail.text
    assert '<span class="ok-text">已设置</span>' not in detail.text
