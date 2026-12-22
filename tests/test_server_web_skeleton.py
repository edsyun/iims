# tests/test_server_web_skeleton.py
"""Web 骨架：健康检查、静态资源、未登录跳转、首页内容。

**范围说明（计划缺陷，刻意不补）**：计划 Step 1 里还有一条
``test_login_page_renders_and_carries_csrf``，它请求 ``/login`` 并断言登录页含 CSRF。
但 ``/login``、``login.html`` 与 ``routes_auth.py`` 都是 **Task 12** 的交付物；本 Task
不建占位路由（占位会与 Task 12 的真路由撞车）。同一条行为由 Task 12 自己的
``tests/test_server_web_auth.py`` 覆盖，所以这里不重复。同理 ``/me`` / ``/about``
（Task 14）、``/logout``（Task 12）、``/admin/*``（Task 15/16）也都不在本文件覆盖范围内，
各自由对应的测试模块覆盖。
"""

from __future__ import annotations

from contextlib import contextmanager

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import db, paths  # noqa: E402

# 夹具 server_app / server_client / server_user / server_admin 在 tests/conftest.py（本 Task Step 7 添加）


@contextmanager
def _signed_in(server_app, user_id):
    """带一个**有效会话 cookie** 的 TestClient（绕开登录页，专注被测行为）。

    只给本文件里"已登录"的用例用；登录链路本身归 Task 12。
    """
    from iims_server import auth as server_auth
    from iims_server.dao import sessions as sessions_dao
    from iims_server.web import deps

    app, master_key = server_app
    conn = db.connect(paths.db_file())
    session = sessions_dao.create(conn, user_id=user_id, ttl_hours=12)
    conn.close()
    with TestClient(app) as test_client:
        test_client.cookies.set(
            deps.SESSION_COOKIE, server_auth.sign_session_id(session.id, master_key)
        )
        yield test_client


def test_healthz_is_ok_without_login(server_client):
    response = server_client.get("/healthz")
    assert response.status_code == 200 and response.text == "ok"


def test_readyz_is_ok_on_migrated_db(server_client):
    response = server_client.get("/readyz")
    assert response.status_code == 200, response.text
    assert response.text == "ok"


def test_readyz_reports_not_ready_when_schema_missing(server_app):
    app, _ = server_app
    paths.db_file().unlink()  # 删掉库 = 没跑过 init
    with TestClient(app) as test_client:
        response = test_client.get("/readyz")
    assert response.status_code == 503
    assert "schema" in response.text


def test_readyz_reports_missing_key(server_app):
    app, _ = server_app
    paths.secret_key_file().unlink()
    with TestClient(app) as test_client:
        response = test_client.get("/readyz")
    assert response.status_code == 503
    assert "密钥" in response.text


def test_readyz_reports_unwritable_reports_dir(server_app):
    """第三项检查（报告目录可写）——计划的用例列表漏了它，这里补上。

    刻意用**普通文件占住目录路径**而不是 chmod：chmod 对 root 无效、Windows 上语义也不同，
    而 ``Path.mkdir(exist_ok=True)`` 在"末段已存在且不是目录"时**必定**抛
    ``FileExistsError``（``OSError`` 子类），是跨平台确定性的。
    """
    app, _ = server_app
    reports = paths.reports_dir()
    reports.parent.mkdir(parents=True, exist_ok=True)
    reports.write_text("占位：这里本该是目录", encoding="utf-8")
    with TestClient(app) as test_client:
        response = test_client.get("/readyz")
    assert response.status_code == 503
    assert "报告目录不可写" in response.text


def test_static_css_is_served(server_client):
    response = server_client.get("/static/app.css")
    assert response.status_code == 200
    assert "text/css" in response.headers["content-type"]
    assert len(response.text) > 200


