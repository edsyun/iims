# iims_server/llm/config.py
"""AI 建议生成配置（2026-11-22 统一改造）。

**provider 配置装配点 = `llm_settings.resolve_config`**（页面优先、env 兜底；
`IIMS_LLM_*` 五变量是 env 兜底路径）；本模块只剩 C 形态的**独立闸门**与展示条数：

- `IIMS_AI_ADVICE_ENABLED`：慢 SQL「巡检后自动生成」是每轮出网，D10 拍板**默认关闭**，
  必须显式 `1/true/yes/on` 开启——与「配置了就启用」的 S1/S2 解读分层：
  一个管接不接模型，一个管哪条链路允许自动出网。
- `IIMS_AI_ADVICE_TOP_N`：单次生成最多喂几条慢 SQL（展示条数非阈值）。

不配置就只跑规则化归因，零出网。闸门与条数走环境变量、按调用时读
（照 `llm_gateway.config` 先例，绝不导入期固化）；provider 配置不在这里读。
"""

from __future__ import annotations

import os
import sqlite3


def ai_advice_enabled() -> bool:
    """C 形态总闸，按调用时读。仅 "1/true/yes/on" 开启，其余（含空）一律关。"""
    return (
        os.environ.get("IIMS_AI_ADVICE_ENABLED", "0").strip().lower()
        in ("1", "true", "yes", "on")
    )


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)).strip())
    except (TypeError, ValueError):
        return default


def ai_advice_top_n() -> int:
    """单次生成最多喂几条慢 SQL（展示条数非阈值；与 SLOW_SQL_ATTRIBUTION_TOP_N 对齐）。"""
    return int(_env_float("IIMS_AI_ADVICE_TOP_N", 20.0))


#: 提示词版本（留痕，输出契约变更时 +1）。
PROMPT_VERSION = "A.1"

#: 诊断提示词版本（2026-11-22 告警慢 SQL 增强，docs/_archive/2026-12-21-process/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md）。
#: 与建议版（A.x）刻意分开：证据面与输出 schema 不同（explain_findings / data_scale），
#: 版本互不影响对方的缓存语义。
DIAGNOSIS_PROMPT_VERSION = "B.1"


def ai_advice_status(conn: sqlite3.Connection, project_id: str = "") -> dict[str, object]:
    """给诊断/运维页看的配置状态——**不含 key**。

    provider 状态（configured / model）来自 `llm_settings.resolve_config` 现读
    （页面优先、env 兜底），只回布尔与模型名，避免任何凭据泄露到页面或日志。
    """
    from .. import llm_settings

    effective = llm_settings.resolve_config(conn, project_id)
    cfg = effective.config
    enabled = ai_advice_enabled()
    if enabled and cfg is not None:
        reason = ""
    elif not enabled:
        reason = "未启用（IIMS_AI_ADVICE_ENABLED=0），仅规则化归因"
    else:
        reason = effective.reason
    return {
        "enabled": enabled,
        "configured": cfg is not None,
        "model": (cfg.model or None) if cfg is not None else None,
        "source": effective.source,
        "prompt_version": PROMPT_VERSION,
        "reason": reason,
    }
