# iims_server/smoke_app.py
"""冒烟专用 ASGI 入口：从环境变量取密钥路径，构造 uvicorn 可直接加载的应用。

为什么单独一个模块：``uvicorn iims_server.smoke_app:app`` 需要模块级 ``app`` 对象，
而生产入口（S6 的 systemd）会显式传入数据目录与密钥路径。这里只服务于
``scripts/smoke_server.py``，**不要**在生产部署里用它。

**导入期守卫**：本模块的 ``cookie_secure=False`` 是随包发布的——一旦被误当成生产入口，
https 部署下会话与 CSRF cookie 会丢掉 ``Secure`` 属性。所以要求显式设 ``IIMS_SMOKE=1``
才允许导入，否则**响亮地**拒绝启动（而不是静默降级）。
"""

from __future__ import annotations

import os

from iims_server.core import secrets as core_secrets

from . import paths
from .web.app import create_app

if os.environ.get("IIMS_SMOKE") != "1":
    raise RuntimeError(
        "iims_server.smoke_app 只服务于 scripts/smoke_server.py（cookie_secure=False）；"
        "生产部署请用正式入口，不要导入本模块"
    )

#: 冒烟走 http（非 https），所以 cookie_secure=False
app = create_app(
    master_key=core_secrets.load_key(paths.secret_key_file()),
    cookie_secure=False,
)
