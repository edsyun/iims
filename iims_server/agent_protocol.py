"""iims_server/agent_protocol.py — 主机上报通道的**线协议编解码**（纯函数）。

协议形态：``text/plain``，每行一条记录，字段用 TAB 分隔；**承载任意字节的字段一律 base64**。

**为什么不用 JSON**：主机侧是 POSIX sh（不保证有 python/jq），而它要编码的字段里有
``systemctl`` / ``df`` 的多行输出——在 sh 里手写 JSON 转义（引号 / 反斜杠 / 换行）是经典 bug 源。
TAB + base64 让格式对任何字节都成立，两端各十几行就够。

本模块**不碰 DB、不碰 HTTP、不 import FastAPI**：路由只负责取 body / 拼响应，
编排（谁该采、令牌对不对）在 `agent_collect`。

base64 注意：GNU/BSD 的 `base64` 命令会按 76 列**折行**，主机侧必须 `| tr -d '\\n'`；
本模块的 :func:`b64_encode` 用 ``base64.b64encode``（不折行）。
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass

__all__ = [
    "CONTENT_TYPE",
    "ProtocolError",
    "HeartbeatRequest",
    "ReportedMetric",
    "ReportRequest",
    "b64_encode",
    "b64_decode",
    "decode_heartbeat_request",
    "decode_report",
    "encode_plan",
    "encode_no_collect",
    "encode_report_ack",
]

#: 请求与响应的 Content-Type（心跳、上报、应答统一用它）。
CONTENT_TYPE = "text/plain; charset=utf-8"

_TAB = "\t"


class ProtocolError(Exception):
    """线协议不合法；``str(err)`` 是可直接回给主机的**中文**原因（路由映射成 400）。"""


def b64_encode(data: bytes) -> str:
    """编码为**不折行**的 base64。"""
    return base64.b64encode(data).decode("ascii")


def b64_decode(field: str) -> bytes:
    if not field:
        return b""
    try:
        return base64.b64decode(field, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProtocolError(f"字段不是合法的 base64：{exc}") from exc


def _lines(raw: bytes) -> list[list[str]]:
    """按行切、按 TAB 切；忽略空行。非 UTF-8 直接拒绝（协议是 text/plain）。"""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ProtocolError("请求体不是 UTF-8 文本（本协议的 Content-Type 是 text/plain）") from exc
    return [line.split(_TAB) for line in text.splitlines() if line.strip()]


def _field(parts: list[str], index: int) -> str:
    return parts[index] if len(parts) > index else ""


@dataclass(frozen=True)
class HeartbeatRequest:
    """主机自报的信息（只用于诊断：版本闸门与页面显示，**不落库主机时间**）。"""

    agent_version: str
    hostname: str
    host_time: str


def decode_heartbeat_request(raw: bytes) -> HeartbeatRequest:
    agent_version = hostname = host_time = ""
    for parts in _lines(raw):
        key = parts[0]
        if key == "agent_version":
            agent_version = _field(parts, 1)
        elif key == "hostname":
            hostname = b64_decode(_field(parts, 1)).decode("utf-8", "replace")
        elif key == "host_time":
            host_time = _field(parts, 1)
    return HeartbeatRequest(agent_version=agent_version, hostname=hostname, host_time=host_time)


def encode_plan(
    *,
    request_id: str,
    expires_at: str,
    metrics,
    interval: int = 60,
) -> str:
    """`COLLECT yes` + 待采请求 + **命令清单**（从 `COLLECTION_COMMANDS` 渲染，不手抄第二份）。"""
    lines = [
        f"COLLECT{_TAB}yes",
        f"REQUEST_ID{_TAB}{request_id}",
        f"EXPIRES_AT{_TAB}{expires_at}",
        f"INTERVAL{_TAB}{interval}",
    ]
    for name, command in metrics:
        lines.append(f"METRIC{_TAB}{name}{_TAB}{b64_encode(command.encode('utf-8'))}")
    return "\n".join(lines) + "\n"


def encode_no_collect(*, reason: str, interval: int = 60) -> str:
    return f"COLLECT{_TAB}no\nREASON{_TAB}{reason}\nINTERVAL{_TAB}{interval}\n"


@dataclass(frozen=True)
class ReportedMetric:
    """主机跑完一条命令的**原始**结果（解析与换算都在服务端，见 `parse_metric_output`）。"""

    name: str
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class ReportRequest:
    request_id: str
    agent_version: str
    results: tuple[ReportedMetric, ...]


def decode_report(raw: bytes) -> ReportRequest:
    request_id = agent_version = ""
    results: list[ReportedMetric] = []
    for parts in _lines(raw):
        key = parts[0]
        if key == "REQUEST_ID":
            request_id = _field(parts, 1)
        elif key == "AGENT_VERSION":
            agent_version = _field(parts, 1)
        elif key == "RESULT":
            if len(parts) != 5:
                raise ProtocolError(
                    "RESULT 行必须是 5 个字段（RESULT / 指标名 / 退出码 / stdout / stderr），"
                    f"实际 {len(parts)} 个"
                )
            name = parts[1]
            if not name:
                raise ProtocolError("RESULT 行的指标名不能为空")
            try:
                exit_code = int(parts[2])
            except ValueError as exc:
                raise ProtocolError(f"退出码必须是十进制整数（指标 {name}）") from exc
            results.append(
                ReportedMetric(
                    name=name,
                    exit_code=exit_code,
                    stdout=b64_decode(parts[3]).decode("utf-8", "replace"),
                    stderr=b64_decode(parts[4]).decode("utf-8", "replace"),
                )
            )
    if not request_id:
        raise ProtocolError("缺少 REQUEST_ID 行")
    if not results:
        raise ProtocolError("一次上报必须至少包含一条 RESULT 行")
    return ReportRequest(
        request_id=request_id, agent_version=agent_version, results=tuple(results)
    )


def encode_report_ack(saved: int, failed: int, error: str = "") -> str:
    """`SAVED` / `FAILED` / 可选 `ERROR`（base64；主机侧**不强制解码**，直接进 syslog）。"""
    lines = [f"SAVED{_TAB}{saved}", f"FAILED{_TAB}{failed}"]
    if error:
        lines.append(f"ERROR{_TAB}{b64_encode(error.encode('utf-8'))}")
    return "\n".join(lines) + "\n"
