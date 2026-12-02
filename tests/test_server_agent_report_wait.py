# tests/test_server_agent_report_wait.py
"""agent 上报主机的**报告等待窗口**（2026-11-12）。

症状（用户反馈）：agent 模式主机的一键巡检只下发待采指令，数据要等主机下一次
心跳（≤1 分钟）才回传，而报告在轮次结束时立即生成——报告里的 agent 主机参数
是空的或旧的。修复：`collect_hosts_for_report` 在 dispatch 后**轮询等待**待采槽
被回传清空（上限 ``executor.AGENT_REPORT_WAIT_SECONDS``），等不到则逐台降级写明。

用例各钉一条口径（全部离线：`_sleep` 注入，绝不真等 90 秒）：

1. **数据按时到达** → 报告主机分区含本轮新值、note 为"已上报"口径；
2. **超时降级** → 报告含逐台"仍未上报…最近一次采集数据"文案；
3. **纯 SSH 不等待** → 注入的 ``_sleep`` 零调用。
4. **等待期间停止** → 本轮标记为 stopped，不生成报告。

测试手法沿用既有先例：`_run_core` / `_load_items` monkeypatch
（tests/test_server_inspection.py）、`host_metrics` 直写（report_merge 的
``_put_metrics``）、agent 令牌与待采槽（tests/test_server_agent_collect.py）。
"""

from __future__ import annotations

import threading
import time
from datetime import datetime

import pytest

from iims_server.core import auth as core_auth
from iims_server.core import secrets as core_secrets
from iims_server.core.models import InspectionReport

from iims_server import agent_collect, db, executor, paths, secretstore  # noqa: E402
from iims_server.dao import host_agent as agent_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

_PASSWORD = "TesterSecret123"


@pytest.fixture(autouse=True)
def _master_key():
    """执行器要解密 SSH 凭据、报告要落盘——先写一把主密钥。"""
    key = core_secrets.generate_key()
    path = paths.secret_key_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    core_secrets.write_key(path, key)
    return key


@pytest.fixture
def host_db(tmp_path):
    """已迁移的服务端库 + 一个项目（建在 `paths.db_file()`）。"""
    conn = db.connect(paths.db_file())
    db.migrate(conn)
    project = projects_dao.create(all_scope(), conn, name="agent 等待项目")
    yield conn, project
    conn.close()


def _seed_user(conn, username: str = "tester"):
    user = users_dao.get_by_username(conn, username)
    if user is None:
        user = users_dao.create(
            conn, username=username,
            password_record=core_auth.make_password_record(_PASSWORD),
            is_superadmin=True,
        )
    return user


def _add_agent_host(conn, slug: str, ip: str):
    """一台 **agent 上报模式**主机：资产行 + 令牌（generate_token 会翻转采集方式）。"""
    host_dao.upsert_asset(all_scope(), conn, slug, ip, "应用服务器", "演示", "")
    agent_collect.generate_token(all_scope(), conn, slug, ip)


def _add_ssh_host(conn, slug: str, ip: str):
    host_dao.upsert_asset(all_scope(), conn, slug, ip, "应用服务器", "演示", "")


def _put_metric(conn, slug: str, ip: str, name: str, value: float, *, at: str) -> None:
    conn.execute(
        "INSERT INTO host_metrics(scope, ip, metric, value, text_value, collected_at) "
        "VALUES (?,?,?,?,?,?)",
        (slug, ip, name, value, None, at),
    )
    conn.commit()


class _Target:
    name = "门户系统"
    url = "http://example.invalid/health"
    expected_status = 200
    timeout_seconds = 2
    enabled = True
    note = ""
    skip_verify = True

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "url": self.url,
            "expected_status": self.expected_status,
            "timeout_seconds": self.timeout_seconds,
            "enabled": self.enabled,
            "note": self.note,
            "skip_verify": self.skip_verify,
        }


def _wrap(kind: str, http: InspectionReport):
    from iims_server.executor import RunResults

    return RunResults(kind=kind, http=http, db=None)


def _fake_engine(kind, items, should_stop, **kw):
    report = InspectionReport(
        started_at=datetime.now().astimezone(),
        checks=[],
    )
    return _wrap(kind, report)