def test_static_assets_are_no_cache_so_a_new_css_is_never_stale(server_client):
    """静态资源必须 ``no-cache``：``StaticFiles`` 只发 ETag，**不发** Cache-Control。

    没有这行时浏览器按启发式缓存（按 Last-Modified 距今时长打 10% 折算），
    于是"服务端 CSS 已是新的、浏览器那份还是旧的"会持续命中——症状是**新模板配旧
    样式**（2026-10-06 实际踩到：当天上午刚把 ``.kpi`` 组件层搬进 app.css，KPI 卡片
    裸奔成一列纯文本，``h1`` 却是有样式的，因为 h1 的样式早就有了）。

    ``no-cache`` ≠ ``no-store``：仍然走条件请求，内容没变回 304（省带宽）。
    """
    response = server_client.get("/static/app.css")
    assert response.status_code == 200
    assert "no-cache" in response.headers.get("cache-control", "")


def test_no_cache_is_not_leaked_onto_dynamic_pages(server_client):
    """反方向的护栏：``no-cache`` **只**加在静态挂载点上。

    业务页面一个都不许带——它们是登录后的动态内容，误加会让每次导航都重拉全量 HTML。
    """
    for path in ("/login", "/healthz", "/readyz"):
        assert "cache-control" not in server_client.get(path).headers, path


