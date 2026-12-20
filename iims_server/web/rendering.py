# iims_server/web/rendering.py
"""Jinja2 模板装配与公共上下文。

模板里能拿到的东西**只有**这里给的两类：全局（版本号）与每次请求的上下文。
**密码/密文/密钥永不进入上下文**（规格 §12 第 2 条）。

``user`` / ``csrf_token`` / ``capabilities`` 由这里从 ``request.state`` 自动注入
（``get_current_user`` 会写好），这样每个模板都拿得到、路由不必逐个传——
**漏传会导致"退出按钮的 CSRF 为空"这类隐性 bug**。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from iims_server import version_string
from iims_server.core.slow_sql_format import format_millis
from iims_server.web import nav
from iims_server.web.filters import register_filters as _register_host_filters

__all__ = ["TEMPLATES_DIR", "templates", "render"]

TEMPLATES_DIR = Path(__file__).parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
#: 版本号只有一个来源（iims_server/__init__.py），模板里用 {{ version }}
templates.env.globals["version"] = version_string()


def _format_datetime(value: str | None) -> str:
    """将 ISO 时间文本格式化为 `yyyy-MM-dd HH:mm:ss`。

    服务端存的是带偏移的 ISO 文本（如 ``2024-01-15T10:30:45+08:00``），
    模板里直接显示可读性差——这个过滤器统一成 ``%Y-%m-%d %H:%M:%S`` 格式。
    空值或解析失败时返回 ``"—"``。
    """
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(value)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return "—"


templates.env.filters["format_datetime"] = _format_datetime

#: 耗时展示复用 `iims_server/core/slow_sql_format.format_millis`（**不新写一份判定**）：
#: 它自带"0 = 不可得 → 「-」"的约定（AGENTS.md §4.3），与离线日报同源。
#: 模板里若写成 `{{ ms | round(0) | int }}ms`，空数据会显示"最慢 0ms"（把"拿不到"冒充成 0）。
templates.env.filters["format_millis"] = format_millis

#: 主机监控展示层过滤器（format_bytes / format_duration / verdict_for / worst_state）。
#: 前端模板直接调用，阈值口径统一走 ``iims_server.core.host_thresholds``。
_register_host_filters(templates.env)


def _format_count(value: Any) -> str:
    """计数展示：千分位；**`None` → 「—」**（不是 0）。

    日志页一天 82 万条，`823855` 和 `823,855` 的差别是"要不要数位数"；
    而"查询失败"与"确实是 0 条"必须看得出区别（AGENTS.md §4.3），所以 `None` 走「—」。
    """
    if value is None or value == "":
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


templates.env.filters["num"] = _format_count


def mask_email(address: str | None) -> str:
    """邮箱**打码**展示：保留首字符与域名，其余以 ``***`` 代替（``a***@example.com``）。

    防肩窥（shoulder surfing）：``/me`` 是本人自助页，周围有人瞄到屏幕不该读到完整
    邮箱——域名段保留是因为"哪个邮箱"要能对上号（@gmail 还是 @公司域），本地部分
    打码后仍能靠首字符确认是自己那个地址。空值返回空串（模板据此显示「未绑定」），
    没有 ``@`` 的异常值整体打码（防御式：库里只该有规范化地址，不该走到这分支）。

    注册为 Jinja 过滤器 ``mask_email``（模板里 ``{{ user.email | mask_email }}``）；
    路由层要拿打码值进上下文时直接 import 本函数——**只有这一份实现**。
    """
    if not address:
        return ""
    local, sep, domain = address.rpartition("@")
    if not sep:
        return "***"
    return f"{local[:1]}***@{domain}"


templates.env.filters["mask_email"] = mask_email


def render(request: Request, name: str, **context: Any):
    """渲染模板：自动补上 user / csrf_token / capabilities（调用方显式传的优先）。

    额外注入 ``context_path``（来自 ``request.app.state.context_path``），模板里用
    ``{{ context_path }}`` 读取，用于拼接所有硬编码的站内链接。
    """
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
    context.setdefault("capabilities", getattr(request.state, "capabilities", frozenset()))
    context.setdefault("context_path", getattr(request.app.state, "context_path", ""))
    # 侧栏分组：由能力裁出来（web/nav.py 是唯一声明表）。放在这里而不是每个路由自己算，
    # 理由与 capabilities 相同——漏传会让侧栏悄悄少一组，且只在某个页面上出现。
    context.setdefault("nav_sections", nav.visible_sections(context["capabilities"]))
    # M2：强制模式下旧超管标志不再授予能力，模板据此隐藏"设为超级管理员"等旧入口。
    context.setdefault("strict", bool(getattr(request.state, "strict", False)))
    return templates.TemplateResponse(request, name, context)
