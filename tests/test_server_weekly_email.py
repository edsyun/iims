# tests/test_server_weekly_email.py
"""周报定时邮件（迁移 0026，设计 docs/designs/2026-11-13-weekly-report-email-design.md）。

五个切面全部离线（不连真 SMTP、不连真库）：
- DAO 往返与校验（AC1：坏值中文 ValueError、库不变）；
- `due_weekly_reports` 纯函数边界表（AC2：weekday / 窗口 / 同日判重）；
- `run_weekly_reports` 集成（AC3/AC4：发送一次、状态写回、失败不重试、单项目隔离）；
- `_send_via_smtp` 附件结构（AC5：multipart/mixed + RFC 2231 文件名；无附件路径不变）；
- 路由与页面（AC7/AC8：CSRF、审计、中文错误、表单渲染）。
"""

from __future__ import annotations

from datetime import datetime
from email import message_from_string
from email.header import decode_header, make_header

import pytest

pytest.importorskip("fastapi")

from iims_server import db, email_notify, paths, scheduler  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

#: 2026-01-05 是周一。周报默认计划「周一 08:00」，05 分 = 窗口内。
MONDAY_0805 = datetime(2026, 1, 5, 8, 5, 0).astimezone()


# ---------- AC1：DAO 往返与校验 ----------------------------------------------------


def _row(conn, slug):
    return conn.execute("SELECT * FROM project WHERE slug=?", (slug,)).fetchone()


class TestWeeklyConfigDao:
    def test_config_roundtrip(self, server_conn, server_project):
        projects_dao.set_weekly_report_config(
            all_scope(), server_conn, server_project.slug,
            enabled=True, day=3, time="08:30",
        )
        view = projects_dao.weekly_report_view(all_scope(), server_conn, server_project.slug)
        assert view["enabled"] is True
        assert view["day"] == 3 and view["day_label"] == "周三"
        assert view["time"] == "08:30"
        assert view["last_run_at"] == "" and view["last_error"] == ""

    def test_bad_values_rejected_chinese(self, server_conn, server_project):
        for kwargs in (
            {"enabled": True, "day": 0, "time": "08:00"},
            {"enabled": True, "day": 8, "time": "08:00"},
            {"enabled": True, "day": 1, "time": "25:00"},
            {"enabled": True, "day": 1, "time": "8 点"},
        ):
            with pytest.raises(ValueError) as excinfo:
                projects_dao.set_weekly_report_config(
                    all_scope(), server_conn, server_project.slug, **kwargs
                )
            assert "星期" in str(excinfo.value) or "时刻" in str(excinfo.value)
        # 库未被任何一次坏值污染（默认 0 / 1 / 08:00）
        row = _row(server_conn, server_project.slug)
        assert row["weekly_report_enabled"] == 0
        assert row["weekly_report_day"] == 1 and row["weekly_report_time"] == "08:00"

    def test_list_schedules_only_enabled_pairs(self, server_conn, server_project):
        assert projects_dao.list_weekly_report_schedules(all_scope(), server_conn) == []
        projects_dao.set_weekly_report_config(
            all_scope(), server_conn, server_project.slug, enabled=True, day=1, time="08:00"
        )
        rows = projects_dao.list_weekly_report_schedules(all_scope(), server_conn)
        assert [r["slug"] for r in rows] == [server_project.slug]
        assert rows[0]["weekly_report_day"] == 1
        projects_dao.set_weekly_report_config(
            all_scope(), server_conn, server_project.slug, enabled=False, day=1, time="08:00"
        )
        assert projects_dao.list_weekly_report_schedules(all_scope(), server_conn) == []

    def test_state_written_on_attempt(self, server_conn, server_project):
        """`run_at` 在尝试后总是写入（含失败），error 截断口径与采集共用。"""
        projects_dao.set_weekly_report_state(
            all_scope(), server_conn, server_project.slug,
            error="SMTP 发送失败：boom", now=datetime(2026, 1, 5, 8, 1),
        )
        view = projects_dao.weekly_report_view(all_scope(), server_conn, server_project.slug)
        assert view["last_run_at"].startswith("2026-01-05T08:01")
        assert "boom" in view["last_error"]


# ---------- AC2：due_weekly_reports 纯函数边界表 -----------------------------------


