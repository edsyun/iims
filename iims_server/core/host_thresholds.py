# iims_server/core/host_thresholds.py
"""主机容量阈值与结论口径：**全站唯一来源**。

为什么放在 `iims_server/core`：`iims_server/core/report.py` 渲染巡检报告的主机分区时也要这套结论，而
`iims_server/core` **绝不允许 import `iims_server`**（AGENTS.md §2 第 1 条）。所以定义放这里，让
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
from typing import Any, Mapping, NamedTuple

__all__ = [
    "MEMORY_WARN_PERCENT",
    "DISK_WATCH_PERCENT",
    "DISK_WARN_PERCENT",
    "DISK_LARGE_CAPACITY_TB",
    "DISK_WARN_PERCENT_LARGE",
    "KIND_OK",
    "KIND_WATCH",
    "KIND_BAD",
    "KIND_UNKNOWN",
    "HostVerdict",
    "PartitionUsage",
    "disk_warn_percent",
    "metric_level",
    "parse_partition_lines",
    "host_verdict",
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


def metric_level(kind: str, value: Any, capacity_tb: Any = None) -> str:
    """单指标定级：返回 ``KIND_BAD`` / ``KIND_WATCH`` / ``KIND_OK``。

    一览表（监控页 / 巡检报告）的**单元格级**上色判据——与 :func:`host_verdict` 对同一
    指标的定级完全一致（bad 红 / watch 琥珀 / 其余默认），**杜绝**页面表格、报告宽表、
    主机卡片各写一套 80/70（AGENTS.md §4.2：不要在任何地方再写一套阈值）。

    Args:
        kind: ``"memory"`` / ``"disk"`` / ``"partition"``（闭集合，拼错直接 ValueError）。
        value: 使用率百分比；``None`` / 非数返回 ``KIND_UNKNOWN``（调用方渲染「未采集」，
            绝不当成正常）。
        capacity_tb: 根分区容量（TB）。``disk`` / ``partition`` 按它分档告警线
            （>1TB → 85，其余 80）；``memory`` 忽略该参数。

    口径细节：``partition`` 的输入来自 ``over_80_partitions``——采集层固定 80% 线挑出的
    清单（**全部 ≥80%**），所以 80~85% 的区间只会出现在 >1TB 主机（告警线 85）上，
    定级为 watch 提示；≥ 本机告警线即 bad。
    """
    number = _number(value)
    if number is None:
        return KIND_UNKNOWN
    if kind == "memory":
        if number >= MEMORY_WARN_PERCENT:
            return KIND_BAD
        if number >= DISK_WATCH_PERCENT:
            return KIND_WATCH
        return KIND_OK
    if kind == "disk":
        line = disk_warn_percent(capacity_tb)
        if number >= line:
            return KIND_BAD
        if number >= DISK_WATCH_PERCENT:
            return KIND_WATCH
        return KIND_OK
    if kind == "partition":
        line = disk_warn_percent(capacity_tb)
        if number >= line:
            return KIND_BAD
        if number >= DISK_WARN_PERCENT:
            return KIND_WATCH
        return KIND_OK
    raise ValueError(f"未知的指标类别: {kind}")


#: 结论的四种取值（页面的红/黄/绿/灰牌由调用方映射到自己的词表）。
KIND_OK = "ok"
KIND_WATCH = "watch"
KIND_BAD = "bad"
KIND_UNKNOWN = "unknown"


@dataclass(frozen=True)
class HostVerdict:
    """一台主机的容量结论。

    ``detail`` 列出**全部**命中项（用「；」连接），不做"只报第一条"的截断——排查时缺一条
    就等于又跑一趟机器。无命中时是空串。

    ``bad`` / ``watch`` 是**结构化**的命中类别（``"memory"`` / ``"disk"`` / ``"inode"``）：
    周报的「本周建议」要按"命中了哪一项"分派文案，有了它们调用方就不必去 ``detail`` 里
    找字符串（那等于把阈值规则抄第二遍）。
    """

    kind: str
    label: str
    detail: str = ""
    bad: tuple[str, ...] = ()
    watch: tuple[str, ...] = ()


class _Hit(NamedTuple):
    """一条命中：``category`` 是结构化类别（memory/disk/inode）、``phase`` 是它在 ``detail``
    里的相位（1=内存、2=根分区磁盘、3=分区、4=inode）、``label`` 是类别标签（只有告警才有）、
    ``text`` 是说明、``severity`` 是 ``KIND_BAD`` / ``KIND_WATCH``。"""

    category: str
    phase: int
    label: str
    text: str
    severity: str


def host_verdict(summary: Mapping[str, Any] | None) -> HostVerdict:
    """一台主机的容量结论（``bad`` > ``watch`` > ``ok``；没指标 = ``unknown``）。

    ``inode_usage`` **不参与分档**：inode 用量与磁盘容量不是一回事，仍用固定的
    ``DISK_WARN_PERCENT``。``parse_partition_lines`` 的畸形行数**不进结论**——读不懂的行
    会让一台机器平白变黄，而"有 N 行读不懂"该由报告如实说明（周报的摘要里会写），
    不该伪装成容量告警。

    ``detail`` 的拼接顺序按**相位号**（内存 → 根分区磁盘 → 分区 → inode）而非严重度：
    告警与警戒在 ``detail`` 里按相位交错，这是为了让同一台机器在页面、报告与周报里
    每次都是同一串字节。
    """
    if not summary:
        return HostVerdict(KIND_UNKNOWN, "未采集", "")

    warn_line = float(disk_warn_percent(summary.get("disk_capacity_tb")))
    memory = _number(summary.get("memory_usage"))
    disk = _number(summary.get("disk_usage"))
    inode = _number(summary.get("inode_usage"))
    usages, _malformed = parse_partition_lines(summary.get("over_80_partitions"))

    # 每条命中按 1-4 的相位号记录，最后统一排序拼接，于是 detail 顺序**固定**为：
    # 内存 → 根分区磁盘 → 分区（按解析顺序）→ inode（用例会断言这个顺序）。
    # 相位号是承重的：`test_rebuild_is_byte_identical_to_the_written_file` 要求"落盘那份"
    # 与"从 DB 重建那份"逐字节一致，任何依赖 dict 顺序的拼接都会让它随机红。
    hits: list[_Hit] = []

    if memory is not None:
        if memory >= MEMORY_WARN_PERCENT:
            hits.append(_Hit("memory", 1, "内存告警", f"内存 {memory:g}% ≥ {MEMORY_WARN_PERCENT}%", KIND_BAD))
        elif memory >= DISK_WATCH_PERCENT:
            hits.append(_Hit("memory", 1, "", f"内存 {memory:g}% 已达警戒档（{DISK_WATCH_PERCENT}%）", KIND_WATCH))

    if disk is not None:
        if disk >= warn_line:
            hits.append(_Hit("disk", 2, "磁盘告警", f"根分区磁盘 {disk:g}% ≥ {warn_line:g}%", KIND_BAD))
        elif disk >= DISK_WATCH_PERCENT:
            hits.append(_Hit("disk", 2, "", f"根分区磁盘 {disk:g}% 已达警戒档（{DISK_WATCH_PERCENT}%）", KIND_WATCH))

    for usage in usages:
        if usage.percent >= warn_line:
            hits.append(
                _Hit("disk", 3, "磁盘告警", f"分区 {usage.partition} {usage.percent:g}% ≥ {warn_line:g}%", KIND_BAD)
            )

    if inode is not None and inode >= DISK_WARN_PERCENT:
        hits.append(_Hit("inode", 4, "", f"根分区 inode {inode:g}% ≥ {DISK_WARN_PERCENT}%", KIND_WATCH))

    bad_hits = [hit for hit in hits if hit.severity == KIND_BAD]
    watch_hits = [hit for hit in hits if hit.severity == KIND_WATCH]

    if not bad_hits and not watch_hits:
        return HostVerdict(KIND_OK, "正常", "")

    # 拼接顺序按相位号，与命中项的严重度无关（告警与警戒在 detail 里按相位交错）。
    detail = "；".join(hit.text for hit in sorted(hits, key=lambda hit: hit.phase))
    bad = tuple(dict.fromkeys(hit.category for hit in bad_hits))
    watch = tuple(dict.fromkeys(hit.category for hit in watch_hits))

    if bad_hits:
        # 类别标签（内存告警 / 磁盘告警）去重后取**第一个**当 label。
        labels = list(dict.fromkeys(hit.label for hit in bad_hits))
        return HostVerdict(KIND_BAD, labels[0], detail, bad, watch)

    return HostVerdict(KIND_WATCH, "inode 偏高" if watch == ("inode",) else "容量警戒", detail, (), watch)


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
    末列是**挂载点**，而挂载点还可能含空格（此时 ``parts[-2]`` 也是错的）。查找**从第二个
    字段起**，避免把分区名本身当成使用率——退化输入 ``"81%"`` 这种单字段行必须判为畸形。
    分区名取 ``parts[0]``。解析不出来的行**计入畸形行数**，绝不猜值——"这一行读不懂"本身
    是需要被看见的信息。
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
