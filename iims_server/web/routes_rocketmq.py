# iims_server/web/routes_rocketmq.py
"""RocketMQ 集群管理：`/projects/{project_id}/rocketmq`（列表 + 增删改 + 凭据 + JSON API）。

**三段路由**（与 `routes_flink.py` 同构，规模较小，合在一个文件里用注释分节）：

1. **页面**（GET + POST→303）：列表页、新建/编辑表单
2. **写操作**（POST）：创建、更新、删除、启停、保存凭据——全部 `check_csrf`
3. **JSON API**（GET）：列表查询——供前端消费

**权限**：

| 动作 | 能力 |
| --- | --- |
| 看列表 / API 读 | ``VIEW_REPORTS`` |
| 增 / 改 / 删 / 启停 / 凭据 | ``EDIT_PROJECT`` |

**安全边界**：

- 凭据（`ks_token_enc` / `dashboard_password_enc`）**绝不回显**：列表页只显示
  「已设置 / 未设置」二态，编辑表单的密码框 ``value=""``，与 `routes_flink` 同款。
- 跨项目 404：``cluster_id`` 不属于当前 ``project_id`` 时抛 ``PermissionError``，
  由 `app.py` 的异常处理器统一 404（不告诉调用方"这东西存在但你没权限"）。
- 所有写路由全部 `check_csrf`。
"""

from __future__ import annotations

import json
import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import rbac
from ..dao import audit as audit_dao
from ..dao import rocketmq_clusters as rocketmq_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

_logger = logging.getLogger(__name__)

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


def _credential_label(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
) -> str:
    """凭据三态文案（已设置 / 未设置）——绝不回显密文或明文。

    本表有两个密文字段（KubeSphere token + Dashboard 密码），**任一**非空即
    「已设置」：只配 Dashboard 密码（token 留空）的集群不是"未设置"
    （判断条件是从 flink 单密文字段原样拷来的，语义已随本表修正）。
    """
    cred = rocketmq_dao.get_credential(scope, conn, project_id, cluster_id)
    if cred is None or (not cred.ks_token_enc and not cred.dashboard_password_enc):
        return "未设置"
    return "已设置"


def _pv_paths_text(cluster) -> str:
    """`pv_paths` JSON → 表单原文（每行 ``host|path[|fs]``）。"""
    rows = cluster.pv_path_rows()
    lines = []
    for row in rows:
        line = f"{row.get('host', '')}|{row.get('path', '')}"
        if row.get("fs"):
            line += f"|{row['fs']}"
        lines.append(line)
    return "\n".join(lines)


def _pv_paths_json(text: str) -> str:
    """表单原文 → `pv_paths` JSON（`parse_pv_paths` 的 JSON 化；坏输入交给该函数容错）。"""
    return json.dumps(rocketmq_dao.parse_pv_paths(text), ensure_ascii=False)


def _names_json(text: str) -> str:
    """逗号/空白分隔的核心清单 → JSON 数组（Topic / 消费组共用）。"""
    names = [piece.strip() for piece in (text or "").replace("；", ",").replace("|", ",").split(",")]
    return json.dumps([piece for piece in names if piece], ensure_ascii=False)


def _names_text(json_text: str) -> str:
    try:
        value = json.loads(json_text or "[]")
    except ValueError:
        return ""
    return ", ".join(str(item) for item in value) if isinstance(value, list) else ""


