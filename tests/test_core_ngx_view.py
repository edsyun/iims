# tests/test_core_ngx_view.py
"""`core.log_view` nginx 入口看板装配段（2026-11-14）的纯函数用例。

钉住的都是「口径」而不是算术：
1. `last_upstream_segment` 的官方多值语义——组内逗号、跨组 ` : `（空格包围冒号），
   `host:port` 里的冒号**不是**分隔符；取"最后一组的最后一段"= 最后一次实际响应；
2. 「不可得 ≠ 0」：`-` / 空 / 解析失败返回 None，页面显示「—」；
3. `mask_ip` 是展示层打码（IPv4 留前两段），明细 IP 只在库内。
"""

from __future__ import annotations

from iims_server.core import log_view


# ---------------------------------------------------------------- 多值取值


def test_last_upstream_segment_single():
    assert log_view.last_upstream_segment("10.178.8.123:8642") == "10.178.8.123:8642"


def test_last_upstream_segment_retries_within_group():
    # 组内重试：逗号分隔，取最后一个
    assert log_view.last_upstream_segment("10.0.0.1:80, 10.0.0.2:80") == "10.0.0.2:80"


def test_last_upstream_segment_across_groups():
    # 跨组内部重定向：` : `（空格包围冒号）分组；`host:port` 里的冒号不被误拆
    value = "192.168.1.1:80, 192.168.1.2:80, unix:/tmp/sock : 192.168.10.1:80, 192.168.10.2:80"
    assert log_view.last_upstream_segment(value) == "192.168.10.2:80"


def test_last_upstream_segment_unavailable_is_none():
    # "-" / 空 / None = 没有上游（请求在入口就被限流/拒绝）——"不可得"，不是空串
    assert log_view.last_upstream_segment("-") is None
    assert log_view.last_upstream_segment("") is None
    assert log_view.last_upstream_segment(None) is None
    assert log_view.last_upstream_segment(" , , ") is None


def test_last_upstream_number_parses_and_rejects():
    assert log_view.last_upstream_number("0.051, 0.002 : 0.010") == 0.010
    assert log_view.last_upstream_number("502, 200 : 200") == 200.0
    assert log_view.last_upstream_number("-") is None
    assert log_view.last_upstream_number("not-a-number") is None


# ---------------------------------------------------------------- 打码


def test_mask_ip_ipv4_keeps_first_two_octets():
    assert log_view.mask_ip("10.191.2.241") == "10.191.*.*"


def test_mask_ip_non_ipv4_and_empty():
    assert log_view.mask_ip("") == "-"
    assert log_view.mask_ip(None) == "-"
    # IPv6：只留首段 + 提示截断
    assert log_view.mask_ip("fe80::1") == "fe80:…"


# ---------------------------------------------------------------- 装配


def test_build_ngx_summary_none_is_none():
    assert log_view.build_ngx_summary(None) is None


def test_build_ngx_summary_fields():
    stats = log_view.build_ngx_summary(
        {"pv": 100, "uv": 7, "err_cnt": 3, "retry_cnt": 2, "bytes_out": 4096, "avg_rt": 0.12345}
    )
    assert stats["pv"] == 100 and stats["uv"] == 7
    assert stats["avg_request_time"] == 0.123
    # 非数值的 avg_rt 不伪装成 0
    assert log_view.build_ngx_summary({"pv": 1, "avg_rt": None})["avg_request_time"] is None


def test_build_ngx_hourly_fills_all_24_buckets():
    rows = [{"hour_bucket": "10", "pv": 5, "err_cnt": 1}]
    hours = log_view.build_ngx_hourly(rows)
    assert len(hours) == 24
    assert hours[10]["pv"] == 5 and hours[0]["pv"] == 0
    assert log_view.build_ngx_hourly([])[0]["pv"] == 0


def test_build_ngx_peak_and_status():
    assert log_view.build_ngx_peak(None) is None
    assert log_view.build_ngx_peak({"minute_bucket": "12:34", "cnt": 88}) == {
        "minute": "12:34",
        "cnt": 88,
    }
    assert log_view.build_ngx_peak({"minute_bucket": "", "cnt": 1}) is None
    assert log_view.build_ngx_status([{"status": 200, "cnt": 9}]) == [
        {"status": 200, "cnt": 9}
    ]
