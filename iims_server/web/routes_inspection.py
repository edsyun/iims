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
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

from .. import executor, paths, rbac
from ..dao import audit as audit_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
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
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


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
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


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
    return RedirectResponse(f"/runs/{run_id}", status_code=303)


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


@router.get("/runs/{run_id}")
def run_detail(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """轮次详情页（轮询进度；状态一变就整页刷新以渲染终态）。"""
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    roles = getattr(request.state, "roles", None) or {}
    return render(
        request,
        "run_detail.html",
        active="projects",
        run=dict(row),
        can_stop=(
            row["status"] == "running"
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
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    return {
        "status": row["status"],
        "done": row["progress_done"],
        "total": row["progress_total"],
        "kind": row["kind"],
    }


@router.get("/runs/{run_id}/report", response_class=FileResponse)
def download_run_report(
    request: Request,
    run_id: int,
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
    rebuilt = executor.read_run_report(run_id, conn=conn)
    if rebuilt is not None:
        html, filename = rebuilt
        audit_dao.record(
            conn,
            action="download_report",
            user_id=user.id,
            object_type="run",
            object_id=str(run_id),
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
        return Response(
            content=html,
            media_type="text/html",
            headers={"content-disposition": disposition},
        )

    report_path = row["report_path"]
    if not report_path:
        return PlainTextResponse("该轮次没有报告（已停止或执行失败）", status_code=404)

    root = paths.reports_dir().resolve()
    target = (paths.data_dir() / report_path).resolve()
    # 注意 `not target.is_file()` **必须**放在前面用 `or` 连：目标不是普通文件时
    # （例如指向报告根目录本身）`root in target.parents` 为假，先判存在性才不会漏。
    if not target.is_file() or root not in target.parents:
        # 库里记着路径但盘上没有 / 路径越界：都当「报告不可用」，不泄露路径细节。
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)

    audit_dao.record(
        conn,
        action="download_report",
        user_id=user.id,
        object_type="run",
        object_id=str(run_id),
        project_id=row["project_slug"],
        detail={"kind": row["kind"], "rebuilt": False},
        ip=deps.client_ip(request),
    )
    return FileResponse(
        target,
        media_type="text/html",
        filename=target.name,
        content_disposition_type="attachment",
    )
