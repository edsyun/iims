"""D07 部署运行、日志与回滚的离线验收。

覆盖：锁交接/忙不建运行、创建事务失败回滚与原单重试、线程启动失败补偿、
worker 假进程成功/非零/超时/启动失败/运行前校验失败、日志上限与脱敏、
终态条件更新与审计快照、重启核对、回滚点采集与回滚新单（仅待审批）、
运行页面/列表/status.json/回滚路由的权限、CSRF、再鉴别、转义与隔离。
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

import iims_server  # noqa: E402
from iims_server import (  # noqa: E402
    db,
    deploy_executor,
    deploy_workflow,
    paths,
    scheduler,
)
from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import (  # noqa: E402
    cmdb,
    deploy_assets,
    deploy_orders,
    deploy_runs,
    deploy_templates,
    memberships,
    projects,
    users,
)
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.deploy_adapters import (  # noqa: E402
    LOG_LINE_MAX_CHARS,
    LOG_LINE_TRUNCATED_SUFFIX,
    LOG_MAX_BYTES,
    LOG_MAX_LINES,
    LOG_TRUNCATED_NOTICE,
)
from iims_server.deploy_ledger import BUILTIN_MODELS  # noqa: E402
from iims_server.models import now_text  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
_UNSET = object()


@pytest.fixture(autouse=True)
def _ensure_deploy_lock_free():
    """每个用例前后保证全局部署锁空闲（前一条失败用例的兜底）。"""
    for phase in ("before", "after"):
        if phase == "after":
            yield
        if deploy_executor.DEPLOY_LOCK.locked():
            try:
                deploy_executor.DEPLOY_LOCK.release()
            except RuntimeError:
                pass


def _make_user(conn, username: str, *, is_superadmin: bool = False):
    return users.create(
        conn,
        username=username,
        password_record=core_auth.make_password_record(PASSWORD),
        is_superadmin=is_superadmin,
    )


class FakeProcess:
    """文档化的假进程：只提供执行器实际会读的属性与方法。"""

    def __init__(
        self,
        stdout=(),
        stderr=(),
        *,
        code=0,
        pid=None,
        poll_code=_UNSET,
        wait_code=_UNSET,
        wait_raises=False,
    ) -> None:
        self.stdout = stdout if hasattr(stdout, "__next__") else iter(list(stdout))
        self.stderr = stderr if hasattr(stderr, "__next__") else iter(list(stderr))
        self.returncode = code
        self.pid = pid
        self._poll_code = poll_code
        self._wait_code = wait_code
        self._wait_raises = wait_raises
        self.terminated = 0
        self.killed = 0
        self._unblock = None

    def poll(self):
        return self.returncode if self._poll_code is _UNSET else self._poll_code

    def wait(self, timeout=None):
        if self._wait_raises and timeout is not None:
            raise subprocess.TimeoutExpired("fake-process", timeout)
        return self.returncode if self._wait_code is _UNSET else self._wait_code

    def terminate(self):
        self.terminated += 1
        if self._unblock is not None:
            self._unblock.set()

    def kill(self):
        self.killed += 1
        if self._unblock is not None:
            self._unblock.set()


class Runner:
    """假 runner：记录 spawn 参数并依次返回预置假进程。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.processes: list[FakeProcess] = []
        self.error: Exception | None = None

    def spawn(self, argv, env, cwd):
        self.calls.append({"argv": list(argv), "env": dict(env), "cwd": cwd})
        if self.error is not None:
            raise self.error
        if not self.processes:
            raise AssertionError("测试未准备假进程")
        return self.processes.pop(0)


@pytest.fixture
def runner(monkeypatch):
    fake = Runner()
    monkeypatch.setattr(deploy_executor, "spawn_process", fake.spawn)
    return fake


def _artifacts(conn, slug: str, user_id: str, app_id: str, version: str, reference="./app/1.0.0.jar"):
    return deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["artifacts"],
        {"app_id": app_id, "version": version, "kind": "jar",
         "reference": reference, "digest": ""},
        user_id=user_id,
    )


@pytest.fixture
def world(server_conn, server_project):
    conn = server_conn
    slug = server_project.slug
    root = paths.deploy_root()
    (root / "scripts").mkdir(parents=True, exist_ok=True)
    (root / "playbooks").mkdir(parents=True, exist_ok=True)
    script = root / "scripts" / "deploy.sh"
    script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    (root / "playbooks" / "site.yml").write_text("- hosts: all\n  tasks: []\n", encoding="utf-8")
    artifact_file = root / "artifacts" / "app" / "1.0.0.jar"
    artifact_file.parent.mkdir(parents=True, exist_ok=True)
    artifact_file.write_text("fixture", encoding="utf-8")

    requester = _make_user(conn, "requester")
    approver = _make_user(conn, "approver")
    other_user = _make_user(conn, "other-user")
    other_project = projects.create(all_scope(), conn, name="外部部署项目")

    app_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["apps"],
        {"name": "演示应用", "kind": "application"}, user_id=requester.id,
    )
    env_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["environments"],
        {"name": "测试环境", "kind": "test"}, user_id=requester.id,
    )
    artifact_id = _artifacts(conn, slug, requester.id, app_id, "1.0.0")
    asset = cmdb.create_asset(
        all_scope(), conn, slug, asset_type="host", asset_key="192.0.2.10",
        environment="测试",
    )
    target_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["targets"],
        {"app_id": app_id, "environment_id": env_id, "asset_id": asset.id,
         "role": "web", "note": "节点一"},
        user_id=requester.id,
    )
    template_id = deploy_templates.save_template(
        all_scope(), conn, slug, app_id=app_id, name="脚本部署模板",
        executor_kind="script",
        definition_json=json.dumps({"script": "deploy.sh", "args": ["deploy"]}, ensure_ascii=False),
        param_schema_json="[]",
        user_id=requester.id,
    )
    return {
        "conn": conn,
        "slug": slug,
        "root": root,
        "requester": requester,
        "approver": approver,
        "other_user": other_user,
        "other_project": other_project,
        "app_id": app_id,
        "env_id": env_id,
        "artifact_id": artifact_id,
        "asset": asset,
        "target_id": target_id,
        "template_id": template_id,
    }


def _new_order(
    world,
    *,
    title="发布 1.0.0",
    reason="常规发布",
    health_check=False,
    now=None,
    artifact_id=None,
    template_id=None,
    target_ids=None,
    params=None,
    requester=None,
):
    requester = requester or world["requester"]
    return deploy_workflow.create_order(
        all_scope(), world["conn"], world["slug"],
        title=title, reason=reason, app_id=world["app_id"],
        environment_id=world["env_id"], template_id=template_id or world["template_id"],
        artifact_id=artifact_id or world["artifact_id"],
        target_ids=[world["target_id"]] if target_ids is None else target_ids,
        params={} if params is None else params, health_check=health_check,
        user_id=requester.id, ip="127.0.0.1", now=now,
    )


def _approve_order(world, order_id, *, approver=None, now=None):
    approver = approver or world["approver"]
    error = deploy_workflow.change_order(
        all_scope(), world["conn"], world["slug"], order_id,
        action="approve", note="同意发布", user_id=approver.id,
        can_edit=True, can_run=True, reauthenticate=lambda: None,
        ip="127.0.0.1", now=now,
    )
    assert error == ""
    return order_id


def _approved_order(world, *, now=None, approver=None, requester=None, **kwargs):
    order_id = _new_order(world, now=now, requester=requester, **kwargs)
    return _approve_order(world, order_id, approver=approver, now=now)


def _insert_run(
    conn,
    slug,
    *,
    order_id,
    app_id,
    environment_id,
    requested_by,
    status="queued",
    executor_kind="script",
    requested_ip="127.0.0.1",
    queued_at=None,
    started_at=None,
    finished_at=None,
    exit_code=None,
    note="",
    rollback_source_run_id=None,
    rollback_spec_json="",
    log_truncated=0,
    log_line_count=0,
):
    queued_at = queued_at or now_text()
    run_id = deploy_runs.create_in_tx(
        all_scope(), conn, slug,
        {
            "order_id": order_id, "app_id": app_id, "environment_id": environment_id,
            "status": "queued", "executor_kind": executor_kind,
            "requested_by": requested_by, "requested_ip": requested_ip,
            "queued_at": queued_at,
        },
    )
    conn.execute(
        "UPDATE deploy_run SET status=?, started_at=?, finished_at=?, exit_code=?, note=?,"
        " rollback_source_run_id=?, rollback_spec_json=?, log_truncated=?, log_line_count=?"
        " WHERE scope=? AND id=?",
        (status, started_at, finished_at, exit_code, note, rollback_source_run_id,
         rollback_spec_json, log_truncated, log_line_count, slug, run_id),
    )
    return run_id


def _run_row(conn, slug, run_id):
    row = conn.execute(
        "SELECT * FROM deploy_run WHERE scope=? AND id=?", (slug, run_id),
    ).fetchone()
    assert row is not None
    return dict(row)


def _logs(conn, slug, run_id):
    return [
        dict(row) for row in conn.execute(
            "SELECT seq, stream, line, created_at FROM deploy_run_log"
            " WHERE scope=? AND run_id=? ORDER BY seq",
            (slug, run_id),
        )
    ]


def _audits(conn, action, *, project_id=None, object_id=None):
    sql = "SELECT * FROM audit_log WHERE action = ?"
    args: list = [action]
    if project_id is not None:
        sql += " AND project_id = ?"
        args.append(project_id)
    if object_id is not None:
        sql += " AND object_id = ?"
        args.append(object_id)
    sql += " ORDER BY id"
    return [dict(row) for row in conn.execute(sql, args)]


