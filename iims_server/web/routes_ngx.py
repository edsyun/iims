# iims_server/web/routes_ngx.py
"""入口看板（项目级）：OpenResty 访问日志的用户访问统计 / 接口性能 / 并发监控。

## 数据链路与口径（docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md）

```
.111/.112 /data/openresty/logs/access.jsonl（edge_json，日志规划稿 §3.7）
  → Vector Doris Sink（入口机独立进程，部署见规划稿 §3.2）
  → Doris demo_db.log_ngx_access（动态分区，规划稿 §4）
  → 本页只读（log_query 白名单 ngx.*）
```

**lite 数据源（source=lite）**：同一批 edge_json 日志经只读共享目录落到 IIMS 宿主机
（env `IIMS_NGX_LITE_DIR`，每台入口机一个子目录），扫描式聚合、零状态——
分层与口径见 docs/designs/2026-11-15-ngx-lite-dashboard-design.md，
实现在 `iims_server/core/ngx_lite.py`（纯函数）+ `iims_server/ngx_lite_source.py`（I/O+缓存）。
lite 聚合行与 Doris SQL **逐键一致**，共用同一套 `log_view.build_ngx_*` 装配与模板；
唯一刻意口径差异是 p95（lite=样本精确分位，Doris=percentile_approx），写进 lite 脚注。

**每张卡片的脚注都是「仅经入口流量」**：直连 `:8642` 的流量不经过入口机，不在表里
（R9；日志规划稿 F52/F58）——本页数字不能拿来解释全站指标。
**「用户」= IP 级访客**：日志刻意不记 Cookie/请求头（凭据红线），没有登录用户身份。
**并发卡片是事后口径**（日志分桶 QPS），不冒充实时并发；实时并发待 D12 拍板补
`stub_status`（规划稿 P看-2）。

## 为什么沿用项目级路由（而不是全局页）

Doris **连接凭据是项目级资源**（`db_instance` 表挂 `project_id=slug`，慢 SQL 审计页
查的 `__internal_schema.audit_log` 同样是集群级数据、同样走项目实例）——本页沿用
`doris_target` 共享层挑实例/解密，**不新增第二条凭据通道**。入口日志的「全局」属性
体现在数据内容上（`demo_db.log_ngx_access` 无项目列）；因此本页的 Doris 查询函数
**不取 project `scope` 参数**——这不是违反 AGENTS §2.9：该条约束的是**项目作用域
查询**，`demo_db.log_ngx_access` 没有项目维度，无可作用域。sqlite 侧的项目/实例
查询照常带 `scope`（AGENTS §2.9 照常满足）。

## 页面形态（与 routes_logs 同款，踩过的坑不再踩）

- `workers=1` 写死：**首屏不查 Doris、也不扫描共享目录**，点「载入」= `?live=1` 才真正取数；
- 五状态各自文案（`no_instance / not_loaded / busy / failed / empty / ok`），
  **"拿不到"一律不显示 0**；
- 页面不接受任何 SQL：参数只有实例 / 日期（`parse_gen_day` 夹紧）/ live / source（受限枚举），
  SQL 全部来自 `log_query` 白名单 + DB-API 占位符；
- 口令只在 `_core_instance` 解一次、只活在连接池生命周期：不进模板、不进日志、
  不进 URL、不进 JSON。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from iims_server.core import log_view

from .. import log_query, ngx_lite_source, rbac
from ..dao import projects as projects_dao
from ..dao.scope import Scope
from ..models import DbInstance
from . import deps
from .doris_target import (
    core_instance as _core_instance,
    doris_instances as _doris_instances,
    instance_options as _instance_options,
    pick_instance as _pick_instance,
)
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 项目作用域页面统一能力（与 routes_logs / routes_slow_sql 一致：viewer 也不断链）。
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

_logger = logging.getLogger(__name__)

#: 接口 Top N 的行数（SQL 白名单里的 LIMIT 参数）。
TOP_URIS = 10
#: 时间段筛选值的截断长度（"HH:MM[:SS]" 很短；拦的只是手改 URL 塞超长串）。
TIME_TEXT_MAX_CHARS = 12


def _time_texts(from_time: str, to_time: str) -> tuple[str, str]:
    """用户带来的时间段文本：`parse_hhmm` 合法才保留，非法一律当「没填」——
    与 routes_logs 同款纪律，不把脏值送进 SQL 参数 / lite 过滤器。"""
    return (
        (from_time or "").strip()[:TIME_TEXT_MAX_CHARS]
        if log_view.parse_hhmm(from_time)
        else "",
        (to_time or "").strip()[:TIME_TEXT_MAX_CHARS]
        if log_view.parse_hhmm(to_time)
        else "",
    )


def _window_minutes(bounds: tuple[str, str]) -> int:
    """筛选窗口的分钟数（「平均每分钟请求」的分母）：全天 = 1440。

    `day_time_bounds` 保证 from < to（非法回退全天），这里只做防御性兜底。
    """
    fmt = "%Y-%m-%d %H:%M:%S"
    try:
        delta = datetime.strptime(bounds[1], fmt) - datetime.strptime(bounds[0], fmt)
        minutes = int(delta.total_seconds() // 60)
    except ValueError:
        return 1440
    return minutes if minutes > 0 else 1440

STATE_NOT_LOADED = "not_loaded"
STATE_NO_INSTANCE = "no_instance"
STATE_OK = "ok"
STATE_EMPTY = "empty"
STATE_FAILED = "failed"
STATE_BUSY = "busy"


def _not_found(request: Request):
    """统一 404（与 routes_logs 同款：真正把 HTTP 状态也置成 404）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


