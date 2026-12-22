# iims_server/web/routes_system_smtp.py
"""系统设置-邮件通道（迁移 0049 的 D2 部分）：系统级 SMTP 的配置与测试入口。

**权限口径（主人拍板，2026-12-19）**：系统 SMTP 的配置与测试**只授予 system_admin**——
走既有全局能力 ``MANAGE_SETTINGS``（"系统级配置"语义，模型设置页同款守卫）；
``MANAGE_SETTINGS`` 由职责矩阵只发给系统管理员，安全/审计管理员与项目角色都过不了
（``rbac.GLOBAL_ROLE_CAPABILITIES``），不需要新开能力位。配置测试类管理入口的权限
风格照 ``routes_admin.py``：能力挂在**依赖解析期**（非超管 404，不暴露存在性），
高风险写动作再叠加 5 分钟内再鉴别（``require_recent_reauth``）。

状态码口径（与 routes_admin 一致）：CSRF 失败 **400**；表单内容不合法 → **200**
原地重渲染并显示中文原因。

密码三分支（照项目级 ``routes_projects.set_smtp_config_route`` 与 CLI ``smtp-set``
的既有语义）：勾「清除密码」= 密文置空；填新值 = 加密写入；留空 = 原密文不动。
密码**永不回显**——页面只有「已设置 / 未设置」两态。

审计与项目级 SMTP 的一个**刻意差异**：项目级「测试邮件失败」不写审计（测试失败
是项目自己的事，页面上看得到）；系统级的测试发送**失败也写审计**（动作
``system_smtp_test``，detail 只记归类码与收件人个数）——系统邮件通道是密码重置
的承重链路，"试过发、没发出去"必须留痕，运维才能从"用户说收不到重置邮件"
一路定位到"通道当时是坏的"。detail 绝不含密码、密文或异常原文。

链接口径（主人拍板）：链接生成与发信必须用 ``IIMS_BASE_URL``；缺失或非法时**拒绝发信**。
本模块只做"配置项校验 + helper"（D2 范围）；完整链接 helper 在 D4 落地
（``run_notice.absolute_link`` 已具备同样的校验语义，D4 复用它）。
"""

from __future__ import annotations

import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from .. import rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import system_smtp as system_smtp_dao
from ..models import User
from ..smtp_settings import normalize_recipients, smtp_connection_plan, validate_recipients, validate_smtp_form
from ..system_mailer import load_system_smtp, send_system_mail
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 系统级配置的守卫（唯一正确用法形状，见 ``deps.require`` docstring）。
#: ``MANAGE_SETTINGS`` = "系统级配置"（模型设置页同款）；职责矩阵只把它发给
#: system_admin，安全/审计管理员与项目角色一律 404（不暴露存在性）。
_REQUIRE_MANAGE_SETTINGS = [Depends(deps.require(rbac.Capability.MANAGE_SETTINGS))]

#: 发件人默认端口与项目级表单同款（表单缺省 465）。
_DEFAULT_PORT = 465


def _redirect(request: Request, flash: str = "", error: str = "") -> RedirectResponse:
    """写操作成功后的 303（POST → GET）；flash / error 走查询串（llm_settings 同款）。"""
    pairs: list[str] = []
    if flash:
        pairs.append(f"flash={quote(flash)}")
    if error:
        pairs.append(f"error={quote(error)}")
    query = "&".join(pairs)
    return RedirectResponse(
        deps.context_url(request, f"/settings/system-smtp?{query}"), status_code=303
    )


def _checked(raw: str) -> bool:
    """复选框是否勾选（``"1"`` 才算勾，照 ``routes_projects._checked`` 口径）。"""
    return (raw or "").strip() == "1"


# ---------- 页面投影（绝不带密文） ----------


