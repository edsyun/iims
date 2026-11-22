# tests/browser/_functional_helpers.py
"""功能用例的**共享辅助**（非用例模块，pytest 不收集——文件名不带 test_ 前缀）。

只放「每个功能测试文件都要用、且与单个模块无关」的东西；模块私有的断言细节
留在各自文件里（与 `test_server_projects.py` 等既有文件的本地辅助同一分工）。
"""

from __future__ import annotations

import uuid

from tests.browser.conftest import ADMIN_PASSWORD, ADMIN_USERNAME  # noqa: F401  再导出 convenience


def unique(prefix: str) -> str:
    """给每个用例一份**唯一**的项目名（同一个 session 级服务被所有用例共用）。"""
    return f"{prefix}-{uuid.uuid4().hex[:6]}"


def create_project(page, name: str) -> str:
    """在 `/projects` 列表页的内嵌表单里建一个**空项目**，返回 slug。

    浏览器车道的硬约束（AGENTS.md §2 第 2 条）：只造空项目——三类对象
    （检查项 / 数据库实例 / 主机）都不造，巡检引擎无事可做，绝不连真实目标。
    """
    page.goto("/projects")
    form = page.locator('form[action="/projects"]')
    form.locator('input[name="name"]').fill(name)
    form.locator('input[name="customer"]').fill("浏览器测试")
    form.locator('button[type="submit"]').click()
    page.wait_for_url("**/projects")
    href = page.locator(f'a:has-text("{name}")').first.get_attribute("href")
    assert href and href.startswith("/projects/"), f"列表里没找到 {name} 的链接：{href!r}"
    return href.rstrip("/").rsplit("/", 1)[-1]
