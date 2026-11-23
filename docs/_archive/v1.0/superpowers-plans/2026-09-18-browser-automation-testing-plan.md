# 浏览器自动化测试（可选车道）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 用**真实 Chromium** 跑通 IIMS Web 的关键用户旅程（登录 → 建项目 → 配项目 → 一键巡检 → 看/下报告），作为**可选车道**补上"HTTP 层冒烟看不到的渲染与交互缺陷"。

**Architecture:** Playwright（sync API）+ **真 uvicorn 子进程**（临时数据目录、回环端口）。**不**用 FastAPI `TestClient`——它跑在测试进程内、**不监听端口**，真实浏览器连不上。

**Tech Stack:** Python 3.11 / Playwright 1.63 / pytest-playwright 0.9 / uvicorn（均已在 `.venv311` 里）

**Spec:** `docs/superpowers/specs/2026-09-18-browser-automation-testing-design.md`（⚠️ 该 spec 有几处过时事实，见文末 §8）

---

## 0. 修订记录（2026-09-18 评审）

原稿（`397eb974…`）的**地基（夹具机制）不成立**，且**几乎每条选择器/路由都与仓库不符** —— 照抄会一条都跑不过。
逐条修正如下，**实施时以本文为准**。

| # | 原稿写法 | 实际后果（已逐条读码核对） | 本版修正 |
| --- | --- | --- | --- |
| **A1** | "与现有 `server_app` 夹具集成"；`page.goto("/login")` | `server_app` 是 **FastAPI `TestClient`**：**进程内 ASGI、不监听端口**，真实 Chromium 连不上。且 `page.goto` 需要**绝对 URL**（没有 `base_url` 时传 `"/login"` 直接报错） | 新增 `live_server` 夹具：**真起 uvicorn 子进程**（回环 + 空闲端口 + 临时数据目录），`wait_for_http` 探活后就绪；由 `base_url` 夹具提供地址。**这是整条车道的地基** |
| **A2** | `with async_playwright()` + 同步 `@pytest.fixture` + `async def` 测试 | 三者不能混：同步夹具里拿到的是协程管理器；`async def` 测试需要 `pytest-asyncio`（**本仓库没装**，也不该为它装） | 全改 **sync API**（`playwright.sync_api.sync_playwright`）+ 普通 `def` 测试 |
| **A3** | "每个用例独立浏览器实例"（注释又说 session 复用） | 自相矛盾；每用例起一次 Chromium 会把 20+ 用例拖到分钟级 | 明确：**browser = session 级**（贵，起一次）；**context/page = function 级**（cookie/localStorage 全干净）。隔离靠 context，不靠重启浏览器 |
| **A4** | `tests/browser/scripts/test_*.py` + `scripts/__init__.py` | 仓库既有约定是 `tests/test_server_*.py`（`docs/dev/testing.md` §1）；`scripts/` 这一层没有任何作用（浏览器测试不是脚本） | 改 `tests/browser/test_server_*.py`，删掉 `scripts/` 层 |
| **A5** | Task 1 新增 `[browser]` 依赖 | **工作区已经改好了**（`pyproject.toml` 未提交 diff 里就是那 4 行），`.venv311` 也装了 playwright 1.63 / pytest-playwright 0.9 | Task 1 记为**部分已完成**；补上**marker 登记**，并把"不把 `tests.browser` 打进 packages"写成可执行断言。依赖与计划已随 `6f1dc2e` 入库 |
| **A6** | 用 `admin` / `wrong_password`，断言 `.error-message` 含「密码错误」 | ① 库里**没有** `admin`（`init` 建的是 `root`）；② 文案是**统一的**「用户名或密码错误」（`auth.py:89`，刻意不区分哪个错）；③ **没有 `.error-message`** —— 模板是 `<div class="alert error">` | 用真实账号/文案/class；并**新增一条**"用户名不存在与密码错误文案一致"的断言（把这条安全设计用页面钉住） |
| **A7** | CSRF 用例：改 token 后提交，期望 **403** | 逻辑写反（改完**仍然**提交了一个 token），且服务端失败是 **400**（`deps.check_csrf`）不是 403；断言里 `page.response is None or …` 又恒真 | 改成**清空**隐藏域后提交，断言"回到 400 且**没有**登录成功"，去掉恒真兜底 |
| **A8** | `click('a[href="/logout"]')` | 登出是 **POST 表单**（`base.html`），没有 `<a>`；GET 会 405 | 点表单按钮；再断言"登出后访问 `/` 被送回 `/login`" |
| **A9** | 登录后 `assert "/dashboard" in url` | 跳的是 `next`（默认 `/`），首页标题是**「系统概览」**；`/dashboard` 是**别的项目**的路径 | 断言落在 `/` 且页面含「系统概览」 |
| **A10** | `/projects/new`、`/projects/待编辑项目/edit`、`/projects/演示项目/targets/new` | 这些路由**都不存在**：建项目是**列表页内嵌表单**（`POST /projects`）；改名是详情页表单（`POST /projects/{slug}`）；检查项页是 `/projects/{slug}/targets`。而且**中文项目名不能当 slug 用**（路由按 slug 走） | 全换真实路由；**一律用 slug**（`p-xxxx`），中文名只用于文本断言 |
| **A11** | 删除用 `button[data-action="delete"]` + 「确认删除」弹层 | 模板里**没有** `data-action`、**没有**确认弹层 —— 是普通表单 + 原生 `onsubmit="confirm(...)"` | 用表单提交 + `page.on("dialog", lambda d: d.accept())` 处理原生确认框 |
| **A12** | 巡检：`click('button[data-action="run-inspection"]')` → 等 `.inspection-result` | 真实链路完全不同：**「一键巡检」是 POST 表单**，提交后 **303 → `/runs/{id}`**；进度由页内 JS 每 3s 轮询 `/runs/{id}/status.json`，状态一变就 `location.reload()`。**没有** `.inspection-result` | 按真实链路写：提交表单 → 断言落在 `/runs/<id>` → 等徽标从「运行中」变成终态 → 报告在 `/runs/<id>/report` |
| **A13** | `/reports`、`/reports/preview/*`、`tr.report-row`、`data-action="download-report"` | **都不存在**。真实入口：轮次详情页「下载本轮报告」→ `/runs/{id}/report`；历史报告 → `/projects/{slug}/reports`（列表 ↔ `/projects/{slug}/reports/{filename}`） | 换真实入口，下载用 `expect_download()` |
| **A14** | 口令用例直接断言页面无 `TestP@ss123` + 有「已设置」 | 该用例**没有先建实例**（依赖别的用例残留数据）⇒ 假绿/假红都可能；而且真正的边界还包括**密文也不能出现** | 用例内**先建实例**（含口令）再断言：明文**与** `v1.` 密文都不出现、且出现「已设置」三态 |
| **A15** | 用 `logged_in_page`（root）断言 403 | 用 root 打永远不会 403 ⇒ **恒假**；且服务端越权是 **404**（统一口径，无存在性 oracle） | 用**真实 viewer 账号**：断言 viewer 看不到巡检按钮、看到权限说明；越权路由期望 **404** |
| **A16** | `count() >= 0` | 恒真，等于没测 | 删；要么断言自己造的数据行数，要么断言 200 + 表头 |
| **A17** | 改 `AGENTS.md` §2 第 2/9 条 | 位置错：§2 第 2 条讲"测试绝不连真实目标"、第 9 条讲 scope-first 守卫，浏览器车道与它们关系不大；而真起 uvicorn 子进程恰恰需要一条**新**说明 | 细节写进 `docs/dev/browser-testing.md`；`AGENTS.md` 只在 §6 加命令（并写明**不在默认套件**） |
| **A18** | 自审表写"Task 4/5 删除 Chrome DevTools MCP 封装 / `BrowserOps`" | 这两样**在本仓库从来不存在**（spec 里是"计划新增"，从未落地）。写成"已删除"会让人以为删了真实代码 | 删掉这两行；自审只列真实任务 |
| **A19** | 未说明与默认 `pytest` 的关系 | 仓库现状：`tests/test_server_web_nested_forms.py` 明确写着"**真浏览器不进 pytest**（离屏/CI 没有 Chromium）"。混进默认套件会让 `pytest -q` 在没装 Chromium 的机器上红/挂 | 明确 **opt-in**：`@pytest.mark.browser` + `pytest.ini_options.markers` 登记；默认命令用 `-m "not browser"` 排除；缺 Chromium 时 **skip**（不是红） |
| **A20** | 未提"数据隔离如何跨进程生效" | `tests/conftest.py` 的 autouse 夹具用 `monkeypatch.setenv` **只影响本进程**；uvicorn 是**子进程** | `live_server` **显式把 `IIMS_DATA_DIR` / `IIMS_SECRET_KEY_PATH` 传给子进程**（与 `scripts/smoke_server.py::_child_env` 同款），并用页面上的「数据目录」反证 |
| **A23** | 未提 `IIMS_COOKIE_SECURE` | `iims_server/web/asgi.py::_cookie_secure_from_env()` 的默认是 **True**（生产 https 姿态）。浏览器车道走 `http://127.0.0.1` ⇒ 会话 cookie 带 `Secure`，**浏览器不会回传** ⇒ **登录永远失败**，而且症状是"登录成功但仍未登录"（`server-ops.md` §7.2 记过同一个坑） | `live_server` 的子进程 env **必须**带 `IIMS_COOKIE_SECURE=0`（与 `docker-compose.yml` 内网 HTTP 场景同款），并在文档里写明这是**本地 http 调试专用**、不是生产姿态 |
| **A21** | 用 `find` 之类做核验 | 命令要能直接粘贴进 bash；仓库既有形态是 `python -m pytest …` / `python -c "…"` | 核验命令统一成仓库既有形态 |
| **A22** | 以"23 个用例"当通过标准 | 用例**数量**不是质量：原稿 23 条里 4 条恒真、3 条路由不存在 ⇒ 有效覆盖远低于 23 | 自审改为**逐条对照真实路由/选择器**，并给可执行的通过判据（§7） |