def _empty_payload(state: str, reason: str = "", *, elapsed_ms: int = 0) -> dict[str, Any]:
    """统一形状的空载荷——形状必须与成功时**逐键一致**（Jinja2 对缺键静默渲染空）。

    `source` 在这里只是占位：页面 / JSON 端点解析出数据源后统一回填
    （collect 系列只负责各自分支的取数，不决定"本次请求选的是哪个源"）。
    """
    return {
        "state": state,
        "reason": reason,
        "warnings": [],
        "summary": None,
        "hourly": log_view.build_ngx_hourly(()),
        "routes": [],
        "top_uris": [],
        "status_dist": [],
        "peak": None,
        "elapsed_ms": elapsed_ms,
        "cached": False,
        "source": "",
    }


def collect(
    project: Any,
    row: DbInstance,
    *,
    gen_day: int,
    bounds: tuple[str, str],
) -> dict[str, Any]:
    """取一屏数据。**任何异常都折成状态，不抛**——Doris 抖动不会让路由层 500。

    查询顺序：概览最先（它决定"要不要查其余五条"）→ 小时曲线 / 路由分布 /
    状态码分布 / 接口 Top N / 峰值分钟。单条失败不整页失败，折进 warnings。

    `bounds` = 日内时间段（`log_view.day_time_bounds` 产物，默认全天边界），
    六条查询的静态过滤段 `_NGX_TIME_FILTER_SQL` 参数恒在。
    """
    core, reason = _core_instance(row, project.slug)
    if core is None:
        return _empty_payload(STATE_FAILED, reason)

    try:
        pool = log_query.pool_for(core)
    except Exception as exc:  # noqa: BLE001 —— 建池失败也不能 500
        _logger.warning("入口看板：创建连接池失败（项目 %s）：%s", project.slug, exc)
        return _empty_payload(STATE_FAILED, "数据源连接池初始化失败，请稍后重试")

    elapsed = 0
    cached = True
    params = {
        "gen_day": gen_day,
        "limit": TOP_URIS,
        "from_time": bounds[0],
        "to_time": bounds[1],
    }

    summary = log_query.fetch("ngx.summary", pool=pool, params=params)
    elapsed += summary.elapsed_ms
    cached = cached and summary.cached
    if summary.state == "busy":
        return _empty_payload(STATE_BUSY, summary.reason or "当前查询繁忙，请稍后重试")
    if not summary.ok:
        return _empty_payload(STATE_FAILED, summary.reason or "数据暂不可用，请稍后重试")

    stats = log_view.build_ngx_summary(summary.rows[0] if summary.rows else None)

    # 空态：当天一条请求都没有（数据未入仓 / 当日无流量），不查其余五条。
    if stats is None or stats["pv"] == 0:
        payload = _empty_payload(STATE_EMPTY, elapsed_ms=elapsed)
        payload["summary"] = stats
        return payload

    hourly = log_query.fetch("ngx.hourly", pool=pool, params=params)
    routes = log_query.fetch("ngx.routes", pool=pool, params=params)
    status_dist = log_query.fetch("ngx.status", pool=pool, params=params)
    top_uris = log_query.fetch("ngx.top_uris", pool=pool, params=params)
    peak = log_query.fetch("ngx.peak", pool=pool, params=params)
    warnings: list[str] = []
    for label, outcome in (
        ("小时曲线", hourly),
        ("路由分布", routes),
        ("状态码分布", status_dist),
        ("接口 Top N", top_uris),
        ("峰值分钟", peak),
    ):
        elapsed += outcome.elapsed_ms
        cached = cached and outcome.cached
        if not outcome.ok:
            warnings.append(f"{label}：{outcome.reason or '数据暂不可用'}")

    return {
        "state": STATE_OK,
        "reason": "",
        "warnings": warnings,
        "summary": stats,
        "hourly": log_view.build_ngx_hourly(hourly.rows if hourly.ok else ()),
        "routes": log_view.build_ngx_routes(routes.rows if routes.ok else ()),
        "status_dist": log_view.build_ngx_status(status_dist.rows if status_dist.ok else ()),
        "top_uris": log_view.build_ngx_top_uris(top_uris.rows if top_uris.ok else ()),
        "peak": log_view.build_ngx_peak(
            peak.rows[0] if peak.ok and peak.rows else None
        ),
        "elapsed_ms": elapsed,
        "cached": cached,
        "source": "doris",
    }


