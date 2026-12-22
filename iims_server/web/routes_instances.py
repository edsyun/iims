# iims_server/web/routes_instances.py
"""数据库巡检页面：`/projects/{project_id}/instances`（列表 + 增改删 + 批量）。

**权限（Task 12 表，与 Task 11 同形）**

| 动作 | 能力 |
| --- | --- |
| 看列表 | ``require_project(VIEW_REPORTS)`` |
| 新建 / 编辑 / 删除 / 批量 | ``require_project(EDIT_PROJECT)`` |

路径参数逐字写作 ``project_id``（值 = 项目 slug）：``deps.require_project`` 只从
``request.path_params`` 取这个名字，写错会响亮失败 500（Task 9 的硬约束）。

**密码（本任务的硬边界，规格 §8.4 / §A 第 6 条）**

1. **明文与密文都永不回显**：列表页只显示三态文案；表单页也只把 ``{"id": …}`` 递进模板
   （``password_enc`` 与 ``DbInstance`` 本体**从不进任何模板上下文**），表单的密码框
   ``value=""``。校验失败的 200 重渲染同样不回填口令。
2. **三条输入语义**（``_password_from_form``）：
   - 勾「清空密码」→ ``""``（**显式清空优先**：勾选时忽略输入框，与 Task 10 的项目 webhook
     表单同款）；
   - 未勾且输入是**精确的空串** ``""`` → 编辑传 ``None``（DAO 层"不修改"，密文逐字节不变）／
     新建传 ``""``（不设置）；
   - 否则**原样**交给 ``secretstore.encrypt_secret``。
3. ⚠️ **绝不 ``.strip()` 口令**：空白是合法口令字符。本模块对 ``name`` / ``host`` / ``kind``
   做 strip（标识符，首尾空白无意义），对 ``password`` / ``username`` / ``database`` / ``note``
   **不做任何加工**。``" "`` 必须落成密文，不能被当成"清空"。
4. 密钥文件缺失/不可读时：**读**（列表）降级为「不可读（密钥问题）」+ 200；**写**非空口令时
   返回 200 中文错误（**绝不**退化成写空串，把"加密失败"伪装成"用户没设置"）。

**三态文案。** ``ok=True`` → 「已设置」；``ok=False`` 时才比 ``secretstore`` 的原因常量：
``NOT_SET`` → 「未设置」，``KEY_UNREADABLE`` / ``DECRYPT_FAILED`` → 「不可读（密钥问题）」。
⚠️ **必须先判 ``ok`` 再判原因**——顺序反了的话，一个恰好等于常量文案的**真口令**
（用户真的把密码设成 ``"未设置"``）会被显示成「未设置」（Task 4 评审 F4 点名的缺陷）。

**状态码口径**（与 ``routes_projects`` / ``routes_targets`` 一致）：CSRF **400**；表单校验
失败 **200** 原地重渲染 + 中文 error + **回填用户输入**（口令除外）；成功 **303**。
无能力 / 越权 / 项目不存在 / ``instance_id`` 不属于本 ``project_id`` **一律 404**，
且与 404 页字节一致（无存在性 oracle）。批量成功用 ``?batch=<op>&hits=<n>`` 回列表页。

**审计**：``create_instance`` / ``update_instance`` / ``delete_instance`` / ``batch_instances``；
``detail`` **绝不放密码，也不放密文**，只记 ``password_changed: true/false``、改动的字段名、
``op`` / ``hits`` 这些结构事实。``object_type="instance"``，``object_id`` = 单条的
``instance_id``（批量没有单一对象 ⇒ 空串）。

**模板**：确认文案一律**固定中文**，绝不把名称插进 ``on*`` 内联 JS 字符串——
那是 Task 10 评审实测复现过的"存储型 XSS → 超管提权"（实例名称同样是自由文本）。
"""

from __future__ import annotations

import itertools
import math
import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from iims_server.core import db_checkers as core_db_checkers
from iims_server.core import db_models as core_db_models
from iims_server.core.config import DB_DEFAULT_PORTS
from iims_server.core.slow_audit_view import RANGES as SLOW_SQL_RANGES

