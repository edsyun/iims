# iims_server/dao/inspection_runs.py
"""inspection_run 表 DAO（S3 巡检执行器）。

约束（与既有 DAO 同款）：
- **读函数**（``get`` / ``latest_completed``）：``scope`` 是第一个位置参数且无默认值
  （``tests/test_server_memberships.py`` 的元用例遍历整个 ``dao/`` 钉住它）。
- **写函数**（``create`` / ``mark_skipped`` / ``update_progress`` / ``request_stop`` /
  ``mark_orphan_fail``）：**不接 scope**——调用方是执行器或调度器（已经内部许可）。
  唯一例外是巡检历史页的 ``archive_batch``：它由**人工治理动作**触发，行级过滤必须走
  DAO（AGENTS §2 第 9 条），所以带 `scope` 且排在第一位。

行级过滤语义：``get`` 越权 → ``PermissionError``（继承自 ``Scope.allows`` 的拒绝；
路由层已有"越权 → 404"的统一处理器，与 TargetNotFoundError 同款对外字节一致）。

库细节：``inspection_run.project_slug`` 是 slug（FK → ``project(slug)``）；
``triggered_by`` 是 username（FK → ``user.username``，与现有 audit 同款）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta

from iims_server.core.host_thresholds import (
    KIND_BAD,
    KIND_UNKNOWN,
    KIND_WATCH,
    host_verdict,
)

from .. import db
from ..models import now_text
from . import item_results as item_results_dao
from .scope import Scope

__all__ = [
    "create",
    "mark_skipped",
    "update_progress",
    "request_stop",
    "get",
    "latest_completed",
    "consecutive_failures",
    "latest_running",
    "recent_completed_runs",
    "previous_started_at",
    "window_hours_for_run",
    "archive_batch",
    "count_history_runs",
    "list_history_runs",
    "list_stuck",
    "mark_orphan_fail",
]


#: 启动期判定 "running 行是否成了孤儿" 的窗口（与 host_collect 心跳 15min 对齐）
_STUCK_AFTER = timedelta(minutes=15)


def create(slug: str, kind: str, triggered_by: str, *,
           conn: sqlite3.Connection) -> int:
    """INSERT 一行 status='running'；返回 run_id。"""
    with db.transaction(conn):
        cur = conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, triggered_by, "
            "started_at, status) VALUES (?,?,?,?, 'running')",
            (slug, kind, triggered_by, now_text()),
        )
        return int(cur.lastrowid)


def mark_skipped(run_id: int, skip_reason: str, *,
                 conn: sqlite3.Connection) -> None:
    """同行的 UPDATE：status='skipped' + skip_reason + finished_at。

    仅当行仍处于 ``running`` 时才更新——防御性：避免重入罕见竞态下被覆盖。
    """
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='skipped', finished_at=?, "
            "skip_reason=? WHERE id=? AND status='running'",
            (now_text(), skip_reason, run_id),
        )


def update_progress(run_id: int, done: int, total: int, *,
                    conn: sqlite3.Connection) -> None:
    """进度更新；不动 finished_at。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET progress_done=?, progress_total=? "
            "WHERE id=? AND status='running'",
            (done, total, run_id),
        )


