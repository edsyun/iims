# iims_server/web/routes_targets.py
"""应用巡检页面：`/projects/{project_id}/targets`（列表 + 增改删 + 批量）。

**权限（Task 11 表）**

| 动作 | 能力 |
| --- | --- |
| 看列表 | ``require_project(VIEW_REPORTS)`` |
| 新增 / 编辑 / 删除 / 批量 | ``require_project(EDIT_PROJECT)`` |

路径参数逐字写作 ``project_id``（值 = 项目 slug）：``deps.require_project`` 只从
``request.path_params`` 取这个名字，写错会响亮失败 500（Task 9 的硬约束）。

**分组口径。** 按 ``http_target.system`` 这一**持久化列**分组——它由 DAO 在写入时用
``core.models.system_of(name)`` 派生。本页**不**重新调 ``system_of()``：那会变成第二套口径
（例如库里被人工改过的 ``system`` 与 name 不一致时两处会分叉）。
顺序由 ``targets_dao.list_for_project`` 的 ``ORDER BY system, name`` 决定（本页不再排序）。

**状态码口径**（与 ``routes_projects`` 一致）：CSRF **400**；表单校验失败 **200** 原地重渲染
+ 中文 error + **回填用户输入**（``ValidationError`` / ``DuplicateNameError``）；成功 **303**。
无能力 / 越权 / 项目不存在 / ``target_id`` 不属于本 ``project_id`` **一律 404**，且与 404 页
字节一致（无存在性 oracle）。批量成功用 ``?batch=<op>&hits=<n>`` 回列表页提示命中数——
``op`` 只在闭集合里取值、``hits`` 解析成 int，页面文案里没有任何反射的自由文本。

**审计**（Task 11 的 4 个动作）：``create_target`` / ``update_target`` / ``delete_target`` /
``batch_targets``；``detail`` 只记字段名、``op``、``hits`` 这些**结构事实**，值（URL、备注）
一律不进审计。``object_type="target"``，``object_id`` = 单条的 ``target_id``
（批量没有单一对象 ⇒ 空串，明细在 ``detail``）。

**模板**：确认文案一律是**固定中文**，绝不把名称/URL 插进 ``on*`` 内联 JS 字符串——
那是 Task 10 评审实测复现过的"存储型 XSS → 超管提权"（检查项名称同样是自由文本）。
"""

from __future__ import annotations

import itertools
import math
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from iims_server.core import checkers as core_checkers
from iims_server.core import models as core_models

from .. import rbac
from ..dao import audit as audit_dao
from ..dao import projects as projects_dao
from ..dao import targets as targets_dao
from ..dao.scope import Scope
from ..models import HttpTarget, NewTarget, Project, User
from . import deps
from .rendering import render

__all__ = ["router", "ANY_STATUS_LABEL", "LINK_MODE_LABEL", "DEFAULT_TIMEOUT_SECONDS"]

router = APIRouter()

#: 列表的读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 增 / 改 / 删 / 批量的门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

#: ``expected_status is None``（= 期望任意 2xx，``core/checkers`` 的口径）在列表里的**固定文案**。
#: 页面与测试共用这一个常量，改文案时只改这里。
ANY_STATUS_LABEL = "任意 2xx"
#: ``expected_status == ANY_HTTP_STATUS``（链路通口径）在列表里的固定文案。
LINK_MODE_LABEL = "任意响应（链路通）"
#: 超时留空的兜底，与 ``core.models.Target.timeout_seconds`` 的默认一致。
DEFAULT_TIMEOUT_SECONDS = 5.0
#: 批量操作 ``op`` → 页面提示动词。**闭集合**：不在表里的 op 一律 200 中文报错。
#: link_on / link_off 的提示文案在 ``_batch_message`` 里单独成句，这里只做闭集合准入。
_BATCH_ACTIONS = {
    "enable": "已启用", "disable": "已停用", "delete": "已删除",
    "link_on": "已切换", "link_off": "已切换",
}


