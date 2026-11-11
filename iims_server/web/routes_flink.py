# iims_server/web/routes_flink.py
"""Flink CDC 链路管理：`/projects/{project_id}/flink`（列表 + 详情 + 增删改 + 凭据 + JSON API）。

**三段路由**（遵守 `docs/dev/split-routes-monitoring.md` 的职责分层，但规模较小，
合在一个文件里用注释分节）：

1. **页面**（GET + POST→303）：列表页、**单链路详情页**、新建/编辑表单
2. **写操作**（POST）：创建、更新、删除、启停、保存凭据——全部 `check_csrf`
3. **JSON API**（GET）：列表 / 单条查询——供趋势页与未来前端消费

单链路详情页把两条车道**分开读**：`flink_check` = 巡检轮次结论（带判级、告警、
处置建议），`flink_metrics` = 定时车道裸指标（不带任何结论）。历史趋势不在这里
另起一套，走 `/projects/{project_id}/trend?scope=flink_link`（数据同源
`metric_timeseries`）。

**权限**：

| 动作 | 能力 |
| --- | --- |
| 看列表 / API 读 | ``VIEW_REPORTS`` |
| 增 / 改 / 删 / 启停 / 凭据 | ``EDIT_PROJECT`` |

**安全边界**：

- 凭据（`auth_password_enc`）**绝不回显**：列表页只显示「已设置 / 未设置」二态，
  编辑表单的密码框 ``value=""``，与 `routes_instances` 同款。
- 跨项目 404：``link_id`` 不属于当前 ``project_id`` 时抛 ``PermissionError``，
  由 `app.py` 的异常处理器统一 404（不告诉调用方"这东西存在但你没权限"）。
- 所有写路由全部 `check_csrf`。
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from .. import rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import flink_links as flink_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from ..timeseries import FLINK_METRIC_LABELS
from . import deps
from .rendering import render

__all__ = ["router"]

_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

#: 详情页最多展示的历史轮次数（按时间倒序）。
_HISTORY_LIMIT = 20

router = APIRouter()


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _not_found(request: Request):
    """项目不存在或越权：统一 404（不泄露存在性）。"""
    from .rendering import render as _render
    response = _render(request, "404.html")
    response.status_code = 404
    return response


def _can_edit(request: Request) -> bool:
    """当前用户是否有该项目编辑权限（模板里用来隐藏/显示按钮）。"""
    caps = getattr(request.state, "capabilities", None) or set()
    return rbac.Capability.EDIT_PROJECT.value in caps


def _credential_label(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str,
) -> str:
    """凭据三态文案（已设置 / 未设置）——绝不回显密文或明文。"""
    cred = flink_dao.get_credential(scope, conn, project_id, link_id)
    if cred is None or not cred.auth_password_enc:
        return "未设置"
    return "已设置"


def _conclusion(verdict: str, severity: str) -> tuple[str, str]:
    """(中文结论, tag class)——三色口径与日报 `_flink_card` 一致。

    ``critical`` 且 ``verdict='ok'`` 是「需关注」不是「异常」：可用但在恶化，
    必须与真正判 fail 的红灯可区分（设计 §6.1）。
    """
    if verdict == "fail":
        return "异常", "tag-fail"
    if severity in ("critical", "warning"):
        return "需关注" if severity == "critical" else "预警", "tag-warn"
    return "正常", "tag-ok"


def _link_form_values(link) -> dict:
    """链路行 → 表单回显 dict（编辑页与凭据保存失败的原地重渲染共用同一份）。"""
    return {
        "name": link.name,
        "rest_urls": link.rest_urls,
        "cluster": link.cluster,
        "job_name": link.job_name,
        "zk_endpoints": link.zk_endpoints,
        "source_kind": link.source_kind,
        "target_kind": link.target_kind,
        "db_instance_id": link.db_instance_id,
        "schema_change_behavior": link.schema_change_behavior,
        "shared_storage": link.shared_storage,
        "enabled": link.enabled,
    }


def _format_error(form_values: dict) -> str:
    """REST 地址 / ZK 端点的**格式**校验，返回中文错误文案或空串（沿袭
    `routes_rocketmq._format_error` 的口径——DAO 只拆分不校验，那是路由层的责任）。

    填错的地址要到巡检轮次才暴露成"链路不可达"假红灯，在这里拦下并走既有表单
    回显通道；拆分直接复用 `flink_links.parse_endpoints`，校验与解析不吃两套分隔符。
    """
    for url in flink_dao.parse_endpoints(form_values.get("rest_urls") or ""):
        if not url.lower().startswith(("http://", "https://")):
            return f"REST 地址必须以 http:// 或 https:// 开头，当前为：{url}（多项用逗号/分号分隔）"
    for endpoint in flink_dao.parse_endpoints(form_values.get("zk_endpoints") or ""):
        host, _, port = endpoint.rpartition(":")
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            return (
                "ZK 端点必须是 host:port（端口 1-65535），当前为："
                f"{endpoint}（多项用逗号/分号分隔）"
            )
    return ""


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET + POST→303）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/flink", dependencies=_REQUIRE_VIEW)
def flink_list_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """链路列表页（``VIEW_REPORTS``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    links = flink_dao.list_links(scope, conn, project_id)
    rows = []
    for link in links:
        rows.append({
            "id": link.id,
            "name": link.name,
            "rest_urls": link.rest_urls,
            "cluster": link.cluster,
            "job_name": link.job_name,
            "source_kind": link.source_kind,
            "target_kind": link.target_kind,
            "enabled": link.enabled,
            "credential_label": _credential_label(scope, conn, project_id, link.id),
            "updated_at": link.updated_at,
        })
    return render(
        request, "project_flink.html",
        project=project,
        links=rows,
        total=len(rows),
        can_edit=_can_edit(request),
        error="",
        message="",
    )


