# iims_server/notify.py
"""巡检通知（S4 第三篇）：轮次异常时推飞书 + 发邮件，连续失败升级。

**只报忧**：`status='fail'` 的轮次才推送——正常轮次每天一条会把群刷爆，而巡检的价值在于
"有问题时叫人"。停止 / 跳过（用户主动、重入）也不推：那不是"巡检发现问题"。

**只推最新那一轮**：同一串连续失败里，更早的轮次已经被后面的取代，重复推送等于刷屏
（`_is_latest_completed` 判定）。这条同时让"服务停了一天、恢复后补推"只推一条。

**连续失败升级**：从该轮往前数连续的 `fail` 次数（`_consecutive_failures`），达到
`ESCALATE_AFTER` 时在飞书和邮件的正文增加「请尽快处理」提示。

**通知抑制窗口**：同一项目在 `SUPPRESS_WINDOW_HOURS` 小时内已有失败轮次且**通知实际发出**
（`notified_at` 非空）时，抑制本轮通知。发送失败不据此抑制——否则持续故障 + 一次发送
失败会导致长时间静默。被抑制的轮次**不打断**连续失败计数（抑制的是"发不发通知"，不是
"连不连续"）。

**秘密边界**：webhook 是项目级密文（`project.feishu_webhook_enc`，AAD = slug），
本模块解密后**只在内存里**用一次，绝不进日志、审计或页面。SMTP 密码同理。

**失败方向**：发送失败（网络 / 机器人报错 / 密文解不开）**绝不影响巡检本身**——
巡检的结论早已落库，通知只是尽力而为；原因由 :class:`NotifyOutcome` 如实带回。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from iims_server.core.share import send_feishu_card, send_feishu_webhook

from . import email_notify, feishu_card, notify_policy, run_notice
from .dao import inspection_runs as runs_dao
from .dao import item_results as results_dao
from .dao import projects as projects_dao
from .dao.scope import internal_scope
from .models import now_text

__all__ = ["ESCALATE_AFTER", "SUPPRESS_WINDOW_HOURS", "NotifyOutcome", "run_completed"]

_logger = logging.getLogger(__name__)

#: 连续失败到几次算"升级"（设计 §8.2）。
ESCALATE_AFTER = run_notice.ESCALATE_AFTER

#: 通知抑制窗口（小时）。同一项目在此窗口内已有失败轮次且通知实际发出时，抑制本轮通知。
SUPPRESS_WINDOW_HOURS = 24

#: 部署级基础地址（`IIMS_BASE_URL`，如 `https://iims.example`）。**按调用时读环境变量**：
#: 轮次外部通知只认合法绝对地址。
BASE_URL_ENV = run_notice.BASE_URL_ENV
FEISHU_RUN_FORMAT_ENV = "IIMS_FEISHU_RUN_FORMAT"

#: 走飞书发送的实现（测试注入点：测试**绝不**发真实 webhook，AGENTS.md §2 第 2 条）。
_send_feishu = send_feishu_webhook
_send_feishu_card = send_feishu_card


@dataclass(frozen=True)
class NotifyOutcome:
    """一次通知尝试的结果（给调用方/测试一个可断言的结构，而不是只看日志）。"""

    sent: bool
    reason: str = ""
    streak: int = 0
    feishu_sent: bool = False
    feishu_reason: str = ""
    email_sent: bool = False
    email_reason: str = ""
    suppressed: bool = False


def run_completed(
    run_id: int,
    *,
    conn: sqlite3.Connection,
    send=None,
    base_url: str | None = None,
) -> NotifyOutcome:
    """轮次收尾后的通知入口（执行器在写完终态后调用）。

    Args:
        run_id: 轮次 id。
        conn: 数据库连接（执行器 worker 自己那条）。
        send: 注入纯文本发送器 ``(webhook_url, text) -> None``；``None`` = 按部署配置发送。
        base_url: 飞书预览链接前缀；``None`` = 读 ``IIMS_BASE_URL``，无有效地址不挂链接。

    Returns:
        :class:`NotifyOutcome`；**任何异常都在这里收敛**，绝不外抛。
    """
    try:
        outcome = _run_completed(run_id, conn=conn, send=send, base_url=base_url)
    except Exception as exc:  # noqa: BLE001 —— 通知绝不拖垮巡检
        _logger.exception("轮次 #%s 的通知流程失败", run_id)
        return NotifyOutcome(sent=False, reason=f"通知流程出错：{exc}")
    # 只挑值得看的打 INFO（2026-11-08 日志设计 §6）："正常轮次不推送"是每天的稳态、
    # 打了刷屏；发出 / 被抑制这两种才是回答"通知发没发出去、为什么没发"的关键。
    if outcome.sent:
        _logger.info("轮次 #%s 通知已发出：%s", run_id, outcome.reason)
    elif outcome.suppressed:
        _logger.info("轮次 #%s 通知被抑制：%s", run_id, outcome.reason)
    return outcome


def _run_completed(run_id, *, conn, send, base_url) -> NotifyOutcome:
    row = runs_dao.get(internal_scope(), run_id, conn=conn)
    if row["status"] != "fail":
        reason = (
            "本轮正常，不推送（通知只报忧）"
            if row["status"] == "ok"
            else f"轮次状态是 {row['status']}，不推送（只对异常轮次推送）"
        )
        return NotifyOutcome(sent=False, reason=reason)
    if not _is_latest_completed(row["project_slug"], run_id, conn=conn):
        return NotifyOutcome(sent=False, reason="后面还有更新的轮次，这一条不再推送")

    slug = row["project_slug"]
    streak = runs_dao.consecutive_failures(internal_scope(), slug, run_id, conn=conn)

    # 项目级推送开关（迁移 0048）：关掉「巡检异常」即不再推飞书与邮件，
    # 但**不影响落库与报告**——轮次本身已经写完终态才走到这里。
    if not notify_policy.scene_enabled(slug, "run_failure", conn=conn):
        return NotifyOutcome(
            sent=False,
            reason="该项目已关闭「巡检异常」消息推送",
            streak=streak,
        )

    # 抑制窗口检查：同一项目在窗口内已有失败轮次且通知实际发出时，抑制本轮通知。
    # 发送失败（notified_at 为空）不据此抑制——否则持续故障 + 一次发送失败会导致长时间静默。
    suppressed, suppress_reason = _is_suppressed(slug, conn=conn)
    if suppressed:
        return NotifyOutcome(
            sent=False,
            reason=suppress_reason,
            streak=streak,
            suppressed=True,
        )

    # 飞书通知
    feishu_sent = False
    feishu_reason = ""
    try:
        webhook, feishu_reason = _webhook_for(slug, conn=conn)
        if webhook:
            _send_run_feishu(webhook, row, streak=streak, conn=conn, base_url=base_url, send=send)
            feishu_sent = True
            feishu_reason = "已推送"
    except Exception as exc:  # noqa: BLE001 —— 飞书组装或发送失败不影响邮件
        _logger.warning("轮次 #%s 飞书通知失败：%s", run_id, type(exc).__name__)
        feishu_reason = "发送失败，请检查飞书机器人配置或网络"

    # 邮件通知
    email_sent = False
    email_reason = ""
    email_outcome = email_notify.send_alert_email(
        slug, conn=conn, run_id=run_id, streak=streak, escalate_after=ESCALATE_AFTER, base_url=base_url
    )
    email_sent = email_outcome.sent
    email_reason = email_outcome.reason

    # 综合结果：任一渠道成功即算成功
    any_sent = feishu_sent or email_sent
    to_reasons = []
    if feishu_sent:
        to_reasons.append("飞书已推送")
    elif feishu_reason:
        to_reasons.append(f"飞书：{feishu_reason}")
    if email_sent:
        to_reasons.append("邮件已发送")
    elif email_reason:
        to_reasons.append(f"邮件：{email_reason}")

    # 通知实际发出时记录 notified_at（用于抑制窗口判定）
    if any_sent:
        _mark_notified(run_id, conn=conn)

    return NotifyOutcome(
        sent=any_sent,
        reason="；".join(to_reasons) if to_reasons else "无可用通知渠道",
        streak=streak,
        feishu_sent=feishu_sent,
        feishu_reason=feishu_reason,
        email_sent=email_sent,
        email_reason=email_reason,
        suppressed=False,
    )


def _webhook_for(slug: str, *, conn: sqlite3.Connection) -> tuple[str, str]:
    """取项目级 webhook 明文（解密失败/未配置都返回 ``("", 中文原因)``）。

    实现已上移为 `project_notify.decrypt_webhook` 公开 API（运维待办通知共用同一份
    解密与中文 reason 口径）；本模块只保留薄调用——**策略逻辑（只报忧 / 升级 /
    抑制 / 只推最新轮）一行不动**。
    """
    from . import project_notify

    return project_notify.decrypt_webhook(slug, conn=conn)


def _is_latest_completed(slug: str, run_id: int, *, conn: sqlite3.Connection) -> bool:
    """这一轮是不是该项目**最新**的已完成轮次（同一串失败只推最后一条）。"""
    latest = runs_dao.latest_completed(internal_scope(), slug, conn=conn)
    return latest is not None and int(latest["id"]) == int(run_id)


def _is_suppressed(slug: str, *, conn: sqlite3.Connection) -> tuple[bool, str]:
    """检查该项目在抑制窗口内是否已有失败轮次且通知实际发出。

    抑制条件：窗口内存在 `status='fail'` 且 `notified_at IS NOT NULL` 的轮次。
    发送失败（`notified_at` 为空）不据此抑制——否则持续故障 + 一次发送失败会导致长时间静默。

    Returns:
        (is_suppressed, reason)：是否被抑制及原因。
    """
    cutoff = now_text(datetime.now() - timedelta(hours=SUPPRESS_WINDOW_HOURS))
    row = conn.execute(
        """SELECT id, notified_at FROM inspection_run
           WHERE project_slug = ? AND status = 'fail' AND notified_at IS NOT NULL
                 AND notified_at >= ?
           ORDER BY notified_at DESC, id DESC
           LIMIT 1""",
        (slug, cutoff),
    ).fetchone()
    if row:
        return True, f"窗口内已有失败轮次通知（#{row['id']}，{row['notified_at']}），抑制本轮"
    return False, ""


def _mark_notified(run_id: int, *, conn: sqlite3.Connection) -> None:
    """记录该轮通知实际发出的时间（用于抑制窗口判定）。

    只在通知**实际发出**（任一渠道成功）时调用；发送失败不调用。
    """
    conn.execute(
        "UPDATE inspection_run SET notified_at = ? WHERE id = ?",
        (now_text(), run_id),
    )


def _failure_summary(row, *, streak: int, conn: sqlite3.Connection) -> tuple[str, list[str]]:
    slug = row["project_slug"]
    project = projects_dao.get(internal_scope(), conn, slug)
    return run_notice.build_summary(
        row, results_dao.list_for_run(int(row["id"]), conn=conn),
        project_name=project.name if project is not None else slug,
        streak=streak, escalate_after=ESCALATE_AFTER,
    )


def _build_run_card(headline: str, lines: list[str], link: str, *,
                    failures: list[dict] | None = None, total: int = 0) -> dict:
    """巡检轮次异常卡：标题给结论，正文分区列失败项，报告入口做成按钮。

    Args:
        headline: 首屏结论（与纯文本首行同源）。
        lines: 纯文本摘要行，用于取副标题（轮次与开始时间）。
        link: 报告预览绝对地址；为空则不渲染按钮。
        failures: 结构化失败项；``None`` 时从 ``lines`` 还原（兼容旧调用方）。
        total: 失败项总数；用于"另有 N 项未展开"。
    """
    if failures is None:
        failures = _summary_failure_items(lines)
    if not total:
        total = _summary_failure_total(lines)
    extra = f"另有 {total - len(failures)} 项未展开" if total > len(failures) else ""
    if not failures:
        extra = "本轮异常，未取得可展示的 HTTP / 数据库失败明细"
    return feishu_card.failure_items_card(
        title=headline,
        subtitle=_summary_subtitle(lines),
        failures=failures,
        extra=extra,
        button_label="查看本轮报告",
        button_url=link,
        footer="此消息由 IIMS 自动发送，请勿直接回复。",
    )


def _summary_subtitle(lines: list[str]) -> str:
    """从文本摘要里取"轮次 #N ｜开始 时间"这一行做卡片副标题。"""
    for line in lines:
        if line.startswith("轮次 #"):
            return line
    return ""


def _summary_failure_items(lines: list[str]) -> list[dict]:
    """从文本摘要的"• 类型 · 名字 — 原因"行还原结构化失败项。

    **为什么不直接重算**：摘要与卡片必须同源（同一批失败项、同一套转义与限长）。
    重算一次会出现"卡片比正文多一项"这类不一致；这里从已生成的摘要行还原，
    保证两条通道看到的是同一份结论。
    """
    items: list[dict] = []
    for line in lines:
        if not line.startswith("• "):
            continue
        body = line[2:]
        kind, _, rest = body.partition(" · ")
        name, _, reason = rest.partition(" — ")
        items.append({
            "kind": "http" if kind == "HTTP" else "db",
            "name": name,
            "reason": reason,
        })
    return items


def _summary_failure_total(lines: list[str]) -> int:
    """从"HTTP / 数据库检查失败 N 项"这一行取失败总数。"""
    for line in lines:
        if line.startswith("HTTP / 数据库检查失败 "):
            digits = "".join(char for char in line if char.isdigit())
            return int(digits) if digits else 0
    return 0



def _send_run_feishu(webhook, row, *, streak, conn, base_url, send) -> None:
    headline, lines = _failure_summary(row, streak=streak, conn=conn)
    link = run_notice.absolute_link(run_notice.preview_path(row), base_url)
    if link and send is None and os.environ.get(FEISHU_RUN_FORMAT_ENV, "").strip() == "card":
        try:
            failures, total = run_notice.build_failure_items(
                results_dao.list_for_run(int(row["id"]), conn=conn)
            )
            card = _build_run_card(headline, lines, link, failures=failures, total=total)
        except (TypeError, ValueError) as exc:
            _logger.warning("轮次 #%s 飞书卡片构建失败：%s", row["id"], type(exc).__name__)
        else:
            _send_feishu_card(webhook, card)
            return
    action = f"查看本轮报告：{link}" if link else "请到 IIMS 查看巡检记录或运行日志"
    (send or _send_feishu)(webhook, "\n".join([headline, *lines, action]))