def _weekly_rows(**over):
    row = {
        "slug": "p1", "weekly_report_day": 1, "weekly_report_time": "08:00",
        "weekly_report_last_run_at": "",
    }
    row.update(over)
    return [row]


class TestDueWeeklyReports:
    def test_due_in_window(self):
        assert scheduler.due_weekly_reports(_weekly_rows(), MONDAY_0805) == ["p1"]

    def test_already_run_today_not_due(self):
        rows = _weekly_rows(weekly_report_last_run_at="2026-01-05T08:00:00+08:00")
        assert scheduler.due_weekly_reports(rows, MONDAY_0805) == []

    def test_wrong_day_not_due(self):
        assert scheduler.due_weekly_reports(
            _weekly_rows(weekly_report_day=2), MONDAY_0805
        ) == []

    def test_before_window_not_due(self):
        early = datetime(2026, 1, 5, 7, 55, 0).astimezone()
        assert scheduler.due_weekly_reports(_weekly_rows(), early) == []

    def test_window_boundaries(self):
        """窗口 = (scheduled, scheduled + GRACE]：右端点还账，过一秒不认。"""
        at_edge = datetime(2026, 1, 5, 8, 10, 0).astimezone()
        assert scheduler.due_weekly_reports(_weekly_rows(), at_edge) == ["p1"]
        past_edge = datetime(2026, 1, 5, 8, 10, 1).astimezone()
        assert scheduler.due_weekly_reports(_weekly_rows(), past_edge) == []

    def test_bad_config_rows_skipped(self):
        """坏配置按"这个项目跳过"（DAO 已挡，这里是纵深防御）。"""
        for row in (_weekly_rows(weekly_report_day="x"),
                    _weekly_rows(weekly_report_time="8 点")):
            assert scheduler.due_weekly_reports(row, MONDAY_0805) == []


# ---------- AC3 / AC4：run_weekly_reports 集成 -------------------------------------


class _FakeOutcome:
    def __init__(self, sent=True, reason=""):
        self.sent = sent
        self.reason = reason


class TestRunWeeklyReports:
    def _configure(self, server_conn, server_project):
        projects_dao.set_weekly_report_config(
            all_scope(), server_conn, server_project.slug, enabled=True, day=1, time="08:00"
        )

    def test_sends_once_and_records_state(self, server_conn, server_project, monkeypatch):
        self._configure(server_conn, server_project)
        sent: list[tuple[str, str, str]] = []

        def fake_send(slug, **kw):
            sent.append((slug, kw["filename"], kw["window_label"]))
            return _FakeOutcome(sent=True)

        monkeypatch.setattr(email_notify, "send_weekly_report_email", fake_send)
        runs = scheduler.run_weekly_reports(now=MONDAY_0805)
        assert len(runs) == 1 and runs[0].sent and runs[0].error == ""
        assert sent[0][0] == server_project.slug
        assert "_weekly_" in sent[0][1]           # 文件名带窗口周一（真实 resolve_week）
        assert "~" in sent[0][2]                  # 窗口标签形如 "2025-12-29 ~ 2026-01-04"
        view = projects_dao.weekly_report_view(all_scope(), server_conn, server_project.slug)
        assert view["last_run_at"] != "" and view["last_error"] == ""
        # 同日判重：第二次 tick 不再发送（AC3）
        assert scheduler.run_weekly_reports(now=MONDAY_0805) == []
        assert len(sent) == 1

    def test_failure_recorded_no_retry(self, server_conn, server_project, monkeypatch):
        """D2：失败写 last_error、run_at 仍写入；同日第二次 tick 不再调发送（AC4）。"""
        self._configure(server_conn, server_project)
        calls: list[str] = []

        def failing_send(slug, **kw):
            calls.append(slug)
            return _FakeOutcome(False, "SMTP 发送失败：boom")

        monkeypatch.setattr(email_notify, "send_weekly_report_email", failing_send)
        runs = scheduler.run_weekly_reports(now=MONDAY_0805)
        assert len(runs) == 1 and runs[0].sent is False and "boom" in runs[0].error
        view = projects_dao.weekly_report_view(all_scope(), server_conn, server_project.slug)
        assert "boom" in view["last_error"] and view["last_run_at"] != ""
        assert scheduler.run_weekly_reports(now=MONDAY_0805) == []
        assert len(calls) == 1

    def test_render_failure_isolated_per_project(self, server_conn, server_project, monkeypatch):
        """装配/渲染炸了 → 单项目 error，绝不抛出、绝不拖垮整轮（单项目隔离）。"""
        self._configure(server_conn, server_project)

        def boom_render(report):
            raise RuntimeError("模板丢失")

        monkeypatch.setattr(scheduler.xlsx_weekly, "render_weekly_workbook", boom_render)
        runs = scheduler.run_weekly_reports(now=MONDAY_0805)
        assert len(runs) == 1 and runs[0].sent is False
        assert "模板丢失" in runs[0].error


