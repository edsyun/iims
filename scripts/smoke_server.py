#!/usr/bin/env python3
"""服务端离屏冒烟：真 uvicorn + 真 HTTP，全程临时目录、不碰真实数据。

与 pytest 的分工：
- pytest（TestClient）覆盖逻辑与权限，快、可断言细节；
- 本脚本覆盖"起得来、连得上、真 HTTP 跑得通"，慢但接近真实部署。

覆盖链路：CLI ``init``（密钥 + 库 + 首个超管）→ CLI ``doctor`` → 真 uvicorn（127.0.0.1 +
临时端口 + 单 worker）→ ``/healthz`` / ``/readyz`` → ``/login`` 取**表单隐藏域**里的 CSRF
token 并登录 → 首页 → 三个超管页（用户管理 / 项目授权 / 审计）→ 一次真实的表单写操作往返
（新建用户）→ ``/about`` / 静态资源 / ``/docs`` 关闭 → 登出。

两条刻意的口径：

1. **登录的 CSRF token 只从 ``/login`` 页面的隐藏域取，绝不从 cookie 取**。登录前没有会话，
   页面渲染时若隐藏域是空值，真实浏览器提交的就是空值；而 cookie 里始终有值——从 cookie
   取 token 会把"登录根本不可能"这种真 bug 藏起来（Task 12 踩过）。
   "cookie 确实下发了"仍单独检查一项，它验的是双提交的另一半。
2. **绝不连真实数据库/真实网络**：数据目录与密钥都重定向到 ``tempfile`` 临时目录，只访问
   127.0.0.1 的临时端口；超管口令只经环境变量给子进程，绝不进 argv（argv 在 ps 里可见）。

用法：
    .venv311/bin/python scripts/smoke_server.py

退出码非 0 表示冒烟失败（可直接接进流水线）。
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

#: 冒烟超管（口令只进环境变量，见 _child_env）
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "RootSecret123"
#: 写操作往返里新建的用户（满足默认口令策略：>=10 位且含字母与数字）
NEW_USERNAME = "smoke_user"
NEW_PASSWORD = "SmokePass1234"

PASSED: list[str] = []
FAILED: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    """记一项检查并立即打印（✓/✗），最后统一汇总失败项。

    ``detail`` **只在失败时打印**：成功项再贴一遍完整 status 行 / doctor 全文只是噪音
    （失败项的上下文才是排障要的）。
    """
    (PASSED if condition else FAILED).append(label)
    mark = "✓" if condition else "✗"
    suffix = f"：{detail}" if detail and not condition else ""
    print(f"  [{mark}] {label}{suffix}")


def _one_line(text: str, limit: int = 200) -> str:
    """把多行输出压成一行并截断——检查项的 detail 要短，否则日志没法看。"""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _last_line(text: str) -> str:
    """取最后一行非空输出；**空输出要给明确文案**，否则 splitlines()[-1] 会把冒烟自己搞崩。"""
    lines = text.strip().splitlines()
    return lines[-1].strip() if lines else "（无输出）"


def _csrf_from(html: str) -> str:
    """从页面 HTML 的隐藏域里取 CSRF token（**绝不从 cookie 取**，见模块说明）。

    找不到标记时返回空串而不是抛异常：让调用点的 check 如实报"失败"，而不是让冒烟脚本
    自己崩掉——那种崩法看起来像"检查项失败"，其实什么都没验证到。
    """
    marker = 'name="csrf_token" value="'
    try:
        start = html.index(marker) + len(marker)
        return html[start : html.index('"', start)]
    except ValueError:
        return ""


def free_port() -> int:
    """让内核分配一个空闲端口（绑 0 再看回来），避免与真实服务撞端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_http(url: str, *, timeout: float = 30.0):
    """轮询直到 URL 返回 200；超时抛 RuntimeError（带上最后一次的错误原因）。"""
    import requests

    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = requests.get(url, timeout=2)
            if response.status_code == 200:
                return response
            last_error = f"HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001 - 起服期间连不上是正常的
            last_error = str(exc)
        time.sleep(0.3)
    raise RuntimeError(f"等待 {url} 超时：{last_error}")


