# tests/test_server_ngx_lite_source.py
"""`iims_server/ngx_lite_source.py`（共享目录 I/O 层）的用例。

**硬约束：绝不碰真实共享目录 / 入口机**——全部在 `tmp_path` 造目录与文件，
env 用 monkeypatch 指过去（AGENTS §2 第 2 条同款纪律）。缓存模块级共享，
每个用例前后 `reset_cache()`。

钉住五件事：

1. **env 闸门**：`IIMS_NGX_LITE_DIR` 空/未设 = lite 数据源不存在；目录缺失 = 不可用；
2. **文件圈定**：首行起始日 + mtime 终止日——典型只扫主文件 + `.1.gz`，不扫 14 天全量；
3. **扫描正确性**：跨节点合并、跨日过滤、gzip 轮转件、前缀快速通道与退化路径、坏行计数；
4. **TTL 缓存**：命中不重扫（cached=True、elapsed=0）、过期重扫、失败不缓存；
5. **失败分类**：目录不可读 / 无节点子目录 / gzip 损坏 / 扫描超时 → 各自的中文文案。
"""

from __future__ import annotations

import gzip
import json
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from iims_server.core import ngx_lite
from iims_server import ngx_lite_source
from iims_server import log_query


# ---------------------------------------------------------------- 夹具与造数


@pytest.fixture
def lite_root(tmp_path, monkeypatch):
    """共享目录根：env 指向 tmp_path，缓存前后清空。"""
    root = tmp_path / "ngx-share"
    root.mkdir()
    monkeypatch.setenv(ngx_lite_source.ENV_LITE_DIR, str(root))
    ngx_lite_source.reset_cache()
    yield root
    ngx_lite_source.reset_cache()


def _row(**overrides) -> dict:
    base = {
        "time": "2026-11-15T10:00:00+08:00",
        "route": "other",
        "server": "possvc-offline.cdf-hn.com",
        "remote_addr": "10.178.98.8",
        "uri": "/security/imageCaptcha/get",
        "status": 200,
        "bytes_sent": 1714,
        "request_time": 0.021,
        "upstream_addr": "10.178.8.121:19000",
    }
    base.update(overrides)
    return base


def _line(**overrides) -> str:
    return json.dumps(_row(**overrides), ensure_ascii=False)