# ---------------------------------------------------------------- lite 数据源

#: lite 数据源的状态枚举（设计稿 §2：与 Doris 共用五状态，busy 是连接池专属、lite 不会出）。
SOURCE_DORIS = "doris"
SOURCE_LITE = "lite"


def _resolve_source(source: str, *, has_doris: bool, lite_ok: bool) -> str:
    """解析数据源（设计稿 D-L2）：显式参数优先，空 = 自动（有 Doris 用 Doris，否则回退 lite）。

    手工指定 lite 但共享目录未配置 → 仍返回 lite——路由层给出
    「env 未配置」的 failed 态文案，**不静默回落**（掩盖配置错误比报错更糟）；
    手工指定未知值 → 当作自动。都没有 → 走 Doris 分支的 no_instance 原文案。
    """
    wanted = (source or "").strip().lower()
    if wanted == SOURCE_LITE:
        return SOURCE_LITE
    if wanted == SOURCE_DORIS:
        return SOURCE_DORIS
    if has_doris:
        return SOURCE_DORIS
    if lite_ok:
        return SOURCE_LITE
    return SOURCE_DORIS


def collect_lite(
    day: date, *, top_limit: int, bounds: tuple[str, str] | None = None
) -> dict[str, Any]:
    """lite 数据源取一屏数据：扫描共享目录 → finalize 行集 → 同一套 `build_ngx_*` 装配。

    与 Doris collect 同纪律：**任何异常都折成状态，不抛**——NFS 断连 / gzip 损坏 /
    目录未配置都是页面的 failed 态中文文案，路由层不 500。查询顺序同 Doris 路径：
    概览先行，pv==0 走空态（不再装配其余区块）；行级坏行计数折进 warnings。
    `bounds` 透传给 `scan_day`（日内时间段过滤，语义与 Doris SQL 逐秒一致）。
    """
    try:
        scan = ngx_lite_source.scan_day(day, bounds=bounds)
    except ngx_lite_source.LiteSourceError as exc:
        return _empty_payload(STATE_FAILED, str(exc))
    except Exception as exc:  # noqa: BLE001 —— 未预期异常也不能 500
        _logger.warning("入口看板 lite：扫描共享目录失败：%s", exc)
        return _empty_payload(STATE_FAILED, "共享日志目录扫描失败，请稍后重试")

    stats = log_view.build_ngx_summary(
        scan.rows["summary"][0] if scan.rows.get("summary") else None
    )
    if stats is None or stats["pv"] == 0:
        payload = _empty_payload(STATE_EMPTY, elapsed_ms=scan.elapsed_ms)
        payload["summary"] = stats
        if scan.files_scanned == 0:
            payload["reason"] = (
                "共享目录里没有该日期的日志文件（logrotate 保留 14 天，可能已轮转清理）。"
            )
        else:
            payload["reason"] = "共享目录里有该日期的日志，但当天没有经入口的请求。"
        return payload

    warnings: list[str] = []
    if scan.parsed_errors:
        warnings.append(f"解析失败 {scan.parsed_errors} 行已跳过（坏行不冒充数据）")

    return {
        "state": STATE_OK,
        "reason": "",
        "warnings": warnings,
        "summary": stats,
        "hourly": log_view.build_ngx_hourly(scan.rows.get("hourly") or ()),
        "routes": log_view.build_ngx_routes(scan.rows.get("routes") or ()),
        "status_dist": log_view.build_ngx_status(scan.rows.get("status") or ()),
        "top_uris": log_view.build_ngx_top_uris(
            (scan.rows.get("top_uris") or ())[:top_limit]
        ),
        "peak": log_view.build_ngx_peak(
            scan.rows["peak"][0] if scan.rows.get("peak") else None
        ),
        "elapsed_ms": scan.elapsed_ms,
        "cached": scan.cached,
        "source": SOURCE_LITE,
    }


# ---------------------------------------------------------------- 页面


