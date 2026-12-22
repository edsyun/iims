# tests/test_server_llm_gateway.py
"""`llm_gateway` 七类错误分类 + 配置语义（全部离线：transport 注入点换假函数）。

口径（规划稿 D2/D3）：env 按调用时读、``BASE_URL`` 空 = 全站关闭、失败不重试、
失败折成 ``(None, 中文原因)``、**API key 绝不进日志**。
"""

from __future__ import annotations

import logging

import pytest
import requests

from iims_server import llm_gateway


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, broken_json=False):
        self.status_code = status_code
        self._payload = payload
        self._broken_json = broken_json

    def json(self):
        if self._broken_json:
            raise ValueError("not json")
        return self._payload


_OK_PAYLOAD = {"choices": [{"message": {"content": " 摘要文本 "}}]}


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    """默认清掉全部 LLM 环境变量：用例显式 setenv 自己需要的（隔离真实环境）。"""
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(monkeypatch, *, base="http://llm.internal:8000", model="qwen2.5-7b"):
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, base)
    monkeypatch.setenv(llm_gateway.MODEL_ENV, model)


def test_unconfigured_returns_reason_without_any_http(monkeypatch):
    """BASE_URL 为空 = 全站 AI 关闭：返回原因且**绝不发请求**。"""
    called = []
    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", lambda *a, **k: called.append(1))
    text, reason = llm_gateway.chat("sys", "user")
    assert text is None and "未配置" in reason and "IIMS_LLM_BASE_URL" in reason
    assert called == []


def test_missing_model_is_actionable_error(monkeypatch):
    _configure(monkeypatch, model="  ")
    text, reason = llm_gateway.chat("sys", "user")
    assert text is None and "IIMS_LLM_MODEL" in reason


def test_success_strips_content_and_posts_openai_payload(monkeypatch):
    _configure(monkeypatch, base="http://llm.internal:8000/")
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return _FakeResponse(payload=_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    text, reason = llm_gateway.chat("sys", "user")
    assert text == "摘要文本" and reason is None
    assert captured["url"] == "http://llm.internal:8000/chat/completions"
    body = captured["kwargs"]["json"]
    assert body["model"] == "qwen2.5-7b"
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert body["messages"][1] == {"role": "user", "content": "user"}
    assert body["stream"] is False


def test_generation_params_passthrough(monkeypatch):
    """生成参数可按链路覆盖：S1/S2 默认 0.2/700 保真；慢 SQL 建议传 temperature=0、max_tokens=None。"""
    _configure(monkeypatch)
    captured = {}

    def fake_post(url, **kwargs):
        captured["kwargs"] = kwargs
        return _FakeResponse(payload=_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)

    llm_gateway.chat("s", "u")
    body = captured["kwargs"]["json"]
    assert body["temperature"] == 0.2
    assert body["max_tokens"] == llm_gateway._MAX_TOKENS

    llm_gateway.chat("s", "u", temperature=0, max_tokens=None)
    body = captured["kwargs"]["json"]
    assert body["temperature"] == 0
    assert "max_tokens" not in body  # None = 请求里不带该字段，长度交给 provider 默认上限


def test_api_key_header_presence(monkeypatch):
    _configure(monkeypatch)
    seen = []

    def fake_post(url, **kwargs):
        seen.append(kwargs.get("headers"))
        return _FakeResponse(payload=_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    monkeypatch.setenv(llm_gateway.API_KEY_ENV, "sk-test")
    llm_gateway.chat("s", "u")
    monkeypatch.setenv(llm_gateway.API_KEY_ENV, "")
    llm_gateway.chat("s", "u")
    assert seen[0] == {"Authorization": "Bearer sk-test"}
    assert seen[1] == {}


@pytest.mark.parametrize(
    ("status", "frag"),
    [(401, "认证失败"), (403, "认证失败"), (402, "配额"), (429, "配额"), (500, "HTTP 500")],
)
def test_http_error_taxonomy(monkeypatch, status, frag):
    _configure(monkeypatch)
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse(status_code=status),
    )
    text, reason = llm_gateway.chat("s", "u")
    assert text is None and frag in reason


def test_non_json_and_broken_shape(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse(broken_json=True),
    )
    _text, reason = llm_gateway.chat("s", "u")
    assert "返回格式错误" in reason
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse(payload={"choices": []}),
    )
    _text, reason = llm_gateway.chat("s", "u")
    assert "返回格式错误" in reason


def test_timeout_and_unreachable_folding(monkeypatch):
    _configure(monkeypatch)

    def raise_timeout(*a, **k):
        raise requests.Timeout()

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", raise_timeout)
    _text, reason = llm_gateway.chat("s", "u")
    assert "超时" in reason

    def raise_conn(*a, **k):
        raise requests.ConnectionError("boom")

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", raise_conn)
    _text, reason = llm_gateway.chat("s", "u")
    assert "不可达" in reason and "ConnectionError" in reason


def test_api_key_never_reaches_logs(monkeypatch, caplog):
    """凭据红线：失败路径的日志只带异常类名，key 一个字都不出现。"""
    _configure(monkeypatch)
    monkeypatch.setenv(llm_gateway.API_KEY_ENV, "sk-SUPERSECRET-123")
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("x")),
    )
    with caplog.at_level(logging.WARNING, logger="iims_server.llm_gateway"):
        _text, reason = llm_gateway.chat("s", "u")
    assert reason
    assert "sk-SUPERSECRET-123" not in caplog.text
    assert "SUPERSECRET" not in reason


