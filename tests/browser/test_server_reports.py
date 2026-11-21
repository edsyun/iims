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
