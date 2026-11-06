# tests/browser/test_server_inspection.py
"""P1：一键巡检的**真实链路**（提交 → 303 轮次详情 → 轮询 → 下载合并报告）。

这条链路是"页面上的按钮到底能不能用"的唯一端到端证据 —— `smoke_server.py` 用 `requests`
直接打接口，证明不了"按钮在表单里、CSRF 在隐藏域里、303 跳到对的轮次、轮询接口真被页面用"。

钉住的都是**当前实现的事实**：

- 「一键巡检」是**全页唯一**的巡检按钮（三张卡片只有摘要），提交到
  `POST /projects/{slug}/inspect/http`（**HTTP 那条路由就是"一键巡检"**，一次跑齐三项）
  → **303 `/runs/{id}`**（不是 200 渲染、也不是 `/inspect/all` 这种不存在的路由）；
- 详情页轮询 `GET /runs/{id}/status.json`（**不是** `/runs/{id}.json`），状态一变
  `location.reload()`；`status` 取值是 `running` / `ok` / `fail` / `stopped` / `skipped`；
- 报告在 `GET /runs/{id}/report`，**从 DB 重建**（`read_run_report`），文件名带 `_run<id>`；
- **空项目**（无检查项 / 无实例 / 无主机）⇒ 三块都无事可做、秒级完成 ⇒ **不连任何真实目标**
  （AGENTS.md §2 第 2 条）。
"""

from __future__ import annotations

import re
import time
import uuid


import pytest

from tests.browser.test_server_projects import create_project, unique

pytestmark = pytest.mark.browser


#: 在**页面里**发同源 fetch —— 这正是 `run_detail.html` 里那三行 JS 的做法
#: （`fetch(url, {credentials: "same-origin"})`），所以它测的是**页面真实走的路径**，
#: 而不是"测试进程另开一个匿名客户端"。裸 `requests` 没有会话 cookie，问到的只是跳登录页，
#: 会以 `JSONDecodeError` 的形式炸掉（实测踩到）。
FETCH_JSON_JS = """async (url) => {
  const r = await fetch(url, {credentials: "same-origin"});
  return {status: r.status, body: await r.json()};
}"""


def fetch_json(page, url: str) -> dict:
    """用页面自己的会话抓一个 JSON 接口，返回 `{"status": ..., "body": ...}`。"""
    return page.evaluate(FETCH_JSON_JS, url)


def wait_run_finished(page, run_id: int, *, timeout_s: float = 60.0) -> dict:
    """轮询**页面 JS 用的那个** `status.json`，直到终态，返回最后一次载荷。

    ⚠️ 刻意**不用**"`page.content()` 里找「运行中」"这种写法：终态时页面的 JS 会
    `location.reload()`，在那期间读 `page.content()` 会撞上"执行上下文被销毁"，是**随机红**。
    直接问接口既确定又快（空项目通常一轮不到一秒）。
    """
    url = f"/runs/{run_id}/status.json"
    deadline = time.monotonic() + timeout_s
    body: dict = {}
    while time.monotonic() < deadline:
        body = fetch_json(page, url)["body"]
        if body.get("status") != "running":
            return body
        page.wait_for_timeout(300)
    raise AssertionError(f"轮次 {run_id} 一直停在运行中：{body}（看 uvicorn.log）")


def run_one_click(page, slug: str) -> int:
    """在项目页点「一键巡检」，等它跑完，返回 run_id。"""
    page.goto(f"/projects/{slug}")
    page.click('button:has-text("一键巡检")')
    page.wait_for_url(re.compile(r"/runs/\d+$"))          # 303 的落点
    run_id = int(page.url.rstrip("/").rsplit("/", 1)[-1])
    wait_run_finished(page, run_id)
    return run_id


def download_report(page, run_id: int) -> str:
    """点**详情页上那个下载链接**、把报告拿下来，返回文本（报告是 UTF-8）。

    ⚠️ 用点击、**不用** `page.goto("/runs/{id}/report")`：报告是
    `Content-Disposition: attachment`，导航到附件时 Playwright 会直接抛
    `Page.goto: Download is starting`（实测踩到）。点链接才是用户真实路径。
    """
    page.goto(f"/runs/{run_id}")
    with page.expect_download() as info:
        page.click(f'a[href="/runs/{run_id}/report"]')
    download = info.value
    assert download.suggested_filename.endswith(".html"), download.suggested_filename
    assert f"run{run_id}" in download.suggested_filename, download.suggested_filename
    return download.path().read_text(encoding="utf-8")


