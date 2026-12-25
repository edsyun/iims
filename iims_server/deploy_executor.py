"""部署执行：全局锁交接、后台运行、日志清洗与重启核对。"""

from __future__ import annotations

import logging
import os
import queue
import re
import signal
import sqlite3
import subprocess
import threading
import time

from . import db, deploy_workflow, paths
from .core import log_view
from .dao import audit as audit_dao
from .dao import deploy_orders, deploy_runs
from .dao import projects as projects_dao
from .dao.scope import Scope, for_projects
from .deploy_adapters import (
    ADAPTERS,
    LOG_LINE_MAX_CHARS,
    LOG_LINE_TRUNCATED_SUFFIX,
    LOG_MAX_BYTES,
    LOG_MAX_LINES,
    LOG_TRUNCATED_NOTICE,
    cleanup_files,
    cleanup_workdir,
    create_workdir,
)
from .models import now_text, parse_text

_logger = logging.getLogger(__name__)

#: 全局部署并发为 1（跨项目共用）
DEPLOY_LOCK = threading.Lock()
DEPLOY_TIMEOUT_SECONDS = 1800
LOG_FLUSH_LINES = 20
LOG_FLUSH_INTERVAL = 0.2

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-_])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class _Handoff:
    """路由与 worker 之间的一次性锁交接。

    只有持有者释放一次：路由在未交接前的退出路径通过 ``release_route`` 释放；
    线程 ``start()`` 成功后 ``mark()`` 把释放责任移交给 worker（``release_worker``）。
    若 worker 极快结束、先于 ``mark()`` 调用 ``release_worker``，由 ``mark()`` 立即补释放。
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._marked = False
        self._worker_done = False
        self._released = False

    def _release_once_locked(self) -> None:
        if self._released:
            return
        self._released = True
        if DEPLOY_LOCK.locked():
            try:
                DEPLOY_LOCK.release()
            except RuntimeError:
                pass

    def mark(self) -> None:
        with self._guard:
            self._marked = True
            if self._worker_done:
                self._release_once_locked()

    def release_route(self) -> None:
        with self._guard:
            if self._marked:
                return
            self._release_once_locked()

    def release_worker(self) -> None:
        with self._guard:
            self._worker_done = True
            if not self._marked:
                return
            self._release_once_locked()


def spawn_process(argv: list[str], env: dict[str, str], cwd: str):
    """启动外部执行器进程（新会话/进程组，不经过 shell）。"""
    return subprocess.Popen(
        argv,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=cwd,
        start_new_session=True,
    )


def _sanitize_line(raw) -> str:
    text = str(raw).rstrip("\r\n")
    text = _ANSI_RE.sub("", text)
    text = _CTRL_RE.sub("", text)
    text = log_view.mask_sensitive(text, deployment=True)
    if not text.strip():
        return ""
    if len(text) > LOG_LINE_MAX_CHARS:
        keep = max(0, LOG_LINE_MAX_CHARS - len(LOG_LINE_TRUNCATED_SUFFIX))
        text = text[:keep] + LOG_LINE_TRUNCATED_SUFFIX
    return text


class _LogWriter:
    """带行数/字节上限的批量日志写入器。"""

    def __init__(
        self, conn: sqlite3.Connection, scope: Scope, project_id: str, run_id: int,
    ) -> None:
        self._conn = conn
        self._scope = scope
        self._project_id = project_id
        self._run_id = run_id
        self._buffer: list[tuple[str, str]] = []
        self._lines = 0
        self._bytes = 0
        self.truncated = False

    def add(self, stream: str, raw) -> None:
        if stream not in ("stdout", "stderr", "system"):
            stream = "system"
        if self.truncated:
            return
        text = _sanitize_line(raw)
        if text == "":
            return
        size = len(text.encode("utf-8"))
        if self._lines + 1 > LOG_MAX_LINES or self._bytes + size > LOG_MAX_BYTES:
            self.truncated = True
            self._buffer.append(("system", LOG_TRUNCATED_NOTICE))
            self.flush()
            return
        self._buffer.append((stream, text))
        self._lines += 1
        self._bytes += size
        if len(self._buffer) >= LOG_FLUSH_LINES:
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        entries = self._buffer
        self._buffer = []
        with db.transaction(self._conn):
            deploy_runs.append_logs_in_tx(
                self._scope, self._conn, self._project_id, self._run_id,
                entries, truncated=self.truncated,
            )


def _reader(stream_name: str, handle, sink: queue.Queue) -> None:
    try:
        for line in handle:
            sink.put((stream_name, line))
    except Exception:
        pass
    finally:
        sink.put((stream_name, None))


def _terminate_process(proc) -> None:
    terminate = getattr(proc, "terminate", None)
    if callable(terminate):
        try:
            terminate()
        except Exception:
            pass
    wait = getattr(proc, "wait", None)
    if callable(wait):
        try:
            wait(timeout=2)
        except Exception:
            pass
    pid = getattr(proc, "pid", None)
    killed_group = False
    if isinstance(pid, int) and pid > 0 and pid != os.getpid():
        try:
            os.killpg(pid, signal.SIGKILL)
            killed_group = True
        except Exception:
            killed_group = False
    if not killed_group:
        kill = getattr(proc, "kill", None)
        if callable(kill):
            try:
                kill()
            except Exception:
                pass


def _process_exit_code(proc):
    code = getattr(proc, "returncode", None)
    if code is not None:
        return code
    poll = getattr(proc, "poll", None)
    if callable(poll):
        try:
            code = poll()
        except Exception:
            code = None
        if code is not None:
            return code
    wait = getattr(proc, "wait", None)
    if callable(wait):
        try:
            code = wait(timeout=5)
        except Exception:
            try:
                code = wait()
            except Exception:
                code = None
    return code


def _collect_process(proc, writer: _LogWriter) -> tuple[str, int | None, str]:
    sink: queue.Queue = queue.Queue()
    alive = 0
    for name in ("stdout", "stderr"):
        handle = getattr(proc, name, None)
        if handle is None:
            continue
        alive += 1
        thread = threading.Thread(
            target=_reader, args=(name, handle, sink), daemon=True,
            name=f"deploy-log-{name}",
        )
        thread.start()
    timed_out = False
    deadline = time.monotonic() + DEPLOY_TIMEOUT_SECONDS
    last_flush = time.monotonic()
    while alive > 0:
        try:
            stream_name, line = sink.get(timeout=0.05)
        except queue.Empty:
            now = time.monotonic()
            if not timed_out and now >= deadline:
                timed_out = True
                _terminate_process(proc)
            if now - last_flush >= LOG_FLUSH_INTERVAL:
                writer.flush()
                last_flush = now
            continue
        if line is None:
            alive -= 1
            continue
        writer.add(stream_name, line)
        now = time.monotonic()
        if now - last_flush >= LOG_FLUSH_INTERVAL:
            writer.flush()
            last_flush = now
        if not timed_out and now >= deadline:
            timed_out = True
            _terminate_process(proc)
    writer.flush()
    if timed_out:
        return "failed", None, "部署执行超时，已终止执行器进程"
    code = _process_exit_code(proc)
    if code is None:
        return "failed", None, "外部进程未返回退出码，请检查执行器状态"
    if code == 0:
        return "succeeded", 0, ""
    return "failed", int(code), f"部署执行失败，退出码 {int(code)}"


def _create_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *,
    user_id: str, ip: str, now=None,
) -> int:
    error = ""
    run_id = 0
    with db.transaction(conn):
        stamp = now_text(now)
        moment = parse_text(stamp)
        order = deploy_orders.get_order(scope, conn, project_id, order_id)
        if order is None:
            raise PermissionError
        if deploy_workflow.effective_status(order, now=moment) == "expired":
            deploy_workflow.expire_order_in_tx(
                scope, conn, project_id, order, user_id=user_id, ip=ip, stamp=stamp,
            )
            error = "部署需求单已过期，请重新提交"
        elif order["run_id"] is not None:
            error = "需求单已有部署运行，不能重复执行"
        elif order["status"] != "approved":
            error = "仅已批准且未过期的部署需求单可以执行"
        else:
            try:
                spec, _targets = deploy_workflow.frozen_snapshot(scope, conn, project_id, order)
            except ValueError:
                deploy_workflow.record_snapshot_refusal_in_tx(
                    conn, project_id, order, user_id=user_id, ip=ip,
                )
                error = deploy_workflow.SNAPSHOT_MISMATCH
            else:
                if not deploy_orders.claim_execution_in_tx(
                    scope, conn, project_id, order_id, stamp=stamp,
                ):
                    error = "需求单状态已变化，请刷新页面"
                else:
                    rollback_source_run_id = None
                    rollback_spec_json = ""
                    source = deploy_runs.latest_succeeded(
                        scope, conn, project_id,
                        app_id=order["app_id"], environment_id=order["environment_id"],
                    )
                    if source is not None:
                        source_order = deploy_orders.get_order(
                            scope, conn, project_id, source["order_id"],
                        )
                        if source_order is None:
                            raise ValueError("上一成功部署快照无法解析，已阻止本次执行")
                        try:
                            source_spec, source_targets = deploy_workflow.frozen_snapshot(
                                scope, conn, project_id, source_order,
                            )
                            source_resources = deploy_orders.list_resources(
                                scope, conn, project_id, source_order["id"],
                            )
                            payload = deploy_workflow.canonical_payload(
                                source_spec, source_targets, source_resources,
                            ).decode("utf-8")
                        except (ValueError, UnicodeDecodeError):
                            raise ValueError("上一成功部署快照无法解析，已阻止本次执行") from None
                        rollback_source_run_id = source["id"]
                        rollback_spec_json = payload
                    executor_kind = spec["template"]["executor_kind"]
                    run_id = deploy_runs.create_in_tx(
                        scope, conn, project_id,
                        {
                            "order_id": order_id,
                            "app_id": order["app_id"],
                            "environment_id": order["environment_id"],
                            "status": "queued",
                            "executor_kind": executor_kind,
                            "requested_by": user_id,
                            "requested_ip": ip[:200],
                            "queued_at": stamp,
                            "rollback_source_run_id": rollback_source_run_id,
                            "rollback_spec_json": rollback_spec_json,
                        },
                    )
                    audit_dao.record_in_tx(
                        conn, action="deploy_run_started", project_id=project_id,
                        user_id=user_id, ip=ip, object_type="deploy_run",
                        object_id=str(run_id),
                        detail={
                            "order_id": order_id,
                            "executor_kind": executor_kind,
                            "spec_hash": order["spec_hash"],
                        },
                    )
    if error:
        raise ValueError(error)
    return run_id


def start_deploy(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *,
    user_id: str, ip: str, reauthenticate, now=None,
) -> int:
    scope.require(project_id)
    if projects_dao.get(scope, conn, project_id) is None:
        raise PermissionError
    if deploy_orders.get_order(scope, conn, project_id, order_id) is None:
        raise PermissionError
    reauthenticate()
    if not DEPLOY_LOCK.acquire(blocking=False):
        raise ValueError("另一部署正在执行，请稍后重试")
    handoff = _Handoff()
    try:
        try:
            run_id = _create_run(
                scope, conn, project_id, order_id, user_id=user_id, ip=ip, now=now,
            )
        except (ValueError, PermissionError):
            raise
        except Exception as exc:
            _logger.error(
                "创建部署运行失败 project=%s order=%s 阶段=创建 异常=%s",
                project_id, order_id, type(exc).__name__,
            )
            raise ValueError("创建部署运行失败，请稍后重试") from None
        try:
            worker = threading.Thread(
                target=_worker, args=(project_id, run_id, handoff),
                name=f"deploy-worker-{run_id}", daemon=True,
            )
            worker.start()
        except Exception:
            run = deploy_runs.get_run(scope, conn, project_id, run_id)
            try:
                if run is None or not _finish_run(
                    scope, conn, project_id, run, expected=("queued",),
                    status="failed", exit_code=None,
                    note="部署线程启动失败，请新建需求单重试",
                ):
                    raise RuntimeError("补偿条件不满足")
            except Exception as exc:
                _logger.error(
                    "部署线程启动失败补偿失败 run_id=%s 阶段=补偿 异常=%s",
                    run_id, type(exc).__name__,
                )
                raise ValueError("部署运行状态待核对，请刷新运行详情") from None
            handoff.release_route()
            try:
                _post_terminal(run_id, project_id)
            except Exception:
                pass
            raise ValueError("部署线程启动失败，请新建需求单重试") from None
        handoff.mark()
        return run_id
    finally:
        handoff.release_route()


def _finish_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run: dict, *,
    expected: tuple[str, ...], status: str, exit_code: int | None, note: str,
    now=None,
) -> bool:
    with db.transaction(conn):
        stamp = now_text(now)
        changed = deploy_runs.finish_in_tx(
            scope, conn, project_id, run["id"], expected=expected, status=status,
            stamp=stamp, exit_code=exit_code, note=note,
        )
        if not changed:
            return False
        audit_dao.record_in_tx(
            conn, action="deploy_run_finished", project_id=project_id,
            user_id=run["requested_by"], ip=run["requested_ip"],
            object_type="deploy_run", object_id=str(run["id"]),
            detail={"status": status, "exit_code": exit_code},
        )
    return True


def _post_terminal(run_id: int, project_id: str) -> None:
    assert not DEPLOY_LOCK.locked(), "调用部署收尾前必须已释放部署锁"
    try:
        from . import deploy_health
    except ImportError:
        return
    conn = None
    try:
        conn = db.connect(paths.db_file())
        deploy_health.register_after_run(for_projects((project_id,)), run_id, conn)
    except Exception:
        _logger.exception(
            "部署运行终态健康登记失败 run_id=%s project=%s", run_id, project_id,
        )
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _worker(project_id: str, run_id: int, handoff: _Handoff) -> None:
    conn = None
    workdir = None
    cleanup: list[str] = []
    proc = None
    try:
        try:
            conn = db.connect(paths.db_file())
        except Exception as exc:
            _logger.error(
                "部署运行无法连接数据库 run_id=%s 阶段=连接 异常=%s",
                run_id, type(exc).__name__,
            )
            return
        scope = for_projects((project_id,))
        try:
            with db.transaction(conn):
                started = deploy_runs.start_running_in_tx(
                    scope, conn, project_id, run_id, stamp=now_text(),
                )
        except Exception as exc:
            _logger.error(
                "部署运行转入执行中失败 run_id=%s 阶段=启动 异常=%s",
                run_id, type(exc).__name__,
            )
            return
        if not started:
            return
        run = deploy_runs.get_run(scope, conn, project_id, run_id)
        order = (
            deploy_orders.get_order(scope, conn, project_id, run["order_id"])
            if run is not None else None
        )
        writer = _LogWriter(conn, scope, project_id, run_id)
        kind = run["executor_kind"] if run is not None else ""
        status, exit_code, note = "failed", None, "部署执行异常，请查看服务日志"
        try:
            if run is None or order is None:
                raise ValueError("运行时快照缺失")
            spec, targets = deploy_workflow.frozen_snapshot(scope, conn, project_id, order)
            kind = spec["template"]["executor_kind"]
            workdir = create_workdir()
            argv, env, cwd, cleanup = ADAPTERS[kind].build_invocation(
                spec, targets, workdir, paths.deploy_root(),
            )
        except Exception as exc:
            _logger.warning(
                "部署执行前校验失败 run_id=%s kind=%s 异常=%s",
                run_id, kind, type(exc).__name__,
            )
            status, exit_code, note = "failed", None, "执行前校验失败，请检查部署快照与执行器配置"
        else:
            try:
                writer.add(
                    "system",
                    f"开始执行部署任务（执行器：{kind}，目标数：{len(targets)}）",
                )
                proc = spawn_process(argv, env, cwd)
            except Exception as exc:
                _logger.warning(
                    "部署进程启动失败 run_id=%s kind=%s 异常=%s",
                    run_id, kind, type(exc).__name__,
                )
                status, exit_code, note = "failed", None, "外部进程启动失败，请检查部署环境与执行器配置"
            else:
                try:
                    status, exit_code, note = _collect_process(proc, writer)
                except Exception as exc:
                    _logger.error(
                        "部署进程日志处理异常 run_id=%s kind=%s 异常=%s",
                        run_id, kind, type(exc).__name__,
                    )
                    status, exit_code, note = "failed", None, "部署执行异常，请查看服务日志"
        try:
            if exit_code is not None and status != "failed":
                writer.add("system", f"执行器退出码：{exit_code}")
            elif note:
                writer.add("system", f"执行结束：{note}")
            writer.flush()
        except Exception as exc:
            _logger.error(
                "部署日志收尾写入失败 run_id=%s 阶段=日志 异常=%s",
                run_id, type(exc).__name__,
            )
        if run is not None:
            changed = False
            try:
                changed = _finish_run(
                    scope, conn, project_id, run, expected=("running",),
                    status=status, exit_code=exit_code, note=note,
                )
            except Exception as exc:
                _logger.error(
                    "部署终态提交失败 run_id=%s 阶段=终态 异常=%s",
                    run_id, type(exc).__name__,
                )
            if changed:
                handoff.release_worker()
                try:
                    _post_terminal(run_id, project_id)
                except Exception:
                    pass
    except Exception as exc:
        _logger.error(
            "部署执行线程异常 run_id=%s 阶段=执行 异常=%s",
            run_id, type(exc).__name__,
        )
    finally:
        if proc is not None:
            for name in ("stdout", "stderr"):
                handle = getattr(proc, name, None)
                close = getattr(handle, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        pass
        if cleanup:
            cleanup_files(cleanup)
        if workdir is not None:
            cleanup_workdir(workdir)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        handoff.release_worker()


def reconcile_interrupted() -> int:
    """服务启动核对：把遗留的 queued/running 运行置为 interrupted（幂等）。"""
    processed = 0
    try:
        conn = db.connect(paths.db_file())
    except Exception as exc:
        _logger.error("部署运行启动核对无法连接数据库 阶段=连接 异常=%s", type(exc).__name__)
        return 0
    try:
        for entry in projects_dao.list_management_directory(conn):
            slug = entry.slug
            scope = for_projects((slug,))
            try:
                unfinished = deploy_runs.list_unfinished(scope, conn, slug)
            except Exception as exc:
                _logger.error(
                    "部署运行启动核对读取失败 project=%s 阶段=核对 异常=%s",
                    slug, type(exc).__name__,
                )
                continue
            for run in unfinished:
                try:
                    changed = _finish_run(
                        scope, conn, slug, run, expected=("queued", "running"),
                        status="interrupted", exit_code=None,
                        note="服务重启，执行中断，不自动重试",
                    )
                except Exception as exc:
                    _logger.error(
                        "部署运行启动核对提交失败 run_id=%s project=%s 阶段=核对 异常=%s",
                        run["id"], slug, type(exc).__name__,
                    )
                    continue
                if not changed:
                    continue
                processed += 1
                try:
                    _post_terminal(run["id"], slug)
                except Exception:
                    pass
        return processed
    finally:
        try:
            conn.close()
        except Exception:
            pass


__all__ = [
    "DEPLOY_LOCK",
    "DEPLOY_TIMEOUT_SECONDS",
    "spawn_process",
    "start_deploy",
    "reconcile_interrupted",
]