def _page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    flash: str = "",
    error: str = "",
    form: dict | None = None,
) -> Any:
    """渲染系统 SMTP 设置页（校验失败 → 200 原地重渲染的落点；``form`` 是回显值）。

    上下文里**只有**「是否已设置密码」布尔，密码明文与密文都不进模板
    （rendering.py 的硬边界：密码/密文/密钥永不进入上下文）。
    """
    row, _password, reason = load_system_smtp(conn)
    # 页面态：行不存在 = 未配置；行存在就展示它（enabled=False 也展示，让运维能改）。
    # 密码三态：密文在 = 已设置（不回显）；密文空 = 未设置；解密失败 = 已设置但不可读
    #（reason 带「无法解密」时提示重新保存）。
    password_set = bool(row and row.password_enc)
    password_ok = password_set and "无法解密" not in reason
    connection_kind = ""
    if row is not None:
        conn_cls, use_starttls, _implicit_tls = smtp_connection_plan(row.port, row.use_tls)
        connection_kind = (
            "SSL/TLS（隐式）" if conn_cls.__name__ == "SMTP_SSL"
            else ("STARTTLS（明文连接后升级）" if use_starttls else "无加密（明文）")
        )
    return render(
        request,
        "system_smtp.html",
        active="system_smtp",
        configured=row is not None,
        smtp={
            "host": row.host if row else "",
            "port": row.port if row else _DEFAULT_PORT,
            "user": row.user if row else "",
            "from_addr": row.from_addr if row else "",
            "use_tls": bool(row.use_tls) if row else True,
            "enabled": bool(row.enabled) if row else False,
            "updated_at": row.updated_at if row else "",
        },
        password_set=password_set,
        password_ok=password_ok,
        password_reason=reason if password_set and not password_ok else "",
        connection_kind=connection_kind,
        form=form or {},
        flash=flash,
        error=error,
    )