def request_stop(run_id: int, *, conn: sqlite3.Connection) -> None:
    """置 stop_requested=1；不动 status（status 由 worker 协同改写）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET stop_requested=1 "
            "WHERE id=? AND status='running'",
            (run_id,),
        )


def get(scope: Scope, run_id: int, *,
       conn: sqlite3.Connection) -> sqlite3.Row:
    """按 scope 过滤：用户 scope 不含该项目 → ``PermissionError``（路由转 404）。

    行不存在时也抛 ``PermissionError``——与 TargetNotFoundError 同款，避免"存在性 oracle"。
    """
    row = conn.execute(
        "SELECT * FROM inspection_run WHERE id=?", (run_id,),
    ).fetchone()
    if row is None:
        raise PermissionError(f"run_id={run_id} 不存在")
    if not scope.allows(row["project_slug"]):
        raise PermissionError(f"run_id={run_id} 不在可见范围")
    return row


def latest_completed(scope: Scope, slug: str, *,
                     conn: sqlite3.Connection) -> sqlite3.Row | None:
    """项目页摘要用：该项目最近一条 ``status IN ('ok','fail')`` 的轮次；``LIMIT 1``。

    用 ``scope.require`` 走标准防御；越权 → ``PermissionError``。

    **排序必须带 ``id DESC`` 破并列**：`started_at` 只到秒，同一秒内跑两轮（或测试里连着造几轮）
    时 `ORDER BY started_at DESC` 会**任意**返回其中一条——实测踩到：三轮失败里返回了第 1 轮，
    于是"最新一轮"的判断与连续失败计数全错（通知会推错的那一条）。
    """
    scope.require(slug)
    return conn.execute(
        "SELECT * FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok','fail') ORDER BY started_at DESC, id DESC LIMIT 1",
        (slug,),
    ).fetchone()


def consecutive_failures(
    scope: Scope, slug: str, run_id: int, *, conn: sqlite3.Connection,
) -> int:
    """按轮次 ID 回数失败，正常、停止和跳过打断；不看通知状态。"""
    scope.require(slug)
    rows = conn.execute(
        "SELECT status FROM inspection_run WHERE project_slug = ? AND id <= ? "
        "AND status IN ('ok','fail','stopped','skipped') ORDER BY id DESC",
        (slug, run_id),
    )
    streak = 0
    for row in rows:
        if row["status"] != "fail":
            break
        streak += 1
    return streak


def latest_running(scope: Scope, slug: str, *,
                   conn: sqlite3.Connection) -> sqlite3.Row | None:
    """项目当前 ``running`` 的轮次（项目页「一键巡检」卡片显示"正在巡检"用，2026-11-22）。

    正常情况下同项目同时至多一个 running（全局并发 1 + 重入跳过）；孤儿 running 行
    由启动期 `list_stuck` / `mark_orphan_fail` 收尾。排序带 ``id DESC`` 破同秒并列
    （与 :func:`latest_completed` 同款，见那里的实测踩坑注释）。

    ``scope.require`` 走标准防御；越权 → ``PermissionError``。
    """
    scope.require(slug)
    return conn.execute(
        "SELECT * FROM inspection_run WHERE project_slug=? AND status='running' "
        "ORDER BY started_at DESC, id DESC LIMIT 1",
        (slug,),
    ).fetchone()


def _parse_started_at(value) -> datetime | None:
    """``started_at`` 是 ``now_text()`` 写的 ISO 串（带时区偏移）；解析失败返回 None。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def previous_started_at(
    scope: Scope, conn: sqlite3.Connection, slug: str, run_id: int,
) -> datetime | None:
    """同一项目**上一轮**巡检的开始时间（按 id 倒序取，id 是自增主键）。

    用途（2026-12-08）：慢 SQL「本轮窗口」的唯一口径来源——采集侧据此给 Doris
    算窗口执行次数（`slow_sql_since`），告警侧据此把计数归一成「次/小时」。
    两处共用本函数，避免"采集用一套窗口、告警用另一套"。

    按 ``id`` 而不是 ``started_at`` 取上一轮：同一秒内的两轮会让时间比较并列，
    ``id`` 单调且不会并列。本轮不存在 / 无上一轮 / 时间戳损坏 → ``None``（不可得）。
    """
    scope.require(slug)
    current = conn.execute(
        "SELECT started_at FROM inspection_run WHERE id = ? AND project_slug = ?",
        (run_id, slug),
    ).fetchone()
    if current is None:
        return None
    previous = conn.execute(
        "SELECT started_at FROM inspection_run "
        "WHERE project_slug = ? AND id < ? ORDER BY id DESC LIMIT 1",
        (slug, run_id),
    ).fetchone()
    if previous is None:
        return None
    return _parse_started_at(previous["started_at"])


def window_hours_for_run(
    scope: Scope, conn: sqlite3.Connection, slug: str, run_id: int,
) -> float | None:
    """本轮巡检相对上一轮的窗口长度（小时）；不可得返回 ``None``。

    与 :func:`previous_started_at` 同源（同一份"上一轮"定义），只是多取本轮开始时间
    做差。窗口 ≤ 0（时钟回拨 / 同秒两轮）按不可得处理——速率会因此变成无穷大。
    """
    scope.require(slug)
    current = conn.execute(
        "SELECT started_at FROM inspection_run WHERE id = ? AND project_slug = ?",
        (run_id, slug),
    ).fetchone()
    if current is None:
        return None
    previous = previous_started_at(scope, conn, slug, run_id)
    started = _parse_started_at(current["started_at"])
    if previous is None or started is None:
        return None
    hours = (started - previous).total_seconds() / 3600.0
    return hours if hours > 0 else None


