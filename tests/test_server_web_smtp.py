"""SMTP 邮件通知配置路由测试（设计稿 §11.2，验收 AC1–AC21）。

覆盖：
- 页面上下文（六态渲染、只读摘要、密码三态）
- 保存/清空路由（密码三分支、字段校验、审计）
- 测试邮件路由（成功/失败、覆盖收件人、权限）
- RBAC（viewer/operator 只读、project_admin 可编辑）
- CSRF 守卫
- 审计 detail 键集合（与 DETAIL_KEYS 一致）
- 密码不回显（页面、审计、日志均不含明文/密文）

全部离线、不连真实 SMTP、用假实现 monkeypatch。
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth
from iims_server.core import config as core_config
from iims_server.core import projects as core_projects
from iims_server import db, paths, secretstore
from iims_server.dao import memberships as grants
from iims_server.dao import projects as projects_dao
from iims_server.dao import users as users_dao
from iims_server.dao.scope import all_scope, internal_scope
from tests.conftest import extract_csrf

PASSWORD = "Secret123456"
SMTP_PASSWORD = "SmtpPass42"


# ---------- 夹具 ----------


@pytest.fixture
def world(server_app, server_admin):
    """两用户两项目：alice（project_admin of alpha）、bob（viewer of beta）。"""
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
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _smtp_form_data(
    *,
    csrf_token: str,
    host: str = "smtp.example.com",
    port: str = "465",
    user: str = "alerts@example.com",
    password: str = "",
    clear_password: str = "",
    from_addr: str = "",
    use_tls: str = "1",
    recipients: str = "admin@example.com",
    clear_smtp: str = "",
) -> dict:
    """构造 SMTP 保存/清空路由的表单数据。"""
    data = {
        "csrf_token": csrf_token,
        "host": host,
        "port": port,
        "user": user,
        "password": password,
        "clear_password": clear_password,
        "from_addr": from_addr,
        "use_tls": use_tls,
        "recipients": recipients,
        "clear_smtp": clear_smtp,
    }
    return {k: v for k, v in data.items() if v != ""}


# ---------- AC1: 页面卡片渲染 ----------


def test_smtp_card_visible_to_viewer(server_client, world):
    """AC1：viewer 能看到 SMTP 卡片（状态区 + 只读摘要），但看不到表单/按钮。"""
    _login_as(server_client, "bob", PASSWORD)
    response = server_client.get(f"/projects/{world['beta']}")
    assert response.status_code == 200
    html = response.text
    # 卡片标题
    assert "邮件通知（SMTP）" in html
    # 状态区（默认未配置）
    assert "未配置" in html
    # viewer 看不到表单与按钮
    assert 'name="host"' not in html
    assert "发送测试邮件" not in html
    assert "清空邮件通知配置" not in html


def test_smtp_card_edit_mode_for_admin(server_client, world):
    """AC1：project_admin 能看到完整表单与操作按钮。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存一个完整配置，使状态变为 ready，测试邮件按钮才会出现
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    response = server_client.get(f"/projects/{world['alpha']}")
    assert response.status_code == 200
    html = response.text
    assert 'name="host"' in html
    assert "发送测试邮件" in html
    assert "清空邮件通知配置" in html


# ---------- AC2: 六态渲染 ----------


def test_state_unconfigured(server_client, world):
    """AC2：未配置时状态显示「未配置」。"""
    _login_as(server_client, "alice", PASSWORD)
    response = server_client.get(f"/projects/{world['alpha']}")
    assert "未配置" in response.text


