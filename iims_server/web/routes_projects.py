# iims_server/web/routes_projects.py
"""项目页面：`/projects`（列表 + 新建）与 `/projects/{project_id}`（详情 + 改名 + 启停 + webhook + 删除）。

**权限（S2 Task 10 表）**

| 动作 | 能力 |
| --- | --- |
| 看列表 / 看详情 | 登录即可（列表按 ``scope`` 过滤；详情用 ``require_project(VIEW_REPORTS)``） |
| 改名 / 改 customer / note、启停、webhook | ``require_project(EDIT_PROJECT)`` |
| **新建 / 删除项目** | **全局** ``MANAGE_PROJECTS``（只有超管有） |

新建 / 删除刻意挂**全局**能力而不是 ``require_project``：``projects_dao.create`` 完全忽略
scope、``delete`` 只做项目级可见性，一个项目管理员若只挂在 ``EDIT_PROJECT`` 上就能对自己
项目之外的注册表动手（Task 5 评审 Important 的前向验收）。

**路径参数逐字写作 ``project_id``**（值 = 项目 slug）：``deps.require_project`` 只从
``request.path_params`` 取这个名字，写错会响亮失败 500（Task 9 的硬约束）。

**状态码口径**（与 ``routes_admin`` 一致）：CSRF 失败 **400**；表单校验失败 **200** 原地
重渲染 + 中文 error；成功 **303**。无能力 / 越权一律 **404**（HTML），且与"不存在的 slug"
字节一致（无存在性 oracle）。

**密文**：webhook 只显示三态（已设置 / 未设置 / 密钥不可读），明文与恰好等于状态文案的
"真口令"都永不回显；审计 ``detail`` 只有 ``set`` / ``cleared``，绝不放地址。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from iims_server.core import project_bundle as core_bundle
from iims_server.core.host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH, host_verdict
from iims_server.core.share import validate_feishu_webhook

from .. import bundle_export, llm_settings, project_notify, rbac, secretstore, wecom_notify
from ..dao import audit as audit_dao
from ..dao import host_agent as agent_dao
from ..dao import host_monitor as host_dao
from ..dao import instances as instances_dao
from ..dao import llm_settings as llm_settings_dao
from ..dao import projects as projects_dao
from ..dao import targets as targets_dao
from ..dao.scope import Scope
from ..models import NOTIFY_SCENE_LABELS, NOTIFY_SCENES, Project, User
from . import deps
from .rendering import render
from .routes_bundle import imported_summary
# 「定时巡检」卡片的视图计算与监控页**共用一份**（`routes_monitoring` 拥有它、`__all__` 已导出）：
# 两页显示的是同一份配置，各算一份迟早会漂移。
from .routes_monitoring import schedule_view

__all__ = ["router"]

router = APIRouter()
_logger = logging.getLogger(__name__)

#: 新建 / 删除项目的门槛：**全局**能力（逐条挂在路由上，不挂 router 级——router 级会让
#: "这条路由到底要什么能力"看不出来，也挂不出项目级能力）。
_REQUIRE_MANAGE_PROJECTS = [Depends(deps.require(rbac.Capability.MANAGE_PROJECTS))]
#: 详情页的读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 改名 / 启停 / webhook 的门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]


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

    超管访问不存在的 slug 时（``scope`` 不受限 ⇒ 依赖放行）只能在这里发现"没有这一行"。
    刻意不用 ``HTTPException(404)``：那会返回框架的 JSON，与越权时的 HTML 404 字节不同，
    等于给出一个存在性 oracle。
    """
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _roles(request: Request) -> dict[str, str]:
    """当前用户的 ``{project_id: role_code}``（``get_current_user`` 已缓存）。"""
    return getattr(request.state, "roles", None) or {}


def _capabilities(request: Request) -> frozenset[rbac.Capability]:
    """当前用户的全局能力集合（``get_current_user`` 每请求算一次并缓存，这里直接复用）。

    与 ``deps.get_capabilities`` 同源；本模块的页面渲染只读 ``request.state``（和 ``_roles``
    一致），所以不再往函数签名里塞一个依赖。
    """
    return getattr(request.state, "capabilities", None) or frozenset()


def _project_row(request: Request, conn: sqlite3.Connection, scope: Scope, project: Project) -> dict:
    """列表一行的展示数据（检查项数由路由分别调两个 DAO 的 ``count_for_project`` 得来——
    ``projects`` DAO 刻意没有 ``count_items``，别在这里自己写 SQL）。"""
    role = _roles(request).get(project.slug, "")
    strict = bool(getattr(request.state, "strict", False))
    global_role = getattr(request.state, "global_role", None)
    if request.state.user.is_superadmin and not strict:
        role_label = rbac.ROLE_LABELS["superadmin"]
    elif role:
        role_label = rbac.ROLE_LABELS.get(role, role)
    elif request.state.user.is_superadmin:
        # 强制模式下旧超管标志只剩兼容数据：如实显示"未迁移"，不误导为仍有权限。
        role_label = "旧超管（未迁移）"
    elif global_role:
        role_label = rbac.GLOBAL_ROLE_LABELS.get(global_role, global_role)
    else:
        role_label = "—"
    return {
        "slug": project.slug,
        "name": project.name,
        "customer": project.customer,
        "role_label": role_label,
        "targets": targets_dao.count_for_project(scope, conn, project.slug),
        "instances": instances_dao.count_for_project(scope, conn, project.slug),
        "hosts": host_dao.count_for_project(scope, conn, project.slug),
        "enabled": project.enabled,
    }


def _list_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    *,
    error: str = "",
    message: str = "",
):
    """项目列表页；首次渲染与"新建校验失败"的原地重渲染（**200**）共用同一上下文。"""
    projects = projects_dao.list_visible(scope, conn)
    return render(
        request,
        "projects.html",
        active="projects",
        projects=[_project_row(request, conn, scope, project) for project in projects],
        error=error,
        message=message,
    )


def _webhook_state(project: Project) -> tuple[bool, str]:
    """webhook 的三态：``(是否可读, 不可读时的中文原因)``。

    - ``ok=True`` → 模板显示「已设置」，**明文不进入上下文**（永不回显的本质：压根不传）；
    - ``ok=False`` → 模板显示原因（``未设置`` / ``密钥不可读`` / ``密文无法解密…``）。

    ⚠️ 模板必须**先判 ``ok`` 再判原因**。反过来的话，一个恰好等于文案的真口令
    （用户真把 webhook 设成 ``"未设置"``）会被显示成"未设置"（Task 4 评审的硬要求）。

    密钥**按调用时**读文件（``load_master_key()``），刻意不用 ``app.state.master_key``：
    后者在进程启动后就与磁盘脱钩，删掉密钥文件也照样"解得开"，与"不可读就如实降级"矛盾。
    """
    ok, value_or_reason = secretstore.decrypt_or_reason(
        project.feishu_webhook_enc,
        secretstore.load_master_key(),
        record_id=projects_dao.WEBHOOK_RECORD_ID,
        project_id=project.slug,
    )
    return ok, ("" if ok else value_or_reason)


def _wecom_state(project: Project) -> tuple[bool, str]:
    """企业微信 webhook 的三态摘要，不把明文放入模板上下文。"""
    ok, value_or_reason = secretstore.decrypt_or_reason(
        project.wecom_webhook_enc,
        secretstore.load_master_key(),
        record_id=projects_dao.WECOM_WEBHOOK_RECORD_ID,
        project_id=project.slug,
    )
    return ok, ("" if ok else value_or_reason)


