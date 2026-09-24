# 主机阈值全站统一分档 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把主机容量阈值从"单一 80%"改成**按容量分档的唯一口径**（内存 80% / 磁盘 >1T→85%、其余 80% / 70% 起警戒档），并让页面徽标、对比页红黄牌、HTML 报告、巡检报告的主机分区**全部读同一个来源**。

**Architecture:** 新增 `iims/core/host_thresholds.py` 作为唯一来源（放 `core` 是硬约束：`core/report.py` 要用它，而 `iims/core` 不许 import `iims_server`）。`iims_server` 的各消费点单向引用它；`collector/ssh_collector.py` 的同名常量变成别名，采集命令与既有 import 一个字不改。分档只发生在**结论层**——`over_80_partitions` 保持"采集层按固定 80% 线挑出的分区清单"这个原始事实语义。

**Tech Stack:** Python 3.11 / 纯函数（无新依赖）/ pytest（`.venv311`）

**Spec:** `docs/superpowers/specs/2026-09-19-weekly-inspection-report-design.md` §1、§5（本计划是它的前半：§1 + 行为变更；后半周报导出见 `2026-09-19-weekly-inspection-report.md`）

---

## 文件结构

| 文件 | 职责 | 变更 |
| --- | --- | --- |
| `iims/core/host_thresholds.py` | 阈值的**唯一定义处** + `df` 行解析 + `host_verdict` 纯函数 | **新建** |
| `iims/core/report.py` | 巡检报告渲染（主机分区的行配色改读 verdict） | 改 `_host_row_class` |
| `iims_server/collector/ssh_collector.py` | SSH 采集清单；常量改为别名 | 改常量定义 |
| `iims_server/executor.py` | 巡检轮次编排；主机摘装配 | 去 `over_threshold`、删 `_over_threshold_partitions` |
| `iims_server/web/routes_projects.py` | 项目页主机卡片摘要 | 改 `host_run_summary._class` |
| `iims_server/web/routes_monitoring.py` | 监控页徽标 / 对比页红黄牌 / 详情页 | 改 `_host_status`、`_compare_cell_kind`、删死参数 |
| `iims_server/reporter/html_report.py` | 主机监控 HTML 报告 | 改 `_usage_class`、`_generate_partition_alerts`（修 bug） |
| `iims_server/web/templates/host_compare.html`、`project_monitoring.html` | 阈值文案 | 改成静态分档说明 |
| `tests/test_core_host_thresholds.py` | 阈值与解析的边界用例 | **新建** |

**为什么 `_host_status` 继续返回 `bad/warn/ok/unknown` 这套词**：模板与 CSS 已经按它们写好了（`alerting` 那行的计数也数 `kind == "bad"`）。verdict 的 `watch/bad` 只做**映射**（`watch→warn`、`bad→bad`），label/detail 直接取 verdict —— 这样"内存 ≥80% 也算 alerting"自动成立，而模板一行不用改。

---

## Task 1: 阈值常量 + `df` 行解析

**Files:**
- Create: `iims/core/host_thresholds.py`
- Test: `tests/test_core_host_thresholds.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/test_core_host_thresholds.py
"""`iims.core.host_thresholds`：主机容量阈值的**唯一来源**。

这里的每一条都是**边界**用例，不是 happy path——分档口径写错时页面、HTML 报告与周报会
一起错，而且错得很安静（少报一条告警）。
"""

from __future__ import annotations

import pytest

from iims.core import host_thresholds as ht


def test_large_capacity_uses_the_85_line():
    assert ht.disk_warn_percent(2.0) == ht.DISK_WARN_PERCENT_LARGE
    assert ht.disk_warn_percent(1.01) == ht.DISK_WARN_PERCENT_LARGE


def test_exactly_one_tb_is_not_large():
    """口径是「**>**1T 主机 85%」——恰好 1.0TB 走 80%，边界不能含糊。"""
    assert ht.disk_warn_percent(1.0) == ht.DISK_WARN_PERCENT
    assert ht.disk_warn_percent(0.7) == ht.DISK_WARN_PERCENT


def test_missing_or_bogus_capacity_falls_back_to_the_stricter_line():
    """拿不到容量 → 用 80（宁可多报一条，也不要放过一台 82% 的机器）。"""
    for bogus in (None, "", "-", "2048", object(), True):
        assert ht.disk_warn_percent(bogus) == ht.DISK_WARN_PERCENT


def test_parse_partition_lines_takes_the_percent_field_not_the_mount_point():
    """**回归**：`html_report` 曾把 `df` 行的末列（挂载点）当使用率显示。"""
    text = (
        "/dev/mapper/ubuntu--vg-root 197G 152G 36G 81% /\n"
        "/dev/vdb 40G 30G 8G 75% /data"
    )
    usages, malformed = ht.parse_partition_lines(text)
    assert malformed == 0
    assert [(u.partition, u.percent) for u in usages] == [
        ("/dev/mapper/ubuntu--vg-root", 81.0),
        ("/dev/vdb", 75.0),
    ]


def test_parse_partition_lines_survives_a_mount_point_with_spaces():
    usages, malformed = ht.parse_partition_lines("/dev/sda1 100G 90G 5G 92% /mnt/my data")
    assert malformed == 0
    assert [(u.partition, u.percent) for u in usages] == [("/dev/sda1", 92.0)]


def test_parse_partition_lines_counts_malformed_lines_without_guessing():
    usages, malformed = ht.parse_partition_lines("/dev/sda1\n\n/dev/sdb1 1G 1G 1G 55% /x")
    assert malformed == 1
    assert [u.partition for u in usages] == ["/dev/sdb1"]


def test_parse_partition_lines_accepts_none_and_empty():
    assert ht.parse_partition_lines(None) == ([], 0)
    assert ht.parse_partition_lines("") == ([], 0)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_core_host_thresholds.py -q`
Expected: FAIL —— `ModuleNotFoundError: No module named 'iims.core.host_thresholds'`

- [ ] **Step 3: 写实现**

```python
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
from typing import Any, Mapping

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
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_core_host_thresholds.py -q`
Expected: `7 passed`

- [ ] **Step 5: 提交**

```bash
git add iims/core/host_thresholds.py tests/test_core_host_thresholds.py
git commit -m "feat(core): 主机阈值唯一来源 + df 行解析（修挂载点当使用率的 bug）"
```

---

