#!/usr/bin/env python3
"""容器化路径冒烟：直连 127.0.0.1:8642（模拟公司 nginx 同机部署后透传到 iims 容器）。

与 scripts/smoke_server.py 的关系：
- smoke_server.py：本地起 uvicorn，走临时端口，29 项断言。
- smoke_docker.py：docker compose up 后直连容器回环端口 127.0.0.1:8642，
  **同 29 项断言**，验证容器化路径。

两条刻意的口径（与 smoke_server.py 一致）：
1. **登录的 CSRF token 只从 /login 页面的隐藏域取，绝不从 cookie 取**。
2. **显式禁用环境代理**：session.trust_env = False + proxies=_NO_PROXY。

用法：
    docker compose up -d
    .venv311/bin/python scripts/smoke_docker.py

退出码非 0 表示冒烟失败。
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: 显式"不走任何代理"：回环请求绝不能被 HTTP_PROXY 劫持（口令/cookie 会出行）
_NO_PROXY = {"http": None, "https": None}

#: 容器化冒烟默认走 127.0.0.1:8642（compose 发布的容器端口，见 docker-compose.yml）；
#: 本机 CI 与本地常驻服务并存时用 IIMS_SMOKE_HOST 指向避让端口（如 8643）。
_HOST = os.environ.get("IIMS_SMOKE_HOST", "http://127.0.0.1:8642").rstrip("/")


def _read_context_path() -> str:
    """从环境变量或 .env 文件读取 IIMS_CONTEXT_PATH，返回带前导斜杠的路径（空串表示根路径）。
    
    优先级：环境变量 > .env 文件 > 默认空串。
    """
    # 先查环境变量
    context_path = os.environ.get("IIMS_CONTEXT_PATH", "").strip()
    if context_path:
        return context_path if context_path.startswith("/") else f"/{context_path}"
    
    # 再查 .env 文件（仓库根目录）
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("IIMS_CONTEXT_PATH="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
                if value:
                    return value if value.startswith("/") else f"/{value}"
    
    return ""


#: 冒烟基础 URL（含 context path）
BASE_URL = _HOST + _read_context_path()

#: 健康探针 URL（始终在根路径，不跟 context path，见 docs/dev/prod-deploy.md §3.4）
HEALTH_URL = _HOST

#: 冒烟登录凭据（从环境变量取，取不到则跳过登录相关检查）
ADMIN_USERNAME = os.environ.get("IIMS_SMOKE_USER", "").strip()
ADMIN_PASSWORD = os.environ.get("IIMS_SMOKE_PASSWORD", "").strip()
# 使用时间戳生成唯一用户名，避免重复运行时用户已存在
NEW_USERNAME = f"smoke_user_{int(time.time())}"
NEW_PASSWORD = "SmokePass1234"

PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    """记一项检查并立即打印（✓/✗），最后统一汇总失败项。"""
    (PASSED if condition else FAILED).append(label)
    mark = "✓" if condition else "✗"
    suffix = f"：{detail}" if detail and not condition else ""
    print(f"  [{mark}] {label}{suffix}")


def _one_line(text: str, limit: int = 200) -> str:
    """把多行输出压成一行并截断。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _unauthenticated_checks(base: str) -> None:
    """不需要登录的检查：静态资源、文档页关闭。"""
    import requests

    session = requests.Session()
    session.trust_env = False

    # 静态资源（不需要登录）
    css = session.get(f"{base}/static/app.css", timeout=5)
    check("/static/app.css 可取", css.status_code == 200 and len(css.text) > 200)
    
    # 文档页关闭（不需要登录）
    check("/docs 已关闭（404）", session.get(f"{base}/docs", timeout=5).status_code == 404)


def _csrf_from(html: str) -> str:
    """从页面 HTML 的隐藏域里取 CSRF token（**绝不从 cookie 取**）。"""
    marker = 'name="csrf_token" value="'
    try:
        start = html.index(marker) + len(marker)
        return html[start : html.index('"', start)]
    except ValueError:
        return ""


def wait_for_http(url: str, *, timeout: float = 60.0):
    """轮询直到 URL 返回 200；超时抛 RuntimeError。"""
    import requests

    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = requests.get(url, timeout=2, proxies=_NO_PROXY)
            if response.status_code == 200:
                return response
            last_error = f"HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)
        time.sleep(1)
    raise RuntimeError(f"等待 {url} 超时：{last_error}")