# ---------- AC5：附件结构 -----------------------------------------------------------

class _CapturingSMTP:
    """假 SMTP：记录 sendmail 的消息原文，供 MIME 结构断言。

    patch 的是**类**本身（`smtplib.SMTP(...)` 是调用，patch 实例会 TypeError）；
    每个用例先清 `attempts` 再 patch。
    """

    attempts: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    def login(self, *args):
        pass

    def sendmail(self, from_addr, to_addrs, msg):
        _CapturingSMTP.attempts.append(msg)

    def quit(self):
        pass


class _AlwaysFailSMTP(_CapturingSMTP):
    def sendmail(self, *args, **kwargs):
        raise ConnectionError("refused")


class TestAttachment:
    def _config(self):
        return email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["a@example.com"],
        )

    def test_attachment_wraps_in_mixed_with_rfc2231_filename(self, monkeypatch):
        _CapturingSMTP.attempts = []
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _CapturingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _CapturingSMTP)
        email_notify._send_via_smtp(
            self._config(), "【IIMS 周报】演示 · 2025-12-29 ~ 2026-01-04", "<p>body</p>",
            attachment=("演示_周报_2025-12-29.xlsx", b"XLSXBYTES"),
        )
        msg = message_from_string(_CapturingSMTP.attempts[0])
        assert msg.get_content_maintype() == "multipart"
        assert msg.get_content_subtype() == "mixed"
        kinds = [part.get_content_type() for part in msg.walk()]
        assert "text/html" in kinds
        assert "application/octet-stream" in kinds
        for part in msg.walk():
            if part.get_content_type() == "application/octet-stream":
                # RFC 2231 编码的中文文件名可无损还原
                assert part.get_filename() == "演示_周报_2025-12-29.xlsx"
                assert part.get_payload(decode=True) == b"XLSXBYTES"

    def test_no_attachment_keeps_alternative_shape(self, monkeypatch):
        """无附件路径（告警/测试邮件）消息结构不变——alternative，不套 mixed。"""
        _CapturingSMTP.attempts = []
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _CapturingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _CapturingSMTP)
        email_notify._send_via_smtp(self._config(), "s", "<p>b</p>")
        msg = message_from_string(_CapturingSMTP.attempts[0])
        assert msg.get_content_subtype() == "alternative"


# ---------- AC6：send_weekly_report_email 失败分支 ----------------------------------


class TestSendWeeklyReportEmail:
    def _configure_smtp(self, server_conn, server_project):
        from iims_server.core import secrets as core_secrets

        core_secrets.write_key(paths.secret_key_file(), core_secrets.generate_key())
        projects_dao.set_smtp_config(
            all_scope(), server_conn, server_project.slug,
            host="smtp.example.com", port=465, user="u",
            password="p", from_addr="u@example.com", use_tls=True,
            recipients="ops@example.com",
        )

    def test_no_smtp_config_reason(self, server_conn, server_project):
        outcome = email_notify.send_weekly_report_email(
            server_project.slug, conn=server_conn,
            filename="x.xlsx", content=b"1", window_label="2025-12-29 ~ 2026-01-04",
        )
        assert outcome.sent is False and "SMTP" in outcome.reason

    def test_success_with_subject_and_attachment(self, server_conn, server_project, monkeypatch):
        self._configure_smtp(server_conn, server_project)
        _CapturingSMTP.attempts = []
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _CapturingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _CapturingSMTP)
        outcome = email_notify.send_weekly_report_email(
            server_project.slug, conn=server_conn,
            filename="x.xlsx", content=b"1", window_label="2025-12-29 ~ 2026-01-04",
        )
        assert outcome.sent is True
        msg = message_from_string(_CapturingSMTP.attempts[0])
        subject = str(make_header(decode_header(msg["Subject"])))  # RFC 2047 解码
        assert "周报" in subject and "2025-12-29" in subject
        assert any(p.get_content_type() == "application/octet-stream" for p in msg.walk())

    def test_smtp_error_no_raise(self, server_conn, server_project, monkeypatch):
        """SMTP 抛异常 → outcome(sent=False)，绝不抛出（调度 tick 全兜底的前置）。"""
        self._configure_smtp(server_conn, server_project)
        monkeypatch.setattr(email_notify.smtplib, "SMTP", _AlwaysFailSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _AlwaysFailSMTP)
        outcome = email_notify.send_weekly_report_email(
            server_project.slug, conn=server_conn,
            filename="x.xlsx", content=b"1", window_label="w",
        )
        assert outcome.sent is False and "SMTP 发送失败" in outcome.reason


