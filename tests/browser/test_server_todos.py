# tests/browser/test_server_todos.py
"""运维待办批量归档（真实 Chromium）。

HTTP 层用例直接构造 ``todo_ids`` 字段，抓不到「页面 checkbox 字段名写错」这类缺陷：
浏览器提交空列表时服务端只回一句 flash、列表毫无变化，看起来就是"按钮点了没用"。
这里走真实全选 → 点击提交，钉住字段契约与可见反馈。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from pathlib import Path

import pytest

pytestmark = pytest.mark.browser


def test_batch_archive_select_all(logged_in_page, live_server_workdir):
    page = logged_in_page
    name = f"待办归档-{uuid.uuid4().hex[:6]}"
    page.goto("/projects")
    form = page.locator('form[action="/projects"]')
    form.locator('input[name="name"]').fill(name)
    form.locator("button[type=submit]").click()
    page.wait_for_url("**/projects")
    href = page.locator(f'a:has-text("{name}")').first.get_attribute("href")
    assert href and href.startswith("/projects/"), f"没找到新建项目：{href!r}"
    slug = href.rstrip("/").rsplit("/", 1)[-1]

    # 直接写子进程（live_server）的库造一条待办——不发任何真实网络请求。
    db_file = Path(str(live_server_workdir)) / "data" / "iims.db"
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO ops_todo (project_id, source_kind, source_key, title, status,"
            " created_at, updated_at) VALUES (?, 'http_target', '门户', 't', 'pending', ?, ?)",
            (slug, now, now),
        )

    page.goto(f"/projects/{slug}/todos")
    assert page.locator("#checkAll").count() == 1
    page.locator("#checkAll").check()
    assert page.locator("#selectedCount").inner_text() == "1"

    with page.expect_request(
        lambda request: request.method == "POST" and "batch-archive" in request.url
    ) as captured:
        page.locator("[data-batch-op]").click()
    assert "todo_ids=" in (captured.value.post_data or ""), captured.value.post_data

    page.wait_for_load_state("networkidle")
    assert "已归档 1 条待办" in page.content()
    assert 'class="mono">门户<' not in page.content(), "归档后默认列表仍显示该待办"

    page.goto(f"/projects/{slug}/todos?status=archived")
    assert 'class="mono">门户<' in page.content(), "「已归档」筛选里找不到该待办"