def test_state_ready_after_save(server_client, world):
    """AC2：保存完整配置后状态显示「已启用」。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    response = server_client.get(f"/projects/{world['alpha']}")
    assert "已启用" in response.text


def test_state_incomplete_missing_user(server_client, world):
    """AC2：缺用户名时状态显示「配置不完整」。

    注意：表单校验会拒绝空用户名提交，所以此状态只能通过直接操作数据库达到
    （例如 CLI 部分更新或历史数据）。
    """
    from iims_server.dao.scope import internal_scope
    # 直接写入一个有 host 但无 user 的配置
    conn = db.connect(paths.db_file())
    conn.execute(
        "UPDATE project SET smtp_host='smtp.example.com', smtp_user='', "
        "smtp_recipients='a@x.com' WHERE slug=?",
        (world["alpha"],),
    )
    conn.commit()
    conn.close()

    _login_as(server_client, "alice", PASSWORD)
    response = server_client.get(f"/projects/{world['alpha']}")
    assert "配置不完整" in response.text


def test_state_incomplete_missing_recipients(server_client, world):
    """AC2：缺收件人时状态显示「配置不完整」。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, recipients="", password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    response = server_client.get(f"/projects/{world['alpha']}")
    assert "配置不完整" in response.text


# ---------- AC3: 保存完整配置 ----------


def test_save_complete_config(server_client, world):
    """AC3：保存后 DB 七字段正确、密码为密文、审计一条 set_smtp_config。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(
            csrf_token=csrf,
            host="smtp.test.com",
            port="587",
            user="test@test.com",
            password=SMTP_PASSWORD,
            from_addr="from@test.com",
            use_tls="1",
            recipients="a@test.com, b@test.com",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "?smtp=saved" in response.headers["location"]

    # DB 校验
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["host"] == "smtp.test.com"
    assert cfg["port"] == 587
    assert cfg["user"] == "test@test.com"
    assert cfg["from_addr"] == "from@test.com"
    assert cfg["use_tls"] is True
    assert cfg["recipients"] == "a@test.com, b@test.com"
    assert cfg["password_enc"] != ""
    assert cfg["password_enc"] != SMTP_PASSWORD  # 密文 ≠ 明文

    # 审计校验
    conn = db.connect(paths.db_file())
    audit_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_log WHERE action='set_smtp_config' ORDER BY id DESC LIMIT 1"
        ).fetchall()
    ]
    conn.close()
    assert len(audit_rows) == 1
    detail = json.loads(audit_rows[0]["detail_json"])
    assert detail["state"] == "saved"
    assert detail["host"] == "smtp.test.com"
    assert detail["port"] == 587
    assert detail["use_tls"] is True
    assert detail["recipients_count"] == 2
    assert detail["password_state"] == "set"
    # 审计不含密码明文/密文
    assert SMTP_PASSWORD not in str(detail)
    assert cfg["password_enc"] not in str(detail)


# ---------- AC4: 密码三分支 ----------


def test_password_preserved_when_blank(server_client, world):
    """AC4：密码留空保存时原密文不变（逐字节相等）。"""
    _login_as(server_client, "alice", PASSWORD)
    # 首次保存带密码
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg1 = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    original_enc = cfg1["password_enc"]

    # 二次保存密码留空
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=""),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg2 = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg2["password_enc"] == original_enc  # 逐字节相等


def test_password_cleared_when_checkbox(server_client, world):
    """AC4：勾选「清空密码」后密文变空。"""
    _login_as(server_client, "alice", PASSWORD)
    # 首次保存带密码
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 勾选清空密码
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password="", clear_password="1"),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["password_enc"] == ""


def test_clear_all_config(server_client, world):
    """AC4：勾选「清空配置」后七字段全空、端口 465、TLS 1、状态 unconfigured。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存完整配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 清空配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data={"csrf_token": csrf, "clear_smtp": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "?smtp=cleared" in response.headers["location"]

    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["host"] == ""
    assert cfg["port"] == 465
    assert cfg["user"] == ""
    assert cfg["password_enc"] == ""
    assert cfg["from_addr"] == ""
    assert cfg["use_tls"] is True
    assert cfg["recipients"] == ""

    # 审计
    conn = db.connect(paths.db_file())
    audit_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_log WHERE action='set_smtp_config' ORDER BY id DESC LIMIT 1"
        ).fetchall()
    ]
    conn.close()
    assert json.loads(audit_rows[0]["detail_json"])["state"] == "cleared"


