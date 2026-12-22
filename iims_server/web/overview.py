# iims_server/web/overview.py
"""首页「巡检总览」的取数与装配（**只读**，一行库都不写）。

设计语言取自 ``docs/workbench/iims-workbench.html``（IIMS 智能巡检工作台）：KPI 卡 +
项目构成条 + 结论环形图 + 主机水位柱 + 报告趋势线 + 跟进事项。这里只做**服务端能取到
真数据的那几块**——工作台里的「运维待办」是人工维护的一张表，服务端没有，照抄就会变成
一屏假数据；对应的那一格换成从巡检结果**派生**的「需要关注」（异常项目 / 超阈值主机 /
从未巡检的项目），口径落在已落库的事实上。

三条硬约束：

1. **全部取数都带 ``scope``**：普通用户看到的是自己被授权项目的汇总，不是全站规模；
2. **图表在服务端渲染成 inline SVG**：不引第三方 JS 库、不发额外请求（内网交付环境
   不一定能出公网，且 CDN 挂了首页就白屏）；
3. **拿不到就显示「—」**：指标缺失与"0%"是两回事，绝不拿 0 冒充（AGENTS.md §4）。

``build()`` 返回的 dict 直接就是模板上下文：**模板不再做取数**，只做排版。
"""

from __future__ import annotations

import math
import sqlite3

from iims_server.core import host_thresholds as thresholds

from .. import rbac
from ..dao import host_monitor as host_dao
from ..dao import instances as instances_dao
from ..dao import projects as projects_dao
from ..dao import targets as targets_dao
from ..dao.scope import Scope
from .routes_inspection import list_archived_reports

__all__ = ["build"]

#: 结论分档（与报告/项目页同一套词：``ok`` / ``fail``，外加"没跑过"）。
VERDICT_OK = "ok"
VERDICT_FAIL = "fail"
VERDICT_NONE = "none"

#: 环形图三档的中文标签与配色。色值是 **CSS 变量引用串**（2026-11-12 主题化）：
#: 模板里既用于图例 ``style="background:{{ seg.color }}"``，也用于 SVG
#: ``style="fill/stroke:{{ seg.color }}"``（HTML 内联 SVG 支持 CSS 变量，
#: 因此深浅主题下环形图自动跟随；勿把这里的值当 hex 用在 SVG 属性上）。
VERDICT_STYLES: tuple[tuple[str, str, str], ...] = (
    (VERDICT_OK, "正常", "var(--ok)"),
    (VERDICT_FAIL, "异常", "var(--fail)"),
    (VERDICT_NONE, "未巡检", "var(--muted-2)"),
)

#: 主机水位图取最近 N 台（按告警程度排序后截断）：项目多、主机多时图会挤成一团黑柱。
HOST_CHART_LIMIT = 12

#: 报告趋势取最近 N 天。
REPORT_TREND_DAYS = 14

#: 「最近巡检动态」取最近 N 轮。
RECENT_RUN_LIMIT = 8


def build(
    scope: Scope,
    conn: sqlite3.Connection,
    *,
    roles: dict[str, str] | None = None,
    is_superadmin: bool = False,
) -> dict:
    """装配首页总览上下文。

    ``roles`` 是"我在各项目是什么身份"（``{slug: role_code}``），只影响角色那一列的
    显示——可见性由 ``scope`` 单独决定，两者不混。
    """
    projects = _project_rows(scope, conn, roles or {}, is_superadmin)
    hosts = _host_rows(scope, conn, projects)
    mix = _mix(projects)
    days = _report_days(scope, conn, projects)
    verdict = _verdict(projects)
    return {
        "projects": projects,
        "kpis": _kpis(projects),
        "totals": _totals(projects),
        "mix": mix,
        # 条的满宽基准：模板只做乘除，不做 `max(...)`
        "mix_max": max((row["total"] for row in mix), default=0),
        "verdict": verdict,
        "donut": donut_geometry(verdict["slices"], verdict["total"]),
        "host_rows": hosts,
        # 水位图只画**采到过数据**的主机：一条柱都没有的机器画上去就是一串空坐标轴，
        # "有几台还没采"改用图例里的一行文字说明（见模板）。
        "host_chart": [
            host
            for host in hosts
            if host["disk_usage"] is not None or host["memory_usage"] is not None
        ][:HOST_CHART_LIMIT],
        "host_no_data": sum(
            1
            for host in hosts
            if host["disk_usage"] is None and host["memory_usage"] is None
        ),
        "report_days": days,
        "report_max": max((day["count"] for day in days), default=0),
        "watch": _watch(projects, hosts),
        "recent_runs": _recent_runs(scope, conn, projects),
    }