def test_config_profile_falls_back_and_timeout_parsed(monkeypatch):
    _configure(monkeypatch)
    monkeypatch.setenv(llm_gateway.PROFILE_ENV, "bogus")
    monkeypatch.setenv(llm_gateway.TIMEOUT_ENV, "12.5")
    cfg = llm_gateway.config()
    assert cfg.profile == "public"
    assert cfg.timeout_seconds == 12.5
    monkeypatch.setenv(llm_gateway.PROFILE_ENV, "internal")
    monkeypatch.setenv(llm_gateway.TIMEOUT_ENV, "abc")
    cfg = llm_gateway.config()
    assert cfg.profile == "internal"
    assert cfg.timeout_seconds == llm_gateway.DEFAULT_TIMEOUT_SECONDS


# ---------- Anthropic Messages（/v1/messages，2026-11-22 迁移 0038 起支持） ----------


def _anthropic_cfg(**overrides):
    from dataclasses import replace

    _configure_by_cfg_defaults = llm_gateway.LlmConfig(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test",
        model="claude-haiku",
        timeout_seconds=5.0,
        profile="public",
        api_format="anthropic",
    )
    return replace(_configure_by_cfg_defaults, **overrides)


_ANTHROPIC_OK_PAYLOAD = {"content": [{"type": "text", "text": " 你好 "}, {"type": "other"}]}


def test_anthropic_posts_v1_messages_with_x_api_key(monkeypatch):
    """域名根 + anthropic：URL 拼 /v1/messages；system 是顶层字段；x-api-key 头。"""
    captured = {}

    def fake_post(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return _FakeResponse(payload=_ANTHROPIC_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    text, reason = llm_gateway.chat("系统提示", "用户输入", config_override=_anthropic_cfg())
    assert text == "你好" and reason is None
    assert captured["url"] == "https://api.anthropic.com/v1/messages"
    headers = captured["kwargs"]["headers"]
    assert headers["x-api-key"] == "sk-ant-test"
    assert headers["anthropic-version"] == "2023-06-01"
    body = captured["kwargs"]["json"]
    assert body["model"] == "claude-haiku"
    assert body["system"] == "系统提示"
    assert body["messages"] == [{"role": "user", "content": "用户输入"}]
    assert body["stream"] is False
    # max_tokens 是协议必填：调用方默认 700 照传
    assert body["max_tokens"] == llm_gateway._MAX_TOKENS


def test_anthropic_base_with_v1_suffix_does_not_double(monkeypatch):
    """Base URL 已填到 /v1 结尾 → 只拼 /messages（两种填法都通）。"""
    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        return _FakeResponse(payload=_ANTHROPIC_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    cfg = _anthropic_cfg(base_url="https://api.anthropic.com/v1")
    llm_gateway.chat("s", "u", config_override=cfg)
    assert captured["url"] == "https://api.anthropic.com/v1/messages"


def test_anthropic_max_tokens_fallback_chain(monkeypatch):
    """max_tokens 合成链：调用方显式值 > 模型条目配置（cfg.max_output_tokens）> 协议兜底 4096。"""
    captured = {}

    def fake_post(url, **kwargs):
        captured["kwargs"] = kwargs
        return _FakeResponse(payload=_ANTHROPIC_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    # None（慢 SQL 链路形态）且模型条目没配 → 协议兜底
    cfg = _anthropic_cfg(max_output_tokens=None)
    llm_gateway.chat("s", "u", config_override=cfg, temperature=0, max_tokens=None)
    assert captured["kwargs"]["json"]["max_tokens"] == llm_gateway.ANTHROPIC_DEFAULT_MAX_TOKENS
    # 模型条目配了「最大输出 Token」→ 用它
    cfg = _anthropic_cfg(max_output_tokens=512)
    llm_gateway.chat("s", "u", config_override=cfg, temperature=0, max_tokens=None)
    assert captured["kwargs"]["json"]["max_tokens"] == 512
    # 调用方显式传值永远最优先
    llm_gateway.chat("s", "u", config_override=cfg, max_tokens=99)
    assert captured["kwargs"]["json"]["max_tokens"] == 99


def test_openai_max_output_tokens_cap_applied(monkeypatch):
    """OpenAI 路径：模型条目配了 max_output_tokens 时，调用方 None（不带字段）会带上它。"""
    _configure(monkeypatch)
    captured = {}

    def fake_post(url, **kwargs):
        captured["kwargs"] = kwargs
        return _FakeResponse(payload=_OK_PAYLOAD)

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", fake_post)
    cfg = llm_gateway.config()
    from dataclasses import replace

    cfg = replace(cfg, max_output_tokens=1024)
    llm_gateway.chat("s", "u", config_override=cfg, temperature=0, max_tokens=None)
    assert captured["kwargs"]["json"]["max_tokens"] == 1024
    # 没配就保持既有语义：请求里不带该字段
    cfg_plain = replace(cfg, max_output_tokens=None)
    llm_gateway.chat("s", "u", config_override=cfg_plain, temperature=0, max_tokens=None)
    assert "max_tokens" not in captured["kwargs"]["json"]


def test_anthropic_error_taxonomy(monkeypatch):
    cfg = _anthropic_cfg()
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse(status_code=401),
    )
    text, reason = llm_gateway.chat("s", "u", config_override=cfg)
    assert text is None and "认证失败" in reason
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse(payload={"error": {"type": "overloaded_error"}}),
    )
    text, reason = llm_gateway.chat("s", "u", config_override=cfg)
    assert "返回格式错误" in reason and "Anthropic" in reason
