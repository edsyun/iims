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

from fastapi import Request  # noqa: E402


def _write_valid_key(path):
    """用 core 自己的写密钥函数造一个**合法**密钥文件（十六进制文本 + 0600）。"""
    from iims_server.core import secrets as core_secrets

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


def test_serve_leaves_original_peer_for_single_proxy_decoding(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from uvicorn import Config

    import uvicorn
    from iims_server import cli
    from iims_server.web import deps

    asgi_module = _reload_asgi(
        monkeypatch,
        tmp_path,
        IIMS_TRUSTED_PROXY_IPS="192.0.2.20,127.0.0.1",
        FORWARDED_ALLOW_IPS="*",
    )
    def observe(request: Request):
        return {"client_ip": deps.client_ip(request), "scheme": request.url.scheme}

    asgi_module.app.add_api_route("/proxy-observation", observe, methods=["GET"])

    def capture_run(app, **kwargs):
        config = Config(app, **kwargs)
        assert config.proxy_headers is False
        config.load()

        def with_peer(peer):
            async def app(scope, receive, send):
                if scope["type"] == "http":
                    scope = {**scope, "client": (peer, 54321)}
                await config.loaded_app(scope, receive, send)

            return app

        headers = {"x-forwarded-for": "203.0.113.12, 127.0.0.1", "x-forwarded-proto": "https"}
        with TestClient(with_peer("192.0.2.20")) as client:
            result = client.get("/proxy-observation", headers=headers)
            assert result.json() == {"client_ip": "127.0.0.1", "scheme": "https"}
        with TestClient(with_peer("192.0.2.21")) as client:
            result = client.get("/proxy-observation", headers=headers)
            assert result.json() == {"client_ip": "192.0.2.21", "scheme": "http"}

    monkeypatch.setattr(uvicorn, "run", capture_run)
    assert cli.main(["serve"]) == 0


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


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),          # 未设置 → 空串（根路径）
        ("", ""),            # 空串 → 空串
        ("/iims", "/iims"),  # 标准值
        ("iims", "/iims"),   # 不带前导斜杠，规范化后一致
        ("/iims/", "/iims"), # 带尾部斜杠，规范化后一致
    ],
)
def test_context_path_env_parsing(monkeypatch, tmp_path, raw, expected):
    """``_context_path_from_env()`` 的取值表。"""
    asgi_module = _reload_asgi(monkeypatch, tmp_path, IIMS_CONTEXT_PATH=raw)
    assert asgi_module._context_path_from_env() == expected


def _context_app(tmp_path, monkeypatch, context_path: str):
    """造一个带 ``context_path`` 的应用（临时数据目录 + 已迁移的库 + 合法密钥）。

    与 ``smoke_app`` / ``asgi`` 无关：这里直接调 ``create_app``，把 context path 当成
    参数传进去，避免为每条用例重载 asgi 模块。
    """
    pytest.importorskip("fastapi")
    from iims_server.core import secrets as core_secrets
    from iims_server import db, paths
    from iims_server.web.app import create_app

    monkeypatch.setenv("IIMS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(tmp_path / "etc" / "secret.key"))

    master_key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), master_key)
    conn = db.connect(paths.db_file())
    db.migrate(conn)
    conn.close()
    return create_app(master_key=master_key, cookie_secure=False, context_path=context_path)


def _csrf_from(html: str) -> str:
    """从页面隐藏域抠出会话 CSRF（= 真实浏览器提交表单时带的值）。"""
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def test_context_path_prefixes_routes_and_static(monkeypatch, tmp_path):
    """context_path 非空时：业务路由 + 静态文件挂载点自动加上前缀；
    健康检查端点（/healthz, /readyz）始终在根路径，不受前缀影响。
    """
    from fastapi.testclient import TestClient

    app = _context_app(tmp_path, monkeypatch, "/iims")

    with TestClient(app) as client:
        # 健康检查在根路径（不被前缀包裹，供容器编排使用）
        resp = client.get("/healthz")
        assert resp.status_code == 200

        # 业务路由带前缀：/login 在 /iims/login
        resp = client.get("/login")
        assert resp.status_code == 404
        resp = client.get("/iims/login")
        assert resp.status_code == 200

        # 静态文件带前缀
        resp = client.get("/iims/static/app.css")
        assert resp.status_code == 200
        assert "text/css" in resp.headers["content-type"]

        # 无前缀路径应 404
        resp = client.get("/static/app.css")
        assert resp.status_code == 404


