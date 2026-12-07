# iims_server/web/portal.py
"""首页门户层的取数与装配（**只读**，一行库都不写）。

``index.html`` 的上半屏由本模块装配（问候区 / 行动三卡「待办 · 告警 · 系统消息」/
默认项目工作区或项目平铺）；下半屏的全局总览仍走 :mod:`iims_server.web.overview`
——两份上下文在 ``routes_home.index`` 合并，键名不冲突（本模块返回的键全部列在
:func:`build` 的 docstring）。

三条约束与 overview 一致：

1. **取数全带 scope**：行动三卡的跨项目聚合口径住在 DAO（``list_open_across`` /
   ``counts_across``），本模块**绝不自己拼 project_id 列表**（AGENTS.md §2 第 9 条）；
2. **模板不取数、不做数学**；
3. **拿不到显示「—」**，不用 0 冒充。

消息卡的 scope 过滤（门户红线 R3）：``system_health`` 是系统级全表（self_check
刻意不走 Scope 体系），门户读它时**必须**自行过滤——项目级键（``collect_fail:{slug}``
等五类，键含 ``:{slug}`` 后缀）按 ``scope.allows`` 判可见；全局键只给超管；
**未知键形态按全局键对待**（fail-closed：宁可少显示，不越权）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime

from .. import run_notice, self_check
from ..dao import alert_records as alerts_dao
from ..dao import alert_rules as rules_dao
from ..dao import host_monitor as host_dao
from ..dao import inspection_runs as runs_dao
from ..dao import instances as instances_dao
from ..dao import item_results as results_dao
from ..dao import ops_todo as todos_dao
from ..dao import targets as targets_dao
from ..dao.scope import Scope
from ..models import User

__all__ = ["build"]

#: 行动三卡各取的条数（展示条数非阈值）。
PORTAL_ITEM_LIMIT = 8

#: 默认项目工作区各块取的条数。
PORTAL_FOCUS_LIMIT = 5

#: ``system_health`` 项目级键前缀 → 该去看的页面段（消息行「去看」链接；
#: 全部落在监控页或对应专项页，口径与各 finding 文案里写的去处一致）。
_PROJECT_KEY_LINKS: dict[str, str] = {
    "collect_fail": "/monitoring",
    "inspect_fail": "/monitoring",
    "weekly_fail": "/monitoring",
    "api_daily_fail": "/api-stats",
    "sync_check_fail": "/sync-check",
}


def build(
    scope: Scope,
    conn: sqlite3.Connection,
    user: User,
    *,
    project_rows: list[dict],
    show_global_messages: bool | None = None,
) -> dict:
    """装配门户上下文（返回键即模板变量）。

    返回：``greeting``（时段问候）/ ``default_slug``（生效的默认项目，空 = 平铺）/
    ``pref_fallback``（曾设默认但现已不可用）/ ``focus``（默认项目工作区，平铺时
    ``None``）/ ``project_cards``（平铺卡数据，聚焦时也给——折叠区台账共用）/
    ``todo_box`` / ``alert_box`` / ``message_box``（行动三卡）。

    ``project_rows`` 复用 :func:`iims_server.web.overview.build` 已查好的项目台账
    （含角色标签 / 对象计数 / 最近结论）——门户不重复查项目表，项目名映射也由它来。
    """
    names = {row["slug"]: row["name"] for row in project_rows}
    default_slug = user.default_project or ""
    pref_fallback = False
    if default_slug:
        usable = next(
            (
                row
                for row in project_rows
                if row["slug"] == default_slug and row["known"] and row["enabled"]
            ),
            None,
        )
        if usable is None:
            # 红线 R4 fail-closed：失权 / 被删 / 停用 → 静默回退平铺。
            # 列里留着旧值（页面给一行提示），用户改回来即可，不做自动清写。
            default_slug = ""
            pref_fallback = True

    return {
        "greeting": _greeting(),
        "default_slug": default_slug,
        "pref_fallback": pref_fallback,
        "focus": (
            _focus(scope, conn, default_slug, names)
            if default_slug
            else None
        ),
        "project_cards": _project_cards(scope, conn, project_rows),
        "todo_box": _todo_box(scope, conn, names),
        "alert_box": _alert_box(scope, conn, names),
        "message_box": _message_box(
            scope,
            conn,
            user.is_superadmin if show_global_messages is None else show_global_messages,
            project_rows=project_rows,
        ),
    }


# ---------- 问候 ----------


def _greeting(moment: datetime | None = None) -> str:
    """按时段问候（服务器本地时间，Python 侧算好，模板不判断）。"""
    hour = (moment or datetime.now()).hour
    if 5 <= hour < 12:
        return "早上好"
    if 12 <= hour < 18:
        return "下午好"
    return "晚上好"


# ---------- 行动三卡 ----------


def _todo_row(row: sqlite3.Row, names: dict[str, str]) -> dict:
    """待办的一行展示数据（行动卡与聚焦区共用同一形状）。"""
    slug = row["project_id"]
    return {
        "id": row["id"],
        "slug": slug,
        "project": names.get(slug, slug),
        "href": f"/projects/{slug}/todos",
        "kind": todos_dao.SOURCE_KIND_LABELS.get(row["source_kind"], row["source_kind"]),
        "key": row["source_key"],
        "status": row["status"],
        "updated_at": row["updated_at"],
    }


def _alert_row(record, names: dict[str, str]) -> dict:
    """告警的一行展示数据。指标中文名与告警列表页同源（``METRIC_LABELS``，
    缺档显示原始 key）；值/阈值照 alerts.html 的 ``value / threshold`` 直排。"""
    slug = record.scope
    return {
        "id": record.id,
        "slug": slug,
        "project": names.get(slug, slug),
        "href": f"/projects/{slug}/alerts/{record.id}",
        "ip": record.ip,
        "metric_label": rules_dao.METRIC_LABELS.get(record.metric, record.metric),
        "level": record.level,
        "value": record.value,
        "threshold": record.threshold,
        "triggered_at": record.triggered_at,
    }


def _todo_box(scope: Scope, conn: sqlite3.Connection, names: dict[str, str]) -> dict:
    """待办卡：跨可见项目未结 Top N + 未结总数。"""
    counts = todos_dao.counts_across(scope, conn)
    rows = todos_dao.list_open_across(scope, conn, limit=PORTAL_ITEM_LIMIT)
    return {
        "total": sum(c.get("pending", 0) + c.get("acknowledged", 0) for c in counts.values()),
        "rows": [_todo_row(row, names) for row in rows],
    }


def _alert_box(scope: Scope, conn: sqlite3.Connection, names: dict[str, str]) -> dict:
    """告警卡：跨可见项目未处理 Top N + 分档计数。"""
    counts = alerts_dao.counts_open_across(scope, conn)
    rows = alerts_dao.list_open_across(scope, conn, limit=PORTAL_ITEM_LIMIT)
    critical = sum(c.get("critical", 0) for c in counts.values())
    warning = sum(c.get("warning", 0) for c in counts.values())
    return {"critical": critical, "warning": warning, "rows": [_alert_row(r, names) for r in rows]}


def _message_box(
    scope: Scope, conn: sqlite3.Connection, is_superadmin: bool, *, project_rows: list[dict] | None = None,
) -> dict:
    """系统消息卡：可见项目最新异常轮次与尚未恢复的自检消息。

    ``is_superadmin`` 是历史参数名，语义已扩为"能不能看全局键"（M2：三类全局职责持有
    ``VIEW_AUDIT_HEALTH``；准备模式下旧超管为真）。项目级键仍按 ``scope.allows`` 过滤——
    全局职责不扩张项目范围。参数名保留是为了不把既有调用点/用例全部改一遍（语义注释为准）。
    ``total`` 是**过滤后**用户可见的条数（不是表里全量——受限用户本就不该知道
    别的项目的异常存在）。
    """
    rows: list[dict] = []
    for item in self_check.list_active(conn):
        key = item["key"]
        href = ""
        prefix, _sep, slug = key.rpartition(":")
        target = _PROJECT_KEY_LINKS.get(prefix)
        if target and slug:
            if not scope.allows(slug):
                continue
            href = f"/projects/{slug}{target}"
        elif not is_superadmin:
            continue
        rows.append({"key": key, "message": item["message"], "at": item["at"], "href": href, "read_at": item.get("read_at", "")})

    failed = sorted(
        (project for project in (project_rows or ())
         if project.get("latest_run_id") is not None and project["verdict"] == "fail"
         and scope.allows(project["slug"])),
        key=lambda project: (project["latest_at"], project["latest_run_id"]),
        reverse=True,
    )
    run_rows = []
    for project in failed[:PORTAL_ITEM_LIMIT]:
        run_id = project["latest_run_id"]
        try:
            run = runs_dao.get(scope, run_id, conn=conn)
        except PermissionError:
            continue
        if run["project_slug"] != project["slug"] or run["status"] != "fail":
            continue
        streak = runs_dao.consecutive_failures(scope, project["slug"], run_id, conn=conn)
        headline, details = run_notice.build_summary(
            run, results_dao.list_for_run(run_id, conn=conn),
            project_name=project["name"], streak=streak,
        )
        run_rows.append({
            "message": headline, "details": details,
            "href": run_notice.preview_path(run),
        })
    return {
        "total": len(rows), "rows": rows[:PORTAL_ITEM_LIMIT],
        "run_total": len(failed), "run_rows": run_rows, "display_total": len(rows) + len(failed),
    }


# ---------- 默认项目工作区（聚焦模式） ----------


def _focus(
    scope: Scope,
    conn: sqlite3.Connection,
    slug: str,
    names: dict[str, str],
) -> dict:
    """默认项目工作区：迷你 KPI + 该项目的待办 / 告警 / 最近轮次。

    全部走**单项目** DAO（入口有 default_slug 校验兜着，这里再各 ``scope.require``
    一次是 DAO 的既有行为）。
    """
    latest = runs_dao.latest_completed(scope, slug, conn=conn)
    todo_counts = todos_dao.counts(scope, conn, slug)
    alert_rows = alerts_dao.list_by_filter(
        scope, conn, slug, status="pending", limit=PORTAL_FOCUS_LIMIT
    )
    runs = []
    for run in runs_dao.recent_completed_runs(
        scope, slug, limit=PORTAL_FOCUS_LIMIT, conn=conn
    ):
        runs.append(
            {
                "id": run["id"],
                "started_at": run["started_at"],
                "status": run["status"],
                "http": f"{run['http_ok']}/{run['http_total']}",
                "db": f"{run['db_ok']}/{run['db_total']}",
                "host": f"{run['host_ok']}/{run['host_total']}",
            }
        )
    return {
        "slug": slug,
        "name": names.get(slug, slug),
        "verdict": latest["status"] if latest is not None else "none",
        "latest_at": latest["started_at"] if latest is not None else "",
        "targets": targets_dao.count_for_project(scope, conn, slug),
        "instances": instances_dao.count_for_project(scope, conn, slug),
        "hosts": host_dao.count_for_project(scope, conn, slug),
        "todo_open": todo_counts["pending"] + todo_counts["acknowledged"],
        "todos": [
            _todo_row(row, names)
            for row in todos_dao.list_open(scope, conn, slug, limit=PORTAL_FOCUS_LIMIT)
        ],
        "alert_critical": alerts_dao.count_by_filter(
            scope, conn, slug, status="pending", level="critical"
        ),
        "alert_warning": alerts_dao.count_by_filter(
            scope, conn, slug, status="pending", level="warning"
        ),
        "alerts": [_alert_row(record, names) for record in alert_rows],
        "runs": runs,
    }


# ---------- 项目平铺（平铺模式） ----------


def _project_cards(
    scope: Scope,
    conn: sqlite3.Connection,
    project_rows: list[dict],
) -> list[dict]:
    """平铺卡数据：overview 台账行 + 跨项目待办/告警计数按 slug 合并。

    排序刻意与 ``overview._watch`` 同一取向：**异常项目在前**（先看到坏了的），
    其余按名称。
    """
    todo_counts = todos_dao.counts_across(scope, conn)
    alert_counts = alerts_dao.counts_open_across(scope, conn)
    cards: list[dict] = []
    for row in project_rows:
        slug = row["slug"]
        todos = todo_counts.get(slug, {})
        alerts = alert_counts.get(slug, {})
        cards.append(
            {
                **row,
                "todo_open": todos.get("pending", 0) + todos.get("acknowledged", 0),
                "alert_critical": alerts.get("critical", 0),
                "alert_warning": alerts.get("warning", 0),
            }
        )
    cards.sort(key=lambda card: (card["verdict"] != "fail", card["name"]))
    return cards
