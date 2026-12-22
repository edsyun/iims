# iims_server/self_check.py
"""服务端自监控（2026-11-13 设计）：把「库里已有、只在页面被动可见」的系统级异常
事实主动推一条飞书消息。

**结构性盲区（设计 §3，如实声明）**：APScheduler 线程整体死亡时，本模块的 job 与
采集 job 一起停——自检覆盖的是「调度器活着但子系统异常」，不是「调度器死了」
（那是外部监督的事：Docker healthcheck 只探 HTTP；进程外看门狗另行立项）。
"tick 心跳超期"检查因此刻意不做：它的通知者与被检者同生共死，是叫不醒自己的闹钟。

**D1 拍板**：通知通道 = 环境变量 ``IIMS_SELF_NOTIFY_WEBHOOK``（飞书群自定义机器人，
复用 `core.share.send_feishu_webhook`，与项目 webhook 同一发送实现）。未配置时降级为
纯落库记录（CLI 可见），绝不抛错。admin 全局配置页放 v1.3——webhook/SMTP 密文都是
项目级（AAD 绑 slug），全局凭据的存储语义值得单独设计。

**抑制口径**（与告警引擎同哲学）：per key 12h；``notified_at`` 只在发送**实际成功**
时写入——发送失败不写（持续故障 + 一次发送失败不该导致长时间静默，
`alert_records` F-04 同款）。

**value_text 语义**：``system_health`` 存的是「**当前未恢复**」的异常摘要——本轮
findings 不再包含的键会在收尾时清空（保留 ``notified_at`` 抑制记录），避免页面/CLI
展示过期异常。
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from iims_server.core.share import send_feishu_webhook

from . import db, paths
from .models import now_text

__all__ = [
    "ALERT_EMAIL_ERROR_WINDOW",
    "COLLECT_FAIL_WINDOW",
    "SELF_CHECK_TICK_SECONDS",
    "SUPPRESS_WINDOW",
    "WEBHOOK_ENV",
    "SelfCheckFinding",
    "collect_findings",
    "get_state",
    "list_active",
    "mark_read",
    "mark_archived",
    "run_self_check",
    "set_state",
]

_logger = logging.getLogger(__name__)

#: 自检 job 的间隔（秒）。检查全是轻量 SELECT，5 分钟足够及时。
SELF_CHECK_TICK_SECONDS = 300

#: 抑制窗口：同 key 12h 只通知一次（与告警引擎 DEFAULT_SUPPRESS_HOURS 同默认）。
SUPPRESS_WINDOW = timedelta(hours=12)

#: 采集/巡检是每日任务：观察窗口 = 最大间隔 + 1h 余量。
COLLECT_FAIL_WINDOW = timedelta(hours=25)

#: 告警邮件投递失败的统计窗口。
ALERT_EMAIL_ERROR_WINDOW = timedelta(hours=24)

#: 周报每周一次：观察窗口 7 天（D2：失败不重试，所以要让"失败"在下周再次尝试前一直可见）。
WEEKLY_FAIL_WINDOW = timedelta(days=7)

#: 系统级通知通道（D1）：飞书群自定义机器人 webhook。
WEBHOOK_ENV = "IIMS_SELF_NOTIFY_WEBHOOK"

_send_feishu = send_feishu_webhook


@dataclass(frozen=True)
class SelfCheckFinding:
    """一条当前未恢复的系统异常（key 是抑制与状态表的键）。"""

    key: str
    message: str


def _moment(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now().astimezone()


def _within(iso_text: str, now: datetime, window: timedelta) -> bool:
    """`now_text()` 形态的时间戳是否落在 ``(now - window, now]``；空串/坏值一律 False
    （拿不到时间 ≠ 近期发生过，不冒充）。"""
    if not iso_text:
        return False
    try:
        at = datetime.fromisoformat(iso_text)
    except ValueError:
        return False
    return now - window < at <= now


def collect_findings(conn: sqlite3.Connection, now: datetime) -> list[SelfCheckFinding]:
    """收集**当前未恢复**的异常事实（纯读，不写库不通知）。

    检查项清单见设计 §6（本函数即唯一实现，各分支注释 = 口径文档）。
    **不经过 Scope 体系**：自监控是系统级全表只读（状态属于系统不属于某个用户的
    某个项目），不构成 §2.9 的"项目作用域查询"。
    """
    findings: list[SelfCheckFinding] = []

    # —— C1/C2/C3/C6/C8：project 表五组调度状态（采集 / 巡检 / 周报 / 接口跑批 / 数据对账）——
    rows = conn.execute(
        "SELECT slug, name, schedule_enabled, schedule_last_ok, schedule_last_error,"
        " schedule_last_run_at, inspect_last_error, inspect_last_run_at,"
        " weekly_report_last_error, weekly_report_last_run_at,"
        " api_daily_last_error, api_daily_last_run_at,"
        " sync_check_last_error, sync_check_last_run_at"
        " FROM project WHERE enabled = 1 ORDER BY slug"
    ).fetchall()
    for row in rows:
        name = row["name"] or row["slug"]
        # C1 定时采集失败：项目开了调度、最近一轮在窗口内、ok=0（失败/未采成都算）。
        if (
            row["schedule_enabled"]
            and _within(row["schedule_last_run_at"], now, COLLECT_FAIL_WINDOW)
            and not int(row["schedule_last_ok"] or 0)
        ):
            findings.append(SelfCheckFinding(
                f"collect_fail:{row['slug']}",
                f"「{name}」最近一次定时采集失败：{row['schedule_last_error'] or '原因未知'}"
                "——见监控页「定时任务」卡片",
            ))
        # C2 定时巡检失败：巡检引擎把跳过/失败原因写进 inspect_last_error。
        if row["inspect_last_error"] and _within(
            row["inspect_last_run_at"], now, COLLECT_FAIL_WINDOW
        ):
            findings.append(SelfCheckFinding(
                f"inspect_fail:{row['slug']}",
                f"「{name}」最近一次定时巡检未成功：{row['inspect_last_error']}"
                "——见监控页「定时任务」卡片",
            ))
        # C3 周报发送失败：D2 口径不重试，7 天窗口内一直可见（否则静默一周）。
        if row["weekly_report_last_error"] and _within(
            row["weekly_report_last_run_at"], now, WEEKLY_FAIL_WINDOW
        ):
            findings.append(SelfCheckFinding(
                f"weekly_fail:{row['slug']}",
                f"「{name}」上一次周报邮件发送失败：{row['weekly_report_last_error']}"
                "——见监控页「周巡检报告」卡片（SMTP 配置或收件人）",
            ))
        # C6 接口调用跑批失败（迁移 0032）：每天 03:10 一轮，失败不重试（次日再试），
        # 窗口与采集/巡检同款 25h——失败后 24h 内的次日尝试会覆盖或清空该列。
        if row["api_daily_last_error"] and _within(
            row["api_daily_last_run_at"], now, COLLECT_FAIL_WINDOW
        ):
            findings.append(SelfCheckFinding(
                f"api_daily_fail:{row['slug']}",
                f"「{name}」上一次接口调用聚合未成功：{row['api_daily_last_error']}"
                "——见「接口调用分析」页（可手动补算）",
            ))
        # C8 数据对账跑批失败（迁移 0033）：列里只记「执行失败」（链路连不上/密钥不可
        # 读等无法对账）——「发现差异」（fail）是 finding 不是执行失败，走只报忧通知与
        # 对账页，不进这列。窗口同款 25h：次日到点的尝试会覆盖或清空。
        if row["sync_check_last_error"] and _within(
            row["sync_check_last_run_at"], now, COLLECT_FAIL_WINDOW
        ):
            findings.append(SelfCheckFinding(
                f"sync_check_fail:{row['slug']}",
                f"「{name}」上一次数据对账未成功：{row['sync_check_last_error']}"
                "——见「数据对账」页（链路配置或目标端可达性）",
            ))

    # —— C4：保留清理失败（_retention_tick 写入，成功清空）——
    retention = get_state(conn, "retention_error")
    if retention and retention["value_text"]:
        findings.append(SelfCheckFinding(
            "retention_error",
            f"数据保留清理上一轮失败：{retention['value_text']}——见运行日志与监控页",
        ))

    # —— C7：接口调用跑批整轮失败（_api_call_stats_tick 写入，成功清空）——
    # 与 C6 的分工：C6 是单项目失败（项目列还写得进），C7 是整轮崩了（连项目状态
    # 都没机会写）——两个口径互补，不要合并。
    api_daily = get_state(conn, "api_daily_error")
    if api_daily and api_daily["value_text"]:
        findings.append(SelfCheckFinding(
            "api_daily_error",
            f"接口调用跑批上一轮整体失败：{api_daily['value_text']}——见运行日志与监控页",
        ))

    # —— C9：数据对账跑批整轮失败（_sync_check_tick 写入，成功清空）——
    # 与 C8 的分工同 C6/C7：C9 = 整轮崩了（连库都开不了之类），互补不合并。
    sync_check_error = get_state(conn, "sync_check_error")
    if sync_check_error and sync_check_error["value_text"]:
        findings.append(SelfCheckFinding(
            "sync_check_error",
            f"数据对账跑批上一轮整体失败：{sync_check_error['value_text']}——见运行日志与监控页",
        ))

    # —— C5：告警邮件投递失败（近 24h 计数；SMTP 配置失效的被动观测面）——
    cutoff = (now - ALERT_EMAIL_ERROR_WINDOW).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM alert_records"
        " WHERE notify_error != '' AND triggered_at >= ?",
        (cutoff,),
    ).fetchone()
    if row and row["c"]:
        findings.append(SelfCheckFinding(
            "alert_email_error",
            f"近 24h 有 {row['c']} 条告警邮件投递失败——检查对应项目的 SMTP 配置"
            "（告警管理页可看到每条失败原因）",
        ))

    return findings


# ---------- system_health 的读写（每键一行 upsert） --------------------------------


def get_state(conn: sqlite3.Connection, key: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT key, value_text, value_at, notified_at FROM system_health WHERE key = ?",
        (key,),
    ).fetchone()


def set_state(
    conn: sqlite3.Connection, key: str, value_text: str, *, now: datetime | None = None
) -> None:
    """写一条状态（`_retention_tick` 的成功清空 / 失败记录都走这里）。

    刻意**不动** `notified_at`：抑制窗口的依据是"上次通知何时发出"，与状态本身无关。
    """
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO system_health (key, value_text, value_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text,"
            " value_at = excluded.value_at",
            (key, value_text, now_text(now)),
        )


def list_active(conn: sqlite3.Connection) -> list[dict]:
    """当前未恢复的系统异常行（门户首页「系统消息」卡数据源；**纯读**）。

    返回 ``{"key", "message", "at"}`` dict 列表，``value_at`` 倒序。与
    `collect_findings` 的分工：那是**检查项实现**（从各表现算），这个只读
    ``system_health`` 里已落库的状态——自检 tick 每 5 分钟维护一次，门户页读它
    不重复扫全库。键口径（哪些键带项目 slug、哪些是全局键）见
    :func:`collect_findings`；**消费方必须按其过滤 scope**（门户红线 R3：
    项目级键按 slug 判可见性，全局键只给超管）。

    **已归档的行不返回**（``archived = 1`` 的行已从首页隐藏，但仍保留在库里
    供审计追溯）。
    """
    rows = conn.execute(
        "SELECT key, value_text, value_at, read_at FROM system_health"
        " WHERE value_text != '' AND archived = 0"
        " ORDER BY value_at DESC, key"
    ).fetchall()
    return [
        {"key": row["key"], "message": row["value_text"], "at": row["value_at"] or "", "read_at": row["read_at"] or ""}
        for row in rows
    ]


def mark_read(conn: sqlite3.Connection, keys: list[str]) -> int:
    """批量标记系统消息已读（写入 ``read_at`` 时间戳）。

    Returns:
        实际更新的行数。
    """
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE system_health SET read_at = ?"
            f" WHERE key IN ({placeholders}) AND archived = 0",
            (now_text(), *keys),
        )
    return cursor.rowcount


def mark_archived(conn: sqlite3.Connection, keys: list[str]) -> int:
    """批量归档系统消息（设置 ``archived = 1``）。

    Returns:
        实际更新的行数。
    """
    if not keys:
        return 0
    placeholders = ",".join("?" for _ in keys)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE system_health SET archived = 1"
            f" WHERE key IN ({placeholders}) AND archived = 0",
            (*keys,),
        )
    return cursor.rowcount


def _notified_recently(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    row = get_state(conn, key)
    if row is None or not row["notified_at"]:
        return False
    try:
        at = datetime.fromisoformat(row["notified_at"])
    except ValueError:
        return False
    return now - SUPPRESS_WINDOW < at <= now


def _record_finding(
    conn: sqlite3.Connection,
    finding: SelfCheckFinding,
    *,
    notified: bool,
    now: datetime,
) -> None:
    """upsert 一条 finding 状态；`notified=True` 才写 `notified_at`（F-04 口径）。"""
    notified_at = now_text(now) if notified else ""
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO system_health (key, value_text, value_at, notified_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value_text = excluded.value_text,"
            " value_at = excluded.value_at,"
            # notified_at 只在本次**实际发出**时前进；未发出时保留旧值（重试依据）
            " notified_at = CASE WHEN ? != '' THEN excluded.notified_at"
            " ELSE system_health.notified_at END",
            (
                finding.key, finding.message, now_text(now),
                notified_at, notified_at,
            ),
        )


def _clear_recovered(conn: sqlite3.Connection, active_keys: set[str]) -> None:
    """本轮 findings 不再包含的键 = 异常已恢复：清 value（保留 notified_at 抑制记录）。

    必须**排除本轮键**而不是"有 finding 就整表不清"：混合场景（A 仍失败、B 已恢复）
    下后者会让 B 一直挂着旧摘要，状态表就不再是「当前未恢复」。
    """
    keys = tuple(sorted(active_keys))
    sql = "UPDATE system_health SET value_text = '', value_at = '' WHERE value_text != ''"
    if keys:
        sql += f" AND key NOT IN ({','.join('?' * len(keys))})"
    with db.transaction(conn):
        conn.execute(sql, keys)


def run_self_check(
    now: datetime | None = None,
    *,
    conn_factory: Callable[[Path], Any] = db.connect,
    send: Callable[[str, str], None] | None = None,
) -> dict:
    """跑一轮自检：收集 findings → 抑制检查 → 通知 → 落库。**全兜底绝不抛**。

    Returns:
        {"findings": int, "notified": int, "suppressed": int, "webhook_configured": bool}
    """
    moment = _moment(now)
    webhook = os.environ.get(WEBHOOK_ENV, "").strip()
    conn = conn_factory(paths.db_file())
    try:
        findings = collect_findings(conn, moment)
        notified = suppressed = 0
        for finding in findings:
            if _notified_recently(conn, finding.key, moment):
                suppressed += 1
                _record_finding(conn, finding, notified=False, now=moment)
                continue
            sent = False
            if webhook:
                try:
                    sender = send or _send_feishu
                    sender(webhook, f"[IIMS 自检] {finding.message}")
                    sent = True
                except Exception:  # noqa: BLE001 —— 发送失败不写 notified_at（下轮重试）
                    _logger.exception("自检通知发送失败（key=%s）", finding.key)
            if sent:
                notified += 1
            _record_finding(conn, finding, notified=sent, now=moment)
        _clear_recovered(conn, {f.key for f in findings})
        if findings:
            _logger.info(
                "自检完成：%d 项异常，通知 %d，抑制 %d（webhook %s）",
                len(findings), notified, suppressed, "已配置" if webhook else "未配置",
            )
        return {
            "findings": len(findings),
            "notified": notified,
            "suppressed": suppressed,
            "webhook_configured": bool(webhook),
        }
    finally:
        conn.close()
