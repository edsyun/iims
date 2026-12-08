# tests/test_server_notify.py
"""巡检通知（`iims_server/notify.py`）：巡检异常时推飞书 + 连续失败升级。

约定：
- **发送器是注入点**（`send`），测试永远不碰真实 webhook（AGENTS.md §2 第 2 条）；
- webhook 是项目级密文（`project.feishu_webhook_enc`，AAD = slug），**绝不解密给页面/日志**；
- 通知只对**已完成的轮次**发，且只对"最后一轮"发（同一串失败不刷屏）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from email import message_from_string, policy

import pytest

from iims_server.core import auth as core_auth
from iims_server.core import secrets as core_secrets

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, notify, paths  # noqa: E402
from iims_server.core import share  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao import item_results as results_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope, internal_scope  # noqa: E402

_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fake-notify-9f2c1a7b"


@pytest.fixture(autouse=True)
def _master_key(monkeypatch):
    monkeypatch.delenv(notify.FEISHU_RUN_FORMAT_ENV, raising=False)
    monkeypatch.delenv(notify.BASE_URL_ENV, raising=False)
    key = core_secrets.generate_key()
    path = paths.secret_key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(path, key)
    return key


def _fresh_conn():
    return db.connect(paths.db_file())


@pytest.fixture
def world():
    """一个项目 + 一个超管（触发者）。"""
    conn = _fresh_conn()
    db.migrate(conn)
    project = projects_dao.create(all_scope(), conn, name="通知项目")
    user = users_dao.create(
        conn, username="tester", password_record=core_auth.make_password_record("Secret123456"),
        is_superadmin=True,
    )
    yield conn, project, user
    conn.close()


def _set_webhook(conn, slug: str, value: str = _WEBHOOK) -> None:
    projects_dao.set_webhook_enc(all_scope(), conn, slug, value)


def _seed_run(conn, project, user, *, status: str, http: int = 1, dbn: int = 0):
    """造一轮**已完成**的巡检：状态 + 逐项结果都写全。"""
    run_id = runs_dao.create(slug=project.slug, kind="http", triggered_by=user.username, conn=conn)
    rows = [
        {"kind": "http", "ordinal": i, "name": f"门户-{i}", "system": "门户", "verdict": "ok"
         if status == "ok" else "fail", "elapsed_ms": 1.0, "detail": {}}
        for i in range(http)
    ]
    rows += [
        {"kind": "db", "ordinal": i, "name": f"缓存-{i}", "system": "缓存", "verdict": "ok",
         "elapsed_ms": 1.0, "detail": {}}
        for i in range(dbn)
    ]
    rows.append(
        {"kind": "hosts", "ordinal": 0, "name": "", "system": "", "verdict": "",
         "elapsed_ms": None, "detail": {"hosts": {"hosts": [
             {"ip": "10.0.0.1", "type": "应用服务器", "environment": "腾讯云",
              "summary": {"cpu_usage": 1.0}},
             {"ip": "10.0.0.2", "type": "应用服务器", "environment": "腾讯云",
              "summary": {}},
         ], "total": 2, "ok": 1, "warn": 0, "unseen": 1, "note": ""}}},
    )
    results_dao.replace_for_run(run_id, rows, conn=conn)
    conn.execute(
        "UPDATE inspection_run SET status=?, finished_at=?, report_path=? WHERE id=?",
        (status, "2026-09-18T07:30:00+08:00", f"reports/{project.slug}/x.html", run_id),
    )
    conn.commit()
    return run_id


def _sent():
    """一个记录调用的假发送器。"""
    calls: list[tuple[str, str | dict]] = []

    def send(url: str, text: str | dict) -> None:
        calls.append((url, text))

    return calls, send


def test_no_webhook_means_no_notification(world):
    """没配 webhook ⇒ 不发、也不报错（设计 §8.2："未配置 → 跳过但不报错"）。"""
    conn, project, user = world
    run_id = _seed_run(conn, project, user, status="fail")
    calls, send = _sent()

    outcome = notify.run_completed(run_id, conn=conn, send=send)
    assert calls == []
    assert outcome.sent is False and "未配置" in outcome.reason


def test_failed_run_with_webhook_sends_one_message(world):
    """纯文本首行直接报失败数，检查总数和快照不出现在正文。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="fail", http=2, dbn=1)
    calls, send = _sent()

    outcome = notify.run_completed(run_id, conn=conn, send=send, base_url="https://iims.example")
    assert outcome.sent is True
    assert len(calls) == 1
    url, text = calls[0]
    assert url == _WEBHOOK
    assert text.splitlines()[0] == "通知项目 · 巡检异常｜2 项失败 · 连续 1 轮"
    assert "门户-0" in text and "门户-1" in text
    assert "缓存-0" not in text and "主机 2 台" not in text
    assert text.endswith(f"查看本轮报告：https://iims.example/runs/{run_id}/report/preview")


