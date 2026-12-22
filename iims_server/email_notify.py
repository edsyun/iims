# iims_server/email_notify.py
"""SMTP 邮件通知模块。

复用现有飞书通知的策略框架（只报忧 + 去重 + 连续失败升级），增加邮件发送渠道。

**秘密边界**：SMTP 密码是项目级密文（`project.smtp_password_enc`，AAD = slug），
本模块解密后**只在内存里**用一次，绝不进日志、审计或页面。

**失败方向**：发送失败**绝不影响巡检本身**——巡检的结论早已落库，通知只是尽力而为；
原因由调用方如实记录。
"""

from __future__ import annotations

import logging
import smtplib  # noqa: F401 —— 既有测试 monkeypatch `email_notify.smtplib.SMTP`，属性必须保留
import sqlite3
import ssl
import time
from dataclasses import dataclass
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Sequence

from . import run_notice, secretstore
from .dao import inspection_runs as runs_dao
from .dao import item_results as results_dao
from .dao import projects as projects_dao
from .dao.scope import internal_scope
from .smtp_settings import classify_smtp_error, normalize_recipients, smtp_connection_plan

__all__ = [
    "EmailNotifyOutcome",
    "send_alert_email",
    "send_smtp_test_email",
    "send_threshold_alert_email",
    "send_weekly_report_email",
    "send_plain_notice",
    "build_threshold_alert_html",
    "SMTP_RECORD_ID",
    "SMTP_RETRY_ATTEMPTS",
    "SMTP_RETRY_INTERVAL_SECONDS",
]

_logger = logging.getLogger(__name__)

#: SMTP 密码加密用的 record_id（与 feishu_webhook 同模式：AAD 绑 slug）
SMTP_RECORD_ID = "smtp_password"

#: 告警邮件失败后的重试次数（PRD R5：发送失败重试 3 次）。测试邮件**不重试**，
#: 否则页面"发送测试通知"按钮在最坏情况下要挂 15 分钟才返回。
SMTP_RETRY_ATTEMPTS = 3
#: 两次重试之间的间隔秒数（PRD R5：间隔 5 分钟）。`time.sleep` 是测试的 monkeypatch 点。
SMTP_RETRY_INTERVAL_SECONDS = 300


@dataclass(frozen=True)
class SmtpConfig:
    """SMTP 配置（解密后的明文，只在内存中存在）。"""

    host: str
    port: int
    user: str
    password: str
    from_addr: str
    use_tls: bool
    recipients: list[str]


@dataclass(frozen=True)
class EmailNotifyOutcome:
    """一次邮件通知尝试的结果。"""

    sent: bool
    reason: str = ""


def load_smtp_config(
    slug: str, *, conn: sqlite3.Connection, require_recipients: bool = True,
) -> tuple[SmtpConfig | None, str]:
    """加载项目的 SMTP 配置（解密密码）。

    Args:
        slug: 项目 slug。
        conn: 数据库连接。
        require_recipients: 是否要求收件人非空。测试邮件覆盖收件人时传 False。

    Returns:
        (config, reason)：config 为 None 时 reason 说明原因。
    """
    project = projects_dao.get(internal_scope(), conn, slug)
    if project is None:
        return None, f"项目不存在：{slug}"

    # 检查必要字段
    host = getattr(project, "smtp_host", "") or ""
    if not host:
        return None, "项目未配置 SMTP 服务器，跳过邮件通知"

    user = getattr(project, "smtp_user", "") or ""
    if not user:
        return None, "项目未配置 SMTP 用户名，跳过邮件通知"

    from_addr = getattr(project, "smtp_from", "") or ""
    if not from_addr:
        from_addr = user  # 默认发件人 = 用户名

    # 收件人：用 normalize_recipients 统一解析（支持中英文逗号、分号、换行）
    recipients_str = getattr(project, "smtp_recipients", "") or ""
    recipients = normalize_recipients(recipients_str)
    if require_recipients and not recipients:
        return None, "项目未配置邮件收件人，跳过邮件通知"

    # 解密密码
    password_enc = getattr(project, "smtp_password_enc", "") or ""
    password = ""
    if password_enc:
        key = secretstore.load_master_key()
        if key is None:
            return None, "密钥不可读（IIMS_SECRET_KEY_PATH），无法解密 SMTP 密码"
        try:
            password = secretstore.decrypt_secret(
                password_enc, key, record_id=SMTP_RECORD_ID, project_id=slug
            )
        except Exception:  # noqa: BLE001
            _logger.warning("项目 %s 的 SMTP 密码密文解不开（重新保存一次即可）", slug)
            return None, "SMTP 密码密文无法解密（请重新保存一次），跳过邮件通知"

    port = int(getattr(project, "smtp_port", 465) or 465)
    use_tls = bool(getattr(project, "smtp_use_tls", 1))

    return SmtpConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        from_addr=from_addr,
        use_tls=use_tls,
        recipients=recipients,
    ), ""


