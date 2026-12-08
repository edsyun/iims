"""飞书、邮件和站内消息共用的轮次异常摘要，不负责取数或发送。"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from urllib.parse import urlsplit

BASE_URL_ENV = "IIMS_BASE_URL"
ESCALATE_AFTER = 3
_MAX_FAILURES = 3
_SENSITIVE_LABEL = re.compile(
    r"[=@/\\]|:\d{2,5}\b|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b|(?:[0-9a-f]*:){2,}",
    re.IGNORECASE,
)


def _safe_label(value: str, fallback: str, *, limit: int) -> str:
    label = " ".join(value.split())
    label = "".join(char for char in label if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    if not label or _SENSITIVE_LABEL.search(label):
        return fallback
    label = label.replace("<", "＜").replace(">", "＞")
    return label if len(label) <= limit else f"{label[:limit - 1]}…"


def _failure_reason(item) -> str:
    is_http = item["kind"] == "http"
    fallback = "检查失败" if is_http else "实例检查失败"
    try:
        detail = json.loads(item["detail_json"] or "{}")
    except (TypeError, ValueError):
        return fallback
    if not isinstance(detail, dict):
        return fallback
    messages = detail.get("messages")
    prefixes = (
        ("DNS 解析失败", "URL 无法解析", "URL 端口无效", "TLS 握手", "请求超时", "连接失败",
         "响应超时", "证书已于", "证书检查失败") if is_http else
        ("连接超时", "认证失败", "认证插件不可用", "连接被拒绝", "连接失败", "PING 未返回 PONG")
    )
    if isinstance(messages, list):
        for message in reversed(messages):
            if not isinstance(message, str):
                continue
            if is_http and message.startswith("接口异常"):
                message = message.partition("：")[2]
            for reason in prefixes:
                if message.startswith(reason):
                    return {"证书已于": "证书已过期", "TLS 握手": "TLS 握手失败"}.get(reason, reason)
    status = detail.get("http_status")
    if is_http and type(status) is int and 100 <= status <= 599:
        return f"检查失败（HTTP {status}）"
    return fallback


def build_summary(
    row, items, *, project_name: str, streak: int, escalate_after: int = ESCALATE_AFTER,
) -> tuple[str, list[str]]:
    """先列失败结论和对象，卡片与纯文本共用同一份摘要。"""
    name = _safe_label(project_name, "项目", limit=24)
    failures = [
        item for item in items
        if item["kind"] in ("http", "db") and item["verdict"] == "fail"
    ]
    count = len(failures)
    headline = f"{name} · 巡检异常｜"
    if count:
        headline += f"{count} 项失败 · "
    headline += f"连续 {streak} 轮" if streak else "本轮失败"
    lines = [f"轮次 #{row['id']} ｜开始 {row['started_at']}"]
    if streak >= escalate_after:
        lines.append("连续多轮异常，请尽快处理")
    if not failures:
        lines.append("本轮异常，未取得可展示的 HTTP / 数据库失败明细")
        return headline, lines
    lines.append(f"HTTP / 数据库检查失败 {count} 项")
    for item in failures[:_MAX_FAILURES]:
        kind = "HTTP" if item["kind"] == "http" else "数据库"
        label = _safe_label(item["name"], f"{kind} 检查项", limit=48)
        lines.append(f"• {kind} · {label} — {_failure_reason(item)}")
    if count > _MAX_FAILURES:
        lines.append(f"另有 {count - _MAX_FAILURES} 项未展开")
    return headline, lines


def build_failure_items(
    items, *, limit: int = _MAX_FAILURES,
) -> tuple[list[dict], int]:
    """把失败明细整理成**结构化**列表（供飞书卡片分区渲染）。

    与 :func:`build_summary` 同源同口径：只看已落库的 HTTP / DB ``verdict='fail'``，
    逐项顺序不代表严重度，名字与原因都走同一套转义与限长。

    Returns:
        ``(items, total)``：``items`` 至多 ``limit`` 条，每项
        ``{"kind": "http"/"db", "name": str, "reason": str}``；``total`` 是
        失败项**总数**（用于"另有 N 项未展开"）。没有失败项时返回 ``([], 0)``。
    """
    failures = [
        item for item in items
        if item["kind"] in ("http", "db") and item["verdict"] == "fail"
    ]
    rows: list[dict] = []
    for item in failures[:limit]:
        # 占位符不重复类型词：卡片里类型已单独成列，占位符只说"哪个对象"。
        placeholder = "HTTP 检查项" if item["kind"] == "http" else "数据库实例"
        rows.append({
            "kind": item["kind"],
            "name": _safe_label(item["name"], placeholder, limit=48),
            "reason": _failure_reason(item),
        })
    return rows, len(failures)



def preview_path(row) -> str:
    """轮次有报告标记时才提供预览入口。"""
    return f"/runs/{int(row['id'])}/report/preview" if row["report_path"] else ""


def absolute_link(path: str, base_url: str | None = None) -> str:
    """只在提供可信形态的部署地址时生成外部通知链接，不发请求。"""
    if not path or not path.startswith("/") or path.startswith("//"):
        return ""
    base = (base_url if base_url is not None else os.environ.get(BASE_URL_ENV, "")).strip()
    if any(char.isspace() or not char.isprintable() for char in base) or any(
        char in base for char in "?#\\<>"
    ):
        return ""
    try:
        parsed = urlsplit(base)
        if parsed.scheme not in ("http", "https") or parsed.username is not None:
            return ""
        if not re.fullmatch(r"[\w.:-]+", parsed.hostname or "") or parsed.port == 0:
            return ""
    except ValueError:
        return ""
    return f"{base.rstrip('/')}{path}"
