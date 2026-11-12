#!/usr/bin/env python3
"""服务端离屏冒烟：真 uvicorn + 真 HTTP，全程临时目录、不碰真实数据。

与 pytest 的分工：
- pytest（TestClient）覆盖逻辑与权限，快、可断言细节；
- 本脚本覆盖"起得来、连得上、真 HTTP 跑得通"，慢但接近真实部署。

覆盖链路：CLI ``init``（密钥 + 库 + 首个超管）→ CLI ``doctor`` → 真 uvicorn（127.0.0.1 +
临时端口 + 单 worker）→ ``/healthz`` / ``/readyz`` → ``/login`` 取**表单隐藏域**里的 CSRF
token 并登录 → 首页 → 三个超管页（用户管理 / 项目授权 / 审计）→ 一次真实的表单写操作往返
（新建用户）→ **S2：真 HTTP 新建项目 → HTTPS 检查项（校验分组回填）→ MySQL 实例（校验密码
不回显）** → ``/about`` / 静态资源 / ``/docs`` 关闭 → 登出。

三条刻意的口径：

1. **登录的 CSRF token 只从 ``/login`` 页面的隐藏域取，绝不从 cookie 取**。登录前没有会话，
   页面渲染时若隐藏域是空值，真实浏览器提交的就是空值；而 cookie 里始终有值——从 cookie
   取 token 会把"登录根本不可能"这种真 bug 藏起来（Task 12 踩过）。
   "cookie 确实下发了"仍单独检查一项，它验的是双提交的另一半。
2. **绝不连真实数据库/真实网络，且显式禁用环境代理**：数据目录与密钥都重定向到 ``tempfile``
   临时目录，只访问 127.0.0.1 的临时端口；超管口令只经环境变量给子进程，绝不进 argv
   （argv 在 ps 里可见）。另外 ``session.trust_env = False`` + 所有裸 ``requests`` 调用显式
   ``proxies=_NO_PROXY``：``requests`` **不会**自动绕过 127.0.0.1，公司网络/CI 里的
   ``HTTP_PROXY`` 会把回环请求（连带管理员口令与会话 cookie，http 代理还是明文）送去代理，
   表现成"冒烟假失败"——这既是隔离边界问题，也是凭据外泄问题。
3. **本冒烟不验证权限**：它全程用超管，对"能力门槛被静默取消"完全无感（评审实证：把
   ``rbac.require`` 换成 ``return None`` 仍是 29/29 全绿）。权限由 pytest 顶
   （``tests/test_server_isolation.py`` / ``test_server_web_admin_grants.py`` 等）。
   这里只验"装得起来、真 HTTP 跑得通"。

用法：
    .venv311/bin/python scripts/smoke_server.py

退出码非 0 表示冒烟失败（可直接接进流水线）。
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable

#: 显式"不走任何代理"：``requests`` **不会**自动绕过 127.0.0.1，环境里的 HTTP_PROXY 会把回环
#: 请求（含管理员口令与会话 cookie）送去代理。裸 requests 调用一律带上它；Session 另设
#: trust_env=False。两者缺一，公司网络/CI 里就会假失败 + 凭据出行。
_NO_PROXY = {"http": None, "https": None}

#: 冒烟超管（口令只进环境变量，见 _child_env）
ADMIN_USERNAME = "root"
ADMIN_PASSWORD = "RootSecret123"
#: 写操作往返里新建的用户（满足默认口令策略：>=10 位且含字母与数字）
NEW_USERNAME = "smoke_user"
NEW_PASSWORD = "SmokePass1234"

#: S2 写往返用的项目 / 检查项 / 实例（Task 17）。名称里的「系统名-实例名」是 core 的
#: 分组口径：``system_of("门户系统-首页") == "门户系统"``，列表页据此插分组行。
PROJECT_NAME = "冒烟项目"
TARGET_NAME = "门户系统-首页"
SYSTEM_NAME = "门户系统"
INSTANCE_NAME = "门户系统-数据库"
#: MySQL 实例口令：**必须能在整页响应体里搜不到**（最有价值的一条断言）。
SMOKE_DB_PASSWORD = "SmokeP@ss123"
#: S5 主机监控：一台主机 + 一条项目级 SSH 凭据。口令同样**必须搜不到**。
#: 冒烟主机 IP：**回环地址**。一键巡检会连带采主机，而冒烟里**没有**假采集器可注入
#: （执行器跑在 uvicorn 子进程里，父进程的 monkeypatch 够不着）——用内网地址会真的去 SSH
#: 并卡到采集超时（违反"冒烟绝不连真实主机"）。回环 + 冒烟配的假凭据：本机没跑 sshd 就
#: 立刻 connection refused，跑了也是"认证失败"，都是**快速失败**，不碰任何真实主机。
#: 主机 IP 必须过 `ipaddress.IPv4Address` 校验（`.invalid` 这种域名会被表单拒掉）。
SMOKE_HOST_IP = "127.0.0.1"
SMOKE_SSH_PASSWORD = "SmokeSshP@ss456"
#: 主机级覆盖的**独立**口令：若沿用项目级那条口令，「明文不回显」就分不清是
#: `/monitoring/credential` 还是 `{ip}/credential` 在漏，断言也就不是路由专属的了。
SMOKE_OVERRIDE_PASSWORD = "SmokeOverrideP@ss789"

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


def _full(text: str) -> str:
    """压成一行但**不截断**，空输出给明确文案。

    doctor 失败时 detail 必须是**整段** stdout：只留末行（「结果：存在未通过项」）恰好把
    "哪一项 ✗"截掉，而那才是排障要的信息。空输出回「（无输出）」也顺手避免
    ``splitlines()[-1]`` 的 IndexError。
    """
    return " ".join(text.split()) or "（无输出）"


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


def _bearer_from(html: str) -> str:
    """从详情页的安装命令里抠出**明文令牌**（`Authorization: Bearer iims_agent_…`）。

    这是冒烟唯一能拿到它的途径：服务端只存 sha256，"再取出来"的路径**不存在**。
    找不到返回空串，让调用点的 check 如实报 ✗。
    """
    match = re.search(r"Bearer (iims_agent_[A-Za-z0-9_\-]+)", html)
    return match.group(1) if match else ""


def free_port() -> int:
    """让内核分配一个空闲端口（绑 0 再看回来），避免与真实服务撞端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _agent_report_once(session, base: str, token: str) -> None:
    """模拟一台 agent 主机完成「心跳 → 领指令 → 本地执行 → 回传」整条循环。

    2026-11-12 起一键巡检对 agent 主机有**报告等待窗口**（executor.
    AGENT_REPORT_WAIT_SECONDS，上限 90s）：被下发的主机必须把本轮数据报上来，
    轮次才会出报告。冒烟里没有真 agent——由冒烟机自己扮演：命令在冒烟机本地
    执行（全部是读 /proc 的只读命令），结果按线协议回传。放在每轮一键巡检
    启动之后调用；最多等 10s 拿待采指令（worker 先跑 HTTP/DB 再下发）。
    """
    from iims_server.agent_protocol import b64_encode  # noqa: PLC0415
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS  # noqa: PLC0415

    deadline = time.monotonic() + 10
    heartbeat = None
    while time.monotonic() < deadline:
        heartbeat = session.post(
            f"{base}/api/agent/heartbeat",
            data=f"agent_version\t1\nhostname\t{b64_encode(b'smoke')}\n",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "text/plain; charset=utf-8",
            },
            timeout=5,
        )
        if heartbeat.status_code == 200 and "COLLECT\tyes" in heartbeat.text:
            break
        time.sleep(0.5)
    if heartbeat is None or "COLLECT\tyes" not in heartbeat.text:
        raise AssertionError(
            f"agent 心跳 10s 内没拿到待采指令：{_one_line(heartbeat.text if heartbeat else '')}"
        )
    request_id = next(
        (
            line.split("\t")[1]
            for line in heartbeat.text.splitlines()
            if line.startswith("REQUEST_ID\t")
        ),
        "",
    )
    # 每个指标都回一个"退出码 0 + stdout=1"的结果：验证的是**协议往返与落库**，
    # 不是解析口径（解析由 pytest 的 `test_server_agent_collect` 全覆盖）。
    report_body = f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n" + "".join(
        f"RESULT\t{spec.name}\t0\t{b64_encode(b'1')}\t\n"
        for spec in COLLECTION_COMMANDS
    )
    reported = session.post(
        f"{base}/api/agent/metrics",
        data=report_body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "text/plain; charset=utf-8",
        },
        timeout=5,
    )
    assert reported.status_code == 200 and "SAVED" in reported.text, (
        f"agent 回传失败：{_one_line(reported.text)}"
    )