def send_alert_email(
    slug: str,
    *,
    conn: sqlite3.Connection,
    run_id: int,
    streak: int = 0,
    escalate_after: int = run_notice.ESCALATE_AFTER,
    base_url: str | None = None,
) -> EmailNotifyOutcome:
    """发送巡检异常告警邮件。

    Args:
        slug: 项目 slug。
        conn: 数据库连接。
        run_id: 轮次 ID。
        streak: 连续失败次数。
        escalate_after: 升级阈值。
        base_url: 对外基础地址；为 None 时读取部署配置。

    Returns:
        EmailNotifyOutcome：发送结果。
    """
    config, reason = load_smtp_config(slug, conn=conn)
    if config is None:
        return EmailNotifyOutcome(sent=False, reason=reason)

    # 获取轮次信息
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    if row is None:
        return EmailNotifyOutcome(sent=False, reason=f"轮次不存在：{run_id}")

    project = projects_dao.get(internal_scope(), conn, slug)
    project_name = project.name if project else slug

    # 构建邮件内容
    subject, html_body = _build_alert_email_content(
        project_name=project_name,
        row=row,
        streak=streak,
        escalate_after=escalate_after,
        conn=conn,
        base_url=base_url,
    )

    # 发送（告警邮件按 PRD R5 重试：3 次、间隔 5 分钟）
    try:
        _send_via_smtp(config, subject, html_body, retries=SMTP_RETRY_ATTEMPTS)
    except Exception as exc:
        _logger.exception("项目 %s 的告警邮件发送失败", slug)
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")

    return EmailNotifyOutcome(sent=True, reason="已发送告警邮件")


def send_smtp_test_email(
    slug: str,
    *,
    conn: sqlite3.Connection,
    test_recipients: Sequence[str] | None = None,
) -> EmailNotifyOutcome:
    """发送 SMTP 配置测试邮件。

    Args:
        slug: 项目 slug。
        conn: 数据库连接。
        test_recipients: 测试收件人列表；为 None 时使用项目配置的收件人。

    Returns:
        EmailNotifyOutcome：发送结果。
    """
    # 有覆盖收件人时不要求已保存收件人非空
    config, reason = load_smtp_config(
        slug, conn=conn, require_recipients=not test_recipients,
    )
    if config is None:
        return EmailNotifyOutcome(sent=False, reason=reason)

    recipients = list(test_recipients) if test_recipients else config.recipients
    if not recipients:
        return EmailNotifyOutcome(sent=False, reason="收件人列表为空")

    subject = f"[IIMS] SMTP 配置测试 - {slug}"
    html_body = _build_test_email_html(config, recipients)

    try:
        _send_via_smtp(config, subject, html_body, override_recipients=recipients)
    except Exception as exc:
        _logger.exception("项目 %s 的 SMTP 测试邮件发送失败", slug)
        # 用 classify_smtp_error 归类异常，避免原始异常文本泄露到页面
        return EmailNotifyOutcome(sent=False, reason=classify_smtp_error(exc))

    return EmailNotifyOutcome(
        sent=True, reason=f"测试邮件已发送到 {len(recipients)} 个收件人，请查收"
    )