**大方向（Playwright）保留；夹具机制、路由、选择器、断言、边界说明基本重写。**

---

## 1. 文件结构

**新增**

| 文件 | 职责 |
| --- | --- |
| `tests/browser/__init__.py` | 标记为包 |
| `tests/browser/conftest.py` | `live_server`（真 uvicorn 子进程）/ `base_url` / `browser` / `page` / `logged_in_page` / `viewer_page` |
| `tests/browser/test_server_login.py` | P0 登录、登出、CSRF、统一错误文案 |
| `tests/browser/test_server_projects.py` | P0 建/改/删项目、三张巡检卡片、权限可见性 |
| `tests/browser/test_server_inspection.py` | P1 一键巡检全链路（提交 → 轮次 → 轮询 → 报告） |
| `tests/browser/test_server_reports.py` | P1 历史报告列表 + 下载 + 路径穿越 |
| `tests/browser/test_server_monitoring.py` | P2 主机监控页（**不触发真 SSH**） |
| `docs/dev/browser-testing.md` | 车道说明（依赖、隔离、与冒烟的分工、排障） |

**修改**

| 文件 | 内容 |
| --- | --- |
| `pyproject.toml` | `[browser]` 已加；`[tool.pytest.ini_options]` 登记 `browser` marker |
| `AGENTS.md` §6 | 加浏览器车道命令（**写明不在默认套件**） |
| `docs/dev/testing.md` §8 | 一句话指向 `docs/dev/browser-testing.md`（细节不复制，避免漂移） |