## Task 2: `host_verdict` 结论函数

**Files:**
- Modify: `iims/core/host_thresholds.py`
- Test: `tests/test_core_host_thresholds.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_core_host_thresholds.py`）

```python
def _summary(**over: object) -> dict:
    """一台"处处正常"的主机摘（0.5TB 根分区），用例只覆盖自己关心的那项。"""
    base: dict = {
        "disk_capacity_tb": 0.5,
        "memory_usage": 10.0,
        "disk_usage": 10.0,
        "inode_usage": 1.0,
    }
    base.update(over)
    return base


def test_no_summary_is_unknown():
    assert ht.host_verdict(None).kind == ht.KIND_UNKNOWN
    assert ht.host_verdict({}).label == "未采集"


def test_memory_over_the_line_is_bad():
    verdict = ht.host_verdict(_summary(memory_usage=80.0))
    assert (verdict.kind, verdict.label) == (ht.KIND_BAD, "内存告警")
    assert "内存 80%" in verdict.detail


def test_disk_bad_is_tiered_by_capacity():
    """恰好到线算超（与既有用例"恰好等于阈值也算超"同一条口径）。"""
    small = ht.host_verdict(_summary(disk_capacity_tb=0.5, disk_usage=80.0))
    large = ht.host_verdict(_summary(disk_capacity_tb=2.0, disk_usage=85.0))
    assert small.kind == ht.KIND_BAD
    assert large.kind == ht.KIND_BAD
    # >1T 主机在 85% 以下只是警戒档，不再告警（本次行为变更的核心）
    assert ht.host_verdict(_summary(disk_capacity_tb=2.0, disk_usage=84.9)).kind == ht.KIND_WATCH
    assert ht.host_verdict(_summary(disk_capacity_tb=2.0, disk_usage=82.0)).label == "容量警戒"


def test_partition_over_its_own_tiered_line_is_bad():
    verdict = ht.host_verdict(
        _summary(
            disk_capacity_tb=2.0,
            over_80_partitions="/dev/vdb 40G 36G 2G 86% /data",
        )
    )
    assert verdict.kind == ht.KIND_BAD
    assert "/dev/vdb" in verdict.detail and "86%" in verdict.detail


def test_watch_band_and_inode_are_yellow():
    assert ht.host_verdict(_summary(memory_usage=75.0)).kind == ht.KIND_WATCH
    assert ht.host_verdict(_summary(disk_usage=70.0)).kind == ht.KIND_WATCH
    assert ht.host_verdict(_summary(inode_usage=80.0)).label == "inode 偏高"


def test_bad_wins_over_watch_and_detail_lists_every_hit_in_a_fixed_order():
    """detail 顺序 = 内存 → 根分区磁盘 → 分区 → inode。

    顺序固定是**承重的**：`test_rebuild_is_byte_identical_to_the_written_file` 要求
    "落盘那份"与"从 DB 重建那份"逐字节一致，任何依赖 dict 顺序的拼接都会让它随机红。
    """
    verdict = ht.host_verdict(
        _summary(
            memory_usage=90.0,
            disk_usage=72.0,
            inode_usage=88.0,
            over_80_partitions="/dev/vdb 40G 36G 2G 86% /data",
        )
    )
    assert verdict.kind == ht.KIND_BAD
    assert verdict.label == "内存告警"
    assert verdict.detail.index("内存") < verdict.detail.index("根分区磁盘")
    assert verdict.detail.index("根分区磁盘") < verdict.detail.index("分区 /dev/vdb")
    assert verdict.detail.index("分区 /dev/vdb") < verdict.detail.index("inode")


def test_healthy_host_is_ok():
    verdict = ht.host_verdict(_summary())
    assert (verdict.kind, verdict.label, verdict.detail) == (ht.KIND_OK, "正常", "")


def test_verdict_ignores_text_metrics_and_malformed_partition_lines():
    """文本值（或读不懂的行）不能把主机判成异常，也不能被当成 0。"""
    verdict = ht.host_verdict(
        _summary(memory_usage="76%", disk_usage=None, over_80_partitions="/dev/sda1")
    )
    assert verdict.kind == ht.KIND_OK
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_core_host_thresholds.py -q -k verdict`
Expected: FAIL —— `AttributeError: module 'iims.core.host_thresholds' has no attribute 'KIND_UNKNOWN'`

- [ ] **Step 3: 写实现**（追加到 `iims/core/host_thresholds.py`，并更新 `__all__`）

把 `__all__` 换成：

```python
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
    "parse_partition_lines",
    "host_verdict",
]
```

在 `disk_warn_percent` 之后插入：

