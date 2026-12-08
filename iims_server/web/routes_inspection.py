# iims_server/web/routes_inspection.py
"""巡检轮次路由（S3）：启动 / 停止 / 详情 / 状态轮询 / 报告下载。

RBAC 与项目口径（⚠️ 与 `/projects/{project_id}/...` 那批路由**不同**）：

- ``/runs/{run_id}`` 的路径里**没有** ``project_id``，所以 ``deps.require_project()`` 用不上。
  正确顺序是：先 ``executor.get_run(run_id, scope)``（DAO 行级过滤：越权/不存在 → 404），
  拿到行之后再用 ``row["project_slug"]`` 判项目能力。**先查行、后判能力**在这条路由上安全：
  行本身已经过 scope 过滤，不会泄露"存在但无权"的项目。
- ``get_run`` 抛的 ``PermissionError`` 由 app 的统一处理器转 404，与项目路由字节一致。

CSRF：三个 POST 都走 ``deps.check_csrf``（项目里每条写路由都这么做；漏掉就是 CSRF 洞）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

from .. import executor, paths, rbac
from ..dao import audit as audit_dao
from ..dao import inspection_runs as runs_dao
from ..dao import item_results as results_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import DEFAULT_NAV_MODULES, User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
#: 项目作用域页面（路径里有 `project_id`）用得上；`/runs/*` **不能**用它（见下面说明）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: ⚠️ ``/runs/*`` 上**不能**挂 ``deps.require_project(...)``：它只从 ``request.path_params``
#: 取 ``project_id``，这些路径里没有这个参数 → 依赖解析期抛 ``RuntimeError``（→500），
#: 而不是 404。``/runs/*`` 的授权一律走 :func:`_visible_run`（先查行、再用
#: ``row["project_slug"]`` 判能力）；认证本身仍由 ``deps.get_scope`` 保证。


# ---------- 启动 ----------


@router.post("/projects/{project_id}/inspect/http", dependencies=_REQUIRE_RUN)
def start_http_inspection(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启动一轮 HTTP 巡检；返回的 run_id 可能是「已跳过」那一行（详情页会说明）。"""
    deps.check_csrf(request, csrf_token)
    run_id = executor.start_run(
        project_id, "http", user, conn=conn, ip=deps.client_ip(request),
    )
    return RedirectResponse(
        deps.context_url(request, f"/runs/{run_id}"), status_code=303
    )


