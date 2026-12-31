"""share 模块离线测试：Webhook 校验、分享文案生成、飞书发送（mock requests）。"""

from datetime import datetime, timezone

import pytest

import iims_server.core.config as config
from iims_server.core import share
from iims_server.core.models import InspectionReport, Target, TargetCheck
from iims_server.core.report import write_html_report

_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fixture-token"


def _check(name, verdict, url=None, *, warning=False, http_status=None,
           elapsed_ms=None, dns_ok=True, cert_not_after=None,
           cert_days_left=None, messages=None):
    return TargetCheck(
        target=Target(name=name, url=url or f"https://{name}.example.com"),
        verdict=verdict,
        warning=warning,
        http_status=http_status,
        elapsed_ms=elapsed_ms,
        dns_ok=dns_ok,
        cert_not_after=cert_not_after,
        cert_days_left=cert_days_left,
        messages=list(messages or []),
    )


def _report(checks, stopped=False):
    return InspectionReport(
        started_at=datetime(2026, 9, 10, 2, 0, 0, tzinfo=timezone.utc),
        finished_at=datetime(2026, 9, 10, 2, 1, 0, tzinfo=timezone.utc),
        checks=checks,
        stopped=stopped,
    )


def _mixed_checks():
    return [
        _check("首页", "ok", url="https://home.example.com",
               http_status=200, elapsed_ms=120.0),
        _check("预警站", "ok", url="https://warn.example.com", warning=True,
               http_status=200, elapsed_ms=200.0,
               cert_not_after="2026-09-16 10:00", cert_days_left=6.0,
               messages=["证书将于 2026-09-16 10:00 到期（剩余 6 天）"]),
        _check("备份", "ok", url="https://backup.example.com",
               http_status=200, elapsed_ms=80.0),
        _check("失败站", "fail", url="https://fail.example.com", http_status=500,
               elapsed_ms=300.0,
               messages=["状态码不符合预期：实际 500，预期 200"]),
    ]


# ============ validate_feishu_webhook ============

@pytest.mark.parametrize(("url", "expected"), [
    ("", "请填写飞书机器人 Webhook 地址"),
    (_WEBHOOK.replace("https://", "http://"), "Webhook 地址必须使用 HTTPS"),
    (_WEBHOOK.replace("open.feishu.cn", "open. feishu.cn"), "Webhook 地址不能包含空白或控制字符"),
    (_WEBHOOK.replace("open.feishu.cn", "[::1"), "Webhook 地址格式非法"),
    (_WEBHOOK.replace("open.feishu.cn", "@open.feishu.cn"), "Webhook 地址不能包含用户名或密码"),
    (_WEBHOOK.replace("open.feishu.cn", "unlisted.example.test"),
     "Webhook 域名不在白名单内，请使用允许的飞书机器人域名"),
    (_WEBHOOK.replace("open.feishu.cn", "open.feishu.cn:invalid"),
     "Webhook 端口格式非法，请使用 HTTPS 默认端口 443"),
    (_WEBHOOK.replace("open.feishu.cn", "open.feishu.cn:8443"),
     "Webhook 地址必须使用默认 HTTPS 端口（443）"),
    (_WEBHOOK.replace("/open-apis/bot/v2/hook/", "/hook/"),
     "Webhook 路径必须以 /open-apis/bot/v2/hook/ 开头"),
    (_WEBHOOK.removesuffix("fixture-token"), "Webhook 缺少机器人令牌，请从飞书复制完整地址"),
])
def test_validate_feishu_webhook_returns_complete_errors(url, expected, monkeypatch):
    monkeypatch.delenv("IIMS_ALLOWED_WEBHOOK_DOMAINS", raising=False)
    assert share.validate_feishu_webhook(url) == [expected]


def test_validate_feishu_webhook_domain_override(monkeypatch):
    monkeypatch.setenv("IIMS_ALLOWED_WEBHOOK_DOMAINS", " BOT.example.test. , ")
    assert share.validate_feishu_webhook(_WEBHOOK)
    assert share.validate_feishu_webhook(
        _WEBHOOK.replace("open.feishu.cn", "bot.example.test:443")
    ) == []


