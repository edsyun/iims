# iims_server/web/routes_alerts.py
"""告警管理页面路由（v1.1 F1/F3）。

- ``GET  /projects/{project_id}/alerts``            告警列表页（筛选 + 分页 + 批量操作）
- ``POST /projects/{project_id}/alerts/batch-status`` 批量更新告警状态（表单 POST）
- ``GET  /projects/{project_id}/trend``             指标趋势页（多指标折线，7 天 / 30 天）

RBAC：查看走 ``VIEW_REPORTS``（与慢 SQL 监控一致）；状态更新是运维动作，走
``RUN_INSPECTION``（operator 及以上）。B8/B9 的 REST JSON API 由后端交付（11-13/11-17），
页面按服务端渲染惯例直接调 DAO——**不重复实现一套筛选语义**（列级过滤只在 DAO 层，
AGENTS.md §2 第 9 条）。

趋势页的第三种对象是 **Flink CDC 链路**（``scope=flink_link``）：巡检轮次已经把裸指标
写进 `metric_timeseries`（`timeseries.py`），所以这里只加一种对象类型与指标清单，
**不另起一套趋势页**。指标白名单与中文标签的唯一来源是 `timeseries` 模块的公开常量。

趋势图的阈值带只用 ``iims_server/core/host_thresholds.py`` 的既有常量（阈值唯一来源，
AGENTS.md §4.2），CPU / inode / 数据库 / Flink 指标没有页面级阈值定义，不画带。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from iims_server.core import trend_chart
from iims_server.core.report import HOST_TREND_METRICS
from iims_server.core.slow_sql_attribution import attribute_entry
from iims_server.core.slow_sql_thresholds import slow_query_tier

from .. import rbac
from ..dao import alert_rules
from ..dao import alert_snapshots as snapshots_dao
from ..dao import audit as audit_dao
from ..dao import flink_links as flink_dao
from ..dao import host_monitor as host_dao
from ..dao import instances as instances_dao
from ..dao import k8s_clusters as k8s_dao
from ..dao import metric_timeseries as ts_dao
from ..dao import projects as projects_dao
from ..dao import rocketmq_clusters as rocketmq_dao
from ..dao.alert_records import (
    ALERT_STATUSES,
    batch_update_status,
    count_by_filter,
    get_by_id,
    list_by_filter,
)
from ..dao.scope import Scope
from ..models import User
from ..timeseries import (
    FLINK_METRIC_LABELS,
    FLINK_TIMESERIES_METRICS,
    K8S_METRIC_LABELS,
    K8S_TIMESERIES_METRICS,
    ROCKETMQ_METRIC_LABELS,
    ROCKETMQ_TIMESERIES_METRICS,
)
from . import deps
from .rendering import render

__all__ = ["router"]

#: 项目作用域页面用得上（与 routes_slow_sql 同款）
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
_REQUIRE_RUN = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()

#: 列表页每页条数（告警行是短行，20 条一屏足够；分页控件比慢 SQL 的
#: "Top N + 展开"更直白——告警要按时间浏览，不是挑 Top）
_PAGE_SIZE = 20

#: 时间范围闭集合 → 天数（``all`` 不限）
_RANGES: dict[str, int] = {"7d": 7, "30d": 30}

#: 批量状态更新的目标闭集合：pending 是"打回未处理"吗？不是——告警处理流程只向前
#: （未处理 → 已确认 → 已处理 → 已归档），回到 pending 没有业务语义，所以这里放三个目标。
_BATCH_TARGETS = ("acknowledged", "resolved", "archived")

#: 主机指标与阈值带：**复用日报趋势图的同一份清单**（HOST_TREND_METRICS），
#: 阈值口径只此一处（AGENTS.md §4.2）；inode / 数据库指标无页面级阈值定义，不画带。
_HOST_THRESHOLDS: dict[str, tuple[float | None, float | None]] = {
    key: (warn, fail) for key, _label, warn, fail in HOST_TREND_METRICS
}
#: 趋势页指标中文名（与告警页的 alert_rules.METRIC_LABELS 分开，两页需求集合不同）
_TREND_METRIC_LABELS: dict[str, str] = {
    key: label for key, label, *_ in HOST_TREND_METRICS
}
_TREND_METRIC_LABELS.update(
    {
        "cpu_loadavg": "CPU 负载（1 分钟）",
        "cpu_loadavg_5": "CPU 负载（5 分钟）",
        "cpu_loadavg_15": "CPU 负载（15 分钟）",
        "inode_usage": "inode 使用率",
        "slow_sql_count": "慢 SQL 数量",
        "connections": "连接数",
    }
)
# Flink 裸指标标签同样只此一份（与写入时序的白名单同源）；
# RocketMQ / K8s 标签同源（timeseries 模块），趋势页不另写映射。
_TREND_METRIC_LABELS.update(FLINK_METRIC_LABELS)
_TREND_METRIC_LABELS.update(ROCKETMQ_METRIC_LABELS)
_TREND_METRIC_LABELS.update(K8S_METRIC_LABELS)

#: 趋势页各 scope 的指标清单（与 B9 spec 的"支持的指标名"一一对应；
#: Flink / RocketMQ / K8s 走时序模块白名单）。
#: 主机 scope（2026-11-12）：cpu_usage 下线（口径是「开机以来均值」，趋势意义弱），
#: 换成负载三键 cpu_loadavg/_5/_15（无量纲负载值，见 timeseries._HOST_METRICS）。
_HOST_METRICS = (
    "cpu_loadavg", "cpu_loadavg_5", "cpu_loadavg_15",
    "memory_usage", "disk_usage", "inode_usage",
)
_DB_METRICS = ("slow_sql_count", "connections", "memory_usage", "disk_usage")
_SCOPE_METRICS: dict[str, tuple[str, ...]] = {
    "host": _HOST_METRICS,
    "db_instance": _DB_METRICS,
    "flink_link": FLINK_TIMESERIES_METRICS,
    "rocketmq_cluster": ROCKETMQ_TIMESERIES_METRICS,
    "k8s_cluster": K8S_TIMESERIES_METRICS,
}
#: Flink 默认勾三个最能一眼看出链路健康度的指标（延迟 / checkpoint / 重启）。
_FLINK_DEFAULT_METRICS = ("lag_seconds", "checkpoint_failed_recent", "restarts_total")
#: RocketMQ 默认三项（重启增量 / 近 1h 事件 / NodePort 不可达）。
_ROCKETMQ_DEFAULT_METRICS = (
    "pod_restarts_delta", "warning_events_1h", "nodeport_unreachable",
)
#: K8s 默认三项（未就绪节点 / 未调度 Pending / 节点总数）。
_K8S_DEFAULT_METRICS = (
    "k8s:nodes:not_ready", "k8s:pods:unscheduled_pending", "k8s:nodes:total",
)
_SCOPE_LABELS = {
    "host": "主机",
    "db_instance": "数据库实例",
    "flink_link": "Flink CDC 链路",
    "rocketmq_cluster": "RocketMQ 集群",
    "k8s_cluster": "K8s 集群",
}
#: 未勾选指标时的默认项（按对象类型分派，闭集合内取值）。
#: 主机默认勾负载三键 + 内存/磁盘共五项（cpu_usage 已下线，inode 保持手动勾选）；
#: DB 维持历史默认（清单前三个核心指标），其余 scope 各三项——
#: 2026-11-12 起去掉全局 [:3] 截断，默认项条数由各清单自定。
_DB_DEFAULT_METRICS = ("slow_sql_count", "connections", "memory_usage")
_DEFAULT_METRICS: dict[str, list[str]] = {
    "host": [
        "cpu_loadavg", "cpu_loadavg_5", "cpu_loadavg_15",
        "memory_usage", "disk_usage",
    ],
    "db_instance": list(_DB_DEFAULT_METRICS),
    "flink_link": list(_FLINK_DEFAULT_METRICS),
    "rocketmq_cluster": list(_ROCKETMQ_DEFAULT_METRICS),
    "k8s_cluster": list(_K8S_DEFAULT_METRICS),
}

_STATUS_LABELS = {
    "pending": "未处理",
    "acknowledged": "已确认",
    "resolved": "已处理",
    "archived": "已归档",
}


#: 慢 SQL 四档指标（条数 / 最慢耗时 / 跨轮突增 / 速率）——详情页都要给出语句明细。
#: 与 ``alert_engine._SLOW_SQL_METRICS`` 同集合，但这里**只用于页面**，不反向 import
#: 引擎（路由层不依赖检测逻辑）。集合一致性由
#: ``tests/test_server_alert_slow_sql_diagnosis.py::test_slow_sql_metric_sets_aligned`` 钉住。
_SLOW_SQL_ALERT_METRICS = frozenset({
    "slow_sql_count", "slow_sql_max_ms",
    "slow_sql_spike_digests", "slow_sql_exec_per_hour",
})


def _snapshot_sql_fields(item: dict) -> dict:
    """一条快照明细 → 页面用的 SQL 展示字段。

    - ``sql_full``：快照里保留的**最长**文本（= 采集侧 ``sql_template``，MySQL 为
      digest 归一键、Doris digest 缺失时是审计日志 SQL 原文）——不在这里二次截断；
    - ``sql_brief``：表格行内显示的一行摘要（换行压成空格，超长由 CSS 省略号处理）；
    - ``sql_source``：告诉处理人这段 SQL 是什么——归一模板（``?`` 占位，不能直接执行）
      还是原文（可粘到客户端 EXPLAIN）。判定只看有没有占位符，不做语义猜测。
    """
    full = str(item.get("sql_template") or "")
    brief = " ".join(full.split())
    return {
        "sql_full": full,
        "sql_brief": brief,
        "sql_source": "归一模板" if "?" in full else "SQL 原文",
    }


def _focus_snapshot(project_id, entries, record, scope, conn):
    """按告警指标裁剪快照条目，返回 ``(entries, note)``。

    ``slow_sql_count`` / ``slow_sql_exec_per_hour`` 是 TopN 聚合口径 → 全部保留；
    ``slow_sql_max_ms`` 只留达到告警值的语句（峰值来源）；``slow_sql_spike_digests``
    只留跨轮突增的 digest。裁剪后为空时**不隐藏**——退回完整快照并说明「本轮快照里
    没有与该指标直接对应的语句」，让处理人仍能看到当轮 TopN 全貌。

    突增判定需要上一轮基线（``slow_sql_history``）；查不到基线时按「首次出现」处理，
    与引擎 ``spike_count`` 同口径（宁可判不出，不拿 0 冒充）。
    """
    if record.metric not in ("slow_sql_max_ms", "slow_sql_spike_digests"):
        return entries, ""

    if record.metric == "slow_sql_max_ms":
        floor = float(record.value or 0.0)
        kept = [
            e for e in entries
            if float(e.get("max_ms") or 0.0) >= floor > 0.0
        ]
        if kept:
            return kept, (
                f"仅显示最慢耗时 ≥ {floor:g} ms 的语句"
                "（该指标取本轮语句峰值，其余条目见慢 SQL 监控页）"
            )
        return entries, "本轮快照中没有达到告警值的语句，以下为当轮 TopN 全貌"

    # slow_sql_spike_digests：只看「次数突增」，取数口径与引擎 `_slow_sql_metric_values`
    # 一致（TopN 上跑 `core.slow_sql_view.spike_count`，倍数 / 增量阈值只在那里定义；
    # 基线取 `slow_sql_history` 的上一轮，与引擎 `_trend_map_for_check` 同一条查询）。
    # 查不到任何基线 → 全部按「首次出现」处理，spike 恒为 0，此时**不裁剪**、只说明原因。
    from iims_server.core.slow_sql_view import spike_count

    trend_map = _trend_map_from_history(project_id, entries, scope, conn)
    if not trend_map:
        return entries, "缺少上一轮基线，无法定位突增语句，以下为当轮 TopN 全貌"
    kept = [
        e for e in entries
        if spike_count([_SnapshotView(e)], trend_map) > 0
    ]
    if kept:
        return kept, (
            f"仅显示命中跨轮突增的语句（本指标值 {record.value:g} 条，"
            "倍数 / 增量阈值见告警规则页）"
        )
    return entries, "未能定位突增语句（本轮已回落），以下为当轮 TopN 全貌"


class _SnapshotView:
    """把快照里的 **dict** 包成 ``spike_count`` / ``trend_key`` 认的属性视图。

    ``slow_sql_view`` 的公开函数是按 ``getattr`` 读字段的（采集侧与报告侧传的是
    ``SlowSqlEntry``），而快照条目是 ``asdict`` 后的 dict——直接传 dict 会让
    ``trend_key`` 拿不到 ``sql_template`` 而静默不判定。这里只做一次只读适配，
    不改 ``slow_sql_view`` 的签名（那边的契约归报告侧共用）。
    """

    __slots__ = ("_data",)

    def __init__(self, data: dict) -> None:
        self._data = data

    def __getattr__(self, name: str):
        try:
            return self._data[name]
        except KeyError as exc:  # 缺字段按「不可得」处理（与 SlowSqlEntry 默认值同向）
            raise AttributeError(name) from exc


def _trend_map_from_history(project_id, entries, scope, conn) -> dict[str, dict]:
    """为快照明细取上一轮基线：``{sql_digest: {"prev_max_ms", "prev_count"}}``。

    ``trend_for_digest`` 的键与 ``slow_sql_history.sql_digest`` 同为采集侧
    ``sql_template``（``core.slow_sql_view.trend_key`` 在 Web 侧读的是同一个字段），
    所以 dict 快照直接按 ``sql_template`` 查。任一查询失败只让该条退化为「首次出现」。
    """
    from iims_server.dao.slow_sql_history import trend_for_digest

    trend_map: dict[str, dict] = {}
    for entry in entries:
        key = str(entry.get("sql_template") or "")
        if not key or key in trend_map:
            continue
        try:
            found = trend_for_digest(scope, key, project_id, "", conn=conn)
        except Exception:  # noqa: BLE001 —— 基线查不到不该让详情页 500
            found = None
        if found:
            trend_map[key] = found
    return trend_map


def _load_project(scope: Scope, conn: sqlite3.Connection, project_id: str):
    """按 slug 找项目；找不到由调用方渲染 404 页（与慢 SQL 监控同一处理）。"""
    projects = projects_dao.list_visible(scope, conn=conn)
    return next((p for p in projects if p.slug == project_id), None)


def _range_dates(range_value: str) -> tuple[str | None, str | None]:
    """时间范围闭集合 → (start_date, end_date)。

    ``all`` 不限（None）；其余按天取整——告警按天浏览，小时级边界没有意义。
    """
    days = _RANGES.get(range_value)
    if days is None:
        return None, None
    start = (datetime.now() - timedelta(days=days)).date().isoformat()
    end = (datetime.now() + timedelta(days=1)).date().isoformat()
    return start, end


@router.get("/projects/{project_id}/alerts", dependencies=_REQUIRE_VIEW)
def alerts_page(
    request: Request,
    project_id: str,
    level: str = Query("all"),
    status: str = Query("all"),
    range_: str = Query("7d", alias="range"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    flash: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
    capabilities: frozenset = Depends(deps.get_capabilities),
) -> Any:
    """告警列表页：级别 / 状态 / 时间范围三组筛选 + 分页 + 批量操作。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        # 与 app._permission_error 同款：显式设状态码（render 的 **context
        # 不会传给 TemplateResponse 的 status_code，只能这样）
        response = render(request, "404.html")
        response.status_code = 404
        return response

    # 闭集合校验：未知筛选值静默回默认（与慢 SQL 页的 range 处理一致——
    # 手工改 URL 乱填不该 500）
    level_value = level if level in ("warning", "critical") else ""
    status_value = status if status in ALERT_STATUSES else ""
    range_value = range_ if range_ in _RANGES or range_ == "all" else "7d"
    start_date, end_date = _range_dates(range_value)

    total = count_by_filter(
        scope,
        conn,
        project_id,
        level=level_value or None,
        status=status_value or None,
        start_date=start_date,
        end_date=end_date,
    )
    offset = (page - 1) * page_size
    rows = list_by_filter(
        scope,
        conn,
        project_id,
        level=level_value or None,
        status=status_value or None,
        start_date=start_date,
        end_date=end_date,
        limit=page_size,
        offset=offset,
    )

    # 汇总卡：三种状态的全量计数（不带当前筛选——用户需要知道"还有多少没处理"，
    # 与列表筛选条件无关，这是告警台的固定三格）
    status_counts = {
        s: count_by_filter(scope, conn, project_id, status=s)
        for s in ALERT_STATUSES
    }

    return render(
        request,
        "alerts.html",
        project=project,
        rows=rows,
        total=total,
        page=page,
        page_size=page_size,
        has_next=offset + len(rows) < total,
        level_value=level_value or "all",
        status_value=status_value or "all",
        range_value=range_value,
        status_counts=status_counts,
        status_labels=_STATUS_LABELS,
        metric_labels=alert_rules.METRIC_LABELS,
        can_manage=rbac.Capability.RUN_INSPECTION in capabilities,
        flash=flash,
    )


