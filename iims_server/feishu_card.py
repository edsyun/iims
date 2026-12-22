# iims_server/feishu_card.py
"""飞书**互动卡片**的统一构建层（2026-12-08）。

**为什么单独一层**：飞书卡片消息在 IIMS 里有三个来源——巡检轮次异常、运维待办、
自检/测试通知。三者如果各自手拼 JSON，会出现三套标题样式、三套按钮写法、三套
转义口径，视觉割裂且容易漏掉转义。**本模块只负责"把结构化数据变成一张卡片"**，
不取数、不发请求、不决定发送策略（那些留在 `notify.py` / `project_notify.py`）。

**卡片结构**：用飞书官方当前的 **schema 2.0**（`card.schema = "2.0"`，
元素挂在 `card.body.elements`）。选 2.0 而不是旧版 1.0 的原因：
- 官方文档当前推荐 2.0，1.0 属旧结构；
- 2.0 支持 `markdown`（lark_md 语法：加粗、颜色、链接）与 `column_set` 字段栏，
  视觉表达力是 1.0 的 `div + plain_text` 给不了的。
代价：2.0 需要飞书客户端 ≥ 7.20（7.20 以下显示升级兜底提示）。企业内部客户端普遍
已达该版本；卡片内只用 `markdown` / `hr` / `button` 三个基础组件，不依赖新组件。

**披露边界**：本层只做**呈现**，不决定"发什么内容"。入参必须是已经过
`run_notice._safe_label` 之类的转义与限长处理的纯文本。这里再做一次转义是**双保险**：
卡片 JSON 会原样进入飞书，动态文本里的 `*`、`[`、`>` 能改变 lark_md 渲染，
`<at id=...>` 甚至能构造出 @ 人。

**颜色语义**（header template 与 lark_md `font_color` 共用一套）：
- 红色 `red` —— 异常 / 失败（默认口径）
- 橙色 `orange` —— 预警 / 待处理
- 绿色 `green` —— 正常
- 蓝色 `blue` —— 通知 / 中性
飞书 lark_md 支持的 `font_color` 取值：red、orange、green、blue、grey、carmine、
violet、indigo、turquoise、wathet、purple、neutral、blue、grey。

**不做的事**：不探测 URL、不重建报告、不带原始异常/SQL/连接串/凭据。卡片里的每一个
字符串都必须是调用方已经判定可外发的。
"""

from __future__ import annotations

import re

__all__ = [
    "COLOR_BLUE",
    "COLOR_GREEN",
    "COLOR_ORANGE",
    "COLOR_RED",
    "build_card",
    "escape_md",
    "failure_items_card",
    "notice_card",
    "todo_card",
]

#: 飞书 lark_md 支持的颜色值（`font_color` / header template 共用其中一部分）。
COLOR_RED = "red"
COLOR_ORANGE = "orange"
COLOR_GREEN = "green"
COLOR_BLUE = "blue"
COLOR_GREY = "grey"

#: lark_md 里会改变渲染的字符。`*` 加粗、`~` 删除线、`[` 链接、`>` 引用、
#: `` ` `` 代码、`<` 可能被当作标签（如 `<at id=ou_xxx>`）。
_MD_SPECIAL = re.compile(r"([*~\[\]`<>\\])")
#: 飞书 @ 语法：`<at id=xxx></at>`。动态文本里出现就可能意外 @ 到人。
_AT_TAG = re.compile(r"<at[^>]*>.*?</at>|<at[^>]*/?>", re.IGNORECASE | re.DOTALL)
#: 卡片正文最大长度（飞书对卡片消息体有 20KB 限制，这里留足余量并给出提示）。
_MAX_CONTENT = 1800


def escape_md(value: str) -> str:
    """把动态文本转成 lark_md 里安全的样子。

    做两件事：
    1. 去掉 `@` 语法（否则动态文本可能意外 @ 到人）；
    2. 转义 lark_md 的控制字符（否则动态文本能改渲染——比如把对象名写成
       `**异常**` 来伪装结论）。
    """
    text = _AT_TAG.sub("", str(value or ""))
    return _MD_SPECIAL.sub(r"\\\1", text)


def _truncate(text: str, limit: int = _MAX_CONTENT) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit - 1]}…"


