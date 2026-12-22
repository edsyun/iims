# tests/test_server_alert_fixes.py
"""F-01~F-04 缺陷修复的回归测试（2026-11-05，静态审查缺陷候选的动态验证）。

- F-01：告警引擎不再对每个 trigger 发轮次级邮件（双重发送）；
- F-02：告警邮件 SMTP 失败重试 3 次、间隔 5 分钟；测试邮件不重试；
- F-03：告警引擎接入 `send_threshold_alert_email`（A6 模板）；
- F-04：抑制判定只认触达成功（notified=1）的记录。

约束（AGENTS.md §2）：不连真实 SMTP、不发真实网络请求——全部 monkeypatch 发送函数。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest

pytest.importorskip("fastapi")

from iims_server import alert_engine, email_notify, paths, wecom_notify  # noqa: E402
from iims_server.core import secrets as core_secrets  # noqa: E402
from iims_server.dao import alert_records as records_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402


# ---------- F-04：抑制判定只认触达成功的记录 ----------


class TestSuppressionRequiresNotified:
    """is_suppressed：notified=0 的失败记录不进入抑制窗口。"""

    def _create(
        self, conn: sqlite3.Connection, slug: str, *, notified: bool, hours_ago: float
    ):
        records_dao.create_record(
            all_scope(), conn, slug, "10.0.0.1", "disk_usage",
            value=95.0, threshold=90.0, level="critical",
            notified=notified,
            now=datetime.now() - timedelta(hours=hours_ago),
        )

    def test_failed_notification_does_not_suppress(self, server_conn, server_project):
        self._create(server_conn, server_project.slug, notified=False, hours_ago=1)
        suppressed, _ = records_dao.is_suppressed(
            all_scope(), server_conn, server_project.slug, "10.0.0.1", "disk_usage", "critical"
        )
        assert suppressed is False  # F-04：首封没送达 → 不抑制，允许再次通知

    def test_successful_notification_suppresses(self, server_conn, server_project):
        self._create(server_conn, server_project.slug, notified=True, hours_ago=1)
        suppressed, reason = records_dao.is_suppressed(
            all_scope(), server_conn, server_project.slug, "10.0.0.1", "disk_usage", "critical"
        )
        assert suppressed is True
        assert "抑制" in reason

    def test_suppression_window_still_12h(self, server_conn, server_project):
        self._create(server_conn, server_project.slug, notified=True, hours_ago=13)
        suppressed, _ = records_dao.is_suppressed(
            all_scope(), server_conn, server_project.slug, "10.0.0.1", "disk_usage", "critical"
        )
        assert suppressed is False  # 窗口外不抑制


# ---------- F-01/F-03：告警引擎发阈值邮件、不发轮次级邮件 ----------


class TestAlertEngineEmail:
    """process_alerts_for_run：每 trigger 一封 A6 阈值邮件；无轮次级邮件。"""

    @staticmethod
    def _hosts_data() -> dict:
        return {
            "hosts": [
                {
                    "ip": "10.0.0.1",
                    "type": "应用服务器",
                    "environment": "腾讯云",
                    "summary": {"disk_usage": 95.0, "memory_usage": 50.0},
                }
            ]
        }

    def test_threshold_email_per_trigger(self, server_conn, server_project, monkeypatch):
        calls: list[dict] = []

        def _fake_threshold_email(slug, *, conn, level, object_name, metric_name,
                                  current_value, threshold_value, trigger_time, **kw):
            calls.append({
                "slug": slug, "level": level, "object": object_name,
                "metric": metric_name, "value": current_value, "threshold": threshold_value,
            })
            return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

        monkeypatch.setattr(email_notify, "send_threshold_alert_email", _fake_threshold_email)
        # F-01 回归：轮次级邮件与飞书入口绝不被告警引擎调用
        _sentinel = object()

        def _must_not_call(*args, **kwargs):  # pragma: no cover - 触发即测试失败
            raise AssertionError("告警引擎不得调用 notify.run_completed（轮次级通知归 executor._notify）")

        monkeypatch.setattr(alert_engine, "email_notify", email_notify)
        from iims_server import notify as notify_mod
        monkeypatch.setattr(notify_mod, "run_completed", _must_not_call)

        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None, hosts_data=self._hosts_data()
        )
        assert result["triggered"] == 1  # 只有 disk_usage 超阈值
        assert result["notified"] == 1
        assert len(calls) == 1
        assert calls[0]["metric"] == "磁盘使用率"  # F-03：A6 模板用中文指标名
        assert calls[0]["level"] == "critical"

    def test_no_duplicate_email_for_multiple_triggers(
        self, server_conn, server_project, monkeypatch
    ):
        """两台主机各超一个指标 = 2 封（每问题一封），而不是 N² 或 N+1 封。"""
        sent: list[str] = []

        def _fake_threshold_email(slug, *, conn, object_name, metric_name, **kw):
            sent.append(f"{object_name}/{metric_name}")
            return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

        monkeypatch.setattr(email_notify, "send_threshold_alert_email", _fake_threshold_email)
        hosts = {
            "hosts": [
                {"ip": "10.0.0.1", "summary": {"disk_usage": 95.0}},
                {"ip": "10.0.0.2", "summary": {"disk_usage": 96.0}},
            ]
        }
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None, hosts_data=hosts
        )
        assert result["triggered"] == 2
        assert len(sent) == 2  # 每个新问题恰好一封

    def test_email_failure_still_records_alert(
        self, server_conn, server_project, monkeypatch
    ):
        """发送失败也要落告警记录（notified=0）——用户能看到告警，且 F-04 保证不抑制后续。"""

        def _fake_fail(slug, *, conn, **kw):
            return email_notify.EmailNotifyOutcome(sent=False, reason="SMTP 发送失败：连接超时")

        monkeypatch.setattr(email_notify, "send_threshold_alert_email", _fake_fail)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None, hosts_data=self._hosts_data()
        )
        assert result["triggered"] == 1
        assert result["notified"] == 0
        rows = server_conn.execute(
            "SELECT notified, notify_error, suppressed FROM alert_records"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["notified"] == 0
        assert "SMTP" in rows[0]["notify_error"]

    def test_wecom_threshold_dispatch_aggregates_and_persists_suppression(
        self, server_conn, server_project, monkeypatch,
    ):
        slug = server_project.slug
        webhook = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key"
        master_key = core_secrets.generate_key()
        core_secrets.write_key(paths.secret_key_file(), master_key)
        projects_dao.set_wecom_webhook_enc(all_scope(), server_conn, slug, webhook)
        monkeypatch.setenv("IIMS_BASE_URL", "https://iims.example/iims")
        calls = []

        class Reply:
            status_code = 200

            def json(self):
                return {"errcode": 0}

        def fake_post(url, *, json, **kwargs):
            calls.append((url, json))
            return Reply()

        monkeypatch.setattr(wecom_notify.requests, "post", fake_post)
        monkeypatch.setattr(
            email_notify, "send_threshold_alert_email",
            lambda *args, **kwargs: email_notify.EmailNotifyOutcome(sent=True),
        )
        hosts = {"hosts": [
            {"ip": "10.0.0.1", "summary": {"disk_usage": 75.0}},
            {"ip": "10.0.0.2", "summary": {"disk_usage": 95.0}},
        ]}
        first = alert_engine.process_alerts_for_run(server_conn, slug, run_id=None, hosts_data=hosts)
        assert first["triggered"] == first["notified"] == 2
        assert len(calls) == 1
        url, payload = calls[0]
        assert url == webhook and payload["msgtype"] == "markdown"
        text = payload["markdown"]["content"]
        assert "阈值告警｜2 条新增" in text
        assert text.index("10.0.0.2") < text.index("10.0.0.1")
        assert f"https://iims.example/iims/projects/{slug}/alerts" in text
        channels = server_conn.execute("SELECT notify_channel FROM alert_records").fetchall()
        assert [row["notify_channel"] for row in channels] == ["email,wecom", "email,wecom"]

        second = alert_engine.process_alerts_for_run(server_conn, slug, run_id=None, hosts_data=hosts)
        assert second["suppressed"] == 2 and len(calls) == 1

    def test_suppressed_trigger_skips_email(
        self, server_conn, server_project, monkeypatch
    ):
        """窗口内已有触达成功的同类告警 → 抑制本次、不发邮件。"""
        records_dao.create_record(
            all_scope(), server_conn, server_project.slug, "10.0.0.1", "disk_usage",
            value=95.0, threshold=90.0, level="critical",
            notified=True, now=datetime.now() - timedelta(hours=1),
        )
        sent: list[str] = []
        monkeypatch.setattr(
            email_notify, "send_threshold_alert_email",
            lambda slug, *, conn, **kw: sent.append(slug)
            or email_notify.EmailNotifyOutcome(sent=True, reason="已发送"),
        )
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None, hosts_data=self._hosts_data()
        )
        assert result["suppressed"] == 1
        assert result["triggered"] == 1
        assert sent == []  # 抑制的告警不发邮件


# ---------- 8.4 适配：DB 侧告警检测（主从延迟，设计 §5） ----------


class TestDbReplicationLagAlerts:
    """check_db_alerts / process_alerts_for_run 的 DB 检测通道。

    数据源是 DbCheck.prometheus_metrics（与时序同源）；线程断不走这里
    （已由轮次 verdict→轮次异常通知链路负责），只查延迟数值。
    """

    @staticmethod
    def _db_report(*lags: float | None):
        from datetime import datetime

        from iims_server.core.db_models import DbCheck, DbInstance, DbInspectionReport

        checks = []
        for index, lag in enumerate(lags):
            instance = DbInstance(
                name=f"从库-{index}", kind="mysql",
                host=f"10.0.0.{8 + index}", port=3306, timeout_seconds=5.0,
            )
            prometheus = {}
            if lag is not None:
                prometheus["mysql_slave_status_seconds_behind_master"] = str(lag)
            checks.append(DbCheck(instance=instance, verdict="ok", prometheus_metrics=prometheus))
        return DbInspectionReport(started_at=datetime.now(), checks=checks)

    @staticmethod
    def _capture_email(monkeypatch) -> list[dict]:
        calls: list[dict] = []

        def _fake(slug, *, conn, level, object_name, metric_name,
                  current_value, threshold_value, trigger_time, **kw):
            calls.append({
                "level": level, "object": object_name, "metric": metric_name,
                "value": current_value, "threshold": threshold_value,
            })
            return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

        monkeypatch.setattr(email_notify, "send_threshold_alert_email", _fake)
        return calls

    def test_lag_warning_level_and_seconds_formatting(
        self, server_conn, server_project, monkeypatch
    ):
        """120s 落 warning 档（60/300）；邮件数值是秒文案而非百分比。"""
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._db_report(120.0),
        )
        assert result["triggered"] == 1
        assert result["notified"] == 1
        assert calls[0]["level"] == "warning"
        assert calls[0]["object"] == "10.0.0.8:3306"  # host:port——同主机多实例抑制键不互吞
        assert calls[0]["metric"] == "主从延迟（秒）"
        assert calls[0]["value"] == "120s"
        assert calls[0]["threshold"] == "60s"
        row = server_conn.execute(
            "SELECT ip, metric, value, threshold, level FROM alert_records"
        ).fetchone()
        assert row["ip"] == "10.0.0.8:3306"
        assert row["metric"] == "db_replication_lag"
        assert row["level"] == "warning"

    def test_lag_at_critical_threshold(self, server_conn, server_project, monkeypatch):
        """300s ≥ critical 阈值 → 只报最高级别（一档一条）。"""
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._db_report(300.0),
        )
        assert result["triggered"] == 1
        assert calls[0]["level"] == "critical"

    def test_lag_below_threshold_no_trigger(self, server_conn, server_project, monkeypatch):
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._db_report(30.0),
        )
        assert result["triggered"] == 0
        assert calls == []

    def test_missing_metric_skipped_but_checked_counts(
        self, server_conn, server_project, monkeypatch
    ):
        """拿不到的指标不检测；checked = 主机数 + DB 实例数。"""
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": [{"ip": "10.0.0.1", "summary": {"disk_usage": 50.0}}]},
            db_report=self._db_report(None),
        )
        assert result["triggered"] == 0
        assert result["checked"] == 2  # 1 主机 + 1 DB 实例
        assert calls == []

    def test_lag_suppressed_within_window(self, server_conn, server_project, monkeypatch):
        """窗口内已有触达成功的同类告警（同 scope+ip+metric+level）→ 抑制。"""
        records_dao.create_record(
            all_scope(), server_conn, server_project.slug,
            "10.0.0.8:3306", "db_replication_lag",
            value=120.0, threshold=60.0, level="warning",
            notified=True, now=datetime.now() - timedelta(hours=1),
        )
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._db_report(120.0),
        )
        assert result["suppressed"] == 1
        assert calls == []

    def test_other_host_same_metric_not_suppressed(
        self, server_conn, server_project, monkeypatch
    ):
        """host:port 进抑制键：另一台实例的同档告警不吞。

        三实例报告：10.0.0.8（命中窗口被抑制）、10.0.0.9（无指标跳过）、
        10.0.0.10（新对象，正常触发发邮件）。
        """
        records_dao.create_record(
            all_scope(), server_conn, server_project.slug,
            "10.0.0.8:3306", "db_replication_lag",
            value=120.0, threshold=60.0, level="warning",
            notified=True, now=datetime.now() - timedelta(hours=1),
        )
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._db_report(120.0, None, 150.0),
        )
        assert result["triggered"] == 2      # 10.0.0.8 与 10.0.0.10 各触发一次
        assert result["suppressed"] == 1     # 只有同 host:port 的那条被吞
        assert len(calls) == 1
        assert calls[0]["object"] == "10.0.0.10:3306"


class TestSlowSqlCountAlerts:
    """慢 SQL 接入告警引擎（2026-11-10）。

    值从 `DbCheck.slow_queries` 现算，MySQL / Doris 共用一条规则；
    最隐蔽的坑是漏登记 `DEFAULT_THRESHOLDS` 会让 `get_threshold` 静默返回 80.0。
    """

    @staticmethod
    def _report(*counts: int, kinds: tuple[str, ...] = (), max_ms: float = 4200.0):
        from datetime import datetime

        from iims_server.core.db_models import (
            DbCheck, DbInstance, DbInspectionReport, SlowSqlEntry,
        )

        checks = []
        for index, count in enumerate(counts):
            kind = kinds[index] if kinds else "doris"
            instance = DbInstance(
                name=f"DB-{index}", kind=kind,
                host=f"203.0.113.{10 + index}", port=9030 if kind == "doris" else 3306,
                timeout_seconds=5.0,
            )
            entries = [
                SlowSqlEntry(sql_template=f"SELECT slow_{i}", max_ms=max_ms + i)
                for i in range(count)
            ]
            checks.append(
                DbCheck(instance=instance, verdict="ok", slow_queries=entries)
            )
        return DbInspectionReport(started_at=datetime.now(), checks=checks)

    @staticmethod
    def _capture_email(monkeypatch) -> list[dict]:
        """捕获两种邮件：慢 SQL 走聚合（一封多维）、其余指标走单封。"""
        calls: list[dict] = []

        def _fake(slug, *, conn, level, object_name, metric_name,
                  current_value, threshold_value, trigger_time, **kw):
            calls.append({
                "kind": "single", "level": level, "object": object_name,
                "metric": metric_name, "value": current_value,
                "threshold": threshold_value,
            })
            return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

        def _fake_grouped(slug, *, conn, level, object_name, items,
                          trigger_time, **kw):
            calls.append({
                "kind": "grouped", "level": level, "object": object_name,
                "items": [dict(item) for item in items],
            })
            return email_notify.EmailNotifyOutcome(sent=True, reason="已发送")

        monkeypatch.setattr(email_notify, "send_threshold_alert_email", _fake)
        monkeypatch.setattr(email_notify, "send_slow_sql_grouped_email", _fake_grouped)
        return calls

    def test_default_thresholds_are_registered_not_silent_80(self, server_conn,
                                                              server_project):
        """漏登记会让 get_threshold 静默回落 80.0 → 慢 SQL 永不告警。"""
        from iims_server.dao import alert_rules

        scope = all_scope()
        assert alert_rules.get_threshold(
            scope, server_conn, server_project.slug, "slow_sql_count", "warning"
        ) == 5.0
        assert alert_rules.get_threshold(
            scope, server_conn, server_project.slug, "slow_sql_count", "critical"
        ) == 10.0
        assert alert_rules.METRIC_LABELS["slow_sql_count"]
        assert "slow_sql_count" in alert_rules.METRIC_MAX_THRESHOLDS

    def test_six_entries_trigger_warning_with_count_unit(
        self, server_conn, server_project, monkeypatch
    ):
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._report(6),
        )
        # 2026-12-08 三维告警：4200ms 也命中严重度档，同实例合并为一封
        assert result["triggered"] == 2
        assert len(calls) == 1
        grouped = calls[0]
        assert grouped["kind"] == "grouped"
        assert grouped["level"] == "warning"
        assert {item["metric"] for item in grouped["items"]} == {
            "慢 SQL 条数（本轮明细）",
            "慢 SQL 最慢耗时（毫秒；MySQL 取本轮新增峰值）",
        }
        assert "6 条" in {item["value"] for item in grouped["items"]}

    def test_ten_entries_trigger_critical(self, server_conn, server_project,
                                          monkeypatch):
        calls = self._capture_email(monkeypatch)
        alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []}, db_report=self._report(10),
        )
        assert len(calls) == 1
        assert calls[0]["level"] == "critical"
        assert "10 条" in {item["threshold"] for item in calls[0]["items"]}

    def test_below_threshold_and_empty_entries_do_not_trigger(
        self, server_conn, server_project, monkeypatch
    ):
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            # 低耗时（400ms）+ 低于条数阈值，确保两个维度都不触发
            db_report=self._report(2, 0, max_ms=400.0),
        )
        assert result["triggered"] == 0
        assert calls == []

    def test_mysql_and_doris_share_one_rule(self, server_conn, server_project,
                                            monkeypatch):
        """两种库都产出 SlowSqlEntry，不应只覆盖 Doris。"""
        calls = self._capture_email(monkeypatch)
        result = alert_engine.process_alerts_for_run(
            server_conn, server_project.slug, run_id=None,
            hosts_data={"hosts": []},
            db_report=self._report(6, 6, kinds=("mysql", "doris")),
        )
        assert result["triggered"] == 4
        assert len(calls) == 2  # 每个实例一封聚合邮件
        assert {c["object"] for c in calls} == {
            "203.0.113.10:3306", "203.0.113.11:9030"
        }

    def test_rule_page_exposes_slow_sql_count(self):
        """规则页闭集合必须包含新指标，否则用户无法按项目自定义阈值。"""
        from iims_server.web.routes_alert_pages import _RULE_METRICS

        assert "slow_sql_count" in _RULE_METRICS


# ---------- F-02：告警邮件重试 ----------


class _FakeSmtpConnection:
    """假 SMTP 连接：login/sendmail/quit 全部空操作（绝不碰真实网络）。"""

    def login(self, user, password):
        return None

    def sendmail(self, from_addr, recipients, body):
        return None

    def quit(self):
        return None


class TestSmtpRetry:
    """_send_via_smtp 重试口径：3 次重试、间隔 5 分钟；测试邮件不重试。"""

    class _FlakyServer:
        """前 N 次抛异常、之后成功的假 SMTP 入口。

        伪装成 ``smtplib.SMTP``/``SMTP_SSL`` 的**类**（monkeypatch 替换的就是类）：
        每次实例化记一次尝试，失败次数未用完就抛连接异常，否则返回假连接。
        """

        def __init__(self, fail_times: int):
            self.fail_times = fail_times
            self.attempts: list[int] = []

        def __call__(self, host, port, timeout=30, **kwargs):
            # context=（审查 N1）随 kwargs 吞下：隐式 TLS 路径的构造器会带校验 context
            self.attempts.append(len(self.attempts) + 1)
            if len(self.attempts) <= self.fail_times:
                raise ConnectionError(f"模拟连接失败 #{len(self.attempts)}")
            return _FakeSmtpConnection()

    def _config(self) -> email_notify.SmtpConfig:
        return email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=False, recipients=["a@example.com"],
        )

    def test_retry_then_success(self, monkeypatch):
        server = self._FlakyServer(fail_times=2)  # 前 2 次失败，第 3 次成功
        monkeypatch.setattr(email_notify.smtplib, "SMTP", server)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", server)
        sleeps: list[int] = []
        monkeypatch.setattr(email_notify.time, "sleep", sleeps.append)

        email_notify._send_via_smtp(
            self._config(), "subject", "<p>body</p>", retries=email_notify.SMTP_RETRY_ATTEMPTS
        )
        assert len(server.attempts) == 3
        assert sleeps == [300, 300]  # 每次失败后等 5 分钟

    def test_retry_exhausted_raises_last_error(self, monkeypatch):
        server = self._FlakyServer(fail_times=99)  # 一直失败
        monkeypatch.setattr(email_notify.smtplib, "SMTP", server)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", server)
        sleeps: list[int] = []
        monkeypatch.setattr(email_notify.time, "sleep", sleeps.append)

        with pytest.raises(ConnectionError):
            email_notify._send_via_smtp(
                self._config(), "subject", "<p>body</p>", retries=email_notify.SMTP_RETRY_ATTEMPTS
            )
        # 首发 + 3 次重试 = 4 次尝试；3 次间隔
        assert len(server.attempts) == 1 + email_notify.SMTP_RETRY_ATTEMPTS
        assert sleeps == [300, 300, 300]

    def test_alert_email_uses_retry(self, server_conn, server_project, monkeypatch):
        """send_threshold_alert_email 走重试路径；首试即成功时不 sleep。"""
        server = self._FlakyServer(fail_times=0)
        monkeypatch.setattr(email_notify.smtplib, "SMTP", server)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", server)
        sleeps: list[int] = []
        monkeypatch.setattr(email_notify.time, "sleep", sleeps.append)

        # 配置项目 SMTP（明文口令经 set_smtp 加密入库）
        from iims_server.core import secrets as core_secrets
        from iims_server import paths
        from iims_server.dao import projects as projects_dao

        key = core_secrets.generate_key()
        core_secrets.write_key(paths.secret_key_file(), key)
        projects_dao.set_smtp_config(
            all_scope(), server_conn, server_project.slug,
            host="smtp.example.com", port=465, user="u",
            password="p", from_addr="u@example.com", use_tls=True,
            recipients="a@example.com",
        )
        outcome = email_notify.send_threshold_alert_email(
            server_project.slug, conn=server_conn, level="critical",
            object_name="10.0.0.1", metric_name="磁盘使用率",
            current_value="95.0%", threshold_value="90.0%",
            trigger_time="2026-11-05T10:00:00",
        )
        assert outcome.sent is True
        assert len(server.attempts) == 1
        assert sleeps == []

    def test_implicit_tls_connection_gets_verifying_context(self, monkeypatch):
        """审查 N1（项目级同步修复）：465 隐式 TLS 的构造器必须收到校验型 SSL context。

        smtplib 的默认 context（``ssl._create_stdlib_context``）CERT_NONE 且不校验
        主机名——历史行为等于接受任意证书。改后不提供跳过校验的开关。
        """
        import ssl

        captured: dict = {}

        class _RecordingSMTP:
            def __init__(self, host, port, timeout=30, **kwargs):
                captured.update(kwargs)
                captured["cls_name"] = type(self).__name__

            def login(self, user, password):
                return None

            def sendmail(self, from_addr, recipients, body):
                return None

            def quit(self):
                return None

        monkeypatch.setattr(email_notify.smtplib, "SMTP", _RecordingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _RecordingSMTP)
        config = email_notify.SmtpConfig(
            host="smtp.example.com", port=465, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["a@example.com"],
        )
        email_notify._send_via_smtp(config, "subject", "<p>body</p>", retries=0)
        context = captured.get("context")
        assert isinstance(context, ssl.SSLContext), f"必须是真 SSLContext：{context!r}"
        assert context.check_hostname is True
        assert context.verify_mode == ssl.CERT_REQUIRED

    def test_starttls_upgrade_gets_verifying_context(self, monkeypatch):
        """审查 N1（项目级同步修复）：587 STARTTLS 升级必须显式传校验型 context。"""
        import ssl

        captured: dict = {}

        class _RecordingSMTP:
            def __init__(self, host, port, timeout=30, **kwargs):
                captured["ctor_context"] = kwargs.get("context")

            def starttls(self, context=None):
                captured["starttls_context"] = context

            def login(self, user, password):
                return None

            def sendmail(self, from_addr, recipients, body):
                return None

            def quit(self):
                return None

        monkeypatch.setattr(email_notify.smtplib, "SMTP", _RecordingSMTP)
        monkeypatch.setattr(email_notify.smtplib, "SMTP_SSL", _RecordingSMTP)
        config = email_notify.SmtpConfig(
            host="smtp.example.com", port=587, user="u", password="p",
            from_addr="u@example.com", use_tls=True, recipients=["a@example.com"],
        )
        email_notify._send_via_smtp(config, "subject", "<p>body</p>", retries=0)
        context = captured["starttls_context"]
        assert isinstance(context, ssl.SSLContext), f"必须是真 SSLContext：{context!r}"
        assert context.check_hostname is True
        assert context.verify_mode == ssl.CERT_REQUIRED
        # 明文 SMTP 的构造器不收 context（smtplib 签名如此），历史调用形状不变
        assert captured["ctor_context"] is None

    def test_threshold_email_leads_with_object_and_metric(self, server_conn, server_project, monkeypatch):
        calls = []
        monkeypatch.setenv("IIMS_BASE_URL", "https://iims.example/iims")
        monkeypatch.setattr(email_notify, "load_smtp_config", lambda *args, **kwargs: (object(), ""))
        monkeypatch.setattr(email_notify, "_send_via_smtp", lambda *args, **kwargs: calls.append(args))
        result = email_notify.send_threshold_alert_email(
            server_project.slug, conn=server_conn, level="critical",
            object_name="<HTTPS>", metric_name="证书剩余天数", current_value="2 天",
            threshold_value="7 天", trigger_time="2026-12-07T10:00:00",
        )
        assert result.sent
        _, subject, body = calls[0]
        assert "<HTTPS> · 证书剩余天数异常" in subject and "超阈值" not in subject
        assert "&lt;HTTPS&gt; · 证书剩余天数" in body
        assert f'https://iims.example/iims/projects/{server_project.slug}/alerts' in body

    def test_test_email_never_retries(self, server_conn, server_project, monkeypatch):
        """SMTP 测试邮件失败不重试（页面按钮不能挂 15 分钟）。"""
        calls: list[dict] = []
        _real_send = email_notify._send_via_smtp

        def _spy(config, subject, body, **kwargs):
            calls.append(kwargs)
            raise ConnectionError("模拟失败")

        monkeypatch.setattr(email_notify, "_send_via_smtp", _spy)
        from iims_server.core import secrets as core_secrets
        from iims_server import paths
        from iims_server.dao import projects as projects_dao

        key = core_secrets.generate_key()
        core_secrets.write_key(paths.secret_key_file(), key)
        projects_dao.set_smtp_config(
            all_scope(), server_conn, server_project.slug,
            host="smtp.example.com", port=465, user="u",
            password="p", from_addr="u@example.com", use_tls=True,
            recipients="a@example.com",
        )
        outcome = email_notify.send_smtp_test_email(server_project.slug, conn=server_conn)
        assert outcome.sent is False
        assert len(calls) == 1
        assert calls[0].get("retries", 0) == 0  # 测试邮件不带重试
