# iims_server/web/routes_logs.py
"""日志监控（项目级）：页面 + 实时数据 JSON。

## 为什么页面默认**不查** Doris

`iims_server/cli.py` 把 `workers=1` 写死，所有请求共用**一个进程**。在这个进程里同步查
生产 Doris，一条 1 秒的查询就会让全站（包括别人正在点开的巡检报告）一起卡住。所以：

- **首屏不查库**：`GET /logs` 只渲染筛选器与状态说明，卡片全是「—」；
- **用户动作触发**：点「载入实时数据」= `?live=1`，才真正发查询。刷新/翻页/换筛选
  都是同一个 `live=1` 的 GET，链接可分享、可书签；
- 连接走 `log_query`（池 + 30s TTL 缓存），**不在这里拼 SQL、不在这里建连接**。

## 五个状态，**绝不能都显示成 0**

| state | 触发条件 | 页面显示 |
| --- | --- | --- |
| `no_instance` | 项目没有启用的 Doris 实例 | 「还没配置 Doris 实例」+ 去配置的链接 |
| `not_loaded` | 首屏（无 `live=1`） | 「尚未载入」+ 载入按钮 |
| `busy` | 连接池满（2s 内拿不到连接） | 「当前查询繁忙」 |
| `failed` | 连不上 / 超时 / 权限不足 | 「数据暂不可用」+ 原因 |
| `empty` | 查询成功但当天 0 条 | 「当天 0 条」+「近 7 天有 N 条，可切到 X 日」 |
| `ok` | 正常 | 概览 / 趋势 / 原因 / 明细 |

**空结果不是错误**（`empty` 与 `failed` 必须分开），**未知也不是 0**。

## 权限与安全

- 全部路由挂 `VIEW_REPORTS`（viewer 不断链，与慢 SQL 页一致）；
- 页面**不接受任何 SQL**：过滤条件只有日期 / 日内时间段 / 级别 / 租户 / 应用 / 关键词，
  SQL 全部来自 `log_query` 的白名单 + DB-API 占位符；
- 口令只在 `_core_instance` 里解一次，只活在该实例对象的生命周期里：不进模板上下文、
  不进日志、不进 URL（池的 key 是 `host:port/user/db`，**不含口令**）；
- 正文与异常在 `iims_server/core/log_view.py` 里脱敏后才进模板。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from iims_server.core import log_view
from iims_server.core import config

from .. import log_query, rbac
from ..dao import projects as projects_dao
from ..dao import log_snapshot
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

__all__ = ["router", "DEFAULT_TENANT_ID", "DETAIL_LIMIT"]

router = APIRouter()

#: 项目作用域页面统一能力（与 `routes_slow_sql` 一致：viewer 也不断链）
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

_logger = logging.getLogger(__name__)

#: 日志表的租户维度。生产实测只有一个租户（=1），但列是真的，所以做成参数而不写死进 SQL。
#: 租户默认值单源：与快照采集共用 `config.DB_LOG_ERROR_TENANT_ID`（同一环境变量
#: `IIMS_LOG_TENANT_ID`）。分两处写会造成"快照按租户 1 采、页面按租户 2 看"的口径漂移。
DEFAULT_TENANT_ID = config.DB_LOG_ERROR_TENANT_ID

#: 明细一页的行数。`log_query` 会把 `limit` 再夹到 200 以内（双保险：这里漏了也不会拉爆）。
DETAIL_LIMIT = 50
#: 原因 / 失败 API 各取 Top N。
TOP_N = 10
#: 应用（SOURCE）下拉的候选上限。真实项目当天出错的应用是个位数，50 已经远超需要；
#: 超出部分不展示（下拉是筛选辅助，不是完整清单）。
SOURCES_LIMIT = 50
#: 应用筛选值的截断长度（SOURCE 是应用名，短文本；拦的只是手改 URL 塞超长串）。
SOURCE_MAX_CHARS = 100
#: 明细正文出库截断长度（`LEFT(content, N)`），与缓存层无关、每次查询都生效。
BRIEF_CHARS = 400

STATE_NOT_LOADED = "not_loaded"
STATE_NO_INSTANCE = "no_instance"
STATE_OK = "ok"
STATE_EMPTY = "empty"
STATE_FAILED = "failed"
STATE_BUSY = "busy"

#: 游标时间只接受 "YYYY-MM-DD HH:MM:SS[.mmm]"——它是**用户可控字符串**，会进 SQL 参数。
#: 参数化本身已经防注入，这里拦的是"乱传导致 Doris 报错"，那会显示成"数据暂不可用"，
#: 反而掩盖真实原因。
_CURSOR_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d{1,6})?$")
#: `ID` 是 BIGINT；2^62 作为"没有游标"的上界（远小于 2^63-1，Doris 不会溢出）。
_CURSOR_MAX_ID = 1 << 62


def _not_found(request: Request):
    """统一 404（与 `routes_db_tools` 同款：真正把 HTTP 状态也置成 404）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


