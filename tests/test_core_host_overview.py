# tests/test_core_host_overview.py
"""`iims_server.core.host_overview`：主机资源监控一览表的行装配（报告与监控页共用一份）。

每条用例都在钉**口径**，不是 happy path：

- 缺值「未采集」（``cell-na``）与采到但空「无」（``cell-none``）是两个 class，不许混；
- 上色与 ``host_thresholds`` 同口径（>1TB 主机磁盘线 85%、警戒档 70 起）；
- 负载三档拼接 ``0.64/0.97/0.96``，任一缺失整格「未采集」，不补 0；
- 规格三段 ``24C/62/2048``：省空间所以不带 G、容量四舍五入取整，精确值留在
  ``title``（悬停可见，信息不丢）；缺任一段整格「未采集」，不输出残句；
- 整台未采集整行「未采集」，手工字段回落「未知」，不报错。
"""

from __future__ import annotations

from iims_server.core import host_overview as ho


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


def test_full_row_shapes_all_ten_columns():
    row = ho.overview_row(
        ip="198.51.100.83",
        type_="数据库服务器",
        environment="示例站点机房",
        summary=_full_summary(),
        notes="测试备注信息",
    )
    assert row["ip"] == "198.51.100.83"
    assert row["type_env"]["text"] == "数据库服务器 · 示例站点机房"
    assert row["collected"] is True
    assert row["row_cls"] == "ho-row-watch"  # 内存 76% 警戒档
    assert row["system"]["text"] == "Ubuntu 18.04.6 LTS"
    assert row["specs"]["text"] == "24C/62/2048"
    assert row["specs"]["title"] == "CPU 24 核 · 内存 62 GB · 根分区 2048 GB"
    assert row["apps"]["compact_text"] == "mysql.service, mysqld_exporter.service, node_exporter.service"
    assert row["apps"]["full"] == "mysql.service\nmysqld_exporter.service\nnode_exporter.service"
    assert row["load"]["text"] == "0.64/0.97/0.96"
    assert row["mem_use"]["text"] == "76%" and row["mem_use"]["cls"] == "cell-watch"
    assert row["disk_use"]["text"] == "57%" and row["disk_use"]["cls"] == ""
    assert row["over80"]["text"] == "无" and row["over80"]["cls"] == "cell-none" and row["over80"]["compact_text"] == ""
    assert row["notes"]["text"] == "测试备注信息" and row["notes"]["cls"] == "" and row["notes"]["title"] == "测试备注信息"


def test_specs_cell_drops_g_and_rounds_but_keeps_exact_values_in_title():
    """压缩口径：``8C/15.112G/96.275G`` → ``8C/15/96``（无 G、取整）。

    省的是横向空间，不是信息：精确值仍在 ``title`` 里（悬停可见）。
    """
    summary = _full_summary() | {
        "cpu_cores": 8,
        "memory_capacity_gb": 15.112,
        "disk_capacity_tb": 96.275 / 1024,
    }
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["specs"]["text"] == "8C/15/96"
    assert "G" not in row["specs"]["text"]
    assert "15.112 GB" in row["specs"]["title"]
    assert "96.275 GB" in row["specs"]["title"]


def test_specs_cell_rounds_half_up_not_truncates():
    """60.7916 取整是 61（四舍五入），不是截断成 60。"""
    row = ho.overview_row(
        ip="i",
        type_="t",
        environment="e",
        summary=_full_summary() | {"memory_capacity_gb": 60.7916},
    )
    assert row["specs"]["text"] == "24C/61/2048"


def test_specs_cell_missing_any_segment_is_na_not_a_partial_string():
    """三段缺任一段 → 整格「未采集」，绝不输出 ``24C//2048`` 这种残句。"""
    for missing in ("cpu_cores", "memory_capacity_gb", "disk_capacity_tb"):
        summary = _full_summary()
        del summary[missing]
        row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
        assert row["specs"]["text"] == "未采集", missing
        assert row["specs"]["cls"] == "cell-na", missing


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
    assert row["specs"]["cls"] == "cell-na"