def recent_completed_runs(
    scope: Scope, slug: str, *, limit: int = 10, conn: sqlite3.Connection,
) -> list[dict]:
    """查询该项目最近 ``limit`` 次**已完成**轮次的统计摘要。

    返回按 ``started_at DESC, id DESC`` 倒序，每条 dict 包含：
    ``id``, ``started_at``, ``finished_at``, ``status``, ``kind`` 与三个板块的
    ``{http,db,host}_{ok,fail,warn,total}``。

    统计口径（**逐项真实结果**，来自 ``item_result`` 表）：

    - ``http_*``：每个 应用巡检一行；``ok``/``fail`` 按 ``verdict`` 数；
      ``warn`` 数的是 ``detail_json.warning`` 为真（证书预警）的行——**预警与
      ``ok`` 重叠**，一个"正常但有证书预警"的项同时计入 ``http_ok`` 与 ``http_warn``；
      ``http_total`` 是行数，**不是** ``ok+fail+warn``（求和会把同一个目标算两遍）。
    - ``db_*``：与 http 同形，预警标志是 ``detail_json.warnings`` 非空（容量预警）。
    - ``host_*``：``kind='hosts'`` 是**单行快照**，逐台主机的结论由
      :func:`iims_server.core.host_thresholds.host_verdict` 现算后互斥分档
      （UNKNOWN→fail、WATCH/BAD→warn、其余→ok），``host_total`` = 快照里的主机数。
      **绝不另写一套阈值**——与报告顶部概览卡片同一口径。

    **旧数据回退**（承重）：这一轮**一行 ``item_result`` 都没有**时（``item_result``
    表建立之前的轮次，或测试里直接写 SQL 造的轮次），没有逐项结论可读，退回旧的
    粗粒度映射——``status='ok'`` → 三个板块各 ``ok=1``，``'fail'`` → 各 ``fail=1``，
    ``warn=0``，并把该板块的 ``*_total`` 记为 ``1``。这样老轮次仍是一条"有过一次巡检"
    的事实，而不是"0 个目标、0 个失败"的假话。

    ``scope.require`` 走标准防御；越权 → ``PermissionError``。
    """
    scope.require(slug)
    rows = conn.execute(
        "SELECT id, started_at, finished_at, status, kind "
        "FROM inspection_run WHERE project_slug=? "
        "AND status IN ('ok', 'fail') "
        "ORDER BY started_at DESC, id DESC LIMIT ?",
        (slug, limit),
    ).fetchall()

    run_ids = [row["id"] for row in rows]

    # 哪些轮次**一行结果都没有**（旧数据 / 测试直接造的轮次）→ 走粗粒度回退。
    # 单独一条小查询：只取 run_id，不把 item_result 的明细（可能很大）拉回来。
    runs_with_rows: set[int] = set()
    #: ``run_id -> {"http": 计数, "db": 计数}``；结果行按 (run_id, kind) 一次分组查回。
    panel_stats: dict[int, dict[str, dict[str, int]]] = {}
    if run_ids:
        placeholders = ",".join("?" * len(run_ids))
        runs_with_rows = {
            int(r["run_id"])
            for r in conn.execute(
                f"SELECT DISTINCT run_id FROM item_result WHERE run_id IN ({placeholders})",
                run_ids,
            ).fetchall()
        }
        # 单条分组查询取回 http/db 逐项行（**避免 N+1**）；detail_json 在 Python 侧解析。
        for item in conn.execute(
            f"SELECT run_id, kind, verdict, detail_json FROM item_result "
            f"WHERE run_id IN ({placeholders}) AND kind IN ('http', 'db')",
            run_ids,
        ).fetchall():
            stats = panel_stats.setdefault(
                int(item["run_id"]), {},
            ).setdefault(item["kind"], {"ok": 0, "fail": 0, "warn": 0, "total": 0})
            stats["total"] += 1
            if item["verdict"] == "ok":
                stats["ok"] += 1
            elif item["verdict"] == "fail":
                stats["fail"] += 1
            if _item_warned(item["kind"], item["detail_json"]):
                stats["warn"] += 1

    result = []
    for row in rows:
        run_id = int(row["id"])
        if run_id not in runs_with_rows:
            # 旧数据回退：没有逐项结果可用，只能按整轮 status 粗粒度记一次（三个板块同款）。
            is_ok = row["status"] == "ok"
            coarse = {
                "ok": 1 if is_ok else 0,
                "fail": 0 if is_ok else 1,
                "warn": 0,
                "total": 1,
            }
            http = dict(coarse)
            db = dict(coarse)
            host = dict(coarse)
        else:
            http = panel_stats.get(run_id, {}).get(
                "http", {"ok": 0, "fail": 0, "warn": 0, "total": 0},
            )
            db = panel_stats.get(run_id, {}).get(
                "db", {"ok": 0, "fail": 0, "warn": 0, "total": 0},
            )
            host = _host_counts(run_id, conn)
        result.append({
            "id": run_id,
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "status": row["status"],
            "kind": row["kind"],
            "http_ok": http["ok"],
            "http_fail": http["fail"],
            "http_warn": http["warn"],
            "http_total": http["total"],
            "db_ok": db["ok"],
            "db_fail": db["fail"],
            "db_warn": db["warn"],
            "db_total": db["total"],
            "host_ok": host["ok"],
            "host_fail": host["fail"],
            "host_warn": host["warn"],
            "host_total": host["total"],
        })
    return result


