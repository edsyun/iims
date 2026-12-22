# iims_server/core/slow_sql_attribution.py
"""慢 SQL 规则化归因：**纯函数**，基于 SQL 模板文本 + 采集信号给标签。

放在 ``iims_server/core`` 是因为日报（``core/report.py``）与专项报告（``iims_server/reporter``）
都要用，而 core 绝不允许 import iims_server（AGENTS.md §2 第 1 条）。本模块不碰
DB / 网络 / Qt，只吃汇总行 dict，可完全离线单测。

设计红线（与 2026-11-19 慢 SQL 专题提示词 §4.2 一致）：
1. **证据不足不臆断**：任何标签命中都需要文本或信号证据；拿不到信号（None）宁可
   不输出该标签，也不猜。判定不了统一给 ``"其他 / 证据不足"``。
2. **疑似要标明**：正则类推断（隐式转换 / 函数包裹）一律带「疑似」前缀，提示需 EXPLAIN 确认。
3. **MySQL / Doris 口径不同**：索引 / 排序 / 临时表信号只有 MySQL 有；Doris 这些字段
   为 None，相关标签自动跳过（AGENTS.md §4.6，不抹平口径差异）。
4. **阈值唯一来源**：高扫描比 / 持续轮次阈值来自 ``config``，本模块不复刻数字。
"""

from __future__ import annotations

from typing import Any, Mapping

from .config import SLOW_SQL_SCAN_SENT_RATIO

__all__ = [
    "LABEL_NO_INDEX",
    "LABEL_FULL_SCAN",
    "LABEL_HIGH_SCAN_RATIO",
    "LABEL_LIKE_PREFIX",
    "LABEL_NO_LIMIT",
    "LABEL_DEEP_PAGE",
    "LABEL_TEMP_SORT",
    "LABEL_IMPLICIT_CAST",
    "LABEL_UNKNOWN",
    "ALL_LABELS",
    "attribute_entry",
    "attribute_entries",
    "label_distribution",
]

#: 标签词表（报告 / 前端按此做词表映射，不要另起名字）
LABEL_NO_INDEX = "疑似缺索引 / 索引失效"
LABEL_FULL_SCAN = "全表扫描"
LABEL_HIGH_SCAN_RATIO = "高扫描返回比"
LABEL_LIKE_PREFIX = "LIKE 前缀模糊"
LABEL_NO_LIMIT = "无 LIMIT"
LABEL_DEEP_PAGE = "深分页"
LABEL_TEMP_SORT = "排序 / 临时表落盘"
LABEL_IMPLICIT_CAST = "疑似隐式转换 / 函数包裹"
LABEL_UNKNOWN = "其他 / 证据不足"

ALL_LABELS: tuple[str, ...] = (
    LABEL_NO_INDEX,
    LABEL_FULL_SCAN,
    LABEL_HIGH_SCAN_RATIO,
    LABEL_LIKE_PREFIX,
    LABEL_NO_LIMIT,
    LABEL_DEEP_PAGE,
    LABEL_TEMP_SORT,
    LABEL_IMPLICIT_CAST,
    LABEL_UNKNOWN,
)


