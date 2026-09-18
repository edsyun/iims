# iims_server/executor.py
"""巡检执行器（S3）：复用 `iims.core` 引擎，全局并发 1，重入跳过，停止不落盘。

线程模型（**两条路别混**）：

- **同步路径**（`start_run` / `request_stop` / 审计）：只走形参 ``conn``——它是路由注入的
  每请求连接，在本调用线程内合法。
- **异步路径**（worker 线程体）：worker **自己开一条连接**（``db.connect(paths.db_file())``），
  ``finally`` 里关。为什么不复用请求连接：``sqlite3.connect()`` 的 ``check_same_thread``
  默认 True（``iims_server/db.py`` 没关它），跨线程 execute 会抛 ``ProgrammingError``；
  而且 ``deps.get_conn`` 是每请求连接、响应结束就 ``close()``，daemon worker 比请求活得久。
  连接自持之后就不需要 ContextVar 了（它本来就只是为了把连接递进 worker）。

分工：

- ``start_run`` 同步插行、非阻塞抢锁、起 daemon 线程，返回 ``run_id``；
- ``_worker`` 载入检查项 → 跑 core 引擎 → 落盘 → 写终态；**任何异常都兜底成 fail**；
- ``request_stop`` 置 ``stop_requested`` 并 set 轮次级 Event，worker 在**下一个**检查点退出。

秘密边界：DB 实例口令只在 worker 内存里解密存活，**不进日志、不进审计、不进报告路径**。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime

from iims.core import db_engine, engine
from iims.core import report as core_report

from . import db, paths, secretstore
from .dao import audit as audit_dao
from .dao import inspection_runs as runs_dao
from .dao import instances as instances_dao
from .dao import targets as targets_dao
from .dao.scope import Scope, internal_scope
from .models import as_core_instance, as_core_target

__all__ = [
    "INSPECTION_LOCK",
    "RunNotStoppableError",
    "start_run",
    "request_stop",
    "get_run",
    "current_run_id",
]

logger = logging.getLogger(__name__)

#: 全局并发 1（设计 D12）：同一时刻只允许一个巡检轮次在跑。
#:
#: ⚠️ **只有 `start_run` 碰这把锁**（非阻塞抢一次，抢到就一直持有到 `_worker` 收尾时释放）。
#: 为什么不让 worker 自己 `with INSPECTION_LOCK:`：`threading.Lock` **不可重入**，请求线程
#: 抢到之后 worker 再抢同一把会**永久死锁**——worker 卡在 `acquire`，行永远停在 ``running``
#: （实测踩到过）。所以"谁能跑"的判定与"谁去跑"必须在同一个调用点完成。
#:
#: **进程内**锁；多副本不挡（已知限制，见设计 §6.3）。刻意与
#: `host_collect.COLLECTION_LOCK` **分开**：主机采集不该被一轮巡检长时间堵住，反之亦然
#: （两者写的是不同的表，没有互斥需求）。
INSPECTION_LOCK = threading.Lock()

#: 保护下面两个模块级变量的**元数据锁**（与 `INSPECTION_LOCK` 是两码事）。
_META_LOCK = threading.Lock()

#: 正在跑的 run_id（诊断 / 错误文案用）；worker 退出时清回 None。
_current_run_id: int | None = None
#: run_id → 停止信号；worker 退出即 pop。
_stop_events: dict[int, threading.Event] = {}


class RunNotStoppableError(RuntimeError):
    """轮次不在 running 状态，无法停止（路由转 409）。"""


# ---------- 同步路径 ----------


def start_run(
    slug: str,
    kind: str,
    user,
    *,
    conn: sqlite3.Connection,
    ip: str = "",
) -> int:
    """启动一轮巡检；返回 ``run_id``（抢不到锁时返回**被跳过**那一行的 id）。

    Args:
        slug: 项目 slug。
        kind: ``'http'`` 或 ``'db'``。
        user: 触发者 ``User``（或直接给 username 字符串——DAO 级测试就这么用）；
            这里取 ``getattr(user, "username", user)`` 写 ``triggered_by``。
        conn: 路由注入的每请求连接（同步路径专用）。
        ip: 客户端 IP，进审计（带 ``project_id`` 的审计行必须同时有 ``user_id`` 与 ``ip``）。
    """
    if kind not in ("http", "db"):
        raise ValueError(f"kind 必须是 'http' 或 'db'，收到 {kind!r}")
    username = getattr(user, "username", user)

    run_id = runs_dao.create(slug=slug, kind=kind, triggered_by=username, conn=conn)

    # "抢执行权"与"登记正在跑的轮次"必须在**同一个临界区**里：否则两个并发请求可能都看到
    # 锁是空的、各自起一个 worker（一个跑、一个阻塞），就破了"全局并发 1"。
    global _current_run_id
    user_id, detail = _audit_fields(user, kind)
    with _META_LOCK:
        if not INSPECTION_LOCK.acquire(blocking=False):
            # 重入：上一轮还在跑 → 本轮立刻收尾成 skipped（详情页会显示原因）。
            busy = _current_run_id
            reason = (
                f"上一轮巡检还在跑（run_id={busy}），本轮已跳过"
                if busy is not None
                else "巡检执行器正忙，本轮已跳过"
            )
            runs_dao.mark_skipped(run_id, reason, conn=conn)
            audit_dao.record(
                conn,
                action="start_manual_inspection",
                user_id=user_id,
                object_type="run",
                object_id=str(run_id),
                project_id=slug,
                detail=detail,
                ip=ip,
            )
            return run_id

        _current_run_id = run_id
        stop_event = threading.Event()
        _stop_events[run_id] = stop_event
        threading.Thread(
            target=_worker,
            args=(run_id, slug, kind, stop_event),
            name=f"inspection-run-{run_id}",
            daemon=True,
        ).start()

    audit_dao.record(
        conn,
        action="start_manual_inspection",
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=slug,
        detail=detail,
        ip=ip,
    )
    return run_id


def request_stop(
    run_id: int,
    *,
    conn: sqlite3.Connection,
    user=None,
    ip: str = "",
) -> None:
    """协同停止：置 ``stop_requested`` + set Event。

    Raises:
        RunNotStoppableError: 轮次不在 ``running``（路由转 409）。
    """
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    if row["status"] != "running":
        raise RunNotStoppableError(f"轮次 #{run_id} 当前状态是 {row['status']}，不能停止")
    runs_dao.request_stop(run_id, conn=conn)
    event = _stop_events.get(run_id)
    if event is not None:
        event.set()
    user_id, detail = _audit_fields(user, row["kind"])
    audit_dao.record(
        conn,
        action="stop_manual_inspection",
        user_id=user_id,
        object_type="run",
        object_id=str(run_id),
        project_id=row["project_slug"],
        detail=detail,
        ip=ip,
    )


def get_run(run_id: int, scope: Scope, *, conn: sqlite3.Connection) -> sqlite3.Row:
    """轮次详情；越权/不存在 → ``PermissionError``（路由统一 404，无存在性 oracle）。"""
    return runs_dao.get(scope, run_id, conn=conn)


def current_run_id() -> int | None:
    """正在跑的 run_id；没有则 ``None``（诊断 / 测试用）。"""
    return _current_run_id


# ---------- 异步路径（worker 线程体） ----------


def _worker(run_id: int, slug: str, kind: str, stop_event: threading.Event) -> None:
    """后台线程体：自开连接、跑引擎、落盘、写终态。**绝不**把异常抛出线程。

    ⚠️ **不碰 `INSPECTION_LOCK`**：那是请求线程抢的（见模块级锁的说明）。
    """
    conn = db.connect(paths.db_file())
    try:
        items = _load_items(slug, kind, conn)
        result = _run_core(kind, items, stop_event.is_set)
        if stop_event.is_set():
            # 停止 = 用户主动放弃：**不落盘**（设计 D20：停止后不产生误导性报告）
            _finish(run_id, "stopped", "", conn)
            return
        rel_path = _write_report(result, slug, _project_name(slug, conn))
        verdict = "ok" if result.fail_count() == 0 else "fail"
        _finish(run_id, verdict, rel_path, conn)
    except Exception:  # noqa: BLE001 —— worker 绝不把异常抛出线程之外
        logger.exception("巡检轮次 #%s 执行失败", run_id)
        _finish_safely(run_id, "fail")
    finally:
        global _current_run_id
        with _META_LOCK:
            if _current_run_id == run_id:
                _current_run_id = None
            _stop_events.pop(run_id, None)
            # 执行权必须**无条件**还回去：即使上面的终态写入也失败了，也不能让锁永远锁着。
            if INSPECTION_LOCK.locked():
                INSPECTION_LOCK.release()
        conn.close()


def _finish_safely(run_id: int, status: str) -> None:
    """异常路径的终态写入：**再开一条连接**，失败也只记日志（绝不再抛）。"""
    try:
        conn = db.connect(paths.db_file())
        try:
            _finish(run_id, status, "", conn)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        logger.exception("巡检轮次 #%s 的终态写入也失败了", run_id)


def _finish(run_id: int, status: str, report_path: str, conn: sqlite3.Connection) -> None:
    """写终态（只在行仍是 running 时生效，避免覆盖并发写下的状态）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status=?, finished_at=?, report_path=?, "
            "stop_requested=0 WHERE id=? AND status='running'",
            (
                status,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                report_path or None,
                run_id,
            ),
        )