def test_context_path_html_contains_prefixed_links(monkeypatch, tmp_path):
    """context_path 非空时，HTML 输出中的链接应带前缀。"""
    from fastapi.testclient import TestClient

    app = _context_app(tmp_path, monkeypatch, "/iims")

    with TestClient(app) as client:
        # 登录页不带前缀应 404（路由被前缀包裹）
        resp = client.get("/login")
        assert resp.status_code == 404
        # 带前缀的登录页应 200
        resp = client.get("/iims/login")
        assert resp.status_code == 200
        # base.html 中的 CSS 引用应带前缀
        assert "/iims/static/app.css" in resp.text


def test_context_url_keeps_leading_slash():
    """``deps.context_url`` 的取值表。

    ⚠️ **返回值必须以 ``/`` 开头**。相对引用（``iims/projects``）会被浏览器按
    RFC 7231 §7.1.2 以"当前请求 URI 的目录"为基准解析：在 ``/iims/`` 下它变成
    ``/iims/iims/projects``。早期版本拼接后误加了 ``.lstrip("/")``（根路径部署时
    恰好看不出来），这个取值表就是那条回归的守卫。
    """
    from types import SimpleNamespace

    from iims_server.web import deps

    def _request(prefix: str):
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(context_path=prefix))
        )

    # 根路径部署：逐字不变（不带前缀时连拼接都不该发生）
    assert deps.context_url(_request(""), "/projects") == "/projects"
    assert deps.context_url(_request(""), "projects") == "projects"
    # 带前缀：绝对路径 + 前缀；查询串原样保留
    assert deps.context_url(_request("/iims"), "/projects") == "/iims/projects"
    assert deps.context_url(_request("/iims"), "projects") == "/iims/projects"
    assert (
        deps.context_url(_request("/iims"), "/projects?batch=create&hits=2")
        == "/iims/projects?batch=create&hits=2"
    )


def test_strip_context_path_is_inverse_of_context_url():
    """``deps.strip_context_path`` 的取值表：与 ``context_url`` 互逆，且只剥一层。

    这条是 issue #1 的根：``request.url.path`` / ``Referer`` 在 context_path 部署下
    **已经带前缀**，而 ``ReauthRequired.next_path`` 的契约是不带前缀。多剥或少剥都会让
    再鉴别成功后的 303 落到 404，所以边界（``/iims`` 本身、``/iims/``、``/iims2/x``）都要钉住。
    """
    from types import SimpleNamespace

    from iims_server.web import deps

    def _request(prefix: str):
        return SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(context_path=prefix))
        )

    # 根路径部署：逐字不变
    assert deps.strip_context_path(_request(""), "/admin/grants") == "/admin/grants"
    # 带前缀：剥一层，查询串保留
    assert deps.strip_context_path(_request("/iims"), "/iims/admin/grants") == "/admin/grants"
    assert (
        deps.strip_context_path(_request("/iims"), "/iims/projects?batch=create")
        == "/projects?batch=create"
    )
    # 前缀本身 / 前缀 + 尾斜杠 → 站内根
    assert deps.strip_context_path(_request("/iims"), "/iims") == "/"
    assert deps.strip_context_path(_request("/iims"), "/iims/") == "/"
    # 只是"长得像"前缀的路径不能被误剥（`/iims2` 不是 `/iims` 的子路径）
    assert deps.strip_context_path(_request("/iims"), "/iims2/x") == "/iims2/x"
    # 本来就不带前缀：原样返回（幂等）
    assert deps.strip_context_path(_request("/iims"), "/admin/grants") == "/admin/grants"
    # 非站内绝对路径：不碰（交给 _safe_next 判死）
    assert deps.strip_context_path(_request("/iims"), "//evil") == "//evil"


