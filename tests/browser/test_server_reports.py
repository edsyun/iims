# tests/browser/test_server_reports.py
"""P1：巡检历史页（原「历史报告」，2026-11-21 升级：轮次表 + 按日报告 + ?day= 筛选）。

钉住的都是**当前实现的事实**：

- 入口是 `GET /projects/{slug}/reports`（**按 slug**），页面上那句 `下载` 指向
  `/projects/{slug}/reports/{文件名}`（模板里对文件名做了 `urlencode`）；
- 只列**认得出日期**的报告（`core.report.report_date_of`：`<项目名>_<日期>.html` 或旧的
  `<日期>.html`）——**每轮重建的那份 `..._run<id>.html` 不在列表里**（它挂在轮次详情页上）；
- 下载走同一份包含性校验（`paths.contained_report_file`），
  越界或不存在一律 **404**（不泄露路径细节）。
"""

from __future__ import annotations

import re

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


def test_archived_report_list_and_download(logged_in_page):
    """跑一轮 ⇒ 当天的**按日报告**出现在历史列表里 ⇒ 点「下载」拿到 HTML。

    同时反向钉住"每轮重建的报告不进列表"（`_run<id>` 只该出现在轮次详情页上）。
    """
    slug = create_project(logged_in_page, unique("历史"))
    run_id = run_one_click(logged_in_page, slug)

    logged_in_page.goto(f"/projects/{slug}/reports")
    content = logged_in_page.content()
    assert "巡检历史" in content
    assert "按日归档报告" in content
    # 每轮重建的那份**不该**被列成历史报告（它挂在 /runs/{id} 上）
    assert f"_run{run_id}" not in content, "每轮重建的报告不该出现在历史列表里"

    with logged_in_page.expect_download() as info:
        logged_in_page.locator('a:has-text("下载")').first.click()
    download = info.value
    assert download.suggested_filename.endswith(".html"), download.suggested_filename
    # 文件名带日期（`report_date_of` 认得出来才会被列表收录）
    assert re.search(r"\d{4}-\d{2}-\d{2}", download.suggested_filename), (
        download.suggested_filename
    )
    text = download.path().read_text(encoding="utf-8")
    assert "IIMS 智能巡检系统报告" in text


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
