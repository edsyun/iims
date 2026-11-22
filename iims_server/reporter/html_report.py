"""iims_server/reporter/html_report.py — 主机巡检 HTML 报告生成器。

生成自包含 HTML 报告（CSS 内联，无需外部资源），适配桌面和移动端浏览器。

报告结构：
┌─────────────────────────────────────────────┐
│  零售终端平台日常运维巡检报告                │
│  生成时间：2026-09-17 10:30                 │
│  项目：{scope}                              │
├─────────────────────────────────────────────┤
│  一、主机资产概览                            │
│  ├─ 应用服务器（4 台）                      │
│  ├─ 数据库服务器（2 台）                    │
│  └─ 中间件服务器（1 台）                    │
├─────────────────────────────────────────────┤
│  二、主机详细指标                            │
│  ├─ 10.196.104.4（应用服务器）              │
│  │  ├─ 系统：Ubuntu 22.04 LTS              │
│  │  ├─ 内核：5.15.0-91-generic             │
│  │  ├─ CPU：8 核，使用率 45.5%             │
│  │  ├─ 内存：32 GB，使用率 62.3%           │
│  │  ├─ 磁盘：1 TB，使用率 58.7%            │
│  │  ├─ Inode：32.1%                        │
│  │  ├─ 多分区：/dev/sda1 45%, /dev/sdb1 78%│
│  │  └─ 部署应用：nginx, postgresql         │
│  └─ 10.196.104.8（数据库服务器）            │
│     └─ ...                                 │
├─────────────────────────────────────────────┤
│  三、异常分区告警（按容量分档：80% / 85%）   │
│  ├─ 10.196.104.8 /dev/sdb1 85.3%           │
│  └─ ...                                    │
└─────────────────────────────────────────────┘
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from iims_server.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WARN_PERCENT_LARGE,
    DISK_WATCH_PERCENT,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    parse_partition_lines,
)

__all__ = ["generate_monitoring_report"]


def generate_monitoring_report(
    project_id: str,
    host_summaries: list[dict[str, Any]],
) -> str:
    """生成主机巡检 HTML 报告。

    Args:
        project_id: 项目 slug。
        host_summaries: [{asset: {ip, type, environment, notes}, summary: {metric: value}}]

    Returns:
        自包含 HTML 字符串。
    """
    # 「生成时间」是给人看的，用**本地时间**（与 `models.now_text()` 同口径）。
    # 曾写成 `datetime.utcnow()`：报告上会显示比北京时间早 8 小时的时间，运维对不上。
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 按类型分组
    groups: dict[str, list[dict[str, Any]]] = {}
    for hs in host_summaries:
        asset = hs["asset"]
        type_name = asset.get("type", "未知")
        if type_name not in groups:
            groups[type_name] = []
        groups[type_name].append(hs)

    # 生成主机资产概览
    asset_overview = _generate_asset_overview(groups)

    # 生成主机详细指标
    host_details = _generate_host_details(groups)

    # 生成异常分区告警
    partition_alerts = _generate_partition_alerts(host_summaries)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>零售终端平台日常运维巡检报告</title>
    <style>
        /* 基础样式 */
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            line-height: 1.6;
            color: #333;
            background: #f5f5f5;
            padding: 20px;
        }}
        .container {{
            max-width: 1200px;
            margin: 0 auto;
            background: #fff;
            border-radius: 8px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
            padding: 30px;
        }}
        h1 {{
            text-align: center;
            color: #1a73e8;
            margin-bottom: 10px;
            font-size: 24px;
        }}
        .report-info {{
            text-align: center;
            color: #666;
            margin-bottom: 30px;
            font-size: 14px;
        }}
        h2 {{
            color: #333;
            border-bottom: 2px solid #1a73e8;
            padding-bottom: 8px;
            margin: 30px 0 20px;
            font-size: 20px;
        }}
        h3 {{
            color: #555;
            margin: 20px 0 15px;
            font-size: 18px;
        }}

        /* 资产概览 */
        .asset-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 15px;
            margin-bottom: 20px;
        }}
        .asset-card {{
            background: #f8f9fa;
            border-left: 4px solid #1a73e8;
            padding: 15px;
            border-radius: 4px;
        }}
        .asset-card .type {{
            font-weight: bold;
            color: #1a73e8;
        }}
        .asset-card .count {{
            font-size: 24px;
            color: #333;
        }}
        /* 口径说明：比正文弱一档，避免被当成告警 */
        .muted {{
            color: #666;
            font-size: 14px;
        }}

        /* 主机详情 */
        .host-card {{
            background: #fff;
            border: 1px solid #e0e0e0;
            border-radius: 6px;
            padding: 20px;
            margin-bottom: 15px;
        }}
        .host-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 15px;
            padding-bottom: 10px;
            border-bottom: 1px solid #e0e0e0;
        }}
        .host-ip {{
            font-size: 18px;
            font-weight: bold;
            color: #1a73e8;
        }}
        .host-type {{
            background: #e8f0fe;
            color: #1a73e8;
            padding: 4px 12px;
            border-radius: 12px;
            font-size: 12px;
        }}
        .metrics-grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
            gap: 10px;
        }}
        .metric-item {{
            display: flex;
            justify-content: space-between;
            padding: 8px 12px;
            background: #f8f9fa;
            border-radius: 4px;
        }}
        .metric-label {{
            color: #666;
        }}
        .metric-value {{
            font-weight: bold;
            color: #333;
        }}
        .metric-value.ok {{ color: #0d9488; }}
        .metric-value.warn {{ color: #f59e0b; }}
        .metric-value.fail {{ color: #dc2626; }}

        /* 异常分区 */
        .alert-list {{
            list-style: none;
        }}
        .alert-item {{
            background: #fef2f2;
            border-left: 4px solid #dc2626;
            padding: 10px 15px;
            margin-bottom: 8px;
            border-radius: 4px;
        }}
        .alert-item .ip {{
            font-weight: bold;
            color: #dc2626;
        }}
        .alert-item .partition {{
            color: #333;
        }}
        .alert-item .usage {{
            font-weight: bold;
            color: #dc2626;
        }}

        /* 响应式 */
        @media (max-width: 768px) {{
            .container {{ padding: 15px; }}
            h1 {{ font-size: 20px; }}
            .metrics-grid {{ grid-template-columns: 1fr; }}
        }}
    </style>
</head>
<body>
    <div class="container">
        <h1>零售终端平台日常运维巡检报告</h1>
        <div class="report-info">
            <p>生成时间：{now}</p>
            <p>项目：{project_id}</p>
        </div>

        {asset_overview}

        <p class="muted">口径：本报告只含<b>启用</b>的主机；停用主机不纳入巡检范围。</p>

        <h2>二、主机详细指标</h2>
        {host_details}

        {partition_alerts}
    </div>
</body>
</html>"""

    return html


