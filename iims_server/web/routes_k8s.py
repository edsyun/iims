# iims_server/web/routes_k8s.py
"""K8s 集群管理：`/projects/{project_id}/k8s`（列表 + 新建/编辑 + 测试连接 + 换 Token）。

**为什么不分三段**：规模与 Flink 链路页相当（列表 + 表单 + 少量 POST），一个文件
用注释分节即可；拆成 pages/forms 只会让「测试连接」这种跨节动作两头找。

**权限**：

| 动作 | 能力 |
| --- | --- |
| 看列表 / 编辑页 | ``VIEW_REPORTS`` |
| 增 / 改 / 删 / 测试连接 / 换 Token | ``EDIT_PROJECT`` |

**安全边界（设计文档 §5.1，逐条对应）**：

- **token 只写不回显**：表单里是 ``type="password" value=""``，列表页只显示
  「已配置 / 未配置」；轮换走独立入口（只改凭据、不动其它字段，时间写审计）。
- **不提供「跳过 TLS 校验」开关**：地址必须 ``https://``（DAO 层也拦），
  证书 SAN 不匹配就改地址或补 CA。
- **启用门槛**：``last_test_ok`` 为假时不允许启用——新建**一律先停用**，
  测试连接成功后运维再回来勾「启用」。
- **测试连接的 403 反向验证不放进页面**：最小权限验收由平台方按 §2.1 自检执行。
- 所有写路由全部 ``check_csrf``；跨项目一律 404（不泄露存在性）。
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import rbac, secretstore
from ..collector import k8s_collector
from ..dao import audit as audit_dao
from ..dao import k8s_clusters as k8s_dao
from ..dao import projects as projects_dao
from ..dao.projects import SecretKeyUnavailableError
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
) -> tuple[str, str]:
    """凭据两态文案 ``(文字, tag 类)``——绝不回显密文或明文。"""
    cred = k8s_dao.get_credential(scope, conn, project_id, cluster_id)
    if cred is None or not cred.token_enc:
        return "未配置", "tag-fail"
    return "已配置", "tag-ok"


def _status_of(cluster) -> tuple[str, str]:
    """列表页的三态：已启用 / 停用 / 测试未通过（§5.1 的视觉稿三态）。"""
    if cluster.enabled:
        return "已启用", "tag-ok"
    if not cluster.last_test_ok:
        return "测试未通过" if cluster.last_test_at else "未测试", "tag-warn"
    return "已停用", "tag-muted"


def _form_values(
    name: str, api_server: str, ca_cert: str, namespaces: str, timeout_seconds: str,
    list_limit: str, kubesphere_url: str, enabled: bool, note: str,
) -> dict:
    """表单回填值（校验失败时原样保留用户输入，与 Flink 表单同款）。

    命名空间在这里就归一成 ``a,b``（``parse_namespaces`` 去重保序）——库里存的是
    规范形态，列表页才能直接展示，不必在三个地方各解析一遍。
    """
    return {
        "name": (name or "").strip(),
        "api_server": (api_server or "").strip(),
        "ca_cert": ca_cert or "",
        "namespaces": ",".join(k8s_dao.parse_namespaces(namespaces)),
        "timeout_seconds": (timeout_seconds or "").strip(),
        "list_limit": (list_limit or "").strip(),
        "kubesphere_url": (kubesphere_url or "").strip(),
        "enabled": bool(enabled),
        "note": (note or "").strip(),
    }


def _parse_limits(values: dict) -> tuple[float, int]:
    """把表单里的超时/上限转成数值；非法抛 ``ValueError``（中文、可展示）。"""
    try:
        timeout = float(values["timeout_seconds"] or k8s_dao.DEFAULT_TIMEOUT_SECONDS)
    except ValueError as exc:
        raise ValueError("采集超时必须是数字（秒）") from exc
    try:
        limit = int(values["list_limit"] or k8s_dao.DEFAULT_LIST_LIMIT)
    except ValueError as exc:
        raise ValueError("单次 list 上限必须是整数") from exc
    return timeout, limit


def _render_form(
    request: Request, project, *, cluster, values: dict, error: str = "",
    message: str = "", token_label: str = "未配置", token_updated_at: str = "",
):
    """新建/编辑共用的表单渲染（``cluster=None`` = 新建）。"""
    return render(
        request, "project_k8s_form.html",
        project=project, cluster=cluster, form_values=values,
        can_edit=True, error=error, message=message,
        token_label=token_label, token_updated_at=token_updated_at,
        max_list_limit=k8s_dao.MAX_LIST_LIMIT,
    )


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------

@router.get("/projects/{project_id}/k8s", dependencies=_REQUIRE_VIEW)
def k8s_list_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """集群列表页（``VIEW_REPORTS``）；测试连接的结果就地回显（§5.1）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    rows = []
    for cluster in k8s_dao.list_clusters(scope, conn, project_id):
        label, tag = _status_of(cluster)
        cred_label, cred_tag = _credential_label(
            scope, conn, project_id, cluster.id,
        )
        rows.append({
            "id": cluster.id,
            "name": cluster.name,
            "api_server": cluster.api_server,
            "version": cluster.version or "—",
            "node_count": cluster.node_count,
            "namespaces": cluster.namespaces or "全部",
            "timeout_seconds": f"{cluster.timeout_seconds:g}",
            "list_limit": cluster.list_limit,
            "status": label,
            "status_tag": tag,
            "credential_label": cred_label,
            "credential_tag": cred_tag,
            "last_test_at": cluster.last_test_at,
            "last_test_ok": cluster.last_test_ok,
            "last_test_message": cluster.last_test_message,
            "enabled": cluster.enabled,
        })
    return render(
        request, "project_k8s.html",
        project=project, clusters=rows, total=len(rows),
        can_edit=_can_edit(request),
        error=str(request.query_params.get("error") or ""),
        message=str(request.query_params.get("message") or ""),
    )


