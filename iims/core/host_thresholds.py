# iims/core/host_thresholds.py
"""主机容量阈值与结论口径：**全站唯一来源**。

为什么放在 `iims/core`：`iims/core/report.py` 渲染巡检报告的主机分区时也要这套结论，而
`iims/core` **绝不允许 import `iims_server`**（AGENTS.md §2 第 1 条）。所以定义放这里，让
`iims_server` 单向引用（`collector` / `executor` / `web.routes_*` / `reporter` 都读它）。
此前这个数字在 `iims_server/collector/ssh_collector.py`，方向是反的。

三条口径：

1. **磁盘按容量分档**：根分区容量 > 1TB 的主机告警线 85%，其余 80%——大容量主机多出来的
   5% 是留给 binlog / 镜像 / 日志的余量，与运维 SOP 一致；
2. **内存告警线 80%**：此前全站**没有**内存阈值，本次新增；
3. **70% 起算警戒档**：落在 `[70, 告警线)` 之间是 ``watch``（黄标）。容量预警**不改变**
   "这台机器活着"的事实（AGENTS.md §4 第 1 条），所以它只在结论里体现，不改 verdict 的红黄。

``over_80_partitions`` 的语义**不在这里改**：它仍是"采集层按固定 80% 线挑出来的分区清单"
这个**原始事实**（周报模板的「>80%分区」列要的就是它）。分档只发生在**结论层**。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    "MEMORY_WARN_PERCENT",
    "DISK_WATCH_PERCENT",
    "DISK_WARN_PERCENT",
    "DISK_LARGE_CAPACITY_TB",
    "DISK_WARN_PERCENT_LARGE",
    "PartitionUsage",
    "disk_warn_percent",
    "parse_partition_lines",
]

#: 内存告警线（百分比）。
MEMORY_WARN_PERCENT = 80
#: 「警戒档」下限：与告警线之间 = 黄标。
DISK_WATCH_PERCENT = 70
#: 磁盘告警线（百分比）——常规主机。
DISK_WARN_PERCENT = 80
#: 大容量分界，判据是**根分区容量**（``disk_capacity_tb``）。
DISK_LARGE_CAPACITY_TB = 1.0
#: 大容量主机的磁盘告警线（百分比）。
DISK_WARN_PERCENT_LARGE = 85


def _number(value: Any) -> float | None:
    """把指标值收敛成 float；拿不到 / 不是数（文本指标、None、空串）→ ``None``。

    ``bool`` 显式排除：它是 ``int`` 的子类，``True`` 会被当成 1.0 这种"看起来有值"的假数据。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def disk_warn_percent(capacity_tb: Any) -> int:
    """该主机的磁盘告警线（百分比）。

    **拿不到容量 → 用 80**（更严的那档）：宁可多报一条让人去看，也不要因为缺一个容量指标
    就把一台 82% 的机器放过去。
    """
    capacity = _number(capacity_tb)
    if capacity is not None and capacity > DISK_LARGE_CAPACITY_TB:
        return DISK_WARN_PERCENT_LARGE
    return DISK_WARN_PERCENT


@dataclass(frozen=True)
class PartitionUsage:
    """一个分区的使用率（从 `df` 行里解析出来的）。"""

    partition: str
    percent: float


def parse_partition_lines(text: Any) -> tuple[list[PartitionUsage], int]:
    """解析 `df` 行的使用率，返回 ``(使用率列表, 无法解析的行数)``。

    ``over_80_partitions`` / ``partition_usage`` 存的是 ``df`` 的**整行**，形如::

        /dev/mapper/ubuntu--vg-root 197G 152G 36G 81% /

    取使用率的规则是**从左往右第一个以 ``%`` 结尾的字段**，不是 ``parts[-1]``：`df -h` 的
    末列是**挂载点**，而挂载点还可能含空格（此时 ``parts[-2]`` 也是错的）。分区名取
    ``parts[0]``。解析不出来的行**计入畸形容数**，绝不猜值——"这一行读不懂"本身是需要
    被看见的信息。
    """
    usages: list[PartitionUsage] = []
    malformed = 0
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        percent: float | None = None
        for field in parts[1:]:
            if field.endswith("%"):
                try:
                    percent = float(field[:-1])
                except ValueError:
                    percent = None
                break
        if percent is None:
            malformed += 1
            continue
        usages.append(PartitionUsage(partition=parts[0], percent=percent))
    return usages, malformed
