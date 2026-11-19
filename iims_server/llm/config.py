# iims_server/llm/config.py
"""AI 建议生成配置。

**默认关闭**（`IIMS_AI_ADVICE_ENABLED=0`）：C 形态每轮巡检自动调用模型 = 每轮出网，
2026-11-19 慢 SQL 专题提示词 D10 明确此形态须单独改判评审。因此给出显式安全闸：
不配置就只跑规则化归因，零出网；配置开启后才启用自动生成。

所有配置走环境变量，不写进 app_setting 明文表，更不进报告 / 日志。
API key 从环境变量读，不落库、不回显。
"""

from __future__ import annotations

import os

#: 是否启用巡检后自动生成（C 形态）。仅 "1/true/yes/on" 开启。
AI_ADVICE_ENABLED = (
    os.environ.get("IIMS_AI_ADVICE_ENABLED", "0").strip().lower()
    in ("1", "true", "yes", "on")
)

#: OpenAI 兼容 chat completions 端点。空串 = 未配置（此时视为不可用，走降级）。
AI_ADVICE_ENDPOINT = os.environ.get("IIMS_AI_ADVICE_ENDPOINT", "").strip()

#: 模型标识（仅用于留痕，不参与请求构造以外的语义）。
AI_ADVICE_MODEL = os.environ.get("IIMS_AI_ADVICE_MODEL", "").strip()

#: API key（只在内存里，绝不打印 / 落库）。
def _api_key() -> str:
    return os.environ.get("IIMS_AI_ADVICE_API_KEY", "").strip()

#: 单次请求超时（秒）；短一点，避免 daemon 线程长时间挂着。
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


AI_ADVICE_TIMEOUT = _env_float("IIMS_AI_ADVICE_TIMEOUT", 30.0)
#: 单次生成最多喂几条慢 SQL（展示条数非阈值；与 SLOW_SQL_ATTRIBUTION_TOP_N 对齐）。
AI_ADVICE_TOP_N = int(_env_float("IIMS_AI_ADVICE_TOP_N", 20.0))
#: 提示词版本（留痕，输出契约变更时 +1）。
PROMPT_VERSION = "A.1"


def ai_advice_status() -> dict[str, object]:
    """给诊断/运维页看的配置状态——**不含 key**。

    只回布尔与脱敏后的模型名，避免任何凭据泄露到页面或日志。
    """
    return {
        "enabled": AI_ADVICE_ENABLED,
        "configured": bool(AI_ADVICE_ENDPOINT and _api_key()),
        "model": AI_ADVICE_MODEL or None,
        "prompt_version": PROMPT_VERSION,
        "reason": (
            "" if AI_ADVICE_ENABLED and AI_ADVICE_ENDPOINT and _api_key()
            else "未启用或未配置 endpoint / API key（IIMS_AI_ADVICE_*）"
        ),
    }