# ---------- 载入 / 执行 / 落盘 ----------


def _load_items(slug: str, kind: str, conn: sqlite3.Connection) -> list:
    """项目下的全部检查项 → core 模型。

    ⚠️ ``list_for_project`` 返回**全量（含停用）**：过滤 ``enabled`` 是 core 引擎自己的事
    （`inspection_runner` 会跳过 disabled，但仍把它们放进报告）。这里**不**再过滤一遍，
    否则"停用项显示成从未巡检过"会与桌面端口径不一致。

    DB 路径要逐条解密口令：AAD 必须是 ``(行主键 id, 项目 slug)``——与 ``instances_dao``
    写入时用的完全一致，写错会抛"密钥不匹配"这种极具误导性的错误。
    """
    scope = internal_scope()
    if kind == "http":
        rows = targets_dao.list_for_project(scope, conn, slug)
        return [as_core_target(row) for row in rows]

    rows = instances_dao.list_for_project(scope, conn, slug)
    master_key = secretstore.load_master_key()
    if master_key is None:
        raise RuntimeError(
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），"
            "无法解密数据库实例口令"
        )
    return [
        as_core_instance(
            row,
            secretstore.decrypt_secret(
                row.password_enc, master_key, record_id=row.id, project_id=slug,
            ),
        )
        for row in rows
    ]


