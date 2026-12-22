# iims_server/llm/diagnosis.py
"""慢 SQL 告警「AI 深度诊断」：提示词构造 / 输出校验 / 输入哈希（2026-11-22）。

与既有 AI 建议（`client.py`）刻意分开（提示词 D5）：证据面不同（本模块消费
`slow_sql_diagnostics` 代查的 EXPLAIN / DDL / 索引 / 数据规模证据），输出 schema
多 `explain_findings` / `data_scale` 字段，提示词版本独立（B.x）——两边变更互不
影响对方的缓存语义。五分类 `CATEGORIES` 照旧复用（页面徽标契约不变）。

HTTP 出口统一走 `llm_gateway.chat`（全仓唯一 LLM HTTP 出口，2026-11-22 起）；
模型只收**脱敏后的证据文本**——证据由 `slow_sql_diagnostics` 系统代查，模型
不连库、不拿凭据（提示词 §3 架构口径）。脱敏复用 `client.redact()`（手机号 /
身份证 / IP / 口令赋值），在组包时对每一行文本过一遍。

测试离线：`llm_gateway._TRANSPORT` 注入（同 client.py 先例），无真网络。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ..slow_sql_diagnostics import evidence_fingerprint
from .client import CATEGORIES, LlmError, redact
from .config import DIAGNOSIS_PROMPT_VERSION

__all__ = [
    "DIAGNOSIS_SYSTEM_PROMPT",
    "build_diagnosis_prompt",
    "diagnosis_input_hash",
    "prompt_digest",
    "prompt_version",
    "validate_diagnosis",
]

#: system 提示词：只约束输出形态（JSON）。
DIAGNOSIS_SYSTEM_PROMPT = "只返回 JSON，不要 Markdown 代码块，不要解释文字。"

#: 默认免责声明（模型没给时补上，与既有 AI 建议同口径）。
_DISCLAIMER = "基于只读快照与代查证据推断，仅供参考；实施前请结合业务评估，系统未执行任何变更"


def prompt_version() -> str:
    """诊断提示词版本（留痕用；从 config 取，测试可 monkeypatch 该常量）。"""
    return DIAGNOSIS_PROMPT_VERSION


def prompt_digest(digest: str) -> str:
    """出网的语句关联键：digest 本身也要脱敏。

    MySQL 的 DIGEST_TEXT 是参数化模板（无字面量），但 Doris 的 digest 兜底形态是
    **SQL 原文**（AGENTS §4.1）——真实语句里的手机号 / IP / 口令赋值就在 digest
    里。``redact`` 是确定性正则替换，对同一输入恒等，所以脱敏后的 digest 仍可作
    缓存键与校验锚（模型回显它，``validate_diagnosis`` 按**脱敏后** digest 比对）。
    """
    return redact(str(digest or ""))


def diagnosis_input_hash(
    digest: str,
    entry: dict[str, Any],
    evidence: dict[str, Any],
) -> str:
    """输入摘要：语句字段 + 证据摘要 + 提示词版本（缓存键的语义核心）。

    任一变化即重算——证据面（EXPLAIN 计划 / 索引清单 / 表规模）变了，旧结论
    必须作废（提示词 D6：缓存的是"结论对证据的绑定"，不是"SQL 的终身判决"）。
    """
    payload = json.dumps(
        {
            "digest": digest,
            "count": entry.get("count"),
            "avg_ms": entry.get("avg_ms"),
            "max_ms": entry.get("max_ms"),
            "rows_examined": entry.get("rows_examined"),
            "rows_sent": entry.get("rows_sent"),
            "sql": entry.get("sql_template"),
            "evidence": evidence_fingerprint(evidence),
            "prompt": prompt_version(),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _num_line(entry: dict[str, Any], key: str) -> str:
    value = entry.get(key)
    return f"{key}={'不可得' if value is None else value}"


def _evidence_lines(digest: str, entry: dict[str, Any], ev: dict[str, Any]) -> str:
    """一条 digest 的证据文本行（全部经 ``redact`` 脱敏后才出网）。"""
    parts = [
        f"digest={prompt_digest(digest)}",
        f"kind={ev.get('kind', 'mysql')}",
        f"count={entry.get('count', 0)}",
        _num_line(entry, "avg_ms"),
        _num_line(entry, "max_ms"),
        _num_line(entry, "rows_examined"),
        _num_line(entry, "rows_sent"),
        f"sql={redact(str(entry.get('sql_template') or ''))}",
    ]
    for key in ("no_index_used", "no_good_index_used", "select_scan",
                "sort_rows", "tmp_disk_tables"):
        parts.append(_num_line(entry, key))
    lines = [" ".join(parts)]

    real_sql = ev.get("real_sql")
    if real_sql:
        lines.append(f"代表性真实SQL（已脱敏）：{redact(str(real_sql))[:1200]}")
    else:
        lines.append("代表性真实SQL：不可得（digest 模板不能直接 EXPLAIN）")

    explain = ev.get("explain")
    if isinstance(explain, dict) and explain.get("tables"):
        lines.append("EXPLAIN 摘要（FORMAT=JSON 提取）：" + json.dumps(
            {"query_cost": explain.get("query_cost"), "tables": explain["tables"]},
            ensure_ascii=False, default=str,
        ))
    elif isinstance(explain, dict) and explain.get("text_rows"):
        for text in explain["text_rows"]:
            lines.append(f"EXPLAIN：{redact(text)}")
    else:
        reason = ev.get("explain_error") or "不可得"
        lines.append(f"EXPLAIN：{redact(str(reason))}")

    for table_ev in ev.get("table_evidence") or []:
        table = table_ev.get("table", "?")
        ddl = table_ev.get("ddl")
        if ddl:
            lines.append(f"SHOW CREATE TABLE {table}（已脱敏，截断）："
                         + redact(str(ddl))[:1500])
        else:
            lines.append(f"SHOW CREATE TABLE {table}：{table_ev.get('ddl_error', '不可得')}")
        indexes = table_ev.get("indexes")
        if indexes:
            idx_text = "、".join(
                f"{item.get('name')}({item.get('columns')})"
                + ("[唯一]" if item.get("unique") else "")
                for item in indexes if item.get("name")
            )
            lines.append(f"SHOW INDEX {table}：{idx_text or '无索引'}")
        else:
            lines.append(f"SHOW INDEX {table}：{table_ev.get('indexes_error', '不可得')}")
        scale = table_ev.get("scale")
        if scale:
            lines.append(f"数据规模 {table}（估算）：{json.dumps(scale, ensure_ascii=False, default=str)}")
        else:
            lines.append(f"数据规模 {table}：{table_ev.get('scale_error', '不可得')}")

    for err in ev.get("errors") or []:
        lines.append(f"证据缺口：{redact(str(err))}")
    return "\n".join(lines)


def build_diagnosis_prompt(
    context: dict[str, Any],
    entries: list[dict[str, Any]],
    evidence: dict[str, dict[str, Any]],
) -> str:
    """组诊断提示词（提示词文档附录 A 的实现形态）。

    ``context`` 只放口径与告警元数据（数据库类型 / 告警值 / 阈值），**不放**
    主机地址、项目名等可定位信息；语句与证据文本逐行脱敏。
    """
    schema_example = (
        '[{"digest":"...","attribution":["标签"],'
        '"evidence":["证据摘要"],'
        '"explain_findings":[{"aspect":"访问类型/索引命中/扫描量/排序与临时表/成本",'
        '"finding":"...","evidence":"EXPLAIN 字段或不可得"}],'
        '"data_scale":{"rows_estimate":null,"data_mb":null,"comment":"规模结论，标注估算；不可得则整体 null"},'
        '"suggestions":[{"category":"索引","action":"...","expected_gain":"...",'
        '"risk":"...","verify":"EXPLAIN ..."}],'
        '"priority":1,'
        '"disclaimer":"基于只读快照与代查证据推断，仅供参考；系统未执行任何变更"}]'
    )
    header = (
        "你是资深 MySQL / Doris 性能诊断专家。请基于巡检系统代查的只读证据，"
        "对本次慢 SQL 告警命中的语句逐条给出优化建议。\n"
        "【硬约束】\n"
        "1. 你不持有任何数据库连接与凭据：输入中的执行计划、表结构、索引、规模统计，"
        "全部由巡检系统以只读方式代查并已脱敏。验证方法只能写给运维人工执行。\n"
        "2. 只做只读视角诊断：建议限于索引 / SQL 改写 / 表结构分区 / 配置架构 / 业务侧五类；"
        "禁止建议任何写库、改配置落地动作；验证方法只允许 EXPLAIN / SHOW / "
        "information_schema 只读查询。\n"
        "3. 证据里写「不可得」的字段：直接承认不可得并说明该缺失对结论置信度的影响，"
        "禁止编造执行计划输出、行数或索引定义。\n"
        "4. 口径：MySQL 明细来自 performance_schema（分析窗口内仍在执行的慢 SQL，"
        "存留行的次数/平均/最慢为实例启动以来累计，按平均耗时降序）、Doris 来自 "
        "audit_log 分析窗口（自然日对齐，按最慢一次），两者不横比。表行数与体量来自 "
        "information_schema，是估算值（偏差可达数十个百分点），所有引用必须标「估算」。\n"
        "5. 告警条数受 TopN 上限约束（打满上限），不代表实例慢 SQL 总数；"
        "严重度判断不得基于条数打满。\n"
        "6. 输出只返回 JSON 数组，不要 Markdown 代码块；每个元素对应输入的一条 "
        "digest，schema 严格如下：\n"
        f"{schema_example}\n"
        "分类 category 只能是以下五类之一："
        + "、".join(f"「{c}」" for c in CATEGORIES) + "。\n"
    )
    alert_meta = (
        f"【告警上下文】数据库类型={context.get('instance_kind', 'mysql')}；"
        f"告警指标=slow_sql_count（本轮 TopN 明细条数）；"
        f"当前值={context.get('alert_value')}；阈值={context.get('alert_threshold')}。\n"
    )
    body_lines = []
    for entry in entries:
        digest = entry.get("sql_template") or ""
        if not digest:
            continue
        body_lines.append(
            "【慢 SQL 证据】\n"
            + _evidence_lines(digest, entry, evidence.get(digest) or {})
        )
    return header + alert_meta + "\n\n".join(body_lines)


def validate_diagnosis(raw: str, expected_digests: set[str]) -> list[dict[str, Any]]:
    """校验模型输出：JSON 数组、digest 归属、五分类闭集、字段截断。

    校验失败抛 ``LlmError``；调用方降级为不可得文案，**绝不渲染未校验内容**。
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

        attribution = [str(tag)[:80] for tag in item.get("attribution") or []
                       if str(tag).strip()][:8]
        evidence_lines = [str(line)[:500] for line in item.get("evidence") or []
                          if str(line).strip()][:10]

        findings = []
        for finding in item.get("explain_findings") or []:
            if isinstance(finding, dict):
                findings.append({
                    "aspect": str(finding.get("aspect") or "")[:80],
                    "finding": str(finding.get("finding") or "")[:500],
                    "evidence": str(finding.get("evidence") or "")[:300],
                })
        findings = findings[:6]

        scale = item.get("data_scale")
        if scale is not None and not isinstance(scale, dict):
            scale = None

        clean_sugg = []
        for sug in item.get("suggestions") or []:
            if not isinstance(sug, dict):
                raise LlmError("suggestions 元素不是对象")
            category = sug.get("category")
            if category not in CATEGORIES:
                raise LlmError(f"建议分类非法：{category!r}")
            clean_sugg.append({
                "category": category,
                "action": str(sug.get("action") or "")[:2000],
                "expected_gain": str(sug.get("expected_gain") or "")[:500],
                "risk": str(sug.get("risk") or "")[:500],
                "verify": str(sug.get("verify") or "")[:500],
            })
        clean_sugg = clean_sugg[:8]

        try:
            priority = int(item.get("priority") or 0)
        except (TypeError, ValueError):
            priority = 0

        out.append({
            "digest": digest,
            "attribution": attribution,
            "evidence": evidence_lines,
            "explain_findings": findings,
            "data_scale": scale,
            "suggestions": clean_sugg,
            "priority": priority,
            "disclaimer": str(item.get("disclaimer") or _DISCLAIMER)[:500],
        })
    if not out:
        raise LlmError("模型输出为空数组")
    return out
