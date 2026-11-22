# tests/test_server_ai_advisor.py
"""`ai_advisor` S1/S2 编排层 + executor 端到端（全部离线：假 chat / 假引擎注入）。

钉住的口径（规划稿 §4/§5）：
- 未配置（``IIMS_LLM_BASE_URL`` 空）→ S1 返回 ``None``（零网络）、S2 返回 unavailable；
- 出网必脱敏：默认 ``public`` 档下 messages / resolve_note **不出现在 prompt 里**，
  对象名代称化；``internal`` 档保留全文；
- gateway 失败 → ``status='unavailable'`` + 中文原因 + 落缓存行；
- S2 同键 24h 缓存：新鲜期内不调模型，过期后重新生成；
- AI 产物只进 `ai_interpretation`（断言告警/待办判定字段零改动）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from iims_server.core import auth as core_auth
from iims_server.core.models import InspectionReport, Target, TargetCheck

from iims_server import db, llm_gateway, paths
from iims_server import ai_advisor
from iims_server.dao import ai_interpretation as ai_dao
from iims_server.dao import ops_todo as todos_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import users as users_dao
from iims_server.dao.alert_records import create_record
from iims_server.dao.scope import all_scope, internal_scope

_NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(monkeypatch, *, profile=None):
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://llm.internal:8000")
    monkeypatch.setenv(llm_gateway.MODEL_ENV, "qwen2.5-7b")
    if profile:
        monkeypatch.setenv(llm_gateway.PROFILE_ENV, profile)


class _ChatRecorder:
    """假 chat：记录 (system, user) 并返回可编程结果。"""

    def __init__(self, text="摘要文本", reason=None):
        self.calls: list[tuple[str, str]] = []
        self.text = text
        self.reason = reason

    def __call__(self, system, user, *, config_override=None):
        self.calls.append((system, user))
        return self.text, self.reason


def _http_report(checks):
    return InspectionReport(
        started_at=datetime(2026, 11, 19, 12, 0).astimezone(),
        finished_at=datetime(2026, 11, 19, 12, 1).astimezone(),
        checks=checks,
    )


def _run_result(http_checks=(), db_checks=(), *, stopped=False):
    http = SimpleNamespace(
        checks=list(http_checks), stopped=stopped,
        ok_count=lambda: 0, fail_count=lambda: 0, warn_count=lambda: 0, total=lambda: 0,
    )
    db = SimpleNamespace(checks=list(db_checks))
    return SimpleNamespace(kind="http", http=http, db=db)


def _run_summary(slug, run_id, conn, recorder, *, result, hosts=None, monkeypatch=None):
    return ai_advisor.generate_run_summary(
        slug, run_id,
        result=result, hosts=hosts or {"hosts": [], "total": 0, "ok": 0, "warn": 0, "unseen": 0},
        trend_history=[{"http_ok": 2, "http_fail": 0, "http_warn": 0, "http_total": 2}],
        conn=conn, now=_NOW, _chat=recorder,
    )


# ---------- S1：轮次摘要 ----------


class TestGenerateRunSummary:
    def test_unconfigured_returns_none_and_no_row(self, server_conn, server_project):
        recorder = _ChatRecorder()
        payload = _run_summary(
            server_project.slug, 1, server_conn, recorder, result=_run_result()
        )
        assert payload is None
        assert recorder.calls == []
        assert ai_dao.latest_for_run(
            all_scope(), server_conn, server_project.slug, run_id=1
        ) is None

    def test_success_saves_row_and_public_profile_redacts(
        self, server_conn, server_project, monkeypatch
    ):
        _configure(monkeypatch)  # 默认 public 档
        recorder = _ChatRecorder(text="总体正常，1 项异常需处理。")
        check = TargetCheck(
            target=Target(name="门户首页", url="https://portal.internal.example"),
            verdict="fail", messages=["连接超时：https://portal.internal.example"],
        )
        payload = _run_summary(
            server_project.slug, 7, server_conn, recorder,
            result=_run_result(http_checks=[check]),
        )
        assert payload["ok"] is True and payload["status"] == "ok"
        assert payload["content"] == "总体正常，1 项异常需处理。"
        assert payload["model"] == "qwen2.5-7b"
        # 缓存行可被重建路径还原
        row = ai_dao.latest_for_run(all_scope(), server_conn, server_project.slug, run_id=7)
        assert row["status"] == "ok" and row["content"] == payload["content"]
        assert row["ref_key"] == "run:7"
        # public 档：messages 整体剥除、对象名代称化（规划稿 D3 保守档）
        _system, user = recorder.calls[0]
        assert "连接超时" not in user
        assert "门户首页" not in user and "portal.internal.example" not in user
        assert "对象-01" in user
        assert "previous_run" in user  # 上一轮统计仍在（数值类，可出网）
        # 系统提示词钉住解读层边界
        assert "绝不编造" in recorder.calls[0][0]
        assert "绝不给出自动化执行指令" in recorder.calls[0][0]

    def test_internal_profile_keeps_messages(
        self, server_conn, server_project, monkeypatch
    ):
        _configure(monkeypatch, profile="internal")
        recorder = _ChatRecorder()
        check = TargetCheck(
            target=Target(name="门户首页", url="https://portal.internal.example"),
            verdict="fail", messages=["连接超时"],
        )
        _run_summary(
            server_project.slug, 7, server_conn, recorder,
            result=_run_result(http_checks=[check]),
        )
        _system, user = recorder.calls[0]
        assert "连接超时" in user and "门户首页" in user

    def test_gateway_failure_lands_unavailable_row(
        self, server_conn, server_project, monkeypatch
    ):
        _configure(monkeypatch)
        recorder = _ChatRecorder(reason="超时（30 秒上限），模型服务无响应")
        payload = _run_summary(
            server_project.slug, 8, server_conn, recorder, result=_run_result()
        )
        assert payload["status"] == "unavailable" and "超时" in payload["reason"]
        row = ai_dao.latest_for_run(all_scope(), server_conn, server_project.slug, run_id=8)
        assert row["status"] == "unavailable" and row["reason"] == payload["reason"]

    def test_unexpected_exception_degrades_to_none(
        self, server_conn, server_project, monkeypatch
    ):
        _configure(monkeypatch)

        def boom(system, user, *, config_override=None):
            raise RuntimeError("boom")

        payload = ai_advisor.generate_run_summary(
            server_project.slug, 9,
            result=_run_result(),
            hosts={"hosts": [], "total": 0, "ok": 0, "warn": 0, "unseen": 0},
            trend_history=None, conn=server_conn, now=_NOW, _chat=boom,
        )
        assert payload is None  # 单向降级：报告区块整段不出现，巡检不受影响

    def test_host_and_cert_context_assembled(self, server_conn, server_project, monkeypatch):
        _configure(monkeypatch)
        recorder = _ChatRecorder()
        hosts = {
            "hosts": [{"ip": "10.0.0.5", "type": "应用服务器", "summary": {"disk_usage": 91.2}}],
            "total": 1, "ok": 0, "warn": 1, "unseen": 0,
        }
        check = TargetCheck(
            target=Target(name="官网", url="https://x"),
            verdict="ok", cert_days_left=5, cert_expired=False,
        )
        _run_summary(
            server_project.slug, 10, server_conn, recorder,
            result=_run_result(http_checks=[check]), hosts=hosts,
        )
        _system, user = recorder.calls[0]
        assert "disk_usage" in user
        assert "days_left" in user  # 证书预警条目（days_left ≤ 30 黄线，唯一来源 DEFAULT_THRESHOLDS）
        assert "主机-01" in user  # public 档下主机 IP 代称化


# ---------- S2：告警 / 待办解读 ----------


def _seed_alert(conn, slug, ip="10.0.0.5", metric="disk_usage", value=93.5):
    return create_record(
        all_scope(), conn, slug, ip=ip, metric=metric,
        value=value, threshold=85.0, level="critical",
        notified=True, notify_channel="email",
    )


def _seed_todo_pair(conn, slug):
    """fail → 人工关闭（留 resolve_note）→ 再 fail：同键历史里正好有处置语料。"""
    http = SimpleNamespace(checks=[
        SimpleNamespace(target=SimpleNamespace(name="门户首页"),
                        verdict="fail", messages=["连接超时"]),
    ])
    _total, created = todos_dao.sync_from_run(
        internal_scope(), conn, slug, 1, http_checks=http
    )
    first_id = created[0]["id"]
    assert todos_dao.resolve(
        all_scope(), conn, slug, first_id, user_id="alice", note="已扩容磁盘并清理日志"
    )
    _total, created = todos_dao.sync_from_run(
        internal_scope(), conn, slug, 2, http_checks=http
    )
    return first_id, created[0]["id"]


class TestInterpretAlert:
    def test_unknown_alert_returns_none(self, server_conn, server_project, monkeypatch):
        _configure(monkeypatch)
        assert ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, 999
        ) is None

    def test_unconfigured_returns_unavailable_without_row(
        self, server_conn, server_project
    ):
        alert_id = _seed_alert(server_conn, server_project.slug)
        payload = ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, alert_id, now=_NOW
        )
        assert payload["ok"] is True and payload["status"] == "unavailable"
        assert "未配置" in payload["reason"]
        assert ai_dao.latest_for_key(
            all_scope(), server_conn, server_project.slug,
            kind="alert", ref_key=f"alert:{alert_id}",
        ) is None  # 未配置不落缓存行（配置到达后立即可用）

    def test_success_context_and_cache_hit(
        self, server_conn, server_project, monkeypatch
    ):
        _configure(monkeypatch)
        first_id = _seed_alert(server_conn, server_project.slug)
        _seed_alert(server_conn, server_project.slug, value=95.0)  # 同键历史
        recorder = _ChatRecorder(text="磁盘接近写满，建议清理或扩容。")
        payload = ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, first_id, now=_NOW,
            _chat=recorder,
        )
        assert payload["status"] == "ok" and payload["cached"] is False
        _system, user = recorder.calls[0]
        assert "disk_usage" in user and "93.5" in user
        assert "metric_label" in user  # 中文指标名进上下文
        # 24h 内第二次点击：缓存命中，不再调模型
        payload2 = ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, first_id,
            now=_NOW + timedelta(hours=2), _chat=recorder,
        )
        assert payload2["cached"] is True and payload2["content"] == payload["content"]
        assert len(recorder.calls) == 1

    def test_expired_cache_regenerates(self, server_conn, server_project, monkeypatch):
        _configure(monkeypatch)
        alert_id = _seed_alert(server_conn, server_project.slug)
        recorder = _ChatRecorder()
        ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, alert_id, now=_NOW,
            _chat=recorder,
        )
        ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, alert_id,
            now=_NOW + timedelta(hours=25), _chat=recorder,
        )
        assert len(recorder.calls) == 2

    def test_ai_never_touches_verdict_fields(
        self, server_conn, server_project, monkeypatch
    ):
        """红线：AI 解读不写回告警的任何判定/状态字段。"""
        _configure(monkeypatch)
        alert_id = _seed_alert(server_conn, server_project.slug)
        ai_advisor.interpret_alert(
            all_scope(), server_conn, server_project.slug, alert_id,
            now=_NOW, _chat=_ChatRecorder(),
        )
        row = server_conn.execute(
            "SELECT * FROM alert_records WHERE id = ?", (alert_id,)
        ).fetchone()
        assert row["status"] == "pending" and row["suppressed"] == 0
        assert row["value"] == 93.5 and row["threshold"] == 85.0


class TestInterpretTodo:
    def test_unknown_todo_returns_none(self, server_conn, server_project):
        assert ai_advisor.interpret_todo(
            all_scope(), server_conn, server_project.slug, 999
        ) is None

    def test_history_resolve_note_in_public_is_stripped_but_present_internal(
        self, server_conn, server_project, monkeypatch
    ):
        """D3 的代价如实入测试：public 档剥 resolve_note（内网档才有完整语料价值）。"""
        _first_id, todo_id = _seed_todo_pair(server_conn, server_project.slug)
        # public 档：处置说明不进 prompt
        _configure(monkeypatch)
        recorder = _ChatRecorder(text="建议按上次处置流程处理。")
        payload = ai_advisor.interpret_todo(
            all_scope(), server_conn, server_project.slug, todo_id,
            now=_NOW, _chat=recorder,
        )
        assert payload["status"] == "ok"
        _system, user = recorder.calls[0]
        assert "已扩容磁盘" not in user
        assert "门户首页" not in user and "对象-01" in user
        # internal 档（过期缓存后重新生成，避免命中第一次的 24h 缓存行）
        _configure(monkeypatch, profile="internal")
        recorder2 = _ChatRecorder()
        ai_advisor.interpret_todo(
            all_scope(), server_conn, server_project.slug, todo_id,
            now=_NOW + timedelta(hours=25), _chat=recorder2,
        )
        _system, user2 = recorder2.calls[0]
        assert "已扩容磁盘并清理日志" in user2
        assert "门户首页" in user2

    def test_todo_fields_untouched_by_ai(self, server_conn, server_project, monkeypatch):
        _configure(monkeypatch)
        _first_id, todo_id = _seed_todo_pair(server_conn, server_project.slug)
        ai_advisor.interpret_todo(
            all_scope(), server_conn, server_project.slug, todo_id,
            now=_NOW, _chat=_ChatRecorder(),
        )
        row = server_conn.execute(
            "SELECT * FROM ops_todo WHERE id = ?", (todo_id,)
        ).fetchone()
        assert row["status"] == "pending" and row["claimed_by"] == ""
        assert row["detail"] == "连接超时"


# ---------- DAO 直测 ----------


class TestAiInterpretationDao:
    def test_save_and_latest_roundtrip(self, server_conn, server_project):
        scope = all_scope()
        ai_dao.save(
            scope, server_conn, server_project.slug,
            kind="run_summary", ref_key="run:3", status="ok",
            content="摘要", model="m", created_at="2026-11-19T12:00:00+08:00",
        )
        ai_dao.save(
            scope, server_conn, server_project.slug,
            kind="run_summary", ref_key="run:3", status="unavailable",
            reason="超时", model="m", created_at="2026-11-19T13:00:00+08:00",
        )
        row = ai_dao.latest_for_run(scope, server_conn, server_project.slug, run_id=3)
        assert row["status"] == "unavailable" and row["reason"] == "超时"

    def test_unknown_kind_rejected(self, server_conn, server_project):
        with pytest.raises(ValueError):
            ai_dao.save(
                all_scope(), server_conn, server_project.slug,
                kind="bogus", ref_key="x", status="ok",
                content="", created_at="2026-11-19T12:00:00+08:00",
            )


# ---------- executor 端到端（真 worker + 假引擎 + 假 chat）----------


_PASSWORD = "Secret123456"


class _Target:
    """`core.models.Target` 最小替身（落库要用 `to_dict()`，照 report_merge 同款）。"""

    name = "门户系统-首页"
    url = "https://x/"
    expected_status = None
    timeout_seconds = 1.0
    enabled = True
    note = ""
    skip_verify = True

    def to_dict(self) -> dict:
        return {
            "name": self.name, "url": self.url,
            "expected_status": self.expected_status,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled, "note": self.note,
            "skip_verify": self.skip_verify,
        }


def _fake_ok_engine(kind, items, should_stop, **kw):
    from iims_server.executor import RunResults

    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[TargetCheck(target=item, verdict="ok") for item in items],
    )
    return RunResults(kind=kind, http=report, db=None)


def _wait_run(conn, run_id, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT * FROM inspection_run WHERE id = ?", (run_id,)
        ).fetchone()
        if row["status"] != "running":
            return row
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 没跑完")


class TestExecutorEndToEnd:
    @pytest.fixture
    def worker_db(self):
        conn = db.connect(paths.db_file())
        db.migrate(conn)
        project = projects_dao.create(all_scope(), conn, name="AI摘要项目")
        user = users_dao.create(
            conn, username="tester",
            password_record=core_auth.make_password_record(_PASSWORD),
            is_superadmin=True,
        )
        yield conn, project, user
        conn.close()

    def test_worker_bakes_summary_into_report_and_rebuild(
        self, worker_db, monkeypatch
    ):
        """真 worker + 假引擎 + 假 chat：摘要烘进磁盘报告，重建视图还原同一区块。"""
        from iims_server import executor

        conn, project, user = worker_db
        _configure(monkeypatch)
        recorder = _ChatRecorder(text="本轮巡检全部正常，各项指标平稳。")
        monkeypatch.setattr(llm_gateway, "chat", recorder)
        monkeypatch.setattr(
            executor, "_load_items", lambda slug, kind, conn: [_Target()]
        )
        monkeypatch.setattr(executor, "_run_core", _fake_ok_engine)

        run_id = executor.start_run(project.slug, "http", user, conn=conn)
        row = _wait_run(conn, run_id)
        assert row["status"] == "ok"
        assert len(recorder.calls) == 1  # 每轮恰好一次模型调用

        # 缓存行落库
        cached = ai_dao.latest_for_run(all_scope(), conn, project.slug, run_id=run_id)
        assert cached is not None and cached["status"] == "ok"

        # 磁盘报告烘进区块
        disk_file = paths.data_dir() / row["report_path"]
        disk_html = disk_file.read_text(encoding="utf-8")
        assert 'class="ai-summary"' in disk_html
        assert "本轮巡检全部正常" in disk_html
        assert "AI 生成" in disk_html

        # 重建视图从缓存行还原同一区块
        html, filename = executor.read_run_report(run_id, conn=conn)
        assert 'class="ai-summary"' in html
        assert "本轮巡检全部正常" in html

    def test_worker_without_llm_config_leaves_report_untouched(
        self, worker_db, monkeypatch
    ):
        """未配置 → 报告与旧版同形（无 AI 区块）、零模型调用、零缓存行。"""
        from iims_server import executor

        conn, project, user = worker_db
        recorder = _ChatRecorder()
        monkeypatch.setattr(llm_gateway, "chat", recorder)
        monkeypatch.setattr(
            executor, "_load_items", lambda slug, kind, conn: [_Target()]
        )
        monkeypatch.setattr(executor, "_run_core", _fake_ok_engine)

        run_id = executor.start_run(project.slug, "http", user, conn=conn)
        row = _wait_run(conn, run_id)
        assert row["status"] == "ok"
        assert recorder.calls == []
        disk_html = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
        assert "ai-summary" not in disk_html
        assert ai_dao.latest_for_run(
            all_scope(), conn, project.slug, run_id=run_id
        ) is None