def test_round_email_reuses_failed_item_summary_and_preview(world):
    conn, project, user = world
    run_id = _seed_run(conn, project, user, status="fail", http=4, dbn=1)
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    subject, body = notify.email_notify._build_alert_email_content(
        project_name=project.name, row=row, streak=4, escalate_after=3, conn=conn,
        base_url="https://iims.example/iims/",
    )
    assert subject == "【IIMS 告警】通知项目 · 巡检异常｜4 项失败 · 连续 4 轮"
    assert "门户-0" in body and "门户-2" in body and "另有 1 项" in body
    assert "门户-3" not in body and "缓存-0" not in body
    assert f'href="https://iims.example/iims/runs/{run_id}/report/preview"' in body


def test_round_email_has_no_callback_link_without_deployment_url(world):
    conn, project, user = world
    run_id = _seed_run(conn, project, user, status="fail", http=0)
    subject, body = notify.email_notify._build_alert_email_content(
        project_name=project.name, row=runs_dao.get(internal_scope(), run_id, conn=conn),
        streak=1, escalate_after=3, conn=conn,
    )
    assert "0 项失败" not in subject and "未取得可展示" in body
    assert "href=" not in body and "请到 IIMS 查看" in body


def test_round_card_and_smtp_share_summary_and_suppression(world, monkeypatch):
    conn, project, user = world
    _set_webhook(conn, project.slug)
    projects_dao.set_smtp_config(
        all_scope(), conn, project.slug, host="smtp.example.test", port=465,
        user="test", password="fake", from_addr="sender@example.test",
        use_tls=True, recipients="recipient@example.test",
    )
    monkeypatch.setenv(notify.FEISHU_RUN_FORMAT_ENV, "card")
    monkeypatch.setenv(notify.BASE_URL_ENV, "https://iims.example/iims")
    webhooks, mails = [], []

    class FakeReply:
        status_code = 200

        def json(self):
            return {"code": 0}

    def fake_post(url, *, json, **kwargs):
        webhooks.append((url, json))
        return FakeReply()

    class FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, *args):
            pass

        def sendmail(self, sender, recipients, raw):
            mails.append(message_from_string(raw, policy=policy.default))

        def quit(self):
            pass

    monkeypatch.setattr(share.requests, "post", fake_post)
    monkeypatch.setattr(notify.email_notify.smtplib, "SMTP_SSL", FakeSMTP)
    run_id = _seed_run(conn, project, user, status="fail", http=2)
    sent = notify.run_completed(run_id, conn=conn)
    assert sent.feishu_sent and sent.email_sent
    assert runs_dao.get(internal_scope(), run_id, conn=conn)["notified_at"]
    url, payload = webhooks[0]
    assert url == _WEBHOOK and payload["msg_type"] == "interactive"
    card = payload["card"]
    headline = card["header"]["title"]["content"]
    assert headline == "通知项目 · 巡检异常｜2 项失败 · 连续 1 轮"
    assert str(mails[0]["Subject"]) == f"【IIMS 告警】{headline}"
    html = mails[0].get_body(preferencelist=("html",)).get_content()
    link = f"https://iims.example/iims/runs/{run_id}/report/preview"
    # schema 2.0：按钮在 card.body.elements 里，用 behaviors.open_url 跳地址。
    buttons = [e for e in card["body"]["elements"] if e["tag"] == "button"]
    assert buttons[0]["behaviors"][0]["default_url"] == link
    assert link in html and "门户-0" in html and "门户-1" in html

    second_id = _seed_run(conn, project, user, status="fail")
    blocked = notify.run_completed(second_id, conn=conn)
    assert blocked.suppressed and blocked.streak == 2
    assert len(webhooks) == len(mails) == 1