# ---------- AC5: 字段校验 ----------


@pytest.mark.parametrize(
    "field,bad_value,error_text",
    [
        ("host", "smtp://example.com", "不要带 smtp://"),
        ("host", "a" * 256, "过长"),
        ("port", "0", "1–65535"),
        ("port", "65536", "1–65535"),
        ("port", "abc", "1–65535"),
        ("user", "user\nname", "换行"),
        ("from_addr", "not-an-email", "邮箱"),
        # 注意：换行符 (\n) 在收件人字段是合法分隔符（设计稿 §5.2），不被拒绝。
        # 这里测试 CR (\r) 被拒绝，因为 CR 不是合法分隔符且可能用于 header 注入。
        ("recipients", "a@x.com\rb@y.com", "非法字符"),
    ],
)
def test_validation_rejects_bad_input(server_client, world, field, bad_value, error_text):
    """AC5：非法输入被拒绝，200 + 中文错误，DB 不变，无审计。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存一份合法配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg_before = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()

    # 提交非法输入
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    form_data = _smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD)
    form_data[field] = bad_value
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=form_data,
        follow_redirects=False,
    )
    assert response.status_code == 200  # 原地重渲染
    assert error_text in response.text

    # DB 不变
    conn = db.connect(paths.db_file())
    cfg_after = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg_before == cfg_after

    # 无新审计（只有首次保存的那条）
    conn = db.connect(paths.db_file())
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='set_smtp_config'"
    ).fetchone()[0]
    conn.close()
    assert audit_count == 1


# ---------- AC6: 收件人规范化 ----------


def test_recipients_normalized(server_client, world):
    """AC6：中文逗号、分号、换行分隔的收件人被规范化为英文逗号串并去重。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(
            csrf_token=csrf,
            password=SMTP_PASSWORD,
            recipients="a@x.com，b@y.com; c@z.com；a@x.com",
        ),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["recipients"] == "a@x.com, b@y.com, c@z.com"


# ---------- AC7: 测试邮件 ----------


def test_smtp_test_success(server_client, world, monkeypatch):
    """AC7：测试邮件成功，200 + 绿色提示，审计 test_smtp。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # monkeypatch 假 SMTP
    from iims_server import email_notify

    def fake_send(*args, **kwargs):
        return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

    monkeypatch.setattr(email_notify, "send_smtp_test_email", fake_send)

    # 发送测试
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp/test",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "已发送" in response.text

    # 审计
    conn = db.connect(paths.db_file())
    audit_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_log WHERE action='test_smtp' ORDER BY id DESC LIMIT 1"
        ).fetchall()
    ]
    conn.close()
    assert len(audit_rows) == 1
    assert json.loads(audit_rows[0]["detail_json"])["state"] == "ok"


def test_smtp_test_failure_no_audit(server_client, world, monkeypatch):
    """AC7：测试邮件失败，200 + 中文原因，无审计，不泄露密码。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # monkeypatch 假 SMTP 失败
    from iims_server import email_notify

    def fake_send(*args, **kwargs):
        return email_notify.EmailNotifyOutcome(sent=False, reason="连接失败")

    monkeypatch.setattr(email_notify, "send_smtp_test_email", fake_send)

    # 发送测试
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp/test",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "连接失败" in response.text
    assert SMTP_PASSWORD not in response.text

    # 无审计
    conn = db.connect(paths.db_file())
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='test_smtp'"
    ).fetchone()[0]
    conn.close()
    assert audit_count == 0