def _cluster_form_values(cluster) -> dict:
    """集群行 → 表单回显 dict（编辑页与凭据保存失败的原地重渲染共用同一份）。"""
    return {
        "name": cluster.name,
        "ks_api_url": cluster.ks_api_url,
        "dashboard_url": cluster.dashboard_url,
        "nodeport_endpoints": cluster.nodeport_endpoints,
        "namespace": cluster.namespace,
        "pv_paths_text": _pv_paths_text(cluster),
        "expected_broker_groups": cluster.expected_broker_groups,
        "core_topics": _names_text(cluster.core_topics),
        "core_consumer_groups": _names_text(cluster.core_consumer_groups),
        "r20_business_impact": cluster.r20_business_impact,
        "enabled": cluster.enabled,
    }


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET + POST→303）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/rocketmq", dependencies=_REQUIRE_VIEW)
def rocketmq_list_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """集群列表页（``VIEW_REPORTS``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    clusters = rocketmq_dao.list_clusters(scope, conn, project_id)
    rows = []
    for cluster in clusters:
        rows.append({
            "id": cluster.id,
            "name": cluster.name,
            "ks_api_url": cluster.ks_api_url,
            "dashboard_url": cluster.dashboard_url,
            "namespace": cluster.namespace,
            "expected_broker_groups": cluster.expected_broker_groups,
            "enabled": cluster.enabled,
            "credential_label": _credential_label(scope, conn, project_id, cluster.id),
            "updated_at": cluster.updated_at,
        })
    return render(
        request, "project_rocketmq.html",
        project=project,
        clusters=rows,
        total=len(rows),
        can_edit=_can_edit(request),
        error="",
        message="",
    )


@router.get("/projects/{project_id}/rocketmq/new", dependencies=_REQUIRE_EDIT)
def rocketmq_new_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建集群表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return render(
        request, "project_rocketmq_form.html",
        project=project,
        cluster=None,
        form_values={},
        can_edit=True,
        error="",
    )


@router.get("/projects/{project_id}/rocketmq/{cluster_id}/edit", dependencies=_REQUIRE_EDIT)
def rocketmq_edit_page(
    request: Request,
    project_id: str,
    cluster_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑集群表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    cluster = rocketmq_dao.get_cluster(scope, conn, project_id, cluster_id)
    if cluster is None:
        return _not_found(request)
    return render(
        request, "project_rocketmq_form.html",
        project=project,
        cluster=cluster,
        form_values=_cluster_form_values(cluster),
        credential_label=_credential_label(scope, conn, project_id, cluster_id),
        can_edit=True,
        error="",
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——全部 check_csrf
# ---------------------------------------------------------------------------

def _validated_form_fields(values: dict) -> dict:
    """从表单取值字典清洗集群配置字段（口令/密文不在此处）。"""
    try:
        expected_groups = int((values.get("expected_broker_groups") or "0").strip() or "0")
    except ValueError:
        expected_groups = 0
    return {
        "name": (values.get("name") or "").strip(),
        "ks_api_url": (values.get("ks_api_url") or "").strip(),
        "dashboard_url": (values.get("dashboard_url") or "").strip(),
        "nodeport_endpoints": (values.get("nodeport_endpoints") or "").strip(),
        "namespace": (values.get("namespace") or "rocketmq").strip(),
        # 原文供校验失败时回显 textarea；`pv_paths` 是 JSON 字符串，键名必须与 DAO
        # 的 create_cluster / update_cluster 参数一致（DAO 调用处只过滤掉原文键）。
        "pv_paths_text": values.get("pv_paths_text") or "",
        "pv_paths": _pv_paths_json(values.get("pv_paths_text") or ""),
        "expected_broker_groups": max(0, expected_groups),
        "core_topics": _names_json(values.get("core_topics") or ""),
        "core_consumer_groups": _names_json(values.get("core_consumer_groups") or ""),
        "r20_business_impact": values.get("r20_business_impact") == "on",
        "enabled": values.get("enabled") == "on",
    }


def _format_error(form_values: dict) -> str:
    """配置字段的**格式**校验，返回中文错误文案或空串（DAO 只拆分不校验——那是
    路由层的责任，见 `rocketmq_clusters.parse_endpoint_list` 的模块说明）。

    填错的端点/URL 要到巡检轮次才暴露成"整集群不可达"假红灯，在这里拦下并
    走既有表单回显通道（`create` / `update` 失败分支原样重渲染）。
    """
    for key, label in (("ks_api_url", "KubeSphere API 地址"), ("dashboard_url", "Dashboard 地址")):
        url = form_values.get(key) or ""
        if url and not url.lower().startswith(("http://", "https://")):
            return f"{label}必须以 http:// 或 https:// 开头，当前为：{url}"
    for endpoint in rocketmq_dao.parse_endpoint_list(form_values.get("nodeport_endpoints") or ""):
        host, _, port = endpoint.rpartition(":")
        if not host or not port.isdigit() or not 1 <= int(port) <= 65535:
            return (
                "NodePort 端点必须是 host:port（端口 1-65535），当前为："
                f"{endpoint}（多项用逗号/分号/竖线分隔）"
            )
    return ""


@router.post("/projects/{project_id}/rocketmq/clusters/new", dependencies=_REQUIRE_EDIT)
def rocketmq_create_cluster(
    request: Request,
    project_id: str,
    name: str = Form(""),
    ks_api_url: str = Form(""),
    dashboard_url: str = Form(""),
    nodeport_endpoints: str = Form(""),
    namespace: str = Form("rocketmq"),
    pv_paths_text: str = Form(""),
    expected_broker_groups: str = Form("0"),
    core_topics: str = Form(""),
    core_consumer_groups: str = Form(""),
    r20_business_impact: str = Form(""),
    enabled: str = Form("on"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建集群。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    form_values = _validated_form_fields({
        "name": name, "ks_api_url": ks_api_url, "dashboard_url": dashboard_url,
        "nodeport_endpoints": nodeport_endpoints, "namespace": namespace,
        "pv_paths_text": pv_paths_text, "expected_broker_groups": expected_broker_groups,
        "core_topics": core_topics, "core_consumer_groups": core_consumer_groups,
        "r20_business_impact": r20_business_impact, "enabled": enabled,
    })
    if not form_values["name"]:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=None, form_values=form_values,
            can_edit=True, error="集群名称不能为空",
        )
    if not form_values["ks_api_url"]:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=None, form_values=form_values,
            can_edit=True, error="KubeSphere API 地址不能为空",
        )
    format_error = _format_error(form_values)
    if format_error:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=None, form_values=form_values,
            can_edit=True, error=format_error,
        )
    try:
        cluster = rocketmq_dao.create_cluster(
            scope, conn, project_id,
            **{k: v for k, v in form_values.items() if k != "pv_paths_text"},
        )
    except ValueError as exc:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=None, form_values=form_values,
            can_edit=True, error=str(exc),
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="create_rocketmq_cluster", project_id=project_id,
        object_type="rocketmq_cluster", object_id=cluster.id,
        detail={"name": cluster.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/rocketmq"),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/rocketmq/clusters/{cluster_id}/update",
    dependencies=_REQUIRE_EDIT,
)
def rocketmq_update_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    name: str = Form(""),
    ks_api_url: str = Form(""),
    dashboard_url: str = Form(""),
    nodeport_endpoints: str = Form(""),
    namespace: str = Form("rocketmq"),
    pv_paths_text: str = Form(""),
    expected_broker_groups: str = Form("0"),
    core_topics: str = Form(""),
    core_consumer_groups: str = Form(""),
    r20_business_impact: str = Form(""),
    enabled: str = Form("on"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新集群配置。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = rocketmq_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)

    form_values = _validated_form_fields({
        "name": name, "ks_api_url": ks_api_url, "dashboard_url": dashboard_url,
        "nodeport_endpoints": nodeport_endpoints, "namespace": namespace,
        "pv_paths_text": pv_paths_text, "expected_broker_groups": expected_broker_groups,
        "core_topics": core_topics, "core_consumer_groups": core_consumer_groups,
        "r20_business_impact": r20_business_impact, "enabled": enabled,
    })
    if not form_values["name"]:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=existing, form_values=form_values,
            can_edit=True, error="集群名称不能为空",
        )
    if not form_values["ks_api_url"]:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=existing, form_values=form_values,
            can_edit=True, error="KubeSphere API 地址不能为空",
        )
    format_error = _format_error(form_values)
    if format_error:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=existing, form_values=form_values,
            can_edit=True, error=format_error,
        )
    try:
        rocketmq_dao.update_cluster(
            scope, conn, project_id, cluster_id,
            # `broker_groups` / `pv_hosts` 表单不编辑（拓扑基线 / PV 宿主机走各自的
            # 配置入口），但 update_cluster 是**整行更新**、这两个键必填——从现值原样
            # 带回，否则每次保存配置都是 TypeError 500（此前无 HTTP update 测试，漏到
            # 审计流程走查才炸出来）
            broker_groups=existing.broker_groups,
            pv_hosts=existing.pv_hosts,
            **{k: v for k, v in form_values.items() if k != "pv_paths_text"},
        )
    except ValueError as exc:
        return render(
            request, "project_rocketmq_form.html",
            project=project, cluster=existing, form_values=form_values,
            can_edit=True, error=str(exc),
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="update_rocketmq_cluster", project_id=project_id,
        object_type="rocketmq_cluster", object_id=cluster_id,
        detail={"name": form_values["name"]},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/rocketmq"),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/rocketmq/clusters/{cluster_id}/delete",
    dependencies=_REQUIRE_EDIT,
)
def rocketmq_delete_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除集群（历史 `rocketmq_check` / `rocketmq_metrics` 保留）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = rocketmq_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)
    rocketmq_dao.delete_cluster(scope, conn, project_id, cluster_id)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="delete_rocketmq_cluster", project_id=project_id,
        object_type="rocketmq_cluster", object_id=cluster_id,
        detail={"name": existing.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/rocketmq"),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/rocketmq/clusters/{cluster_id}/toggle",
    dependencies=_REQUIRE_EDIT,
)
def rocketmq_toggle_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """启用/停用集群。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = rocketmq_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)
    new_enabled = not existing.enabled
    rocketmq_dao.set_enabled(scope, conn, project_id, cluster_id, enabled=new_enabled)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="toggle_rocketmq_cluster", project_id=project_id,
        object_type="rocketmq_cluster", object_id=cluster_id,
        detail={"enabled": new_enabled},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/rocketmq"),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/rocketmq/clusters/{cluster_id}/credential",
    dependencies=_REQUIRE_EDIT,
)
def rocketmq_save_credential(
    request: Request,
    project_id: str,
    cluster_id: str,
    dashboard_user: str = Form(""),
    ks_token: str = Form(""),
    dashboard_password: str = Form(""),
    clear_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """保存集群凭据（KubeSphere token + Dashboard 账号）。

    两个密文各自三态（与 `routes_flink` 同款）：勾「清空」→ 显式清空；
    留空 → 不修改（保留现有密文）；否则加密落库。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = rocketmq_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)

    if clear_secrets == "on":
        token_value: str | None = ""
        password_value: str | None = ""
    else:
        token_value = None if ks_token == "" else ks_token
        password_value = None if dashboard_password == "" else dashboard_password

    try:
        rocketmq_dao.upsert_credential(
            scope, conn, project_id, cluster_id,
            dashboard_user=dashboard_user.strip(),
            ks_token=token_value,
            dashboard_password=password_value,
            master_key=master_key,
        )
    except Exception as exc:  # noqa: BLE001
        _logger.warning("保存集群凭据失败（%s）：%s", cluster_id, exc)
        # 失败原地重渲染（与上方 create/update 失败同款），错误带 DAO 的可操作原因
        # （如密钥不可读的处置指引）——不能重定向 ?error=：编辑页从不读它，参数是死的
        return render(
            request, "project_rocketmq_form.html",
            project=project,
            cluster=existing,
            form_values=_cluster_form_values(existing),
            credential_label=_credential_label(scope, conn, project_id, cluster_id),
            can_edit=True,
            error=str(exc) or "凭据保存失败",
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="save_rocketmq_credential", project_id=project_id,
        object_type="rocketmq_cluster", object_id=cluster_id,
        detail={
            "ks_token_changed": token_value is not None,
            "password_changed": password_value is not None,
        },
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/rocketmq"),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 第三节：JSON API（GET）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/rocketmq/api/clusters", dependencies=_REQUIRE_VIEW)
def rocketmq_list_api(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """集群列表 JSON API（供前端消费）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    clusters = rocketmq_dao.list_clusters(scope, conn, project_id)
    return {
        "clusters": [
            {
                "id": cluster.id,
                "name": cluster.name,
                "ks_api_url": cluster.ks_api_url,
                "dashboard_url": cluster.dashboard_url,
                "namespace": cluster.namespace,
                "expected_broker_groups": cluster.expected_broker_groups,
                "enabled": cluster.enabled,
                "updated_at": cluster.updated_at,
            }
            for cluster in clusters
        ],
    }