def test_card_puts_failures_first_and_opens_the_current_report(world, monkeypatch):
    conn, project, user = world
    _set_webhook(conn, project.slug)
    for _ in range(3):
        _seed_run(conn, project, user, status="fail")
    run_id = _seed_run(conn, project, user, status="fail")
    rows = [
        {"kind": "http", "ordinal": 0, "name": "订单网关", "verdict": "fail",
         "detail": {"http_status": 503, "messages": ["secret-message"]}},
        {"kind": "db", "ordinal": 1, "name": "mysql://user:secret@internal", "verdict": "fail",
         "detail": {"messages": ["认证失败：用户 user，密码 secret"]}},
        {"kind": "http", "ordinal": 2, "name": "支付接口", "verdict": "fail",
         "detail": {"messages": ["接口异常：请求超时（超过 3s）"]}},
        {"kind": "http", "ordinal": 3, "name": "超出上限", "verdict": "fail"},
        {"kind": "http", "ordinal": 4, "name": "正常项", "verdict": "ok"},
        {"kind": "db", "ordinal": 5, "name": "预警项", "verdict": "warn"},
    ]
    results_dao.replace_for_run(run_id, rows, conn=conn)
    monkeypatch.setenv(notify.FEISHU_RUN_FORMAT_ENV, "card")
    monkeypatch.setenv(notify.BASE_URL_ENV, "https://iims.example/iims/")
    cards, send_card = _sent()
    texts, send_text = _sent()
    monkeypatch.setattr(notify, "_send_feishu_card", send_card)
    monkeypatch.setattr(notify, "_send_feishu", send_text)

    outcome = notify.run_completed(run_id, conn=conn)

    assert outcome.feishu_sent and outcome.streak == 4
    assert len(cards) == 1 and texts == []
    webhook, card = cards[0]
    assert webhook == _WEBHOOK
    assert card["header"]["title"]["content"] == "通知项目 · 巡检异常｜4 项失败 · 连续 4 轮"
    elements = card["body"]["elements"]
    body = elements[0]
    assert body["tag"] == "markdown"
    content = body["content"]
    assert sum(line.startswith("**") for line in content.splitlines()) == 3
    whole = "\n".join(
        element.get("content", "") for element in elements if element["tag"] == "markdown"
    )
    for text in ("订单网关", "认证失败", "支付接口", "请求超时", "另有 1 项"):
        assert text in whole
    for text in ("超出上限", "正常项", "预警项", "secret", "internal"):
        assert text not in whole
    button = [e for e in elements if e["tag"] == "button"][0]
    assert button["behaviors"][0]["default_url"] == f"https://iims.example/iims/runs/{run_id}/report/preview"
    assert button["text"]["content"] == "查看本轮报告"


def test_plain_text_escapes_object_label_and_survives_bad_detail(world):
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="fail")
    expected_name = "＜at＞对象"
    conn.execute(
        "UPDATE item_result SET name=?, detail_json=? WHERE run_id=? AND kind='http'",
        ("<at>对象", "not JSON", run_id),
    )
    calls, send = _sent()

    assert notify.run_completed(run_id, conn=conn, send=send).feishu_sent
    assert "<at>" not in calls[0][1] and "not JSON" not in calls[0][1]
    assert f"• HTTP · {expected_name} — 检查失败" in calls[0][1]


