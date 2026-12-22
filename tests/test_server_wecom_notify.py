from __future__ import annotations

import json

import pytest

from iims_server import wecom_notify


GOOD = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-key"


def test_validate_wecom_webhook_whitelist():
    assert wecom_notify.validate_wecom_webhook(GOOD) == []
    for value in (
        "",
        GOOD.replace("https://", "http://"),
        GOOD.replace("qyapi.weixin.qq.com", "example.com"),
        GOOD.replace("/cgi-bin/webhook/send", "/cgi-bin/webhook/other"),
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
        "https://user:pass@qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x",
    ):
        assert wecom_notify.validate_wecom_webhook(value)


def test_build_alert_markdown_sorts_limits_and_truncates():
    alerts = [
        {"level": "warning", "object": "w", "metric": "m", "value": 1, "threshold": 2, "triggered_at": "t"},
        {"level": "critical", "object": "c", "metric": "m", "value": 3, "threshold": 2, "triggered_at": "t"},
    ] + [
        {"level": "warning", "object": str(i), "metric": "m", "value": 1, "threshold": 2, "triggered_at": "t"}
        for i in range(12)
    ]
    link = "https://iims.example/iims/projects/p1/alerts"
    content = wecom_notify.build_alert_markdown("项目", alerts, link)
    assert len(content.encode()) <= 3800
    assert content.splitlines()[0].startswith("**项目 · 阈值告警｜14 条新增 · ")
    assert content.index("1. 严重** c") < content.index("2. 预警**")
    assert "4. 预警" not in content
    assert "还有 11 条告警" in content
    assert f"[查看告警详情]({link})" in content


def test_build_alert_markdown_preserves_zero_and_escapes_labels():
    content = wecom_notify.build_alert_markdown("[项目]", [
        {"level": "critical", "object": "<节点>", "metric": "证书剩余天数", "value": 0, "threshold": 7},
    ])
    assert "［项目］" in content and "&lt;节点&gt;" in content
    assert "当前值：0；阈值：7" in content
    assert "查看告警详情" not in content


def test_send_wecom_webhook_posts_markdown_and_accepts_success():
    calls = []

    class Response:
        status_code = 200

        def json(self):
            return {"errcode": 0, "errmsg": "ok"}

    def post(url, **kwargs):
        calls.append((url, kwargs))
        return Response()

    wecom_notify.send_wecom_webhook(GOOD, "hello", post=post)
    assert calls[0][0] == GOOD
    assert calls[0][1]["json"] == {"msgtype": "markdown", "markdown": {"content": "hello"}}


@pytest.mark.parametrize("response", [
    type("HttpError", (), {"status_code": 500, "json": lambda self: {"errcode": 0}})(),
    type("BadJson", (), {"status_code": 200, "json": lambda self: json.loads("not-json")})(),
    type("ApiError", (), {"status_code": 200, "json": lambda self: {"errcode": 40058, "errmsg": GOOD}})(),
])
def test_send_wecom_webhook_errors_do_not_echo_webhook(response):
    with pytest.raises(wecom_notify.WecomError) as exc_info:
        wecom_notify.send_wecom_webhook(GOOD, "hello", post=lambda *a, **kw: response)
    assert GOOD not in str(exc_info.value)
    assert "test-key" not in str(exc_info.value)
