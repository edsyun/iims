# tests/test_server_web_me.py
"""个人设置（改密码）与关于页。

三条本文件刻意钉住、且"看着像绿"的测试容易放过去的安全属性：

1. **改密码 = 轮换会话**：改完密码，**所有**旧会话（含"别人"手里那份 cookie）立刻作废，
   当前浏览器拿到一个**新**会话。只吊销不重签会把用户自己踢下线；只重签不吊销则踢不掉别人。
2. **`/about` 的密钥指纹只给超管**：普通用户的 HTML 里**根本没有**那一行（不是 CSS 藏起来），
   因为它是"备份里那把密钥对不对"的判据，属运维信息。
3. **`must_change_password` 不再把人钉在 404 循环里**：登录 → `/me` 改密 → 首页可达
   （Task 12 留下的 carry-forward：`/me` 曾不存在，必须先改密码的用户点哪都 303 到 404）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server import version_string  # noqa: E402
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import sessions as sessions_dao
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.web import deps  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402


def _change_password(client, current: str, new: str, confirm: str | None = None):
    """走一遍真实浏览器会走的路：GET /me 取表单 token → POST。

    token 从**页面 HTML**取（``extract_csrf``，与登录页共用一个实现），不是从 cookie 取：
    会话内 CSRF 是"双提交"里的会话绑定值，cookie 里并没有它。
    """
    token = extract_csrf(client.get("/me").text)
    return client.post(
        "/me",
        data={
            "csrf_token": token,
            "current_password": current,
            "new_password": new,
            "confirm_password": new if confirm is None else confirm,
        },
        follow_redirects=False,
    )


# ---------- /me 的基本可达性 ----------


def test_me_requires_login(server_client):
    response = server_client.get("/me", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_me_shows_username(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    response = server_client.get("/me")
    assert response.status_code == 200
    assert user.username in response.text


# ---------- 改密码：成功路径与各条拒绝分支 ----------


def test_change_password_success(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    response = _change_password(server_client, password, "BrandNew12345")
    assert response.status_code == 303
    assert response.headers["location"] == "/me?changed=1"

    conn = db.connect(paths.db_file())
    record = users_dao.get(conn, user.id).password
    conn.close()
    assert core_auth.verify_password_record("BrandNew12345", record) is True
    assert core_auth.verify_password_record(password, record) is False


def test_change_password_requires_correct_current(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    response = _change_password(server_client, "wrong-current", "BrandNew12345")
    assert response.status_code == 200
    assert "当前密码不正确" in response.text


def test_change_password_enforces_policy(server_client, server_user, login):
    """新密码长度不足走的是 ``server_auth.make_password_record`` 的策略错误。

    刻意断言「至少」（策略文案里的词）而不是「密码至少 10 位」：位数来自
    ``app_setting.password_min_length`` 的现值，运维调大后这条用例不该碎。
    """
    user, password = server_user
    login(user.username, password)
    response = _change_password(server_client, password, "weak")
    assert response.status_code == 200
    assert "至少" in response.text


def test_change_password_rejects_mismatch(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    response = _change_password(server_client, password, "BrandNew12345", "Different12345")
    assert response.status_code == 200
    assert "不一致" in response.text


def test_change_password_rejects_same_password(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    response = _change_password(server_client, password, password)
    assert response.status_code == 200
    assert "不能与当前密码相同" in response.text


def test_change_password_requires_csrf(server_client, server_user, login):
    """会话内 CSRF 不过 → 400（且不做任何写操作）。"""
    user, password = server_user
    login(user.username, password)
    response = server_client.post(
        "/me",
        data={
            "csrf_token": "bad",
            "current_password": password,
            "new_password": "BrandNew12345",
            "confirm_password": "BrandNew12345",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400

    conn = db.connect(paths.db_file())
    record = users_dao.get(conn, user.id).password
    conn.close()
    assert core_auth.verify_password_record(password, record) is True, "CSRF 不过时不得改密码"


# ---------- 改密码 = 轮换会话（踢掉别人 + 防会话固定） ----------


def test_change_password_rotates_session_and_kills_others(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    conn = db.connect(paths.db_file())
    sessions_dao.create(conn, user_id=user.id, ttl_hours=12)  # 模拟"另一台设备"
    old_session_ids = {s.id for s in sessions_dao.list_for_user(conn, user.id)}
    conn.close()

    response = _change_password(server_client, password, "BrandNew12345")
    assert response.status_code == 303

    conn = db.connect(paths.db_file())
    sessions = sessions_dao.list_for_user(conn, user.id)
    conn.close()
    assert all(s.revoked for s in sessions if s.id in old_session_ids)
    assert any(not s.revoked for s in sessions)  # 当前浏览器拿到了新会话
    assert server_client.get("/me").status_code == 200  # 仍然登录着


def test_change_password_kills_a_third_party_holding_the_old_cookie(
    server_app, server_client, server_user, login
):
    """会话固定的正面回答：**别人手里那份旧 cookie 改完就是废纸**。

    另起一个从未登录过的 TestClient，只把改密前那份 cookie 塞给它（= 另一台设备 / 攻击者）。
    改密后它必须被 303 到 ``/login``；而当前浏览器拿到的**新** cookie 仍然可用。
    """
    user, password = server_user
    login(user.username, password)
    old_cookie = server_client.cookies.get(deps.SESSION_COOKIE)
    assert old_cookie, "登录后应当拿到会话 cookie"

    assert _change_password(server_client, password, "BrandNew12345").status_code == 303

    with TestClient(server_app[0]) as outsider:
        outsider.cookies.set(deps.SESSION_COOKIE, old_cookie)
        stolen = outsider.get("/me", follow_redirects=False)
        assert stolen.status_code == 303
        assert stolen.headers["location"] == "/login"

    assert server_client.get("/me").status_code == 200


# ---------- must_change_password 的解绑与审计 ----------


def test_must_change_password_cleared_after_change(server_client, server_user, login):
    user, password = server_user
    conn = db.connect(paths.db_file())
    users_dao.set_password(
        conn, user.id, users_dao.get(conn, user.id).password, must_change_password=True
    )
    conn.close()
    login(user.username, password)
    assert server_client.get("/about", follow_redirects=False).status_code == 303  # 仍被挡着
    assert _change_password(server_client, password, "BrandNew12345").status_code == 303

    conn = db.connect(paths.db_file())
    assert users_dao.get(conn, user.id).must_change_password is False
    conn.close()
    assert server_client.get("/", follow_redirects=False).status_code == 200


def test_password_change_is_audited(server_client, server_user, login):
    user, password = server_user
    login(user.username, password)
    _change_password(server_client, password, "BrandNew12345")
    conn = db.connect(paths.db_file())
    actions = [e.action for e in audit_dao.list_recent(conn)]
    conn.close()
    assert "change_password" in actions


def test_changed_query_renders_success_message(server_client, server_user, login):
    """``/me?changed=1`` 的成功提示是**纯展示**的：刷新页面只会再看一遍同一句话。

    它不带任何状态（改密码的副作用已经在 POST 里落库），所以"重放"最多让人多看一眼
    「密码已更新。」——不构成误导，也无从借它触发第二次改密。这里只钉住它确实渲染了
    （否则 ``message`` 这条分支根本没有用例经过）。
    """
    user, password = server_user
    login(user.username, password)
    response = server_client.get("/me?changed=1")
    assert response.status_code == 200
    assert "密码已更新。" in response.text


# ---------- /about：版本与运维信息 ----------


def test_about_shows_version_and_hides_key_fingerprint_from_normal_user(
    server_app, server_client, server_user, login
):
    user, password = server_user
    login(user.username, password)
    response = server_client.get("/about")
    assert response.status_code == 200
    assert version_string() in response.text
    # 不只"看不显示那行"：连指纹**值**都不在 HTML 里（路由对普通用户压根没算它）
    assert "指纹" not in response.text
    assert core_secrets.key_fingerprint(server_app[1]) not in response.text


def test_about_shows_key_fingerprint_to_superadmin(server_app, server_client, server_admin, login):
    user, password = server_admin
    login(user.username, password)
    response = server_client.get("/about")
    assert response.status_code == 200
    assert "指纹" in response.text
    assert core_secrets.key_fingerprint(server_app[1]) in response.text


def test_about_shows_unreadable_key_marker_to_superadmin(server_client, server_admin, login):
    """密钥读不到时超管的 ``/about`` 不能整页 500，而要如实显示「（密钥不可读）」。

    这是 ``except core_secrets.SecretError`` 那条分支的唯一用例——没有它，运维把密钥文件
    挪走（或备份恢复了一半）之后打开 ``/about`` 会看到 500，而测试全绿。
    """
    user, password = server_admin
    login(user.username, password)
    paths.secret_key_file().unlink()
    response = server_client.get("/about")
    assert response.status_code == 200
    assert "（密钥不可读）" in response.text


def test_about_requires_login(server_client):
    response = server_client.get("/about", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login"


def test_change_password_policy_comes_from_db_not_defaults(server_client, server_user, login):
    """新密码策略必须来自 app_setting，而不是只认代码里的默认值。

    这条用例存在的理由与 Task 9 那条同款：把路由里的 ``settings_dao.get_int(conn, ...)``
    换成默认值，现有 17 条用例会全过（默认就是 10 位），管理员把 min_length 调大后却不生效。
    """
    user, password = server_user
    conn = db.connect(paths.db_file())
    settings_dao.set(conn, "password_min_length", "20")
    conn.close()

    login(user.username, password)
    response = _change_password(server_client, password, "ShortButHas1Digit")  # 17 位，< 20
    assert response.status_code == 200
    assert "至少 20 位" in response.text

    conn = db.connect(paths.db_file())
    record = users_dao.get(conn, user.id).password
    conn.close()
    assert core_auth.verify_password_record(password, record) is True  # 策略没过 → 密码未被改