def _wait_terminal(conn, slug, run_id, *, timeout=6.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT status FROM deploy_run WHERE scope=? AND id=?", (slug, run_id),
        ).fetchone()
        if (
            row is not None
            and row["status"] in ("succeeded", "failed", "interrupted")
            and not deploy_executor.DEPLOY_LOCK.locked()
        ):
            return row["status"]
        time.sleep(0.005)
    raise AssertionError(
        f"运行 {run_id} 未在 {timeout}s 内进入终态并释放锁："
        f"{dict(conn.execute('SELECT * FROM deploy_run WHERE id=?', (run_id,)).fetchone() or {})}"
    )


def _start(world, order_id, *, user_id=None, ip="127.0.0.1", now=None, reauth=None):
    calls = []

    def _reauth():
        calls.append("reauth")

    result = deploy_executor.start_deploy(
        all_scope(), world["conn"], world["slug"], order_id,
        user_id=user_id or world["requester"].id, ip=ip, now=now,
        reauthenticate=_reauth if reauth is None else reauth,
    )
    if reauth is None:
        assert calls == ["reauth"]
    return result


def _snapshot_payload(world, order_id):
    order = deploy_orders.get_order(all_scope(), world["conn"], world["slug"], order_id)
    assert order is not None
    spec, targets = deploy_workflow.frozen_snapshot(
        all_scope(), world["conn"], world["slug"], order,
    )
    return deploy_workflow.canonical_payload(spec, targets).decode("utf-8"), spec, targets


# ------------------------------------------------------------------ 锁、建运行与补偿


def test_lock_busy_rejects_before_creating_run_or_releasing_holder_lock(world):
    order_id = _approved_order(world)
    calls = []
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(ValueError, match="另一部署正在执行，请稍后重试"):
            deploy_executor.start_deploy(
                all_scope(), world["conn"], world["slug"], order_id,
                user_id=world["requester"].id, ip="127.0.0.1", now=None,
                reauthenticate=lambda: calls.append("reauth"),
            )
        assert calls == ["reauth"]
        assert world["conn"].execute(
            "SELECT COUNT(*) AS n FROM deploy_run WHERE scope=?", (world["slug"],),
        ).fetchone()["n"] == 0
        assert _audits(world["conn"], "deploy_run_started") == []
        assert deploy_executor.DEPLOY_LOCK.locked(), "忙时拒绝不得释放别人持有的锁"
    finally:
        deploy_executor.DEPLOY_LOCK.release()


def test_permission_checks_run_before_reauthentication(world):
    calls = []
    with pytest.raises(PermissionError):
        deploy_executor.start_deploy(
            for_projects((world["other_project"].slug,)), world["conn"],
            world["slug"], "missing", user_id=world["requester"].id, ip="127.0.0.1",
            reauthenticate=lambda: calls.append("x"),
        )
    assert calls == []
    with pytest.raises(PermissionError):
        deploy_executor.start_deploy(
            all_scope(), world["conn"], world["slug"], "no-such-order",
            user_id=world["requester"].id, ip="127.0.0.1",
            reauthenticate=lambda: calls.append("x"),
        )
    assert calls == []
    with pytest.raises(PermissionError):
        deploy_executor.start_deploy(
            for_projects(("nonexistent-slug",)), world["conn"], "nonexistent-slug",
            "no-such-order", user_id=world["requester"].id, ip="127.0.0.1",
            reauthenticate=lambda: calls.append("x"),
        )
    assert calls == []
    assert not deploy_executor.DEPLOY_LOCK.locked()


def test_successful_execution_records_run_logs_audit_and_cleans_workdir(world, runner):
    order_id = _approved_order(world)
    runner.processes.append(FakeProcess(
        stdout=["准备发布\n", "完成 100%\n"],
        stderr=["warning: deprecated\n"],
        code=0,
    ))
    ip = "203.0.113.9" + "a" * 250  # 超出 200 字符的 IP 列会被截断
    run_id = deploy_executor.start_deploy(
        all_scope(), world["conn"], world["slug"], order_id,
        user_id=world["requester"].id, ip=ip, reauthenticate=lambda: None,
    )
    assert _wait_terminal(world["conn"], world["slug"], run_id) == "succeeded"

    row = _run_row(world["conn"], world["slug"], run_id)
    assert row["status"] == "succeeded"
    assert row["exit_code"] == 0
    assert row["started_at"] and row["finished_at"] and row["queued_at"]
    assert row["executor_kind"] == "script"
    assert row["requested_by"] == world["requester"].id
    assert row["requested_ip"] == ip[:200]
    assert row["note"] == ""
    assert row["log_truncated"] == 0
    assert row["rollback_source_run_id"] is None
    assert row["rollback_spec_json"] == ""

    logs = _logs(world["conn"], world["slug"], run_id)
    assert [item["seq"] for item in logs] == list(range(1, len(logs) + 1))
    assert logs[0]["stream"] == "system"
    assert "开始执行部署任务（执行器：script，目标数：1）" in logs[0]["line"]
    body = [(item["stream"], item["line"]) for item in logs[1:-1]]
    assert ("stdout", "准备发布") in body
    assert ("stdout", "完成 100%") in body
    assert ("stderr", "warning: deprecated") in body
    assert logs[-1]["stream"] == "system" and "执行器退出码：0" in logs[-1]["line"]

    started = _audits(world["conn"], "deploy_run_started", project_id=world["slug"])
    assert len(started) == 1
    assert started[0]["object_type"] == "deploy_run"
    assert started[0]["object_id"] == str(run_id)
    assert started[0]["user_id"] == world["requester"].id
    assert started[0]["ip"] == ip[:200]
    assert json.loads(started[0]["detail_json"]) == {
        "order_id": order_id,
        "executor_kind": "script",
        "spec_hash": _order_spec_hash(world, order_id),
    }
    finished = _audits(
        world["conn"], "deploy_run_finished", project_id=world["slug"], object_id=str(run_id),
    )
    assert len(finished) == 1
    assert finished[0]["object_type"] == "deploy_run"
    assert finished[0]["user_id"] == world["requester"].id
    assert finished[0]["ip"] == ip[:200]
    assert json.loads(finished[0]["detail_json"]) == {"status": "succeeded", "exit_code": 0}

    order = deploy_orders.get_order(
        all_scope(), world["conn"], world["slug"], order_id,
    )
    assert order["run_id"] == run_id and order["run_status"] == "succeeded"
    fetched = deploy_runs.get_run_for_order(
        all_scope(), world["conn"], world["slug"], order_id,
    )
    assert fetched["id"] == run_id

    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["argv"] == [str(world["root"] / "scripts" / "deploy.sh"), "deploy"]
    assert set(call["env"]) == {"PATH", "LANG", "LC_ALL", "TZ"}
    assert call["env"]["LANG"] == "C.UTF-8" and call["env"]["TZ"] == "UTC"
    assert "IIMS_DATA_DIR" not in call["env"]
    assert call["cwd"].startswith(str(paths.deploy_tmp_dir()))
    _wait_for_workdir_cleanup()
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    deploy_executor.DEPLOY_LOCK.release()


def _wait_for_workdir_cleanup():
    # worker 在终态写入之后才清理临时目录——轮询等清理完成再断言
    # （并行高负载下直接断言会间歇失败）
    deadline = time.monotonic() + 6.0
    while list(paths.deploy_tmp_dir().glob("*")) and time.monotonic() < deadline:
        time.sleep(0.005)
    assert list(paths.deploy_tmp_dir().glob("*")) == [], "运行临时目录应在收尾后清理"


def _order_spec_hash(world, order_id):
    return deploy_orders.get_order(
        all_scope(), world["conn"], world["slug"], order_id,
    )["spec_hash"]


def test_nonzero_exit_and_spawn_failure_and_missing_exit_code(world, runner):
    # 非零退出码
    order1 = _approved_order(world)
    runner.processes.append(FakeProcess(stderr=["fatal: 启动失败\n"], code=7))
    run1 = _start(world, order1)
    assert _wait_terminal(world["conn"], world["slug"], run1) == "failed"
    row1 = _run_row(world["conn"], world["slug"], run1)
    assert row1["exit_code"] == 7
    assert row1["note"] == "部署执行失败，退出码 7"
    assert any(
        item["stream"] == "system" and item["line"] == "执行结束：部署执行失败，退出码 7"
        for item in _logs(world["conn"], world["slug"], run1)
    )
    assert json.loads(_audits(
        world["conn"], "deploy_run_finished", object_id=str(run1),
    )[0]["detail_json"]) == {"status": "failed", "exit_code": 7}

    # 启动进程抛错
    order2 = _approved_order(world)
    runner.error = RuntimeError("spawn boom secret-path=/tmp/x")
    run2 = _start(world, order2)
    runner.error = None
    assert _wait_terminal(world["conn"], world["slug"], run2) == "failed"
    row2 = _run_row(world["conn"], world["slug"], run2)
    assert row2["exit_code"] is None
    assert row2["note"] == "外部进程启动失败，请检查部署环境与执行器配置"
    assert "spawn boom" not in row2["note"] and "/tmp/x" not in row2["note"]
    logs2 = _logs(world["conn"], world["slug"], run2)
    assert any("外部进程启动失败" in item["line"] for item in logs2)
    assert json.loads(_audits(
        world["conn"], "deploy_run_finished", object_id=str(run2),
    )[0]["detail_json"]) == {"status": "failed", "exit_code": None}

    # 进程未返回退出码（returncode/poll/wait 都拿不到）
    order3 = _approved_order(world)
    runner.processes.append(FakeProcess(code=None, poll_code=None, wait_code=None))
    run3 = _start(world, order3)
    assert _wait_terminal(world["conn"], world["slug"], run3) == "failed"
    row3 = _run_row(world["conn"], world["slug"], run3)
    assert row3["exit_code"] is None
    assert row3["note"] == "外部进程未返回退出码，请检查执行器状态"


