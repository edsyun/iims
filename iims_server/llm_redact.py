# iims_server/llm_redact.py
"""出网上下文脱敏（规划稿 D3 拍板「结构性脱敏，非 prompt 约束」）。

两档 profile（唯一来源即本模块的 ``PROFILES``）：

- **``public``（默认，保守档）**：公网 provider 用。自由文本（messages / warnings /
  处置说明等）**整体剥除**——k8sgpt 的 ``--anonymize`` 已证明日志文本遮不住内网信息，
  保守档直接绕开；对象名（IP / 实例名 / 链路名等）**代称化**（主机-01 / 对象-02…），
  别名映射只留在内存、随本次生成用完即弃。
- **``internal``（内网档，手动切）**：内网 provider 用，数据不出网——自由文本保留，
  对象名保留。

**两档都剥黑名单键**：凭据类字段（password / token / secret / webhook …）在装配层
就结构性不存在（AGENTS.md「凭据绝不进日志」的外发同款语义），这里是第二道纵深——
哪怕上层装配失误，出网前也会被剥掉。

纯函数、零 I/O、零 env（env 归 `llm_gateway.config`）；单测钉住两档逐键行为。
"""

from __future__ import annotations

import re

__all__ = [
    "PROFILES",
    "redact",
]

#: IPv4 值级清洗模式（``public`` 档叶子字符串）；端口/版本号（三段点分）不误伤。
_IP_PATTERN = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IP_REPL = "「IP已隐去」"

#: 脱敏档位闭集合（``llm_gateway`` 读 env 后按它收敛，未知值回落 ``public``）。
PROFILES: tuple[str, ...] = ("public", "internal")

#: 黑名单键（不区分大小写的**子串**匹配）：两档都剥，凭据类字段结构性不出网。
_DENYLIST_PARTS: tuple[str, ...] = (
    "password", "passwd", "secret", "token", "api_key", "apikey",
    "credential", "authorization", "webhook", "private_key", "session",
    "cookie", "csrf", "auth",
)

#: 自由文本键：``public`` 档整体剥除（内部文本可能携带内网 IP / 表名 / 路径，
#: 且遮不住——k8sgpt ``--anonymize`` 的已知边界；保守档直接不给）。
_FREE_TEXT_KEYS: frozenset[str] = frozenset({
    "messages", "warnings", "fail_reasons", "alerts", "actions",
    "notes", "note", "resolve_note", "detail", "title", "error",
    "notify_error", "suppress_reason", "comment", "description",
})

#: 对象名键：``public`` 档代称化（值进别名映射，键名决定代称前缀）。
_NAME_KEYS: dict[str, str] = {
    "ip": "主机",
    "host": "主机",
    "name": "对象",
    "object": "对象",
    "source_key": "对象",
    "scope_id": "对象",
    "cluster_name": "集群",
    "link_name": "链路",
}


def _is_denylist(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _DENYLIST_PARTS)


def redact(
    context: dict,
    *,
    profile: str,
) -> tuple[dict, dict[str, str]]:
    """深拷贝式脱敏：返回 ``(脱敏后的 context, 别名映射)``，**绝不**改动入参。

    别名映射键是原值、值是代称（如 ``{"192.168.1.10": "主机-01"}``）；映射只在
    本次生成的内存里，调用方用完即弃、**绝不**落库/进日志/进报告。
    遍历顺序即别名编号顺序（dict/list 保序）→ 同一输入恒得同一映射，测试可钉。
    """
    if profile not in PROFILES:
        profile = "public"
    aliases: dict[str, str] = {}
    counters: dict[str, int] = {}
    redacted = _walk(context, profile, aliases, counters)
    return redacted, dict(aliases)


def _walk(value, profile: str, aliases: dict[str, str], counters: dict[str, int]):
    if isinstance(value, dict):
        out: dict = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_denylist(key_text):
                continue
            if profile == "public" and key_text.lower() in _FREE_TEXT_KEYS:
                continue
            prefix = _NAME_KEYS.get(key_text.lower())
            if (
                profile == "public"
                and prefix is not None
                and isinstance(item, str)
                and item.strip()
            ):
                out[key] = _alias_of(item, prefix, aliases, counters)
            else:
                out[key] = _walk(item, profile, aliases, counters)
        return out
    if isinstance(value, list):
        return [_walk(item, profile, aliases, counters) for item in value]
    if profile == "public" and isinstance(value, str):
        # 值级兜底：metrics 等结构化事实的**值**里也可能携带地址（如 Doris FE 指标值
        # "10.0.0.1:9010"）——键名不在代称名单里就漏了 public 档「对象一律代称化」的
        # 承诺。叶子字符串统一做 IPv4 清洗（评审 2026-11-19 发现并修复）。
        return _IP_PATTERN.sub(_IP_REPL, value)
    return value


def _alias_of(
    value: str, prefix: str, aliases: dict[str, str], counters: dict[str, int]
) -> str:
    """取（或分配）一个稳定代称：同值恒同代称，前缀按首个出现的键型。"""
    if value in aliases:
        return aliases[value]
    counters[prefix] = counters.get(prefix, 0) + 1
    alias = f"{prefix}-{counters[prefix]:02d}"
    aliases[value] = alias
    return alias
