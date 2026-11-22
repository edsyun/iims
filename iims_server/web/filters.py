# iims_server/web/filters.py
"""Jinja2 全局过滤器：主机监控展示层格式化。

四个过滤器供前端模板直接调用，避免在 Jinja2 里写复杂逻辑：

- ``format_bytes``：字节数 → 人类可读（B / KB / MB / GB / TB / PB）
- ``format_duration``：秒数 → 人类可读（X天Y小时 / Y小时Z分 / Z分W秒 / W秒）
- ``verdict_for``：主机指标摘要 → :class:`~iims_server.core.host_thresholds.HostVerdict`
- ``worst_state``：多个 verdict / summary 取最严重状态

阈值口径**唯一来源**是 ``iims_server.core.host_thresholds``（AGENTS.md §4.2），
过滤器里不另写一套判定。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from iims_server.core.host_thresholds import (
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    HostVerdict,
    host_verdict,
)

__all__ = [
    "format_bytes",
    "format_duration",
    "verdict_for",
    "worst_state",
    "register_filters",
]

#: 严重度排序（数值越大越严重），用于 ``worst_state`` 比较。
_SEVERITY_ORDER: dict[str, int] = {
    KIND_OK: 0,
    KIND_WATCH: 1,
    KIND_BAD: 2,
    KIND_UNKNOWN: -1,
}


def format_bytes(value: Any) -> str:
    """把字节数格式化为人类可读文本。

    与 ``iims_server.core.db_checkers._format_bytes`` 口径一致（1024 进制、1 位小数），
    但独立实现以避免 ``iims_server`` 反向依赖 ``db_checkers`` 的私有函数。

    空值 / 非数值 → ``"—"``（与 ``format_datetime`` 的空值处理约定一致）。
    """
    try:
        size = float(value)
    except (TypeError, ValueError):
        return "—"
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    order = 0
    while size >= 1024 and order < len(units) - 1:
        size /= 1024
        order += 1
    if order == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[order]}"


def format_duration(seconds: Any) -> str:
    """把秒数格式化为人类可读时长。

    与 ``iims_server.core.db_checkers._format_duration`` 口径一致：
    - ≥ 1 天：``X天Y小时``（Y=0 时省略）
    - ≥ 1 小时：``Y小时Z分``
    - ≥ 1 分：``Z分W秒``
    - 其余：``W秒``

    空值 / 非数值 → ``"—"``。
    """
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "—"
    if total < 0:
        return "—"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours:
        return f"{hours}小时{minutes}分"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


def verdict_for(summary: Mapping[str, Any] | None) -> HostVerdict:
    """主机指标摘要 → 容量结论。

    直接委托给 ``host_thresholds.host_verdict()``（全站唯一阈值来源），
    模板里写 ``{{ summary | verdict_for }}`` 即可拿到 ``HostVerdict`` 对象，
    再用 ``.kind`` / ``.label`` / ``.detail`` 取字段。

    ``summary`` 为 ``None`` 或空字典 → 返回 ``KIND_UNKNOWN``（"未采集"）。
    """
    return host_verdict(summary)


def worst_state(items: Iterable[Any]) -> HostVerdict:
    """从多个 verdict（或 summary dict）中取最严重状态。

    用于聚合展示：主机列表页的"全局最差状态"徽标。

    - 元素可以是 ``HostVerdict`` 对象，也可以是 ``dict``（自动走 ``verdict_for``）
    - ``KIND_UNKNOWN`` 不参与比较（它表示"没数据"，不是真正的状态）
    - 全部为 ``KIND_UNKNOWN`` 或空迭代 → 返回 ``KIND_UNKNOWN`` verdict
    - 优先级：``KIND_BAD`` > ``KIND_WATCH`` > ``KIND_OK``
    """
    worst: HostVerdict | None = None
    worst_severity = -1

    for item in items:
        if isinstance(item, dict):
            v = verdict_for(item)
        elif isinstance(item, HostVerdict):
            v = item
        else:
            continue

        severity = _SEVERITY_ORDER.get(v.kind, -1)
        if severity > worst_severity:
            worst_severity = severity
            worst = v

    if worst is None:
        return HostVerdict(KIND_UNKNOWN, "未采集", "")
    return worst


def register_filters(env: Any) -> None:
    """把四个过滤器注册到 Jinja2 Environment。

    ``rendering.py`` 在模块初始化时调用一次即可。
    """
    env.filters["format_bytes"] = format_bytes
    env.filters["format_duration"] = format_duration
    env.filters["verdict_for"] = verdict_for
    env.filters["worst_state"] = worst_state
