# iims_server/web/routes_k8s.py
"""K8s 集群管理：`/projects/{project_id}/k8s`（列表 + 增删改 + 凭据 + JSON API）。

**三段路由**（与 `routes_rocketmq.py` 同构，合在一个文件里用注释分节）：

1. **页面**（GET + POST→303）：列表页、新建/编辑表单
2. **写操作**（POST）：创建、更新、删除、启停、保存凭据——全部 `check_csrf`
3. **JSON API**（GET）：列表查询——供前端消费

**权限**（与 RocketMQ / Flink 页面同一张表）：

| 动作 | 能力 |
| --- | --- |
| 看列表 / API 读 | ``VIEW_REPORTS`` |
| 增 / 改 / 删 / 启停 / 凭据 | ``EDIT_PROJECT`` |

**安全边界**：

- 凭据（`token_enc`）**绝不回显**：列表页只显示「已设置 / 未设置」二态，编辑表单的
  密码框 ``value=""``，与 `routes_rocketmq` 同款。
- 跨项目 404：``cluster_id`` 不属于当前 ``project_id`` 时抛 ``PermissionError``，
  由 `app.py` 的异常处理器统一 404（不告诉调用方"这东西存在但你没权限"）。
- 所有写路由全部 `check_csrf`。

**格式校验在路由层**（DAO 只拆分不校验，见 `dao.k8s_clusters.parse_ident_list`）：
URL 前缀、端口范围、三段式标识、fail_keys 闭集——填错的配置要等巡检轮次才会暴露成
"整集群不可达"假红灯，在这里拦下并走表单回显通道。
"""

from __future__ import annotations

import json
import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import rbac
from ..dao import audit as audit_dao
from ..dao import k8s_clusters as k8s_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..k8s_verdict import K8S_FAIL_KEYS, ITEM_LABELS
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
    """凭据二态文案（已设置 / 未设置）——绝不回显密文或明文。"""
    cred = k8s_dao.get_credential(scope, conn, project_id, cluster_id)
    if cred is None or not cred.token_enc:
        return "未设置"
    return "已设置"


def _fail_keys_options() -> list[dict]:
    """fail 口径闭集 → 复选框选项（key + 中文名，标签唯一来源是 `ITEM_LABELS`）。"""
    return [
        {"key": key, "label": ITEM_LABELS.get(key, key)}
        for key in sorted(K8S_FAIL_KEYS)
    ]


def _idents_text(idents: list[str]) -> str:
    return "\n".join(idents)


