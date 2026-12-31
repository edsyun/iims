# iims_server/core/log_view.py
"""日志监控的**展示模型装配**（纯函数，无 IO、不 import 服务端）。

为什么单独一层而不是在路由里拼、在模板里算：

1. **口径单源**。错误率、占比、峰值、是否"业务噪音"这些判断写在模板里就没法单测，
   而它们恰恰是最容易被两个页面（服务端页 / 将来导出的 HTML 报告）写出两套的地方。
2. **JSON 安全**。Doris 通过 PyMySQL 返回的 `GEN_TIME` 是 `datetime` 对象，
   直接塞进 `JSONResponse` 会抛 `TypeError`。这一层统一折成文本，页面与 JSON 接口
   拿到的就是同一份数据。
3. **可测**。全部是"给定输入行 → 给定输出结构"，用例不需要库、不需要模板。

约定：**拿不到 ≠ 0**。`error_rate(None, 0)` 返回 `None`，模板渲染成「—」；
`0` 只在确实数出 0 时出现（`AGENTS.md §4.3`）。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "LEVELS",
    "DEFAULT_LEVEL",
    "MAX_LOOKBACK_DAYS",
    "RECENT_DAYS",
    "as_int",
    "as_float",
    "today_gen_day",
    "parse_gen_day",
    "parse_day_text",
    "parse_hhmm",
    "day_time_bounds",
    "gen_day_to_date",
    "date_options",
    "error_rate",
    "format_rate",
    "build_hourly",
    "build_reasons",
    "is_business_noise",
    "build_apis",
    "mask_sensitive",
    "build_detail",
    "next_cursor",
    "recent_hint",
    "LOG_SUMMARY_SQL",
    "LOG_REASONS_TOP_SQL",
]

#: 页面允许查看的级别。`INFO` 不进页面（一天 80 万条，看它没有意义），
#: `FATAL` 在当前数据里不存在——真出现了也归到 ERROR 口径之外，先不猜。
LEVELS: tuple[str, ...] = ("ERROR", "WARN")
DEFAULT_LEVEL = "ERROR"

#: 可回看的天数上限。与 `log_record` 的分区保留期无关，纯粹是"页面别让人翻到半年以前"。
MAX_LOOKBACK_DAYS = 30

#: 空态提示看几天（"近 7 天有 N 条"）。与 `MAX_LOOKBACK_DAYS` 分开：提示用 7 天足够，
#: 扫 7 个分区 ≈ 100ms（实测 `partitions=8/34`、115ms）。
RECENT_DAYS = 7


# ---------------------------------------------------------------- 共享 SQL
#
# 这两条 SQL 是**快照采集与实时查询的口径单源**：`iims_server/log_query.py` 注册它们
# （走 guard / 缓存），巡检采集器（`iims_server/core/db_checkers.py`）直接用同一文本跑。
# 放在 core 是因为依赖方向只允许 server → core，采集器在 core 里够不到 server 层。
# **改口径只能改这里**——改出两份，页面上"快照说 3 个、实时说 652 个"就是 bug。

#: 当天概览（总数 / ERROR / WARN / 出错来源数）。快照通道的 KPI 与实时页同源。
LOG_SUMMARY_SQL = """
SELECT COUNT(*) AS total,
       SUM(IF(LOG_LEVEL = 'ERROR', 1, 0)) AS error_cnt,
       SUM(IF(LOG_LEVEL = 'WARN', 1, 0)) AS warn_cnt,
       COUNT(DISTINCT IF(LOG_LEVEL = 'ERROR', SOURCE, NULL)) AS error_sources
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s
"""

#: 错误原因 Top N：正文先归一化（UUID → `<UUID>`、数字 → `<N>`、空白压缩）再分组。
#: 顺序不能换：先消 UUID 再消数字，否则 UUID 会被拆成一堆 `<N>`。
#: 注意正则必须**双反斜杠 + raw 字符串**——单反斜杠会被 Python 静默折叠成 `\\s+` → `s+`，
#: `System` 会变成 `Sy tem`（实测踩过：数据被无声改写，无任何报错）。
LOG_REASONS_TOP_SQL = r"""
SELECT LEFT(REGEXP_REPLACE(REGEXP_REPLACE(REGEXP_REPLACE(CONTENT, '[0-9a-f]{32}', '<UUID>'),
       '[0-9]+', '<N>'), '\\s+', ' '), 120) AS reason,
       COUNT(*) AS cnt,
       MIN(GEN_TIME) AS first_seen,
       MAX(GEN_TIME) AS last_seen,
       MIN(SOURCE) AS sample_source
