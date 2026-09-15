# iims_server/smoke_app.py
"""冒烟专用 ASGI 入口：从环境变量取密钥路径，构造 uvicorn 可直接加载的应用。

为什么单独一个模块：``uvicorn iims_server.smoke_app:app`` 需要模块级 ``app`` 对象，
而生产入口（S6 的 systemd）会显式传入数据目录与密钥路径。这里只服务于
``scripts/smoke_server.py``，**不要**在生产部署里用它。
"""

from __future__ import annotations

from iims.core import secrets as core_secrets

from . import paths
from .web.app import create_app

#: 冒烟走 http（非 https），所以 cookie_secure=False
app = create_app(
    master_key=core_secrets.load_key(paths.secret_key_file()),
    cookie_secure=False,
)