from .. import rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import instances as instances_dao
from ..dao import projects as projects_dao
from ..dao import settings as settings_dao
from ..dao.scope import Scope
from ..models import DbInstance, Project, User
from . import deps
from .rendering import render

__all__ = [
    "router",
    "PASSWORD_SET_LABEL",
    "PASSWORD_NOT_SET_LABEL",
    "PASSWORD_UNREADABLE_LABEL",
    "DEFAULT_TIMEOUT_SECONDS",
]

router = APIRouter()

#: 列表的读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 增 / 改 / 删 / 批量的门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

#: 超时留空的兜底，与 ``core.db_models.DbInstance.timeout_seconds`` 的默认一致。
DEFAULT_TIMEOUT_SECONDS = 5.0

#: 页面三态文案（**唯一来源**：模板只拿到算好的文案，测试 import 它比对）。
PASSWORD_SET_LABEL = "已设置"
PASSWORD_NOT_SET_LABEL = "未设置"
PASSWORD_UNREADABLE_LABEL = "不可读（密钥问题）"

#: ``decrypt_or_reason`` 的中文原因 → 页面文案。**只在 ``ok=False`` 时查这张表**。
#: ``KEY_UNREADABLE`` 与 ``DECRYPT_FAILED`` 在页面上是同一态（计划 Task 12 的三态文案）；
#: 两者的区分保留在 ``decrypt_or_reason`` 的返回值里（诊断用）。
_PASSWORD_REASON_LABELS = {
    secretstore.NOT_SET: PASSWORD_NOT_SET_LABEL,
    secretstore.KEY_UNREADABLE: PASSWORD_UNREADABLE_LABEL,
    secretstore.DECRYPT_FAILED: PASSWORD_UNREADABLE_LABEL,
}

#: 批量操作 ``op`` → 页面提示动词。**闭集合**：不在表里的 op 一律 200 中文报错。
_BATCH_ACTIONS = {"enable": "已启用", "disable": "已停用", "delete": "已删除"}

#: 密钥不可读却要写**非空**口令时的中文错误（写空串会把"加密失败"伪装成"没设置"）。
_KEY_UNREADABLE_ERROR = "密钥不可读，无法保存密码（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"


# ---------- 公共小件（与 routes_targets 同形） ----------


