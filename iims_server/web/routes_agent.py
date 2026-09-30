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
import os
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse, Response

from .. import agent_collect, agent_protocol, agent_scripts, notify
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


def _server_base_url(request: Request) -> str:
    """服务端对外地址（拼安装命令与安装脚本用）。

    优先部署级 ``IIMS_BASE_URL`` （与飞书通知里的报告链接同一口径，
    ``notify.BASE_URL_ENV``），否则从本次请求拼。nginx 反代下：

    - ``X-Forwarded-Proto`` 反映**对外**协议（http/https），而 ASGI scope 里的
      ``scheme`` 只是「uvicorn 这次收到的连接协议」——nginx 用 https 接浏览器、
      再以 http 转给 uvicorn，所以 **uvicorn 永远认为自己是 http**；真正可信
      的是 nginx 设过来的 ``X-Forwarded-Proto``（部署手册要求）——优先用它。
    - ``Host`` 头常带显式端口（如 ``Host: psp.tcc-cloud.com:443``），常见于
      ``proxy_set_header Host $host:$server_port`` 模板；ASGI 的 ``server``
      据此变成 ``(host, 443)``，starlette 据此渲染出 ``http://host:443/``——
      既 scheme 错（应是 https）又显式带默认端口（443 是 https 默认），主机侧
      curl 会按 staging 风格走，既不加密又指向非标准端口。

    修法：scheme 走 ``X-Forwarded-Proto``；host 走 ``X-Forwarded-Host``（若设），
    否则 ``Host`` 头，再否则 ``request.url.host``；显式端口只在非默认（非 80/443）
    时才拼上去——443 是 https 默认端口，显式带就是错的。

    **必须加上 ``context_path``**（如 ``/iims``）：主机侧脚本通过该地址
    访问 ``/api/agent/*``，如果缺少前缀，nginx 反代下会 404。
    """
    configured = os.environ.get(notify.BASE_URL_ENV, "").strip()
    if configured:
        base = configured.rstrip("/")
    else:
        scheme, host, port = _client_origin(request)
        default_port = (scheme == "https" and port == 443) or (scheme == "http" and port == 80)
        host_part = host if default_port or port is None else f"{host}:{port}"
        base = f"{scheme}://{host_part}"
    context = (getattr(request.app.state, "context_path", "") or "").lstrip("/")
    return base + (("/" + context) if context else "")


def _client_origin(request: Request) -> tuple[str, str, int | None]:
    """从「nginx 反代头 + Host 头 + ASGI scope」拼出对外 scheme/host/port。

    优先级：
    1. ``X-Forwarded-Proto``（nginx 反代必设，与 ``docs/dev/docker-deploy.md`` 推荐配置一致）
    2. ``X-Forwarded-Host``（若设，优先于 ``Host`` 头与 ASGI scope，避免端口污染）
    3. ``Host`` 头（可能含 ``host:port``）
    4. ``request.url.scheme/host/netloc`` 兜底

    返回 ``(scheme, host, port)``——``port`` 是显式端口（去括号后）；如果是默认端口
    或没显式端口，调用方会决定是否拼进 URL。
    """
    fwd_proto = (request.headers.get("x-forwarded-proto") or "").strip().lower()
    scheme = fwd_proto if fwd_proto in ("http", "https") else request.url.scheme

    fwd_host = (request.headers.get("x-forwarded-host") or "").strip()
    if not fwd_host:
        fwd_host = (request.headers.get("host") or "").strip() or request.url.netloc
    host, port = _split_host_port(fwd_host)
    return scheme, host, port


def _split_host_port(host_str: str) -> tuple[str, int | None]:
    """把 ``host_str`` 拆成 ``(host, port)``。

    - ``example.com:8443`` → ``("example.com", 8443)``
    - ``[::1]:8443``（IPv6）→ ``("[::1]", 8443)``
    - ``example.com`` → ``("example.com", None)``
    - ``example.com:abc``（端口非数字，按整体当作 host）→ ``("example.com:abc", None)``
      ——错误格式宁可保留原文，不能悄悄把端口当数字吞掉。
    """
    if host_str.startswith("["):
        bracket = host_str.find("]")
        if bracket == -1:
            return host_str, None
        host = host_str[: bracket + 1]
        tail = host_str[bracket + 1:]
        if tail.startswith(":") and tail[1:].isdigit():
            return host, int(tail[1:])
        return host, None
    if ":" in host_str:
        host, tail = host_str.rsplit(":", 1)
        if tail.isdigit():
            return host, int(tail)
        return host_str, None
    return host_str, None


@router.get("/install.sh")
def install_script(
    request: Request,
    auth: deps.HostAgentAuth = Depends(deps.require_host_agent),
):
    """按主机渲染安装器（内嵌对外地址与**明文令牌**）。

    明文令牌是**从请求头原样回填**的：服务端只存 sha256，无从"取出"它；而请求方本来就有它。
    响应体含令牌 ⇒ 这条路由不进任何页面清单，也不写审计/日志（只打 401 的匿名探测）。
    """
    token = deps.bearer_token(request)
    script = agent_scripts.render_install_script(
        server_url=_server_base_url(request), token=token
    )
    return Response(content=script, media_type="text/x-shellscript")