def _num(value: Any) -> float | None:
    """收敛成 float；bool / None / 非数 → None（拿不到 ≠ 0）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _text(entry: Mapping[str, Any], *keys: str) -> str:
    """取第一个非空字符串字段（SQL 模板可能在 sql_template / sql_digest 两种键下）。"""
    for key in keys:
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def attribute_entry(entry: Mapping[str, Any]) -> list[str]:
    """给一条慢 SQL 汇总行打标签，可多标签；无证据时返回 ``[LABEL_UNKNOWN]``。

    入参是 ``dao.slow_sql_history`` 的汇总行 dict（或从 ``SlowSqlEntry`` asdict 来的
    dict），资金来源由 ``kind`` / ``sources.类型`` 判断；缺字段一律按不可得降级。
    """
    sql = _text(entry, "sql_template", "sql_digest").lower()
    labels: list[str] = []

    # —— 文本类判据（MySQL / Doris 通用）——
    # 全表扫描要求「有 from 且无 where」；select 1 / select now() 这类无表查询不算。
    has_from = " from " in f" {sql} "
    has_where = " where " in f" {sql} "
    if has_from and not has_where:
        labels.append(LABEL_FULL_SCAN)

    if "like '%" in sql or 'like "%' in sql or "like concat('%'" in sql:
        labels.append(LABEL_LIKE_PREFIX)

    if "select" in sql and " limit " not in f" {sql} ":
        labels.append(LABEL_NO_LIMIT)

    # 深分页：LIMIT 后跟较大偏移量（LIMIT 1000,20 / LIMIT 20 OFFSET 10000）
    import re

    if re.search(r"\blimit\s+\d{4,}\s*(,|\boffset\b)", sql):
        labels.append(LABEL_DEEP_PAGE)

    # 疑似隐式转换 / 函数包裹（只标疑似，须 EXPLAIN 确认）
    if re.search(
        r"\bwhere\s+(date|year|month|day|substr|substring|left|right|cast|convert|unix_timestamp)\s*\(",
        sql,
    ) or re.search(r"\bwhere\s+\w+\s*=\s*\d", sql) and re.search(r"_\w*str|varchar", sql):
        labels.append(LABEL_IMPLICIT_CAST)

    # —— 扫描 / 返回比（两种库都有行数口径）——
    examined = _num(entry.get("window_rows_examined", entry.get("rows_examined")))
    sent = _num(entry.get("window_rows_sent", entry.get("rows_sent")))
    if examined is not None and sent is not None and sent > 0:
        if examined / sent >= SLOW_SQL_SCAN_SENT_RATIO:
            labels.append(LABEL_HIGH_SCAN_RATIO)
    elif examined is not None and sent == 0 and examined > 0:
        # 返回 0 行但扫描很多：比值为无穷大，同样是高扫描（但要 rows_sent 可得为 0）
        labels.append(LABEL_HIGH_SCAN_RATIO)

    # —— 信号类判据（只有 MySQL 有；None = 不可得 → 不输出该标签）——
    no_index = _num(entry.get("no_index_used"))
    no_good = _num(entry.get("no_good_index_used"))
    select_scan = _num(entry.get("select_scan"))
    sort_rows = _num(entry.get("sort_rows"))
    tmp_disk = _num(entry.get("tmp_disk_tables"))

    if (no_index is not None and no_index > 0) or (no_good is not None and no_good > 0):
        labels.append(LABEL_NO_INDEX)
    if select_scan is not None and select_scan > 0:
        labels.append(LABEL_FULL_SCAN)
    if (sort_rows is not None and sort_rows > 0) or (tmp_disk is not None and tmp_disk > 0):
        labels.append(LABEL_TEMP_SORT)

    # 去重保序
    out: list[str] = []
    for label in labels:
        if label not in out:
            out.append(label)
    return out or [LABEL_UNKNOWN]


def attribute_entries(entries: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """给一批汇总行各自追加 ``attributions: list[str]``，返回浅拷贝，不改入参。"""
    out = []
    for entry in entries:
        item = dict(entry)
        item["attributions"] = attribute_entry(entry)
        out.append(item)
    return out


def label_distribution(
    entries: list[Mapping[str, Any]], *, top: int | None = None
) -> list[tuple[str, int]]:
    """统计各标签命中的模板数，按命中数降序返回 ``[(标签, 条数), ...]``。

    ``top`` 为展示条数（非阈值）；None 表示全量。``ALL_LABELS`` 中未命中的标签不输出，
    让报告只画有数据的条。
    """
    counts: dict[str, int] = {}
    for entry in entries:
        for label in attribute_entry(entry):
            counts[label] = counts.get(label, 0) + 1
    items = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return items[:top] if top is not None else items