def _smtp_context(project: Project, form_values: dict | None = None) -> dict:
    """SMTP 卡片的模板上下文（状态码 + 只读值 + 密码三态）。

    状态码按优先级判定（设计稿 §5.1）：
    1. ``unconfigured``：host 为空
    2. ``key_unreadable``：有密码密文但主密钥不可读
    3. ``decrypt_failed``：有密码密文但解密失败
    4. ``disabled``：P1 开关关闭（P0 不可达，保留分支）
    5. ``incomplete``：host 有值但 user 或 recipients 为空
    6. ``ready``：以上都不满足

    ``form_values`` 非空时，用提交值覆盖 project 值（校验失败回显场景）。
    **绝不**把 ``password_enc`` 或解密后的密码传入模板。
    """
    # 优先使用表单提交值（校验失败回显），否则用数据库值
    fv = form_values or {}
    host = fv.get("host") if "host" in fv else (getattr(project, "smtp_host", "") or "")
    user = fv.get("user") if "user" in fv else (getattr(project, "smtp_user", "") or "")
    from_addr = fv.get("from_addr") if "from_addr" in fv else (getattr(project, "smtp_from", "") or "")
    port_raw = fv.get("port") if "port" in fv else str(getattr(project, "smtp_port", 465) or 465)
    use_tls = fv.get("use_tls") if "use_tls" in fv else bool(getattr(project, "smtp_use_tls", 1))
    recipients_raw = fv.get("recipients") if "recipients" in fv else (getattr(project, "smtp_recipients", "") or "")
    password_enc = getattr(project, "smtp_password_enc", "") or ""

    # 端口转 int（表单值是字符串）
    try:
        port = int(port_raw) if port_raw else 465
    except (ValueError, TypeError):
        port = 465

    # use_tls 归一化为 bool（表单值是 "1" / ""）
    if isinstance(use_tls, str):
        use_tls = use_tls == "1"

    # 收件人规范化后拼接（设计稿 §8.1 硬要求：port 为 int，recipients 为 ", " 拼接串）
    from ..smtp_settings import normalize_recipients
    recipients_list = normalize_recipients(recipients_raw)
    recipients_display = ", ".join(recipients_list)

    # 发件人实际生效值（空 = 使用用户名）
    effective_from = from_addr or user

    # 密码三态
    password_set = bool(password_enc)

    # 状态码判定（按优先级）- 校验失败回显时保持 unconfigured/incomplete 等状态
    if not host:
        state = "unconfigured"
        state_reason = "未配置（不会发送邮件）"
    elif password_enc:
        # 有密文：尝试解密以判定 key_unreadable / decrypt_failed
        ok, reason = secretstore.decrypt_or_reason(
            password_enc,
            secretstore.load_master_key(),
            record_id=projects_dao.SMTP_RECORD_ID,
            project_id=project.slug,
        )
        if not ok:
            # 等值比较模块常量，不用子串匹配（DECRYPT_FAILED 常量值也含「密钥」二字）
            if reason == secretstore.KEY_UNREADABLE:
                state = "key_unreadable"
                state_reason = "密钥不可读（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            else:  # DECRYPT_FAILED（该分支 password_enc 非空，NOT_SET 不可达）
                state = "decrypt_failed"
                state_reason = "密文无法解密（请重新保存一次密码）"
        elif not user or not recipients_list:
            state = "incomplete"
            missing = []
            if not user:
                missing.append("用户名")
            if not recipients_list:
                missing.append("收件人")
            state_reason = f"配置不完整（缺{'、'.join(missing)}，邮件通知已暂停）"
        else:
            state = "ready"
            state_reason = ""
    elif not user or not recipients_list:
        state = "incomplete"
        missing = []
        if not user:
            missing.append("用户名")
        if not recipients_list:
            missing.append("收件人")
        state_reason = f"配置不完整（缺{'、'.join(missing)}，邮件通知已暂停）"
    else:
        # 无密文但 host/user/recipients 齐全：匿名 SMTP 场景
        state = "ready"
        state_reason = ""

    return {
        "smtp_state": state,
        "smtp_state_reason": state_reason,
        "smtp_values": {
            "host": host,
            "port": port,
            "user": user,
            "from_addr": effective_from,
            "use_tls": use_tls,
            "recipients": recipients_display,
            "enabled": True,  # P0 恒为 True；P1 落地后改读 DB 列
        },
        "smtp_password_set": password_set,
        "smtp_recipients_count": len(recipients_list),
        "smtp_effective_from": effective_from,
    }


def _llm_context(scope: Scope, conn: sqlite3.Connection, project: Project) -> dict:
    """AI 大模型卡片的模板上下文（迁移 0038）：项目选择 + 生效来源，**零密文**。

    装配单点在 `llm_settings.project_selection`（选项只含启用的供应商与模型——
    停用的选了也会被 ``resolve_config`` 跳过，不给用户一个注定无效的选项）；
    ``selection_valid=False`` 表示所选模型已被删除或停用（页面如实提示"已失效"）。
    """
    selection = llm_settings.project_selection(scope, conn, project.slug)
    effective = selection["effective"]
    return {
        "llm_selected_model_id": selection["selected_model_id"],
        "llm_selection_valid": selection["selection_valid"],
        "llm_selected_label": selection["selected_label"],
        "llm_options": selection["options"],
        "llm_effective": effective,
        "llm_source_label": effective.source_label,
        "llm_provider_name": effective.provider_name,
        "llm_model_name": effective.model_name,
        "llm_ready": effective.config is not None,
    }


def _detail_page(
    request: Request,
    conn: sqlite3.Connection,
    scope: Scope,
    project: Project,
    *,
    error: str = "",
    message: str = "",
    smtp_form_values: dict | None = None,
):
    """项目详情页；与列表页同理，是"校验失败 → 200 重渲染"的落点。

    ``can_edit`` / ``can_manage`` **只决定渲染哪些表单**（体验层）。权限仍然由路由依赖
    每请求重校验——页面隐藏不是安全措施。

    ``can_manage`` 用**能力判断**（``MANAGE_PROJECTS``）而不是 ``user.is_superadmin``：
    今天两者等价（该能力只有超管有），但渲染门槛应与路由门槛、``base.html`` 的导航口径
    （``'manage_projects' in capabilities``）**同源**——写成 ``is_superadmin`` 就多出第三套
    判据，将来出现第二个能力持有者时会分叉（评审 F4）。

    ``smtp_form_values`` 非空时，SMTP 卡片用提交值回显（校验失败场景），密码除外。
    """
    webhook_set, webhook_reason = _webhook_state(project)
    wecom_set, wecom_reason = _wecom_state(project)
    smtp_ctx = _smtp_context(project, smtp_form_values)
    return render(
        request,
        "project_detail.html",
        active="projects",
        project=project,
        targets=targets_dao.count_for_project(scope, conn, project.slug),
        instances=instances_dao.count_for_project(scope, conn, project.slug),
        # 主机巡检（S5）的入口计数：主机清单的唯一权威是 SQLite 的 host_assets
        # （不读任何 hosts.json），所以这里与 targets/instances 同源。
        hosts=len(host_dao.list_assets(scope, conn, project.slug)),
        # 上报模式主机里"已下发、等主机回话"的台数（页面摘要上说出来，免得看成没采）
        pending_hosts=len(agent_dao.list_pending(scope, conn, project.slug)),
        webhook_set=webhook_set,
        webhook_reason=webhook_reason,
        wecom_set=wecom_set,
        wecom_reason=wecom_reason,
        # SMTP 邮件通知卡片上下文（设计稿 §8.1）
        **smtp_ctx,
        # AI 大模型卡片上下文（迁移 0038）：项目选择 + 生效来源，零密文
        **_llm_context(scope, conn, project),
        can_edit=rbac.can(
            request.state.user,
            rbac.Capability.EDIT_PROJECT,
            project_id=project.slug,
            roles=_roles(request),
        ),
        can_manage=rbac.Capability.MANAGE_PROJECTS in _capabilities(request),
        # S3 巡检卡片：最近一次**已完成**（ok/fail）的轮次；scope 用**当前用户**的，
        # 不用 internal_scope（页面只该看到自己有权项目的数据）。
        can_run=rbac.can(
            request.state.user,
            rbac.Capability.RUN_INSPECTION,
            project_id=project.slug,
            roles=_roles(request),
        ),
        # 主机巡检卡片：一键采集全部已启用主机的权限与既有采集路由**同门槛**（EDIT_PROJECT）。
        can_collect_hosts=rbac.can(
            request.state.user,
            rbac.Capability.EDIT_PROJECT,
            project_id=project.slug,
            roles=_roles(request),
        ),
        error=error,
        message=message,
        # 定时巡检卡片：与监控页那张卡**同一份配置**（同一个 `schedule_view` 计算）。
        schedule=schedule_view(scope, conn, project.slug),
        **_run_cards_context(scope, conn, project.slug),
        # 消息推送场景复选框（迁移 0048）：顺序与中文名都取自 models 的单源常量，
        # 模板只负责渲染，不硬编码三个 key。
        notify_scenes=project.notify_scenes,
        notify_scene_options=[
            (key, NOTIFY_SCENE_LABELS[key]) for key in NOTIFY_SCENES
        ],
    )