# ============ build_share_text：从 HTML 报告生成文案 ============

def test_build_share_text_from_html(tmp_path):
    path = write_html_report(_report(_mixed_checks()), reports_dir=tmp_path)
    text = share.build_share_text(path)

    assert f"【IIMS 智能巡检系统报告】{path.stem}" in text
    assert "结果汇总：目标 4 个，正常 3，异常 1，证书预警 1" in text
    assert "异常明细（1）：" in text
    assert "1. 失败站（https://fail.example.com）" in text
    assert "- 状态码不符合预期：实际 500，预期 200" in text
    assert "证书预警（1）：" in text
    assert "1. 预警站（https://warn.example.com）" in text
    assert "- 证书到期日期：2026-09-16 10:00" in text
    assert "- 剩余天数：6 天" in text
    assert f"完整报告：{path.name}" in text


def test_build_share_text_parses_footer_with_version(tmp_path):
    """页脚末尾的版本号不得干扰"计数"与"时间"的解析（v0.5 追加）。"""
    from iims_server import version_string

    report = _report(_mixed_checks())
    path = write_html_report(report, reports_dir=tmp_path, project_name="示例客户海南")
    html = path.read_text(encoding="utf-8")
    assert f"· IIMS v{version_string()}</footer>" in html

    # 时间断言由 report 对象推导，避免依赖运行机器的时区
    started = report.started_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    finished = report.finished_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    text = share.build_share_text(path)
    assert "结果汇总：目标 4 个，正常 3，异常 1，证书预警 1" in text
    assert f"巡检时间：{started} ~ {finished}" in text


def test_build_share_text_falls_back_to_footer_time(tmp_path):
    """元信息表缺失（手写/裁剪过的报告）时，仍从页脚取时间作为开始时间。"""
    path = tmp_path / "手写.html"
    path.write_text(
        '<html><body><footer class="footer">巡检报告 · 甲项目 · 2026-09-14 10:00 · '
        "共 1 个目标 · 正常 1 · 异常 0 · 预警 0 · IIMS v1.0.0.6</footer></body></html>",
        encoding="utf-8",
    )
    assert "巡检时间：2026-09-14 10:00" in share.build_share_text(path)


def test_build_share_text_reads_v2_footer_without_target_count(tmp_path):
    """V2 页脚不再写「共 N 个目标」，计数仍要读得出来（总数由正常 + 异常推出）。

    为什么去掉：V2 报告里的"目标"已不止 HTTP 检查项（还有数据库实例与主机），
    页脚那个数只数 HTTP，与顶部三栏概览卡片对不上。
    """
    path = write_html_report(
        _report(_mixed_checks()), reports_dir=tmp_path, project_name="示例客户海南"
    )
    footer = path.read_text(encoding="utf-8").split('<footer class="footer">')[1]
    assert "个目标" not in footer

    # 3 正常 + 1 异常 = 4 个目标（HTTP 检查项只有 ok/fail 两态）
    assert (
        "结果汇总：目标 4 个，正常 3，异常 1，证书预警 1"
        in share.build_share_text(path)
    )


def test_build_share_text_still_reads_legacy_footer_counts(tmp_path):
    """V2 之前的页脚（带「共 N 个目标」）仍在磁盘上，**必须照样读得出来**。

    历史报告不会因为渲染器升级而重写，总数只能取页脚里那个显式数字
    （不能拿 正常 + 异常 去凑——老格式里两者可能对不上，那也该以页脚为准）。
    """
    path = tmp_path / "旧版.html"
    path.write_text(
        '<html><body><footer class="footer">巡检报告 · 甲项目 · 2026-09-14 10:00 · '
        "共 7 个目标 · 正常 5 · 异常 2 · 预警 1 · IIMS v1.0.0.6</footer></body></html>",
        encoding="utf-8",
    )
    text = share.build_share_text(path)
    assert "结果汇总：目标 7 个，正常 5，异常 2，证书预警 1" in text
    assert "巡检时间：2026-09-14 10:00" in text


