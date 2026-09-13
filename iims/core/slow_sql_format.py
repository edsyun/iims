"""慢 SQL 展示格式化：报告与界面共用的纯函数（不依赖 Qt）。

不同数据库能提供的指标并不一致（MySQL `performance_schema` 有平均耗时与返回行数；
Doris `audit_log` 二者都没有），因此这里统一处理「0 表示不可得」的约定：
**0 一律展示为「-」**，避免把「采不到」误读成「耗时为 0 / 没返回数据」。

数据窗口语义（累计快照 vs 近 N 天）由各采集器自己决定；跨数据库不一致时，
由调用方通过 `SlowSqlEntry.source_label()` 标注来源。
"""

from __future__ import annotations

__all__ = [
    "UNKNOWN_TEXT",
    "format_count",
    "format_first_seen",
    "format_millis",
    "format_rows",
]

#: 指标不可得时的占位符
UNKNOWN_TEXT = "-"


def format_millis(milliseconds) -> str:
    """毫秒 → 紧凑可读文本；0/None 表示不可得，返回「-」。

    ≥1s 用秒并去掉多余的 `.0`（4.2s / 5s），否则用毫秒（350ms）。
    """
    try:
        value = float(milliseconds or 0.0)
    except (TypeError, ValueError):
        return UNKNOWN_TEXT
    if value <= 0:
        return UNKNOWN_TEXT
    if value >= 1000.0:
        text = f"{value / 1000.0:.1f}"
        if text.endswith(".0"):
            text = text[:-2]
        return f"{text}s"
    return f"{value:.0f}ms"


def format_rows(rows) -> str:
    """行数 → 文本；0/None 表示不可得，返回「-」。"""
    try:
        value = int(rows or 0)
    except (TypeError, ValueError):
        return UNKNOWN_TEXT
    return str(value) if value > 0 else UNKNOWN_TEXT


def format_count(count) -> str:
    """执行次数 → 文本；0 是合法值（窗口内没跑过）但也可能是不可得，统一显示「-」。"""
    try:
        value = int(count or 0)
    except (TypeError, ValueError):
        return UNKNOWN_TEXT
    return str(value) if value > 0 else UNKNOWN_TEXT


def format_first_seen(value, *, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """时间 → 文本（默认到分钟）；None 或不可格式化时返回「-」。"""
    if value is None:
        return UNKNOWN_TEXT
    try:
        return f"{value:{fmt}}"
    except (TypeError, ValueError):
        return UNKNOWN_TEXT
