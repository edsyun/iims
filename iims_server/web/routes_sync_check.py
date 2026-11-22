# iims_server/web/routes_sync_check.py
"""数据对账页（项目级）：MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账。

## 数据链路（docs/prompts/2026-11-18-dts-reconciliation-prompt.md）

```
夜间到点跑批（scheduler `sync-check-tick` → sync_check.run_due_sync_checks）
  → SQLite sync_check_run / sync_check_table_result（迁移 0033）
  → 本页**只读结果表**——首屏零源/目标库查询（单 worker 红线，api-stats 同款）；
    「立即对账 / 全表校验和 / 探测表清单」是仅有的三个实时连库入口
    （全部 EDIT_PROJECT + CSRF + 审计）。
```

## 口径（页面脚注是契约，测试逐字钉住）

- 对账窗口 = 目标日 `[00:00 − 5 分钟, 次日 00:00 − 5 分钟)`：尾部 5 分钟并入下一轮
  （剥离同步延迟），水位差是延迟信号（warning）不代表数据丢失；
- 校验和排除浮点列（FLOAT/DOUBLE）；无水位列的表只做行数对账；
- 路由「页面 / 写操作」两段（本页无独立 JSON 段：数据都在 SQLite，页面即数据）；
- **模板上下文绝不出现任何密文**：链路行的 `target_password_enc` 在进入上下文之前
  被投影掉（routes_db_tools._instance_options 同款决定）。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from iims_server.core import config

from .. import rbac, secretstore, sync_check
from ..dao import audit as audit_dao
from ..dao import instances as instances_dao
from ..dao import projects as projects_dao
from ..dao import sync_check as sync_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

_logger = logging.getLogger(__name__)

#: 读取门槛（项目级：能力 + scope 双校验，viewer 也不断链）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]
#: 写门槛（链路配置 / 探测 / 立即对账 / 调度配置）。
_REQUIRE_EDIT = [Depends(deps.require_project(rbac.Capability.EDIT_PROJECT))]

router = APIRouter()


def _not_found(request: Request):
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _can_edit(request: Request) -> bool:
    caps = getattr(request.state, "capabilities", None) or set()
    return rbac.Capability.EDIT_PROJECT.value in caps


def _redirect(request: Request, project_id: str, flash: str, **params: str) -> RedirectResponse:
    query = "".join(f"&{key}={quote(value)}" for key, value in params.items() if value)
    return RedirectResponse(
        deps.context_url(request, f"/projects/{project_id}/sync-check?flash={quote(flash)}{query}"),
        status_code=303,
    )


def _tables_text(tables: Any) -> str:
    """结构化表清单 → 表单文本（一行一表：``表名,水位列,行数,校验和``）。"""
    lines = []
    for cfg in tables:
        lines.append(
            f"{cfg.get('table')},{cfg.get('watermark') or ''},"
            f"{1 if cfg.get('row_count') else 0},{1 if cfg.get('checksum') else 0}"
        )
    return "\n".join(lines)


def _pair_views(pairs: list) -> list[dict[str, Any]]:
    """链路 → 页面投影：**绝不带 password_enc**（render 的密文不入上下文契约）。"""
    views = []
    for pair in pairs:
        views.append({
            "id": pair.id,
            "name": pair.name,
            "source_database": pair.source_database,
            "target": f"{pair.target_host}:{pair.target_port}/{pair.target_database}",
            "tables_count": len([t for t in pair.tables if t.get("enabled", True)]),
            "enabled": pair.enabled,
        })
    return views


def _mysql_instance_options(scope: Scope, conn: sqlite3.Connection, slug: str) -> list[dict[str, str]]:
    """下拉候选：本项目已启用的 MySQL 实例（routes_db_tools._mysql_instances 同款口径）。"""
    return [
        {"id": item.id, "name": item.name}
        for item in instances_dao.list_for_project(scope, conn, slug)
        if item.kind == "mysql" and item.enabled
    ]


# ---------------------------------------------------------------------------
# 第一节：页面路由（GET）——只读 SQLite
# ---------------------------------------------------------------------------

def _history_day(value: str) -> int:
    """查询串的日期 → YYYYMMDD（对账目标日）；非法回 0 = 不过滤。

    日期来自 URL，坏值不该 500 也不该静默变成别的日子；这里**严格**按
    YYYY-MM-DD 解析，与 `parse_gen_day` 的"夹紧"口径不同——对账历史是本地
    结果表（保留 90 天），没有分区代价，解析不了就当"没筛"。
    """
    try:
        parsed = datetime.strptime((value or "").strip(), "%Y-%m-%d")
    except ValueError:
        return 0
    return parsed.year * 10000 + parsed.month * 100 + parsed.day


@router.get("/projects/{project_id}/sync-check", dependencies=_REQUIRE_VIEW)
def sync_check_page(
    request: Request,
    project_id: str,
    pair: str = Query("", description="选中链路（最近一轮 + 编辑表单预填）"),
    edit: str = Query("", description="进入编辑态的链路 id"),
    run: str = Query("", description="查看指定轮次的明细"),
    day: str = Query("", description="轮次历史按对账目标日筛选（YYYY-MM-DD，空 = 全部）"),
    flash: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    pairs = sync_dao.list_pairs(scope, conn, project.slug)
    pair_by_id = {item.id: item for item in pairs}

    # 选中的轮次：显式 run 参数 > 选中链路的最近一轮 > 全项目最近一轮。
    current_run = None
    if run.isdigit():
        current_run = sync_dao.get_run(scope, conn, project.slug, int(run))
    if current_run is None and pair in pair_by_id:
        current_run = sync_dao.latest_run_by_pair(scope, conn, project.slug, pair)
    if current_run is None:
        current_run = sync_dao.latest_run_any(scope, conn, project.slug)
    results = (
        [dict(row) for row in sync_dao.list_results(scope, conn, project.slug, int(current_run["id"]))]
        if current_run is not None else []
    )

    # 编辑预填（edit 指向已存在的链路）；新建时 values 为空。
    editing = edit in pair_by_id
    edit_enabled = True
    values: dict[str, str] = {
        "name": "", "source_instance": "", "source_database": "",
        "target_host": "", "target_port": "3306", "target_user": "",
        "target_database": "", "tables": "",
    }
    if editing:
        item = pair_by_id[edit]
        edit_enabled = item.enabled
        values = {
            "name": item.name,
            "source_instance": item.source_instance_id,
            "source_database": item.source_database,
            "target_host": item.target_host,
            "target_port": str(item.target_port),
            "target_user": item.target_user,
            "target_database": item.target_database,
            "tables": _tables_text(item.tables),
        }

    # 轮次历史按对账目标日筛选（day 参数只影响下方列表；上方 current_run 明细不受它影响）。
    history_day = _history_day(day)
    history_day_text = day.strip() if history_day else ""
    latest_runs = [
        dict(row)
        for row in sync_dao.list_recent_runs(
            scope, conn, project.slug, limit=20, day=history_day or None
        )
    ]

    return render(
        request,
        "sync_check.html",
        project=project,
        flash=flash,
        base_path=f"/projects/{project.slug}/sync-check",
        pairs=_pair_views(pairs),
        instance_options=_mysql_instance_options(scope, conn, project.slug),
        values=values,
        editing=editing,
        edit_id=edit if editing else "",
        edit_enabled=edit_enabled,
        schedule=sync_dao.project_state_view(scope, conn, project.slug),
        current_run=dict(current_run) if current_run is not None else None,
        current_pair_name=current_run["pair_name"] if current_run is not None else "",
        results=results,
        latest_runs=latest_runs,
        history_day=history_day_text,
        can_edit=_can_edit(request),
    )


# ---------------------------------------------------------------------------
# 第二节：写操作（POST）——链路配置 / 探测 / 立即对账 / 调度
# ---------------------------------------------------------------------------

def _validate_pair_form(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    form: dict[str, str],
) -> tuple[dict[str, Any], str]:
    """链路表单 → 结构化载荷；不合法返回 ``(载荷, 中文原因)``（原因空串 = 通过）。"""
    name = (form.get("name") or "").strip()
    if not name:
        return {}, "链路名称不能为空"
    target_host = (form.get("target_host") or "").strip()
    if not target_host:
        return {}, "目标库地址不能为空"
    target_database = (form.get("target_database") or "").strip()
    if not target_database:
        return {}, "目标库名不能为空"
    try:
        target_port = int(form.get("target_port") or "3306")
    except ValueError:
        return {}, "目标端口必须是数字"
    if not (1 <= target_port <= 65535):
        return {}, "目标端口必须在 1-65535 之间"
    source_instance = (form.get("source_instance") or "").strip()
    inst = instances_dao.get(scope, conn, project_id, source_instance)
    if inst is None or inst.kind != "mysql":
        return {}, "请选择本项目已启用的 MySQL 实例作为对账源"
    try:
        tables = sync_check.parse_tables_text(form.get("tables") or "")
    except ValueError as exc:
        return {}, f"表清单有误：{exc}"
    if not tables:
        return {}, "表清单不能为空（每行一张表：表名,水位列,行数,校验和）"
    payload = {
        "name": name,
        "source_instance_id": source_instance,
        "source_database": (form.get("source_database") or "").strip(),
        "target_host": target_host,
        "target_port": target_port,
        "target_user": (form.get("target_user") or "").strip(),
        "target_database": target_database,
        "tables": tables,
        "enabled": form.get("enabled", "") == "1",
    }
    return payload, ""


@router.post("/projects/{project_id}/sync-check/pairs", dependencies=_REQUIRE_EDIT)
def save_pair(
    request: Request,
    project_id: str,
    pair_id: str = Form(""),
    name: str = Form(""),
    source_instance: str = Form(""),
    source_database: str = Form(""),
    target_host: str = Form(""),
    target_port: str = Form(""),
    target_user: str = Form(""),
    target_password: str = Form(""),
    target_database: str = Form(""),
    tables: str = Form(""),
    enabled: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """新建 / 更新一条同步链路（更新时口令留空 = 不修改，与实例表单同款三态）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    master_key = secretstore.load_master_key()
    if master_key is None:
        return _redirect(request, project_id, "密钥不可读，无法加密目标库口令")
    payload, reason = _validate_pair_form(
        scope, conn, project_id,
        {"name": name, "source_instance": source_instance, "source_database": source_database,
         "target_host": target_host, "target_port": target_port, "target_user": target_user,
         "target_database": target_database, "tables": tables, "enabled": enabled},
    )
    action = ""
    password_changed = bool(target_password)
    is_update = bool(pair_id)
    if not reason:
        try:
            if is_update:
                sync_dao.update_pair(
                    scope, conn, project_id, pair_id,
                    target_password=target_password or None,  # 留空 = 不修改
                    master_key=master_key, **payload,
                )
            else:
                created = sync_dao.create_pair(
                    scope, conn, project_id,
                    target_password=target_password, master_key=master_key, **payload,
                )
                pair_id = created.id
        except Exception as exc:  # noqa: BLE001 —— 重名等折成中文 flash，不 500
            _logger.warning("保存同步链路失败（项目 %s）：%s", project_id, exc)
            reason = f"保存失败：{exc}"
    if reason:
        return _redirect(request, project_id, reason, edit=pair_id)
    # 两条分支各自**字面量** action（audit_labels 守卫扫 AST 字面量——写成变量会让
    # 标签检查漏掉它）；create 只记名称（flink create_flink_link 同款），update 另记
    # 口令是否变更（布尔，密文与明文绝不进 detail）。
    common = dict(
        user_id=user.id,
        ip=deps.client_ip(request),
        project_id=project_id,
        object_type="sync_pair",
        object_id=pair_id,
    )
    if is_update:
        audit_dao.record(
            conn, action="update_sync_pair",
            detail={"name": payload["name"], "password_changed": password_changed},
            **common,
        )
    else:
        audit_dao.record(
            conn, action="create_sync_pair",
            detail={"name": payload["name"]},
            **common,
        )
    return _redirect(request, project_id, f"链路「{payload['name']}」已保存")