# ---------------------------------------------------------------- 实例
#
# 「列已启用 Doris 实例 / 按 id 挑一个 / 解密口令」这三步与慢 SQL 实时审计页完全一样，
# 已抽到 `doris_target`；这里用 `_` 前缀别名导入，保持本文件调用点不变。



# ---------------------------------------------------------------- 取数


def _empty_payload(state: str, reason: str = "", *, elapsed_ms: int = 0) -> dict[str, Any]:
    """统一形状的空载荷。

    形状必须与成功时**逐键一致**：页面与 JSON 共用一套字段，少一个键就会在模板里静默
    渲染成空（Jinja2 对未定义变量不报错），看起来像"这一块没数据"。
    """
    return {
        "state": state,
        "reason": reason,
        "source": "none",
        "warnings": [],
        "summary": None,
        "hourly": log_view.build_hourly(()),
        "reasons": [],
        "apis": [],
        "sources": [],
        "detail": [],
        "recent": None,
        "cursor": None,
        "elapsed_ms": elapsed_ms,
        "cached": False,
    }


def _summary_of(outcome: log_query.QueryOutcome) -> dict[str, Any]:
    total = log_view.as_int(outcome.scalar("total", 0))
    error_cnt = log_view.as_int(outcome.scalar("error_cnt", 0))
    warn_cnt = log_view.as_int(outcome.scalar("warn_cnt", 0))
    return {
        "total": total,
        "error_cnt": error_cnt,
        "warn_cnt": warn_cnt,
        "error_sources": log_view.as_int(outcome.scalar("error_sources", 0)),
        "rate": log_view.format_rate(log_view.error_rate(error_cnt, total)),
    }