@router.get("/projects/{project_id}/ngx", dependencies=_REQUIRE_VIEW)
def ngx_page(
    request: Request,
    project_id: str,
    instance: str = Query("", description="Doris 实例 id（留空 = 第一个已启用实例）"),
    day: str = Query("", description="YYYY-MM-DD（留空 = 今天；越界自动夹紧）"),
    from_time: str = Query("", description="日内起始 HH:MM[:SS]（留空 = 当天 00:00:00）"),
    to_time: str = Query("", description="日内结束 HH:MM[:SS]（留空 = 次日 00:00:00）"),
    live: str = Query("", description="=1 时真正取数；首屏不查库、不扫描"),
    source: str = Query("", description="数据源：doris / lite（空 = 自动回退）"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """入口看板页面。

    与日志页同款纪律：筛选参数都是受限标量（实例 id / 分区日 / 时间段 / 数据源枚举），
    没有任何 SQL 片段；日期被 `parse_gen_day` 夹紧到 `[今天-30, 今天]`，
    "手改 URL 扫历史分区"这条路不存在。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    rows = _doris_instances(scope, conn, project.slug)
    selected = _pick_instance(rows, instance)
    gen_day = log_view.parse_gen_day(day or None)
    from_value, to_value = _time_texts(from_time, to_time)
    bounds = log_view.day_time_bounds(gen_day, from_value, to_value)
    loaded = live == "1"
    lite_ok = ngx_lite_source.available()
    resolved = _resolve_source(source, has_doris=selected is not None, lite_ok=lite_ok)

    if resolved == SOURCE_LITE:
        if not loaded:
            payload = _empty_payload(
                STATE_NOT_LOADED,
                "尚未载入。点「载入看板数据」按当前筛选扫描共享日志目录"
                "（单进程下重 I/O 只应由用户触发）。",
            )
        else:
            payload = collect_lite(
                date.fromisoformat(log_view.gen_day_to_date(gen_day)),
                top_limit=TOP_URIS,
                bounds=bounds,
            )
    elif selected is None:
        payload = _empty_payload(
            STATE_NO_INSTANCE,
            "本项目还没有启用的 Doris 实例——入口日志表在 Doris 上，"
            "请先到「数据库巡检」添加一个。",
        )
    elif not loaded:
        payload = _empty_payload(
            STATE_NOT_LOADED,
            "尚未载入。点「载入看板数据」按当前筛选直接查 Doris"
            "（单进程下实时查询只应由用户触发）。",
        )
    else:
        payload = collect(project, selected, gen_day=gen_day, bounds=bounds)
    payload["source"] = resolved

    return render(
        request,
        "ngx.html",
        project=project,
        instances=_instance_options(rows),
        selected_instance=selected.id if selected else "",
        day_value=log_view.gen_day_to_date(gen_day),
        day_options=log_view.date_options(selected=day or None),
        from_time=from_value,
        to_time=to_value,
        window_minutes=_window_minutes(bounds),
        live=loaded,
        payload=payload,
        source=resolved,
        lite_available=lite_ok,
        base_path=f"/projects/{project.slug}/ngx",
    )


# ---------------------------------------------------------------- JSON


@router.get("/projects/{project_id}/ngx/live", dependencies=_REQUIRE_VIEW)
def ngx_live(
    project_id: str,
    instance: str = Query(""),
    day: str = Query(""),
    from_time: str = Query(""),
    to_time: str = Query(""),
    source: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """看板数据 JSON（页面 XHR 用）。

    只读 GET、无副作用，所以不走 CSRF（与 logs_live 一致）。项目不存在 → 404 纯文本；
    其余一律 200，失败原因放 `reason`，调用方据 `state` 分支。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return PlainTextResponse("项目不存在或无权访问", status_code=404)

    rows = _doris_instances(scope, conn, project.slug)
    selected = _pick_instance(rows, instance)
    gen_day = log_view.parse_gen_day(day or None)
    from_value, to_value = _time_texts(from_time, to_time)
    bounds = log_view.day_time_bounds(gen_day, from_value, to_value)
    resolved = _resolve_source(
        source, has_doris=selected is not None, lite_ok=ngx_lite_source.available()
    )
    if resolved == SOURCE_LITE:
        payload = collect_lite(
            date.fromisoformat(log_view.gen_day_to_date(gen_day)),
            top_limit=TOP_URIS,
            bounds=bounds,
        )
    elif selected is None:
        payload = _empty_payload(STATE_NO_INSTANCE, "本项目还没有启用的 Doris 实例")
    else:
        payload = collect(project, selected, gen_day=gen_day, bounds=bounds)
    payload["source"] = resolved
    return JSONResponse({
        **payload,
        "project": project.slug,
        "instance": selected.id if selected else "",
        "gen_day": gen_day,
        "from_time": bounds[0],
        "to_time": bounds[1],
        "window_minutes": _window_minutes(bounds),
    })