# ---------------------------------------------------------------------------
# 告警规则设置页（v1.1.2）
# ---------------------------------------------------------------------------

#: 规则页展示的指标闭集合（= 引擎实际检测的指标；db_connections 引擎未接入，规格 §3 明确不展示。
#: db_replication_lag 是 8.4 适配设计 §5 新接入的 DB 档位，单位是秒；
#: slow_sql_count 是 2026-11-10 接入的慢 SQL 条数档位，单位「条」；
#: slow_sql_max_ms / slow_sql_spike_digests 是 2026-12-08 三维告警新增的严重度 / 趋势档位）
_RULE_METRICS = (
    "disk_usage", "memory_usage", "cpu_usage",
    "db_replication_lag", "slow_sql_count",
    "slow_sql_max_ms", "slow_sql_spike_digests", "slow_sql_exec_per_hour",
)

#: 新增三档对旧表单是可选的：缺字段时保留默认阈值、不写规则行、不报错（设计 §5.1）
_OPTIONAL_RULE_METRICS = frozenset({
    "slow_sql_max_ms", "slow_sql_spike_digests", "slow_sql_exec_per_hour",
})

#: 数值格式：允许 1 位小数（如 80、80.5、300.0）；范围按指标上限（alert_rules.max_threshold）
_THRESHOLD_RE = re.compile(r"^\d+(\.\d)?$")