@pytest.mark.parametrize("deployment_url, has_report", [
    ("", True), ("/iims", True), ("https://user:secret@iims.example/iims", True),
    ("https://iims.example/?token=secret", True), ("https://iims.example:invalid", True),
    ("https://iims.example/iims", False),
])
def test_card_without_safe_preview_sends_one_text(world, monkeypatch, deployment_url, has_report):
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="fail", http=0)
    if not has_report:
        conn.execute("UPDATE inspection_run SET report_path='' WHERE id=?", (run_id,))
    monkeypatch.setenv(notify.FEISHU_RUN_FORMAT_ENV, "card")
    cards, send_card = _sent()
    texts, send_text = _sent()
    monkeypatch.setattr(notify, "_send_feishu_card", send_card)
    monkeypatch.setattr(notify, "_send_feishu", send_text)

    assert notify.run_completed(run_id, conn=conn, base_url=deployment_url).feishu_sent
    assert cards == [] and len(texts) == 1
    assert "未取得可展示的 HTTP / 数据库失败明细" in texts[0][1]
    assert "0 项失败" not in texts[0][1] and "查看本轮报告" not in texts[0][1]
    assert "secret" not in texts[0][1] and "请到 IIMS 查看" in texts[0][1]


@pytest.mark.parametrize("failure", ["card_build", "card_send", "summary"])
def test_feishu_failure_isolated_from_email(world, monkeypatch, caplog, failure):
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="fail")
    monkeypatch.setenv(notify.FEISHU_RUN_FORMAT_ENV, "card")
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(failure)
        raise ValueError(f"不应公开的错误：{_WEBHOOK}")

    def send_email(*args, **kwargs):
        attempts.append("email")
        return notify.email_notify.EmailNotifyOutcome(sent=True)

    target = {"card_build": "_build_run_card", "card_send": "_send_feishu_card", "summary": "_failure_summary"}
    monkeypatch.setattr(notify, target[failure], fail)
    monkeypatch.setattr(notify, "_send_feishu", lambda *args: attempts.append("text"))
    monkeypatch.setattr(notify.email_notify, "send_alert_email", send_email)

    outcome = notify.run_completed(run_id, conn=conn, base_url="https://iims.example")

    assert attempts == [failure, *(["text"] if failure == "card_build" else []), "email"]
    assert outcome.email_sent and outcome.feishu_sent is (failure == "card_build")
    assert _WEBHOOK not in outcome.reason and _WEBHOOK not in caplog.text


def test_healthy_run_does_not_notify(world):
    """正常轮次不推送（通知只报忧，避免每天刷屏）。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="ok")
    calls, send = _sent()

    outcome = notify.run_completed(run_id, conn=conn, send=send)
    assert calls == [] and outcome.sent is False
    assert "正常" in outcome.reason


def test_stopped_or_skipped_runs_do_not_notify(world):
    """用户主动停止 / 重入跳过 ⇒ 不推送（那不是"巡检发现问题"）。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()
    for status in ("stopped", "skipped"):
        run_id = _seed_run(conn, project, user, status=status)
        assert notify.run_completed(run_id, conn=conn, send=send).sent is False
    assert calls == []


