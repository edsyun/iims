# iims_server/ops_todo_notify.py
"""运维待办的新行通知（2026-11-13 增量设计 §3）：**只在 insert 事件**把新待办
通过项目的飞书 + SMTP 双通道各发一次。

与第二稿（closed-loop 设计 §8）的两个模型差异，如实声明：
- 现有实现是**新行模型**（resolved 后再 fail 插新 pending 行，没有 reopen），所以
  "新建/重开时通知"在这里就是"新行 insert 时通知"——语义等价，无 occurrence；
- 12h 抑制靠**跨行继承**：`dao.ops_todo._upsert_one` 在插入时把同键上一行的
  ``notified_at`` 带过来（flappy 的 fail→ok→fail 只响一次），本模块只做判定与回写。
- **通知失败不重试**（增量设计 §3.4 取舍）：待办在页面常驻可见，通知只是唤起。

**只报忧的边界**：自动关闭不通知（恢复不是需要人处理的事件）——本模块只被
executor 的通知候选调用，天然满足。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime, timedelta

from . import db
from .models import now_text

__all__ = ["SUPPRESS_WINDOW", "notify_new_todos"]

_logger = logging.getLogger(__name__)

#: 12h 抑制窗口（与告警引擎 / 自监控同默认）。判定依据是行上的
#: ``notified_at``（insert 时已继承同键上一行的值）。
SUPPRESS_WINDOW = timedelta(hours=12)

#: 报告/页面链接前缀（与 `notify.py` 同一环境变量，引用其常量避免第二处字面量）。
from .notify import BASE_URL_ENV  # noqa: E402
from .notify import FEISHU_RUN_FORMAT_ENV as FEISHU_FORMAT_ENV  # noqa: E402


def _moment(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now().astimezone()


def notify_new_todos(
    conn: sqlite3.Connection,
    project_id: str,
    project_name: str,
    rows: list[dict],
    *,
    run_id: int,
    now: datetime | None = None,
    base_url: str | None = None,
    send_feishu=None,
    send_email=None,
    send_feishu_card=None,
) -> dict:
    """把本轮**新插入**的待办行合成一条双通道通知（聚合一条，不逐行刷屏）。

    Args:
        rows: `ops_todo.sync_from_run` 返回的 created 行（dict，含
            ``id / source_kind / source_key / detail / notified_at``）。
        base_url: 链接前缀；``None`` = 读 ``IIMS_BASE_URL``，再留空则用相对路径
            （仅用于待办通知）。
        send_feishu_card: 飞书卡片发送器注入点（测试用）；生产路径由
            `project_notify.send_project_notice` 走 `core.share.send_feishu_card`。

    Returns:
        {"candidates": int, "suppressed": int, "notified": int, "sent": bool}
        —— notified 是**写回 notified_at 的行数**（发送成功才写，F-04 同款）。
        **任何异常都在这里收敛**，绝不外抛到 executor。
    """
    moment = _moment(now)
    candidates = [r for r in rows if not _suppressed(r, moment)]
    suppressed = len(rows) - len(candidates)
    result = {
        "candidates": len(candidates),
        "suppressed": suppressed,
        "notified": 0,
        "sent": False,
        #: 未发送时的原因（关开关 / 无渠道等），便于调用方与日志区分"没发"的两种原因。
        "reason": "",
    }
    if not candidates:
        return result

    # 项目级推送开关（迁移 0048）：关掉「运维待办」即不发飞书与邮件。
    # **待办行已经在 `ops_todo.sync_from_run` 落库**，这里只决定推不推；
    # 返回 candidates=0 让调用方看到"有候选但按配置不推"。
    from . import notify_policy

    if not notify_policy.scene_enabled(project_id, "ops_todo", conn=conn):
        result["reason"] = "该项目已关闭「运维待办」消息推送"
        # 待办行已落库，只是不推送——打 INFO 便于回答"为什么群里没看到"。
        _logger.info(
            "运维待办通知按项目配置跳过：项目=%s 行数=%d", project_id, len(candidates),
        )
        return result

    from . import project_notify

    base = (base_url if base_url is not None else os.environ.get(BASE_URL_ENV, "")).strip()
    todo_link = f"{base.rstrip('/')}/projects/{project_id}/todos" if base else \
        f"/projects/{project_id}/todos"
    lines = [f"【运维待办】{project_name}：{len(candidates)} 项新异常待处理"]
    html_items: list[str] = []
    card_items: list[dict] = []
    for row in candidates:
        kind_label = row.get("kind_label") or row["source_kind"]
        detail = row.get("detail") or ""
        lines.append(f"- {kind_label}「{row['source_key']}」巡检异常"
                     + (f"：{detail}" if detail else ""))
        escaped_detail = str(detail).replace("&", "&amp;").replace("<", "&lt;")
        html_items.append(
            f"<li>{kind_label}「{row['source_key']}」巡检异常"
            + (f"：{escaped_detail}" if detail else "") + "</li>"
        )
        card_items.append({
            "kind": kind_label,
            "name": str(row["source_key"]),
            "reason": str(detail),
        })
    lines.append(f"处理入口：{todo_link}")

    text = "\n".join(lines)
    html_body = (
        f"<h3>【运维待办】{project_name}</h3>"
        f"<p>{len(candidates)} 项新异常待处理：</p>"
        f"<ul>{''.join(html_items)}</ul>"
        f"<p><a href='{todo_link}'>前往运维待办</a></p>"
        f"<p style='color:#666;font-size:12px;'>此消息由 IIMS 自动发送"
        f"（轮次 #{run_id}），请勿直接回复。</p>"
    )

    # 卡片只在部署显式开启且有**绝对可点击地址**时发；否则走纯文本。
    # 相对路径在群里点不开，不发卡片。
    card = None
    card_sender = None
    if base and os.environ.get(FEISHU_FORMAT_ENV, "").strip() == "card":
        from . import feishu_card

        card = feishu_card.todo_card(
            title=f"{project_name} · 运维待办",
            subtitle=f"{len(candidates)} 项新异常待处理 ｜ 轮次 #{run_id}",
            items=card_items,
            button_label="前往运维待办",
            button_url=todo_link,
            footer="此消息由 IIMS 自动发送，请勿直接回复。",
        )
        card_sender = send_feishu_card

    outcome = project_notify.send_project_notice(
        project_id,
        conn=conn,
        subject=f"【运维待办】{project_name}：{len(candidates)} 项新异常",
        text=text,
        html_body=html_body,
        send_feishu=send_feishu,
        send_email=send_email,
        card=card,
        send_feishu_card=card_sender,
    )
    if outcome.sent:
        result["sent"] = True
        ts = now_text(moment)
        # 显式事务：executor 的连接在钩子段之后还要跑 `_notify`，残留的未提交
        # 事务会在 close 时被静默丢弃（sqlite3 默认 autocommit=False）。
        with db.transaction(conn):
            for row in candidates:
                conn.execute(
                    "UPDATE ops_todo SET notified_at = ? WHERE id = ?",
                    (ts, row["id"]),
                )
                result["notified"] += 1
        _logger.info(
            "运维待办通知已发送：项目=%s 行数=%d（飞书=%s 邮件=%s）",
            project_id, len(candidates), outcome.feishu_sent, outcome.email_sent,
        )
    else:
        # 通知失败不重试（增量设计 §3.4 取舍）：待办常驻页面，原因进日志。
        _logger.warning(
            "运维待办通知未发出：项目=%s 原因=%s", project_id, "; ".join(outcome.reasons)
        )
    return result


def _suppressed(row: dict, now: datetime) -> bool:
    """继承来的 `notified_at` 落在 12h 窗口内 → 跳过（同问题只响一次）。"""
    notified_at = row.get("notified_at") or ""
    if not notified_at:
        return False
    try:
        at = datetime.fromisoformat(notified_at)
    except ValueError:
        return False
    return now - SUPPRESS_WINDOW < at <= now