# ---------- 公共小件（与 routes_projects 同形） ----------


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _checked(raw: str) -> bool:
    """复选框是否勾选：模板送 ``value="1"``，没勾时浏览器根本不发这个字段（空串）。

    不能写成 ``bool(raw)``——``"0"`` 也不是空串，会把"没勾"判成勾选。
    """
    return raw.strip() == "1"


def _not_found(request: Request):
    """渲染与 ``app`` 的 ``PermissionError`` 处理器**完全相同**的 404 页。

    越权（依赖抛 ``PermissionError``）与"这一行不存在"必须是同一张页：差别本身就是一个
    存在性 oracle。刻意不用 ``HTTPException(404)``——那会返回框架 JSON，字节不同。
    """
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _roles(request: Request) -> dict[str, str]:
    """当前用户的 ``{project_id: role_code}``（``get_current_user`` 已缓存）。"""
    return getattr(request.state, "roles", None) or {}


def _can_edit(request: Request, project_id: str) -> bool:
    """**渲染门槛**：当前用户对该项目是否有 ``EDIT_PROJECT``（权限仍由路由依赖每请求重校验）。"""
    return rbac.can(
        request.state.user,
        rbac.Capability.EDIT_PROJECT,
        project_id=project_id,
        roles=_roles(request),
    )


# ---------- 表单 ⇄ 领域对象 ----------


def _parse_expected_status(raw: str) -> tuple[int | None, str]:
    """``expected_status`` 表单值：**留空 = None**（期望任意 2xx）；非数字 → 中文错误。

    非数字不能让     ``int()`` 的 ``ValueError`` 冒到页面（500）；也不行把 ``"200"`` 这种字符串
    直接交给 ``core.validate_target``——它会因为"不是 int"报错。所以在这里收敛成
    ``int | None``，失败时给出与 core **逐字相同**的中文提示。

    另接受 ``any`` / ``link`` / ``链路通`` → ``ANY_HTTP_STATUS``（0，任意响应即链路通）。
    """
    text = (raw or "").strip()
    if text == "":
        return None, ""
    if text.lower() in ("any", "link", "链路通"):
        return core_models.ANY_HTTP_STATUS, ""
    try:
        return int(text), ""
    except ValueError:
        return None, "期望状态码必须是 100~599 的整数"


def _parse_timeout(raw: str) -> tuple[float | None, str]:
    """超时秒数：留空 = core 默认 5 秒；非数字 / 非有限值 → 中文错误（数值范围由 core 校验）。"""
    text = (raw or "").strip()
    if text == "":
        return DEFAULT_TIMEOUT_SECONDS, ""
    try:
        value = float(text)
    except ValueError:
        return None, "超时时间必须大于 0 秒"
    if not math.isfinite(value):
        return None, "超时时间必须大于 0 秒"
    return value, ""


def _fields_from_form(raw: dict) -> tuple[NewTarget | None, str]:
    """把表单原值收口成一个 ``NewTarget``（Task 6 偏差记录第 1 条：新增/编辑共用）。

    返回 ``(item, error)``；``error`` 非空时 ``item is None``，调用方 **200 重渲染 + 回填**。
    ``core.validate_target`` 的规则（URL scheme、100~599、超时 > 0）仍由 DAO 复用，这里只处理
    "表单字符串 → 类型"这一层，避免出现第二套业务规则。
    """
    expected_status, expected_error = _parse_expected_status(raw.get("expected_status", ""))
    timeout_seconds, timeout_error = _parse_timeout(raw.get("timeout_seconds", ""))
    error = expected_error or timeout_error
    if error:
        return None, error
    return (
        NewTarget(
            name=str(raw.get("name", "")).strip(),
            url=str(raw.get("url", "")).strip(),
            expected_status=expected_status,
            timeout_seconds=timeout_seconds,
            skip_verify=_checked(raw.get("skip_verify", "")),
            enabled=_checked(raw.get("enabled", "")),
            note=str(raw.get("note", "")),
        ),
        "",
    )


def _expected_form_value(expected_status: int | None) -> str:
    """把库里的判定口径回填成表单字符串：NULL→空（任意 2xx）、0→``any``、其余→原码。"""
    if expected_status is None:
        return ""
    if expected_status == core_models.ANY_HTTP_STATUS:
        return "any"
    return str(expected_status)


