# iims_server/core/slow_audit_view.py
"""慢 SQL **实时审计**页的展示装配（纯函数、无 IO、不 import 驱动）。

数据源是 Doris 的 ``__internal_schema.audit_log``（不是 SQLite 里那份调度采集的历史）。
两者的差别决定了本模块的几个设计：

## 1. 时间用「自然日」，不用滑动窗口

`audit_log` 只有 `time`，没有 `GEN_DAY`。滑动窗口（"此刻往前 24 小时"）看起来更准，
但会把 `to_time` 写进缓存 key——它每毫秒都在变，于是 **TTL 300s 的缓存永不命中**，
每次刷新都是 3 条 60~100ms 的查询。

所以窗口按自然日对齐：`to_time` = 明天 00:00:00（开区间上界），`from_time` = 今天-(N-1) 的
00:00:00。同一天内 key 完全稳定，缓存真正生效；代价是"最近 5 分钟"要等到明天才进
「今天」这个桶——但"今天"本身就是运维问的问题，不是缺陷。

## 2. 「拿不到」不等于 0

审计插件没开 → 页面上一个数字都不许出现（显示 0 会被读成"系统很健康"）。
本模块只负责把**真实行**变成视图；"没开 / 连不上 / 查询繁忙"由路由层用 state 表达，
两者不要混在一起——混了就会在模板里出现"审计未开启 · 共 0 条"这种自相矛盾的句子。

## 3. 语句模板要脱敏

慢 SQL 的 `stmt` 里常带字面量（`where id_card='110...'`、`token='...'`）。
`build_top` / `build_detail` 一律先过 `log_view.mask_sensitive`，与日志页同一套规则，
顺序也同一套（Bearer 必须早于键值替换，否则令牌会原样残留）。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping

from iims_server.core import log_view

__all__ = [
    "RANGES",
    "DEFAULT_RANGE",
    "MAX_RANGE_DAYS",
    "DEFAULT_MIN_MS",
    "MIN_MS_FLOOR",
    "MIN_MS_CEIL",
    "TOP_N",
    "parse_range",
    "range_window",
    "parse_min_ms",
    "build_summary",
    "build_top",
    "build_trend",
    "build_detail",
    "next_cursor",
    "format_rows",
]

#: 支持的窗口（闭集）。**不接受任意天数**：`from_time` 会进 SQL 参数，取值越多越难解释
#: "为什么这个人能查到 300 天"。
RANGES: dict[str, tuple[int, str]] = {
    "today": (1, "今天"),
    "7d": (7, "近 7 天"),
    "30d": (30, "近 30 天"),
}
DEFAULT_RANGE = "today"
MAX_RANGE_DAYS = max(days for days, _ in RANGES.values())

#: 慢 SQL 判定阈值（毫秒）。默认 1000 = 与 Doris `query_time` 的常用口径一致。
DEFAULT_MIN_MS = 1000
#: 下限 100ms：再低会把正常的毫秒级元数据查询全扫进来，一条 30 天的审计能返回几十万条。
MIN_MS_FLOOR = 100
#: 上限 60s：`audit_log` 里真出现 > 60s 的通常是被 kill 掉或连接超时的残留，阈值再高只是少看。
MIN_MS_CEIL = 60_000

#: Top 模板条数。
TOP_N = 10

#: 明细里语句出库截断长度（与 `log_query` 的 `BRIEF_CHARS` 对齐，双保险）。
BRIEF_CHARS = 400

#: 模板展示宽度。仓库里 `slow_sql_view` 用的是 200 字 + 前端折叠；实时页没做折叠交互，
#: 所以按 120 字截断，够看出是哪条 SQL，又不至于撑破表格。
TEMPLATE_CHARS = 120

_WS_RE = re.compile(r"\s+")


# ---------------------------------------------------------------- 入参


def parse_range(value: str | None) -> str:
    """把用户传的 `range` 归一成闭集里的值；不认识就回默认，**不报错**。

    参数化能防注入，但防不了"乱传导致 Doris 报 `Illegal DATE format`"——那会在页面上
    显示成"数据暂不可用"，反而把真正的原因盖住。所以入口先收窄。
    """
    if value in RANGES:
        return value  # type: ignore[return-value]
    return DEFAULT_RANGE


def range_window(range_key: str, today: date | None = None) -> dict[str, Any]:
    """窗口 → Doris 查询要的 `from_time` / `to_time` 与展示文案。

    `to_time` 是**开区间上界**（明天 00:00:00），SQL 里写的是 `time < %(to_time)s`。
    这样"今天"包含此刻之前的所有行，而不会把明天 00:00:00 整点那条算进来。
    """
    days, label = RANGES[parse_range(range_key)]
    end_day = today or date.today()
    start_day = end_day - timedelta(days=days - 1)
    return {
        "range": parse_range(range_key),
        "days": days,
        "label": label,
        "from_day": start_day,
        "to_day": end_day,
        "from_time": f"{start_day.isoformat()} 00:00:00",
        "to_time": f"{(end_day + timedelta(days=1)).isoformat()} 00:00:00",
    }


def parse_min_ms(value: Any) -> int:
    """慢 SQL 阈值：非数字回默认，越界夹紧到 `[100, 60000]`。

    夹紧而不是拒绝：用户手改 URL 想看一眼"200ms 以上"是合理诉求，夹到 100ms 就够用；
    但放行 1ms 会让查询量涨两个数量级，把单 worker 卡死。
    """
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_MIN_MS
    return max(MIN_MS_FLOOR, min(number, MIN_MS_CEIL))


# ---------------------------------------------------------------- 格式化


def format_rows(value: Any) -> str:
    """行数 → 中文可读文本（亿 / 万）。审计口径里这个数常是十亿级，原样打印没人读。"""
    try:
        number = float(log_view.as_int(value, 0))
    except (TypeError, ValueError):
        return "—"
    if number >= 1e8:
        return f"{number / 1e8:.2f} 亿"
    if number >= 1e4:
        return f"{number / 1e4:.1f} 万"
    return f"{int(number):,}"


def _first_line(text: Any) -> str:
    """压掉换行与连续空白，只留一行——SQL 模板进 `<td>` 前必须是一行。"""
    return _WS_RE.sub(" ", str(text or "")).strip()


def _to_text(value: Any) -> str:
    """`datetime` / `date` → 文本；其余原样转字符串。

    页面与 JSON 接口共用同一份数据，所以这里就折成文本（与 `log_view.build_detail`
    同一条理由：`json.dumps` 遇到 `datetime` 会直接抛 `TypeError`）。
    """
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


# ---------------------------------------------------------------- 装配


def build_summary(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """概览一行 → 视图。空行（`None`）也返回**形状一致**的字典。

    形状必须逐键一致：页面与 JSON 共用，少一个键模板会静默渲染成空（Jinja2 不报错），
    看起来像"这一块没数据"，而不是"这里漏了字段"。
    """
    row = row or {}
    return {
        "total": log_view.as_int(row.get("total"), 0),
        "max_ms": log_view.as_float(row.get("max_ms"), 0.0),
        "avg_ms": log_view.as_float(row.get("avg_ms"), 0.0),
        "scan_rows": log_view.as_int(row.get("scan_rows"), 0),
        "scan_text": format_rows(row.get("scan_rows")),
        "dbs": log_view.as_int(row.get("dbs"), 0),
        "clients": log_view.as_int(row.get("clients"), 0),
    }


def build_top(rows: Iterable[Mapping[str, Any]], total: int = 0) -> list[dict[str, Any]]:
    """模板 Top N → 视图。

    `share` 的分母是**窗口内全部慢 SQL 条数**（`total`），不是 Top N 之和：
    取后者的话前 10 条永远加起来 100%，看不出"长尾还有多少"。

    `total <= 0` 时 `share` 为 `None` —— 那是"不知道"，不是 0%。
    """
    out: list[dict[str, Any]] = []
    denominator = max(0, int(total or 0))
    for row in rows:
        count = log_view.as_int(row.get("exec_count"), 0)
        template = _first_line(row.get("sql_template"))
        masked = log_view.mask_sensitive(template)
        # `share` 是**比例**（0.10），展示时再乘 100。
        # 不要顺手用 `log_view.format_rate`：那个函数接的是**百分数**（`error_rate` 已乘过 100），
        # 传比例进去会渲染成 "0.10%"，比不显示更误导。
        ratio = (count / denominator) if denominator else None
        out.append(
            {
                "group_key": str(row.get("group_key") or ""),
                "db": str(row.get("db") or ""),
                "template": masked,
                "template_short": masked[:TEMPLATE_CHARS],
                "exec_count": count,
                "share": ratio,
                "share_text": "—" if ratio is None else f"{ratio * 100:.2f}%",
                "max_ms": log_view.as_float(row.get("max_ms"), 0.0),
                "avg_ms": log_view.as_float(row.get("avg_ms"), 0.0),
                "scan_rows": log_view.as_int(row.get("scan_rows"), 0),
                "scan_text": format_rows(row.get("scan_rows")),
                "client_ip": str(row.get("client_ip") or ""),
                "first_seen": _to_text(row.get("first_seen")),
                "last_seen": _to_text(row.get("last_seen")),
            }
        )
    return out


def build_trend(
    rows: Iterable[Mapping[str, Any]], window: Mapping[str, Any]
) -> dict[str, Any]:
    """按天分布 → 补零后的柱子序列。

    **补零是必须的**：`GROUP BY day` 只返回有数据的天，直接画柱子会让"某天一条都没有"
    和"某天紧邻着"看起来一样宽——中间的空档消失了。用窗口内的完整日期轴渲染，
    稀疏的尖峰才看得出来。
    """
    start: date = window["from_day"]
    end: date = window["to_day"]
    counts: dict[date, int] = {}
    for row in rows:
        raw = row.get("day")
        if isinstance(raw, datetime):
            day = raw.date()
        elif isinstance(raw, date):
            day = raw
        else:
            try:
                day = datetime.strptime(str(raw)[:10], "%Y-%m-%d").date()
            except (TypeError, ValueError):
                continue
        counts[day] = counts.get(day, 0) + log_view.as_int(row.get("cnt"), 0)

    days: list[date] = []
    cursor = start
    while cursor <= end:
        days.append(cursor)
        cursor += timedelta(days=1)

    peak = max((counts.get(day, 0) for day in days), default=0)
    bars = [
        {
            "day": day.isoformat(),
            "label": f"{day.month}/{day.day}",
            "count": counts.get(day, 0),
            "height": round((counts.get(day, 0) / peak) * 100) if peak else 0,
        }
        for day in days
    ]
    return {"bars": bars, "peak": peak, "peak_day": _peak_day(bars), "total": sum(b["count"] for b in bars)}


def _peak_day(bars: list[dict[str, Any]]) -> str:
    """峰值那天的 `M/D`；全 0 时回空串（模板据此不显示"峰值"）。"""
    if not bars:
        return ""
    best = max(bars, key=lambda item: item["count"])
    return best["label"] if best["count"] else ""


def build_detail(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """明细分页的一页 → 视图。语句先脱敏再截断（顺序不能反）。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        stmt = log_view.mask_sensitive(_first_line(row.get("stmt_brief")))
        out.append(
            {
                "time": _to_text(row.get("time")),
                "query_ms": log_view.as_float(row.get("query_time"), 0.0),
                "db": str(row.get("db") or ""),
                "user": str(row.get("user") or ""),
                "client_ip": str(row.get("client_ip") or ""),
                "stmt": stmt[:BRIEF_CHARS],
            }
        )
    return out


def next_cursor(rows: Iterable[Mapping[str, Any]]) -> str | None:
    """下一页游标 = 本页最后一行的 `time`。

    `audit_log` **没有自增 ID**，只能拿 `time` 做游标。同一毫秒可能有多条，跨页会重复
    ——允许重复、不允许丢：用户问的是"有没有这一条"，不是"它是否只出现一次"。

    微秒**要保留**：`DATETIME` 精度到微秒，截成整秒会把同一秒内的其余行全部丢掉
    （那是"丢"，不是"重复"，与上面接受的那点代价性质相反）。
    """
    last = None
    for row in rows:
        last = row.get("time")
    if last is None:
        return None
    if isinstance(last, datetime):
        if last.microsecond:
            return last.strftime("%Y-%m-%d %H:%M:%S.%f")
        return last.strftime("%Y-%m-%d %H:%M:%S")
    text = _to_text(last)
    return text or None