---

## Task 1: 依赖与 marker —— ✅ 已完成

**Files:** `pyproject.toml`

- [x] **Step 1.1:`[browser]` 可选依赖**（**工作区已改好**，尚未提交）

```toml
browser = [
    "playwright>=1.40",
    "pytest-playwright>=0.5",
]
```

- [x] **Step 1.2: 登记 marker** —— 否则 `-m browser` 会报 `PytestUnknownMarkWarning`，且没人知道这条车道存在

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
markers = [
    # 浏览器自动化车道：需要真 Chromium + 真 uvicorn 子进程，**不在默认套件里**。
    # 默认命令用 `-m "not browser"` 排除；跑法见 docs/dev/browser-testing.md。
    "browser: 真实浏览器端到端用例（需 playwright install chromium）",
]
```

- [x] **Step 1.3: 装依赖与浏览器并核验**

```bash
.venv311/bin/pip install -e '.[browser]'
.venv311/bin/python -m playwright install chromium
.venv311/bin/python -c "from playwright.sync_api import sync_playwright; print('playwright OK')"
```

预期：`playwright OK`；`install chromium` 无报错（首次约 150MB）。

- [x] **Step 1.4: 确认 `tests.browser` **没有**被打进发行包**

```bash
.venv311/bin/python -c "
import tomllib, pathlib
cfg = tomllib.loads(pathlib.Path('pyproject.toml').read_text())
pkgs = cfg['tool']['setuptools']['packages']
assert not any(p.startswith('tests') for p in pkgs), pkgs
print('packages 里没有 tests.*，共', len(pkgs), '项')
"
```

- [x] **Step 1.5: 提交**

```bash
git add pyproject.toml
git commit -m "chore(test): [browser] 可选依赖 + browser marker（车道 opt-in）"
```

---

## Task 2: `tests/browser/conftest.py` —— 夹具（**整条车道的地基**）—— ✅ 已完成

**Files:**
- Create: `tests/browser/__init__.py`（空）
- Create: `tests/browser/conftest.py`

- [x] **Step 2.1: 写夹具**

```python
# tests/browser/conftest.py
"""浏览器自动化车道的夹具：**真 uvicorn 子进程** + Playwright。

为什么不用 `server_app`（FastAPI `TestClient`）：它跑在**测试进程内**、**不监听端口**，
真实 Chromium 连不上。浏览器车道必须真起一个 HTTP 服务。

三条硬约束：

1. **数据隔离要跨进程**：`tests/conftest.py` 的 autouse 夹具用 `monkeypatch.setenv`
   只影响**本进程**；uvicorn 是**子进程** ⇒ 这里显式把 `IIMS_DATA_DIR` /
   `IIMS_SECRET_KEY_PATH` 传给它（与 `scripts/smoke_server.py::_child_env` 同款）。
2. **绝不连真实目标**：一键巡检会去连 HTTP 检查项 / 数据库实例 / 主机。本车道的用例
   **只造空项目**（三类对象都没有）⇒ 三个引擎都无事可做，只产出一份空报告，
   **不发任何外部请求**（AGENTS.md §2 第 2 条）。要测"有数据"的场景，用**假引擎**
   （与 `tests/test_server_report_merge.py` 同款注入方式）。
3. **opt-in**：缺 Chromium 时 `pytest.skip`，不是让默认套件红。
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
#: 只在浏览器车道里建的**只读访客**（权限可见性用例用；绝不用于生产）。
VIEWER_USERNAME = "browser-viewer"
VIEWER_PASSWORD = "ViewerSecret123"


def free_port() -> int:
    """要一个空闲端口（与 `scripts/smoke_server.py::free_port` 同款）。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_http(url: str, *, timeout: float = 30.0):
    """轮询到能 GET 为止，返回首个成功响应。"""
    import requests

    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            return requests.get(url, timeout=2, proxies={"http": None, "https": None})
        except Exception as exc:  # noqa: BLE001 —— 没起来就是正常路径
            last = exc
            time.sleep(0.2)
    raise RuntimeError(f"服务在 {timeout}s 内没起来：{url}（最后一次错误：{last}）")