def _form_values(raw: dict | None, target: HttpTarget | None) -> dict:
    """表单回填值。三种来源的优先级：用户刚提交的原值 > 现有行 > 新建默认值。

    新建默认与 ``core.models.Target`` 一致：``skip_verify=True``（内网/自签名场景，表单**默认勾选**）、
    ``enabled=True``、超时 5 秒。
    """
    if raw is not None:
        # 校验失败的重渲染：**原样回填用户输入**（复选框按提交状态；没勾 = 字段缺席 = 空串）
        return {
            "name": raw.get("name", ""),
            "url": raw.get("url", ""),
            "expected_status": raw.get("expected_status", ""),
            "timeout_seconds": raw.get("timeout_seconds", ""),
            "skip_verify": _checked(raw.get("skip_verify", "")),
            "enabled": _checked(raw.get("enabled", "")),
            "note": raw.get("note", ""),
        }
    if target is not None:
        return {
            "name": target.name,
            "url": target.url,
            "expected_status": _expected_form_value(target.expected_status),
            "timeout_seconds": f"{target.timeout_seconds:g}",
            "skip_verify": target.skip_verify,
            "enabled": target.enabled,
            "note": target.note,
        }
    return {
        "name": "",
        "url": "",
        "expected_status": "",
        "timeout_seconds": f"{DEFAULT_TIMEOUT_SECONDS:g}",
        "skip_verify": True,
        "enabled": True,
        "note": "",
    }


# ---------- 列表 ----------


def _row(target: HttpTarget) -> dict:
    """表格一行的展示数据（``expected_status=None`` → 固定文案「任意 2xx」）。"""
    return {
        "id": target.id,
        "name": target.name,
        "system": target.system,
        "url": target.url,
        "expected_label": (
            ANY_STATUS_LABEL if target.expected_status is None
            else LINK_MODE_LABEL if target.expected_status == core_models.ANY_HTTP_STATUS
            else str(target.expected_status)
        ),
        "timeout_label": f"{target.timeout_seconds:g}",
        "skip_verify": target.skip_verify,
        "enabled": target.enabled,
    }


def _batch_message(batch: str, hits: str) -> str:
    """``?batch=<op>&hits=<n>`` → 页面提示。op 不在闭集合里就静默忽略（不反射自由文本）。"""
    label = _BATCH_ACTIONS.get(batch or "")
    if not label:
        return ""
    try:
        count = int(hits)
    except (TypeError, ValueError):
        return ""
    if count <= 0:
        if batch in ("link_on", "link_off"):
            return "没有命中任何行（判定口径未变）"
        return f"{label} 0 条检查项（没有命中任何行）"
    if batch in ("link_on", "link_off"):
        verb = "切为链路通口径" if batch == "link_on" else "切回 2xx 口径"
        return f"已将 {count} 条检查项{verb}"
    return f"{label} {count} 条检查项"


def _list_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project: Project,
    *,
    error: str = "",
    batch: str = "",
    hits: str = "",
):
    """列表页：首次渲染、批量成功后的回跳、以及"渲染时的错误"共用同一上下文。

    分组用 ``itertools.groupby``（输入已由 DAO 按 ``system, name`` 排好）；分组键**直接取**
    ``target.system``，不重算 ``system_of(name)``。
    """
    targets = targets_dao.list_for_project(scope, conn, project.slug)
    groups = [
        {"system": system, "rows": [_row(target) for target in items]}
        for system, items in itertools.groupby(targets, key=lambda target: target.system)
    ]
    return render(
        request,
        "project_targets.html",
        active="projects",
        project=project,
        groups=groups,
        total=len(targets),
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=_batch_message(batch, hits),
    )