def test_pre_run_validation_failure_skips_runner(world, runner):
    order_id = _approved_order(world)
    (world["root"] / "artifacts" / "app" / "1.0.0.jar").unlink()
    run_id = _start(world, order_id)
    assert _wait_terminal(world["conn"], world["slug"], run_id) == "failed"
    row = _run_row(world["conn"], world["slug"], run_id)
    assert row["exit_code"] is None
    assert row["note"] == "执行前校验失败，请检查部署快照与执行器配置"
    assert runner.calls == [], "运行前校验失败不得启动子进程"
    logs = _logs(world["conn"], world["slug"], run_id)
    assert any("执行前校验失败" in item["line"] for item in logs)
    _wait_for_workdir_cleanup()


def test_timeout_terminates_process_and_records_null_exit_code(world, runner, monkeypatch):
    monkeypatch.setattr(deploy_executor, "DEPLOY_TIMEOUT_SECONDS", 0.12)
    order_id = _approved_order(world)
    unblock = threading.Event()
    proc = FakeProcess(code=None, poll_code=None, wait_code=None)

    def blocking_stdout():
        proc._unblock = unblock
        yield "started\n"
        assert unblock.wait(5), "超时终止未触发假进程解锁"
        # 终止后流关闭

    proc.stdout = blocking_stdout()
    runner.processes.append(proc)
    run_id = _start(world, order_id)
    assert _wait_terminal(world["conn"], world["slug"], run_id) == "failed"
    row = _run_row(world["conn"], world["slug"], run_id)
    assert row["exit_code"] is None
    assert row["note"] == "部署执行超时，已终止执行器进程"
    assert proc.terminated == 1
    assert proc.killed == 1, "pid 缺失时须回退 kill()"
    assert any("部署执行超时" in item["line"] for item in _logs(world["conn"], world["slug"], run_id))


def test_terminate_process_uses_process_group_and_skips_own_pid(monkeypatch):
    calls = []
    monkeypatch.setattr(deploy_executor.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    proc = FakeProcess(pid=424242)
    deploy_executor._terminate_process(proc)
    assert calls == [(424242, signal.SIGKILL)]
    assert proc.terminated == 1 and proc.killed == 0

    calls.clear()

    def fail_killpg(pid, sig):
        calls.append((pid, sig))
        raise ProcessLookupError

    monkeypatch.setattr(deploy_executor.os, "killpg", fail_killpg)
    proc2 = FakeProcess(pid=424242)
    deploy_executor._terminate_process(proc2)
    assert calls == [(424242, signal.SIGKILL)]
    assert proc2.killed == 1, "killpg 失败须回退 kill()"

    calls.clear()
    monkeypatch.setattr(deploy_executor.os, "killpg", lambda pid, sig: calls.append((pid, sig)))
    proc3 = FakeProcess(pid=os.getpid())
    deploy_executor._terminate_process(proc3)
    assert calls == [], "绝不能对自己所在进程组发 SIGKILL"
    assert proc3.killed == 1
    proc4 = FakeProcess(pid=None)
    deploy_executor._terminate_process(proc4)
    assert proc4.killed == 1


def test_process_exit_code_fallbacks():
    class Proc:
        def __init__(self, code=None, poll_result=None, wait_results=()):
            self.returncode = code
            self._poll_result = poll_result
            self._wait_results = list(wait_results)

        def poll(self):
            return self._poll_result

        def wait(self, timeout=None):
            value = self._wait_results.pop(0)
            if isinstance(value, Exception):
                raise value
            return value

    assert deploy_executor._process_exit_code(Proc(code=4)) == 4
    assert deploy_executor._process_exit_code(Proc(poll_result=5)) == 5
    assert deploy_executor._process_exit_code(
        Proc(wait_results=[subprocess.TimeoutExpired("x", 5), 6]),
    ) == 6
    assert deploy_executor._process_exit_code(
        Proc(wait_results=[TimeoutError(), None]),
    ) is None


def test_worker_survives_reader_exception_and_logs_sanitized_lines(world, runner):
    order_id = _approved_order(world)

    class ExplodingStream:
        def __init__(self):
            self._sent = False

        def __iter__(self):
            return self

        def __next__(self):
            if not self._sent:
                self._sent = True
                return "ok-line\n"
            raise RuntimeError("stream broke")

    secret_line = (
        "\x1b[31m红色\x1b[0m\x07 password=topsecretvalue "
        "api_key=key12345 https://user:pass@example.test/path "
        + "QUJD" * 25
        + " " + "长" * 5000
    )
    runner.processes.append(FakeProcess(
        stdout=ExplodingStream(),
        stderr=[secret_line + "\n"],
        code=0,
    ))
    run_id = _start(world, order_id)
    assert _wait_terminal(world["conn"], world["slug"], run_id) == "succeeded"
    logs = _logs(world["conn"], world["slug"], run_id)
    lines = [item["line"] for item in logs]
    assert "ok-line" in lines
    joined = "\n".join(lines)
    for secret in ("topsecretvalue", "key12345", "user:pass", "QUJDQUJDQUJD"):
        assert secret not in joined
    assert "\x1b" not in joined and "\x07" not in joined
    long_lines = [line for line in lines if line.endswith(LOG_LINE_TRUNCATED_SUFFIX)]
    assert len(long_lines) == 1
    assert len(long_lines[0]) == LOG_LINE_MAX_CHARS


def test_sanitize_line_rules():
    sanitized = deploy_executor._sanitize_line(
        "\x1b[1;32mgreen\x1b[0m\x01 token: 'abc123' password=secret99\n",
    )
    assert "green" in sanitized
    assert "\x1b" not in sanitized and "\x01" not in sanitized
    assert "abc123" not in sanitized and "secret99" not in sanitized
    assert deploy_executor._sanitize_line("https://u:p@example.test/x") == "https://***@example.test/x"
    digest = "sha256:" + "ab12" * 16
    assert deploy_executor._sanitize_line(digest) == digest
    line = deploy_executor._sanitize_line("长" * (LOG_LINE_MAX_CHARS + 200))
    assert len(line) == LOG_LINE_MAX_CHARS
    assert line.endswith(LOG_LINE_TRUNCATED_SUFFIX)
    assert deploy_executor._sanitize_line("   \n") == ""


def _writer(world, run_id, *, slug=None, conn=None):
    slug = slug or world["slug"]
    conn = conn or world["conn"]
    return deploy_executor._LogWriter(conn, all_scope(), slug, run_id)


def test_log_writer_line_and_byte_limits_and_batch_flush(world):
    conn, slug, requester = world["conn"], world["slug"], world["requester"]
    order_id = _approved_order(world)
    run_id = _insert_run(
        conn, slug, order_id=order_id, app_id=world["app_id"],
        environment_id=world["env_id"], requested_by=requester.id,
    )

    writer = _writer(world, run_id)
    writer.add("stdout", "\n")  # 空行不占预算
    assert _logs(conn, slug, run_id) == []
    for index in range(deploy_executor.LOG_FLUSH_LINES - 1):
        writer.add("stdout", f"batch-{index}\n")
    assert _logs(conn, slug, run_id) == [], "未到批大小不应落库"
    writer.add("stdout", f"batch-{deploy_executor.LOG_FLUSH_LINES - 1}\n")
    assert len(_logs(conn, slug, run_id)) == deploy_executor.LOG_FLUSH_LINES

    writer.flush()
    for index in range(deploy_executor.LOG_FLUSH_LINES, LOG_MAX_LINES + 50):
        writer.add("stdout", f"line-{index}\n")
    writer.flush()
    logs = _logs(conn, slug, run_id)
    assert len(logs) == LOG_MAX_LINES + 1
    assert [item["seq"] for item in logs] == list(range(1, LOG_MAX_LINES + 2))
    assert logs[-1]["stream"] == "system"
    assert logs[-1]["line"] == LOG_TRUNCATED_NOTICE
    assert all(item["line"].startswith(("batch-", "line-")) for item in logs[:LOG_MAX_LINES])
    row = _run_row(conn, slug, run_id)
    assert row["log_truncated"] == 1
    assert row["log_line_count"] == LOG_MAX_LINES + 1
    assert writer.truncated is True
    before = len(logs)
    writer.add("stdout", "after-truncated\n")
    writer.flush()
    assert len(_logs(conn, slug, run_id)) == before, "截断后只排空，不再入库"

    # 字节上限：每行 200 字节，到不了 2000 行就先撞 256 KiB
    order2 = _approved_order(world)
    run2 = _insert_run(
        conn, slug, order_id=order2, app_id=world["app_id"],
        environment_id=world["env_id"], requested_by=requester.id,
    )
    writer2 = _writer(world, run2)
    payload = "a" * 195
    index = 0
    while True:
        writer2.add("stdout", f"{payload}{index:05d}\n")
        index += 1
        if writer2.truncated:
            break
        assert index <= LOG_MAX_LINES + 1
    writer2.flush()
    logs2 = _logs(conn, slug, run2)
    entries = [item for item in logs2 if item["stream"] != "system" or item["line"] != LOG_TRUNCATED_NOTICE]
    assert sum(len(item["line"].encode("utf-8")) for item in entries) <= LOG_MAX_BYTES
    assert logs2[-1]["line"] == LOG_TRUNCATED_NOTICE
    assert _run_row(conn, slug, run2)["log_truncated"] == 1


def test_finish_run_uses_saved_requester_and_ip_and_is_conditional(world):
    conn, slug = world["conn"], world["slug"]
    _approved_order(world)
    requester = _make_user(conn, "将在结束后删除的执行人")
    # 重新用该用户提单并批准，然后删掉用户；运行行保存的 requested_by/ip 是审计唯一来源。
    own_order = _new_order(world, requester=requester)
    _approve_order(world, own_order)
    run_id = _insert_run(
        conn, slug, order_id=own_order, app_id=world["app_id"],
        environment_id=world["env_id"], requested_by=requester.id,
        requested_ip="198.51.100.23", status="queued",
    )
    assert users.delete(conn, requester.id)
    run = deploy_runs.get_run(all_scope(), conn, slug, run_id)
    assert deploy_executor._finish_run(
        all_scope(), conn, slug, run, expected=("queued",), status="failed",
        exit_code=5, note="手工终态",
    ) is True
    row = _run_row(conn, slug, run_id)
    assert row["status"] == "failed" and row["exit_code"] == 5
    assert row["note"] == "手工终态" and row["finished_at"]
    audits = _audits(conn, "deploy_run_finished", object_id=str(run_id))
    assert len(audits) == 1
    assert audits[0]["user_id"] == requester.id
    assert audits[0]["ip"] == "198.51.100.23"
    assert json.loads(audits[0]["detail_json"]) == {"status": "failed", "exit_code": 5}

    assert deploy_executor._finish_run(
        all_scope(), conn, slug, run, expected=("queued", "running"), status="succeeded",
        exit_code=0, note="",
    ) is False
    assert len(_audits(conn, "deploy_run_finished", object_id=str(run_id))) == 1
    assert deploy_executor._finish_run(
        all_scope(), conn, slug, run, expected=("queued",), status="interrupted",
        exit_code=None, note="",
    ) is False
    assert len(_audits(conn, "deploy_run_finished", object_id=str(run_id))) == 1

    # expected 与当前状态不匹配时同样不写
    order2 = _approved_order(world)
    run2 = _insert_run(
        conn, slug, order_id=order2, app_id=world["app_id"],
        environment_id=world["env_id"], requested_by=world["requester"].id,
        status="running",
    )
    run2_row = deploy_runs.get_run(all_scope(), conn, slug, run2)
    assert deploy_executor._finish_run(
        all_scope(), conn, slug, run2_row, expected=("queued",), status="failed",
        exit_code=None, note="",
    ) is False
    assert _run_row(conn, slug, run2)["status"] == "running"
    assert _audits(conn, "deploy_run_finished", object_id=str(run2)) == []


class _SyncThread:
    """同步执行 target 的假线程：用于验证 worker 先结束、mark 后补释放。"""

    def __init__(self, target, args=(), kwargs=None, **kwargs_ignored):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


@pytest.mark.parametrize("mode", ["constructor", "start"])
def test_thread_start_failure_compensates_to_failed_with_single_audit(world, monkeypatch, mode):
    order_id = _approved_order(world)

    class BoomThread:
        def __init__(self, *args, **kwargs):
            if mode == "constructor":
                raise RuntimeError("thread ctor failed")
            self._args = args

        def start(self):
            raise RuntimeError("thread start failed")

    monkeypatch.setattr(
        deploy_executor, "threading",
        types.SimpleNamespace(Lock=threading.Lock, Thread=BoomThread),
    )
    with pytest.raises(ValueError, match="部署线程启动失败，请新建需求单重试"):
        _start(world, order_id)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    rows = world["conn"].execute(
        "SELECT * FROM deploy_run WHERE scope=?", (world["slug"],),
    ).fetchall()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["status"] == "failed"
    assert row["started_at"] is None
    assert row["exit_code"] is None
    assert row["finished_at"]
    assert row["note"] == "部署线程启动失败，请新建需求单重试"
    started = _audits(world["conn"], "deploy_run_started", project_id=world["slug"])
    finished = _audits(world["conn"], "deploy_run_finished", project_id=world["slug"])
    assert len(started) == 1 and len(finished) == 1
    assert finished[0]["object_id"] == str(row["id"])
    assert json.loads(finished[0]["detail_json"]) == {"status": "failed", "exit_code": None}

    with pytest.raises(ValueError, match="需求单已有部署运行，不能重复执行"):
        _start(world, order_id)
    assert world["conn"].execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (order_id,),
    ).fetchone()["n"] == 1