# ---------- 逐块装配 ----------


def _project_rows(
    scope: Scope,
    conn: sqlite3.Connection,
    roles: dict[str, str],
    is_superadmin: bool,
) -> list[dict]:
    """可见项目的一行一档：角色 + 巡检对象数 + 最近一轮结论。

    **项目清单取"授权 ∪ 项目表"的并集**：S1 的首页契约是"我被授权了哪些项目"，而授权
    （``membership``）与项目行（``project``）是两张表——授权存在但项目行不存在时
    （迁移中途、项目被删但授权没清），这一行**仍然要显示**（否则用户"被授权了却看不见"），
    只是名称退化成 slug、各项计数为 0。反过来项目行存在但不在 scope 里则**绝不**显示。

    最近一轮只认 **已完成**（``status IN ('ok','fail')``）的轮次——正在跑的 / 已停止的
    轮次没有结论可展示，把它们算进来会让"异常项目数"随页面刷新跳动。
    """
    from ..dao import inspection_runs as runs_dao

    known = {project.slug: project for project in projects_dao.list_visible(scope, conn)}
    rows: list[dict] = []
    for slug in sorted(set(roles) | set(known)):
        project = known.get(slug)
        latest = runs_dao.latest_completed(scope, slug, conn=conn) if project else None
        role_code = roles.get(slug, "")
        rows.append(
            {
                "slug": slug,
                # 项目行缺失时退化成 slug：总不能显示空白行。
                "name": project.name if project else slug,
                "customer": project.customer if project else "",
                "enabled": project.enabled if project else True,
                "known": project is not None,
                "role_label": rbac.ROLE_LABELS["superadmin"]
                if is_superadmin
                else rbac.ROLE_LABELS.get(role_code, role_code or "—"),
                "targets": targets_dao.count_for_project(scope, conn, slug),
                "instances": instances_dao.count_for_project(scope, conn, slug),
                "hosts": host_dao.count_for_project(scope, conn, slug),
                "verdict": (latest["status"] if latest is not None else VERDICT_NONE),
                "latest_run_id": (latest["id"] if latest is not None else None),
                "latest_at": (latest["started_at"] if latest is not None else ""),
            }
        )
    return rows


def _totals(projects: list[dict]) -> dict:
    """巡检对象的合计（KPI 与结论文案共用一份，别在模板里现加）。"""
    return {
        "projects": len(projects),
        "targets": sum(row["targets"] for row in projects),
        "instances": sum(row["instances"] for row in projects),
        "hosts": sum(row["hosts"] for row in projects),
        "fail": sum(1 for row in projects if row["verdict"] == VERDICT_FAIL),
        "never": sum(1 for row in projects if row["verdict"] == VERDICT_NONE),
        "disabled": sum(1 for row in projects if not row["enabled"]),
    }


def _kpis(projects: list[dict]) -> list[dict]:
    """六张 KPI 卡。``c1~c6`` 直接对应 app.css 里 ``.kpi.cN::before`` 的色条。"""
    totals = _totals(projects)
    return [
        {"cls": "c1", "icon": "▣", "title": "可见项目", "value": totals["projects"], "unit": "个", "desc": "你有权限查看的项目"},
        {"cls": "c2", "icon": "◎", "title": "应用巡检项", "value": totals["targets"], "unit": "项", "desc": "HTTP/HTTPS 可用性探测"},
        {"cls": "c4", "icon": "▤", "title": "数据库实例", "value": totals["instances"], "unit": "个", "desc": "MySQL / Doris / Redis"},
        {"cls": "c5", "icon": "▦", "title": "主机资产", "value": totals["hosts"], "unit": "台", "desc": "OS 指标采集对象"},
        {"cls": "c6", "icon": "⚠", "title": "异常项目", "value": totals["fail"], "unit": "个", "desc": "最近一轮结论为异常"},
        {"cls": "c3", "icon": "✦", "title": "从未巡检", "value": totals["never"], "unit": "个", "desc": "还没有已完成轮次"},
    ]


