# iims_server/web/routes_alerts.py
"""告警状态管理（B8）与趋势数据（B9）的 JSON API。

RBAC：
- 读（列表/详情/趋势）走 ``VIEW_REPORTS``——告警与趋势都是巡检结果的衍生视图；
- 写（状态更新/批量更新）走 ``RUN_INSPECTION``——确认/处理告警是运维日常动作，
  与"触发巡检"同级别；viewer 只读。

CSRF：**所有写路由都调 ``check_csrf``**（AGENTS.md §3：``/api/agent/*`` 是全仓唯一
不调它的写路由）。令牌从 ``X-CSRF-Token`` 头或 JSON body 的 ``csrf_token`` 字段取，
**头优先**——同一会话 cookie 旁边带上会话的 CSRF 令牌，与表单隐藏域同一口径。

错误格式（已锁定契约 ``docs/designs/v1.1-api-spec.md``）：
``{"error": {"code": ..., "message": ...}}``；越权仍走全局 PermissionError → 404 HTML
（不泄露存在性）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import rbac
from ..dao import alert_records as records_dao
from ..dao import audit as audit_dao
from ..dao import metric_timeseries as ts_dao
from ..dao.scope import Scope
from ..models import User, parse_text
from . import deps

__all__ = ["router"]

router = APIRouter()

_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
_REQUIRE_OPERATE = [Depends(deps.require_project(rbac.Capability.RUN_INSPECTION))]
# OpenAPI Token（2026-11-14 设计 §5）：**GET 读路由**接 principal 双认证（Bearer 或 cookie）；
# 下面的 PATCH / POST **写路由保持 cookie + CSRF 一字不动**——令牌是只读凭据。
_REQUIRE_PRINCIPAL_VIEW = [
    Depends(deps.require_principal_project(rbac.Capability.VIEW_REPORTS))
]

#: 合法查询参数集合（超出即 400，不是静默忽略——拼错参数名不该被当成"没筛选"）
_LEVELS = ("warning", "critical")
_STATUSES = records_dao.ALERT_STATUSES
_GRANULARITIES = ("raw", "daily", "weekly")

#: 趋势查询窗口上限（天）：防止一次全表扫描式查询把 90 天全量拉爆
_MAX_RANGE_DAYS = 366


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    """按已锁定契约的错误信封返回 JSON（调用方直接 ``return`` 它）。"""
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
    )


def _parse_api_datetime(value: str) -> datetime:
    """解析 API 日期并把 naive 时间归一为本地时区 aware 时间。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    parsed = parse_text(value.strip())
    if parsed is None:
        raise ValueError
    return parsed


def _record_json(record: records_dao.AlertRecord) -> dict[str, Any]:
    """AlertRecord → 契约字段（含 v18 新增的 status）。"""
    return {
        "id": record.id,
        "scope": record.scope,
        "ip": record.ip,
        "metric": record.metric,
        "value": record.value,
        "threshold": record.threshold,
        "level": record.level,
        "triggered_at": record.triggered_at,
        "status": record.status,
        "notified": record.notified,
        "notified_at": record.notified_at,
        "notify_channel": record.notify_channel,
        "suppressed": record.suppressed,
        "suppress_reason": record.suppress_reason,
    }


def _csrf_from(request: Request, body: "StatusBody | BatchBody") -> str:
    """写路由的 CSRF 令牌：``X-CSRF-Token`` 头优先，body 字段兜底；两者都缺 → 400。"""
    header_token = request.headers.get("X-CSRF-Token") or ""
    if header_token:
        return header_token
    body_token = getattr(body, "csrf_token", "") or ""
    if not body_token:
        raise HTTPException(
            status_code=400,
            detail="缺少 CSRF 令牌（X-CSRF-Token 头或 body.csrf_token）",
        )
    return body_token


class StatusBody(BaseModel):
    """PATCH 状态更新的请求体。"""

    status: str
    csrf_token: str = ""


class BatchBody(BaseModel):
    """批量更新请求体。"""

    alert_ids: list[int]
    status: str
    csrf_token: str = ""


