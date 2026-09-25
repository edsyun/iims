"""iims_server/web/routes_agent.py — 主机上报通道的 HTTP 入口（``/api/agent/*``）。

鉴权是**逐台令牌**，不是会话 cookie，因此有三条与其它路由不同的硬约定：

1. **不调用 `deps.check_csrf`**：这是"每条写路由都要 check_csrf"的**唯一例外**——
    请求不携带 cookie 也能通过，所以不存在 CSRF 面；反过来说，这里**绝不**回退到 cookie 会话
    （一旦回退，第三方站点就能借浏览器里的登录态打这些接口，CSRF 面立刻回来；
    `tests/test_server_web_agent.py::test_cookie_session_is_ignored_by_the_agent_api` 钉着）；
2. 令牌只从 ``Authorization: Bearer`` 头取，**绝不放 URL**（否则会写进 nginx access log）；
3. 令牌与上报正文**都不进日志、不进审计**：日志只打项目 + ip + 条数。

响应体是 ``text/plain``（协议见 `iims_server/agent_protocol.py`）；这些路由**不渲染页面**，
所以不进 `PAGES` / `_PAGE_TEMPLATES`，但仍在 `routes_*.py` 的密文扫描范围内——
匿名探测只会拿到 401。
"""

from __future__ import annotations

import logging
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse

from .. import agent_collect, agent_protocol
from . import deps

__all__ = ["router"]

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent")


async def _body(request: Request) -> bytes:
    """取请求体并做大小闸门（1 MiB）：超限 413，**不解析**。"""
    raw = await request.body()
    if len(raw) > agent_collect.AGENT_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"请求体过大（上限 {agent_collect.AGENT_MAX_BODY_BYTES} 字节）",
        )
    return raw


@router.post("/heartbeat")
async def heartbeat(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """心跳：回「采吗 + 原因」，要采时连**命令清单**一起回（``COLLECTION_COMMANDS`` 派生）。"""
    try:
        parsed = agent_protocol.decode_heartbeat_request(await _body(request))
    except agent_protocol.ProtocolError as exc:
        return PlainTextResponse(str(exc), status_code=400)

    plan = agent_collect.heartbeat(auth.scope, conn, auth.identity, parsed)
    if plan.collect:
        body = agent_protocol.encode_plan(
            request_id=plan.request_id, expires_at=plan.expires_at, metrics=plan.metrics
        )
    else:
        body = agent_protocol.encode_no_collect(reason=plan.reason)
    return PlainTextResponse(body)


@router.post("/metrics")
async def metrics(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """受理一次上报：解析（复用 SSH 口径）→ 与消费待采请求**同事务**落库。"""
    try:
        parsed = agent_protocol.decode_report(await _body(request))
    except agent_protocol.ProtocolError as exc:
        return PlainTextResponse(str(exc), status_code=400)

    try:
        outcome = agent_collect.accept_report(auth.scope, conn, auth.identity, parsed)
    except agent_collect.ReportRejected as exc:
        return PlainTextResponse(str(exc), status_code=exc.status)
    return PlainTextResponse(
        agent_protocol.encode_report_ack(outcome.saved, outcome.failed, outcome.error)
    )