def _run_cli(args: list[str], env: dict) -> None:
    """在**子进程**里跑 `python -m iims_server …`（本进程的 env 补丁传不过去）。"""
    result = subprocess.run(
        [sys.executable, "-m", "iims_server", *args],
        cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, f"iims-server {' '.join(args)} 失败：{result.stderr}"


@pytest.fixture(scope="session")
def live_server(tmp_path_factory):
    """起一个**真** uvicorn（回环 + 临时数据目录 + 单 worker），返回 base_url。

    session 级：服务起一次，用例之间靠"各建各的项目"隔离数据。
    """
    pytest.importorskip("uvicorn")
    workdir = tmp_path_factory.mktemp("browser-live")
    env = dict(os.environ)
    env.update(
        {
            "IIMS_DATA_DIR": str(workdir / "data"),
            "IIMS_SECRET_KEY_PATH": str(workdir / "etc" / "secret.key"),
            "IIMS_ADMIN_PASSWORD": ADMIN_PASSWORD,
            # ⚠️ **必须**：asgi 的 cookie_secure 默认 True（生产 https 姿态），而本车道走
            # http://127.0.0.1 —— Secure cookie 不回传，症状是"登录成功但仍未登录"。
            # 与 docker-compose.yml 的内网 HTTP 场景同款；**仅本地调试**，不是生产姿态。
            "IIMS_COOKIE_SECURE": "0",
        }
    )
    _run_cli(["init", "--username", ADMIN_USERNAME], env)   # 数据目录 + 库 + 密钥 + 首个超管

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    log_path = workdir / "uvicorn.log"
    with log_path.open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "iims_server.web.asgi:app",
             "--host", "127.0.0.1", "--port", str(port),
             "--workers", "1", "--log-level", "warning"],
            cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        try:
            wait_for_http(f"{base}/healthz")
            yield base
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:      # pragma: no cover - 兜底
                server.kill()


@pytest.fixture(scope="session")
def base_url(live_server) -> str:
    """**覆盖** `pytest-playwright` 的 `base_url` 夹具 ⇒ 用例里可以写 `page.goto("/login")`。"""
    return live_server


@pytest.fixture(scope="session")
def browser():
    """session 级 Chromium（起一次很贵）。缺浏览器时 skip 而不是红。"""
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001 —— 没装浏览器是可预期的环境问题
            pytest.skip(f"没有可用的 Chromium（先跑 `python -m playwright install chromium`）：{exc}")
        yield instance
        instance.close()


@pytest.fixture
def page(browser, base_url):
    """**function 级** context + page：cookie/localStorage 全干净（隔离靠 context）。"""
    context = browser.new_context(base_url=base_url)
    page = context.new_page()
    yield page
    context.close()


def _login(page, username: str, password: str) -> None:
    """走**真实登录表单**：CSRF 从隐藏域取（不读 cookie，理由见 `tests/conftest.py::login`）。"""
    page.goto("/login")
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


@pytest.fixture
def logged_in_page(page):
    """已登录超管的 page。"""
    _login(page, ADMIN_USERNAME, ADMIN_PASSWORD)
    page.goto("/")
    assert "系统概览" in page.content(), "登录后没有落到首页（看 uvicorn.log）"
    return page


@pytest.fixture
def viewer_page(page):
    """只读访客的 page（权限可见性用例用）。

    账号用**超管的 HTTP 会话**经管理页建 + 授权（与 `tests/test_server_web_admin_users.py`
    同一条业务路径）；刻意**不**跨进程直连子进程的库塞 `password_record` —— 那绕开了
    真实业务路径，还会把"只能在测试进程内用"的假设带进来。
    """
    _login(page, ADMIN_USERNAME, ADMIN_PASSWORD)
    # 建用户 + 授权（用 requests 对同一个 live_server 发请求，见 Step 2.2 的助手）
    create_viewer_account(page, VIEWER_USERNAME, VIEWER_PASSWORD)
    page.context.clear_cookies()
    _login(page, VIEWER_USERNAME, VIEWER_PASSWORD)
    return page


def create_viewer_account(page, username: str, password: str) -> None:
    """经管理页建一个普通用户（供授权用例复用）。

    ⚠️ 这是本车道**唯一**会写"用户"的地方，且只在临时数据目录里跑。
    """
    page.goto("/admin/users")
    page.fill('input[name="username"]', username)
    page.fill('input[name="password"]', password)
    page.fill('input[name="confirm_password"]', password)
    page.click('form[action="/admin/users"] button[type="submit"]')
    assert username in page.content(), "新用户没出现在用户列表里"
```

> **Step 2.1 的 `create_viewer_account` 表单字段以实际模板为准**（`admin_users.html`）：
> 实施时先打开页面确认字段名（`username` / `password` / `confirm_password` / `is_superadmin`），
> **别照抄这里的猜测** —— 这正是原稿最大的毛病。

- [x] **Step 2.2: 验证夹具可导入 + 收集不报错**

```bash
.venv311/bin/python -c "import tests.browser.conftest as c; print('fixtures OK', c.live_server is not None)"
.venv311/bin/python -m pytest tests/browser -m browser --collect-only -q --ignore=tests/test_ui.py
```

> **`--ignore=tests/test_ui.py` 不能省**：`.venv311` 没有 PySide6（桌面端 extra），
> 不 ignore 会在**收集期**报错（`tests/test_ui.py` 导入 PySide6 失败），与本车道无关。

- [x] **Step 2.3: 提交**

```bash
git add tests/browser/__init__.py tests/browser/conftest.py
git commit -m "test(browser): 真 uvicorn 子进程 + Playwright 夹具（live_server/browser/page）"
```

---

## Task 3: P0 登录 / 登出 / CSRF（`test_server_login.py`）—— ✅ 已完成

**Files:** Create `tests/browser/test_server_login.py`

**真实事实**（实施时别改回去）：字段 `username` / `password` / `csrf_token`（隐藏域）；
失败文案**统一**「用户名或密码错误」（`auth.py:89`）；错误容器 `<div class="alert error">`；
登录成功跳 `next`（默认 `/`）且首页含「系统概览」；登出是 **POST** `/logout`。

```python
# tests/browser/test_server_login.py
"""P0：登录 / 登出 / CSRF（真实浏览器）。"""
from __future__ import annotations

import pytest

from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME

pytestmark = pytest.mark.browser