# ---------- B8：告警列表 / 详情 / 状态管理 ----------


@router.get("/api/projects/{project_id}/alerts", dependencies=_REQUIRE_PRINCIPAL_VIEW)
def list_alerts(
    project_id: str,
    level: str | None = Query(None),
    status: str | None = Query(None),
    start_date: str | None = Query(None, description="ISO8601，闭区间下界"),
    end_date: str | None = Query(None, description="ISO8601，开区间上界"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_principal_scope),
) -> Any:
    """告警列表（筛选：level / status / 时间范围；分页）。

    认证：cookie 会话（浏览器）或 ``Authorization: Bearer``（机器凭据，2026-11-14
    OpenAPI Token 设计 §5）——两条 principal 路径派生的 scope 同源。"""
    if level is not None and level not in _LEVELS:
        return _error(400, "INVALID_PARAMETER", f"level 必须是 {'/'.join(_LEVELS)} 之一")
    if status is not None and status not in _STATUSES:
        return _error(400, "INVALID_PARAMETER", f"status 必须是 {'/'.join(_STATUSES)} 之一")

    try:
        start = _parse_api_datetime(start_date) if start_date is not None else None
        end = _parse_api_datetime(end_date) if end_date is not None else None
    except ValueError:
        return _error(400, "INVALID_PARAMETER", "start_date/end_date 必须是 ISO8601 格式")
    if start is not None and end is not None and end <= start:
        return _error(400, "INVALID_PARAMETER", "end_date 必须晚于 start_date")

    start_text = start.isoformat(timespec="seconds") if start is not None else None
    end_text = end.isoformat(timespec="seconds") if end is not None else None

    records = records_dao.list_by_filter(
        scope, conn, project_id,
        level=level, status=status, start_date=start_text, end_date=end_text,
        limit=limit, offset=offset,
    )
    total = records_dao.count_by_filter(
        scope, conn, project_id,
        level=level, status=status, start_date=start_text, end_date=end_text,
    )
    return {"data": [_record_json(r) for r in records], "total": total, "limit": limit, "offset": offset}


@router.get("/api/projects/{project_id}/alerts/{alert_id}", dependencies=_REQUIRE_PRINCIPAL_VIEW)
def get_alert(
    project_id: str,
    alert_id: int,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_principal_scope),
) -> Any:
    """告警详情。"""
    record = records_dao.get_by_id(scope, conn, project_id, alert_id)
    if record is None:
        return _error(404, "NOT_FOUND", f"告警不存在：{alert_id}")
    return _record_json(record)