def _host_collect_summary(conn: sqlite3.Connection, slug: str) -> dict:
    """主机巡检卡片的摘要：上次采集时间 + 成功/未能采全/从未采集的台数。

    **口径只能落在已落库的事实上**：`host_metrics` 只存**成功**的指标（失败的只进采集
    返回值，不落库 ⇒ "哪台失败了"在这里查不到）。所以"成功"= 已启用主机里最近一次采集
    写下了**全部 14 个**指标（``host_collect.TOTAL_METRICS``）的那几台；其余统一算
    "未能采全"，逐台明细去采集页看。停用主机不计入（停用 = 不纳入巡检范围）。

    一条 SQL（关联子查询取每台主机最近一次采集时间）而不是 N 条查询：主机数没有上限，
    页面渲染不该按台数线性放大 SQL 次数。
    """
    from .. import host_collect

    total = host_collect.TOTAL_METRICS
    rows = conn.execute(
        """
        SELECT COUNT(*) AS hosts,
               COUNT(latest) AS collected,
               MAX(latest) AS latest_at,
               COALESCE(SUM(CASE WHEN n = ? THEN 1 ELSE 0 END), 0) AS ok
        FROM (
            SELECT a.ip,
                   (SELECT MAX(m.collected_at) FROM host_metrics m
                     WHERE m.scope = a.scope AND m.ip = a.ip) AS latest,
                   (SELECT COUNT(*) FROM host_metrics m
                     WHERE m.scope = a.scope AND m.ip = a.ip
                       AND m.collected_at = (SELECT MAX(m2.collected_at) FROM host_metrics m2
                                              WHERE m2.scope = a.scope AND m2.ip = a.ip)) AS n
              FROM host_assets a
             WHERE a.scope = ? AND a.enabled = 1
        )
        """,
        (total, slug),
    ).fetchone()
    hosts = int(rows["hosts"] or 0)
    collected = int(rows["collected"] or 0)
    ok = int(rows["ok"] or 0)
    return {
        "hosts": hosts,
        "ok": ok,
        "short": collected - ok,
        "never": hosts - collected,
        "latest_at": rows["latest_at"],
    }


def _run_cards_context(scope: Scope, conn: sqlite3.Connection, slug: str) -> dict:
    """三张巡检卡片共用的上下文：**都指向同一轮一键巡检**。

    用户口径："一键巡检 = 同时执行 http 巡检、数据库巡检和主机巡检"。所以卡片不该各查各的
    轮次（早先 HTTP/数据库两卡按 `kind` 过滤、主机卡看"上一次采集"，结果是一键巡检跑完后
    数据库卡片仍显示"还没有记录"，看起来像只跑了 HTTP）。

    现在：**一轮 = 一份结果**。三张卡片都拿这一轮，
    ``run_parts`` 给出这一轮各部分各有多少项（从 `item_result` 数出来），
    ``host_summary`` 给出这一轮采到的主机台账（没有主机部分时为空）。

    ⚠️ 主机台账**只读**（`host_run_summary` 不采集）：页面渲染绝不能触发 SSH。
    新采集要等下一轮巡检或用户在监控页手动点。
    """
    from ..dao import inspection_runs as runs_dao
    from ..dao import item_results as results_dao

    latest = runs_dao.latest_completed(scope, slug, conn=conn)
    run = dict(latest) if latest is not None else None
    parts = {"http": 0, "db": 0}
    host_summary = _host_collect_summary(conn, slug)
    if run is not None:
        for row in results_dao.list_for_run(run["id"], conn=conn):
            if row["kind"] in parts:
                parts[row["kind"]] += 1
        run["parts"] = dict(parts)
        host_summary = host_run_summary(run["id"], conn=conn) or host_summary
    # 该项目**正在跑**的轮次（2026-11-22）：一键巡检卡片用"正在巡检 → 查看明细进度"
    # 替代提交按钮（全局并发 1，此刻再点必然被跳过）。阶段标签取内存注册表，
    # 没有条目（worker 尚未登记）就只显示"正在巡检"。
    #
    # 判据是**进程内有没有活动执行器**（``executor.can_stop``），不是光看行状态：
    # 进程重启遗留的孤儿 ``running`` 行没有执行器、全局执行锁其实空闲，
    # 再钉成"正在巡检"会让用户以为跑不了（提交按钮被顶掉，可新一轮其实起得来）。
    from .. import executor

    running = runs_dao.latest_running(scope, slug, conn=conn)
    running_run = dict(running) if running is not None else None
    running_phase = ""
    if running_run is not None:
        if executor.can_stop(int(running_run["id"])):
            live = executor.live_progress(int(running_run["id"]))
            running_phase = (live or {}).get("phase_label") or ""
        else:
            # 孤儿行：当作"没有在跑"，卡片回到提交按钮
            running_run = None
    return {
        # 三张卡片共用同一轮：HTTP / 数据库两处都指向它
        "latest_http_run": run,
        "latest_db_run": run,
        "host_run": run,
        "run_parts": parts,
        "host_summary": host_summary,
        "running_run": running_run,
        "running_phase": running_phase,
    }


def host_run_summary(run_id: int, *, conn: sqlite3.Connection) -> dict | None:
    """从某一轮的**主机快照**（`item_result` 的 `kind='hosts'` 行）还原主机台账。

    没有这一行（`kind='hosts'` 的快照是 S3+ 才有的、或该轮没采主机）→ ``None``，
    调用方回落到"最近一次采集"的口径。
    """
    from ..dao import item_results as results_dao

    snapshot = results_dao.snapshot_for_run(run_id, conn=conn)
    if not snapshot:
        return None
    hosts = (snapshot.get("hosts") or {}).get("hosts")
    if not hosts:
        return None

    def _class(host: dict) -> str:
        # 现算结论（`over_threshold` 已不再产出/落库）；红只留给"这台没采到"。
        kind = host_verdict(host.get("summary")).kind
        if kind == KIND_UNKNOWN:
            return "fail"
        return "warn" if kind in (KIND_BAD, KIND_WATCH) else "ok"

    counts = {"hosts": len(hosts), "ok": 0, "warn": 0, "short": 0, "never": 0}
    for host in hosts:
        cls = _class(host)
        if cls == "ok":
            counts["ok"] += 1
        elif cls == "warn":
            counts["warn"] += 1
        else:
            counts["never"] += 1
    counts["latest_at"] = _latest_host_collected_at(conn, hosts)
    return counts