def _mix(projects: list[dict]) -> list[dict]:
    """各项目巡检对象构成（横向堆叠条用）：**至少一个对象**的项目才进图。

    按总数倒序：图只画得下十几行，先给巡检对象最多的项目。
    """
    rows = [
        {
            "name": row["name"],
            "targets": row["targets"],
            "instances": row["instances"],
            "hosts": row["hosts"],
            "total": row["targets"] + row["instances"] + row["hosts"],
        }
        for row in projects
    ]
    rows = [row for row in rows if row["total"] > 0]
    rows.sort(key=lambda row: (-row["total"], row["name"]))
    return rows


def _verdict(projects: list[dict]) -> dict:
    """项目最近结论分布（环形图用）：三档计数 + 总计 + 配色。"""
    counts = {key: 0 for key, _label, _color in VERDICT_STYLES}
    for row in projects:
        key = row["verdict"] if row["verdict"] in counts else VERDICT_NONE
        counts[key] += 1
    return {
        "total": len(projects),
        "slices": [
            {"key": key, "label": label, "color": color, "count": counts[key]}
            for key, label, color in VERDICT_STYLES
            if counts[key] > 0
        ],
    }


def donut_geometry(
    slices: list[dict],
    total: int,
    *,
    cx: float = 110.0,
    cy: float = 110.0,
    inner: float = 62.0,
    outer: float = 96.0,
) -> list[dict]:
    """环形图每片的 **几何**（模板只负责把数字填进 ``<path>``）。

    三角函数 Jinja 里没有，所以坐标在这里算完：**模板不做数学**，也就不必把生成的
    SVG 片段标成 ``|safe``（少一处 XSS 面）。

    - 单独一档占满 100% 时退化成 ``<circle>``（``full=True``）：用 360° 的 path 画出来
      是一条首尾重合的弧，多数浏览器什么都不画；
    - 圆心角 > 180° 要置 ``large-arc-flag=1``，否则弧走短边（画成一小块）。
    """
    ring = (inner + outer) / 2
    out: list[dict] = []
    angle = -math.pi / 2  # 12 点方向起笔，与工作台一致
    for item in slices:
        fraction = (item["count"] / total) if total else 0.0
        end = angle + fraction * 2 * math.pi
        segment = {
            "key": item["key"],
            "label": item["label"],
            "color": item["color"],
            "count": item["count"],
            "full": fraction >= 0.9999,
        }
        if segment["full"]:
            segment.update({"r": ring, "sw": outer - inner, "d": ""})
        else:
            large = 1 if fraction > 0.5 else 0
            segment["d"] = (
                f"M{cx + outer * math.cos(angle):.2f} {cy + outer * math.sin(angle):.2f} "
                f"A{outer} {outer} 0 {large} 1 "
                f"{cx + outer * math.cos(end):.2f} {cy + outer * math.sin(end):.2f} "
                f"L{cx + inner * math.cos(end):.2f} {cy + inner * math.sin(end):.2f} "
                f"A{inner} {inner} 0 {large} 0 "
                f"{cx + inner * math.cos(angle):.2f} {cy + inner * math.sin(angle):.2f} Z"
            )
        mid = angle + fraction * math.pi
        segment["tx"] = round(cx + ring * math.cos(mid), 2)
        segment["ty"] = round(cy + ring * math.sin(mid) + 4, 2)
        out.append(segment)
        angle = end
    return out


def _host_rows(scope: Scope, conn: sqlite3.Connection, projects: list[dict]) -> list[dict]:
    """每台启用主机的最新水位（磁盘 / 内存），带项目名便于图上看得懂是哪一家的。

    结论档位由 :func:`iims_server.core.host_thresholds.host_verdict` 现算——**绝不在这里另写
    一套阈值**；``disk_capacity_tb`` 拿不到时它自己会退回更严的 80% 那档。
    """
    names = {row["slug"]: row["name"] for row in projects}
    rows = []
    for item in host_dao.latest_usage(scope, conn):
        summary = {
            "disk_usage": item.get("disk_usage"),
            "memory_usage": item.get("memory_usage"),
        }
        verdict = thresholds.host_verdict(summary)
        rows.append(
            {
                "slug": item["slug"],
                "project": names.get(item["slug"], item["slug"]),
                "ip": item["ip"],
                "disk_usage": _percent(item.get("disk_usage")),
                "memory_usage": _percent(item.get("memory_usage")),
                "kind": verdict.kind,
                "label": verdict.label,
                # 结论文案**直接用**阈值模块的 detail（同一台机器在报告/周报里是同一串字节），
                # 这里不另写一套"谁高说谁"的措辞。
                "detail": verdict.detail,
            }
        )
    # 告警的排前面（图截前 N 台时不至于把红柱截掉），其次水位高的，最后按 IP 稳定排序。
    order = {thresholds.KIND_BAD: 0, thresholds.KIND_WATCH: 1, thresholds.KIND_UNKNOWN: 2, thresholds.KIND_OK: 3}
    rows.sort(key=lambda row: (order.get(row["kind"], 9), -max(row["disk_usage"] or 0, row["memory_usage"] or 0), row["ip"]))
    return rows


