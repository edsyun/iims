"""iims_server/web/routes_monitoring.py — 页面处理（监控列表页、对比页、新建主机页、创建主机）。

这些路由负责**渲染页面**（GET 表单 + POST 重定向），写操作由 ``routes_monitoring_forms``
负责，报告/API 由 ``routes_monitoring_reports`` 负责。
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request

from iims_server.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WATCH_PERCENT,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
)

from .. import rbac
from ..collector.ssh_collector import COLLECTION_COMMANDS
from ..dao import audit as audit_dao
from ..dao import host_monitor as host_dao
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render
from .routes_monitoring_views import (
    _agent_view,
    _can_edit,
    _credential_view,
    _display_value,
    _host_status,
    _list_page,
    _monitoring_of,
    _not_found,
    _redirect,
    _relative_time,
    schedule_view,
)
from .routes_monitoring_views import _BATCH_ACTIONS, COLLECTION_METHODS, _COMPARE_METRICS, _COMPARE_LABELS, _DEFAULT_COMPARE_SORT
from .routes_monitoring_views import (
    HOST_ENVIRONMENTS,
    HOST_TYPES,
)

#: 模块日志器
_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()

@router.get("/projects/{project_id}/monitoring", dependencies=_REQUIRE_VIEW)
def monitoring_page(
    request: Request,
    project_id: str,
    batch: str = "",
    hits: str = "",
    imported: str = "",
    added: str = "",
    updated: str = "",
    schedule: str = "",
    weekly: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """主机资产列表 + 健康概览 + SSH 凭据配置（``VIEW_REPORTS``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    message = ""
    if batch and batch in _BATCH_ACTIONS:
        message = f"{_BATCH_ACTIONS[batch]} {hits or '0'} 台主机"
    elif imported == "ok":
        message = f"导入完成：新增 {added or '0'} 台，更新 {updated or '0'} 台"
    elif schedule == "ok":
        message = "定时采集配置已保存"
    elif weekly == "ok":
        message = "周报邮件计划已保存（到点自动发送，失败原因见下方卡片）"

    return _list_page(request, conn, scope, project, message=message)


# ---------- 多主机对比 ----------


def _compare_sort(raw: str) -> str:
    """把 ``?sort=`` 收口到闭集合：未知值回落到默认列，**且不反射回页面**。

    与 :func:`_parse_int` 是同一条原则（收口而不是 422）：这是给浏览器看的页面，
    手改 ``?sort=...`` 应当照常渲染，而不是拿到框架的 422 JSON；未知值也不许被抄回页面
    （那是一个反射面）。
    """
    return raw if raw in _COMPARE_METRICS else _DEFAULT_COMPARE_SORT


