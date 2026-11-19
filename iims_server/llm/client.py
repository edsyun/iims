# iims_server/llm/client.py
"""OpenAI 兼容 chat completions 客户端（只读文本进出，绝不连业务库）。

设计要点（2026-11-19 慢 SQL 专题提示词 §4.6）：
1. **只传文本**：入参是已格式化的慢 SQL 汇总文本，函数签名里没有 connection / cursor。
2. **脱敏**：`redact()` 在出网前替换手机号 / 身份证 / token / 内网 IP / 引号内常量字面量。
3. **结构化输出**：要求模型返回 JSON，用 `validate_advice()` 校验 schema；校验不过即失败，
   调用方走降级。**绝不**把模型返回当 HTML 渲染。
4. **transport 注入**：默认用 `requests.post`，测试可注入假函数（与 k8s_client 的先例同款），
   无需真网络、不连真实目标。
5. **不留痕凭据**：API key 只进请求头，不进异常文本、不进日志。
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from .config import (
    AI_ADVICE_ENDPOINT,
    AI_ADVICE_MODEL,
    AI_ADVICE_TIMEOUT,
    PROMPT_VERSION,
    _api_key,
)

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
    transport: Callable[..., Any] | None = None,
    endpoint: str | None = None,
    model: str | None = None,
    timeout: float | None = None,
    api_key: str | None = None,
) -> list[dict[str, Any]]:
    """调用模型生成建议并校验。失败抛 `LlmError`，调用方负责降级。

    `transport(url, json=payload, headers=headers, timeout=...)` 的返回值需有
    `.status_code` / `.raise_for_status()` / `.json()`（requests.Response 形状）。
    测试注入假 transport 即可，不连真网络。
    """
    ep = endpoint if endpoint is not None else AI_ADVICE_ENDPOINT
    key = api_key if api_key is not None else _api_key()
    if not ep or not key:
        raise LlmError("AI 建议未配置 endpoint / API key")
    payload = {
        "model": model if model is not None else AI_ADVICE_MODEL,
        "messages": [
            {"role": "system", "content": "只返回 JSON，不要 Markdown 代码块，不要解释文字。"},
            {"role": "user", "content": build_prompt(lines, kind_hint=kind_hint)},
        ],
        "temperature": 0,
    }
    post = transport or _default_post
    try:
        resp = post(
            ep,
            json=payload,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            timeout=timeout if timeout is not None else AI_ADVICE_TIMEOUT,
        )
        resp.raise_for_status()
        body = resp.json()
        content = body["choices"][0]["message"]["content"]
    except LlmError:
        raise
    except Exception as exc:  # noqa: BLE001 — 统一转成 LlmError，且不含 key
        raise LlmError(f"模型调用失败：{type(exc).__name__}") from None
    if not isinstance(content, str):
        raise LlmError("模型输出 content 不是字符串")
    return validate_advice(content, expected_digests)


def _default_post(url: str, **kwargs: Any) -> Any:
    import requests  # 基础依赖，已存在

    return requests.post(url, **kwargs)