def _form_page(
    request: Request,
    project: Project,
    *,
    mode: str,
    target: HttpTarget | None = None,
    raw: dict | None = None,
    error: str = "",
    test: dict | None = None,
):
    """新建 / 编辑共用 ``target_form.html``（``mode`` 决定标题与提交地址）。

    ``test`` 是「测试连通性」按钮的结果横幅数据（``_describe_target_test`` 的返回值）；
    只影响本次渲染，不落库。
    """
    return render(
        request,
        "target_form.html",
        active="projects",
        project=project,
        mode=mode,
        target=target,
        values=_form_values(raw, target),
        error=error,
        test=test,
    )


def _targets_of(project_id: str) -> str:
    return f"/projects/{project_id}/targets"


# ---------- 列表 / 新建 ----------


@router.get("/projects/{project_id}/targets", dependencies=_REQUIRE_VIEW)
def targets_page(
    request: Request,
    project_id: str,
    batch: str = "",
    hits: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """检查项列表（``VIEW_REPORTS``）：按 ``system`` 分组、组内按 ``name``。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _list_page(request, conn, scope, project, batch=batch, hits=hits)


@router.get("/projects/{project_id}/targets/new", dependencies=_REQUIRE_EDIT)
def new_target_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建表单（``EDIT_PROJECT``）。计划的路由表只列了 POST（新增），但页面要点要求
    "表单字段与 ``core.models.Target`` 一一对应"，所以表单单独一页；把新建表单塞进
    ``VIEW_REPORTS`` 的列表页会让只读访客看到编辑表单（体验层误导）。见偏差记录。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _form_page(request, project, mode="create")


@router.post("/projects/{project_id}/targets", dependencies=_REQUIRE_EDIT)
def create_target(
    request: Request,
    project_id: str,
    name: str = Form(""),
    url: str = Form(""),
    expected_status: str = Form(""),
    timeout_seconds: str = Form(""),
    skip_verify: str = Form(""),
    enabled: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增（``EDIT_PROJECT``）：校验失败 **200** 重渲染 + 回填；成功 303 回列表。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    raw = {
        "name": name,
        "url": url,
        "expected_status": expected_status,
        "timeout_seconds": timeout_seconds,
        "skip_verify": skip_verify,
        "enabled": enabled,
        "note": note,
    }
    item, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode="create", raw=raw, error=error)
    assert item is not None  # error 为空时 item 一定存在（_fields_from_form 的契约）

    try:
        created = targets_dao.create(
            scope,
            conn,
            project_id,
            name=item.name,
            url=item.url,
            expected_status=item.expected_status,
            timeout_seconds=item.timeout_seconds,
            skip_verify=item.skip_verify,
            enabled=item.enabled,
            note=item.note,
        )
    except (targets_dao.ValidationError, targets_dao.DuplicateNameError) as exc:
        # 中文、可操作；原值回填，别把表单清空
        return _form_page(request, project, mode="create", raw=raw, error=str(exc))

    audit_dao.record(
        conn,
        action="create_target",
        user_id=user.id,
        object_type="target",
        object_id=created.id,
        project_id=project_id,
        # 只记结构事实（名称 + 派生出的分组），不放 URL / 备注
        detail={"name": created.name, "system": created.system},
        ip=deps.client_ip(request),
    )
    return _redirect(request, _targets_of(project_id))


# ---------- 连通性测试（不落库、不记审计） ----------


def _describe_target_test(check: core_models.TargetCheck) -> dict:
    """``TargetCheck`` → 模板横幅数据 ``{"ok", "title", "lines"}``。

    成功行拼装关键事实（状态码 / 耗时 / DNS / 证书有效期）；失败时 core 的
    ``messages`` 已是中文，原样上屏。判定口径**全部**来自 ``core_checkers.check_target``
    （与巡检轮次同一份实现），本函数只做展示拼装。
    """
    if check.verdict == "ok":
        lines: list[str] = []
        if check.http_status is not None:
            elapsed = (
                f"，耗时 {check.elapsed_ms:.0f} ms"
                if check.elapsed_ms is not None else ""
            )
            lines.append(f"HTTP 状态码 {check.http_status}{elapsed}")
        if check.dns_ips:
            lines.append("DNS 解析成功：" + "、".join(check.dns_ips))
        if check.cert_not_after:
            left = (
                f"（剩余 {int(check.cert_days_left)} 天）"
                if check.cert_days_left is not None else ""
            )
            lines.append(f"证书有效期至 {check.cert_not_after}{left}")
        return {"ok": True, "title": "连通性测试成功", "lines": lines or ["目标可达"]}
    return {
        "ok": False,
        "title": "连通性测试失败",
        "lines": list(check.messages) or ["原因未知"],
    }


@router.post("/projects/{project_id}/targets/test", dependencies=_REQUIRE_EDIT)
def test_target(
    request: Request,
    project_id: str,
    target_id: str = Form(""),
    name: str = Form(""),
    url: str = Form(""),
    expected_status: str = Form(""),
    timeout_seconds: str = Form(""),
    skip_verify: str = Form(""),
    enabled: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """按**当前表单内容**做一次真实探测（``EDIT_PROJECT``）：不落库、不记审计。

    新建页与编辑页共用（表单的隐藏 ``target_id`` 非空 = 编辑页）。行只用来确认
    "这一行确实存在且属于本项目"（不存在 → 与既有口径一致 404），**不会被读取回填**——
    探测永远按表单输入的值来，保证"测的就是将要保存的"。

    反馈方向与 webhook/smtp 测试一致：结果（无论成败）都 **200 原地重渲染表单页**
    + 结果横幅 + 回填，不 303、不 500。判定口径是 ``check_target(max_attempts=1)``
    （巡检是 3 次重试 + 5s 间隔，交互按钮等不起）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    record: HttpTarget | None = None
    if target_id:
        record = targets_dao.get(scope, conn, project_id, target_id)
        if record is None:
            return _not_found(request)
    mode = "edit" if record is not None else "create"

    raw = {
        "name": name,
        "url": url,
        "expected_status": expected_status,
        "timeout_seconds": timeout_seconds,
        "skip_verify": skip_verify,
        "enabled": enabled,
        "note": note,
    }
    item, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode=mode, target=record, raw=raw, error=error)
    assert item is not None  # error 为空时 item 一定存在（_fields_from_form 的契约）

    # 只拦「会让探测本身出 500 / 无意义」的两条（文案与 core 校验逐字一致）；
    # 名称不拦——测试不落库，URL scheme 等业务规则由 check_target 自身的中文消息兜底。
    if not item.url:
        return _form_page(
            request, project, mode=mode, target=record, raw=raw,
            error="URL 不能为空，请填写以 http:// 或 https:// 开头的完整地址",
        )
    if item.timeout_seconds <= 0:
        return _form_page(
            request, project, mode=mode, target=record, raw=raw,
            error="超时时间必须大于 0 秒",
        )

    probe = core_models.Target(
        name=item.name or "连通性测试",
        url=item.url,
        expected_status=item.expected_status,
        timeout_seconds=item.timeout_seconds,
        skip_verify=item.skip_verify,
        enabled=item.enabled,
        note=item.note,
    )
    check = core_checkers.check_target(probe, max_attempts=1)
    return _form_page(
        request, project, mode=mode, target=record, raw=raw,
        test=_describe_target_test(check),
    )


