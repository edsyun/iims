# iims_server/web/routes_ai.py
"""AI 解读 JSON 端点（2026-11-19 规划稿 S2）：告警 / 待办的「AI 解读」生成与缓存。

RBAC：触发与查看走 ``VIEW_REPORTS``——解读是巡检结果的衍生视图，viewer（管理层）
正是主要受众；成本由两道闸控制：**默认未配置**（``IIMS_LLM_BASE_URL`` 空 = 全站 AI
关闭）+ **24h 同键缓存**（`ai_advisor.CACHE_FRESH_HOURS`，ok 与 unavailable 行同样
生效，失败也不刷模型接口）。D6 拍板：解读**不进**通知链路。

CSRF：写路由一律调 ``check_csrf``（AGENTS.md §3），令牌 ``X-CSRF-Token`` 头优先、
body 字段兜底（routes_alerts 的 `_csrf_from` 同款）。页面用 fetch JSON 调用。

不写审计：本端点不改任何业务状态，只往 `ai_interpretation` 缓存表追加行——
审计红线（"带 project_id 的**状态变更**必须凑齐 user_id + ip"）不适用于纯缓存写入。
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from .. import ai_advisor, rbac
from ..dao.scope import Scope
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
