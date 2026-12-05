# iims_server/llm/generator.py
"""C 形态编排：巡检轮次 → 取慢 SQL → 脱敏 → 调模型 → 校验 → 幂等落库。

由 executor 的守护线程调用（fire-and-forget）。**任何失败都返回结构化结果、不外抛**，
由调用方记日志即可；巡检 `verdict` 在本函数运行前已确定，绝不受影响。

输入只来自 `item_result.detail_json`（已落库的查询结果文本），不连业务库、不读凭据。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..dao import ai_advice as advice_dao
from ..dao import item_results as results_dao
from .client import LlmError, generate_advice, redact
from .config import (
    PROMPT_VERSION,
    ai_advice_enabled,
    ai_advice_top_n,
)

logger = logging.getLogger(__name__)

__all__ = ["GenerationOutcome", "generate_for_run"]


@dataclass
class GenerationOutcome:
    """一次生成的结构化结果（便于单测断言，不依赖日志）。"""

    run_id: int
    project: str
    generated: int = 0
    cached: int = 0
    skipped: int = 0
    failed: int = 0
    reason: str = ""
    entries: list[dict[str, Any]] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "project": self.project,
            "generated": self.generated,
            "cached": self.cached,
            "skipped": self.skipped,
            "failed": self.failed,
            "reason": self.reason,
        }


def _input_hash(digest: str, fields: dict[str, Any]) -> str:
    """输入摘要：digest + 参与诊断的字段；任一变化即重算（缓存键的语义核心）。

    ``instance_id`` / ``schema`` / ``kind`` 必须进哈希：同一条 SQL 模板与指标，在不同
    数据库实例或不同库上，索引与执行计划不同，建议也不同。若只按 digest + 指标做键，
    后采集的实例会命中前一个实例的缓存（跨实例串味）。哈希本身携带实例维度后，
    ``get_cached`` 无需加参数、表 UNIQUE 也无需改——缓存键的隔离语义收敛在这一处。
    """
    payload = json.dumps(
        {
            "instance_id": fields.get("instance_id") or "",
            "schema": fields.get("schema") or "",
            "kind": fields.get("kind") or "",
            "digest": digest,
            "max_ms": fields.get("max_ms"),
            "avg_ms": fields.get("avg_ms"),
            "count": fields.get("count"),
            "rows_examined": fields.get("rows_examined"),
            "rows_sent": fields.get("rows_sent"),
            "sql": fields.get("sql_template"),
            "prompt": PROMPT_VERSION,
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _line_of(entry: dict[str, Any], digest: str) -> tuple[str, str]:
    """一条慢 SQL → (脱敏文本行, 数据库类型提示)。"""
    kind = entry.get("kind") or "unknown"
    parts = [
        f"digest={digest}",
        f"kind={kind}",
        f"schema={redact(str(entry.get('schema') or ''))}",
        f"count={entry.get('count', 0)}",
        f"avg_ms={entry.get('avg_ms', 0)}",
        f"max_ms={entry.get('max_ms', 0)}",
        f"rows_examined={entry.get('rows_examined', 0)}",
        f"rows_sent={entry.get('rows_sent', 0)}",
        f"sql={redact(str(entry.get('sql_template') or ''))}",
    ]
    for key in ("no_index_used", "select_scan", "sort_rows", "tmp_disk_tables"):
        value = entry.get(key)
        parts.append(f"{key}={'不可得' if value is None else value}")
    return " ".join(parts), kind


def generate_for_run(
    run_id: int,
    project_slug: str,
    conn: sqlite3.Connection,
    *,
    enabled: bool | None = None,
) -> GenerationOutcome:
    """为一轮巡检的所有慢 SQL 生成 AI 建议。

    `enabled` 可显式覆盖配置（测试用）；provider 配置按调用时经
    `llm_settings.resolve_config`（页面优先、env 兜底，一次生成只装配一遍），HTTP 出口走
    `llm_gateway.chat`。测试 monkeypatch `llm_gateway._TRANSPORT` 即可离线。

    失败策略（单向降级）：
    - 未启用 / 未配置 → 直接返回 skipped，零出网；
    - 单条模型调用失败 → 该条 failed，其余继续；全部失败也不抛异常；
    - 任何异常 → 收进 outcome.reason，绝不影响调用方（巡检线程）。
    """
    out = GenerationOutcome(run_id=run_id, project=project_slug)
    on = ai_advice_enabled() if enabled is None else enabled
    if not on:
        out.reason = "AI 建议未启用（IIMS_AI_ADVICE_ENABLED=0），仅规则化归因"
        out.skipped = 1
        return out
    # provider 配置走唯一装配点（页面优先、env 兜底）；conn 由 executor worker 自开。
    from .. import llm_settings

    effective = llm_settings.resolve_config(conn, project_slug)
    cfg = effective.config
    if cfg is None:
        out.reason = f"{effective.reason}，仅规则化归因"
        out.skipped = 1
        return out

    try:
        rows = results_dao.list_for_run(run_id, conn=conn)
        targets: list[tuple[str, str, dict[str, Any]]] = []  # (digest, kind, entry)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            inst = detail.get("instance") or {}
            instance_id = inst.get("id") or ""
            kind = inst.get("kind") or "mysql"
            for entry in (detail.get("slow_queries") or [])[:ai_advice_top_n()]:
                digest = entry.get("sql_template") or ""
                if not digest:
                    continue
                merged = dict(entry)
                merged["schema"] = entry.get("schema") or ""
                merged["kind"] = kind
                merged["instance_id"] = instance_id
                targets.append((digest, kind, merged))

        out.entries = []
        lines: list[str] = []
        hashes: dict[str, str] = {}
        digests: set[str] = set()
        for digest, _kind, entry in targets:
            h = _input_hash(digest, entry)
            cached = advice_dao.get_cached(project_slug, digest, h, conn=conn)
            if cached is not None and cached.get("status") == "ok":
                out.cached += 1
                out.entries.append({"digest": digest, **cached})
                continue
            line, _kind_hint = _line_of(entry, digest)  # kind 已内联在文本行里
            lines.append(line)
            hashes[digest] = h
            digests.add(digest)

        if lines:
            try:
                advice_list = generate_advice(
                    lines,
                    expected_digests=digests,
                    kind_hint="混合（见每行 kind）",
                    cfg=cfg,
                )
                by_digest = {a["digest"]: a for a in advice_list}
                stamp = datetime.now().isoformat(timespec="seconds")
                for digest, kind, entry in targets:
                    if digest not in hashes:
                        continue  # 已命中缓存
                    advice = by_digest.get(digest)
                    if advice is None:
                        out.failed += 1
                        continue
                    advice["disclaimer"] = advice.get("disclaimer") or (
                        "基于只读快照推断，仅供参考；实施前请结合业务与执行计划评估，系统未执行任何变更"
                    )
                    advice_dao.save_advice(
                        project_slug,
                        run_id=run_id,
                        instance_id=entry.get("instance_id") or "",
                        sql_digest=digest,
                        input_hash=hashes[digest],
                        advice=[advice],
                        model=cfg.model or "unknown",
                        prompt_version=PROMPT_VERSION,
                        status="ok",
                        created_at=stamp,
                        conn=conn,
                    )
                    out.generated += 1
                    out.entries.append({"digest": digest, "advice": [advice], "model": cfg.model})
            except LlmError as exc:
                # 整批失败：留痕 reason 并记 failed 条数，绝不外抛
                out.failed = len(hashes)
                out.reason = f"AI 生成失败（降级为规则化建议）：{exc}"
                logger.warning("AI 建议生成失败（不影响巡检结论）：run_id=%s project=%s reason=%s", run_id, project_slug, out.reason)
        return out
    except Exception as exc:  # noqa: BLE001 — 兜底：任何异常都收敛，不影响巡检线程
        out.reason = f"AI 建议编排异常（降级为规则化建议）：{type(exc).__name__}"
        logger.warning("AI 建议编排异常（不影响巡检结论）：run_id=%s project=%s", run_id, project_slug, exc_info=True)
        return out
