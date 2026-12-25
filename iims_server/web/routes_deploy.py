"""项目部署管理页面。"""

import json
import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import cmdb_ledger, deploy_executor, deploy_health, deploy_workflow
from ..dao import deploy_assets, deploy_orders, deploy_runs, deploy_templates
from ..dao import projects as projects_dao
from ..dao import users as users_dao
from ..dao.scope import Scope
from ..deploy_adapters import ADAPTERS, read_deploy_json
from ..deploy_ledger import (
    ARTIFACT_KINDS, BUILTIN_MODELS, RESOURCE_CLASSES, RESOURCE_KINDS, validate_deploy_text,
)
from ..models import User, now_text
from ..rbac import Capability
from . import deps
from .rendering import render

router = APIRouter()
_logger = logging.getLogger(__name__)
_REQUIRE_VIEW = [Depends(deps.require_project(Capability.VIEW_REPORTS))]
_REQUIRE_EDIT = [Depends(deps.require_project(Capability.EDIT_PROJECT))]
_REQUIRE_RUN = [Depends(deps.require_project(Capability.RUN_DEPLOYMENT))]
_PAGE_SIZE = 50
_TERMINAL_RUN_STATES = ("succeeded", "failed", "interrupted")
_HEALTH_STATUS_LABELS = {
    "pending": "待巡检", "ok": "正常", "fail": "异常", "unknown": "未知",
}


def _project(scope, conn, project_id):
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        raise PermissionError
    return project


def _can(request, capability):
    return capability.value in (getattr(request.state, "capabilities", None) or ())


def _user_names(conn, user_ids):
    names = {}
    for user_id in {value for value in user_ids if value}:
        account = users_dao.get(conn, user_id)
        names[user_id] = account.username if account is not None else "已删除用户"
    return names


def _order_summary(order):
    """列表只读冻结快照的展示字段，不回查可能已改名或删除的台账。"""
    try:
        spec = read_deploy_json(order["spec_json"], "部署快照")
    except ValueError:
        return {}
    if not isinstance(spec, dict):
        return {}
    summary = {}
    for field, section, key in (
        ("app_name", "app", "name"), ("environment_name", "environment", "name"),
        ("executor_kind", "template", "executor_kind"), ("artifact_version", "artifact", "version"),
    ):
        item = spec.get(section)
        summary[field] = item.get(key, "") if isinstance(item, dict) else ""
    return summary


@router.get("/projects/{project_id}/deploy", dependencies=_REQUIRE_VIEW)
def deploy_page(
    request: Request,
    project_id: str,
    status: str = Query(""),
    page: int = Query(1, ge=1, le=1_000_000),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    project = _project(scope, conn, project_id)
    statuses = deploy_workflow.ORDER_LABELS
    status = status if status in statuses else ""
    rows = deploy_orders.list_orders(
        scope, conn, project_id, state=status, now=now_text(), limit=_PAGE_SIZE + 1, offset=(page - 1) * _PAGE_SIZE,
    )
    visible = [
        {**row, "effective": deploy_workflow.effective_status(row), "summary": _order_summary(row)}
        for row in rows[:_PAGE_SIZE]
    ]
    return render(
        request, "deploy_orders.html", project=project, orders=visible, statuses=statuses, status=status,
        page=page, next_page=len(rows) > _PAGE_SIZE, can_run=_can(request, Capability.RUN_DEPLOYMENT),
        user_names=_user_names(conn, [row["requested_by"] for row in visible]),
        run_status_labels=deploy_workflow.RUN_STATUS_LABELS,
    )


def _template_page(request, scope, conn, project_id, *, template_id=None, values=None, error=""):
    project = _project(scope, conn, project_id)
    apps = deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["apps"])
    templates = []
    if template_id is None:
        templates = deploy_templates.list_templates(scope, conn, project_id)
    else:
        saved = deploy_templates.get_template(scope, conn, project_id, template_id)
        if saved is None:
            raise PermissionError
        if values is None:
            values = saved
    return render(
        request, "deploy_template_form.html" if template_id is not None else "deploy_templates.html",
        project=project, apps={row["id"]: row["name"] for row in apps},
        adapters={key: item.label for key, item in ADAPTERS.items()}, templates=templates,
        template_id=template_id, values=values or {}, error=error,
        can_edit=_can(request, Capability.EDIT_PROJECT),
    )


