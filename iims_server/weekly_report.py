# iims_server/weekly_report.py
"""周巡检报告的**装配**：窗口、取数口径、四张表的数据。

为什么装配不放进 `reporter/`：那个包的既有边界是**纯渲染**
（`html_report.generate_monitoring_report` 只吃一个 plain list，自己不碰 DB）。装配要读 DAO、
要用阈值结论，属于应用层。

窗口口径：**上一个完整自然周**（周一 00:00 → 下周一 00:00，**左闭右开**）。所有时间文本都走
``models.now_text()``（本地时区、秒精度、带偏移），窗口比较沿用既有的**字符串比较**口径。

只统计**已启用**主机（停用 = 不纳入巡检范围）；窗口内没采到指标的主机**仍然出行**，
值显示「未采集」——"这台机器这周没数据"本身就是要看见的信息。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from iims_server.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WARN_PERCENT_LARGE,
    DISK_WATCH_PERCENT,
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    host_verdict,
    parse_partition_lines,
)

from .dao import host_monitor as host_dao
from .dao.scope import Scope
from .models import now_text

__all__ = ["WeeklyReport", "WeeklyWindow", "build_weekly_report", "resolve_week"]


@dataclass(frozen=True)
class WeeklyWindow:
    """一个**完整自然周**；``start`` 左闭、``end`` 右开（都是 ``now_text`` 口径）。"""

    monday: date
    start: str
    end: str
    label: str


def _window_for(monday: date) -> WeeklyWindow:
    start = datetime.combine(monday, time.min).astimezone()
    end = start + timedelta(days=7)
    return WeeklyWindow(
        monday=monday,
        start=now_text(start),
        end=now_text(end),
        label=f"{monday.isoformat()} ~ {(monday + timedelta(days=6)).isoformat()}",
    )


def resolve_week(raw: str | None, *, now: datetime | None = None) -> WeeklyWindow:
    """把 ``?week=`` 解析成窗口；**缺省/非法一律回落"上一个完整自然周"**。

    ``?week=YYYY-MM-DD`` 取**该日期所在的那一周**（归一化到周一），包括本周与未来周——
    这是刻意的：报告头永远写出解析后的**具体区间**，所以"导出了半周/空周"是看得见的，
    不会让人误以为拿到了完整周。参数写坏时**不 422**：这是给浏览器看的下载口，
    给"最近一个完整周"远比给一个框架 JSON 报错有用（与 ``?sort=`` / ``?days=`` 同一条收口原则）。
    """
    current = (now or datetime.now()).astimezone()
    this_monday = current.date() - timedelta(days=current.weekday())

    if raw:
        try:
            picked = date.fromisoformat(raw.strip())
        except ValueError:
            picked = None
        if picked is not None:
            return _window_for(picked - timedelta(days=picked.weekday()))

    return _window_for(this_monday - timedelta(days=7))


#: 取**峰值**的指标（"本周最危险的那一刻"）。
_PEAK_METRICS = ("memory_usage", "disk_usage")

#: 取**最新一次**的指标：文本/清单类没有"峰值"概念，容量类周内基本不变。
#: 这里是**除 `_PEAK_METRICS` 之外的全部指标**（14 + 2 = 16，与
#: `collector.COLLECTION_COMMANDS` 对齐）。为什么必须全取、而不是"只取判定要用的"：
#: ``collected`` 判的是"窗口内这台机器到底有没有采到东西"，只盯容量那几个指标会把
#: 「只采到 cpu_usage / inode_usage」的机器误报成**未采集**；而 `inode_usage` 本身还
#: 参与 `host_verdict` 的 inode 档，漏掉它周报就会给「低」而页面/HTML 报告给「中」。
_LATEST_METRICS = (
    "system_type",
    "kernel_version",
    "cpu_cores",
    "memory_capacity_gb",
    "disk_capacity_tb",
    "deployed_apps",
    "autostart_missing",
    "over_80_partitions",
    "cpu_usage",
    "inode_usage",
    "cpu_loadavg",
    "cpu_loadavg_5",
    "cpu_loadavg_15",
    "partition_usage",
)

#: 风险等级（模板的第 M 列）。未采集给「未知」——**刻意偏离**模板样例的"低"：
#: 一台这周压根没采到数据的机器不是"低风险"，是"不知道"。
_RISK_BY_KIND = {KIND_BAD: "高", KIND_WATCH: "中", KIND_OK: "低", KIND_UNKNOWN: "未知"}

#: 摘要「异常汇总」的固定五行（键, 指标文案, 阈值文案, 处置建议）。
_ANOMALY_ROWS = (
    ("memory", f"内存使用率 ≥ {MEMORY_WARN_PERCENT}%", f"{MEMORY_WARN_PERCENT}%", "排查内存占用，评估扩容"),
    (
        "disk_small",
        f"磁盘使用率 ≥ {DISK_WARN_PERCENT}%（≤1T 或容量未知）",
        f"{DISK_WARN_PERCENT}%",
        "清理日志/docker 镜像/旧 binlog；评估 LVM 扩容",
    ),
    (
        "disk_large",
        f"磁盘使用率 ≥ {DISK_WARN_PERCENT_LARGE}%（>1T）",
        f"{DISK_WARN_PERCENT_LARGE}%",
        "清理日志/镜像/旧 binlog；评估扩容",
    ),
    (
        "disk_watch",
        f"磁盘使用率 {DISK_WATCH_PERCENT}%~{DISK_WARN_PERCENT}%",
        f"{DISK_WATCH_PERCENT}%~{DISK_WARN_PERCENT}%",
        "本周内完成清理；下周观察",
    ),
    ("autostart", "关键服务未设开机自启", "必须开启", "补充 systemd 自启；并入变更管理"),
)


def _summary_of(latest: dict, peaks: dict) -> dict[str, Any]:
    """把窗口内的取数结果折成 ``host_verdict`` 吃的那种"指标摘"。

    **拿不到的指标不放 key**（AGENTS.md §4 第 3 条）——放 ``None`` 会让 ``host_verdict``
    把一台没数据的机器当成"有数据且正常"。
    """
    summary: dict[str, Any] = {}
    for metric in _LATEST_METRICS:
        item = latest.get(metric)
        if item is None:
            continue
        value = item.value if item.value is not None else item.text_value
        if value is not None and value != "":
            summary[metric] = value
    for metric in _PEAK_METRICS:
        peak = peaks.get(metric)
        if peak is not None and peak.value is not None:
            summary[metric] = peak.value
    return summary


def _suggestion(verdict, summary: dict[str, Any], warn_line: int) -> str:
    """「本周建议」：由 verdict 的**结构化命中类别**分派，不在这里重算阈值。"""
    if verdict.kind == KIND_UNKNOWN:
        return "本周未采集到指标，请检查采集凭据/主机可达性"

    parts: list[str] = []
    if "memory" in verdict.bad:
        parts.append(f"内存告警(≥{MEMORY_WARN_PERCENT}%):排查内存占用,评估扩容")
    if "disk" in verdict.bad:
        parts.append(f"磁盘告警(阈值 {warn_line}%):清理旧日志/镜像/binlog,评估分区扩容")
    if "memory" in verdict.watch:
        parts.append(f"内存已达警戒档(≥{DISK_WATCH_PERCENT}%):本周观察")
    if "disk" in verdict.watch:
        parts.append(f"磁盘已达警戒档(≥{DISK_WATCH_PERCENT}%):本周完成清理,下周观察")
    if "inode" in verdict.watch:
        parts.append(f"根分区 inode 偏高(≥{DISK_WARN_PERCENT}%):排查小文件堆积")
    if summary.get("disk_capacity_tb") is None:
        parts.append(f"容量未知,按更严的 {DISK_WARN_PERCENT}% 判")
    if summary.get("autostart_missing"):
        services = "、".join(str(summary["autostart_missing"]).split())
        parts.append(f"关键服务未设开机自启:{services},需 3 个工作日内整改")
    if not parts:
        parts.append("资源使用正常,保持当前巡检频次")
    return ";".join(parts)


@dataclass(frozen=True)
class WeeklyReport:
    """一份周报的**全部数据**；渲染层只读它，不碰 DB。"""

    window: WeeklyWindow
    project_name: str
    assets: dict[str, Any]
    hosts: list[dict[str, Any]]
    anomalies: list[dict[str, Any]]
    malformed_partition_lines: int
    conclusion: str
    risks: list[dict[str, Any]]
    followups: list[dict[str, Any]]


def build_weekly_report(
    scope: Scope, conn, project, *, window: WeeklyWindow
) -> WeeklyReport:
    """装配周报（**只读**：不采集、不写库）。"""
    assets = host_dao.list_assets(scope, conn, project.slug, only_enabled=True)
    peaks = {
        metric: host_dao.weekly_peaks(scope, conn, project.slug, metric, window.start, window.end)
        for metric in _PEAK_METRICS
    }
    latest = host_dao.weekly_latest(
        scope, conn, project.slug, _LATEST_METRICS, window.start, window.end
    )

    hosts: list[dict[str, Any]] = []
    malformed_total = 0
    for index, asset in enumerate(assets, 1):
        summary = _summary_of(latest.get(asset.ip, {}), {m: peaks[m].get(asset.ip) for m in _PEAK_METRICS})
        verdict = host_verdict(summary)
        usages, malformed = parse_partition_lines(summary.get("over_80_partitions"))
        malformed_total += malformed
        warn_line = disk_warn_percent(summary.get("disk_capacity_tb"))
        hosts.append(
            {
                "index": index,
                "ip": asset.ip,
                "environment": asset.environment,
                "type": asset.type,
                "system_type": summary.get("system_type"),
                "deployed_apps": summary.get("deployed_apps"),
                "cpu_cores": summary.get("cpu_cores"),
                "memory_capacity_gb": summary.get("memory_capacity_gb"),
                "disk_capacity_tb": summary.get("disk_capacity_tb"),
                "memory_usage": summary.get("memory_usage"),
                "disk_usage": summary.get("disk_usage"),
                "cpu_loadavg": summary.get("cpu_loadavg"),
                "cpu_loadavg_5": summary.get("cpu_loadavg_5"),
                "cpu_loadavg_15": summary.get("cpu_loadavg_15"),
                "over_80_partitions": summary.get("over_80_partitions"),
                "partition_count": len(usages),
                "autostart_missing": summary.get("autostart_missing"),
                "disk_warn_percent": warn_line,
                "verdict": verdict,
                "risk": _RISK_BY_KIND[verdict.kind],
                "suggestion": _suggestion(verdict, summary, warn_line),
                "collected": bool(summary),
            }
        )

    by_type: dict[str, int] = {}
    by_environment: dict[str, int] = {}
    for asset in assets:
        by_type[asset.type] = by_type.get(asset.type, 0) + 1
        by_environment[asset.environment] = by_environment.get(asset.environment, 0) + 1

    anomalies = _anomaly_rows(hosts)
    risks = _risk_rows(hosts, anomalies, window, malformed_total)
    followups = _followup_rows(risks)
    collected = [row for row in hosts if row["collected"]]
    return WeeklyReport(
        window=window,
        project_name=project.name,
        assets={"total": len(assets), "by_type": by_type, "by_environment": by_environment},
        hosts=hosts,
        anomalies=anomalies,
        malformed_partition_lines=malformed_total,
        conclusion=_conclusion(window, len(hosts), len(collected), anomalies),
        risks=risks,
        followups=followups,
    )


def _examples(rows: list[dict[str, Any]], key: str = "ip") -> str:
    """严重主机示例：最多 3 台 + 「等」（模板的 D 列就是这么写的）。"""
    if not rows:
        return "无"
    shown = "、".join(str(row[key]) for row in rows[:3])
    return f"{shown} 等" if len(rows) > 3 else shown


def _anomaly_rows(hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    memory_bad = [row for row in hosts if "memory" in row["verdict"].bad]
    disk_bad = [row for row in hosts if "disk" in row["verdict"].bad]
    disk_large = [row for row in disk_bad if row["disk_warn_percent"] == DISK_WARN_PERCENT_LARGE]
    disk_small = [row for row in disk_bad if row["disk_warn_percent"] != DISK_WARN_PERCENT_LARGE]
    disk_watch = [row for row in hosts if "disk" in row["verdict"].watch]
    autostart = [row for row in hosts if row["autostart_missing"]]
    buckets = {
        "memory": (memory_bad, "高"),
        "disk_small": (disk_small, "高"),
        "disk_large": (disk_large, "高"),
        "disk_watch": (disk_watch, "中"),
        "autostart": (autostart, "中"),
    }
    rows: list[dict[str, Any]] = []
    for key, label, threshold, advice in _ANOMALY_ROWS:
        hits, risk = buckets[key]
        rows.append(
            {
                "key": key,
                "metric": label,
                "threshold": threshold,
                "count": len(hits),
                "examples": _examples(hits),
                "risk": risk if hits else "—",
                "advice": advice if hits else "本周无此类异常",
            }
        )
    return rows


#: 每一类异常的优先级（模板的 E 列）：到线是 P0，警戒/自启是 P1，数据缺口是 P2。
_RISK_PRIORITY = {"memory": "P0", "disk_small": "P0", "disk_large": "P0", "disk_watch": "P1", "autostart": "P1"}


def _risk_rows(
    hosts: list[dict[str, Any]],
    anomalies: list[dict[str, Any]],
    window: WeeklyWindow,
    malformed: int,
) -> list[dict[str, Any]]:
    """「风险预判与建议」：**只由数据推出来的**行。

    模板里「阈值口径变更说明」那类人工背景行**不生成**——本系统不知道 SOP 里写了什么，
    编一条出来就是假数据。
    """
    risks: list[dict[str, Any]] = []
    for row in anomalies:
        if not row["count"]:
            continue
        risks.append(
            {
                "item": row["metric"],
                "description": f"命中 {row['count']} 台，例如 {row['examples']}。",
                "action": row["advice"],
                "priority": _RISK_PRIORITY[row["key"]],
                "hosts": [
                    host["ip"]
                    for host in hosts
                    if _host_hits(host, row["key"])
                ],
            }
        )

    silent = [host for host in hosts if not host["collected"]]
    if silent:
        risks.append(
            {
                "item": "窗口内未采集到指标",
                "description": f"{len(silent)} 台主机在 {window.label} 内没有任何指标：{_examples(silent)}。",
                "action": "检查主机是否启用、SSH 凭据是否可读、以及该周服务器是否在运行（定时采集不补跑）",
                "priority": "P2",
                "hosts": [host["ip"] for host in silent],
            }
        )
    if malformed:
        risks.append(
            {
                "item": "分区行无法解析",
                "description": f"{malformed} 个 df 行读不出使用率，未纳入容量判定。",
                "action": "核对采集命令输出格式是否被目标机的 df 变体改变",
                "priority": "P2",
                "hosts": [],
            }
        )
    return risks


def _host_hits(host: dict[str, Any], key: str) -> bool:
    """该主机是否命中某一类异常（与 `_anomaly_rows` 同一判据，避免两处口径漂移）。"""
    verdict = host["verdict"]
    if key == "memory":
        return "memory" in verdict.bad
    if key == "disk_small":
        return "disk" in verdict.bad and host["disk_warn_percent"] != DISK_WARN_PERCENT_LARGE
    if key == "disk_large":
        return "disk" in verdict.bad and host["disk_warn_percent"] == DISK_WARN_PERCENT_LARGE
    if key == "disk_watch":
        return "disk" in verdict.watch
    if key == "autostart":
        return bool(host["autostart_missing"])
    return False


def _followup_rows(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """「本周处置跟踪」：由风险行按主机展开；日期/负责人/状态**留空**给人填。

    ``hosts`` 为空的风险（如「分区行无法解析」）**没有具体主机**，填显式的
    「（全项目）」而不是空串——表格里留一个空白 IP 会被当成漏填。
    """
    rows: list[dict[str, Any]] = []
    for risk in risks:
        targets = risk["hosts"] or ["（全项目）"]
        for ip in targets:
            rows.append(
                {
                    "ip": ip,
                    "item": risk["item"],
                    "start": "",
                    "end": "",
                    "owner": "",
                    "status": "",
                }
            )
    return rows


def _conclusion(
    window: WeeklyWindow, total: int, collected: int, anomalies: list[dict[str, Any]]
) -> str:
    """「三、本周总体结论」：只用**已有数据**说话，没有数据就直说没有。"""
    if collected == 0:
        return (
            f"{window.label} 内没有采集到任何指标：请检查主机是否启用、SSH 凭据是否可读，"
            "以及服务器在该周是否运行（定时采集在服务器未运行时跳过且不补跑）。"
        )
    counts = {row["key"]: row["count"] for row in anomalies}
    lines = [
        f"本周巡检结论（阈值：内存 {MEMORY_WARN_PERCENT}% / 磁盘 >1T 主机 "
        f"{DISK_WARN_PERCENT_LARGE}%、其余 {DISK_WARN_PERCENT}%）：",
        f"• 内存：命中告警 {counts['memory']} 台；",
        f"• 磁盘：≤1T（或容量未知）主机命中告警 {counts['disk_small']} 台、>1T 主机 {counts['disk_large']} 台，"
        f"另有 {counts['disk_watch']} 台处于警戒档（≥{DISK_WATCH_PERCENT}%）；",
        f"• 自启：{counts['autostart']} 台应用服务器存在运行中但未设开机自启的关键服务。",
        f"本周共纳入 {total} 台已启用主机，其中 {collected} 台在窗口内采到了指标。",
    ]
    return "\n".join(lines)