def _generate_asset_overview(groups: dict[str, list[dict[str, Any]]]) -> str:
    """生成主机资产概览 HTML。"""
    cards = []
    for type_name, hosts in sorted(groups.items()):
        cards.append(f"""
        <div class="asset-card">
            <div class="type">{type_name}</div>
            <div class="count">{len(hosts)} 台</div>
        </div>""")

    return f"""
        <h2>一、主机资产概览</h2>
        <div class="asset-grid">
            {''.join(cards)}
        </div>"""


def _generate_host_details(groups: dict[str, list[dict[str, Any]]]) -> str:
    """生成主机详细指标 HTML。"""
    host_cards = []

    for type_name, hosts in sorted(groups.items()):
        for hs in hosts:
            asset = hs["asset"]
            summary = hs.get("summary", {})

            # 解析指标
            system_type = summary.get("system_type", "-")
            kernel_version = summary.get("kernel_version", "-")
            cpu_cores = summary.get("cpu_cores")
            cpu_usage = summary.get("cpu_usage")
            memory_capacity = summary.get("memory_capacity_gb")
            memory_usage = summary.get("memory_usage")
            disk_capacity = summary.get("disk_capacity_tb")
            disk_usage = summary.get("disk_usage")
            inode_usage = summary.get("inode_usage")
            cpu_loadavg = summary.get("cpu_loadavg")
            partition_usage = summary.get("partition_usage", "-")
            deployed_apps = summary.get("deployed_apps", "-")

            # 构建指标列表
            metrics_html = ""
            if cpu_cores:
                metrics_html += _metric_row("CPU 核心数", f"{cpu_cores} 核")
            if cpu_usage is not None:
                metrics_html += _metric_row(
                    "CPU 使用率", f"{cpu_usage:.1f}%", _usage_class("cpu_usage", cpu_usage, summary)
                )
            if memory_capacity:
                metrics_html += _metric_row("内存容量", f"{memory_capacity} GB")
            if memory_usage is not None:
                metrics_html += _metric_row(
                    "内存使用率", f"{memory_usage:.1f}%", _usage_class("memory_usage", memory_usage, summary)
                )
            if disk_capacity:
                metrics_html += _metric_row("磁盘容量", f"{disk_capacity} TB")
            if disk_usage is not None:
                metrics_html += _metric_row(
                    "磁盘使用率", f"{disk_usage:.1f}%", _usage_class("disk_usage", disk_usage, summary)
                )
            if inode_usage is not None:
                metrics_html += _metric_row(
                    "Inode 使用率", f"{inode_usage:.1f}%", _usage_class("inode_usage", inode_usage, summary)
                )
            if cpu_loadavg:
                metrics_html += _metric_row("CPU 平均负载", f"{cpu_loadavg:.2f}")
            if partition_usage and partition_usage != "-":
                metrics_html += _metric_row("多分区使用率", partition_usage)
            if deployed_apps and deployed_apps != "-":
                apps = deployed_apps.split("\n")
                apps_display = ", ".join(apps[:5])  # 最多显示 5 个
                if len(apps) > 5:
                    apps_display += f" ... (共{len(apps)}个)"
                metrics_html += _metric_row("部署应用", apps_display)

            host_card = f"""
            <div class="host-card">
                <div class="host-header">
                    <span class="host-ip">{asset['ip']}</span>
                    <span class="host-type">{asset['type']}</span>
                </div>
                <div class="metrics-grid">
                    {_metric_row("系统类型", system_type)}
                    {_metric_row("内核版本", kernel_version)}
                    {metrics_html}
                </div>
            </div>"""
            host_cards.append(host_card)

    return f"""
        {''.join(host_cards)}"""


