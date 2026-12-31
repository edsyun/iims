# tests/test_core_log_view.py
"""`iims_server/core/log_view.py` 的纯函数用例（不碰库、不碰模板）。

这一层的价值全在"细节口径"上，所以用例按口径分组：

- **日期**：越界夹紧、非法回退，保证任何 URL 都只打一个分区；
- **比率**：`0/0` 是「—」而不是 `0.00%`（拿不到 ≠ 0）；
- **趋势**：24 根柱、Top 4 + 其他、峰值；
- **脱敏**：手机号 / 身份证 / 口令键值 / Bearer，且普通文本逐字不变；
- **游标**：`datetime` → 毫秒文本（Doris `datetime(3)`）。
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from iims_server.core import log_view

TODAY = date(2026, 11, 13)


# ---------------------------------------------------------------- 日期


def test_parse_gen_day_accepts_three_formats():
    for text in ("2026-11-13", "20261113", "2026/11/13"):
        assert log_view.parse_gen_day(text, today=TODAY) == 20261113


@pytest.mark.parametrize("bad", ["", None, "not-a-date", "2026-13-45", "0"])
def test_parse_gen_day_falls_back_to_today(bad):
    assert log_view.parse_gen_day(bad, today=TODAY) == 20261113


def test_parse_gen_day_clamps_future_and_too_old():
    """未来日期 → 今天；30 天以前 → 30 天以前（不是"随便扫"）。"""
    assert log_view.parse_gen_day("2027-01-01", today=TODAY) == 20261113
    assert log_view.parse_gen_day("2020-01-01", today=TODAY) == 20261014


def test_gen_day_to_date_roundtrip_and_invalid():
    assert log_view.gen_day_to_date(20261113) == "2026-11-13"
    assert log_view.gen_day_to_date(20261345) == ""      # 13 月不存在
    assert log_view.gen_day_to_date(None) == ""


def test_date_options_puts_today_first_and_marks_selection():
    options = log_view.date_options(today=TODAY, days=3, selected="2026-11-12")
    assert [item["value"] for item in options] == ["2026-11-13", "2026-11-12", "2026-11-11"]
    assert options[0]["suffix"] == "今天"
    assert [item["selected"] for item in options] == [False, True, False]


# ---------------------------------------------------------------- 日内时间段


def test_parse_hhmm_accepts_minute_and_second_forms():
    assert log_view.parse_hhmm("08:00").strftime("%H:%M:%S") == "08:00:00"
    assert log_view.parse_hhmm("8:05").strftime("%H:%M:%S") == "08:05:00"
    assert log_view.parse_hhmm("12:30:45").strftime("%H:%M:%S") == "12:30:45"


@pytest.mark.parametrize("bad", ["", None, "25:00", "08:99", "08点30", "not-a-time", "2026-11-13"])
def test_parse_hhmm_rejects_garbage(bad):
    assert log_view.parse_hhmm(bad) is None


def test_day_time_bounds_defaults_to_full_day():
    """不填时间段 = 查全天：from=当天零点，to=次日零点（SQL 左闭右开）。"""
    assert log_view.day_time_bounds(20261113, "", "") == (
        "2026-11-13 00:00:00",
        "2026-11-14 00:00:00",
    )


def test_day_time_bounds_minute_input_includes_the_whole_minute():
    """「到 12:30」含整个 12:30 分钟：to 边界 +60s → 12:31:00。"""
    assert log_view.day_time_bounds(20261113, "08:00", "12:30") == (
        "2026-11-13 08:00:00",
        "2026-11-13 12:31:00",
    )


def test_day_time_bounds_second_input_steps_one_second():
    """显式写了秒：粒度是秒，边界只 +1s。"""
    assert log_view.day_time_bounds(20261113, "", "12:30:45") == (
        "2026-11-13 00:00:00",
        "2026-11-13 12:30:46",
    )


def test_day_time_bounds_end_of_day_wraps_to_next_day():
    """「到 23:59」+60s 自然落到次日零点，与默认上界重合。"""
    assert log_view.day_time_bounds(20261113, "", "23:59") == (
        "2026-11-13 00:00:00",
        "2026-11-14 00:00:00",
    )


def test_day_time_bounds_reversed_range_falls_back_to_full_day():
    """from > to 是误填：回退全天，宁可多查不少查，不给出"0 条"假象。"""
    assert log_view.day_time_bounds(20261113, "12:00", "08:00") == (
        "2026-11-13 00:00:00",
        "2026-11-14 00:00:00",
    )


# ---------------------------------------------------------------- 比率


def test_error_rate_is_none_when_total_is_zero():
    """0/0 是「拿不到」，不是 0%。"""
    assert log_view.error_rate(0, 0) is None
    assert log_view.error_rate(5, None) is None
    assert log_view.format_rate(None) == "—"


def test_error_rate_and_format():
    assert log_view.error_rate(778, 823855) == pytest.approx(0.0944, abs=1e-4)
    assert log_view.format_rate(log_view.error_rate(778, 823855)) == "0.09%"
    assert log_view.format_rate(0.0) == "0.00%"


# ---------------------------------------------------------------- 趋势


def test_build_hourly_keeps_24_columns_even_when_sparse():
    chart = log_view.build_hourly([{"hour_no": 3, "SOURCE": "a", "cnt": 2}])
    assert len(chart["hours"]) == 24
    assert chart["hours"][3]["total"] == 2
    assert chart["hours"][0]["total"] == 0
    assert chart["max_total"] == 2
    assert chart["peak_hour"] == 3
    assert chart["peak_label"] == "03:00"
    assert chart["has_data"] is True


def test_build_hourly_stacks_top_sources_and_buckets_the_rest():
    rows = [
        {"hour_no": 10, "SOURCE": "a", "cnt": 30},
        {"hour_no": 10, "SOURCE": "b", "cnt": 20},
        {"hour_no": 10, "SOURCE": "c", "cnt": 10},
        {"hour_no": 10, "SOURCE": "d", "cnt": 5},
        {"hour_no": 10, "SOURCE": "e", "cnt": 4},
        {"hour_no": 10, "SOURCE": "f", "cnt": 1},
    ]
    chart = log_view.build_hourly(rows, top_sources=4)
    assert [item["name"] for item in chart["legend"]] == ["a", "b", "c", "d", "其他"]
    segments = chart["hours"][10]["segments"]
    assert [seg["name"] for seg in segments] == ["a", "b", "c", "d", "其他"]
    assert segments[-1]["cnt"] == 5           # e + f
    assert chart["hours"][10]["total"] == 70
    # 段高之和 = 柱高（都相对同一个 max）
    assert sum(seg["height"] for seg in segments) == pytest.approx(
        chart["hours"][10]["height"], abs=0.2
    )


def test_build_hourly_empty_input_is_not_an_error():
    chart = log_view.build_hourly([])
    assert chart["has_data"] is False
    assert chart["total"] == 0
    assert chart["max_total"] == 0
    assert chart["peak_hour"] is None


def test_build_hourly_ignores_impossible_hours():
    chart = log_view.build_hourly(
        [{"hour_no": 24, "SOURCE": "a", "cnt": 9}, {"hour_no": -1, "SOURCE": "a", "cnt": 9}]
    )
    assert chart["total"] == 0


# ---------------------------------------------------------------- 原因 / API


def test_build_reasons_share_uses_daily_total_not_row_sum():
    rows = [{"reason": "x", "cnt": 50}, {"reason": "y", "cnt": 50}]
    items = log_view.build_reasons(rows, total=1000)
    assert [item["share_text"] for item in items] == ["5.0%", "5.0%"]


def test_build_reasons_marks_business_noise_but_keeps_count():
    rows = [{"reason": "未查到该门店下的商品信息", "cnt": 230}]
    item = log_view.build_reasons(rows, total=778)[0]
    assert item["noise"] is True
    assert item["cnt"] == 230           # 打标签 ≠ 减计数


def test_build_reasons_real_failure_is_not_noise():
    rows = [{"reason": "java.lang.NullPointerException at Foo.bar"}]
    assert log_view.build_reasons(rows, total=1)[0]["noise"] is False


def test_build_apis_drops_empty_paths():
    rows = [{"api": "", "cnt": 9}, {"api": "/a", "cnt": 1}]
    items = log_view.build_apis(rows, total=10)
    assert [item["api"] for item in items] == ["/a"]
    assert items[0]["share_text"] == "10.0%"


# ---------------------------------------------------------------- 脱敏


def test_mask_mobile_keeps_prefix_and_suffix():
    assert log_view.mask_sensitive("用户 13812345678 下单") == "用户 138****5678 下单"


def test_mask_idcard_before_mobile():
    masked = log_view.mask_sensitive("身份证 110101199003071234")
    assert masked == "身份证 110101********1234"


def test_mask_secret_key_value_pairs():
    assert "abcdef123456" not in log_view.mask_sensitive("token=abcdef123456")
    assert log_view.mask_sensitive("password: hunter2hunter2") == "password: h***"
    assert log_view.mask_sensitive("Authorization: Bearer abcdefghijklmn") == (
        "Authorization: Bearer ***"
    )


def test_mask_quoted_secret_literals():
    """慢 SQL 原文里口令是**引号包裹**的 SQL 字面量，必须同样打码。

    这条是补漏洞的回归：无引号版正则的字符集不含 `'`，所以 `where token='abcdef'`
    之前完全匹配不上，语句被脱敏后照样把令牌摊在页面上（`慢 SQL 实时审计` 页会展示整条
    `stmt`，比日志正文更容易撞上这个形态）。
    """
    masked = log_view.mask_sensitive(
        "select * from t where token='abcdef123456' and password=\"hunter2hunter2\""
    )
    assert "abcdef123456" not in masked
    assert "hunter2hunter2" not in masked
    assert "token='a***'" in masked
    assert 'password="h***"' in masked
    # 普通字符串字面量不许被误伤：这条 SQL 里没有敏感键，一个字都不该动。
    plain = "select * from t where name='张三' and age=18"
    assert log_view.mask_sensitive(plain) == plain


def test_mask_leaves_ordinary_text_alone():
    text = "连接超时：203.0.113.10:9030，耗时 2648ms"
    assert log_view.mask_sensitive(text) == text


def test_mask_handles_none_and_empty():
    assert log_view.mask_sensitive(None) == ""
    assert log_view.mask_sensitive("") == ""


class TestDeploymentSecrets:
    @pytest.mark.parametrize(("line", "probe"), [
        ("Authorization: Bearer synthetic123", "synthetic123"),
        ("status password='synthetic123'", "synthetic123"),
        ('{"api_key":"synthetic123"}', "synthetic123"),
        ("https://deploy:synthetic123@repo.test/a", "synthetic123"),
        ("value=" + "YWJjZGVm" * 8, "YWJjZGVm"),
        ("-----BEGIN PRIVATE KEY-----\nsynthetic123\n-----END PRIVATE KEY-----", "synthetic123"),
        ("-----BEGIN CERTIFICATE-----", "CERTIFICATE"),
    ])
    def test_detect_and_mask_before_persistence(self, line, probe):
        assert log_view.has_deployment_secret(line)
        assert probe not in log_view.mask_sensitive(line, deployment=True)

    def test_digest_and_existing_display_mode(self):
        digest = "sha256:" + "a1b2c3d4" * 8
        assert not log_view.has_deployment_secret(digest)
        assert log_view.mask_sensitive(digest, deployment=True) == digest
        assert log_view.mask_sensitive("api_key=synthetic123") == "api_key=synthetic123"


# ---------------------------------------------------------------- 明细


def test_build_detail_converts_datetime_and_masks():
    rows = [
        {
            "ID": 123,
            "GEN_TIME": datetime(2026, 11, 13, 13, 40, 0, 256000),
            "SOURCE": "demo-pos",
            "LOGGER_CLASS": "a.b.C",
            "content_brief": "手机 13900001111",
            "exception_brief": None,
            "REQUEST_ID": "",
        }
    ]
    item = log_view.build_detail(rows)[0]
    assert item["id"] == "123"
    assert item["time"] == "2026-11-13 13:40:00"       # JSON 安全（不是 datetime）
    assert item["content"] == "手机 139****1111"
    assert item["exception"] == ""


def test_next_cursor_formats_milliseconds():
    rows = [{"ID": 42, "GEN_TIME": datetime(2026, 11, 13, 10, 0, 0, 123000)}]
    assert log_view.next_cursor(rows) == {
        "after_time": "2026-11-13 10:00:00.123",
        "after_id": "42",
    }
    assert log_view.next_cursor([]) is None
    assert log_view.next_cursor([{"GEN_TIME": "2026-11-13 10:00:00"}]) is None


# ---------------------------------------------------------------- 空态提示


def test_recent_hint_excludes_current_day():
    rows = [
        {"gen_day": 20261113, "total": 0, "error_cnt": 0},
        {"gen_day": 20261112, "total": 1285789, "error_cnt": 2374},
        {"gen_day": 20261111, "total": 1584030, "error_cnt": 2436},
    ]
    hint = log_view.recent_hint(rows, gen_day=20261113)
    assert hint["other_total"] == 1285789 + 1584030
    assert hint["has_other_data"] is True
    assert hint["best"]["date"] == "2026-11-11"        # 条数最多的那天
    assert [item["current"] for item in hint["days"]] == [True, False, False]


def test_recent_hint_without_other_data():
    hint = log_view.recent_hint([{"gen_day": 20261113, "total": 0}], gen_day=20261113)
    assert hint["has_other_data"] is False
    assert hint["best"] is None
    assert hint["other_total"] == 0