def _redirect(request: Request, path: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET，避免刷新重复提交）。"""
    return RedirectResponse(deps.context_url(request, path), status_code=303)


def _checked(raw: str) -> bool:
    """复选框是否勾选：模板送 ``value="1"``，没勾时浏览器根本不发这个字段（空串）。"""
    return raw.strip() == "1"


def _not_found(request: Request):
    """渲染与 ``app`` 的 ``PermissionError`` 处理器**完全相同**的 404 页。

    越权（依赖抛 ``PermissionError``）与"这一行不存在"必须是同一张页：差别本身就是
    一个存在性 oracle。刻意不用 ``HTTPException(404)``——那会返回框架 JSON，字节不同。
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


def _instances_of(project_id: str) -> str:
    return f"/projects/{project_id}/instances"


# ---------- 三态 ----------


def _password_label(instance: DbInstance, project_slug: str) -> str:
    """一行的密码三态文案。⚠️ **先判 ``ok``、再判原因**（见模块 docstring 第 2 条）。

    明文只在这个函数的局部变量里出现，**绝不返回给模板**——只返回固定文案。
    """
    ok, value_or_reason = secretstore.decrypt_or_reason(
        instance.password_enc,
        # 密钥**按调用时**读文件（不用 app.state.master_key）：后者在进程启动后就与磁盘脱钩，
        # 删掉密钥文件也照样"解得开"，与"不可读就如实降级"矛盾（Task 10 同款决定）。
        secretstore.load_master_key(),
        record_id=instance.id,
        project_id=project_slug,
    )
    if ok:
        # 真口令恰好等于原因常量文案时，也必须显示"已设置"（规格点名的缺陷）
        return PASSWORD_SET_LABEL
    return _PASSWORD_REASON_LABELS.get(value_or_reason, value_or_reason)


# ---------- 表单 ⇄ 领域对象 ----------


def _parse_port(raw: str) -> tuple[int | None, str]:
    """``port`` 表单值：**留空 = None**（交给 DAO 按 kind 取 ``DB_DEFAULT_PORTS``）；否则整数。

    非数字不能让 ``int()`` 的 ``ValueError`` 冒到页面（500），也不把 ``"nan"`` / ``"inf"``
    这类 ``int()`` 解不了的值放进去。范围（1~65535）由 core 校验，这里只做"字符串 → 类型"。
    """
    text = (raw or "").strip()
    if text == "":
        return None, ""
    try:
        return int(text), ""
    except ValueError:
        return None, "端口必须是 1~65535 的整数"


def _parse_timeout(raw: str) -> tuple[float | None, str]:
    """超时秒数：留空 = core 默认 5 秒；非数字 / **非有限值** → 中文错误（范围由 core 校验）。

    ``float("nan")`` 能解析成功，而 ``core.validate_instance`` 的 ``timeout <= 0`` 对 nan 判
    False **会放行**；随后 Python ``sqlite3`` 把 NaN 存成 NULL、撞 ``timeout_seconds REAL NOT NULL``
    ⇒ 500。``inf`` 则会被 SQLite 的 REAL 收下、静默写进一个无意义的无穷超时（Task 11 评审 I-1
    的同一机理）。所以非有限值必须在本层收口。
    """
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


def _fields_from_form(raw: dict) -> tuple[dict | None, str]:
    """把表单原值收口成 DAO 的**非密码**字段（新增 / 编辑共用）。

    返回 ``(fields, error)``；``error`` 非空时 ``fields is None``，调用方 **200 重渲染 + 回填**。
    ``core.db_models.validate_instance`` 的业务规则（kind / 主机 / 端口范围 / 超时）仍由 DAO
    复用，这里只处理"表单字符串 → 类型"这一层，避免出现第二套规则。
    """
    port, port_error = _parse_port(raw.get("port", ""))
    timeout_seconds, timeout_error = _parse_timeout(raw.get("timeout_seconds", ""))
    error = port_error or timeout_error
    if error:
        return None, error
    return (
        {
            # 标识符可以 strip；口令 / 用户名 / 库名 / 备注**绝不**在这里加工
            "name": str(raw.get("name", "")).strip(),
            "kind": str(raw.get("kind", "")).strip(),
            "host": str(raw.get("host", "")).strip(),
            "port": port,
            "username": str(raw.get("username", "")),
            "database": str(raw.get("database", "")),
            "timeout_seconds": timeout_seconds,
            "enabled": _checked(raw.get("enabled", "")),
            "note": str(raw.get("note", "")),
        },
        "",
    )


def _password_from_form(raw: dict, *, mode: str) -> str | None:
    """口令的最终值（**绝不 strip**）；``None`` = DAO 层的"不修改"。

    - 勾「清空密码」→ ``""``（显式清空优先，忽略输入框）；
    - 未勾且输入是**精确的空串** → 编辑 ``None``（不修改）／新建 ``""``（不设置）；
    - 否则**原样**返回（含 ``" "`` 这种全空白口令）。
    """
    if _checked(raw.get("clear_password", "")):
        return ""
    password = str(raw.get("password", ""))
    if password == "":
        return "" if mode == "create" else None
    return password


def _form_values(raw: dict | None, instance: DbInstance | None) -> dict:
    """表单回填值。优先级：用户刚提交的原值 > 现有行 > 新建默认值。

    ⚠️ **口令永不回填**（三种来源都不含 ``password``）。新建默认与 core 一致：
    ``enabled=True``；``port`` 留空（服务端按 kind 兜底）。
    """
    if raw is not None:
        return {
            "name": raw.get("name", ""),
            "kind": raw.get("kind", ""),
            "host": raw.get("host", ""),
            "port": raw.get("port", ""),
            "username": raw.get("username", ""),
            "database": raw.get("database", ""),
            "timeout_seconds": raw.get("timeout_seconds", ""),
            "enabled": _checked(raw.get("enabled", "")),
            "note": raw.get("note", ""),
            "clear_password": _checked(raw.get("clear_password", "")),
        }
    if instance is not None:
        return {
            "name": instance.name,
            "kind": instance.kind,
            "host": instance.host,
            "port": str(instance.port),
            "username": instance.username,
            "database": instance.database,
            "timeout_seconds": f"{instance.timeout_seconds:g}",
            "enabled": instance.enabled,
            "note": instance.note,
            "clear_password": False,
        }
    return {
        "name": "",
        "kind": core_db_models.SUPPORTED_KINDS[0],
        "host": "",
        "port": "",
        "username": "",
        "database": "",
        "timeout_seconds": f"{DEFAULT_TIMEOUT_SECONDS:g}",
        "enabled": True,
        "note": "",
        "clear_password": False,
    }


# ---------- 列表 ----------


def _row(instance: DbInstance, project_slug: str) -> dict:
    """表格一行的展示数据（**不含任何密码材料**：只有算好的三态文案）。"""
    return {
        "id": instance.id,
        "name": instance.name,
        "system": instance.system,
        "kind": instance.kind,
        "kind_label": core_db_models.KIND_LABELS.get(instance.kind, instance.kind),
        "host": instance.host,
        "port": instance.port,
        "username": instance.username,
        "database": instance.database,
        "password_label": _password_label(instance, project_slug),
        "enabled": instance.enabled,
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
        return f"{label} 0 个数据库巡检（没有命中任何行）"
    return f"{label} {count} 个数据库巡检"


def _list_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project: Project,
    *,
    error: str = "",
    batch: str = "",
    hits: str = "",
    window: str = "",
):
    """列表页：首次渲染、批量成功后的回跳、以及"渲染时的错误"共用同一上下文。

    分组用 ``itertools.groupby``（输入已由 DAO 按 ``system, name`` 排好）；分组键**直接取**
    ``instance.system``，不重算 ``system_of(name)``（否则库里被人工改过的值会与数据行分叉）。
    """
    instances = instances_dao.list_for_project(scope, conn, project.slug)
    groups = [
        {"system": system, "rows": [_row(item, project.slug) for item in items]}
        for system, items in itertools.groupby(instances, key=lambda item: item.system)
    ]
    # 慢 SQL 分析窗口（全局 app_setting，现读）：选项数据源 = core RANGES（闭集）
    window_options = [(key, label) for key, (_days, label) in SLOW_SQL_RANGES.items()]
    # 库值理论上可能是手改的未知键 → 标签回落原值，绝不让页面 500
    current_window = settings_dao.get(conn, "slow_sql_window")
    current_window_label = SLOW_SQL_RANGES.get(current_window, (0, current_window))[1]
    # 窗口保存结果提示（303 回跳携带）：saved = 成功，bad = 非法值被闭集校验拦下
    window_notice = ""
    if window == "saved":
        window_notice = "已保存慢 SQL 分析窗口设置（对所有项目生效）。"
    msg = _batch_message(batch, hits)
    if window == "saved" and not msg:
        msg = window_notice
    if window == "bad":
        error = error or "无效的慢 SQL 分析窗口值（合法值：今天 / 近 7 天 / 近 30 天）"
    return render(
        request,
        "project_instances.html",
        active="projects",
        project=project,
        groups=groups,
        total=len(instances),
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=msg,
        window_options=window_options,
        current_window=current_window,
        current_window_label=current_window_label,
    )


def _form_page(
    request: Request,
    project: Project,
    *,
    mode: str,
    record: DbInstance | None = None,
    raw: dict | None = None,
    error: str = "",
    test: dict | None = None,
):
    """新建 / 编辑共用 ``instance_form.html``（``mode`` 决定标题与提交地址）。

    ⚠️ 递给模板的 ``instance`` **只有 ``id``**（一个小 dict，Jinja 的 ``instance.id``
    走属性失败后的取值回退）。**绝不**把 ``DbInstance`` 本体递进模板上下文——它带
    ``password_enc``，一旦哪天模板顺手渲染一个新字段，密文就漏到响应体里（模块 docstring
    第 1 条"密文从不进模板上下文"因此对列表页与表单页**同时**成立）。

    ``test`` 是「测试连通性」按钮的结果横幅数据（``_describe_instance_test`` 的返回值）；
    只影响本次渲染，不落库。
    """
    kinds = [(kind, core_db_models.KIND_LABELS.get(kind, kind)) for kind in core_db_models.SUPPORTED_KINDS]
    return render(
        request,
        "instance_form.html",
        active="projects",
        project=project,
        mode=mode,
        instance={"id": record.id} if record is not None else {"id": ""},
        values=_form_values(raw, record),
        kinds=kinds,
        kind_values=[kind for kind, _ in kinds],
        error=error,
        test=test,
    )


def _raw_from_form(**fields) -> dict:
    return dict(fields)


def _master_key(password_value: str | None) -> bytes | None:
    """写口令所需的密钥：**按调用时**读文件；没有非空口令要写时返回 ``None``（用不到）。

    返回 ``None`` 有两种含义（调用方靠 ``password_value`` 区分）：没有密钥要读（口令为空），
    或密钥文件不可读。调用方在"要写非空口令"时把 ``None`` 当成"不可读"处理。
    """
    if not password_value:
        return None
    return secretstore.load_master_key()


# ---------- 列表 / 新建 ----------


@router.get("/projects/{project_id}/instances", dependencies=_REQUIRE_VIEW)
def instances_page(
    request: Request,
    project_id: str,
    batch: str = "",
    hits: str = "",
    window: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """实例列表（``VIEW_REPORTS``）：按 ``system`` 分组、组内按 ``name``。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _list_page(request, conn, scope, project, batch=batch, hits=hits,
                      window=window)


@router.get("/projects/{project_id}/instances/new", dependencies=_REQUIRE_EDIT)
def new_instance_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建表单（``EDIT_PROJECT``）。表单单独一页，不把编辑表单渲染在 ``VIEW_REPORTS`` 的
    列表页上（与 Task 11 同款，见其偏差记录第 1 条）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _form_page(request, project, mode="create")


@router.post("/projects/{project_id}/instances", dependencies=_REQUIRE_EDIT)
def create_instance(
    request: Request,
    project_id: str,
    name: str = Form(""),
    kind: str = Form(""),
    host: str = Form(""),
    port: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    database: str = Form(""),
    timeout_seconds: str = Form(""),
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

    raw = _raw_from_form(
        name=name,
        kind=kind,
        host=host,
        port=port,
        username=username,
        password=password,
        database=database,
        timeout_seconds=timeout_seconds,
        enabled=enabled,
        note=note,
        # ⚠️ 新建路径**不接受也不渲染**「清空密码」（``create_instance`` 没有 ``clear_password``
        # 形参，FastAPI 会忽略表单里多出来的这个字段）。这里恒填 ``""`` 只是让
        # ``_form_values`` / ``_password_from_form`` 的输入形状与编辑路径一致；
        # 手工提交 ``clear_password=1`` **被忽略**，落库的是输入框里的口令
        # （新建语义下空串 = 不设置）。订正见本计划偏差记录第 4 条。
        clear_password="",
    )
    fields, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode="create", raw=raw, error=error)
    assert fields is not None  # error 为空时 fields 一定存在（_fields_from_form 的契约）

    password_value = _password_from_form(raw, mode="create")
    master_key = _master_key(password_value)
    if password_value and master_key is None:
        return _form_page(request, project, mode="create", raw=raw, error=_KEY_UNREADABLE_ERROR)

    try:
        created = instances_dao.create(
            scope,
            conn,
            project_id,
            password=password_value or "",
            master_key=master_key or b"",
            **fields,
        )
    except (instances_dao.ValidationError, instances_dao.DuplicateNameError) as exc:
        # 中文、可操作；原值回填，别把表单清空（口令不回填）
        return _form_page(request, project, mode="create", raw=raw, error=str(exc))
    except projects_dao.ProjectNotFoundError:
        # 取项目之后、写之前被并发删除 → 与"不存在"同一个 404
        return _not_found(request)

    audit_dao.record(
        conn,
        action="create_instance",
        user_id=user.id,
        object_type="instance",
        object_id=created.id,
        project_id=project_id,
        # 只记结构事实：名称 + 派生分组 + **是否设置了口令**（布尔），绝不放密码/密文
        detail={
            "name": created.name,
            "system": created.system,
            "password_changed": created.password_enc != "",
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, _instances_of(project_id))


# ---------- 连通性测试（不落库、不记审计） ----------


def _describe_instance_test(result: core_db_checkers.DbConnectivityResult) -> dict:
    """``DbConnectivityResult`` → 模板横幅数据 ``{"ok", "title", "lines"}``。

    成功行带服务器版本（可得时）与耗时；失败时 core 的 ``messages`` 已是中文，原样上屏。
    判定口径**全部**来自 ``core_db_checkers.check_db_connectivity``（只连不采的轻量探测，
    与巡检共用同一份连接 / 错误描述实现），本函数只做展示拼装。
    """
    if result.verdict == "ok":
        line = f"连接成功，耗时 {result.elapsed_ms:.0f} ms"
        if result.version:
            line = f"连接成功，服务器版本 {result.version}，耗时 {result.elapsed_ms:.0f} ms"
        return {"ok": True, "title": "连通性测试成功", "lines": [line]}
    return {
        "ok": False,
        "title": "连通性测试失败",
        "lines": list(result.messages) or ["原因未知"],
    }


@router.post("/projects/{project_id}/instances/test", dependencies=_REQUIRE_EDIT)
def test_instance(
    request: Request,
    project_id: str,
    instance_id: str = Form(""),
    name: str = Form(""),
    kind: str = Form(""),
    host: str = Form(""),
    port: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    clear_password: str = Form(""),
    database: str = Form(""),
    timeout_seconds: str = Form(""),
    enabled: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """按**当前表单内容**做一次真实连库（``EDIT_PROJECT``）：不落库、不记审计。

    新建页与编辑页共用（表单的隐藏 ``instance_id`` 非空 = 编辑页）。行只用来确认
    "这一行确实存在且属于本项目"（不存在 → 与既有口径一致 404），配置**不会被读取回填**——
    探测永远按表单输入的值来，保证"测的就是将要保存的"。

    **测试用口令的取值**（与 ``_password_from_form`` 的三态语义对齐，绝不 strip）：
    - 勾「清空密码」或输入框非空 → 按输入值测（**不落库**）；
    - 输入框空 + 编辑 → 解密**已保存**的口令来测（AAD = ``(行 id, slug)``）；
      「未设置」就按不带口令测（与保存后的实际状态一致）；密钥不可读 / 解不开则
      200 中文报错，提示先在表单里输入口令；
    - 输入框空 + 新建 → 不带口令测。

    反馈方向与 webhook/smtp 测试一致：结果（无论成败）都 **200 原地重渲染表单页**
    + 结果横幅 + 回填（口令不回填），不 303、不 500。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    record: DbInstance | None = None
    if instance_id:
        record = instances_dao.get(scope, conn, project_id, instance_id)
        if record is None:
            return _not_found(request)
    mode = "edit" if record is not None else "create"

    raw = _raw_from_form(
        name=name, kind=kind, host=host, port=port, username=username,
        password=password, database=database, timeout_seconds=timeout_seconds,
        enabled=enabled, note=note,
        # 新建路径没有这个复选框；恒 "" 只为让下游输入形状一致（create_instance 同款）
        clear_password=clear_password,
    )
    fields, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode=mode, record=record, raw=raw, error=error)
    assert fields is not None  # error 为空时 fields 一定存在（_fields_from_form 的契约）

    # 测试用口令：输入框原值优先；编辑留空 = 用已保存的（解密；未设置 = 不带口令测）
    password_value = _password_from_form(raw, mode=mode)
    if mode == "edit" and password_value is None:
        ok, plaintext_or_reason = secretstore.decrypt_or_reason(
            record.password_enc,
            secretstore.load_master_key(),
            record_id=record.id,
            project_id=project.slug,
        )
        if ok:
            password_value = plaintext_or_reason
        elif plaintext_or_reason == secretstore.NOT_SET:
            # 行里本就没存口令：按"不带口令"测（与保存后的实际连接状态一致）
            password_value = ""
        else:
            reason_label = _PASSWORD_REASON_LABELS.get(plaintext_or_reason, plaintext_or_reason)
            return _form_page(
                request, project, mode=mode, record=record, raw=raw,
                error=f"已保存的密码不可读（{reason_label}），"
                      "请在表单里输入密码后再测试，或检查 IIMS_SECRET_KEY_PATH",
            )

    # 只拦「会让探测本身出 500 / 无意义」的三条（文案与 core 校验逐字一致）；
    # 名称 / 类型不在拦截之列——测试不落库，类型不支持由 check_db_connectivity 给中文结论。
    if not fields["host"]:
        return _form_page(
            request, project, mode=mode, record=record, raw=raw,
            error="主机不能为空",
        )
    port_value = (
        fields["port"] if fields["port"] is not None
        else DB_DEFAULT_PORTS.get(fields["kind"], 0)
    )
    if not 1 <= port_value <= 65535:
        return _form_page(
            request, project, mode=mode, record=record, raw=raw,
            error="端口必须是 1~65535 的整数",
        )
    if fields["timeout_seconds"] <= 0:
        return _form_page(
            request, project, mode=mode, record=record, raw=raw,
            error="超时时间必须大于 0 秒",
        )

    probe = core_db_models.DbInstance(
        name=fields["name"] or "连通性测试",
        kind=fields["kind"],
        host=fields["host"],
        port=port_value,
        username=fields["username"],
        password=password_value or "",
        database=fields["database"],
        timeout_seconds=fields["timeout_seconds"],
        enabled=fields["enabled"],
        note=fields["note"],
    )
    result = core_db_checkers.check_db_connectivity(probe)
    return _form_page(
        request, project, mode=mode, record=record, raw=raw,
        test=_describe_instance_test(result),
    )


# ---------- 编辑 ----------


@router.get("/projects/{project_id}/instances/{instance_id}/edit", dependencies=_REQUIRE_EDIT)
def edit_instance_page(
    request: Request,
    project_id: str,
    instance_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑表单（``EDIT_PROJECT``）；跨项目的 ``instance_id`` → 同一个 404 页。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    instance = instances_dao.get(scope, conn, project_id, instance_id)
    if instance is None:
        return _not_found(request)
    return _form_page(request, project, mode="edit", record=instance)


@router.post("/projects/{project_id}/instances/{instance_id}/edit", dependencies=_REQUIRE_EDIT)
def update_instance(
    request: Request,
    project_id: str,
    instance_id: str,
    name: str = Form(""),
    kind: str = Form(""),
    host: str = Form(""),
    port: str = Form(""),
    username: str = Form(""),
    password: str = Form(""),
    clear_password: str = Form(""),
    database: str = Form(""),
    timeout_seconds: str = Form(""),
    enabled: str = Form(""),
    note: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存（``EDIT_PROJECT``）：整行覆盖，``id`` / ``created_at`` 不变；口令三态见模块 docstring。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = instances_dao.get(scope, conn, project_id, instance_id)
    if target is None:
        return _not_found(request)

    raw = _raw_from_form(
        name=name,
        kind=kind,
        host=host,
        port=port,
        username=username,
        password=password,
        clear_password=clear_password,
        database=database,
        timeout_seconds=timeout_seconds,
        enabled=enabled,
        note=note,
    )
    fields, error = _fields_from_form(raw)
    if error:
        return _form_page(request, project, mode="edit", record=target, raw=raw, error=error)
    assert fields is not None

    password_value = _password_from_form(raw, mode="edit")
    master_key = _master_key(password_value)
    if password_value and master_key is None:
        return _form_page(
            request, project, mode="edit", record=target, raw=raw, error=_KEY_UNREADABLE_ERROR
        )

    try:
        updated = instances_dao.update(
            scope,
            conn,
            project_id,
            instance_id,
            password=password_value,
            master_key=master_key or b"",
            **fields,
        )
    except instances_dao.InstanceNotFoundError:
        # TOCTOU：取行之后、写之前被删（或并发越权）→ 与"不存在"同一个 404
        return _not_found(request)
    except (instances_dao.ValidationError, instances_dao.DuplicateNameError) as exc:
        return _form_page(
            request, project, mode="edit", record=target, raw=raw, error=str(exc)
        )

    tracked = (
        "name",
        "kind",
        "host",
        "port",
        "username",
        "database",
        "timeout_seconds",
        "enabled",
        "note",
    )
    before = tuple(getattr(target, field) for field in tracked)
    after = tuple(getattr(updated, field) for field in tracked)
    changed = [field for field, old, new in zip(tracked, before, after) if old != new]
    # 口令"变没变"按三态口径算：留空 = 没变；显式清空 = 原本有才算变；新口令 = 变了
    if password_value is None:
        password_changed = False
    elif password_value == "":
        password_changed = target.password_enc != ""
    else:
        password_changed = True
    audit_dao.record(
        conn,
        action="update_instance",
        user_id=user.id,
        object_type="instance",
        object_id=instance_id,
        project_id=project_id,
        # **只记改了哪些字段名 + 口令是否变更**，不记值（主机/用户名/备注永不进审计，
        # 密码/密文更是硬边界）
        detail={"changed": changed, "password_changed": password_changed},
        ip=deps.client_ip(request),
    )
    return _redirect(request, _instances_of(project_id))


# ---------- 删除 ----------


@router.post("/projects/{project_id}/instances/{instance_id}/delete", dependencies=_REQUIRE_EDIT)
def delete_instance(
    request: Request,
    project_id: str,
    instance_id: str,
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
    instance = instances_dao.get(scope, conn, project_id, instance_id)
    if instance is None:
        return _not_found(request)
    if not instances_dao.delete(scope, conn, project_id, instance_id):
        return _not_found(request)

    audit_dao.record(
        conn,
        action="delete_instance",
        user_id=user.id,
        object_type="instance",
        object_id=instance_id,
        project_id=project_id,
        detail={"name": instance.name},
        ip=deps.client_ip(request),
    )
    return _redirect(request, _instances_of(project_id))


# ---------- 批量 ----------


@router.post("/projects/{project_id}/instances/batch", dependencies=_REQUIRE_EDIT)
def batch_instances(
    request: Request,
    project_id: str,
    op: str = Form(""),
    instance_id: list[str] = Form([]),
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

    ids = [value for value in instance_id if value]
    if op == "delete":
        hits = instances_dao.delete_many(scope, conn, project_id, ids)
    else:
        hits = instances_dao.set_enabled_many(
            scope, conn, project_id, ids, enabled=(op == "enable")
        )
    audit_dao.record(
        conn,
        action="batch_instances",
        user_id=user.id,
        object_type="instance",
        object_id="",  # 批量没有单一对象；明细在 detail
        project_id=project_id,
        detail={"op": op, "hits": hits},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_instances_of(project_id)}?batch={op}&hits={hits}")


@router.post("/projects/{project_id}/instances/slow-sql-window",
             dependencies=_REQUIRE_EDIT)
def save_slow_sql_window(
    request: Request,
    project_id: str,
    window: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存慢 SQL 分析窗口（``EDIT_PROJECT``；**全局配置**，对所有项目生效）。

    值域是 `core.slow_audit_view.RANGES` 闭集（today / 7d / 30d）——**显式校验**，
    不走 `parse_range` 的静默回落（坏值落库只会"看起来没生效"，最难查）。
    存储是全局 `app_setting` 键（`slow_sql_window`）：这里沿用项目页的
    ``EDIT_PROJECT`` 能力门槛（拍板：项目管理员可改全局窗口），审计记全局动作
    （``project_id`` 留空，照 ``api_token_created`` 先例——值是全局生效，记在
    某个项目名下反而误导）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    deps.check_csrf(request, csrf_token)
    if window not in SLOW_SQL_RANGES:
        return _redirect(
            request,
            f"{_instances_of(project_id)}?window=bad",
        )
    settings_dao.set(conn, "slow_sql_window", window)
    audit_dao.record(
        conn,
        action="set_slow_sql_window",
        user_id=user.id,
        object_type="app_setting",
        object_id="slow_sql_window",
        project_id="",  # 全局动作：对一切项目生效，不挂在单个项目名下
        detail={"key": "slow_sql_window", "value": window,
                "label": SLOW_SQL_RANGES[window][1]},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_instances_of(project_id)}?window=saved")