def _send_via_smtp(
    config: SmtpConfig,
    subject: str,
    html_body: str,
    *,
    override_recipients: Sequence[str] | None = None,
    retries: int = 0,
    attachment: tuple[str, bytes] | None = None,
) -> None:
    """通过 SMTP 发送邮件（内部实现）。

    ``retries`` > 0 时按"失败后等 :data:`SMTP_RETRY_INTERVAL_SECONDS` 秒再试"重发至多
    ``retries`` 次（PRD R5：告警邮件重试 3 次、间隔 5 分钟）。**每次失败都记日志**，
    重试只针对发送类异常；收件人/内容组装错误不算发送失败、不重试。
    ``sleep`` 通过模块级 ``time.sleep`` 调用——测试 monkeypatch ``time.sleep`` 即可。

    ``attachment`` 是 ``(文件名, 字节)``：给了就外层包一层 ``multipart/mixed``
    （alternative 正文 + application 附件，文件名走 RFC 2231 编码支持中文）——
    **不给时消息结构与历史逐字节同形**（告警/测试邮件不受影响）。
    """
    # 先建**正文部件**（alternative），有附件再套一层 mixed 外壳——headers 必须挂在
    # 最终的外层消息上（挂在内层会让发出的邮件没有 Subject/From/To）。
    body = MIMEMultipart("alternative")
    body.attach(MIMEText(html_body, "html", "utf-8"))
    if attachment is not None:
        filename, blob = attachment
        msg: MIMEMultipart = MIMEMultipart("mixed")
        msg.attach(body)
        part = MIMEApplication(blob)
        part.add_header(
            "Content-Disposition", "attachment", filename=("utf-8", "", filename)
        )
        msg.attach(part)
    else:
        msg = body
    msg["Subject"] = subject
    msg["From"] = config.from_addr
    recipients = list(override_recipients) if override_recipients else config.recipients
    msg["To"] = ", ".join(recipients)

    attempts = 1 + max(0, retries)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            # 连接建立也在 try 内：connection refused / 握手超时同样属于"发送失败"，
            # 必须参与重试（首版把构造放在 try 外，连接失败直接穿透、F-02 等于没修）。
            # 连接方式选择走 smtp_settings.smtp_connection_plan（2026-12-19 抽出的公共
            # 函数，与系统级 SMTP 同一份口径；选择结果与这里的历史行为逐字一致）。
            conn_cls, use_starttls, implicit_tls = smtp_connection_plan(
                config.port, config.use_tls
            )
            # 证书校验（审查 N1，2026-12-20，与 system_mailer 同一轮同步修复）：历史
            # 行为是裸 ``starttls()`` / 裸 ``SMTP_SSL(...)``——smtplib 默认 context
            # （``ssl._create_stdlib_context()``）CERT_NONE 且不校验主机名，中间人可
            # 伪造服务器证书截获告警邮件的凭据与正文。两条加密路径都显式传
            # ``ssl.create_default_context()``；**不提供跳过校验的开关**（自签名证书
            # 部署用受信 CA 或导入系统信任库，见 docs/dev/server-ops.md），不由代码
            # 放宽校验。证书校验失败的异常按既有口径参与重试与归类。
            tls_context = ssl.create_default_context()
            ctor_kwargs: dict = {"timeout": 30}
            if implicit_tls:
                ctor_kwargs["context"] = tls_context
            server = conn_cls(config.host, config.port, **ctor_kwargs)
            if use_starttls:
                server.starttls(context=tls_context)

            try:
                if config.user and config.password:
                    server.login(config.user, config.password)
                server.sendmail(config.from_addr, recipients, msg.as_string())
                if attempt > 1:
                    _logger.info(
                        "邮件发送成功（第 %d/%d 次尝试）：%s", attempt, attempts, subject
                    )
                return
            finally:
                try:
                    server.quit()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001 —— 发送失败按重试口径处理
            last_exc = exc
            _logger.warning(
                "邮件发送失败（第 %d/%d 次尝试）：%s；原因：%s",
                attempt, attempts, subject, exc,
            )
        if attempt < attempts:
            # ⚠️ 同步 sleep 挂号（Issue #6 A6，只注释不改行为）：重试间隔
            # SMTP_RETRY_INTERVAL_SECONDS=300s、至多 SMTP_RETRY_ATTEMPTS=3 次，
            # 发送持续失败时这里**同步**占住当前线程约 15 分钟。当前带 retries 的
            # 调用方（send_alert_email / send_threshold_alert_email /
            # send_slow_sql_grouped_email）全部在**后台线程**语境被调（executor 的
            # 巡检轮次通知与 alert_engine 告警链路），睡多久都不影响请求路径；
            # **将来若要挂到请求路径**（路由内联发信等），必须先改成队列/后台任务
            # 或另设请求可容忍的短间隔档，否则会把请求线程占死。暂不改异步的理由：
            # 告警邮件宁可迟到不可丢（PRD R5 的重试语义本就允许分钟级延迟），改队列
            # 需要引入任务生命周期管理，而现状没有任何请求路径受益，复杂度不划算。
            time.sleep(SMTP_RETRY_INTERVAL_SECONDS)

    assert last_exc is not None  # 循环至少跑一次且未 return，必然有异常
    raise last_exc