#: 恢复默认的 metric 闭集合
_RESETTABLE_METRICS = frozenset(_RULE_METRICS)


def _parse_threshold(raw: str, maximum: float = 100.0) -> float | None:
    """解析表单里的阈值字段；非法返回 None（不在这里报错，由调用方统一渲染错误）。"""
    text = (raw or "").strip()
    if not text:
        return None
    if not _THRESHOLD_RE.match(text):
        return None
    value = float(text)
    if not 0 <= value <= maximum:
        return None
    return value


def _build_rules_view(
    conn: sqlite3.Connection, scope: Scope, project_id: str
) -> list[dict]:
    """构造规则页的展示数据：每指标一行，含 warning/critical 生效值与来源标记。

    生效值 = 自定义优先，否则默认（规格 §7.1）。来源标记 = "自定义" / "默认"。
    """
    custom_rules = alert_rules.list_rules(scope, conn, project_id)
    # 按 (metric, level) 建索引，便于查找
    custom_lookup: dict[tuple[str, str], float] = {}
    for rule in custom_rules:
        if rule.enabled:
            custom_lookup[(rule.metric, rule.level)] = rule.threshold

    rows = []
    for metric in _RULE_METRICS:
        defaults = alert_rules.DEFAULT_THRESHOLDS.get(metric, {})
        warn_custom = (metric, "warning") in custom_lookup
        crit_custom = (metric, "critical") in custom_lookup
        upper = alert_rules.max_threshold(metric)
        rows.append(
            {
                "metric": metric,
                "label": alert_rules.METRIC_LABELS.get(metric, metric),
                "warn_value": custom_lookup.get(
                    (metric, "warning"), defaults.get("warning", 0.0)
                ),
                "crit_value": custom_lookup.get(
                    (metric, "critical"), defaults.get("critical", 0.0)
                ),
                "warn_source": "自定义" if warn_custom else "默认",
                "crit_source": "自定义" if crit_custom else "默认",
                "has_custom": warn_custom or crit_custom,
                # 输入框 title / 校验文案共用：百分比指标 0–100，秒数指标到一天
                "range_hint": f"0–{upper:g}" if upper != 100.0 else "0–100",
            }
        )
    return rows


