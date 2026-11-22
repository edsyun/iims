# iims_server/core/host_overview.py
"""主机资源监控一览表（8 列宽表）的**行装配**：巡检报告与 Web 监控页共用一份实现。

为什么在 core：报告（``iims_server/core/report.py``）与监控页（``iims_server``）要同一张
8 列表，而 ``iims_server/core`` 绝不 import ``iims_server``（AGENTS.md §2 第 1 条）——装配放
这里，服务端单向引用。「每台主机怎么取数」各走各的（报告 = 当轮快照、监控页 = 最新
采集），但「一行怎么摆、一格怎么上色、缺值怎么写」**只有这一份实现**。

输出契约（与 Web 模板约定，全部文本与定级**在这里算好**，模板零阈值零格式化）：

- 单元格统一 ``{"text", "cls", "title"}``，``cls`` ∈ ``""`` / ``cell-bad`` /
  ``cell-watch`` / ``cell-na`` / ``cell-none``；
- 缺值「未采集」（``cell-na``）、采到但空「无」（``cell-none``）——**两个不同的
  class**，把前者读成后者是这张表最容易出的错；绝不用 0 冒充（AGENTS.md §4）；
- 上色走 ``host_thresholds.metric_level``（与 ``host_verdict`` 对同一指标同口径），
  不另写一套 80/70；
- ``over_80_partitions`` 的解析走 ``parse_partition_lines``（唯一权威），不另写解析。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from .host_thresholds import (
    DISK_LARGE_CAPACITY_TB,
    KIND_BAD,
    KIND_WATCH,
    DISK_WATCH_PERCENT,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    host_verdict,
    metric_level,
    parse_partition_lines,
)

__all__ = [
    "OVERVIEW_COLUMN_COUNT",
    "OVERVIEW_LIST_PREVIEW",
    "overview_row",
    "sort_rows",
]

#: 一览表的列数（空态说明行的 ``colspan``）。
OVERVIEW_COLUMN_COUNT = 8
#: 部署应用清单在单元格里最多展示几项，其余折「等 N 项」（全文进 ``full``，不丢信息）。
OVERVIEW_LIST_PREVIEW = 4

#: 「未采集」单元格 class（拿不到数据）。
CELL_NA = "cell-na"
#: 「无」单元格 class（采到了、但没有命中——比如健康主机的超标分区清单为空）。
CELL_NONE = "cell-none"

_ROW_CLASS_BY_KIND = {KIND_BAD: "ho-row-bad", KIND_WATCH: "ho-row-watch"}


def _cell(text: str, cls: str = "", title: str = "") -> dict[str, Any]:
    """一个展示单元格：``{"text", "cls", "title"}``（纯文本，渲染层负责转义）。"""
    return {"text": text, "cls": cls, "title": title}


def _na_cell(title: str = "") -> dict[str, Any]:
    """「未采集」单元格（灰字）。"""
    return _cell("未采集", CELL_NA, title)


def _num_text(value: Any) -> str | None:
    """数值 → ``%g`` 展示文本；拿不到 / 非数（含 bool）→ ``None``（调用方给「未采集」）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return f"{value:g}"


def _type_env_cell(type_: str, environment: str) -> dict[str, Any]:
    """类型 + 环境合并单元格：``应用服务器 · 腾讯云``。"""
    t = str(type_ or "").strip() or "未知"
    e = str(environment or "").strip() or "未知"
    return _cell(f"{t} · {e}")