def _compare_cell_kind(
    metric: str, value: Any, row_summary: Mapping[str, Any] | None = None
) -> str:
    """对比表单元格的红/黄牌，判据来自 ``host_thresholds``（**全站唯一来源**）。

    - ``disk_usage``：按**该机容量分档**的告警线（>1T→85，其余 80），到线红牌；
    - ``memory_usage``：80 到线红牌（本次新增）；
    - ``inode_usage``：固定 80 黄牌（inode 与容量不是一回事）——inode 只覆盖根分区；
    - ``disk_usage`` / ``memory_usage`` 落在 ``[70, 告警线)`` 之间 → 黄牌（警戒档）；
      ``inode_usage`` **没有警戒档**，与 ``host_verdict``（inode 只有 ≥80 这一条线）保持同口径。
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""

    line = DISK_WARN_PERCENT
    if metric == "disk_usage":
        line = disk_warn_percent((row_summary or {}).get("disk_capacity_tb"))
    elif metric == "memory_usage":
        line = MEMORY_WARN_PERCENT
    elif metric != "inode_usage":
        return ""

    if value >= line:
        return "warn" if metric == "inode_usage" else "bad"
    # 警戒档只覆盖磁盘与内存：``host_verdict`` 里 inode 不参与分档（固定 80 一条线），
    # 列表页 ``_host_status`` 因此不会把 75% 的 inode 变黄——对比页必须与它同口径，
    # 否则同一台机器在两个页面上一个绿一个黄。
    if metric == "inode_usage":
        return ""
    return "warn" if value >= DISK_WATCH_PERCENT else ""


def _compare_sort_value(row: dict[str, Any], metric: str) -> tuple[bool, float]:
    """对比表的排序键：**有该指标**的行排前面（``True > False``），缺值当 0 但整体靠后。"""
    value = row["raw_values"].get(metric)
    if isinstance(value, (int, float)):
        return True, float(value)
    return False, 0.0


def _compare_rows(
    scope: Scope, conn: sqlite3.Connection, project_id: str, sort: str
) -> list[dict[str, Any]]:
    """每台**启用**主机一行（停用 = 不纳入巡检范围，与采集/报告同口径）。

    无指标的主机**仍然出现**（显示「未采集」）——"这台机器从没采过"本身就是要看见的信息。
    排序：按 ``sort`` 列降序，缺该指标的行排最后；同值按 IP 升序（先排 IP 再稳定排序）。
    """
    specs = {spec.name: spec for spec in COLLECTION_COMMANDS}
    rows: list[dict[str, Any]] = []
    for asset in host_dao.list_assets(scope, conn, project_id, only_enabled=True):
        summary = host_dao.get_metrics_summary(scope, conn, project_id, asset.ip)
        rows.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "has_metrics": bool(summary),
                # ⚠️ 键名不叫 ``values``：Jinja 里 ``row.values`` 会解析到 dict 自带的
                # ``.values()`` 方法（同 detail 页快照行的说明）。它只用于排序，不进模板。
                "raw_values": {name: summary.get(name) for name in _COMPARE_METRICS},
                "cells": [
                    {
                        "display": _display_value(specs[name], summary.get(name)),
                        "kind": _compare_cell_kind(name, summary.get(name), summary),
                    }
                    for name in _COMPARE_METRICS
                ],
            }
        )
    rows.sort(key=lambda row: row["ip"])
    # 稳定排序：reverse=True 不会打乱同值行的相对顺序，所以同值时保持上面的 IP 升序。
    rows.sort(key=lambda row: _compare_sort_value(row, sort), reverse=True)
    return rows


def _compare_page(request: Request, conn: sqlite3.Connection, scope: Scope, project, sort: str):
    """对比页上下文（只读：**不渲染任何 ``<form>``**，所以只进 ``_PAGE_TEMPLATES`` 那类扫描）。"""
    return render(
        request,
        "host_compare.html",
        active="projects",
        project=project,
        columns=[
            {"name": name, "label": _COMPARE_LABELS[name], "active": name == sort}
            for name in _COMPARE_METRICS
        ],
        rows=_compare_rows(scope, conn, project.slug, sort),
        sort=sort,
        sort_label=_COMPARE_LABELS[sort],
    )


@router.get("/projects/{project_id}/monitoring/compare", dependencies=_REQUIRE_VIEW)
def compare_page(
    request: Request,
    project_id: str,
    sort: str = "",
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """多主机关键指标对比（``VIEW_REPORTS``）。

    ``?sort=`` 是闭集合，未知值回落默认（:func:`_compare_sort`）——不 422、不反射。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _compare_page(request, conn, scope, project, _compare_sort(sort))


# ---------- 新增 / 编辑 / 删除 ----------
# ⚠️ 下面三条 **静态段** 路由必须在 `/hosts/{ip}` 之前注册（见模块 docstring）。