@router.patch(
    "/api/projects/{project_id}/alerts/{alert_id}/status", dependencies=_REQUIRE_OPERATE
)
def update_alert_status(
    request: Request,
    project_id: str,
    alert_id: int,
    body: StatusBody,
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """更新单条告警状态（pending → acknowledged → resolved）。"""
    if body.status not in _STATUSES:
        return _error(400, "INVALID_PARAMETER", f"status 必须是 {'/'.join(_STATUSES)} 之一")
    deps.check_csrf(request, _csrf_from(request, body))

    # 先确认存在性：不存在 404（而不是把"更新 0 行"伪装成成功）
    existing = records_dao.get_by_id(scope, conn, project_id, alert_id)
    if existing is None:
        return _error(404, "NOT_FOUND", f"告警不存在：{alert_id}")
    old_status = existing.status
    records_dao.update_status(scope, conn, project_id, alert_id, body.status)
    # G2 审计补漏：单条状态更新必须写审计（action='alert_status'，detail 记 from/to）
    audit_dao.record(
        conn,
        action="alert_status",
        user_id=user.id,
        object_type="alert",
        object_id=str(alert_id),
        project_id=project_id,
        detail={"from": old_status, "to": body.status},
        ip=deps.client_ip(request),
    )
    return {"success": True, "alert_id": alert_id, "status": body.status}


@router.post("/api/projects/{project_id}/alerts/batch-update", dependencies=_REQUIRE_OPERATE)
def batch_update_alerts(
    request: Request,
    project_id: str,
    body: BatchBody,
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """批量更新告警状态。空 id 列表按契约返回 updated_count=0（不算错误）。"""
    if body.status not in _STATUSES:
        return _error(400, "INVALID_PARAMETER", f"status 必须是 {'/'.join(_STATUSES)} 之一")
    if len(set(body.alert_ids)) != len(body.alert_ids):
        return _error(400, "INVALID_PARAMETER", "alert_ids 含重复项")
    deps.check_csrf(request, _csrf_from(request, body))

    updated = records_dao.batch_update_status(
        scope, conn, project_id, body.alert_ids, body.status
    )
    # G2 审计补漏：批量更新复用现有 'alerts_batch_status' action，detail 与表单端点同形
    audit_dao.record(
        conn,
        action="alerts_batch_status",
        user_id=user.id,
        object_type="alert",
        object_id="",
        project_id=project_id,
        detail={
            "target_status": body.status,
            "updated": updated,
            "ids": body.alert_ids[:50],
        },
        ip=deps.client_ip(request),
    )
    return {"success": True, "updated_count": updated}


# ---------- B9：趋势数据（多指标 + 粒度） ----------


@router.get("/api/projects/{project_id}/metrics/trend", dependencies=_REQUIRE_PRINCIPAL_VIEW)
def metrics_trend(
    project_id: str,
    scope_type: str = Query(..., alias="scope", description="host | db_instance"),
    scope_id: str = Query(..., description="主机 IP 或数据库实例名"),
    metric_name: str = Query(..., description="指标名，逗号分隔多值"),
    start_date: str = Query(..., description="ISO8601 下界（含）"),
    end_date: str = Query(..., description="ISO8601 上界（不含）"),
    granularity: str = Query("raw"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_principal_scope),
) -> Any:
    """按时间窗口查询时序数据（支持一次拉多指标，前端叠加渲染）。

    ``granularity=raw`` 返回采集原值；``daily`` / ``weekly`` 按期间求平均。
    聚合统计（avg/max/min）窗口与数据点相同。
    """
    if scope_type not in ("host", "db_instance"):
        return _error(400, "INVALID_PARAMETER", "scope 必须是 host 或 db_instance")
    if granularity not in _GRANULARITIES:
        return _error(400, "INVALID_PARAMETER", f"granularity 必须是 {'/'.join(_GRANULARITIES)} 之一")

    metric_names = [m.strip() for m in metric_name.split(",") if m.strip()]
    if not metric_names or len(metric_names) > 20:
        return _error(400, "INVALID_PARAMETER", "metric_name 需要至少 1 个、至多 20 个指标")
    if len(set(metric_names)) != len(metric_names):
        return _error(400, "INVALID_PARAMETER", "metric_name 含重复项")

    try:
        start = _parse_api_datetime(start_date)
        end = _parse_api_datetime(end_date)
    except ValueError:
        return _error(400, "INVALID_PARAMETER", "start_date/end_date 必须是 ISO8601 格式")
    if end <= start:
        return _error(400, "INVALID_PARAMETER", "end_date 必须晚于 start_date")
    if end - start > timedelta(days=_MAX_RANGE_DAYS):
        return _error(400, "INVALID_PARAMETER", f"时间窗口不能超过 {_MAX_RANGE_DAYS} 天")

    start_text = start.isoformat(timespec="seconds")
    end_text = end.isoformat(timespec="seconds")

    series = ts_dao.query_trend(
        scope, conn, project_id,
        scope_type=scope_type, scope_id=scope_id, metric_names=metric_names,
        start_date=start_text, end_date=end_text, granularity=granularity,
    )
    aggregations = ts_dao.query_trend_aggregation(
        scope, conn, project_id,
        scope_type=scope_type, scope_id=scope_id, metric_names=metric_names,
        start_date=start_text, end_date=end_text,
    )
    return {
        "series": {
            name: [{"timestamp": p.timestamp, "value": p.value} for p in points]
            for name, points in series.items()
        },
        "aggregation": {
            name: {"avg": agg.avg, "max": agg.max, "min": agg.min}
            for name, agg in aggregations.items()
        },
    }
