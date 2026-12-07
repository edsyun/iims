# tests/browser/test_server_reports.py
"""P1：巡检历史页（轮次表 + 批量归档 + ?day= 筛选；按日归档报告段已移除）。

钉住的都是**当前实现的事实**：

- 入口是 `GET /projects/{slug}/reports`（**按 slug**）；页面只有巡检轮次表，
  「按日归档报告」整段已从本页移除（报告文件仍可按文件名下载，见 HTTP 用例）；
- 轮次表支持表头全选 + 批量归档，checkbox 字段名必须是 `run_ids`——
  字段名写错时 POST 空列表只回 flash，HTTP 层直造字段名的用例抓不到（避坑 24）；
- 下载走同一份包含性校验（`paths.contained_report_file`），
  越界或不存在一律 **404**（不泄露路径细节）。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from iims_server import db
from iims_server.core.models import Target
from iims_server.dao import inspection_runs as runs_dao
from iims_server.dao import item_results as results_dao
from iims_server.models import now_text
from tests.browser.conftest import ADMIN_USERNAME, VIEWER_USERNAME, grant_project_role
from tests.browser.test_server_inspection import run_one_click
from tests.browser.test_server_projects import create_project, unique

pytestmark = pytest.mark.browser

#: 在**页面会话里**问一个状态码（见 `test_server_inspection.FETCH_JSON_JS` 的同一理由：
#: 裸 `requests` 没有会话 cookie，问什么都是"未登录"的结果）。
FETCH_STATUS_JS = """async (url) => {
  const r = await fetch(url, {credentials: "same-origin"});
  return r.status;
}"""


def fetch_status(page, url: str) -> int:
    return page.evaluate(FETCH_STATUS_JS, url)


def test_history_page_has_no_dated_report_section(logged_in_page):
    """巡检历史页只剩轮次表；按日归档报告整段不再出现（文件本身没删）。"""
    slug = create_project(logged_in_page, unique("历史"))
    run_one_click(logged_in_page, slug)

    logged_in_page.goto(f"/projects/{slug}/reports")
    content = logged_in_page.content()
    assert "巡检历史" in content and "巡检轮次" in content
    assert "按日归档报告" not in content
    assert "下载" not in content


def test_history_batch_archive_select_all(logged_in_page, live_server_workdir):
    """真浏览器：全选 → 批量归档 → POST 体含 run_ids → flash 与列表变化。"""
    slug = create_project(logged_in_page, unique("归档轮次"))
    db_file = Path(str(live_server_workdir)) / "data" / "iims.db"
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO inspection_run (project_slug, kind, triggered_by, started_at, status)"
            " VALUES (?, 'http', 'root', ?, 'ok')",
            (slug, now),
        )

    page = logged_in_page
    page.goto(f"/projects/{slug}/reports")
    assert page.locator("#checkAll").count() == 1
    page.locator("#checkAll").check()
    assert page.locator("#selectedCount").inner_text() == "1"

    with page.expect_request(
        lambda r: r.method == "POST" and "archive-batch" in r.url
    ) as captured:
        page.locator("[data-batch-op]").click()
    assert "run_ids=" in (captured.value.post_data or ""), captured.value.post_data

    page.wait_for_load_state("networkidle")
    assert "已归档 1 轮巡检记录" in page.content()
    assert 'href="/runs/' not in page.content(), "归档后默认列表不该再有轮次"

    page.goto(f"/projects/{slug}/reports?show_archived=1")
    assert "已归档" in page.content()
    assert page.locator('input[name="run_ids"]').count() == 1


def test_history_default_range_and_pagination(logged_in_page, live_server_workdir):
    """默认近 7 天 + 日期框回填今天 -7 天；每页 1 条时翻页控件可用。"""
    slug = create_project(logged_in_page, unique("分页历史"))
    db_file = Path(str(live_server_workdir)) / "data" / "iims.db"
    today = datetime.now().astimezone().date()
    with sqlite3.connect(db_file) as conn:
        for days in (0, 1, 10):
            conn.execute(
                "INSERT INTO inspection_run (project_slug, kind, triggered_by, started_at, status)"
                " VALUES (?, 'http', 'root', ?, 'ok')",
                (slug, f"{today - timedelta(days=days)}T08:00:00+08:00"),
            )

    page = logged_in_page
    page.goto(f"/projects/{slug}/reports")
    assert page.locator('select[name="range"]').input_value() == "7d"
    assert page.locator('input[name="day"]').input_value() == (
        today - timedelta(days=7)
    ).isoformat()
    assert "共 2 轮" in page.content(), "10 天前的轮次不该出现在默认近 7 天里"

    page.goto(f"/projects/{slug}/reports?range=all&page_size=1")
    assert "第 1 / 3 页（共 3 轮）" in page.content()
    assert page.locator('a:has-text("下一页")').count() == 1
    page.locator('a:has-text("下一页")').click()
    assert "第 2 / 3 页（共 3 轮）" in page.content()


def test_archived_report_path_traversal_and_missing_file_are_404(logged_in_page):
    """借下载口读报告目录**之外**的文件必须 404；报告目录里不存在的文件同样 404。

    口径要说清：这条证明的是"这个 URL 拿不到越界内容"——在本层它由**路由段匹配**先挡下
    （`%2F` 解码成 `/` + `.` 段规范化让 `{filename}` 不匹配），**不是**包含性校验的举证
    （下方那条 `nope.html` 反而**会**让守卫被调用一次，只是收到的不是越界路径）。
    包含性校验本身由 `tests/test_server_report_preview.py` 直接钉：
    `test_contained_report_file_rejects_escape_and_directories`（函数级，越界向量指向真实存在的
    文件）与 `test_run_report_download_refuses_an_escaping_report_path`（轮次报告口，全仓库唯一
    能**带着越界路径**走到守卫的 HTTP 入口）。两层都要有：路由层挡不住时，文件层还在。
    """
    slug = create_project(logged_in_page, unique("穿越"))
    encoded = f"/projects/{slug}/reports/..%2F..%2Fsecret.key"
    assert fetch_status(logged_in_page, encoded) == 404
    # 反向护栏：同一台前缀上，**合法但不存在的**文件名也是 404（证明不是"前缀被禁"）
    assert fetch_status(logged_in_page, f"/projects/{slug}/reports/nope.html") == 404


def _stage_failed_run(db_path, slug, label):
    """只写已完成的假结果，不启动巡检、采集或通知。"""
    conn = db.connect(db_path)
    try:
        run_id = runs_dao.create(slug, "http", ADMIN_USERNAME, conn=conn)
        target = Target(name=label, url="https://synthetic.example.test")
        results_dao.replace_for_run(run_id, [{
            "kind": "http", "name": target.name, "verdict": "fail",
            "detail": {"target": target.to_dict(), "http_status": 503},
        }], conn=conn)
        with db.transaction(conn):
            conn.execute(
                "UPDATE inspection_run SET status='fail', finished_at=?, report_path=? WHERE id=?",
                (now_text(), f"reports/{slug}/synthetic.html", run_id),
            )
        return run_id
    finally:
        conn.close()


def test_system_message_opens_report_only_for_visible_project(
    logged_in_page, viewer_page, live_server_workdir,
):
    """从首页消息点击本项目报告，别的项目在页面和直达 URL 均不可见。"""
    visible_slug = create_project(logged_in_page, unique("消息可见"))
    hidden_slug = create_project(logged_in_page, unique("消息不可见"))
    grant_project_role(logged_in_page, VIEWER_USERNAME, visible_slug, "viewer")
    db_path = live_server_workdir / "data" / "iims.db"
    assert db_path.is_file()
    visible_run = _stage_failed_run(db_path, visible_slug, "可见异常对象")
    hidden_run = _stage_failed_run(db_path, hidden_slug, "不可见异常对象")

    viewer_page.goto("/")
    messages = viewer_page.locator("section").filter(
        has=viewer_page.get_by_role("heading", name="系统消息", exact=True),
    )
    assert messages.get_by_text("1 项失败 · 连续 1 轮", exact=False).is_visible()
    assert messages.get_by_text("可见异常对象 — 检查失败（HTTP 503）", exact=False).is_visible()
    assert messages.get_by_text("不可见异常对象", exact=False).count() == 0
    link = messages.get_by_role("link", name="查看本轮报告", exact=True)
    assert link.get_attribute("href") == f"/runs/{visible_run}/report/preview"
    link.click()
    viewer_page.wait_for_url(f"**/runs/{visible_run}/report/preview")
    viewer_page.frame_locator("iframe").get_by_text("可见异常对象", exact=True).first.wait_for()

    assert fetch_status(viewer_page, f"/runs/{hidden_run}/report/preview") == 404