def _item_warned(kind: str, detail_json: str | None) -> bool:
    """一行 ``item_result`` 是否带预警标志（http 看 ``warning``、db 看 ``warnings``）。

    ``detail_json`` 读不懂时按"无预警"处理：坏一行不能把整张趋势表打成 500。
    预警**不影响** ``ok``/``fail`` 的归属（容量预警不改变 verdict，AGENTS.md §4 第 1 条）。
    """
    try:
        detail = json.loads(detail_json or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(detail, dict):
        return False
    if kind == "http":
        return bool(detail.get("warning"))
    return bool(detail.get("warnings"))


def _host_counts(run_id: int, conn: sqlite3.Connection) -> dict[str, int]:
    """一轮的主机分档计数：读 ``kind='hosts'`` 快照，逐台走 ``host_verdict``。

    分档与 ``iims_server/core/report.py::_overview_panel_state`` **逐字一致**
    （UNKNOWN→fail、WATCH/BAD→warn、其余→ok），互斥不重叠。
    这一轮有结果行、但没有主机快照（那一轮没采主机）→ 全 0：那是"真的没采"，
    与"老数据什么都没有"（由调用方的粗粒度回退兜住）是两件事。
    """
    hosts = _host_rows(item_results_dao.snapshot_for_run(run_id, conn=conn))
    ok = fail = warn = 0
    for host in hosts:
        kind = host_verdict((host or {}).get("summary")).kind
        if kind == KIND_UNKNOWN:
            fail += 1
        elif kind in (KIND_WATCH, KIND_BAD):
            warn += 1
        else:
            ok += 1
    return {"ok": ok, "fail": fail, "warn": warn, "total": len(hosts)}


def _host_rows(snapshot: dict | None) -> list[dict]:
    """从主机快照里取出主机清单。

    **真实落库形状是嵌套的**：`executor.store_run_results` 把
    `collect_hosts_for_report()` 的**整份返回**（``{"hosts": [...], "total": …, "note": …}``）
    包进 ``detail = {"hosts": <那份返回>}``，所以 JSON 是
    ``{"hosts": {"hosts": [...], …}}``——`read_run_report` 与
    `web.routes_projects.host_run_summary` 也是按 ``.get("hosts").get("hosts")`` 读的。
    这里两种形状都认（``hosts`` 直接是列表的简化形状，测试里手工造行会这么写）。
    """
    value = (snapshot or {}).get("hosts")
    if isinstance(value, dict):
        value = value.get("hosts")
    return value if isinstance(value, list) else []


def _history_filter(
    slug: str, *, day: str | None, start_date: str | None, include_archived: bool
) -> tuple[str, list[object]]:
    """历史页列表与计数的**唯一**过滤口径（避免分页总数与_rows_漂移）。"""
    where = "WHERE project_slug=?"
    params: list[object] = [slug]
    if not include_archived:
        where += " AND status != 'archived'"
    if day is not None:
        # 单日精确筛选（左闭右开）优先于范围筛选，保持旧 `?day=` 链接语义。
        next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
        where += " AND started_at >= ? AND started_at < ?"
        params.extend([f"{day}T00:00:00", f"{next_day}T00:00:00"])
    elif start_date is not None:
        # 「近 N 天」只给下界；started_at 是本地 ISO 文本，字典序 = 时间序。
        where += " AND started_at >= ?"
        params.append(f"{start_date}T00:00:00")
    return where, params


def count_history_runs(
    scope: Scope, conn: sqlite3.Connection, slug: str, *,
    day: str | None = None, start_date: str | None = None,
    include_archived: bool = False,
) -> int:
    """与 :func:`list_history_runs` 同过滤条件的总数（分页用）。"""
    scope.require(slug)
    where, params = _history_filter(
        slug, day=day, start_date=start_date, include_archived=include_archived
    )
    return int(conn.execute(
        f"SELECT COUNT(*) AS c FROM inspection_run {where}", params
    ).fetchone()["c"])


def list_history_runs(
    scope: Scope, slug: str, *, day: str | None = None, start_date: str | None = None,
    limit: int = 50, offset: int = 0, include_archived: bool = False,
    conn: sqlite3.Connection,
) -> list[sqlite3.Row]:
    """巡检历史页用：该项目的巡检轮次（**全部状态**，含 running / stopped / skipped）。
    默认排除已归档（`include_archived=False`）。

    ``day`` 给定时按单日左闭右开窗口过滤（旧链接口径），否则 ``start_date`` 给定时
    只加下界（`YYYY-MM-DD`，近 N 天查询）**。排序必须带 ``id DESC`` 破并列**——
    ``started_at`` 只到秒，同秒两轮会任意返回（见 :func:`latest_completed`）。

    ``limit`` / ``offset`` 供分页使用；计数走 :func:`count_history_runs`，两者共用
    :func:`_history_filter`，避免"本页行数 ≠ 总数"的漂移。越权 → ``PermissionError``。
    """
    scope.require(slug)
    where, params = _history_filter(
        slug, day=day, start_date=start_date, include_archived=include_archived
    )
    return list(conn.execute(
        f"SELECT * FROM inspection_run {where}"
        " ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
        [*params, limit, max(0, offset)],
    ).fetchall())


def archive_batch(
    scope: Scope,
    conn: sqlite3.Connection,
    slug: str,
    run_ids: list[int],
    *,
    now: str | None = None,
) -> int:
    """批量归档巡检轮次（已结束状态 → archived），返回**实际**变更行数。

    归档是历史页的清理动作：只接受终态 ``ok/fail/stopped/skipped``——运行中轮次
    正在被 worker 写，归档它就会和状态机抢写。去重 + 单事务一条 UPDATE；
    `project_slug` 与 `status != 'archived'` 都在 WHERE 里，越界 id / 重复勾选 /
    已归档行都不计入 updated，页面 flash 只报真实变更数。
    """
    scope.require(slug)
    ids = list(dict.fromkeys(run_ids))
    if not ids:
        return 0
    ts = now or now_text()
    placeholders = ",".join("?" for _ in ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE inspection_run SET status='archived', finished_at=COALESCE(finished_at, ?)"
            f" WHERE id IN ({placeholders}) AND project_slug=?"
            " AND status IN ('ok', 'fail', 'stopped', 'skipped')",
            (ts, *ids, slug),
        )
    return cursor.rowcount


def list_stuck(*, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """启动期清理：``status='running' AND started_at < now - 15min``。"""
    cutoff = (datetime.now() - _STUCK_AFTER).astimezone().isoformat(timespec="seconds")
    return list(conn.execute(
        "SELECT * FROM inspection_run WHERE status='running' "
        "AND started_at < ?",
        (cutoff,),
    ).fetchall())


def mark_orphan_fail(run_id: int, *, conn: sqlite3.Connection) -> None:
    """启动期把孤儿 running 行改写成 ``status='fail'``；不留 report_path。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE inspection_run SET status='fail', finished_at=?, "
            "report_path=NULL WHERE id=? AND status='running'",
            (now_text(), run_id),
        )