@router.post("/projects/{project_id}/sync-check/pairs/delete", dependencies=_REQUIRE_EDIT)
def delete_pair(
    request: Request,
    project_id: str,
    pair_id: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    try:
        name = sync_dao.delete_pair(scope, conn, project_id, pair_id)
    except Exception as exc:  # noqa: BLE001 —— 并发已删等折成中文 flash
        return _redirect(request, project_id, f"删除失败：{exc}")
    audit_dao.record(
        conn,
        user_id=user.id,
        ip=deps.client_ip(request),
        action="delete_sync_pair",
        project_id=project_id,
        object_type="sync_pair",
        object_id=pair_id,
        detail={"name": name},
    )
    return _redirect(request, project_id, f"链路「{name}」已删除（历史轮次保留）")


@router.post("/projects/{project_id}/sync-check/probe", dependencies=_REQUIRE_EDIT)
def probe_tables(
    request: Request,
    project_id: str,
    source_instance: str = Form(""),
    source_database: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """探测源实例某库的表清单（只读 information_schema；帮助填写表清单）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    key = secretstore.load_master_key()
    if key is None:
        return _redirect(request, project_id, "密钥不可读，无法解密源实例口令")
    inst = instances_dao.get(scope, conn, project_id, source_instance)
    if inst is None or inst.kind != "mysql":
        return _redirect(request, project_id, "请先选择本项目已启用的 MySQL 实例")
    try:
        plaintext = secretstore.decrypt_secret(
            inst.password_enc, key, record_id=inst.id, project_id=project_id
        )
        names = sync_check.probe_table_names(
            sync_check.core_probe_instance(inst, plaintext, (source_database or "").strip())
        )
    except Exception as exc:  # noqa: BLE001 —— 连库失败折成中文 flash，绝不 500
        _logger.warning("探测表清单失败（项目 %s 实例 %s）：%s", project_id, inst.id, exc)
        return _redirect(request, project_id, f"探测失败：{sync_check.failure_reason(exc)}")
    shown = "、".join(names[:50])
    if len(names) > 50:
        shown += f" …（共 {len(names)} 张，只展示前 50 张）"
    audit_dao.record(
        conn,
        user_id=user.id,
        ip=deps.client_ip(request),
        action="probe_sync_tables",
        project_id=project_id,
        object_type="db_instance",
        object_id=inst.id,
        detail={"instance": inst.name, "database": (source_database or "").strip(),
                "count": len(names)},
    )
    flash = f"发现 {len(names)} 张表：{shown}" if names else "该库没有任何表"
    return _redirect(request, project_id, flash)


@router.post("/projects/{project_id}/sync-check/run", dependencies=_REQUIRE_EDIT)
def run_check(
    request: Request,
    project_id: str,
    pair_id: str = Form(""),
    table: str = Form(""),
    full: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """手动对账：``table`` 空 = 链路的常规对账（C1–C3）；指定表 + full=1 = C4 全表校验和。

    手动触发**不发通知**（结果当场可见，与调度跑批的唯一行为差异）。
    """
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    pair = sync_dao.get_pair(scope, conn, project_id, pair_id)
    if pair is None:
        return _not_found(request)
    try:
        # 手动入口统一走 run_pair_manual（trigger=manual、目标日=昨天、不发通知都在它里面）；
        # 审计的 day 从 summary 取（与真实写进 run 行的 day 同源）。
        summary = sync_check.run_pair_manual(
            scope, conn, project_id, pair_id,
            only_table=(table or "").strip(), full_checksum=full == "1",
        )
    except Exception as exc:  # noqa: BLE001 —— 失败折成中文 flash，绝不 500
        _logger.exception("项目 %s 手动对账失败（链路 %s）", project_id, pair.name)
        return _redirect(request, project_id, f"对账执行失败：{exc}", pair=pair_id)
    if summary["status"] == "error":
        flash = f"对账未完成：{summary['error']}"
    elif summary["status"] == "fail":
        flash = (
            f"对账完成：发现 {summary['table_fail']} 张表不一致"
            f"（warning {summary['table_warn']} 张 / 共 {summary['table_total']} 表）"
        )
    else:
        flash = f"对账完成：{summary['table_total']} 张表全部一致"
    audit_dao.record(
        conn,
        user_id=user.id,
        ip=deps.client_ip(request),
        action="run_sync_check",
        project_id=project_id,
        object_type="sync_pair",
        object_id=pair_id,
        detail={"pair": pair.name, "day": summary["day"], "table": (table or "").strip()},
    )
    return _redirect(request, project_id, flash, pair=pair_id)


@router.post("/projects/{project_id}/sync-check/schedule", dependencies=_REQUIRE_EDIT)
def save_schedule(
    request: Request,
    project_id: str,
    enabled: str = Form(""),
    time: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """写「数据对账」的项目级调度配置（默认 03:30，错开 02:30/03:10）。"""
    deps.check_csrf(request, csrf_token)
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    try:
        sync_dao.set_project_config(
            scope, conn, project_id, enabled=enabled == "1", time=(time or "").strip()
        )
    except ValueError as exc:
        return _redirect(request, project_id, str(exc))
    audit_dao.record(
        conn,
        user_id=user.id,
        ip=deps.client_ip(request),
        action="set_sync_check_schedule",
        project_id=project_id,
        object_type="project",
        object_id=project_id,
        detail={"state": "enabled" if enabled == "1" else "disabled",
                "time": (time or "").strip()},
    )
    return _redirect(request, project_id, "对账调度已保存")