def _child_env(tmp_path: Path) -> dict:
    """子进程环境：数据目录/密钥全指向临时目录，口令只从环境变量给。"""
    env = dict(os.environ)
    env["IIMS_DATA_DIR"] = str(tmp_path / "data")
    env["IIMS_SECRET_KEY_PATH"] = str(tmp_path / "etc" / "secret.key")
    # 口令**只**进环境变量，绝不进 argv
    env["IIMS_ADMIN_PASSWORD"] = ADMIN_PASSWORD
    env["PYTHONPATH"] = str(ROOT)
    return env


def run_cli(args: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [PYTHON, "-m", "iims_server", *args],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
    )


def _stop_server(server: subprocess.Popen) -> None:
    """结束 uvicorn 子进程：先 terminate，超时才 kill（异常路径也必须走到）。"""
    if server.poll() is not None:
        return
    server.terminate()
    try:
        server.wait(timeout=10)
    except subprocess.TimeoutExpired:
        server.kill()
        server.wait(timeout=10)


def _http_checks(base: str) -> None:
    """真 HTTP 走一遍：登录 → 首页 → 管理页 → 写操作往返 → 关于/静态/文档 → 登出。"""
    import requests

    # ---------- 4) 真 HTTP 登录：token 来自表单隐藏域 ----------
    session = requests.Session()
    login_page = session.get(f"{base}/login", timeout=5)
    check("GET /login 200", login_page.status_code == 200, f"HTTP {login_page.status_code}")
    cookie_token = session.cookies.get("iims_csrf") or ""
    # 这一项验的是双提交 cookie 确实下发了，**不是**用来当提交值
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
    check("登录成功（303）", posted.status_code == 303, f"HTTP {posted.status_code}")
    check("会话 cookie 已下发", "iims_session" in session.cookies)

    # ---------- 5) 首页与三个超管页 ----------
    # 已登录的 GET 一律 allow_redirects=False：跟到 /login 拿 200 会让"其实是登出状态"
    # 看起来像通过（/login 页脚也有「IIMS v…」，所以内容断言也必须挑只在该页出现的字样）。
    home = session.get(f"{base}/", allow_redirects=False, timeout=5)
    check("登录后 GET / 200", home.status_code == 200, f"HTTP {home.status_code}")
    check("首页出现「超级管理员」", "超级管理员" in home.text)

    users_page = session.get(f"{base}/admin/users", allow_redirects=False, timeout=5)
    check(
        "/admin/users 200 且含「用户管理」",
        users_page.status_code == 200 and "用户管理" in users_page.text,
        f"HTTP {users_page.status_code}",
    )
    grants_page = session.get(f"{base}/admin/grants", allow_redirects=False, timeout=5)
    check(
        "/admin/grants 200 且含「项目授权」",
        grants_page.status_code == 200 and "项目授权" in grants_page.text,
        f"HTTP {grants_page.status_code}",
    )
    audit_page = session.get(f"{base}/admin/audit", allow_redirects=False, timeout=5)
    check(
        "/admin/audit 200 且含「审计记录」",
        audit_page.status_code == 200 and "审计记录" in audit_page.text,
        f"HTTP {audit_page.status_code}",
    )

    # ---------- 6) 写操作往返：超管新建用户（会话内 CSRF + 303 + 列表可见） ----------
    # token 必须来自**用户管理页**本身（登出态会 303 到 /login，那页也有隐藏域 token）
    create_token = _csrf_from(users_page.text)
    check(
        "用户管理页可取到会话 CSRF token",
        bool(create_token) and users_page.status_code == 200 and "用户管理" in users_page.text,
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
        created.status_code == 303 and created.headers.get("location") == "/admin/users",
        f"HTTP {created.status_code}",
    )
    after = session.get(f"{base}/admin/users", allow_redirects=False, timeout=5)
    check(f"用户列表出现 {NEW_USERNAME}", NEW_USERNAME in after.text)

    # ---------- 7) 关于 / 静态资源 / 自带文档 ----------
    about = session.get(f"{base}/about", allow_redirects=False, timeout=5)
    check(
        "GET /about 200 且显示版本",
        about.status_code == 200 and "IIMS v" in about.text,
        f"HTTP {about.status_code}",
    )
    css = session.get(f"{base}/static/app.css", timeout=5)
    check("/static/app.css 可取", css.status_code == 200 and len(css.text) > 200)
    check("/docs 已关闭（404）", session.get(f"{base}/docs", timeout=5).status_code == 404)

    # ---------- 8) 登出（同样用页面隐藏域里的会话 CSRF token） ----------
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
        logged_out.status_code == 303 and logged_out.headers.get("location") == "/login",
        f"HTTP {logged_out.status_code}",
    )
    # 会话 cookie 被清掉才算真的登出（未登录时 /logout 也会 303 到 /login，光看状态码分不清）
    check("登出后会话 cookie 已清除", "iims_session" not in session.cookies)
    check(
        "登出后首页跳登录（303）",
        session.get(f"{base}/", allow_redirects=False, timeout=5).status_code == 303,
    )


