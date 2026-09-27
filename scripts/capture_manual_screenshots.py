#!/usr/bin/env python3
"""自动截取 IIMS 用户手册所需截图。

用法:
    python scripts/capture_manual_screenshots.py

说明:
    本脚本连接运行中的 IIMS 服务端，依次访问各功能页面并截取全屏截图。
    截图保存至 docs/ui/screenshots/ 目录。

前提:
    - IIMS 服务端已启动（默认端口 8642）
    - 已创建管理员账号（用户名/密码通过环境变量传入）

环境变量:
    IIMS_BASE_URL     系统地址（默认 http://127.0.0.1:8642）
    IIMS_USERNAME     登录用户名（默认 admin）
    IIMS_PASSWORD     登录密码（默认 admin）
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
PASSWORD = os.environ.get("IIMS_PASSWORD", "admin")

SCREENSHOTS_DIR = Path(__file__).parent.parent / "docs" / "ui" / "screenshots"

# 需要截取的页面列表（路径 -> 截图文件名）
# 注意：/projects/new 路由不存在——项目创建表单内嵌在 /projects 列表页中，
# 所以跳过该页面；监控/报告等需要 slug 的路径用占位符 "demo-project" 访问。
PAGES = [
    ("/login", "01-login"),
    ("/", "02-dashboard"),
    ("/projects", "03-project-list"),
    # 跳过 "/projects/new"（不存在，表单内嵌在 /projects 中）
    ("/projects/{id}/monitoring", "04-monitoring"),
    ("/projects/{id}/reports", "05-history-reports"),
    ("/admin/users", "06-user-management"),
]


# ====================================================================
# 登录函数
# ====================================================================

def login(page, username: str, password: str) -> None:
    """访问登录页并填写凭证。"""
    page.goto(f"{BASE_URL}/login")
    page.wait_for_load_state("domcontentloaded")

    # 填写用户名
    username_input = page.query_selector('input[name="username"]')
    if username_input:
        username_input.fill(username)

    # 填写密码
    password_input = page.query_selector('input[name="password"]')
    if password_input:
        password_input.fill(password)

    # 点击登录按钮
    login_button = page.query_selector('button[type="submit"]')
    if login_button:
        login_button.click()

    # 等待导航完成（登录成功后跳转到首页）
    page.wait_for_load_state("networkidle", timeout=10000)


# ====================================================================
# 截图函数
# ====================================================================

def take_screenshot(page, filepath: Path) -> None:
    """截取全屏并保存。"""
    page.screenshot(path=str(filepath), full_page=True)
    print(f"  ✓ 截图保存: {filepath.name}")


# ====================================================================
# 主流程
# ====================================================================

def main() -> None:
    """依次访问各页面并截图。"""
    SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

    print(f"IIMS 用户手册截图工具")
    print(f"系统地址: {BASE_URL}")
    print(f"输出目录: {SCREENSHOTS_DIR}\n")

    with sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context()
        page = context.new_page()

        try:
            # 1. 登录
            print(">>> 登录系统...")
            login(page, USERNAME, PASSWORD)
            take_screenshot(page, SCREENSHOTS_DIR / "01-login.png")

            # 2. 首页仪表盘
            print(">>> 首页仪表盘...")
            page.goto(BASE_URL)
            take_screenshot(page, SCREENSHOTS_DIR / "02-dashboard.png")

            # 3. 各项目页面
            print(">>> 遍历功能页面...")
            for path_suffix, filename in PAGES[2:]:  # 跳过 login 和 dashboard
                target = f"{BASE_URL}{path_suffix.format(id='demo-project')}"
                print(f"  - {filename} ({path_suffix})")
                try:
                    page.goto(target)
                    page.wait_for_load_state("domcontentloaded")
                    take_screenshot(page, SCREENSHOTS_DIR / f"{filename}.png")
                except Exception as exc:
                    print(f"    ⚠ 跳过（页面不存在或需要权限）: {exc}")

        finally:
            browser.close()

    print(f"\n完成！截图已保存至 {SCREENSHOTS_DIR}")
    print("提示: 如某些页面需要特定项目数据才能访问，请先在系统中创建测试项目。")


if __name__ == "__main__":
    main()