def test_compensation_audit_failure_rolls_back_then_reconcile_is_idempotent(
    world, monkeypatch,
):
    order_id = _approved_order(world)

    class BoomThread:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("thread ctor failed")

    monkeypatch.setattr(
        deploy_executor, "threading",
        types.SimpleNamespace(Lock=threading.Lock, Thread=BoomThread),
    )
    flag = {"fail_finished": True}
    original_record = audit_dao.record_in_tx

    def flaky_record(conn, **kwargs):
        if flag["fail_finished"] and kwargs.get("action") == "deploy_run_finished":
            raise RuntimeError("audit boom")
        return original_record(conn, **kwargs)

    monkeypatch.setattr(audit_dao, "record_in_tx", flaky_record)
    with pytest.raises(ValueError, match="部署运行状态待核对，请刷新运行详情"):
        _start(world, order_id)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    row = dict(world["conn"].execute(
        "SELECT * FROM deploy_run WHERE scope=? AND order_id=?", (world["slug"], order_id),
    ).fetchone())
    assert row["status"] == "queued"
    assert row["finished_at"] is None and row["started_at"] is None
    assert len(_audits(world["conn"], "deploy_run_started", object_id=str(row["id"]))) == 1
    assert _audits(world["conn"], "deploy_run_finished", object_id=str(row["id"])) == []

    flag["fail_finished"] = False
    assert deploy_executor.reconcile_interrupted() == 1
    row = _run_row(world["conn"], world["slug"], row["id"])
    assert row["status"] == "interrupted"
    assert row["exit_code"] is None
    assert row["finished_at"]
    assert row["note"] == "服务重启，执行中断，不自动重试"
    finished = _audits(world["conn"], "deploy_run_finished", object_id=str(row["id"]))
    assert len(finished) == 1
    assert finished[0]["user_id"] == world["requester"].id
    assert finished[0]["ip"] == "127.0.0.1"
    assert json.loads(finished[0]["detail_json"]) == {"status": "interrupted", "exit_code": None}

    assert deploy_executor.reconcile_interrupted() == 0
    assert len(_audits(world["conn"], "deploy_run_finished", object_id=str(row["id"]))) == 1


def test_worker_finishes_before_handoff_mark_releases_lock_once(world, runner, monkeypatch):
    order_id = _approved_order(world)
    runner.processes.append(FakeProcess(stdout=["quick\n"], code=0))
    monkeypatch.setattr(
        deploy_executor, "threading",
        types.SimpleNamespace(Lock=threading.Lock, Thread=_SyncThread),
    )
    run_id = _start(world, order_id)
    assert _run_row(world["conn"], world["slug"], run_id)["status"] == "succeeded"
    assert not deploy_executor.DEPLOY_LOCK.locked(), "worker 先结束应由 mark() 补释放"
    assert len(_audits(
        world["conn"], "deploy_run_finished", object_id=str(run_id),
    )) == 1
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    deploy_executor.DEPLOY_LOCK.release()


def test_marked_handoff_keeps_worker_lock_until_worker_releases(world, monkeypatch):
    order_id = _approved_order(world)

    class StalledThread:
        last = None

        def __init__(self, target, args=(), kwargs=None, **ignored):
            self.target = target
            self.args = args
            self.kwargs = kwargs or {}
            StalledThread.last = self

        def start(self):
            pass  # 模拟线程已创建/start 成功但尚未执行

    monkeypatch.setattr(
        deploy_executor, "threading",
        types.SimpleNamespace(Lock=threading.Lock, Thread=StalledThread),
    )
    run_id = _start(world, order_id)
    assert deploy_executor.DEPLOY_LOCK.locked(), "交接后路由退出不得释放 worker 的锁"
    handoff = StalledThread.last.args[2]
    handoff.release_route()  # 即使路由再调用一次也不能释放
    assert deploy_executor.DEPLOY_LOCK.locked()
    run = deploy_runs.get_run(all_scope(), world["conn"], world["slug"], run_id)
    assert deploy_executor._finish_run(
        all_scope(), world["conn"], world["slug"], run, expected=("queued",),
        status="failed", exit_code=None, note="由测试收尾",
    )
    handoff.release_worker()
    assert not deploy_executor.DEPLOY_LOCK.locked()
    handoff.release_worker()
    handoff.release_route()
    assert not deploy_executor.DEPLOY_LOCK.locked()
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    deploy_executor.DEPLOY_LOCK.release()


def test_handoff_release_order_variants():
    # 路由先释放（未交接），之后 mark 不应二次释放
    handoff = deploy_executor._Handoff()
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    handoff.release_route()
    assert not deploy_executor.DEPLOY_LOCK.locked()
    handoff.mark()
    handoff.release_route()
    handoff.release_worker()
    assert not deploy_executor.DEPLOY_LOCK.locked()

    # worker 先释放（尚未 mark），mark 时补释放
    handoff2 = deploy_executor._Handoff()
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    handoff2.release_worker()
    assert deploy_executor.DEPLOY_LOCK.locked()
    handoff2.mark()
    assert not deploy_executor.DEPLOY_LOCK.locked()

    # 重复标记/释放不抛错
    handoff3 = deploy_executor._Handoff()
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    handoff3.mark()
    handoff3.mark()
    handoff3.release_worker()
    handoff3.release_worker()
    handoff3.release_route()
    assert not deploy_executor.DEPLOY_LOCK.locked()