def test_uncollected_host_is_all_na_with_unknown_fallbacks():
    row = ho.overview_row(ip="198.51.100.3.12", type_="", environment="", summary=None)
    assert row["collected"] is False
    assert row["type_env"]["text"] == "未知 · 未知"
    assert row["row_cls"] == ""
    for key in ("system", "specs", "apps", "load", "mem_use", "disk_use", "over80"):
        cell = row[key]
        assert cell["text"] == "未采集" and cell["cls"] == "cell-na", key


def test_apps_cell_compact_text_and_keeps_full_text():
    services = "\n".join(f"svc{i}.service" for i in range(1, 7))
    summary = _full_summary() | {"deployed_apps": services}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["apps"]["compact_text"] == "svc1.service, svc2.service, svc3.service, svc4.service 等 6 项"
    assert row["apps"]["full"].splitlines()[-1] == "svc6.service"


def test_apps_empty_when_collected_is_none_class_not_na():
    summary = _full_summary() | {"deployed_apps": ""}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["apps"]["text"] == "无" and row["apps"]["cls"] == "cell-none"


def test_parts_compact_text_and_worst_level_class():
    summary = _full_summary() | {
        "over_80_partitions": "/dev/sda1 197G 170G 27G 87% /\n/dev/vdb 40G 36G 2G 84% /data",
    }
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["over80"]["compact_text"] == "/dev/sda1 87%, /dev/vdb 84%"
    assert row["over80"]["cls"] == "cell-bad"          # 最重的分区定级
    assert "分区 /dev/sda1 87% ≥ 告警线 85%" in row["over80"]["title"]
    assert "警戒" in row["over80"]["title"]             # 84% 在 >1TB 主机是警戒提示


def test_parts_unparseable_is_na_not_none():
    """采到了但一行都读不懂：给「未采集」+ 原因，绝不冒充「无」。"""
    summary = _full_summary() | {"over_80_partitions": "读不懂的一行"}
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=summary)
    assert row["over80"]["text"] == "未采集" and row["over80"]["cls"] == "cell-na"


def test_sort_rows_is_type_env_then_ip():
    rows = [
        ho.overview_row(ip="10.0.0.2", type_="应用服务器", environment="e", summary=None),
        ho.overview_row(ip="10.0.0.9", type_="应用服务器", environment="e", summary=None),
        ho.overview_row(ip="10.0.0.1", type_="数据库服务器", environment="e", summary=None),
    ]
    ordered = ho.sort_rows(rows)
    # Python 默认字符串排序：应 (U+5E94) < 数 (U+6570)，所以"应用服务器"在前
    assert [row["ip"] for row in ordered] == ["10.0.0.2", "10.0.0.9", "10.0.0.1"]


def test_notes_cell_empty_shows_dash():
    """空备注显示「—」（cell-none），与 host_detail.html 现状一致。"""
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=None, notes="")
    assert row["notes"]["text"] == "—"
    assert row["notes"]["cls"] == "cell-none"
    assert row["notes"]["title"] == ""


def test_notes_cell_whitespace_only_shows_dash():
    """纯空白备注去空白后为空，显示「—」。"""
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=None, notes="   \n  ")
    assert row["notes"]["text"] == "—"
    assert row["notes"]["cls"] == "cell-none"


def test_notes_cell_long_text_truncates_in_template():
    """长备注全文进 title（悬停可见），text 保留原文（截断由模板 CSS 控制）。"""
    long_notes = "这是一段很长的备注信息，" * 20  # 约 240 字符
    row = ho.overview_row(ip="i", type_="t", environment="e", summary=None, notes=long_notes)
    assert row["notes"]["text"] == long_notes
    assert row["notes"]["title"] == long_notes
    assert row["notes"]["cls"] == ""


def test_column_count_is_eight():
    """OVERVIEW_COLUMN_COUNT 必须是 8（7 列指标 + 1 列备注）。"""
    assert ho.OVERVIEW_COLUMN_COUNT == 8