def main() -> int:
    print("IIMS 服务端冒烟（真 uvicorn + 真 HTTP）")
    import requests  # noqa: F401  提前失败，避免起完服务才发现没装依赖

    with tempfile.TemporaryDirectory(prefix="iims_smoke_server_") as tmp:
        tmp_path = Path(tmp)
        env = _child_env(tmp_path)

        # ---------- 1) CLI：初始化（密钥 + 库 + 首个超管） ----------
        print("[1] CLI 初始化：密钥 / 数据库 / 首个超管")
        result = run_cli(["init", "--username", ADMIN_USERNAME], env)
        check("CLI init 成功", result.returncode == 0, _one_line(result.stderr))
        check("密钥文件已生成", Path(env["IIMS_SECRET_KEY_PATH"]).exists())
        check("数据库已生成", (tmp_path / "data" / "iims.db").exists())
        check(
            f"已创建超级管理员 {ADMIN_USERNAME}",
            f"已创建超级管理员：{ADMIN_USERNAME}" in result.stdout,
            _one_line(result.stdout),
        )

        # ---------- 2) CLI：自检 ----------
        print("[2] CLI doctor 自检")
        result = run_cli(["doctor"], env)
        # stdout 为空时 _last_line 给「（无输出）」；stderr 也算进去，否则真失败原因会丢
        detail = _last_line(result.stdout)
        if result.stderr.strip():
            detail += f"；stderr：{_one_line(result.stderr)}"
        check("CLI doctor 全绿", result.returncode == 0, detail)
        check("doctor 输出「结果：全部通过」", "结果：全部通过" in result.stdout, _one_line(result.stdout))

        # ---------- 3) 起真 uvicorn（回环 + 临时端口 + 单 worker） ----------
        print("[3] 真 uvicorn 起服并探活")
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        # 输出落到文件而不是 PIPE：PIPE 没人读时写满管道缓冲区会**卡死** uvicorn；
        # 落文件还能在失败时原样打印出来排障。
        log_path = tmp_path / "uvicorn.log"
        with log_path.open("w", encoding="utf-8") as log:
            server = subprocess.Popen(
                [
                    PYTHON,
                    "-m",
                    "uvicorn",
                    "iims_server.smoke_app:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--workers",
                    "1",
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
                    check("uvicorn 起得来（/healthz 200）", True)
                except RuntimeError as exc:
                    check("uvicorn 起得来（/healthz 200）", False, str(exc))
                else:
                    ready = requests.get(f"{base}/readyz", timeout=5)
                    check("/readyz 就绪", ready.status_code == 200, _one_line(ready.text))
                    _http_checks(base)
            finally:
                _stop_server(server)

        output = log_path.read_text(encoding="utf-8", errors="replace")
        if output.strip():
            print("  --- uvicorn 输出 ---")
            for line in output.strip().splitlines():
                print(f"  {line}")

    print(f"\n冒烟结果：{len(PASSED)} 项通过，{len(FAILED)} 项失败")
    for label in FAILED:
        print(f"  失败：{label}")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    sys.exit(main())
