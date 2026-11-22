# tests/test_core_host_thresholds.py
"""`iims_server.core.host_thresholds`：主机容量阈值的**唯一来源**。

这里的每一条都是**边界**用例，不是 happy path——分档口径写错时页面、HTML 报告与周报会
一起错，而且错得很安静（少报一条告警）。
"""

from __future__ import annotations

from iims_server.core import host_thresholds as ht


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


# ---------- metric_level：一览表单元格级定级（与 host_verdict 同口径） ----------


def test_metric_level_memory_bands():
    """内存：≥80 红、[70,80) 黄、<70 默认。"""
    assert ht.metric_level("memory", 80.0) == ht.KIND_BAD
    assert ht.metric_level("memory", 91.0) == ht.KIND_BAD
    assert ht.metric_level("memory", 76.0) == ht.KIND_WATCH
    assert ht.metric_level("memory", 70.0) == ht.KIND_WATCH
    assert ht.metric_level("memory", 57.0) == ht.KIND_OK
    assert ht.metric_level("memory", 0) == ht.KIND_OK


def test_metric_level_disk_is_tiered_by_capacity():
    """根分区：告警线按本机容量分档（>1T→85，其余 80）；警戒档从 70 起。"""
    assert ht.metric_level("disk", 86.0, 2.0) == ht.KIND_BAD
    assert ht.metric_level("disk", 84.0, 2.0) == ht.KIND_WATCH   # >1T 主机 80–85 是警戒
    assert ht.metric_level("disk", 82.0, 2.0) == ht.KIND_WATCH
    assert ht.metric_level("disk", 71.0, 2.0) == ht.KIND_WATCH
    assert ht.metric_level("disk", 86.0, 0.5) == ht.KIND_BAD
    assert ht.metric_level("disk", 82.0, 0.5) == ht.KIND_BAD     # ≤1T 主机 82 已过 80 线
    assert ht.metric_level("disk", 76.0, 0.5) == ht.KIND_WATCH
    assert ht.metric_level("disk", 76.0) == ht.KIND_WATCH        # 容量未知 → 80 线，76 仍警戒
    assert ht.metric_level("disk", 57.0, 2.0) == ht.KIND_OK


def test_metric_level_partition_watch_band_only_on_large_hosts():
    """>80% 分区：≥ 本机告警线红；80–85%（只会出现在 >1TB 主机）琥珀提示。"""
    assert ht.metric_level("partition", 87.0, 2.0) == ht.KIND_BAD
    assert ht.metric_level("partition", 84.0, 2.0) == ht.KIND_WATCH
    assert ht.metric_level("partition", 81.0, 0.5) == ht.KIND_BAD  # ≤1T 主机 81 已过 80 线


def test_metric_level_missing_value_is_unknown_not_ok():
    """拿不到值 → unknown（渲染「未采集」），**绝不当成正常**。"""
    assert ht.metric_level("memory", None) == ht.KIND_UNKNOWN
    assert ht.metric_level("disk", "", 2.0) == ht.KIND_UNKNOWN
    assert ht.metric_level("memory", True) == ht.KIND_UNKNOWN     # bool 不是数


def test_metric_level_rejects_unknown_kind():
    """kind 是闭集合：拼错立刻 ValueError，不许静默绿。"""
    import pytest

    with pytest.raises(ValueError):
        ht.metric_level("inode", 90.0)
    with pytest.raises(ValueError):
        ht.metric_level("Memory", 90.0)
