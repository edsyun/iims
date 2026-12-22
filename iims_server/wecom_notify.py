"""企业微信消息推送（群机器人）适配器。

协议层只负责 webhook 校验、Markdown 组装和 HTTP 返回判定；项目密文解密、告警抑制
和权限由服务端其他模块负责。企微 webhook 等同于凭据，错误信息不得包含完整地址或
``key``。
"""

from __future__ import annotations

import html
import logging
from collections.abc import Mapping, Sequence
from urllib.parse import parse_qs, urlsplit

import requests

__all__ = [
    "WECOM_TIMEOUT_SECONDS",
    "WecomError",
    "validate_wecom_webhook",
    "build_alert_markdown",
    "send_wecom_webhook",
]

_logger = logging.getLogger(__name__)

WECOM_TIMEOUT_SECONDS = 5.0
WECOM_HOST = "qyapi.weixin.qq.com"
WECOM_PATH = "/cgi-bin/webhook/send"
WECOM_MAX_URL_LENGTH = 2048
WECOM_MAX_CONTENT_BYTES = 3800


class WecomError(Exception):
    """企业微信 webhook 的可预期失败。"""


def validate_wecom_webhook(url: str) -> list[str]:
    """校验企业微信消息推送地址，返回中文错误列表。"""
    value = (url or "").strip()
    if not value:
        return ["请填写企业微信消息推送 webhook 地址"]
    if len(value) > WECOM_MAX_URL_LENGTH:
        return ["企业微信 webhook 地址过长"]
    if any(ch.isspace() for ch in value):
        return ["企业微信 webhook 地址不能包含空格"]
    try:
        parsed = urlsplit(value)
    except ValueError:
        return ["企业微信 webhook 地址格式不正确"]
    if parsed.scheme.lower() != "https":
        return ["企业微信 webhook 必须使用 HTTPS"]
    if (parsed.hostname or "").lower() != WECOM_HOST:
        return ["企业微信 webhook 域名必须是 qyapi.weixin.qq.com"]
    if parsed.username or parsed.password:
        return ["企业微信 webhook 不能包含用户名或密码"]
    try:
        port = parsed.port
    except ValueError:
        return ["企业微信 webhook 端口格式不正确"]
    if port not in (None, 443):
        return ["企业微信 webhook 只能使用 HTTPS 默认端口"]
    if parsed.path != WECOM_PATH:
        return ["企业微信 webhook 路径不正确"]
    if parsed.fragment:
        return ["企业微信 webhook 不能包含片段标识"]
    try:
        query = parse_qs(parsed.query, keep_blank_values=True)
    except ValueError:
        return ["企业微信 webhook 查询参数不正确"]
    keys = query.get("key") or []
    if len(keys) != 1 or not keys[0]:
        return ["企业微信 webhook 必须包含 key 参数"]
    return []


def _safe_text(value: object) -> str:
    """转义告警字段，避免字段内容破坏 Markdown/HTML 语法。"""
    text = " ".join(str(value if value is not None else "").split())
    if len(text) > 80:
        text = text[:79] + "…"
    return html.escape(text, quote=False).translate(str.maketrans("*_`[]\\", "＊＿｀［］＼"))


def _level_label(level: object) -> tuple[str, str]:
    if str(level or "").lower() == "critical":
        return "严重", "warning"
    return "预警", "info"


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n\n（消息过长，更多详情请打开告警页面）"
    room = max(0, max_bytes - len(suffix.encode("utf-8")))
    return raw[:room].decode("utf-8", errors="ignore") + suffix


def build_alert_markdown(
    project_name: str,
    alerts: Sequence[Mapping[str, object]],
    report_url: str = "",
) -> str:
    """组装一条项目级告警摘要，控制明细数量和 UTF-8 字节长度。

    ``alerts`` 是已由告警引擎格式化过的字典序列，字段缺失时使用空串，避免一条坏
    数据阻断其他告警通知。
    """
    ordered = sorted(
        alerts,
        key=lambda item: (0 if str(item.get("level", "")).lower() == "critical" else 1,
                          str(item.get("triggered_at", "")),
                          str(item.get("object", ""))),
    )
    highest = "critical" if any(
        str(item.get("level", "")).lower() == "critical" for item in ordered
    ) else "warning"
    level_label, color = _level_label(highest)
    lines = [
        f'**{_safe_text(project_name)} · 阈值告警｜{len(ordered)} 条新增 · '
        f'<font color="{color}">{level_label}</font>**',
    ]
    shown = ordered[:3]
    for index, item in enumerate(shown, start=1):
        item_level, _ = _level_label(item.get("level"))
        lines.extend(
            [
                f"**{index}. {item_level}** {_safe_text(item.get('object'))}",
                f"> 指标：{_safe_text(item.get('metric'))}；当前值：{_safe_text(item.get('value'))}；阈值：{_safe_text(item.get('threshold'))}",
                f"> 发生时间：{_safe_text(item.get('triggered_at'))}",
            ]
        )
    remaining = len(ordered) - len(shown)
    if remaining:
        lines.append(f"还有 {remaining} 条告警，请进入告警页面查看。")
    if report_url:
        safe_url = report_url.replace("(", "%28").replace(")", "%29")
        lines.append(f"[查看告警详情]({safe_url})")
    return _truncate_utf8("\n".join(lines), WECOM_MAX_CONTENT_BYTES)


def send_wecom_webhook(
    webhook_url: str,
    content: str,
    *,
    timeout: float = WECOM_TIMEOUT_SECONDS,
    post=None,
) -> None:
    """发送企微 Markdown 消息；``post`` 是测试注入点。"""
    errors = validate_wecom_webhook(webhook_url)
    if errors:
        raise WecomError(errors[0])
    if len((content or "").encode("utf-8")) > 4096:
        raise WecomError("企业微信 Markdown 内容超过 4096 字节")
    sender = post or requests.post
    payload = {"msgtype": "markdown", "markdown": {"content": content}}
    try:
        response = sender(webhook_url.strip(), json=payload, timeout=timeout)
    except requests.RequestException as exc:
        raise WecomError("企业微信网络请求失败") from exc
    except Exception as exc:  # noqa: BLE001 - 测试注入的发送器也要收敛
        raise WecomError("企业微信网络请求失败") from exc
    if not 200 <= int(getattr(response, "status_code", 0)) < 300:
        raise WecomError(f"企业微信返回 HTTP {getattr(response, 'status_code', '未知')}")
    try:
        data = response.json()
    except (TypeError, ValueError) as exc:
        raise WecomError("企业微信返回格式异常") from exc
    if not isinstance(data, dict):
        raise WecomError("企业微信返回格式异常")
    code = data.get("errcode")
    if code not in (0, "0"):
        raise WecomError(f"企业微信发送失败（错误码：{code}）")