FROM log_record
WHERE GEN_DAY = %(gen_day)s AND TENANT_ID = %(tenant_id)s AND LOG_LEVEL = %(level)s
GROUP BY reason
ORDER BY cnt DESC
LIMIT %(limit)s
"""


# ---------------------------------------------------------------- 基础转换


def as_int(value: Any, default: int = 0) -> int:
    """宽松取整：`None` / 空串 / `Decimal` / 字符串数字都能落到 `int`。

    为什么需要：Doris 的 `SUM(IF(...))` 回来是 `Decimal`，`COUNT(*)` 是 `int`，
    而"查询失败"时字段是 `None`。模板里做 `|int` 会把 `None` 变成 0 —— 那正是
    "拿不到冒充 0" 的入口，所以在这一层收口。
    """
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def today_gen_day(today: date | None = None) -> int:
    d = today or date.today()
    return d.year * 10000 + d.month * 100 + d.day


def _parse_day(value: Any) -> date | None:
    """把 `2026-11-13` / `20261113` / `2026/11/13` 解析成 `date`；解析不了返回 `None`。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_gen_day(value: Any, *, today: date | None = None) -> int:
    """任意用户输入 → 合法的 `GEN_DAY`（`YYYYMMDD` 整数）。

    **非法输入回退今天、越界夹到区间内**，不抛错：日期来自查询串，一个手改 URL 的用户
    不该看到 500；而夹紧到 `[今天-30天, 今天]` 保证任何路径下都只碰一个分区
    （`GEN_DAY = ?` 是等值条件，分区裁剪天然成立）。
    """
    base = today or date.today()
    parsed = _parse_day(value)
    if parsed is None or parsed > base:
        parsed = base
    floor = base - timedelta(days=MAX_LOOKBACK_DAYS)
    if parsed < floor:
        parsed = floor
    return parsed.year * 10000 + parsed.month * 100 + parsed.day


def parse_day_text(value: Any, *, today: date | None = None) -> str:
    """同 `parse_gen_day`，但返回 `YYYY-MM-DD`（给 `<input type="date">` 的 value）。"""
    return gen_day_to_date(parse_gen_day(value, today=today))


def gen_day_to_date(gen_day: Any) -> str:
    """`20261113` → `2026-11-13`；无法解析返回空串。"""
    number = as_int(gen_day, 0)
    if number <= 0:
        return ""
    year, rest = divmod(number, 10000)
    month, day = divmod(rest, 100)
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return ""


