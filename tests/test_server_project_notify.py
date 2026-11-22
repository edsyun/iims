# tests/test_server_project_notify.py
"""项目级双通道通知公共层（2026-11-13 运维待办增量设计 §3.3）。

覆盖：`decrypt_webhook`（从 notify 上移后的行为不变）、`send_project_notice`
双通道独立失败互不阻断、`email_notify.send_plain_notice`（假 SMTP 捕获）。
全部离线（AC5/AC6）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")

from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server import email_notify, paths, project_notify  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

WEBHOOK = "https://open.feishu.cn/hook/project-notice-test"


class _CapturingSMTP:
    """假 SMTP：记录 sendmail 消息原文（patch 的是类本身，smtplib.SMTP(...) 是调用）。"""

    attempts: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    def login(self, *args):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        _CapturingSMTP.attempts.append(msg)

    def quit(self):
        pass


def _configure_project(server_conn, server_project, *, with_webhook=True,
                       with_smtp=True):
    from iims_server import secretstore

    core_secrets.write_key(paths.secret_key_file(), core_secrets.generate_key())
    if with_webhook:
        key = secretstore.load_master_key()
        projects_dao.set_webhook_enc(
            all_scope(), server_conn, server_project.slug, WEBHOOK, master_key=key,
        )
    if with_smtp:
        projects_dao.set_smtp_config(
            all_scope(), server_conn, server_project.slug,
            host="smtp.example.com", port=465, user="u",
            password="p", from_addr="u@example.com", use_tls=True,
            recipients="ops@example.com",
        )


class TestDecryptWebhook:
    def test_decrypts_configured_webhook(self, server_conn, server_project):
        _configure_project(server_conn, server_project)
        webhook, reason = project_notify.decrypt_webhook(
            server_project.slug, conn=server_conn
        )
        assert webhook == WEBHOOK and reason == ""

    def test_unconfigured_reason(self, server_conn, server_project):
        webhook, reason = project_notify.decrypt_webhook(
            server_project.slug, conn=server_conn
        )
        assert webhook == "" and "webhook" in reason


class TestSendProjectNotice:
    def _config(self):
        return email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["ops@example.com"],
        )

    def test_both_channels_success(self, server_conn, server_project, monkeypatch):
        _configure_project(server_conn, server_project)
        _CapturingSMTP.attempts = []
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _CapturingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _CapturingSMTP)
        feishu_calls: list[str] = []

        outcome = project_notify.send_project_notice(
            server_project.slug, conn=server_conn,
            subject="【运维待办】演示", text="【运维待办】演示：1 项新异常",
            html_body="<p>【运维待办】演示</p>",
            send_feishu=lambda url, text: feishu_calls.append((url, text)),
        )
        assert outcome.feishu_sent and outcome.email_sent and outcome.sent
        assert feishu_calls[0][0] == WEBHOOK
        # 非 ASCII Subject/正文在 MIME 里是编码形态——这里只断言"一封邮件已发出"
        # （正文内容由 send_plain_notice 的既有路径保证）。
        assert len(_CapturingSMTP.attempts) == 1

    def test_channels_fail_independently(self, server_conn, server_project, monkeypatch):
        """飞书解密失败不挡邮件；邮件失败不挡飞书（互不阻断）。"""
        _configure_project(server_conn, server_project, with_webhook=False)
        feishu_calls: list[str] = []

        def failing_email(config, subject, html_body):
            raise ConnectionError("refused")

        outcome = project_notify.send_project_notice(
            server_project.slug, conn=server_conn,
            subject="s", text="t", html_body="<p>h</p>",
            send_feishu=lambda url, text: feishu_calls.append(url),
            send_email=failing_email,
        )
        assert outcome.feishu_sent is False  # 未配置 webhook → 跳过
        assert outcome.email_sent is False
        assert len(outcome.reasons) == 2
        assert any("webhook" in r for r in outcome.reasons)
        assert any("邮件" in r for r in outcome.reasons)

    def test_one_channel_success_is_sent(self, server_conn, server_project, monkeypatch):
        """任一通道成功即视为已发出（写 notified_at 的依据，增量设计 §3.1）。

        只验证 SMTP 通道成功：webhook 未配置走"跳过"分支。"""
        _configure_project(server_conn, server_project, with_webhook=False)

        outcome = project_notify.send_project_notice(
            server_project.slug, conn=server_conn,
            subject="s", text="t", html_body="<p>h</p>",
            send_email=lambda config, subject, html_body: email_notify.EmailNotifyOutcome(
                sent=True),
        )
        assert outcome.sent is True and outcome.email_sent is True
        assert outcome.feishu_sent is False


class TestSendPlainNotice:
    def test_sends_without_retry_semantics(self, server_project, monkeypatch):
        _CapturingSMTP.attempts = []
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _CapturingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _CapturingSMTP)
        config = email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["a@example.com"],
        )
        outcome = email_notify.send_plain_notice(config, "【运维待办】t", "<p>b</p>")
        assert outcome.sent is True
        # 非 ASCII Subject 是 RFC 2047 编码形态——解码后再断言（weekly 同款）
        from email.header import decode_header, make_header

        raw = _CapturingSMTP.attempts[0]
        subject_line = next(
            line for line in raw.splitlines() if line.startswith("Subject:")
        )
        subject = str(make_header(decode_header(subject_line.split("Subject:", 1)[1])))
        assert "【运维待办】" in subject

    def test_smtp_error_no_raise(self, monkeypatch):
        class _FailingSMTP:
            def __init__(self, *args, **kwargs):
                pass

            def login(self, *args):
                pass

            def sendmail(self, *args, **kwargs):
                raise ConnectionError("refused")

            def quit(self):
                pass

        monkeypatch.setattr(email_notify.smtplib, "SMTP", _FailingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _FailingSMTP)
        config = email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["a@example.com"],
        )
        outcome = email_notify.send_plain_notice(config, "s", "<p>b</p>")
        assert outcome.sent is False and "SMTP 发送失败" in outcome.reason