def test_consecutive_failures_escalate_and_older_ones_stay_silent(world):
    """连续 3 次失败 ⇒ 第 3 条升级；**同一串里更早的那几条不再重复推**。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()

    first = _seed_run(conn, project, user, status="fail")
    second = _seed_run(conn, project, user, status="fail")
    third = _seed_run(conn, project, user, status="fail")

    # 先给"最新那一轮"发（第三轮）：带连续次数
    outcome = notify.run_completed(third, conn=conn, send=send)
    assert outcome.sent and "连续 3 轮" in calls[-1][1].splitlines()[0]
    assert "请尽快处理" in calls[-1][1]
    assert outcome.streak == 3

    # 更早的两轮：已经被后面的轮次取代 ⇒ 不再推（否则一串失败会刷 3 条）
    assert notify.run_completed(first, conn=conn, send=send).sent is False
    assert notify.run_completed(second, conn=conn, send=send).sent is False
    assert len(calls) == 1


def test_streak_resets_after_a_healthy_run(world):
    """中间有一轮正常 ⇒ 连续计数从 1 重新开始。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    _fails = [_seed_run(conn, project, user, status="fail") for _ in range(2)]
    _seed_run(conn, project, user, status="ok")
    latest = _seed_run(conn, project, user, status="fail")
    calls, send = _sent()

    outcome = notify.run_completed(latest, conn=conn, send=send)
    assert outcome.sent and outcome.streak == 1
    assert "连续 1 轮" in calls[0][1].splitlines()[0] and "请尽快处理" not in calls[0][1]


def test_send_failure_is_swallowed_and_reported(world):
    """发送失败（网络/机器人报错）**不能**把巡检带崩：如实返回原因。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    run_id = _seed_run(conn, project, user, status="fail")

    def boom(url: str, text: str) -> None:
        raise RuntimeError("假装飞书挂了")

    outcome = notify.run_completed(run_id, conn=conn, send=boom)
    assert outcome.sent is False and "请检查飞书机器人" in outcome.reason
    assert "飞书挂了" not in outcome.reason


def test_broken_webhook_ciphertext_does_not_leak_or_crash(world):
    """密文解不开 ⇒ 跳过并给中文原因（**不**把密文/密钥进日志或页面）。"""
    conn, project, user = world
    conn.execute(
        "UPDATE project SET feishu_webhook_enc='v1.bogus' WHERE slug=?", (project.slug,)
    )
    conn.commit()
    run_id = _seed_run(conn, project, user, status="fail")
    calls, send = _sent()

    outcome = notify.run_completed(run_id, conn=conn, send=send)
    assert calls == [] and outcome.sent is False
    assert "webhook" in outcome.reason or "密钥" in outcome.reason
    assert "v1.bogus" not in outcome.reason


def test_executor_wires_notification_after_a_failed_run(world, monkeypatch):
    """执行器在轮次收尾时**自动**调用通知（这里只钉"接线"，发送器被换掉）。"""
    from iims_server import executor

    conn, project, user = world
    _set_webhook(conn, project.slug)
    sent: list[str] = []

    def fake_send(url: str, text: str) -> None:
        sent.append(text)

    monkeypatch.setattr(notify, "_send_feishu", fake_send)
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    # 用真引擎会去连目标；这里给一个一定 fail 的假结果
    from tests.test_server_report_merge import _wrap

    def failing(kind, items, should_stop, **kw):
        from iims_server.core.models import InspectionReport, TargetCheck

        class T:
            name = "门户-1"
            url = "https://x/"
            expected_status = None
            timeout_seconds = 1.0
            enabled = True
            note = ""
            skip_verify = True

            def to_dict(self):
                return {
                    "name": self.name, "url": self.url, "expected_status": None,
                    "timeout_seconds": 1.0, "enabled": True, "note": "", "skip_verify": True,
                }

        return _wrap(kind, InspectionReport(
            started_at=datetime.now().astimezone(),
            checks=[TargetCheck(target=T(), verdict="fail", messages=["连不上"])],
        ))

    monkeypatch.setattr(executor, "_run_core", failing)
    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    for _ in range(300):
        if runs_dao.get(internal_scope(), run_id, conn=conn)["status"] != "running":
            break
        time.sleep(0.02)
    assert runs_dao.get(internal_scope(), run_id, conn=conn)["status"] == "fail"
    # `_worker` 刻意把通知放在终态提交之后（executor 注释：先让结论可见再尽力推送），
    # 所以 status 变 fail 与通知到达之间有真实的线程窗口；轮询等待、超时才失败。
    # 这里只修等待时机，**不放宽断言**——通知必须真的发出。
    for _ in range(300):
        if sent:
            break
        time.sleep(0.02)
    assert sent, "执行器收尾时没有触发通知"
    assert "门户-1" in sent[0] or "异常" in sent[0]


# ---------- 通知抑制窗口测试 ----------


def test_suppression_window_blocks_second_notification(world):
    """同一项目在抑制窗口内的第二次失败不发通知。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()

    # 第一轮失败，通知发出
    run1 = _seed_run(conn, project, user, status="fail")
    outcome1 = notify.run_completed(run1, conn=conn, send=send)
    assert outcome1.sent is True
    assert outcome1.suppressed is False
    assert len(calls) == 1

    # 第二轮失败，通知被抑制
    run2 = _seed_run(conn, project, user, status="fail")
    outcome2 = notify.run_completed(run2, conn=conn, send=send)
    assert outcome2.sent is False
    assert outcome2.suppressed is True
    assert "窗口内已有失败轮次通知" in outcome2.reason
    assert len(calls) == 1  # 没有新增


