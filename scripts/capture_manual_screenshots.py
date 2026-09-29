#!/usr/bin/env python3
"""自动截取 IIMS 用户手册所需截图。

用法:
    python scripts/capture_manual_screenshots.py

说明:
    本脚本连接运行中的 IIMS 服务端，以 admin 账号登录，依次访问各功能页面
    并截取全屏截图。截图保存至 docs/ui/screenshots/ 目录。

前提:
    - IIMS 服务端已启动（默认端口 8642）
    - 已创建管理员账号（默认 admin / Fts#20262025）

环境变量:
    IIMS_BASE_URL     系统地址（默认 http://127.0.0.1:8642）
    IIMS_USERNAME     登录用户名（默认 admin）
    IIMS_PASSWORD     登录密码（默认 Fts#20262025）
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

BASE_URL = os.environ.get("IIMS_BASE_URL", "http://127.0.0.1:8642")
USERNAME = os.environ.get("IIMS_USERNAME", "admin")
PASSWORD = os.environ.get("IIMS_PASSWORD", "Fts#20262025")

SCREENSHOTS_DIR = Path(__file__).parent.parent / "docs" / "ui" / "screenshots"


# ====================================================================
# 登录
# ====================================================================

def login(page, username: str, password: str) -> None:
    """访问登录页并填写凭证。"""
    page.goto(f"{BASE_URL}/login")
    page.wait_for_load_state("domcontentloaded")

    username_input = page.query_selector('input[name="username"]')
    if username_input:
        username_input.fill(username)

    password_input = page.query_selector('input[name="password"]')
    if password_input:
        password_input.fill(password)

    login_button = page.query_selector('button[type="submit"]')
    if login_button:
        login_button.click()

    page.wait_for_load_state("networkidle", timeout=10000)


def take_screenshot(page, filepath: Path) -> None:
    """截取全屏并保存。"""
    page.screenshot(path=str(filepath), full_page=True)
    print(f"  ✓ {filepath.name}")


def get_first_project_slug(page) -> str | None:
    """从项目列表页面获取第一个项目 slug。

    返回第一个项目的链接中的 slug，没有则返回 None。
    """
    page.goto(f"{BASE_URL}/projects")
    page.wait_for_load_state("domcontentloaded")
    # 查找第一个项目卡片或链接
    link = page.query_selector('a[href*="/projects/"]:not([href="/projects"]):not([href="/projects/import"])')
    if link:
        href = link.get_attribute("href")
        if href:
            # 从 /projects/<slug> 或 /projects/<slug>/... 提取 slug
            parts = href.rstrip("/").split("/")
            if len(parts) >= 3:
                return parts[2]
    return None


# ====================================================================
# 主流程
# ====================================================================

def main() -> None:
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    print(f"IIMS 用户手册截图工具")
    print(f"系统地址: {BASE_URL}")
    print(f"用户名:   {USERNAME}")
    print(f"输出目录: {SCREENSHOTS_DIR}\n")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()

        try:
            # 1. 登录
            print(">>> 登录系统...")
            login(page, USERNAME, PASSWORD)

            # 截图：登录后首页
            take_screenshot(page, SCREENSHOTS_DIR / "01-login.png")

            # 2. 项目列表
            print(">>> 项目列表...")
            page.goto(f"{BASE_URL}/projects")
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(500)
            take_screenshot(page, SCREENSHOTS_DIR / "03-project-list.png")

            # 找到第一个项目 slug
            slug = get_first_project_slug(page)
            if slug:
                print(f"  找到测试项目 slug: {slug}")

                # 3. HTTP 巡检页面
                print(">>> HTTP 巡检页面...")
                page.goto(f"{BASE_URL}/projects/{slug}")
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(500)
                take_screenshot(page, SCREENSHOTS_DIR / "05-http-inspection.png")

                # 4. 数据库巡检页面
                print(">>> 数据库巡检页面...")
                page.goto(f"{BASE_URL}/projects/{slug}/instances")
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(500)
                take_screenshot(page, SCREENSHOTS_DIR / "06-db-inspection.png")

                # 5. 主机监控页面
                print(">>> 主机监控页面...")
                page.goto(f"{BASE_URL}/projects/{slug}/monitoring")
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(500)
                take_screenshot(page, SCREENSHOTS_DIR / "07-host-monitoring.png")

                # 6. 历史报告页面
                print(">>> 历史报告页面...")
                page.goto(f"{BASE_URL}/projects/{slug}/reports")
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(500)
                take_screenshot(page, SCREENSHOTS_DIR / "08-history-reports.png")
            else:
                print("  ⚠ 未找到项目，HTTP/DB/主机/报告相关页面跳过")

            # 7. 用户管理页面
            print(">>> 用户管理页面...")
            page.goto(f"{BASE_URL}/admin/users")
            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(500)
            take_screenshot(page, SCREENSHOTS_DIR / "09-user-management.png")

        finally:
            browser.close()

    print(f"\n完成！截图已保存至 {SCREENSHOTS_DIR}")


if __name__ == "__main__":
    main()