# iims_server/ai_advisor.py
"""AI 解读编排层（2026-11-19 规划稿 S1/S2）：装配上下文 → 脱敏 → 调 gateway → 落缓存。

**三条承重口径**（[`docs/_archive/2026-12-21-process/plans/2026-11-18-llm-aiops-planning.md`] §4/§5）：

1. **AI 只做解读层**：输入是已判定的结构化事实（verdict / 阈值 / 历史轮次），输出是
   中文解读文本——绝不参与 verdict / 阈值判定，产物只进 `ai_interpretation` 缓存表
   与展示区块，**绝不**写回巡检/告警/待办的任何判定字段。
2. **单向降级**（照 `timeseries.collect_and_store_timeseries` 模板，函数内全兜底）：
   未配置 → S1 返回 ``None``（报告区块整段不出现）/ S2 返回 unavailable 载荷；
   gateway 失败 → 写 ``status='unavailable'`` 行（中文原因，页面/报告如实展示）；
   本模块自身异常 → 只记日志。任何失败都不影响巡检/告警/待办主链路。
3. **出网必脱敏**：上下文先过 `llm_redact`（默认 ``public`` 保守档），产物再落库；
   别名映射只留在本次调用的内存里。

缓存：S1 每个轮次一行（``ref_key="run:<id>"``，当轮装配一次）；S2 同键 24h 新鲜度
内直接返回缓存行（ok 与 unavailable 同样生效——生成失败也不刷模型接口）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timedelta

from iims_server.core.host_thresholds import (
    KIND_BAD,
    KIND_UNKNOWN,
    KIND_WATCH,
    host_verdict,
)

from . import llm_gateway, llm_redact, llm_settings
from .dao import ai_interpretation as ai_dao
from .dao import alert_records as records_dao
from .dao import ops_todo as todos_dao
from .dao.alert_rules import DEFAULT_THRESHOLDS, METRIC_LABELS
from .dao.ops_todo import SOURCE_KIND_LABELS
from .dao.scope import Scope, internal_scope
from .models import now_text, parse_text

__all__ = [
    "CACHE_FRESH_HOURS",
    "generate_run_summary",
    "interpret_alert",
    "interpret_todo",
]

_logger = logging.getLogger(__name__)

#: S2 同键缓存新鲜度（规划稿 D6：页面点按 + 24h 缓存，控成本与刷接口）。
CACHE_FRESH_HOURS = 24

#: 上下文条目上限：异常清单截断进 prompt（防长尾项目把 token 打爆），截断本身写进数据。
_MAX_ITEMS = 10

#: 系统提示词：解读层的边界全部写在这里（只基于数据 / 不编造 / 不给自动执行指令）。
_SYSTEM_PROMPT = (
    "你是智能巡检系统 IIMS 的运维解读助手，会收到一段结构化巡检数据（JSON）。"
    "规则：1) 只基于给定数据解读，绝不编造未出现的数据、数值或原因；"
    "2) 只给人工处置建议，绝不给出自动化执行指令；"
    "3) 简体中文，面向运维人员，简明分点；"
    "4) 输出纯文本，不用 Markdown 标记、不加标题与寒暄。"
)

_RUN_SUMMARY_INSTRUCTION = (
    "请为这轮巡检结果写一份不超过 200 字的管理层摘要：先一句总体结论，"
    "再点出最需要注意的对象与建议的人工动作；全部正常时简述整体健康度与趋势。"
)

_INTERPRET_INSTRUCTION = (
    "请解读这条运维记录：先说明可能的原因（只基于给定数据与同对象历史），"
    "再给出不超过 3 条人工处置建议，总长不超过 300 字。"
)


def _cert_warn_days() -> int | None:
    """证书预警黄线（AGENTS §4 第 4 条唯一来源 ``DEFAULT_THRESHOLDS``），缺档跳过。"""
    try:
        value = DEFAULT_THRESHOLDS["cert_days_left"]["warning"]
        return int(value)
    except (KeyError, TypeError, ValueError):
        return None


def _verdict_counts(checks) -> dict[str, int]:
    counts = {"total": len(checks), "ok": 0, "fail": 0, "warn": 0}
    for check in checks:
        verdict = getattr(check, "verdict", "")
        if verdict == "fail":
            counts["fail"] += 1
        # HTTP 的预警是 `warning` 布尔；DB 的预警是 `warnings` 列表（口径同 `_db_notes`）
        elif getattr(check, "warning", False) or bool(getattr(check, "warnings", None)):
            counts["warn"] += 1
        else:
            counts["ok"] += 1
    return counts


def _cluster_counts(results) -> dict[str, int]:
    items = [(name, check) for name, check, _raw in results or []]
    counts = {"total": len(items), "ok": 0, "fail": 0, "attention": 0, "warning": 0}
    for _name, check in items:
        verdict = getattr(check, "verdict", "")
        severity = getattr(check, "severity", "") or ""
        if verdict == "fail":
            counts["fail"] += 1
        elif severity == "critical":
            counts["attention"] += 1
        elif severity == "warning":
            counts["warning"] += 1
        else:
            counts["ok"] += 1
    return counts


def _run_summary_context(
    *,
    result,
    hosts: dict | None,
    flink_results,
    rocketmq_results,
    k8s_results,
    trend_history: list | None,
) -> dict:
    """S1 上下文（**原始**，未经脱敏）：结构化事实 + 截断后的异常清单。"""
    http_checks = list(getattr(result.http, "checks", None) or [])
    db_checks = list(getattr(result.db, "checks", None) or [])
    fail_items: list[dict] = []
    warn_items: list[dict] = []
    cert_warnings: list[dict] = []
    cert_days = _cert_warn_days()

    for check in http_checks:
        name = getattr(getattr(check, "target", None), "name", "") or ""
        messages = [str(m) for m in (getattr(check, "messages", None) or [])][:3]
        if getattr(check, "verdict", "") == "fail" and len(fail_items) < _MAX_ITEMS:
            fail_items.append({"kind": "应用巡检", "name": name, "messages": messages})
        elif getattr(check, "warning", False) and len(warn_items) < _MAX_ITEMS:
            warn_items.append({"kind": "应用巡检", "name": name, "messages": messages})
        days_left = getattr(check, "cert_days_left", None)
        if (
            cert_days is not None
            and isinstance(days_left, (int, float))
            and days_left <= cert_days
        ):
            cert_warnings.append({
                "name": name,
                "days_left": days_left,
                "expired": bool(getattr(check, "cert_expired", False)),
            })
    for check in db_checks:
        name = getattr(getattr(check, "instance", None), "name", "") or ""
        messages = [str(m) for m in (getattr(check, "messages", None) or [])][:3]
        warnings = [str(w) for w in (getattr(check, "warnings", None) or [])][:3]
        if getattr(check, "verdict", "") == "fail" and len(fail_items) < _MAX_ITEMS:
            fail_items.append({"kind": "数据库巡检", "name": name, "messages": messages})
        elif warnings and len(warn_items) < _MAX_ITEMS:
            warn_items.append({"kind": "数据库巡检", "name": name, "warnings": warnings})

    host_list = list((hosts or {}).get("hosts") or [])
    host_attention: list[dict] = []
    for host in host_list:
        verdict = host_verdict(host.get("summary") or {})
        if verdict.kind in (KIND_BAD, KIND_WATCH, KIND_UNKNOWN) and len(host_attention) < _MAX_ITEMS:
            host_attention.append({
                "ip": host.get("ip") or "",
                "state": verdict.kind,
                "summary": dict(host.get("summary") or {}),
            })

    cluster_attention: list[dict] = []
    for kind_label, results in (
        ("Flink 链路", flink_results),
        ("RocketMQ 集群", rocketmq_results),
        ("K8s 集群", k8s_results),
    ):
        for name, check, _raw in results or []:
            verdict = getattr(check, "verdict", "")
            severity = getattr(check, "severity", "") or ""
            if verdict != "fail" and severity not in ("critical", "warning"):
                continue
            if len(cluster_attention) < _MAX_ITEMS:
                cluster_attention.append({
                    "kind": kind_label,
                    "name": str(name),
                    "verdict": verdict,
                    "severity": severity,
                    "metrics": dict(getattr(check, "metrics", None) or {}),
                })

    # 整轮 verdict 口径沿用 executor 的既有判定（:387-391：各分区 fail 数求和；
    # 主机不进整轮 verdict），这里只复述给模型，绝不新造第二份口径。
    http_counts = _verdict_counts(http_checks)
    db_counts = _verdict_counts(db_checks)
    flink_counts = _cluster_counts(flink_results)
    rocketmq_counts = _cluster_counts(rocketmq_results)
    k8s_counts = _cluster_counts(k8s_results)
    verdict = "fail" if (
        http_counts["fail"] + db_counts["fail"]
        + flink_counts["fail"] + rocketmq_counts["fail"] + k8s_counts["fail"]
    ) else "ok"

    context: dict = {
        "verdict": verdict,
        "stopped": bool(getattr(result.http, "stopped", False)),
        "counts": {
            "应用巡检": http_counts,
            "数据库巡检": db_counts,
            "主机巡检": {
                "total": (hosts or {}).get("total", 0),
                "ok": (hosts or {}).get("ok", 0),
                "warn": (hosts or {}).get("warn", 0),
                "unseen": (hosts or {}).get("unseen", 0),
            },
            "Flink 链路": flink_counts,
            "RocketMQ 集群": rocketmq_counts,
            "K8s 集群": k8s_counts,
        },
    }
    if fail_items:
        context["fail_items"] = fail_items
        if len(fail_items) >= _MAX_ITEMS:
            context["fail_items_truncated"] = True
    if warn_items:
        context["warn_items"] = warn_items
    if host_attention:
        context["host_attention"] = host_attention
    if cluster_attention:
        context["cluster_attention"] = cluster_attention
    if cert_warnings:
        context["cert_warnings"] = cert_warnings[:_MAX_ITEMS]
    if trend_history:
        # 上一轮统计（最新在最前）：给模型"变好还是变坏"的参照，不造第二份对比口径。
        context["previous_run"] = dict(trend_history[0])
    return context


def _fresh_cached(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    kind: str,
    ref_key: str,
    *,
    now: datetime | None,
) -> dict | None:
    """24h 内的同键缓存行 → 载荷；过期 / 无行 → ``None``（重新生成）。"""
    row = ai_dao.latest_for_key(scope, conn, project_id, kind=kind, ref_key=ref_key)
    if row is None:
        return None
    created = parse_text(row["created_at"])
    if created is None:
        return None
    moment = now or datetime.now().astimezone()
    if moment - created > timedelta(hours=CACHE_FRESH_HOURS):
        return None
    return _payload_from_row(row, cached=True)


def _payload_from_row(row: sqlite3.Row, *, cached: bool) -> dict:
    return {
        "ok": True,
        "cached": cached,
        "status": row["status"],
        "content": row["content"],
        "reason": row["reason"],
        "model": row["model"],
        "generated_at": row["created_at"],
    }


def _generate_and_save(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    kind: str,
    ref_key: str,
    context: dict,
    instruction: str,
    cfg: llm_gateway.LlmConfig,
    now: datetime | None,
    chat_impl,
) -> dict:
    """装配后的公共路径：脱敏 → 调模型 → 落缓存行 → 返回展示载荷。"""
    redacted, _aliases = llm_redact.redact(context, profile=cfg.profile)
    user_prompt = (
        f"{instruction}\n数据（JSON）：\n{json.dumps(redacted, ensure_ascii=False)}"
    )
    chat = chat_impl or llm_gateway.chat
    text, reason = chat(_SYSTEM_PROMPT, user_prompt, config_override=cfg)
    created_at = now_text(now)
    if reason is not None:
        ai_dao.save(
            scope, conn, project_id, kind=kind, ref_key=ref_key,
            status="unavailable", reason=reason, model=cfg.model,
            created_at=created_at,
        )
        return {
            "ok": True, "cached": False, "status": "unavailable",
            "content": "", "reason": reason, "model": cfg.model,
            "generated_at": created_at,
        }
    ai_dao.save(
        scope, conn, project_id, kind=kind, ref_key=ref_key,
        status="ok", content=text, model=cfg.model, created_at=created_at,
    )
    return {
        "ok": True, "cached": False, "status": "ok",
        "content": text, "reason": "", "model": cfg.model,
        "generated_at": created_at,
    }


def _unavailable_payload(reason: str, *, model: str = "") -> dict:
    return {
        "ok": True, "cached": False, "status": "unavailable",
        "content": "", "reason": reason, "model": model,
        "generated_at": now_text(),
    }


def generate_run_summary(
    slug: str,
    run_id: int,
    *,
    result,
    hosts: dict | None,
    flink_results=None,
    rocketmq_results=None,
    k8s_results=None,
    trend_history: list | None = None,
    conn: sqlite3.Connection,
    now: datetime | None = None,
    _chat=None,
) -> dict | None:
    """S1：为本轮巡检生成管理层摘要（executor worker 收尾调用，写报告**之前**）。

    返回值直接喂 `core.report.render_html` 的 ``ai_summary`` 参数：

    - **未配置 → ``None``**（零网络、区块整段不出现、输出与旧版逐字节一致）；
    - 成功 / gateway 失败 → 载荷 dict（unavailable 带中文原因），同时落缓存行
      （``ref_key="run:<run_id>"``，重建路径 `/runs/<id>/report` 从这里还原区块）；
    - 本模块自身异常 → 只记日志返回 ``None``（单向降级，绝不拖垮巡检）。
    """
    try:
        cfg = llm_settings.resolve_config(conn, slug).config
        if cfg is None:
            return None
        context = _run_summary_context(
            result=result, hosts=hosts,
            flink_results=flink_results, rocketmq_results=rocketmq_results,
            k8s_results=k8s_results, trend_history=trend_history,
        )
        return _generate_and_save(
            internal_scope(), conn, slug,
            kind=ai_dao.RUN_SUMMARY, ref_key=f"run:{run_id}",
            context=context, instruction=_RUN_SUMMARY_INSTRUCTION,
            cfg=cfg, now=now, chat_impl=_chat,
        )
    except Exception:  # noqa: BLE001 —— AI 摘要绝不拖垮巡检（单向降级）
        _logger.exception(
            "AI 摘要生成失败（不影响巡检结果）：项目=%s 轮次=%s", slug, run_id
        )
        return None


def interpret_alert(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
    *,
    now: datetime | None = None,
    _chat=None,
) -> dict | None:
    """S2：告警详情的「AI 解读」（页面点按触发；24h 同键缓存）。"""
    record = records_dao.get_by_id(scope, conn, project_id, alert_id)
    if record is None:
        return None
    ref_key = f"alert:{alert_id}"
    cached = _fresh_cached(scope, conn, project_id, "alert", ref_key, now=now)
    if cached is not None:
        return cached
    effective = llm_settings.resolve_config(conn, project_id)
    if effective.config is None:
        return _unavailable_payload(effective.reason)
    cfg = effective.config
    history = records_dao.list_same_key(
        scope, conn, project_id,
        ip=record.ip, metric=record.metric, exclude_id=alert_id, limit=5,
    )
    context = {
        "alert": {
            "ip": record.ip,
            "metric": record.metric,
            "metric_label": METRIC_LABELS.get(record.metric, record.metric),
            "value": record.value,
            "threshold": record.threshold,
            "level": record.level,
            "status": record.status,
            "triggered_at": record.triggered_at,
        },
        "same_object_history": [
            {
                "triggered_at": item.triggered_at,
                "value": item.value,
                "threshold": item.threshold,
                "level": item.level,
                "status": item.status,
            }
            for item in history
        ],
    }
    return _generate_and_save(
        scope, conn, project_id,
        kind="alert", ref_key=ref_key,
        context=context, instruction=_INTERPRET_INSTRUCTION,
        cfg=cfg, now=now, chat_impl=_chat,
    )


def interpret_todo(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    todo_id: int,
    *,
    now: datetime | None = None,
    _chat=None,
) -> dict | None:
    """S2：待办的「AI 解读」（列表行内展开触发；24h 同键缓存）。

    同键 resolved 行的 ``resolve_note`` 是「这个问题当时实际怎么处理的」的直接语料
    （规划稿 §0.5 的独家管道雏形）。
    """
    row = todos_dao.get(scope, conn, project_id, todo_id)
    if row is None:
        return None
    ref_key = f"todo:{todo_id}"
    cached = _fresh_cached(scope, conn, project_id, "ops_todo", ref_key, now=now)
    if cached is not None:
        return cached
    effective = llm_settings.resolve_config(conn, project_id)
    if effective.config is None:
        return _unavailable_payload(effective.reason)
    cfg = effective.config
    history = todos_dao.list_same_key(
        scope, conn, project_id,
        source_kind=row["source_kind"], source_key=row["source_key"],
        exclude_id=todo_id, limit=5,
    )
    context = {
        "todo": {
            "kind": SOURCE_KIND_LABELS.get(row["source_kind"], row["source_kind"]),
            "object": row["source_key"],
            "title": row["title"],
            "detail": row["detail"],
            "status": row["status"],
            "first_seen_at": row["first_seen_at"],
            "last_seen_at": row["last_seen_at"],
        },
        "same_object_history": [
            {
                "status": item["status"],
                "resolved_at": item["resolved_at"],
                "resolve_note": item["resolve_note"],
            }
            for item in history
            if item["status"] == "resolved"
        ],
    }
    return _generate_and_save(
        scope, conn, project_id,
        kind="ops_todo", ref_key=ref_key,
        context=context, instruction=_INTERPRET_INSTRUCTION,
        cfg=cfg, now=now, chat_impl=_chat,
    )