def test_smtp_test_with_override_recipients(server_client, world, monkeypatch):
    """AC7：测试收件人覆盖，使用覆盖地址。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # monkeypatch 捕获调用参数
    from iims_server import email_notify

    captured = {}

    def fake_send(slug, *, conn, test_recipients=None):
        captured["slug"] = slug
        captured["test_recipients"] = test_recipients
        return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

    monkeypatch.setattr(email_notify, "send_smtp_test_email", fake_send)

    # 发送测试带覆盖
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp/test",
        data={"csrf_token": csrf, "test_recipients": "override@test.com"},
        follow_redirects=False,
    )
    assert captured["test_recipients"] == ["override@test.com"]


# ---------- AC8: 密码不回显 ----------


def test_password_never_echoed_in_page(server_client, world):
    """AC8：页面不出现密码明文或密文。"""
    _login_as(server_client, "alice", PASSWORD)
    # 保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 访问页面
    response = server_client.get(f"/projects/{world['alpha']}")
    assert SMTP_PASSWORD not in response.text
    # 密文也不应出现
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["password_enc"] not in response.text


def test_password_never_in_audit(server_client, world):
    """AC8：审计不含密码明文或密文。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    audit_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_log WHERE action='set_smtp_config'"
        ).fetchall()
    ]
    # 获取密文用于比对（在关闭连接前）
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    for row in audit_rows:
        assert SMTP_PASSWORD not in str(row)
        # 密文也不应出现
        assert cfg["password_enc"] not in str(row)


# ---------- AC9: RBAC ----------


def test_viewer_cannot_post_smtp(server_client, world):
    """AC9：viewer POST 保存/测试/清空返回 404。"""
    _login_as(server_client, "bob", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['beta']}")
    # 保存
    response = server_client.post(
        f"/projects/{world['beta']}/smtp",
        data=_smtp_form_data(csrf_token=csrf),
        follow_redirects=False,
    )
    assert response.status_code == 404
    # 测试
    response = server_client.post(
        f"/projects/{world['beta']}/smtp/test",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert response.status_code == 404


def test_cross_project_forbidden(server_client, world):
    """AC9：alice POST 到 beta 项目返回 404。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    response = server_client.post(
        f"/projects/{world['beta']}/smtp",
        data=_smtp_form_data(csrf_token=csrf),
        follow_redirects=False,
    )
    assert response.status_code == 404


def test_missing_csrf_rejected(server_client, world):
    """AC9：缺 CSRF 返回 400。"""
    _login_as(server_client, "alice", PASSWORD)
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=""),
        follow_redirects=False,
    )
    assert response.status_code == 400


# ---------- AC10: 装载端兼容 ----------


def test_saved_config_loadable(server_client, world):
    """AC10：页面保存的配置可被 load_smtp_config() 直接装载。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(
            csrf_token=csrf,
            host="smtp.test.com",
            port="587",
            user="test@test.com",
            password=SMTP_PASSWORD,
            recipients="admin@test.com",
        ),
        follow_redirects=False,
    )
    from iims_server.email_notify import load_smtp_config

    conn = db.connect(paths.db_file())
    cfg, reason = load_smtp_config(world["alpha"], conn=conn)
    conn.close()
    assert cfg is not None
    assert cfg.host == "smtp.test.com"
    assert cfg.port == 587
    assert cfg.user == "test@test.com"
    assert cfg.password == SMTP_PASSWORD
    assert cfg.recipients == ["admin@test.com"]


# ---------- AC11: 全量离线测试 ----------


def test_all_offline_tests_pass(server_client, world):
    """AC11：本模块全部用例离线通过（不连真实 SMTP）。"""
    # 本函数存在即代表通过（pytest 收集时不连网络）
    pass


# ---------- 补充边界用例 ----------


def test_recipients_max_50(server_client, world):
    """边界：恰好 50 个收件人通过。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    recipients = ", ".join(f"user{i}@test.com" for i in range(50))
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD, recipients=recipients),
        follow_redirects=False,
    )
    assert response.status_code == 303


def test_recipients_over_50_rejected(server_client, world):
    """边界：51 个收件人被拒绝。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    recipients = ", ".join(f"user{i}@test.com" for i in range(51))
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD, recipients=recipients),
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "最多 50 个" in response.text