@pytest.mark.parametrize(
    ("elapsed", "suppressed"),
    [
        (timedelta(hours=4), True),
        (timedelta(hours=24), True),
        (timedelta(hours=24, seconds=1), False),
    ],
)
def test_suppression_window_24_hour_boundary(world, monkeypatch, elapsed, suppressed):
    """旧 3 小时窗口已过仍抑制，超过 24 小时后才重新发送。"""
    from iims_server.models import now_text

    now = datetime(2026, 12, 7, 12, 0)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls):
            return now

    monkeypatch.setattr(notify, "datetime", FixedDatetime)
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()

    # 第一轮失败，通知发出
    run1 = _seed_run(conn, project, user, status="fail")
    outcome1 = notify.run_completed(run1, conn=conn, send=send)
    assert outcome1.sent is True

    old_time = now_text(now - elapsed)
    conn.execute("UPDATE inspection_run SET notified_at = ? WHERE id = ?", (old_time, run1))
    conn.commit()

    run2 = _seed_run(conn, project, user, status="fail")
    outcome2 = notify.run_completed(run2, conn=conn, send=send)
    assert outcome2.sent is (not suppressed)
    assert outcome2.suppressed is suppressed
    assert len(calls) == (1 if suppressed else 2)


def test_suppression_does_not_trigger_on_failed_notification(world):
    """发送失败不触发抑制：窗口内那轮通知没发出去，本轮不应被抑制。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()

    # 第一轮失败，但发送失败（notified_at 不会被设置）
    run1 = _seed_run(conn, project, user, status="fail")

    def failing_send(url, text):
        raise share.ShareError("模拟发送失败")

    outcome1 = notify.run_completed(run1, conn=conn, send=failing_send)
    assert outcome1.sent is False
    assert outcome1.feishu_sent is False

    # 第二轮失败，通知可以发出（第一轮没成功发送，不触发抑制）
    run2 = _seed_run(conn, project, user, status="fail")
    outcome2 = notify.run_completed(run2, conn=conn, send=send)
    assert outcome2.sent is True
    assert outcome2.suppressed is False
    assert len(calls) == 1


def test_suppressed_run_does_not_break_consecutive_failure_count(world):
    """被抑制的轮次不打断连续失败计数。"""
    conn, project, user = world
    _set_webhook(conn, project.slug)
    calls, send = _sent()

    # 连续 3 轮失败
    run1 = _seed_run(conn, project, user, status="fail")
    outcome1 = notify.run_completed(run1, conn=conn, send=send)
    assert outcome1.streak == 1

    run2 = _seed_run(conn, project, user, status="fail")
    outcome2 = notify.run_completed(run2, conn=conn, send=send)
    assert outcome2.suppressed is True
    assert outcome2.streak == 2  # 被抑制但计数继续

    run3 = _seed_run(conn, project, user, status="fail")
    outcome3 = notify.run_completed(run3, conn=conn, send=send)
    assert outcome3.suppressed is True
    assert outcome3.streak == 3  # 被抑制但计数继续，达到升级阈值
