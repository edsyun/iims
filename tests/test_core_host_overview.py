# tests/test_core_host_overview.py
"""`iims.core.host_overview`：主机资源监控一览表的行装配（报告与监控页共用一份）。

每条用例都在钉**口径**，不是 happy path：

- 缺值「未采集」（``cell-na``）与采到但空「无」（``cell-none``）是两个 class，不许混；
- 上色与 ``host_thresholds`` 同口径（>1TB 主机磁盘线 85%、警戒档 70 起）；
- 负载三档拼接 ``0.64/0.97/0.96``，任一缺失整格「未采集」，不补 0；
- 整台未采集整行「未采集」，手工字段回落「未知」，不报错。
"""

from __future__ import annotations

from iims.core import host_overview as ho


def _full_summary() -> dict:
    return {
        "system_type": "Ubuntu 18.04.6 LTS",
        "deployed_apps": "mysql.service\nmysqld_exporter.service\nnode_exporter.service",
        "cpu_cores": 24,
        "memory_capacity_gb": 62,
        "disk_capacity_tb": 2.0,
        "cpu_loadavg": 0.64,
        "cpu_loadavg_5": 0.97,
        "cpu_loadavg_15": 0.96,
        "memory_usage": 76.0,
        "disk_usage": 57.0,
        "over_80_partitions": "",
    }


def test_full_row_shapes_all_twelve_columns():
    row = ho.overview_row(ip="10.190.2.83", type_="数据库服务器", environment="三亚机房", summary=_full_summary())
    assert row["ip"] == "10.190.2.83"
    assert row["type_text"] == "数据库服务器" and row["env_text"] == "三亚机房"
    assert row["collected"] is True
    assert row["row_cls"] == "ho-row-watch"  # 内存 76% 警戒档
    assert row["system"]["text"] == "Ubuntu 18.04.6 LTS"
    assert row["apps"]["lines"] == ["mysql.service", "mysqld_exporter.service", "node_exporter.service"]
    assert row["apps"]["more_text"] == ""
    assert row["cpu"]["text"] == "24"
    assert row["ram"]["text"] == "62"
    assert row["disk_gb"]["text"] == "2048"  # 2.0 TB × 1024
    assert row["load"]["text"] == "0.64/0.97/0.96"
    assert row["mem_use"]["text"] == "76%" and row["mem_use"]["cls"] == "cell-watch"
    assert row["disk_use"]["text"] == "57%" and row["disk_use"]["cls"] == ""
    assert row["over80"]["text"] == "无" and row["over80"]["cls"] == "cell-none" and row["over80"]["lines"] == []


def test_watch_band_title_states_the_upper_bound_for_memory_not_the_disk_line():
    """**回归**：内存警戒档的 title 上界是 80（固定），不是本机磁盘分档线（>1TB 是 85）。"""
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=_full_summary())
    assert row["mem_use"]["title"] == "内存使用率 76% · 警戒档（≥70% 且 <80%）"


def test_bad_disk_title_states_the_tiered_line():
    summary = _full_summary() | {"memory_usage": 81.0, "disk_usage": 86.0, "over_80_partitions": ""}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["disk_use"]["cls"] == "cell-bad"
    assert "本机 2048GB > 1TB，告警线 85%" in row["disk_use"]["title"]
    assert row["mem_use"]["cls"] == "cell-bad"
    assert row["row_cls"] == "ho-row-bad"


def test_loadavg_missing_any_leg_is_na_not_zero():
    summary = _full_summary()
    del summary["cpu_loadavg_5"]
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["load"]["text"] == "未采集"
    assert row["load"]["cls"] == "cell-na"
    assert "proc/loadavg" in row["load"]["title"]


def test_partial_host_shows_na_only_for_missing_cells():
    """只采到部分指标 ⇒ 只有缺的格「未采集」，且不算「整台未采集」。"""
    summary = {"cpu_usage": 3.0, "memory_usage": 40.0}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["collected"] is True
    assert row["system"]["cls"] == "cell-na"
    assert row["mem_use"]["text"] == "40%" and row["mem_use"]["cls"] == ""
    assert row["load"]["cls"] == "cell-na"
    assert row["cpu"]["cls"] == "cell-na"


def test_uncollected_host_is_all_na_with_unknown_fallbacks():
    row = ho.overview_row(ip="10.190.3.12", type_="", environment="", summary=None)
    assert row["collected"] is False
    assert row["type_text"] == "未知" and row["env_text"] == "未知"
    assert row["row_cls"] == ""
    for key in ("system", "apps", "cpu", "ram", "disk_gb", "load", "mem_use", "disk_use", "over80"):
        cell = row[key]
        assert cell["text"] == "未采集" and cell["cls"] == "cell-na", key


def test_apps_cell_folds_after_four_items_and_keeps_full_text():
    services = "\n".join(f"svc{i}.service" for i in range(1, 7))
    summary = _full_summary() | {"deployed_apps": services}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["apps"]["lines"] == [f"svc{i}.service" for i in range(1, 5)]
    assert row["apps"]["more_text"] == "等 6 项"
    assert row["apps"]["full"].splitlines()[-1] == "svc6.service"


def test_apps_empty_when_collected_is_none_class_not_na():
    summary = _full_summary() | {"deployed_apps": ""}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["apps"]["text"] == "无" and row["apps"]["cls"] == "cell-none"


def test_parts_lines_and_worst_level_class():
    summary = _full_summary() | {
        "over_80_partitions": "/dev/sda1 197G 170G 27G 87% /\n/dev/vdb 40G 36G 2G 84% /data",
    }
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["over80"]["lines"] == ["/dev/sda1 87%", "/dev/vdb 84%"]
    assert row["over80"]["cls"] == "cell-bad"          # 最重的分区定级
    assert "分区 /dev/sda1 87% ≥ 告警线 85%" in row["over80"]["title"]
    assert "警戒" in row["over80"]["title"]             # 84% 在 >1TB 主机是警戒提示


def test_parts_unparseable_is_na_not_none():
    """采到了但一行都读不懂：给「未采集」+ 原因，绝不冒充「无」。"""
    summary = _full_summary() | {"over_80_partitions": "读不懂的一行"}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["over80"]["text"] == "未采集" and row["over80"]["cls"] == "cell-na"


def test_sort_rows_is_type_then_ip():
    rows = [
        ho.overview_row(ip="10.0.0.2", type_="应用服务器", environment="e", summary=None),
        ho.overview_row(ip="10.0.0.9", type_="应用服务器", environment="e", summary=None),
        ho.overview_row(ip="10.0.0.1", type_="数据库服务器", environment="e", summary=None),
    ]
    ordered = ho.sort_rows(rows)
    # Python 默认字符串排序：应 (U+5E94) < 数 (U+6570)，所以"应用服务器"在前
    assert [row["ip"] for row in ordered] == ["10.0.0.2", "10.0.0.9", "10.0.0.1"]
