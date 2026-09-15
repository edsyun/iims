# iims_server/web/rendering.py
"""Jinja2 模板装配与公共上下文。

模板里能拿到的东西**只有**这里给的两类：全局（版本号）与每次请求的上下文。
**密码/密文/密钥永不进入上下文**（规格 §12 第 2 条）。

``user`` / ``csrf_token`` / ``capabilities`` 由这里从 ``request.state`` 自动注入
（``get_current_user`` 会写好），这样每个模板都拿得到、路由不必逐个传——
**漏传会导致"退出按钮的 CSRF 为空"这类隐性 bug**。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Request
from fastapi.templating import Jinja2Templates

from iims import version_string

__all__ = ["TEMPLATES_DIR", "templates", "render"]

TEMPLATES_DIR = Path(__file__).parent / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
#: 版本号只有一个来源（iims/__init__.py），模板里用 {{ version }}
templates.env.globals["version"] = version_string()


def render(request: Request, name: str, **context: Any):
    """渲染模板：自动补上 user / csrf_token / capabilities（调用方显式传的优先）。"""
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("csrf_token", getattr(request.state, "csrf_token", ""))
    context.setdefault("capabilities", getattr(request.state, "capabilities", frozenset()))
    return templates.TemplateResponse(request, name, context)