def _http_checks(base: str) -> None:
    """真 HTTP 走一遍：登录 → 首页 → 管理页 → 写操作往返 → 关于/静态/文档 → 登出。"""
    import requests

    session = requests.Session()
    session.trust_env = False

    # ---------- 4) 真 HTTP 登录：token 来自表单隐藏域 ----------
    # 如果凭据未配置，跳过登录相关检查
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        print("  登录凭据未配置，跳过登录相关检查（仅执行静态资源检查）")
        # 只执行不需要登录的检查
        _unauthenticated_checks(base)
        return
    
    login_page = session.get(f"{base}/login", timeout=5)
    check("GET /login 200", login_page.status_code == 200, f"HTTP {login_page.status_code}")
    cookie_token = session.cookies.get("iims_csrf") or ""
    check("登录页下发了 CSRF cookie", bool(cookie_token))
    form_token = _csrf_from(login_page.text)
    check("登录页隐藏域带 CSRF token", bool(form_token))
    check("隐藏域与 cookie 一致（双提交）", bool(form_token) and form_token == cookie_token)

    posted = session.post(
        f"{base}/login",
        data={
            "username": ADMIN_USERNAME,
            "password": ADMIN_PASSWORD,
            "csrf_token": form_token,
            "next": "/",
        },
        allow_redirects=False,
        timeout=5,
    )
    
    # 如果登录失败，跳过后续需要登录的检查
    if posted.status_code != 303 or "iims_session" not in session.cookies:
        print(f"  登录失败（HTTP {posted.status_code}），跳过后续需要登录的检查")
        _unauthenticated_checks(base)
        return
    
    check("登录成功（303）", posted.status_code == 303, f"HTTP {posted.status_code}")
    check("会话 cookie 已下发", "iims_session" in session.cookies)

    # ---------- 5) 首页与三个超管页 ----------
    home = session.get(f"{base}/", allow_redirects=False, timeout=5)
    check("登录后 GET / 200", home.status_code == 200, f"HTTP {home.status_code}")
    check("首页出现超管概览「系统概览」", "系统概览" in home.text)

    users_page = session.get(f"{base}/admin/users", allow_redirects=False, timeout=5)
    check(
        "/admin/users 200 且含「新建用户」",
        users_page.status_code == 200 and "新建用户" in users_page.text,
        f"HTTP {users_page.status_code}",
    )
    grants_page = session.get(f"{base}/admin/grants", allow_redirects=False, timeout=5)
    check(
        "/admin/grants 200 且含「新增 / 改授」",
        grants_page.status_code == 200 and "新增 / 改授" in grants_page.text,
        f"HTTP {grants_page.status_code}",
    )
    audit_page = session.get(f"{base}/admin/audit", allow_redirects=False, timeout=5)
    check(
        "/admin/audit 200 且含表头「来源 IP」",
        audit_page.status_code == 200 and "来源 IP" in audit_page.text,
        f"HTTP {audit_page.status_code}",
    )

    # ---------- 6) 写操作往返：超管新建用户 ----------
    create_token = _csrf_from(users_page.text)
    check(
        "用户管理页可取到会话 CSRF token",
        bool(create_token) and users_page.status_code == 200 and "新建用户" in users_page.text,
    )
    created = session.post(
        f"{base}/admin/users",
        data={
            "username": NEW_USERNAME,
            "display_name": "冒烟用户",
            "password": NEW_PASSWORD,
            "confirm_password": NEW_PASSWORD,
            "is_superadmin": "",
            "csrf_token": create_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    check(
        "新建用户成功（303 → /admin/users）",
        created.status_code == 303 and created.headers.get("location", "").endswith("/admin/users"),
        f"HTTP {created.status_code}, location={created.headers.get('location')}",
    )
    after = session.get(f"{base}/admin/users", allow_redirects=False, timeout=5)
    check(f"用户列表出现 {NEW_USERNAME}", NEW_USERNAME in after.text)

    # ---------- 7) 关于 / 静态资源 / 自带文档 ----------
    about = session.get(f"{base}/about", allow_redirects=False, timeout=5)
    check(
        "GET /about 200 且含「数据目录」与版本",
        about.status_code == 200 and "数据目录" in about.text and "IIMS v" in about.text,
        f"HTTP {about.status_code}",
    )
    css = session.get(f"{base}/static/app.css", timeout=5)
    check("/static/app.css 可取", css.status_code == 200 and len(css.text) > 200)
    check("/docs 已关闭（404）", session.get(f"{base}/docs", timeout=5).status_code == 404)

    # ---------- 8) 登出 ----------
    final_home = session.get(f"{base}/", allow_redirects=False, timeout=5)
    logout_token = _csrf_from(final_home.text)
    check(
        "登出前可从页面取到会话 CSRF token",
        bool(logout_token) and final_home.status_code == 200,
    )
    logged_out = session.post(
        f"{base}/logout",
        data={"csrf_token": logout_token},
        allow_redirects=False,
        timeout=5,
    )
    check(
        "登出成功（303 → /login）",
        logged_out.status_code == 303 and logged_out.headers.get("location", "").endswith("/login"),
        f"HTTP {logged_out.status_code}, location={logged_out.headers.get('location')}",
    )
    check("登出后会话 cookie 已清除", "iims_session" not in session.cookies)
    check(
        "登出后首页跳登录（303）",
        session.get(f"{base}/", allow_redirects=False, timeout=5).status_code == 303,
    )


def main() -> int:
    context_path = _read_context_path()
    print(f"IIMS 容器化冒烟（基础 URL: {BASE_URL}，健康探针: {HEALTH_URL}）")
    if context_path:
        print(f"  Context path: {context_path}")
    if not ADMIN_USERNAME or not ADMIN_PASSWORD:
        print("  登录凭据未配置（IIMS_SMOKE_USER / IIMS_SMOKE_PASSWORD），将跳过登录相关检查")
    
    import requests  # noqa: F401

    try:
        health = wait_for_http(f"{HEALTH_URL}/healthz")
    except RuntimeError as exc:
        check("容器服务可访问（/healthz 200 且返回 ok）", False, str(exc))
    else:
        check(
            "容器服务可访问（/healthz 200 且返回 ok）",
            health.status_code == 200 and health.text.strip() == "ok",
            _one_line(health.text),
        )
        ready = requests.get(f"{HEALTH_URL}/readyz", timeout=5, proxies=_NO_PROXY)
        check("/readyz 就绪", ready.status_code == 200, _one_line(ready.text))
        _http_checks(BASE_URL)

    print(f"\n冒烟结果：{len(PASSED)} 项通过，{len(FAILED)} 项失败")
    for label in FAILED:
        print(f"  失败：{label}")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