def _cluster_form_values(
    cluster,
    expect_empty: list[str],
    entry_services: list[str],
) -> dict:
    """集群行 → 表单回显 dict（编辑页与保存失败的原地重渲染共用同一份）。"""
    return {
        "name": cluster.name,
        "base_url": cluster.base_url,
        "monitoring_namespace": cluster.monitoring_namespace,
        "prometheus_service": cluster.prometheus_service,
        "prometheus_port": cluster.prometheus_port,
        "deadline_seconds": cluster.deadline_seconds,
        "expected_master_count": cluster.expected_master_count,
        "expected_worker_count": cluster.expected_worker_count,
        "event_window_seconds": cluster.event_window_seconds,
        "in_scope_text": _idents_text(cluster.in_scope_list()),
        "expect_empty_text": _idents_text(expect_empty),
        "entry_services_text": _idents_text(entry_services),
        "fail_keys": cluster.fail_keys_list(),
        "token_file_path": cluster.token_file_path,
        "enabled": cluster.enabled,
    }


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET + POST→303）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/k8s", dependencies=_REQUIRE_VIEW)
def k8s_list_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """集群列表页（``VIEW_REPORTS``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    clusters = k8s_dao.list_clusters(scope, conn, project_id)
    rows = []
    for cluster in clusters:
        rows.append({
            "id": cluster.id,
            "name": cluster.name,
            "base_url": cluster.base_url,
            "monitoring_namespace": cluster.monitoring_namespace,
            "t2_label": (
                f"{cluster.monitoring_namespace}/"
                f"{cluster.prometheus_service}:{cluster.prometheus_port}"
            ),
            "scope_label": (
                f"{len(cluster.in_scope_list())} 个命名空间"
                if cluster.in_scope_list() else "全集群"
            ),
            "entry_count": len(
                k8s_dao.list_entry_services(scope, conn, project_id, cluster.id)
            ),
            "enabled": cluster.enabled,
            "credential_label": _credential_label(scope, conn, project_id, cluster.id),
            "updated_at": cluster.updated_at,
        })
    return render(
        request, "project_k8s.html",
        project=project,
        clusters=rows,
        total=len(rows),
        can_edit=_can_edit(request),
        error="",
        message="",
    )


@router.get("/projects/{project_id}/k8s/new", dependencies=_REQUIRE_EDIT)
def k8s_new_page(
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
        request, "project_k8s_form.html",
        project=project,
        cluster=None,
        form_values={},
        fail_keys_options=_fail_keys_options(),
        can_edit=True,
        error="",
    )


@router.get("/projects/{project_id}/k8s/{cluster_id}/edit", dependencies=_REQUIRE_EDIT)
def k8s_edit_page(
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
    cluster = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if cluster is None:
        return _not_found(request)
    form_values = _cluster_form_values(
        cluster,
        k8s_dao.list_expect_empty(scope, conn, project_id, cluster_id),
        k8s_dao.list_entry_services(scope, conn, project_id, cluster_id),
    )
    return render(
        request, "project_k8s_form.html",
        project=project,
        cluster=cluster,
        form_values=form_values,
        fail_keys_options=_fail_keys_options(),
        credential_label=_credential_label(scope, conn, project_id, cluster_id),
        can_edit=True,
        error="",
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——全部 check_csrf
# ---------------------------------------------------------------------------

def _validated_form_fields(values: dict) -> dict:
    """从表单取值字典清洗集群配置字段（口令/密文不在此处；格式校验在 `_format_error`）。"""
    def _int_or_none(text: str) -> int | None:
        text = (text or "").strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def _float_or_default(text: str, default: float) -> float:
        text = (text or "").strip()
        if not text:
            return default
        try:
            return float(text)
        except ValueError:
            return default

    fail_keys = [k for k in (values.get("fail_keys") or []) if k in K8S_FAIL_KEYS]
    port_text = (values.get("prometheus_port") or "").strip()
    return {
        "name": (values.get("name") or "").strip(),
        "base_url": (values.get("base_url") or "").strip(),
        "monitoring_namespace": (
            values.get("monitoring_namespace") or "kubesphere-monitoring-system"
        ).strip(),
        "prometheus_service": (values.get("prometheus_service") or "prometheus-k8s").strip(),
        "prometheus_port": _int_or_none(port_text) if port_text.isdigit() else 9090,
        "deadline_seconds": _float_or_default(values.get("deadline_seconds"), 60.0),
        "expected_master_count": _int_or_none(values.get("expected_master_count")),
        "expected_worker_count": _int_or_none(values.get("expected_worker_count")),
        "event_window_seconds": _float_or_default(
            values.get("event_window_seconds"), 86400.0
        ),
        # 原文供校验失败时回显 textarea；`*_json` 是 JSON 字符串，键名必须与 DAO 的
        # create_cluster / update_cluster 参数一致（DAO 调用处只过滤掉原文键）。
        "in_scope_text": values.get("in_scope_text") or "",
        "expect_empty_text": values.get("expect_empty_text") or "",
        "entry_services_text": values.get("entry_services_text") or "",
        "in_scope_json": json.dumps(
            k8s_dao.parse_ident_list(values.get("in_scope_text") or ""), ensure_ascii=False
        ),
        "expect_empty": k8s_dao.parse_ident_list(values.get("expect_empty_text") or ""),
        "entry_services": k8s_dao.parse_ident_list(values.get("entry_services_text") or ""),
        "fail_keys_json": json.dumps(fail_keys, ensure_ascii=False),
        "fail_keys": fail_keys,
        "token_file_path": (values.get("token_file_path") or "").strip(),
        "enabled": values.get("enabled") == "on",
    }


def _format_error(form_values: dict) -> str:
    """配置字段的**格式**校验，返回中文错误文案或空串。

    填错的 URL/标识要等到巡检轮次才暴露成"整集群不可达"假红灯，在这里拦下并
    走既有表单回显通道（`create` / `update` 失败分支原样重渲染）。
    """
    url = form_values.get("base_url") or ""
    if url and not url.lower().startswith(("http://", "https://")):
        return f"API 地址必须以 http:// 或 https:// 开头，当前为：{url}"
    port = form_values.get("prometheus_port") or 0
    if not 1 <= int(port) <= 65535:
        return f"T2 代理端口必须是 1-65535，当前为：{port}"
    if float(form_values.get("deadline_seconds") or 0) < 0:
        return "快照截止秒数不能为负（0 = 不限制）"
    if float(form_values.get("event_window_seconds") or 0) <= 0:
        return "事件窗口必须大于 0 秒"
    for key, label in (
        ("in_scope_text", "命名空间白名单"),
        ("expect_empty_text", "「预期为 0」白名单"),
        ("entry_services_text", "对外入口清单"),
    ):
        for ident in k8s_dao.parse_ident_list(form_values.get(key) or ""):
            parts = [p for p in ident.split("/") if p]
            if not 2 <= len(parts) <= 3 or len(parts) != len(ident.split("/")):
                return (
                    f"{label}每行须为 三段式（工作空间/命名空间/名称）"
                    f"或两段式（命名空间/名称）标识，当前为：{ident}"
                )
    # fail_keys 已在 _validated_form_fields 里过滤过白名单（未知键静默丢弃），这里不再重复校验。
    return ""


def _render_form_error(request: Request, project, cluster, form_values: dict, error: str):
    """校验失败的原地重渲染（新建/更新共用；cluster 为 None = 新建态）。"""
    return render(
        request, "project_k8s_form.html",
        project=project,
        cluster=cluster,
        form_values=form_values,
        fail_keys_options=_fail_keys_options(),
        can_edit=True,
        error=error,
    )


@router.post("/projects/{project_id}/k8s/clusters/new", dependencies=_REQUIRE_EDIT)
def k8s_create_cluster(
    request: Request,
    project_id: str,
    name: str = Form(""),
    base_url: str = Form(""),
    monitoring_namespace: str = Form("kubesphere-monitoring-system"),
    prometheus_service: str = Form("prometheus-k8s"),
    prometheus_port: str = Form("9090"),
    deadline_seconds: str = Form("60"),
    expected_master_count: str = Form(""),
    expected_worker_count: str = Form(""),
    event_window_seconds: str = Form("86400"),
    in_scope_text: str = Form(""),
    expect_empty_text: str = Form(""),
    entry_services_text: str = Form(""),
    token_file_path: str = Form(""),
    enabled: str = Form("on"),
    fail_keys: list[str] = Form([]),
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
        "name": name, "base_url": base_url,
        "monitoring_namespace": monitoring_namespace,
        "prometheus_service": prometheus_service, "prometheus_port": prometheus_port,
        "deadline_seconds": deadline_seconds,
        "expected_master_count": expected_master_count,
        "expected_worker_count": expected_worker_count,
        "event_window_seconds": event_window_seconds,
        "in_scope_text": in_scope_text, "expect_empty_text": expect_empty_text,
        "entry_services_text": entry_services_text,
        "token_file_path": token_file_path, "enabled": enabled,
        "fail_keys": fail_keys,
    })
    if not form_values["name"]:
        return _render_form_error(request, project, None, form_values, "集群名称不能为空")
    if not form_values["base_url"]:
        return _render_form_error(request, project, None, form_values, "API 地址不能为空")
    format_error = _format_error(form_values)
    if format_error:
        return _render_form_error(request, project, None, form_values, format_error)
    try:
        cluster = k8s_dao.create_cluster(
            scope, conn, project_id,
            **{k: v for k, v in form_values.items()
               if k not in ("in_scope_text", "expect_empty_text", "entry_services_text",
                            "fail_keys")},
        )
    except ValueError as exc:
        return _render_form_error(request, project, None, form_values, str(exc))
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="create_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster.id,
        detail={"name": cluster.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/k8s"),
        status_code=303,
    )


@router.post("/projects/{project_id}/k8s/clusters/{cluster_id}/update", dependencies=_REQUIRE_EDIT)
def k8s_update_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    name: str = Form(""),
    base_url: str = Form(""),
    monitoring_namespace: str = Form("kubesphere-monitoring-system"),
    prometheus_service: str = Form("prometheus-k8s"),
    prometheus_port: str = Form("9090"),
    deadline_seconds: str = Form("60"),
    expected_master_count: str = Form(""),
    expected_worker_count: str = Form(""),
    event_window_seconds: str = Form("86400"),
    in_scope_text: str = Form(""),
    expect_empty_text: str = Form(""),
    entry_services_text: str = Form(""),
    token_file_path: str = Form(""),
    enabled: str = Form("on"),
    fail_keys: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新集群配置（含两份人工事实白名单整组替换）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)

    form_values = _validated_form_fields({
        "name": name, "base_url": base_url,
        "monitoring_namespace": monitoring_namespace,
        "prometheus_service": prometheus_service, "prometheus_port": prometheus_port,
        "deadline_seconds": deadline_seconds,
        "expected_master_count": expected_master_count,
        "expected_worker_count": expected_worker_count,
        "event_window_seconds": event_window_seconds,
        "in_scope_text": in_scope_text, "expect_empty_text": expect_empty_text,
        "entry_services_text": entry_services_text,
        "token_file_path": token_file_path, "enabled": enabled,
        "fail_keys": fail_keys,
    })
    if not form_values["name"]:
        return _render_form_error(request, project, existing, form_values, "集群名称不能为空")
    if not form_values["base_url"]:
        return _render_form_error(request, project, existing, form_values, "API 地址不能为空")
    format_error = _format_error(form_values)
    if format_error:
        return _render_form_error(request, project, existing, form_values, format_error)
    try:
        k8s_dao.update_cluster(
            scope, conn, project_id, cluster_id,
            **{k: v for k, v in form_values.items()
               if k not in ("in_scope_text", "expect_empty_text", "entry_services_text",
                            "fail_keys")},
        )
    except ValueError as exc:
        return _render_form_error(request, project, existing, form_values, str(exc))
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="update_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"name": form_values["name"]},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/k8s"),
        status_code=303,
    )


@router.post("/projects/{project_id}/k8s/clusters/{cluster_id}/delete", dependencies=_REQUIRE_EDIT)
def k8s_delete_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除集群（历史 `k8s_check` / `k8s_metrics` 保留）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)
    k8s_dao.delete_cluster(scope, conn, project_id, cluster_id)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="delete_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"name": existing.name},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/k8s"),
        status_code=303,
    )


@router.post("/projects/{project_id}/k8s/clusters/{cluster_id}/toggle", dependencies=_REQUIRE_EDIT)
def k8s_toggle_cluster(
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
    existing = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)
    new_enabled = not existing.enabled
    k8s_dao.set_enabled(scope, conn, project_id, cluster_id, enabled=new_enabled)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="toggle_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"enabled": new_enabled},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/k8s"),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/k8s/clusters/{cluster_id}/credential",
    dependencies=_REQUIRE_EDIT,
)
def k8s_save_credential(
    request: Request,
    project_id: str,
    cluster_id: str,
    token: str = Form(""),
    clear_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """保存集群凭据（只读 SA token）。

    三态（与 `routes_rocketmq` 同款）：勾「清空」→ 显式清空；留空 → 不修改
    （保留现有密文）；否则加密落库。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)

    token_value: str | None = "" if clear_secrets == "on" else (None if token == "" else token)

    try:
        k8s_dao.upsert_credential(
            scope, conn, project_id, cluster_id,
            token=token_value,
            master_key=master_key,
        )
    except Exception as exc:  # noqa: BLE001
        _logger.warning("保存集群凭据失败（%s）：%s", cluster_id, exc)
        # 失败原地重渲染（与 create/update 失败同款），错误带 DAO 的可操作原因
        # （如密钥不可读的处置指引）——不能重定向 ?error=：编辑页从不读它，参数是死的
        form_values = _cluster_form_values(
            existing,
            k8s_dao.list_expect_empty(scope, conn, project_id, cluster_id),
            k8s_dao.list_entry_services(scope, conn, project_id, cluster_id),
        )
        return _render_form_error(
            request, project, existing, form_values, str(exc) or "凭据保存失败",
        )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="save_k8s_credential", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"token_changed": token_value is not None},
    )
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/k8s"),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 第三节：JSON API（GET）
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/k8s/api/clusters", dependencies=_REQUIRE_VIEW)
def k8s_list_api(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """集群列表 JSON API（供前端消费）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    clusters = k8s_dao.list_clusters(scope, conn, project_id)
    return {
        "clusters": [
            {
                "id": cluster.id,
                "name": cluster.name,
                "base_url": cluster.base_url,
                "monitoring_namespace": cluster.monitoring_namespace,
                "in_scope": cluster.in_scope_list(),
                "enabled": cluster.enabled,
                "updated_at": cluster.updated_at,
            }
            for cluster in clusters
        ],
    }