```python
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


def host_verdict(summary: Mapping[str, Any] | None) -> HostVerdict:
    """一台主机的容量结论（``bad`` > ``watch`` > ``ok``；没指标 = ``unknown``）。

    ⚠️ **本样例曾是错的（已按实测修正）**：早先那版把命中分成 ``bad_hits`` / ``watch_hits``
    两个列表、`detail` 先拼全部 bad 再拼全部 watch，于是"根分区磁盘落在警戒档"会被排到
    "某个分区告警"之后，**违反本任务自己的顺序用例**（实测 `assert 35 < 13`）。
    正确做法是给每条命中记一个**相位号**（内存 1 → 根分区磁盘 2 → 分区 3 → inode 4），
    最后统一按相位排序拼接 —— 告警与警戒在 `detail` 里**按相位交错**，与严重度无关。

    ``inode_usage`` **不参与分档**：inode 用量与磁盘容量不是一回事，仍用固定的
    ``DISK_WARN_PERCENT``。``parse_partition_lines`` 的畸形行数**不进结论**。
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
    hits: list[tuple[str, int, str, str, str]] = []  # (类别, 相位, 类别标签, 说明, 严重度)

    if memory is not None:
        if memory >= MEMORY_WARN_PERCENT:
            hits.append(("memory", 1, "内存告警", f"内存 {memory:g}% ≥ {MEMORY_WARN_PERCENT}%", KIND_BAD))
        elif memory >= DISK_WATCH_PERCENT:
            hits.append(("memory", 1, "", f"内存 {memory:g}% 已达警戒档（{DISK_WATCH_PERCENT}%）", KIND_WATCH))

    if disk is not None:
        if disk >= warn_line:
            hits.append(("disk", 2, "磁盘告警", f"根分区磁盘 {disk:g}% ≥ {warn_line:g}%", KIND_BAD))
        elif disk >= DISK_WATCH_PERCENT:
            hits.append(("disk", 2, "", f"根分区磁盘 {disk:g}% 已达警戒档（{DISK_WATCH_PERCENT}%）", KIND_WATCH))

    for usage in usages:
        if usage.percent >= warn_line:
            hits.append(
                ("disk", 3, "磁盘告警", f"分区 {usage.partition} {usage.percent:g}% ≥ {warn_line:g}%", KIND_BAD)
            )

    if inode is not None and inode >= DISK_WARN_PERCENT:
        hits.append(("inode", 4, "", f"根分区 inode {inode:g}% ≥ {DISK_WARN_PERCENT}%", KIND_WATCH))

    bad_hits = [hit for hit in hits if hit[4] == KIND_BAD]
    watch_hits = [hit for hit in hits if hit[4] == KIND_WATCH]

    if not bad_hits and not watch_hits:
        return HostVerdict(KIND_OK, "正常", "")

    # 拼接顺序按相位号，与命中项的严重度无关（告警与警戒在 detail 里按相位交错）。
    detail = "；".join(text for _c, _p, _l, text, _s in sorted(hits, key=lambda hit: hit[1]))
    bad = tuple(dict.fromkeys(category for category, _p, _l, _t, _s in bad_hits))
    watch = tuple(dict.fromkeys(category for category, _p, _l, _t, _s in watch_hits))

    if bad_hits:
        # 类别标签（内存告警 / 磁盘告警）去重后取**第一个**当 label。
        labels = list(dict.fromkeys(label for _c, _p, label, _t, _s in bad_hits))
        return HostVerdict(KIND_BAD, labels[0], detail, bad, watch)

    return HostVerdict(KIND_WATCH, "inode 偏高" if watch == ("inode",) else "容量警戒", detail, (), watch)
```

- [ ] **Step 3b: 补两条结构化类别的断言**（追加到同一测试文件）

```python
def test_verdict_exposes_structured_hit_categories():
    """周报按 ``bad`` / ``watch`` 分派建议文案，不靠在 detail 里找字符串。"""
    both = ht.host_verdict(_summary(memory_usage=90.0, disk_usage=90.0, inode_usage=90.0))
    assert both.bad == ("memory", "disk")
    assert both.watch == ("inode",)

    only_disk = ht.host_verdict(
        _summary(over_80_partitions="/dev/vdb 40G 36G 2G 86% /data", disk_capacity_tb=0.5)
    )
    assert only_disk.bad == ("disk",)

    assert ht.host_verdict(_summary()).bad == ()
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_core_host_thresholds.py -q`
Expected: `16 passed`（Task 1 的 7 条 + 本任务的 9 条）

- [ ] **Step 5: 提交**

```bash
git add iims/core/host_thresholds.py tests/test_core_host_thresholds.py
git commit -m "feat(core): host_verdict 结论函数（bad>watch>ok，detail 顺序固定）"
```

---

## Task 3: 采集层常量收口为别名

**Files:**
- Modify: `iims_server/collector/ssh_collector.py:54-57`（常量定义）、文件顶部 import

- [ ] **Step 1: 改常量定义**

把

```python
#: 磁盘/分区"偏高"的唯一阈值（百分比）。**只此一处**：``over_80_partitions`` 的命令由它
#: 生成，页面红牌也读它。刻意**不**放进 ``core/config.py``——那是已冻结的桌面层，
#: 而且把同一个数字放三处比放一处更容易出事（规划 §0 的 F12）。
HOST_DISK_WARN_PERCENT = 80
```

换成

```python
#: 磁盘/分区"偏高"的**采集线**（百分比）。定义已收口到 ``iims.core.host_thresholds``
#: ——**全站唯一来源**：``core/report.py`` 也要用它，而 ``iims/core`` 不许 import
#: ``iims_server``（AGENTS.md §2 第 1 条），所以定义只能在 core 那边。这里保留同名别名，
#: 采集命令（``over_80_partitions``）与既有的 ``from ... import HOST_DISK_WARN_PERCENT``
#: 一个字都不用改。"同一个数字只有一处"这条（规划 §0 的 F12）依然成立。
HOST_DISK_WARN_PERCENT = _DISK_WARN_PERCENT
```

并在文件顶部的 `from __future__ import annotations` 之后、其余 import 之前加一行：

```python
from iims.core.host_thresholds import DISK_WARN_PERCENT as _DISK_WARN_PERCENT
```

- [ ] **Step 2: 跑采集层测试确认没打破既有契约**

Run: `.venv311/bin/python -m pytest tests/test_server_ssh_collector.py tests/test_server_host_collect.py -q`
Expected: 全过（其中 `test_over_threshold_command_is_built_from_the_single_threshold_constant` 断言 `sc.HOST_DISK_WARN_PERCENT == 80`，别名同样满足）

- [ ] **Step 3: 提交**

```bash
git add iims_server/collector/ssh_collector.py
git commit -m "refactor(collector): 磁盘阈值定义收口到 iims.core.host_thresholds（保留同名别名）"
```

---

## Task 4: 巡检报告主机行的配色改读 verdict

**Files:**
- Modify: `iims/core/report.py`（import + `_host_row_class`）
- Test: `tests/test_server_report_merge.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_report_merge.py` 末尾）

```python
def test_host_row_class_reads_the_verdict_not_a_stored_flag():
    """配色不再依赖 `over_threshold`（该字段已不再产出/落库），而是**现算** verdict。

    ⚠️ 行配色只有 ok/warn/fail 三档，所以"分档"在**这一层**的表现是：
    <1T 82%（告警 bad）与 >1T 82%（警戒 watch）**都是黄**——真正区分两者的是
    `host_verdict().kind`，由 `tests/test_core_host_thresholds.py` 钉。
    （计划初稿曾在这里断言 >1T 82% 是 "ok"，那是把"不再告警"错当成"正常"了。）
    """
    from iims.core.report import _host_row_class

    def host(capacity, disk):  # noqa: ANN001, ANN202
        return {"summary": {"disk_capacity_tb": capacity, "disk_usage": disk}}

    assert _host_row_class(host(0.5, 82.0)) == "warn"      # <1T：bad → 黄
    assert _host_row_class(host(2.0, 82.0)) == "warn"      # >1T：watch → 仍黄
    assert _host_row_class(host(0.5, 50.0)) == "ok"
    assert _host_row_class({"summary": {}}) == "fail"      # 没采到 → 红
    # 旧的 `over_threshold` 字段**不得**再影响配色：没摘就是"未采集" → 红
    assert _host_row_class({"summary": {}, "over_threshold": "/dev/vdb 90% /"}) == "fail"


def test_host_row_class_flags_memory_now():
    """内存阈值是本次新增的：此前 85% 的内存在这张表里是绿的。"""
    from iims.core.report import _host_row_class

    assert _host_row_class({"summary": {"memory_usage": 85.0}}) == "warn"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q -k host_row_class`