def _slug_of(html: str, name: str) -> str:
    """从 ``/projects`` 列表页解析出指定项目的 slug（``<a href="/projects/{slug}">{name}</a>``）。

    项目名在模板里包了 ``<strong>``，两个标签都按可选匹配，避免模板微调再次失配。
    找不到返回空串：调用点的 ``check`` 如实报 ✗，而不是让冒烟脚本自己崩掉。
    """
    match = re.search(
        rf'href="/projects/([^"/]+)"[^>]*>(?:<strong>)?{re.escape(name)}(?:</strong>)?</a>',
        html,
    )
    return match.group(1) if match else ""


def _rows_with_system(html: str) -> list[tuple[str, str]]:
    """从列表页 HTML 收出 ``(行类型, data-system)``：``group`` = 分组行、``row`` = 数据行。

    按 Task 11 模板的**结构标记**断言（``tr.group-row`` / ``data-system``），**不**匹配整页
    字符串——文案会变，属性标记不会，字符串包含断言还容易把"别的行恰好含同名"当成功。
    """
    found: list[tuple[str, str]] = []
    for match in re.finditer(r"<tr\b([^>]*)>", html):
        attrs = match.group(1)
        system = re.search(r'data-system="([^"]*)"', attrs)
        if not system:
            continue
        found.append(("group" if 'class="group-row"' in attrs else "row", system.group(1)))
    return found


def wait_for_http(url: str, *, timeout: float = 30.0):
    """轮询直到 URL 返回 200；超时抛 RuntimeError（带上最后一次的错误原因）。"""
    import requests

    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = requests.get(url, timeout=2, proxies=_NO_PROXY)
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
    # smoke_app 的导入期守卫：只允许冒烟用（防止误把 cookie_secure=False 的装配发上线）
    env["IIMS_SMOKE"] = "1"
    env["PYTHONPATH"] = str(ROOT)
    return env


