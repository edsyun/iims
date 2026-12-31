# iims_server/web/asgi.py
"""正式生产 ASGI 入口。

为什么单独一个模块：uvicorn 加载需要模块级 `app` 对象，而 ``smoke_app.py``
受 ``IIMS_SMOKE=1`` 守门且 ``cookie_secure=False``，专给 ``scripts/smoke_server.py``
的本地 HTTP 调试用——不能拿到生产去。生产 HTTPS 场景应让 ``cookie_secure=True``，
内网 HTTP 场景（公司公网 nginx 透传到本机回环端口）由环境变量 ``IIMS_COOKIE_SECURE=0``
覆盖。

**导入期守门**：本模块**不**读 ``IIMS_SMOKE``、**不**强制 ``cookie_secure``——只把
"是否生产"这件事下沉到环境变量。这与 ``smoke_app.py`` 的"显式哨兵 + 强制 False"互为对照。

用法：
    uvicorn iims_server.web.asgi:app --host 0.0.0.0 --port 8642 --no-proxy-headers
"""

from __future__ import annotations

import os

from iims_server.core import secrets as core_secrets

from .. import paths
from .app import create_app

__all__ = ["app", "_cookie_secure_from_env", "_context_path_from_env"]

#: 把字符串环境变量翻译成 bool。约定：``"0" / "false" / "no"`` → ``False``，其它非空视作
#: ``True``。空 / 未设置 → 默认 ``True``（保留现有安全姿态，不让"忘了设"变成"内网 HTTP"）。
_FALSY = frozenset({"0", "false", "no", "off"})


def _cookie_secure_from_env() -> bool:
    """读 ``IIMS_COOKIE_SECURE`` 环境变量。

    - 未设置 / 空 → ``True``（默认：生产 https 场景）；
    - ``"0" / "false" / "no" / "off"`` → ``False``（内网 HTTP 场景）；
    - 其它（如 ``"1" / "true"``）→ ``True``。
    """
    raw = os.environ.get("IIMS_COOKIE_SECURE", "").strip().lower()
    if not raw:
        return True
    return raw not in _FALSY


def _context_path_from_env() -> str:
    """读 ``IIMS_CONTEXT_PATH`` 环境变量。

    - 未设置 / 空 → ``""``（根路径 ``/``，保持现有行为）；
    - 非空 → 去掉首尾斜杠后的值（如 ``"/iims"`` → ``"/iims"``）。
    """
    raw = os.environ.get("IIMS_CONTEXT_PATH", "").strip()
    if not raw:
        return ""
    return ("/" + raw.strip("/")).rstrip("/")


#: 模块级装配——uvicorn 直接加载。``master_key`` 在导入期加载一次，由
#: ``core.secrets.load_key`` 内部保证 ``secret.key`` 由 ``os.open(..., 0o600)`` 创建。
app = create_app(
    master_key=core_secrets.load_key(paths.secret_key_file()),
    cookie_secure=_cookie_secure_from_env(),
    context_path=_context_path_from_env(),
)
