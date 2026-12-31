"""iims_server/web/routes_monitoring_forms.py — 写操作（主机增删改、凭据管理、采集触发、定时任务）。

所有 POST 路由（``batch_hosts``, ``import_hosts``, ``update_host``, ``delete_host``,
``save_credential``, ``manage_agent_token``, ``collect_all_hosts_now``, ``run_collect``,
``save_schedule``）集中在此。页面处理由 ``routes_monitoring`` 负责，报告/API 由
``routes_monitoring_reports`` 负责。
"""

from __future__ import annotations

import logging
import sqlite3
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse

from .. import agent_collect, db, host_collect, host_csv, rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import host_agent as agent_dao
from ..dao import host_keys_dao
from ..dao import host_monitor as host_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render
from .routes_monitoring_reports import _host_detail_response
from .routes_monitoring_views import (
    _AGENT_TOKEN_ACTIONS,
    _BATCH_ACTIONS,
    _CREDENTIAL_ACTIONS,
    _can_edit,
    _credential_view,
    _host_status,
    _list_page,
    _monitoring_of,
    _not_found,
    _redirect,
    _server_base_url,
)
from .routes_monitoring import _form_page, _validated_host_fields
from .routes_monitoring_views import _validated_collection_method

#: 模块日志器
_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()

@router.post("/projects/{project_id}/monitoring/hosts/batch", dependencies=_REQUIRE_EDIT)
def batch_hosts(
    request: Request,
    project_id: str,
    # ⚠️ 默认值是**空串**而不是 `"delete"`：三个 op 里有两个是可逆的启停，把默认值设成唯一的
    # 破坏性操作，意味着"漏送 op"的请求会静默删数据。空串会落进下面的闭集合报错——失败方向
    # 才是安全的。页面上的按钮永远显式带 op。
    op: str = Form(""),
    ip: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """批量启用 / 停用 / 删除主机（删除会连带它们的历史指标）。

    ``op`` 是**闭集合** ``{enable, disable, delete}``；未知值 200 中文报错，
    不猜、也不把未知文本反射回页面。

    ``hits`` 的语义**因 op 而异**，页面文案也照着这点写：删除是"真的删掉了几行"，
    启停是 ``set_enabled_many`` 返回的**匹配行数**（对同一状态再点一次也照样计数），
    所以 flash 说"已停用 N 台"这个**结束状态**，而不是"改变了 N 台"。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    if op not in _BATCH_ACTIONS:
        return _list_page(
            request, conn, scope, project,
            error="主机批量操作只支持「启用所选 / 停用所选 / 删除所选」",
        )

    targets = [value for value in ip if value]
    if op == "delete":
        hits = 0
        for value in targets:
            removed, _metrics = host_dao.delete_asset(scope, conn, project_id, value)
            hits += 1 if removed else 0
    else:
        hits = host_dao.set_enabled_many(
            scope, conn, project_id, targets, enabled=(op == "enable")
        )

    audit_dao.record(
        conn,
        action="batch_hosts",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        detail={"op": op, "hits": hits},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_monitoring_of(project_id)}?batch={op}&hits={hits}")


@router.post(
    "/projects/{project_id}/monitoring/hosts/import", dependencies=_REQUIRE_EDIT
)
def import_hosts(
    request: Request,
    project_id: str,
    file: UploadFile = File(...),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """CSV 导入（``EDIT_PROJECT``）。

    "解析 + 逐行校验"在 ``host_csv`` 里做，"落库"由 ``import_assets`` 在**单事务**里做——
    ``db.transaction`` 不可嵌套，所以这两件事必须分开（见 ``iims_server/host_csv.py`` 的说明）。

    校验不过 ⇒ **一行都不落库**，并把**全部**错误一次性显示出来。

    ⚠️ 这个处理函数刻意是 **sync def**（用 ``file.file.read()`` 而不是 ``await file.read()``）：
    ``db.connect`` 没有关 ``check_same_thread``，而 ``async def`` 会在事件循环线程里跑、
    ``deps.get_conn`` 却在工作线程里建连接 ⇒ ``sqlite3.ProgrammingError: SQLite objects
    created in a thread can only be used in that same thread``。本模块其它处理函数都是 sync，
    统一走"同一线程"这条路。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    payload = file.file.read()
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="文件不是 UTF-8 编码（Excel 请另存为「CSV UTF-8」）",
            raw={"text": ""},
        )

    rows, errors = host_csv.parse_hosts_csv(text)
    if errors:
        return _list_page(
            request, conn, scope, project, error="导入未执行：请先修正下面的问题", errors=errors,
            raw={"text": text},
        )
    if not rows:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="文件里没有可导入的主机（空文件或只有注释行）",
            raw={"text": text},
        )

    added, updated = host_dao.import_assets(scope, conn, project_id, rows)
    audit_dao.record(
        conn,
        action="import_hosts",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        detail={"added": added, "updated": updated, "rows": len(rows)},
        ip=deps.client_ip(request),
    )
    return _redirect(
        request,
        f"{_monitoring_of(project_id)}?imported=ok&added={added}&updated={updated}"
    )