def _build_alert_email_content(
    *,
    project_name: str,
    row: sqlite3.Row,
    streak: int,
    escalate_after: int,
    conn: sqlite3.Connection,
    base_url: str | None = None,
) -> tuple[str, str]:
    """用统一的失败摘要渲染标题和 HTML 正文。"""
    headline, details = run_notice.build_summary(
        row, results_dao.list_for_run(int(row["id"]), conn=conn),
        project_name=project_name, streak=streak, escalate_after=escalate_after,
    )
    subject = f"【IIMS 告警】{headline}"
    link = run_notice.absolute_link(run_notice.preview_path(row), base_url)
    cta = (f'<p><a href="{_escape(link)}">查看本轮报告</a></p>' if link else
           "<p>请到 IIMS 查看巡检记录或运行日志。</p>")
    body = "".join(f"<li>{_escape(line)}</li>" for line in details)
    return subject, (
        f"<h2>{_escape(headline)}</h2><ul>{body}</ul>{cta}"
        "<p>此邮件由 IIMS 智能巡检系统自动发送，请勿直接回复。</p>"
    )


def _build_test_email_html(config: SmtpConfig, recipients: Sequence[str]) -> str:
    """构建 SMTP 测试邮件的 HTML 正文。"""
    from datetime import datetime

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return f"""
<html>
<body style="font-family: Arial, sans-serif;">
    <h2 style="color: #2c5aa0;">IIMS SMTP 配置测试</h2>
    <p>这是一封测试邮件，用于验证 SMTP 配置是否正确。</p>

    <h3>配置信息</h3>
    <table style="border-collapse: collapse; width: 100%; max-width: 600px;">
        <tr style="background-color: #f0f0f0;">
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>SMTP 服务器</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{_escape(config.host)}</td>
        </tr>
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>端口</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{config.port}</td>
        </tr>
        <tr style="background-color: #f0f0f0;">
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>用户名</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{_escape(config.user)}</td>
        </tr>
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>发件人</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{_escape(config.from_addr)}</td>
        </tr>
        <tr style="background-color: #f0f0f0;">
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>收件人</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{_escape(', '.join(recipients))}</td>
        </tr>
        <tr>
            <td style="border: 1px solid #ddd; padding: 8px;"><strong>加密方式</strong></td>
            <td style="border: 1px solid #ddd; padding: 8px;">{'TLS/SSL' if config.use_tls else '无'}</td>
        </tr>
    </table>

    <h3>测试时间</h3>
    <p>{now_str}</p>

    <p style="color: #666; font-size: 12px; margin-top: 20px;">
        如果您收到这封邮件，说明 SMTP 配置正确，IIMS 告警邮件功能可以正常使用。
    </p>
</body>
</html>
"""


def _escape(text: str) -> str:
    """HTML 转义。"""
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&#39;")
    )


# ============ A6：阈值告警邮件模板 ============