Expected: FAIL —— 两条都会红：旧逻辑读的是 `over_threshold`（缺该键），所以
`{"summary": {}, "over_threshold": ...}` 会返回 `"fail"`（碰巧对）但 `host(0.5, 82.0)` 返回 `"ok"`（应为 warn）；
`test_host_row_class_flags_memory_now` 必然失败（旧逻辑完全不看内存）。

- [ ] **Step 3: 改实现**

`iims/core/report.py` 顶部 import 区加：

```python
from .host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH, host_verdict
```

把 `_host_row_class` 换成：

```python
def _host_row_class(host: dict) -> str:
    """主机行样式类：容量命中 → warn（黄）；没采到指标 → fail（红）；否则 ok。

    **与 HTTP/DB 同一条口径**：容量预警不改变"这台主机活着"的事实，只是黄色标记
    （AGENTS.md §4 第 1 条）。红只留给"压根没采到"。
    判据来自 `host_thresholds.host_verdict`——**现算**，不读任何落库的派生字段。
    """
    kind = host_verdict(host.get("summary")).kind
    if kind == KIND_UNKNOWN:
        return "fail"
    return "warn" if kind in (KIND_WATCH, KIND_BAD) else "ok"
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q`
Expected: 全过

- [ ] **Step 5: 提交**

```bash
git add iims/core/report.py tests/test_server_report_merge.py
git commit -m "feat(report): 主机行配色改读 host_verdict（分档 + 新增内存判定）"
```

---

## Task 5: 执行器不再落库派生字段

**Files:**
- Modify: `iims_server/executor.py`（`collect_hosts_for_report` 与 `_over_threshold_partitions`）
- Test: `tests/test_server_report_merge.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_report_merge.py`）

```python
def test_collect_hosts_does_not_persist_derived_verdict(host_db):
    """主机摘里**不再**有 ``over_threshold``：派生状态不落库，渲染时现算。

    落库会让"落盘那份"与"从 DB 重建那份"有分叉风险（后者要从旧快照里读一个派生字段）。
    """
    from iims_server.executor import collect_hosts_for_report

    conn, project = host_db
    _add_host(conn, project.slug, "10.0.0.1")
    _put_metrics(
        conn,
        project.slug,
        "10.0.0.1",
        {"disk_capacity_tb": 0.5, "disk_usage": 86.0},
        at="2026-09-18T09:00:00+08:00",
    )

    # `collect=` 传**假实现**：这条用例绝不去连真 SSH（AGENTS.md §2 第 2 条）。摘本来就来自
    # `host_metrics`（`get_metrics_summary`），与本次采集无关。
    hosts = collect_hosts_for_report(project.slug, conn, collect=lambda *a, **k: [])

    assert [h["ip"] for h in hosts["hosts"]] == ["10.0.0.1"]
    assert "over_threshold" not in hosts["hosts"][0]
    assert (hosts["warn"], hosts["ok"], hosts["unseen"]) == (1, 0, 0)
    assert set(hosts) >= {"hosts", "total", "ok", "warn", "unseen", "note"}
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q -k does_not_persist`
Expected: FAIL —— `assert 'over_threshold' not in host`（当前实现会写这个键）

- [ ] **Step 3: 改实现**

`iims_server/executor.py`：删掉整个 `_over_threshold_partitions` 函数，并把
`collect_hosts_for_report` 里构造 hosts 与统计的两段改成：

```python
    hosts = []
    for asset in assets:
        summary = host_dao.get_metrics_summary(internal_scope(), conn, slug, asset.ip)
        hosts.append(
            {
                "ip": asset.ip,
                "type": asset.type,
                "environment": asset.environment,
                "summary": summary,
            }
        )

    # 结论**现算**、不落库（`host_verdict` 是纯函数）：这样"落盘那份"与"从 DB 重建那份"
    # 不可能分叉。`unseen` 与 `ok` 的分母口径与旧的 `seen` 完全一致（空摘 = 未采集）。
    verdicts = {host["ip"]: host_verdict(host["summary"]) for host in hosts}
    warned = [h for h in hosts if verdicts[h["ip"]].kind in (KIND_BAD, KIND_WATCH)]
    unseen = [h for h in hosts if verdicts[h["ip"]].kind == KIND_UNKNOWN]
    return {
        "hosts": hosts,
        "total": len(hosts),
        "ok": len(hosts) - len(warned) - len(unseen),
        "warn": len(warned),
        "unseen": len(unseen),
        "note": note,
    }
```

并在该模块顶部 import：

```python
from iims.core.host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH, host_verdict
```

同时把函数 docstring 里 `{"ip","type","environment","summary","over_threshold"}` 的描述改成
`{"ip","type","environment","summary"}`（**不再有** `over_threshold`）。

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py tests/test_server_notify.py tests/test_server_inspection.py -q`
Expected: 全过（`test_server_notify.py` 里手工构造的快照多带一个 `over_threshold` 键**无副作用**，它已不再被读；若有用例断言 `warn` 台数，按新口径修正）

- [ ] **Step 5: 提交**

```bash
git add iims_server/executor.py tests/test_server_report_merge.py
git commit -m "refactor(executor): 主机摘不再落库 over_threshold（结论改为渲染时现算）"
```

---

## Task 6: 项目页主机卡片的行样式

**Files:**
- Modify: `iims_server/web/routes_projects.py`（`host_run_summary` 内的 `_class`）
- Test: `tests/test_server_report_merge.py`（**放这里**：`host_db` / `_add_host` / `_put_metrics` /
  `_seed_user` / `_Target` / `_fake_http_engine` / `_wait` 这套现成辅助都在这个文件里，
  另起一处就得把它们抄一遍）

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_report_merge.py`）

