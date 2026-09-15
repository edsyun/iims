# tests/test_server_web_auth.py
"""登录 / 登出：登录前 CSRF（双提交 + 签名）、会话 cookie 属性、审计、滑动过期、开放重定向。

两条本文件刻意钉住、且容易被"看着像绿"的测试放过去的东西：

1. **登录页隐藏域里的 csrf_token 必须是真的**，并且与 cookie 里的值一致。
   登录前没有会话，``rendering.render()`` 从 ``request.state.csrf_token`` 取的注入值是
   空串——所以 ``login_form`` 必须把刚签发的 token **显式**传进模板上下文。
   这里所有"正常登录"都从**页面 HTML** 取 token（``_extract_csrf``）而不是从 cookie 取，
   因为真实浏览器提交的正是表单里的值；从 cookie 取会让这个 bug 在测试里隐身。
2. 会话 cookie 的三个属性（``HttpOnly`` / ``SameSite=Lax`` / ``Secure``）都要有用例钉住。
   共享夹具 ``server_app`` 是 ``cookie_secure=False``，所以 ``Secure`` 那条自己构造一个
   ``cookie_secure=True`` 的应用实例（见文件末尾）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims.core import auth as core_auth  # noqa: E402
from iims_server import auth as server_auth  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.web import deps  # noqa: E402


def _extract_csrf(html: str) -> str:
    """从页面 HTML 里抠出隐藏域的值（模拟浏览器提交表单时实际带上的东西）。"""
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def _login(client, username: str, password: str, *, next_url: str = "/"):
    """走一遍真实浏览器会走的路：GET 登录页 → 从 **HTML** 取 token → POST。

    token 为空时立刻断言失败——否则拿到的是"必然 400"的响应，问题会被后面的
    "状态码是 200 但没登录上"掩盖。
    """
    page = client.get("/login")
    token = _extract_csrf(page.text)
    assert token, "登录页没有可提交的 csrf_token（隐藏域为空？）"
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": next_url},
        follow_redirects=False,
    )


def _set_cookie_for(response, name: str) -> str | None:
    """一条响应可能带多条 set-cookie；挑出指定 cookie 名的那条（原样返回）。"""
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(name + "="):
            return header
    return None


def _sessions(conn):
    from iims_server.dao import sessions as sessions_dao

    row = conn.execute("SELECT user_id FROM session LIMIT 1").fetchone()
    return sessions_dao.list_for_user(conn, row["user_id"])


# ---------- 登录页与本文件最要紧的那条断言 ----------


def test_login_page_has_hidden_csrf_form_field(server_client):
    """隐藏域的值必须**非空**且等于 cookie。

    这条是"登录页能否真的被提交"的守门用例：``csrf_token`` 为空时真实浏览器
    必然收到 400「表单已过期或校验失败」，登录直接不可能。
    """
    response = server_client.get("/login")
    assert response.status_code == 200
    token = _extract_csrf(response.text)
    assert token, (
        "登录页的隐藏 csrf_token 为空：匿名请求没有 request.state.csrf_token，"
        "login_form 必须把刚签发的 token 显式传给模板"
    )
    assert token == server_client.cookies.get(deps.CSRF_COOKIE)


def test_login_page_sets_csrf_cookie(server_client):
    response = server_client.get("/login")
    assert response.status_code == 200
    header = _set_cookie_for(response, deps.CSRF_COOKIE)
    assert header is not None, response.headers.get_list("set-cookie")
    assert "HttpOnly" in header
    assert "samesite=lax" in header.lower()
    assert server_client.cookies.get(deps.CSRF_COOKIE)


# ---------- 登录 CSRF：双提交 ----------


def test_login_without_csrf_is_rejected(server_client, server_user):
    user, password = server_user
    response = server_client.post(
        "/login",
        data={"username": user.username, "password": password, "csrf_token": "", "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert _set_cookie_for(response, deps.SESSION_COOKIE) is None
    assert not server_client.cookies.get(deps.SESSION_COOKIE)


def test_login_with_tampered_csrf_is_rejected(server_client, server_user):
    user, password = server_user
    page = server_client.get("/login")
    token = _extract_csrf(page.text)
    response = server_client.post(
        "/login",
        data={
            "username": user.username,
            "password": password,
            "csrf_token": token + "x",  # 逐字改一个字符
            "next": "/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert _set_cookie_for(response, deps.SESSION_COOKIE) is None
    assert not server_client.cookies.get(deps.SESSION_COOKIE)


def test_login_double_submit_requires_form_and_cookie_to_match(server_app, server_user):
    """双提交的含义：表单值与 cookie 值都要通过，且必须一致。

    这里刻意用**另一个从未访问过登录页的客户端**提交同一个表单值——只有表单、没有
    cookie，必须 400。否则"签名"就退化成谁都能编一个值。
    """
    user, password = server_user
    with TestClient(server_app[0]) as page_client:
        token = _extract_csrf(page_client.get("/login").text)
        cookie_token = page_client.cookies.get(deps.CSRF_COOKIE)
    assert token, "登录页必须先给出一个可提交的 token"
    assert token == cookie_token, "双提交要求表单值与 cookie 值一致"
    assert server_auth.verify_csrf_token(token, server_app[1])

    with TestClient(server_app[0]) as fresh_client:  # 没有 CSRF cookie
        response = fresh_client.post(
            "/login",
            data={"username": user.username, "password": password, "csrf_token": token, "next": "/"},
            follow_redirects=False,
        )
    assert response.status_code == 400
    assert _set_cookie_for(response, deps.SESSION_COOKIE) is None


# ---------- 登录结果 ----------


def test_login_success_sets_session_cookie_with_safe_attributes(server_client, server_user):
    user, password = server_user
    response = _login(server_client, user.username, password)
    assert response.status_code == 303
    assert response.headers["location"] == "/"
    header = _set_cookie_for(response, deps.SESSION_COOKIE)
    assert header is not None, response.headers.get_list("set-cookie")
    lowered = header.lower()
    assert "httponly" in lowered
    assert "samesite=lax" in lowered
    assert server_client.cookies.get(deps.SESSION_COOKIE)
    assert server_client.get("/").status_code == 200


def test_login_wrong_password_shows_error_and_stays_anonymous(server_client, server_user):
    user, _ = server_user
    response = _login(server_client, user.username, "WrongPass123")
    assert response.status_code == 200
    assert "用户名或密码错误" in response.text
    assert _set_cookie_for(response, deps.SESSION_COOKIE) is None
    assert not server_client.cookies.get(deps.SESSION_COOKIE)


def test_login_locked_account_shows_unlock_time(server_client, server_user):
    """连错到阈值后，即使密码正确也进不去，且页面要显示库里的解锁时间原值。"""
    user, password = server_user
    conn = db.connect(paths.db_file())
    threshold = settings_dao.get_int(conn, "login_max_failures")
    for _ in range(threshold):
        assert _login(server_client, user.username, "WrongPass123").status_code == 200
    locked_until = conn.execute(
        "SELECT locked_until FROM user WHERE id = ?", (user.id,)
    ).fetchone()["locked_until"]
    conn.close()
    assert locked_until, f"连续失败 {threshold} 次后应当锁定"

    response = _login(server_client, user.username, password)
    assert response.status_code == 200
    assert "锁定" in response.text
    assert locked_until in response.text
    assert not server_client.cookies.get(deps.SESSION_COOKIE)


def test_login_disabled_account(server_client, server_user):
    user, password = server_user
    conn = db.connect(paths.db_file())
    users_dao.set_enabled(conn, user.id, False)
    conn.close()
    response = _login(server_client, user.username, password)
    assert response.status_code == 200
    assert "停用" in response.text
    assert not server_client.cookies.get(deps.SESSION_COOKIE)


def test_login_unknown_user_gives_same_message(server_client, server_user):
    """用户不存在与密码错误必须给**完全相同**的文案（防用户名枚举）。"""
    user, _ = server_user
    wrong = _login(server_client, user.username, "WrongPass123")
    unknown = _login(server_client, "nobody", "WrongPass123")
    assert unknown.status_code == wrong.status_code == 200
    assert "用户名或密码错误" in wrong.text
    assert "用户名或密码错误" in unknown.text


@pytest.mark.parametrize("evil", ["https://evil.example/", "//evil.example/"])
def test_open_redirect_is_neutralised(server_client, server_user, evil):
    user, password = server_user
    response = _login(server_client, user.username, password, next_url=evil)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.parametrize("evil", ["/\\evil.example/", "/\\/evil.example/"])
def test_open_redirect_backslash_is_neutralised(server_client, server_user, evil):
    """反斜杠变体：只挡 ``//`` 是不够的。

    WHATWG URL 在 http(s) 下把 ``\\`` 当 ``/`` 解析，所以 ``Location: /\\evil.example``
    与 ``//evil.example`` 等价（实测 Node：``new URL("/\\\\evil.example/", "http://h/")``
    → ``http://evil.example/``）。计划里的 ``_safe_next`` 漏了这一条。
    """
    user, password = server_user
    response = _login(server_client, user.username, password, next_url=evil)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


# ---------- 审计 / 会话 ----------


def test_login_audit_records_both_outcomes(server_client, server_user):
    user, password = server_user
    _login(server_client, user.username, "WrongPass123")
    _login(server_client, user.username, password)
    conn = db.connect(paths.db_file())
    actions = {entry.action for entry in audit_dao.list_recent(conn)}
    conn.close()
    assert {"login_failed", "login"} <= actions


def test_session_slides_on_each_request(server_client, server_user):
    user, password = server_user
    assert _login(server_client, user.username, password).status_code == 303
    conn = db.connect(paths.db_file())
    before = conn.execute("SELECT expires_at FROM session").fetchone()["expires_at"]
    conn.close()

    assert server_client.get("/").status_code == 200

    conn = db.connect(paths.db_file())
    after = conn.execute("SELECT expires_at FROM session").fetchone()["expires_at"]
    conn.close()
    assert after >= before, f"滑动过期未生效：{before} → {after}"


def test_must_change_password_redirects_to_me(server_client):
    conn = db.connect(paths.db_file())
    user = users_dao.create(
        conn,
        username="bob",
        password_record=core_auth.make_password_record("BobSecret123"),
        must_change_password=True,
    )
    conn.close()

    response = _login(server_client, user.username, "BobSecret123")
    assert response.status_code == 303
    assert response.headers["location"] == "/me"

    blocked = server_client.get("/", follow_redirects=False)
    assert blocked.status_code == 303
    assert blocked.headers["location"] == "/me"


# ---------- 登出 ----------


def test_logout_revokes_session_and_clears_cookie(server_client, server_user):
    user, password = server_user
    assert _login(server_client, user.username, password).status_code == 303

    # 已登录页面里 base.html 的退出表单带着**会话内** csrf（与登录前的那个不是一回事）
    token = _extract_csrf(server_client.get("/").text)
    assert token

    response = server_client.post("/logout", data={"csrf_token": token}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    header = _set_cookie_for(response, deps.SESSION_COOKIE)
    assert header is not None and "Max-Age=0" in header

    conn = db.connect(paths.db_file())
    sessions = _sessions(conn)
    conn.close()
    assert len(sessions) == 1 and all(session.revoked for session in sessions)

    assert not server_client.cookies.get(deps.SESSION_COOKIE)
    assert server_client.get("/", follow_redirects=False).status_code == 303


def test_logout_with_bad_csrf_is_400(server_client, server_user):
    user, password = server_user
    assert _login(server_client, user.username, password).status_code == 303
    response = server_client.post("/logout", data={"csrf_token": "bad"}, follow_redirects=False)
    assert response.status_code == 400

    conn = db.connect(paths.db_file())
    sessions = _sessions(conn)
    conn.close()
    assert not any(session.revoked for session in sessions), "CSRF 不通过时不得吊销会话"


# ---------- Secure 属性（共享夹具是 cookie_secure=False，单独造一个 True 的应用） ----------


def test_cookies_are_secure_when_cookie_secure_true(server_app, server_user):
    """``cookie_secure=True``（经 nginx https 的生产形态）时，两个 cookie 都要带 Secure。

    客户端走 ``https://``：Secure cookie 在 http 下既不会被浏览器回传，httpx 的
    cookie jar 也会直接在 set 阶段拒收，所以必须换 base_url 才能走完整条登录链路。
    """
    from iims_server.web.app import create_app

    user, password = server_user
    app = create_app(master_key=server_app[1], cookie_secure=True)
    with TestClient(app, base_url="https://testserver") as client:
        page = client.get("/login")
        csrf_header = _set_cookie_for(page, deps.CSRF_COOKIE)
        assert csrf_header is not None and "Secure" in csrf_header

        token = _extract_csrf(page.text)
        assert token
        response = client.post(
            "/login",
            data={"username": user.username, "password": password, "csrf_token": token, "next": "/"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        session_header = _set_cookie_for(response, deps.SESSION_COOKIE)
        assert session_header is not None, response.headers.get_list("set-cookie")
        lowered = session_header.lower()
        assert "secure" in lowered
        assert "httponly" in lowered
        assert "samesite=lax" in lowered
        assert client.get("/").status_code == 200


def test_safe_next_rejects_control_chars_and_keeps_legit_paths():
    """`_safe_next` 要自己判死，而不是靠框架给 Location 转义。

    含 tab/LF/CR 的值看起来"以 / 开头"，但 WHATWG 解析器会在解析前剥掉它们，
    于是 ``/\\t//evil`` 等价于 ``//evil``。评审实测当前 Starlette 会把 Location 转义成
    ``%09`` 从而侥幸安全，但那把安全寄托在框架实现细节上——这里直接拒绝。
    """
    from iims_server.web.routes_auth import _safe_next

    for bad in (
        "\t//evil",
        "\n//evil",
        "/\t/evil",
        "/\t//evil",
        "/\n/evil",
        "/\r/evil",
        "/\x7f/evil",
        "//evil",
        "///evil",
        "/\\evil",
        "\\evil",
        "https://evil",
        "javascript:alert(1)",
        "",
    ):
        assert _safe_next(bad) == "/", f"应当被拒绝：{bad!r}"
    for good in ("/", "/me", "/projects/p-0001", "/ok?x=1&y=2", "/a#frag"):
        assert _safe_next(good) == good, f"应当保留：{good!r}"


def test_wrong_password_rerender_carries_a_matching_token(server_client, server_user):
    """登录失败重渲染也必须带**非空且与 cookie 一致**的 token。

    这条钉住"报错后重试还能成功"——初稿那个 bug（表单里 token 为空）在错误路径上更隐蔽：
    成功路径有 cookie 兜着，重试路径会一直 400 到用户手动刷新页面为止。
    """
    user, _ = server_user
    page = server_client.get("/login")
    response = server_client.post(
        "/login",
        data={
            "username": user.username,
            "password": "definitely-wrong",
            "csrf_token": _extract_csrf(page.text),
            "next": "/",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    token = _extract_csrf(response.text)
    assert token, "失败重渲染时 csrf_token 不能为空"
    assert token == server_client.cookies.get(deps.CSRF_COOKIE)
