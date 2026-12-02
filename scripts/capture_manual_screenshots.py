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


def scroll_to_heading(page, keyword: str) -> bool:
    """把含 ``keyword`` 的标题滚到视口顶部；找不到返回 False。

    主机详情页很长（基本信息 → 凭据 → 趋势 → 历史快照），
    手册要分段展示，靠标题定位比写死像素稳。
    """
    return bool(
        page.evaluate(
            """(kw) => {
                const nodes = [...document.querySelectorAll('h2, h3, h4')];
                const hit = nodes.find((n) => n.textContent.includes(kw));
                if (!hit) return false;
                hit.scrollIntoView({ block: 'start' });
                return true;
            }""",
            keyword,
        )
    )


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


def first_run_id(page, slug: str) -> str | None:
    """项目详情页里"查看报告"链接上的轮次 id（没有轮次时返回 None）。"""
    goto(page, f"/projects/{slug}")
    return page.evaluate(
        """() => {
            // href 带 context path（/iims/runs/21/report/preview），用 * 匹配
            const a = document.querySelector('a[href*="/runs/"]');
            if (!a) return null;
            const m = (a.getAttribute('href') || '').match(/\\/runs\\/(\\d+)/);
            return m ? m[1] : null;
        }"""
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

            print(">>> 首页 / 项目")
            goto(page, "/")
            take(page, "02-my-projects.png", full=False)

            goto(page, "/projects")
            take(page, "03-project-list.png")

            slug = first_project_slug(page)
            if not slug:
                print("  ⚠ 没有可见项目，项目相关的截图全部跳过")
            else:
                print(f"  使用项目 slug: {slug}")

                print(">>> 项目详情")
                goto(page, f"/projects/{slug}")
                take(page, "04-project-detail.png")

                print(">>> 应用巡检")
                goto(page, f"/projects/{slug}/targets")
                take(page, "05-http-targets.png")
                goto(page, f"/projects/{slug}/targets/new")
                take(page, "05b-http-new.png")

                print(">>> 数据库巡检")
                goto(page, f"/projects/{slug}/instances")
                take(page, "06-db-instances.png")
                goto(page, f"/projects/{slug}/instances/new")
                take(page, "06b-db-new.png")

                print(">>> 主机巡检")
                goto(page, f"/projects/{slug}/monitoring")
                take(page, "07-host-monitoring.png")
                goto(page, f"/projects/{slug}/monitoring/hosts/new")
                take(page, "08-host-new.png")

                # 单机详情：第一台主机的 IP 从列表页取
                goto(page, f"/projects/{slug}/monitoring")
                ip = page.evaluate(
                    """() => {
                        const a = document.querySelector('a[href*="/monitoring/hosts/"]');
                        if (!a) return null;
                        const m = (a.getAttribute('href') || '').match(/hosts\\/([^/]+)$/);
                        return m ? decodeURIComponent(m[1]) : null;
                    }"""
                )
                if ip:
                    print(f"  使用主机: {ip}")
                    goto(page, f"/projects/{slug}/monitoring/hosts/{ip}", settle=800)
                    take(page, "09-host-detail.png", full=False)

                    if scroll_to_heading(page, "趋势"):
                        page.wait_for_timeout(400)
                        take(page, "09b-host-detail-history.png", full=False)
                    if scroll_to_heading(page, "历史快照"):
                        page.wait_for_timeout(400)
                        take(page, "09c-host-detail-snapshots.png", full=False)
                else:
                    print("  ⚠ 该项目没有主机，单机详情截图跳过")

                goto(page, f"/projects/{slug}/monitoring/compare")
                take(page, "10-host-compare.png")
                goto(page, f"/projects/{slug}/monitoring/collect")
                take(page, "11-host-collect.png")

                print(">>> 报告")
                goto(page, f"/projects/{slug}/reports")
                take(page, "15-reports-list.png")

                run_id = first_run_id(page, slug)
                if run_id:
                    print(f"  使用轮次: #{run_id}")
                    goto(page, f"/runs/{run_id}")
                    take(page, "16-run-detail.png")
                    goto(page, f"/runs/{run_id}/report/preview")
                    take(page, "16b-report-preview.png")
                else:
                    print("  ⚠ 该项目还没有巡检轮次，轮次报告截图跳过")

                goto(page, f"/projects/{slug}/monitoring/weekly-report/preview", settle=1500)
                take(page, "22-weekly-report.png")
                goto(page, f"/projects/{slug}/monitoring/report/preview")
                take(page, "23-host-report.png")

                print(">>> 慢 SQL / 结构对比")
                goto(page, f"/projects/{slug}/slow-sql")
                take(page, "21-slow-sql.png")
                goto(page, f"/projects/{slug}/db-tools")
                take(page, "17-db-tools.png")

            print(">>> 系统管理")
            goto(page, "/admin/users")
            take(page, "12-user-management.png")
            goto(page, "/admin/grants")
            take(page, "13-project-grants.png")
            goto(page, "/admin/audit")
            take(page, "14-audit.png")

            print(">>> 配置包 / 关于 / 个人设置")
            goto(page, "/projects/import")
            take(page, "18-import.png")
            goto(page, "/about")
            take(page, "19-about.png")
            goto(page, "/me")
            take(page, "20-me.png")

        finally:
            context.close()
            browser.close()

    print(f"\n完成！截图已保存至 {SCREENSHOTS_DIR}")


if __name__ == "__main__":
    main()