def parse_hhmm(value: Any) -> time | None:
    """`HH:MM` / `HH:MM:SS` → `datetime.time`；非法返回 None。

    时间段筛选的输入来自 `<input type="time">`（分钟粒度）或手改 URL，两者都要容忍：
    解析不了就当「没填」，绝不把脏值送进 SQL 参数（与 `parse_gen_day` 同一哲学）。
    """
    text = str(value or "").strip()
    for fmt in ("%H:%M", "%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            continue
    return None


def day_time_bounds(gen_day: Any, from_text: Any, to_text: Any) -> tuple[str, str]:
    """日内时间段 → `(from_time, to_time)` 两个 `YYYY-MM-DD HH:MM:SS` 文本。

    SQL 侧是 `GEN_TIME >= %(from_time)s AND GEN_TIME < %(to_time)s` 的**左闭右开**语义：

    - 默认全天：from = 当天 00:00:00、to = 次日 00:00:00（`<` 语义覆盖当天最后一毫秒）；
    - 「到 12:30」按**分钟粒度**含整个 12:30 这一分钟（边界 +60s）；用户显式写了秒
      （`12:30:45`）则只 +1s——输入粒度决定边界步长，别让"到 12:30"漏掉 12:30:30 的日志；
    - `from >= to` 视为误填，回退全天——宁可多查不少查，不给出"0 条"的假象；
    - 「到 23:59」+60s 自然落到次日零点，与默认上界重合，不需要特判。

    `gen_day` 已由 `parse_gen_day` 夹紧为合法分区日；防一手 `gen_day_to_date` 解析失败
    （防御性回退今天），保证返回值永远能安全进 SQL 参数。
    """
    day_text = gen_day_to_date(gen_day) or date.today().isoformat()
    day_date = date.fromisoformat(day_text)
    next_text = (day_date + timedelta(days=1)).isoformat()
    from_bound = f"{day_text} 00:00:00"
    to_bound = f"{next_text} 00:00:00"

    from_time = parse_hhmm(from_text)
    if from_time is not None:
        from_bound = f"{day_text} {from_time.strftime('%H:%M:%S')}"
    to_time = parse_hhmm(to_text)
    if to_time is not None:
        # "HH:MM"（5 字符）按分钟粒度 +60s；"HH:MM:SS" 按秒粒度 +1s。
        step = 1 if len(str(to_text or "").strip()) > 5 else 60
        to_dt = datetime.combine(day_date, to_time) + timedelta(seconds=step)
        to_bound = to_dt.strftime("%Y-%m-%d %H:%M:%S")

    if from_bound >= to_bound:
        return f"{day_text} 00:00:00", f"{next_text} 00:00:00"
    return from_bound, to_bound


def date_options(
    today: date | None = None, *, days: int = RECENT_DAYS, selected: Any = None
) -> list[dict[str, Any]]:
    """日期下拉的选项（最近 `days` 天，倒序）。

    只给"最近 N 天"而不是"所有有分区的日期"：列分区要查 `SHOW PARTITIONS`，
    那是**首屏查生产库**（红线 1 明确禁止）。选到没有数据的一天不会报错——
    页面会显示"当天 0 条 + 近 7 天有 N 条"，这也是空态必须存在的原因之一。
    """
    base = today or date.today()
    lower = max(1, min(int(days), MAX_LOOKBACK_DAYS + 1))
    chosen = parse_gen_day(selected, today=base) if selected else today_gen_day(base)
    options: list[dict[str, Any]] = []
    for offset in range(lower):
        d = base - timedelta(days=offset)
        gen_day = d.year * 10000 + d.month * 100 + d.day
        options.append(
            {
                "value": d.isoformat(),
                "gen_day": gen_day,
                "label": d.strftime("%m-%d"),
                "suffix": "今天" if offset == 0 else "",
                "selected": gen_day == chosen,
            }
        )
    return options


def error_rate(error_cnt: Any, total: Any) -> float | None:
    """错误率（百分比，0~100）。**总数为 0 或不可得时返回 None**，不是 0.0。"""
    total_n = as_int(total, 0)
    if total_n <= 0:
        return None
    return as_int(error_cnt, 0) * 100.0 / total_n


def format_rate(rate: float | None) -> str:
    return "—" if rate is None else f"{rate:.2f}%"


# ---------------------------------------------------------------- 趋势（按小时堆叠）


def build_hourly(
    rows: Iterable[Mapping[str, Any]], *, top_sources: int = 4
) -> dict[str, Any]:
    """`log.hourly` 的行 → 24 根堆叠柱的模型。

    输入行：`{hour_no, SOURCE, cnt}`（一个应用 × 一个小时的计数）。
    输出按**应用**堆叠：取总次数最多的 `top_sources` 个应用，其余合并成「其他」。
    高度是相对最大值的百分比——模板只负责画 `height: X%`，不做任何计算。

    为什么不多堆几层：一条 24 小时 × 十个应用的堆叠柱在 1100px 宽的卡片里每根只有
    40px，颜色超过 4 种就分不清了；Top 4 + 其他足够看出"哪个应用在哪个时段炸了"。
    """
    totals = [0] * 24
    by_source: dict[str, list[int]] = {}
    for row in rows:
        hour = as_int(row.get("hour_no"), -1)
        cnt = as_int(row.get("cnt"), 0)
        if not 0 <= hour < 24 or cnt <= 0:
            continue
        source = str(row.get("SOURCE") or row.get("source") or "未标注")
        totals[hour] += cnt
        by_source.setdefault(source, [0] * 24)[hour] += cnt

    ranked = sorted(by_source.items(), key=lambda kv: (-sum(kv[1]), kv[0]))
    limit = max(1, int(top_sources))
    top = ranked[:limit]
    rest = ranked[limit:]
    rest_hours = [0] * 24
    for _, values in rest:
        for i, cnt in enumerate(values):
            rest_hours[i] += cnt

    legend = [{"name": name, "index": idx + 1} for idx, (name, _) in enumerate(top)]
    if rest:
        legend.append({"name": "其他", "index": min(len(legend) + 1, 5)})

    max_total = max(totals) if totals else 0
    scale = max_total or 1

    hours: list[dict[str, Any]] = []
    for hour in range(24):
        segments: list[dict[str, Any]] = []
        for idx, (name, values) in enumerate(top):
            cnt = values[hour]
            if cnt <= 0:
                continue
            segments.append(
                {
                    "name": name,
                    "index": idx + 1,
                    "cnt": cnt,
                    "height": round(cnt * 100.0 / scale, 1),
                }
            )
        if rest_hours[hour] > 0:
            segments.append(
                {
                    "name": "其他",
                    "index": min(len(top) + 1, 5),
                    "cnt": rest_hours[hour],
                    "height": round(rest_hours[hour] * 100.0 / scale, 1),
                }
            )
        hours.append(
            {
                "hour": hour,
                "label": f"{hour:02d}",
                "total": totals[hour],
                "height": round(totals[hour] * 100.0 / scale, 1),
                "segments": segments,
            }
        )

    peak_hour = max(range(24), key=lambda h: totals[h]) if max_total else None
    return {
        "hours": hours,
        "legend": legend,
        "max_total": max_total,
        "total": sum(totals),
        "peak_hour": peak_hour,
        "peak_label": f"{peak_hour:02d}:00" if peak_hour is not None else "",
        "peak_total": max_total,
        "has_data": max_total > 0,
    }


# ---------------------------------------------------------------- 原因 / API


#: "业务噪音"的**窄口径**关键词：这些是"查不到"而不是"坏了"。
#
# 刻意保持很窄（都是"查询无结果"的说法）：`不存在` 既可能是"表不存在"这种真故障，
# 也可能是"会员不存在"这种正常分支，所以它只打标签、**不减计数**——
# 页面把两类分开显示，判断留给看的人，而不是让代码替他决定"这个错误不重要"。
_NOISE_MARKERS = ("未查到", "未查询到", "查不到", "未找到", "查询不到", "无此记录")


def is_business_noise(text: Any) -> bool:
    """这句话是"查不到"，而不是"坏了"？（只用于打标签）"""
    body = str(text or "")
    return any(marker in body for marker in _NOISE_MARKERS)


def _text(value: Any) -> str:
    """`datetime` → `YYYY-MM-DD HH:MM:SS`；其余原样转字符串（`None` → 空串）。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return str(value)


def build_reasons(
    rows: Iterable[Mapping[str, Any]], *, total: Any = None, limit: int = 0
) -> list[dict[str, Any]]:
    """`log.reasons` 的行 → 原因 Top 列表。

    占比的分母是**当日错误总数**（`total`），不是"返回的这几行之和"——
    前者才是"这一条原因占今天错误的多少"，后者会让人误以为 Top N 覆盖了 100%。
    `total` 缺失时退回行内求和（此时页面会标注占比口径为 Top N 内部）。
    """
    items = [row for row in rows]
    if limit > 0:
        items = items[:limit]
    counts = [as_int(row.get("cnt"), 0) for row in items]
    denominator = as_int(total, 0) or sum(counts)
    out: list[dict[str, Any]] = []
    for row, cnt in zip(items, counts):
        reason = str(row.get("reason") or "").strip()
        share = (cnt * 100.0 / denominator) if denominator > 0 else 0.0
        out.append(
            {
                "reason": reason,
                "cnt": cnt,
                "share": round(share, 1),
                "share_text": f"{share:.1f}%",
                "source": str(row.get("sample_source") or row.get("SOURCE") or ""),
                "first_seen": _text(row.get("first_seen")),
                "last_seen": _text(row.get("last_seen")),
                "noise": is_business_noise(reason),
            }
        )
    return out


def build_apis(
    rows: Iterable[Mapping[str, Any]], *, total: Any = None, limit: int = 0
) -> list[dict[str, Any]]:
    """`log.apis` 的行 → 失败 API Top 列表（丢掉正则没抽到路径的空行）。"""
    items = [row for row in rows if str(row.get("api") or "").strip()]
    if limit > 0:
        items = items[:limit]
    counts = [as_int(row.get("cnt"), 0) for row in items]
    denominator = as_int(total, 0) or sum(counts)
    return [
        {
            "api": str(row.get("api") or "").strip(),
            "cnt": cnt,
            "share_text": f"{cnt * 100.0 / denominator:.1f}%" if denominator > 0 else "—",
        }
        for row, cnt in zip(items, counts)
    ]


# ---------------------------------------------------------------- 脱敏 / 明细


#: 11 位手机号：保留前 3 后 4。
_MOBILE_RE = re.compile(r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)")
#: 18 位身份证：保留前 6 后 4。
_IDCARD_RE = re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)")
#: `token=xxxx` / `password: xxxx` 这类键值对：值整体打码（保留首字符便于确认"有值"）。
#:
#: ⚠️ **不含 `authorization`**：它的值是 `Bearer <令牌>` 两个词，按"键值对"打码只会把
#: `Bearer` 变成 `B***`，后面的令牌原样留在页面上——实测过这个漏洞，令牌照旧可读。
#: 它交给下面的 `_BEARER_RE` 专门处理。
_SECRET_RE = re.compile(
    r"(?i)\b(token|password|passwd|pwd|secret|access[_-]?key|sessionid|session_id)"
    r"(\s*[=:]\s*|\s+)"
    r"([A-Za-z0-9._\-]{6,})"
)
#: `token='xxxx'` / `password: "xxxx"` 这类**带引号**的键值对。
#:
#: 为什么单开一条：上面那条的值字符集不含引号，所以 `where token='abcdef'` 根本匹配不上
#: ——而慢 SQL 原文恰恰全是这种 SQL 字面量形态（`where id_card='...'`、`password='...'`）。
#: 日志正文里也常见 `password: "xxx"`。故值允许被单/双引号包裹，引号保留、值打码。
_SECRET_QUOTED_RE = re.compile(
    r"(?i)\b(token|password|passwd|pwd|secret|access[_-]?key|sessionid|session_id)"
    r"(\s*[=:]\s*)"
    r"(['\"])([^'\"\s]{4,})\3"
)
#: Bearer / Basic 认证头（`Authorization: Bearer <令牌>` 与裸 `Bearer <令牌>` 都覆盖）。
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+([A-Za-z0-9._\-+/=]{8,})")

#: 部署写入前的附加规则。十六进制摘要保持可读，PEM 边界也要单独识别。
_DEPLOY_KEY_RE = re.compile(
    r"""(?i)\b(?:api[_-]?key|token|password|passwd|pwd|secret|access[_-]?key|"""
    r"""private[_-]?key|session_?id|kubeconfig)["']?\s*[:=]\s*"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}\]]+)"""
)
_DEPLOY_URL_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@]+@")
_DEPLOY_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)-----.*?"
    r"-----END [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)-----", re.DOTALL
)
_DEPLOY_PEM_BOUNDARY_RE = re.compile(r"-----(?:BEGIN|END) [A-Z0-9 ]*(?:PRIVATE KEY|CERTIFICATE)-----")
_DEPLOY_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])")
_HEX_RE = re.compile(r"[a-fA-F0-9]+")


def _deployment_secrets(body: str) -> str:
    body = _DEPLOY_PEM_RE.sub("***", body)
    body = _DEPLOY_PEM_BOUNDARY_RE.sub("***", body)
    body = _DEPLOY_URL_RE.sub(r"\1***@", body)
    body = _BEARER_RE.sub(lambda match: f"{match[1]} ***", body)
    body = _DEPLOY_KEY_RE.sub("***", body)
    body = _SECRET_RE.sub("***", body)
    body = _SECRET_QUOTED_RE.sub("***", body)
    return _DEPLOY_BASE64_RE.sub(
        lambda match: match[0] if _HEX_RE.fullmatch(match[0]) else "***", body
    )


def has_deployment_secret(text: str) -> bool:
    """模板、产物和实参与部署日志共享凭据特征。"""
    return _deployment_secrets(text) != text


def mask_sensitive(text: Any, *, deployment: bool = False) -> str:
    """日志正文出库后的**展示脱敏**（手机号 / 身份证 / 口令类键值 / 认证头）。

    为什么在展示层而非采集层做：原文要留给"下载原始日志"和排障用，改了就不是日志了；
    但页面是全项目可见的，把客户手机号与 token 直接摊在上面不合适。

    顺序有讲究：**先身份证再手机号**。18 位身份证里可能出现 `1[3-9]` 开头的 11 位片段，
    反过来先跑手机号会把身份证打成 `110101****` + 半截数字，更难看出原意。

    键值对覆盖两种形态：`token=abcdef`（无引号）与 `token='abcdef'` / `password: "abcd"`
    （带引号，**慢 SQL 原文就是这个形态**）。前者漏了引号版会把 `where password='xxx'`
    原样摊在页面上——这是补上 `_SECRET_QUOTED_RE` 的原因。
    """
    body = "" if text is None else str(text)
    if not body:
        return ""
    if deployment:
        body = _deployment_secrets(body)
    body = _IDCARD_RE.sub(r"\1********\2", body)
    body = _MOBILE_RE.sub(r"\1****\2", body)
    body = _BEARER_RE.sub(lambda m: f"{m.group(1)} ***", body)
    body = _SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)[:1]}***", body)
    # 引号那条必须**在无引号那条之后**：先跑它也能匹配 `password="xxx"`，但输出里的引号
    # 得靠它自己保留；两条互不重叠（无引号那条的字符集不含引号），顺序其实只是习惯。
    body = _SECRET_QUOTED_RE.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)[:1]}***{m.group(3)}",
        body,
    )
    return body


def _sql_time(value: Any) -> str:
    """游标时间：`YYYY-MM-DD HH:MM:SS.mmm`（Doris `datetime(3)` 的精度）。"""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    text = str(value or "").strip()
    return text


def build_detail(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """`log.detail` / `log.search` 的行 → 明细视图（正文与异常已脱敏）。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "id": str(row.get("ID") or row.get("id") or ""),
                "time": _text(row.get("GEN_TIME") or row.get("time")),
                "source": str(row.get("SOURCE") or ""),
                "logger": str(row.get("LOGGER_CLASS") or ""),
                "content": mask_sensitive(row.get("content_brief")),
                "exception": mask_sensitive(row.get("exception_brief")),
                "request_id": str(row.get("REQUEST_ID") or ""),
            }
        )
    return out