def test_build_share_text_no_fail_no_warn(tmp_path):
    checks = [
        _check("a", "ok", http_status=200, elapsed_ms=100.0),
        _check("b", "ok", http_status=204, elapsed_ms=90.0),
    ]
    path = write_html_report(_report(checks), reports_dir=tmp_path)
    text = share.build_share_text(path)

    assert "结果汇总：目标 2 个，正常 2，异常 0，证书预警 0" in text
    assert "异常明细：本次巡检无异常项。" in text
    assert "证书预警（" not in text


def test_build_share_text_stopped(tmp_path):
    path = write_html_report(
        _report([_check("a", "ok", http_status=200)], stopped=True),
        reports_dir=tmp_path,
    )
    assert "巡检状态：已手动停止（仅完成部分目标）" in share.build_share_text(path)


def test_build_share_text_missing_file(tmp_path):
    with pytest.raises(share.ShareError):
        share.build_share_text(tmp_path / "不存在.html")


def test_build_share_text_includes_project_when_present(tmp_path):
    """报告带项目名时，分享文案自动带出「所属项目」一行；不带时保持旧版文案。"""
    path = write_html_report(
        _report(_mixed_checks()), reports_dir=tmp_path, project_name="示例客户海南"
    )
    assert "所属项目：示例客户海南" in share.build_share_text(path)

    plain = write_html_report(_report(_mixed_checks()), reports_dir=tmp_path / "plain")
    assert "所属项目：" not in share.build_share_text(plain)


def test_build_share_text_title_and_file_carry_project_date(tmp_path):
    """分享文案的标题与「完整报告」取自文件名，因此带出「项目名_日期」。"""
    path = write_html_report(
        _report(_mixed_checks()), reports_dir=tmp_path, project_name="示例客户海南"
    )
    text = share.build_share_text(path)

    assert path.stem.startswith("示例客户海南_"), path.name
    assert f"【IIMS 智能巡检系统报告】{path.stem}" in text
    assert f"完整报告：{path.name}" in text


# ============ send_feishu_webhook ============