@router.get("/projects/{project_id}/monitoring/hosts/{ip}/edit", dependencies=_REQUIRE_EDIT)
def edit_host_page(
    request: Request,
    project_id: str,
    ip: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """编辑主机表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    record = host_dao.get_asset(scope, conn, project_id, ip)
    if record is None:
        return _not_found(request)
    return _form_page(request, project, mode="edit", record=record)


@router.post("/projects/{project_id}/monitoring/hosts/{ip}/edit", dependencies=_REQUIRE_EDIT)
def update_host(
    request: Request,
    project_id: str,
    ip: str,
    type: str = Form(""),  # noqa: A002
    environment: str = Form(""),
    notes: str = Form(""),
    collection_method: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """更新主机：IP 取**路径**，表单里的 ``ip=`` 一律忽略（IP 只读不只在渲染层）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    record = host_dao.get_asset(scope, conn, project_id, ip)
    if record is None:
        return _not_found(request)

    fields, error = _validated_host_fields(record.ip, type, environment, notes)
    method = record.collection_method
    if not error:
        try:
            method = _validated_collection_method(collection_method, record.collection_method)
        except ValueError as exc:
            error = str(exc)
    if error:
        return _form_page(
            request,
            project,
            mode="edit",
            record=record,
            raw={
                "ip": record.ip, "type": type, "environment": environment, "notes": notes,
                "collection_method": collection_method or record.collection_method,
            },
            error=error,
        )
    assert fields is not None

    host_dao.upsert_asset(
        scope, conn, project_id, record.ip, fields["type"], fields["environment"], fields["notes"],
        collection_method=method,
    )
    audit_dao.record(
        conn,
        action="update_host",
        user_id=user.id,
        object_type="host",
        object_id=record.ip,
        project_id=project_id,
        detail={
            "ip": record.ip,
            "type": fields["type"],
            "environment": fields["environment"],
            "collection_method": method,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(record.ip)}")


def _host_ssh_port(scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str) -> int:
    """按采集使用的凭据优先级展示端口，无凭据时可先固定默认端口。"""
    credential = host_dao.resolve_credential(scope, conn, project_id, ip).credential
    return (credential.port or 22) if credential is not None else 22


def _host_key_page(request, scope, conn, project, record, *, error="", status=200):
    port = _host_ssh_port(scope, conn, project.slug, record.ip)
    fingerprint, revision = host_keys_dao.get_state(scope, conn, project.slug, record.ip, port) or ("", 0)
    response = render(
        request, "host_key_form.html", active="projects",
        project=project, host=record, port=port, error=error,
        fingerprint=fingerprint, revision=revision,
    )
    response.status_code = status
    return response


@router.get("/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key", dependencies=_REQUIRE_EDIT)
def host_key_form(
    request: Request,
    project_id: str,
    ip: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """查看当前 SSH 端口与已固定的公开主机指纹。"""
    project = projects_dao.get(scope, conn, project_id)
    record = host_dao.get_asset(scope, conn, project_id, ip)
    if project is None or record is None or record.collection_method != "ssh":
        return _not_found(request)
    return _host_key_page(request, scope, conn, project, record)


@router.post("/projects/{project_id}/monitoring/hosts/{ip}/ssh-host-key", dependencies=_REQUIRE_EDIT)
def save_host_key(
    request: Request,
    project_id: str,
    ip: str,
    port_snapshot: str = Form(""),
    revision_snapshot: int = Form(ge=0, le=2**63 - 1),
    fingerprint: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存或轮换已在可信渠道核对的 SSH 主机密钥指纹。"""
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    error = ""
    status = 200
    with db.transaction(conn):
        record = host_dao.get_asset(scope, conn, project_id, ip)
        if record is None or record.collection_method != "ssh":
            return _not_found(request)
        port = _host_ssh_port(scope, conn, project_id, record.ip)
        if port_snapshot != str(port):
            error, status = "SSH 端口已变化，请核对新端口的主机指纹后再次提交。", 409
        else:
            try:
                saved = host_keys_dao.replace(
                    scope, conn, project_id, record.ip, port,
                    expected_revision=revision_snapshot, fingerprint=fingerprint,
                )
            except ValueError as exc:
                error, status = str(exc), 400
            else:
                if saved:
                    audit_dao.record_in_tx(
                        conn, action="set_ssh_host_key", user_id=user.id, object_type="host",
                        object_id=record.ip, project_id=project_id,
                        detail={"port": port, "state": "rotated" if revision_snapshot else "set"},
                        ip=deps.client_ip(request),
                    )
                else:
                    error, status = "SSH 主机指纹已变化，请核对页面上的当前值后再次提交。", 409
    if error:
        return _host_key_page(request, scope, conn, project, record, error=error, status=status)
    return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(record.ip)}/ssh-host-key")


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/credential", dependencies=_REQUIRE_EDIT
)
def save_host_credential(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("save"),
    username: str = Form(""),
    password: str = Form(""),
    key_path: str = Form(""),
    port: str = Form(""),
    clear_password: str = Form(""),
    clear_key_path: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存 / 清除**主机级** SSH 凭据覆盖（``EDIT_PROJECT``）。

    两个动作合成一条路由（``action`` 闭集合）：

    - ``save``：走 `upsert_credential_override` 的三态（留空 = 不改 / 勾选 = 清空该字段 / 有值 = 写入）；
    - ``clear``：删除整行覆盖 → **回退项目级默认**（忽略同表单里的其它字段）。

    **回退**（整行消失）与**清空某一个字段**是两件事，混在一个动作里会让"我到底还用不用项目
    默认"变得不可推断，所以刻意分成两个 submit 按钮。未知 ``action`` 一律 200 重渲染报错，
    既不猜成 ``save``（那会写库），也不把用户传的值反射回页面。

    端口字段 ``port`` 不走三态（端口**永远有值**，不可能"清空"）：表单空串 / 缺省 → ``None``
    （保留现有值，DAO 不动）；合法整数 1-65535 → 写新值。范围校验在路由层做——不让"端口
    是字符串"或"负数"穿过路由，DAO 拿到 ``int`` 就直接落库。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _CREDENTIAL_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="未知的凭据操作（只支持保存 / 清除本机覆盖）",
        )

    if action == "clear":
        # 先读一眼要删的行：审计要留下"删掉的是哪个用户名、哪两个字段真被清了"——删完这些
        # 结构事实就没了。只读结构（DAO 只回密文），**绝不解密**。
        existing = host_dao.get_credential_override(scope, conn, project_id, ip)
        host_dao.delete_credential_override(scope, conn, project_id, ip)
        audit_dao.record(
            conn, action="set_host_credential_override", user_id=user.id,
            object_type="host_credential", object_id=ip, project_id=project_id,
            # 只记结构事实：用户名 + 两个"被删的那一行**本来有没有**这个字段"的布尔 +
            # 删前端口值 + cleared 标记。**绝不放**密码、密文、私钥路径。
            # ⚠️ 这里刻意不叫 ``*_changed``：本次请求**没有**改任何字段，它删的是整行；
            # ``*_changed=True`` 会让审计读成"这次改了密码"，而 ``cleared`` 才是事实。
            detail={
                "ip": ip,
                "username": existing.username if existing is not None else "",
                "password_present": bool(existing is not None and existing.password_enc),
                "key_path_present": bool(existing is not None and existing.key_path_enc),
                "port_before": existing.port if existing is not None else 0,
                "cleared": True,
            },
            ip=deps.client_ip(request),
        )
        return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    username = (username or "").strip()
    if not username:
        return _host_detail_response(
            request, conn, scope, project, asset, error="SSH 登录用户名不能为空"
        )

    # 端口：表单空串 / 缺省 → ``None``（保留现有值），其它必须解析为 1-65535 的整数。
    # 与 `instances._parse_port` 保持同一拒绝口径（拒 NaN / inf 等"能 int() 但不可用"的值）。
    port_raw = (port or "").strip()
    port_value: int | None
    if port_raw == "":
        port_value = None
    else:
        try:
            parsed = int(port_raw)
        except ValueError:
            return _host_detail_response(
                request, conn, scope, project, asset,
                error="SSH 端口必须是 1-65535 的整数",
            )
        if parsed < 1 or parsed > 65535:
            return _host_detail_response(
                request, conn, scope, project, asset,
                error="SSH 端口必须是 1-65535 的整数",
            )
        port_value = parsed

    password_arg: str | None = password or None
    key_arg: str | None = key_path or None
    if clear_password == "1":
        password_arg = ""
    if clear_key_path == "1":
        key_arg = ""

    # "要写非空秘密却没有密钥" ⇒ 明确报错、**不写**；绝不退化成写空串
    # （那会把"加密失败"伪装成"没设置"，凭据悄悄丢了）
    needs_key = bool(password_arg) or bool(key_arg)
    master_key = secretstore.load_master_key() if needs_key else None
    if needs_key and master_key is None:
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    try:
        host_dao.upsert_credential_override(
            scope, conn, project_id, ip,
            username=username, password=password_arg, key_path=key_arg,
            port=port_value,
            master_key=master_key,
        )
    except projects_dao.SecretKeyUnavailableError:
        # 竞态兜底：上面查过的密钥在两次调用之间被换掉/删掉时，DAO 会抛这个异常。
        # 不捕获的话就是 500，而这里能给出一句可操作的中文提示。
        return _host_detail_response(
            request, conn, scope, project, asset,
            error="密钥不可读，无法保存该主机的 SSH 凭据"
                  "（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    audit_dao.record(
        conn, action="set_host_credential_override", user_id=user.id,
        object_type="host_credential", object_id=ip, project_id=project_id,
        # 只记结构事实：用户名 + 两个"是否变化"的布尔 + 端口"是否变化"的布尔。
        # **绝不放密码/密文/路径**
        detail={
            "ip": ip,
            "username": username,
            "password_changed": password_arg is not None,
            "key_path_changed": key_arg is not None,
            "port_changed": port_value is not None,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/agent-token", dependencies=_REQUIRE_EDIT
)
def manage_agent_token(
    request: Request,
    project_id: str,
    ip: str,
    action: str = Form("generate"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """生成 / 吊销本机的上报令牌（``EDIT_PROJECT``）。

    ``generate``：**当场 200 渲染**详情页并把一行安装命令显示出来（**不 303**——重定向会丢明文；
    令牌在服务端只留 sha256，没有任何"再取出来"的路径）。刷新结果页会**重新提交**并生成**新**
    令牌、作废旧令牌，按钮文案已提示这一点。

    ``revoke``：清哈希并把采集方式切回 ssh（同一事务，见 DAO）。

    审计只记结构事实与动作：**绝不记令牌明文**。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    asset = host_dao.get_asset(scope, conn, project_id, ip)
    if asset is None:
        return _not_found(request)
    if action not in _AGENT_TOKEN_ACTIONS:
        return _host_detail_response(
            request, conn, scope, project, asset, error="未知的令牌操作（只支持生成 / 吊销）"
        )

    if action == "revoke":
        removed = agent_collect.revoke_token(scope, conn, project_id, ip)
        audit_dao.record(
            conn,
            action="revoke_host_agent_token",
            user_id=user.id,
            object_type="host_agent",
            object_id=ip,
            project_id=project_id,
            detail={"ip": ip, "removed": removed},
            ip=deps.client_ip(request),
        )
        return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(ip)}")

    issued = agent_collect.generate_token(scope, conn, project_id, ip)
    audit_dao.record(
        conn,
        action="generate_host_agent_token",
        user_id=user.id,
        object_type="host_agent",
        object_id=ip,
        project_id=project_id,
        # 只记"这台机器生成过令牌"这个事实；明文与哈希都不放
        detail={"ip": ip},
        ip=deps.client_ip(request),
    )
    base = _server_base_url(request)
    # 令牌**只走** `Authorization` 请求头（设计 §4.3 与 `routes_agent` 的硬约定）：
    # 进 URL 会写进 nginx access log；而 `VAR=x curl …` 那种"环境变量"写法只给**发起请求
    # 那台机器**的 curl 进程设变量，根本不会随请求传到服务端——服务端读自己的环境变量与
    # 客户端有没有令牌无关，实测就是稳定 401（踩过）。
    #
    # 命令本身很长（URL + 54 字符令牌），所以给页面**两套形态**：
    # - `one_line`：复制按钮的源数据，**单行**，粘到单行输入框/文档里不会出岔子；
    # - `display`：`<pre>` 里给人看的形态，按设计文档折成两行（行尾 `\` 续行，POSIX sh 合法，
    #   两行一起粘进终端同样能跑），每行都短到不会撑破卡片。
    one_line = (
        f"curl -fsSL {base}/api/agent/install.sh"
        f" -H 'Authorization: Bearer {issued.token}' | sudo sh"
    )
    display = (
        f"curl -fsSL {base}/api/agent/install.sh \\\n"
        f"  -H 'Authorization: Bearer {issued.token}' | sudo sh"
    )
    return _host_detail_response(
        request,
        conn,
        scope,
        project,
        asset,
        agent_command=one_line,
        agent_command_display=display,
    )


@router.post(
    "/projects/{project_id}/monitoring/hosts/{ip}/delete", dependencies=_REQUIRE_EDIT
)
def delete_host(
    request: Request,
    project_id: str,
    ip: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除主机**及其全部历史指标**（两者之间没有外键，见 ``host_monitor.delete_asset``）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    removed, metrics_removed = host_dao.delete_asset(scope, conn, project_id, ip)
    if not removed:
        return _not_found(request)

    audit_dao.record(
        conn,
        action="delete_host",
        user_id=user.id,
        object_type="host",
        object_id=ip,
        project_id=project_id,
        detail={"ip": ip, "metrics_removed": metrics_removed},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_monitoring_of(project_id)}?batch=delete&hits=1")


# ---------- SSH 凭据 ----------


@router.post("/projects/{project_id}/monitoring/credential", dependencies=_REQUIRE_EDIT)
def save_credential(
    request: Request,
    project_id: str,
    username: str = Form(""),
    password: str = Form(""),
    key_path: str = Form(""),
    port: str = Form(""),
    clear_password: str = Form(""),
    clear_key_path: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存 / 部分清空项目级 SSH 凭据（``EDIT_PROJECT``）。

    三态语义与 ``project.webhook`` 完全一致（``upsert_credential`` 实现）：

    - 输入框留空 + 没勾"清除" ⇒ ``None`` = **不修改**；
    - 勾了"清除" ⇒ ``""`` = 显式清空；
    - 填了值 ⇒ 加密落库。

    端口字段 ``port`` 参考**主机级**覆盖的同名处理（v8 起项目级也能改端口）：表单空串 /
    缺省 → ``None``（保留现有值，DAO 不动）；合法整数 1-65535 → 写新值。范围校验在路由层做。

    **明文绝不回显**：保存成功后 303 回列表页，页面只显示三态文案。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    username = (username or "").strip()
    if not username:
        return _list_page(request, conn, scope, project, error="SSH 登录用户名不能为空")

    # 端口：空串 / 缺省 → ``None``（保留现有值），其它必须解析为 1-65535 的整数。
    # 与 `save_host_credential` / `instances._parse_port` 保持同一拒绝口径。
    port_raw = (port or "").strip()
    port_value: int | None
    if port_raw == "":
        port_value = None
    else:
        try:
            parsed = int(port_raw)
        except ValueError:
            return _list_page(
                request, conn, scope, project, error="SSH 端口必须是 1-65535 的整数"
            )
        if parsed < 1 or parsed > 65535:
            return _list_page(
                request, conn, scope, project, error="SSH 端口必须是 1-65535 的整数"
            )
        port_value = parsed

    password = password or ""
    key_path = key_path or ""
    password_arg: str | None = password if password else None
    key_path_arg: str | None = key_path if key_path else None
    if clear_password == "1":
        password_arg = ""
    if clear_key_path == "1":
        key_path_arg = ""

    # "要写非空秘密却没有密钥" ⇒ 明确报错；**绝不**退化成写空串（那会把"加密失败"伪装成"没设置"）
    needs_key = bool(password_arg) or bool(key_path_arg)
    master_key = secretstore.load_master_key() if needs_key else None
    if needs_key and master_key is None:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="密钥不可读，无法保存 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    try:
        host_dao.upsert_credential(
            scope,
            conn,
            project_id,
            username=username,
            password=password_arg,
            key_path=key_path_arg,
            port=port_value,
            master_key=master_key,
        )
    except projects_dao.SecretKeyUnavailableError:
        return _list_page(
            request,
            conn,
            scope,
            project,
            error="密钥不可读，无法保存 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
        )

    audit_dao.record(
        conn,
        action="set_host_credential",
        user_id=user.id,
        object_type="host_credential",
        object_id="",
        project_id=project_id,
        # 只记结构事实：用户名 + 三个"是否变化"的布尔。**绝不放密码/密文/路径**
        detail={
            "username": username,
            "password_changed": password_arg is not None,
            "key_path_changed": key_path_arg is not None,
            "port_changed": port_value is not None,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, _monitoring_of(project_id))


# ---------- 采集 ----------


def _collect_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project,
    *,
    error: str = "",
    message: str = "",
    outcomes: list | None = None,
    selected: list[str] | None = None,
):
    """采集页上下文（首次渲染与"提交后重渲染"共用）。"""
    assets = host_dao.list_assets(scope, conn, project.slug, only_enabled=True)
    # 停用台数只为页面上那句"已跳过"提示：让"少了几台"是**说出来的**，而不是让人去数
    skipped = len(host_dao.list_assets(scope, conn, project.slug)) - len(assets)
    # 上报模式里"已下发、等主机回话"的主机：它们这一轮**不会有 SSH 结果**，
    # 不说出来就会被看成"点了采集却什么都没发生"。
    pending = [
        {
            "ip": state.ip,
            "kind": "手动" if state.request_kind == "manual" else "定时",
            "requested_at": state.request_at,
            "expires_at": state.request_expires_at,
        }
        for state in agent_dao.list_pending(scope, conn, project.slug)
    ]
    rows = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(scope, conn, project.slug, asset.ip)
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "status": _host_status(summary),
                "has_metrics": bool(summary),
            }
        )
    return render(
        request,
        "host_collect.html",
        active="projects",
        project=project,
        rows=rows,
        total=len(rows),
        skipped=skipped,
        pending=pending,
        credential=_credential_view(scope, conn, project.slug),
        outcomes=outcomes or [],
        selected=selected or [],
        can_edit=_can_edit(request, project.slug),
        error=error,
        message=message,
    )


@router.post("/projects/{project_id}/monitoring/collect-all", dependencies=_REQUIRE_EDIT)
def collect_all_hosts_now(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """项目页「主机巡检」按钮：**一键**采集该项目全部**已启用**主机（``EDIT_PROJECT``）。

    与既有 `/monitoring/collect` 的分工：那条是"勾选若干台 + 同步显示每台成败"的页面；
    本路由是"全量一键"，采完 **303 回采集页**看逐台明细（与项目页 HTTP/DB 巡检按钮
    "提交后看结果"的体验一致，也符合"提交-重定向-渲染"的既有形状）。

    **不做**后台线程/进度轮询：主机采集本身是同步且有总时间预算的（``ssh_collector`` 的常量），
    多一层轮次状态只会多一份需要维护的失败态。

    凭据不可用（``CredentialUnavailable``）→ 303 带 ``?error=<中文原因>`` 回采集页，
    而不是 500、也不是静默成功（AGENTS.md §4 第 5 条：面向用户的文案要可操作）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    ips = [asset.ip for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True)]
    if not ips:
        return RedirectResponse(
            f"/projects/{project_id}/monitoring/collect?error="
            f"{quote('该项目没有已启用的主机：请先在主机巡检页添加并启用主机')}",
            status_code=303,
        )

    try:
        # 与手动采集/定时采集共用同一把锁（`host_metrics` 没有唯一索引兜底）。
        # 这里**阻塞获取**：用户点了按钮就该等结果（上报模式的主机是异步的，
        # 由 dispatch 分流后写进 pending，页面上显示「待上报」）。
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(
                scope, conn, project_id, ips, kind="manual"
            )
    except host_collect.CredentialUnavailable as exc:
        return RedirectResponse(
            f"/projects/{project_id}/monitoring/collect?error={quote(str(exc))}",
            status_code=303,
        )

    outcomes = result.outcomes
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="batch_hosts",
        object_id="",
        project_id=project_id,
        # 只记计数：**不记**凭据、不记指标原文（与页面上的「立即采集」同口径）。
        # `hosts` 是"本轮涉及的台数"（同步 + 待上报），pending 单独一个键。
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return RedirectResponse(
        f"/projects/{project_id}/monitoring/collect?error=&ok={ok_hosts}"
        f"&short={len(outcomes) - ok_hosts}&pending={len(result.pending)}",
        status_code=303,
    )


@router.get("/projects/{project_id}/monitoring/collect", dependencies=_REQUIRE_EDIT)
def collect_page(
    request: Request,
    project_id: str,
    error: str = "",
    ok: str = "",
    short: str = "",
    pending: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """手动触发采集的页面（``EDIT_PROJECT``）。

    ``error`` 由「主机巡检」一键采集的 303 回跳带回来（凭据缺失/不可用等中文原因）；
    ``ok`` / ``short`` 是一键采集的计数（显示"采集完成：成功 N 台 · 未能采全 M 台"）；
    ``pending`` 是**上报模式**下发成功的台数（它们要等下一次心跳，不在这次的结果里）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    message = ""
    if pending.isdigit() and int(pending) > 0:
        message = (
            f"已向 {int(pending)} 台上报模式的主机下发采集请求："
            "它们会在下一次心跳（最迟 1 分钟）后上报，本页会自动刷新。"
        )
    elif ok or short:
        message = f"采集完成：成功 {ok or '0'} 台 · 未能采全 {short or '0'} 台"
    return _collect_page(request, conn, scope, project, error=error, message=message)


@router.post("/projects/{project_id}/monitoring/collect", dependencies=_REQUIRE_EDIT)
def run_collect(
    request: Request,
    project_id: str,
    ip: list[str] = Form([]),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """同步采集所选主机，**当场**在页面上显示每台的成败（``EDIT_PROJECT``）。

    刻意**不**做"提交后 303 看结果"：采集结果是一条条的具体事实（哪台失败、为什么），
    用查询串传不回来。这也与"校验失败 200 原地重渲染"的既有口径一致。

    采集本身是同步 + 有总时间预算的（``host_collect`` / ``ssh_collector`` 的常量），
    所以不需要 SSE、不需要后台任务队列、也不需要 ``/collect/status`` 轮询端点。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    selected = [value for value in ip if value and value.strip()]
    if not selected:
        return _collect_page(
            request, conn, scope, project, error="请至少选择一台主机", selected=[]
        )

    try:
        # 与定时采集共用一把锁：两路同时写 `host_metrics` 会灌重复行（该表没有唯一索引）。
        # 手动路径**阻塞获取**——用户点了「立即采集」就该等到结果（上报模式的主机是异步的，
        # 由 dispatch 分流后写进 pending，页面上显示「待上报」）。
        with host_collect.COLLECTION_LOCK:
            result = host_collect.dispatch_collection(
                scope, conn, project_id, selected, kind="manual"
            )
    except host_collect.CredentialUnavailable as exc:
        # 200 重渲染（不是 303）：没有跳转目标语义，用户要就地看到"该去配凭据"
        return _collect_page(
            request, conn, scope, project, error=str(exc), selected=selected
        )

    outcomes = result.outcomes
    saved = sum(outcome.metrics_saved for outcome in outcomes)
    ok_hosts = sum(1 for outcome in outcomes if outcome.ok)
    audit_dao.record(
        conn,
        action="collect_host_metrics",
        user_id=user.id,
        object_type="host",
        object_id="",
        project_id=project_id,
        # 只记计数与状态：**不记**凭据、不记指标原文。
        # `hosts` 是本轮涉及的台数（同步 + 待上报），pending 单独一个键。
        detail={
            "hosts": len(outcomes) + len(result.pending),
            "ok_hosts": ok_hosts,
            "metrics_saved": saved,
            "pending": len(result.pending),
        },
        ip=deps.client_ip(request),
    )
    return _collect_page(request, conn, scope, project, outcomes=outcomes, selected=selected)


@router.post("/projects/{project_id}/monitoring/schedule", dependencies=_REQUIRE_EDIT)
def save_schedule(
    request: Request,
    project_id: str,
    schedule_enabled: str = Form(""),
    schedule_time: str = Form(""),
    schedule_frequency: str = Form("daily"),
    next_target: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存"定时采集"的开关、时刻与频率（``EDIT_PROJECT``，与 role 表里 project_admin
    的"项目内的…调度…配置"一致）。

    时刻与频率在这里**先校验一次**（DAO 还会再挡一次）：非法值要给用户一行中文说明，
    而不是把坏值写进库——坏值落库的表现是"开关开着但永远不跑"。

    ``next_target`` 决定**保存后回跳哪一页**（项目页的「定时巡检」卡片传 ``"project"``）：
    闭集白名单，只做等值判断——**绝不把用户传来的值拼进 ``Location``**（那是开放重定向）。
    未知 / 缺省（老表单没有这个字段）一律回落到监控页，行为与加这个字段之前一致。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    # 归一化后再判：浏览器只会提交 value（"1"）或什么都不提交，所以 "0"/"false" 只可能
    # 来自**手工构造的 POST**；这里连大小写与首尾空白一起收口，与 DAO 的严格性一致
    # （坏值绝不能落成"开关开着但永远不跑"）。
    enabled = (schedule_enabled or "").strip().lower() not in ("", "0", "false")
    time_text = (schedule_time or "").strip() or "02:00"
    frequency_text = (schedule_frequency or "").strip() or "daily"
    if not projects_dao.SCHEDULE_TIME_RE.match(time_text):
        # DAO 的 `set_schedule_config` 同样校验（纵深防御）：路由这层先挡，是为了给用户
        # 中文说明并**不落库**，而不是让越界的坏值落库成"开着但永不触发"。
        #
        # 从项目页提交时**不能**在这里原地渲染项目页：`routes_projects` 要导入本模块的
        # `schedule_view`，反向再导入就成了模块级循环导入。所以回跳项目页并带 `?schedule=bad`，
        # 由项目页用自己的错误区显示（**不回显用户输入**）。
        if next_target == "project":
            return _redirect(request, f"/projects/{project_id}?schedule=bad")
        return _list_page(
            request, conn, scope, project,
            error=f"时刻格式必须是 HH:MM（24 小时制）：{time_text}",
        )
    if frequency_text not in projects_dao.SCHEDULE_FREQUENCY_VALUES:
        if next_target == "project":
            return _redirect(request, f"/projects/{project_id}?schedule=bad")
        return _list_page(
            request, conn, scope, project,
            error=f"频率必须是 {sorted(projects_dao.SCHEDULE_FREQUENCY_VALUES)} 之一：{frequency_text}",
        )

    projects_dao.set_schedule_config(
        scope, conn, project_id, enabled=enabled, time=time_text, frequency=frequency_text
    )
    audit_dao.record(
        conn,
        action="set_collect_schedule",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        # 只记结构事实，绝不放任何凭据
        detail={"enabled": enabled, "time": time_text, "frequency": frequency_text},
        ip=deps.client_ip(request),
    )
    if next_target == "project":
        return _redirect(request, f"/projects/{project_id}?schedule=ok")
    return _redirect(request, f"/projects/{project_id}/monitoring?schedule=ok")


@router.post("/projects/{project_id}/weekly-report/schedule", dependencies=_REQUIRE_EDIT)
def save_weekly_report_schedule(
    request: Request,
    project_id: str,
    weekly_enabled: str = Form(""),
    weekly_day: str = Form("1"),
    weekly_time: str = Form("08:00"),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存「周报定时邮件」的开关、星期与时刻（``EDIT_PROJECT``；周报定时邮件设计 §5）。

    与 `save_schedule` 同一防御次序：路由层先校验（坏值给一行中文说明、**不落库**），
    DAO `set_weekly_report_config` 再挡一次。收件人**复用**项目 SMTP 配置的收件人
    （刻意不设第二份收件人字段——两份清单必然漂移，设计 §3 ADR）。
    ``weekly_day`` 收 str 再手工解析：FastAPI 对 int 型 Form 参数的解析失败会直接 422，
    而这里要的是浏览器能看懂的中文错误页。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    enabled = (weekly_enabled or "").strip().lower() not in ("", "0", "false")
    time_text = (weekly_time or "").strip() or "08:00"
    if not projects_dao.SCHEDULE_TIME_RE.match(time_text):
        return _list_page(
            request, conn, scope, project,
            error=f"时刻格式必须是 HH:MM（24 小时制）：{time_text}",
        )
    try:
        day = int(weekly_day)
    except (TypeError, ValueError):
        day = 0  # 落进下面的闭集合校验，统一出中文错误
    if day not in projects_dao.WEEKLY_DAY_VALUES:
        return _list_page(
            request, conn, scope, project,
            error=f"星期必须是 1-7（1=周一..7=周日）：{weekly_day!r}",
        )

    projects_dao.set_weekly_report_config(
        scope, conn, project_id, enabled=enabled, day=day, time=time_text
    )
    audit_dao.record(
        conn,
        action="set_weekly_report_schedule",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        # 只记结构事实，绝不放任何凭据/收件人
        detail={"enabled": enabled, "day": day, "time": time_text},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}/monitoring?weekly=ok")