@router.get("/projects/{project_id}/k8s/new", dependencies=_REQUIRE_EDIT)
def k8s_new_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建表单（``EDIT_PROJECT``）。**新建一律先停用**（测试通过后才能启用）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _render_form(
        request, project, cluster=None, values={
            "name": "", "api_server": "", "ca_cert": "", "namespaces": "",
            "timeout_seconds": f"{k8s_dao.DEFAULT_TIMEOUT_SECONDS:g}",
            "list_limit": str(k8s_dao.DEFAULT_LIST_LIMIT), "kubesphere_url": "",
            "enabled": False, "note": "",
        },
    )


@router.get("/projects/{project_id}/k8s/{cluster_id}/edit", dependencies=_REQUIRE_VIEW)
def k8s_edit_page(
    request: Request,
    project_id: str,
    cluster_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑表单（``VIEW_REPORTS`` 可看、按钮按 ``can_edit`` 隐藏）。

    **注册顺序**：静态段 ``/k8s/new`` 只有一段路径、本路由是两段（``{id}/edit``），
    Starlette 线性首命中不会把它们混起来；仍把 ``new`` 写在前面是保持「静态先于动态」
    的阅读习惯。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    cluster = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if cluster is None:
        return _not_found(request)
    token_label, _tag = _credential_label(scope, conn, project_id, cluster_id)
    cred = k8s_dao.get_credential(scope, conn, project_id, cluster_id)
    return _render_form(
        request, project, cluster=cluster,
        values={
            "name": cluster.name,
            "api_server": cluster.api_server,
            "ca_cert": cluster.ca_cert,
            "namespaces": cluster.namespaces,
            "timeout_seconds": f"{cluster.timeout_seconds:g}",
            "list_limit": str(cluster.list_limit),
            "kubesphere_url": cluster.kubesphere_url,
            "enabled": cluster.enabled,
            "note": cluster.note,
        },
        error=str(request.query_params.get("error") or ""),
        message=str(request.query_params.get("message") or ""),
        token_label=token_label,
        token_updated_at=cred.token_updated_at if cred else "",
    )


# ---------------------------------------------------------------------------
# 写操作（全部 check_csrf）
# ---------------------------------------------------------------------------

@router.post("/projects/{project_id}/k8s/clusters/new", dependencies=_REQUIRE_EDIT)
def k8s_create_cluster(
    request: Request,
    project_id: str,
    name: str = Form(""),
    api_server: str = Form(""),
    ca_cert: str = Form(""),
    namespaces: str = Form(""),
    timeout_seconds: str = Form(""),
    list_limit: str = Form(""),
    kubesphere_url: str = Form(""),
    note: str = Form(""),
    token: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """新建集群：先落配置（**停用**），再写 token 密文。

    ``enabled`` 表单里不给——新建即启用等于绕过「测试连接成功前不可启用」的门槛。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    values = _form_values(
        name, api_server, ca_cert, namespaces, timeout_seconds, list_limit,
        kubesphere_url, False, note,
    )
    if not values["name"]:
        return _render_form(request, project, cluster=None, values=values,
                            error="集群名称不能为空")
    if not token.strip():
        return _render_form(
            request, project, cluster=None, values=values,
            error="SA Token 不能为空（只写不回显，保存后不再展示）",
        )
    cluster = None
    try:
        timeout, limit = _parse_limits(values)
        cluster = k8s_dao.create_cluster(
            scope, conn, project_id,
            name=values["name"], api_server=values["api_server"],
            ca_cert=values["ca_cert"], namespaces=values["namespaces"],
            timeout_seconds=timeout, list_limit=limit,
            kubesphere_url=values["kubesphere_url"], enabled=False,
            note=values["note"],
        )
        k8s_dao.upsert_credential(
            scope, conn, project_id, cluster.id, token=token.strip(),
            master_key=master_key,
        )
    except (ValueError, OSError, SecretKeyUnavailableError) as exc:
        # 配置落库了但凭据没写成功 → 把这半条记录撤掉，别留一个没有 token 的孤儿行
        if cluster is not None:
            k8s_dao.delete_cluster(scope, conn, project_id, cluster.id)
        return _render_form(request, project, cluster=None, values=values, error=str(exc))
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="create_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster.id,
        detail={"name": cluster.name},
    )
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{project_id}/k8s/{cluster.id}/edit"
            "?message=已创建（当前为停用状态）——请先点「测试连接」，成功后再启用",
        ),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/k8s/clusters/{cluster_id}/update", dependencies=_REQUIRE_EDIT
)
def k8s_update_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    name: str = Form(""),
    api_server: str = Form(""),
    ca_cert: str = Form(""),
    namespaces: str = Form(""),
    timeout_seconds: str = Form(""),
    list_limit: str = Form(""),
    kubesphere_url: str = Form(""),
    note: str = Form(""),
    enabled: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新配置；**启用门槛**在这里执行（``last_test_ok`` 为假不许启用）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    existing = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if existing is None:
        return _not_found(request)
    values = _form_values(
        name, api_server, ca_cert, namespaces, timeout_seconds, list_limit,
        kubesphere_url, enabled == "on", note,
    )
    token_label, _tag = _credential_label(scope, conn, project_id, cluster_id)
    if not values["name"]:
        return _render_form(request, project, cluster=existing, values=values,
                            error="集群名称不能为空", token_label=token_label)
    if values["enabled"] and not existing.last_test_ok:
        # 门槛：把错误写清楚、别默默把勾去掉（运维会以为是页面 bug）
        return _render_form(
            request, project, cluster=existing, values=values, token_label=token_label,
            error="测试连接成功前不可启用：先点「测试连接」，成功后再勾「启用」",
        )
    try:
        timeout, limit = _parse_limits(values)
        k8s_dao.update_cluster(
            scope, conn, project_id, cluster_id,
            name=values["name"], api_server=values["api_server"],
            ca_cert=values["ca_cert"], namespaces=values["namespaces"],
            timeout_seconds=timeout, list_limit=limit,
            kubesphere_url=values["kubesphere_url"], enabled=values["enabled"],
            note=values["note"],
        )
    except (ValueError, OSError) as exc:
        return _render_form(request, project, cluster=existing, values=values,
                            error=str(exc), token_label=token_label)
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="update_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"name": values["name"], "enabled": values["enabled"]},
    )
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{project_id}/k8s/{cluster_id}/edit?message=已保存",
        ),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/k8s/clusters/{cluster_id}/test", dependencies=_REQUIRE_EDIT
)
def k8s_test_connection(
    request: Request,
    project_id: str,
    cluster_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """「测试连接」：只读打 ``/version`` + 一次带 limit 的 ``list nodes``（§5.1）。

    成功回显版本 / 节点数 / 耗时；失败给可行动的中文原因（401 → 轮换 token，
    403 → 贴 ClusterRoleBinding，TLS → 查地址与 CA）。结果写 ``last_test_*``，
    这是「启用」门槛的事实来源。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    cluster = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if cluster is None:
        return _not_found(request)

    def back(query: str) -> RedirectResponse:
        return RedirectResponse(
            deps.context_url(
                request, f"/projects/{project_id}/k8s/{cluster_id}/edit?{query}"
            ),
            status_code=303,
        )

    try:
        cred = k8s_dao.get_credential(scope, conn, project_id, cluster_id)
        if cred is None or not cred.token_enc:
            raise ValueError("未配置 SA Token：请先在下方「更换 Token」里录入")
        ok, token = secretstore.decrypt_or_reason(
            cred.token_enc, master_key, record_id=cluster_id, project_id=project_id
        )
        if not ok:
            raise ValueError(f"SA Token 不可用：{token}；请重新保存一次凭据")
        result = k8s_collector.probe_connection(cluster, token=token or "")
    except (ValueError, OSError, SecretKeyUnavailableError) as exc:
        k8s_dao.record_test(
            scope, conn, project_id, cluster_id, ok=False, message=str(exc),
        )
        audit_dao.record(
            conn, user_id=user.id, ip=deps.client_ip(request),
            action="test_k8s_cluster", project_id=project_id,
            object_type="k8s_cluster", object_id=cluster_id,
            detail={"ok": False},
        )
        return back(f"error={_q(str(exc))}")

    k8s_dao.record_test(
        scope, conn, project_id, cluster_id,
        ok=bool(result["ok"]),
        message="" if result["ok"] else str(result.get("error") or "连接失败"),
        version=str(result.get("version") or ""),
        node_count=int(result.get("node_count") or 0),
    )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="test_k8s_cluster", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"ok": bool(result["ok"]), "version": str(result.get("version") or "")},
    )
    if not result["ok"]:
        return back(f"error={_q('测试失败：' + str(result.get('error') or '连接失败'))}")
    return back(
        "message="
        + _q(
            f"测试成功：K8s {result.get('version') or '版本未知'} · "
            f"节点 {int(result.get('node_count') or 0)} 台 · "
            f"耗时 {float(result.get('elapsed_ms') or 0) / 1000:.2f} s"
            "（现在可以勾「启用」并保存）"
        )
    )


