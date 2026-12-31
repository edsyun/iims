# iims_server/web/routes_cmdb.py
"""CMDB 资产台账：`/projects/{project_id}/cmdb`（列表 + 详情 + 编辑 + 同步 + 关系 + API）。

**三段路由**（与 `routes_k8s.py` 同构，合在一个文件里用注释分节）：

1. **页面**（GET + POST→303）：列表页、详情页、编辑表单
2. **写操作**（POST）：同步补缺、元数据修改、台账行删除、关系增删——全部 `check_csrf`
3. **JSON API**（GET）：装配后的台账列表——给后续拓扑 / 外部消费

**权限**：

| 动作 | 能力 |
| --- | --- |
| 看列表 / 详情 / API 读 | ``VIEW_REPORTS`` |
| 同步 / 改元数据 / 删行 / 关系增删 | ``EDIT_PROJECT`` |

**设计要点**（`docs/designs/2026-11-12-cmdb-asset-management-design.md`）：

- 台账对源资产是**弱引用**：名称 / 启停 / 悬空全部现算（`cmdb_ledger` 装配），
  本文件不做任何源表解析；写路由只碰台账两张表，六类巡检模块零改动；
- 同步**只补缺**（成功后 303 回 ``?created=N`` 带一句中文结果；``routes_projects`` 的
  导入结果同款通道）；悬空清理与元数据修改都是显式动作 + 审计；
- 表单校验失败**原地回显**（200 重渲染，已填内容原样带回）；只有 CSRF 不过才是 400
  （`deps.check_csrf` 口径）；
- 路由声明顺序：静态段（`/cmdb/sync`、`/cmdb/relations*`）先于动态段
  （`/cmdb/assets/{asset_id}*`）——`/alerts/rules` 先于 `/alerts/{alert_id}` 的既有教训；
  现有段数虽不碰撞，顺序仍写死，防将来加裸动态路由时踩坑。

**审计**（`dao/audit.py`：新增 object_type 必须同时定义 object_id 语义）：

- ``cmdb_asset`` → 台账行自己的 ``id``；``cmdb_relation`` → ``from_id``（to 在 detail）；
- ``cmdb``（同步）→ 多对象动作，``object_id`` 空串、明细在 ``detail``
  （与 ``import_bundle`` / ``batch_*`` 同款口径）。
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import cmdb_ledger
from .. import rbac
from ..dao import audit as audit_dao
from ..dao import cmdb as cmdb_dao
from ..dao import deploy_assets
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _not_found(request: Request):
    """项目不存在或越权：统一 404（不泄露存在性）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _can_edit(request: Request) -> bool:
    """当前用户是否有该项目编辑权限（模板里用来隐藏/显示按钮）。"""
    caps = getattr(request.state, "capabilities", None) or set()
    return rbac.Capability.EDIT_PROJECT.value in caps


# 审计统一走 ``audit_dao.record`` **直调 + 字面量 action**（五处，不包一层）：
# `tests/test_server_audit_labels.py` 用 AST 扫调用点、要求 action 是字面量字符串——
# 任何"把动作名装进变量再传给 record"的包装都会让守卫当场红（这不是风格，是守卫盲区）。