def _generate_partition_alerts(host_summaries: list[dict[str, Any]]) -> str:
    """生成异常分区告警 HTML。

    使用率由 ``core.host_thresholds.parse_partition_lines`` 解析——**共享一份实现**，
    绝不在这里再写一遍 ``split()`` 取列（这里曾用 ``parts[-1]``，把**挂载点**当成了使用率）。
    """
    alerts = []
    unparsed = 0

    for hs in host_summaries:
        summary = hs.get("summary", {})
        ip = hs["asset"]["ip"]
        # 采集层的 `over_80_partitions` 是按**固定 80%** 线挑出来的原始清单（语义不许改），
        # 这里必须按**该主机的分档线**再过滤一次：否则 >1T 主机的 80~84% 会在监控页徽标是
        # 「正常」、在报告里却被列成「异常分区」——同一台机器两处结论打架。
        line = disk_warn_percent(summary.get("disk_capacity_tb"))
        usages, malformed = parse_partition_lines(summary.get("over_80_partitions"))
        unparsed += malformed
        for usage in usages:
            if usage.percent < line:
                # >1T 主机的 80~84% 是"警戒档"，不是异常（与 host_verdict 同口径）
                continue
            alerts.append(f"""
                    <li class="alert-item">
                        <span class="ip">{ip}</span>
                        <span class="partition">{usage.partition}</span>
                        <span class="usage">{usage.percent:g}%</span>
                    </li>""")

    if not alerts and not unparsed:
        return ""

    note = f"<p class=\"muted\">{unparsed} 个分区行无法解析，未计入本表。</p>" if unparsed else ""

    if not alerts:
        # 一条告警都没有时**不挂**"异常分区告警"标题：标题 + 空 `<ul>` 是误导（警戒档不是异常）。
        # 只有读不懂的畸形行仍要如实说明——那是需要被看见的信息。
        return note

    return f"""
        <h2>三、异常分区告警（按容量分档：&gt;1T 主机 {DISK_WARN_PERCENT_LARGE}%、其余 {DISK_WARN_PERCENT}%）</h2>
        <ul class="alert-list">
            {''.join(alerts)}
        </ul>{note}"""


def _metric_row(label: str, value: str, status_class: str = "") -> str:
    """生成单个指标行 HTML。"""
    return f"""
                <div class="metric-item">
                    <span class="metric-label">{label}</span>
                    <span class="metric-value {status_class}">{value}</span>
                </div>"""


def _usage_class(metric: str, usage: float, summary: Mapping[str, Any]) -> str:
    """单个使用率指标的样式类：**与 `host_verdict` 对该指标的定级一致**。

    - 到线即 ``bad`` 级的指标（``memory_usage`` / ``disk_usage``）→ ``fail``（红）；
    - 到线只到 ``watch`` 级的指标（``inode_usage``，`host_verdict` 从不因它把整机判 bad）→ ``warn``（琥珀）；
    - 内存/磁盘的 ``[70, 告警线)`` 警戒档 → ``warn``；
    - ``inode_usage`` **没有** 70% 警戒档（与 `host_verdict`、列表页、对比页同口径）；
    - ``cpu_usage`` 等非容量指标一律 ``ok``（CPU 不是容量指标，此前它也会被染红）。
    """
    if metric == "memory_usage":
        line, severe = MEMORY_WARN_PERCENT, True
    elif metric == "disk_usage":
        line, severe = disk_warn_percent(summary.get("disk_capacity_tb")), True
    elif metric == "inode_usage":
        line, severe = DISK_WARN_PERCENT, False
    else:
        return "ok"

    if usage >= line:
        return "fail" if severe else "warn"
    if not severe:
        return "ok"
    return "warn" if usage >= DISK_WATCH_PERCENT else "ok"
