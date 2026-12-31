"""报告分享：从 HTML 报告生成摘要文案，并通过飞书自定义机器人 Webhook 发送。

core 层不依赖 Qt，只负责两件事：
- build_share_text：读取一份已落盘的 HTML 报告，提炼出时间、汇总计数、
  异常与证书预警明细，生成适合粘贴到 IM 的纯文本摘要。
- send_feishu_webhook：把文本 POST 到飞书群自定义机器人 Webhook。

预览窗口与历史列表都只持有报告文件路径，因此分享入口统一以路径为输入；
报告只有 HTML 一种格式，解析时按报告渲染器输出固定的类名/结构取值。
"""

from __future__ import annotations

import html as _html
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import requests

__all__ = [
    "FEISHU_TIMEOUT_SECONDS",
    "ShareError",
    "build_share_text",
    "send_feishu_card",
    "send_feishu_webhook",
    "validate_feishu_webhook",
]

#: 飞书 Webhook 请求超时（秒）
FEISHU_TIMEOUT_SECONDS = 10.0

_TAG_RE = re.compile(r"<[^>]+>")
_NAME_URL_RE = re.compile(r"^(?P<name>.*?)\s*[（(]\s*(?P<url>https?://\S+?)\s*[）)]\s*$")
_FEISHU_HOOK_PREFIX = "/open-apis/bot/v2/hook/"
_DEFAULT_FEISHU_DOMAINS = frozenset({"open.feishu.cn", "open.larksuite.com", "www.feishu.cn"})


def _get_allowed_webhook_domains() -> frozenset[str]:
    """允许环境变量按逗号分隔的域名覆盖白名单。"""
    env_value = os.environ.get("IIMS_ALLOWED_WEBHOOK_DOMAINS", "")
    domains = frozenset(domain.strip().lower().rstrip(".") for domain in env_value.split(","))
    return domains - {""} or _DEFAULT_FEISHU_DOMAINS


class ShareError(Exception):
    """分享过程中的可预期错误（文件不可读、网络失败、机器人报错等）。"""


@dataclass
class _Entry:
    """一条异常 / 预警明细。"""

    name: str
    url: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass
class _Summary:
    """从报告文件中提炼出的摘要数据。"""

    title: str
    file_name: str
    project: str = ""
    started: str = ""
    finished: str = ""
    total: int | None = None
    ok: int | None = None
    fail: int | None = None
    warn: int | None = None
    stopped: bool = False
    failed: list[_Entry] = field(default_factory=list)
    warned: list[_Entry] = field(default_factory=list)


def validate_feishu_webhook(url: str) -> list[str]:
    """校验飞书机器人 Webhook 地址，错误提示中不包含提交的内容。"""
    value = (url or "").strip()
    if not value:
        return ["请填写飞书机器人 Webhook 地址"]
    if not value.lower().startswith("https://"):
        return ["Webhook 地址必须使用 HTTPS"]
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return ["Webhook 地址不能包含空白或控制字符"]

    try:
        parsed = urlparse(value)
    except ValueError:
        return ["Webhook 地址格式非法"]
    if parsed.username is not None or parsed.password is not None:
        return ["Webhook 地址不能包含用户名或密码"]
    if not parsed.hostname:
        return ["Webhook 地址缺少域名"]
    if parsed.hostname.rstrip(".") not in _get_allowed_webhook_domains():
        return ["Webhook 域名不在白名单内，请使用允许的飞书机器人域名"]

    try:
        port = parsed.port
    except ValueError:
        return ["Webhook 端口格式非法，请使用 HTTPS 默认端口 443"]
    if parsed.netloc.endswith(":") or port not in (None, 443):
        return ["Webhook 地址必须使用默认 HTTPS 端口（443）"]
    if not parsed.path.startswith(_FEISHU_HOOK_PREFIX):
        return [f"Webhook 路径必须以 {_FEISHU_HOOK_PREFIX} 开头"]
    if parsed.path == _FEISHU_HOOK_PREFIX:
        return ["Webhook 缺少机器人令牌，请从飞书复制完整地址"]

    return []


