# iims_server/core/ngx_lite.py
"""OpenResty 入口日志（edge_json）lite 看板取数的**纯函数层**（零 I/O）。

分层与口径见 docs/designs/2026-11-15-ngx-lite-dashboard-design.md §2/§4：
本模块只做「一行文本 → 轻量行 dict」与「行 → 单趟聚合 → finalize 行集」，
不碰文件系统、不 import 服务端；目录发现 / 文件选择 / 读取 / TTL 缓存
在 `iims_server/ngx_lite_source.py`。

## 核心契约：聚合行键与 Doris 白名单 SQL 逐键一致

`finalize` 产出的六组行与 `log_query._NGX_*` 六条 SQL 的列名**逐键一致**
（summary = pv/uv/err_cnt/retry_cnt/bytes_out/avg_rt、hourly = hour_bucket/pv/err_cnt、
routes = route/server/pv/err_cnt、top_uris = uri/cnt/p95/err_cnt、status = status/cnt、
peak = minute_bucket/cnt），因此 `log_view.build_ngx_*` 装配、五状态 payload、
模板渲染**全量复用——lite 与 Doris 共用同一套页面代码**。
`tests/test_core_ngx_lite.py` 的对齐测试是这条契约的机器保证。

## 口径（与 Doris SQL 语义对齐；唯一刻意差异 = p95，写进 lite 脚注）

- 行所属日 = `time` 原文前 10 位（+08:00 原文日；设计稿 A-1：lite 以行原文日为准，
  不做时区折算）；
- `err_cnt` = `status >= 500`（499 计 PV 不算 err，与 `SUM(IF(status>=500,1,0))` 同语义）；
- `retry_cnt` = `upstream_addr` 含 `,`（与 `LIKE '%,%'` 同语义：组内重试；
  跨组 `" : "` 分隔串里通常也含逗号，同 Doris 行为）；
- `uv` = `remote_addr` 去重集合——所有节点的行喂**同一个累加器**，
  跨节点合并 = 并集、`avg_rt` 加权，自动成立（设计稿 §4.4，不存在"各节点均值再平均"）；
- `avg_rt` = Σ request_time / 样本数；
- `p95` = 样本内精确分位（最近邻秩）；Doris 版是 `percentile_approx` 近似——
  口径差异写进 lite 脚注（AGENTS §4 第 6 条：差异必须写进报告，不抹平）；
- **「拿不到的不冒充 0」**：status / bytes_sent / request_time 缺失或非法 →
  行仍计 PV，该指标不计入分子分母（AGENTS §4 第 3 条）。
"""

from __future__ import annotations

import json
import math
from datetime import datetime
from typing import Any, Mapping

__all__ = [
    "parse_line",
    "DayAgg",
    "finalize",
]

#: `$time_iso8601` 的最短长度（`YYYY-MM-DDTHH:MM:SS`），日/时/分桶全靠前 16 位切片。
_TIME_MIN_LEN = 19


