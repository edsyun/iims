# tests/test_server_self_check.py
"""服务端自监控（迁移 0028，设计 docs/designs/2026-11-13-server-self-monitoring-design.md）。

覆盖：findings 边界表（AC1）、抑制与发送失败重试（AC2）、webhook 未配置降级（AC3）、
retention 失败落库/成功清空（AC4）、CLI（AC5）、恢复清理与状态表语义。全部离线
（假 send 捕获；不连真 webhook）。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from iims_server import cli, db, paths, retention, scheduler, self_check  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

WEBHOOK = "https://open.feishu.cn/hook/self-check-test"
NOW = datetime.now().astimezone()


def _findings(server_conn, server_project, *, now=None):
    # 默认取**运行时**时钟（不是模块导入时刻的 NOW）：`set_schedule_state` 等不传 now
    # 时写的是真实运行时间，`_within` 的上界是 `at <= now`——全量套件里模块导入与
    # 用例执行可能差几分钟，固化 NOW 会让"刚写入"被判成"来自未来"而漏报。
    return self_check.collect_findings(server_conn, now or datetime.now().astimezone())


def _enable_schedule(server_conn, server_project):
    """C1 的前置：项目必须**开了调度**，采集失败才是自监控关心的事实。"""
    projects_dao.set_schedule_config(
        all_scope(), server_conn, server_project.slug, enabled=True, time="02:00"
    )


def _keys(findings):
    return {f.key for f in findings}


# ---------- AC1：findings 边界表 ---------------------------------------------------


class TestCollectFindings:
    def test_all_healthy_no_findings(self, server_conn, server_project):
        assert _findings(server_conn, server_project) == []

    def test_collect_fail_within_window(self, server_conn, server_project):
        _enable_schedule(server_conn, server_project)
        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug,
            ok=0, failed=2, error="SSH 连不上",
        )
        findings = _findings(server_conn, server_project)
        assert _keys(findings) == {f"collect_fail:{server_project.slug}"}
        assert "SSH 连不上" in findings[0].message and "监控页" in findings[0].message

    def test_collect_ok_not_reported(self, server_conn, server_project):
        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug, ok=3, failed=0, error=""
        )
        assert _findings(server_conn, server_project) == []

    def test_collect_fail_outside_window_not_reported(self, server_conn, server_project):
        """30h 前的失败：超过 25h 观察窗口，不再打扰（每日任务跨过一天）。"""
        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug,
            ok=0, failed=1, error="旧失败",
            now=NOW - timedelta(hours=30),
        )
        assert _findings(server_conn, server_project) == []

    def test_collect_disabled_not_reported(self, server_conn, server_project):
        projects_dao.set_schedule_state(  # 刻意不启用调度
            all_scope(), server_conn, server_project.slug,
            ok=0, failed=1, error="失败",
        )
        # set_schedule_state 不动 enabled；默认项目没开调度 → 不报
        assert _findings(server_conn, server_project) == []

    def test_inspect_fail_reported(self, server_conn, server_project):
        projects_dao.set_inspect_state(
            all_scope(), server_conn, server_project.slug,
            run_at=NOW - timedelta(minutes=5), error="巡检执行器正忙",
        )
        findings = _findings(server_conn, server_project)
        assert _keys(findings) == {f"inspect_fail:{server_project.slug}"}

    def test_weekly_fail_reported_with_7d_window(self, server_conn, server_project):
        projects_dao.set_weekly_report_state(
            all_scope(), server_conn, server_project.slug,
            error="SMTP 发送失败：boom", now=NOW - timedelta(days=2),
        )
        assert _keys(_findings(server_conn, server_project)) == {
            f"weekly_fail:{server_project.slug}"
        }
        # 8 天前的失败：出窗（下周重试时会被新状态覆盖）
        projects_dao.set_weekly_report_state(
            all_scope(), server_conn, server_project.slug,
            error="旧失败", now=NOW - timedelta(days=8),
        )
        assert _findings(server_conn, server_project) == []

    def test_retention_error_reported_then_cleared(self, server_conn, server_project):
        self_check.set_state(server_conn, "retention_error", "database is locked")
        assert _keys(_findings(server_conn, server_project)) == {"retention_error"}
        self_check.set_state(server_conn, "retention_error", "")
        assert _findings(server_conn, server_project) == []

    def test_alert_email_errors_counted(self, server_conn, server_project):
        from iims_server.dao import alert_records

        alert_records.create_record(
            all_scope(), server_conn, server_project.slug, "10.0.0.1", "disk_usage",
            value=95.0, threshold=90.0, level="critical",
            notified=False, notify_error="SMTP 发送失败：timeout",
        )
        assert _keys(_findings(server_conn, server_project)) == {"alert_email_error"}


# ---------- AC2 / AC3：run_self_check 抑制与降级 ------------------------------------


class _Recorder:
    def __init__(self, fail=False):
        self.calls: list[str] = []
        self.fail = fail

    def __call__(self, webhook, text):
        self.calls.append(text)
        if self.fail:
            raise ConnectionError("refused")


class TestRunSelfCheck:
    def _configure_collect_fail(self, server_conn, server_project):
        _enable_schedule(server_conn, server_project)
        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug,
            ok=0, failed=1, error="SSH 连不上",
        )

    def test_notifies_and_persists(self, server_conn, server_project, monkeypatch):
        self._configure_collect_fail(server_conn, server_project)
        monkeypatch.setenv(self_check.WEBHOOK_ENV, WEBHOOK)
        recorder = _Recorder()
        result = self_check.run_self_check(send=recorder)
        assert result == {
            "findings": 1, "notified": 1, "suppressed": 0, "webhook_configured": True,
        }
        assert "定时采集失败" in recorder.calls[0]
        row = self_check.get_state(server_conn, f"collect_fail:{server_project.slug}")
        assert row["value_text"] and row["notified_at"]

    def test_suppressed_within_window(self, server_conn, server_project, monkeypatch):
        self._configure_collect_fail(server_conn, server_project)
        monkeypatch.setenv(self_check.WEBHOOK_ENV, WEBHOOK)
        recorder = _Recorder()
        self_check.run_self_check(send=recorder)
        result = self_check.run_self_check(
            send=recorder, now=NOW + timedelta(hours=1)
        )
        assert result["suppressed"] == 1 and result["notified"] == 0
        assert len(recorder.calls) == 1  # 同 key 12h 只发一次

    def test_send_failure_retries_next_round(self, server_conn, server_project, monkeypatch):
        """发送失败不写 notified_at（F-04 口径）：下一轮照常重试。"""
        self._configure_collect_fail(server_conn, server_project)
        monkeypatch.setenv(self_check.WEBHOOK_ENV, WEBHOOK)
        failing = _Recorder(fail=True)
        result = self_check.run_self_check(send=failing)
        assert result["notified"] == 0
        ok = _Recorder()
        result2 = self_check.run_self_check(send=ok)
        assert result2["notified"] == 1  # 修复后下一轮补发成功

    def test_no_webhook_degrades_to_record_only(self, server_conn, server_project, monkeypatch):
        """未配置 webhook：只落库、零异常（AC3 降级语义）。"""
        monkeypatch.delenv(self_check.WEBHOOK_ENV, raising=False)
        self._configure_collect_fail(server_conn, server_project)
        recorder = _Recorder()
        result = self_check.run_self_check(send=recorder)
        assert result["findings"] == 1 and result["notified"] == 0
        assert result["webhook_configured"] is False
        assert recorder.calls == []
        row = self_check.get_state(server_conn, f"collect_fail:{server_project.slug}")
        assert row["value_text"] and not row["notified_at"]

    def test_recovered_keys_are_cleared(self, server_conn, server_project):
        """本轮不再出现的键：value 清空（状态语义 =「当前未恢复」），抑制记录保留。

        用 `collect_fail:<slug>`（C1 只从 project 表读，手工 set 的 system_health 行
        不会反过来产生 finding）验证"已恢复 → 清空"；`retention_error` 是 C4 的
        数据源本身，set 它必然产生 finding，不能用来验证清空。
        """
        key = f"collect_fail:{server_project.slug}"
        conn = db.connect(paths.db_file())
        try:
            self_check.set_state(conn, key, "旧的失败")
        finally:
            conn.close()
        result = self_check.run_self_check()
        assert result["findings"] == 0
        row = self_check.get_state(server_conn, key)
        assert row["value_text"] == "" and row["value_at"] == ""

    def test_recovered_cleared_while_another_still_failing(
        self, server_conn, server_project, monkeypatch
    ):
        """混合场景：别的异常仍在时，已恢复的键同样要清空（抑制记录保留）。

        "有 finding 就整表不清"会让恢复的项目一直挂着旧摘要——状态表语义是
        「当前未恢复」，不是「历史上失败过」。
        """
        self._configure_collect_fail(server_conn, server_project)
        self_check.set_state(server_conn, "retention_error", "WAL 下大 DELETE 长锁")
        monkeypatch.setenv(self_check.WEBHOOK_ENV, WEBHOOK)
        recorder = _Recorder()
        assert self_check.run_self_check(send=recorder)["findings"] == 2

        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug, ok=3, failed=0, error="",
        )
        assert self_check.run_self_check(send=recorder)["findings"] == 1
        recovered = self_check.get_state(server_conn, f"collect_fail:{server_project.slug}")
        assert recovered["value_text"] == "" and recovered["value_at"] == ""
        assert recovered["notified_at"]
        assert "WAL" in self_check.get_state(server_conn, "retention_error")["value_text"]


# ---------- AC4：_retention_tick 写状态 ---------------------------------------------


class TestRetentionTickWritesState:
    def test_failure_recorded(self, server_conn, monkeypatch):
        def boom():
            raise RuntimeError("WAL 下大 DELETE 长锁")

        monkeypatch.setattr(retention, "run_retention_cleanup", boom)
        scheduler._retention_tick()
        row = self_check.get_state(server_conn, "retention_error")
        assert row is not None and "WAL" in row["value_text"]

    def test_success_clears(self, server_conn, monkeypatch):
        self_check.set_state(server_conn, "retention_error", "旧失败")
        monkeypatch.setattr(retention, "run_retention_cleanup", lambda: {"t": 0})
        scheduler._retention_tick()
        row = self_check.get_state(server_conn, "retention_error")
        assert row["value_text"] == ""


# ---------- AC5：CLI ----------------------------------------------------------------


class TestCliSelfCheck:
    def test_healthy_exit_0(self, server_conn, capsys):
        assert cli.main(["self-check"]) == 0
        assert "全部检查项正常" in capsys.readouterr().out

    def test_findings_exit_1(self, server_conn, server_project, capsys):
        projects_dao.set_schedule_config(
            all_scope(), server_conn, server_project.slug, enabled=True, time="02:00"
        )
        projects_dao.set_schedule_state(
            all_scope(), server_conn, server_project.slug,
            ok=0, failed=1, error="SSH 连不上",
        )
        assert cli.main(["self-check"]) == 1
        out = capsys.readouterr().out
        assert "定时采集失败" in out

    def test_notify_without_webhook_fails(self, server_conn, monkeypatch, capsys):
        monkeypatch.delenv(self_check.WEBHOOK_ENV, raising=False)
        assert cli.main(["self-check", "--notify"]) == 1
        assert "未配置" in capsys.readouterr().err

    def test_notify_with_webhook_sends(self, server_conn, monkeypatch, capsys):
        monkeypatch.setenv(self_check.WEBHOOK_ENV, WEBHOOK)
        recorder = _Recorder()
        monkeypatch.setattr(self_check, "_send_feishu", recorder)
        assert cli.main(["self-check", "--notify"]) == 0
        assert "测试消息" in recorder.calls[0]