@router.post("/projects/{project_id}/inspect/db", dependencies=_REQUIRE_RUN)
def start_db_inspection(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启动一轮数据库巡检。"""
    deps.check_csrf(request, csrf_token)
    run_id = executor.start_run(
        project_id, "db", user, conn=conn, ip=deps.client_ip(request),
    )
    return RedirectResponse(
        deps.context_url(request, f"/runs/{run_id}"), status_code=303
    )


# ---------- 停止 ----------


@router.post("/runs/{run_id}/stop")
def stop_run(
    request: Request,
    run_id: int,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """协同停止；已结束的轮次 → **409**（路由与轮次都存在，只是状态不对）。

    授权在 :func:`executor.request_stop` 之前由 ``_visible_run`` 把关（先查行、再判能力）；
    已结束的轮次在这里收成 409，而不是让异常处理器把它变成 500。
    """
    deps.check_csrf(request, csrf_token)
    _visible_run(request, run_id, scope, conn, rbac.Capability.RUN_INSPECTION)
    try:
        executor.request_stop(run_id, conn=conn, user=user, ip=deps.client_ip(request))
    except executor.RunNotStoppableError as exc:
        return PlainTextResponse(str(exc), status_code=409)
    return RedirectResponse(
        deps.context_url(request, f"/runs/{run_id}"), status_code=303
    )


# ---------- 巡检历史（只读） ----------


def _history_day_text(value: str) -> str:
    """查询串的日期 → ``YYYY-MM-DD``；非法回空串 = 不过滤。

    日期来自 URL，坏值不该 500 也不该静默变成别的日子；这里**严格**按
    ``YYYY-MM-DD`` 解析，与 ``routes_sync_check._history_day`` 的口径一致——
    巡检历史是本地表 + 本地报告目录，解析不了就当"没筛"。
    """
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        return ""


def list_archived_reports(slug: str) -> list[dict]:
    """项目报告目录里的**按日历史报告**（新版/旧版命名都认）。

    只列**认得出日期**的 ``.html``：`report_date_of()` 认 ``<项目名>_<日期>.html``（新）与
    ``<日期>.html``（旧，桌面端拷过来的就是这种）。刻意**不**列每轮重建的那份
    （``..._run<id>.html``，它挂在轮次详情页上）与随手丢进去的其它文件。

    排序按日期**倒序**（最新的在最上面）；同一日期时按文件名稳定排序。
    """

    from iims_server.core.report import report_date_of

    directory = paths.reports_dir() / slug
    if not directory.is_dir():
        return []
    items: list[dict] = []
    for path in sorted(directory.glob("*.html")):
        date = report_date_of(path.name)
        if date is None:
            continue
        try:
            size = path.stat().st_size
        except OSError:
            continue
        items.append(
            {
                "name": path.name,
                "date": date.strftime("%Y-%m-%d"),
                "size_kb": max(1, round(size / 1024)),
            }
        )
    items.sort(key=lambda item: (item["date"], item["name"]), reverse=True)
    return items


#: 查询时间闭集合：近 N 天 / 指定单日（旧 ?day= 链接）/ 全部。
_HISTORY_RANGES = {"7d", "30d", "custom", "all"}


def _history_window(range_value: str, day: str) -> tuple[str, str, str | None]:
    """把 URL 参数收成 `(range, 日期框默认值, start_date)`；规则单一来源。

    默认 `7d` ⇒ 日期框回填**今天 -7 天**，DAO 只加 started_at 下界；`day` 是合法
    日期时优先，作为单日精确筛选并把下拉切到「指定日期」。坏日期按未指定处理。
    """
    value = range_value if range_value in _HISTORY_RANGES else "7d"
    history_day = _history_day_text(day)
    if history_day:
        return "custom", history_day, None
    if value == "7d":
        start = datetime.now().astimezone().date() - timedelta(days=7)
        return value, start.isoformat(), start.isoformat()
    if value == "30d":
        start = datetime.now().astimezone().date() - timedelta(days=30)
        return value, start.isoformat(), start.isoformat()
    return value, "", None


@router.get("/projects/{project_id}/reports", dependencies=_REQUIRE_VIEW)
def project_reports(
    request: Request,
    project_id: str,
    day: str = Query("", description="指定单日（YYYY-MM-DD，优先于查询时间）"),
    range_: str = Query("7d", alias="range", description="查询时间：7d/30d/custom/all"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    show_archived: str = Query(""),
    flash: str = Query(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    capabilities: frozenset = Depends(deps.get_capabilities),
):
    """项目的**巡检历史**页：查询时间 + 分页 + 批量归档。

    - 查询时间默认「近 7 天」（日期框默认今天 -7 天），可切近 30 天 / 指定日期 / 全部；
      旧 `?day=YYYY-MM-DD` 链接仍按单日精确筛选。
    - 巡检轮次含被跳过 / 被停止的轮次；默认排除 `archived`，勾选「显示已归档」才纳入。
    - 按日合并的归档报告段已从本页移除；报告文件仍可经轮次报告口访问。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    range_value, date_value, start_date = _history_window(range_, day)
    archived = bool(show_archived)
    total = runs_dao.count_history_runs(
        scope, conn, project.slug,
        day=date_value if range_value == "custom" else None,
        start_date=start_date, include_archived=archived,
    )
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    rows = runs_dao.list_history_runs(
        scope, project.slug,
        day=date_value if range_value == "custom" else None,
        start_date=start_date, include_archived=archived,
        limit=page_size, offset=(page - 1) * page_size, conn=conn,
    )
    return render(
        request,
        "project_reports.html",
        active="projects",
        project=project,
        runs=[dict(row) for row in rows],
        total=total,
        page=page,
        page_size=page_size,
        pages=pages,
        range_value=range_value,
        date_value=date_value,
        show_archived=archived,
        flash=flash,
        can_manage=rbac.Capability.RUN_INSPECTION in capabilities,
    )


@router.post("/projects/{project_id}/reports/archive-batch", dependencies=_REQUIRE_RUN)
def archive_runs_batch(
    request: Request,
    project_id: str,
    run_ids: list[int] = Form([]),
    day: str = Query(""),
    range_: str = Query("7d", alias="range"),
    show_archived: str = Query(""),
    csrf_token: str = Form(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    user: User = Depends(deps.get_current_user),
):
    """巡检历史批量归档（`RUN_INSPECTION`）：终态轮次 → archived，默认列表随即隐藏。

    字段名 `run_ids` 必须与页面 checkbox 逐字一致（不一致时 POST 空列表只回 flash，
    用户看到的是"按钮点了没用"——见避坑 24）。运行中轮次由 DAO 拒绝，已归档行幂等跳过。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    deps.check_csrf(request, csrf_token)

    ids = list(dict.fromkeys(run_ids))
    if not ids:
        flash = "请先勾选要归档的巡检轮次"
    else:
        updated = runs_dao.archive_batch(scope, conn, project_id, ids)
        if updated:
            audit_dao.record(
                conn,
                action="archive_runs_batch",
                user_id=user.id,
                object_type="inspection_run",
                object_id="",
                project_id=project_id,
                detail={"updated": updated, "ids": ids[:50]},
                ip=deps.client_ip(request),
            )
            flash = f"已归档 {updated} 轮巡检记录"
        else:
            flash = "所选轮次无需归档（可能仍在运行或已被他人处理），列表已刷新"

    params = [f"flash={quote(flash)}"]
    range_value, date_value, _start = _history_window(range_, day)
    params.append(f"range={quote(range_value)}")
    if date_value:
        params.append(f"day={quote(date_value)}")
    if show_archived:
        params.append("show_archived=1")
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{quote(project_id)}/reports?{'&'.join(params)}",
        ),
        status_code=303,
    )


@router.get("/projects/{project_id}/reports/trend", dependencies=_REQUIRE_VIEW)
def project_reports_trend(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """最近 N 次（默认 10）巡检统计摘要：供巡检报告 V2 趋势对比区使用。

    返回 JSON：``{"current": {...板块统计...}, "history": [{...最近一次...}, ...]}``。

    - 权限：``VIEW_REPORTS``（与历史报告列表同口径）；
    - 404 当项目不在 scope 内；
    - **``current`` 恒为空占位**：报告里的"本次"统计由 `core.report` 从它手里的
      ``report`` / ``db_report`` / ``hosts`` 现算（`_trend_current`，唯一权威），
      执行器只提供 ``history``；这个键保留只是不破坏已发布的响应形状。
    - **必须在** ``/reports/{filename}`` **之前注册**（FastAPI 按注册顺序匹配），
      否则 ``trend`` 会被当成 ``filename`` 走到下载路径。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    history = runs_dao.recent_completed_runs(
        scope, project.slug, limit=10, conn=conn,
    )
    return {"current": {}, "history": history}


@router.get("/projects/{project_id}/reports/{filename}", dependencies=_REQUIRE_VIEW)
def download_archived_report(
    request: Request,
    project_id: str,
    filename: str,
    inline: bool = Query(False),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """下载/预览**某一份历史报告**。

    ``filename`` 是用户可控字符串 ⇒ 一律走 :func:`paths.contained_report_file` 的包含性校验
    （越界、不存在、非普通文件都 404，不泄露路径细节）。文件名里的中文按 RFC 5987 编码。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    target = paths.contained_report_file(f"reports/{project.slug}/{filename}")
    if target is None:
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)

    audit_report_read(
        conn,
        inline=inline,
        user=user,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"kind": "archived", "rebuilt": False},
        ip=deps.client_ip(request),
    )
    ascii_name = target.name.encode("ascii", "ignore").decode("ascii") or "report.html"
    response = FileResponse(
        target,
        media_type="text/html",
        headers={"content-disposition": (
            # ⚠️ 这一行**必须**拆成两段、第二段用双引号：单引号里连着写 `UTF-8''{...}` 时，
            # 那对空引号会**终止并重启**字符串字面量，`{quote(...)}` 于是落在**非 f** 的片段里
            # 被字面发出（实测响应头是 `filename*=UTF-8{quote(target.name)}`，中文名因此退化成
            # ASCII 兜底）。轮次报告那条一直是对的，就是因为它拆成了两段。
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(target.name)}"
        )},
    )
    if inline:
        response.headers.update(inline_report_headers(target.name))
    return response


@router.get(
    "/projects/{project_id}/reports/{filename}/preview", dependencies=_REQUIRE_VIEW
)
def preview_archived_report(
    request: Request,
    project_id: str,
    filename: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """历史报告的**管理端预览页**。

    路径包含性校验**复用** :func:`paths.contained_report_file`（安全逻辑只有一份：越界、不存在、
    非普通文件一律 404，不泄露路径细节）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = paths.contained_report_file(f"reports/{project.slug}/{filename}")
    if target is None:
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)
    # 路径段按 RFC 3986 百分号编码（与 `project_reports.html` 的 `| urlencode` 同口径）：
    # 文件名是用户可控的（往报告目录里拷文件即可），**不编码会让 `#` / `?` 截断 URL**，
    # 那种失败表现为"预览 404"，排查方向会被完全带偏。Jinja 的自动转义另管 HTML 引号安全。
    encoded = quote(filename)
    # 日期从文件名反推（`report_date_of` 是唯一的认日期入口，别在这里另写正则）；
    # 认不出就给「—」——预览页仍要能打开，不因为文件名不规范而 404。
    from iims_server.core.report import report_date_of

    date = report_date_of(filename)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · {filename}",
        meta=[
            ("项目", project.name),
            ("文件", filename),
            ("日期", date.strftime("%Y-%m-%d") if date is not None else "—"),
            ("大小", f"{max(1, round(target.stat().st_size / 1024))} KB"),
        ],
        # 模板是逐字用的（`report_preview.html` 不拼前缀），所以这里必须给**完整**路径。
        iframe_url=deps.context_url(request, f"/projects/{project.slug}/reports/{encoded}?inline=1"),
        download_url=deps.context_url(request, f"/projects/{project.slug}/reports/{encoded}"),
        back_url=deps.context_url(request, f"/projects/{project.slug}/reports"),
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )


# ---------- 详情 / 轮询 / 报告 ----------


def _visible_run(
    request: Request, run_id: int, scope: Scope, conn: sqlite3.Connection, capability
):
    """取行 + 判项目能力；越权/不存在 → ``PermissionError``（统一 404）。

    ``/runs/*`` 没有 ``project_id`` 路径参数，所以能力只能拿 ``row["project_slug"]`` 判。
    """
    row = executor.get_run(run_id, scope, conn=conn)
    roles = getattr(request.state, "roles", None) or {}
    rbac.require(
        request.state.user, capability, project_id=row["project_slug"], roles=roles,
    )
    return row


def _terminal_detail_items(run_id: int, *, conn: sqlite3.Connection) -> list[dict] | None:
    """终态轮次的逐项明细（``item_result`` 还原，运行中的明细走内存注册表，见 run_detail）。

    ``list_for_run`` 按 ``(ordinal, id)`` 排——http / db 两类的 ordinal 各自从 0 计数，
    直接用会交错；明细清单按「应用在前、数据库在后」重排（与报告分区一致）。
    老轮次 / 已停止的轮次没有逐项行 → ``None``（模板优雅降级，整区不出现）。
    """
    rows = [
        row for row in results_dao.list_for_run(run_id, conn=conn)
        if row["kind"] in ("http", "db")
    ]
    rows.sort(key=lambda row: (0 if row["kind"] == "http" else 1, row["ordinal"]))
    return [
        {
            "kind": row["kind"],
            "name": row["name"],
            "verdict": row["verdict"],
            "elapsed_ms": row["elapsed_ms"],
        }
        for row in rows
    ] or None


@router.get("/runs/{run_id}")
def run_detail(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """轮次详情页（轮询进度；状态一变就整页刷新以渲染终态）。

    明细进度（2026-11-22）：运行中把内存注册表快照（``executor.live_progress``）传给
    模板做**初始渲染**（JS 每 3s 从 `status.json` 增量重建同一形状）；终态轮次从
    `item_result` 服务端渲染同一份明细——两条数据源、一个形状。

    停止入口是否渲染由 ``executor.can_stop``（进程内有没有活动执行器）判定，而不是光看
    行状态：进程重启遗留的孤儿 ``running`` 行没有执行器，给了按钮点下去必然 409
    （worker 在进收尾前 pop 掉条目，这个判据同时覆盖"收尾阶段不再可停"）。
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    project = projects_dao.get(scope, conn, row["project_slug"])
    # 项目被删（轮次仍可见）→ 导航模块回退默认全集，与 macro 的缺省口径一致
    enabled_modules = (
        project.enabled_modules if project is not None else list(DEFAULT_NAV_MODULES)
    )
    roles = getattr(request.state, "roles", None) or {}
    running = row["status"] == "running"
    live = executor.live_progress(run_id) if running else None
    detail_items = None if running else _terminal_detail_items(run_id, conn=conn)
    return render(
        request,
        "run_detail.html",
        active="projects",
        run=dict(row),
        live=live,
        detail_items=detail_items,
        enabled_modules=enabled_modules,
        can_stop=(
            running
            and executor.can_stop(run_id)
            and rbac.can(
                request.state.user,
                rbac.Capability.RUN_INSPECTION,
                project_id=row["project_slug"],
                roles=roles,
            )
        ),
    )


@router.get("/runs/{run_id}/status.json")
def run_status_json(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> dict:
    """轮询用摘要。

    ⚠️ 路径刻意**不是** ``/runs/{run_id}.json``：``{run_id}`` 段在 Starlette 里是 ``[^/]+``，
    带点号的后缀会与详情路由抢匹配，能否命中取决于注册顺序（靠顺序侥幸）。

    明细进度（2026-11-22）：旧键 ``{status, done, total, kind}`` 形状**逐字节不变**；
    运行中把计数切到内存注册表（**中途逐项推进**——DB 列只在开始写 0/N、收尾写 N/N，
    早先整个 HTTP+DB 阶段页面都停在 0/N）并追加明细键；无注册表条目（worker 尚未
    登记清单的极小窗口 / 重启边缘）回落 DB 行。终态轮次不追加任何键（明细由详情页
    从 `item_result` 渲染）。
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    payload: dict = {
        "status": row["status"],
        "done": row["progress_done"],
        "total": row["progress_total"],
        "kind": row["kind"],
    }
    if row["status"] == "running":
        live = executor.live_progress(run_id)
        if live is not None:
            payload["done"] = live["done"]
            payload["total"] = live["total"]
            payload.update(
                {
                    "phase": live["phase"],
                    "phase_label": live["phase_label"],
                    "phase_elapsed_seconds": live["phase_elapsed_seconds"],
                    "run_elapsed_seconds": live["run_elapsed_seconds"],
                    "disabled_count": live["disabled_count"],
                    "items": live["items"],
                }
            )
    return payload


def _not_found(request: Request):
    """统一 404 页（与 `routes_projects` 同款：越权/不存在字节一致）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


#: `?inline=1`（预览）时追加到报告响应上的安全头。
#:
#: - `default-src 'none'` 覆盖了 `script-src` ⇒ **归档报告里的脚本即使被直接打开也不会执行**
#:   （历史报告是磁盘上的任意 HTML，可能来自桌面端或手工拷入，这是本功能唯一真正的风险点）；
#: - `style-src 'unsafe-inline'` 是必需的：报告全用内联样式；
#: - `frame-ancestors 'self'` 既允许我们自己的预览页内嵌，又挡住别的站点嵌入（点击劫持）；
#: - `nosniff` 禁止内容类型嗅探。
#: **刻意不给 `img-src`**：我们生成的报告里没有图片；将来真要放图/外链，必须来这里显式放开。
_INLINE_REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"


def inline_report_headers(filename: str) -> dict[str, str]:
    """预览（`inline=True`）时**覆盖**报告响应的 `Content-Disposition` 并加安全头。

    `inline=False`（下载）**完全不经过它** —— 那条路逐字保持改前行为，既有下载用例就是证据。
    文件名仍按 RFC 5987 给 UTF-8 真名（HTTP 头是 latin-1，中文直接塞会 `UnicodeEncodeError`），
    这样"预览时另存为"拿到的还是正确文件名。
    """
    ascii_name = filename.encode("ascii", "ignore").decode("ascii") or "report.html"
    return {
        "content-disposition": (
            f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'
        ),
        "content-security-policy": _INLINE_REPORT_CSP,
        "x-content-type-options": "nosniff",
    }


def audit_report_read(
    conn: sqlite3.Connection,
    *,
    inline: bool,
    user: User,
    object_type: str,
    object_id: str,
    project_id: str,
    detail: dict,
    ip: str,
) -> None:
    """报告**被读出去**时的审计：下载 → ``download_report``，预览 → ``preview_report``。

    ⚠️ `action` 必须是**常量字符串**：`tests/test_server_audit_labels.py` 用 `ast` 扫全部
    `audit_dao.record(action=...)` 调用点，写成变量或条件表达式会让标签检查漏掉它（守卫会响亮失败）。
    所以这里刻意 `if/else` **两次字面量调用**，而不是 `action=... if inline else ...` ——
    把这条规则留在**一个**地方，比在三处路由里各写一遍更不容易破。
    """
    common = {
        "user_id": user.id,
        "object_type": object_type,
        "object_id": str(object_id),
        "project_id": project_id,
        "detail": detail,
        "ip": ip,
    }
    if inline:
        audit_dao.record(conn, action="preview_report", **common)
    else:
        audit_dao.record(conn, action="download_report", **common)


@router.get("/runs/{run_id}/report", response_class=FileResponse)
def download_run_report(
    request: Request,
    run_id: int,
    inline: bool = Query(False),
    theme: str = Query("light"),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """下载该轮落盘的 HTML 报告（v1.0 设计 §8.1 的 ``GET /runs/{id}/report``）。

    两条硬要求：

    1. **包含性校验**：``report_path`` 是库里的字符串，解析后必须落在报告根
       （``paths.reports_dir()``）之内。否则一个被篡改的 ``report_path``（``../../etc/passwd``）
       会变成任意文件读取。
    2. **下载要审计**（v1.0 §8.1）。审计只记 run_id 与 kind，**不记路径全文**。
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)

    # 优先**从 DB 重建**（v1.0 §8.1）：同一天再跑一轮会覆盖磁盘上那份按日文件，
    # 只有重建出来的才是"那一轮"的报告。v10 之前的老轮次没有逐项结果 → 回落到磁盘文件。
    # 主题只在 inline 预览时生效（下载 / 附件一律固化浅色，与落盘那份逐字节一致）；
    # theme 白名单收窄到 dark，其余值一律当浅色，避免把任意串塞进 <html> 属性。
    effective_theme = "dark" if (inline and theme == "dark") else "light"
    rebuilt = executor.read_run_report(run_id, conn=conn, theme=effective_theme)
    if rebuilt is not None:
        html, filename = rebuilt
        audit_report_read(
            conn,
            inline=inline,
            user=user,
            object_type="run",
            object_id=run_id,
            project_id=row["project_slug"],
            detail={"kind": row["kind"], "rebuilt": True},
            ip=deps.client_ip(request),
        )
        # 文件名含中文：HTTP 头是 latin-1 编码，直接塞 `filename="中文.html"` 会
        # `UnicodeEncodeError`（实测踩到）。按 RFC 5987 给两个形态：ASCII 兜底 + UTF-8 真名。
        ascii_name = filename.encode("ascii", "ignore").decode("ascii") or f"run{run_id}.html"
        disposition = (
            f'attachment; filename="{ascii_name}"; '
            f"filename*=UTF-8''{quote(filename)}"
        )
        headers = {"content-disposition": disposition}
        if inline:
            headers.update(inline_report_headers(filename))
        return Response(
            content=html,
            media_type="text/html",
            headers=headers,
        )

    report_path = row["report_path"]
    if not report_path:
        return PlainTextResponse("该轮次没有报告（已停止或执行失败）", status_code=404)

    target = paths.contained_report_file(report_path)
    if target is None:
        # 库里记着路径但盘上没有 / 路径越界：都当「报告不可用」，不泄露路径细节。
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)

    audit_report_read(
        conn,
        inline=inline,
        user=user,
        object_type="run",
        object_id=run_id,
        project_id=row["project_slug"],
        detail={"kind": row["kind"], "rebuilt": False},
        ip=deps.client_ip(request),
    )
    response = FileResponse(
        target,
        media_type="text/html",
        filename=target.name,
        content_disposition_type="attachment",
    )
    if inline:
        response.headers.update(inline_report_headers(target.name))
    return response


