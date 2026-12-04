#!/usr/bin/env python3
"""自动截取 IIMS 用户手册所需的截图。

用法:
    IIMS_PASSWORD='…' .venv311/bin/python scripts/capture_manual_screenshots.py

说明:
    本脚本用真 Chromium 连接运行中的 IIMS 服务端，以管理员账号登录，依次访问
    用户手册各章节对应的页面并截图，输出到 `docs/user-guide/assets/`，
    文件名与 `docs/user-guide/user-manual.md` 里的引用**一一对应**。

    重跑本脚本即"刷新用户手册截图"；手册正文改了章节顺序时，请同步本文件的
    ``SHOTS`` 清单与 md 里的图片引用。

前提:
    - IIMS 服务端可访问（默认 https://iims.example.com/iims/）
    - 已安装 playwright 与 chromium：``pip install playwright && playwright install chromium``

环境变量:
    IIMS_BASE_URL   系统地址（默认 https://iims.example.com/iims）
    IIMS_USERNAME   登录用户名（默认 admin）
    IIMS_PASSWORD   登录密码（**必填**：口令绝不硬编码，也只从环境变量取）

注意:
    BASE_URL 已经带 context path（``/iims``），脚本内部不再拼前缀；
    截图会落到仓库工作区，**不要**把含真实凭据的值写进本文件。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("错误：需要安装 playwright，请运行: pip install playwright")
    print("首次使用请运行: playwright install chromium")
    sys.exit(1)


# ====================================================================
# 配置
# ====================================================================

#: 默认指向生产环境；带 context path，脚本内部直接当根用
BASE_URL = os.environ.get("IIMS_BASE_URL", "https://iims.example.com/iims").rstrip("/")
USERNAME = os.environ.get("IIMS_USERNAME", "admin")
#: **刻意不给默认值**：口令只能由调用方通过环境变量传入
PASSWORD = os.environ.get("IIMS_PASSWORD", "")

SCREENSHOTS_DIR = Path(__file__).resolve().parent.parent / "docs" / "user-guide" / "assets"

#: ``/projects/<slug>`` 形式里**不是项目**的保留段（否则会把导入页当项目）
_RESERVED_PROJECT_SEGMENTS = ("import", "new", "export")


# ====================================================================
# 基础动作
# ====================================================================

def take(page, name: str, *, full: bool = True) -> None:
    """截图到 ``docs/user-guide/assets/<name>``。

    ``full=False`` 只截当前视口——超长页面（如主机详情的指标历史表）用得到，
    整页截图会大到无法在手册里正常展示。
    """
    path = SCREENSHOTS_DIR / name
    page.screenshot(path=str(path), full_page=full)
    print(f"  ✓ {name}")


def goto(page, path: str, *, settle: int = 400) -> None:
    """打开 ``BASE_URL + path`` 并等页面稳定。"""
    page.goto(f"{BASE_URL}{path}")
    page.wait_for_load_state("domcontentloaded")
    page.wait_for_timeout(settle)


def login(page) -> None:
    """在登录页填好凭证并提交。"""
    goto(page, "/login")
    page.fill('input[name="username"]', USERNAME)
    page.fill('input[name="password"]', PASSWORD)
    # 登录页截图必须在**提交之前**截，否则截到的是首页
    take(page, "01-login.png", full=False)
    page.click('button[type="submit"]')
    page.wait_for_url(lambda url: "/login" not in url, timeout=15_000)
    page.wait_for_load_state("domcontentloaded")


def first_project_slug(page) -> str | None:
    """项目列表页里第一个项目的 slug。

    ⚠️ ``/projects/import`` 这类**保留子路径**长得跟项目详情一模一样
    （``/projects/<slug>``），必须排掉，否则会把导入页当成项目、后续截图全错。
    """
    goto(page, "/projects")
    return page.evaluate(
        """(reserved) => {
            const links = [...document.querySelectorAll('a[href*="/projects/"]')];
            for (const el of links) {
                // ⚠️ href 带 context path（形如 /iims/projects/p-0001），
                // 所以只能匹配"结尾"，不能锚定开头
                const m = (el.getAttribute('href') || '').match(/\\/projects\\/([^/]+)$/);
                if (m && !reserved.includes(m[1])) return m[1];
            }
            return null;
        }""",
        _RESERVED_PROJECT_SEGMENTS,
    )


# ====================================================================
# 主流程
# ====================================================================

def main() -> None:
    if not PASSWORD:
        print("错误：未提供登录口令。请用环境变量传入：")
        print("    IIMS_PASSWORD='…' python scripts/capture_manual_screenshots.py")
        sys.exit(2)

    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    print("IIMS 用户手册截图工具")
    print(f"系统地址: {BASE_URL}")
    print(f"用户名:   {USERNAME}")
    print(f"输出目录: {SCREENSHOTS_DIR}\n")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1728, "height": 864})
        page = context.new_page()

        try:
            print(">>> 登录")
            login(page)

            print(">>> 工作台 / 项目")
            goto(page, "/")
            take(page, "02-workbench.png", full=False)

            goto(page, "/projects")
            take(page, "03-project-list.png")

            slug = first_project_slug(page)
            if not slug:
                print("  ⚠ 没有可见项目，项目相关的截图全部跳过")
            else:
                print(f"  使用项目 slug: {slug}")

                print(">>> 项目详情 / 巡检执行组")
                goto(page, f"/projects/{slug}")
                take(page, "04-project-detail.png")
                goto(page, f"/projects/{slug}/targets")
                take(page, "05-http-targets.png")
                goto(page, f"/projects/{slug}/instances")
                take(page, "06-db-instances.png")
                goto(page, f"/projects/{slug}/monitoring")
                take(page, "07-host-monitoring.png")

                print(">>> 运营闭环组")
                goto(page, f"/projects/{slug}/alerts")
                take(page, "08-alerts.png")
                goto(page, f"/projects/{slug}/todos")
                take(page, "09-todos.png")
                goto(page, f"/projects/{slug}/trend")
                take(page, "10-trend.png")

                print(">>> 巡检执行组剩余 / 监控看板 / 资产容量")
                goto(page, f"/projects/{slug}/flink")
                take(page, "19-fl.png")
                goto(page, f"/projects/{slug}/rocketmq")
                take(page, "20-rocketmq.png")
                goto(page, f"/projects/{slug}/k8s")
                take(page, "21-k8s.png")
                goto(page, f"/projects/{slug}/table-stats")
                take(page, "22-table-stats.png")
                goto(page, f"/projects/{slug}/logs")
                take(page, "23-logs.png")

            print(">>> 系统管理（按职责分组）")
            goto(page, "/admin/users")
            take(page, "11-admin-users.png")
            goto(page, "/admin/duties")
            take(page, "12-admin-duties.png")
            goto(page, "/admin/identity")
            take(page, "13-admin-identity.png")
            goto(page, "/admin/approvals")
            take(page, "14-admin-approvals.png")
            goto(page, "/admin/projects")
            take(page, "15-admin-projects.png")
            goto(page, "/admin/grants")
            take(page, "16-admin-grants.png")
            goto(page, "/settings/llm")
            take(page, "17-llm-settings.png")

            print(">>> 关于")
            goto(page, "/about")
            take(page, "18-about.png")

        finally:
            context.close()
            browser.close()

    print(f"\n完成！截图已保存至 {SCREENSHOTS_DIR}")


if __name__ == "__main__":
    main()