def _run_core(kind: str, items: list, should_stop):
    """跑 core 引擎；返回 ``InspectionReport`` 或 ``DbInspectionReport``。

    **模块级函数**：测试用 ``monkeypatch.setattr(executor, "_run_core", ...)`` 注入假引擎，
    从而**绝不**连真实目标（AGENTS.md §2 第 2 条）。
    """
    if kind == "http":
        return engine.run_inspection(items, should_stop=should_stop)
    return db_engine.run_db_inspection(items, should_stop=should_stop)


def _write_report(result, slug: str, project_name: str) -> str:
    """落盘自包含 HTML；返回库里的**相对路径**（数据目录搬家后链接仍有效）。

    文件名与标题都走 `iims.core.report` 的唯一实现（AGENTS.md §5）：
    ``<项目名>_<当地日>.html``，当天重跑**覆盖同一份**（与桌面端一致）。
    """
    abs_path = core_report.write_html_report(
        result, reports_dir=paths.reports_dir() / slug, project_name=project_name,
    )
    return f"reports/{slug}/{abs_path.name}"


def _project_name(slug: str, conn: sqlite3.Connection) -> str:
    """报告标题/文件名用的项目名；查不到就退回 slug（不抛）。"""
    row = conn.execute("SELECT name FROM project WHERE slug=?", (slug,)).fetchone()
    return (row["name"] if row else "") or slug


# ---------- 审计 ----------
#
# ⚠️ ``action=`` 必须在每个调用点写成**字面量**：`tests/test_server_audit_labels.py`
# 用 AST 扫全部 ``audit_dao.record(...)`` 调用点，非字面量会让中文标签守卫**扫不到**它
# （那条守卫刻意不静默跳过——写在变量里正好把这次要防的漂移藏起来）。
# 所以这里只抽公共字段，调用点各自写 action。


def _actor(user) -> tuple[str, str]:
    """从 ``User``（或裸 username 字符串）取 ``(user_id, username)``。

    ``user_id`` 取 ``user.id``（UUID，带 project_id 的审计行必须有它）；username 进 detail，
    用户被删后审计页仍能显示是谁触发的。
    """
    if user is None:
        return "", ""
    return getattr(user, "id", ""), getattr(user, "username", user)


def _audit_fields(user, kind: str) -> tuple[str, dict]:
    """审计的公共实参：``(user_id, detail)``；``kind`` 是 ``'http'`` / ``'db'``。

    故意**不**把 ``action`` 也收进来：那样调用点就得写 ``action=action``，AST 守卫扫不到
    字面量（见本节开头的说明）。
    """
    user_id, username = _actor(user)
    return user_id, {"kind": kind, "triggered_by": username}
