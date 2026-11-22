# tests/test_core_ngx_lite.py
"""`iims_server/core/ngx_lite.py`（edge_json lite 取数纯函数层）的用例。

**全部离线、零 I/O**：直接喂手造行 / 行 dict，不碰文件系统（文件与目录的用例
在 test_server_ngx_lite_source.py）。

钉住四件事：

1. **行键契约**：finalize 六组聚合行的键与 `log_query._NGX_*` SQL 列名逐键一致
   ——这是 lite 与 Doris 共用同一套 `build_ngx_*` 装配的前提；
2. **对齐测试**：同一数据集，lite 行集与手写「Doris SQL 应产出的行 dict」
   经同一套 `log_view.build_ngx_*` 装配后**逐键相等**（两版可比性的机器保证）；
3. **口径**：err = status≥500（499 不算）、retry = upstream_addr 含逗号
   （跨组 `" : "` 单成员组不含逗号同 Doris `LIKE '%,%'`）、`-`/缺失不进分子分母
   但行仍计 PV；
4. **p95 精确分位**：最近邻秩手算断言（与 Doris percentile_approx 的刻意差异）。
"""

from __future__ import annotations

import json

from iims_server.core import log_view, ngx_lite

DAY = "2026-11-15"


def _line(**overrides) -> str:
    """一行 edge_json 访问日志（22 字段形态取自现场样例 access.jsonl）。"""
    base = {
        "time": f"{DAY}T17:52:21+08:00",
        "request_id": "cae466406ec3089121df55599a438e00",
        "route": "other",
        "server": "possvc-offline.cdf-hn.com",
        "host": "possvc-offline.cdf-hn.com",
        "scheme": "https",
        "remote_addr": "10.178.98.8",
        "xff": "",
        "method": "POST",
        "uri": "/security/imageCaptcha/get",
        "status": 200,
        "bytes_sent": 1714,
        "request_length": 982,
        "request_time": 0.021,
        "upstream_addr": "10.178.8.121:19000",
        "upstream_status": "200",
        "upstream_connect_time": "0.000",
        "upstream_header_time": "0.021",
        "upstream_response_time": "0.021",
        "queue_start": "-",
        "connection": 41,
        "connection_requests": 1,
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


def _feed(agg: ngx_lite.DayAgg, *lines: str, day: str = DAY) -> ngx_lite.DayAgg:
    """按 scan 层的同款口径喂行：只喂目标日的行（日过滤在 I/O 层，这里模拟）。"""
    for line in lines:
        row = ngx_lite.parse_line(line)
        assert row is not None
        if row["day"] == day:
            agg.feed(row)
    return agg


# ---------------------------------------------------------------- parse_line


def test_parse_line_slices_time():
    row = ngx_lite.parse_line(_line())
    assert row is not None
    assert row["day"] == DAY  # 行所属日 = time 原文前 10 位（A-1：不做时区折算）
    assert row["hour"] == "17"
    assert row["minute"] == "17:52"
    assert row["status"] == 200
    assert row["bytes_sent"] == 1714
    assert row["request_time"] == 0.021
    assert row["upstream_addr"] == "10.178.8.121:19000"


def test_parse_line_bad_rows():
    assert ngx_lite.parse_line("") is None  # 空行不算坏行（调用方跳过不计数）
    assert ngx_lite.parse_line("   \n") is None
    assert ngx_lite.parse_line("not-json") is None
    assert ngx_lite.parse_line("[1, 2]") is None  # 非 dict
    assert ngx_lite.parse_line(_line(time=None)) is None  # 缺 time
    assert ngx_lite.parse_line(_line(time="not-a-time")) is None
    assert ngx_lite.parse_line(_line(time=20261115)) is None  # 类型不对


def test_parse_line_time_format_drift_falls_back():
    """`time` 形状漂移（空格分隔）退 fromisoformat 规整，日/时/分照常切出来。"""
    row = ngx_lite.parse_line(_line(time=f"{DAY} 17:52:21"))
    assert row is not None
    assert row["day"] == DAY
    assert row["hour"] == "17"
    assert row["minute"] == "17:52"


def test_parse_line_missing_numeric_fields_still_counts_pv():
    """数值字段 `-` / 缺失 → 该键 None，但行照常返回（仍计 PV）。"""
    row = ngx_lite.parse_line(_line(status="-", request_time="-"))
    assert row is not None
    assert row["status"] is None
    assert row["request_time"] is None

    raw = json.loads(_line())
    del raw["bytes_sent"]
    row = ngx_lite.parse_line(json.dumps(raw))
    assert row is not None
    assert row["bytes_sent"] is None

    row = ngx_lite.parse_line(_line(status="200"))  # 字符串数字也收
    assert row is not None
    assert row["status"] == 200


# ---------------------------------------------------------------- 聚合口径


def test_499_counts_pv_not_err():
    agg = _feed(ngx_lite.DayAgg(), _line(status=499), _line(status=502))
    assert agg.pv == 2
    assert agg.err_cnt == 1
    rows = ngx_lite.finalize(agg)
    assert {r["status"]: r["cnt"] for r in rows["status"]} == {499: 1, 502: 1}


def test_retry_cnt_matches_like_percent():
    """retry 口径 = `upstream_addr` 含 `,`，与 `LIKE '%,%'` 逐字对齐：
    组内重试（逗号）算；跨组 `" : "` 单成员组（无逗号）不算——Doris 也不算。"""
    agg = _feed(
        ngx_lite.DayAgg(),
        _line(upstream_addr="10.0.0.1:8000"),
        _line(upstream_addr="10.0.0.1:8000, 10.0.0.2:8000"),
        _line(upstream_addr="unix:/tmp/sock : 10.0.0.3:8000"),  # 跨组、无逗号
        _line(upstream_addr="-"),
        _line(upstream_addr=None),
    )
    assert agg.retry_cnt == 1


def test_dash_placeholder_not_in_numerator_denominator():
    """`request_time = '-'` 不进 avg/p95 样本；`upstream_addr = '-'` 照常算行。"""
    agg = _feed(ngx_lite.DayAgg(), _line(request_time="-", upstream_addr="-"))
    assert agg.pv == 1
    assert agg.rt_cnt == 0
    rows = ngx_lite.finalize(agg)
    assert rows["summary"][0]["avg_rt"] is None  # 拿不到 ≠ 0
    assert rows["top_uris"][0]["p95"] is None


def test_missing_bytes_not_pretended_zero():
    """bytes_sent 缺失的行不计入 bytes_out（而不是当 0 加进去）——
    与 Doris 行为的差异写进脚注前先保证其余数字不被污染。"""
    agg = _feed(ngx_lite.DayAgg(), _line(bytes_sent=100), _line(bytes_sent="-"))
    assert agg.bytes_out == 100


def test_p95_nearest_rank():
    agg = ngx_lite.DayAgg()
    for value in range(1, 101):  # 样本 1..100（乱序喂入）
        agg.feed(
            ngx_lite.parse_line(_line(uri="/p", request_time=value / 100, time=f"{DAY}T{value % 24:0>2}:00:00+08:00"))
        )
    rows = ngx_lite.finalize(agg)
    assert rows["top_uris"][0]["p95"] == 0.95  # ceil(0.95*100)=95 → 第 95 个样本


def test_uv_dedup_and_cross_node_merge():
    """同一累加器喂"两台节点"的行：UV 并集、计数相加、avg_rt 加权（设计稿 §4.4）。"""
    agg = _feed(
        ngx_lite.DayAgg(),
        _line(remote_addr="10.1.1.1", request_time=0.1),
        _line(remote_addr="10.1.1.2", request_time=0.3),
    )
    agg = _feed(
        agg,
        _line(remote_addr="10.1.1.1", request_time=0.2),  # 另一台也见到同一 IP
        _line(remote_addr="10.1.1.3", request_time=0.4),
    )
    assert agg.pv == 4
    summary = ngx_lite.finalize(agg)["summary"][0]
    assert summary["uv"] == 3  # 并集
    assert summary["avg_rt"] == (0.1 + 0.3 + 0.2 + 0.4) / 4  # 加权，不是两台均值再平均


def test_finalize_empty_agg():
    rows = ngx_lite.finalize(ngx_lite.DayAgg())
    assert rows["summary"][0]["pv"] == 0
    assert rows["hourly"] == []
    assert rows["routes"] == []
    assert rows["top_uris"] == []
    assert rows["status"] == []
    assert rows["peak"] == []


def test_status_limit_20():
    agg = ngx_lite.DayAgg()
    for code in range(200, 225):  # 25 种状态码
        agg.feed(ngx_lite.parse_line(_line(status=code)))
    assert len(ngx_lite.finalize(agg)["status"]) == 20


def test_peak_tie_keeps_first_minute():
    """同 cnt 平手取先出现的分钟（Doris `LIMIT 1` 平手任取，lite 取确定性的一支）。"""
    agg = _feed(
        ngx_lite.DayAgg(),
        _line(time=f"{DAY}T09:05:00+08:00"),
        _line(time=f"{DAY}T10:01:00+08:00"),
    )
    assert ngx_lite.finalize(agg)["peak"] == [{"minute_bucket": "09:05", "cnt": 1}]


# ---------------------------------------------------------------- 行键契约 + 对齐


#: 行键契约（与 log_query._NGX_* 六条 SQL 的列名逐字一致——改 SQL 或改这里都要过对齐测试）。
_CONTRACT: dict[str, set[str]] = {
    "summary": {"pv", "uv", "err_cnt", "retry_cnt", "bytes_out", "avg_rt"},
    "hourly": {"hour_bucket", "pv", "err_cnt"},
    "routes": {"route", "server", "pv", "err_cnt"},
    "top_uris": {"uri", "cnt", "p95", "err_cnt"},
    "status": {"status", "cnt"},
    "peak": {"minute_bucket", "cnt"},
}


def _aligned_agg() -> ngx_lite.DayAgg:
    """混合数据集：304 / 499 / 502、重试多值、`-` 占位、两个小时桶、两个路由。"""
    return _feed(
        ngx_lite.DayAgg(),
        _line(uri="/a", status=200, bytes_sent=100, request_time=0.1,
              remote_addr="10.1.1.1", route="iims", server="s1",
              upstream_addr="10.0.0.1:8000", time=f"{DAY}T09:05:00+08:00"),
        _line(uri="/a", status=304, bytes_sent=200, request_time=0.2,
              remote_addr="10.1.1.2", route="iims", server="s1",
              upstream_addr="10.0.0.1:8000, 10.0.0.2:8000", time=f"{DAY}T09:06:00+08:00"),
        _line(uri="/b", status=499, bytes_sent=50, request_time=0.3,
              remote_addr="10.1.1.1", route="other", server="s2",
              upstream_addr="10.0.0.3:8000", time=f"{DAY}T09:07:00+08:00"),
        _line(uri="/b", status=502, bytes_sent=0, request_time=1.5,
              remote_addr="10.1.1.3", route="other", server="s2",
              upstream_addr="10.0.0.3:8000", time=f"{DAY}T10:01:00+08:00"),
        _line(uri="/c", status=200, bytes_sent=10, request_time="-",
              remote_addr="10.1.1.3", route="iims", server="s1",
              upstream_addr="-", time=f"{DAY}T10:02:00+08:00"),
    )


def test_row_key_contract():
    rows = ngx_lite.finalize(_aligned_agg())
    for name, keys in _CONTRACT.items():
        assert rows[name], f"{name} 不应为空（对齐数据集必有行）"
        for row in rows[name]:
            assert set(row.keys()) == keys, f"{name} 行键漂移：{set(row.keys())}"


def test_alignment_with_doris_sql_semantics():
    """对齐测试：同一数据集，lite 行集与手写「Doris SQL 应产出的行」经同一套
    `log_view.build_ngx_*` 装配后逐键相等——两版可比性的机器保证。"""
    doris_rows = {
        # 逐条按 SQL 语义手算：
        # summary：COUNT=5 / DISTINCT remote_addr=3 / status>=500=1（502）/ 含逗号=1 /
        #          SUM(bytes_sent)=360 / AVG(request_time)=(0.1+0.2+0.3+1.5)/4
        "summary": [{"pv": 5, "uv": 3, "err_cnt": 1, "retry_cnt": 1, "bytes_out": 360,
                     "avg_rt": 0.525}],
        "hourly": [{"hour_bucket": "09", "pv": 3, "err_cnt": 0},
                   {"hour_bucket": "10", "pv": 2, "err_cnt": 1}],
        "routes": [{"route": "iims", "server": "s1", "pv": 3, "err_cnt": 0},
                   {"route": "other", "server": "s2", "pv": 2, "err_cnt": 1}],
        # p95（Doris percentile_approx）：/a 样本 [0.1,0.2]→0.2；/b [0.3,1.5]→1.5；
        # /c 全部 '-' → 样本内不可得
        "top_uris": [{"uri": "/a", "cnt": 2, "p95": 0.2, "err_cnt": 0},
                     {"uri": "/b", "cnt": 2, "p95": 1.5, "err_cnt": 1},
                     {"uri": "/c", "cnt": 1, "p95": None, "err_cnt": 0}],
        "status": [{"status": 200, "cnt": 2}, {"status": 304, "cnt": 1},
                   {"status": 499, "cnt": 1}, {"status": 502, "cnt": 1}],
        "peak": [{"minute_bucket": "09:05", "cnt": 1}],
    }
    lite_rows = ngx_lite.finalize(_aligned_agg())

    assert log_view.build_ngx_summary(lite_rows["summary"][0]) == \
        log_view.build_ngx_summary(doris_rows["summary"][0])
    assert log_view.build_ngx_hourly(lite_rows["hourly"]) == \
        log_view.build_ngx_hourly(doris_rows["hourly"])
    assert log_view.build_ngx_routes(lite_rows["routes"]) == \
        log_view.build_ngx_routes(doris_rows["routes"])
    assert log_view.build_ngx_top_uris(lite_rows["top_uris"]) == \
        log_view.build_ngx_top_uris(doris_rows["top_uris"])
    assert log_view.build_ngx_status(lite_rows["status"]) == \
        log_view.build_ngx_status(doris_rows["status"])
    assert log_view.build_ngx_peak(lite_rows["peak"][0]) == \
        log_view.build_ngx_peak(doris_rows["peak"][0])


def test_hourly_and_top_uris_sorting():
    """hourly 按时序、top_uris 按 cnt 降序（与 SQL ORDER BY 一致；平手保插入序）。"""
    rows = ngx_lite.finalize(_aligned_agg())
    assert [r["hour_bucket"] for r in rows["hourly"]] == ["09", "10"]
    assert [r["uri"] for r in rows["top_uris"]] == ["/a", "/b", "/c"]