@pytest.mark.parametrize("stage", ["claim", "create", "audit"])
def test_create_run_failure_rolls_back_and_order_remains_retryable(world, runner, monkeypatch, stage):
    order_id = _approved_order(world)
    fail = {"stage": stage}
    original_claim = deploy_orders.claim_execution_in_tx
    original_create = deploy_runs.create_in_tx
    original_record = audit_dao.record_in_tx

    def flaky_claim(*args, **kwargs):
        if fail["stage"] == "claim":
            return False
        return original_claim(*args, **kwargs)

    def flaky_create(*args, **kwargs):
        result = original_create(*args, **kwargs)
        if fail["stage"] == "create":
            raise RuntimeError("insert failed after write")
        return result

    def flaky_record(conn, **kwargs):
        if fail["stage"] == "audit" and kwargs.get("action") == "deploy_run_started":
            original_record(conn, **kwargs)
            raise RuntimeError("audit failed after write")
        return original_record(conn, **kwargs)

    monkeypatch.setattr(deploy_orders, "claim_execution_in_tx", flaky_claim)
    monkeypatch.setattr(deploy_runs, "create_in_tx", flaky_create)
    monkeypatch.setattr(audit_dao, "record_in_tx", flaky_record)

    expected = "需求单状态已变化，请刷新页面" if stage == "claim" else "创建部署运行失败，请稍后重试"
    with pytest.raises(ValueError, match=expected):
        _start(world, order_id)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    assert world["conn"].execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE scope=?", (world["slug"],),
    ).fetchone()["n"] == 0
    assert _audits(world["conn"], "deploy_run_started") == []
    order = deploy_orders.get_order(all_scope(), world["conn"], world["slug"], order_id)
    assert order["status"] == "approved" and order["run_id"] is None

    fail["stage"] = ""
    runner.processes.append(FakeProcess(code=0))
    run_id = _start(world, order_id)
    assert _wait_terminal(world["conn"], world["slug"], run_id) == "succeeded"
    assert len(_audits(world["conn"], "deploy_run_started", object_id=str(run_id))) == 1


def test_business_refusals_commit_evidence_without_run_and_release_lock(world):
    conn, slug = world["conn"], world["slug"]
    # 未批准订单拒绝
    pending = _new_order(world)
    with pytest.raises(ValueError, match="仅已批准且未过期的部署需求单可以执行"):
        _start(world, pending)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (pending,),
    ).fetchone()["n"] == 0

    # 已过期：落库 expired + 审计一次，重复调用不重复审计
    past = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    future = past + timedelta(hours=25)
    expired_order = _approved_order(world, now=past)
    with pytest.raises(ValueError, match="部署需求单已过期，请重新提交"):
        _start(world, expired_order, now=future)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    order = deploy_orders.get_order(all_scope(), conn, slug, expired_order)
    assert order["status"] == "expired" and order["run_id"] is None
    expired_audits = _audits(conn, "deploy_order_expired", object_id=expired_order)
    assert len(expired_audits) == 1
    assert json.loads(expired_audits[0]["detail_json"]) == {"spec_hash": order["spec_hash"]}
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (expired_order,),
    ).fetchone()["n"] == 0
    with pytest.raises(ValueError, match="部署需求单已过期，请重新提交"):
        _start(world, expired_order, now=future)
    assert len(_audits(conn, "deploy_order_expired", object_id=expired_order)) == 1

    # 快照不一致：提交快照拒绝审计后报错，无运行
    tampered = _approved_order(world)
    conn.execute(
        "UPDATE deploy_order SET spec_hash=? WHERE scope=? AND id=?",
        ("0" * 64, slug, tampered),
    )
    with pytest.raises(ValueError, match=deploy_workflow.SNAPSHOT_MISMATCH):
        _start(world, tampered)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    refused = _audits(conn, "deploy_snapshot_refused", project_id=slug, object_id=tampered)
    assert len(refused) == 1
    assert json.loads(refused[0]["detail_json"]) == {"reason": "spec_hash_mismatch"}
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (tampered,),
    ).fetchone()["n"] == 0


def test_snapshot_refused_for_missing_previous_rollback_source_rolls_back(world, runner):
    conn, slug = world["conn"], world["slug"]
    first_order = _approved_order(world, title="第一次部署")
    original = deploy_orders.get_order(all_scope(), conn, slug, first_order)
    runner.processes.append(FakeProcess(code=0))
    run1 = _start(world, first_order)
    assert _wait_terminal(conn, slug, run1) == "succeeded"

    # 破坏上一成功运行的订单快照：新运行创建事务应整笔回滚
    conn.execute(
        "UPDATE deploy_order SET spec_json=? WHERE scope=? AND id=?",
        ('{"app": {}}', slug, first_order),
    )
    second_order = _approved_order(world, title="第二次部署")
    with pytest.raises(ValueError, match="上一成功部署快照无法解析，已阻止本次执行"):
        _start(world, second_order)
    assert not deploy_executor.DEPLOY_LOCK.locked()
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (second_order,),
    ).fetchone()["n"] == 0
    started = _audits(conn, "deploy_run_started")
    assert [item["object_id"] for item in started] == [str(run1)]
    assert _audits(conn, "deploy_run_finished", object_id=str(second_order)) == []
    order = deploy_orders.get_order(all_scope(), conn, slug, second_order)
    assert order["status"] == "approved" and order["run_id"] is None

    # 恢复来源快照后重试成功，并固化回滚点
    conn.execute(
        "UPDATE deploy_order SET spec_json=?, spec_hash=? WHERE scope=? AND id=?",
        (original["spec_json"], original["spec_hash"], slug, first_order),
    )
    runner.processes.append(FakeProcess(code=0))
    run2 = _start(world, second_order)
    assert _wait_terminal(conn, slug, run2) == "succeeded"
    row2 = _run_row(conn, slug, run2)
    assert row2["rollback_source_run_id"] == run1
    payload, _, _ = _snapshot_payload(world, first_order)
    assert row2["rollback_spec_json"] == payload
    conn.execute(
        "UPDATE deploy_order SET spec_json=?, spec_hash=? WHERE scope=? AND id=?",
        (original["spec_json"], original["spec_hash"], slug, first_order),
    )
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_run WHERE order_id=?", (second_order,),
    ).fetchone()["n"] == 1


def test_rollback_point_selects_latest_succeeded_ignoring_failed_and_tie_break(world, runner):
    conn, slug, requester = world["conn"], world["slug"], world["requester"]
    artifact2 = _artifacts(conn, slug, requester.id, world["app_id"], "1.0.1")
    artifact3 = _artifacts(conn, slug, requester.id, world["app_id"], "1.0.2")

    order_a = _approved_order(world, artifact_id=world["artifact_id"], title="A")
    runner.processes.append(FakeProcess(code=0))
    run_a = _start(world, order_a)
    assert _wait_terminal(conn, slug, run_a) == "succeeded"
    conn.execute(
        "UPDATE deploy_run SET finished_at=? WHERE scope=? AND id=?",
        ("2026-03-01T00:00:00+08:00", slug, run_a),
    )

    order_c = _approved_order(world, artifact_id=artifact2, title="C")
    runner.processes.append(FakeProcess(code=0))
    run_c = _start(world, order_c)
    assert _wait_terminal(conn, slug, run_c) == "succeeded"
    conn.execute(
        "UPDATE deploy_run SET finished_at=? WHERE scope=? AND id=?",
        ("2026-03-10T00:00:00+08:00", slug, run_c),
    )

    order_d = _approved_order(world, artifact_id=artifact3, title="D")
    runner.processes.append(FakeProcess(code=0))
    run_d = _start(world, order_d)
    assert _wait_terminal(conn, slug, run_d) == "succeeded"
    conn.execute(
        "UPDATE deploy_run SET finished_at=? WHERE scope=? AND id=?",
        ("2026-03-10T00:00:00+08:00", slug, run_d),
    )

    # 更晚的 failed 运行不得作为回滚点
    order_f = _approved_order(world, artifact_id=world["artifact_id"], title="F")
    failed_run = _insert_run(
        conn, slug, order_id=order_f, app_id=world["app_id"],
        environment_id=world["env_id"], requested_by=requester.id,
        status="failed", finished_at="2026-03-20T00:00:00+08:00", exit_code=1,
    )
    assert failed_run > run_d

    order_x = _approved_order(world, artifact_id=world["artifact_id"], title="X")
    runner.processes.append(FakeProcess(code=0))
    run_x = _start(world, order_x)
    assert _wait_terminal(conn, slug, run_x) == "succeeded"
    row_x = _run_row(conn, slug, run_x)
    assert row_x["rollback_source_run_id"] == run_d, "同一完成时间应取更大运行 id"
    payload_d, _, _ = _snapshot_payload(world, order_d)
    assert row_x["rollback_spec_json"] == payload_d
    parsed = json.loads(row_x["rollback_spec_json"])
    assert set(parsed) == {"spec", "targets"}
    assert parsed["spec"]["artifact"]["version"] == "1.0.2"


# ------------------------------------------------------------------ Web 路由（权限 / CSRF / 再鉴别 / 渲染）

_RUN_LINK_RE = re.compile(r'href="[^"]*/runs/(\d+)">详情</a>')


