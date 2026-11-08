# iims_server/notify.py
"""巡检通知（S4 第三篇）：轮次异常时推飞书 + 发邮件，连续失败升级。

**只报忧**：`status='fail'` 的轮次才推送——正常轮次每天一条会把群刷爆，而巡检的价值在于
"有问题时叫人"。停止 / 跳过（用户主动、重入）也不推：那不是"巡检发现问题"。

**只推最新那一轮**：同一串连续失败里，更早的轮次已经被后面的取代，重复推送等于刷屏
（`_is_latest_completed` 判定）。这条同时让"服务停了一天、恢复后补推"只推一条。

**连续失败升级**：从该轮往前数连续的 `fail` 次数（`_consecutive_failures`），达到
`ESCALATE_AFTER` 时在文案开头加一句"⚠️ 连续 N 次异常"——设计 §8.2 要的"连续 3 次失败升级"。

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
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from iims.core.share import ShareError, send_feishu_webhook

from . import email_notify, secretstore
from .dao import inspection_runs as runs_dao
from .dao import item_results as results_dao
from .dao import projects as projects_dao
from .dao.scope import internal_scope
from .models import now_text

__all__ = ["ESCALATE_AFTER", "SUPPRESS_WINDOW_HOURS", "NotifyOutcome", "run_completed"]

_logger = logging.getLogger(__name__)

#: 连续失败到几次算"升级"（设计 §8.2）。
ESCALATE_AFTER = 3

#: 通知抑制窗口（小时）。同一项目在此窗口内已有失败轮次且通知实际发出时，抑制本轮通知。
#: 与 alert_engine 的抑制窗口同口径（可配置常量），但时长更短（3h vs 12h），因为小时级
#: 巡检需要更快感知恢复。上线后可调。
SUPPRESS_WINDOW_HOURS = 3

#: 部署级基础地址（`IIMS_BASE_URL`，如 `https://iims.example`）。**按调用时读环境变量**：
#: 与 `paths.py` 的环境变量同一条约定（路径/地址不模块级固化）。留空 ⇒ 用相对路径，
#: 群里点开仍能跳到同一台机器的报告页。
BASE_URL_ENV = "IIMS_BASE_URL"

#: 走飞书发送的实现（测试注入点：测试**绝不**发真实 webhook，AGENTS.md §2 第 2 条）。
_send_feishu = send_feishu_webhook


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
        send: 发送实现，签名 ``(webhook_url, text) -> None``；``None`` = 真发飞书。
        base_url: 报告链接前缀；``None`` = 读 ``IIMS_BASE_URL``，再留空则用相对路径。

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
    streak = _consecutive_failures(slug, run_id, conn=conn)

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
    webhook, reason = _webhook_for(slug, conn=conn)
    if webhook:
        text = _message(row, streak=streak, conn=conn, base_url=base_url)
        sender = send or _send_feishu
        try:
            sender(webhook, text)
            feishu_sent = True
            feishu_reason = "已推送"
        except (ShareError, Exception) as exc:  # noqa: BLE001
            feishu_reason = f"飞书发送失败：{exc}"
    else:
        feishu_reason = reason

    # 邮件通知
    email_sent = False
    email_reason = ""
    email_outcome = email_notify.send_alert_email(
        slug, conn=conn, run_id=run_id, streak=streak, escalate_after=ESCALATE_AFTER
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

    AAD 是 ``(固定哨兵串, slug)``——与 `projects.set_webhook_enc` 写入时一致；
    刻意**不**把密文、密钥或异常原文带进返回值，`reason` 只说明"哪一步不行"。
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


def _is_latest_completed(slug: str, run_id: int, *, conn: sqlite3.Connection) -> bool:
    """这一轮是不是该项目**最新**的已完成轮次（同一串失败只推最后一条）。"""
    latest = runs_dao.latest_completed(internal_scope(), slug, conn=conn)
    return latest is not None and int(latest["id"]) == int(run_id)


def _consecutive_failures(slug: str, run_id: int, *, conn: sqlite3.Connection) -> int:
    """从这一轮往前数连续的 `fail` 次数（中间有 `ok` 就停）。

    **按 `id` 倒序**而不是时间戳：同一秒内的顺序不确定（与 `audit.list_recent` 同一条理由）。
    只数 `ok` / `fail` 两种终态：`stopped` / `skipped` 既不算失败也不算"正常跑过"，
    直接**中断计数**（用户主动停止之后的失败，不该继承停止之前的连续次数）。

    **被抑制的轮次不打断连续失败计数**：抑制的是"发不发通知"，不是"连不连续"。
    这里的计数基于 `status`，与抑制逻辑无关。
    """
    rows = conn.execute(
        "SELECT id, status FROM inspection_run WHERE project_slug = ? AND id <= ? "
        "AND status IN ('ok','fail','stopped','skipped') ORDER BY id DESC",
        (slug, run_id),
    ).fetchall()
    streak = 0
    for row in rows:
        if row["status"] != "fail":
            break
        streak += 1
    return streak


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


def _message(row, *, streak: int, conn: sqlite3.Connection, base_url: str | None) -> str:
    """通知正文（纯文本）：结论 + 各部分计数 + 报告链接。

    计数从**逐项结果**数出来（不是从 `kind` 猜）：一键巡检一轮里 HTTP 与数据库都在。
    """
    slug = row["project_slug"]
    project = projects_dao.get(internal_scope(), conn, slug)
    name = project.name if project is not None else slug
    parts = {"http": 0, "db": 0}
    for item in results_dao.list_for_run(int(row["id"]), conn=conn):
        if item["kind"] in parts:
            parts[item["kind"]] += 1
    snapshot = results_dao.snapshot_for_run(int(row["id"]), conn=conn) or {}
    hosts = (snapshot.get("hosts") or {})

    lines = []
    if streak >= ESCALATE_AFTER:
        lines.append(f"⚠️ 连续 {streak} 次巡检异常，请尽快处理")
    lines.append(f"【IIMS 巡检异常】{name}")
    lines.append(f"结论：异常（{row['started_at']}）")
    lines.append(f"HTTP 检查项 {parts['http']} · 数据库实例 {parts['db']}", )
    if hosts:
        lines.append(
            f"主机 {hosts.get('total', 0)} 台"
            f"（成功 {hosts.get('ok', 0)} · 预警 {hosts.get('warn', 0)}"
            f" · 未采集 {hosts.get('unseen', 0)}）"
        )
    link = _report_link(int(row["id"]), base_url)
    if link:
        lines.append(f"报告：{link}")
    return "\n".join(lines)


def _report_link(run_id: int, base_url: str | None) -> str:
    """报告链接：``<base>/runs/<id>/report``；没配 base_url 就给相对路径。"""
    base = (base_url if base_url is not None else os.environ.get(BASE_URL_ENV, "")).strip()
    path = f"/runs/{run_id}/report"
    return f"{base.rstrip('/')}{path}" if base else path