def next_cursor(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """取最后一行的 `(GEN_TIME, ID)` 作为下一页游标；没有行返回 `None`。

    为什么不用 `OFFSET`：`limit: N+100` 会下推到每个 tablet，随页码线性变慢；
    而且表在实时写入，`OFFSET` 翻页会重复 / 漏行（实测 OFFSET 50000 已退化到 0.41s）。
    """
    if not rows:
        return None
    last = rows[-1]
    identifier = last.get("ID") or last.get("id")
    if identifier is None:
        return None
    return {"after_time": _sql_time(last.get("GEN_TIME")), "after_id": str(identifier)}


# ---------------------------------------------------------------- 空态提示


def recent_hint(rows: Iterable[Mapping[str, Any]], *, gen_day: Any) -> dict[str, Any]:
    """`log.recent` 的行 → 空态提示（"今天 0 条，近 7 天有 N 条"）。

    **必须排除当前这一天**：当前那天是 0 才会走到空态，把它算进"近 7 天"会让
    提示自相矛盾（"今天 0 条，近 7 天有 0 条"却列出 6 天数据）。
    """
    current = as_int(gen_day, 0)
    days: list[dict[str, Any]] = []
    others = 0
    for row in rows:
        day = as_int(row.get("gen_day"), 0)
        total = as_int(row.get("total"), 0)
        entry = {
            "gen_day": day,
            "date": gen_day_to_date(day),
            "total": total,
            "error_cnt": as_int(row.get("error_cnt"), 0),
            "current": day == current,
        }
        days.append(entry)
        if day != current:
            others += total
    days.sort(key=lambda item: item["gen_day"], reverse=True)
    candidates = [item for item in days if not item["current"] and item["total"] > 0]
    best = max(candidates, key=lambda item: item["total"]) if candidates else None
    return {
        "days": days,
        "other_total": others,
        "other_days": len(candidates),
        "best": best,
        "has_other_data": bool(candidates),
    }


# ---------------------------------------------------------------- nginx 入口看板
#
# 2026-11-14 新增：`ngx_access_log`（OpenResty 入口访问日志，Doris `demo_db`）的展示装配。
# 数据链路与口径见 docs/_archive/2026-12-21-process/plans/2026-11-14-openresty-access-dashboard-planning.md：
# 表里每一个数字都是**「仅经入口流量」**——直连 `:8642` 的流量不经过入口机，不在表里（R9）。
# 「用户」= IP 级访客：日志刻意不记 Cookie / 任何请求头（凭据红线），日志里没有登录用户身份。

#: 入口看板允许回看的分区日上限（与 MAX_LOOKBACK_DAYS 同值、独立常量：
#: 两张表的分区保留期各自独立，将来一个改 14 天另一个不必跟着动）。
NGX_LOOKBACK_DAYS = 30


def last_upstream_segment(value: Any) -> str | None:
    """`upstream_*` 多值字符串取「最后一个有效段」，返回文本（数值列再走
    :func:`last_upstream_number`）。

    官方语义（ngx_http_upstream_module#variables）：**组内重试用逗号分隔、跨组内部
    重定向用 ` : `（空格包围冒号）分隔**，如
    ``192.168.1.1:80, 192.168.1.2:80, unix:/tmp/sock : 192.168.10.1:80, 192.168.10.2:80``。
    所以不能整串按冒号拆——`host:port` 里的冒号是地址的一部分；但**组分隔的冒号两侧
    必有空格**，用 ``" : "`` 拆组是安全的。最后一组的最后一个非空段 = 最后一次实际
    响应的来源/状态/耗时。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-":
        return None
    tail = text.split(" : ")[-1]
    for part in reversed([p.strip() for p in tail.split(",")]):
        if part and part != "-":
            return part
    return None


def last_upstream_number(value: Any) -> float | None:
    """:func:`last_upstream_segment` 的数值版；解析失败返回 None（"不可得"≠ 0）。"""
    segment = last_upstream_segment(value)
    if segment is None:
        return None
    try:
        return float(segment)
    except ValueError:
        return None


def mask_ip(value: Any) -> str:
    """展示层 IP 打码（D13 的保守默认）：IPv4 保留前两段，其余整体打码。

    明细 IP 在 Doris 里原样保存（审计比对需要），**页面**一律出打码形态；
    规则将来若被 D13 拍板改写，只改这一个函数。
    """
    text = str(value or "").strip()
    if not text:
        return "-"
    parts = text.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.*.*"
    if ":" in text:
        return text.split(":")[0] + ":…"
    return "*"


def _round_or_none(value: Any, digits: int = 3) -> float | None:
    """转 float 并四舍五入；不可得（None/非数值）返回 None——"不可得"≠ 0。"""
    try:
        if value is None:
            return None
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def build_ngx_summary(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """概览卡：PV / UV / 5xx / 重试请求 / 出口流量 / 平均端到端耗时。

    UV 的可信度依赖「链路有无 SNAT」（日志规划稿 V8）——**V8 未关闭前页面必须
    显示「待口径确认」**，本函数只负责把数值装出来，口径标注由模板固定给出。
    """
    if row is None:
        return None
    return {
        "pv": as_int(row.get("pv"), 0),
        "uv": as_int(row.get("uv"), 0),
        "err_cnt": as_int(row.get("err_cnt"), 0),
        "retry_cnt": as_int(row.get("retry_cnt"), 0),
        "bytes_out": as_int(row.get("bytes_out"), 0),
        "avg_request_time": _round_or_none(row.get("avg_rt")),
    }


def build_ngx_hourly(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """按小时 PV + 5xx 曲线（`DATE_FORMAT(time,'%H')` 分桶），补齐 0–23 空桶。"""
    seen: dict[str, dict[str, int]] = {}
    for row in rows:
        hour = str(row.get("hour_bucket") or "").strip()
        if not hour:
            continue
        seen[hour] = {
            "pv": as_int(row.get("pv"), 0),
            "err_cnt": as_int(row.get("err_cnt"), 0),
        }
    return [
        {
            "hour": f"{hour:0>2}",
            "pv": seen.get(hour, {}).get("pv", 0),
            "err_cnt": seen.get(hour, {}).get("err_cnt", 0),
        }
        for hour in (f"{h:0>2}" for h in range(24))
    ]


def build_ngx_routes(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """路由 / server 分布（`route` 由 map 从 $uri 推导，iims / other）。"""
    out = []
    for row in rows:
        pv = as_int(row.get("pv"), 0)
        err = as_int(row.get("err_cnt"), 0)
        out.append({
            "route": str(row.get("route") or "-"),
            "server": str(row.get("server") or "-"),
            "pv": pv,
            "err_cnt": err,
            "err_rate": format_rate(error_rate(err, pv)),
        })
    return out


def build_ngx_top_uris(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """接口 Top N：访问量 + P95 端到端耗时 + 5xx 计数。"""
    out = []
    for row in rows:
        out.append({
            "uri": str(row.get("uri") or "-"),
            "cnt": as_int(row.get("cnt"), 0),
            "p95": _round_or_none(row.get("p95")),
            "err_cnt": as_int(row.get("err_cnt"), 0),
        })
    return out


def build_ngx_status(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """状态码分布（按次数降序，SQL 已 LIMIT）。"""
    return [
        {"status": as_int(row.get("status"), 0), "cnt": as_int(row.get("cnt"), 0)}
        for row in rows
    ]


def build_ngx_peak(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """当日峰值分钟（事后口径——不冒充实时并发，实时并发待 D12 拍板补 stub_status）。"""
    if row is None:
        return None
    bucket = str(row.get("minute_bucket") or "").strip()
    if not bucket:
        return None
    return {"minute": bucket, "cnt": as_int(row.get("cnt"), 0)}