@pytest.fixture
def web_env(server_app, world):
    """Web 用例环境：**server_app 必须先于 world**（先定 IIMS_DATA_DIR 再开库），
    这样 world/server_conn 打开的库与 create_app 绑定的是同一份数据目录。"""
    app, _ = server_app
    conn = world["conn"]
    slug = world["slug"]
    # world 建的用户按角色挂到项目上（路由按 membership 判能力）
    memberships.grant(conn, user_id=world["requester"].id, project_id=slug, role_code="project_admin")
    memberships.grant(conn, user_id=world["approver"].id, project_id=slug, role_code="project_admin")
    operator = _make_user(conn, "web-operator")
    viewer = _make_user(conn, "web-viewer")
    outsider = _make_user(conn, "web-outsider")
    memberships.grant(conn, user_id=operator.id, project_id=slug, role_code="operator")
    memberships.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
    memberships.grant(
        conn, user_id=outsider.id, project_id=world["other_project"].slug, role_code="project_admin",
    )
    # 第二套应用/环境（列表页 app_id/environment_id 筛选的真实下拉选项）
    app2_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["apps"],
        {"name": "第二应用", "kind": "application"}, user_id=world["requester"].id,
    )
    env2_id = deploy_assets.save_entry(
        all_scope(), conn, slug, BUILTIN_MODELS["environments"],
        {"name": "预发环境", "kind": "staging"}, user_id=world["requester"].id,
    )
    return {
        **world,
        "app": app,
        "base": f"/projects/{slug}/deploy",
        "operator": operator,
        "viewer": viewer,
        "outsider": outsider,
        "app2_id": app2_id,
        "env2_id": env2_id,
    }