@router.get("/projects/{project_id}/alerts/rules", dependencies=_REQUIRE_VIEW)
def alert_rules_page(
    request: Request,
    project_id: str,
    saved: str = Query(""),
    reset: str = Query(""),
    error: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
    capabilities: frozenset = Depends(deps.get_capabilities),
) -> Any:
    """告警规则设置页：展示三指标两档的生效值，EDIT_PROJECT 可编辑。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        response = render(request, "404.html")
        response.status_code = 404
        return response

    rules_rows = _build_rules_view(conn, scope, project_id)

    # 查询串标记 → 中文提示（POST-redirect-GET 模式，与 schedule 保存一致）
    message = ""
    if saved == "ok":
        message = "告警阈值已保存，下一轮巡检生效"
    elif reset == "ok":
        message = "已恢复默认阈值"

    return render(
        request,
        "alert_rules.html",
        project=project,
        rules_rows=rules_rows,
        can_edit=rbac.Capability.EDIT_PROJECT in capabilities,
        message=message,
        error=error,
        default_thresholds=alert_rules.DEFAULT_THRESHOLDS,
        metric_labels=alert_rules.METRIC_LABELS,
    )


@router.post("/projects/{project_id}/alerts/rules", dependencies=_REQUIRE_EDIT)
def save_alert_rules(
    request: Request,
    project_id: str,
    csrf_token: str = Form(""),
    warn_disk_usage: str = Form(""),
    crit_disk_usage: str = Form(""),
    warn_memory_usage: str = Form(""),
    crit_memory_usage: str = Form(""),
    warn_cpu_usage: str = Form(""),
    crit_cpu_usage: str = Form(""),
    warn_db_replication_lag: str = Form(""),
    crit_db_replication_lag: str = Form(""),
    warn_slow_sql_count: str = Form(""),
    crit_slow_sql_count: str = Form(""),
    warn_slow_sql_max_ms: str = Form(""),
    crit_slow_sql_max_ms: str = Form(""),
    warn_slow_sql_spike_digests: str = Form(""),
    crit_slow_sql_spike_digests: str = Form(""),
    warn_slow_sql_exec_per_hour: str = Form(""),
    crit_slow_sql_exec_per_hour: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """保存告警规则：十四个字段（七指标 × 两档，与 ``_RULE_METRICS`` 逐项对应）。

    前五个指标是旧表单的必填项；后两个（慢 SQL 严重度 / 趋势）缺省时跳过，
    兼容尚未更新的客户端，保留默认阈值。
    """
    project = _load_project(scope, conn, project_id)
    if not project:
        response = render(request, "404.html")
        response.status_code = 404
        return response

    deps.check_csrf(request, csrf_token)

    # 按指标分组校验（字段集必须与 _RULE_METRICS 同步——漏一项就是"页面可编辑但保存被静默丢弃"）
    form_values = {
        "disk_usage": (warn_disk_usage, crit_disk_usage),
        "memory_usage": (warn_memory_usage, crit_memory_usage),
        "cpu_usage": (warn_cpu_usage, crit_cpu_usage),
        "db_replication_lag": (warn_db_replication_lag, crit_db_replication_lag),
        "slow_sql_count": (warn_slow_sql_count, crit_slow_sql_count),
        "slow_sql_max_ms": (warn_slow_sql_max_ms, crit_slow_sql_max_ms),
        "slow_sql_spike_digests": (
            warn_slow_sql_spike_digests, crit_slow_sql_spike_digests
        ),
        "slow_sql_exec_per_hour": (
            warn_slow_sql_exec_per_hour, crit_slow_sql_exec_per_hour
        ),
    }

    parsed: dict[str, dict[str, float]] = {}
    error_msg = ""
    for metric, (warn_raw, crit_raw) in form_values.items():
        if (
            metric in _OPTIONAL_RULE_METRICS
            and not (warn_raw or "").strip()
            and not (crit_raw or "").strip()
        ):
            # 旧表单没提交这两个新字段：不动它们的规则行，回落默认阈值
            continue
        upper = alert_rules.max_threshold(metric)
        warn_val = _parse_threshold(warn_raw, upper)
        crit_val = _parse_threshold(crit_raw, upper)
        if warn_val is None or crit_val is None:
            # 回显错误：数值范围按指标上限（秒数指标到一天），允许 1 位小数
            error_msg = (
                f"{alert_rules.METRIC_LABELS.get(metric, metric)}："
                f"阈值必须是 0–{upper:g} 的数字，最多 1 位小数"
            )
            break
        if warn_val >= crit_val:
            # warning 必须严格小于 critical
            error_msg = (
                f"{alert_rules.METRIC_LABELS.get(metric, metric)}："
                f"警戒阈值必须小于严重阈值（{warn_val} ≥ {crit_val}）"
            )
            break
        parsed[metric] = {"warning": warn_val, "critical": crit_val}

    # 校验失败：返回 200 原地重渲染，回显用户输入
    if error_msg:
        rules_rows = _build_rules_view(conn, scope, project_id)
        capabilities = deps.get_capabilities(request, user, deps.get_roles(request, user))
        return render(
            request,
            "alert_rules.html",
            project=project,
            rules_rows=rules_rows,
            can_edit=rbac.Capability.EDIT_PROJECT in capabilities,
            error=error_msg,
            form_values=form_values,
            message="",
        )

    # 全部校验通过，写库（单事务，按实际解析的行数一起写）
    alert_rules.set_rules(scope, conn, project_id, parsed, enabled=True)

    # 写审计
    audit_dao.record(
        conn,
        action="set_alert_rules",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail=parsed,
        ip=deps.client_ip(request),
    )

    return RedirectResponse(
        deps.context_url(request, f"/projects/{quote(project_id)}/alerts/rules?saved=ok"),
        status_code=303,
    )


@router.post("/projects/{project_id}/alerts/rules/reset", dependencies=_REQUIRE_EDIT)
def reset_alert_rule(
    request: Request,
    project_id: str,
    metric: str = Form(""),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """恢复单个指标的默认阈值：删除该指标的两行自定义规则。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        response = render(request, "404.html")
        response.status_code = 404
        return response

    deps.check_csrf(request, csrf_token)

    # metric 闭集合校验
    if metric not in _RESETTABLE_METRICS:
        error_msg = quote(f"不支持的指标：{metric}")
        return RedirectResponse(
            deps.context_url(
                request,
                f"/projects/{quote(project_id)}/alerts/rules?error={error_msg}",
            ),
            status_code=303,
        )

    # 删除该指标的全部自定义行（两档一起）
    alert_rules.delete_metric_rules(scope, conn, project_id, metric)

    # 写审计
    audit_dao.record(
        conn,
        action="reset_alert_rules",
        user_id=user.id,
        object_type="project",
        object_id=project_id,
        project_id=project_id,
        detail={"metric": metric},
        ip=deps.client_ip(request),
    )

    return RedirectResponse(
        deps.context_url(request, f"/projects/{quote(project_id)}/alerts/rules?reset=ok"),
        status_code=303,
    )


