# iims_server/core/slow_sql_view.py
"""慢 SQL 展示模型：日报 HTML 与 Web 页**唯一共享**的装配层（纯函数，不碰 DB / 网络）。

设计要点（为什么不是"共享一份 Jinja2 macro"）：

- **必须不分叉的是逻辑**：分档阈值、趋势涨跌算法、``0 → 「-」`` 语义、TopN 拆分口径 —— 这些单源。
- **markup 本来就该不同**：日报要自包含离线（内联 CSS、无 JS 依赖），Web 页有布局/筛选/分页。
- 共享 markup 会逼两端迁就最低公分母；共享模型不会。

依赖只允许标准库 + ``iims_server.core`` 内部（AGENTS.md §2 第 1 条）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from .config import (
    DB_SLOW_SQL_SPIKE_MIN_DELTA,
    DB_SLOW_SQL_SPIKE_RATIO,
    DB_SLOW_SQL_TOP_N,
)
from .slow_sql_format import (
    UNKNOWN_TEXT,
    format_count,
    format_first_seen,
    format_millis,
    format_rows,
)
from .slow_sql_thresholds import (
    KIND_FINE,
    KIND_NOTICE,
    KIND_SEVERE,
    KIND_UNKNOWN,
    slow_query_tier,
)

__all__ = ["build_slow_sql_view", "trend_key", "spike_count"]

#: 「首次 → 最近」合并列的连接符。
_SEEN_ARROW = " → "
#: 「首次 → 最近」列用短格式（月-日 时:分），不再带年份。
_SEEN_FMT = "%m-%d %H:%M"


def _trend_key(entry) -> str:
    """趋势查表的键。

    优先显式 ``digest``：Web 侧列表展示的是**截断模板**（``sql_template``，≤200 字），
    而趋势表是按**完整 SQL**（``sql_digest``）建的——两者在长 SQL 上不是同一个字符串，
    拿截断文本去查会恒查不到（趋势全变「首次出现」）。
    回退 ``sql_template``：报告侧的 ``SlowSqlEntry`` 没有 ``digest`` 属性，且它本来就
    以完整模板为键，行为与改动前一致。
    """
    digest = getattr(entry, "digest", None)
    if digest:
        return digest
    return getattr(entry, "sql_template", "") or ""


def _trend_of(entry, trend_map: Mapping[str, Any] | None) -> dict[str, Any]:
    """趋势：与上轮同 digest 的 max_ms 比涨跌，并做跨轮次数突增判定。

    无历史 / 上轮值不可用 → ``new``；``prev_max_ms <= 0`` 视为不可比（不许拿 0 当分母）。

    跨轮突增（2026-11-10 起）：本轮 ``count`` 相对上轮 ``prev_count`` 达到
    ``DB_SLOW_SQL_SPIKE_RATIO`` 倍**且**绝对增量 ≥ ``DB_SLOW_SQL_SPIKE_MIN_DELTA`` 条时
    置 ``spike=True``——只影响两端展示文案（日报 / Web 趋势列各加一段突增说明），
    不改 verdict、不写 warnings（对齐 AGENTS §4.1「突增只写展示指标与 messages」）。
    与 Doris 的按天口径（``DB_DORIS_SLOW_SQL_SPIKE_*``）语义不同：那是审计日志按天分区
    算「最近一日 vs 此前日均」，这里是轮次间对比，二者不通用、不横比。
    """
    count = int(entry.count or 0)
    empty = {
        "status": "new",
        "delta_pct": None,
        "prev_max_ms": None,
        "prev_count": None,
        "count": count,
        "spike": False,
    }
    if not trend_map:
        return empty
    bucket = trend_map.get(_trend_key(entry)) or {}
    prev = bucket.get("prev_max_ms")
    try:
        prev_value = float(prev) if prev is not None else 0.0
    except (TypeError, ValueError):
        prev_value = 0.0
    if prev_value <= 0:
        return empty

    current = float(entry.max_ms or 0.0)
    delta = (current - prev_value) / prev_value * 100.0
    if delta > 0:
        status = "up"
    elif delta < 0:
        status = "down"
    else:
        status = "same"

    prev_count = bucket.get("prev_count")
    try:
        prev_count = int(prev_count) if prev_count is not None else 0
    except (TypeError, ValueError):
        prev_count = 0
    spike = bool(
        prev_count > 0
        and count > prev_count
        and count >= prev_count * DB_SLOW_SQL_SPIKE_RATIO
        and count - prev_count >= DB_SLOW_SQL_SPIKE_MIN_DELTA
    )
    return {
        "status": status,
        "delta_pct": delta,
        "prev_max_ms": prev_value,
        "prev_count": prev_count if prev_count > 0 else None,
        "count": count,
        "spike": spike,
    }


def trend_key(entry) -> str:
    """暴露给告警侧构建 trend_map：与展示层**同一个键**，避免两处口径漂移。"""
    return _trend_key(entry)


def spike_count(entries, trend_map: Mapping[str, Any] | None) -> int:
    """统计命中跨轮突增的 digest 条数（告警侧唯一入口）。

    判定仍走 :func:`_trend_of`（R / Δ 的唯一实现在这里），本函数**只计数**，
    不重写倍数与增量逻辑（2026-12-08 三维告警设计 §3.2）。无趋势表返回 0。
    """
    if not trend_map:
        return 0
    return sum(1 for entry in entries if _trend_of(entry, trend_map)["spike"])


def _merged_rows_text(entry) -> str:
    """「扫描 / 返回」合并列；两者都不可得时退化成单个「-」而不是「- / -」。"""
    examined = format_rows(entry.rows_examined)
    sent = format_rows(entry.rows_sent)
    if examined == UNKNOWN_TEXT and sent == UNKNOWN_TEXT:
        return UNKNOWN_TEXT
    return f"{examined} / {sent}"


def _as_datetime(value):
    """把 ``datetime`` 或 ISO 文本统一成 ``datetime``；认不出返回 ``None``。

    必要性：报告侧拿到的 ``SlowSqlEntry.first_seen`` 是 ``datetime``，而 Web 侧来自
    ``slow_sql_history`` 表的是 **ISO 文本**。``format_first_seen`` 只吃 ``datetime``
    （对字符串会 ``TypeError`` → 显示「-」），所以这里必须先归一，
    否则 Web 的「首次 → 最近」列会**恒为「-」**。
    """
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _merged_seen_text(entry) -> str:
    """「首次 → 最近」合并列；两端都不可得时显示单个「-」。"""
    first = format_first_seen(_as_datetime(entry.first_seen), fmt=_SEEN_FMT)
    last = format_first_seen(_as_datetime(entry.last_seen), fmt=_SEEN_FMT)
    if first == UNKNOWN_TEXT and last == UNKNOWN_TEXT:
        return UNKNOWN_TEXT
    return f"{first}{_SEEN_ARROW}{last}"


def _attribute_of(entry) -> list[str]:
    """把 SlowSqlEntry 的归因证据字段喂给规则化归因模块；结构化无关，失败不抛。"""
    from .slow_sql_attribution import attribute_entry

    return attribute_entry(
        {
            "sql_template": getattr(entry, "sql_template", "") or "",
            "rows_examined": getattr(entry, "rows_examined", 0),
            "rows_sent": getattr(entry, "rows_sent", 0),
            "no_index_used": getattr(entry, "no_index_used", None),
            "no_good_index_used": getattr(entry, "no_good_index_used", None),
            "select_scan": getattr(entry, "select_scan", None),
            "sort_rows": getattr(entry, "sort_rows", None),
            "tmp_disk_tables": getattr(entry, "tmp_disk_tables", None),
        }
    )


def _to_row(entry, trend_map: Mapping[str, Any] | None) -> dict[str, Any]:
    """一条 ``SlowSqlEntry`` → 展示行（数值与格式化文本都给，两端各取所需）。

    ``sql_short`` = 列表里显示的（可截断），``sql_full`` = ``title`` / 折叠里的全文。
    Web 侧两者不同（展示截断版、悬浮看全文）；报告侧没给 ``sql_full``，两者相同（原行为）。
    """
    return {
        "sql_short": entry.sql_template,
        "sql_full": getattr(entry, "sql_full", None) or entry.sql_template,
        "schema": entry.schema or UNKNOWN_TEXT,
        "tier": slow_query_tier(entry.max_ms),
        "max_ms": float(entry.max_ms or 0.0),
        "avg_ms": float(entry.avg_ms or 0.0),
        "count": int(entry.count or 0),
        "max_text": format_millis(entry.max_ms),
        "avg_text": format_millis(entry.avg_ms),
        "count_text": format_count(entry.count),
        "rows_text": _merged_rows_text(entry),
        "seen_text": _merged_seen_text(entry),
        "trend": _trend_of(entry, trend_map),
        # 归因（2026-11-19）：从 SlowSqlEntry 的字段取，缺字段按不可得降级
        "attributions": _attribute_of(entry),
    }


def build_slow_sql_view(
    entries: Iterable[Any],
    trend_map: Mapping[str, Any] | None = None,
    *,
    top_n: int = DB_SLOW_SQL_TOP_N,
) -> dict[str, Any]:
    """把慢 SQL 列表装配成两端共用的展示模型。

    Args:
        entries: ``SlowSqlEntry`` 可迭代对象（可带 ``instance_id`` / ``instance_name`` 属性）。
        trend_map: ``{sql_template: {"prev_max_ms": float, "prev_count": int}}``；
            ``prev_count`` 缺省则不判跨轮突增；整表缺省则趋势一律 ``new``。
        top_n: 展开条数上限；默认**复用采集常量** ``DB_SLOW_SQL_TOP_N``（=10），不引入新数字。

    Returns:
        ``{"summary", "top_n", "rest", "total"}``；行按 ``max_ms`` 降序。
    """
    rows = [_to_row(entry, trend_map) for entry in entries]
    # 把 instance 身份带上（汇总页跳详情页 + 「实例」列要用）
    for row, entry in zip(rows, entries):
        row["instance_id"] = getattr(entry, "instance_id", None)
        row["instance_name"] = getattr(entry, "instance_name", "") or ""
    rows.sort(key=lambda r: r["max_ms"], reverse=True)

    by_tier = {KIND_SEVERE: 0, KIND_NOTICE: 0, KIND_FINE: 0, KIND_UNKNOWN: 0}
    for row in rows:
        by_tier[row["tier"]] = by_tier.get(row["tier"], 0) + 1

    summary = {
        "severe": by_tier[KIND_SEVERE],
        "notice": by_tier[KIND_NOTICE],
        "fine": by_tier[KIND_FINE],
        "unknown": by_tier[KIND_UNKNOWN],
        "total": len(rows),
        "worst_ms": max((r["max_ms"] for r in rows), default=0.0),
        "total_count": sum(r["count"] for r in rows),
    }

    limit = max(0, int(top_n))
    return {
        "summary": summary,
        "top_n": rows[:limit],
        "rest": rows[limit:],
        "total": len(rows),
    }