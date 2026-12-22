# tests/test_server_feishu_card.py
"""飞书卡片构建层（`iims_server/feishu_card.py`）。

覆盖：
- **结构**：schema 2.0、header/body/elements 的字段名与按钮跳转写法；
- **转义**：动态文本里的 `*`、`<at>` 等不能改变渲染（防伪装加粗、防误 @ 人）；
- **披露边界**：卡片里不出现原始异常 / 连接串 / 凭据；
- **降级**：没有绝对地址就不给按钮（不在群里发点不开的链接）。

本层**不发任何网络请求**（AGENTS.md §2 第 2 条），只断言构造出来的 dict。
"""

from __future__ import annotations

from iims_server import feishu_card


def _texts(card: dict) -> str:
    """把卡片里所有 markdown 文本拼起来，便于整体断言。"""
    return "\n".join(
        element.get("content", "")
        for element in card["body"]["elements"]
        if element.get("tag") == "markdown"
    )


def _buttons(card: dict) -> list[dict]:
    return [e for e in card["body"]["elements"] if e.get("tag") == "button"]


def test_card_uses_schema_two_and_places_elements_in_body():
    card = feishu_card.build_card(title="标题", subtitle="副标题", blocks=[
        {"text": "正文"},
    ])
    assert card["schema"] == "2.0"
    assert card["header"]["title"]["content"] == "标题"
    assert card["header"]["subtitle"]["content"] == "副标题"
    assert card["body"]["elements"][0]["tag"] == "markdown"
    assert card["body"]["elements"][0]["content"] == "正文"


def test_button_uses_open_url_behavior():
    card = feishu_card.build_card(
        title="标题",
        buttons=[("查看报告", "https://iims.example/runs/1/report/preview")],
    )
    buttons = _buttons(card)
    assert len(buttons) == 1
    assert buttons[0]["behaviors"][0]["type"] == "open_url"
    assert buttons[0]["behaviors"][0]["default_url"] == "https://iims.example/runs/1/report/preview"
    assert buttons[0]["text"]["content"] == "查看报告"
    assert buttons[0]["type"] == "primary"


def test_first_button_is_primary_and_rest_are_default():
    card = feishu_card.build_card(
        title="标题",
        buttons=[("第一个", "https://a.example"), ("第二个", "https://b.example")],
    )
    buttons = _buttons(card)
    assert [b["type"] for b in buttons] == ["primary", "default"]


def test_empty_url_button_is_skipped():
    """没有绝对地址就不渲染按钮——群里点不开的链接不如不给。"""
    card = feishu_card.build_card(title="标题", buttons=[("查看报告", "")])
    assert _buttons(card) == []


def test_escape_md_removes_at_tags_and_escapes_markdown_control():
    assert "<at" not in feishu_card.escape_md("<at id=ou_xxx></at> 全体")
    assert feishu_card.escape_md("**加粗**") == "\\*\\*加粗\\*\\*"
    assert feishu_card.escape_md("[链接](http://x)") == "\\[链接\\](http://x)"
    assert feishu_card.escape_md("a`b") == "a\\`b"


def test_failure_card_escapes_dynamic_names_and_keeps_bold_markers():
    card = feishu_card.failure_items_card(
        title="项目 · 巡检异常｜2 项失败",
        subtitle="轮次 #7 ｜开始 2026-12-08 09:00",
        failures=[
            {"kind": "http", "name": "订单**网关**", "reason": "检查失败（HTTP 503）"},
            {"kind": "db", "name": "数据库实例", "reason": "认证失败"},
        ],
        extra="另有 1 项未展开",
        button_label="查看本轮报告",
        button_url="https://iims.example/runs/7/report/preview",
        footer="此消息由 IIMS 自动发送，请勿直接回复。",
    )
    content = _texts(card)
    # 动态文本里的 `**` 被转义（不能伪装成加粗），类型标记仍是真加粗。
    assert "**HTTP**" in content
    assert "订单\\*\\*网关\\*\\*" in content
    assert "另有 1 项未展开" in content
    # 报告按钮指向本轮预览。
    assert _buttons(card)[0]["behaviors"][0]["default_url"].endswith("/runs/7/report/preview")
    assert card["header"]["template"] == feishu_card.COLOR_RED


def test_card_layer_does_not_introduce_secrets_on_its_own():
    """卡片层只做**呈现**：不新增任何内容，也不自行识别敏感串。

    敏感信息的过滤责任在调用方（`run_notice._safe_label`）——那里已有专门用例。
    本层若自己"过滤"，反而会让两处口径漂移（一边过滤一边不过滤）。
    """
    card = feishu_card.failure_items_card(
        title="标题", subtitle="", failures=[], extra="",
    )
    assert "secret" not in _texts(card)


def test_todo_card_lists_items_and_uses_warning_color():
    card = feishu_card.todo_card(
        title="演示项目 · 运维待办",
        subtitle="2 项新异常待处理 ｜ 轮次 #12",
        items=[
            {"kind": "HTTP", "name": "门户", "reason": "请求超时"},
            {"kind": "数据库", "name": "订单库", "reason": "认证失败"},
        ],
        button_label="前往运维待办",
        button_url="https://iims.example/projects/p-0001/todos",
    )
    content = _texts(card)
    assert "**HTTP** · 门户 — 请求超时" in content
    assert "**数据库** · 订单库 — 认证失败" in content
    assert card["header"]["template"] == feishu_card.COLOR_ORANGE
    assert _buttons(card)[0]["behaviors"][0]["default_url"].endswith("/todos")


def test_card_content_is_truncated_to_fit_feishu_limit():
    card = feishu_card.build_card(title="标题", blocks=[{"text": "x" * 5000}])
    content = card["body"]["elements"][0]["content"]
    assert len(content) <= 1800 and content.endswith("…")


def test_field_set_renders_label_and_value_columns():
    card = feishu_card.build_card(
        title="标题", fields=[("轮次", "#7"), ("连续", "3 轮")],
    )
    tags = [e["tag"] for e in card["body"]["elements"]]
    assert "hr" in tags and "column_set" in tags
    columns = card["body"]["elements"][-1]["columns"]
    assert len(columns) == 2
    assert columns[0]["elements"][0]["content"] == "**轮次**\n#7"