def test_login_page_renders(page):
    """未登录访问 /login：三个控件都在，且 CSRF 隐藏域**非空**。"""
    page.goto("/login")
    assert page.locator('input[name="username"]').is_visible()
    assert page.locator('input[name="password"]').is_visible()
    assert page.locator('input[name="csrf_token"]').input_value()


def test_login_success_lands_on_home(logged_in_page):
    assert "系统概览" in logged_in_page.content()
    assert ADMIN_USERNAME in logged_in_page.content()


def test_login_wrong_password_shows_unified_message(page):
    """密码错 ⇒ `.alert.error` 里是**统一**文案（不区分是用户名还是密码错）。"""
    page.goto("/login")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', "definitely-wrong")
    page.click('button[type="submit"]')
    alert = page.locator("div.alert.error")
    alert.wait_for()
    assert "用户名或密码错误" in alert.text_content()


def test_login_unknown_user_shows_same_message(page):
    """用户不存在与密码错误**文案一致**（防用户名枚举）—— 用页面钉住这条安全设计。"""
    page.goto("/login")
    page.fill('input[name="username"]', "no-such-user-at-all")
    page.fill('input[name="password"]', "whatever12345")
    page.click('button[type="submit"]')
    alert = page.locator("div.alert.error")
    alert.wait_for()
    assert "用户名或密码错误" in alert.text_content()


def test_login_without_csrf_is_rejected(page):
    """CSRF 隐藏域被清空 ⇒ 服务端 400，且**没有**登录成功（不是"看着像失败"）。"""
    page.goto("/login")
    page.evaluate("document.querySelector('input[name=csrf_token]').value = ''")
    page.fill('input[name="username"]', ADMIN_USERNAME)
    page.fill('input[name="password"]', ADMIN_PASSWORD)
    page.click('button[type="submit"]')
    assert "系统概览" not in page.content(), "缺 CSRF 竟然登录成功了"


def test_logout_clears_session(logged_in_page):
    """登出（POST 表单）后回 /login；再访问 / 仍被送回登录页。"""
    logged_in_page.click('form[action="/logout"] button[type="submit"]')
    logged_in_page.wait_for_url("**/login")
    logged_in_page.goto("/")
    logged_in_page.wait_for_url("**/login")
    assert "/login" in logged_in_page.url
```

- [x] **Step 3.1: 跑**

```bash
.venv311/bin/python -m pytest tests/browser/test_server_login.py -m browser -q --ignore=tests/test_ui.py
```

预期：6 条全过。失败先看 `tmp_path` 里那份 `uvicorn.log`。

- [x] **Step 3.2: 提交**

```bash
git add tests/browser/test_server_login.py
git commit -m "test(browser): P0 登录/登出/CSRF（统一错误文案 + 防用户名枚举）"
```

---

## Task 4: P0 项目与三张巡检卡片（`test_server_projects.py`）—— ✅ 已完成

**Files:** Create `tests/browser/test_server_projects.py`

**真实事实**：建项目 = `/projects` **列表页内嵌表单**（`name`/`customer`/`note`/`slug`，都是 `input`）；
改名 = 详情页表单 `POST /projects/{slug}`；删除 = 详情页表单 + **原生 confirm**；
项目页有**唯一一个**「一键巡检」按钮 + 三张只读卡片；越权一律 **404**（不是 403）。

```python
# tests/browser/test_server_projects.py
"""P0：项目建/改/删 + 三张巡检卡片 + 权限可见性。"""
from __future__ import annotations

import uuid

import pytest

pytestmark = pytest.mark.browser


def create_project(page, name: str) -> str:
    """在列表页内嵌表单里建项目，返回 slug（从详情链接里抠）。"""
    page.goto("/projects")
    page.fill('input[name="name"]', name)
    page.fill('input[name="customer"]', "浏览器测试")
    page.click('form[action="/projects"] button[type="submit"]')
    page.wait_for_url("**/projects")
    href = page.locator(f'a:has-text("{name}")').first.get_attribute("href")
    return href.rstrip("/").rsplit("/", 1)[-1]


def test_create_project_and_open_detail(logged_in_page):
    name = f"浏览器项目-{uuid.uuid4().hex[:6]}"
    slug = create_project(logged_in_page, name)
    assert slug.startswith("p-")
    logged_in_page.goto(f"/projects/{slug}")
    assert name in logged_in_page.content()


def test_detail_has_exactly_one_one_click_button(logged_in_page):
    """三张卡片都提到「一键巡检」，但**表单只有一个**（数文案会数出 5 个，见原稿的教训）。"""
    slug = create_project(logged_in_page, f"卡片-{uuid.uuid4().hex[:6]}")
    logged_in_page.goto(f"/projects/{slug}")
    for label in ("HTTP 巡检", "数据库巡检", "主机巡检"):
        assert label in logged_in_page.content(), label
    assert logged_in_page.locator(f'form[action="/projects/{slug}/inspect/http"]').count() == 1
    assert logged_in_page.locator('button:has-text("一键巡检")').count() == 1


def test_rename_project(logged_in_page):
    slug = create_project(logged_in_page, f"改名前-{uuid.uuid4().hex[:6]}")
    new_name = f"改名后-{uuid.uuid4().hex[:6]}"
    logged_in_page.goto(f"/projects/{slug}")
    form = logged_in_page.locator(f'form[action="/projects/{slug}"]')
    form.locator('input[name="name"]').fill(new_name)
    form.locator('button[type="submit"]').click()
    logged_in_page.goto(f"/projects/{slug}")
    assert new_name in logged_in_page.content()


