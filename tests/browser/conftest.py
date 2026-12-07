# tests/browser/conftest.py
"""浏览器自动化车道的夹具：**真 uvicorn 子进程** + Playwright。

**为什么不用 `server_app`（FastAPI `TestClient`）**：它跑在测试**进程内**、走 ASGI 直调、
**不监听任何端口** —— 真实 Chromium 连不上。本车道必须真起一个 HTTP 服务。

四条硬约束（改这块之前先读）：

1. **数据隔离要跨进程**：`tests/conftest.py` 的 autouse 夹具用 `monkeypatch.setenv`，
   只影响**本进程**；uvicorn 是**子进程** ⇒ 这里必须把 `IIMS_DATA_DIR` /
   `IIMS_SECRET_KEY_PATH` **显式传给它**（与 `scripts/smoke_server.py::_child_env` 同款）。
   守卫：`test_server_lane.py::test_live_server_uses_an_isolated_data_dir` 从页面上反证。
2. **`IIMS_COOKIE_SECURE=0` 不能省**：`iims_server/web/asgi.py` 的 `cookie_secure` **默认 True**
   （生产 https 姿态），而本车道走 `http://127.0.0.1` ⇒ 会话 cookie 带 `Secure`、
   **浏览器不会回传** ⇒ **登录永远失败**，症状还是最迷惑人的"看起来登录成功但仍未登录"
   （`docs/dev/server-ops.md` §7.2 记过同一个坑）。**仅本地 http 调试，不是生产姿态。**
3. **绝不连真实目标**：一键巡检会去连 HTTP 检查项 / 数据库实例 / 主机。本车道的用例
   **只造空项目**（三类对象都没有）⇒ 三个引擎都无事可做，只产出一份空报告，**不发任何外部请求**
   （AGENTS.md §2 第 2 条）。要测"有数据"的场景，用**假引擎**注入
   （与 `tests/test_server_report_merge.py` 同款），或只走到"页面能打开"为止。
4. **opt-in**：缺 Chromium 时 `pytest.skip`（而不是让默认套件红）。默认命令用
   `-m "not browser"` 排除本车道。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

#: 超管账号（`iims-server init` 建的那个）。
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "RootSecret123"

#: 项目页上的三张巡检卡片文案（用例与自检共用，避免多处硬编码漂移）。
INSPECTION_CARDS = ("应用巡检", "数据库巡检", "主机巡检")

#: 只在浏览器车道里建的**普通用户**（权限可见性用例用；绝不用于生产）。
VIEWER_USERNAME = "browser-viewer"
#: 管理员在页面上设的**初始**口令（会被强制改掉，见下面的 `login_as_viewer`）。
VIEWER_INITIAL_PASSWORD = "ViewerInitial123"
#: 首登改密后的**最终**口令（用例本体用这个登录）。
VIEWER_PASSWORD = "ViewerSecret123"


def free_port() -> int:
    """要一个空闲端口（与 `scripts/smoke_server.py::free_port` 同款）。

    刻意不用固定端口：开发机上 8642 可能被另一个 compose 占着，而"端口被占"这种失败
    在浏览器车道里会表现成"服务起不来"，排查方向完全被带偏。
    """
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_http(url: str, *, timeout: float = 30.0):
    """轮询到能 GET 为止，返回首个成功响应；超时抛 ``RuntimeError``。

    `proxies={"http": None, "https": None}`：显式绕开环境里的 HTTP(S)_PROXY —— 回环地址走代理
    会得到 502/超时，症状像"服务没起来"。
    """
    import requests

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return requests.get(url, timeout=2, proxies={"http": None, "https": None})
        except Exception as exc:  # noqa: BLE001 —— 还没起来就是正常路径
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"服务在 {timeout}s 内没起来：{url}（最后一次错误：{last}）")


def child_env(workdir: Path) -> dict:
    """子进程环境：数据目录/密钥全指向临时目录，口令只从环境变量给。

    与 `scripts/smoke_server.py::_child_env` 同款；`IIMS_COOKIE_SECURE=0` 见模块说明第 2 条。
    """
    env = dict(os.environ)
    env.update(
        {
            "IIMS_DATA_DIR": str(workdir / "data"),
            "IIMS_SECRET_KEY_PATH": str(workdir / "etc" / "secret.key"),
            # 口令**只**进环境变量，绝不进 argv
            "IIMS_ADMIN_PASSWORD": ADMIN_PASSWORD,
            # http 本地调试：Secure cookie 不回传（见模块说明第 2 条）
            "IIMS_COOKIE_SECURE": "0",
            "PYTHONPATH": str(ROOT),
        }
    )
    return env


def run_cli(args: list[str], env: dict) -> None:
    """在**子进程**里跑 `python -m iims_server …`（本进程的 env 补丁传不过去）。

    失败时把 stderr 带进断言消息：`init` 的失败原因（口令不合规、目录不可写）全在那里。
    """
    result = subprocess.run(
        [sys.executable, "-m", "iims_server", *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, f"iims-server {' '.join(args)} 失败：{result.stderr}"


@pytest.fixture(scope="session")
def live_server_workdir(tmp_path_factory):
    """仅供浏览器车道预置不触发采集的临时数据。"""
    return tmp_path_factory.mktemp("browser-live")


@pytest.fixture(scope="session")
def live_server(live_server_workdir):
    """起一个**真** uvicorn（回环 + 空闲端口 + 临时数据目录 + 单 worker），返回 base_url。

    session 级：服务只起一次（起服务比起浏览器还慢）；用例之间靠"各建各的项目"隔离数据。
    """
    pytest.importorskip("uvicorn")
    workdir = live_server_workdir
    env = child_env(workdir)
    # 初始化：数据目录 + 库 + 密钥 + 首个超管
    run_cli(["init", "--username", ADMIN_USERNAME], env)

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    # 输出落**文件**而不是 PIPE：没人读 PIPE 时写满缓冲区会卡死 uvicorn；
    # 落文件还能在用例失败时原样打印出来排障。
    log_path = workdir / "uvicorn.log"
    with log_path.open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "iims_server.web.asgi:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workers",
                "1",  # 单 worker 是硬约束（进程内调度器）
                "--log-level",
                "warning",
            ],
            cwd=str(ROOT),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            try:
                wait_for_http(f"{base}/healthz")
            except RuntimeError as exc:
                raise AssertionError(
                    f"{exc}\n--- uvicorn.log ---\n{log_path.read_text(encoding='utf-8')[-2000:]}"
                ) from exc
            yield base
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
                server.kill()


@pytest.fixture(scope="session")
def base_url(live_server) -> str:
    """**覆盖** `pytest-playwright` 的同名夹具 ⇒ 用例里可以写 `page.goto("/login")`。

    这样就不需要 `--base-url` 命令行参数，也不需要每个用例自己拼绝对地址。
    """
    return live_server


@pytest.fixture(scope="session")
def browser():
    """session 级 Chromium（起一次很贵；隔离靠 function 级的 context）。"""
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 —— 没装浏览器是可预期的环境问题
            pytest.skip(
                "没有可用的 Chromium（先跑 `.venv311/bin/python -m playwright install chromium`）："
                f"{exc}"
            )
        yield instance
        instance.close()


@pytest.fixture
def page(browser, base_url):
    """**function 级** context + page：cookie / localStorage 全干净。

    隔离单位是 context（不是重启浏览器）：`browser` 是 session 级的，而每个用例拿到全新的
    存储状态。
    """
    context = browser.new_context(base_url=base_url)
    page = context.new_page()
    yield page
    context.close()


def login(page, username: str, password: str = ADMIN_PASSWORD) -> None:
    """走**真实登录表单**：CSRF 从隐藏域取，**不**读 cookie。

    为什么必须从隐藏域取：读 cookie 会让"登录页隐藏域渲染成空值"这类缺陷在测试里隐身
    （`tests/conftest.py::login` 的同一决定）。
    """
    page.goto("/login")
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


@pytest.fixture
def logged_in_page(page):
    """已登录超管的 page。"""
    login(page, ADMIN_USERNAME, ADMIN_PASSWORD)
    page.goto("/")
    assert "系统概览" in page.content(), "登录后没有落到首页（看 uvicorn.log 与 IIMS_COOKIE_SECURE）"
    return page


# ---------- 普通用户（权限可见性用例用）----------


def create_plain_user(page, username: str, password: str) -> None:
    """经**管理页真实表单**建一个普通用户（幂等：已存在就跳过）。

    ⚠️ 字段以 `templates/admin_users.html` 为准：`username` / `display_name` /
    `password` / `confirm_password`。刻意**不**跨进程直连子进程的库去塞 `password_record` ——
    那绕开了真实业务路径（而且会引入"测试进程碰子进程库"的怪异耦合）。
    """
    page.goto("/admin/users")
    if username in page.content():
        return
    form = page.locator('form[action="/admin/users"]')
    form.locator('input[name="username"]').fill(username)
    form.locator('input[name="password"]').fill(password)
    form.locator('input[name="confirm_password"]').fill(password)
    form.locator('button[type="submit"]').click()
    assert username in page.content(), "新用户没出现在用户列表里"


def grant_project_role(page, username: str, project_id: str, role_code: str) -> None:
    """经**授权页真实表单**把角色授给某人（`templates/admin_grants.html` 的三个 `select`）。"""
    page.goto("/admin/grants")
    form = page.locator('form[action="/admin/grants"]')
    form.locator('select[name="user_id"]').select_option(label=username)
    form.locator('select[name="project_id"]').select_option(project_id)
    form.locator('select[name="role_code"]').select_option(role_code)
    form.locator('button[type="submit"]').click()


#: module 级：首登改密只需做一次（`live_server` 是 session 级，账号只建一次）。
_VIEWER_READY = False


def change_own_password(page, current: str, new: str) -> None:
    """走 `/me` 的改密表单（字段：`current_password` / `new_password` / `confirm_password`）。

    为什么需要它：**管理员代设的密码一律被要求首登改密**
    （`routes_admin.py::create_user` 里 `must_change_password=True`，这是刻意的安全默认），
    不改密的话登录后会被统一处理器弹到 `/me`，后面所有页面断言都会落在错误页上。
    """
    page.goto("/me")
    form = page.locator('form[action="/me"]').first
    form.locator('input[name="current_password"]').fill(current)
    form.locator('input[name="new_password"]').fill(new)
    form.locator('input[name="confirm_password"]').fill(new)
    form.locator('button[type="submit"]').click()
    # 改密成功 → 303 到 /me?changed=1，渲染「密码已更新。」且不再处于强制改密态。
    # 旧断言 `... or True` 恒真、什么都没验；这里钉住真实成功标志，调用方再据此重新登录。
    page.wait_for_url("**/me?changed=1", timeout=5000)
    assert "密码已更新。" in page.content(), "改密成功后没看到「密码已更新。」提示"


def login_as_viewer(page) -> None:
    """登录普通用户；**第一次**先替它完成强制改密。"""
    global _VIEWER_READY
    if _VIEWER_READY:
        login(page, VIEWER_USERNAME, VIEWER_PASSWORD)
        return
    login(page, VIEWER_USERNAME, VIEWER_INITIAL_PASSWORD)
    if "/me" in page.url:
        change_own_password(page, VIEWER_INITIAL_PASSWORD, VIEWER_PASSWORD)
        page.context.clear_cookies()
        login(page, VIEWER_USERNAME, VIEWER_PASSWORD)
    else:  # pragma: no cover - 策略变更后的兜底（没被要求改密）
        page.context.clear_cookies()
        login(page, VIEWER_USERNAME, VIEWER_INITIAL_PASSWORD)
    _VIEWER_READY = True


@pytest.fixture
def viewer_page(browser, base_url):
    """一个**普通用户**（无超管、初始无任何项目角色）的 page。

    用例需要"看得见但权限不足"时，自己用 `grant_project_role` 授权 —— 授权是**用例的语义**，
    不该塞进夹具里（否则夹具一改，好几条用例的"前因"就悄悄变了）。

    ⚠️ **必须自带 context，不能复用 `page` 夹具**：`logged_in_page` 也要 `page`，两者会拿到
    **同一个 page 对象**，于是后建的那个夹具会用**自己账号再登录一次**，把先建的会话顶掉。
    症状极其隐蔽 —— 夹具里的断言在"被顶掉之前"全都通过，只有用例本体突然以**超管身份**
    跑（越权用例拿到 200、按钮全渲染），看起来像权限实现坏了。真实发生过一次。
    所以这里：建账号用**一次性**管理员 context，被测会话用**另一个** context。
    """
    admin_context = browser.new_context(base_url=base_url)
    try:
        admin_page = admin_context.new_page()
        login(admin_page, ADMIN_USERNAME, ADMIN_PASSWORD)
        create_plain_user(admin_page, VIEWER_USERNAME, VIEWER_INITIAL_PASSWORD)
    finally:
        admin_context.close()

    context = browser.new_context(base_url=base_url)
    page = context.new_page()
    try:
        login_as_viewer(page)
        # ⚠️ 别断言「系统概览」：那个区块**只对超管渲染**（`templates/index.html` 里的角色分支），
        # 普通用户首页是「我的项目」。断言两处角色无关的锚点才稳。
        assert "我的项目" in page.content(), "普通用户登录后没落到首页（是不是又被要求改密了？）"
        assert VIEWER_USERNAME in page.content(), "首页没有显示当前登录用户"
        # 反向护栏：这一条直接钉住"会话没被别的夹具顶成超管"（见上面的夹具说明）。
        assert "系统概览" not in page.content(), "viewer 会话是超管身份（会话被顶掉了）"
        yield page
    finally:
        context.close()
