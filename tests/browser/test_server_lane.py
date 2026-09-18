# tests/browser/test_server_lane.py
"""车道自检：夹具本身可用、隔离真的生效。

为什么单写一组"测夹具"的用例：本车道的地基（真 uvicorn 子进程 + Playwright）如果悄悄错了，
后面所有用例的失败都会指向错误的方向（"页面元素找不到"可能其实是**连的是别的库**）。
这几条把地基的四个不变量钉死：

1. `live_server` 起来了、探针是 ok；
2. **子进程用的就是临时数据目录**（不是本进程被 monkeypatch 的那个，更不是真实数据目录）——
   这条最容易错：`tests/conftest.py` 的 autouse 夹具只影响**本进程**；
3. Chromium 能起来、`page.goto("/login")` 能渲染；
4. marker 已登记（否则 `-m browser` 会静默退回"跑全部"）。
"""

from __future__ import annotations

import pytest

from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME

pytestmark = pytest.mark.browser


def test_live_server_is_up(live_server):
    """探针 ok：服务真起来了、监听在回环端口上。"""
    import requests

    assert requests.get(f"{live_server}/healthz", timeout=5).text.strip() == "ok"
    assert requests.get(f"{live_server}/readyz", timeout=5).status_code == 200


def test_live_server_uses_an_isolated_data_dir(live_server, page):
    """**关键**：子进程的数据目录是本用例新建的临时目录，不是真实数据目录。

    做法：走真实登录表单进 `/about`，从页面上读「数据目录」——页面显示的是**服务进程**
    实际用的目录，比在测试进程里断言环境变量可信得多（后者可能压根没传过去）。
    """
    page.goto("/login")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', ADMIN_PASSWORD)
    page.click('button[type="submit"]')
    page.goto("/about")
    content = page.content()
    assert "数据目录" in content
    assert "Library/Application Support/IIMS" not in content, "子进程用了真实用户数据目录！"
    assert "/var/lib/iims" not in content, "子进程用了默认系统数据目录！"


def test_login_page_renders_in_a_real_browser(page):
    """真实 Chromium 能渲染登录页（含非空的 CSRF 隐藏域）。"""
    page.goto("/login")
    assert page.locator('input[name="username"]').is_visible()
    assert page.locator('input[name="password"]').is_visible()
    assert page.locator('input[name="csrf_token"]').input_value(), "CSRF 隐藏域是空的"


def test_anonymous_visitor_is_redirected_to_login(page, base_url):
    """未登录访问受保护页 ⇒ **303 到 `/login`**（不是 200 空页、不是 500）。

    这里 `page.request` 的那个"独立 cookie 罐"正好是我们要的**匿名访客**
    （踩坑记录见 `docs/dev/browser-testing.md` §4）。再用浏览器走一遍：
    最终停在登录页、且看不到受保护内容 —— 状态码与"人看到什么"两半边都钉住。
    """
    for path in ("/projects", "/admin/users"):
        resp = page.request.get(f"{base_url}{path}", max_redirects=0)
        assert resp.status == 303, f"{path} 未登录返回了 {resp.status}"
        assert "/login" in resp.headers.get("location", ""), resp.headers

    page.goto("/projects")           # 浏览器跟随 303
    assert "/login" in page.url, page.url
    assert page.locator('input[name="password"]').is_visible()
    assert "系统概览" not in page.content()


def test_browser_marker_is_registered():
    """marker 已登记：否则 `-m browser` 会静默变成"跑全部"，而这条车道本来是 opt-in。"""
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    cfg = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    markers = cfg["tool"]["pytest"]["ini_options"].get("markers", [])
    assert any(str(m).startswith("browser:") for m in markers), markers