@router.get("/runs/{run_id}/report/preview")
def preview_run_report(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """轮次报告的**管理端预览页**（外壳：元信息 + 下载/返回 + 沙箱 iframe）。

    权限与下载一致（``VIEW_REPORTS``）；报告不存在时与下载**同口径 404**，不另造错误语义。
    ⚠️ **不挂** ``_REQUIRE_VIEW``：``/runs/*`` 路径里没有 ``project_id``，那条依赖会在解析期抛
    ``RuntimeError``（→500）。授权一律走 :func:`_visible_run`（与上面下载路由同款，见模块开头说明）。
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    project = projects_dao.get(scope, conn, row["project_slug"])
    # 口径与下载（`download_run_report`）**完全对齐**：先看能不能从 DB 重建那一轮的报告，
    # 不能重建才回落到磁盘路径。只看 `report_path` 会漏掉"重建得出来但没落盘"的轮次，
    # 于是同一轮出现"预览 404、下载 200"。
    if project is None or (
        not row["report_path"] and executor.read_run_report(run_id, conn=conn) is None
    ):
        return PlainTextResponse("该轮次没有报告（已停止或执行失败）", status_code=404)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 巡检轮次 #{run_id}",
        meta=[
            ("项目", project.name),
            ("轮次", f"#{run_id}"),
            ("类型", "HTTP 巡检" if row["kind"] == "http" else "数据库巡检"),
            # 结论直接由轮次状态翻译，**不另算一遍**（`row["status"]` 就是权威）：
            # 与报告正文结论同源，避免"预览页正常、报告异常"这种分叉。
            ("结论", {"ok": "正常", "fail": "异常", "stopped": "已停止", "skipped": "已跳过"}.get(
                row["status"], row["status"]
            )),
            ("开始", row["started_at"]),
            ("完成", row["finished_at"] or "—"),
        ],
        # 模板逐字使用，必须给完整路径（见 `preview_archived_report` 同款说明）。
        iframe_url=deps.context_url(request, f"/runs/{run_id}/report?inline=1"),
        download_url=deps.context_url(request, f"/runs/{run_id}/report"),
        back_url=deps.context_url(request, f"/runs/{run_id}"),
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )
