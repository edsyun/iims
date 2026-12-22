# iims_server/llm/client.py
"""慢 SQL AI 建议的提示词构造 / 脱敏 / 输出校验 + 一次调用编排（只读文本进出，绝不连业务库）。

设计要点（2026-11-19 慢 SQL 专题提示词 §4.6；2026-11-22 HTTP 出口统一）：
1. **只传文本**：入参是已格式化的慢 SQL 汇总文本，函数签名里没有 connection / cursor。
2. **脱敏**：`redact()` 在出网前替换手机号 / 身份证 / token / 内网 IP / 引号内常量字面量
   （与 `llm_redact` 的结构化两档**刻意不合并**——本函数处理自由文本行，输入形态不同）。
3. **结构化输出**：要求模型返回 JSON，用 `validate_advice()` 校验 schema；校验不过即失败，
   调用方走降级。**绝不**把模型返回当 HTML 渲染。
4. **HTTP 出口唯一走 `llm_gateway.chat`**（2026-11-22 起，全仓唯一 LLM HTTP 出口）：
   本模块不再自带 requests 客户端；provider 配置来自 `cfg`（`llm_gateway.config()` 现读
   `IIMS_LLM_*`），`temperature=0` 保证 JSON 稳定、`max_tokens=None`（批量 JSON 数组不套
   700 截断，长度交给 provider 默认上限）。测试 monkeypatch `llm_gateway._TRANSPORT` 即可，
   无需真网络、不连真实目标。
5. **不留痕凭据**：API key 只进请求头（gateway 负责），不进异常文本、不进日志。
"""

from __future__ import annotations

import json
import re
from typing import Any

from .. import llm_gateway

__all__ = [
    "redact",
    "build_prompt",
    "validate_advice",
    "generate_advice",
    "LlmError",
    "CATEGORIES",
]

#: 建议分类固定五类，与附录 A 提示词一致。
CATEGORIES = ("索引", "SQL 改写", "表结构 / 分区", "配置 / 架构", "业务侧")

#: system 提示词：只约束输出形态（JSON），不解释业务。
_SYSTEM_PROMPT = "只返回 JSON，不要 Markdown 代码块，不要解释文字。"


class LlmError(RuntimeError):
    """模型调用 / 校验失败；调用方捕获后降级，不外抛到巡检线程。"""


# —— 脱敏 ——
_REDACTORS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b1[3-9]\d{9}\b"), "<PHONE>"),                 # 手机号
    (re.compile(r"\b\d{17}[\dXx]\b"), "<ID>"),                    # 身份证
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<IP>"),         # IPv4
    (re.compile(r"(?i)\b(token|password|passwd|secret|key)\s*=\s*'[^']*'"), r"\1='<REDACTED>'"),
    (re.compile(r"(?i)\b(token|password|passwd|secret|key)\s*=\s*\"[^\"]*\""), r'\1="<REDACTED>"'),
)


def redact(text: str) -> str:
    """出网前脱敏：手机号 / 身份证 / IP / 口令类赋值。无副作用，可重复调用。"""
    out = text or ""
    for pattern, repl in _REDACTORS:
        out = pattern.sub(repl, out)
    return out


def build_prompt(lines: list[str], *, kind_hint: str = "") -> str:
    """把汇总行文本拼成分析提示词（附录 A 的紧凑版）。

    `lines` 已是脱敏后的「一条一行」汇总文本；`kind_hint` 标注 MySQL / Doris 口径。
    """
    schema_example = (
        '{"digest":"...","attribution":["标签"],"evidence":["证据"],'
        '"suggestions":[{"category":"索引","action":"...","expected_gain":"...",'
        '"risk":"...","verify":"EXPLAIN ..."}],'
        '"disclaimer":"基于只读快照推断，实施前请评估；系统未执行任何变更"}'
    )
    return (
        "你是资深 MySQL / Doris 性能诊断专家。只做只读分析，禁止任何写库或执行 SQL 的建议落地。\n"
        f"数据库口径：{kind_hint or '见每行标注'}。MySQL 按平均耗时、Doris 按最慢一次，两者不横比。\n"
        "拿不到的字段写「不可得」，禁止猜测；无证据的结论标「疑似，待 EXPLAIN 确认」。\n"
        "只返回 JSON 数组，每个元素对应输入的一行，字段严格如下：\n"
        f"{schema_example}\n"
        # 分类名本身含 " / "（如「表结构 / 分区」），不能用 " / " 拼接，
        # 否则模型会误读成 7 类并输出「分区」「配置」等非法值而触发校验降级。
        "分类 category 只能是以下五类之一：" + "、".join(f"「{c}」" for c in CATEGORIES) + "。\n"
        "慢 SQL 汇总（已脱敏，digest 为关联键）：\n"
        + "\n".join(lines)
    )


def validate_advice(raw: str, expected_digests: set[str]) -> list[dict[str, Any]]:
    """校验模型输出：必须是 JSON 数组、元素结构合规、digest 属于本次输入。

    校验失败抛 `LlmError`；调用方据此降级，绝不渲染未校验内容。
    """
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise LlmError(f"模型输出不是合法 JSON：{exc}") from exc
    if not isinstance(data, list):
        raise LlmError("模型输出不是 JSON 数组")
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            raise LlmError("模型输出元素不是对象")
        digest = item.get("digest")
        if not isinstance(digest, str) or (expected_digests and digest not in expected_digests):
            raise LlmError("模型输出 digest 不属于本次输入")
        suggestions = item.get("suggestions")
        if not isinstance(suggestions, list):
            raise LlmError("模型输出缺少 suggestions 数组")
        clean_sugg = []
        for sug in suggestions:
            if not isinstance(sug, dict):
                raise LlmError("suggestions 元素不是对象")
            category = sug.get("category")
            if category not in CATEGORIES:
                raise LlmError(f"建议分类非法：{category!r}")
            clean_sugg.append(
                {
                    "category": category,
                    "action": str(sug.get("action") or "")[:2000],
                    "expected_gain": str(sug.get("expected_gain") or "")[:500],
                    "risk": str(sug.get("risk") or "")[:500],
                    "verify": str(sug.get("verify") or "")[:500],
                }
            )
        out.append(
            {
                "digest": digest,
                "attribution": [str(x) for x in (item.get("attribution") or [])][:20],
                "evidence": [str(x) for x in (item.get("evidence") or [])][:20],
                "suggestions": clean_sugg,
                "disclaimer": str(item.get("disclaimer") or "")[:500],
            }
        )
    return out


def generate_advice(
    lines: list[str],
    *,
    expected_digests: set[str],
    kind_hint: str = "",
    cfg: llm_gateway.LlmConfig,
) -> list[dict[str, Any]]:
    """调用模型生成建议并校验。失败抛 `LlmError`，调用方负责降级。

    HTTP 出口统一走 `llm_gateway.chat`（失败折成 `(None, 中文原因)`，不抛）；
    gateway 只兜住 requests 系异常，这里再把意外异常统一转 `LlmError`，
    保证调用方（generator）只需捕获一种失败形态。
    """
    if not cfg.model:
        raise LlmError("未配置模型名（IIMS_LLM_MODEL 为空）")
    try:
        text, reason = llm_gateway.chat(
            _SYSTEM_PROMPT,
            build_prompt(lines, kind_hint=kind_hint),
            config_override=cfg,
            temperature=0,
            max_tokens=None,
        )
    except Exception as exc:  # noqa: BLE001 — 意外异常统一转 LlmError，且不含 key
        raise LlmError(f"模型调用失败：{type(exc).__name__}") from None
    if text is None:
        raise LlmError(reason or "模型调用失败")
    return validate_advice(text, expected_digests)