def _validated_host_fields(
    ip: str, host_type: str, environment: str, notes: str
) -> tuple[dict[str, str] | None, str]:
    """表单 → 领域字段。返回 ``(fields, error)``；``error`` 非空时 ``fields is None``。

    IP 用标准库 ``ipaddress`` 校验（**不手写正则**），与 CSV 导入共用同一条判定口径
    （``host_csv`` 里也是 ``IPv4Address``）。
    """
    from ipaddress import IPv4Address

    ip = (ip or "").strip()
    host_type = (host_type or "").strip()
    environment = (environment or "").strip()
    notes = (notes or "").strip()

    if not ip:
        return None, "IP 地址不能为空"
    try:
        IPv4Address(ip)
    except ValueError:
        return None, "IP 地址格式不合法（只支持 IPv4，例如 10.196.104.4）"
    if not host_type:
        return None, "主机类型不能为空"
    if len(host_type) > 64:
        return None, "主机类型过长（最多 64 个字符）"
    if len(environment) > 64:
        return None, "环境过长（最多 64 个字符）"
    if len(notes) > 500:
        return None, "备注过长（最多 500 个字符）"

    return {"ip": ip, "type": host_type, "environment": environment, "notes": notes}, ""


def _form_page(
    request: Request,
    project,
    *,
    mode: str,
    record=None,
    raw: dict[str, str] | None = None,
    error: str = "",
):
    """新建 / 编辑共用 ``host_form.html``。

    编辑模式把 IP 渲染成只读（IP 是 ``host_assets`` 主键的一部分，改了等于换一台机器）。
    """
    values = {
        "ip": (raw or {}).get("ip", record.ip if record is not None else ""),
        "type": (raw or {}).get("type", record.type if record is not None else HOST_TYPES[0]),
        "environment": (raw or {}).get(
            "environment", record.environment if record is not None else HOST_ENVIRONMENTS[0]
        ),
        "notes": (raw or {}).get("notes", record.notes if record is not None else ""),
        # 新建时默认 ssh（`upsert_asset` 的 DDL 默认也是 ssh）：两种口径必须是同一个答案。
        "collection_method": (raw or {}).get(
            "collection_method", record.collection_method if record is not None else "ssh"
        ),
    }
    return render(
        request,
        "host_form.html",
        active="projects",
        project=project,
        mode=mode,
        values=values,
        host_types=HOST_TYPES,
        host_environments=HOST_ENVIRONMENTS,
        collection_methods=COLLECTION_METHODS,
        error=error,
    )


@router.get("/projects/{project_id}/monitoring/hosts/new", dependencies=_REQUIRE_EDIT)
def new_host_page(
    request: Request,
    project_id: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增主机表单（``EDIT_PROJECT``）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    return _form_page(request, project, mode="create")


@router.post("/projects/{project_id}/monitoring/hosts", dependencies=_REQUIRE_EDIT)
def create_host(
    request: Request,
    project_id: str,
    ip: str = Form(""),
    type: str = Form(""),  # noqa: A002 —— 表单字段名就叫 type
    environment: str = Form(""),
    notes: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """新增主机：校验失败 200 重渲染 + 回填；成功 303 到该主机详情页。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    fields, error = _validated_host_fields(ip, type, environment, notes)
    raw = {"ip": ip, "type": type, "environment": environment, "notes": notes}
    if error:
        return _form_page(request, project, mode="create", raw=raw, error=error)

    assert fields is not None
    # 新建**不覆盖**已存在的 IP：静默覆盖会让人以为"只是加了一台"，实际改掉了别人的元数据。
    if host_dao.get_asset(scope, conn, project_id, fields["ip"]) is not None:
        return _form_page(
            request,
            project,
            mode="create",
            raw=raw,
            error=f"该 IP 已存在：{fields['ip']}（如需修改请用行内「编辑」）",
        )

    host_dao.upsert_asset(
        scope, conn, project_id, fields["ip"], fields["type"], fields["environment"], fields["notes"]
    )
    audit_dao.record(
        conn,
        action="create_host",
        user_id=user.id,
        object_type="host",
        object_id=fields["ip"],
        project_id=project_id,
        detail={"ip": fields["ip"], "type": fields["type"], "environment": fields["environment"]},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"{_monitoring_of(project_id)}/hosts/{quote(fields['ip'])}")