@router.post(
    "/projects/{project_id}/k8s/clusters/{cluster_id}/token", dependencies=_REQUIRE_EDIT
)
def k8s_rotate_token(
    request: Request,
    project_id: str,
    cluster_id: str,
    token: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    master_key: bytes = Depends(deps.get_master_key),
):
    """「更换 Token」独立入口：**只改凭据、不动其它字段**，轮换时间写审计。

    轮换后旧测试结果不再成立（新 token 可能无效），所以把 ``last_test_ok`` 重置为
    假——列表页会显示「测试未通过」提示重新验证。**不自动停用**（§5.1：轮换只改凭据）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    cluster = k8s_dao.get_cluster(scope, conn, project_id, cluster_id)
    if cluster is None:
        return _not_found(request)
    if not token.strip():
        return RedirectResponse(
            deps.context_url(
                request,
                f"/projects/{project_id}/k8s/{cluster_id}/edit"
                "?error=" + _q("Token 不能为空（留空提交不会清空现有凭据）"),
            ),
            status_code=303,
        )
    try:
        k8s_dao.upsert_credential(
            scope, conn, project_id, cluster_id, token=token.strip(),
            master_key=master_key,
        )
    except (ValueError, OSError, SecretKeyUnavailableError) as exc:
        return RedirectResponse(
            deps.context_url(
                request,
                f"/projects/{project_id}/k8s/{cluster_id}/edit?error={_q(str(exc))}",
            ),
            status_code=303,
        )
    k8s_dao.record_test(
        scope, conn, project_id, cluster_id, ok=False,
        message="凭据已更换，请重新测试连接",
    )
    audit_dao.record(
        conn, user_id=user.id, ip=deps.client_ip(request),
        action="rotate_k8s_token", project_id=project_id,
        object_type="k8s_cluster", object_id=cluster_id,
        detail={"name": cluster.name},
    )
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{project_id}/k8s/{cluster_id}/edit"
            "?message=" + _q("Token 已更换（留空不会清空）；请重新测试连接后再启用"),
        ),
        status_code=303,
    )


@router.post(
    "/projects/{project_id}/k8s/clusters/{cluster_id}/delete", dependencies=_REQUIRE_EDIT
)
def k8s_delete_cluster(
    request: Request,
    project_id: str,
    cluster_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除集群（历史 `k8s_check` 保留）；集群内 SA **不会被删**，需人工吊销。"""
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
        deps.context_url(
            request,
            f"/projects/{project_id}/k8s?message="
            + _q("已删除（集群内的只读 ServiceAccount 不会被删除，请到集群吊销）"),
        ),
        status_code=303,
    )


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _q(text: str) -> str:
    """查询串转义（只用于把中文提示带回到页面）。"""
    from urllib.parse import quote

    return quote(text, safe="")
