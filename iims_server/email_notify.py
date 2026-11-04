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
import smtplib
import sqlite3
from dataclasses import dataclass
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Sequence

from . import secretstore
from .dao import inspection_runs as runs_dao
from .dao import item_results as results_dao
from .dao import projects as projects_dao
from .dao.scope import internal_scope

__all__ = [
    "EmailNotifyOutcome",
    "send_alert_email",
    "send_smtp_test_email",
    "SMTP_RECORD_ID",
]

_logger = logging.getLogger(__name__)

#: SMTP 密码加密用的 record_id（与 feishu_webhook 同模式：AAD 绑 slug）
SMTP_RECORD_ID = "smtp_password"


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
    slug: str, *, conn: sqlite3.Connection
) -> tuple[SmtpConfig | None, str]:
    """加载项目的 SMTP 配置（解密密码）。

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

    recipients_str = getattr(project, "smtp_recipients", "") or ""
    if not recipients_str:
        return None, "项目未配置邮件收件人，跳过邮件通知"
    recipients = [r.strip() for r in recipients_str.split(",") if r.strip()]
    if not recipients:
        return None, "项目邮件收件人列表为空，跳过邮件通知"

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
    escalate_after: int = 3,
) -> EmailNotifyOutcome:
    """发送巡检异常告警邮件。

    Args:
        slug: 项目 slug。
        conn: 数据库连接。
        run_id: 轮次 ID。
        streak: 连续失败次数。
        escalate_after: 升级阈值。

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
    )

    # 发送
    try:
        _send_via_smtp(config, subject, html_body)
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
    config, reason = load_smtp_config(slug, conn=conn)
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
        return EmailNotifyOutcome(sent=False, reason=f"SMTP 发送失败：{exc}")

    return EmailNotifyOutcome(sent=True, reason=f"测试邮件已发送到 {', '.join(recipients)}")


def _send_via_smtp(
    config: SmtpConfig,
    subject: str,
    html_body: str,
    *,
    override_recipients: Sequence[str] | None = None,
) -> None:
    """通过 SMTP 发送邮件（内部实现）。"""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = config.from_addr
    recipients = list(override_recipients) if override_recipients else config.recipients
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    if config.use_tls:
        if config.port == 465:
            server = smtplib.SMTP_SSL(config.host, config.port, timeout=30)
        else:
            server = smtplib.SMTP(config.host, config.port, timeout=30)
            server.starttls()
    else:
        server = smtplib.SMTP(config.host, config.port, timeout=30)

    try:
        if config.user and config.password:
            server.login(config.user, config.password)
        server.sendmail(config.from_addr, recipients, msg.as_string())
    finally:
        try:
            server.quit()
        except Exception:
            pass


def _build_alert_email_content(
    *,
    project_name: str,
    row: dict,
    streak: int,
    escalate_after: int,
    conn: sqlite3.Connection,
) -> tuple[str, str]:
    """构建告警邮件的标题和 HTML 正文。"""
    from datetime import datetime

    # 统计检查项
    parts = {"http": 0, "db": 0}
    for item in results_dao.list_for_run(int(row["id"]), conn=conn):
        if item["kind"] in parts:
            parts[item["kind"]] += 1
    snapshot = results_dao.snapshot_for_run(int(row["id"]), conn=conn) or {}
    hosts = snapshot.get("hosts") or {}

    # 标题
    if streak >= escalate_after:
        subject = f"【IIMS 告警】{project_name} - 连续 {streak} 次巡检异常"
    else:
        subject = f"【IIMS 告警】{project_name} - 巡检异常"

    # 正文
    started_at = row.get("started_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    run_id = int(row["id"])

    lines = [
        f"<h2>IIMS 智能巡检系统 - 异常告警</h2>",
        f"<p><strong>项目名称：</strong>{_escape(project_name)}</p>",
        f"<p><strong>巡检时间：</strong>{_escape(started_at)}</p>",
        f"<p><strong>巡检结论：</strong><span style='color: #C0504D;'>异常</span></p>",
        "",
        "<h3>检查项统计</h3>",
        "<table style='border-collapse: collapse; width: 100%; max-width: 500px;'>",
        f"<tr style='background-color: #f0f0f0;'>"
        f"<td style='border: 1px solid #ddd; padding: 8px;'>HTTP 检查项</td>"
        f"<td style='border: 1px solid #ddd; padding: 8px;'>{parts['http']}</td></tr>",
        f"<tr>"
        f"<td style='border: 1px solid #ddd; padding: 8px;'>数据库实例</td>"
        f"<td style='border: 1px solid #ddd; padding: 8px;'>{parts['db']}</td></tr>",
    ]

    if hosts:
        lines.extend([
            f"<tr style='background-color: #f0f0f0;'>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>主机总数</td>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>{hosts.get('total', 0)}</td></tr>",
            f"<tr>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>主机成功</td>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>{hosts.get('ok', 0)}</td></tr>",
            f"<tr style='background-color: #f0f0f0;'>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>主机预警</td>"
            f"<td style='border: 1px solid #ddd; padding: 8px;'>{hosts.get('warn', 0)}</td></tr>",
        ])

    lines.extend([
        "</table>",
        "",
        f"<p><a href='/runs/{run_id}/report' style='color: #2c5aa0;'>查看详细报告</a></p>",
        "",
        "<p style='color: #666; font-size: 12px; margin-top: 20px;'>"
        "此邮件由 IIMS 智能巡检系统自动发送，请勿直接回复。</p>",
    ])

    return subject, "\n".join(lines)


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