def test_root_redirects_to_login_when_anonymous(server_client):
    response = server_client.get("/", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_docs_endpoints_are_disabled(server_client):
    """/docs 这类自带文档在交付给客户的内网系统上是多余攻击面。"""
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert server_client.get(path).status_code == 404


def test_home_lists_my_grants(server_app, server_user):
    from iims_server import auth as server_auth
    from iims_server.dao import memberships as grants
    from iims_server.dao import sessions as sessions_dao
    from iims_server.web import deps

    app, master_key = server_app
    user, _ = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-0001", role_code="viewer")
    session = sessions_dao.create(conn, user_id=user.id, ttl_hours=12)
    conn.close()

    with TestClient(app) as test_client:
        test_client.cookies.set(
            deps.SESSION_COOKIE, server_auth.sign_session_id(session.id, master_key)
        )
        response = test_client.get("/")
    assert response.status_code == 200
    assert "p-0001" in response.text
    assert "只读访客" in response.text


def test_home_renders_system_summary_for_superadmin(server_app, server_admin):
    """超管首页多一段"系统概览"（``summary`` 只有在 ``is_superadmin`` 时才组装）。

    计划用例只覆盖了普通用户，这条分支（index.html 的 summary 分支 + conftest 的
    ``server_admin`` 夹具）否则没有用例经过——模板里少打一个变量就会整页 500。
    """
    admin, _ = server_admin
    with _signed_in(server_app, admin.id) as test_client:
        response = test_client.get("/")
    assert response.status_code == 200
    assert "系统概览" in response.text
    assert "超级管理员" in response.text


def test_authenticated_request_reads_memberships_once(server_app, server_user, monkeypatch):
    """membership 每个请求只查一次（``get_capabilities`` 与路由的 ``get_roles`` 都吃缓存）。

    这是 ``deps`` 里写明的不变量：不钉住的话，某个依赖一多查一次就会悄悄变成
    "每请求两次 membership 查询"，而且没人会发现。
    """
    from iims_server.dao import memberships as memberships_dao

    calls: list[str] = []
    original = memberships_dao.roles_of

    def counting_roles_of(conn, user_id):
        calls.append(user_id)
        return original(conn, user_id)

    # deps 里是 ``grants.roles_of(...)``（模块属性调用），所以 patch 模块属性就够
    monkeypatch.setattr(memberships_dao, "roles_of", counting_roles_of)

    user, _ = server_user
    with _signed_in(server_app, user.id) as test_client:
        response = test_client.get("/")
    assert response.status_code == 200
    assert calls == [user.id], f"membership 查询次数应为 1，实际 {len(calls)}"


def test_static_request_does_not_extend_session(server_app, server_user, monkeypatch):
    """静态资源不解析会话，所以**不写库**；一个 ``/`` 请求恰好写一次会话（滑动过期）。

    用 sqlite 的 trace 回调数真实写语句（INSERT/UPDATE/DELETE），而不是数函数调用——
    这样"assets 一多就 N 次写"的担心被直接证伪或证实。
    """
    from iims_server import db as db_module

    writes: list[str] = []
    real_connect = db_module.connect

    def tracing_connect(path):
        conn = real_connect(path)

        def _trace(sql: str) -> None:
            head = sql.lstrip().upper()
            if head.startswith(("INSERT", "UPDATE", "DELETE")):
                writes.append(sql)

        conn.set_trace_callback(_trace)
        return conn

    monkeypatch.setattr(db_module, "connect", tracing_connect)

    user, _ = server_user
    with _signed_in(server_app, user.id) as test_client:
        writes.clear()  # 夹具里建会话的写不算进请求
        assert test_client.get("/static/app.css").status_code == 200
        assert writes == [], f"静态资源不应写库，实际写了 {writes}"
        assert test_client.get("/").status_code == 200
    assert len(writes) == 1, f"一个页面请求应只写一次（滑动过期），实际 {writes}"
    assert "UPDATE session" in writes[0]


# ---------- Task 5：启动对账（lifespan）----------
#
# 三条都盯"防御性"这条硬要求（S2 计划 §0.2 第 11 条）：对账在启动期**绝不**能拖垮应用。
# 第一条顺带钉住"lifespan 不跑迁移"（与其后的 /readyz 立场一致）。


def test_app_starts_when_db_missing_and_does_not_migrate(server_app):
    """库缺失时照常启动、/readyz 503，且**没有偷偷迁移**（schema 仍为 0）。

    这是 Task 5 对既有 ``test_readyz_reports_not_ready_when_schema_missing`` 的重申 + 加强：
    新增的断言是"启动期不迁移"——lifespan 只做数据对齐。
    """
    app, _ = server_app
    paths.db_file().unlink()
    with TestClient(app) as test_client:
        response = test_client.get("/readyz")
    assert response.status_code == 503
    assert "schema" in response.text

    conn = db.connect(paths.db_file())
    try:
        assert db.schema_version(conn) == 0, "启动期不允许跑迁移"
    finally:
        conn.close()


def test_lifespan_reconcile_runs_and_is_idempotent(server_app):
    """json-only 项目在启动时被采纳进表；再启动一次什么都不变（幂等）。"""
    from iims_server.core import projects as core_projects
    from iims_server.dao import projects as projects_dao

    app, _ = server_app
    core_projects.save_projects(
        [
            core_projects.Project(
                slug="p-0001",
                name="桌面端拷来的",
                created_at="2026-09-16T10:00:00+08:00",
                project_id="a" * 32,
            )
        ]
    )
    json_before = (paths.data_dir() / "projects.json").read_bytes()

    with TestClient(app):
        conn = db.connect(paths.db_file())
        try:
            adopted = conn.execute("SELECT * FROM project WHERE slug = 'p-0001'").fetchone()
        finally:
            conn.close()
    assert adopted is not None, "lifespan 的对账没有跑"
    assert adopted["project_id"] == "a" * 32
    assert (paths.data_dir() / "projects.json").read_bytes() == json_before, "采纳不该改 json"

    with TestClient(app):  # 第二次启动
        pass
    conn = db.connect(paths.db_file())
    try:
        assert conn.execute("SELECT COUNT(*) AS n FROM project").fetchone()["n"] == 1
        assert projects_dao.reconcile(conn) == projects_dao.ReconcileResult(0, 0, 0)
    finally:
        conn.close()


def test_lifespan_swallows_reconcile_errors(server_app, monkeypatch, caplog):
    """对账抛异常也必须照常启动（防御性），并在日志里留一行中文说明。"""
    import logging

    from iims_server.dao import projects as projects_dao

    def _boom(conn, *, now=None):
        raise RuntimeError("模拟对账炸了")

    monkeypatch.setattr(projects_dao, "reconcile", _boom)

    app, _ = server_app
    with caplog.at_level(logging.ERROR, logger="iims_server.web.app"):
        with TestClient(app) as test_client:
            response = test_client.get("/readyz")
    assert response.status_code == 200, "对账失败不该拖垮应用"
    assert "启动对账已跳过" in caplog.text
