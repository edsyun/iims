# iims_server/llm_gateway.py
"""大模型接入层（OpenAI 兼容 ``/chat/completions``）——全仓**唯一**的 LLM HTTP 出口。

（2026-11-22 统一改造：慢 SQL AI 建议原来自带的 HTTP 客户端已删除，``iims_server/llm/``
同样走本出口，provider 配置不再有 ``IIMS_AI_ADVICE_ENDPOINT`` 等第二套变量。）

口径（2026-11-19 规划稿 [`docs/plans/2026-11-18-llm-aiops-planning.md`] §4.1，D2 拍板
「环境变量先行」）：

- **配置全部走环境变量、按调用时读**（照 ``self_check.WEBHOOK_ENV`` / ``notify.BASE_URL_ENV``
  先例，绝不模块级固化）：``IIMS_LLM_BASE_URL`` / ``IIMS_LLM_API_KEY`` / ``IIMS_LLM_MODEL``
  / ``IIMS_LLM_TIMEOUT_SECONDS`` / ``IIMS_LLM_REDACT_PROFILE``。``BASE_URL`` 为空 =
  **全站 AI 功能关闭**（调用方拿到「未配置」原因，报告区块整段不出现、页面按钮给出
  可操作提示）。
- **OpenAI 兼容**：vLLM / Ollama / 公网 API 都暴露同形 ``/chat/completions``，一个
  HTTP 客户端通吃内外网；provider 切换 = 改环境变量，零代码。不引任何 SDK（AGENTS.md
  §2.1：只允许标准库 + ``requests``/``certifi``）。
- **失败不重试**：摘要是解读层不是判定层，重试只会把轮次拖得更长；失败折成中文原因
  上抛（返回 ``(None, 原因)``，不抛异常），调用方单向降级。
- **错误七分类**：未配置 / 不可达 / 超时 / 认证失败 / 配额耗尽 / 返回格式错误 /
  接口错误——页面与报告直接展示，文案可操作。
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
    "LlmConfig",
    "config",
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


@dataclass(frozen=True)
class LlmConfig:
    """一次会话的 provider 配置（``config()`` 每次现读 env 产出一个新实例）。"""

    base_url: str
    api_key: str
    model: str
    timeout_seconds: float
    profile: str


def config() -> LlmConfig | None:
    """按调用时读环境变量；``BASE_URL`` 为空 = 未配置，返回 ``None``（全站 AI 关闭）。"""
    base_url = os.environ.get(BASE_URL_ENV, "").strip()
    if not base_url:
        return None
    from . import llm_redact

    profile = os.environ.get(PROFILE_ENV, "").strip().lower() or "public"
    if profile not in llm_redact.PROFILES:
        profile = "public"
    try:
        timeout = float(os.environ.get(TIMEOUT_ENV, "").strip() or DEFAULT_TIMEOUT_SECONDS)
    except ValueError:
        timeout = DEFAULT_TIMEOUT_SECONDS
    return LlmConfig(
        base_url=base_url.rstrip("/"),
        api_key=os.environ.get(API_KEY_ENV, "").strip(),
        model=os.environ.get(MODEL_ENV, "").strip(),
        timeout_seconds=timeout,
        profile=profile,
    )


# 传输注入点（照 k8s_client._TRANSPORT 先例）：测试替换 dict 值即可离线，绝不连真网。
_TRANSPORT: dict[str, Any] = {"POST": requests.post}


def chat(
    system: str,
    user: str,
    *,
    config_override: LlmConfig | None = None,
    temperature: float = 0.2,
    max_tokens: int | None = _MAX_TOKENS,
) -> tuple[str | None, str | None]:
    """请求一次补全。成功返回 ``(文本, None)``；失败返回 ``(None, 中文原因)``——**绝不抛**。

    ``config_override`` 供调用方复用同一次 ``config()`` 结果（一次生成里只读一遍 env）；
    ``None`` = 现读。``temperature`` / ``max_tokens`` 供不同链路覆盖生成参数：
    S1/S2 解读走默认（0.2 / 700 控成本），慢 SQL AI 建议（``llm/client.py``）传
    ``temperature=0``（JSON 稳定）与 ``max_tokens=None``（批量 JSON 数组不套 700 截断，
    长度交给 provider 默认上限——None = 请求里不带该字段）。
    """
    cfg = config_override if config_override is not None else config()
    if cfg is None:
        return None, "未配置大模型接口（IIMS_LLM_BASE_URL 为空）"
    if not cfg.model:
        return None, "未配置模型名（IIMS_LLM_MODEL 为空）"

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

    started = time.monotonic()
    try:
        response = _TRANSPORT["POST"](
            f"{cfg.base_url}/chat/completions",
            json=payload,
            headers=(
                {"Authorization": f"Bearer {cfg.api_key}"} if cfg.api_key else {}
            ),
            timeout=cfg.timeout_seconds,
        )
    except requests.Timeout:
        _logger.warning("大模型请求超时（%.0fs 上限）", cfg.timeout_seconds)
        return None, f"超时（{cfg.timeout_seconds:.0f} 秒上限），模型服务无响应"
    except requests.RequestException as exc:
        _logger.warning("大模型请求连接失败：%s", exc.__class__.__name__)
        return None, f"模型服务不可达（{exc.__class__.__name__}），检查 IIMS_LLM_BASE_URL"

    if response.status_code in (401, 403):
        return None, "认证失败（401/403），检查 IIMS_LLM_API_KEY"
    if response.status_code in (402, 429):
        return None, f"配额耗尽或限流（HTTP {response.status_code}），稍后重试"
    if response.status_code >= 400:
        return None, f"模型服务返回 HTTP {response.status_code}"
    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None, "返回格式错误（非 OpenAI 兼容响应），检查 IIMS_LLM_BASE_URL 指向"
    if not isinstance(content, str) or not content.strip():
        return None, "返回内容为空"

    text = content.strip()
    _logger.info(
        "大模型调用完成：模型=%s 耗时=%.1fs 输出=%d 字",
        cfg.model, time.monotonic() - started, len(text),
    )
    return text, None