# ---------- 编辑 ----------


@router.get("/projects/{project_id}/targets/{target_id}/edit", dependencies=_REQUIRE_EDIT)
def edit_target_page(
    request: Request,
    project_id: str,
    target_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑表单（``EDIT_PROJECT``）；跨项目的 ``target_id`` → 同一个 404 页。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = targets_dao.get(scope, conn, project_id, target_id)
    if target is None:
        return _not_found(request)
    return _form_page(request, project, mode="edit", target=target)


@router.post("/projects/{project_id}/targets/{target_id}/edit", dependencies=_REQUIRE_EDIT)
def update_target(
    request: Request,
    project_id: str,
    target_id: str,
    name: str = Form(""),
    url: str = Form(""),
    expected_status: str = Form(""),
    timeout_seconds: str = Form(""),
    skip_verify: str = Form(""),
    enabled: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存（``EDIT_PROJECT``）：整行覆盖，``id`` / ``created_at`` 不变。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = targets_dao.get(scope, conn, project_id, target_id)
    if target is None:
        return _not_found(request)

    raw = {
        "name": name,
        "url": url,
        "expected_status": expected_status,
        "timeout_seconds": timeout_seconds,
        "skip_verify": skip_verify,
        "enabled": enabled,
        "note": note,
    }
    item, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode="edit", target=target, raw=raw, error=error)
    assert item is not None

    try:
        updated = targets_dao.update(
            scope,
            conn,
            project_id,
            target_id,
            name=item.name,
            url=item.url,
            expected_status=item.expected_status,
            timeout_seconds=item.timeout_seconds,
            skip_verify=item.skip_verify,
            enabled=item.enabled,
            note=item.note,
        )
    except targets_dao.TargetNotFoundError:
        # TOCTOU：取行之后、写之前被删（或并发越权）→ 与"不存在"同一个 404
        return _not_found(request)
    except (targets_dao.ValidationError, targets_dao.DuplicateNameError) as exc:
        return _form_page(request, project, mode="edit", target=target, raw=raw, error=str(exc))

    tracked = ("name", "url", "expected_status", "timeout_seconds", "skip_verify", "enabled", "note")
    before = tuple(getattr(target, field) for field in tracked)
    after = tuple(getattr(updated, field) for field in tracked)
    changed = [field for field, old, new in zip(tracked, before, after) if old != new]
    audit_dao.record(
        conn,
        action="update_target",
        user_id=user.id,
        object_type="target",
        object_id=target_id,
        project_id=project_id,
        # **只记改了哪些字段名**，不记值（URL / 备注永不进审计）
        detail={"changed": changed},
        ip=deps.client_ip(request),
    )
    return _redirect(request, _targets_of(project_id))


# ---------- 删除 ----------


@router.post("/projects/{project_id}/targets/{target_id}/delete", dependencies=_REQUIRE_EDIT)
def delete_target(
    request: Request,
    project_id: str,
    target_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除一条（``EDIT_PROJECT``）；跨项目 / 不存在 → 404，且不碰任何行。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = targets_dao.get(scope, conn, project_id, target_id)
    if target is None:
        return _not_found(request)
    if not targets_dao.delete(scope, conn, project_id, target_id):
        return _not_found(request)

    audit_dao.record(
        conn,
        action="delete_target",
        user_id=user.id,
        object_type="target",
        object_id=target_id,
        project_id=project_id,
        detail={"name": target.name},
        ip=deps.client_ip(request),
    )
    return _redirect(request, _targets_of(project_id))


# ---------- 批量 ----------


@router.post("/projects/{project_id}/targets/batch", dependencies=_REQUIRE_EDIT)
def batch_targets(
    request: Request,
    project_id: str,
    op: str = Form(""),
    target_id: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """批量启用 / 停用 / 删除（``EDIT_PROJECT``）；命中数用 ``?batch=<op>&hits=<n>`` 回列表提示。

    ``op`` 是**闭集合**：未知值 → 200 中文提示，不猜、也不把未知文本反射回页面。
    一个都没勾（``hits=0``）不是错误——照常回列表提示"没有命中任何行"。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    if op not in _BATCH_ACTIONS:
        return _list_page(request, conn, scope, project, error="未知的批量操作")

    ids = [value for value in target_id if value]
    if op == "delete":
        hits = targets_dao.delete_many(scope, conn, project_id, ids)
    elif op in ("link_on", "link_off"):
        hits = targets_dao.set_link_mode_many(
            scope, conn, project_id, ids, link_mode=(op == "link_on")
        )
    else:
        hits = targets_dao.set_enabled_many(
            scope, conn, project_id, ids, enabled=(op == "enable")
        )
    audit_dao.record(
        conn,
        action="batch_targets",
        user_id=user.id,
        object_type="target",
        object_id="",  # 批量没有单一对象；明细在 detail
        project_id=project_id,
        detail={"op": op, "hits": hits},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_targets_of(project_id)}?batch={op}&hits={hits}")