def test_delete_project_accepts_native_confirm(logged_in_page):
    slug = create_project(logged_in_page, f"待删-{uuid.uuid4().hex[:6]}")
    logged_in_page.goto(f"/projects/{slug}")
    logged_in_page.on("dialog", lambda dialog: dialog.accept())     # 原生 confirm
    logged_in_page.click(f'form[action="/projects/{slug}/delete"] button[type="submit"]')
    logged_in_page.wait_for_url("**/projects")
    assert logged_in_page.locator(f'a[href="/projects/{slug}"]').count() == 0


def test_outsider_gets_404_not_403(viewer_page, logged_in_page):
    """viewer 对**没有授权**的项目：404（统一口径，不暴露"存在但无权"）。"""
    slug = create_project(logged_in_page, f"越权-{uuid.uuid4().hex[:6]}")
    resp = viewer_page.request.get(f"/projects/{slug}")
    assert resp.status == 404            # 不是 403
```

> **viewer 的授权**（Step 4.1）：`viewer_page` 只建了账号，**没有**任何项目角色 ⇒ 上一条用例
> 正好用它验证"无授权 = 404"。要验"授权后能看到卡片但没有按钮"，再写一条**显式授权**的用例
> （走 `/admin/grants` 页面），并在用例里先断言 200、再断言按钮数 0。

- [x] **Step 4.1: 跑**

```bash
.venv311/bin/python -m pytest tests/browser/test_server_projects.py -m browser -q --ignore=tests/test_ui.py
```

预期：全过。**失败先怀疑选择器/路由对不上** —— 以页面源码为准，别改断言迁就实现。

- [x] **Step 4.2: 提交**

```bash
git add tests/browser/test_server_projects.py
git commit -m "test(browser): P0 项目建/改/删（原生 confirm）+ 一键巡检按钮唯一性 + 越权 404"
```

---

## Task 5: P1 一键巡检全链路（`test_server_inspection.py`）—— ✅ 已完成

**Files:** Create `tests/browser/test_server_inspection.py`

**真实事实**（这组最关键，原稿全错）：按钮是 POST 表单 → **303 `/runs/{id}`**；
详情页每 3s 轮询 `/runs/{id}/status.json`，状态一变就 `location.reload()`；
报告在 `/runs/{id}/report`（**从 DB 重建**，文件名带 `_run<id>`）；
**空项目**三类对象都没有 ⇒ 秒级完成、空报告、**不连任何真实目标**。

```python
# tests/browser/test_server_inspection.py
"""P1：一键巡检的真实链路（提交 → 轮次详情 → 轮询 → 报告）。"""
from __future__ import annotations

import re
import uuid

import pytest

from tests.browser.test_server_projects import create_project

pytestmark = pytest.mark.browser


def run_one_click(page, slug: str) -> int:
    """点「一键巡检」，等它跑完，返回 run_id。"""
    page.goto(f"/projects/{slug}")
    page.click('button:has-text("一键巡检")')
    page.wait_for_url(re.compile(r"/runs/\d+$"))
    run_id = int(page.url.rstrip("/").rsplit("/", 1)[-1])

    deadline_ms = 60_000
    waited = 0
    while "运行中" in page.content() and waited < deadline_ms:
        page.wait_for_timeout(1_000)      # 页面自己每 3s 刷新一次
        waited += 1_000
    assert "运行中" not in page.content(), "轮次一直停在运行中（看 uvicorn.log）"
    return run_id


def test_one_click_inspection_flow(logged_in_page):
    slug = create_project(logged_in_page, f"巡检-{uuid.uuid4().hex[:6]}")
    run_id = run_one_click(logged_in_page, slug)

    logged_in_page.goto(f"/projects/{slug}")
    assert "上次巡检" in logged_in_page.content()
    assert f"/runs/{run_id}/report" in logged_in_page.content()


def test_run_report_is_merged_html(logged_in_page):
    """报告能下载成 HTML，且**三块分区**都在（一键巡检 = HTTP + 数据库 + 主机）。"""
    slug = create_project(logged_in_page, f"报告-{uuid.uuid4().hex[:6]}")
    run_id = run_one_click(logged_in_page, slug)
    with logged_in_page.expect_download() as info:
        logged_in_page.goto(f"/runs/{run_id}/report")
    download = info.value
    assert download.suggested_filename.endswith(".html")
    text = download.path().read_text(encoding="utf-8")
    assert "主机巡检" in text
    assert "数据库巡检" in text


def test_status_endpoint_is_reachable(logged_in_page, base_url):
    """页面 JS 依赖的轮询接口本身可达；坏了页面会永远停在"运行中"。"""
    import requests

    slug = create_project(logged_in_page, f"轮询-{uuid.uuid4().hex[:6]}")
    run_id = run_one_click(logged_in_page, slug)
    payload = requests.get(f"{base_url}/runs/{run_id}/status.json", timeout=5).json()
    assert set(payload) >= {"status", "done", "total", "kind"}
    assert payload["status"] in ("ok", "fail")
```

- [x] **Step 5.1: 跑**

```bash
.venv311/bin/python -m pytest tests/browser/test_server_inspection.py -m browser -q --ignore=tests/test_ui.py
```

预期：全过。卡在"运行中"就去看 `uvicorn.log`（多半是去连了真实目标 —— 那说明用例不空）。

- [x] **Step 5.2: 提交**

```bash
git add tests/browser/test_server_inspection.py
git commit -m "test(browser): P1 一键巡检全链路（303→轮询→三合一报告下载）"
```

---

## Task 6: P1 历史报告 + P2 主机监控 —— ✅ 已完成

**Files:** Create `tests/browser/test_server_reports.py`、`tests/browser/test_server_monitoring.py`

- [x] **Step 6.1: 历史报告**（真实入口 `/projects/{slug}/reports`；每轮重建的报告**不**在列表里）

```python
pytestmark = pytest.mark.browser


