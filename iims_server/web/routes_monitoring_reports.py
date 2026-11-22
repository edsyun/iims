"""iims_server/web/routes_monitoring_reports.py — 报告 + API（主机列表/详情 API、监控报告导出/预览、周报表导出/预览）。

所有报告路由（``export_report``, ``preview_monitoring_report``, ``export_weekly_report``,
``preview_weekly_report``）和 JSON API（``list_assets_api``, ``get_asset_api``,
``list_metrics_api``, ``get_metrics_summary_api``）集中在此。页面处理由
``routes_monitoring`` 负责，写操作由 ``routes_monitoring_forms`` 负责。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Any, Mapping
from urllib.parse import quote

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from iims_server.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WATCH_PERCENT,
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    host_verdict,
)
from iims_server.core.report import safe_name_component

from .. import rbac, secretstore
from ..collector.ssh_collector import COLLECTION_COMMANDS, MetricSpec
from ..dao import audit as audit_dao
from ..dao import host_agent as agent_dao
from ..dao import host_monitor as host_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User, now_text, parse_text
from . import deps
from .rendering import render
from .routes_inspection import audit_report_read, inline_report_headers
from .routes_monitoring_views import (
    _MAX_DAYS,
    _MIN_DAYS,
    HISTORY_PAGE_SIZE,
    _agent_view,
    _can_edit,
    _credential_view,
    _display_value,
    _growth_rows,
    _metric_rows,
    _monitoring_of,
    _not_found,
    _parse_int,
    _relative_time,
    _snapshots,
    _trends,
)

#: 模块日志器
_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

router = APIRouter()

def _host_detail_response(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    asset,
    *,
    error: str = "",
    days: int = 7,
    page: int = 1,
    agent_command: str = "",
    agent_command_display: str = "",
):
    """详情页上下文的**唯一**构造点：GET 与"凭据表单校验失败 200 重渲染"共用。

    ⚠️ 这是普通函数、**不是路由**：``@router.get`` 必须留在下面 `host_detail_page` 上。
    复制一份装饰器会产出两条同路径的 GET 路由，后注册的那条永远不命中，路由清单守卫会红。

    ``agent_command`` 由**调用方**算好传进来（只有"刚生成令牌"那一次才有值）：
    在这里拼会让它变成"每次渲染都有的东西"，而明文令牌除了那一刻**无处可取**。
    它与 ``agent_command_display`` 是**同一条命令的两种形态**：前者单行（复制按钮的源数据），
    后者折行（`<pre>` 里给人看）。两者都为空的含义是"这次没有明文"，不是"折叠"。
    """
    snapshots = _snapshots(scope, conn, project.slug, asset.ip, days)
    pages = max(1, -(-len(snapshots) // HISTORY_PAGE_SIZE))
    current = min(page, pages)
    start = (current - 1) * HISTORY_PAGE_SIZE

    summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)

    return render(
        request,
        "host_detail.html",
        active="projects",
        project=project,
        agent=_agent_view(scope, conn, project.slug, asset.ip),
        agent_command=agent_command,
        agent_command_display=agent_command_display,
        asset={
            "ip": asset.ip,
            "type": asset.type,
            "environment": asset.environment,
            "notes": asset.notes,
            # 详情页要能说出「已停用」：收藏的/直接粘贴的 URL 不会经过列表页，
            # 页面自己必须讲真话（否则会显示「立即采集」，点进去那台机器又不在采集范围内）。
            "enabled": asset.enabled,
            "updated_at": asset.updated_at,
        },
        has_metrics=bool(summary),
        metric_rows=_metric_rows(summary),
        trends=_trends(snapshots),
        # 「较窗口起点」与折线图用**同一份**窗口快照：不额外查库（设计 §2.1）。
        growth_rows=_growth_rows(snapshots),
        days=days,
        page=current,
        pages=pages,
        total_snapshots=len(snapshots),
        snapshots=[
            {
                "at": at,
                "relative": _relative_time(at),
                # ⚠️ 键名不能叫 ``values``：Jinja 里 ``row.values`` 会解析到 dict 自带的
                # ``.values()`` 方法（而不是键），渲染时炸成
                # ``'builtin_function_or_method object' has no attribute 'items'``。
                "texts": {
                    spec.name: _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if not spec.is_numeric
                },
                "numbers": [
                    _display_value(spec, snapshot.get(spec.name))
                    for spec in COLLECTION_COMMANDS
                    if spec.is_numeric
                ],
            }
            for at, snapshot in snapshots[start : start + HISTORY_PAGE_SIZE]
        ],
        numeric_columns=[
            {"name": spec.name, "label": spec.label}
            for spec in COLLECTION_COMMANDS
            if spec.is_numeric
        ],
        last_collected=_relative_time(
            host_dao.latest_collected_at(scope, conn, project.slug)
        ),
        can_edit=_can_edit(request, project.slug),
        credential=_credential_view(scope, conn, project.slug, ip=asset.ip),
        error=error,
    )


@router.get("/projects/{project_id}/monitoring/hosts/{ip}", dependencies=_REQUIRE_VIEW)
def host_detail_page(
    request: Request,
    project_id: str,
    ip: str,
    days: str = Query("7"),
    page: str = Query("1"),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """单机详情：当前 14 个指标 + 3 张趋势图 + 历史快照表（``VIEW_REPORTS``）。

    ``days`` / ``page`` 用 :func:`_parse_int` 收口：手工输入 ``?days=abc&page=-5`` 时
    应当照常渲染页面，而不是返回框架的 422 JSON。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)

    window = _parse_int(days, 7, low=_MIN_DAYS, high=_MAX_DAYS)
    # 先用 1 页算出总页数，再把页码夹进 [1, pages]（`_host_detail_response` 内部会再夹一次）
    return _host_detail_response(
        request, conn, scope, project, asset,
        days=window, page=_parse_int(page, 1, low=1, high=_MAX_DAYS),
    )