```python
def test_host_card_counts_use_the_tiered_verdict(host_db, monkeypatch):
    """卡片台数由 `host_verdict` **现算**：有摘但告警的主机不再被判成 "ok"（页面不再偏绿）。

    ⚠️ 分档在**这一层**看不见：`_class` 只有 ok/warn/fail 三档，`bad`（<1T 82%）与
    `watch`（>1T 82%）**都是黄**——真正区分两者的是 `host_verdict().kind`，由
    `tests/test_core_host_thresholds.py` 钉。（本任务初稿在这里断言 `warn == 1`、`ok == 1`，
    那是把"不再告警"错当成"正常"了，与 Task 4 已修正的口径矛盾。第三台 50% 是补上的 ok 正例。）
    """
    from iims_server import executor
    from iims_server.web.routes_projects import host_run_summary

    conn, project = host_db
    user = _seed_user(conn, "tiered-card-user")
    for ip in ("10.0.0.1", "10.0.0.2", "10.0.0.3"):
        _add_host(conn, project.slug, ip)
    _put_metrics(
        conn, project.slug, "10.0.0.1",
        {"disk_capacity_tb": 0.5, "disk_usage": 82.0}, at="2026-09-18T09:00:00+08:00",
    )
    _put_metrics(
        conn, project.slug, "10.0.0.2",
        {"disk_capacity_tb": 2.0, "disk_usage": 82.0}, at="2026-09-18T09:00:00+08:00",
    )
    _put_metrics(
        conn, project.slug, "10.0.0.3",
        {"disk_capacity_tb": 0.5, "disk_usage": 50.0}, at="2026-09-18T09:00:00+08:00",
    )

    monkeypatch.setattr(
        executor, "_load_items", lambda slug, kind, conn: [] if kind == "db" else [_Target()]
    )
    monkeypatch.setattr(executor, "_run_core", _fake_http_engine)
    # 假采集：这条用例只验"摘要怎么算"，绝不连真 SSH（AGENTS.md §2 第 2 条）。
    monkeypatch.setattr("iims_server.host_collect.collect_all_hosts", lambda *a, **k: [])

    run_id = executor.start_run(project.slug, "http", user, conn=conn)
    _wait(executor, run_id, conn)

    summary = host_run_summary(run_id, conn=conn)

    assert summary["hosts"] == 3
    assert summary["warn"] == 2, summary      # 两台 82% 都是黄（<1T bad / >1T watch）
    assert summary["ok"] == 1                 # 只有 50% 那台是绿


- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py -q -k tiered_verdict`
Expected: FAIL —— `summary["warn"] == 0`（旧逻辑读已不再产出的 `over_threshold`，三台全判 ok）

- [ ] **Step 3: 改实现**

`iims_server/web/routes_projects.py` 的 `host_run_summary` 里，把

```python
    def _class(host: dict) -> str:
        if not host.get("summary"):
            return "fail"
        return "warn" if host.get("over_threshold") else "ok"
```

换成

```python
    def _class(host: dict) -> str:
        # 现算结论（`over_threshold` 已不再落库）；红只留给"这台没采到"。
        kind = host_verdict(host.get("summary")).kind
        if kind == KIND_UNKNOWN:
            return "fail"
        return "warn" if kind in (KIND_BAD, KIND_WATCH) else "ok"
```

并在该模块顶部 import 区加：

```python
from iims.core.host_thresholds import KIND_BAD, KIND_UNKNOWN, KIND_WATCH, host_verdict
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_merge.py tests/test_server_inspection.py -q`
Expected: 全过

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_projects.py tests/test_server_report_merge.py
git commit -m "feat(web): 项目页主机卡片摘要改用分档结论"
```

---

## Task 7: 监控页列表徽标（新增内存判定）

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`_host_status`）
- Test: `tests/test_server_web_monitoring.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_web_monitoring.py`）

```python
def test_host_status_flags_memory_over_the_line():
    """内存 80% 现在也报"内存告警"（此前这张表里没有内存这一项）。"""
    from iims_server.web.routes_monitoring import _host_status

    status = _host_status({"memory_usage": 85.0, "disk_capacity_tb": 0.5, "disk_usage": 10.0})
    assert status["kind"] == "bad"
    assert status["label"] == "内存告警"
    assert "内存 85%" in status["detail"]


def test_host_status_respects_the_capacity_tier():
    """>1T 主机 82% 不再是"磁盘告警"，而是黄色"容量警戒"。"""
    from iims_server.web.routes_monitoring import _host_status

    large = _host_status({"disk_capacity_tb": 2.0, "disk_usage": 82.0})
    small = _host_status({"disk_capacity_tb": 0.5, "disk_usage": 82.0})
    assert (large["kind"], large["label"]) == ("warn", "容量警戒")
    assert (small["kind"], small["label"]) == ("bad", "磁盘告警")


def test_host_status_keeps_returning_the_template_vocabulary():
    """返回值必须仍是 ``bad/warn/ok/unknown``——模板与 ``alerting`` 计数都按这套词写的。"""
    from iims_server.web.routes_monitoring import _host_status

    assert _host_status({})["kind"] == "unknown"
    assert _host_status({"disk_capacity_tb": 0.5, "disk_usage": 1.0})["kind"] == "ok"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k host_status`
Expected: FAIL —— `test_host_status_flags_memory_over_the_line`（现在内存根本不看，返回 `ok`）

- [ ] **Step 3: 改实现**

`iims_server/web/routes_monitoring.py` 里把 `_host_status` 整个换成：

```python
#: `host_verdict` 的 kind → 本模块（模板/CSS/`alerting` 计数）用的词表。
#: `watch` 落到 `warn`：模板只认 bad/warn/ok/unknown，为分档再加一种 CSS 类不值得。
_VERDICT_STATUS = {
    KIND_BAD: "bad",
    KIND_WATCH: "warn",
    KIND_UNKNOWN: "unknown",
    KIND_OK: "ok",
}


def _host_status(summary: dict[str, Any]) -> dict[str, str]:
    """一台主机的健康状态（列表页的徽标）。

    判据来自 ``host_thresholds.host_verdict``——**全站唯一来源**（内存 80% / 磁盘按容量
    分档 85 或 80 / 70% 起警戒档）。这里只做一次词表映射，不再自带第二套阈值：
    此前这个函数只看磁盘，于是一台内存 95% 的机器在列表页是绿的。
    """
    verdict = host_verdict(summary)
    return {
        "kind": _VERDICT_STATUS[verdict.kind],
        "label": verdict.label,
        "detail": verdict.detail,
    }