def test_archived_reports_list_and_download(logged_in_page):
    from tests.browser.test_server_inspection import run_one_click

    slug = create_project(logged_in_page, f"历史-{uuid.uuid4().hex[:6]}")
    run_one_click(logged_in_page, slug)                 # 跑一轮 ⇒ 当天的按日报告落盘
    logged_in_page.goto(f"/projects/{slug}/reports")
    assert "历史报告" in logged_in_page.content()
    with logged_in_page.expect_download() as info:
        logged_in_page.locator('a:has-text("下载")').first.click()
    assert info.value.suggested_filename.endswith(".html")


def test_archived_report_path_traversal_blocked(logged_in_page):
    """借下载口读报告目录之外的文件必须 404（安全回归，UI 路径也钉一遍）。"""
    slug = create_project(logged_in_page, f"穿越-{uuid.uuid4().hex[:6]}")
    resp = logged_in_page.request.get(f"/projects/{slug}/reports/..%2F..%2Fsecret.key")
    assert resp.status == 404
```

- [x] **Step 6.2: 主机监控**（**不触发真 SSH**：只到"新增主机 → 详情 → 采集页"）

```python
def test_add_host_and_open_pages_without_collecting(logged_in_page):
    slug = create_project(logged_in_page, f"主机-{uuid.uuid4().hex[:6]}")
    logged_in_page.goto(f"/projects/{slug}/monitoring")
    # 主机表单页的真实路径与字段以项目监控页上的链接为准（实施时先看页面）
    logged_in_page.goto(f"/projects/{slug}/monitoring/hosts/new")
    logged_in_page.fill('input[name="ip"]', "10.0.0.9")
    logged_in_page.click('button[type="submit"]')
    logged_in_page.wait_for_url(f"**/projects/{slug}/monitoring/hosts/10.0.0.9")
    assert "10.0.0.9" in logged_in_page.content()
    logged_in_page.goto(f"/projects/{slug}/monitoring/collect")
    assert "采集主机指标" in logged_in_page.content()     # **只看页面**，绝不点提交