def test_one_click_flow_ends_on_run_detail_and_card_shows_latest(logged_in_page):
    """点一下 ⇒ 落到**轮次详情页**且已是终态 ⇒ 项目页三张卡片都指向这一轮。"""
    slug = create_project(logged_in_page, unique("巡检"))
    run_id = run_one_click(logged_in_page, slug)

    logged_in_page.goto(f"/runs/{run_id}")
    content = logged_in_page.content()
    assert f"巡检轮次 #{run_id}" in content
    assert "运行中" not in content, "轮次详情页仍在运行中"
    assert "正常" in content or "异常" in content, "终态没渲染出来"

    logged_in_page.goto(f"/projects/{slug}")
    content = logged_in_page.content()
    assert "上次巡检" in content
    # 一键巡检 = 一轮一份结果：三张卡片都读**同一轮**，所以三处摘要同时出现
    assert content.count(f"/runs/{run_id}/report") >= 1


def test_run_report_downloads_as_merged_html(logged_in_page):
    """下载下来的是 HTML，且**主机分区**（一键巡检新并进来的那块）在报告里。

    ⚠️ 这里**不**断言「数据库巡检」这几个字：数据库分区的标题是**条件渲染**的
    （`core/report.py` 里 `if db_checks:` 才写 `<h2>数据库巡检</h2>`），空项目没有任何实例 ⇒
    该标题**本就不该出现**。换成"有数据才有分区"是**正确**行为，不该被测试逼成永远渲染。
    真的合并正确性（有数据时三块都在）由 `tests/test_server_report_merge.py` 的离线用例
    （假 SSH + 假引擎）钉，那条路径不需要真目标。
    """
    slug = create_project(logged_in_page, unique("报告"))
    run_id = run_one_click(logged_in_page, slug)
    html = download_report(logged_in_page, run_id)

    assert "IIMS 智能巡检系统报告" in html
    assert "主机巡检" in html, "合并报告里没有主机分区"
    # 空项目的主机分区：一览表给出 colspan 空态行（表头保留），不再有孤立的「没有主机」段落
    assert "当前项目无已启用主机" in html, "空项目的主机分区应给出一览表空态行"
    # 空项目没有 HTTP 检查项 ⇒ 报告里没有异常结论（页脚那句「… 异常 0 · 预警 0」算得出来；
    # 旧的「汇总表格」已随 Task 8 删除，不能再当 fallback）
    assert "异常 0" in html


def test_status_endpoint_payload_shape(logged_in_page):
    """页面 JS 依赖的轮询接口本身可达、字段齐全（坏了页面会永远停在"运行中"）。"""
    slug = create_project(logged_in_page, unique("轮询"))
    run_id = run_one_click(logged_in_page, slug)
    result = fetch_json(logged_in_page, f"/runs/{run_id}/status.json")
    assert result["status"] == 200, result
    payload = result["body"]
    assert set(payload) >= {"status", "done", "total", "kind"}
    assert payload["status"] in ("ok", "fail", "stopped", "skipped")
    assert payload["kind"] in ("http", "db", "hosts")


def test_run_status_guard_requires_login(page, base_url):
    """轮询接口不是"登录前可看"的：未登录访问 `status.json` 不该给数据。

    这里**正好**用得上 `page.request` 的那个特性：它是**独立 cookie 罐**（见
    `test_server_projects.py` 里的踩坑记录），所以它天然是"匿名访客"。
    匿名拿到 303（跳登录）/ 404 都算挡住了，**唯独不能是 200 + JSON**。
    """
    resp = page.request.get(f"{base_url}/runs/1/status.json", max_redirects=0)
    assert not (
        resp.status == 200 and "json" in resp.headers.get("content-type", "")
    ), f"未登录就拿到了轮询数据：{resp.status} {resp.headers.get('content-type')}"