#: 告警级别配色（与 alert-ui-design.md 同源）
ALERT_LEVEL_STYLES = {
    "warning": {
        "level_color": "#E08E31",
        "level_name": "Warning",
        "level_label": "预警",
        "level_text_color": "#7a5f1c",
        "level_bg_color": "#fef7e0",
    },
    "critical": {
        "level_color": "#C0504D",
        "level_name": "Critical",
        "level_label": "严重",
        "level_text_color": "#8b2a23",
        "level_bg_color": "#fde8e6",
    },
}


def build_threshold_alert_html(
    *,
    project_name: str,
    level: str,
    object_name: str,
    metric_name: str,
    current_value: str,
    threshold_value: str,
    trigger_time: str,
    detail_url: str = "",
    system_version: str = "",
) -> str:
    """构建阈值告警邮件的 HTML 正文（A6 邮件模板）。

    Args:
        project_name: 项目名称。
        level: 告警级别（"warning" 或 "critical"）。
        object_name: 告警对象（主机 IP / 实例名）。
        metric_name: 告警指标中文名。
        current_value: 当前值（带单位）。
        threshold_value: 阈值（带单位）。
        trigger_time: 触发时间。
        detail_url: 详情页链接。
        system_version: 系统版本号。

    Returns:
        完整的 HTML 邮件正文。
    """
    style = ALERT_LEVEL_STYLES.get(level, ALERT_LEVEL_STYLES["warning"])

    detail_link = ""
    if detail_url:
        detail_link = f"""
        <tr>
          <td align="center" style="padding: 8px 32px 24px;">
            <a href="{_escape(detail_url)}" style="display:inline-block; padding:10px 24px; background:#1F497D; color:#ffffff; text-decoration:none; border-radius:6px; font-size:14px; font-weight:600;">
              查看详情
            </a>
          </td>
        </tr>"""

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>IIMS 告警通知</title>
</head>
<body style="margin:0; padding:0; background:#f4f6f8; font-family:Arial, Helvetica, sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6f8;">
    <tr>
      <td align="center" style="padding:24px 16px;">
        <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="background:#ffffff; border-radius:8px; overflow:hidden; box-shadow:0 2px 8px rgba(0,0,0,0.08);">
          <tr>
            <td height="4" style="background:{style['level_color']};"></td>
          </tr>
          <tr>
            <td style="padding:24px 32px 16px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td>
                    <p style="margin:0 0 4px; font-size:11px; letter-spacing:2px; text-transform:uppercase; color:#8a99ad;">IIMS 智能巡检系统</p>
                    <h1 style="margin:0; font-size:20px; font-weight:700; color:#1a2434;">
                      {_escape(project_name)} · {_escape(style['level_label'])}告警｜{_escape(object_name)} · {_escape(metric_name)}
                    </h1>
                  </td>
                  <td align="right" valign="top">
                    <span style="display:inline-block; padding:4px 12px; border-radius:12px; font-size:12px; font-weight:600; color:{style['level_text_color']}; background:{style['level_bg_color']};">
                      {_escape(style['level_name'])}
                    </span>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          <tr>
            <td style="padding:0 32px;">
              <hr style="border:none; border-top:1px solid #e2e8f0; margin:0;">
            </td>
          </tr>
          <tr>
            <td style="padding:20px 32px;">
              <p style="margin:0 0 16px; font-size:14px; color:#374151; line-height:1.6;">
                <strong>{_escape(project_name)}</strong> 项目检测到指标异常，请及时处理。
              </p>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:6px; overflow:hidden;">
                <tr>
                  <td style="padding:12px 16px; border-bottom:1px solid #e2e8f0;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                      <tr>
                        <td style="font-size:12px; color:#5a6a80; width:100px;">告警对象</td>
                        <td style="font-size:13px; color:#1a2434; font-weight:600;">{_escape(object_name)}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr>
                  <td style="padding:12px 16px; border-bottom:1px solid #e2e8f0;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                      <tr>
                        <td style="font-size:12px; color:#5a6a80; width:100px;">告警指标</td>
                        <td style="font-size:13px; color:#1a2434;">{_escape(metric_name)}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr>
                  <td style="padding:12px 16px; border-bottom:1px solid #e2e8f0;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                      <tr>
                        <td style="font-size:12px; color:#5a6a80; width:100px;">当前值</td>
                        <td style="font-size:13px; color:#c0392b; font-weight:700;">{_escape(current_value)}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr>
                  <td style="padding:12px 16px; border-bottom:1px solid #e2e8f0;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                      <tr>
                        <td style="font-size:12px; color:#5a6a80; width:100px;">阈值</td>
                        <td style="font-size:13px; color:#1a2434;">{_escape(threshold_value)}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
                <tr>
                  <td style="padding:12px 16px;">
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                      <tr>
                        <td style="font-size:12px; color:#5a6a80; width:100px;">触发时间</td>
                        <td style="font-size:13px; color:#1a2434; font-family:monospace;">{_escape(trigger_time)}</td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>
          {detail_link}
          <tr>
            <td style="padding:16px 32px; background:#f8fafc; border-top:1px solid #e2e8f0;">
              <p style="margin:0; font-size:12px; color:#8a99ad; line-height:1.6;">
                此邮件由 IIMS 智能巡检系统自动发送。如需修改告警规则，请前往项目设置 &rarr; 告警配置。
                <br>
                <span style="color:#5a6a80;">告警抑制：</span>同一问题 12 小时内仅通知一次。
              </p>
            </td>
          </tr>
        </table>
        <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="margin-top:16px;">
          <tr>
            <td align="center" style="font-size:11px; color:#8a99ad;">
              IIMS 智能巡检系统{_escape(' · ' + system_version if system_version else '')}
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_threshold_alert_email(
    slug: str,
    *,
    conn: sqlite3.Connection,
    level: str,
    object_name: str,
    metric_name: str,
    current_value: str,
    threshold_value: str,
    trigger_time: str,
    detail_url: str = "",
) -> EmailNotifyOutcome:
    """发送阈值告警邮件（A6：主机/数据库指标超阈值时触发）。

    Args:
        slug: 项目 slug。
        conn: 数据库连接。
        level: 告警级别（"warning" 或 "critical"）。
        object_name: 告警对象（主机 IP / 实例名）。
        metric_name: 告警指标中文名。
        current_value: 当前值。
        threshold_value: 阈值。
        trigger_time: 触发时间。
        detail_url: 详情页链接。

    Returns:
        EmailNotifyOutcome：发送结果。
    """
    config, reason = load_smtp_config(slug, conn=conn)
    if config is None:
        return EmailNotifyOutcome(sent=False, reason=reason)

    project = projects_dao.get(internal_scope(), conn, slug)
    project_name = project.name if project else slug

    from iims_server import version_string

    html_body = build_threshold_alert_html(
        project_name=project_name,
        level=level,
        object_name=object_name,
        metric_name=metric_name,
        current_value=current_value,
        threshold_value=threshold_value,
        trigger_time=trigger_time,
        detail_url=detail_url or run_notice.absolute_link(f"/projects/{slug}/alerts"),
        system_version=version_string(),
    )

    style = ALERT_LEVEL_STYLES.get(level, ALERT_LEVEL_STYLES["warning"])
    subject = f"【IIMS {style['level_label']}】{project_name}｜{object_name} · {metric_name}异常"

    try:
        _send_via_smtp(config, subject, html_body, retries=SMTP_RETRY_ATTEMPTS)
    except Exception as exc:
        _logger.exception("项目 %s 的阈值告警邮件发送失败", slug)
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")

    return EmailNotifyOutcome(sent=True, reason=f"已发送 {level} 级别告警邮件")