class _FakeResponse:
    def __init__(self, status_code=200, payload=None, *, json_error=False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


def test_send_feishu_webhook_success(monkeypatch):
    captured = {}

    def fake_post(url, *, json, timeout, allow_redirects):
        captured.update(url=url, json=json, timeout=timeout, allow_redirects=allow_redirects)
        return _FakeResponse(200, {"code": 0})

    monkeypatch.setattr(share.requests, "post", fake_post)
    share.send_feishu_webhook(_WEBHOOK, "hello")

    assert captured["url"] == _WEBHOOK
    assert captured["json"] == {"msg_type": "text", "content": {"text": "hello"}}
    assert captured["timeout"] == share.FEISHU_TIMEOUT_SECONDS
    assert captured["allow_redirects"] is False


def test_send_feishu_webhook_legacy_status_code(monkeypatch):
    monkeypatch.setattr(
        share.requests, "post",
        lambda *a, **k: _FakeResponse(200, {"StatusCode": 0}),
    )
    share.send_feishu_webhook(_WEBHOOK, "hi")  # 不抛异常


def test_send_feishu_webhook_non_json_200(monkeypatch):
    monkeypatch.setattr(
        share.requests, "post",
        lambda *a, **k: _FakeResponse(200, None, json_error=True),
    )
    share.send_feishu_webhook(_WEBHOOK, "hi")  # 视为已送达


def test_send_feishu_webhook_api_error(monkeypatch):
    monkeypatch.setattr(
        share.requests, "post",
        lambda *a, **k: _FakeResponse(200, {"code": 19021, "msg": f"sign match fail: {_WEBHOOK}"}),
    )
    with pytest.raises(share.ShareError) as exc:
        share.send_feishu_webhook(_WEBHOOK, "hi")
    assert str(exc.value) == "飞书机器人拒绝文本消息，请检查机器人配置或消息内容"


def test_send_feishu_webhook_http_error(monkeypatch):
    monkeypatch.setattr(
        share.requests, "post", lambda *a, **k: _FakeResponse(500, {})
    )
    with pytest.raises(share.ShareError, match="飞书机器人返回 HTTP 500"):
        share.send_feishu_webhook(_WEBHOOK, "hi")


def test_send_feishu_webhook_network_error(monkeypatch):
    def boom(*a, **k):
        raise share.requests.RequestException(f"timed out for {_WEBHOOK}")

    monkeypatch.setattr(share.requests, "post", boom)
    with pytest.raises(share.ShareError) as exc_info:
        share.send_feishu_webhook(_WEBHOOK, "hi")
    assert str(exc_info.value) == "网络请求失败，请稍后重试"
    assert exc_info.value.__suppress_context__


def test_send_feishu_webhook_invalid_url_does_not_post(monkeypatch):
    called = []
    monkeypatch.setattr(share.requests, "post", lambda *a, **k: called.append(1))
    with pytest.raises(share.ShareError, match="Webhook 路径必须以 /open-apis/bot/v2/hook/ 开头"):
        share.send_feishu_webhook("https://open.feishu.cn/hook/legacy-token", "hi")
    assert called == []


@pytest.mark.parametrize(("sender", "content"), [
    (share.send_feishu_webhook, "hello"),
    (share.send_feishu_card, {}),
])
def test_send_feishu_rejects_redirect_without_retry(monkeypatch, sender, content):
    calls = []

    def fake_post(url, *, json, timeout, allow_redirects):
        calls.append((url, allow_redirects))
        return _FakeResponse(302)

    monkeypatch.setattr(share.requests, "post", fake_post)
    with pytest.raises(share.ShareError, match="飞书机器人返回 HTTP 302"):
        sender(_WEBHOOK, content)
    assert calls == [(_WEBHOOK, False)]


def test_send_feishu_card_envelope(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append((url, kwargs))
        return _FakeResponse(200, {"code": 0})

    monkeypatch.setattr(share.requests, "post", fake_post)
    card = {"header": {"title": {"tag": "plain_text", "content": "巡检异常"}}}
    share.send_feishu_card(_WEBHOOK, card)

    assert len(calls) == 1
    assert calls[0][1]["json"] == {"msg_type": "interactive", "card": card}
    assert calls[0][1]["allow_redirects"] is False


@pytest.mark.parametrize("response", [
    _FakeResponse(200, {}, json_error=True),
    _FakeResponse(200, {}),
    _FakeResponse(200, {"code": 19021, "msg": "secret-reply"}),
    _FakeResponse(500, {"msg": "secret-reply"}),
])
def test_send_feishu_card_requires_confirmation_and_does_not_echo_reply(monkeypatch, response):
    monkeypatch.setattr(share.requests, "post", lambda *args, **kwargs: response)
    with pytest.raises(share.ShareError) as exc:
        share.send_feishu_card(_WEBHOOK, {})
    assert "secret-reply" not in str(exc.value)


# ============ config 分享配置 ============

def test_share_config_default_when_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert config.load_share_config() == {"feishu_webhook": ""}
    assert not (tmp_path / "share.json").exists()  # 读取不写盘


def test_share_config_roundtrip_strips_whitespace(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.save_share_config({"feishu_webhook": "  https://open.feishu.cn/hook/abc  "})
    assert config.load_share_config() == {
        "feishu_webhook": "https://open.feishu.cn/hook/abc"
    }
    text = (tmp_path / "share.json").read_text(encoding="utf-8")
    assert '  "feishu_webhook"' in text  # 缩进写入


def test_share_config_save_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.save_share_config({})
    assert config.load_share_config() == {"feishu_webhook": ""}


def test_share_config_tolerates_corrupt_and_invalid(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    share_file = tmp_path / "share.json"

    share_file.write_text("{{{ not json", encoding="utf-8")
    assert config.load_share_config() == {"feishu_webhook": ""}

    share_file.write_text('{"feishu_webhook": 123}', encoding="utf-8")
    assert config.load_share_config() == {"feishu_webhook": ""}

    share_file.write_text("[]", encoding="utf-8")
    assert config.load_share_config() == {"feishu_webhook": ""}

    share_file.write_text("", encoding="utf-8")
    assert config.load_share_config() == {"feishu_webhook": ""}