def build_share_text(path: str | Path) -> str:
    """从 HTML 报告文件生成分享文案（纯文本）。

    报告只有 HTML 一种格式，故始终按 HTML 结构解析。文件不可读时抛 ShareError。
    """
    report_path = Path(path)
    try:
        raw = report_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ShareError(f"无法读取报告文件：{report_path}") from exc
    summary = _parse_html(raw, report_path.stem, report_path.name)
    return _format_summary(summary)


def send_feishu_webhook(
    webhook_url: str, text: str, *, timeout: float = FEISHU_TIMEOUT_SECONDS
) -> None:
    """把文本消息发送到飞书群自定义机器人 Webhook。

    成功返回 None；地址非法、网络异常或机器人返回错误码时抛 ShareError。
    """
    _post_feishu(webhook_url, {"msg_type": "text", "content": {"text": text}}, timeout)


def send_feishu_card(
    webhook_url: str, card: dict, *, timeout: float = FEISHU_TIMEOUT_SECONDS
) -> None:
    """发送互动卡片；只有机器人明确确认成功才返回。"""
    _post_feishu(webhook_url, {"msg_type": "interactive", "card": card}, timeout, strict=True)


def _post_feishu(webhook_url: str, payload: dict, timeout: float, *, strict: bool = False) -> None:
    errors = validate_feishu_webhook(webhook_url)
    if errors:
        raise ShareError(errors[0])
    try:
        response = requests.post(
            webhook_url.strip(), json=payload, timeout=timeout, allow_redirects=False
        )
    except requests.RequestException:
        raise ShareError("网络请求失败，请稍后重试") from None
    if response.status_code != 200:
        raise ShareError(f"飞书机器人返回 HTTP {response.status_code}")
    try:
        data = response.json()
    except ValueError:
        data = None
    if strict:
        code = data.get("code", data.get("StatusCode")) if isinstance(data, dict) else None
        if code is None:
            raise ShareError("未收到飞书机器人成功确认")
        if type(code) not in (int, str) or code not in (0, "0"):
            raise ShareError("飞书机器人拒绝卡片消息")
        return
    if not isinstance(data, dict):
        return
    code = data.get("code", data.get("StatusCode", 0))
    if code not in (0, "0", None):
        # 机器人响应体可能包含凭据或通知内容，不能用于错误展示。
        raise ShareError("飞书机器人拒绝文本消息，请检查机器人配置或消息内容")


# —— 内部：读取与解析 ——

def _safe_int(value: str) -> int | None:
    match = re.search(r"-?\d+", value or "")
    return int(match.group()) if match else None


def _clean_fragment(fragment: str) -> str:
    """去掉 HTML 标签、反转义实体并压缩空白。"""
    text = _TAG_RE.sub("", fragment)
    text = _html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _split_name_url(text: str) -> tuple[str, str]:
    """拆分「名称（URL）」形式，兼容全角/半角括号。"""
    match = _NAME_URL_RE.match(text.strip())
    if match:
        return match.group("name").strip(), match.group("url").strip()
    return text.strip(), ""