def run_cli(args: list[str], env: dict) -> subprocess.CompletedProcess:
    """跑 CLI 子进程；超时与"没有 TTY"都不许把父进程挂住。

    ``stdin=DEVNULL``：万一口令环境变量没给，子进程的 ``getpass`` 会去开 ``/dev/tty``
    **永久阻塞**父进程；``timeout`` 是最后一道保险。超时**不抛 traceback**，而是合成一个
    失败结果，交给调用点的 ``check`` 如实报 ✗。
    """
    try:
        return subprocess.run(
            [PYTHON, "-m", "iims_server", *args],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=180,
        )
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            exc.cmd,
            returncode=-1,
            stdout=exc.stdout or "",
            stderr=f"超时（180s）未返回：{exc.cmd}",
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


def _http_checks(base: str, tmp_path: Path) -> None:
    """真 HTTP 走一遍：登录 → 首页 → 管理页 → 写操作往返 → **S2 项目/检查项/实例** →
    关于/静态/文档 → 登出。``tmp_path`` 用来断言 S2 建的项目目录落在临时数据目录里。"""
    import requests

    # ---------- 4) 真 HTTP 登录：token 来自表单隐藏域 ----------
    session = requests.Session()
    # 关掉环境代理读取：见 _NO_PROXY —— 回环请求绝不能被 HTTP_PROXY 劫持（口令/cookie 会出行）
    session.trust_env = False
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
    # 断言字样一律选**该页独有**的串（「系统概览」「新建用户」「新增 / 改授」「来源 IP」）：
    # 用「超级管理员」「项目授权」「审计记录」「IIMS v」这类跨页/页脚也有的字样，等于只验了
    # "HTTP 通了"、没验"打开的是不是这一页"（grep 模板可复核唯一性）。
    # 权限分工：本段只用超管走通页面，**不验**能力门槛（那由 pytest 的隔离/授权用例顶）。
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

    # ---------- 6) 写操作往返：超管新建用户（会话内 CSRF + 303 + 列表可见） ----------
    # token 必须来自**用户管理页**本身（登出态会 303 到 /login，那页也有隐藏域 token）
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
        created.status_code == 303 and created.headers.get("location") == "/admin/users",
        f"HTTP {created.status_code}",
    )
    after = session.get(f"{base}/admin/users", allow_redirects=False, timeout=5)
    check(f"用户列表出现 {NEW_USERNAME}", NEW_USERNAME in after.text)

    # ---------- 7) S2：真 HTTP 建项目 → 检查项 → 数据库实例（Task 17） ----------
    # 这一段证明 S2 的写路径在"真 uvicorn + 真 HTTP"下也跑得通（pytest 覆盖逻辑与权限，
    # 这里覆盖"起得来 + 真表单往返"）。仍然全程超管：本冒烟**不验**权限门槛（见模块说明第 3 条）。
    projects_page = session.get(f"{base}/projects", allow_redirects=False, timeout=5)
    check(
        "GET /projects 200 且含「新建项目」",
        projects_page.status_code == 200 and "新建项目" in projects_page.text,
        f"HTTP {projects_page.status_code}",
    )
    project_token = _csrf_from(projects_page.text)
    created_project = session.post(
        f"{base}/projects",
        data={
            "name": PROJECT_NAME,
            "customer": "",
            "note": "",
            "slug": "",
            "csrf_token": project_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    check(
        "新建项目成功（303 → /projects）",
        created_project.status_code == 303
        and created_project.headers.get("location") == "/projects",
        f"HTTP {created_project.status_code}",
    )
    after_projects = session.get(f"{base}/projects", allow_redirects=False, timeout=5)
    project_slug = _slug_of(after_projects.text, PROJECT_NAME)
    # 目录断言顺带证明 **core 的全局路径装配生效**：``create_app`` 的 ``bind_core_paths()``
    # 若没把 core 的 DATA_DIR 钉到服务端数据目录，项目目录会落到运维的家目录而不是临时目录。
    project_dir = tmp_path / "data" / "projects" / project_slug if project_slug else None
    check(
        f"项目列表出现 {PROJECT_NAME} 且目录落在临时数据目录",
        bool(project_slug) and project_dir is not None and project_dir.is_dir(),
        f"slug={project_slug!r}；目录={project_dir}",
    )
    detail_page = session.get(f"{base}/projects/{project_slug}", allow_redirects=False, timeout=5)
    check(
        "GET /projects/{slug} 200 且页面上有检查项入口",
        # 入口条链接在车道改名后叫「应用巡检」（targets 页），不是早期的「HTTP 检查项」
        detail_page.status_code == 200 and "应用巡检" in detail_page.text,
        f"HTTP {detail_page.status_code}",
    )
    # 数据库结构对比页（只读）：冒烟只验"页面能打开"，**绝不触发真实连库**
    # （AGENTS §2 第 2 条；真机对比靠运维在页面上点）。
    db_tools_page = session.get(f"{base}/projects/{project_slug}/db-tools",
                                allow_redirects=False, timeout=5)
    check(
        "GET /projects/{slug}/db-tools 200 且含「结构对比」",
        db_tools_page.status_code == 200 and "结构对比" in db_tools_page.text,
        f"HTTP {db_tools_page.status_code}",
    )
    target_token = _csrf_from(detail_page.text)
    created_target = session.post(
        f"{base}/projects/{project_slug}/targets",
        data={
            "name": TARGET_NAME,
            "url": "https://portal.example.com/",
            "expected_status": "200",
            "timeout_seconds": "5",
            "skip_verify": "1",  # 内网/自签名场景：表单默认勾选
            "enabled": "1",
            "note": "",
            "csrf_token": target_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    check(
        "新建 HTTPS 检查项成功（303 → 检查项列表）",
        created_target.status_code == 303
        and created_target.headers.get("location")
        == f"/projects/{project_slug}/targets",
        f"HTTP {created_target.status_code}",
    )
    targets_page = session.get(
        f"{base}/projects/{project_slug}/targets", allow_redirects=False, timeout=5
    )
    markers = _rows_with_system(targets_page.text)
    check(
        f"「{TARGET_NAME}」出现在「{SYSTEM_NAME}」分组下（system_of 回填生效）",
        targets_page.status_code == 200
        and ("group", SYSTEM_NAME) in markers
        and ("row", SYSTEM_NAME) in markers,
        f"HTTP {targets_page.status_code}；分组标记 {markers}",
    )
    instance_token = _csrf_from(targets_page.text)
    created_instance = session.post(
        f"{base}/projects/{project_slug}/instances",
        data={
            "name": INSTANCE_NAME,
            "kind": "mysql",
            "host": "10.0.0.10",
            "port": "",  # 留空 = 按 kind 取默认端口
            "username": "root",
            "password": SMOKE_DB_PASSWORD,
            "database": "",
            "timeout_seconds": "",
            "enabled": "1",
            "note": "",
            "csrf_token": instance_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    check(
        "新建 MySQL 实例成功（303 → 实例列表）",
        created_instance.status_code == 303
        and created_instance.headers.get("location")
        == f"/projects/{project_slug}/instances",
        f"HTTP {created_instance.status_code}",
    )
    instances_page = session.get(
        f"{base}/projects/{project_slug}/instances", allow_redirects=False, timeout=5
    )
    # **最有价值的一条**：真 HTTP 下页面显示三态「已设置」，响应体里**搜不到**明文口令。
    # 刻意用 in 搜全文而不是搜某个 DOM 节点：密文 / 明文一旦出现在任何角落（注释、title、
    # 隐藏域）都算泄露。detail 里只报两个布尔，绝不把口令本身打出来。
    password_shown = "已设置" in instances_page.text
    password_leaked = SMOKE_DB_PASSWORD in instances_page.text
    check(
        "实例列表 200、密码显示「已设置」且响应体搜不到明文密码",
        instances_page.status_code == 200 and password_shown and not password_leaked,
        f"HTTP {instances_page.status_code}；显示已设置={password_shown}；明文泄露={password_leaked}",
    )

    # ---------- 8) 主机监控（S5）----------
    # 只走**不碰 SSH** 的路径：建主机、配凭据、看三态、下载报告、打开采集页。
    # **绝不**触发真实采集：那要求一台真机器 + 真凭据，而冒烟必须在任何环境都能跑
    # （AGENTS.md §2 第 2 条：测试与冒烟绝不连真实主机）。
    monitoring_url = f"{base}/projects/{project_slug}/monitoring"
    # ``Location`` 是**纯路径**（RedirectResponse 不会补上 scheme/host），所以跳转断言用这条。
    monitoring_path = f"/projects/{project_slug}/monitoring"
    monitoring_page = session.get(monitoring_url, allow_redirects=False, timeout=5)
    check(
        "主机监控列表页 200",
        # 页面 h1 在 v1.1.x 车道改名后是「主机巡检」
        monitoring_page.status_code == 200 and "主机巡检" in monitoring_page.text,
        f"HTTP {monitoring_page.status_code}",
    )
    monitoring_token = _csrf_from(monitoring_page.text)
    created_host = session.post(
        f"{monitoring_url}/hosts",
        data={
            "ip": SMOKE_HOST_IP,
            "type": "应用服务器",
            "environment": "腾讯云",
            "notes": "冒烟",
            "csrf_token": monitoring_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    check(
        "新增主机成功（303 → 该主机详情页）",
        created_host.status_code == 303
        and created_host.headers.get("location") == f"{monitoring_path}/hosts/{SMOKE_HOST_IP}",
        f"HTTP {created_host.status_code}；Location={created_host.headers.get('location')!r}",
    )
    host_detail = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    # 13 个指标一个都还没采：页面必须如实说"未采集"，**不许**用 0 或假值冒充（AGENTS.md §4 第 3 条）
    check(
        "主机详情页 200 且未采集时如实说明",
        host_detail.status_code == 200 and "还没有指标数据" in host_detail.text,
        f"HTTP {host_detail.status_code}",
    )
    # 「新增主机」是静态段路由：它必须不被 `/hosts/{ip}` 吞掉（注册顺序护栏）
    new_host_page = session.get(f"{monitoring_url}/hosts/new", allow_redirects=False, timeout=5)
    check(
        "新增主机表单页 200（静态段没被 /hosts/{ip} 吞掉）",
        new_host_page.status_code == 200 and "IP 地址" in new_host_page.text,
        f"HTTP {new_host_page.status_code}",
    )
    credential_saved = session.post(
        f"{monitoring_url}/credential",
        data={
            "username": "root",
            "password": SMOKE_SSH_PASSWORD,
            "key_path": "",
            "csrf_token": monitoring_token,
        },
        allow_redirects=False,
        timeout=5,
    )
    after_credential = session.get(monitoring_url, allow_redirects=False, timeout=5)
    # 与实例口令同款口径：显示三态「已设置」，且响应体里搜不到明文 SSH 口令
    ssh_shown = "已设置" in after_credential.text
    ssh_leaked = SMOKE_SSH_PASSWORD in after_credential.text
    check(
        "保存 SSH 凭据 303、页面显示「已设置」且搜不到明文",
        credential_saved.status_code == 303 and ssh_shown and not ssh_leaked,
        f"HTTP {credential_saved.status_code}；已设置={ssh_shown}；明文泄露={ssh_leaked}",
    )
    report = session.get(f"{monitoring_url}/report", allow_redirects=False, timeout=5)
    check(
        "主机监控报告 200、是自包含 HTML 且带下载文件名",
        report.status_code == 200
        and report.text.lstrip().startswith("<!DOCTYPE html>")
        and "attachment" in report.headers.get("content-disposition", ""),
        f"HTTP {report.status_code}",
    )
    weekly = session.get(f"{monitoring_url}/weekly-report", allow_redirects=False, timeout=30)
    check(
        "周巡检报告 200、是 xlsx（PK 魔数）且带下载文件名",
        weekly.status_code == 200
        and weekly.content[:2] == b"PK"
        and "spreadsheetml" in weekly.headers.get("content-type", "")
        and ".xlsx" in weekly.headers.get("content-disposition", ""),
        f"HTTP {weekly.status_code}；type={weekly.headers.get('content-type')!r}",
    )
    collect_page = session.get(f"{monitoring_url}/collect", allow_redirects=False, timeout=5)
    check(
        "采集页 200（本冒烟**不触发真实采集**）",
        collect_page.status_code == 200 and "立即采集" in collect_page.text,
        f"HTTP {collect_page.status_code}",
    )
    # 多主机对比页（只读）：断言真的渲染出对比**表头**，而不是只有一个空 200
    # （`<th>IP</th>` 是结构标记，不依赖中文文案是否改过）。
    compare_page = session.get(f"{monitoring_url}/compare", allow_redirects=False, timeout=5)
    check(
        "主机对比页 200 且含对比表表头",
        compare_page.status_code == 200
        and "关键指标对比" in compare_page.text
        and "<th>IP</th>" in compare_page.text,
        f"HTTP {compare_page.status_code}",
    )

    # 批量停用 → 报告排除 → 重新启用（覆盖"停用不进报告"这条口径）。
    # ``ip`` 传**列表**、整体用 dict：requests 才会编码成重复字段形式的表单
    # （传元组列表会被当成裸 body，服务端解析不到 ip）。
    disable = session.post(
        f"{monitoring_url}/hosts/batch",
        data={"csrf_token": monitoring_token, "op": "disable", "ip": [SMOKE_HOST_IP]},
        allow_redirects=False,
        timeout=5,
    )
    report_after = session.get(f"{monitoring_url}/report", allow_redirects=False, timeout=5)
    check(
        "停用主机后：303 且报告不再包含该主机",
        disable.status_code == 303 and SMOKE_HOST_IP not in report_after.text,
        f"HTTP {disable.status_code}；报告仍含主机={SMOKE_HOST_IP in report_after.text}",
    )
    enable = session.post(
        f"{monitoring_url}/hosts/batch",
        data={"csrf_token": monitoring_token, "op": "enable", "ip": [SMOKE_HOST_IP]},
        allow_redirects=False,
        timeout=5,
    )
    # 正向对照：只断言 303 的话，"enable 其实什么都没干"也能过（主机永远回不到报告里）。
    # 报告里 IP **重新出现**才与上面"停用后报告不含该主机"配成一对完整的往返断言。
    report_enabled = session.get(f"{monitoring_url}/report", allow_redirects=False, timeout=5)
    check(
        "重新启用主机：303 且报告重新包含该主机",
        enable.status_code == 303 and SMOKE_HOST_IP in report_enabled.text,
        f"HTTP {enable.status_code}；报告含主机={SMOKE_HOST_IP in report_enabled.text}",
    )

    # ---------- 8b) 主机上报通道（agent）：生成令牌 → 下发 → 心跳 → 上报 → 落库 ----------
    # 全程**真 HTTP**，一台上报主机都不需要（AGENTS.md §2 第 2 条：不连真主机/真 SSH）。
    # 令牌从页面上生成（顺带验 Task 12 的那条路由），明文也只能从**这一次**响应里抠出来。
    # 延迟导入：本脚本本体不依赖 paramiko（`ssh_collector` 顶层 import 它），
    # 只有这一段用到指标清单/线协议编解码。
    from iims_server.agent_protocol import b64_encode  # noqa: PLC0415
    from iims_server.collector.ssh_collector import COLLECTION_COMMANDS  # noqa: PLC0415

    token_page = session.post(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}/agent-token",
        data={"action": "generate", "csrf_token": monitoring_token},
        allow_redirects=False,
        timeout=5,
    )
    agent_token = _bearer_from(token_page.text)
    check(
        "生成上报令牌：200 并当场显示安装命令（明文只此一次）",
        token_page.status_code == 200
        and "/api/agent/install.sh" in token_page.text
        and bool(agent_token),
        f"HTTP {token_page.status_code}；取到令牌={bool(agent_token)}",
    )
    detail_after_token = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    check(
        "刷新详情页后明文不再出现（只显示「已生成」）",
        "/api/agent/install.sh" not in detail_after_token.text
        and "已生成" in detail_after_token.text,
        "详情页仍含安装命令" if "/api/agent/install.sh" in detail_after_token.text else "",
    )
    # 勾这台主机点采集：上报模式的主机**不当场 SSH 采**，而是被下发一次请求 ⇒ 页面显示「待上报」。
    requested = session.post(
        f"{monitoring_url}/collect",
        data={"csrf_token": monitoring_token, "ip": [SMOKE_HOST_IP]},
        allow_redirects=False,
        timeout=5,
    )
    check(
        "上报模式主机在采集页显示「待上报」（已下发，等主机心跳）",
        requested.status_code == 200 and "待上报" in requested.text,
        f"HTTP {requested.status_code}",
    )
    heartbeat = session.post(
        f"{base}/api/agent/heartbeat",
        data=f"agent_version\t1\nhostname\t{b64_encode(b'smoke')}\n",
        headers={
            "Authorization": f"Bearer {agent_token}",
            # 协议是 text/plain（服务端不靠 Content-Type 判协议，这里是为了贴近真 agent）
            "Content-Type": "text/plain; charset=utf-8",
        },
        timeout=5,
    )
    check(
        "agent 心跳：200 并回「要采」+ 命令清单",
        heartbeat.status_code == 200 and "COLLECT\tyes" in heartbeat.text,
        f"HTTP {heartbeat.status_code}；body={_one_line(heartbeat.text)}",
    )
    request_id = next(
        (
            line.split("\t")[1]
            for line in heartbeat.text.splitlines()
            if line.startswith("REQUEST_ID\t")
        ),
        "",
    )
    # 每个指标都回一个"退出码 0 + stdout=1"的结果：验证的是**协议往返与落库**，
    # 不是解析口径（解析由 pytest 的 `test_server_agent_collect` 全覆盖）。
    report_body = f"REQUEST_ID\t{request_id}\nAGENT_VERSION\t1\n" + "".join(
        f"RESULT\t{spec.name}\t0\t{b64_encode(b'1')}\t\n"
        for spec in COLLECTION_COMMANDS
    )
    reported = session.post(
        f"{base}/api/agent/metrics",
        data=report_body,
        headers={
            "Authorization": f"Bearer {agent_token}",
            "Content-Type": "text/plain; charset=utf-8",
        },
        timeout=5,
    )
    expected_saved = f"SAVED\t{len(COLLECTION_COMMANDS)}"
    check(
        "agent 上报：200 且全部指标落库（SAVED 14）",
        reported.status_code == 200 and expected_saved in reported.text,
        f"HTTP {reported.status_code}；body={_one_line(reported.text)}",
    )
    # 未带令牌的匿名探测必须 401（这条接口不认 cookie 会话，也不进页面清单）
    anonymous = session.post(
        f"{base}/api/agent/heartbeat", data="agent_version\t1\n", timeout=5
    )
    check(
        "agent 接口认令牌不认 cookie：已登录的浏览器直接打也是 401",
        anonymous.status_code == 401,
        f"HTTP {anonymous.status_code}",
    )
    collected_detail = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    check(
        "上报后主机详情页显示「最近心跳」且不再说「还没有指标数据」",
        collected_detail.status_code == 200
        and "最近心跳" in collected_detail.text
        and "还没有指标数据" not in collected_detail.text,
        f"HTTP {collected_detail.status_code}",
    )

    # 主机级凭据覆盖：保存后在详情页显示「覆盖（本机）」，且明文不回显。
    override_saved = session.post(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}/credential",
        data={
            "csrf_token": monitoring_token, "action": "save",
            "username": "ops", "password": SMOKE_OVERRIDE_PASSWORD, "key_path": "",
        },
        allow_redirects=False,
        timeout=5,
    )
    detail_after = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    check(
        "保存主机级覆盖 303、详情页显示「覆盖（本机）」且搜不到明文",
        override_saved.status_code == 303
        and "覆盖（本机）" in detail_after.text
        and SMOKE_OVERRIDE_PASSWORD not in detail_after.text,
        f"HTTP {override_saved.status_code}；明文泄露={SMOKE_OVERRIDE_PASSWORD in detail_after.text}",
    )
    # 与"保存"配对的另一半：``clear`` 是**同一条路由**的另一个 action，删掉整行覆盖
    # 后生效来源必须回退到项目默认（否则"清除"只是页面文案变了、库里还在）。
    override_cleared = session.post(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}/credential",
        data={"csrf_token": monitoring_token, "action": "clear"},
        allow_redirects=False,
        timeout=5,
    )
    detail_cleared = session.get(
        f"{monitoring_url}/hosts/{SMOKE_HOST_IP}", allow_redirects=False, timeout=5
    )
    check(
        "清除主机级覆盖 303、详情页回退「未覆盖（使用项目默认）」",
        override_cleared.status_code == 303
        and "未覆盖（使用项目默认，端口" in detail_cleared.text
        and "覆盖（本机）" not in detail_cleared.text,
        f"HTTP {override_cleared.status_code}；仍显示覆盖={'覆盖（本机）' in detail_cleared.text}",
    )

    # ---------- 9) 巡检执行器（S3）：启动 → 轮询 → 报告下载 → 卡片摘要 ----------
    # **不连真实目标**：本冒烟的项目里没有任何检查项/数据库实例，所以执行器加载到空列表、
    # 立刻产出一份 total=0 的自包含报告（真 HTTP、真线程、真落盘，但不发任何外部请求）。
    # 这也顺带验证了空项目的语义：**仍有报告**，不是"ok + 空路径"。
    # 取的是**项目页那个巡检表单自己带的** token（等价于用户在浏览器里点按钮），
    # 不是从 /me 另取一个——后者会让"卡片渲染成空 token"这类缺陷从冒烟里溜过去。
    project_page = session.get(f"{base}/projects/{project_slug}", timeout=5)
    inspect_form = re.search(
        rf'<form method="post" action="/projects/{re.escape(project_slug)}/inspect/http"[^>]*>(.*?)</form>',
        project_page.text,
        re.S,
    )
    inspect_token = _csrf_from(inspect_form.group(1)) if inspect_form else ""
    check(
        "项目页「一键巡检」表单带非空 csrf_token（否则点击必然 400）",
        bool(inspect_token),
        "卡片表单里没有 csrf_token 隐藏域（宏/上下文作用域问题？）",
    )
    started = session.post(
        f"{base}/projects/{project_slug}/inspect/http",
        data={"csrf_token": inspect_token},
        allow_redirects=False,
        timeout=5,
    )
    run_id = started.headers.get("location", "").rsplit("/", 1)[-1]
    check(
        "立即巡检启动 303 → /runs/<id>",
        started.status_code == 303 and run_id.isdigit(),
        f"HTTP {started.status_code}；location={started.headers.get('location')!r}",
    )
    # 2026-11-12 起一键巡检对 agent 主机有报告等待窗口——冒烟机扮演 agent，
    # 在轮次启动后立刻回传本轮数据（否则冒烟主机（回环、无真 agent）会等满 90s）。
    _agent_report_once(session, base, agent_token)
    finished = None
    # 最多 ~10s：一键巡检会连带跑主机采集（`.invalid` 解析立刻失败，但别赌 3s）
    for _ in range(200):
        status_resp = session.get(f"{base}/runs/{run_id}/status.json", timeout=5)
        if status_resp.status_code == 200 and status_resp.json()["status"] != "running":
            finished = status_resp.json()
            break
        time.sleep(0.05)
    # 本冒烟项目里**有一个**检查项，其 URL 是内网地址（连不上）⇒ 正确的终态是 ``fail``，
    # 而且必须**落盘**一份异常报告（与"停止"不同：跑完了就要留证据）。这里钉的是
    # "跑完 + 有结论 + 报数非零"，**不是**某个特定 verdict——冒烟环境能不能连通那个地址
    # 不该决定这条用例的红绿。
    check(
        "轮次跑完并给出结论（status ∈ {ok, fail}，total 反映实际检查项数）",
        bool(finished) and finished["status"] in ("ok", "fail") and finished["total"] >= 1,
        f"最后一次状态：{finished}",
    )
    detail = session.get(f"{base}/runs/{run_id}", timeout=5)
    check(
        "轮次详情页 200 且渲染轮次号与终态徽标",
        detail.status_code == 200
        and f"巡检轮次 #{run_id}" in detail.text
        and ("正常" in detail.text or "异常" in detail.text),
        f"HTTP {detail.status_code}",
    )
    report = session.get(f"{base}/runs/{run_id}/report", timeout=5)
    check(
        "报告下载 200、是自包含 HTML 且含主机分区（一键巡检 = 三合一）",
        report.status_code == 200
        and "<html" in report.text.lower()
        and "主机巡检" in report.text
        and ".html" in report.headers.get("content-disposition", "")
        # 文件名带轮次号：重建出来的内容属于**那一轮**，与磁盘上按日覆盖的那份可区分
        and f"_run{run_id}.html" in report.headers.get("content-disposition", ""),
        f"HTTP {report.status_code}；disposition={report.headers.get('content-disposition')!r}",
    )
    after_inspect = session.get(f"{base}/projects/{project_slug}", timeout=5)
    check(
        "项目页卡片显示最近一次轮次与报告链接（三张卡片共用同一轮）",
        # ⚠️ 断言必须带 `href="` 与 `target="_blank"`：光比 `/runs/{id}/report` 子串的话，
        # `/runs/{id}/report/preview` 会把它顺带满足 —— 卡片链接指回**下载**路由时冒烟照样绿。
        "上次巡检：" in after_inspect.text
        and f'href="/runs/{run_id}/report/preview" target="_blank"' in after_inspect.text,
        "卡片摘要缺失",
    )
    check(
        "不存在的轮次 → 404（与越权同一个字节口径）",
        session.get(f"{base}/runs/999999", timeout=5).status_code == 404,
        "详情路由没把不存在的轮次收敛成 404",
    )

    # 同一天再跑一轮：磁盘上那份报告会被覆盖（按日一份，桌面端口径），但**每一轮的报告
    # 必须仍代表那一轮**（`/runs/<id>/report` 从 DB 重建，v1.0 §8.1）。
    second_start = session.post(
        f"{base}/projects/{project_slug}/inspect/http",
        data={"csrf_token": inspect_token},
        allow_redirects=False,
        timeout=5,
    )
    second_run = second_start.headers.get("location", "").rsplit("/", 1)[-1]
    check(
        "同一天第二轮巡检启动 303 → /runs/<新 id>",
        second_start.status_code == 303 and second_run != run_id,
        f"HTTP {second_start.status_code}；run={second_run!r}",
    )
    _agent_report_once(session, base, agent_token)
    for _ in range(200):
        if session.get(f"{base}/runs/{second_run}/status.json", timeout=5).json()[
            "status"
        ] != "running":
            break
        time.sleep(0.05)
    first_again = session.get(f"{base}/runs/{run_id}/report", timeout=5)
    second_report = session.get(f"{base}/runs/{second_run}/report", timeout=5)
    check(
        "同一天两轮：各自下载到**自己那一轮**的报告（不是同一份文件）",
        first_again.status_code == 200
        and second_report.status_code == 200
        and f"_run{run_id}.html" in first_again.headers.get("content-disposition", "")
        and f"_run{second_run}.html" in second_report.headers.get("content-disposition", ""),
        f"disposition: {first_again.headers.get('content-disposition')!r} / "
        f"{second_report.headers.get('content-disposition')!r}",
    )

    # ---------- 9c) 慢 SQL 监控页面（S+） ----------
    print("  慢 SQL 监控页面...")
    resp = session.get(f"{base}/projects/{project_slug}/slow-sql", timeout=5)
    check(
        "慢 SQL 汇总页面可访问（不 500）",
        resp.status_code < 500,
        f"页面 {resp.status_code}: {resp.text[:200]}",
    )

    resp = session.get(f"{base}/projects/{project_slug}/slow-sql.json", timeout=5)
    check(
        "慢 SQL 汇总 JSON API 可访问（不 500）",
        resp.status_code < 500,
        f"API {resp.status_code}: {resp.text[:200]}",
    )

    resp = session.get(f"{base}/projects/{project_slug}/slow-sql/1", timeout=5)
    check(
        "慢 SQL 详情页面可访问（不 500）",
        resp.status_code < 500,
        f"页面 {resp.status_code}: {resp.text[:200]}",
    )

    resp = session.get(f"{base}/projects/{project_slug}/slow-sql/1.json", timeout=5)
    check(
        "慢 SQL 详情 JSON API 可访问（不 500）",
        resp.status_code < 500,
        f"API {resp.status_code}: {resp.text[:200]}",
    )

    # ---------- 9b) 项目页三张卡片 + 「采集详情」入口 ----------
    fresh_page = session.get(f"{base}/projects/{project_slug}", timeout=5)
    check(
        "项目页有「一键巡检」+ 三张结果卡片（HTTP / 数据库 / 主机）",
        # 三张卡片的标题沿用车道名：应用巡检 / 数据库巡检 / 主机巡检
        all(k in fresh_page.text for k in ("一键巡检", "应用巡检", "数据库巡检", "主机巡检"))
        and f"/projects/{project_slug}/monitoring/collect" in fresh_page.text,
        "卡片或采集详情入口缺失",
    )

    # ---------- 9c) 历史报告（只读页 + 下载某一份） ----------
    reports_page = session.get(f"{base}/projects/{project_slug}/reports", timeout=5)
    check(
        "历史报告页 200 且列出按日归档的报告",
        reports_page.status_code == 200
        and "历史报告" in reports_page.text
        and ".html" in reports_page.text,
        f"HTTP {reports_page.status_code}",
    )
    # 一键巡检会写一份按日报告 ⇒ 列表里至少有一条；取第一条去下载
    archive = re.search(r'/projects/[^"]+/reports/([^"]+\.html)', reports_page.text)
    check(
        "历史报告下载 200（按文件名取回那份归档）",
        archive is not None
        and session.get(f"{base}{archive.group(0)}", timeout=5).status_code == 200,
        f"匹配到：{archive.group(0) if archive else None}",
    )
    # 路径穿越必须被挡（借它读报告目录之外的文件是安全缺陷）
    escaped = session.get(
        f"{base}/projects/{project_slug}/reports/..%2F..%2Fsecret.key", timeout=5
    )
    check("历史报告下载挡住路径穿越（404）", escaped.status_code == 404, f"HTTP {escaped.status_code}")

    # ---------- 9) 关于 / 静态资源 / 自带文档 ----------
    about = session.get(f"{base}/about", allow_redirects=False, timeout=5)
    # 「IIMS v」页脚每页都有，单独用它等于没验；「数据目录」只在该页出现（版本行一并保留）
    check(
        "GET /about 200 且含「数据目录」与版本",
        about.status_code == 200 and "数据目录" in about.text and "IIMS v" in about.text,
        f"HTTP {about.status_code}",
    )
    css = session.get(f"{base}/static/app.css", timeout=5)
    check("/static/app.css 可取", css.status_code == 200 and len(css.text) > 200)
    check("/docs 已关闭（404）", session.get(f"{base}/docs", timeout=5).status_code == 404)

    # ---------- 9) 登出（同样用页面隐藏域里的会话 CSRF token） ----------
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
        # detail 用**整段** stdout（不截断）：只留末行「结果：存在未通过项」恰好把"哪一项 ✗"
        # 截掉；空输出给「（无输出）」，并把 stderr 一并带上（真失败原因常常只在 stderr）
        detail = _full(result.stdout)
        if result.stderr.strip():
            detail += f"；stderr：{_full(result.stderr)}"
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
                    health = wait_for_http(f"{base}/healthz")
                except RuntimeError as exc:
                    check("uvicorn 起得来（/healthz 200 且返回 ok）", False, str(exc))
                else:
                    # 用**真实响应**断言 /healthz 的契约（活着就返回 "ok"），不是常量 True
                    check(
                        "uvicorn 起得来（/healthz 200 且返回 ok）",
                        health.status_code == 200 and health.text.strip() == "ok",
                        _one_line(health.text),
                    )
                    ready = requests.get(f"{base}/readyz", timeout=5, proxies=_NO_PROXY)
                    check("/readyz 就绪", ready.status_code == 200, _one_line(ready.text))
                    _http_checks(base, tmp_path)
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
