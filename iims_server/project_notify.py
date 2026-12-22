# iims_server/project_notify.py
"""项目级双通道通知的**公共发送层**（2026-11-13 运维待办增量设计 §3.3）。

从 `notify.py` 上移 webhook 解密为公开 API（`notify._webhook_for` 改薄调用，
不在公共层处理轮次抑制、升级或只推最新轮的策略），并补一个
**不带告警策略**的双通道发送入口 `send_project_notice`——运维待办通知这类
"唤起型"旁路消息只该发一次，不该继承轮次通知的重试与升级语义。

**秘密边界**：webhook 明文与 SMTP 密码都只在内存用一次，绝不进日志、审计或页面。
**任何异常全兜底**：解密失败、SMTP 不可达、webhook 未配置、密钥不可读，一律返回
结构化 outcome，绝不外抛到调用方（executor 挂钩路径）。

后台路径：经 `internal_scope()` 读项目配置，无"当前用户"上下文
（`tests/test_server_scope.py::INTERNAL_ALLOWED` 已登记本模块）。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, field, replace

from iims_server.core.share import send_feishu_card as core_send_feishu_card
from iims_server.core.share import send_feishu_webhook

from . import secretstore
from .dao import projects as projects_dao
from .dao.scope import internal_scope

__all__ = [
    "ProjectNoticeOutcome",
    "decrypt_webhook",
    "decrypt_wecom_webhook",
    "send_project_notice",
]

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProjectNoticeOutcome:
    """一次双通道通知的结果；两通道独立失败、互不阻断。"""

    feishu_sent: bool = False
    email_sent: bool = False
    reasons: list[str] = field(default_factory=list)

    @property
    def sent(self) -> bool:
        return self.feishu_sent or self.email_sent


def decrypt_webhook(slug: str, *, conn: sqlite3.Connection) -> tuple[str, str]:
    """取项目级 webhook 明文（解密失败/未配置都返回 ``("", 中文原因)``）。

    AAD 是 ``(固定哨兵串, slug)``——与 `projects.set_webhook_enc` 写入时一致；
    刻意**不**把密文、密钥或异常原文带进返回值，`reason` 只说明"哪一步不行"。
    （从 `notify._webhook_for` 上移，后者现在是本函数的薄调用。）
    """
    enc = projects_dao.webhook_enc(internal_scope(), conn, slug)
    if not enc:
        return "", "项目未配置飞书 webhook，跳过通知"
    key = secretstore.load_master_key()
    if key is None:
        return "", "密钥不可读（IIMS_SECRET_KEY_PATH），无法解密 webhook，跳过通知"
    try:
        return secretstore.decrypt_secret(
            enc, key, record_id=projects_dao.WEBHOOK_RECORD_ID, project_id=slug
        ), ""
    except Exception:  # noqa: BLE001 —— 解不开就是"不可用"，别把密文带出去
        _logger.warning("项目 %s 的 webhook 密文解不开（重新保存一次即可）", slug)
        return "", "webhook 密文无法解密（请重新保存一次），跳过通知"


def decrypt_wecom_webhook(slug: str, *, conn: sqlite3.Connection) -> tuple[str, str]:
    """取项目级企业微信机器人 webhook 明文；失败只返回中文原因。"""
    enc = projects_dao.wecom_webhook_enc(internal_scope(), conn, slug)
    if not enc:
        return "", "项目未配置企业微信 webhook，跳过通知"
    key = secretstore.load_master_key()
    if key is None:
        return "", "密钥不可读（IIMS_SECRET_KEY_PATH），无法解密企业微信 webhook，跳过通知"
    try:
        return secretstore.decrypt_secret(
            enc, key, record_id=projects_dao.WECOM_WEBHOOK_RECORD_ID, project_id=slug
        ), ""
    except Exception:  # noqa: BLE001
        _logger.warning("项目 %s 的企业微信 webhook 密文解不开（重新保存一次即可）", slug)
        return "", "企业微信 webhook 密文无法解密（请重新保存一次），跳过通知"


def send_project_notice(
    slug: str,
    *,
    conn: sqlite3.Connection,
    subject: str,
    text: str,
    html_body: str,
    send_feishu=None,
    send_email=None,
    card: dict | None = None,
    send_feishu_card=None,
) -> ProjectNoticeOutcome:
    """向项目的飞书 webhook 与 SMTP 收件人**各发一次**同一条通知。

    两通道独立失败、互不阻断：飞书解密失败不影响邮件，SMTP 未配置不影响飞书。
    ``send_feishu(webhook_url, text)`` / ``send_email(config, subject, html_body)``
    供测试注入（生产路径走 `core.share.send_feishu_webhook` 与
    `email_notify.send_plain_notice`）。**任何异常都在这里收敛**，绝不外抛。

    Args:
        card: 可选的飞书卡片（``dict``）。给了就发卡片，给了 ``send_feishu_card``
            就走它（测试注入点）；卡片**构建失败或发送失败不回退重投**——
            已提交的请求不重复投递，避免群里出现两条。
    """
    outcome = ProjectNoticeOutcome()
    reasons: list[str] = []

    # —— 飞书通道 ——
    try:
        webhook, reason = decrypt_webhook(slug, conn=conn)
        if not webhook:
            reasons.append(f"飞书：{reason}")
        elif card is not None:
            sender = send_feishu_card or core_send_feishu_card
            sender(webhook, card)
            outcome = replace(outcome, feishu_sent=True)
        else:
            sender = send_feishu or send_feishu_webhook
            sender(webhook, text)
            outcome = replace(outcome, feishu_sent=True)
    except Exception as exc:  # noqa: BLE001 —— 单通道失败不挡另一通道
        _logger.exception("项目 %s 的飞书通知发送失败", slug)
        reasons.append(f"飞书发送失败：{exc}")

    # —— SMTP 通道 ——
    try:
        from . import email_notify

        config, reason = email_notify.load_smtp_config(slug, conn=conn)
        if config is None:
            reasons.append(f"邮件：{reason}")
        else:
            sender = send_email or email_notify.send_plain_notice
            email_outcome = sender(config, subject, html_body)
            if email_outcome.sent:
                outcome = replace(outcome, email_sent=True)
            else:
                reasons.append(f"邮件：{email_outcome.reason or '发送失败'}")
    except Exception as exc:  # noqa: BLE001
        _logger.exception("项目 %s 的邮件通知发送失败", slug)
        reasons.append(f"邮件发送失败：{exc}")

    outcome = replace(outcome, reasons=reasons)
    return outcome