def build_card(
    *,
    title: str,
    subtitle: str = "",
    template: str = COLOR_RED,
    blocks: list[dict] | None = None,
    fields: list[tuple[str, str]] | None = None,
    buttons: list[tuple[str, str]] | None = None,
    footer: str = "",
) -> dict:
    """拼一张 schema 2.0 卡片。

    **转义责任在本层的调用方**：本函数只截断、不转义——因为正文里要混排
    真正的 lark_md 标记（``**加粗**``、``<font color=...>``）与动态文本；
    在这里统一转义会把标记本身也转义掉，渲染成字面星号。
    动态文本请先经 :func:`escape_md`。

    Args:
        title: 卡片主标题（首屏结论）。
        subtitle: 副标题（次要上下文，例如轮次与时间）。
        template: 标题栏颜色，见本模块颜色常量。
        blocks: 正文段落。每段是 ``{"text": str, "color": str | None,
            "size": str | None}``；`color` 只作用于整段（用 lark_md 的
            `font_color` 包裹），`size` 取 `heading` / `normal` / `notation`。
        fields: 字段栏（两列或三列的"标签 : 值"）。为空则不渲染字段栏。
        buttons: 按钮列表，每项 ``(文案, url)``；第一个为主按钮。
        footer: 卡片底部小字（通常是"自动发送，请勿回复"）。

    Returns:
        可直接放进 ``{"msg_type": "interactive", "card": ...}`` 的 ``card`` 字典。
    """
    elements: list[dict] = []

    for block in blocks or []:
        content = _truncate(str(block.get("text", "")))
        if not content.strip():
            continue
        color = block.get("color")
        if color:
            content = f'<font color="{color}">{content}</font>'
        element: dict = {"tag": "markdown", "content": content}
        if block.get("size"):
            element["text_size"] = block["size"]
        elements.append(element)

    if fields:
        elements.append({"tag": "hr"})
        elements.append(_field_set(fields))

    for index, (label, url) in enumerate(buttons or []):
        if not url:
            continue
        elements.append({
            "tag": "button",
            "text": {"tag": "plain_text", "content": str(label)},
            # 第一个按钮当主按钮，多个按钮时其余用 default 避免抢视觉焦点。
            "type": "primary" if index == 0 else "default",
            "width": "default",
            "size": "medium",
            "behaviors": [{"type": "open_url", "default_url": url}],
            "margin": "0px 0px 0px 0px",
        })

    if footer:
        elements.append({
            "tag": "markdown",
            "content": f'<font color="{COLOR_GREY}">{footer}</font>',
            "text_size": "notation",
            "margin": "8px 0px 0px 0px",
        })

    card: dict = {
        "schema": "2.0",
        "config": {"update_multi": True, "wide_screen_mode": True},
        "body": {"direction": "vertical", "padding": "12px 12px 12px 12px",
                 "elements": elements},
        "header": {
            "title": {"tag": "plain_text", "content": _truncate(str(title), 120)},
            "template": template,
            "padding": "12px 12px 12px 12px",
        },
    }
    if subtitle:
        card["header"]["subtitle"] = {
            "tag": "plain_text", "content": _truncate(str(subtitle), 120),
        }
    return card


def _field_set(fields: list[tuple[str, str]]) -> dict:
    """把"标签 : 值"渲染成字段栏（column_set）。

    每列一格，形如 ``**标签**\\n值``。列数按条目数取 1/2/3。
    """
    columns = []
    for label, value in fields:
        columns.append({
            "tag": "column",
            "width": "weighted",
            "weight": 1,
            "elements": [{
                "tag": "markdown",
                "content": f"**{label}**\n{value}",
                "text_size": "normal",
                "margin": "0px 0px 0px 0px",
            }],
        })
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "horizontal_spacing": "default",
        "columns": columns,
        "margin": "0px 0px 0px 0px",
    }


def failure_items_card(
    *,
    title: str,
    subtitle: str,
    failures: list[dict],
    extra: str = "",
    button_label: str = "",
    button_url: str = "",
    footer: str = "",
) -> dict:
    """巡检轮次异常卡：标题给结论，正文按失败项分区列表。

    Args:
        failures: 每项 ``{"kind": str, "name": str, "reason": str}``；
            `kind` 为 ``"http"`` / ``"db"``（显示成 HTTP / 数据库）。
        extra: 追加在失败项之后的一段说明（例如"另有 N 项未展开"）。
    """
    blocks: list[dict] = []
    if failures:
        lines = []
        for item in failures:
            kind = "HTTP" if item.get("kind") == "http" else "数据库"
            lines.append(
                f"**{kind}** · {escape_md(item.get('name', ''))} — "
                f"{escape_md(item.get('reason', ''))}"
            )
        blocks.append({"text": "\n".join(lines), "size": "normal"})
    if extra:
        blocks.append({"text": escape_md(extra), "size": "notation"})
    buttons = [(escape_md(button_label), button_url)] if button_label and button_url else []
    return build_card(
        title=escape_md(title), subtitle=escape_md(subtitle), template=COLOR_RED,
        blocks=blocks, buttons=buttons, footer=escape_md(footer),
    )


def todo_card(
    *,
    title: str,
    subtitle: str,
    items: list[dict],
    extra: str = "",
    button_label: str = "",
    button_url: str = "",
    footer: str = "",
) -> dict:
    """运维待办卡：待办项逐条列出，处理入口做成按钮。

    Args:
        items: 每项 ``{"kind": str, "name": str, "reason": str}``。
    """
    blocks: list[dict] = []
    if items:
        lines = []
        for item in items:
            kind = escape_md(item.get("kind", ""))
            name = escape_md(item.get("name", ""))
            reason = escape_md(item.get("reason", ""))
            suffix = f" — {reason}" if reason else ""
            lines.append(f"**{kind}** · {name}{suffix}")
        blocks.append({"text": "\n".join(lines), "size": "normal"})
    if extra:
        blocks.append({"text": escape_md(extra), "size": "notation"})
    buttons = [(escape_md(button_label), button_url)] if button_label and button_url else []
    return build_card(
        title=escape_md(title), subtitle=escape_md(subtitle), template=COLOR_ORANGE,
        blocks=blocks, buttons=buttons, footer=escape_md(footer),
    )


def notice_card(
    *,
    title: str,
    subtitle: str = "",
    template: str = COLOR_BLUE,
    blocks: list[dict] | None = None,
    fields: list[tuple[str, str]] | None = None,
    buttons: list[tuple[str, str]] | None = None,
    footer: str = "",
) -> dict:
    """通用通知卡（自检、测试通知等）：中性的蓝/绿底，不带失败语义。"""
    return build_card(
        title=escape_md(title), subtitle=escape_md(subtitle), template=template,
        blocks=blocks, fields=fields, buttons=buttons, footer=escape_md(footer),
    )