def _seed(path: Path, lines: list[str], *, gz: bool = False, mtime: datetime | None = None) -> Path:
    """写一个日志文件（可选 gzip / 自定义 mtime）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if gz:
        path.write_bytes(gzip.compress(payload))
    else:
        path.write_bytes(payload)
    if mtime is not None:
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
    return path


def _relative_day(offset_days: int) -> date:
    return date.today() - timedelta(days=offset_days)


def _day_lines(day: date, *, uri: str = "/a", count: int = 1, **overrides) -> list[str]:
    return [
        _line(time=f"{day.isoformat()}T10:00:{second:0>2}+08:00", uri=uri, **overrides)
        for second in range(count)
    ]


# ---------------------------------------------------------------- env 闸门


def test_env_gate(monkeypatch, tmp_path):
    monkeypatch.delenv(ngx_lite_source.ENV_LITE_DIR, raising=False)
    assert ngx_lite_source.base_dir() is None
    assert not ngx_lite_source.available()

    monkeypatch.setenv(ngx_lite_source.ENV_LITE_DIR, "  ")  # 空白等同未设
    assert ngx_lite_source.base_dir() is None

    monkeypatch.setenv(ngx_lite_source.ENV_LITE_DIR, str(tmp_path / "nope"))
    assert ngx_lite_source.base_dir() is not None
    assert not ngx_lite_source.available()  # 目录不存在 = 不可用

    monkeypatch.setenv(ngx_lite_source.ENV_LITE_DIR, str(tmp_path))
    assert ngx_lite_source.available()


def test_node_dirs_lists_only_directories(lite_root):
    (lite_root / "web01").mkdir()
    (lite_root / "web02").mkdir()
    (lite_root / "stray.txt").write_text("x")  # 散落文件不是节点
    assert [p.name for p in ngx_lite_source.node_dirs(lite_root)] == ["web01", "web02"]

    with pytest.raises(ngx_lite_source.LiteUnavailable):
        ngx_lite_source.node_dirs(lite_root / "gone")


# ---------------------------------------------------------------- 文件圈定


def test_select_files_bounds_by_start_day_and_mtime(lite_root):
    """首行起始日 + mtime 终止日圈定：目标日只碰"可能含它"的文件。"""
    node = lite_root / "web01"
    today = _relative_day(0)
    yesterday = _relative_day(1)
    day_before = _relative_day(2)
    _seed(node / "access.jsonl", _day_lines(today))  # 主文件：今天，mtime 现在
    _seed(node / "access.jsonl.1.gz", _day_lines(yesterday), gz=True)  # 昨天轮走，mtime 现在
    two_days_ago_23 = datetime(day_before.year, day_before.month, day_before.day, 23, 0)
    _seed(
        node / "access.jsonl.2.gz",
        _day_lines(day_before),
        gz=True,
        mtime=two_days_ago_23,  # 前天夜里轮走
    )

    picked_today = {p.name for p in ngx_lite_source.select_files(node, today)}
    assert picked_today == {"access.jsonl", "access.jsonl.1.gz"}  # .2.gz mtime 太早

    picked_yesterday = {p.name for p in ngx_lite_source.select_files(node, yesterday)}
    assert picked_yesterday == {"access.jsonl.1.gz"}  # 主文件起始日 > 昨天；.2.gz mtime ≤ 前天

    picked_day_before = {p.name for p in ngx_lite_source.select_files(node, day_before)}
    assert picked_day_before == {"access.jsonl.2.gz"}  # .1.gz 起始日 > 前天


# ---------------------------------------------------------------- 扫描正确性


def test_scan_day_merges_nodes_and_filters_days(lite_root):
    """跨节点合并（计数相加、UV 并集、avg_rt 加权）+ 行级日过滤 + gzip 轮转件。"""
    today = _relative_day(0)
    yesterday = _relative_day(1)
    _seed(lite_root / "web01" / "access.jsonl", _day_lines(today, count=1, remote_addr="10.1.1.1", request_time=0.1)
          + _day_lines(today, uri="/b", count=1, remote_addr="10.1.1.2", request_time=0.3))
    _seed(lite_root / "web02" / "access.jsonl",
          _day_lines(today, count=1, remote_addr="10.1.1.1", request_time=0.2))
    _seed(lite_root / "web02" / "access.jsonl.1.gz",
          _day_lines(yesterday, count=1, remote_addr="10.9.9.9"), gz=True)

    scan = ngx_lite_source.scan_day(today)
    assert scan.cached is False
    assert scan.parsed_errors == 0
    assert scan.files_scanned == 3  # web01 主件 + web02 主件 + web02 轮转件（行全被日过滤）
    summary = scan.rows["summary"][0]
    assert summary["pv"] == 3
    assert summary["uv"] == 2
    assert summary["avg_rt"] == (0.1 + 0.3 + 0.2) / 3
    assert [r["uri"] for r in scan.rows["top_uris"]] == ["/a", "/b"]  # cnt 平手保插入序

    scan_yesterday = ngx_lite_source.scan_day(yesterday)
    assert scan_yesterday.rows["summary"][0]["pv"] == 1  # 只来自 .1.gz
    assert scan_yesterday.rows["summary"][0]["uv"] == 1


def test_scan_day_counts_bad_lines(lite_root):
    node = lite_root / "web01"
    today = _relative_day(0)
    _seed(node / "access.jsonl", _day_lines(today, count=1) + ["not-json", ""])

    scan = ngx_lite_source.scan_day(today)
    assert scan.rows["summary"][0]["pv"] == 1  # 坏行不冒充数据
    assert scan.parsed_errors == 1  # 空行不算坏行


def test_prefix_fast_path_skips_other_days(lite_root):
    """`time` 第一字段 → 前缀快速通道：其他日期的行不解析、不计坏行。"""
    node = lite_root / "web01"
    today = _relative_day(0)
    yesterday = _relative_day(1)
    _seed(
        node / "access.jsonl",
        _day_lines(today, count=1)
        + _day_lines(yesterday, count=1)  # 不匹配今日前缀 → 直接跳过
        + _day_lines(today, uri="/b", count=1),
    )
    scan = ngx_lite_source.scan_day(today)
    assert scan.rows["summary"][0]["pv"] == 2
    assert scan.parsed_errors == 0


def test_prefix_fallback_full_parse(lite_root):
    """首行 `time` 非第一字段（格式漂移）→ 逐行全解析：正确性不受影响，坏行照计数。"""
    node = lite_root / "web01"
    today = _relative_day(0)
    yesterday = _relative_day(1)
    drifted = json.dumps(_row(time=f"{today.isoformat()}T10:00:00+08:00"), ensure_ascii=False)
    drifted = '{"route":"other",' + drifted[1:]  # 挪走 time 的第一字段位
    _seed(
        node / "access.jsonl",
        [drifted]
        + [_line(time=f"{yesterday.isoformat()}T10:00:00+08:00")]
        + _day_lines(today, uri="/b", count=1)
        + ["still-not-json"],
    )
    scan = ngx_lite_source.scan_day(today)
    assert scan.rows["summary"][0]["pv"] == 2  # 漂移行 + 正常行
    assert scan.parsed_errors == 1


def test_day_without_files_returns_empty_scan(lite_root):
    node = lite_root / "web01"
    today = _relative_day(0)
    yesterday = _relative_day(1)
    # 主文件只含昨天的行、mtime 停在昨天夜里：今天 > mtime 日 → 不纳入，files_scanned = 0
    yesterday_23 = datetime(yesterday.year, yesterday.month, yesterday.day, 23, 0)
    _seed(node / "access.jsonl", _day_lines(yesterday, count=1), mtime=yesterday_23)
    scan = ngx_lite_source.scan_day(today)
    assert scan.files_scanned == 0
    assert scan.rows["summary"][0]["pv"] == 0

    # 文件刚写入（mtime 今天）但行都是昨天的：文件纳入、行被日过滤，pv 仍 0
    _seed(node / "access.jsonl", _day_lines(yesterday, count=1))
    ngx_lite_source.reset_cache()
    scan = ngx_lite_source.scan_day(today)
    assert scan.files_scanned == 1
    assert scan.rows["summary"][0]["pv"] == 0


# ---------------------------------------------------------------- 失败分类


def test_scan_day_without_env_raises(monkeypatch):
    monkeypatch.delenv(ngx_lite_source.ENV_LITE_DIR, raising=False)
    ngx_lite_source.reset_cache()
    with pytest.raises(ngx_lite_source.LiteUnavailable, match="未配置"):
        ngx_lite_source.scan_day(_relative_day(0))


def test_scan_day_without_node_dirs_raises(lite_root):
    with pytest.raises(ngx_lite_source.LiteUnavailable, match="没有节点子目录"):
        ngx_lite_source.scan_day(_relative_day(0))


def test_gzip_corrupt_raises_failed(lite_root):
    """gzip 损坏 = 文件级失败（LiteScanFailed），不是坏行计数。"""
    node = lite_root / "web01"
    today = _relative_day(0)
    _seed(node / "access.jsonl", _day_lines(today, count=1))
    _seed(node / "access.jsonl.1.gz", [], gz=False)
    (node / "access.jsonl.1.gz").write_bytes(b"\x1f\x8bcorrupt-not-gzip")  # 魔数在、流是坏的

    with pytest.raises(ngx_lite_source.LiteScanFailed, match="日志文件不可读"):
        ngx_lite_source.scan_day(today)


def test_scan_timeout(monkeypatch, lite_root):
    """扫描超墙钟上限 → LiteScanTimeout（NFS hang 兜底）；daemon 线程滞留不拖死调用方。"""
    (lite_root / "web01").mkdir()
    monkeypatch.setattr(ngx_lite_source, "_scan_uncached", lambda day, bounds: time.sleep(0.3))
    monkeypatch.setattr(ngx_lite_source, "SCAN_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(ngx_lite_source.LiteScanTimeout, match="读取超时"):
        ngx_lite_source.scan_day(_relative_day(0))


# ---------------------------------------------------------------- TTL 缓存


def test_cache_ttl_hit_and_expiry(lite_root, monkeypatch):
    monkeypatch.setattr(log_query, "LOG_CACHE_TTL", 30.0)
    node = lite_root / "web01"
    today = _relative_day(0)
    _seed(node / "access.jsonl", _day_lines(today, count=1))

    first = ngx_lite_source.scan_day(today, now=1000.0)
    assert first.cached is False
    assert first.rows["summary"][0]["pv"] == 1

    _seed(node / "access.jsonl", _day_lines(today, count=2))  # TTL 内追加：仍读旧缓存

    hit = ngx_lite_source.scan_day(today, now=1010.0)
    assert hit.cached is True
    assert hit.elapsed_ms == 0  # 没发生扫描，不冒充扫描耗时
    assert hit.rows["summary"][0]["pv"] == 1

    fresh = ngx_lite_source.scan_day(today, now=2000.0)  # TTL 过期：重扫见新行
    assert fresh.cached is False
    assert fresh.rows["summary"][0]["pv"] == 2


def test_failure_is_not_cached(lite_root, monkeypatch):
    """失败不缓存：恢复后下一次扫描立即可见（与 log_query.fetch 同纪律）。"""
    monkeypatch.setattr(log_query, "LOG_CACHE_TTL", 30.0)
    today = _relative_day(0)
    with pytest.raises(ngx_lite_source.LiteUnavailable):
        ngx_lite_source.scan_day(today, now=1000.0)  # 还没有节点子目录

    _seed(lite_root / "web01" / "access.jsonl", _day_lines(today, count=1))
    scan = ngx_lite_source.scan_day(today, now=1001.0)
    assert scan.cached is False  # 没被"失败"污染
    assert scan.rows["summary"][0]["pv"] == 1


# ---------------------------------------------------------------- 日内时间段过滤（2026-11-20）

def test_scan_day_time_bounds_filter_rows(lite_root):
    """时间段过滤与 Doris SQL 逐秒一致：首秒（>=）含、上界秒（<）不含；峰值分钟随窗口走。"""
    day = _relative_day(0)
    node = lite_root / "web01"
    node.mkdir()
    lines = [
        _line(time=f"{day.isoformat()}T08:00:00+08:00", uri="/in"),    # 首秒：含
        _line(time=f"{day.isoformat()}T08:30:15+08:00", uri="/in"),    # 窗内
        _line(time=f"{day.isoformat()}T08:30:20+08:00", uri="/in"),    # 窗内：让 08:30 不与 08:00 平局
        _line(time=f"{day.isoformat()}T12:31:00+08:00", uri="/out"),   # 上界秒：不含
        _line(time=f"{day.isoformat()}T20:00:00+08:00", uri="/out"),   # 窗外
        _line(time=f"{(day - timedelta(days=1)).isoformat()}T09:00:00+08:00", uri="/yesterday"),
    ]
    _seed(node / "access.jsonl", lines)
    bounds = (f"{day.isoformat()} 08:00:00", f"{day.isoformat()} 12:31:00")
    scan = ngx_lite_source.scan_day(day, bounds=bounds)
    assert scan.rows["summary"][0]["pv"] == 3
    assert {row["uri"] for row in scan.rows["top_uris"]} == {"/in"}
    assert scan.rows["peak"][0]["minute_bucket"] == "08:30"

    # 全天默认边界：五行全含（昨天的行仍按日过滤排除）
    full = (
        f"{day.isoformat()} 00:00:00",
        f"{(day + timedelta(days=1)).isoformat()} 00:00:00",
    )
    scan_full = ngx_lite_source.scan_day(day, bounds=full)
    assert scan_full.rows["summary"][0]["pv"] == 5


def test_scan_day_bounds_cache_keyed_separately(lite_root):
    """不同时间段的扫描各自缓存不串数；同一 bounds 第二次命中（cached=True）。"""
    day = _relative_day(0)
    node = lite_root / "web01"
    node.mkdir()
    _seed(
        node / "access.jsonl",
        [
            _line(time=f"{day.isoformat()}T08:00:00+08:00", uri="/morning"),
            _line(time=f"{day.isoformat()}T20:00:00+08:00", uri="/evening"),
        ],
    )
    morning = (f"{day.isoformat()} 00:00:00", f"{day.isoformat()} 12:00:00")
    evening = (f"{day.isoformat()} 12:00:00", f"{(day + timedelta(days=1)).isoformat()} 00:00:00")

    first = ngx_lite_source.scan_day(day, bounds=morning)
    assert first.cached is False
    assert {row["uri"] for row in first.rows["top_uris"]} == {"/morning"}

    assert ngx_lite_source.scan_day(day, bounds=morning).cached is True
    other = ngx_lite_source.scan_day(day, bounds=evening)
    assert other.cached is False
    assert {row["uri"] for row in other.rows["top_uris"]} == {"/evening"}