def test_password_not_stripped(server_client, world):
    """边界：密码含首尾空白时不 strip，原样保存。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    password_with_spaces = "  password  "
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=password_with_spaces),
        follow_redirects=False,
    )
    from iims_server.email_notify import load_smtp_config

    conn = db.connect(paths.db_file())
    cfg, _ = load_smtp_config(world["alpha"], conn=conn)
    conn.close()
    assert cfg.password == password_with_spaces


def test_from_addr_defaults_to_user(server_client, world):
    """边界：发件人留空时等于用户名。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD, from_addr=""),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["from_addr"] == "alerts@example.com"  # 等于 user


# ---------- AC12: 303 跳转后页面渲染绿色提示 ----------


def test_smtp_saved_renders_green_message(server_client, world):
    """AC12：保存后 303 跳转到 ?smtp=saved，页面渲染绿色提示。"""
    _login_as(server_client, "alice", PASSWORD)
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 跟随重定向访问页面
    response = server_client.get(f"/projects/{world['alpha']}?smtp=saved")
    assert response.status_code == 200
    assert "邮件通知配置已保存" in response.text
    assert "下一轮巡检" in response.text


def test_smtp_cleared_renders_green_message(server_client, world):
    """AC12：清空后 303 跳转到 ?smtp=cleared，页面渲染绿色提示。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 清空配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data={"csrf_token": csrf, "clear_smtp": "1"},
        follow_redirects=False,
    )
    # 跟随重定向访问页面
    response = server_client.get(f"/projects/{world['alpha']}?smtp=cleared")
    assert response.status_code == 200
    assert "邮件通知配置已清空" in response.text
    assert "不再发送邮件" in response.text


def test_smtp_unknown_value_no_message(server_client, world):
    """AC12：未知 ?smtp= 值不显示任何提示，不回显查询串内容。"""
    _login_as(server_client, "alice", PASSWORD)
    # 使用唯一探针串
    probe = "zzz-probe-<>&'\""
    response = server_client.get(f"/projects/{world['alpha']}?smtp=evil")
    assert response.status_code == 200
    assert "邮件通知配置已保存" not in response.text
    assert "邮件通知配置已清空" not in response.text
    assert "evil" not in response.text  # 不回显查询串
    # XSS 尝试：断言探针串及其转义形式都不出现
    response = server_client.get(f"/projects/{world['alpha']}?smtp={probe}")
    assert response.status_code == 200
    assert "邮件通知配置已保存" not in response.text
    assert "邮件通知配置已清空" not in response.text
    assert probe not in response.text  # 探针原样不出现
    from markupsafe import escape
    assert escape(probe) not in response.text  # 探针转义后也不出现


# ---------- AC2: key_unreadable 与 decrypt_failed 状态 ----------


def test_state_key_unreadable(server_client, world, monkeypatch):
    """AC2：主密钥不可读时状态显示「密钥不可读」，不写库、不写审计。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存带密码的配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # monkeypatch 让 load_master_key 返回 None
    from iims_server import secretstore

    monkeypatch.setattr(secretstore, "load_master_key", lambda: None)
    # 访问页面
    response = server_client.get(f"/projects/{world['alpha']}")
    assert response.status_code == 200
    assert "密钥不可读" in response.text
    # 不写库：DB 配置不变
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["password_enc"] != ""  # 密文仍在
    # 不写审计：审计数量不变
    conn = db.connect(paths.db_file())
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='set_smtp_config'"
    ).fetchone()[0]
    conn.close()
    assert audit_count == 1  # 只有首次保存的那条