def _project_or_404(request: Request, scope: Scope, conn: sqlite3.Connection,
                    project_id: str):
    """项目行（不存在/越权 → 404 响应）；调用方按 ``is None`` 分支。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return None
    return project


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/cmdb", dependencies=_REQUIRE_VIEW)
def cmdb_list_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """台账列表页（``VIEW_REPORTS``）。筛选走查询串，结果消息走 ``?created=N``。"""
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    view = cmdb_ledger.build_ledger_view(scope, conn, project_id)
    filters = {
        "asset_type": request.query_params.get("type", "").strip(),
        "environment": request.query_params.get("environment", "").strip(),
        "criticality": request.query_params.get("criticality", "").strip(),
        "q": request.query_params.get("q", "").strip(),
    }
    rows = cmdb_ledger.filter_rows(view["rows"], **filters)

    created_text = request.query_params.get("created", "").strip()
    message = ""
    if created_text.isdigit():
        created = int(created_text)
        message = (
            f"同步完成：新增 {created} 项台账"
            if created
            else "同步完成：台账已与巡检配置一致（0 项新增）"
        )

    return render(
        request, "cmdb.html",
        project=project,
        rows=rows,
        total=view["total"],
        shown=len(rows),
        unmanaged=view["unmanaged"],
        unmanaged_count=len(view["unmanaged"]),
        type_options=[
            {"value": s.type_code, "label": s.label} for s in cmdb_ledger.ASSET_SOURCES
        ],
        criticality_options=[
            {"value": value, "label": label}
            for value, label in cmdb_ledger.CRITICALITY_LABELS.items()
        ],
        filters=filters,
        can_edit=_can_edit(request),
        error="",
        message=message,
    )


@router.get("/projects/{project_id}/cmdb/assets/{asset_id}", dependencies=_REQUIRE_VIEW)
def cmdb_detail_page(
    request: Request,
    project_id: str,
    asset_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """资产详情页（``VIEW_REPORTS``）：元数据 + 出入关系 + 关系维护。"""
    return _render_asset_detail(request, scope, conn, project_id, asset_id)


def _render_asset_detail(request, scope, conn, project_id, asset_id, *, error=""):
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    view = cmdb_ledger.build_asset_view(scope, conn, project_id, asset_id)
    if view is None:
        return _not_found(request)
    return render(
        request, "cmdb_detail.html",
        project=project,
        asset=view["asset"],
        out_relations=view["out_relations"],
        in_relations=view["in_relations"],
        rel_kind_options=view["rel_kind_options"],
        candidates=view["candidates"],
        can_edit=_can_edit(request),
        error=error,
        message="",
    )


@router.get("/projects/{project_id}/cmdb/assets/{asset_id}/edit", dependencies=_REQUIRE_EDIT)
def cmdb_edit_page(
    request: Request,
    project_id: str,
    asset_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑台账元数据表单（``EDIT_PROJECT``）。"""
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = cmdb_dao.get_asset(scope, conn, project_id, asset_id)
    if asset is None:
        return _not_found(request)
    return render(
        request, "cmdb_edit.html",
        project=project,
        asset=cmdb_ledger.build_asset_view(scope, conn, project_id, asset_id)["asset"],
        form_values={},
        criticality_options=[
            {"value": value, "label": label}
            for value, label in cmdb_ledger.CRITICALITY_LABELS.items()
        ],
        can_edit=True,
        error="",
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——全部 check_csrf
# ---------------------------------------------------------------------------

@router.post("/projects/{project_id}/cmdb/sync", dependencies=_REQUIRE_EDIT)
def cmdb_sync(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """从六类巡检配置一键同步补缺（``EDIT_PROJECT``）。**只新增，绝不覆盖/删除**。"""
    deps.check_csrf(request, csrf_token)
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    result = cmdb_ledger.sync_from_sources(scope, conn, project_id)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="sync_cmdb", project_id=project_id,
        object_type="cmdb", object_id="",
        detail={"created": result["created"], "by_type": result["by_type"]},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/cmdb?created={result['created']}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/cmdb/relations", dependencies=_REQUIRE_EDIT)
def cmdb_create_relation(
    request: Request,
    project_id: str,
    from_id: str = Form(""),
    to_id: str = Form(""),
    rel_kind: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增一条有向关系；非法组合原地回显详情页（200，``routes_admin`` 口径）。"""
    deps.check_csrf(request, csrf_token)
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    view = cmdb_ledger.build_asset_view(scope, conn, project_id, from_id)
    if view is None:
        return _not_found(request)
    try:
        relation = cmdb_dao.create_relation(
            scope, conn, project_id,
            from_id=from_id.strip(), to_id=to_id.strip(), rel_kind=rel_kind.strip(),
            note=note,
        )
    except ValueError as exc:
        return render(
            request, "cmdb_detail.html",
            project=project,
            asset=view["asset"],
            out_relations=view["out_relations"],
            in_relations=view["in_relations"],
            rel_kind_options=view["rel_kind_options"],
            candidates=view["candidates"],
            can_edit=_can_edit(request),
            error=str(exc),
            message="",
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="create_cmdb_relation", project_id=project_id,
        object_type="cmdb_relation", object_id=relation.from_id,
        detail={"from": relation.from_id, "to": relation.to_id, "kind": relation.rel_kind},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/cmdb/assets/{from_id}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/cmdb/relations/delete", dependencies=_REQUIRE_EDIT)
def cmdb_delete_relation(
    request: Request,
    project_id: str,
    from_id: str = Form(""),
    to_id: str = Form(""),
    rel_kind: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除一条关系（回跳方向按表单里带的 ``back`` 资产）。"""
    deps.check_csrf(request, csrf_token)
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    deleted = cmdb_dao.delete_relation(
        scope, conn, project_id, from_id, to_id, rel_kind
    )
    if not deleted:
        return _not_found(request)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="delete_cmdb_relation", project_id=project_id,
        object_type="cmdb_relation", object_id=from_id,
        detail={"from": from_id, "to": to_id, "kind": rel_kind},
    )
    back = request.query_params.get("back", "") or from_id
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/cmdb/assets/{back}"),
        status_code=303,
    )


@router.post("/projects/{project_id}/cmdb/assets/{asset_id}/update", dependencies=_REQUIRE_EDIT)
def cmdb_update_asset(
    request: Request,
    project_id: str,
    asset_id: str,
    environment: str = Form(""),
    owner: str = Form(""),
    department: str = Form(""),
    criticality: str = Form("normal"),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存台账元数据（五个字段全量写）；校验失败原地回显编辑表单。"""
    deps.check_csrf(request, csrf_token)
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = cmdb_dao.get_asset(scope, conn, project_id, asset_id)
    if existing is None:
        return _not_found(request)

    form_values = {
        "environment": environment.strip(),
        "owner": owner.strip(),
        "department": department.strip(),
        "criticality": criticality.strip(),
        "note": note.strip(),
    }
    try:
        cmdb_dao.update_asset(
            scope, conn, project_id, asset_id,
            environment=form_values["environment"],
            owner=form_values["owner"],
            department=form_values["department"],
            criticality=form_values["criticality"],
            note=form_values["note"],
        )
    except ValueError as exc:
        view = cmdb_ledger.build_asset_view(scope, conn, project_id, asset_id)
        return render(
            request, "cmdb_edit.html",
            project=project,
            asset=view["asset"] if view else _asset_fallback(existing),
            form_values=form_values,
            criticality_options=[
                {"value": value, "label": label}
                for value, label in cmdb_ledger.CRITICALITY_LABELS.items()
            ],
            can_edit=True,
            error=str(exc),
        )
    changed = [
        field
        for field in ("environment", "owner", "department", "criticality", "note")
        if getattr(existing, field) != form_values[field]
    ]
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="update_cmdb_asset", project_id=project_id,
        object_type="cmdb_asset", object_id=asset_id,
        detail={"changed": changed},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/cmdb/assets/{asset_id}"),
        status_code=303,
    )


def _asset_fallback(asset: cmdb_dao.CmdbAsset) -> dict:
    """极端兜底（装配失败也要能把表单画出来）：台账行直接转展示 dict。"""
    return {
        "id": asset.id,
        "asset_type": asset.asset_type,
        "type_label": cmdb_ledger.TYPE_LABELS.get(asset.asset_type, asset.asset_type),
        "type_order": 99,
        "asset_key": asset.asset_key,
        "name": asset.asset_key,
        "enabled": None,
        "source_exists": False,
        "source_href": "",
        "environment": asset.environment,
        "owner": asset.owner,
        "department": asset.department,
        "criticality": asset.criticality,
        "criticality_label": cmdb_ledger.CRITICALITY_LABELS.get(
            asset.criticality, asset.criticality
        ),
        "note": asset.note,
        "out_relations": 0,
        "in_relations": 0,
        "updated_at": asset.updated_at,
        "created_at": asset.created_at,
    }


@router.post("/projects/{project_id}/cmdb/assets/{asset_id}/delete", dependencies=_REQUIRE_EDIT)
def cmdb_delete_asset(
    request: Request,
    project_id: str,
    asset_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除台账行（悬空清理 / 取消纳管）；关系随复合外键级联清。源资产不受任何影响。"""
    deps.check_csrf(request, csrf_token)
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    error = ""
    if deploy_assets.asset_is_bound(scope, conn, project_id, asset_id):
        error = deploy_assets.ASSET_REFERENCED
    else:
        try:
            existing = cmdb_dao.delete_asset(scope, conn, project_id, asset_id)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                raise
            error = deploy_assets.ASSET_REFERENCED
    if error:
        return _render_asset_detail(request, scope, conn, project_id, asset_id, error=error)
    if existing is None:
        return _not_found(request)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="delete_cmdb_asset", project_id=project_id,
        object_type="cmdb_asset", object_id=asset_id,
        detail={"asset_type": existing.asset_type, "asset_key": existing.asset_key},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/cmdb"),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 第三节：JSON API（GET）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/cmdb/api/assets", dependencies=_REQUIRE_VIEW)
def cmdb_list_api(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """装配后的台账列表 JSON（含现算名称 / 悬空标记；筛选与列表页同一套查询串）。"""
    project = _project_or_404(request, scope, conn, project_id)
    if project is None:
        return _not_found(request)
    view = cmdb_ledger.build_ledger_view(scope, conn, project_id)
    rows = cmdb_ledger.filter_rows(
        view["rows"],
        asset_type=request.query_params.get("type", "").strip(),
        environment=request.query_params.get("environment", "").strip(),
        criticality=request.query_params.get("criticality", "").strip(),
        q=request.query_params.get("q", "").strip(),
    )
    return {"assets": rows, "total": view["total"], "shown": len(rows)}