def _default_cursor(gen_day: int) -> tuple[str, int]:
    """首页的游标：`(次日零点, 2^62)`——等价于"从现在往前取最新的一页"。"""
    day = date(int(gen_day) // 10000, int(gen_day) % 10000 // 100, int(gen_day) % 100)
    next_day = day + timedelta(days=1)
    return f"{next_day.isoformat()} 00:00:00.000", _CURSOR_MAX_ID


def _resolve_cursor(gen_day: int, after_time: str, after_id: str) -> tuple[str, int]:
    """校验用户带来的游标；**任一不合法就退回首页游标**（不报错、不 500）。"""
    fallback = _default_cursor(gen_day)
    if not _CURSOR_TIME_RE.match(after_time or ""):
        return fallback
    try:
        identifier = int(after_id)
    except (TypeError, ValueError):
        return fallback
    if identifier <= 0:
        return fallback
    return after_time, identifier


def collect(
    project: Any,
    row: DbInstance,
    *,
    gen_day: int,
    level: str,
    tenant_id: int,
    keyword: str = "",
    source: str = "",
    from_time: str = "",
    to_time: str = "",
    after_time: str = "",
    after_id: str = "",
    limit: int = DETAIL_LIMIT,
) -> dict[str, Any]:
    """取一屏数据。**任何异常都折成状态，不抛**——路由层因此不会因为 Doris 抖动而 500。

    查询顺序：概览 → 应用分布 → 趋势 / 原因 / 失败 API → 明细 →（空态时）近 7 天分布。
    概览必须最先：它决定"要不要查明细"（当天一条日志都没有时，明细查询纯属浪费）。

    应用 / 日内时间段两个筛选走 `log_query` 的**静态过滤段**：参数恒在、条件恒有——
    时间段由 `log_view.day_time_bounds` 换成全天边界（`from_time/to_time` 缺省值），
    应用空串在 SQL 里常量折叠为真，两条路径都不需要第二份 SQL。
    """
    core, reason = _core_instance(row, project.slug)
    if core is None:
        return _empty_payload(STATE_FAILED, reason)

    try:
        pool = log_query.pool_for(core)
    except Exception as exc:  # noqa: BLE001 —— 建池失败（例如参数不支持）也不能 500
        _logger.warning("日志监控：创建连接池失败（项目 %s）：%s", project.slug, exc)
        return _empty_payload(STATE_FAILED, "数据源连接池初始化失败，请稍后重试")

    elapsed = 0
    cached = True
    bound_from, bound_to = log_view.day_time_bounds(gen_day, from_time, to_time)
    base = {
        "gen_day": gen_day,
        "tenant_id": tenant_id,
        "source": source,
        "from_time": bound_from,
        "to_time": bound_to,
    }

    summary = log_query.fetch("log.summary", pool=pool, params=base)
    elapsed += summary.elapsed_ms
    cached = cached and summary.cached
    if summary.state == "busy":
        return _empty_payload(STATE_BUSY, summary.reason or "当前查询繁忙，请稍后重试")
    if not summary.ok:
        return _empty_payload(STATE_FAILED, summary.reason or "数据暂不可用，请稍后重试")

    stats = _summary_of(summary)

    # 应用（SOURCE）分布：应用筛选下拉的数据源。刻意不带 level / source 过滤——
    # 筛选生效后下拉仍要稳定列出当天全部应用，用户才能换选别的。
    # 它是筛选辅助不是内容分区：查询失败只让下拉少候选，不上 warnings（明细有降级提示兜底）。
    sources = log_query.fetch(
        "log.sources",
        pool=pool,
        params={"gen_day": gen_day, "tenant_id": tenant_id, "limit": SOURCES_LIMIT},
    )
    elapsed += sources.elapsed_ms
    cached = cached and sources.cached
    source_rows = (
        [
            {"source": str(item.get("source") or "").strip(), "cnt": log_view.as_int(item.get("cnt"), 0)}
            for item in sources.rows
            if str(item.get("source") or "").strip()
        ]
        if sources.ok
        else []
    )

    # 空态：查"近 N 天"只为给一句可操作的提示（实测 115ms、8/34 分区）。
    if stats["total"] == 0:
        today = date(gen_day // 10000, gen_day % 10000 // 100, gen_day % 100)
        recent = log_query.fetch(
            "log.recent",
            pool=pool,
            params={
                "from_day": log_view.today_gen_day(today - timedelta(days=log_view.RECENT_DAYS - 1)),
                "to_day": gen_day,
                "tenant_id": tenant_id,
                "source": source,
                "limit": log_view.RECENT_DAYS,
            },
        )
        elapsed += recent.elapsed_ms
        payload = _empty_payload(STATE_EMPTY, elapsed_ms=elapsed)
        payload["summary"] = stats
        payload["sources"] = source_rows
        payload["recent"] = (
            log_view.recent_hint(recent.rows, gen_day=gen_day) if recent.ok else None
        )
        return payload

    header = {**base, "level": level}
    warnings: list[str] = []

    hourly = log_query.fetch("log.hourly", pool=pool, params=header)
    reasons = log_query.fetch("log.reasons", pool=pool, params={**header, "limit": TOP_N})
    apis = log_query.fetch("log.apis", pool=pool, params={**header, "limit": TOP_N})
    for label, outcome in (("错误趋势", hourly), ("原因归类", reasons), ("失败 API", apis)):
        elapsed += outcome.elapsed_ms
        cached = cached and outcome.cached
        if not outcome.ok:
            warnings.append(f"{label}：{outcome.reason or '数据暂不可用'}")

    cursor_time, cursor_id = _resolve_cursor(gen_day, after_time, after_id)
    detail_params = {
        **header,
        "cursor_time": cursor_time,
        "cursor_id": cursor_id,
        "limit": max(1, min(int(limit), log_query.DETAIL_LIMIT)),
        "brief": BRIEF_CHARS,
    }
    if keyword:
        detail_params["keyword"] = keyword
        detail = log_query.fetch("log.search", pool=pool, params=detail_params)
    else:
        detail = log_query.fetch("log.detail", pool=pool, params=detail_params)
    elapsed += detail.elapsed_ms
    cached = cached and detail.cached
    if not detail.ok:
        warnings.append(f"错误明细：{detail.reason or '数据暂不可用'}")

    return {
        "state": STATE_OK,
        "reason": "",
        "source": "live",
        "warnings": warnings,
        "summary": stats,
        # 概览确实有数据、但查的是 WARN 级别时，趋势/原因/明细都会是空的——这不是故障，
        # `has_data` 让模板能区分"这个级别本来没有"与"查询失败"。
        "hourly": log_view.build_hourly(hourly.rows if hourly.ok else ()),
        "reasons": log_view.build_reasons(
            reasons.rows if reasons.ok else (), total=stats["error_cnt"]
        ),
        "apis": log_view.build_apis(apis.rows if apis.ok else (), total=stats["error_cnt"]),
        "sources": source_rows,
        "detail": log_view.build_detail(detail.rows if detail.ok else ()),
        "recent": None,
        "cursor": log_view.next_cursor(detail.rows) if detail.ok else None,
        "elapsed_ms": elapsed,
        "cached": cached,
    }


def _sum_or_none(values: list[Any]) -> Any:
    """跳过 None 求和；**全为 None 时返回 None**——"部分可得"不是"全部可得"，更不是 0。"""
    present = [v for v in values if v is not None]
    return sum(present) if present else None


def _snapshot_payload(
    scope: Scope, conn: sqlite3.Connection, project_slug: str, gen_day: int
) -> dict[str, Any] | None:
    """首屏快照通道：读 `log_error_snapshot`（本轮巡检落库），**不碰 Doris**。

    返回 None = 当天没有快照（调用方退回 not_loaded）。与实时通道同一套视图装配
    （`build_reasons` / `error_rate`），KPI 键逐字一致——"快照与实时数值一致"是
    结构保证：两边的数据本来就出自同一条 SQL（`log_view.LOG_SUMMARY_SQL`）。

    多实例聚合：KPI 跨实例求和（跳过不可得的实例）；原因 Top 取错误数最多的那个
    实例的快照（原因模板带实例上下文，跨实例合并会把 `<N>` 归一化的行串味）。
    """
    rows = log_snapshot.latest_for_day(scope, project_slug, str(gen_day), conn=conn)
    if not rows:
        return None

    total = _sum_or_none([row["total_count"] for row in rows])
    error_cnt = _sum_or_none([row["error_count"] for row in rows])
    warn_cnt = _sum_or_none([row["warn_count"] for row in rows])
    error_sources = _sum_or_none([row["affected_apps"] for row in rows])

    if total is None and error_cnt is None:
        # 快照存在但计数字段全不可得（该轮采集失败）：不算 ok 也不算 empty。
        # not_loaded 的文案 + 「载入实时数据」按钮正合适——用户有明确的后路。
        return _empty_payload(
            STATE_NOT_LOADED,
            "当天的巡检快照存在，但日志摘要不可得（最近一轮采集失败）。"
            "点「载入实时数据」直接查 Doris。",
        )

    best = max(
        rows,
        key=lambda row: row["error_count"] if row["error_count"] is not None else -1,
    )
    # 快照原因行的键是 count，build_reasons 吃的是 cnt——这里只改键名，不改口径。
    reason_rows = [
        {
            "reason": item.get("reason") or "",
            "cnt": item.get("count", 0),
            "first_seen": item.get("first_seen") or "",
            "last_seen": item.get("last_seen") or "",
            "sample_source": item.get("sample_source") or "",
        }
        for item in best["reasons"]
    ]
    collected_at = max(row["collected_at"] for row in rows)

    return {
        "state": STATE_OK,
        "reason": "",
        "source": "snapshot",
        "warnings": [],
        "summary": {
            "total": total,
            "error_cnt": error_cnt,
            "warn_cnt": warn_cnt,
            "error_sources": error_sources,
            "rate": log_view.format_rate(log_view.error_rate(error_cnt, total)),
        },
        "hourly": log_view.build_hourly(()),
        "reasons": log_view.build_reasons(reason_rows, total=error_cnt),
        # 快照通道没有 API / 明细 / 游标——模板按 source 隐藏这三块，提示走实时。
        "apis": [],
        "sources": [],
        "detail": [],
        "recent": None,
        "cursor": None,
        "elapsed_ms": 0,
        "cached": True,
        "collected_at": collected_at,
        "instances": len(rows),
    }


# ---------------------------------------------------------------- 页面


@router.get("/projects/{project_id}/logs", dependencies=_REQUIRE_VIEW)
def logs_page(
    request: Request,
    project_id: str,
    instance: str = Query("", description="Doris 实例 id（留空 = 第一个已启用实例）"),
    day: str = Query("", description="YYYY-MM-DD（留空 = 今天；越界自动夹紧）"),
    level: str = Query(log_view.DEFAULT_LEVEL, description="ERROR / WARN"),
    tenant: int = Query(DEFAULT_TENANT_ID, description="租户 id"),
    source: str = Query("", description="应用 SOURCE（留空 = 全部应用；候选来自 log.sources）"),
    from_time: str = Query("", description="日内起始 HH:MM[:SS]（留空 = 当天 00:00:00）"),
    to_time: str = Query("", description="日内结束 HH:MM[:SS]（留空 = 次日 00:00:00）"),
    keyword: str = Query("", description="关键词（走倒排索引，空 = 不过滤）"),
    live: str = Query("", description="=1 时真正查询 Doris；首屏不查"),
    auto: str = Query("", description="自动刷新秒数 30 / 60（仅 live=1 时生效）"),
    after_time: str = Query("", description="keyset 游标：上一页最后一行的 GEN_TIME"),
    after_id: str = Query("", description="keyset 游标：上一页最后一行的 ID"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """日志监控页面。

    所有筛选项都是**枚举或受限标量**（日期 → 分区日整数、level → 闭集、tenant/limit → int、
    时间段 → `parse_hhmm` 合法才保留、source → 截断的普通文本），没有任何一个是 SQL 片段；
    日期越界会被 `log_view.parse_gen_day` 夹到 `[今天-30, 今天]`，所以"手改 URL 扫 34 个
    分区"这条路不存在。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    rows = _doris_instances(scope, conn, project.slug)
    selected = _pick_instance(rows, instance)
    gen_day = log_view.parse_gen_day(day or None)
    level_value = level if level in log_view.LEVELS else log_view.DEFAULT_LEVEL
    tenant_value = tenant if tenant > 0 else DEFAULT_TENANT_ID
    keyword_value = (keyword or "").strip()[:60]
    source_value = (source or "").strip()[:SOURCE_MAX_CHARS]
    # 时间段只接受 parse_hhmm 能解析的形态，非法一律当"没填"（回退全天边界，不报错）。
    from_time_value = (from_time or "").strip() if log_view.parse_hhmm(from_time) else ""
    to_time_value = (to_time or "").strip() if log_view.parse_hhmm(to_time) else ""
    loaded = live == "1"
    auto_value = auto if auto in ("30", "60") else ""

    if selected is None:
        payload = _empty_payload(
            STATE_NO_INSTANCE,
            "本项目还没有启用的 Doris 实例——日志表在 Doris 上，请先到「数据库巡检」添加一个。",
        )
    elif not loaded:
        # 首屏快照通道（2026-11-13）：默认读本轮巡检落库的 `log_error_snapshot`，
        # 一条 Doris 查询都不发。**口径门**：快照按"默认租户 + ERROR 原因 + 全天 + 全部应用"
        # 采集，用户把任一条件筛成别的值时快照对不上口径，退回 not_loaded——
        # 宁可让用户点一次按钮，也不给错口径的数字。
        snapshot_usable = (
            tenant_value == config.DB_LOG_ERROR_TENANT_ID
            and level_value == log_view.DEFAULT_LEVEL
            and not source_value
            and not from_time_value
            and not to_time_value
        )
        payload = None
        if snapshot_usable:
            payload = _snapshot_payload(scope, conn, project.slug, gen_day)
        if payload is None:
            payload = _empty_payload(
                STATE_NOT_LOADED,
                "当天还没有可用的日志快照"
                + ("" if snapshot_usable else "（当前筛选与快照口径不符）")
                + "。点「载入实时数据」按当前条件直接查 Doris（单进程下实时查询只应由用户触发）。",
            )
    else:
        payload = collect(
            project,
            selected,
            gen_day=gen_day,
            level=level_value,
            tenant_id=tenant_value,
            keyword=keyword_value,
            source=source_value,
            from_time=from_time_value,
            to_time=to_time_value,
            after_time=after_time,
            after_id=after_id,
        )

    return render(
        request,
        "logs.html",
        project=project,
        instances=_instance_options(rows),
        selected_instance=selected.id if selected else "",
        day_value=log_view.gen_day_to_date(gen_day),
        day_options=log_view.date_options(selected=day or None),
        level=level_value,
        levels=log_view.LEVELS,
        tenant=tenant_value,
        keyword=keyword_value,
        source=source_value,
        from_time=from_time_value,
        to_time=to_time_value,
        sources=payload["sources"],
        live=loaded,
        auto=auto_value,
        payload=payload,
        # 站内链接的两块拼图：`base_url` 由模板补 `context_path`，`base_query` 已 urlencode。
        # 不在模板里手拼查询串——关键词里一个 `&` 就能把链接拆坏，而模板层没有转义工具。
        base_path=f"/projects/{project.slug}/logs",
        base_query=_base_query(
            instance=selected.id if selected else "",
            day=log_view.gen_day_to_date(gen_day),
            level=level_value,
            tenant=tenant_value,
            keyword=keyword_value,
            source=source_value,
            from_time=from_time_value,
            to_time=to_time_value,
        ),
    )


def _base_query(
    *,
    instance: str,
    day: str,
    level: str,
    tenant: int,
    keyword: str,
    source: str = "",
    from_time: str = "",
    to_time: str = "",
) -> str:
    """筛选条件的查询串（不含 `live` / `auto` / 游标——那三个由链接各自追加）。"""
    from urllib.parse import urlencode

    params = {"instance": instance, "day": day, "level": level, "tenant": str(tenant)}
    if keyword:
        params["keyword"] = keyword
    if source:
        params["source"] = source
    if from_time:
        params["from_time"] = from_time
    if to_time:
        params["to_time"] = to_time
    return urlencode({key: value for key, value in params.items() if value})


# ---------------------------------------------------------------- JSON

#: 查询串里的非法游标不算错误，所以 JSON 也不返回 4xx。


@router.get("/projects/{project_id}/logs/live", dependencies=_REQUIRE_VIEW)
def logs_live(
    project_id: str,
    instance: str = Query(""),
    day: str = Query(""),
    level: str = Query(log_view.DEFAULT_LEVEL),
    tenant: int = Query(DEFAULT_TENANT_ID),
    source: str = Query(""),
    from_time: str = Query(""),
    to_time: str = Query(""),
    keyword: str = Query(""),
    after_time: str = Query(""),
    after_id: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """实时数据 JSON（给页面 XHR / 后续快照通道对比用）。

    只读 GET、无副作用，所以**不走 CSRF**（与 `routes_slow_sql` 的 JSON 端点一致）。
    项目不存在/越权 → 404 纯文本（JSON 接口不该回 HTML 页）；其余情况一律 200，
    失败原因放在 `reason` 里——调用方据 `state` 分支，不看状态码。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return PlainTextResponse("项目不存在或无权访问", status_code=404)

    rows = _doris_instances(scope, conn, project.slug)
    selected = _pick_instance(rows, instance)
    if selected is None:
        payload = _empty_payload(
            STATE_NO_INSTANCE, "本项目还没有启用的 Doris 实例"
        )
    else:
        gen_day = log_view.parse_gen_day(day or None)
        payload = collect(
            project,
            selected,
            gen_day=gen_day,
            level=level if level in log_view.LEVELS else log_view.DEFAULT_LEVEL,
            tenant_id=tenant if tenant > 0 else DEFAULT_TENANT_ID,
            keyword=(keyword or "").strip()[:60],
            source=(source or "").strip()[:SOURCE_MAX_CHARS],
            from_time=(from_time or "").strip() if log_view.parse_hhmm(from_time) else "",
            to_time=(to_time or "").strip() if log_view.parse_hhmm(to_time) else "",
            after_time=after_time,
            after_id=after_id,
        )
    payload = {
        **payload,
        "project": project.slug,
        "instance": selected.id if selected else "",
        "gen_day": log_view.parse_gen_day(day or None),
    }
    return JSONResponse(payload)
