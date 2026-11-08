# iims_server/alert_engine.py
"""告警检测引擎（v1.1 主动告警）。

每次巡检后检查主机指标（`host_metrics` 摘要）与数据库指标（`DbCheck.prometheus_metrics`）
是否超阈值，生成 `alert_records`。与现有 `host_thresholds.host_verdict()` 互补：
- `host_verdict()` 判断主机整体结论（ok/watch/bad），用于报告展示
- `alert_engine` 判断具体指标是否触发告警，用于主动通知

**检测范围**（与 `rules_dao.DEFAULT_THRESHOLDS` 对齐，8.4 适配设计 §5）：
- 主机：disk_usage / memory_usage / cpu_usage（db_connections 是存量档位，引擎未接入）
- 数据库：db_replication_lag（主从延迟，秒）——复制线程断不走这里：那已把整轮
  verdict 判 fail，由轮次异常通知链路负责，两条链路不重复报警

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
from .dao import projects as projects_dao
from .dao.scope import internal_scope
from . import email_notify
from .models import now_text

__all__ = [
    "AlertTrigger",
    "check_host_alerts",
    "check_db_alerts",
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


#: DB 侧检测的指标 → `DbCheck.prometheus_metrics` 里的取值 key（与时序写入同源）
_DB_METRIC_SOURCES: dict[str, str] = {
    "db_replication_lag": "mysql_slave_status_seconds_behind_master",
}


def _format_alert_value(metric: str, value: float) -> str:
    """邮件数值文案：主从延迟单位是秒（``120s``），其余指标是百分比（``92.5%``）。"""
    if metric == "db_replication_lag":
        return f"{value:g}s"
    return f"{value:.1f}%"


def check_db_alerts(
    scope,
    conn: sqlite3.Connection,
    project_id: str,
    db_report,
) -> list[AlertTrigger]:
    """检查一轮 DB 巡检结果是否触发告警（8.4 适配设计 §5.1）。

    数据源是 `DbCheck.prometheus_metrics`（与时序写入同源，**可解析为 float 才有效**）；
    巡检失败的实例没有 prometheus 指标，自然跳过（拿不到不检测）。
    对象标识（`AlertTrigger.ip`）用 ``host:port``——同主机多实例的抑制键
    （scope+ip+metric+level）不会互相吞掉。
    """
    triggers: list[AlertTrigger] = []
    for check in getattr(db_report, "checks", None) or []:
        instance = getattr(check, "instance", None)
        prometheus = getattr(check, "prometheus_metrics", None) or {}
        if instance is None:
            continue
        object_id = f"{instance.host}:{instance.port}"
        for metric, source_key in _DB_METRIC_SOURCES.items():
            raw = prometheus.get(source_key)
            if raw is None:
                continue
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue

            # 检查 critical 级别（同一指标只报最高级别）
            critical_threshold = rules_dao.get_threshold(
                scope, conn, project_id, metric, level="critical"
            )
            if value >= critical_threshold:
                triggers.append(AlertTrigger(
                    ip=object_id,
                    metric=metric,
                    value=value,
                    threshold=critical_threshold,
                    level="critical",
                ))
                continue

            warning_threshold = rules_dao.get_threshold(
                scope, conn, project_id, metric, level="warning"
            )
            if value >= warning_threshold:
                triggers.append(AlertTrigger(
                    ip=object_id,
                    metric=metric,
                    value=value,
                    threshold=warning_threshold,
                    level="warning",
                ))
    return triggers


def process_alerts_for_run(
    conn: sqlite3.Connection,
    project_id: str,
    run_id: int,
    hosts_data: dict,
    db_report=None,
) -> dict:
    """处理一轮巡检的告警：检查阈值、记录告警、发送通知。

    Args:
        conn: 数据库连接。
        project_id: 项目 slug。
        run_id: 巡检轮次 ID。
        hosts_data: 主机数据（来自 collect_hosts_for_report 的返回值）。
        db_report: DB 巡检结果（`DbInspectionReport`，可为 None）——DB 指标
            检测与主机共用同一条「抑制判定 → 通知 → 落库」流水线（8.4 适配设计 §5.1）。

    Returns:
        {"checked": int, "triggered": int, "notified": int, "suppressed": int}
        其中 checked = 主机数 + DB 实例数（检测对象总数）。
    """
    scope = internal_scope()
    hosts = hosts_data.get("hosts", [])
    db_checks = list(getattr(db_report, "checks", None) or [])

    result = {
        "checked": len(hosts) + len(db_checks),
        "triggered": 0,
        "notified": 0,
        "suppressed": 0,
    }
    all_triggers: list[tuple[AlertTrigger, bool, str]] = []  # (trigger, notified, reason)

    triggers: list[AlertTrigger] = []
    for host in hosts:
        # 构建 summary 格式（与 host_dao.get_metrics_summary 返回一致）
        host_summary = {
            "ip": host.get("ip", ""),
            "summary": host.get("summary", {}),
        }
        triggers.extend(check_host_alerts(scope, conn, project_id, host_summary))
    triggers.extend(check_db_alerts(scope, conn, project_id, db_report))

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
                "告警被抑制：项目=%s 对象=%s 指标=%s 级别=%s 原因=%s",
                project_id, trigger.ip, trigger.metric, trigger.level, suppress_reason
            )
            all_triggers.append((trigger, False, suppress_reason))
            continue

        # 发送通知（F-01/F-03 修复后的口径）：
        # - **不调** `notify.run_completed`：那是轮次级通知的入口，执行器收尾的
        #   `_notify` 已经统一负责一次；且此刻轮次还是 running，"只报忧"口径下
        #   它必然提前返回——留着只是无效调用。
        # - **不发**轮次级告警邮件（`send_alert_email`）：每 trigger 发一封近乎相同
        #   的轮次级邮件 = 双重发送（F-01，测试 TC-T4-008 复现）。
        # - 改为对**每个未被抑制的 trigger** 发一封 A6 阈值告警邮件
        #   （`send_threshold_alert_email`，含指标/当前值/阈值明细）——
        #   每个新问题一封专属邮件，12h 抑制控噪（F-03 接入模板）。
        notified = False
        notify_error = ""
        notify_channels = []

        project = projects_dao.get(internal_scope(), conn, project_id)
        project_name = project.name if project else project_id
        metric_label = rules_dao.METRIC_LABELS.get(trigger.metric, trigger.metric)
        email_outcome = email_notify.send_threshold_alert_email(
            project_id,
            conn=conn,
            level=trigger.level,
            object_name=trigger.ip,
            metric_name=metric_label,
            current_value=_format_alert_value(trigger.metric, trigger.value),
            threshold_value=_format_alert_value(trigger.metric, trigger.threshold),
            trigger_time=now_text(),
        )
        if email_outcome.sent:
            notified = True
            notify_channels.append("email")
        elif email_outcome.reason:
            notify_error = email_outcome.reason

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