def _normalize_time(value: Any) -> str | None:
    """把 `time` 规整成可切片的 `YYYY-MM-DDTHH:MM:SS…` 形态；不合法返回 None。

    edge_json 的 `$time_iso8601` 是固定形态（`2026-11-15T17:52:21+08:00`），
    直接切片取日/时/分；形状不符（格式漂移）时退 `datetime.fromisoformat`
    规整一次——再不行就是坏行，交给调用方计数。
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < _TIME_MIN_LEN:
        return None
    if (
        text[4] == "-"
        and text[7] == "-"
        and text[10] == "T"
        and text[13] == ":"
        and text[16] == ":"
    ):
        return text
    try:
        return datetime.fromisoformat(text).isoformat()
    except ValueError:
        return None


def _coerce_int(value: Any) -> int | None:
    """宽松取整；缺失 / `-` 占位 / 非法 → None（该指标不计入分子分母）。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _coerce_float(value: Any) -> float | None:
    """:func:`_coerce_int` 的浮点版（`request_time` 为 `-` 时 float 抛 ValueError → None）。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_line(line: str) -> dict[str, Any] | None:
    """解析一行 edge_json 访问日志；坏行返回 None（由调用方计入 parsed_errors）。

    空行返回 None 但**不算坏行**（logrotate 切割后的文件尾可能多出空行）。
    数值字段缺失 / 非法 → 该键为 None，**行本身照常返回**——行仍计 PV。
    """
    stripped = line.strip()
    if not stripped:
        return None
    try:
        obj = json.loads(stripped)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    time_text = _normalize_time(obj.get("time"))
    if time_text is None:
        return None
    upstream_addr = obj.get("upstream_addr")
    return {
        "time": time_text,
        "day": time_text[:10],
        "hour": time_text[11:13],
        "minute": time_text[11:16],
        "status": _coerce_int(obj.get("status")),
        "bytes_sent": _coerce_int(obj.get("bytes_sent")),
        "request_time": _coerce_float(obj.get("request_time")),
        "uri": str(obj.get("uri") or ""),
        "route": str(obj.get("route") or ""),
        "server": str(obj.get("server") or ""),
        "remote_addr": str(obj.get("remote_addr") or ""),
        "upstream_addr": "" if upstream_addr is None else str(upstream_addr),
    }


class DayAgg:
    """单趟日聚合器：一次扫描的所有节点、所有文件的行喂同一实例。

    跨节点合并语义（设计稿 §4.4：计数相加、UV 并集、avg_rt 加权）由"喂同一
    累加器"自动成立；VIP active-backup 下同一请求只到一台，不存在双记相加错误。
    """

    __slots__ = (
        "pv",
        "err_cnt",
        "retry_cnt",
        "bytes_out",
        "rt_sum",
        "rt_cnt",
        "uv",
        "hourly",
        "routes",
        "uris",
        "status",
        "minutes",
    )

    def __init__(self) -> None:
        self.pv = 0
        self.err_cnt = 0
        self.retry_cnt = 0
        self.bytes_out = 0
        self.rt_sum = 0.0
        self.rt_cnt = 0
        self.uv: set[str] = set()
        #: hour（"HH"）→ [pv, err_cnt]
        self.hourly: dict[str, list[int]] = {}
        #: (route, server) → [pv, err_cnt]
        self.routes: dict[tuple[str, str], list[int]] = {}
        #: uri → [cnt, err_cnt, request_time 样本列表]
        self.uris: dict[str, list[Any]] = {}
        #: status → cnt
        self.status: dict[int, int] = {}
        #: minute（"HH:MM"）→ cnt
        self.minutes: dict[str, int] = {}

    def feed(self, row: Mapping[str, Any]) -> None:
        """累加一行 :func:`parse_line` 的产物（口径见模块 docstring）。"""
        status = row.get("status")
        is_err = status is not None and status >= 500
        rt = row.get("request_time")

        self.pv += 1
        if is_err:
            self.err_cnt += 1
        if "," in (row.get("upstream_addr") or ""):
            self.retry_cnt += 1
        bytes_sent = row.get("bytes_sent")
        if bytes_sent is not None:
            self.bytes_out += bytes_sent
        if rt is not None:
            self.rt_sum += rt
            self.rt_cnt += 1
        remote_addr = row.get("remote_addr") or ""
        if remote_addr:
            self.uv.add(remote_addr)

        hour_bucket = self.hourly.setdefault(row["hour"], [0, 0])
        hour_bucket[0] += 1
        if is_err:
            hour_bucket[1] += 1

        route_bucket = self.routes.setdefault((row["route"], row["server"]), [0, 0])
        route_bucket[0] += 1
        if is_err:
            route_bucket[1] += 1

        uri_bucket = self.uris.setdefault(row["uri"], [0, 0, []])
        uri_bucket[0] += 1
        if is_err:
            uri_bucket[1] += 1
        if rt is not None:
            uri_bucket[2].append(rt)

        if status is not None:
            self.status[status] = self.status.get(status, 0) + 1

        minute = row["minute"]
        self.minutes[minute] = self.minutes.get(minute, 0) + 1


def _percentile_nearest_rank(sorted_samples: list[float], q: float) -> float:
    """最近邻秩精确分位（样本已升序）。与 Doris `percentile_approx` 的差异见模块 docstring。"""
    index = math.ceil(q * len(sorted_samples)) - 1
    return sorted_samples[max(0, min(index, len(sorted_samples) - 1))]


def finalize(agg: DayAgg, *, status_limit: int = 20) -> dict[str, list[dict[str, Any]]]:
    """产出六组聚合行（行键契约见模块 docstring；排序与 Doris SQL 的 ORDER BY 一致）。

    `top_uris` 返回**全量排序行集、不切片**——切片点在 collect 层
    （与 Doris 路径 `LIMIT %(limit)s` 同位），TTL 缓存因此与 limit 解耦。
    """
    avg_rt = (agg.rt_sum / agg.rt_cnt) if agg.rt_cnt else None
    summary = [
        {
            "pv": agg.pv,
            "uv": len(agg.uv),
            "err_cnt": agg.err_cnt,
            "retry_cnt": agg.retry_cnt,
            "bytes_out": agg.bytes_out,
            "avg_rt": avg_rt,
        }
    ]
    hourly = [
        {"hour_bucket": hour, "pv": pv, "err_cnt": err}
        for hour, (pv, err) in sorted(agg.hourly.items())
    ]
    routes = [
        {"route": route, "server": server, "pv": pv, "err_cnt": err}
        for (route, server), (pv, err) in sorted(
            agg.routes.items(), key=lambda item: item[1][0], reverse=True
        )
    ]
    top_uris = [
        {
            "uri": uri,
            "cnt": cnt,
            "p95": _percentile_nearest_rank(sorted(samples), 0.95) if samples else None,
            "err_cnt": err,
        }
        for uri, (cnt, err, samples) in sorted(
            agg.uris.items(), key=lambda item: item[1][0], reverse=True
        )
    ]
    status = [
        {"status": code, "cnt": cnt}
        for code, cnt in sorted(
            agg.status.items(), key=lambda item: item[1], reverse=True
        )[:status_limit]
    ]
    peak: list[dict[str, Any]] = []
    if agg.minutes:
        minute, cnt = max(agg.minutes.items(), key=lambda item: item[1])
        peak = [{"minute_bucket": minute, "cnt": cnt}]
    return {
        "summary": summary,
        "hourly": hourly,
        "routes": routes,
        "top_uris": top_uris,
        "status": status,
        "peak": peak,
    }