@router.get("/projects/{project_id}/deploy/templates", dependencies=_REQUIRE_VIEW)
def templates_page(
    request: Request, project_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _template_page(request, scope, conn, project_id)


@router.get("/projects/{project_id}/deploy/templates/{template_id}/edit", dependencies=_REQUIRE_EDIT)
def template_edit(
    request: Request, project_id: str, template_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _template_page(request, scope, conn, project_id, template_id=template_id)


def _safe_template_values(app_id, name, executor_kind, note):
    result = {"app_id": app_id, "executor_kind": executor_kind}
    for key, value in (("name", name), ("note", note)):
        try:
            result[key] = validate_deploy_text(value, "表单")
        except ValueError:
            continue
    return result


@router.post("/projects/{project_id}/deploy/templates", dependencies=_REQUIRE_EDIT)
@router.post("/projects/{project_id}/deploy/templates/{template_id}/update", dependencies=_REQUIRE_EDIT)
def template_save(
    request: Request, project_id: str, csrf_token: str = Form(""),
    app_id: str = Form(""), name: str = Form(""), executor_kind: str = Form(""),
    definition_json: str = Form(""), param_schema_json: str = Form(""), note: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    template_id = request.path_params.get("template_id")
    try:
        deploy_templates.save_template(
            scope, conn, project_id, template_id=template_id, app_id=app_id, name=name, executor_kind=executor_kind,
            definition_json=definition_json, param_schema_json=param_schema_json, note=note,
            user_id=user.id, ip=deps.client_ip(request),
        )
    except ValueError as error:
        return _template_page(request, scope, conn, project_id, template_id=template_id,
                              values=_safe_template_values(app_id, name, executor_kind, note), error=str(error))
    return RedirectResponse(deps.context_url(request, f"/projects/{project_id}/deploy/templates"), status_code=303)


@router.post("/projects/{project_id}/deploy/templates/{template_id}/delete", dependencies=_REQUIRE_EDIT)
def template_delete(
    request: Request, project_id: str, template_id: str, csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    try:
        deploy_templates.delete_template(scope, conn, project_id, template_id, user_id=user.id, ip=deps.client_ip(request))
    except ValueError as error:
        return _template_page(request, scope, conn, project_id, error=str(error))
    return RedirectResponse(deps.context_url(request, f"/projects/{project_id}/deploy/templates"), status_code=303)


def _resource_rows_with_ext(rows: list[dict]) -> list[dict]:
    """给资源行附上解析后的 ext 视图;坏 JSON 容忍为空,不阻断页面。"""
    view = []
    for row in rows:
        try:
            ext = json.loads(row.get("ext_json") or "{}")
        except ValueError:
            ext = {}
        view.append({**row, "ext": ext if isinstance(ext, dict) else {}})
    return view


def _new_order_page(request, scope, conn, project_id, *, error="", values=None):
    project = _project(scope, conn, project_id)
    records = {
        key: deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS[key])
        for key in ("apps", "environments", "artifacts", "targets")
    }
    ledger = cmdb_ledger.build_ledger_view(scope, conn, project_id)
    templates = deploy_templates.list_templates(scope, conn, project_id)
    template_params = {}
    for item in templates:
        saved = deploy_templates.get_template(scope, conn, project_id, item["id"])
        try:
            template_params[item["id"]] = read_deploy_json(saved["param_schema_json"], "参数定义")
        except (TypeError, ValueError):
            template_params[item["id"]] = []
    resources = deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["resources"])
    return render(
        request, "deploy_order_new.html", project=project, records=records, error=error, values=values or {},
        templates=templates, template_params=template_params,
        app_names={row["id"]: row["name"] for row in records["apps"]},
        environments={row["id"]: row["name"] for row in records["environments"]},
        asset_names={row["id"]: row["name"] for row in ledger["rows"]},
        asset_types=cmdb_ledger.TYPE_LABELS, artifact_kinds=ARTIFACT_KINDS,
        vm_resources=_resource_rows_with_ext([r for r in resources if r["class"] == "onprem_vm"]),
        cloud_resources=_resource_rows_with_ext([r for r in resources if r["class"] == "cloud"]),
        resource_kind_labels=RESOURCE_KINDS, resource_class_labels=RESOURCE_CLASSES,
    )


@router.get("/projects/{project_id}/deploy/orders/new", dependencies=_REQUIRE_RUN)
def order_new(
    request: Request, project_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _new_order_page(request, scope, conn, project_id)


@router.post("/projects/{project_id}/deploy/orders", dependencies=_REQUIRE_RUN)
def order_create(
    request: Request, project_id: str, csrf_token: str = Form(""),
    title: str = Form(""), reason: str = Form(""), app_id: str = Form(""),
    environment_id: str = Form(""), template_id: str = Form(""), artifact_id: str = Form(""),
    target_ids: list[str] | None = Form(None), resource_ids: list[str] | None = Form(None),
    params_json: str = Form("{}"), health_check: bool = Form(False),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    values = {
        "app_id": app_id, "environment_id": environment_id, "template_id": template_id,
        "artifact_id": artifact_id, "target_ids": target_ids or [], "health_check": health_check,
        "resource_ids": resource_ids or [],
    }
    try:
        order_id = deploy_workflow.create_order(
            scope, conn, project_id, **values, title=title, reason=reason,
            params=read_deploy_json(params_json, "部署参数"), user_id=user.id, ip=deps.client_ip(request),
        )
    except ValueError as error:
        for name, value in (("title", title), ("reason", reason)):
            try:
                values[name] = validate_deploy_text(value, "表单")
            except ValueError:
                continue
        return _new_order_page(request, scope, conn, project_id, error=str(error), values=values)
    return _order_redirect(request, project_id, order_id)


def _order_redirect(request, project_id, order_id):
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/deploy/orders/{order_id}"), status_code=303,
    )


def _order_page(request, scope, conn, project_id, order_id, user, *, error=""):
    project = _project(scope, conn, project_id)
    order = deploy_orders.get_order(scope, conn, project_id, order_id)
    if order is None:
        raise PermissionError
    try:
        spec, targets = deploy_workflow.frozen_snapshot(scope, conn, project_id, order)
    except ValueError as exc:
        spec, targets = None, []
        error = error or str(exc)
    status = deploy_workflow.effective_status(order)
    can_edit = _can(request, Capability.EDIT_PROJECT)
    can_run = _can(request, Capability.RUN_DEPLOYMENT)
    mine = order["requested_by"] == user.id
    can_decide = status == "pending_approval" and can_edit and not mine and spec is not None
    can_cancel = order["run_id"] is None and (
        status == "approved" and can_edit or status == "pending_approval" and (can_edit or can_run and mine)
    )
    can_execute = can_run and status == "approved" and order["run_id"] is None and spec is not None
    order_resources = _resource_rows_with_ext(
        deploy_orders.list_resources(scope, conn, project_id, order_id),
    ) if spec is not None else []
    return render(
        request, "deploy_order_detail.html", project=project, order=order, spec=spec, targets=targets,
        order_resources=order_resources,
        resource_kind_labels=RESOURCE_KINDS, resource_class_labels=RESOURCE_CLASSES,
        status=status, status_label=deploy_workflow.ORDER_LABELS[status], error=error,
        mine=mine, can_decide=can_decide, can_cancel=can_cancel, can_run=can_run,
        can_execute=can_execute,
        user_names=_user_names(conn, [order[k] for k in ("requested_by", "decided_by", "cancelled_by")]),
        asset_types=cmdb_ledger.TYPE_LABELS,
        run_status_labels=deploy_workflow.RUN_STATUS_LABELS,
    )


@router.get("/projects/{project_id}/deploy/orders/{order_id}", dependencies=_REQUIRE_VIEW)
def order_page(
    request: Request, project_id: str, order_id: str, user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _order_page(request, scope, conn, project_id, order_id, user)


@router.post("/projects/{project_id}/deploy/orders/{order_id}/approve", dependencies=_REQUIRE_EDIT)
@router.post("/projects/{project_id}/deploy/orders/{order_id}/reject", dependencies=_REQUIRE_EDIT)
@router.post("/projects/{project_id}/deploy/orders/{order_id}/cancel", dependencies=_REQUIRE_VIEW)
def order_change(
    request: Request, project_id: str, order_id: str, csrf_token: str = Form(""), note: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    try:
        error = deploy_workflow.change_order(
            scope, conn, project_id, order_id, action=request.scope["route"].path.rsplit("/", 1)[1],
            note=note, user_id=user.id, ip=deps.client_ip(request),
            can_edit=_can(request, Capability.EDIT_PROJECT), can_run=_can(request, Capability.RUN_DEPLOYMENT),
            reauthenticate=lambda: deps.require_recent_reauth(request),
        )
    except ValueError as exc:
        error = str(exc)
    if error:
        return _order_page(request, scope, conn, project_id, order_id, user, error=error)
    return _order_redirect(request, project_id, order_id)


def _order_execute_redirect(request, project_id, run_id):
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/deploy/runs/{run_id}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/deploy/orders/{order_id}/execute", dependencies=_REQUIRE_RUN)
def order_execute(
    request: Request, project_id: str, order_id: str, csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    try:
        run_id = deploy_executor.start_deploy(
            scope, conn, project_id, order_id, user_id=user.id, ip=deps.client_ip(request),
            reauthenticate=lambda: deps.require_recent_reauth(request),
        )
    except ValueError as error:
        return _order_page(request, scope, conn, project_id, order_id, user, error=str(error))
    return _order_execute_redirect(request, project_id, run_id)


@router.get("/projects/{project_id}/deploy/runs", dependencies=_REQUIRE_VIEW)
def runs_page(
    request: Request, project_id: str,
    status: str = Query(""), app_id: str = Query(""), environment_id: str = Query(""),
    date_from: str = Query(""), date_to: str = Query(""), query: str = Query(""),
    page: int = Query(1, ge=1, le=1_000_000),
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    project = _project(scope, conn, project_id)
    statuses = deploy_workflow.RUN_STATUS_LABELS
    status = status if status in statuses else ""
    apps = deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["apps"])
    environments = deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["environments"])
    app_ids = {row["id"] for row in apps}
    environment_ids = {row["id"] for row in environments}
    app_id = app_id if app_id in app_ids else ""
    environment_id = environment_id if environment_id in environment_ids else ""
    date_from = date_from.strip()[:10]
    date_to = date_to.strip()[:10]
    query = query.strip()[:200]
    rows = deploy_runs.list_runs(
        scope, conn, project_id, status=status, app_id=app_id, environment_id=environment_id,
        date_from=date_from, date_to=date_to, query=query,
        limit=_PAGE_SIZE + 1, offset=(page - 1) * _PAGE_SIZE,
    )
    runs = []
    for row in rows[:_PAGE_SIZE]:
        try:
            summary = _order_summary({"spec_json": row.get("order_spec_json") or ""})
        except Exception:
            summary = {}
        runs.append({**row, "summary": summary})
    return render(
        request, "deploy_runs.html", project=project, runs=runs, statuses=statuses,
        status=status, apps=apps, environments=environments, app_id=app_id,
        environment_id=environment_id, date_from=date_from, date_to=date_to, query=query,
        page=page, next_page=len(rows) > _PAGE_SIZE,
        user_names=_user_names(conn, [row["requested_by"] for row in runs]),
        run_status_labels=statuses,
        order_status_labels=deploy_workflow.ORDER_LABELS,
    )


def _rollback_summary(raw: str) -> dict | None:
    try:
        payload = read_deploy_json(raw, "回滚快照")
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    spec = payload.get("spec")
    if not isinstance(spec, dict):
        return None
    summary = {}
    for field, section, key in (
        ("app_name", "app", "name"), ("environment_name", "environment", "name"),
        ("executor_kind", "template", "executor_kind"), ("artifact_version", "artifact", "version"),
    ):
        item = spec.get(section)
        summary[field] = item.get(key, "") if isinstance(item, dict) else ""
    targets = payload.get("targets")
    summary["target_count"] = len(targets) if isinstance(targets, list) else 0
    return summary


def _run_page(request, scope, conn, project_id, run_id, *, error=""):
    project = _project(scope, conn, project_id)
    run = deploy_runs.get_run(scope, conn, project_id, run_id)
    if run is None:
        raise PermissionError
    order_like = {
        "id": run["order_id"],
        "spec_json": run["order_spec_json"],
        "spec_hash": run["order_spec_hash"],
    }
    try:
        spec, targets = deploy_workflow.frozen_snapshot(scope, conn, project_id, order_like)
    except ValueError:
        spec, targets = None, []
    logs = deploy_runs.list_logs(scope, conn, project_id, run_id, after_seq=0, limit=2100)
    last_seq = logs[-1]["seq"] if logs else int(run["log_line_count"] or 0)
    # 详情装配时惰性同步健康结论（读既有巡检结果写回，幂等；失败不影响页面）。
    try:
        deploy_health.sync_for_deploy_run(scope, run_id, conn)
    except Exception:
        _logger.exception("健康结论惰性同步失败 run_id=%s project=%s", run_id, project_id)
    health = deploy_runs.list_health(scope, conn, project_id, run_id)
    rollback_spec_json = run.get("rollback_spec_json") or ""
    rollback_available = bool(rollback_spec_json)
    rollback_summary = _rollback_summary(rollback_spec_json) if rollback_available else None
    terminal = run["status"] in _TERMINAL_RUN_STATES
    can_run = _can(request, Capability.RUN_DEPLOYMENT)
    pending_check = run["status"] in ("queued", "running") and not deploy_executor.DEPLOY_LOCK.locked()
    health_all_resolved = bool(health) and all(
        row["status"] in ("ok", "fail") for row in health
    )
    health_empty_targets = terminal and bool(run["order_health_check"]) and not health
    return render(
        request, "deploy_run_detail.html", project=project, run=run, spec=spec, targets=targets,
        logs=logs, last_seq=last_seq, health=health, health_labels=_HEALTH_STATUS_LABELS,
        error=error, terminal=terminal, can_run=can_run,
        rollback_source_run_id=run.get("rollback_source_run_id"),
        rollback_available=rollback_available, rollback_summary=rollback_summary,
        pending_check=pending_check, asset_types=cmdb_ledger.TYPE_LABELS,
        health_all_resolved=health_all_resolved, health_empty_targets=health_empty_targets,
        user_names=_user_names(conn, [run["requested_by"]]),
        run_status_labels=deploy_workflow.RUN_STATUS_LABELS,
    )


@router.get("/projects/{project_id}/deploy/runs/{run_id}", dependencies=_REQUIRE_VIEW)
def run_page(
    request: Request, project_id: str, run_id: int,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _run_page(request, scope, conn, project_id, run_id)


@router.get("/projects/{project_id}/deploy/runs/{run_id}/status.json", dependencies=_REQUIRE_VIEW)
def run_status_json(
    project_id: str, run_id: int, after_seq: int = Query(0, ge=0),
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    _project(scope, conn, project_id)
    run = deploy_runs.get_run(scope, conn, project_id, run_id)
    if run is None:
        raise PermissionError
    logs = deploy_runs.list_logs_after(
        scope, conn, project_id, run_id, after_seq=after_seq, limit=2100,
    )
    payload = {
        "run_id": run["id"],
        "status": run["status"],
        "status_label": deploy_workflow.RUN_STATUS_LABELS.get(run["status"], run["status"]),
        "exit_code": run["exit_code"],
        "note": run["note"] or "",
        "queued_at": run["queued_at"],
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "log_truncated": bool(run["log_truncated"]),
        "log_line_count": int(run["log_line_count"] or 0),
        "after_seq": after_seq,
        "logs": [
            {
                "seq": row["seq"], "stream": row["stream"], "line": row["line"],
                "created_at": row["created_at"],
            }
            for row in logs
        ],
    }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


@router.post("/projects/{project_id}/deploy/runs/{run_id}/rollback", dependencies=_REQUIRE_RUN)
def run_rollback(
    request: Request, project_id: str, run_id: int, csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    try:
        new_order_id = deploy_workflow.create_rollback_order(
            scope, conn, project_id, run_id, user_id=user.id, ip=deps.client_ip(request),
        )
    except ValueError as error:
        return _run_page(request, scope, conn, project_id, run_id, error=str(error))
    return _order_redirect(request, project_id, new_order_id)


@router.post("/projects/{project_id}/deploy/runs/{run_id}/health-check", dependencies=_REQUIRE_RUN)
def run_health_check(
    request: Request, project_id: str, run_id: int, csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user), scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """「健康检查 / 请求巡检」：触发既有巡检一轮（RUN_DEPLOYMENT + CSRF）。

    拒绝（未开启登记 / 无目标 / 已全部解析 / 巡检忙 / 发起人不可用）重渲染运行
    详情并显示中文提示；真启动 303 回详情页（健康行已关联新轮次，页面读取时同步）。
    """
    deps.check_csrf(request, csrf_token)
    try:
        triggered, message = deploy_health.trigger_inspection(
            scope, run_id, conn, user=user, ip=deps.client_ip(request),
        )
    except ValueError as error:
        return _run_page(request, scope, conn, project_id, run_id, error=str(error))
    if triggered:
        return RedirectResponse(
            deps.context_url(request, f"/projects/{project_id}/deploy/runs/{run_id}"),
            status_code=303,
        )
    return _run_page(request, scope, conn, project_id, run_id, error=message)
