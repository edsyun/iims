# iims_server/web/routes_slow_sql.py
"""慢 SQL 监控路由（S+）：项目级汇总 + 单实例历史明细 + **实时审计**。

两条通道，数据源不同，页面上用页签分开：

| 页签 | 数据源 | 时效 | 口径 |
| --- | --- | --- | --- |
| 历史采集（`/slow-sql`） | SQLite `slow_sql_history` | 按巡检轮次落库 | 每轮 Top N，跨轮用窗口增量 |
| 实时审计（`/slow-sql/audit`） | Doris `__internal_schema.audit_log` | 当前这一刻 | 窗口内全部 `query_time >= 阈值` 的语句 |

**为什么不合并**：历史通道回答"这一轮巡检看到了什么"（有轮次、有对比），实时通道回答
"现在谁在拖库"（有完整语句、有客户端 IP）。前者的 `sql_digest` 在生产实测**全为空串**，
合并会让"按模板分组"直接退化成两行；后者的量级（近 7 天 132 条 / 扫描 57 亿行）也不适合
每轮巡检都落库。

RBAC：所有路由走 ``VIEW_REPORTS`` 能力校验。
CSRF：HTML 页面路由走 ``check_csrf``（有 cookie 会话）；
      JSON API 不走（无 cookie 会话，GET 请求无 CSRF 风险）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import PlainTextResponse

from iims_server.core import slow_audit_view

from .. import log_query, rbac
from ..dao import projects as projects_dao
from ..dao import instances as instances_dao
from ..dao.scope import Scope
from ..models import User
from . import deps
from .doris_target import core_instance, doris_instances, instance_options, pick_instance
from .rendering import render
from iims_server.core.slow_sql_view import build_slow_sql_view

__all__ = ["router"]

router = APIRouter()

#: 项目作用域页面用得上
_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

_logger = logging.getLogger(__name__)

#: 趋势查询的"够旧"下界（秒）。**只有无状态 GET 才需要**：
#: 详情/汇总页不知道"当前轮"是哪个 ``run_id``，刚跑完一轮就刷新会把本轮自己当成上轮。
#: 1 小时是经验值——足够躲开"刷新即看"，又不至于误排除日常调度（每天一轮远超 1 小时）。
#: 报告路径（``executor.collect_trend_for_report``）**不传**这个值：它手里有精确的
#: ``run_id``，靠 ``exclude_run_id`` 排除即可，用时间猜会误伤 1 小时内的相邻两轮。
_TREND_MIN_AGE_SECONDS = 3600


@router.get("/projects/{project_id}/slow-sql", dependencies=_REQUIRE_VIEW)
def slow_sql_page(
    request: Request,
    project_id: str,
    instance: str | None = Query(None, description="按实例 uuid 过滤（留空 = 全部）"),
    range_: str = Query("30d", alias="range", description="7d / 30d / all"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """项目级汇总页面（支持「实例」与「时间范围」两个筛选器）。"""
    from ..dao.slow_sql_history import (
        list_by_instance,
        list_by_project,
        trend_for_digest,
    )

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 侧栏/筛选器的实例清单：**必须显式传**，模板的 `{% for inst in instances %}`
    # 对未定义变量会静默渲染成空（Jinja2 不报错），下拉里只剩"全部"。
    instances = instances_dao.list_for_project(scope, conn, project_id)

    # 时间范围 → since。`all` 用一个早于任何数据的时刻（DAO 的 since=None 会退回 30 天，
    # 那不是"全部"）。取值按**闭集**判断，绝不把用户输入拼进查询。
    range_value = range_ if range_ in ("7d", "30d", "all") else "30d"
    if range_value == "all":
        since = "1970-01-01T00:00:00"
    else:
        days = 7 if range_value == "7d" else 30
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")

    # 选了实例就走**单实例**查询：跨实例折叠会把"某实例的累计"与别的实例混在一起，
    # 再按最慢那条挑实例名，出来的行既不是整项目的也不是该实例的。
    selected_instance = None
    if instance:
        try:
            uuid.UUID(instance)
        except ValueError:
            selected_instance = None  # 非法 uuid ⇒ 忽略该筛选，不 500
        else:
            selected_instance = instance

    if selected_instance:
        data = list_by_instance(scope, project_id, selected_instance, since=since, conn=conn)
    else:
        data = list_by_project(scope, project_id, since=since, conn=conn)

    # 趋势：键是 sql_digest。无状态 GET 不知道本轮 run_id，靠时间下限躲开"刷新即看"。
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        item_instance = item.get("instance_id")
        if not digest or not item_instance or digest in trend_map:
            continue
        found = trend_for_digest(
            scope,
            digest,
            project_id,
            item_instance,
            min_age_seconds=_TREND_MIN_AGE_SECONDS,
            conn=conn,
        )
        if found:
            trend_map[digest] = found

    view = build_slow_sql_view(
        [_view_input(i) for i in data["items"]], trend_map
    )
    return render(
        request,
        "slow_sql.html",
        project=project,
        projects=projects,
        data=data,
        view=view,
        instances=instances,
        selected_instance=selected_instance,
        range_value=range_value,
    )


def _view_input(item: dict):
    """``list_by_project`` 的一行 → ``build_slow_sql_view`` 读的对象。

    ``slow_sql_view`` 读属性：``sql_template / schema / count / avg_ms / max_ms /
    rows_examined / rows_sent / first_seen / last_seen / instance_id / instance_name``。
    这里逐字段显式映射（含 ``window_*`` 优先），**不改 ``slow_sql_view`` 去迁就 DAO 命名**。

    ``count`` / ``rows_examined`` / ``rows_sent`` 三个都必须优先取 ``window_*``：
    它们是 DAO 算好的**窗口内增量**（不是跨轮相加，也不该退回单轮原值）。
    合并列渲染的是"扫描 / 返回"，若扫描取窗口值、返回取单轮，同一格会混两种口径。

    ``digest`` 是**趋势查表键**（完整 SQL），``sql_template`` 是**展示文本**
    （DAO 已截断到 200 字）。两者必须分开传：拿截断文本去查按完整 SQL 建的
    趋势表会恒查不到，长 SQL 的「首次出现」会永远不消失。
    """
    from types import SimpleNamespace

    digest = item.get("sql_digest") or ""
    sql_template = item.get("sql_template") or digest
    return SimpleNamespace(
        sql_template=sql_template,
        sql_full=digest or sql_template,
        digest=digest,
        schema=item.get("schema_name") or "",
        count=item.get("window_count", item.get("count", 0)),
        avg_ms=item.get("avg_ms", 0.0),
        max_ms=item.get("max_ms", 0.0),
        rows_examined=item.get("window_rows_examined", item.get("rows_examined", 0)),
        rows_sent=item.get("window_rows_sent", item.get("rows_sent", 0)),
        first_seen=item.get("first_seen"),
        last_seen=item.get("last_seen"),
        instance_id=item.get("instance_id"),
        instance_name=item.get("instance_name", ""),
    )


@router.get("/projects/{project_id}/slow-sql.json", dependencies=_REQUIRE_VIEW)
def slow_sql_json(
    project_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """项目级汇总 JSON API。"""
    from ..dao.slow_sql_history import list_by_project

    return list_by_project(
        scope, project_id, since=since, page=page, page_size=page_size, conn=conn
    )


@router.get("/projects/{project_id}/slow-sql/report", dependencies=_REQUIRE_VIEW)
def slow_sql_special_report(
    request: Request,
    project_id: str,
    range_: str = Query("30d", alias="range", description="7d / 30d / all"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """导出项目级慢 SQL 专项报告（自包含 HTML，可离线打开 / 转发）。

    **注册顺序承重**：本路由必须排在 ``/slow-sql/{instance_id}`` 之前，
    否则 ``report`` 会被当成实例 UUID 吞掉并落到 404。
    """
    from ..dao.slow_sql_history import list_by_project
    from ..reporter.slow_sql_special import render_special_report

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 与汇总页同一套闭集判断；绝不把用户输入拼进 SQL（DAO 只接 since 时间戳）
    range_value = range_ if range_ in ("7d", "30d", "all") else "30d"
    if range_value == "all":
        since, label = "1970-01-01T00:00:00", "全部"
    else:
        days = 7 if range_value == "7d" else 30
        since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
        label = f"最近 {days} 天"

    # 导出要全量：先取 total 再按 total 取一页，避免 JSON API 的 page_size<=200 限制
    head = list_by_project(scope, project_id, since=since, page=1, page_size=1, conn=conn)
    total = head["total"]
    items = head["items"] if total <= 1 else list_by_project(
        scope, project_id, since=since, page=1, page_size=total, conn=conn
    )["items"]

    html = render_special_report(
        project_name=project.name,
        project_slug=project.slug,
        items=items,
        range_label=label,
    )
    filename = f"slow-sql-{project.slug}-{datetime.now():%Y%m%d}.html"
    return Response(
        content=html,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


# ---------------------------------------------------------------- AI 建议（2026-11-19）


@router.get("/projects/{project_id}/slow-sql/ai-status", dependencies=_REQUIRE_VIEW)
def slow_sql_ai_status(
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> dict[str, Any]:
    """AI 建议的配置状态（不含任何凭据）——供诊断 / 页面提示。"""
    from ..llm import ai_advice_status

    return ai_advice_status(conn, project_id)


@router.get("/projects/{project_id}/slow-sql/ai-advice", dependencies=_REQUIRE_VIEW)
def slow_sql_ai_advice(
    project_id: str,
    digest: str = Query("", description="按 sql_digest 过滤；空则返回全部"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> dict[str, Any]:
    """读取已生成的 AI 建议（只读 GET；未配置 / 无数据均返回空列表，不报错）。"""
    from ..dao import ai_advice as advice_dao

    if digest:
        items = advice_dao.list_for_project(project_id, digest, conn=conn)
    else:
        # 最近一轮有建议就返回该轮；否则空。避免无 digest 时拉全表。
        items = []
        row = conn.execute(
            "SELECT run_id FROM ai_slow_sql_advice WHERE scope = ? "
            "ORDER BY id DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        if row is not None:
            items = advice_dao.list_for_run(project_id, row["run_id"], conn=conn)
    return {"items": items, "count": len(items)}


# ---------------------------------------------------------------- 实时审计

#: 与日志页同一套状态词。**「拿不到」绝不显示 0**——审计没开、连不上、真没数据，
#: 三者在页面上必须长得不一样，否则运维会把"连不上"读成"系统很健康"。
STATE_NOT_LOADED = "not_loaded"
STATE_NO_INSTANCE = "no_instance"
STATE_AUDIT_OFF = "audit_off"
STATE_OK = "ok"
STATE_EMPTY = "empty"
STATE_FAILED = "failed"
STATE_BUSY = "busy"

#: 明细一页行数。`log_query._norm_params` 会把 `limit` 再夹到 200 以内（双保险）。
AUDIT_DETAIL_LIMIT = 50

#: 审计语句出库截断长度。
AUDIT_BRIEF_CHARS = 400

#: 游标时间只接受 `YYYY-MM-DD HH:MM:SS[.mmm]`。它是**用户可控字符串**，会进 SQL 参数；
#: 参数化本身已防注入，这里拦的是"乱传导致 Doris 报 `Illegal DATE format`"——那会显示成
#: "数据暂不可用"，反而把真实原因盖住。
_AUDIT_CURSOR_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(\.\d{1,6})?$")


def _audit_cursor(after_time: str, window: dict[str, Any]) -> str:
    """游标校验：合法就用，不合法退回窗口上界（= 第一页）。

    **不报错**：`after_time` 是 URL 参数，用户手改或书签过期都很正常；回退比给一个
    "数据暂不可用"更合理——那个文案会让人以为库出问题了。
    """
    return after_time if _AUDIT_CURSOR_RE.match(after_time or "") else window["to_time"]


def _audit_payload(
    state: str,
    reason: str,
    window: dict[str, Any],
    *,
    elapsed_ms: int = 0,
    cached: bool = False,
) -> dict[str, Any]:
    """统一形状的载荷。

    形状必须与成功时**逐键一致**：页面与 JSON 共用，少一个键模板会静默渲染成空
    （Jinja2 对未定义变量不报错），看起来像"这一块没数据"而不是"这里漏了字段"。

    `trend` 即使没数据也按窗口铺满，否则模板里的柱状图会从"7 根空柱"变成"0 根柱"，
    两种空态长得不一样，读者会以为是渲染坏了。
    """
    return {
        "state": state,
        "reason": reason,
        "warnings": [],
        "summary": None,
        "top": [],
        "trend": slow_audit_view.build_trend((), window),
        "detail": [],
        "cursor": None,
        "elapsed_ms": elapsed_ms,
        "cached": cached,
    }


def collect_audit(
    project: Any,
    row: Any,
    *,
    window: dict[str, Any],
    min_ms: int,
    after_time: str = "",
    limit: int = AUDIT_DETAIL_LIMIT,
) -> dict[str, Any]:
    """取一屏实时审计数据。**任何异常都折成状态，不抛**——路由因此不会因 Doris 抖动而 500。

    查询顺序：审计开关 → 概览 → 模板 Top / 按天分布 → 明细。
    开关必须最先：没开就不该再发 4 条注定"空但不代表健康"的查询。
    """
    core, reason = core_instance(row, project.slug)
    if core is None:
        return _audit_payload(STATE_FAILED, reason, window)

    try:
        pool = log_query.pool_for(core)
    except Exception as exc:  # noqa: BLE001 —— 建池失败（如参数不支持）也不能 500
        _logger.warning("慢 SQL 实时审计：创建连接池失败（项目 %s）：%s", project.slug, exc)
        return _audit_payload(STATE_FAILED, "数据源连接池初始化失败，请稍后重试", window)

    # 三态：True / False / **None（未知）**。None 不能当 False——"连不上"与"没开审计"
    # 是两句完全不同的话，说错了会让人去翻 Doris 配置。
    enabled = log_query.audit_enabled(pool)
    if enabled is False:
        return _audit_payload(
            STATE_AUDIT_OFF,
            "审计日志未开启：Doris 的 audit plugin 没启用，这里查不到任何慢 SQL。"
            "请在 FE 配置里打开 `enable_audit_plugin` 后重新载入。",
            window,
        )

    base = {
        "min_ms": min_ms,
        "from_time": window["from_time"],
        "to_time": window["to_time"],
    }
    elapsed = 0
    cached = True

    summary = log_query.fetch("slow.summary", pool=pool, params=base)
    elapsed += summary.elapsed_ms
    cached = cached and summary.cached
    if summary.state == "busy":
        return _audit_payload(STATE_BUSY, summary.reason or "当前查询繁忙，请稍后重试", window)
    if not summary.ok:
        return _audit_payload(
            STATE_FAILED, summary.reason or "数据暂不可用，请稍后重试", window
        )

    stats = slow_audit_view.build_summary(summary.rows[0] if summary.rows else None)
    if stats["total"] == 0:
        # 查询成功且确实 0 条 ⇒ 这里的 0 是**真值**，与 failed 的「—」不是一回事。
        payload = _audit_payload(STATE_EMPTY, "", window, elapsed_ms=elapsed, cached=cached)
        payload["summary"] = stats
        return payload

    top = log_query.fetch(
        "slow.top", pool=pool, params={**base, "limit": slow_audit_view.TOP_N}
    )
    trend = log_query.fetch("slow.trend", pool=pool, params=base)
    warnings: list[str] = []
    for label, outcome in (("模板 Top", top), ("按天分布", trend)):
        elapsed += outcome.elapsed_ms
        cached = cached and outcome.cached
        if not outcome.ok:
            warnings.append(f"{label}：{outcome.reason or '数据暂不可用'}")

    cursor_time = _audit_cursor(after_time, window)
    detail = log_query.fetch(
        "slow.detail",
        pool=pool,
        params={
            **base,
            "cursor_time": cursor_time,
            "limit": max(1, min(int(limit), log_query.DETAIL_LIMIT)),
            "brief": AUDIT_BRIEF_CHARS,
        },
    )
    elapsed += detail.elapsed_ms
    cached = cached and detail.cached
    if not detail.ok:
        warnings.append(f"慢 SQL 明细：{detail.reason or '数据暂不可用'}")

    return {
        "state": STATE_OK,
        "reason": "",
        "warnings": warnings,
        "summary": stats,
        "top": slow_audit_view.build_top(top.rows if top.ok else (), total=stats["total"]),
        "trend": slow_audit_view.build_trend(trend.rows if trend.ok else (), window),
        "detail": slow_audit_view.build_detail(detail.rows if detail.ok else ()),
        "cursor": slow_audit_view.next_cursor(detail.rows) if detail.ok else None,
        "elapsed_ms": elapsed,
        "cached": cached,
    }


def _audit_page_state(
    project_id: str,
    *,
    instance: str,
    range_: str,
    min_ms: str,
    live: str,
    after_time: str,
    conn: sqlite3.Connection,
    scope: Scope,
) -> Any:
    """页面与 JSON 共用的取数入口：解析参数 → 决定状态 → 取数。

    两处共用是为了让 ``/slow-sql/audit`` 与 ``/slow-sql/audit.json`` 的**状态判定完全一致**
    ——分别实现的话，JSON 说 `ok`、页面说 `empty` 这类偏差迟早会出现。
    """
    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return None

    rows = doris_instances(scope, conn, project_id)
    selected = pick_instance(rows, instance)
    window = slow_audit_view.range_window(range_)
    threshold = slow_audit_view.parse_min_ms(min_ms)

    if selected is None:
        payload = _audit_payload(
            STATE_NO_INSTANCE,
            "项目里还没有启用的 Doris 实例，审计日志只存在于 Doris，无法查询。",
            window,
        )
    elif live != "1":
        payload = _audit_payload(
            STATE_NOT_LOADED,
            "尚未载入：首屏不查询生产库（单进程会把全站拖慢），点「载入实时数据」才发一次请求。",
            window,
        )
    else:
        payload = collect_audit(
            project, selected, window=window, min_ms=threshold, after_time=after_time
        )

    return {
        "project": project,
        "projects": projects,
        "instances": instance_options(rows),
        "selected_instance": selected.id if selected else "",
        "window": window,
        "range_options": [
            {"value": key, "label": label, "selected": key == window["range"]}
            for key, (_days, label) in slow_audit_view.RANGES.items()
        ],
        "min_ms": threshold,
        "live": live == "1",
        "after_time": after_time,
        "payload": payload,
    }


@router.get("/projects/{project_id}/slow-sql/audit", dependencies=_REQUIRE_VIEW)
def slow_sql_audit_page(
    request: Request,
    project_id: str,
    instance: str = Query("", description="Doris 实例 id（留空 = 第一个已启用实例）"),
    range_: str = Query("today", alias="range", description="today / 7d / 30d"),
    min_ms: str = Query("", description="慢 SQL 阈值（毫秒，默认 1000，夹紧到 100~60000）"),
    live: str = Query("", description="=1 时真正查询 Doris；首屏不查"),
    after_time: str = Query("", description="keyset 游标：上一页最后一行的 time"),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """实时审计页面（Doris `__internal_schema.audit_log`）。

    **路由注册顺序承重**：本路由与 `audit.json` 都必须排在 `/slow-sql/{instance_id}`
    之前，否则 `audit` 会被当成实例 UUID 吞掉（UUID 校验不过 → 404）。
    """
    state = _audit_page_state(
        project_id,
        instance=instance,
        range_=range_,
        min_ms=min_ms,
        live=live,
        after_time=after_time,
        conn=conn,
        scope=scope,
    )
    if state is None:
        # `render()` 不收 status 参数（多传会静默变成模板上下文），必须像
        # `routes_logs._not_found` 一样显式置 response.status_code，否则 404 会以 200 出门。
        response = render(request, "404.html")
        response.status_code = 404
        return response

    project = state["project"]
    base_path = f"/projects/{project.slug}/slow-sql/audit"
    filters = {
        "instance": state["selected_instance"],
        "range": state["window"]["range"],
        "min_ms": state["min_ms"],
    }
    keep_url = f"{base_path}?{urlencode({**filters, 'live': '1'})}"
    cursor = state["payload"].get("cursor")
    next_url = (
        f"{base_path}?{urlencode({**filters, 'live': '1', 'after_time': cursor})}"
        if cursor
        else None
    )
    return render(
        request,
        "slow_sql_audit.html",
        **state,
        base_path=base_path,
        keep_url=keep_url,
        next_url=next_url,
    )


@router.get("/projects/{project_id}/slow-sql/audit.json", dependencies=_REQUIRE_VIEW)
def slow_sql_audit_json(
    request: Request,
    project_id: str,
    instance: str = Query(""),
    range_: str = Query("today", alias="range"),
    min_ms: str = Query(""),
    live: str = Query(""),
    after_time: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """实时审计 JSON（与页面同一套状态判定，便于脚本/告警取数）。

    不带 `live=1` 时返回 `not_loaded`，**不会**顺手查一次库——"看一眼接口"不该有副作用。
    """
    state = _audit_page_state(
        project_id,
        instance=instance,
        range_=range_,
        min_ms=min_ms,
        live=live,
        after_time=after_time,
        conn=conn,
        scope=scope,
    )
    if state is None:
        # 与 `/logs/live` 同款：JSON 接口不该回 HTML 页，状态码要真 404。
        return PlainTextResponse("项目不存在或无权访问", status_code=404)
    return {
        **state["payload"],
        "range": state["window"]["range"],
        "from_time": state["window"]["from_time"],
        "to_time": state["window"]["to_time"],
        "min_ms": state["min_ms"],
        "instance_id": state["selected_instance"],
    }


# ⚠️ 路由顺序承重：`.json` 明细路由必须写在动态段 `{instance_id}` **之前**——
# Starlette 的 `{instance_id}` 匹配任何非 `/` 字符（含点号），页面路由在前会把
# `{uuid}.json` 整段吞成 instance_id 渲染成 HTML（本模块 docstring 的 audit/audit.json
# 同一条坑的第二次出现，2026-11-22 修复；离线用例 test_slow_sql_detail_json_with_project
# 钉住 JSON 形状）。


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}.json", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_json(
    project_id: str,
    instance_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    since: str | None = Query(None),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict[str, Any]:
    """单实例历史明细 JSON API。"""
    from ..dao.slow_sql_history import list_by_instance

    # 验证 instance_id 是合法的 uuid（与 db_instance.id 同型）
    try:
        uuid.UUID(instance_id)
    except ValueError:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail="instance_id 必须是合法的 uuid")

    return list_by_instance(
        scope, project_id, instance_id,
        since=since, page=page, page_size=page_size, conn=conn,
    )


@router.get(
    "/projects/{project_id}/slow-sql/{instance_id}", dependencies=_REQUIRE_VIEW
)
def slow_sql_detail_page(
    request: Request,
    project_id: str,
    instance_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> Any:
    """单实例历史明细页面。"""
    from ..dao.slow_sql_history import list_by_instance, trend_for_digest

    projects = projects_dao.list_visible(scope, conn=conn)
    project = next((p for p in projects if p.slug == project_id), None)
    if not project:
        return render(request, "404.html", status=404)

    # 验证 instance_id 是合法的 uuid（与 db_instance.id 同型）
    try:
        uuid.UUID(instance_id)
    except ValueError:
        return render(request, "404.html", status=404)

    # 获取实例列表（用于侧边栏选择器）
    instances = instances_dao.list_for_project(scope, conn, project_id)

    data = list_by_instance(scope, project_id, instance_id, conn=conn)

    # 单实例趋势：键是 sql_template
    trend_map: dict[str, dict] = {}
    for item in data["items"]:
        digest = item.get("sql_digest") or ""
        if not digest or digest in trend_map:
            continue
        found = trend_for_digest(
            scope,
            digest,
            project_id,
            instance_id,
            min_age_seconds=_TREND_MIN_AGE_SECONDS,
            conn=conn,
        )
        if found:
            trend_map[digest] = found

    view = build_slow_sql_view(
        [_view_input(i) for i in data["items"]], trend_map
    )
    return render(
        request,
        "slow_sql_detail.html",
        project=project,
        projects=projects,
        instances=instances,
        selected_instance_id=instance_id,
        data=data,
        view=view,
    )
