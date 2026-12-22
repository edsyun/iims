# iims_server/llm/
"""AI 慢 SQL 优化建议生成器（2026-11-19；2026-11-22 provider 配置统一走 `llm_gateway`）。

分层红线（AGENTS.md §2 / 2026-11-19 慢 SQL 专题提示词 D11）：
- HTTP 出口**唯一**走 `llm_gateway`（全仓唯一 LLM HTTP 出口），本包不再自带 HTTP 客户端；
  `iims_server.core` 绝不 import 本包。
- 模型只接收「脱敏后的查询结果文本」，不获得数据库连接、不执行任何 SQL。
- 输出经 JSON schema 校验后才落库；失败一律降级，不影响巡检 `verdict`。

provider（base_url / api_key / model）统一走 `IIMS_LLM_*` 五变量；本包只剩 C 形态
独立闸门 `IIMS_AI_ADVICE_ENABLED`（每轮出网，**默认关闭**，见 config.py）。
"""

from .config import ai_advice_enabled, ai_advice_status, ai_advice_top_n

__all__ = ["ai_advice_enabled", "ai_advice_status", "ai_advice_top_n"]