def _capacity_text(value: Any) -> str | None:
    """容量（GB）→ **取整后的纯数字**文本；拿不到 / 非数 → ``None``。

    规格列为了省横向空间不再逐段写 ``G``：单位与口径写在表头/脚注，单元格只留
    数字，并四舍五入到整数（``60.7916`` → ``61``）。精确值进 ``title`` 悬停，
    信息不丢。
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return f"{math.floor(number + 0.5):d}"


def _specs_cell(summary: Mapping[str, Any]) -> dict[str, Any]:
    """规格合并单元格：CPU 核数 / RAM / 根分区容量 → ``8C/15/96``。

    三段结构保留，但**不带 G 单位、容量四舍五入取整**（省空间的唯一手段：
    ``8C/60.7916G/96.275G`` → ``8C/61/96``）。单位与「哪段是什么」写在表头副
    标签 + 脚注；精确值放 ``title``，不因压缩展示而丢信息。
    任一缺失整格「未采集」，不补 0；根分区容量 = disk_capacity_tb × 1024。
    """
    cpu = summary.get("cpu_cores")
    ram = summary.get("memory_capacity_gb")
    cap_tb = summary.get("disk_capacity_tb")
    cpu_t = _num_text(cpu)
    ram_t = _capacity_text(ram)
    ram_full = _num_text(ram)
    disk_gb = (
        float(cap_tb) * 1024
        if _num_text(cap_tb) is not None
        else None
    )
    disk_t = _capacity_text(disk_gb)
    disk_full = _num_text(disk_gb)
    if cpu_t is None or ram_t is None or disk_t is None:
        return _na_cell("CPU / RAM / 磁盘容量任一未采集")
    return _cell(
        f"{cpu_t}C/{ram_t}/{disk_t}",
        title=f"CPU {cpu_t} 核 · 内存 {ram_full} GB · 根分区 {disk_full} GB",
    )


def _load_cell(summary: Mapping[str, Any]) -> dict[str, Any]:
    """三档负载拼 ``0.64/0.97/0.96``（两位小数）；任一缺失整格「未采集」，不补 0。"""
    parts = [
        summary.get("cpu_loadavg"),
        summary.get("cpu_loadavg_5"),
        summary.get("cpu_loadavg_15"),
    ]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in parts):
        return _na_cell("本轮未采到 /proc/loadavg")
    return _cell("/".join(f"{float(v):.2f}" for v in parts))


def _usage_cell(kind: str, value: Any, capacity_tb: Any, label: str) -> dict[str, Any]:
    """内存 / 根分区使用率单元格：上色与定级说明（``title``）都走 ``metric_level``。"""
    text = _num_text(value)
    if text is None:
        return _na_cell()
    level = metric_level(kind, value, capacity_tb)
    line = disk_warn_percent(capacity_tb)
    if level == KIND_BAD:
        if kind == "memory":
            title = f"内存使用率 {text}% · 告警（告警线 {MEMORY_WARN_PERCENT:g}%）"
        elif _num_text(capacity_tb) is not None:
            gb = float(capacity_tb) * 1024
            verdict = "> 1TB" if float(capacity_tb) > DISK_LARGE_CAPACITY_TB else "≤ 1TB"
            title = f"根分区使用率 {text}% · 告警（本机 {gb:g}GB {verdict}，告警线 {line:g}%）"
        else:
            title = f"根分区使用率 {text}% · 告警（容量未知，按更严的 {line:g}% 档）"
        return _cell(f"{text}%", "cell-bad", title)
    if level == KIND_WATCH:
        # 警戒档上界：内存固定 80%；根分区按本机分档线（>1TB 主机 80–85% 也是警戒）
        upper = MEMORY_WARN_PERCENT if kind == "memory" else line
        return _cell(
            f"{text}%",
            "cell-watch",
            f"{label}使用率 {text}% · 警戒档（≥{DISK_WATCH_PERCENT:g}% 且 <{upper:g}%）",
        )
    return _cell(f"{text}%")


def _apps_cell(summary: Mapping[str, Any]) -> dict[str, Any]:
    """部署应用单元格：单行紧凑展示 + tooltip 显示完整列表。

    ``compact_text`` 是单行成品文本（如 ``atd.service, auditd.service 等 26 项``），
    模板直接渲染；``full`` 是清单全文（``td`` 的 ``title``，折叠不丢信息）。
    空时渲染 ``text``（未采集 → ``cell-na``、采到但为空 → 「无」+ ``cell-none``）。
    """
    if "deployed_apps" not in summary:
        return {"compact_text": "", "full": "", **_na_cell()}
    items = [line.strip() for line in str(summary.get("deployed_apps") or "").splitlines() if line.strip()]
    if not items:
        return {"compact_text": "", "full": "", **_cell("无", CELL_NONE)}
    shown = items[:OVERVIEW_LIST_PREVIEW]
    more = len(items) - len(shown)
    compact = ", ".join(shown) + (f" 等 {len(items)} 项" if more else "")
    return {
        "compact_text": compact,
        "full": "\n".join(items),
        **_cell(""),
    }


def _parts_cell(summary: Mapping[str, Any]) -> dict[str, Any]:
    """>80% 分区单元格：单行紧凑展示 + tooltip 逐分区写明定级依据。

    单元格上色取**全部分区里最重**的一档（与设计稿样例一致）；``title`` 逐分区写明
    定级依据。清单为空 = 采到了但没有命中 → 「无」（``cell-none``），不是「未采集」；
    整台未采集 → 「未采集」（``cell-na``），两者不许混。
    ``compact_text`` 是单行成品文本（如 ``/data 85%, /log 82%``）。
    """
    if "over_80_partitions" not in summary:
        return {"compact_text": "", **_na_cell()}
    raw = str(summary.get("over_80_partitions") or "").strip()
    usages, malformed = parse_partition_lines(raw)
    if not usages:
        if raw or malformed:
            # 采到了但一行都读不懂：如实给「未采集」+ 原因，绝不冒充「无」
            return {
                "compact_text": "",
                **_na_cell(f"分区清单无法解析（{malformed} 行）"),
            }
        return {"compact_text": "", **_cell("无", CELL_NONE)}

    capacity_tb = summary.get("disk_capacity_tb")
    line = disk_warn_percent(capacity_tb)
    worst = "cell-watch"
    reasons: list[str] = []
    compact_parts: list[str] = []
    for usage in usages:
        compact_parts.append(f"{usage.partition} {usage.percent:g}%")
        level = metric_level("partition", usage.percent, capacity_tb)
        if level == KIND_BAD:
            worst = "cell-bad"
            band = "（本机 >1TB 分档）" if line == 85 else ""
            reasons.append(f"分区 {usage.partition} {usage.percent:g}% ≥ 告警线 {line:g}%{band}")
        else:  # 清单本身按采集线 80% 挑出，只可能 bad 或 watch 两档
            reasons.append(
                f"分区 {usage.partition} {usage.percent:g}% · 警戒（介于采集线 80% 与本机告警线 {line:g}% 之间）"
            )
    return {
        "compact_text": ", ".join(compact_parts),
        "text": "",
        "cls": worst,
        "title": "；".join(reasons),
    }


def _notes_cell(notes: str) -> dict[str, Any]:
    """备注单元格：空值显示「—」（``cell-none``），非空显示去空白后的原文。

    长文本单行截断由模板 CSS 控制（``text-overflow: ellipsis``），全文进 ``title``
    悬停可见。与 host_detail.html 的空值口径一致（「—」，不用「未采集/无」语义）。
    """
    text = str(notes or "").strip()
    if not text:
        return _cell("—", CELL_NONE, "")
    return _cell(text, "", text)


def overview_row(
    *,
    ip: str,
    type_: str,
    environment: str,
    summary: Mapping[str, Any] | None,
    notes: str = "",
) -> dict[str, Any]:
    """一台主机的一览表行（**展示数据**，不含 HTML——渲染层各自转义/拼标签）。

    Args:
        ip: 主机 IP（行键，监控页据此拼详情链接）。
        type_: 资产类型（手工字段），空回落「未知」。
        environment: 环境（手工字段），空回落「未知」。
        summary: ``host_dao.get_metrics_summary`` 形状的指标摘（``{metric: value}``）；
            空/``None`` = 整台未采集，全部指标列「未采集」，不报错。
        notes: 主机备注（手工字段，上限 500 字），空回落「—」。

    Returns:
        行字典：``ip / type_env / collected / row_cls`` + 8 个指标格
        （``system`` / ``specs`` / ``apps`` / ``load`` /
        ``mem_use`` / ``disk_use`` / ``over80`` / ``notes``）。
        
        渲染说明：当前 Web 模板与报告均渲染全部 8 列（IP + system + specs + load +
        mem_use + disk_use + over80 + notes）。``type_env`` 与 ``apps`` 两个 cell
        为保留输出（历史遗留，当前未被渲染层使用），但行装配仍返回它们以保持契约稳定。
        IP 列由渲染层直接输出（不走 cell 形状）。
    """
    summary = summary or {}
    capacity_tb = summary.get("disk_capacity_tb")
    system_value = str(summary.get("system_type") or "").strip()

    return {
        "ip": str(ip),
        "type_env": _type_env_cell(type_, environment),
        "collected": bool(summary),
        # 行级导航线与主机卡片同源（host_verdict 现算），一眼定位问题行
        "row_cls": _ROW_CLASS_BY_KIND.get(host_verdict(summary).kind, ""),
        "system": _cell(system_value) if system_value else _na_cell(),
        "specs": _specs_cell(summary),
        "apps": _apps_cell(summary),
        "load": _load_cell(summary),
        "mem_use": _usage_cell("memory", summary.get("memory_usage"), capacity_tb, "内存"),
        "disk_use": _usage_cell("disk", summary.get("disk_usage"), capacity_tb, "根分区"),
        "over80": _parts_cell(summary),
        "notes": _notes_cell(notes),
    }


def sort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 **类型/环境 → IP** 排序（两处展示共用的同一条顺序，测试也对得上）。"""
    return sorted(rows, key=lambda row: (row["type_env"]["text"], row["ip"]))
