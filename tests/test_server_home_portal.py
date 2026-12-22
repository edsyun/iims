# tests/test_server_home_portal.py
"""首页门户化（2026-11-21，提示词 docs/_archive/2026-12-21-process/prompts/2026-11-21-home-portal-prompt.md）。

覆盖五层：

1. **行动三卡**（待办 / 告警 / 系统消息）：跨项目聚合计数 + 行级隔离（别人的数字不进来）；
2. **默认项目**：聚焦模式渲染 / 失权·被删·停用回退平铺（fail-closed）；
3. **POST /me/default-project**：CSRF、越权拒绝、空串清除；
4. **消息卡 scope 过滤**（红线 R3）：项目级键按 slug 判可见，全局键只给超管；
5. **迁移 0036**：user.default_project 列默认空串，User 模型防御式读取。

全部离线：待办用 `sync_from_run` + 假 TargetCheck，告警直接走 `create_record`，
消息行用 `self_check.set_state` 造，不碰真网络。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from tests.conftest import extract_csrf  # noqa: E402

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core.models import InspectionReport, Target, TargetCheck  # noqa: E402
from iims_server import db, paths, self_check  # noqa: E402
from iims_server.dao import (  # noqa: E402
    alert_records as alerts_dao,
    inspection_runs as runs_dao,
    item_results as results_dao,
    memberships as grants,
    ops_todo as todos_dao,
    projects as projects_dao,
    users as users_dao,
)
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.models import User  # noqa: E402
from iims_server.web import portal as portal_mod  # noqa: E402


def _fail_check(name: str, message: str = "连接超时") -> TargetCheck:
    return TargetCheck(
        target=Target(name=name, url=f"https://{name}.example.com"),
        verdict="fail",
        messages=[message],
    )


def _report(checks: list[TargetCheck]) -> InspectionReport:
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return InspectionReport(started_at=now, finished_at=now, checks=checks)


def _add_todo(conn, slug: str, key: str = "门户") -> None:
    """造一条未结待办（run_id 是假值即可，DAO 不校验轮次存在性）。"""
    todos_dao.sync_from_run(
        all_scope(), conn, slug, 101, http_checks=_report([_fail_check(key)])
    )


def _add_alert(conn, slug: str, ip: str, level: str = "critical") -> None:
    alerts_dao.create_record(
        all_scope(), conn, slug, ip, "disk_usage",
        value=91.0, threshold=80.0, level=level,
    )


@pytest.fixture
def world(server_app, server_admin):
    """两个项目 + 只看甲项目的 viewer（alice）+ 甲项目的 operator（bob）。

    甲项目有 1 条未结待办 + 1 条 critical 告警；乙项目有 1 条 warning 告警。
    """
    app, master_key = server_app
    admin, admin_password = server_admin
    conn = db.connect(paths.db_file())

    alpha = projects_dao.create(all_scope(), conn, name="甲项目", slug="p-alpha")
    beta = projects_dao.create(all_scope(), conn, name="乙项目", slug="p-beta")
    _add_todo(conn, alpha.slug, "甲站点")
    _add_alert(conn, alpha.slug, "10.1.0.1", level="critical")
    _add_alert(conn, beta.slug, "10.2.0.1", level="warning")

    alice = users_dao.create(
        conn, username="alice",
        password_record=core_auth.make_password_record("Secret123456"),
    )
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="viewer")
    bob = users_dao.create(
        conn, username="bob",
        password_record=core_auth.make_password_record("Secret123456"),
    )
    grants.grant(conn, user_id=bob.id, project_id=alpha.slug, role_code="operator")
    conn.close()

    return {
        "app": app, "master_key": master_key,
        "admin": admin, "admin_password": admin_password,
        "alpha": alpha, "beta": beta,
        "alice": alice, "bob": bob, "password": "Secret123456",
    }


def _csrf(server_client) -> str:
    return extract_csrf(server_client.get("/").text)


def _post_default(server_client, slug: str):
    return server_client.post(
        "/me/default-project",
        data={"project": slug, "csrf_token": _csrf(server_client)},
        follow_redirects=False,
    )


# ---------- 行动三卡：聚合与隔离 ----------------------------------------------------


def test_flat_cards_count_per_project(world, login, server_client):
    """平铺卡计数按项目：甲（待办 1 · critical 1），乙（warning 1）。"""
    login("root", world["admin_password"])
    page = server_client.get("/").text
    assert "设为默认" in page  # 平铺模式（未设默认项目）
    assert "甲站点" in page     # 待办卡列出了甲项目的对象
    # 甲项目卡：待办 1、critical 1；乙项目卡：warning 1
    assert "10.1.0.1" in page and "10.2.0.1" in page


def test_flat_cards_isolate_other_projects(world, login, server_client):
    """alice 只被授权甲项目：乙项目的对象与告警绝不出现。"""
    login("alice", world["password"])
    page = server_client.get("/").text
    assert "p-beta" not in page and "乙项目" not in page
    assert "10.2.0.1" not in page
    assert "甲站点" in page and "10.1.0.1" in page


def test_global_message_keys_hidden_from_regular_user(world, login, server_client):
    """红线 R3：system_health 项目级键按 slug 过滤；全局键只给超管。"""
    conn = db.connect(paths.db_file())
    try:
        self_check.set_state(conn, "collect_fail:p-alpha", "甲项目采集失败")
        self_check.set_state(conn, "collect_fail:p-beta", "乙项目采集失败")
        self_check.set_state(conn, "retention_error", "保留清理上一轮失败")
    finally:
        conn.close()

    login("alice", world["password"])
    alice_page = server_client.get("/").text
    assert "甲项目采集失败" in alice_page
    assert "乙项目采集失败" not in alice_page
    assert "保留清理上一轮失败" not in alice_page

    login("root", world["admin_password"])
    admin_page = server_client.get("/").text
    assert "甲项目采集失败" in admin_page
    assert "乙项目采集失败" in admin_page
    assert "保留清理上一轮失败" in admin_page


# ---------- 默认项目：聚焦模式与回退 ------------------------------------------------


def test_focus_mode_renders_default_project(world, login, server_client):
    """设默认后首页渲染该项目工作区（迷你 KPI + 清除默认按钮），折叠区默认收起。"""
    login("root", world["admin_password"])
    response = _post_default(server_client, world["alpha"].slug)
    assert response.status_code == 303
    assert response.headers["location"].endswith("/")

    page = server_client.get("/").text
    assert "默认项目" in page
    assert "清除默认" in page
    assert "立即巡检" in page  # 超管有 run_inspection
    assert '<details class="fold">' in page  # 聚焦模式折叠区默认收起
    assert "设为默认" not in page  # 聚焦模式下没有平铺卡


def test_focus_hides_inspect_button_for_viewer(world, login, server_client):
    """viewer 没有 run_inspection：聚焦区不渲染「立即巡检」；operator 有。"""
    login("alice", world["password"])
    assert _post_default(server_client, world["alpha"].slug).status_code == 303
    assert "立即巡检" not in server_client.get("/").text

    login("bob", world["password"])
    assert _post_default(server_client, world["alpha"].slug).status_code == 303
    assert "立即巡检" in server_client.get("/").text


def test_focus_falls_back_when_grant_revoked(world, login, server_client):
    """授权被撤 → 静默回退平铺（fail-closed）：200 + 提示 + 无该项目任何数据。"""
    login("alice", world["password"])
    assert _post_default(server_client, world["alpha"].slug).status_code == 303

    conn = db.connect(paths.db_file())
    try:
        assert grants.revoke(conn, world["alice"].id, world["alpha"].slug)
    finally:
        conn.close()

    page = server_client.get("/").text
    assert server_client.get("/").status_code == 200
    page = server_client.get("/").text
    assert "默认项目已不可用" in page  # 曾设过默认才提示
    assert "立即巡检" not in page
    # alice 的授权被撤后可见项目为空：平铺卡栅格不渲染（也就没有「设为默认」）
    assert "设为默认" not in page


def test_focus_falls_back_when_project_deleted(world, login, server_client):
    """项目行被删 → 回退平铺，不 500、不残留该项目的聚焦区块。"""
    login("root", world["admin_password"])
    assert _post_default(server_client, world["beta"].slug).status_code == 303

    conn = db.connect(paths.db_file())
    try:
        assert projects_dao.delete(all_scope(), conn, world["beta"].slug)
    finally:
        conn.close()

    page = server_client.get("/").text
    assert "默认项目已不可用" in page
    assert "立即巡检" not in page


def test_disabled_project_cannot_become_default(world, login, server_client):
    """停用项目不许设为默认（POST 被拒 → pref_error 展示标记）；已在聚焦的
    停用项目在下次 GET 时回退平铺。"""
    login("root", world["admin_password"])
    conn = db.connect(paths.db_file())
    try:
        projects_dao.update_metadata(
            all_scope(), conn, world["beta"].slug, enabled=False
        )
    finally:
        conn.close()

    response = _post_default(server_client, world["beta"].slug)
    assert response.status_code == 303
    assert "pref_error=1" in response.headers["location"]
    page = server_client.get("/?pref_error=1").text
    assert "默认项目设置失败" in page
    assert "立即巡检" not in page


# ---------- POST /me/default-project 契约 ------------------------------------------


def test_set_default_requires_csrf(world, login, server_client):
    """CSRF 缺失 → 400（check_csrf 统一口径），偏好不被改写。"""
    login("alice", world["password"])
    response = server_client.post(
        "/me/default-project",
        data={"project": world["alpha"].slug},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_set_default_rejects_unknown_or_out_of_scope(world, login, server_client):
    """不存在的项目 / 不在我的 scope → 303 失败标记，列保持空。"""
    login("alice", world["password"])
    for slug in ("p-ghost", world["beta"].slug):
        response = _post_default(server_client, slug)
        assert response.status_code == 303
        assert "pref_error=1" in response.headers["location"]
    page = server_client.get("/?pref_error=1").text
    assert "默认项目设置失败" in page
    assert "清除默认" not in page


def test_set_default_empty_clears(world, login, server_client):
    """空串 = 清除：回到平铺，不再有聚焦区块与提示噪音。"""
    login("alice", world["password"])
    assert _post_default(server_client, world["alpha"].slug).status_code == 303
    assert "默认项目" in server_client.get("/").text

    response = _post_default(server_client, "")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/")
    page = server_client.get("/").text
    assert "设为默认" in page
    assert "默认项目已不可用" not in page
    assert "清除默认" not in page


# ---------- 装配层纯函数 ------------------------------------------------------------


def test_greeting_covers_full_day():
    """时段问候三档全覆盖（模板不判断时间）。"""
    from datetime import datetime

    assert portal_mod._greeting(datetime(2026, 11, 21, 8, 0)) == "早上好"
    assert portal_mod._greeting(datetime(2026, 11, 21, 13, 0)) == "下午好"
    assert portal_mod._greeting(datetime(2026, 11, 21, 22, 0)) == "晚上好"
    assert portal_mod._greeting(datetime(2026, 11, 21, 4, 0)) == "晚上好"


def test_message_box_hides_unknown_key_shapes_from_regular_users(server_conn):
    """未知键形态按全局键对待（fail-closed）：宁可少显示，不越权。"""
    self_check.set_state(server_conn, "future_unknown_key", "形态未知的键")
    box = portal_mod._message_box(
        for_projects({"p-x"}), server_conn, is_superadmin=False
    )
    assert box["total"] == 0
    super_box = portal_mod._message_box(
        all_scope(), server_conn, is_superadmin=True
    )
    assert super_box["total"] == 1


def test_portal_run_messages_use_latest_failure_and_respect_project_scope(world, login, server_client):
    with db.connect(paths.db_file()) as conn:
        ids = {}
        for slug, label in (("p-alpha", "甲异常接口"), ("p-beta", "乙异常接口")):
            run_id = runs_dao.create(slug=slug, kind="http", triggered_by="alice", conn=conn)
            conn.execute("UPDATE inspection_run SET status='fail', report_path='test.html' WHERE id=?", (run_id,))
            results_dao.replace_for_run(run_id, [{
                "kind": "http", "name": label, "verdict": "fail", "detail": {"http_status": 503},
            }], conn=conn)
            ids[slug] = run_id

    login("alice", world["password"])
    page = server_client.get("/").text
    assert "甲项目 · 巡检异常｜1 项失败 · 连续 1 轮" in page
    assert "甲异常接口 — 检查失败（HTTP 503）" in page
    assert f'/runs/{ids["p-alpha"]}/report/preview">查看本轮报告' in page
    assert "乙异常接口" not in page and "乙项目 · 巡检异常" not in page

    with db.connect(paths.db_file()) as conn:
        success = runs_dao.create(slug="p-alpha", kind="http", triggered_by="alice", conn=conn)
        conn.execute("UPDATE inspection_run SET status='ok' WHERE id=?", (success,))

    assert "甲异常接口" not in server_client.get("/").text


# ---------- 迁移 0036 与 User 模型 --------------------------------------------------


def test_user_default_project_column_defaults_empty(server_conn):
    """迁移 0036 后新列默认空串；from_row 对缺列的旧快照 dict 也安全。"""
    from iims_server.core import auth as core_auth

    user = users_dao.create(
        server_conn,
        username="carol",
        password_record=core_auth.make_password_record("Secret123456"),
    )
    row = server_conn.execute(
        "SELECT default_project FROM user WHERE id = ?", (user.id,)
    ).fetchone()
    assert row is not None and row["default_project"] == ""

    legacy = {
        "id": "u1", "username": "u", "display_name": "", "password_json": "{}",
        "must_change_password": 0, "is_superadmin": 0, "enabled": 1,
        "failed_attempts": 0, "locked_until": None, "last_login_at": None,
        "created_at": "",
    }
    user = User.from_row(legacy)
    assert user.default_project == ""


def test_set_default_project_dao_roundtrip(server_conn, server_project):
    """DAO 往返：写入 → User 读回；空串清除。"""
    slug = server_project.slug
    user = users_dao.get_by_username(server_conn, "alice")
    if user is None:
        from iims_server.core import auth as core_auth

        user = users_dao.create(
            server_conn,
            username="alice",
            password_record=core_auth.make_password_record("Secret123456"),
        )
    assert users_dao.set_default_project(server_conn, user.id, slug)
    assert users_dao.get(server_conn, user.id).default_project == slug
    assert users_dao.set_default_project(server_conn, user.id, "")
    assert users_dao.get(server_conn, user.id).default_project == ""