def _parse_html(raw: str, title: str, file_name: str) -> _Summary:
    summary = _Summary(title=title, file_name=file_name)

    for key, attribute in (
        ("所属项目", "project"),
        ("巡检开始时间", "started"),
        ("巡检结束时间", "finished"),
    ):
        match = re.search(
            rf'<td class="k">{key}</td><td class="v">(.*?)</td>', raw, re.S
        )
        if match:
            value = _clean_fragment(match.group(1))
            if value and value != "-":
                setattr(summary, attribute, value)

    footer = re.search(r'<footer class="footer">(.*?)</footer>', raw, re.S)
    if footer:
        footer_text = _clean_fragment(footer.group(1))
        # V2 之前的页脚：`共 N 个目标 · 正常 A · 异常 B · 预警 C`（历史报告仍在磁盘上，
        # 分享它们时必须照样读得出来 ⇒ 老格式这条**不能删**）。
        counts = re.search(
            r"共\s*(\d+)\s*个目标\s*·\s*正常\s*(\d+)\s*·\s*异常\s*(\d+)\s*·\s*预警\s*(\d+)",
            footer_text,
        )
        if counts:
            summary.total, summary.ok, summary.fail, summary.warn = (
                int(value) for value in counts.groups()
            )
        else:
            # V2 起的页脚去掉了「共 N 个目标」（那个数只数 应用巡检，与三栏概览对不上）。
            # 总数**推得出来**：应用巡检只有 ok/fail 两态，`total() == ok + fail`
            # （见 `iims_server.core.models.InspectionReport`），不必再在页脚里重复一遍。
            counts = re.search(
                r"正常\s*(\d+)\s*·\s*异常\s*(\d+)\s*·\s*预警\s*(\d+)", footer_text
            )
            if counts:
                ok, fail, warn = (int(value) for value in counts.groups())
                summary.total, summary.ok, summary.fail, summary.warn = (
                    ok + fail, ok, fail, warn,
                )
        moment = re.search(r"·\s*(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", footer_text)
        if moment and not summary.started:
            # 页脚里的时间戳是**开始时间**（渲染器写的是 started_local），所以：
            # ① 只在元信息表缺失时兜底；② 绝不能拿去覆盖「巡检结束时间」——
            # 历史上这里无条件赋给 finished，把精确的 10:01:00 覆盖成页脚的 10:00，
            # 分享文案于是显示成「10:00:00 ~ 10:00」。
            summary.started = f"{moment.group(1)} {moment.group(2)}"

    if "已手动停止" in raw:
        summary.stopped = True

    sections = _html_sections(raw)
    summary.failed = _html_entries(sections.get("异常详情", ""))
    summary.warned = _html_entries(sections.get("证书预警", ""))
    return summary


def _html_sections(raw: str) -> dict[str, str]:
    parts = re.split(r"<h2>(.*?)</h2>", raw, flags=re.S)
    sections: dict[str, str] = {}
    for index in range(1, len(parts) - 1, 2):
        sections[_clean_fragment(parts[index])] = parts[index + 1]
    return sections


def _html_entries(section: str) -> list[_Entry]:
    entries: list[_Entry] = []
    for block in re.split(r"<h3>", section)[1:]:
        header, _, rest = block.partition("</h3>")
        name, url = _split_name_url(_clean_fragment(header))
        notes = [
            _clean_fragment(item) for item in re.findall(r"<li>(.*?)</li>", rest, re.S)
        ]
        entries.append(_Entry(name=name, url=url, notes=notes))
    return entries


def _entry_label(entry: _Entry) -> str:
    return f"{entry.name}（{entry.url}）" if entry.url else entry.name


def _format_summary(summary: _Summary) -> str:
    lines: list[str] = [f"【IIMS 智能巡检系统报告】{summary.title}"]
    if summary.project:
        lines.append(f"所属项目：{summary.project}")
    lines.append("")

    span = " ~ ".join(part for part in (summary.started, summary.finished) if part)
    if span:
        lines.append(f"巡检时间：{span}")
    if summary.total is not None:
        lines.append(
            f"结果汇总：目标 {summary.total} 个，正常 {summary.ok}，"
            f"异常 {summary.fail}，证书预警 {summary.warn}"
        )
    if summary.stopped:
        lines.append("巡检状态：已手动停止（仅完成部分目标）")
    lines.append("")

    if summary.failed:
        lines.append(f"异常明细（{len(summary.failed)}）：")
        for index, entry in enumerate(summary.failed, 1):
            lines.append(f"{index}. {_entry_label(entry)}")
            lines.extend(f"   - {note}" for note in entry.notes)
    else:
        lines.append("异常明细：本次巡检无异常项。")
    lines.append("")

    if summary.warned:
        lines.append(f"证书预警（{len(summary.warned)}）：")
        for index, entry in enumerate(summary.warned, 1):
            lines.append(f"{index}. {_entry_label(entry)}")
            lines.extend(f"   - {note}" for note in entry.notes)
        lines.append("")

    lines.append(f"完整报告：{summary.file_name}")
    return "\n".join(lines)