@router.get("/projects/{project_id}/alerts/{alert_id}", dependencies=_REQUIRE_VIEW)
def alert_detail(
    request: Request,
    project_id: str,
    alert_id: int,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
    capabilities: frozenset = Depends(deps.get_capabilities),
) -> Any:
    """告警详情页：展示单条告警的完整信息与状态流转操作。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        response = render(request, "404.html")
        response.status_code = 404
        return response

    record = get_by_id(scope, conn, project_id, alert_id)
    if record is None:
        response = render(request, "404.html")
        response.status_code = 404
        return response

    # 慢 SQL 告警的触发轮次明细快照（迁移 0037）：``None`` = 无快照行（早于该功能
    # 上线的历史告警），页面转「不可得」文案；有快照行时逐条补归因标签（规则化
    # 纯函数现算，信号不可得时不输出对应标签）与展示分档（唯一来源
    # slow_sql_thresholds，页面不自写阈值）。
    #
    # 四个慢 SQL 指标都读快照，但语义不同（2026-12-09 修正：此前只认 ``slow_sql_count``，
    # 「最慢耗时 / 突增 / 速率」三条告警的详情页拿不到任何语句，处理人无从下手）：
    # - 快照行**只在条数触发时写入**（引擎 §3.4 去重），所以另外三条指标常常没有快照，
    #   页面会转「去慢 SQL 监控页看当前 TopN」的引导文案，而不是空着；
    # - 有快照时：``slow_sql_max_ms`` 只保留**达到告警值**的语句（该指标的峰值就来自
    #   这些语句，Doris 窗口峰值 / MySQL 本轮新增峰值口径相同，比较都是 max_ms）；
    #   ``slow_sql_spike_digests`` 保留命中跨轮突增的 digest（需上一轮基线）。
    snapshot = None
    snapshot_note = ""
    if record.metric in _SLOW_SQL_ALERT_METRICS:
        entries = snapshots_dao.get_snapshot(scope, conn, project_id, alert_id)
        if entries is not None:
            entries, snapshot_note = _focus_snapshot(
                project_id, entries, record, scope, conn
            )
            snapshot = []
            for entry in entries:
                item = dict(entry)
                item["attributions"] = attribute_entry(item)
                item["tier"] = slow_query_tier(item.get("max_ms"))
                # SQL 全文 / 摘要 / 来源：快照里的 ``sql_template`` 是**采集侧保留的
                # 模板**（MySQL 为 digest 归一键，采集侧 `_shorten(..., 200)`；Doris
                # digest 缺失时兜底为审计日志里的 SQL 原文）。所以「完整 SQL」只能给到
                # 采集侧保留的长度——页面对此如实标注，复制按钮给的就是这份全文。
                item.update(_snapshot_sql_fields(item))
                snapshot.append(item)

    return render(
        request,
        "alert_detail.html",
        project=project,
        alert=record,
        snapshot=snapshot,
        snapshot_note=snapshot_note,
        slow_sql_metrics=_SLOW_SQL_ALERT_METRICS,
        metric_labels=alert_rules.METRIC_LABELS,
        can_manage=rbac.Capability.RUN_INSPECTION in capabilities,
    )


@router.post(
    "/projects/{project_id}/alerts/batch-status", dependencies=_REQUIRE_RUN
)
def alerts_batch_status(
    request: Request,
    project_id: str,
    alert_ids: list[int] = Form([]),
    target_status: str = Form(""),
    level: str = Query("all"),
    status: str = Query("all"),
    range_: str = Query("7d", alias="range"),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """批量更新告警状态（批量确认 / 批量已处理）。

    目标状态是**闭集合**（只允许向前流转）；空选择或未知目标都回中文提示，
    不猜默认值。成功后 303 回列表页并保留筛选参数。
    """
    project = _load_project(scope, conn, project_id)
    if not project:
        # 与 app._permission_error 同款：显式设状态码（render 的 **context
        # 不会传给 TemplateResponse 的 status_code，只能这样）
        response = render(request, "404.html")
        response.status_code = 404
        return response

    if target_status not in _BATCH_TARGETS or not alert_ids:
        flash = quote("请先勾选告警并选择目标状态")
        return RedirectResponse(
            deps.context_url(
                request,
                f"/projects/{quote(project_id)}/alerts"
                f"?flash={flash}&level={quote(level)}&status={quote(status)}&range={quote(range_)}",
            ),
            status_code=303,
        )

    deps.check_csrf(request, csrf_token)
    updated = batch_update_status(
        scope, conn, project_id, alert_ids, target_status
    )
    audit_dao.record(
        conn,
        action="alerts_batch_status",
        user_id=user.id,
        object_type="alert",
        object_id="",
        project_id=project_id,
        detail={
            "target_status": target_status,
            "updated": updated,
            "ids": alert_ids[:50],
        },
        ip=deps.client_ip(request),
    )

    label = _STATUS_LABELS[target_status]
    flash = quote(f"已把 {updated} 条告警标记为「{label}」")
    return RedirectResponse(
        deps.context_url(
            request,
            f"/projects/{quote(project_id)}/alerts"
            f"?flash={flash}&level={quote(level)}&status={quote(status)}&range={quote(range_)}",
        ),
        status_code=303,
    )


@router.get("/projects/{project_id}/trend", dependencies=_REQUIRE_VIEW)
def trend_page(
    request: Request,
    project_id: str,
    # B9 spec 的参数名是 `scope`；函数内叫 scope_type，避免与行级 Scope 依赖同名
    scope_type: str = Query("host", alias="scope"),
    scope_id: str = Query(""),
    metrics: str = Query(""),
    range_: str = Query("7d", alias="range"),
    granularity: str = Query("daily"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """指标趋势页：选对象 + 多指标 + 时间窗口 + 粒度，逐指标渲染折线图。"""
    project = _load_project(scope, conn, project_id)
    if not project:
        # 与 app._permission_error 同款：显式设状态码（render 的 **context
        # 不会传给 TemplateResponse 的 status_code，只能这样）
        response = render(request, "404.html")
        response.status_code = 404
        return response

    scope_type_value = scope_type if scope_type in _SCOPE_METRICS else "host"
    allowed_metrics = list(_SCOPE_METRICS[scope_type_value])

    # 对象清单：主机 / Flink / RocketMQ / K8s 含停用（历史趋势仍可看）；DB 实例按现有 DAO 口径
    if scope_type_value == "host":
        objects = [
            {"id": a.ip, "label": a.ip} for a in host_dao.list_assets(scope, conn, project_id)
        ]
    elif scope_type_value == "db_instance":
        objects = [
            {"id": i.id, "label": i.name or i.id} for i in instances_dao.list_for_project(scope, conn, project_id)
        ]
    elif scope_type_value == "rocketmq_cluster":
        objects = [
            {"id": c.id, "label": c.name or c.id}
            for c in rocketmq_dao.list_clusters(scope, conn, project_id)
        ]
    elif scope_type_value == "k8s_cluster":
        objects = [
            {"id": c.id, "label": c.name or c.id}
            for c in k8s_dao.list_clusters(scope, conn, project_id)
        ]
    else:
        objects = [
            {"id": link.id, "label": link.name or link.id}
            for link in flink_dao.list_links(scope, conn, project_id)
        ]

    scope_id_value = next(
        (o["id"] for o in objects if o["id"] == scope_id),
        objects[0]["id"] if objects else "",
    )

    # 指标闭集合：只认 spec 清单里的名字，逗号分隔多选；未选/乱填时回默认集
    # （主机 = 负载三键 + 内存/磁盘 共五项；DB = 前三个核心指标；Flink/RocketMQ/K8s 各三项）
    requested = [m.strip() for m in metrics.split(",") if m.strip()]
    selected_metrics = [m for m in requested if m in allowed_metrics]
    if not selected_metrics:
        selected_metrics = [
            m for m in _DEFAULT_METRICS[scope_type_value] if m in allowed_metrics
        ]

    granularity_value = granularity if granularity in ("raw", "daily", "weekly") else "daily"
    range_value = range_ if range_ in _RANGES else "7d"
    days = _RANGES[range_value]
    start_date = (datetime.now() - timedelta(days=days)).date().isoformat()
    end_date = (datetime.now() + timedelta(days=1)).date().isoformat()

    series: dict[str, list[dict]] = {}
    aggregations: dict[str, dict] = {}
    charts: list[dict] = []
    if scope_id_value and selected_metrics:
        raw_series = ts_dao.query_trend(
            scope,
            conn,
            project_id,
            scope_type=scope_type_value,
            scope_id=scope_id_value,
            metric_names=selected_metrics,
            start_date=start_date,
            end_date=end_date,
            granularity=granularity_value,
        )
        raw_agg = ts_dao.query_trend_aggregation(
            scope,
            conn,
            project_id,
            scope_type=scope_type_value,
            scope_id=scope_id_value,
            metric_names=selected_metrics,
            start_date=start_date,
            end_date=end_date,
        )
        # 主机百分比指标（内存/磁盘/inode）带 %；负载三键是无量纲负载值；
        # DB 指标是计数（无单位，坐标轴按数值范围自适应）
        _HOST_PERCENT_METRICS = ("memory_usage", "disk_usage", "inode_usage")
        for name in selected_metrics:
            points = raw_series.get(name) or []
            agg = raw_agg.get(name)
            # 窗口内完全无数据的指标不出图——给"空图"不如让空态文案引导用户
            # 去跑一轮巡检（模板按 charts 为空走提示分支）
            if not points:
                continue
            series[name] = [
                {"date": p.timestamp, "value": round(p.value, 2)} for p in points
            ]
            aggregations[name] = (
                {
                    "avg": round(agg.avg, 2),
                    "max": round(agg.max, 2),
                    "min": round(agg.min, 2),
                }
                if agg
                else None
            )
            # 阈值带只画主机资源指标；DB / Flink 指标没有页面级阈值定义
            # （即便将来指标名撞车，也不该把主机百分比阈值套到链路指标上）。
            warn, fail = (
                _HOST_THRESHOLDS.get(name, (None, None))
                if scope_type_value == "host" else (None, None)
            )
            data = [
                {"date": p.timestamp, "value": p.value} for p in points
            ]
            geo = trend_chart.trend_line_geometry(
                data,
                avg_value=agg.avg if agg else None,
                unit="%" if name in _HOST_PERCENT_METRICS else "",
                threshold_warn=warn,
                threshold_fail=fail,
            )
            charts.append(
                {
                    "metric": name,
                    "label": _TREND_METRIC_LABELS.get(name, name),
                    # 深色调板（色值为 CSS 变量引用串）：SVG 随主题切换变色；
                    # 日报走默认浅色调板，不受影响。
                    "svg": trend_chart.render_trend_svg(geo, palette=trend_chart.PALETTE_DARK),
                    "agg": aggregations[name],
                    "count": len(points),
                    "has_threshold_bands": warn is not None or fail is not None,
                }
            )

    return render(
        request,
        "trend.html",
        project=project,
        objects=objects,
        scope_type_value=scope_type_value,
        scope_id_value=scope_id_value,
        allowed_metrics=allowed_metrics,
        metric_labels=_TREND_METRIC_LABELS,
        selected_metrics=selected_metrics,
        object_label=_SCOPE_LABELS[scope_type_value],
        granularity_value=granularity_value,
        range_value=range_value,
        charts=charts,
    )


