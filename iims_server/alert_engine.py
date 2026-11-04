# iims_server/alert_engine.py
"""告警检测引擎（v1.1 主动告警）。

每次巡检后检查 `host_metrics` 最新值是否超阈值，生成 `alert_records`。
与现有 `host_thresholds.host_verdict()` 互补：
- `host_verdict()` 判断主机整体结论（ok/watch/bad），用于报告展示
- `alert_engine` 判断具体指标是否触发告警，用于主动通知

**告警级别**：
- warning：指标超过警戒阈值（如磁盘 70%）
- critical：指标超过严重阈值（如磁盘 90%）

**告警抑制**：同一问题（scope+ip+metric+level）在抑制窗口内只触发一次通知。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from typing import Sequence

from .dao import alert_records as records_dao
from .dao import alert_rules as rules_dao
from .dao import host_monitor as host_dao
from .dao.scope import internal_scope
from . import email_notify, notify

__all__ = [
    "AlertTrigger",
    "check_host_alerts",
    "process_alerts_for_run",
]

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AlertTrigger:
    """一条触发的告警。"""

    ip: str
    metric: str
    value: float
    threshold: float
    level: str  # 'warning' | 'critical'


def check_host_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    host_summary: dict,
) -> list[AlertTrigger]:
    """检查一台主机的指标是否触发告警。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        host_summary: 主机指标摘要 {"metric_name": value, ...}。

    Returns:
        触发的告警列表。
    """
    triggers = []
    ip = host_summary.get("ip", "")

    # 检查的指标列表（与 rules_dao.DEFAULT_THRESHOLDS 对齐）
    metrics_to_check = ["disk_usage", "memory_usage", "cpu_usage"]

    for metric in metrics_to_check:
        value = host_summary.get("summary", {}).get(metric)
        if value is None or not isinstance(value, (int, float)):
            continue

        # 检查 critical 级别
        critical_threshold = rules_dao.get_threshold(
            scope, conn, project_id, metric, level="critical"
        )
        if value >= critical_threshold:
            triggers.append(AlertTrigger(
                ip=ip,
                metric=metric,
                value=float(value),
                threshold=critical_threshold,
                level="critical",
            ))
            continue  # 同一指标只报最高级别

        # 检查 warning 级别
        warning_threshold = rules_dao.get_threshold(
            scope, conn, project_id, metric, level="warning"
        )
        if value >= warning_threshold:
            triggers.append(AlertTrigger(
                ip=ip,
                metric=metric,
                value=float(value),
                threshold=warning_threshold,
                level="warning",
            ))

    return triggers


def process_alerts_for_run(
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    hosts_data: dict,
) -> dict:
    """处理一轮巡检的告警：检查阈值、记录告警、发送通知。

    Args:
        conn: 数据库连接。
        project_id: 项目 slug。
        run_id: 巡检轮次 ID。
        hosts_data: 主机数据（来自 collect_hosts_for_report 的返回值）。

    Returns:
        {"checked": int, "triggered": int, "notified": int, "suppressed": int}
    """
    scope = internal_scope()
    hosts = hosts_data.get("hosts", [])

    result = {"checked": len(hosts), "triggered": 0, "notified": 0, "suppressed": 0}
    all_triggers: list[tuple[AlertTrigger, bool, str]] = []  # (trigger, notified, reason)

    for host in hosts:
        # 构建 summary 格式（与 host_dao.get_metrics_summary 返回一致）
        host_summary = {
            "ip": host.get("ip", ""),
            "summary": host.get("summary", {}),
        }

        triggers = check_host_alerts(scope, conn, project_id, host_summary)
        for trigger in triggers:
            result["triggered"] += 1

            # 检查是否被抑制
            suppressed, suppress_reason = records_dao.is_suppressed(
                scope, conn, project_id, trigger.ip, trigger.metric, trigger.level
            )

            if suppressed:
                result["suppressed"] += 1
                # 记录被抑制的告警
                records_dao.create_record(
                    scope, conn, project_id, trigger.ip, trigger.metric,
                    value=trigger.value,
                    threshold=trigger.threshold,
                    level=trigger.level,
                    notified=False,
                    suppressed=True,
                    suppress_reason=suppress_reason,
                )
                _logger.info(
                    "告警被抑制：项目=%s 主机=%s 指标=%s 级别=%s 原因=%s",
                    project_id, trigger.ip, trigger.metric, trigger.level, suppress_reason
                )
                all_triggers.append((trigger, False, suppress_reason))
                continue

            # 发送通知
            notified = False
            notify_error = ""
            notify_channels = []

            # 尝试飞书通知
            feishu_outcome = notify.run_completed(run_id, conn=conn)
            if feishu_outcome.feishu_sent:
                notified = True
                notify_channels.append("feishu")
            elif feishu_outcome.feishu_reason:
                notify_error = feishu_outcome.feishu_reason

            # 尝试邮件通知
            email_outcome = email_notify.send_alert_email(
                project_id, conn=conn, run_id=run_id
            )
            if email_outcome.sent:
                notified = True
                notify_channels.append("email")
            elif email_outcome.reason:
                notify_error = f"{notify_error}; {email_outcome.reason}" if notify_error else email_outcome.reason

            if notified:
                result["notified"] += 1

            # 记录告警
            records_dao.create_record(
                scope, conn, project_id, trigger.ip, trigger.metric,
                value=trigger.value,
                threshold=trigger.threshold,
                level=trigger.level,
                notified=notified,
                notify_channel=",".join(notify_channels),
                notify_error=notify_error[:500] if notify_error else "",
                suppressed=False,
            )
            all_triggers.append((trigger, notified, notify_error))

    return result