def _wait(executor, run_id, conn, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    row = None
    while time.monotonic() < deadline:
        row = executor.get_run(run_id, all_scope(), conn=conn)
        if row["status"] != "running":
            return row
        time.sleep(0.02)
    raise AssertionError(f"run_id={run_id} 没跑完（等待窗口把轮次挂死了？）")


def test_collect_waits_and_picks_up_agent_report(host_db):
    """等待期内 agent 主机回传 → collect 直接吃到**本轮新值**，note 为已上报口径。

    单元级直调 `collect_hosts_for_report`（仓库约定：`_sleep` 参数化注入），
    `fake_sleep` 在第一次轮询休眠时模拟主机心跳回传：写本轮新值 + 消费待采槽。
    """
    conn, project = host_db
    _add_agent_host(conn, project.slug, "10.0.0.2")
    agent_collect.issue_requests(all_scope(), conn, project.slug, ["10.0.0.2"], kind="manual")
    assert [s.ip for s in agent_dao.list_pending(all_scope(), conn, project.slug)] == [
        "10.0.0.2"
    ], "前置：待采槽应已写下"

    now = datetime.now().astimezone().isoformat(timespec="seconds")

    def fake_sleep(_seconds):
        _put_metric(conn, project.slug, "10.0.0.2", "cpu_usage", 33.3, at=now)
        conn.execute(
            "UPDATE host_agent SET request_id = '', last_report_at = ? "
            "WHERE scope = ? AND ip = ?",
            (now, project.slug, "10.0.0.2"),
        )
        conn.commit()

    result = executor.collect_hosts_for_report(
        project.slug, conn, wait_seconds=5, poll_seconds=0.05, _sleep=fake_sleep,
    )
    assert result["note"].startswith("其中 1 台为上报模式，已在本轮等待窗口内上报")
    host = next(h for h in result["hosts"] if h["ip"] == "10.0.0.2")
    assert host["summary"]["cpu_usage"] == pytest.approx(33.3)


def test_agent_report_timeout_degrades_per_host(host_db, monkeypatch):
    """等待窗口超时 → 报告逐台写明"仍未上报…最近一次采集数据"，整轮结论不受影响。"""
    conn, project = host_db
    user = _seed_user(conn)
    _add_agent_host(conn, project.slug, "10.0.0.3")
    # 一份**旧**数据（上一次心跳的），本轮窗口内不会有新数据到达
    _put_metric(conn, project.slug, "10.0.0.3", "cpu_usage", 11.0,
                at="2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(executor, "_run_core", _fake_engine)
    # 窗口缩到 0.05s（monkeypatch 模块常量——签名默认值运行时解析，即改即生效）
    monkeypatch.setattr(executor, "AGENT_REPORT_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(executor, "_AGENT_REPORT_POLL_SECONDS", 0.02)

    run_id = executor.start_run(
        project.slug, "http", user, conn=conn,
    )
    row = _wait(executor, run_id, conn)
    assert row["status"] == "ok", dict(row)

    html = (paths.data_dir() / row["report_path"]).read_text(encoding="utf-8")
    assert "仍未上报" in html and "10.0.0.3" in html, (
        "超时降级文案缺失：agent 主机没等到了也要如实说明"
    )
    assert "最近一次采集数据" in html


def test_ssh_only_run_never_waits(host_db, monkeypatch):
    """纯 SSH 项目（无 agent 待采槽）完全不进等待分支：注入的 _sleep 零调用。"""
    conn, project = host_db
    user = _seed_user(conn)
    _add_ssh_host(conn, project.slug, "10.0.0.9")
    host_dao.upsert_credential(
        all_scope(), conn, project.slug, username="root", password="pw", key_path=None,
        master_key=secretstore.load_master_key(),
    )
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(executor, "_run_core", _fake_engine)
    monkeypatch.setattr(
        "iims_server.host_collect.collect_all_hosts",
        lambda scope, conn, project_id, ips, master_key=None, **kw: [],
    )

    calls: list[float] = []

    def _no_sleep(seconds):  # pragma: no cover —— 被调用即失败
        calls.append(seconds)
        raise AssertionError(f"SSH-only 轮次不该进等待分支（sleep {seconds}s）")

    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    row = _wait(executor, run_id, conn)
    assert row["status"] == "ok", dict(row)
    assert calls == []


def test_stop_during_wait_breaks_the_loop_promptly(host_db, monkeypatch):
    """等待 agent 上报时停止，轮次应及时退出且不落盘。"""
    from tests.test_server_inspection import _await_registry_cleared

    conn, project = host_db
    user = _seed_user(conn)
    _add_agent_host(conn, project.slug, "10.0.0.4")
    monkeypatch.setattr(executor, "_load_items", lambda slug, kind, conn: [])
    monkeypatch.setattr(executor, "_run_core", _fake_engine)
    collect = executor.collect_hosts_for_report
    waiting, release = threading.Event(), threading.Event()

    def fake_sleep(_seconds):
        waiting.set()
        assert release.wait(3)

    def with_fake_sleep(*args, **kwargs):
        return collect(*args, _sleep=fake_sleep, **kwargs)

    monkeypatch.setattr(executor, "collect_hosts_for_report", with_fake_sleep)
    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    try:
        assert waiting.wait(3), "轮次未进入 agent 等待阶段"
        executor.request_stop(run_id, conn=conn, user=user)
    finally:
        release.set()
    row = _wait(executor, run_id, conn)
    _await_registry_cleared(run_id)
    assert row["status"] == "stopped", dict(row)
    assert row["report_path"] is None
    assert not list((paths.reports_dir() / project.slug).glob("*.html"))
