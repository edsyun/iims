# tests/test_flink_timeseries.py
"""T5 用例：Flink 裸指标进 `metric_timeseries`（scope='flink_link'，计划 §0 第 2 条）。

覆盖：白名单裸名写入、哈希/时间戳键不进、失败单向降级、旧调用不传 flink_results 兼容。
"""

from __future__ import annotations

from iims_server import timeseries
from iims_server.dao.scope import all_scope


def test_flink_records_whitelist_and_bare_names():
    from tests.test_flink_collect import _healthy_raw

    raw = _healthy_raw(tm_id_set_hash=12345.0, collected_ts=1760000000.0)
    records = timeseries._flink_records([("订单库→Doris", None, raw)])
    names = {r["metric_name"] for r in records}
    assert "lag_seconds" in names  # 裸名，不加前缀
    assert "tm_id_set_hash" not in names  # 哈希没有趋势意义
    assert "collected_ts" not in names
    assert all(r["scope"] == "flink_link" for r in records)
    assert all(r["scope_id"] == raw.link_id for r in records)


def test_store_writes_and_survives_errors(server_project, server_conn):
    from tests.test_flink_collect import _healthy_raw

    raw = _healthy_raw()
    written = timeseries.collect_and_store_timeseries(
        server_conn, server_project.slug,
        hosts=None, db_report=None, flink_results=[("订单库→Doris", None, raw)],
    )
    assert written > 0
    rows = server_conn.execute(
        "SELECT * FROM metric_timeseries WHERE scope = 'flink_link'",
    ).fetchall()
    assert rows

    # 旧调用形态（不传 flink_results）必须兼容——桌面端/既有路径零变化
    written_old = timeseries.collect_and_store_timeseries(
        server_conn, server_project.slug, hosts=None, db_report=None,
    )
    assert written_old == 0


def test_flaky_raw_never_breaks_store(server_project, server_conn):
    """raw 形状异常（没有 numeric / link_id）→ 记 0 行，绝不抛。"""
    class Weird:
        numeric = None
        link_id = ""

    written = timeseries.collect_and_store_timeseries(
        server_conn, server_project.slug,
        hosts=None, db_report=None, flink_results=[("x", None, Weird())],
    )
    assert written == 0
