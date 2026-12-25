"""项目 CMDB 的四类部署台账与派生拓扑。"""

from __future__ import annotations

import json
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from starlette.datastructures import FormData

from .. import cmdb_ledger
from ..dao import cmdb as cmdb_dao
from ..dao import deploy_assets as assets
from ..dao import projects
from ..dao.scope import Scope
from ..deploy_ledger import (
    APP_KINDS, ARTIFACT_KINDS, BUILTIN_MODELS, ENVIRONMENT_KINDS,
    RESOURCE_CLASSES, RESOURCE_KINDS, validate_deploy_text,
)
from ..models import User
from ..rbac import Capability
from . import deps
from .rendering import render

router = APIRouter()
_VIEW = [Depends(deps.require_project(Capability.VIEW_REPORTS))]
_EDIT = [Depends(deps.require_project(Capability.EDIT_PROJECT))]


def _model(request: Request):
    route = request.scope["route"]
    return BUILTIN_MODELS[route.path.rsplit("/cmdb/", 1)[1].split("/", 1)[0]]


def _project(scope: Scope, conn: sqlite3.Connection, project_id: str):
    project = projects.get(scope, conn, project_id)
    if project is None:
        raise PermissionError
    return project


def _can_edit(request: Request) -> bool:
    return Capability.EDIT_PROJECT.value in (getattr(request.state, "capabilities", None) or ())


def _asset_label(row: dict) -> str:
    state = "" if row["enabled"] else " · 已停用" if row["source_exists"] else " · 来源已删除"
    return f"{row['name']} · {row['type_label']}{state}"


def _options(scope, conn, project_id, model):
    fields = {field.name for field in model.fields}
    options = {}
    if "kind" in fields:
        options["kind"] = {
            "apps": APP_KINDS, "environments": ENVIRONMENT_KINDS, "artifacts": ARTIFACT_KINDS,
            "resources": RESOURCE_KINDS,
        }[model.path]
    if "class" in fields:
        options["class"] = RESOURCE_CLASSES
    if fields & {"app_id", "parent_id"}:
        apps = assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["apps"])
        if "app_id" in fields:
            options["app_id"] = {row["id"]: row["name"] for row in apps}
        if "parent_id" in fields:
            options["parent_id"] = {
                row["id"]: row["name"] for row in apps if row["kind"] == "application"
            }
    if "environment_id" in fields:
        environments = assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["environments"])
        options["environment_id"] = {row["id"]: row["name"] for row in environments}
    if "asset_id" in fields:
        ledger = cmdb_ledger.build_ledger_view(scope, conn, project_id)
        options["asset_id"] = {row["id"]: _asset_label(row) for row in ledger["rows"]}
    return options


def _page(request, scope, conn, project_id, *, entry_id=None, values=None, error=""):
    model = _model(request)
    project = _project(scope, conn, project_id)
    existing = None
    if entry_id is not None:
        existing = assets.get_entry(scope, conn, project_id, model, entry_id)
        if existing is None:
            raise PermissionError
    rows = assets.list_entries(scope, conn, project_id, model) if entry_id is None else []
    default_values = {"kind": "other"} if model.path == "environments" else {}
    if values is None:
        values = default_values if existing is None else existing
    return render(
        request, "cmdb_deploy_ledger.html", project=project, model=model, entry_id=entry_id,
        rows=rows, values=values, error=error, can_edit=_can_edit(request),
        options=_options(scope, conn, project_id, model),
    )


