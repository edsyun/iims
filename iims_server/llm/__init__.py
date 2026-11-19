# iims_server/llm/
"""AI 慢 SQL 优化建议生成器（2026-11-19）。

分层红线（AGENTS.md §2 / 2026-11-19 慢 SQL 专题提示词 D11）：
- 本目录是**唯一**允许引入 HTTP / LLM SDK 的地方；`iims.core` 绝不 import 本包。
- 模型只接收「脱敏后的查询结果文本」，不获得数据库连接、不执行任何 SQL。
- 输出经 JSON schema 校验后才落库；失败一律降级，不影响巡检 `verdict`。

默认**关闭**：C 形态「巡检后自动生成」每轮出网，须显式配置开启（见 config.py）。
"""

from .config import AI_ADVICE_ENABLED, ai_advice_status

__all__ = ["AI_ADVICE_ENABLED", "ai_advice_status"]