def build_slow_sql_grouped_html(
    *,
    project_name: str,
    level: str,
    object_name: str,
    items: list[dict],
    trigger_time: str,
    detail_url: str = "",
    system_version: str = "",
) -> str:
    """慢 SQL 三维聚合告警邮件正文（2026-12-08 方案 C）。

    一封信列全部命中维度：规模 / 严重度 / 趋势，各带当前值、阈值与口径说明。
    口径说明不可省——MySQL 的耗时是启动以来累计峰值，不是「本轮最慢」。
    """
    style = ALERT_LEVEL_STYLES.get(level, ALERT_LEVEL_STYLES["warning"])
    detail_link = ""
    if detail_url:
        detail_link = f"""
        <tr>
          <td align="center" style="padding: 8px 32px 24px;">
            <a href="{_escape(detail_url)}" style="display:inline-block; padding:10px 24px; background:#1F497D; color:#ffffff; text-decoration:none; border-radius:6px; font-size:14px;">
              查看详情
            </a>
          </td>
        </tr>"""
    rows = "".join(
        """<tr>
             <td style="padding:10px 12px; border-bottom:1px solid #e2e8f0; font-size:13px; color:#1a2434;">{metric}</td>
             <td style="padding:10px 12px; border-bottom:1px solid #e2e8f0; font-size:13px; color:#c0392b; font-weight:700;">{value}</td>
             <td style="padding:10px 12px; border-bottom:1px solid #e2e8f0; font-size:13px; color:#1a2434;">{threshold}</td>
             <td style="padding:10px 12px; border-bottom:1px solid #e2e8f0; font-size:12px; color:#5a6a80; line-height:1.5;">{note}</td>
           </tr>""".format(
            metric=_escape(str(item.get("metric", ""))),
            value=_escape(str(item.get("value", ""))),
            threshold=_escape(str(item.get("threshold", ""))),
            note=_escape(str(item.get("note", ""))),
        )
        for item in items
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>IIMS 慢 SQL 多维告警</title>
</head>
<body style="margin:0; padding:0; background:#f4f6f8; font-family:Arial, Helvetica, sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f4f6f8;">
    <tr>
      <td align="center" style="padding:24px 16px;">
        <table role="presentation" width="600" cellpadding="0" cellspacing="0" style="background:#ffffff; border-radius:8px; overflow:hidden;">
          <tr><td height="4" style="background:{style['level_color']};"></td></tr>
          <tr>
            <td style="padding:24px 32px 16px;">
              <p style="margin:0 0 4px; font-size:11px; letter-spacing:2px; color:#8a99ad;">IIMS 智能巡检系统</p>
              <h1 style="margin:0; font-size:20px; color:#1a2434;">
                {_escape(project_name)} · {_escape(style['level_label'])}告警｜{_escape(object_name)} · 慢 SQL 多维异常
              </h1>
            </td>
          </tr>
          <tr><td style="padding:0 32px;"><hr style="border:none; border-top:1px solid #e2e8f0; margin:0;"></td></tr>
          <tr>
            <td style="padding:20px 32px;">
              <p style="margin:0 0 16px; font-size:14px; color:#374151; line-height:1.6;">
                <strong>{_escape(project_name)}</strong> 项目检测到慢 SQL 多维异常（共 {len(items)} 项），请及时处理。
              </p>
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:6px; overflow:hidden;">
                <tr style="background:#eef2f7;">
                  <th align="left" style="padding:10px 12px; font-size:12px; color:#5a6a80;">指标</th>
                  <th align="left" style="padding:10px 12px; font-size:12px; color:#5a6a80;">当前值</th>
                  <th align="left" style="padding:10px 12px; font-size:12px; color:#5a6a80;">阈值</th>
                  <th align="left" style="padding:10px 12px; font-size:12px; color:#5a6a80;">口径说明</th>
                </tr>
                {rows}
                <tr>
                  <td colspan="4" style="padding:12px; font-size:12px; color:#5a6a80;">触发时间：{_escape(trigger_time)}</td>
                </tr>
              </table>
            </td>
          </tr>
          {detail_link}
          <tr>
            <td style="padding:16px 32px; background:#f8fafc; border-top:1px solid #e2e8f0;">
              <p style="margin:0; font-size:12px; color:#8a99ad; line-height:1.6;">
                此邮件由 IIMS 智能巡检系统自动发送。同一实例的规模 / 严重度 / 趋势命中合并为一封；
                同一问题 12 小时内仅通知一次。
                {_escape(' · ' + system_version if system_version else '')}
              </p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""


def send_slow_sql_grouped_email(
    slug: str,
    *,
    conn: sqlite3.Connection,
    level: str,
    object_name: str,
    items: list[dict],
    trigger_time: str,
    detail_url: str = "",
) -> EmailNotifyOutcome:
    """发送慢 SQL 三维聚合告警邮件（2026-12-08 方案 C）。

    与 :func:`send_threshold_alert_email` 共用 SMTP 配置、重试与异常收敛语义；
    一个实例一轮只发一封，异常不向上抛（调用方仍照常落库告警记录）。
    """
    config, reason = load_smtp_config(slug, conn=conn)
    if config is None:
        return EmailNotifyOutcome(sent=False, reason=reason)

    project = projects_dao.get(internal_scope(), conn, slug)
    project_name = project.name if project else slug

    from iims_server import version_string

    html_body = build_slow_sql_grouped_html(
        project_name=project_name,
        level=level,
        object_name=object_name,
        items=items,
        trigger_time=trigger_time,
        detail_url=detail_url or run_notice.absolute_link(f"/projects/{slug}/alerts"),
        system_version=version_string(),
    )
    style = ALERT_LEVEL_STYLES.get(level, ALERT_LEVEL_STYLES["warning"])
    subject = (
        f"【IIMS {style['level_label']}】{project_name}｜{object_name} · 慢 SQL 多维告警"
    )
    try:
        _send_via_smtp(config, subject, html_body, retries=SMTP_RETRY_ATTEMPTS)
    except Exception as exc:  # noqa: BLE001 —— 与阈值告警邮件同一降级语义
        _logger.exception("项目 %s 的慢 SQL 聚合告警邮件发送失败", slug)
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")
    return EmailNotifyOutcome(sent=True, reason=f"已发送 {level} 级别慢 SQL 聚合告警邮件")


def send_plain_notice(
    config: SmtpConfig,
    subject: str,
    html_body: str,
) -> EmailNotifyOutcome:
    """用已解密的 SMTP 配置发一封**通用通知邮件**（运维待办增量设计 §3.3）。

    与 `send_alert_email` / `send_threshold_alert_email` 的区别：不组装告警专属格式、
    **不重试**（唤起型旁路消息，失败原因由调用方记录）。异常收敛为 outcome，
    绝不外抛——`project_notify.send_project_notice` 的 SMTP 通道就是它。
    """
    try:
        _send_via_smtp(config, subject, html_body)
    except Exception as exc:  # noqa: BLE001
        _logger.exception("通用通知邮件发送失败：%s", subject)
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")
    return EmailNotifyOutcome(sent=True, reason="已发送")


def send_weekly_report_email(
    slug: str,
    *,
    conn: sqlite3.Connection,
    filename: str,
    content: bytes,
    window_label: str,
) -> EmailNotifyOutcome:
    """发送周报订阅邮件（带 Excel 附件；周报定时邮件设计 §5）。

    与告警邮件的三点不同（D2 口径）：
    - **不重试**（`retries=0`）：订阅类邮件失败一周可接受，错误记录在
      `project.weekly_report_last_error`，下周再试；
    - 收件人 = 项目 SMTP 配置的收件人（**同一份清单**，刻意不设第二份收件人字段）；
    - 失败返回 outcome、**绝不抛出**——调用方（调度 tick）全兜底。
    """
    config, reason = load_smtp_config(slug, conn=conn)
    if config is None:
        return EmailNotifyOutcome(sent=False, reason=reason)

    project = projects_dao.get(internal_scope(), conn, slug)
    project_name = project.name if project else slug
    subject = f"【IIMS 周报】{project_name} · {window_label}"
    html_body = (
        f"<h2>IIMS 周巡检报告</h2>"
        f"<p><strong>项目：</strong>{_escape(project_name)}</p>"
        f"<p><strong>报告周期：</strong>{_escape(window_label)}</p>"
        f"<p>周报 Excel 见附件；也可在监控页「周巡检报告」卡片随时预览或下载。</p>"
        f"<p style='color:#666;font-size:12px;margin-top:20px;'>"
        f"此邮件由 IIMS 智能巡检系统自动发送，请勿直接回复。</p>"
    )

    try:
        _send_via_smtp(config, subject, html_body, attachment=(filename, content))
    except Exception as exc:
        _logger.exception("项目 %s 的周报邮件发送失败", slug)
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")

    return EmailNotifyOutcome(sent=True, reason="周报邮件已发送")