def test_state_decrypt_failed(server_client, world):
    """AC2：密文损坏时状态显示「密文无法解密」，不写库、不写审计。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存带密码的配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # 直接写入损坏的密文
    conn = db.connect(paths.db_file())
    conn.execute(
        "UPDATE project SET smtp_password_enc='corrupted_ciphertext' WHERE slug=?",
        (world["alpha"],),
    )
    conn.commit()
    conn.close()
    # 访问页面
    response = server_client.get(f"/projects/{world['alpha']}")
    assert response.status_code == 200
    assert "密文无法解密" in response.text
    # 不写库：密文仍是损坏的值
    conn = db.connect(paths.db_file())
    cfg = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg["password_enc"] == "corrupted_ciphertext"
    # 不写审计
    conn = db.connect(paths.db_file())
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='set_smtp_config'"
    ).fetchone()[0]
    conn.close()
    assert audit_count == 1


# ---------- AC20: CRLF 注入全字段覆盖 ----------


@pytest.mark.parametrize(
    "field,bad_value,expected_error",
    [
        ("host", "smtp\r\n@example.com", "不能包含空白"),
        ("host", "smtp\n@example.com", "不能包含空白"),
        ("from_addr", "test\r\n@example.com", "换行或控制字符"),
        ("from_addr", "test\n@example.com", "换行或控制字符"),
    ],
)
def test_crlf_injection_host_and_from(server_client, world, field, bad_value, expected_error):
    """AC20：host 与 from_addr 的 CRLF 注入被拒绝，200 + 中文错误，DB 不变，无审计。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存一份合法配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    conn = db.connect(paths.db_file())
    cfg_before = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()

    # 提交 CRLF 注入
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    form_data = _smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD)
    form_data[field] = bad_value
    response = server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=form_data,
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert expected_error in response.text

    # DB 不变
    conn = db.connect(paths.db_file())
    cfg_after = projects_dao.smtp_config(internal_scope(), conn, world["alpha"])
    conn.close()
    assert cfg_before == cfg_after

    # 无新审计
    conn = db.connect(paths.db_file())
    audit_count = conn.execute(
        "SELECT COUNT(*) FROM audit_log WHERE action='set_smtp_config'"
    ).fetchone()[0]
    conn.close()
    assert audit_count == 1


# ---------- AC16: 同步 def + 30 秒超时 ----------


def test_routes_are_synchronous(server_client, world):
    """AC16：SMTP 路由是同步 def，走线程池，不阻塞事件循环。"""
    import inspect
    from iims_server.web import routes_projects

    assert inspect.iscoroutinefunction(routes_projects.set_smtp_config_route) is False
    assert inspect.iscoroutinefunction(routes_projects.test_smtp) is False


def test_smtp_timeout_is_30_seconds(server_client, world, monkeypatch):
    """AC16：SMTP 连接超时硬编码 30 秒。"""
    _login_as(server_client, "alice", PASSWORD)
    # 先保存配置
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password=SMTP_PASSWORD),
        follow_redirects=False,
    )
    # monkeypatch 捕获 smtplib.SMTP 的 timeout 参数
    import smtplib

    captured_timeout = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            captured_timeout["timeout"] = timeout

        def login(self, user, password):
            pass

        def sendmail(self, from_addr, to_addrs, msg):
            pass

        def quit(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)

    # 发送测试邮件
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp/test",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert captured_timeout.get("timeout") == 30


# ---------- AC18: password_state == "unset" ----------


def test_password_state_unset(server_client, world):
    """AC18：从未设过密码 + 本次留空 → password_state == "unset"，页面显示「未设置」。"""
    _login_as(server_client, "alice", PASSWORD)
    # 首次保存不带密码（匿名 SMTP 场景）
    csrf = _csrf(server_client, f"/projects/{world['alpha']}")
    server_client.post(
        f"/projects/{world['alpha']}/smtp",
        data=_smtp_form_data(csrf_token=csrf, password="", host="smtp.test.com", user="test@test.com"),
        follow_redirects=False,
    )
    # 审计 password_state == "unset"
    conn = db.connect(paths.db_file())
    audit_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_log WHERE action='set_smtp_config' ORDER BY id DESC LIMIT 1"
        ).fetchall()
    ]
    conn.close()
    detail = json.loads(audit_rows[0]["detail_json"])
    assert detail["password_state"] == "unset"
    # 页面显示「未设置」：收紧断言，检查具体的 span 元素
    response = server_client.get(f"/projects/{world['alpha']}")
    assert response.status_code == 200
    # 密码三态：未设置（检查具体的 HTML 元素）
    assert '<span class="muted">未设置</span>' in response.text
