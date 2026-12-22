# iims_server/web/routes_ai.py
"""AI 解读 JSON 端点（2026-11-19 规划稿 S2）：告警 / 待办的「AI 解读」生成与缓存。

2026-11-22 追加：慢 SQL 告警的「AI 深度诊断」端点（告警慢 SQL 增强提示词 §5.3）——
系统侧只读代查证据（`slow_sql_diagnostics`，模型不连库）后交大模型，产出带证据的
语句级优化建议，幂等缓存进 `ai_slow_sql_diagnosis`（0037）。与既有「AI 解读」的
分工：解读 = 告警元数据（值/阈值/对象）的文字解读；诊断 = 语句级证据建议。

RBAC：触发与查看走 ``VIEW_REPORTS``——解读是巡检结果的衍生视图，viewer（管理层）
正是主要受众；成本由两道闸控制：**默认未配置**（``IIMS_LLM_BASE_URL`` 空 = 全站 AI
关闭，诊断端点此时零连库、零出网）+ **24h 同键缓存**（`ai_advisor.CACHE_FRESH_HOURS`，
ok 与 unavailable 行同样生效，失败也不刷模型接口）/ 诊断的证据级幂等键。D6 拍板：
解读**不进**通知链路；诊断同款（AI 产物不进通知）。

CSRF：写路由一律调 ``check_csrf``（AGENTS.md §3），令牌 ``X-CSRF-Token`` 头优先、
body 字段兜底（routes_alerts 的 `_csrf_from` 同款）。页面用 fetch JSON 调用。

不写审计：本端点不改任何业务状态，只往缓存表追加行——
审计红线（"带 project_id 的**状态变更**必须凑齐 user_id + ip"）不适用于纯缓存写入。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from iims_server.core.db_models import DbInstance as CoreDbInstance

from .. import (
    ai_advisor,
    rbac,
    secretstore,
    slow_sql_diagnostics,
)
from .. import llm_gateway, llm_settings
from ..dao import alert_snapshots as snapshots_dao
from ..dao import ai_diagnosis as diagnosis_dao
from ..dao import alert_records as records_dao
from ..dao import instances as instances_dao
from ..dao.scope import Scope
from ..llm import diagnosis
from ..llm.client import LlmError
from ..llm.diagnosis import DIAGNOSIS_SYSTEM_PROMPT
from ..models import as_core_instance
from . import deps

__all__ = ["router"]

_logger = logging.getLogger(__name__)

router = APIRouter()

_REQUIRE_VIEW = [Depends(deps.require_project(rbac.Capability.VIEW_REPORTS))]

#: 可解读对象闭集合（超出即折叠为中文原因，不是静默忽略）。
_KINDS = ("alert", "ops_todo")


class InterpretBody(BaseModel):
    """POST /ai/interpret 的请求体。"""

    kind: str
    ref_id: int
    csrf_token: str = ""


def _csrf_from(request: Request, body: InterpretBody) -> str:
    """``X-CSRF-Token`` 头优先，body 字段兜底；两者都缺 → 400。"""
    header_token = request.headers.get("X-CSRF-Token") or ""
    if header_token:
        return header_token
    if not body.csrf_token:
        raise HTTPException(
            status_code=400,
            detail="缺少 CSRF 令牌（X-CSRF-Token 头或 body.csrf_token）",
        )
    return body.csrf_token


@router.post("/projects/{project_id}/ai/interpret", dependencies=_REQUIRE_VIEW)
def ai_interpret(
    request: Request,
    project_id: str,
    body: InterpretBody,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict:
    """生成（或返回 24h 缓存的）一条告警 / 待办解读。**绝不满 500**：异常折成 JSON。"""
    deps.check_csrf(request, _csrf_from(request, body))
    if body.kind not in _KINDS:
        return {
            "ok": False,
            "reason": f"未知的解读对象类型（合法值 {'/'.join(_KINDS)}）",
        }
    try:
        if body.kind == "alert":
            payload = ai_advisor.interpret_alert(scope, conn, project_id, body.ref_id)
        else:
            payload = ai_advisor.interpret_todo(scope, conn, project_id, body.ref_id)
    except Exception:  # noqa: BLE001 —— 页面文化：异常折成中文，不 500
        _logger.exception(
            "AI 解读过程出错：项目=%s kind=%s ref=%s", project_id, body.kind, body.ref_id
        )
        return {"ok": False, "reason": "AI 解读过程出错，请稍后重试"}
    if payload is None:
        return {"ok": False, "reason": "对象不存在或已被清理，无法解读"}
    return payload


# —— 慢 SQL 告警「AI 深度诊断」（2026-11-22，docs/_archive/2026-12-21-process/prompts/2026-11-22-slow-sql-alert-diagnosis-prompt.md §5.3）——


def _unavailable(reason: str, *, model: str = "") -> dict:
    """诊断不可得的结构化返回（页面折成中文文案，绝不 500）。"""
    payload: dict = {"ok": True, "cached": False, "status": "unavailable", "reason": reason}
    if model:
        payload["model"] = model
    return payload


def _parse_host_port(ip: str) -> tuple[str, int | None]:
    """解析告警对象标识 ``host:port``（兼容 IPv6 的 ``[::1]:3306`` 形态）。"""
    text = (ip or "").strip()
    if text.startswith("[") and "]:" in text:
        host, _, port = text[1:].partition("]:")
        try:
            return host, int(port)
        except ValueError:
            return host, None
    if ":" in text:
        host, _, port = text.rpartition(":")
        try:
            return host, int(port)
        except ValueError:
            return text, None
    return text, None


def _resolve_instance(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
) -> tuple[object | None, str]:
    """把 ``host:port`` 回查成项目的实例行（``db_instance`` 是唯一权威）。

    找不到 / 不是 MySQL-Doris / 标识解析失败都返回 ``(None, 中文原因)``——
    跨项目的实例本来就不在 scope 内，天然找不到（没有存在性 oracle）。
    """
    host, port = _parse_host_port(ip)
    if not host or port is None:
        return None, f"告警对象标识无法解析为 host:port：{ip or '（空）'}"
    for row in instances_dao.list_for_project(scope, conn, project_id):
        if row.host == host and int(row.port) == port:
            if row.kind not in ("mysql", "doris"):
                return None, "该实例不是 MySQL / Doris，没有慢 SQL 诊断"
            return row, ""
    return None, "未找到告警对象对应的数据库实例（host:port 不在当前项目实例清单中）"


def _core_instance_of(row, project_id: str) -> CoreDbInstance | None:
    """解密口令折成 core 模型（照 routes_db_tools._core_instance 口径，明文只在内存用一次）。"""
    key = secretstore.load_master_key()
    if key is None:
        return None
    return as_core_instance(
        row,
        secretstore.decrypt_secret(row.password_enc, key, record_id=row.id,
                                   project_id=project_id),
    )


@router.post(
    "/projects/{project_id}/alerts/{alert_id}/slow-sql-diagnosis",
    dependencies=_REQUIRE_VIEW,
)
def alert_slow_sql_diagnosis(
    request: Request,
    project_id: str,
    alert_id: int,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict:
    """慢 SQL 告警的 AI 深度诊断（详情页点按触发；幂等缓存，失败降级）。

    流程（提示词 §5.3）：告警记录 → 明细快照 → LLM 配置闸门（未配置**零连库**）
    → 实例解析 + 凭据解密（明文只在内存用一次）→ 只读代查证据 → 组包（脱敏）
    → `llm_gateway.chat` → schema 校验 → 逐 digest 幂等缓存 → 返回。
    任何失败折成 ``status=unavailable`` 的中文原因，不影响告警状态与巡检结论。
    """
    deps.check_csrf(request, request.headers.get("X-CSRF-Token") or "")
    record = records_dao.get_by_id(scope, conn, project_id, alert_id)
    if record is None:
        return {"ok": False, "reason": "告警不存在或已被清理"}
    if record.metric != "slow_sql_count":
        return {"ok": False, "reason": "该告警不是慢 SQL 类指标，没有语句级诊断"}

    entries = snapshots_dao.get_snapshot(scope, conn, project_id, alert_id)
    if entries is None:
        return _unavailable("明细快照不可得（该告警早于快照功能上线）")
    if not entries:
        return _unavailable("明细快照为空，没有可诊断的语句")

    effective = llm_settings.resolve_config(conn, project_id)
    cfg = effective.config
    if cfg is None:
        # 闸门：未配置 = 全站 AI 关闭——**零连库、零出网**（不解析实例、不代查证据）。
        return _unavailable(effective.reason)

    inst_row, reason = _resolve_instance(scope, conn, project_id, record.ip)
    if inst_row is None:
        return _unavailable(reason)
    core_instance = _core_instance_of(inst_row, project_id)
    if core_instance is None:
        return _unavailable("密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），无法解密实例凭据")

    outcome = slow_sql_diagnostics.collect_evidence(core_instance, entries)
    if not outcome.evidence:
        return _unavailable(f"证据不可得：{outcome.note or '数据库连接失败'}")

    context = {
        "instance_kind": inst_row.kind,
        "alert_value": record.value,
        "alert_threshold": record.threshold,
    }

    # 逐 digest 缓存命中（证据面进 input_hash：证据变了必须重算）。
    # 缓存键 / 校验锚一律用**脱敏后** digest（`prompt_digest`）：Doris 的 digest
    # 兜底形态是 SQL 原文，字面量不能出网；redact 确定性替换保证读写同键。
    items: list[dict] = []
    pending: list[dict] = []
    for entry in entries:
        digest = entry.get("sql_template") or ""
        if not digest or digest not in outcome.evidence:
            continue
        digest_key = diagnosis.prompt_digest(digest)
        h = diagnosis.diagnosis_input_hash(digest, entry, outcome.evidence[digest])
        cached = diagnosis_dao.get_cached(
            project_id, inst_row.id, digest_key, h, conn
        )
        if cached is not None and cached["status"] == "ok" and cached["diagnosis"]:
            items.append(cached["diagnosis"])
        else:
            pending.append(entry)
    cached_hit = bool(items) and not pending

    if pending:
        prompt = diagnosis.build_diagnosis_prompt(context, pending, outcome.evidence)
        raw, reason = llm_gateway.chat(
            DIAGNOSIS_SYSTEM_PROMPT, prompt,
            config_override=cfg, temperature=0, max_tokens=None,
        )
        if raw is None:
            return _unavailable(f"模型调用失败：{reason}", model=cfg.model)
        try:
            validated = diagnosis.validate_diagnosis(
                raw, {diagnosis.prompt_digest(e.get("sql_template") or "")
                      for e in pending}
            )
        except LlmError as exc:
            return _unavailable(f"AI 深度诊断失败（已降级）：{exc}", model=cfg.model)
        for item in validated:
            digest_key = item["digest"]
            entry = next(
                (e for e in pending
                 if diagnosis.prompt_digest(e.get("sql_template") or "") == digest_key),
                None,
            )
            if entry is None:
                continue
            try:
                diagnosis_dao.save_diagnosis(
                    project_id,
                    instance_id=inst_row.id,
                    sql_digest=digest_key,
                    input_hash=diagnosis.diagnosis_input_hash(
                        entry.get("sql_template") or "", entry,
                        outcome.evidence.get(entry.get("sql_template") or {}) or {},
                    ),
                    diagnosis=item,
                    model=cfg.model,
                    prompt_version=diagnosis.prompt_version(),
                    conn=conn,
                )
            except Exception:  # noqa: BLE001 —— 缓存失败不影响本次返回
                _logger.exception("AI 深度诊断缓存写入失败：项目=%s digest 前缀=%s",
                                  project_id, digest_key[:40])
            items.append(item)

    items.sort(key=lambda item: item.get("priority") or 999)
    return {
        "ok": True,
        "status": "ok",
        "items": items,
        "model": cfg.model,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "cached": cached_hit,
    }


@router.get(
    "/projects/{project_id}/alerts/{alert_id}/slow-sql-text",
    dependencies=_REQUIRE_VIEW,
)
def alert_slow_sql_text(
    request: Request,
    project_id: str,
    alert_id: int,
    index: int = 0,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
) -> dict:
    """告警详情页「查看完整 SQL」：按 digest 回查 ``events_statements_history_long``。

    **为什么需要这个端点**：快照里的 ``sql_template`` 是 digest 归一模板
    （``WHERE id = ?``，采集侧还截断到 200 字），处理人拿到手既不能 EXPLAIN 也不能复现；
    参数已替换的原文只存在于 ``performance_schema.events_statements_history_long``
    （consumer 关闭时退 ``events_statements_current``）。这条路径与 AI 深度诊断的
    证据采集**同一个实现**（`slow_sql_diagnostics.fetch_real_sql`），不另写 SQL。

    **按需触发**：原文取数要连实例（毫秒级但仍是网络往返），所以不做进页面渲染，
    只在该条语句被展开时由前端点按拉取——十行表格不会连十次库。

    Args:
        index: 快照条目下标（与页面 `enumerate` 一致）。闭集合校验：越界即中文原因。

    Returns:
        ``{"ok": bool, "sql": str, "source": str, "reason": str}``；任何失败都是
        ``ok=False`` + 中文原因（**不抛 500**），页面折成一行提示。
    """
    record = records_dao.get_by_id(scope, conn, project_id, alert_id)
    if record is None:
        return {"ok": False, "reason": "告警不存在或已被清理"}
    if record.metric not in (
        "slow_sql_count", "slow_sql_max_ms",
        "slow_sql_spike_digests", "slow_sql_exec_per_hour",
    ):
        return {"ok": False, "reason": "该告警不是慢 SQL 类指标"}

    entries = snapshots_dao.get_snapshot(scope, conn, project_id, alert_id)
    if not entries:
        return {"ok": False, "reason": "该告警没有明细快照，无法定位语句"}
    if not 0 <= index < len(entries):
        return {"ok": False, "reason": f"语句序号越界（共 {len(entries)} 条）"}

    template = str(entries[index].get("sql_template") or "")
    inst_row, reason = _resolve_instance(scope, conn, project_id, record.ip)
    if inst_row is None:
        return {"ok": False, "reason": reason}
    core_instance = _core_instance_of(inst_row, project_id)
    if core_instance is None:
        return {
            "ok": False,
            "reason": "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），无法解密实例凭据",
        }

    outcome = slow_sql_diagnostics.fetch_real_sql(core_instance, template)
    if not outcome.ok:
        return {"ok": False, "sql": "", "source": "", "reason": outcome.reason}
    return {
        "ok": True,
        "sql": outcome.sql_text or "",
        "source": outcome.source,
        "reason": "",
    }