# ---------- AC7 / AC8：路由与页面 ---------------------------------------------------


def _create_project() -> str:
    conn = db.connect(paths.db_file())
    project = projects_dao.create(all_scope(), conn, name="周报演示项目")
    conn.close()
    return project.slug


def _extract_csrf(html: str) -> str:
    for line in html.splitlines():
        if 'name="csrf_token"' in line:
            return line.split('value="')[1].split('"')[0]
    return ""


class TestWeeklyScheduleWeb:
    def _post(self, server_client, slug, token=None, **overrides):
        data = {"weekly_enabled": "1", "weekly_day": "3", "weekly_time": "08:30"}
        if token is not None:
            data["csrf_token"] = token
        data.update(overrides)
        return server_client.post(
            f"/projects/{slug}/weekly-report/schedule", data=data, follow_redirects=False
        )

    def test_monitoring_page_renders_form_with_csrf(
        self, server_client, server_admin, login
    ):
        slug = _create_project()
        login("root", "RootSecret123")
        html = server_client.get(f"/projects/{slug}/monitoring").text
        assert "到点自动邮件发送周报" in html
        assert "还没发过" in html
        # 本表单的 csrf 非空（宏教训：漏传实参渲染成空串，提交换来 400）
        section = html.split("weekly-report/schedule", 1)[1]
        token_line = next(
            ln for ln in section.splitlines() if 'name="csrf_token"' in ln
        )
        assert 'value=""' not in token_line

    def test_save_roundtrip_audit_and_message(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        token = _extract_csrf(server_client.get(f"/projects/{slug}/monitoring").text)
        resp = self._post(server_client, slug, token)
        assert resp.status_code in (301, 302, 303)
        assert "weekly=ok" in resp.headers["location"]
        conn = db.connect(paths.db_file())
        view = projects_dao.weekly_report_view(all_scope(), conn, slug)
        assert view["enabled"] and view["day"] == 3 and view["time"] == "08:30"
        audits = conn.execute(
            "SELECT action FROM audit_log WHERE action='set_weekly_report_schedule'"
        ).fetchall()
        conn.close()
        assert len(audits) == 1
        html = server_client.get(f"/projects/{slug}/monitoring?weekly=ok").text
        assert "周报邮件计划已保存" in html

    def test_invalid_time_rejected_no_write(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        token = _extract_csrf(server_client.get(f"/projects/{slug}/monitoring").text)
        resp = self._post(server_client, slug, token, weekly_time="25:99")
        assert resp.status_code == 200
        assert "时刻格式" in resp.text
        conn = db.connect(paths.db_file())
        row = conn.execute(
            "SELECT weekly_report_enabled FROM project WHERE slug=?", (slug,)
        ).fetchone()
        conn.close()
        assert row["weekly_report_enabled"] == 0

    def test_bad_day_rejected(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        token = _extract_csrf(server_client.get(f"/projects/{slug}/monitoring").text)
        resp = self._post(server_client, slug, token, weekly_day="9")
        assert resp.status_code == 200
        assert "星期必须" in resp.text

    def test_missing_csrf_rejected(self, server_client, server_admin, login):
        slug = _create_project()
        login("root", "RootSecret123")
        resp = self._post(server_client, slug, token=None)
        assert resp.status_code == 400