```

- [x] **Step 6.3: 跑 + 提交**

```bash
.venv311/bin/python -m pytest tests/browser -m browser -q --ignore=tests/test_ui.py
git add tests/browser/test_server_reports.py tests/browser/test_server_monitoring.py
git commit -m "test(browser): P1 历史报告（含路径穿越）+ P2 主机监控页（不触发真 SSH）"
```

---

## Task 7: 文档（`docs/dev/browser-testing.md` + 索引）—— ✅ 已完成

**Files:** Create `docs/dev/browser-testing.md`；Modify `AGENTS.md` §6、`docs/dev/testing.md`

- [x] **Step 7.1: 写 `docs/dev/browser-testing.md`**，讲清五件事：

1. **opt-in**：要装 `[browser]` + `playwright install chromium`；**默认 `pytest -q` 不跑它**
   （`-m "not browser"` 排除）。缺 Chromium 时用例 `skip` 而不是红。
2. **为什么必须真 uvicorn**（`TestClient` 不监听端口，浏览器连不上）+ 数据隔离靠**显式传子进程 env**。
3. **绝不连真实目标**：只造空项目；要测"有数据"就用假引擎（给出注入位置）。
4. **与既有冒烟的分工**：`smoke_server.py`（HTTP 层、`requests`）管"接口与守卫"；
   浏览器车道管"渲染出来的东西真能点、能跳、能下"。**互补，不互相替代。**
5. **排障**：`uvicorn.log` 的位置、失败时怎么留证据（`page.screenshot` / 保留 trace）；
   并**明确写下**"登录相关用例全挂时，先查 `IIMS_COOKIE_SECURE` 是不是 0"
   （这是本地 http 下车道最容易踩的一个坑，`server-ops.md` §7.2 记过同款）。

- [x] **Step 7.2: `AGENTS.md` §6 加命令（写明**不在默认套件**）**

```bash
# 浏览器车道（**opt-in**，默认套件不含它；细节见 docs/dev/browser-testing.md）
.venv311/bin/pip install -e '.[browser]' && .venv311/bin/python -m playwright install chromium
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```

- [x] **Step 7.3: `docs/dev/testing.md` 加一句话指向**（细节不复制，避免两处漂移）

- [x] **Step 7.4: 提交**

```bash
git add docs/dev/browser-testing.md AGENTS.md docs/dev/testing.md
git commit -m "docs: 浏览器自动化车道（opt-in、真 uvicorn、与冒烟的分工、排障）"
```

---

## 7. 自审：逐条对照**真实**路由与选择器（而不是数用例个数）

| 原稿断言 | 仓库真相（本版据此改写） |
| --- | --- |
| `page.goto("/login")` 直接可用 | 需要 `base_url`；本版由 `live_server` 提供并**覆盖**插件夹具 |
| `.error-message` | 模板是 `<div class="alert error">`（全仓 grep 无 `.error-message`） |
| 「密码错误」 | 统一文案「用户名或密码错误」（`auth.py:89`），**刻意不区分**用户名/密码 |
| 越权 = 403 | 一律 **404**（统一口径，无存在性 oracle） |
| `/projects/new` | 不存在；建项目在 `/projects` 列表页内嵌表单 |
| 中文项目名进 URL | 路由按 **slug**（`p-xxxx`），中文名只能用于文本断言 |
| `/reports`、`/reports/preview/*` | 不存在；入口是 `/runs/{id}/report` 与 `/projects/{slug}/reports` |
| `data-action="run-inspection"`、`.inspection-result` | 不存在；是 POST 表单 + 303 + 页内轮询 |
| `click('a[href="/logout"]')` | 登出是 POST 表单 |
| `count() >= 0` | 恒真，已删 |
| 用 root 期望 403 | 恒假，已改为 viewer 的越权（404）与可见性用例 |

**通过判据（可执行）**

```bash
# 1) 默认套件不受影响（浏览器车道被排除）
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"
# 期望：0 failed / 0 error

# 2) 浏览器车道全绿
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
# 期望：0 failed / 0 error / 0 skipped（已装 Chromium 的前提下）

# 3) 既有 HTTP 冒烟仍全绿（两条车道互不干扰）
.venv311/bin/python scripts/smoke_server.py
```

**明确不做**（防范围蔓延）：不做截图/视觉回归；不做多浏览器矩阵（只 Chromium）；
不把浏览器车道塞进默认 `pytest`；**不改 `iims/core` / `iims_server` 的任何行为**
——本车道只**观察**，发现缺陷另开修复任务。

---

## 8. spec 回修 —— ✅ 已完成（2026-09-18）

`docs/superpowers/specs/2026-09-18-browser-automation-testing-design.md` **已整篇重写**为与本文一致的设计，
并在其 **§11 逐条列出 16 处修订**（不止原先记的那三处）：

| 原设计的问题 | 现状 |
| --- | --- |
| "与 `server_app` 夹具集成"（`TestClient`） | spec 已改为 `live_server`（真 uvicorn 子进程）作为地基 |
| "Playwright **未安装**" | 已装（playwright 1.63 / pytest-playwright 0.9），`[browser]` extra 已入库 |
| "Chrome DevTools MCP **已连接**（`.trae/mcps/`）" | 该目录在本仓库**不存在**；这条现状已删，`chrome_mcp_client.py` / `BrowserOps` 整体不做 |
| "两套工具混合 + `BrowserOps`" | 收窄为**只用 Playwright**（一套工具） |
| 未说明"默认套件不含浏览器测试" | 已写明 **opt-in**（`-m "not browser"` + 缺 Chromium skip） |
| `.error-message` / 「密码错误」/ `/dashboard` / `/projects/new` / `admin` / 403 / `/api/projects` / `data-action` / `/reports` | spec §5 的用例清单全部换成**真实**路由、选择器与文案 |
| 未提 `IIMS_COOKIE_SECURE` | 已写进夹具约束（默认 True ⇒ http 下 Secure cookie 不回传 ⇒ 登录永远失败） |

---

## 9. 实施记录（2026-09-18）—— ✅ 全部完成

**产物**：`tests/browser/`（7 个文件，**26 个用例全绿**：`26 passed in ~18s`）、
`docs/dev/browser-testing.md`、`AGENTS.md` §6 命令 + 子文档索引、`docs/dev/testing.md` §8 指向。

**与本文草稿代码的偏差**（草稿里的选择器是"按猜测写、实施时以页面为准"，逐条核对后改了 5 处）：

| 草稿 | 实际 | 为什么 |
| --- | --- | --- |
| `while "运行中" in page.content(): wait(1000)` | 轮询 `status.json`（页面自己的同源 `fetch`） | 终态时页面 JS 会 `location.reload()`，在那期间读 `content()` 是**随机红** |
| `requests.get(f"{base_url}/runs/{id}/status.json")` | `page.evaluate` 走同源 `fetch` | 裸 `requests` **没有会话 cookie** ⇒ 拿到跳登录的 HTML ⇒ `JSONDecodeError` |
| `expect_download()` + `page.goto("/runs/{id}/report")` | `expect_download()` + **点详情页上的下载链接** | 导航到附件时 Playwright 抛 `Page.goto: Download is starting` |
| 断言合并报告里有「数据库巡检」 | 断言「主机巡检」+「本次巡检没有已启用的主机」 | DB 分区标题是**条件渲染**（`if db_checks:`），空项目**本就不该**有该标题 |
| `page.request.get(...).status` 验越权 | `page.goto(...).status`（越权/授权两处） | `page.request` 是**独立 cookie 罐**：越权用例**假绿**、授权护栏**假红** |

**实施中发现的两个真缺陷（都在夹具层，不在业务代码）**：

1. **`viewer_page` 与 `logged_in_page` 共用同一个 `page` 对象** ⇒ 后建的夹具用超管账号
   **顶掉了** viewer 会话：夹具断言在"被顶掉之前"全过，用例本体突然以超管身份跑
   （越权拿到 200、按钮全渲染），**看起来像权限实现坏了**。修法：`viewer_page` 自带
   `browser.new_context()`（建账号也用一次性管理员 context），并加
   `assert "系统概览" not in ...` 作护栏。
2. **`page.request` 的独立 cookie 罐**（上表最后一行）——这是 Playwright 的既定行为，
   但"用它验权限"是极其自然的错误写法，已在 `docs/dev/browser-testing.md` §4 记成第一条踩坑。

**与业务代码的关系**：本车道**只观察、不改行为** —— `iims/core` 与 `iims_server` 一行未动
（唯一例外是没有任何例外）。上面两个缺陷都出在测试夹具，业务代码无需修改。

**验收（实测）**：

```bash
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py   # 26 passed
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"   # 默认套件不受影响
.venv311/bin/python scripts/smoke_server.py                            # HTTP 冒烟仍全绿
```
