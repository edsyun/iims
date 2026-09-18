# tests/test_core_host_thresholds.py
"""`iims.core.host_thresholds`：主机容量阈值的**唯一来源**。

这里的每一条都是**边界**用例，不是 happy path——分档口径写错时页面、HTML 报告与周报会
一起错，而且错得很安静（少报一条告警）。
"""

from __future__ import annotations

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