def _percent(value: object) -> float | None:
    """指标值收敛成百分比 float；拿不到 / 不是数字 → ``None``（页面显示「—」）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 1)


def _report_days(scope: Scope, conn: sqlite3.Connection, projects: list[dict]) -> list[dict]:
    """报告产出趋势（按日）：可见项目归档报告目录里**认得出日期**的 ``.html`` 份数。

    只取最近 ``REPORT_TREND_DAYS`` 天：趋势图是"最近产出节奏"，把三年前的旧报告画进来
    只会把横轴压扁。
    """
    counts: dict[str, int] = {}
    for row in projects:
        for report in list_archived_reports(row["slug"]):
            counts[report["date"]] = counts.get(report["date"], 0) + 1
    return [
        {"date": date, "count": counts[date]}
        for date in sorted(counts)[-REPORT_TREND_DAYS:]
    ]


def _watch(projects: list[dict], hosts: list[dict]) -> list[dict]:
    """「需要关注」：从巡检结果**派生**的跟进事项（服务端没有人工待办表，见模块 docstring）。

    排序是刻意的：**异常项目 → 超阈值主机 → 从未巡检**。让人一眼先看到已经坏了的。
    """
    items: list[dict] = []
    for row in projects:
        if row["verdict"] == VERDICT_FAIL:
            items.append(
                {
                    "level": "fail",
                    "kind": "巡检异常",
                    "object": row["name"],
                    "detail": f"最近一轮结论为异常（{row['latest_at'][:16].replace('T', ' ')}）",
                    "href": f"/projects/{row['slug']}",
                }
            )
    for host in hosts:
        if host["kind"] not in (thresholds.KIND_BAD, thresholds.KIND_WATCH):
            continue
        items.append(
            {
                "level": "fail" if host["kind"] == thresholds.KIND_BAD else "warn",
                "kind": "主机超阈值" if host["kind"] == thresholds.KIND_BAD else "容量警戒",
                "object": host["ip"],
                "detail": f"{host['project']}：{host['detail'] or '水位不可得'}",
                "href": f"/projects/{host['slug']}/monitoring",
            }
        )
    for row in projects:
        if row["verdict"] == VERDICT_NONE:
            items.append(
                {
                    "level": "warn",
                    "kind": "从未巡检",
                    "object": row["name"],
                    "detail": "还没有任何已完成的巡检轮次",
                    "href": f"/projects/{row['slug']}",
                }
            )
    return items


def _recent_runs(scope: Scope, conn: sqlite3.Connection, projects: list[dict]) -> list[dict]:
    """最近若干条**已完成**轮次（跨可见项目合并后倒序截断）。

    每项目先各取 ``RECENT_RUN_LIMIT`` 条再合并：单项目的取数上限天然受限，
    合并后才是全站口径的"最近 N 条"。
    """
    from ..dao import inspection_runs as runs_dao

    names = {row["slug"]: row["name"] for row in projects}
    merged: list[dict] = []
    for row in projects:
        for run in runs_dao.recent_completed_runs(scope, row["slug"], limit=RECENT_RUN_LIMIT, conn=conn):
            merged.append(
                {
                    "id": run["id"],
                    "project": names.get(row["slug"], row["slug"]),
                    "slug": row["slug"],
                    "started_at": run["started_at"],
                    "status": run["status"],
                    "http": f"{run['http_ok']}/{run['http_total']}",
                    "db": f"{run['db_ok']}/{run['db_total']}",
                    "host": f"{run['host_ok']}/{run['host_total']}",
                }
            )
    # 与 DAO 内口径一致：``started_at`` 只到秒，必须再拿 id 破并列，否则同秒的几轮顺序不定。
    merged.sort(key=lambda run: (run["started_at"], run["id"]), reverse=True)
    return merged[:RECENT_RUN_LIMIT]
