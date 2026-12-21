# iims_server/llm_gateway.py
"""大模型接入层（OpenAI 兼容 ``/chat/completions`` + Anthropic Messages
``/v1/messages``）——全仓**唯一**的 LLM HTTP 出口。

（2026-11-22 统一改造：慢 SQL AI 建议原来自带的 HTTP 客户端已删除，``iims_server/llm/``
同样走本出口。2026-11-22 晚：供应商配置入库 + 界面化（``llm_settings``），本模块
保持 **env-only 原语**不动——``config()`` 仍只读环境变量，页面配置的装配在
``llm_settings.resolve_config``；``api_format`` / ``max_output_tokens`` 两个新字段
让同一条出口通吃两种 API 格式。）

口径（2026-11-19 规划稿 [`docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md`] §4.1，D2 拍板
「环境变量先行」；2026-11-22 起升级为「页面优先、env 兜底」）：

- **env 按调用时读**（照 ``self_check.WEBHOOK_ENV`` / ``notify.BASE_URL_ENV``
  先例，绝不模块级固化）：``IIMS_LLM_BASE_URL`` / ``IIMS_LLM_API_KEY`` / ``IIMS_LLM_MODEL``
  / ``IIMS_LLM_TIMEOUT_SECONDS`` / ``IIMS_LLM_REDACT_PROFILE``。``BASE_URL`` 为空 =
  env 这条路径未配置（全站是否关闭由 ``llm_settings.resolve_config`` 决定）。
- **两种 API 格式**：``openai``（vLLM / Ollama / 公网 API 的同形
  ``/chat/completions``）与 ``anthropic``（``/v1/messages``，``x-api-key`` 头 +
  顶层 ``system`` + 必填 ``max_tokens``）；Base URL 对 anthropic 填到 ``/v1`` 也兼容
  （自动归一，见 ``_anthropic_url``）。一个 HTTP 客户端通吃内外网，不引任何 SDK
  （AGENTS.md §2.1：只允许标准库 + ``requests``/``certifi``）。
- **失败不重试**：摘要是解读层不是判定层，重试只会把轮次拖得更长；失败折成中文原因
  上抛（返回 ``(None, 原因)``，不抛异常），调用方单向降级。
- **错误七分类**：未配置 / 不可达 / 超时 / 认证失败 / 配额耗尽 / 返回格式错误 /
  接口错误——页面与报告直接展示，文案可操作（两条配置路径都给，只提 env 会让
  页面用户以为没入口）。
- **凭据红线**：``API key`` 只进请求头，**绝不**进日志（异常消息只带
  ``exc.__class__.__name__``，与 ``flink_client`` 同款）。

AI 只做**解读层**、绝不参与 verdict / 阈值判定（规划稿 §5 不建议清单第 2 条）。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import requests

__all__ = [
    "BASE_URL_ENV",
    "API_KEY_ENV",
    "MODEL_ENV",
    "TIMEOUT_ENV",
    "PROFILE_ENV",
    "DEFAULT_TIMEOUT_SECONDS",
    "ANTHROPIC_DEFAULT_MAX_TOKENS",
    "LlmConfig",
    "config",
    "env_timeout_seconds",
    "env_redact_profile",
    "chat",
]

_logger = logging.getLogger(__name__)

BASE_URL_ENV = "IIMS_LLM_BASE_URL"
API_KEY_ENV = "IIMS_LLM_API_KEY"
MODEL_ENV = "IIMS_LLM_MODEL"
TIMEOUT_ENV = "IIMS_LLM_TIMEOUT_SECONDS"
PROFILE_ENV = "IIMS_LLM_REDACT_PROFILE"

#: 单次请求超时（规划稿 §4.6：上限约束 worker 同步调用的耗时面）。
DEFAULT_TIMEOUT_SECONDS = 30.0

#: 输出长度上限：摘要 ≤200 字 / 解读 ≤300 字，700 token 足够且控成本。
_MAX_TOKENS = 700

#: Anthropic ``/v1/messages`` 的 ``max_tokens`` 是**必填**字段：调用方传 ``None``
#: 且模型条目没配「最大输出 Token」时的兜底。这是协议缺口补齐值，不是业务阈值。
ANTHROPIC_DEFAULT_MAX_TOKENS = 4096


@dataclass(frozen=True)
class LlmConfig:
    """一次会话的 provider 配置。

    ``config()``（env 路径）产出的实例 ``api_format`` 恒为 ``openai``；
    页面配置路径（``llm_settings.resolve_config``）按供应商行填
    ``api_format``，并把模型条目的「最大输出 Token」带进 ``max_output_tokens``
    （``None`` = 未配置，保持既有"长度交给 provider 默认上限"语义）。
    """

    base_url: str
    api_key: str
    model: str
    timeout_seconds: float
    profile: str
    api_format: str = "openai"
    max_output_tokens: int | None = None


def env_timeout_seconds() -> float:
    """``IIMS_LLM_TIMEOUT_SECONDS`` → float；未设 / 非法 → 默认值（env 唯一读取点）。"""
    try:
        return float(os.environ.get(TIMEOUT_ENV, "").strip() or DEFAULT_TIMEOUT_SECONDS)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def env_redact_profile() -> str:
    """``IIMS_LLM_REDACT_PROFILE`` → 闭集内档位；未知值回落 ``public``（env 唯一读取点）。"""
    from . import llm_redact

    profile = os.environ.get(PROFILE_ENV, "").strip().lower() or "public"
    if profile not in llm_redact.PROFILES:
        profile = "public"
    return profile


def config() -> LlmConfig | None:
    """按调用时读环境变量；``BASE_URL`` 为空 = env 路径未配置，返回 ``None``。

    页面配置（``llm_settings.resolve_config``）优先于本函数；本函数是 env 兜底原语。
    """
    base_url = os.environ.get(BASE_URL_ENV, "").strip()
    if not base_url:
        return None
    return LlmConfig(
        base_url=base_url.rstrip("/"),
        api_key=os.environ.get(API_KEY_ENV, "").strip(),
        model=os.environ.get(MODEL_ENV, "").strip(),
        timeout_seconds=env_timeout_seconds(),
        profile=env_redact_profile(),
    )


# 传输注入点（照 k8s_client._TRANSPORT 先例）：测试替换 dict 值即可离线，绝不连真网。
_TRANSPORT: dict[str, Any] = {"POST": requests.post}


def _max_tokens_for(cfg: LlmConfig, max_tokens: int | None) -> int | None:
    """输出上限合成：调用方显式传值 > 模型条目配置 > 格式兜底。

    慢 SQL 链路传 ``max_tokens=None``（批量 JSON 数组不套 700 截断）；模型条目配了
    「最大输出 Token」时它就是那个 None 的答案——OpenAI 路径带进 payload，
    Anthropic 路径再兜 ``ANTHROPIC_DEFAULT_MAX_TOKENS``（协议必填）。
    """
    if max_tokens is not None:
        return max_tokens
    if cfg.max_output_tokens:
        return cfg.max_output_tokens
    return None


def _anthropic_url(base_url: str) -> str:
    """Anthropic 请求地址：域名根（如 ``https://api.anthropic.com``）拼 ``/v1/messages``；
    用户已填到 ``/v1`` 结尾时只拼 ``/messages``（表单会提示域名根写法，这里兜住两种填法）。"""
    base = base_url.rstrip("/")
    if base.endswith("/v1"):
        return base + "/messages"
    return base + "/v1/messages"


def _post(
    cfg: LlmConfig,
    *,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
) -> tuple[Any, str | None]:
    """发请求并折好传输层错误：成功返回 ``(已解析 JSON, None)``；失败 ``(None, 原因)``。"""
    started = time.monotonic()
    try:
        response = _TRANSPORT["POST"](url, json=payload, headers=headers,
                                      timeout=cfg.timeout_seconds)
    except requests.Timeout:
        _logger.warning("大模型请求超时（%.0fs 上限）", cfg.timeout_seconds)
        return None, f"超时（{cfg.timeout_seconds:.0f} 秒上限），模型服务无响应"
    except requests.RequestException as exc:
        _logger.warning("大模型请求连接失败：%s", exc.__class__.__name__)
        return None, f"模型服务不可达（{exc.__class__.__name__}），请检查服务地址 Base URL"

    if response.status_code in (401, 403):
        return None, "认证失败（401/403），请检查 API Key"
    if response.status_code in (402, 429):
        return None, f"配额耗尽或限流（HTTP {response.status_code}），稍后重试"
    if response.status_code >= 400:
        return None, f"模型服务返回 HTTP {response.status_code}"
    try:
        data = response.json()
    except (ValueError, TypeError):
        return None, "返回格式错误（响应不是合法 JSON），检查服务地址指向"
    _logger.info(
        "大模型调用完成：模型=%s 耗时=%.1fs 格式=%s",
        cfg.model, time.monotonic() - started, cfg.api_format,
    )
    return data, None


def _finish(text: str | None) -> tuple[str | None, str | None]:
    if not isinstance(text, str) or not text.strip():
        return None, "返回内容为空"
    return text.strip(), None


def chat(
    system: str,
    user: str,
    *,
    config_override: LlmConfig | None = None,
    temperature: float = 0.2,
    max_tokens: int | None = _MAX_TOKENS,
) -> tuple[str | None, str | None]:
    """请求一次补全。成功返回 ``(文本, None)``；失败返回 ``(None, 中文原因)``——**绝不抛**。

    ``config_override`` 供调用方复用同一次装配结果（一次生成只装配一遍配置）；
    ``None`` = 现读 env。``temperature`` / ``max_tokens`` 供不同链路覆盖生成参数：
    S1/S2 解读走默认（0.2 / 700 控成本），慢 SQL AI 建议（``llm/client.py``）传
    ``temperature=0``（JSON 稳定）与 ``max_tokens=None``（批量 JSON 数组不套 700 截断）。
    """
    cfg = config_override if config_override is not None else config()
    if cfg is None:
        return None, (
            "未配置大模型接口：可在系统设置-模型设置页配置供应商，"
            "或设置环境变量 IIMS_LLM_BASE_URL"
        )
    if not cfg.model:
        return None, "未配置模型名：请在模型设置页选择模型，或设置环境变量 IIMS_LLM_MODEL"

    effective_max = _max_tokens_for(cfg, max_tokens)
    if cfg.api_format == "anthropic":
        return _chat_anthropic(cfg, system, user, temperature, effective_max)
    return _chat_openai(cfg, system, user, temperature, effective_max)


def _chat_openai(
    cfg: LlmConfig,
    system: str,
    user: str,
    temperature: float,
    max_tokens: int | None,
) -> tuple[str | None, str | None]:
    """OpenAI 兼容 ``/chat/completions``（``max_tokens=None`` = 请求里不带该字段）。"""
    payload: dict[str, Any] = {
        "model": cfg.model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "temperature": temperature,
        "stream": False,
    }
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens

    data, reason = _post(
        cfg,
        url=f"{cfg.base_url}/chat/completions",
        payload=payload,
        headers={"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {},
    )
    if reason is not None:
        return None, reason
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None, "返回格式错误（非 OpenAI 兼容响应），检查服务地址指向"
    return _finish(content)


def _chat_anthropic(
    cfg: LlmConfig,
    system: str,
    user: str,
    temperature: float,
    max_tokens: int | None,
) -> tuple[str | None, str | None]:
    """Anthropic Messages ``/v1/messages``：``max_tokens`` 必填（缺口补
    ``ANTHROPIC_DEFAULT_MAX_TOKENS``）；``system`` 是顶层字段；响应文本在
    ``content`` 块数组里。"""
    payload: dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": max_tokens if max_tokens is not None else ANTHROPIC_DEFAULT_MAX_TOKENS,
        "temperature": temperature,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "stream": False,
    }
    headers = {"anthropic-version": "2023-06-01"}
    if cfg.api_key:
        headers["x-api-key"] = cfg.api_key

    data, reason = _post(
        cfg, url=_anthropic_url(cfg.base_url), payload=payload, headers=headers,
    )
    if reason is not None:
        return None, reason
    try:
        blocks = data["content"]
        text = "".join(
            block["text"] for block in blocks
            if isinstance(block, dict) and block.get("type") == "text"
        )
    except (KeyError, IndexError, TypeError):
        return None, "返回格式错误（非 Anthropic Messages 响应），检查服务地址指向"
    return _finish(text)