@router.get("/projects/{project_id}/flink/new", dependencies=_REQUIRE_EDIT)
def flink_new_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建链路表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return render(
        request, "project_flink_form.html",
        project=project,
        link=None,
        form_values={},
        can_edit=True,
        error="",
    )


@router.get("/projects/{project_id}/flink/{link_id}", dependencies=_REQUIRE_VIEW)
def flink_detail_page(
    request: Request,
    project_id: str,
    link_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """单链路详情页（``VIEW_REPORTS``）：配置 + 轮次结论 + 定时裸指标 + 历史轮次。

    **注册顺序**：必须排在静态段 ``/flink/new`` 之后（Starlette 线性首命中），
    否则 ``new`` 会被当成 ``link_id``。两段路径的 ``/flink/api/links`` 不冲突。

    两条车道分开读：``flink_check`` 有判级/告警/处置，``flink_metrics`` 只有裸数值；
    页面绝不把裸值自己判级（阈值口径唯一在 `flink_verdict`）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    link = flink_dao.get_link(scope, conn, project_id, link_id)
    if link is None:
        return _not_found(request)

    records = flink_dao.list_check_records(
        scope, conn, project_id, link_id, limit=_HISTORY_LIMIT
    )
    latest = records[0] if records else None
    conclusion, tag_class = (
        _conclusion(latest.verdict, latest.severity)
        if latest else ("尚未巡检", "tag-muted")
    )
    history_rows = []
    for rec in records:
        text, cls = _conclusion(rec.verdict, rec.severity)
        history_rows.append({
            "run_id": rec.run_id,
            "collected_at": rec.collected_at,
            "conclusion": text,
            "tag_class": cls,
            "fail_count": len(rec.check.fail_reasons),
        })

    snapshot = flink_dao.latest_metric_snapshot(scope, conn, project_id, link_id)
    # 裸指标清单是动态的：白名单内有中文名，白名单外显示原 key——新增采集项
    # 不会在页面上静默消失（与日报卡片的动态指标网格同一条原则）。
    snapshot_rows = [
        {"label": FLINK_METRIC_LABELS.get(key, key), "value": f"{value:g}"}
        for key, value in sorted((snapshot.metrics if snapshot else {}).items())
    ]

    return render(
        request, "project_flink_detail.html",
        project=project,
        link=link,
        latest=latest,
        conclusion=conclusion,
        tag_class=tag_class,
        history=history_rows,
        snapshot_rows=snapshot_rows,
        snapshot_at=snapshot.collected_at if snapshot else "",
        can_edit=_can_edit(request),
    )


@router.get("/projects/{project_id}/flink/{link_id}/edit", dependencies=_REQUIRE_EDIT)
def flink_edit_page(
    request: Request,
    project_id: str,
    link_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑链路表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    link = flink_dao.get_link(scope, conn, project_id, link_id)
    if link is None:
        return _not_found(request)
    return render(
        request, "project_flink_form.html",
        project=project,
        link=link,
        form_values=_link_form_values(link),
        credential_label=_credential_label(scope, conn, project_id, link_id),
        can_edit=True,
        error="",
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——全部 check_csrf
# ---------------------------------------------------------------------------

def _validated_form_fields(form) -> dict:
    """从表单提取并清洗链路配置字段（口令/密文不在此处）。"""
    return {
        "name": (form.get("name") or "").strip(),
        "rest_urls": (form.get("rest_urls") or "").strip(),
        "cluster": (form.get("cluster") or "").strip(),
        "job_name": (form.get("job_name") or "").strip(),
        "zk_endpoints": (form.get("zk_endpoints") or "").strip(),
        "source_kind": (form.get("source_kind") or "mysql").strip(),
        "target_kind": (form.get("target_kind") or "doris").strip(),
        "db_instance_id": (form.get("db_instance_id") or "").strip(),
        "schema_change_behavior": (form.get("schema_change_behavior") or "").strip(),
        "shared_storage": (form.get("shared_storage") or "").strip(),
        "enabled": form.get("enabled") == "on",
    }


@router.post("/projects/{project_id}/flink/links/new", dependencies=_REQUIRE_EDIT)
def flink_create_link(
    request: Request,
    project_id: str,
    name: str = Form(""),
    rest_urls: str = Form(""),
    cluster: str = Form(""),
    job_name: str = Form(""),
    zk_endpoints: str = Form(""),
    source_kind: str = Form("mysql"),
    target_kind: str = Form("doris"),
    db_instance_id: str = Form(""),
    schema_change_behavior: str = Form(""),
    shared_storage: str = Form(""),
    enabled: str = Form("on"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建链路。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    form_values = {
        "name": name.strip(), "rest_urls": rest_urls.strip(),
        "cluster": cluster.strip(), "job_name": job_name.strip(),
        "zk_endpoints": zk_endpoints.strip(),
        "source_kind": source_kind.strip(), "target_kind": target_kind.strip(),
        "db_instance_id": db_instance_id.strip(),
        "schema_change_behavior": schema_change_behavior.strip(),
        "shared_storage": shared_storage.strip(),
        "enabled": enabled == "on",
    }
    if not form_values["name"]:
        return render(
            request, "project_flink_form.html",
            project=project, link=None, form_values=form_values,
            can_edit=True, error="链路名称不能为空",
        )
    if not form_values["rest_urls"]:
        return render(
            request, "project_flink_form.html",
            project=project, link=None, form_values=form_values,
            can_edit=True, error="REST 地址不能为空",
        )
    format_error = _format_error(form_values)
    if format_error:
        return render(
            request, "project_flink_form.html",
            project=project, link=None, form_values=form_values,
            can_edit=True, error=format_error,
        )
    try:
        link = flink_dao.create_link(
            scope, conn, project_id,
            name=form_values["name"],
            rest_urls=form_values["rest_urls"],
            cluster=form_values["cluster"],
            job_name=form_values["job_name"],
            zk_endpoints=form_values["zk_endpoints"],
            source_kind=form_values["source_kind"],
            target_kind=form_values["target_kind"],
            db_instance_id=form_values["db_instance_id"],
            schema_change_behavior=form_values["schema_change_behavior"],
            shared_storage=form_values["shared_storage"],
            enabled=form_values["enabled"],
        )
    except ValueError as exc:
        return render(
            request, "project_flink_form.html",
            project=project, link=None, form_values=form_values,
            can_edit=True, error=str(exc),
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="create_flink_link", project_id=project_id,
        object_type="flink_link", object_id=link.id,
        detail={"name": link.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/flink"),
        status_code=303,
    )


@router.post("/projects/{project_id}/flink/links/{link_id}/update", dependencies=_REQUIRE_EDIT)
def flink_update_link(
    request: Request,
    project_id: str,
    link_id: str,
    name: str = Form(""),
    rest_urls: str = Form(""),
    cluster: str = Form(""),
    job_name: str = Form(""),
    zk_endpoints: str = Form(""),
    source_kind: str = Form("mysql"),
    target_kind: str = Form("doris"),
    db_instance_id: str = Form(""),
    schema_change_behavior: str = Form(""),
    shared_storage: str = Form(""),
    enabled: str = Form("on"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新链路配置。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = flink_dao.get_link(scope, conn, project_id, link_id)
    if existing is None:
        return _not_found(request)

    form_values = {
        "name": name.strip(), "rest_urls": rest_urls.strip(),
        "cluster": cluster.strip(), "job_name": job_name.strip(),
        "zk_endpoints": zk_endpoints.strip(),
        "source_kind": source_kind.strip(), "target_kind": target_kind.strip(),
        "db_instance_id": db_instance_id.strip(),
        "schema_change_behavior": schema_change_behavior.strip(),
        "shared_storage": shared_storage.strip(),
        "enabled": enabled == "on",
    }
    if not form_values["name"]:
        return render(
            request, "project_flink_form.html",
            project=project, link=existing, form_values=form_values,
            can_edit=True, error="链路名称不能为空",
        )
    if not form_values["rest_urls"]:
        return render(
            request, "project_flink_form.html",
            project=project, link=existing, form_values=form_values,
            can_edit=True, error="REST 地址不能为空",
        )
    format_error = _format_error(form_values)
    if format_error:
        return render(
            request, "project_flink_form.html",
            project=project, link=existing, form_values=form_values,
            can_edit=True, error=format_error,
        )
    try:
        flink_dao.update_link(
            scope, conn, project_id, link_id,
            name=form_values["name"],
            rest_urls=form_values["rest_urls"],
            cluster=form_values["cluster"],
            job_name=form_values["job_name"],
            zk_endpoints=form_values["zk_endpoints"],
            source_kind=form_values["source_kind"],
            target_kind=form_values["target_kind"],
            db_instance_id=form_values["db_instance_id"],
            schema_change_behavior=form_values["schema_change_behavior"],
            consistency_tables="[]",
            shared_storage=form_values["shared_storage"],
            enabled=form_values["enabled"],
        )
    except ValueError as exc:
        return render(
            request, "project_flink_form.html",
            project=project, link=existing, form_values=form_values,
            can_edit=True, error=str(exc),
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="update_flink_link", project_id=project_id,
        object_type="flink_link", object_id=link_id,
        detail={"name": form_values["name"]},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/flink"),
        status_code=303,
    )


@router.post("/projects/{project_id}/flink/links/{link_id}/delete", dependencies=_REQUIRE_EDIT)
def flink_delete_link(
    request: Request,
    project_id: str,
    link_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除链路（历史 `flink_check` / `flink_metrics` 保留）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = flink_dao.get_link(scope, conn, project_id, link_id)
    if existing is None:
        return _not_found(request)
    flink_dao.delete_link(scope, conn, project_id, link_id)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="delete_flink_link", project_id=project_id,
        object_type="flink_link", object_id=link_id,
        detail={"name": existing.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/flink"),
        status_code=303,
    )


@router.post("/projects/{project_id}/flink/links/{link_id}/toggle", dependencies=_REQUIRE_EDIT)
def flink_toggle_link(
    request: Request,
    project_id: str,
    link_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启用/停用链路。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = flink_dao.get_link(scope, conn, project_id, link_id)
    if existing is None:
        return _not_found(request)
    new_enabled = not existing.enabled
    flink_dao.set_enabled(scope, conn, project_id, link_id, enabled=new_enabled)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="toggle_flink_link", project_id=project_id,
        object_type="flink_link", object_id=link_id,
        detail={"enabled": new_enabled},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/flink"),
        status_code=303,
    )


@router.post("/projects/{project_id}/flink/links/{link_id}/credential", dependencies=_REQUIRE_EDIT)
def flink_save_credential(
    request: Request,
    project_id: str,
    link_id: str,
    auth_user: str = Form(""),
    auth_password: str = Form(""),
    clear_password: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """保存反向代理 Basic Auth 凭据。

    口令三态（与 `routes_instances` 同款）：
    - 勾「清空密码」→ 显式清空
    - 未勾且输入为空 → 不修改（保留现有密文）
    - 否则加密落库
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = flink_dao.get_link(scope, conn, project_id, link_id)
    if existing is None:
        return _not_found(request)

    if clear_password == "on":
        password: str | None = ""
    elif auth_password == "":
        password = None  # 不修改
    else:
        password = auth_password

    try:
        flink_dao.upsert_credential(
            scope, conn, project_id, link_id,
            auth_user=auth_user.strip(),
            password=password,
            master_key=master_key,
        )
    except Exception as exc:  # noqa: BLE001
        _logger.warning("保存链路凭据失败（%s）：%s", link_id, exc)
        # 失败原地重渲染（与上方 create/update 失败同款），错误带 DAO 的可操作原因
        # （如密钥不可读的处置指引）——不能重定向 ?error=：编辑页从不读它，参数是死的
        return render(
            request, "project_flink_form.html",
            project=project,
            link=existing,
            form_values=_link_form_values(existing),
            credential_label=_credential_label(scope, conn, project_id, link_id),
            can_edit=True,
            error=str(exc) or "凭据保存失败",
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="save_flink_credential", project_id=project_id,
        object_type="flink_link", object_id=link_id,
        detail={"password_changed": password is not None},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/flink"),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 第三节：JSON API（GET）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/flink/api/links", dependencies=_REQUIRE_VIEW)
def flink_list_api(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """链路列表 JSON API（供趋势页与未来前端消费）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    links = flink_dao.list_links(scope, conn, project_id)
    return {
        "links": [
            {
                "id": link.id,
                "name": link.name,
                "rest_urls": link.rest_urls,
                "cluster": link.cluster,
                "source_kind": link.source_kind,
                "target_kind": link.target_kind,
                "enabled": link.enabled,
                "updated_at": link.updated_at,
            }
            for link in links
        ],
    }