def _latest_host_collected_at(conn: sqlite3.Connection, hosts: list[dict]) -> str:
    """该轮主机台账里最新的一条采集时间（只用于卡片一行摘要）。"""
    ips = [host.get("ip") for host in hosts if host.get("ip")]
    if not ips:
        return ""
    placeholders = ",".join("?" for _ in ips)
    row = conn.execute(
        f"SELECT MAX(collected_at) AS latest FROM host_metrics WHERE ip IN ({placeholders})",
        ips,
    ).fetchone()
    return (row["latest"] if row else "") or ""


def _duplicate_name(
    conn: sqlite3.Connection, scope: Scope, name: str, *, exclude: str = ""
) -> bool:
    """项目名是否已被占用（在**可见范围**内查，避免用报错文案泄露看不见的项目存在性）。

    服务端的项目名是给人看的稳定标识（报告文件名也用它），允许重名只会让运维分不清；
    ``core`` 本身不禁止重名，所以这条校验落在路由层。代价：项目管理员改的名若撞上
    **自己看不见**的项目，这里查不出来——见偏差记录的遗留顾虑。
    """
    return any(
        project.name == name and project.slug != exclude
        for project in projects_dao.list_visible(scope, conn)
    )


# ---------- 列表 / 新建 ----------


@router.get("/projects")
def projects_page(
    request: Request,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """登录即可看；**列表按 scope 过滤**（超管不受限，其余只看被授权项目）。

    ``?imported=1&…``（Task 13 导入成功后的 PRG 落点）由 ``routes_bundle.imported_summary``
    折成中文摘要——它只认**整数计数**，查询串里的文本绝不进页面；备份目录的绝对路径只对
    具备 ``MANAGE_PROJECTS`` 的用户渲染（评审 F2）。
    """
    can_manage_projects = rbac.Capability.MANAGE_PROJECTS in _capabilities(request)
    return _list_page(
        request, conn, scope,
        message=imported_summary(request.query_params, can_manage_projects=can_manage_projects),
    )


@router.post("/projects", dependencies=_REQUIRE_MANAGE_PROJECTS)
def create_project(
    request: Request,
    name: str = Form(""),
    customer: str = Form(""),
    note: str = Form(""),
    slug: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新建项目（**只有超管**）：走 ``projects_dao.create`` 单一写入点（建目录 + 写 json + 插行）。

    校验失败 → **200** 重渲染列表 + 中文 error；``slug`` 留空由 ``core`` 分配（``p-000N``）。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    name = name.strip()
    slug = slug.strip()
    if not name:
        return _list_page(request, conn, scope, error="项目名称不能为空")
    if _duplicate_name(conn, scope, name):
        return _list_page(request, conn, scope, error=f"项目名称已存在：{name}")
    try:
        project = projects_dao.create(
            scope, conn, name=name, customer=customer, note=note, slug=slug or None
        )
    except (ValueError, projects_dao.ProjectWriteError) as exc:
        # ValueError = 名称为空；ProjectWriteError = slug 非法 / 已被占用（中文可操作文案）
        return _list_page(request, conn, scope, error=str(exc))
    audit_dao.record(
        conn,
        action="create_project",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"name": project.name, "slug": project.slug, "customer": project.customer},
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/projects")


# ---------- 详情 / 元数据 ----------


@router.get("/projects/{project_id}", dependencies=_REQUIRE_VIEW)
def project_detail(
    request: Request,
    project_id: str,
    schedule: str = "",
    smtp: str = "",
    wecom: str = "",
    llm: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """详情页（``VIEW_REPORTS``）。越权/不存在都由依赖或下面这一行收敛成同一个 404 页。

    ``?schedule=`` 是**保存定时巡检后的回跳标记**（`routes_monitoring.save_schedule`
    只写 `ok` / `bad` 两个字面量）。它是闭集：未知值什么提示都不显示，
    也**不回显**查询串里的内容。

    ``?smtp=`` 是**保存/清空 SMTP 配置后的回跳标记**（只认 `saved` / `cleared`）。
    ``?llm=`` 是**保存 AI 大模型选择后的回跳标记**（迁移 0038，只认 `saved`）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    message = error = ""
    if schedule == "ok":
        message = "定时巡检配置已保存（同一时刻也会跑主机采集）"
    elif schedule == "bad":
        error = "时刻格式必须是 HH:MM（24 小时制），请重新填写，配置未保存"
    # SMTP 回跳标记（闭集：只认 saved / cleared，未知值不提示、不回显）
    if smtp == "saved":
        message = "邮件通知配置已保存，下一轮巡检 / 下一条告警生效"
    elif smtp == "cleared":
        message = "邮件通知配置已清空，不再发送邮件"
    if llm == "saved":
        message = "AI 大模型选择已保存，下一轮 AI 摘要 / 解读生效"
    if wecom == "saved":
        message = "企业微信告警通知配置已保存"
    elif wecom == "cleared":
        message = "企业微信告警通知配置已清空"
    elif wecom == "test":
        message = "企业微信测试通知已发送，请查看群聊"
    return _detail_page(request, conn, scope, project, error=error, message=message)


@router.post("/projects/{project_id}", dependencies=_REQUIRE_EDIT)
def update_project(
    request: Request,
    project_id: str,
    name: str = Form(""),
    customer: str = Form(""),
    note: str = Form(""),
    enabled: str = Form(""),
    # 16 个导航入口复选框（字段名 = module_ + key 中 - 换 _；FastAPI 要求逐个声明）
    module_targets: str = Form(""),
    module_instances: str = Form(""),
    module_monitoring: str = Form(""),
    module_flink: str = Form(""),
    module_rocketmq: str = Form(""),
    module_k8s: str = Form(""),
    module_logs: str = Form(""),
    module_ngx: str = Form(""),
    module_api_stats: str = Form(""),
    module_sync_check: str = Form(""),
    module_table_stats: str = Form(""),
    module_cmdb: str = Form(""),
    module_deploy: str = Form(""),
    module_alerts: str = Form(""),
    module_todos: str = Form(""),
    module_trend: str = Form(""),
    module_reports: str = Form(""),
    # 哨兵：新版元数据表单带此隐藏字段；老客户端 / 只改名的 POST 不带 → 视为"不改导航配置"。
    # HTML checkbox 全不勾选时浏览器不发字段，与"老客户端不带字段"字节相同，必须靠哨兵区分：
    # 带哨兵 = 用户确实在改导航配置（即使全空 → 全关 → DAO 拒绝）；不带 = 保持原值。
    modules_present: str = Form(""),
    # 三个推送场景复选框（迁移 0048；字段名 = notify_ + 场景 key 中 - 换 _）
    notify_run_failure: str = Form(""),
    notify_ops_todo: str = Form(""),
    notify_sync_check: str = Form(""),
    # 哨兵：与 modules_present 同理——三个场景**全关**与"老客户端不带字段"字节相同，
    # 必须靠哨兵区分"用户确实全关了"和"这个请求不涉及推送配置"。
    notify_present: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """改名 / 客户 / 备注 / 启停 / 导航入口启用（``EDIT_PROJECT``）。slug 与 project_id 永不变。

    改名走 ``projects_dao.update_metadata``（内部**先写 json 再刷表**，Task 5 已定），
    路由层不写任何 SQL。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    name = name.strip()
    if not name:
        return _detail_page(request, conn, scope, project, error="项目名称不能为空")
    if _duplicate_name(conn, scope, name, exclude=project_id):
        return _detail_page(request, conn, scope, project, error=f"项目名称已存在：{name}")

    # 收集 16 个导航入口复选框（勾选送 value="1"，未勾选时浏览器不发该字段 = 空串）。
    # 字段名先收进 dict 再按闭集循环取值，避免 16 行硬编码（字段声明是 FastAPI 的
    # 形状要求，收集逻辑走单源常量）。
    module_fields = {
        "targets": module_targets,
        "instances": module_instances,
        "monitoring": module_monitoring,
        "flink": module_flink,
        "rocketmq": module_rocketmq,
        "k8s": module_k8s,
        "logs": module_logs,
        "ngx": module_ngx,
        "api-stats": module_api_stats,
        "sync-check": module_sync_check,
        "table-stats": module_table_stats,
        "cmdb": module_cmdb,
        "deploy": module_deploy,
        "alerts": module_alerts,
        "todos": module_todos,
        "trend": module_trend,
        "reports": module_reports,
    }
    # 只有带哨兵才处理导航配置；不带（老客户端 / 只改名）→ None = DAO 不改这一项。
    enabled_modules: list[str] | None = None
    if _checked(modules_present):
        enabled_modules = [
            key for key in projects_dao.PROJECT_NAV_MODULES
            if _checked(module_fields.get(key))
        ]

    # 推送场景同理：带哨兵才处理；不带 → None = 保持原值。
    # 三个场景全关是**合法**配置（项目静默），所以这里不做"至少保留一个"的校验。
    notify_fields = {
        "run_failure": notify_run_failure,
        "ops_todo": notify_ops_todo,
        "sync_check": notify_sync_check,
    }
    notify_scenes: list[str] | None = None
    if _checked(notify_present):
        notify_scenes = [
            key for key in projects_dao.PROJECT_NOTIFY_SCENES
            if _checked(notify_fields.get(key))
        ]

    before = (
        project.name, project.customer, project.note, project.enabled,
        list(project.enabled_modules), list(project.notify_scenes),
    )
    try:
        updated = projects_dao.update_metadata(
            scope,
            conn,
            project_id,
            name=name,
            customer=customer,
            note=note,
            enabled=_checked(enabled),
            enabled_modules=enabled_modules,
            notify_scenes=notify_scenes,
        )
    except (ValueError, projects_dao.ProjectNotFoundError) as exc:
        return _detail_page(request, conn, scope, project, error=str(exc))

    fields = ("name", "customer", "note", "enabled", "enabled_modules", "notify_scenes")
    changed = [
        field
        for field, old, new in zip(
            fields,
            before,
            (
                updated.name, updated.customer, updated.note, updated.enabled,
                list(updated.enabled_modules), list(updated.notify_scenes),
            ),
        )
        if old != new
    ]
    # detail 键集合保持与审计键表守卫一致：enabled_modules / notify_scenes 只在**本次
    # 确实提交了对应配置**（带各自哨兵）时才记；老客户端 / 只改名的 POST 不带哨兵 →
    # 不产生新键，键表不变（无敏感面：都是闭集 key）。
    detail = {"changed": changed, "enabled": updated.enabled}
    if _checked(modules_present):
        detail["enabled_modules"] = updated.enabled_modules
    if _checked(notify_present):
        detail["notify_scenes"] = updated.notify_scenes
    audit_dao.record(
        conn,
        action="update_project",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail=detail,
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}")


# ---------- 飞书 webhook（密文） ----------


@router.post("/projects/{project_id}/webhook", dependencies=_REQUIRE_EDIT)
def set_project_webhook(
    request: Request,
    project_id: str,
    webhook: str = Form(""),
    clear_webhook: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """设置 / 清空 webhook（``EDIT_PROJECT``）。

    表单形状与 Task 12 的口令表单同款：**留空 = 不修改**（不写库、不插审计）；勾「清空」=
    置空（勾选时**忽略**输入框，显式清空优先）；否则覆盖。

    ⚠️ 但对**值**的处理与口令**不同**：这里 ``webhook.strip()`` 是安全的（**URL 语义允许
    strip**，首尾空白无意义），而 Task 4/Task 12 的硬要求是**口令绝不 strip**（空白可以是
    合法口令字符，``" "`` 必须原样加密）。别把这里的 strip 当成口令也该 strip 的先例。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    if _checked(clear_webhook):
        token, state = "", "cleared"
    else:
        token, state = webhook.strip(), "set"
        if not token:
            return _redirect(request, f"/projects/{project_id}")
        errors = validate_feishu_webhook(token)
        if errors:
            return _detail_page(request, conn, scope, project, error="；".join(errors))

    try:
        # 不显式传 master_key：DAO 默认按调用时读密钥文件，与页面读取（load_master_key）
        # 同源，密钥不可读时就中文报错，而不是写进一份谁也解不开的密文。
        projects_dao.set_webhook_enc(scope, conn, project_id, token)
    except projects_dao.SecretKeyUnavailableError as exc:
        return _detail_page(request, conn, scope, project, error=str(exc))
    audit_dao.record(
        conn,
        action="set_project_webhook",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        # ⚠️ 只有 set / cleared，**绝不放地址明文**（Task 15 的硬要求）
        detail={"state": state},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}")


# ---------- 飞书通知 ----------


@router.post("/projects/{project_id}/webhook/test", dependencies=_REQUIRE_EDIT)
def test_webhook(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """给项目 webhook 发一条**测试通知**（``EDIT_PROJECT``）。

    为什么需要它：通知只在"巡检异常"时才发，而配错了 webhook（地址过期、机器人被移出群）
    平时看不出来 —— 真出事那天才发现没推出去。这个按钮让运维**当场**验证一次。

    诚实的失败方向：未配置 / 密文解不开 / 发送失败都走 ``200 重渲染 + 中文原因``
    （与"校验失败 200 原地重渲染"的既有口径一致），不 303、不 500。
    """
    from .. import notify as notify_mod

    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    webhook, reason = notify_mod._webhook_for(project.slug, conn=conn)
    if not webhook:
        return _detail_page(request, conn, scope, project, error=reason)
    errors = validate_feishu_webhook(webhook)
    if errors:
        return _detail_page(request, conn, scope, project, error="；".join(errors))

    text = f"【IIMS 测试通知】{project.name}\n如果你看到这条，说明本项目的飞书回调可用。"
    try:
        notify_mod._send_feishu(webhook, text)
    except Exception as exc:  # noqa: BLE001 —— 发送失败是**预期内**的运维结果，不是 500
        # 异常可能包含 webhook URL；页面只给固定文案，日志只记录异常类型。
        _logger.warning("项目 %s 飞书测试通知失败：%s", project.slug, type(exc).__name__)
        return _detail_page(
            request,
            conn,
            scope,
            project,
            error="测试通知发送失败，请检查 webhook 配置或网络",
        )

    audit_dao.record(
        conn,
        action="test_webhook",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"state": "ok"},
        ip=deps.client_ip(request),
    )
    return _detail_page(request, conn, scope, project, message="测试通知已发送，请查看飞书群")


# ---------- 企业微信机器人 webhook（密文） ----------


@router.post("/projects/{project_id}/wecom-webhook", dependencies=_REQUIRE_EDIT)
def set_project_wecom_webhook(
    request: Request,
    project_id: str,
    webhook: str = Form(""),
    clear_webhook: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """设置或清空企业微信消息推送（群机器人）地址。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    if _checked(clear_webhook):
        token, state = "", "cleared"
    elif webhook.strip() == "":
        return _redirect(request, f"/projects/{project_id}")
    else:
        token, state = webhook.strip(), "set"
        errors = wecom_notify.validate_wecom_webhook(token)
        if errors:
            return _detail_page(request, conn, scope, project, error=errors[0])
    try:
        projects_dao.set_wecom_webhook_enc(scope, conn, project_id, token)
    except projects_dao.SecretKeyUnavailableError as exc:
        return _detail_page(request, conn, scope, project, error=str(exc))
    audit_dao.record(
        conn,
        action="set_project_wecom_webhook",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={"state": state},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}?wecom={state if state == 'cleared' else 'saved'}")


@router.post("/projects/{project_id}/wecom-webhook/test", dependencies=_REQUIRE_EDIT)
def test_wecom_webhook(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """向企业微信机器人发送固定测试消息。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    webhook, reason = project_notify.decrypt_wecom_webhook(project.slug, conn=conn)
    if not webhook:
        audit_dao.record(
            conn, action="test_wecom_webhook", user_id=user.id,
            object_type="project", object_id=project_id, project_id=project_id,
            detail={"state": "failed"}, ip=deps.client_ip(request),
        )
        return _detail_page(request, conn, scope, project, error=reason)
    try:
        content = f"**IIMS 测试通知**\n> 项目：{project.name}\n> 企业微信告警通知配置可用。"
        wecom_notify.send_wecom_webhook(webhook, content)
    except Exception as exc:  # noqa: BLE001
        audit_dao.record(
            conn, action="test_wecom_webhook", user_id=user.id,
            object_type="project", object_id=project_id, project_id=project_id,
            detail={"state": "failed"}, ip=deps.client_ip(request),
        )
        _logger.warning("项目 %s 企业微信测试通知失败：%s", project.slug, type(exc).__name__)
        return _detail_page(
            request,
            conn,
            scope,
            project,
            error="企业微信测试通知发送失败，请检查 webhook 配置或网络",
        )
    audit_dao.record(
        conn,
        action="test_wecom_webhook",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={"state": "ok"},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}?wecom=test")


# ---------- SMTP 邮件通知配置 ----------


@router.post("/projects/{project_id}/smtp", dependencies=_REQUIRE_EDIT)
def set_smtp_config_route(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    host: str = Form(""),
    port: str = Form("465"),
    user: str = Form(""),
    password: str = Form(""),
    clear_password: str = Form(""),
    from_addr: str = Form(""),
    use_tls: str = Form(""),
    recipients: str = Form(""),
    clear_smtp: str = Form(""),
    user_obj: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存或清空 SMTP 邮件通知配置（``EDIT_PROJECT``）。

    密码处理三分支（设计稿 §6.1）：
    - 勾选「清空配置」→ 全部字段置空，密码密文清空；
    - 勾选「清空密码」→ 密码密文置空，其他字段保留；
    - 密码输入框留空且未勾选清空 → ``preserve_password=True``，原密文不变；
    - 密码输入框有值 → 加密后写入。
    """
    from ..smtp_settings import normalize_recipients, validate_smtp_form

    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    # 清空配置分支
    if _checked(clear_smtp):
        try:
            projects_dao.set_smtp_config(
                scope, conn, project_id,
                host="", port=465, user="", password="", from_addr="",
                use_tls=True, recipients="", preserve_password=False,
            )
        except projects_dao.SecretKeyUnavailableError as exc:
            return _detail_page(request, conn, scope, project, error=str(exc))
        audit_dao.record(
            conn,
            action="set_smtp_config",
            user_id=user_obj.id,
            object_type="project",
            object_id=project_id,
            project_id=project_id,
            detail={"state": "cleared", "host": "", "port": 465, "use_tls": True,
                    "recipients_count": 0, "password_state": "cleared"},
            ip=deps.client_ip(request),
        )
        return _redirect(request, f"/projects/{project_id}?smtp=cleared")

    # 表单校验（密码不 strip）
    form_values = {
        "host": host, "port": port, "user": user, "password": password,
        "from_addr": from_addr, "recipients": recipients,
        "use_tls": "1" if _checked(use_tls) else "",
    }
    errors = validate_smtp_form(form_values)
    if errors:
        # 校验失败：回显用户输入（密码除外），列出所有字段错误
        all_errors = "；".join(errors.values())
        # 构造回显值（密码永远不回显）
        echo_values = {k: v for k, v in form_values.items() if k != "password"}
        return _detail_page(
            request, conn, scope, project,
            error=all_errors,
            smtp_form_values=echo_values,
        )

    # 密码处理逻辑
    existing_cfg = projects_dao.smtp_config(scope, conn, project_id)
    existing_password_enc = existing_cfg.get("password_enc", "")

    if _checked(clear_password):
        # 勾选清空密码：密文置空
        pwd_to_save = ""
        preserve = False
        password_state = "cleared"
    elif password:
        # 填写了新密码：加密后写入
        pwd_to_save = password
        preserve = False
        password_state = "set"
    elif existing_password_enc:
        # 密码留空且原有密文：保留
        pwd_to_save = ""
        preserve = True
        password_state = "kept"
    else:
        # 密码留空且原无密文：不设置（匿名场景）
        pwd_to_save = ""
        preserve = False
        password_state = "unset"

    # 收件人规范化
    normalized = normalize_recipients(recipients)
    recipients_stored = ", ".join(normalized)

    # 端口与 TLS
    port_int = int(port) if port else 465
    tls_bool = _checked(use_tls)

    try:
        projects_dao.set_smtp_config(
            scope, conn, project_id,
            host=host.strip(),
            port=port_int,
            user=user.strip(),
            password=pwd_to_save,
            from_addr=from_addr.strip(),
            use_tls=tls_bool,
            recipients=recipients_stored,
            preserve_password=preserve,
        )
    except projects_dao.SecretKeyUnavailableError as exc:
        return _detail_page(request, conn, scope, project, error=str(exc))

    audit_dao.record(
        conn,
        action="set_smtp_config",
        user_id=user_obj.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={
            "state": "saved",
            "host": host.strip(),
            "port": port_int,
            "use_tls": tls_bool,
            "recipients_count": len(normalized),
            "password_state": password_state,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}?smtp=saved")


@router.post("/projects/{project_id}/llm", dependencies=_REQUIRE_EDIT)
def set_project_llm_route(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    model_row_id: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """保存项目级大模型选择（迁移 0038，``EDIT_PROJECT``）。

    ``model_row_id`` 是 ``llm_model.id`` 行 id：空串 = 清除选择（跟随全局默认）。
    供应商清单本身是**全局**事实（模型设置页维护），项目级只做选择——零密文。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    model_row_id = (model_row_id or "").strip()
    try:
        llm_settings_dao.set_project_model(scope, conn, project_id, model_row_id)
    except llm_settings_dao.ModelNotFoundError:
        return _detail_page(
            request, conn, scope, project,
            error="所选模型不存在或已被删除，请刷新页面重选",
        )
    detail: dict = {"state": "selected" if model_row_id else "cleared", "model": ""}
    if model_row_id:
        found = llm_settings_dao.get_model(conn, model_row_id)
        detail["model"] = found["model"]["model_id"] if found else ""
    audit_dao.record(
        conn,
        action="set_project_llm",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail=detail,
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"/projects/{project_id}?llm=saved")


@router.post("/projects/{project_id}/smtp/test", dependencies=_REQUIRE_EDIT)
def test_smtp(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    test_recipients: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """发送 SMTP 配置测试邮件（``EDIT_PROJECT``）。

    使用**已保存**的配置；测试收件人覆盖仅影响本次发送。
    失败走 ``200 重渲染 + 中文归类原因``，不 500、不审计失败、不回显密码。
    """
    from .. import email_notify
    from ..smtp_settings import normalize_recipients, validate_recipients

    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    # 解析测试收件人覆盖
    override_list = normalize_recipients(test_recipients) if test_recipients.strip() else None

    # 校验测试收件人（如果有覆盖）—— 与保存路径共用 validate_recipients，单一实现源
    if test_recipients.strip():
        recipients_error = validate_recipients(test_recipients)
        if recipients_error:
            return _detail_page(
                request, conn, scope, project,
                error=f"测试收件人非法：{recipients_error}",
            )

    outcome = email_notify.send_smtp_test_email(
        project.slug, conn=conn, test_recipients=override_list,
    )

    if outcome.sent:
        audit_dao.record(
            conn,
            action="test_smtp",
            user_id=user.id,
            object_type="project",
            object_id=project_id,  # 统一用 project_id，与 webhook 路由同口径
            project_id=project_id,
            detail={
                "state": "ok",
                "recipients_count": len(override_list) if override_list else len(normalize_recipients(
                    getattr(project, "smtp_recipients", "") or ""
                )),
                "override": override_list is not None,
            },
            ip=deps.client_ip(request),
        )
        return _detail_page(request, conn, scope, project, message=outcome.reason)
    else:
        # 失败：reason 已经由 classify_smtp_error 归类，加前缀后显示（§5.7 文案）
        return _detail_page(
            request, conn, scope, project,
            error=f"测试邮件发送失败：{outcome.reason}",
        )


# ---------- 删除 ----------


@router.post("/projects/{project_id}/delete", dependencies=_REQUIRE_MANAGE_PROJECTS)
def delete_project(
    request: Request,
    project_id: str,
    delete_reports: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """删除项目（**全局 MANAGE_PROJECTS**，只有超管）：json 条目 + 配置目录 + 表行。

    ``delete_reports`` 是显式复选框，默认**保留**报告（与 ``core.projects.delete_project``
    的默认一致）。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    removed_reports = _checked(delete_reports)
    if not projects_dao.delete(scope, conn, project_id, delete_reports=removed_reports):
        return _not_found(request)
    audit_dao.record(
        conn,
        action="delete_project",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={"name": project.name, "delete_reports": removed_reports},
        ip=deps.client_ip(request),
    )
    return _redirect(request, "/projects")


# ---------- 导出：配置包（单项目 / 批量） ----------
#
# 两条路由都**不落盘**：信封在内存里生成后直接作为 JSON 响应体交给浏览器下载。
# `core_bundle.seal_envelope()` 是"内存出包"的唯一公开入口（信封里的 `contains_secrets`
# 由它按 payload 实际内容判定，不在路由里重写一份判断）。


def _wants_json(request: Request) -> bool:
    """请求是否来自导出模态框（`fetch`，带 `X-Requested-With`）。"""
    return request.headers.get("x-requested-with", "").strip().lower() == "xmlhttprequest"


def _export_error(request: Request, message: str, *, fallback):
    """导出失败：模态框（XHR）回 **JSON**，普通表单回**重渲染的 HTML 页**。

    为什么必须分两种形状：模态框用 `fetch` 提交，只能靠响应形状判成败，而 FastAPI 对
    `HTTPException`（如 CSRF 400，见 `deps.check_csrf`）回的**也是 JSON**——与成功响应
    同类型、不同形状。前端只按 Content-Type 判断就会把失败当成功（症状：下载一个名为
    `undefined` 的文件，且用户看不到任何错误）。所以对 XHR 请求我们**自己**回一个带
    `error` 字段的 JSON，让"失败"在结构上可判别。

    `fallback(message)` 负责非 XHR 的 HTML 重渲染——"校验失败 → 200 重渲染"是既有口径，
    有既有用例钉着，不在这里改。
    """
    if _wants_json(request):
        return JSONResponse({"error": message}, status_code=400)
    return fallback(message)


def _export_item_count(scope: Scope, conn: sqlite3.Connection, slug: str) -> int:
    """一个项目的导出条目数：应用巡检 + 数据库巡检 + 主机资产。

    与 ``core_bundle.BundleProject.item_count()`` **同口径**（含主机）：审计里的
    ``item_count`` 必须和包自己的计数一致，否则"导出了多少条"在两处各说各话。
    """
    return (
        targets_dao.count_for_project(scope, conn, slug)
        + instances_dao.count_for_project(scope, conn, slug)
        + host_dao.count_for_project(scope, conn, slug)
    )


def _export_agent_token_count(scope: Scope, conn: sqlite3.Connection, slug: str) -> int:
    """一个项目随包导出的上报令牌哈希个数（审计计数；哈希本身绝不进审计）。

    与 ``bundle_export._host_to_dict`` 的口径一致：``token_hash`` 非空才算——
    吊销后哈希为空串的行不占数。
    """
    return sum(
        1 for row in agent_dao.list_agents(scope, conn, slug) if row.token_hash
    )


@router.post("/projects/{project_id}/export/bundle", dependencies=_REQUIRE_EDIT)
def export_project_bundle(
    request: Request,
    project_id: str,
    passphrase: str = Form(""),
    include_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """导出项目配置为加密配置包（浏览器下载，不落盘）。

    权限：``EDIT_PROJECT``（项目级）。
    返回 JSON：``{ "data": envelope_json, "filename": "slug_YYYYMMDD-HHMMSS.iims.json",
    "project_count": 1 }``。写入审计记录。

    实现要点：
    - 口令必须非空（与 ``core.export_bundle`` 一致）：普通表单 200 重渲染 + 中文错误，
      模态框（XHR）则回 400 + ``{"error": ...}``（见 :func:`_export_error`）；
    - 信封的 ``contains_secrets`` 由 ``core_bundle.seal_envelope`` 按 payload 实际内容判定，
      不受表单勾选状态影响。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    def _detail_error(message: str):
        return _detail_page(request, conn, scope, project, error=message)

    if not passphrase.strip():
        return _export_error(
            request, "导出配置包必须设置口令", fallback=_detail_error
        )

    include_secrets_flag = _checked(include_secrets)
    # 数据源是 SQLite 表（DAO），不是磁盘的 targets.json / db_instances.json / share.json。
    # 用 ``core_bundle.build_payload`` 会在服务端静默导出空包（磁盘文件不存在），所以走
    # ``bundle_export`` 的表口径版本。两者的 payload 形态逐字段对齐（见
    # ``iims_server/bundle_export.py`` 的 docstring）。
    #
    # 若用户请求包含凭据而密钥不可读，**直接报错**：再让 ``build_payload`` 静默把 password /
    # webhook 字段都吃掉，审计上写着"包含凭据"但实际为空，是把加密失败伪装成用户没设置。
    # ``include_secrets=False`` 时不读密钥（adapter 也不解密）。
    # 密钥**按调用时**读文件，与 `_webhook_state` 同一条约定（`app.state.master_key` 是
    # 启动期快照，密钥轮换后就与磁盘脱钩）。
    master_key = secretstore.load_master_key() if include_secrets_flag else b""
    if include_secrets_flag and master_key is None:
        return _export_error(
            request,
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），"
            "无法导出包含凭据的配置包",
            fallback=_detail_error,
        )
    payload = bundle_export.build_payload(
        [project], conn, scope, master_key=master_key, include_secrets=include_secrets_flag,
    )
    envelope = core_bundle.seal_envelope(payload, passphrase)

    audit_dao.record(
        conn,
        action="export_bundle",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={
            "include_secrets": include_secrets_flag,
            "project_count": 1,
            # 条目数 = 应用巡检 + 数据库巡检 + 主机资产，与包的 `item_count()` 同口径
            "item_count": _export_item_count(scope, conn, project_id),
            # 随包导出的上报令牌哈希个数（令牌哈希不受 include_secrets 控制）
            "agent_tokens": _export_agent_token_count(scope, conn, project_id),
            # 与批量路由**同一个键集合**（单项目就是一个元素的列表）：同一个 action 的
            # detail 形状只在**一处**定义，审计键表守卫才有意义。
            "slugs": [project_id],
        },
        ip=deps.client_ip(request),
    )

    return JSONResponse({
        "data": json.dumps(envelope, ensure_ascii=False),
        "filename": f"{project_id}_{time.strftime('%Y%m%d-%H%M%S')}.iims.json",
        "project_count": 1,
    })


# ---------- 导出：批量多项目配置包 ----------


@router.post("/projects/export/bundle")
def export_multiple_bundles(
    request: Request,
    slugs: str = Form(""),  # 逗号分隔的项目 slug 列表
    passphrase: str = Form(""),
    include_secrets: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """批量导出多个项目配置为加密配置包（浏览器下载，不落盘）。

    权限：``EDIT_PROJECT``（每个导出的项目都要校验）。
    返回 JSON：``{ "data": envelope_json, "filename": "batch_YYYYMMDD-HHMMSS.iims.json",
    "project_count": N, "projects": [{"slug", "name"}] }``——回带**实际导出**的项目清单，
    让页面能对"勾了 3 个、只导出 1 个"（其余无编辑权限）如实说明，而不是让用户以为都导出了。

    **路由级门外检查**（先于业务校验）：调用方**完全没有** ``EDIT_PROJECT`` 能力 ⇒ 整体
    **404**（与"无项目级能力且已登录半边"那条 404 口径一致；见
    ``test_every_project_scoped_write_route_is_404_for_an_outsider``）。**不**挂
    ``_REQUIRE_EDIT``：``deps.require_project`` 只从路径参数取 ``project_id``，本路由没有
    ``{project_id}``，硬挂会 500（``RuntimeError``，参见 ``deps.py`` 第 247-250 行的响亮失败）。

    单个 slug 的过滤（"无权限 / 不存在的项目静默跳过、不报存在性 oracle"）落在循环里 ——
    与 ``export_project_bundle`` 的隐式 404 是同一原则：不让旁观者从响应差异里反推出
    "哪些 slug 存在但我没权限"。
    """
    deps.check_csrf(request, csrf_token)

    # 解析 slugs：**去重且保序**。手写的 POST 可以带一堆重复 slug（"p, p, p, …"），不去重
    # 就会把同一个项目重复放进 payload——既白跑若干轮 DAO 查询、又让包内条目数虚高，
    # 而且能让服务端产出一个**自己都读不回来**的包（见下面的上限校验）。
    slug_list = list(dict.fromkeys(s.strip() for s in slugs.split(",") if s.strip()))

    # 门外：当前用户**完全没有** ``EDIT_PROJECT`` 能力 ⇒ 404。
    # 与单项目 export 的 ``_REQUIRE_EDIT`` 同口径（已登录半边越权一律 404）；区别在于
    # 单项目从路径参数取 slug，这里用能力集合（请求级缓存，``request.state.capabilities``）。
    #
    # 为什么用"全局能力"而不是"任何已提交 slug 都有 EDIT_PROJECT"：
    # - viewer 在 ``proj`` 上有 ``viewer`` 角色（``can(EDIT_PROJECT, proj)`` 返回 False），
    #   但 ``proj`` 在用户的 ``roles`` 里 —— 按 slug 判断会让这种情况误判为"已授权"。
    # - alice（project_admin 角色 → 有 EDIT_PROJECT）即使提交**全部不存在**的 slug，也应
    #   该走业务校验（→ 200 重渲染 + "没有可导出的项目"），而不是被门外 404 误杀。
    _caps = _capabilities(request)
    if rbac.Capability.EDIT_PROJECT not in _caps:
        return _not_found(request)

    roles = _roles(request)

    def _list_error(message: str):
        return _list_page(request, conn, scope, error=message)

    # 1. 空口令 → 中文错误（普通表单重渲染列表页；模态框回 JSON）
    if not passphrase.strip():
        return _export_error(request, "导出配置包必须设置口令", fallback=_list_error)

    # 2. 空 slugs → 中文错误
    if not slug_list:
        return _export_error(request, "请选择要导出的项目", fallback=_list_error)

    # 3. 数量上限：与**导入端**同一个数字（``core_bundle.MAX_PROJECTS``）。导出侧不设限的话，
    #    可以产出一个自己都读不回来的包（``read_bundle`` 会抛"超过上限"）——那正是"看起来
    #    成功的备份"这类最坏的失败：用户以为备份好了，恢复时才发现不可用。
    if len(slug_list) > core_bundle.MAX_PROJECTS:
        return _export_error(
            request,
            f"一次最多导出 {core_bundle.MAX_PROJECTS} 个项目"
            f"（已选 {len(slug_list)} 个），请分批导出",
            fallback=_list_error,
        )

    # 4. 含密码但密钥不可读 → 拒绝（与单项目导出同口径，避免把"密钥坏了"伪装成"用户没设"）。
    #    密钥**按调用时**读文件（``secretstore.load_master_key()``），与单项目导出和
    #    ``_webhook_state`` 同一条约定：``app.state.master_key`` 是进程启动时的快照，
    #    密钥轮换 / 删除后它会与磁盘脱钩，于是"解不开"被伪装成"用户没设密码"。
    include_secrets_flag = _checked(include_secrets)
    master_key = secretstore.load_master_key() if include_secrets_flag else None
    if include_secrets_flag and master_key is None:
        return _export_error(
            request,
            "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），"
            "无法导出包含凭据的配置包",
            fallback=_list_error,
        )

    # 5. 校验每个项目的权限（只导出用户有 EDIT_PROJECT 权限的项目）
    selected_projects = []
    for slug in slug_list:
        try:
            project = projects_dao.get(scope, conn, slug)
        except PermissionError:
            # scope.require() 对无权项目抛 PermissionError（路由层统一转 404）；
            # 批量导出需要"静默跳过"，所以在此捕获并当不存在处理。
            continue
        if project is None:
            continue  # 跳过不存在的（不报错，避免存在性 oracle）
        if not rbac.can(
            request.state.user,
            rbac.Capability.EDIT_PROJECT,
            project_id=slug,
            roles=roles,
        ):
            continue  # 跳过无权限的（不报错，避免泄露哪些项目存在但无权）
        selected_projects.append(project)

    if not selected_projects:
        return _export_error(
            request, "没有可导出的项目（无编辑权限或项目不存在）", fallback=_list_error
        )

    # 6. 组装 payload（从 SQLite 读，与单项目同源）
    payload = bundle_export.build_payload(
        selected_projects, conn, scope,
        master_key=master_key or b"",
        include_secrets=include_secrets_flag,
    )
    envelope = core_bundle.seal_envelope(payload, passphrase)

    # 7. 审计
    total_items = sum(
        _export_item_count(scope, conn, project.slug)
        for project in selected_projects
    )
    total_agent_tokens = sum(
        _export_agent_token_count(scope, conn, project.slug)
        for project in selected_projects
    )
    audit_dao.record(
        conn,
        action="export_bundle",
        user_id=user.id,
        object_type="project",
        object_id="",  # 批量导出，无单一对象
        project_id="",  # 批量导出，无单一项目
        detail={
            "include_secrets": include_secrets_flag,
            "project_count": len(selected_projects),
            "item_count": total_items,
            "agent_tokens": total_agent_tokens,
            "slugs": [p.slug for p in selected_projects],
        },
        ip=deps.client_ip(request),
    )

    # 8. 返回 JSON（回带实际导出的项目清单，见 docstring）
    return JSONResponse({
        "data": json.dumps(envelope, ensure_ascii=False),
        "filename": f"batch_{time.strftime('%Y%m%d-%H%M%S')}.iims.json",
        "project_count": len(selected_projects),
        "projects": [{"slug": p.slug, "name": p.name} for p in selected_projects],
    })