def _web_login(app, username: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(app)
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    return client


def _web_csrf(client: TestClient, path: str) -> str:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return extract_csrf(response.text)


def _web_reauth(client: TestClient, password: str, next_url: str) -> None:
    page = client.get("/reauth")
    assert page.status_code == 200
    response = client.post(
        "/reauth",
        data={"csrf_token": extract_csrf(page.text), "password": password, "next": next_url},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _expire_reauth(conn, user_id: str) -> None:
    conn.execute(
        "UPDATE session SET reauth_at = ? WHERE user_id = ?",
        ("2000-01-01T00:00:00+08:00", user_id),
    )


def _web_execute(client: TestClient, env, order_id: str) -> int:
    detail = f"{env['base']}/orders/{order_id}"
    token = _web_csrf(client, detail)
    response = client.post(
        f"{detail}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"].endswith("/deploy/runs/") is False
    return int(response.headers["location"].rsplit("/", 1)[-1])


def _run_ids(text: str) -> set[int]:
    return {int(value) for value in _RUN_LINK_RE.findall(text)}


def test_web_execute_end_to_end_with_reauth_busy_and_rerun_guard(web_env, runner):
    env = web_env
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _web_login(env["app"], "web-operator")
    viewer = _web_login(env["app"], "web-viewer")
    order_id = _approved_order(env, title="端到端发布")

    # 按钮可见性：operator 有执行表单，viewer 没有
    op_page = operator.get(f"{base}/orders/{order_id}")
    assert op_page.status_code == 200
    assert f"{base}/orders/{order_id}/execute" in op_page.text
    v_page = viewer.get(f"{base}/orders/{order_id}")
    assert v_page.status_code == 200
    assert f"{base}/orders/{order_id}/execute" not in v_page.text

    # 锁忙：200 重渲染错误，不建运行，不释放别人的锁
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    try:
        token = _web_csrf(operator, f"{base}/orders/{order_id}")
        busy = operator.post(
            f"{base}/orders/{order_id}/execute", data={"csrf_token": token}, follow_redirects=False,
        )
        assert busy.status_code == 200
        assert "另一部署正在执行，请稍后重试" in busy.text
        assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0
        assert deploy_executor.DEPLOY_LOCK.locked(), "忙时拒绝不得释放持锁方"
    finally:
        deploy_executor.DEPLOY_LOCK.release()

    # 再鉴别过期 → 303 /reauth，不建运行
    _expire_reauth(conn, env["operator"].id)
    token = _web_csrf(operator, f"{base}/orders/{order_id}")
    blocked = operator.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert blocked.status_code == 303 and "/reauth" in blocked.headers["location"]
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0
    _web_reauth(operator, PASSWORD, f"{base}/orders/{order_id}")

    # 补办再鉴别后执行成功：303 到运行详情
    runner.processes.append(FakeProcess(
        stdout=["部署开始\n", "完成 100%\n"], stderr=["warn 行\n"], code=0,
    ))
    token = _web_csrf(operator, f"{base}/orders/{order_id}")
    ok = operator.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert ok.status_code == 303
    run_id = int(ok.headers["location"].rsplit("/", 1)[-1])
    assert ok.headers["location"] == f"{base}/runs/{run_id}"
    assert _wait_terminal(conn, slug, run_id) == "succeeded"

    row = _run_row(conn, slug, run_id)
    assert row["status"] == "succeeded" and row["exit_code"] == 0
    assert row["requested_by"] == env["operator"].id and row["requested_ip"]
    started = _audits(conn, "deploy_run_started", project_id=slug, object_id=str(run_id))
    assert len(started) == 1 and started[0]["user_id"] == env["operator"].id
    finished = _audits(conn, "deploy_run_finished", project_id=slug, object_id=str(run_id))
    assert len(finished) == 1
    assert json.loads(finished[0]["detail_json"]) == {"status": "succeeded", "exit_code": 0}

    # 运行详情页：日志原样可读、轮询属性在、无 innerHTML 注入面
    page = operator.get(f"{base}/runs/{run_id}")
    assert page.status_code == 200
    assert "部署开始" in page.text and "完成 100%" in page.text and "warn 行" in page.text
    assert "执行器退出码：0" in page.text
    assert "data-status-url" in page.text and "data-last-seq" in page.text
    assert "innerHTML" not in page.text

    # 同一需求单不允许二次执行
    again = operator.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert again.status_code == 200 and "已有部署运行" in again.text
    assert len(_audits(conn, "deploy_run_started", project_id=slug)) == 1


def test_web_execute_rejections_render_order_page(web_env):
    env = web_env
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _web_login(env["app"], "web-operator")

    # 待审批单：拒绝并重渲染
    pending = _new_order(env, title="还没批准")
    token = _web_csrf(operator, f"{base}/orders/{pending}")
    resp = operator.post(
        f"{base}/orders/{pending}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 200
    assert "仅已批准且未过期的部署需求单可以执行" in resp.text
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0

    # 快照被篡改：拒绝证据已提交 + 200 重渲染
    tampered = _approved_order(env, title="篡改快照单")
    conn.execute(
        "UPDATE deploy_order SET spec_hash=? WHERE scope=? AND id=?",
        ("0" * 64, slug, tampered),
    )
    token = _web_csrf(operator, f"{base}/orders/{tampered}")
    resp = operator.post(
        f"{base}/orders/{tampered}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 200
    assert deploy_workflow.SNAPSHOT_MISMATCH in resp.text
    assert len(_audits(conn, "deploy_snapshot_refused", object_id=tampered)) == 1
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0

    # 已过期单：惰性过期落库 + 审计一次 + 200 重渲染
    past = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    expired = _approved_order(env, title="过期单", now=past)
    token = _web_csrf(operator, f"{base}/orders/{expired}")
    resp = operator.post(
        f"{base}/orders/{expired}/execute", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 200
    assert "部署需求单已过期，请重新提交" in resp.text
    row = conn.execute(
        "SELECT status FROM deploy_order WHERE scope=? AND id=?", (slug, expired),
    ).fetchone()
    assert row["status"] == "expired"
    assert len(_audits(conn, "deploy_order_expired", object_id=expired)) == 1
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0


def test_web_auth_csrf_permissions_and_404(web_env):
    env = web_env
    conn, base = env["conn"], env["base"]
    other_slug = env["other_project"].slug
    order_id = _approved_order(env)

    # 未登录：页面与 JSON 一律 303 /login（写路由在 CSRF 之前就挡住）
    anon = TestClient(env["app"])
    for path in (f"{base}/runs", f"{base}/orders/{order_id}", f"{base}/runs/1/status.json"):
        resp = anon.get(path, follow_redirects=False)
        assert resp.status_code == 303, path
        assert "/login" in resp.headers["location"]
    resp = anon.post(
        f"{base}/orders/{order_id}/execute", data={}, follow_redirects=False,
    )
    assert resp.status_code == 303 and "/login" in resp.headers["location"]

    operator = _web_login(env["app"], "web-operator")
    viewer = _web_login(env["app"], "web-viewer")
    outsider = _web_login(env["app"], "web-outsider")

    # viewer 只读：页面可看，执行/回滚 POST 404
    assert viewer.get(f"{base}/runs").status_code == 200
    assert viewer.get(f"{base}/orders/{order_id}").status_code == 200
    assert viewer.get(f"{base}/runs/999999").status_code == 404
    token_v = _web_csrf(viewer, f"{base}/orders/{order_id}")
    assert viewer.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token_v}, follow_redirects=False,
    ).status_code == 404
    assert viewer.post(
        f"{base}/runs/999999/rollback", data={"csrf_token": token_v}, follow_redirects=False,
    ).status_code == 404

    # 缺 CSRF：400 且不建运行
    assert operator.post(
        f"{base}/orders/{order_id}/execute", data={}, follow_redirects=False,
    ).status_code == 400
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0

    # 再鉴别过期：303 /reauth 且不建运行
    _expire_reauth(conn, env["operator"].id)
    token_o = _web_csrf(operator, f"{base}/orders/{order_id}")
    resp = operator.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token_o}, follow_redirects=False,
    )
    assert resp.status_code == 303 and "/reauth" in resp.headers["location"]
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0

    # 不存在的订单 / 运行：404（权限不足与不存在同形）
    assert operator.get(f"{base}/orders/no-such-order").status_code == 404
    assert operator.get(f"{base}/runs/999999").status_code == 404
    assert operator.get(f"{base}/runs/999999/status.json").status_code == 404
    token = _web_csrf(operator, f"{base}/orders/new")
    assert operator.post(
        f"{base}/orders/no-such-order/execute", data={"csrf_token": token}, follow_redirects=False,
    ).status_code == 404
    assert operator.post(
        f"{base}/runs/999999/rollback", data={"csrf_token": token}, follow_redirects=False,
    ).status_code == 404

    # 外部项目成员：主项目一切 404
    assert outsider.get(f"{base}/runs").status_code == 404
    assert outsider.get(f"{base}/orders/{order_id}").status_code == 404
    token_out = _web_csrf(outsider, f"/projects/{other_slug}")
    assert outsider.post(
        f"{base}/orders/{order_id}/execute", data={"csrf_token": token_out}, follow_redirects=False,
    ).status_code == 404
    assert outsider.get(f"{base}/runs/999999/status.json").status_code == 404

    # 跨项目：本项目 operator 访问其他项目的部署记录 → 404
    assert operator.get(f"/projects/{other_slug}/deploy/runs").status_code == 404
    assert conn.execute("SELECT COUNT(*) AS n FROM deploy_run").fetchone()["n"] == 0


def test_web_runs_list_filters_pagination_and_escaping(web_env):
    env = web_env
    conn, slug, base = env["conn"], env["slug"], env["base"]
    requester_id = env["requester"].id
    client = _web_login(env["app"], "web-viewer")

    # 空态文案（部署变更历史保留 365 天）
    empty = client.get(f"{base}/runs")
    assert empty.status_code == 200
    assert "无部署运行记录（部署变更历史保留 365 天）" in empty.text

    def _add(title, *, status, queued_at, exit_code=None, app_id=None, environment_id=None, requested_by=None):
        order_id = _new_order(env, title=title)
        return _insert_run(
            conn, slug, order_id=order_id, app_id=app_id or env["app_id"],
            environment_id=environment_id or env["env_id"],
            requested_by=requested_by or requester_id, status=status,
            queued_at=queued_at, exit_code=exit_code,
        )

    # 本行带健康登记（§5.5 健康摘要列有展示位）；其余行默认未开启
    order_percent = _new_order(env, title="门户 100% 发布", health_check=True)
    run_percent = _insert_run(
        conn, slug, order_id=order_percent, app_id=env["app_id"],
        environment_id=env["env_id"], requested_by=requester_id, status="succeeded",
        queued_at="2026-12-01T10:00:00+08:00", exit_code=0,
    )
    run_plain = _add("门户 100X 发布", status="failed", queued_at="2026-12-15T10:00:00+08:00", exit_code=2)
    run_under = _add("配置 a_b 更新", status="running", queued_at="2026-12-20T10:00:00+08:00")
    run_wild = _add("配置 axb 更新", status="queued", queued_at="2026-12-22T10:00:00+08:00")
    run_app2 = _add("第二应用发布", status="succeeded", queued_at="2026-12-23T10:00:00+08:00",
                    app_id=env["app2_id"], environment_id=env["env2_id"], exit_code=0)
    run_ghost = _add("<script>XssTitle789</script>", status="interrupted",
                     queued_at="2026-12-24T10:00:00+08:00", requested_by="ghost-user-id")

    def _get(**params):
        resp = client.get(f"{base}/runs", params=params)
        assert resp.status_code == 200, resp.text
        return _run_ids(resp.text)

    # §5.5 列表列：审批状态与回滚点/健康摘要有展示位
    listing = client.get(f"{base}/runs")
    assert "审批状态" in listing.text and "回滚点 / 健康" in listing.text
    assert "待审批" in listing.text and "健康登记" in listing.text

    # LIKE 通配符按字面匹配：% 只中含字面 % 的那单，_ 不当任意通配
    assert _get(query="100%") == {run_percent}
    assert _get(query="a_b") == {run_under}

    # 状态 / 应用 / 环境
    assert _get(status="failed") == {run_plain}
    assert _get(status="bogus") == {run_percent, run_plain, run_under, run_wild, run_app2, run_ghost}
    assert _get(app_id=env["app2_id"]) == {run_app2}
    assert _get(environment_id=env["env2_id"]) == {run_app2}
    assert _get(app_id="missing-app") == {run_percent, run_plain, run_under, run_wild, run_app2, run_ghost}

    # 日期区间（queued_at 前 10 位）
    assert _get(date_from="2026-12-15", date_to="2026-12-20") == {run_plain, run_under}
    assert _get(date_from="2026-12-15", date_to="2026-12-20", status="failed") == {run_plain}

    # 按标题搜索
    assert _get(query="第二应用") == {run_app2}
    assert _get(query="99999999999") == set()

    # 非法输入被原样忽略 / 安全回显，不 500
    resp = client.get(f"{base}/runs", params={"query": "<script>Reflected999</script>", "status": "zzz"})
    assert resp.status_code == 200
    assert "<script>Reflected999</script>" not in resp.text
    assert "&lt;script&gt;Reflected999&lt;/script&gt;" in resp.text

    # 标题 XSS 转义 + 已删除执行人显示
    page = client.get(f"{base}/runs")
    assert "<script>XssTitle789</script>" not in page.text
    assert "&lt;script&gt;XssTitle789&lt;/script&gt;" in page.text
    assert page.text.count("已删除用户") >= 1

    # 分页：50 条/页
    for index in range(51):
        order_id = _new_order(env, title=f"批量发布 {index:03d}")
        _insert_run(
            conn, slug, order_id=order_id, app_id=env["app_id"], environment_id=env["env_id"],
            requested_by=requester_id, status="queued", queued_at="2026-12-25T10:00:00+08:00",
        )
    page1 = client.get(f"{base}/runs")
    ids1 = _run_ids(page1.text)
    assert len(ids1) == 50
    assert "下一页" in page1.text and "page=2" in page1.text
    page2 = client.get(f"{base}/runs", params={"page": "2"})
    ids2 = _run_ids(page2.text)
    assert len(ids2) == 7, "57 条运行 → 第 2 页应是剩下的 7 条"
    assert "下一页" not in page2.text and "上一页" in page2.text
    assert ids1 & ids2 == set()
    assert slug  # 保持 slug 引用（可读性）


def test_web_run_detail_status_json_and_pending_check(web_env):
    env = web_env
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _web_login(env["app"], "web-operator")

    order_a = _new_order(env, title="无健康登记单")
    run_a = _insert_run(
        conn, slug, order_id=order_a, app_id=env["app_id"], environment_id=env["env_id"],
        requested_by=env["requester"].id, status="failed", exit_code=None,
        note="部署执行失败，退出码 7",
    )
    order_b = _new_order(env, title="健康登记单", health_check=True)
    run_b = _insert_run(
        conn, slug, order_id=order_b, app_id=env["app_id"], environment_id=env["env_id"],
        requested_by=env["requester"].id, status="succeeded", exit_code=0, log_truncated=1,
    )
    with db.transaction(conn):
        deploy_runs.append_logs_in_tx(all_scope(), conn, slug, run_b, [
            ("system", "开始执行部署任务（执行器：script，目标数：1）"),
            ("stdout", "step 1 ok"),
            ("stderr", "warning: slow"),
        ], truncated=True)
    conn.execute(
        "INSERT INTO deploy_run_health (scope, run_id, asset_type, asset_key, status, verdict,"
        " inspection_run_id, checked_at, note) VALUES (?,?,?,?,?,?,?,?,?)",
        (slug, run_b, "host", "10.0.0.1", "pending", "", None, None, ""),
    )

    # failed / 无健康登记：退出码 —、note 可见、健康区空态、规格可见
    page_a = operator.get(f"{base}/runs/{run_a}")
    assert page_a.status_code == 200
    assert 'id="deploy-run-exit-code">—</dd>' in page_a.text
    assert "部署执行失败，退出码 7" in page_a.text
    assert "该需求单未开启部署后健康检查登记。" in page_a.text
    assert "演示应用" in page_a.text and "运行快照校验未通过" not in page_a.text

    # succeeded / 有日志与健康行：退出码显示 0、健康行渲染、截断标记、无轮询脚本
    page_b = operator.get(f"{base}/runs/{run_b}")
    assert page_b.status_code == 200
    assert 'id="deploy-run-exit-code">0</dd>' in page_b.text
    assert "日志已截断" in page_b.text
    assert "10.0.0.1" in page_b.text and "待巡检" in page_b.text
    assert 'data-last-seq="3"' in page_b.text
    assert "step 1 ok" in page_b.text
    assert "setTimeout(tick" not in page_b.text, "终态运行不应渲染轮询脚本"

    # status.json：契约键集精确、no-store、增量拉取
    resp = operator.get(f"{base}/runs/{run_b}/status.json")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store"
    data = resp.json()
    assert set(data) == {
        "run_id", "status", "status_label", "exit_code", "note", "queued_at",
        "started_at", "finished_at", "log_truncated", "log_line_count", "after_seq", "logs",
    }
    assert data["run_id"] == run_b
    assert data["status"] == "succeeded" and data["status_label"] == "成功"
    assert data["exit_code"] == 0
    assert data["log_truncated"] is True and data["log_line_count"] == 3
    assert data["after_seq"] == 0
    assert [entry["seq"] for entry in data["logs"]] == [1, 2, 3]
    assert all(set(entry) == {"seq", "stream", "line", "created_at"} for entry in data["logs"])
    inc = operator.get(f"{base}/runs/{run_b}/status.json", params={"after_seq": "1"}).json()
    assert inc["after_seq"] == 1
    assert [entry["seq"] for entry in inc["logs"]] == [2, 3]
    tail = operator.get(f"{base}/runs/{run_b}/status.json", params={"after_seq": "3"}).json()
    assert tail["logs"] == []
    assert operator.get(
        f"{base}/runs/{run_b}/status.json", params={"after_seq": "-1"},
    ).status_code == 422

    # 排队中的运行：无锁时提示"待核对"并渲染轮询脚本；持锁时不提示
    order_c = _new_order(env, title="排队中单")
    run_c = _insert_run(
        conn, slug, order_id=order_c, app_id=env["app_id"], environment_id=env["env_id"],
        requested_by=env["requester"].id, status="queued",
    )
    page_c = operator.get(f"{base}/runs/{run_c}")
    assert "运行状态待核对" in page_c.text
    assert "setTimeout(tick" in page_c.text
    assert deploy_executor.DEPLOY_LOCK.acquire(blocking=False)
    try:
        page_locked = operator.get(f"{base}/runs/{run_c}")
        assert page_locked.status_code == 200
        assert "运行状态待核对" not in page_locked.text
    finally:
        deploy_executor.DEPLOY_LOCK.release()

    # 快照损坏：隐藏冻结规格
    conn.execute(
        "UPDATE deploy_order SET spec_json='{\"app\": {}}' WHERE scope=? AND id=?",
        (slug, order_b),
    )
    broken = operator.get(f"{base}/runs/{run_b}")
    assert broken.status_code == 200
    assert "运行快照校验未通过" in broken.text
    assert "演示应用" not in broken.text


def test_web_rollback_creates_pending_order_needing_other_approval(web_env, runner):
    env = web_env
    conn, slug, base = env["conn"], env["slug"], env["base"]
    operator = _web_login(env["app"], "web-operator")
    viewer = _web_login(env["app"], "web-viewer")
    approver = _web_login(env["app"], "approver")

    runner.processes.append(FakeProcess(stdout=["v1\n"], code=0))
    order1 = _approved_order(env, title="第一次发布")
    run1 = _web_execute(operator, env, order1)
    assert _wait_terminal(conn, slug, run1) == "succeeded"

    # 首次部署：无回滚基线、无回滚按钮
    page1 = operator.get(f"{base}/runs/{run1}")
    assert page1.status_code == 200
    assert "无回滚基线（首次部署）" in page1.text
    assert f"{base}/runs/{run1}/rollback" not in page1.text

    runner.processes.append(FakeProcess(stdout=["v2\n"], code=0))
    order2 = _approved_order(env, title="第二次发布")
    run2 = _web_execute(operator, env, order2)
    assert _wait_terminal(conn, slug, run2) == "succeeded"
    row2 = _run_row(conn, slug, run2)
    assert row2["rollback_source_run_id"] == run1

    # 第二次运行：operator 可见回滚表单，viewer 不可见且 POST 404
    page2 = operator.get(f"{base}/runs/{run2}")
    assert f"{base}/runs/{run2}/rollback" in page2.text
    assert "仍需另一名管理员批准" in page2.text
    page2v = viewer.get(f"{base}/runs/{run2}")
    assert "/rollback" not in page2v.text
    token_v = _web_csrf(viewer, f"{base}/runs/{run2}")
    assert viewer.post(
        f"{base}/runs/{run2}/rollback", data={"csrf_token": token_v}, follow_redirects=False,
    ).status_code == 404

    # operator 提交回滚 → 303 到新需求单（待审批）
    token = _web_csrf(operator, f"{base}/runs/{run2}")
    resp = operator.post(
        f"{base}/runs/{run2}/rollback", data={"csrf_token": token}, follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    new_order_id = resp.headers["location"].rsplit("/", 1)[-1]
    row = conn.execute(
        "SELECT * FROM deploy_order WHERE scope=? AND id=?", (slug, new_order_id),
    ).fetchone()
    assert row["status"] == "pending_approval"
    assert row["rollback_of_run_id"] == run2
    assert row["requested_by"] == env["operator"].id
    assert row["title"].startswith("回滚：")
    audits = _audits(conn, "deploy_rollback_requested", object_id=new_order_id)
    assert len(audits) == 1
    assert json.loads(audits[0]["detail_json"]) == {
        "source_run_id": run2, "source_order_id": order2, "new_order_id": new_order_id,
    }
    new_page = operator.get(f"{base}/orders/{new_order_id}")
    assert new_page.status_code == 200
    assert "回滚来源运行" in new_page.text and "待审批" in new_page.text

    # 回滚单不绕过审批：申请人（operator 无 EDIT 能力）→ 404；他人批准 → 303
    token_self = _web_csrf(operator, f"{base}/orders/{new_order_id}")
    assert operator.post(
        f"{base}/orders/{new_order_id}/approve",
        data={"csrf_token": token_self, "note": "自己批"}, follow_redirects=False,
    ).status_code == 404
    token_peer = _web_csrf(approver, f"{base}/orders/{new_order_id}")
    peer = approver.post(
        f"{base}/orders/{new_order_id}/approve",
        data={"csrf_token": token_peer, "note": "同意回滚"}, follow_redirects=False,
    )
    assert peer.status_code == 303
    assert conn.execute(
        "SELECT status FROM deploy_order WHERE scope=? AND id=?", (slug, new_order_id),
    ).fetchone()["status"] == "approved"

    # 非终态运行不可回滚
    order3 = _new_order(env, title="第三单")
    run3 = _insert_run(
        conn, slug, order_id=order3, app_id=env["app_id"], environment_id=env["env_id"],
        requested_by=env["requester"].id, status="queued",
    )
    token3 = _web_csrf(operator, f"{base}/runs/{run3}")
    resp3 = operator.post(
        f"{base}/runs/{run3}/rollback", data={"csrf_token": token3}, follow_redirects=False,
    )
    assert resp3.status_code == 200
    assert "仅已结束的部署运行可基于回滚点新建需求单" in resp3.text

    # 终态但无回滚点的运行：明确报没有可用快照
    token1 = _web_csrf(operator, f"{base}/runs/{run1}")
    resp1 = operator.post(
        f"{base}/runs/{run1}/rollback", data={"csrf_token": token1}, follow_redirects=False,
    )
    assert resp1.status_code == 200
    assert "该运行没有可用的回滚快照" in resp1.text
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM deploy_order WHERE scope=? AND rollback_of_run_id IS NOT NULL",
        (slug,),
    ).fetchone()["n"] == 1


def test_post_terminal_registers_health_only_after_lock_release(world, monkeypatch):
    """健康登记在锁释放后执行；登记异常被吞掉，不影响调用方。"""
    calls = []
    fake = types.ModuleType("iims_server.deploy_health")

    def register_after_run(scope, run_id, conn):
        calls.append((scope, run_id))
        assert not deploy_executor.DEPLOY_LOCK.locked(), "登记健康前必须已释放部署锁"
        assert scope.project_ids == frozenset({world["slug"]})
        conn.close()

    fake.register_after_run = register_after_run
    monkeypatch.setitem(sys.modules, "iims_server.deploy_health", fake)
    monkeypatch.setattr(iims_server, "deploy_health", fake, raising=False)
    deploy_executor._post_terminal(123, world["slug"])
    assert [run_id for _, run_id in calls] == [123]

    # 登记抛错也不许外抛
    def boom(scope, run_id, conn):
        conn.close()
        raise RuntimeError("健康登记失败")

    fake.register_after_run = boom
    deploy_executor._post_terminal(124, world["slug"])


def test_lifespan_reconciles_leftover_runs_as_interrupted(web_env, monkeypatch):
    """lifespan：进入 TestClient 即触发重启核对，把遗留 queued/running 置为 interrupted。"""
    env = web_env
    conn, slug = env["conn"], env["slug"]
    order_id = _new_order(env, title="重启核对单")
    run_id = _insert_run(
        conn, slug, order_id=order_id, app_id=env["app_id"], environment_id=env["env_id"],
        requested_by=env["requester"].id, status="running",
    )
    started: list[bool] = []
    monkeypatch.setattr(scheduler, "start", lambda **kwargs: started.append(True) or True)
    monkeypatch.setattr(scheduler, "stop", lambda: None)
    with TestClient(env["app"]) as client:
        assert client.get("/healthz").status_code == 200
    row = _run_row(conn, slug, run_id)
    assert row["status"] == "interrupted"
    assert row["note"] == "服务重启，执行中断，不自动重试"
    assert row["exit_code"] is None and row["finished_at"]
    finished = _audits(conn, "deploy_run_finished", project_id=slug, object_id=str(run_id))
    assert len(finished) == 1
    assert finished[0]["user_id"] == env["requester"].id
    assert json.loads(finished[0]["detail_json"]) == {"status": "interrupted", "exit_code": None}
    assert started == [True], "核对之后调度器应照常启动"


def test_lifespan_survives_reconcile_failure(server_app, server_conn, monkeypatch):
    """重启核对自身异常被 lifespan 吞掉：应用照常启动、调度器照常起。"""
    app, _ = server_app
    failures: list[bool] = []

    def boom():
        failures.append(True)
        raise RuntimeError("核对爆炸")

    started: list[bool] = []
    monkeypatch.setattr(deploy_executor, "reconcile_interrupted", boom)
    monkeypatch.setattr(scheduler, "start", lambda **kwargs: started.append(True) or True)
    monkeypatch.setattr(scheduler, "stop", lambda: None)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
    assert failures == [True]
    assert started == [True]
