# tests/test_server_web_asgi.py
"""asgi.py 生产入口：模块级 app 可直接被 uvicorn 加载。

与 smoke_app.py 的对照：
- smoke_app.py：受 ``IIMS_SMOKE=1`` 守门，``cookie_secure=False``，专给冒烟调试。
- asgi.py：**生产入口**，无 ``IIMS_SMOKE`` 守门，``cookie_secure`` 由 ``IIMS_COOKIE_SECURE``
  环境变量控制（默认 True = 生产 https；内网 http 由 compose 设 ``0``）。

**密钥文件必须是"合法密钥"**：``core.secrets.load_key`` 读的是**十六进制文本**
（``write_key`` 的产物），不是 32 字节裸数据——早期版本在这里写 ``os.urandom(32)``，
于是 `load_key` 抛 `KeyMissingError`（UTF-8 解码失败），测试红得莫名其妙。
"""

from __future__ import annotations

import importlib

import pytest

pytest.importorskip("fastapi")  # 桌面端没有 fastapi：整模块跳过（它测的是服务端入口）
pytest.importorskip("httpx")    # TestClient 需要 httpx（server extra）


def _write_valid_key(path):
    """用 core 自己的写密钥函数造一个**合法**密钥文件（十六进制文本 + 0600）。"""
    from iims.core import secrets as core_secrets

    core_secrets.write_key(path, core_secrets.generate_key())
    return path


def _reload_asgi(monkeypatch, tmp_path, **env):
    """把环境变量指到临时目录、造好密钥，然后 reload ``asgi`` 模块并返回它。"""
    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "secret.key"))
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    _write_valid_key(tmp_path / "secret.key")

    import iims_server.web.asgi as asgi_module

    return importlib.reload(asgi_module)


def test_asgi_module_loads_and_app_is_fastapi_instance(monkeypatch, tmp_path):
    """模块级 ``app`` 可加载、是 FastAPI 实例，**默认 cookie_secure=True**，且 lifespan 真的接上了。

    ⚠️ 两个"看起来对其实测不出东西"的写法，都别用：
    ① ``hasattr(app, "lifespan")`` —— FastAPI/Starlette **没有**这个属性（lifespan 存在
       ``app.router.lifespan_context``），这条断言恒假；
    ② ``type(app.router.lifespan_context) is not type(FastAPI().router.lifespan_context)`` ——
       实测**恒真**：``include_router()`` 会把子路由的 lifespan 包成函数，所以即使
       ``create_app`` 忘了传 ``lifespan=``，类型也和裸 FastAPI 不同（拿掉 ``lifespan=``
       后这条断言照样通过 = 空跑）。
    真正能区分的判据是**行为**：我们的 lifespan 启动时会 ``db.connect()``（默认的
    ``_DefaultLifespan`` 什么都不做），所以"进一次 TestClient 上下文之后库文件出现"
    才是"lifespan 确实接上了"的证据。
    """
    from fastapi.testclient import TestClient

    asgi_module = _reload_asgi(monkeypatch, tmp_path, IIMS_COOKIE_SECURE=None)
    app = asgi_module.app

    assert hasattr(app, "routes")
    assert app.state.cookie_secure is True   # 没设环境变量 → 保持安全默认

    from iims_server import paths

    assert not paths.db_file().exists()
    with TestClient(app):
        pass
    assert paths.db_file().exists(), (
        "自定义 lifespan 未生效：启动期应连库（默认 lifespan 不碰库）"
    )


def test_asgi_cookie_secure_can_be_turned_off_for_intranet_http(monkeypatch, tmp_path):
    """内网 HTTP 场景：``IIMS_COOKIE_SECURE=0`` → ``cookie_secure=False``（否则 cookie 不回传）。"""
    asgi_module = _reload_asgi(monkeypatch, tmp_path, IIMS_COOKIE_SECURE="0")
    assert asgi_module.app.state.cookie_secure is False


def test_asgi_module_does_not_require_smoke_flag(monkeypatch, tmp_path):
    """**关键**：生产入口**不**读 ``IIMS_SMOKE``（那是 smoke_app 的守门）。

    如果这里因为 ``IIMS_SMOKE`` 没设而导入失败，说明把冒烟守门错放到了生产入口里。
    """
    monkeypatch.delenv("IIMS_SMOKE", raising=False)
    asgi_module = _reload_asgi(monkeypatch, tmp_path)
    assert asgi_module.app is not None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, True),        # 未设置 → 默认 True（不让"忘了设"变成内网 HTTP）
        ("", True),          # 空串 → 默认 True
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("1", True),
        ("true", True),
        ("YES!", True),      # 无法识别的值按 True（失败安全方向）
    ],
)
def test_cookie_secure_env_parsing(monkeypatch, tmp_path, raw, expected):
    """``_cookie_secure_from_env()`` 的取值表（含"未设置"与"无法识别"两种边界）。"""
    asgi_module = _reload_asgi(monkeypatch, tmp_path, IIMS_COOKIE_SECURE=raw)
    assert asgi_module._cookie_secure_from_env() is expected