def test_context_path_redirect_locations_are_absolute(monkeypatch, tmp_path):
    """端到端回归：303 的 ``Location`` 必须是**带前缀的绝对路径**。

    覆盖两条来源不同的路径（``lstrip`` 那个 bug 两条都中过）：

    1. 异常处理器（未登录 → ``/login``）；
    2. 业务写操作的 303（登录成功 → 首页；建项目 → ``/projects``）。

    断言的是**字面值**而不是"以某前缀开头"：``iims/projects`` 这种相对引用一旦回来，
    前缀检查也会通过（它确实以 ``iims`` 开头），只有字面值能钉住它。
    """
    from fastapi.testclient import TestClient

    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import users as users_dao

    app = _context_app(tmp_path, monkeypatch, "/iims")
    conn = db.connect(paths.db_file())
    users_dao.create(
        conn,
        username="root",
        password_record=core_auth.make_password_record("RootSecret123"),
        is_superadmin=True,
    )
    conn.close()

    with TestClient(app) as client:
        # ① 异常处理器：未登录的首页 → /iims/login（相对引用会变成 /iims/iims/login）
        resp = client.get("/iims/", follow_redirects=False)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/iims/login"

        # ② 登录成功后的 303，顺带钉住 cookie 的 Path（否则同域别的应用会收到这个 cookie）
        login_page = client.get("/iims/login")
        resp = client.post(
            "/iims/login",
            data={
                "username": "root",
                "password": "RootSecret123",
                "csrf_token": _csrf_from(login_page.text),
                "next": "/",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/iims/"
        assert "Path=/iims" in resp.headers["set-cookie"]

        # ③ 业务写操作的 303（`routes_projects._redirect`，走 deps.context_url）
        projects_page = client.get("/iims/projects")
        resp = client.post(
            "/iims/projects",
            data={
                "name": "演示项目",
                "csrf_token": _csrf_from(projects_page.text),
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/iims/projects"

        # 跟着跳一次，确认真的落在一个 200 的页面上（而不是靠断言 Location 自我安慰）
        assert client.get(resp.headers["location"]).status_code == 200


# ---------- context path：站内绝对路径的**全站**守卫 ----------
#
# 上面几条只覆盖登录页与项目列表页。cdbfc5f（支持 context path）正是**只**改了肉眼能看到的
# 那几处链接，漏掉三处"把端点当宏实参传进去"的调用（`inspect_all_card` / `host_card` /
# `schedule_card`）与一处**手写 HTML** 的兜底页，于是 `/iims` 部署下：
#
#   `POST /projects/<slug>/inspect/http`（**一键巡检**的表单 action 少了前缀）→ 404
#
# 那种失败在测试里看不出来（测试全在前缀为空的根路径部署下跑），在浏览器里也只是一句
# "Not Found"。所以这里不再逐条列举链接，而是**真的抓一遍站内页面**，把每一条根相对
# URL 都验一次前缀 —— 新增页面/卡片时它自动跟着覆盖。


#: 抓取时只看这几个属性——它们才是"浏览器会照着去请求的地址"。
_URL_ATTRS = (
    # (标签, 属性)；正则不做 HTML 解析，够用且不受转义影响（属性值是双引号包裹的原文）。
    ("form", "action"),
    ("a", "href"),
    ("link", "href"),
    ("script", "src"),
    ("img", "src"),
    ("iframe", "src"),
)

#: 不以 ``/`` 开头的地址（外链、锚点、mailto、javascript:、协议相对 URL）都不是"站内绝对路径"，
#: 与 context path 无关。
_NOT_ROOT_RELATIVE = ("//", "#", "mailto:", "javascript:", "data:", "http:", "https:")


def _seed_context_world(app):
    """在 ``_context_app`` 造好的库里放一份最小世界：超管 + 一个项目（含各类子资源）+ 一个轮次。

    有数据才渲染得出"每行的编辑/删除"这类带端点的表单——空列表页只有"新建"那一个入口；
    有一个 ``skipped`` 轮次才抓得到 ``/runs/{id}``（轮次详情页也是站内链接密集的一页）。
    """
    from iims_server.core import auth as core_auth
    from iims_server import db, paths
    from iims_server.dao import host_monitor as host_dao
    from iims_server.dao import inspection_runs as runs_dao
    from iims_server.dao import instances as instances_dao
    from iims_server.dao import projects as projects_dao
    from iims_server.dao import targets as targets_dao
    from iims_server.dao import users as users_dao
    from iims_server.dao.scope import all_scope

    conn = db.connect(paths.db_file())
    users_dao.create(
        conn,
        username="root",
        password_record=core_auth.make_password_record("RootSecret123"),
        is_superadmin=True,
    )
    project = projects_dao.create(all_scope(), conn, name="演示项目")
    targets_dao.create(
        all_scope(), conn, project_id=project.slug,
        name="演示检查项", url="https://example.com", expected_status=200,
        timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
    )
    instances_dao.create(
        all_scope(), conn, project_id=project.slug,
        name="演示实例", kind="mysql", host="127.0.0.1", port=3306,
        username="root", password="secret123", database="testdb",
        timeout_seconds=5.0, enabled=True, note="",
        master_key=app.state.master_key,
    )
    host_dao.upsert_asset(all_scope(), conn, project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")
    run_id = runs_dao.create(project.slug, "http", "root", conn=conn)
    runs_dao.mark_skipped(run_id, "测试用：跳过本次", conn=conn)
    conn.close()
    return project, run_id


def _login_as_root(client) -> None:
    """用登录页隐藏域里的 CSRF 走一遍真实登录（cookie 里的那个值不算数）。"""
    page = client.get("/iims/login")
    resp = client.post(
        "/iims/login",
        data={
            "username": "root",
            "password": "RootSecret123",
            "csrf_token": _csrf_from(page.text),
            "next": "/",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.status_code


def _internal_urls(html: str) -> list[tuple[str, str]]:
    """收出页面里会指向**本站**的根相对地址：``[(标签, 地址), …]``。

    只认 ``/`` 开头且不是 ``//`` 的地址——那才是"少了前缀就去到应用根路径之外"的那一类。
    """
    import re

    found: list[tuple[str, str]] = []
    for tag, attr in _URL_ATTRS:
        pattern = re.compile(
            rf"<{tag}\b[^>]*?\b{attr}=\"([^\"]*)\"", re.IGNORECASE
        )
        for value in pattern.findall(html):
            value = value.strip()
            if not value.startswith("/") or value.startswith(_NOT_ROOT_RELATIVE):
                continue
            found.append((tag, value))
    return found


def test_context_path_no_internal_url_is_missing_the_prefix(monkeypatch, tmp_path):
    """**全站**守卫：``context_path=/iims`` 时页面里不许出现没带前缀的根相对 URL。

    做法是从首页起按链接广度优先抓一遍站内页面（预算 60 页，跳过 ``/api/``），把每个页面
    的 ``form@action`` / ``a@href`` / ``link@href`` / ``script@src`` 全部收集起来验前缀。

    为什么不逐条列举链接：cdbfc5f 那次回归就是"列举式断言"漏掉的——被漏掉的四处都不在
    任何既有断言里。抓取式守卫对**新增页面**同样有效，代价只是几十次内部 GET。

    断言里带上"是哪一页的哪个地址"，失败时直接能看到该改哪个模板/路由。
    """
    from urllib.parse import urljoin

    from fastapi.testclient import TestClient

    prefix = "/iims"
    app = _context_app(tmp_path, monkeypatch, prefix)
    project, run_id = _seed_context_world(app)

    with TestClient(app) as client:
        _login_as_root(client)

        seen: set[str] = set()
        queue = [
            prefix + "/",
            prefix + "/projects",
            f"{prefix}/projects/{project.slug}",
            f"{prefix}/runs/{run_id}",
        ]
        offenders: list[str] = []
        fetched = 0
        while queue and fetched < 60:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            resp = client.get(url, follow_redirects=False)
            fetched += 1
            # 只验**渲染出来的 HTML 页面**：重定向（303）、404、文件下载、JSON API 都不含
            # 需要前缀的链接。
            if resp.status_code != 200 or "text/html" not in resp.headers.get("content-type", ""):
                continue
            for tag, value in _internal_urls(resp.text):
                if not value.startswith(prefix):
                    offenders.append(f"{url} 里的 <{tag}> 指向 {value}")
                nxt = urljoin(url, value).split("#")[0]
                if nxt not in seen and "/api/" not in nxt:
                    queue.append(nxt)

        assert fetched >= 10, f"抓取式守卫几乎没抓到页面（只 {fetched} 页），它已经失去意义"
        assert not offenders, (
            "context_path 部署下这些站内地址少了前缀，浏览器会打到应用根路径之外：\n  "
            + "\n  ".join(offenders)
        )



def test_context_path_sweeps_legacy_root_path_cookies(monkeypatch, tmp_path):
    """**老浏览器自愈**：`cdbfc5f` 之前写下的 ``Path=/`` 旧 cookie 必须被顺手清掉。

    不清的后果就是"本地起来后登录一直跳回登录页"：``/iims/...`` 的请求会同时带新旧两个
    同名 cookie，服务端解析到的是**旧的那个** ⇒ 登录 POST 即使成功（303），下一个请求也认不出
    会话、又被弹回登录页；CSRF 那一份取错还会先吃一个 400。重复登录多少次都没用，
    ``logout`` 按新 path 删也删不到它 —— 只能手清浏览器 cookie 才恢复。

    这条用例**真的把旧 cookie 放回去**（挂在 ``Path=/`` 上，与真实浏览器一致），
    所以它同时钉住"400"与"303 回环"两个症状。
    """
    from fastapi.testclient import TestClient

    app = _context_app(tmp_path, monkeypatch, "/iims")
    _seed_context_world(app)

    with TestClient(app) as client:
        # 模拟"改动前就在用的那个浏览器"：会话与 CSRF 两个 cookie 都挂在 Path=/ 上。
        # `domain` 必须与 TestClient 的基址（testserver）一致：`http.cookiejar` 按
        # (domain, path, name) 三元组匹配删除，domain 对不上时服务端发的删除头就落不到它身上。
        client.cookies.set("iims_session", "LEGACY_ROOT_PATH", domain="testserver", path="/")
        client.cookies.set("iims_csrf", "LEGACY_ROOT_PATH", domain="testserver", path="/")

        # 登录页这一次就该把旧 path 的那两个删掉（响应头是可断言的契约）
        page = client.get("/iims/login")
        deleted = {
            header.split("=", 1)[0]
            for header in page.headers.get_list("set-cookie")
            if "Max-Age=0" in header and "Path=/;" in header
        }
        assert deleted == {"iims_session", "iims_csrf"}, (
            f"登录页没有清掉历史 Path=/ 的 cookie，实际只发了：{deleted}"
        )

        # 旧的那份被清掉之后，登录必须真的能进去（不清的话这里先 400：CSRF cookie 取到旧的）
        _login_as_root(client)
        # 不再被弹回登录页（旧 cookie 还在的话这里是 303）。
        # ⚠️ 必须 `follow_redirects=False`：默认会跟着 303 跳到登录页，而登录页本身也是 200，
        # 断言就恒真了 —— 这条用例第一版正是在这里空跑。
        assert client.get("/iims/", follow_redirects=False).status_code == 200


def test_context_path_reauth_lands_on_single_prefixed_page(monkeypatch, tmp_path):
    """回归 issue #1：再鉴别成功后的 303 只能带**一层**前缀。

    ``require_recent_reauth`` 早期把 ``Referer`` / ``request.url.path``（在 context_path
    部署下已含 ``/iims``）原样当作 ``next_path``，下游 ``context_url()`` 又补一次 ⇒
    ``/iims/iims/admin/grants`` → 404。

    断言用**字面值**而不是"以 /iims 开头"：双前缀同样以 ``/iims`` 开头，前缀检查抓不到。
    """
    from fastapi.testclient import TestClient

    from iims_server import db, paths

    app = _context_app(tmp_path, monkeypatch, "/iims")
    _seed_context_world(app)

    with TestClient(app) as client:
        _login_as_root(client)

        # 把再鉴别窗口打到过期（等价于"距上次鉴别超过 5 分钟"，不 sleep）
        conn = db.connect(paths.db_file())
        conn.execute("UPDATE session SET reauth_at = '2000-01-01T00:00:00+08:00'")
        conn.commit()
        conn.close()

        page = client.get("/iims/admin/grants")
        assert page.status_code == 200
        resp = client.post(
            "/iims/admin/grants",
            data={
                "csrf_token": _csrf_from(page.text),
                "user_id": "u-missing",  # 再鉴别闸门在 target 校验之前，用不存在的 id 即可
                "project_id": "",
                "role_code": "viewer",
            },
            # 真实浏览器提交表单必带 Referer，这正是生产上走的那条分支
            headers={"referer": "http://testserver/iims/admin/grants"},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == "/iims/reauth?next=/admin/grants"

        reauth_page = client.get(resp.headers["location"])
        assert reauth_page.status_code == 200
        # 隐藏域回填的 next 也必须是不带前缀的形态，否则下一次提交又双前缀
        assert 'name="next" value="/admin/grants"' in reauth_page.text

        done = client.post(
            "/iims/reauth",
            data={
                "csrf_token": _csrf_from(reauth_page.text),
                "password": "RootSecret123",
                "next": "/admin/grants",
            },
            follow_redirects=False,
        )
        assert done.status_code == 303
        assert done.headers["location"] == "/iims/admin/grants"
        assert client.get("/iims/admin/grants").status_code == 200


def test_reauth_strips_prefixed_next_from_form(monkeypatch, tmp_path):
    """防御分支：表单里带前缀的 ``next``（历史书签 / 外部构造）也只补一次前缀。

    这条不依赖 ``require_recent_reauth``——直接提交带前缀的 next，模拟"改动前生成的
    隐藏域值"仍在用户浏览器里回放的情形。
    """
    from fastapi.testclient import TestClient

    app = _context_app(tmp_path, monkeypatch, "/iims")
    _seed_context_world(app)

    with TestClient(app) as client:
        _login_as_root(client)
        page = client.get("/iims/reauth?next=/iims/admin/grants")
        assert page.status_code == 200
        assert 'name="next" value="/admin/grants"' in page.text

        done = client.post(
            "/iims/reauth",
            data={
                "csrf_token": _csrf_from(page.text),
                "password": "RootSecret123",
                "next": "/iims/admin/grants",
            },
            follow_redirects=False,
        )
        assert done.status_code == 303
        assert done.headers["location"] == "/iims/admin/grants"