@router.get("/projects/{project_id}/cmdb/apps", dependencies=_VIEW)
@router.get("/projects/{project_id}/cmdb/environments", dependencies=_VIEW)
@router.get("/projects/{project_id}/cmdb/artifacts", dependencies=_VIEW)
@router.get("/projects/{project_id}/cmdb/targets", dependencies=_VIEW)
@router.get("/projects/{project_id}/cmdb/resources", dependencies=_VIEW)
def ledger_list(
    request: Request, project_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _page(request, scope, conn, project_id)


@router.get("/projects/{project_id}/cmdb/apps/{app_id}/edit", dependencies=_EDIT)
@router.get("/projects/{project_id}/cmdb/environments/{env_id}/edit", dependencies=_EDIT)
@router.get("/projects/{project_id}/cmdb/artifacts/{artifact_id}/edit", dependencies=_EDIT)
@router.get("/projects/{project_id}/cmdb/targets/{target_id}/edit", dependencies=_EDIT)
@router.get("/projects/{project_id}/cmdb/resources/{resource_id}/edit", dependencies=_EDIT)
def ledger_edit(
    request: Request, project_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    return _page(request, scope, conn, project_id, entry_id=request.path_params[_model(request).id_param])


async def _read_form(request: Request) -> FormData:
    return await request.form()


def _safe_form_values(model, form: FormData) -> dict:
    result = {}
    for field in model.fields:
        if field.name in {"reference", "digest"}:
            continue
        try:
            value = validate_deploy_text(form.get(field.name, ""), field.label)
        except ValueError:
            continue
        if len(value) <= field.limit:
            result[field.name] = value
    return result


@router.post("/projects/{project_id}/cmdb/apps", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/environments", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/artifacts", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/targets", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/resources", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/apps/{app_id}/update", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/environments/{env_id}/update", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/artifacts/{artifact_id}/update", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/targets/{target_id}/update", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/resources/{resource_id}/update", dependencies=_EDIT)
def ledger_save(
    request: Request, project_id: str, csrf_token: str = Form(""),
    form: FormData = Depends(_read_form), user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    model = _model(request)
    entry_id = request.path_params.get(model.id_param)
    try:
        if any(len(form.getlist(field.name)) > 1 for field in model.fields):
            raise ValueError("同一台账字段不能重复提交")
        assets.save_entry(
            scope, conn, project_id, model, dict(form), entry_id=entry_id,
            user_id=user.id, ip=deps.client_ip(request),
        )
    except ValueError as error:
        return _page(request, scope, conn, project_id, entry_id=entry_id,
                     values=_safe_form_values(model, form), error=str(error))
    return RedirectResponse(deps.context_url(request, f"/projects/{project_id}/cmdb/{model.path}"), status_code=303)


@router.post("/projects/{project_id}/cmdb/apps/{app_id}/delete", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/environments/{env_id}/delete", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/artifacts/{artifact_id}/delete", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/targets/{target_id}/delete", dependencies=_EDIT)
@router.post("/projects/{project_id}/cmdb/resources/{resource_id}/delete", dependencies=_EDIT)
def ledger_delete(
    request: Request, project_id: str, csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    deps.check_csrf(request, csrf_token)
    model = _model(request)
    try:
        assets.delete_entry(
            scope, conn, project_id, model, request.path_params[model.id_param],
            user_id=user.id, ip=deps.client_ip(request),
        )
    except ValueError as error:
        return _page(request, scope, conn, project_id, error=str(error))
    return RedirectResponse(deps.context_url(request, f"/projects/{project_id}/cmdb/{model.path}"), status_code=303)


@router.get("/projects/{project_id}/cmdb/topology", dependencies=_VIEW)
def topology(
    request: Request, project_id: str,
    scope: Scope = Depends(deps.get_scope), conn: sqlite3.Connection = Depends(deps.get_conn),
):
    project = _project(scope, conn, project_id)
    catalog = {
        name: assets.list_entries(scope, conn, project_id, BUILTIN_MODELS[name])
        for name in ("apps", "environments", "targets", "artifacts", "templates")
    }
    success = {}
    for row in assets.latest_successes(scope, conn, project_id):
        try:
            version = json.loads(row["spec_json"])["artifact"]["version"]
        except (ValueError, KeyError, TypeError):
            version = "快照无法读取"
        success.setdefault(row["app_id"], []).append({**row, "version": version})
    ledger = cmdb_ledger.build_ledger_view(scope, conn, project_id)
    return render(
        request, "cmdb_topology.html", project=project, catalog=catalog, success=success,
        apps={row["id"]: row["name"] for row in catalog["apps"]},
        asset_labels={row["id"]: _asset_label(row) for row in ledger["rows"]},
        envs={row["id"]: row["name"] for row in catalog["environments"]},
        relations=cmdb_dao.list_relations(scope, conn, project_id),
        relation_label=cmdb_dao.rel_kind_label, app_kinds=APP_KINDS,
    )