```

并加 import：

```python
from iims.core.host_thresholds import (
    KIND_BAD,
    KIND_OK,
    KIND_UNKNOWN,
    KIND_WATCH,
    host_verdict,
)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q`
Expected: 全过（含既有 `test_list_page_marks_hosts_without_metrics` 等）

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_monitoring.py tests/test_server_web_monitoring.py
git commit -m "feat(web): 监控页徽标改用 host_verdict（新增内存告警 + 磁盘分档）"
```

---

## Task 8: 对比页单元格红黄牌（含 70% 警戒档）

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`（`_compare_cell_kind`）
- Test: `tests/test_server_web_monitoring.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_web_monitoring.py`）

```python
def test_compare_cell_kind_is_tiered_by_capacity():
    """磁盘牌按该机容量取线；内存用 80；两者都新增 70% 警戒档黄牌。"""
    from iims_server.web.routes_monitoring import _compare_cell_kind

    assert _compare_cell_kind("disk_usage", 82.0, {"disk_capacity_tb": 0.5}) == "bad"
    assert _compare_cell_kind("disk_usage", 82.0, {"disk_capacity_tb": 2.0}) == "warn"
    assert _compare_cell_kind("disk_usage", 70.0, {"disk_capacity_tb": 2.0}) == "warn"
    assert _compare_cell_kind("memory_usage", 85.0, {}) == "bad"
    assert _compare_cell_kind("memory_usage", 71.0, {}) == "warn"
    assert _compare_cell_kind("inode_usage", 80.0, {}) == "warn"
    assert _compare_cell_kind("cpu_usage", 99.0, {}) == ""
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k compare_cell_kind`
Expected: FAIL —— `TypeError`（现在的签名只有两个参数）与 `memory_usage` 无牌

- [ ] **Step 3: 改实现**

`_compare_cell_kind` 换成（**签名多一个「该行主机」参数**，同时改调用点）：

```python
def _compare_cell_kind(
    metric: str, value: Any, row_summary: Mapping[str, Any] | None = None
) -> str:
    """对比表单元格的红/黄牌，判据来自 ``host_thresholds``（**全站唯一来源**）。

    - ``disk_usage``：按**该机容量分档**的告警线（>1T→85，其余 80），到线红牌；
    - ``memory_usage``：80 到线红牌（本次新增）；
    - ``inode_usage``：固定 80 黄牌（inode 与容量不是一回事）——inode 只覆盖根分区；
    - ``disk_usage`` / ``memory_usage`` 落在 ``[70, 告警线)`` 之间 → 黄牌（警戒档）；
      ``inode_usage`` **没有警戒档**，与 ``host_verdict``（inode 只有 ≥80 这一条线）同口径。
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return ""

    line = DISK_WARN_PERCENT
    if metric == "disk_usage":
        line = disk_warn_percent((row_summary or {}).get("disk_capacity_tb"))
    elif metric == "memory_usage":
        line = MEMORY_WARN_PERCENT
    elif metric != "inode_usage":
        return ""

    if value >= line:
        return "warn" if metric == "inode_usage" else "bad"
    # 警戒档只覆盖磁盘与内存：``host_verdict`` 里 inode 不参与分档（固定 80 一条线），
    # 列表页 ``_host_status`` 因此不会把 75% 的 inode 变黄——对比页必须与它同口径，
    # 否则同一台机器在两个页面上一个绿一个黄。
    if metric == "inode_usage":
        return ""
    return "warn" if value >= DISK_WATCH_PERCENT else ""
```

调用点（`_compare_rows` 里构造单元格的地方）改成把该行的摘传进来：

```python
            kind = _compare_cell_kind(metric, value, row["summary"])
```

（`row["summary"]` 就是本行的指标摘；若该处的变量名不同，按实际名传，**不要**新建一次查询。）

import 区加：

```python
from iims.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WATCH_PERCENT,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q`
Expected: 全过（既有 `test_compare_page_flags_over_the_shared_threshold` 用的正是"恰好等于 80"，仍是红/黄）

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_monitoring.py tests/test_server_web_monitoring.py
git commit -m "feat(web): 对比页红黄牌按容量分档 + 新增内存与 70% 警戒档"
```

---

## Task 9: 主机监控 HTML 报告（含两个 bug 的修复）

**Files:**
- Modify: `iims_server/reporter/html_report.py`（`_usage_class`、`_generate_partition_alerts` 及调用点）
- Test: `tests/test_server_web_monitoring.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_web_monitoring.py`）

```python
def test_monitoring_report_shows_the_partition_percent_not_the_mount_point():
    """**回归**：报告里"异常分区告警"曾把 `df` 行的挂载点当使用率显示（`parts[-1]`）。"""
    from iims_server.reporter.html_report import generate_monitoring_report

    html = generate_monitoring_report(
        "演示项目",
        [
            {
                "asset": {"ip": _IP, "type": "应用服务器", "environment": "腾讯云", "notes": ""},
                "summary": {
                    "disk_usage": 81.0,
                    "disk_capacity_tb": 0.5,
                    "over_80_partitions": "/dev/mapper/ubuntu--vg-root 197G 152G 36G 81% /",
                },
            }
        ],
    )
    import re

    usage_spans = re.findall(r'<span class="usage">([^<]*)</span>', html)
    assert usage_spans == ["81%"], f"分区使用率片段不对（旧 bug 会得到 ['/%']）：{usage_spans}"
    assert ">81%<" in html or "81%" in html


def test_monitoring_report_usage_class_is_tiered():
    """按各自口径上色：**到本机告警线 → 红（fail）**、70% 起 → 琥珀（warn）、否则青（ok）。

    （计划初稿在这里断言 `memory 85 → "warn"`，与它自己给的实现"≥line → fail"矛盾。
    以实现为准：这张卡是**单指标**读数，红锚在"到告警线"上保留了旧版"≥90 红"的表达力；
    整机**行**配色仍是三档、红只留给未采集，两者不冲突——旧版本来就是这个形态。）
    """
    from iims_server.reporter.html_report import _usage_class

    assert _usage_class("memory_usage", 85.0, {}) == "fail"       # 到内存告警线（80）
    assert _usage_class("memory_usage", 75.0, {}) == "warn"       # 警戒档
    assert _usage_class("disk_usage", 82.0, {"disk_capacity_tb": 0.5}) == "fail"   # <1T 到线
    assert _usage_class("disk_usage", 82.0, {"disk_capacity_tb": 2.0}) == "warn"   # >1T 未到 85
    assert _usage_class("disk_usage", 92.0, {"disk_capacity_tb": 2.0}) == "fail"
    assert _usage_class("inode_usage", 85.0, {}) == "warn"        # inode 到线是**警戒级**（同 host_verdict）
    assert _usage_class("inode_usage", 70.0, {}) == "ok"          # inode 没有 70% 警戒档
    assert _usage_class("cpu_usage", 99.0, {}) == "ok"            # CPU 不是容量指标
```

**统一规则**：单指标颜色 = `host_verdict` 对该指标的**定级** —— `bad` 级（内存/磁盘到线）→ 红；
`watch` 级（内存/磁盘的 70~线、**inode 到线**）→ 琥珀；其余 → 青。

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q -k monitoring_report`
Expected: FAIL —— `_usage_class` 现在只吃一个参数（`TypeError`）；挂载点断言的用例也会红

- [ ] **Step 3: 改实现**

`iims_server/reporter/html_report.py`：

(a) 把 `_usage_class` 换成按指标分派的分档版本：

```python
def _usage_class(metric: str, usage: float, summary: Mapping[str, Any]) -> str:
    """单个使用率指标的样式类（红 = 到本机告警线，黄 = 警戒档）。

    判据全部来自 ``host_thresholds``（全站唯一来源）。此前这里写死了 90/80 两档，
    与页面/采集命令各说各话；而且 `cpu_usage` 也会被它染红——CPU 不是容量指标，
    本函数对它一律返回 ``ok``。
    """
    if metric == "memory_usage":
        line = MEMORY_WARN_PERCENT
    elif metric == "disk_usage":
        line = disk_warn_percent(summary.get("disk_capacity_tb"))
    elif metric == "inode_usage":
        line = DISK_WARN_PERCENT
    else:
        return "ok"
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
```

(b) 三个调用点（`CPU 使用率` / `内存使用率` / `磁盘使用率` / `Inode 使用率`）改成：

```python
                metrics_html += _metric_row("CPU 使用率", f"{cpu_usage:.1f}%", _usage_class("cpu_usage", cpu_usage, summary))
```
```python
                metrics_html += _metric_row("内存使用率", f"{memory_usage:.1f}%", _usage_class("memory_usage", memory_usage, summary))
```
```python
                metrics_html += _metric_row("磁盘使用率", f"{disk_usage:.1f}%", _usage_class("disk_usage", disk_usage, summary))
```
```python
                metrics_html += _metric_row("Inode 使用率", f"{inode_usage:.1f}%", _usage_class("inode_usage", inode_usage, summary))
```
（`summary` 在这些行所处作用域里已经是本台主机的摘；若变量名不同按实际名传。）

(c) `_generate_partition_alerts` 的分区行改用共享解析器，标题去掉写死的 80：

```python
def _generate_partition_alerts(host_summaries: list[dict[str, Any]]) -> str:
    """生成异常分区告警 HTML。

    使用率由 ``host_thresholds.parse_partition_lines`` 解析——**共享一份实现**，
    绝不在这里再写一遍 ``split()`` 取列（这里曾用 ``parts[-1]``，把挂载点当成了使用率）。
    """
    alerts = []
    unparsed = 0

    for hs in host_summaries:
        summary = hs.get("summary", {})
        ip = hs["asset"]["ip"]
        usages, malformed = parse_partition_lines(summary.get("over_80_partitions"))
        unparsed += malformed
        for usage in usages:
            alerts.append(f"""
                    <li class="alert-item">
                        <span class="ip">{ip}</span>
                        <span class="partition">{usage.partition}</span>
                        <span class="usage">{usage.percent:g}%</span>
                    </li>""")

    if not alerts and not unparsed:
        return ""

    note = f"<p class=\"muted\">{unparsed} 个分区行无法解析，未计入本表。</p>" if unparsed else ""
    return f"""
        <h2>三、异常分区告警（按容量分档：&gt;1T 主机 {DISK_WARN_PERCENT_LARGE}%、其余 {DISK_WARN_PERCENT}%）</h2>
        <ul class="alert-list">
            {''.join(alerts)}
        </ul>{note}"""
```

并在该模块顶部 import：

```python
from iims.core.host_thresholds import (
    DISK_WARN_PERCENT,
    DISK_WARN_PERCENT_LARGE,
    DISK_WATCH_PERCENT,
    MEMORY_WARN_PERCENT,
    disk_warn_percent,
    parse_partition_lines,
)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py -q`
Expected: 全过

- [ ] **Step 5: 提交**

```bash
git add iims_server/reporter/html_report.py tests/test_server_web_monitoring.py
git commit -m "fix(reporter): 分区告警把挂载点当使用率 + 使用率上色改为分档唯一来源"
```

---

## Task 10: 模板文案与死参数

**Files:**
- Modify: `iims_server/web/templates/host_compare.html:14`、`iims_server/web/templates/project_monitoring.html:27`
- Modify: `iims_server/web/routes_monitoring.py`（两处 `threshold=`）

- [ ] **Step 1: 改文案（模板不再显示单一阈值数字）**

`host_compare.html` 第 14 行那句改成：

```html
    红/黄牌按<b>容量分档</b>：&gt;1T 主机 {{
```

> 实施时**读该行上下文**后整段改写为下面这句话（保持 Jinja 不引入新变量）：把
> `红/黄牌阈值 {{ threshold }}%，与采集命令同源；` 换成
> `红/黄牌按<b>容量分档</b>（&gt;1T 主机 85%、其余 80%，70% 起黄牌），与页面其它地方同源；`

`project_monitoring.html` 第 27 行把
`磁盘告警来自每台主机<b>全部分区</b>中超过 {{ threshold }}% 的分区；`
换成
`磁盘告警来自每台主机<b>全部分区</b>中超过本机阈值（&gt;1T 主机 85%、其余 80%）的分区；`

- [ ] **Step 2: 删掉死参数**

`routes_monitoring.py` 里两处 `threshold=HOST_DISK_WARN_PERCENT,`（监控页与对比页的 `render(...)`）
删掉；`host_detail_page` 的 `render(...)` 里的 `threshold=HOST_DISK_WARN_PERCENT,` 也删掉
（`host_detail.html` 从来没用过它——实测 grep 无引用）。

同时删掉 `routes_monitoring.py` 里 `from iims_server.collector.ssh_collector import ... HOST_DISK_WARN_PERCENT ...`
的 import（若 Task 7/8 之后它已无其它用处）。**验证方式**：`grep -rn "HOST_DISK_WARN_PERCENT" iims_server/web/` 应为空。

- [ ] **Step 3: 跑页面测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_web_monitoring.py tests/test_server_projects_isolation.py -q`
Expected: 全过

- [ ] **Step 4: 提交**

```bash
git add iims_server/web/templates/host_compare.html iims_server/web/templates/project_monitoring.html iims_server/web/routes_monitoring.py
git commit -m "docs(web): 阈值文案改为分档说明 + 删掉从未被使用的 threshold 参数"
```

---

## Task 11: 文档同步与整轮验证

**Files:**
- Modify: `AGENTS.md` §4、`docs/dev/testing.md`

- [ ] **Step 0: 把 `host_verdict` 的命中记录换成 `NamedTuple`（评审提的可读性收尾）**

`iims/core/host_thresholds.py` 里现在用 5 元组 + 位置下标（`hit[1]` / `hit[4]`）承载
「类别 / 相位 / 类别标签 / 说明 / 严重度」，加字段时容易错位。改成：

```python
class _Hit(NamedTuple):
    """一条命中：``category`` 结构化类别、``phase`` detail 里的相位（1-4）、
    ``label`` 类别标签（只有告警才有）、``text`` 说明、``severity`` 是 ``KIND_BAD``/``KIND_WATCH``。"""

    category: str
    phase: int
    label: str
    text: str
    severity: str
```

并把 `hits.append((...))` 改成 `hits.append(_Hit(...))`、消费点改成属性访问
（`hit.severity` / `hit.phase` / `hit.label` / `hit.category` / `hit.text`）。
**纯重构、零行为变化**：改完必须 `.venv311/bin/python -m pytest tests/test_core_host_thresholds.py -q`
仍是 `16 passed`。

- [ ] **Step 1: 改 `AGENTS.md` §4**

把「阈值 `HOST_DISK_WARN_PERCENT=80` **只在 `collector/ssh_collector.py` 定义一处**
（命令由它生成、页面红牌也读它），**不要**再加进 `core/config.py`。」换成：

```markdown
   阈值分档的唯一来源是 **`iims/core/host_thresholds.py`**（内存 80%；磁盘 >1T 主机 85%、
   其余 80%；70% 起算警戒档）。放 `core` 是因为 `core/report.py` 也要用，而 `core` 不许
   import `iims_server`；`collector/ssh_collector.py` 的 `HOST_DISK_WARN_PERCENT` 是它的
   **同名别名**（采集命令生成 `over_80_partitions` 用的仍是这个数字）。页面徽标、对比页
   红黄牌、HTML 报告与巡检报告的主机分区**全部**走 `host_thresholds.host_verdict()`，
   **不要**在任何地方再写一套 80/85/70。`over_80_partitions` 保持"按固定 80% 线挑出来的
   分区清单"这个原始事实语义，分档只发生在结论层。
```

- [ ] **Step 2: 改 `docs/dev/testing.md`**

§7 的"服务端各模块自己定义的夹具"一段末尾追加一句：

```markdown
  - **阈值类用例**：`tests/test_core_host_thresholds.py` 是分档口径的唯一边界用例集
    （>1T/恰好 1.0TB/缺容量、70/80/85 三档、`df` 行解析的挂载点回归）。改阈值先改它。
```

- [ ] **Step 3: 整轮验证（三条都要过）**

```bash
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"
.venv311/bin/python scripts/smoke_server.py
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```
Expected: 默认套件 `0 failed`；冒烟 `62 项通过，0 项失败`；浏览器车道 `26 passed`

- [ ] **Step 4: 提交**

```bash
git add AGENTS.md docs/dev/testing.md
git commit -m "docs: 阈值唯一来源改指 iims/core/host_thresholds.py（分档口径 + 别名说明）"
```

---

## 自审记录（写计划时逐条核对）

| 检查 | 结果 |
| --- | --- |
| spec §1.1 常量与函数 | Task 1（常量 + `disk_warn_percent` + `parse_partition_lines`）、Task 2（`HostVerdict`/`host_verdict`） |
| spec §1.1 规则表 7 条 | Task 2 的用例逐条覆盖（unknown / 内存 bad / 磁盘 bad 分档 / 分区 bad / watch 档 / inode / ok），另加 bad 优先与顺序 |
| spec §1.2 的 7 处消费点 | Task 3（采集）、4（core report）、5（executor）、6（routes_projects）、7（`_host_status`）、8（`_compare_cell_kind`）、9（`html_report` 两处） |
| spec §1.3 四条行为变更 | >1T 不再 80% 告警（Task 2/4/7/8 各有用例）、内存新增（Task 7/9）、警戒档黄牌（Task 8）、死参数删除（Task 10） |
| spec §5 的"分区行无法解析" | Task 9 在 HTML 报告里如实标注（`unparsed` 计数）；周报侧在下一份计划 |
| spec §6 的测试条目 | `tests/test_core_host_thresholds.py` 新建；既有 3 个文件按 Task 4/5/6/7/8/9 更新 |
| 有无占位符 | Task 5 Step 1 与 Task 6 Step 1 的两处"按实际名字传/换成实际 slug"是**必须现场核对**的锚点（已给检索线索与判定标准），不是"自行补充实现"；其余步骤都给了完整代码 |
| 实施后回写 | A2 的代码样例在实施时被发现**违反本任务自己的顺序用例**（`assert 35 < 13`，实测可复现）——已把实测通过的**相位号**版本回写进本文件，并在样例上标明"曾是错的"，避免后续代理照抄旧样例重新引入 |
| 类型一致性 | `host_verdict` / `HostVerdict` / `disk_warn_percent` / `parse_partition_lines` / `PartitionUsage` / `KIND_*` 全程同名；`_compare_cell_kind` 的第三个参数在 Task 8 定义并被 Task 8 的调用点使用；`_usage_class` 的三参签名在 Task 9 定义并使用 |
