"""iims_server/collector/__init__.py — SSH 采集模块。

对外只暴露采集入口与数据类。**刻意不再导出 `parse_hosts_json`**：服务端的主机清单
唯一权威是 SQLite 的 ``host_assets`` 表（AGENTS.md §3），"从 json 文件读主机"是一条
没有任何调用点的死路径（规划 §0 的 F11）。
"""

from .ssh_collector import (
    COLLECTION_COMMANDS,
    HOST_DISK_WARN_PERCENT,
    CollectCredentials,
    HostInfo,
    MetricResult,
    MetricSpec,
    parse_metric_output,
    collect_all_hosts,
    collect_host_metrics,
)

__all__ = [
    "COLLECTION_COMMANDS",
    "HOST_DISK_WARN_PERCENT",
    "CollectCredentials",
    "HostInfo",
    "MetricResult",
    "MetricSpec",
    "parse_metric_output",
    "collect_all_hosts",
    "collect_host_metrics",
]