@router.get("/settings/system-smtp", dependencies=_REQUIRE_MANAGE_SETTINGS)
def system_smtp_page(
    request: Request,
    flash: str = Query(""),
    error: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """系统邮件通道设置页：SMTP 服务器 / 端口 / 认证 / 发件人 / 启用开关 + 测试发送。"""
    return _page(request, conn, flash=flash, error=error)


# ---------- 保存 ----------


@router.post("/settings/system-smtp", dependencies=_REQUIRE_MANAGE_SETTINGS)
def save_system_smtp(
    request: Request,
    csrf_token: str = Form(""),
    host: str = Form(""),
    port: str = Form("465"),
    user: str = Form(""),
    password: str = Form(""),
    clear_password: str = Form(""),
    from_addr: str = Form(""),
    use_tls: str = Form(""),
    enabled: str = Form(""),
    user_obj: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """保存系统 SMTP 配置（``MANAGE_SETTINGS`` + 近期再鉴别；密码三分支不回显）。

    校验复用 ``smtp_settings.validate_smtp_form``（与项目级同一份实现，单一来源；
    ``auth_optional=True`` 允许用户名/密码留空 = 免认证中继，见模块 docstring 与
    ``smtp_settings`` 的参数说明）；``from_addr`` 在此必填（表单契约与发送端的
    fail-closed 拒发一致，审查 B）。表单没有项目级的 recipients 字段——系统通道的
    收件人由每次发信的调用方给定（密码重置 = 用户自己填的地址；测试 = 表单里现填），
    不落配置。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)

    form_values = {
        "host": host, "port": port, "user": user, "password": password,
        "from_addr": from_addr,
    }
    # 与项目级表单的两点契约差异（审查 B，2026-12-20）：
    # - ``auth_optional=True``：user/password 允许为空 = 免认证中继（内网 relay 常见
    #   形态，mailer 端对空用户名不尝试 AUTH）；
    # - ``from_addr`` **必填**：系统通道绝不回退发件人（mailer 对空 from_addr
    #   fail-closed 拒发），表单在保存口就把缺发件人拦下来。
    errors = validate_smtp_form(form_values, auth_optional=True)
    if not (from_addr or "").strip():
        errors["from_addr"] = "发件人地址不能为空（系统邮件通道不接受缺省发件人）"
    if errors:
        # 校验失败：回显用户输入（密码除外），列出所有字段错误（项目级同款）。
        all_errors = "；".join(errors.values())
        echo_values = {k: v for k, v in form_values.items() if k != "password"}
        return _page(request, conn, error=all_errors, form=echo_values)

    existing = system_smtp_dao.get(conn)
    # 密码三分支（照 routes_projects.set_smtp_config_route 的既有口径）：
    # 勾「清除密码」= 置空；填新值 = 加密写入；留空 = 原密文原样带回（沿用旧密码）。
    if _checked(clear_password):
        password_enc = ""
        password_state = "cleared"
    elif password:
        master_key = secretstore.load_master_key()
        if master_key is None:
            return _page(
                request, conn,
                error="密钥不可读，无法加密 SMTP 密码（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
                form={k: v for k, v in form_values.items() if k != "password"},
            )
        password_enc = system_smtp_dao.encrypt_password(password, master_key)
        password_state = "set"
    else:
        password_enc = existing.password_enc if existing else ""
        password_state = "kept" if password_enc else "unset"

    saved = system_smtp_dao.save(
        conn,
        host=host.strip(),
        port=int(port),
        user=user.strip(),
        password_enc=password_enc,
        from_addr=from_addr.strip(),
        use_tls=_checked(use_tls),
        enabled=_checked(enabled),
    )
    # 审计：detail 只记基础设施信息与密码状态（与 set_smtp_config 同一形状），
    # **绝不记**密码明文或密文（test_server_audit_secrets 的全表扫描盯着）。
    audit_dao.record(
        conn,
        action="system_smtp_set",
        user_id=user_obj.id,
        object_type="system_smtp",
        object_id=system_smtp_dao.SMTP_ROW_ID,
        detail={
            "state": "saved",
            "host": saved.host,
            "port": saved.port,
            "use_tls": saved.use_tls,
            "enabled": saved.enabled,
            "password_state": password_state,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, flash="系统邮件通道配置已保存")


# ---------- 测试发送 ----------


@router.post("/settings/system-smtp/test", dependencies=_REQUIRE_MANAGE_SETTINGS)
def test_system_smtp(
    request: Request,
    csrf_token: str = Form(""),
    test_recipients: str = Form(""),
    user_obj: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """发送系统 SMTP 测试邮件（对**已保存**的配置；失败也写审计，见模块 docstring）。

    与项目级 ``test_smtp`` 的两点差异：失败也审计（系统通道是密码重置的承重链路，
    "测过、没通"必须留痕）；失败时结果页带归类中文原因（经
    ``smtp_settings.classify_smtp_error``，绝不含异常原文）。
    """
    deps.check_csrf(request, csrf_token)
    deps.require_recent_reauth(request)

    recipients = normalize_recipients(test_recipients)
    if not recipients:
        return _page(request, conn, error="请填写测试收件人邮箱")
    # 收件人校验与保存路径共用 validate_recipients（单一实现源，项目级同款口径）。
    recipients_error = validate_recipients(test_recipients)
    if recipients_error:
        return _page(request, conn, error=f"测试收件人非法：{recipients_error}")

    outcome = send_system_mail(
        "[IIMS] 系统邮件通道测试",
        "这是一封测试邮件，用于验证系统邮件通道（密码重置 / 邮箱核验）配置是否正确。\n\n"
        "如果您没有在 IIMS 上操作测试发送，请忽略本邮件。",
        recipients,
        purpose="test",
        conn=conn,
    )

    # 审计（成功与失败**都**写）：detail 只记归类码与收件人个数——收件人地址明细
    # 绝不进审计（PII 边界），异常原文更不进（归类码已足够运维定位方向）。
    audit_dao.record(
        conn,
        action="system_smtp_test",
        user_id=user_obj.id,
        object_type="system_smtp",
        object_id=system_smtp_dao.SMTP_ROW_ID,
        detail={
            "state": "ok" if outcome.sent else "failed",
            "error_code": outcome.error_code,
            "recipients_count": len(recipients),
        },
        ip=deps.client_ip(request),
    )
    if outcome.sent:
        return _redirect(request, flash=outcome.message)
    return _page(
        request, conn,
        error=f"测试邮件发送失败：{outcome.message}",
    )