# ==================== JSON API ====================
# 这些端点是"页面之外"的机器接口（当前的页面全部服务端渲染，不 fetch）。
# 路径同样必须在项目作用域下——否则 require_project 拿不到 project_id（模块 docstring）。


@router.get("/projects/{project_id}/monitoring/api/assets", dependencies=_REQUIRE_VIEW)
def list_assets_api(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """项目的主机资产列表。

    Returns:
        ``{"assets": [{ip, type, environment, notes, enabled, updated_at}]}``
    """
    assets = host_dao.list_assets(scope, conn, project_id)
    return {
        "assets": [
            {
                "ip": a.ip,
                "type": a.type,
                "environment": a.environment,
                "notes": a.notes,
                # 机器接口必须能分辨"停用"：停用 = 不采集、不进报告（AGENTS.md §4.6）。
                # 缺了这个字段，调用方只能把停用主机当成启用主机，两边对同一份数据的结论就不同了。
                "enabled": a.enabled,
                "updated_at": a.updated_at,
            }
            for a in assets
        ]
    }


@router.get(
    "/projects/{project_id}/monitoring/api/assets/{ip}",
    dependencies=_REQUIRE_VIEW,
    response_model=None,
)
def get_asset_api(
    request: Request,
    project_id: str,
    ip: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any] | PlainTextResponse:
    """单个主机资产；不存在 → 404。

    Returns:
        ``{"asset": {ip, type, environment, notes, enabled, updated_at}}``
    """
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return PlainTextResponse("主机不存在", status_code=404)
    return {
        "asset": {
            "ip": asset.ip,
            "type": asset.type,
            "environment": asset.environment,
            "notes": asset.notes,
            # 与列表接口同口径：``enabled`` 必须出现在单个资产的载荷里。
            "enabled": asset.enabled,
            "updated_at": asset.updated_at,
        }
    }


@router.get("/projects/{project_id}/monitoring/api/metrics", dependencies=_REQUIRE_VIEW)
def list_metrics_api(
    request: Request,
    project_id: str,
    ip: str = Query(..., description="主机 IP 地址"),
    days: int = Query(7, ge=1, le=365, description="查询天数（默认 7 天，最大 365 天）"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """主机的历史指标（最新在前）。

    Returns:
        ``{"metrics": [{metric, value, text_value, collected_at}]}``
    """
    metrics = host_dao.list_metrics(scope, conn, project_id, ip, days)
    return {
        "metrics": [
            {
                "metric": m.metric,
                "value": m.value,
                "text_value": m.text_value,
                "collected_at": m.collected_at,
            }
            for m in metrics
        ]
    }


@router.get(
    "/projects/{project_id}/monitoring/api/metrics/summary",
    dependencies=_REQUIRE_VIEW,
    response_model=None,
)
def get_metrics_summary_api(
    request: Request,
    project_id: str,
    ip: str = Query(..., description="主机 IP 地址"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any] | PlainTextResponse:
    """主机**最新**指标摘要；该主机一条指标都没有 → 404。"""
    summary = host_dao.get_metrics_summary(scope, conn, project_id, ip)
    if not summary:
        return PlainTextResponse("主机无指标数据", status_code=404)
    return {"summary": summary}


# ==================== 报告导出（自包含 HTML）====================


def _report_filename(project_name: str, now: datetime | None = None) -> str:
    """报告下载用的文件名；项目名必须过 ``safe_name_component``（AGENTS.md §5 的硬约定）。

    项目名是自由文本（项目管理员可改），直接拼进文件名会带上 ``/``、``..`` 之类；
    别处另写一套清洗一定会与 ``core/report.py`` 漂移。
    """
    stamp = (now or datetime.now()).strftime("%Y%m%d")
    component = safe_name_component(project_name)
    prefix = f"{component}-" if component else ""
    return f"主机巡检-{prefix}{stamp}.html"


@router.get(
    "/projects/{project_id}/monitoring/report",
    dependencies=_REQUIRE_VIEW,
    response_class=HTMLResponse,
)
def export_report(
    request: Request,
    project_id: str,
    inline: bool = Query(False),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> HTMLResponse:
    """导出项目的主机巡检报告（自包含 HTML，可直接分享）。

    只含**启用**主机（停用 = 不纳入巡检范围，报告里另有一行口径说明）。
    一台可报的主机都没有时返回一段中文提示页（**不是** 404：项目存在、只是没有可报的对象）。
    提示页还要区分两种"没有"：「暂无主机数据」是**一台都没录**，「全部主机已停用（未纳入报告）」
    是**录了但都被停用**——后者的下一步操作（去列表页启用）与前者的（去录入）完全不同，
    合成一句话会让人以为数据丢了。

    ``?inline=1`` = 管理端预览（disposition 换 ``inline`` + CSP/nosniff），内容与下载**逐字相同**。
    报告是**现生成**的（不是"从 DB 重建"），所以审计 ``detail`` 只记 ``kind``，不写 ``rebuilt``。

    ⚠️ 「暂无主机数据」那条提示页与"正常生成报告"**共用同一个出口**：先拿到 ``response``，
    再无差别地加 disposition / inline 头与记审计。别在空主机分支里提前 ``return`` ——
    那样 `?inline=1` 在那条路径上既没有 inline/CSP/nosniff，也不写审计，与字面口径不符。
    """
    from ..reporter.html_report import generate_monitoring_report

    # 与同文件其它预览路由一致地收口：项目不存在 → 统一 404（`_REQUIRE_VIEW` 实际上已经保证
    # 它存在，这里是为了让下面 `project.slug` / `project.name` 的使用不依赖那个隐含前提）。
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    assets = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    if not assets:
        # 看着像多余的第二次查询，其实是唯一能把两种空态分开的判据（``only_enabled`` 已经把
        # 停用行滤掉了，从空列表本身反推不出"到底是没录还是全停用"）。
        has_any = bool(host_dao.list_assets(scope, conn, project_id))
        heading = "全部主机已停用（未纳入报告）" if has_any else "暂无主机数据"
        response = HTMLResponse(
            "<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<title>主机巡检报告</title></head><body>"
            f"<h1>{heading}</h1>"
            # ⚠️ 这段是**手写 HTML**、不走模板，所以 `{{ context_path }}` 帮不上忙：
            # 站内链接必须自己过 `deps.context_url`，否则部署在 `/iims` 下时这个「返回主机巡检」
            # 会打到 `/projects/...` —— 应用根路径之外，浏览器拿到 404。
            f"<p><a href=\"{deps.context_url(request, _monitoring_of(project_id))}\">"
            "返回主机巡检</a></p>"
            "</body></html>"
        )
    else:
        host_summaries: list[dict[str, Any]] = [
            {
                "asset": {
                    "ip": asset.ip,
                    "type": asset.type,
                    "environment": asset.environment,
                    "notes": asset.notes,
                },
                "summary": host_dao.get_metrics_summary(scope, conn, project_id, asset.ip),
            }
            for asset in assets
        ]
        response = HTMLResponse(content=generate_monitoring_report(project_id, host_summaries))

    # 文件名两条路径同源（`_report_filename`），提示页也带同一个 disposition —— 它确实把
    # "报告"页发出去了，只是内容是提示文案。
    filename = _report_filename(project.name)
    # RFC 5987：中文文件名只能用 filename*（裸 filename= 会被浏览器按 latin-1 糟蹋）
    response.headers["Content-Disposition"] = (
        "attachment; filename=\"monitoring-report.html\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    # 监控报告原先**没有**审计（只导出 HTML）；补上读审计，这样"预览/下载监控报告"也可追溯。
    # 提示页同样记：`detail` 与正常分支同形（`object_type="project"`、`object_id=project.slug`）。
    audit_report_read(
        conn,
        inline=inline,
        user=user,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"kind": "monitoring"},
        ip=deps.client_ip(request),
    )
    if inline:
        response.headers.update(inline_report_headers(filename))
    return response


@router.get(
    "/projects/{project_id}/monitoring/report/preview", dependencies=_REQUIRE_VIEW
)
def preview_monitoring_report(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """主机巡检报告的**管理端预览页**（外壳 + 沙箱 iframe）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    hosts = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 主机巡检 · {project.name}",
        meta=[
            ("项目", project.name),
            ("已启用主机", f"{len(hosts)} 台"),
            # 报告是**现生成**的（每次请求都重跑一遍），所以"生成时间"就是这一刻。
            # ⚠️ 用**绝对时间**而不是 `_relative_time`：后者对"此刻"恒等于「刚刚」，等于没信息；
            # 格式与报告自己页脚的时间口径一致（`%Y-%m-%d %H:%M`）。
            ("生成时间", f"{datetime.now().astimezone():%Y-%m-%d %H:%M}"),
        ],
        # 模板逐字使用，必须给完整路径（见 `routes_inspection.preview_archived_report` 同款说明）。
        iframe_url=deps.context_url(request, f"/projects/{project.slug}/monitoring/report?inline=1"),
        download_url=deps.context_url(request, f"/projects/{project.slug}/monitoring/report"),
        back_url=deps.context_url(request, f"/projects/{project.slug}/monitoring"),
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )


#: xlsx 的 MIME（`openpyxl` 产出的就是一个 zip 容器）。
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

#: 周报**生成不可用**时的响应文案（模板缺失 / 依赖没装）。刻意**不含路径**：
#: 异常文本里有服务端绝对路径，而任何 `VIEW_REPORTS` 用户都能看到响应体 —— 完整原因只进日志。
#: 下载口与预览页**共用这一份**，避免两处文案各自漂移。
_WEEKLY_UNAVAILABLE_MESSAGE = "周报模板缺失，请联系管理员（详见服务端日志）"


@router.get(
    "/projects/{project_id}/monitoring/weekly-report",
    dependencies=_REQUIRE_VIEW,
)
def export_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """导出**周巡检报告**（Excel）。

    - 默认周期 = **上一个完整自然周**；``?week=YYYY-MM-DD`` 取该日期所在的那一周。
    - 权限与其它报告一致（``VIEW_REPORTS``）；下载**写审计**（只记周区间与台数，不记 IP 明细）。
    - **按需生成、不落盘归档**（YAGNI）：要留档就把文件存到自己那儿。
    - 0 台已启用主机**也返回一份 xlsx**（详情表里有一行说明），不是错误页——与
      `/monitoring/report` 那个 HTML 提示页的取舍不同：周报是"给出去填的表"，空表也是表。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        content = render_weekly_workbook(report)
    except WeeklyReportUnavailable as exc:
        # 模板缺失 / 依赖漏装：**完整原因只进日志**（异常文本里有服务端绝对路径），
        # 响应体给不含路径的中文——任何 VIEW_REPORTS 用户都看得到它。
        _logger.exception("周巡检报告生成失败：%s", exc)
        return PlainTextResponse(_WEEKLY_UNAVAILABLE_MESSAGE, status_code=500)

    audit_dao.record(
        conn,
        action="download_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )

    filename = (
        f"周巡检报告_{safe_name_component(project.name)}_{window.monday.isoformat()}.xlsx"
    )
    response = Response(content=content, media_type=XLSX_MIME)
    # RFC 5987：中文文件名只能用 filename*（裸 filename= 会被按 latin-1 糟蹋）。
    response.headers["Content-Disposition"] = (
        "attachment; filename=\"weekly-report.xlsx\"; "
        f"filename*=UTF-8''{quote(filename)}"
    )
    return response


@router.get(
    "/projects/{project_id}/monitoring/weekly-report/preview", dependencies=_REQUIRE_VIEW
)
def preview_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """周报的**管理端预览页**：服务端把 xlsx 转成表格（浏览器不能原生渲染 xlsx）。

    这是四个预览页里**唯一自己写审计**的一个（`preview_weekly_report`）：表格是它渲染的，
    没有第二次请求；另外三个 HTML 预览页只是外壳，字节由 iframe 那次 `?inline=1` 发出去、
    由那边记 `preview_report`——**同一次浏览只留一条审计**。
    """
    from ..reporter.xlsx_preview import workbook_to_sheets
    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        sheets = workbook_to_sheets(render_weekly_workbook(report))
    except WeeklyReportUnavailable as exc:
        # 与下载口同款脱敏：异常文本含服务端绝对路径，**只进日志**。
        _logger.exception("周报预览生成失败：%s", exc)
        return PlainTextResponse(_WEEKLY_UNAVAILABLE_MESSAGE, status_code=500)

    audit_dao.record(
        conn,
        action="preview_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )
    download = deps.context_url(request, f"/projects/{project.slug}/monitoring/weekly-report")
    if week:
        download = f"{download}?week={quote(week)}"
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 周巡检报告 · {project.name}",
        meta=[("项目", project.name), ("报告周期", window.label), ("纳入主机", f"{len(report.hosts)} 台")],
        sheets=sheets,
        download_url=download,
        back_url=deps.context_url(request, f"/projects/{project.slug}/monitoring"),
        note="近似预览：不还原颜色、数字格式与换行；正式填报请下载 xlsx。",
    )
