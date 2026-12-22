# tests/test_server_report_preview.py
"""四类报告的管理端预览：内容服务的 inline 形态、四个预览页、xlsx→表格转换、审计不重不漏。

分四块钉：
1. **转换契约**（`workbook_to_sheets`：合并区 → rowspan/colspan、表头数据驱动、空行不渲染）；
2. **内容服务**（`?inline=1` → inline + CSP；不带参数 → 逐字仍是 attachment）；
3. **预览页**（四个页面 200、外壳正确；三个 HTML 预览页的 iframe 必须带 sandbox，
   周报是服务端转出的表格、**没有** iframe）；
4. **审计与权限**（预览写 preview_*、下载写 download_*、两者不同时出现；越权 404）。
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import paths  # noqa: E402
from iims_server.dao import inspection_runs as runs_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.models import now_text  # noqa: E402

#: 造出来的报告正文里的稳定标记：用它证明"预览拿到的就是那份报告"。
MARK = "PREVIEW-MARK-42"


def _write_report_file(slug: str, name: str, text: str = "") -> str:
    """在报告根内写一份报告文件，返回**相对路径**（与执行器落盘同形）。"""
    path = paths.reports_dir() / slug / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text or f"<html><body>{MARK}</body></html>", encoding="utf-8")
    return f"reports/{slug}/{name}"


def _run_with_report(conn, slug: str, *, name: str = "报告预览_2026-09-18.html") -> int:
    """造一条**已完成且有报告**的轮次：报告落在报告根内，`report_path` 指向它。

    **不**写任何 `item_result` 行 ⇒ `executor.read_run_report` 返回 `None` ⇒ 走**磁盘文件**那条
    分支（确定性最强：预览拿到的就是我们写进去的那段 HTML）。
    """
    rel = _write_report_file(slug, name)
    run_id = runs_dao.create(slug=slug, kind="http", triggered_by=None, conn=conn)
    conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=?, report_path=? WHERE id=?",
        (now_text(), rel, run_id),
    )
    conn.commit()
    return run_id


def test_workbook_to_sheets_restores_merged_cells_and_skips_empty_rows(server_conn, server_project):
    """用**真跑一遍** `render_weekly_workbook` 的产物做输入（不自造 xlsx）。"""
    from iims_server.reporter.xlsx_preview import workbook_to_sheets
    from iims_server.reporter.xlsx_weekly import render_weekly_workbook
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    report = build_weekly_report(all_scope(), server_conn, server_project, window=window)
    sheets = {sheet["name"]: sheet for sheet in workbook_to_sheets(render_weekly_workbook(report))}

    assert list(sheets) == ["报告摘要", "巡检详情", "风险预判与建议", "本周处置跟踪"]

    summary = sheets["报告摘要"]
    # A1:H1 是那张 8 列的大标题 ⇒ 左上格必须 colspan=8
    assert summary["rows"][0][0]["text"].startswith("零售终端平台")
    assert summary["rows"][0][0]["colspan"] == 8
    assert [cell.get("skip") for cell in summary["rows"][0][1:]] == [True] * 7
    # 空行不渲染：任何一行都不该是"全空"
    assert all(any(cell["text"] for cell in row if not cell.get("skip")) for row in summary["rows"])
    # 表头靠"整行加粗"数据驱动：资产表表头那一行 header=True，数据行不是
    assert any(
        cell.get("header") and cell["text"] == "项目"
        for row in summary["rows"]
        for cell in row
        if not cell.get("skip")
    )
    assert all(
        not cell.get("header")
        for row in summary["rows"]
        for cell in row
        if not cell.get("skip") and cell["text"] == "服务器总数"
    )


def test_workbook_to_sheets_column_widths_are_percentages(server_conn, server_project):
    from iims_server.reporter.xlsx_preview import workbook_to_sheets
    from iims_server.reporter.xlsx_weekly import render_weekly_workbook
    from iims_server.weekly_report import build_weekly_report, resolve_week

    window = resolve_week(None, now=datetime(2026, 9, 18, 10, 0))
    report = build_weekly_report(all_scope(), server_conn, server_project, window=window)
    detail = {s["name"]: s for s in workbook_to_sheets(render_weekly_workbook(report))}["巡检详情"]

    assert len(detail["columns"]) == 16
    assert abs(sum(detail["columns"]) - 100) < 1.0, detail["columns"]


# ==================== Task 2：轮次报告的 inline 与预览页 ====================


def _login(server_client) -> None:
    """超管登录（`login` 夹具的签名是 `(username, password)`）。"""
    from tests.conftest import extract_csrf

    token = extract_csrf(server_client.get("/login").text)
    assert token, "登录页没有可提交的 csrf_token"
    response = server_client.post(
        "/login",
        data={"username": "root", "password": "RootSecret123", "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _audit_rows(conn, action: str) -> list[dict]:
    import json

    rows = conn.execute(
        "SELECT detail_json FROM audit_log WHERE action = ? ORDER BY id", (action,)
    ).fetchall()
    return [json.loads(row["detail_json"]) for row in rows]


def test_run_report_inline_is_the_same_bytes_with_inline_disposition(
    server_client, server_conn, server_project, server_admin
):
    """`?inline=1`：**同一份报告**，但 disposition 变 inline 且带上安全头。"""
    _login(server_client)
    run_id = _run_with_report(server_conn, server_project.slug)

    downloaded = server_client.get(f"/runs/{run_id}/report")
    previewed = server_client.get(f"/runs/{run_id}/report?inline=1")

    assert downloaded.status_code == previewed.status_code == 200
    assert downloaded.content == previewed.content, "inline 不该改变报告内容"
    assert "attachment" in downloaded.headers["content-disposition"]
    assert "inline" in previewed.headers["content-disposition"]
    assert previewed.headers["content-disposition"].startswith("inline;")
    csp = previewed.headers["content-security-policy"]
    assert "default-src 'none'" in csp and "frame-ancestors 'self'" in csp
    assert previewed.headers["x-content-type-options"] == "nosniff"
    assert "content-security-policy" not in downloaded.headers, "下载不该被我们的 CSP 影响"


def test_run_report_preview_page_embeds_a_sandboxed_iframe(
    server_client, server_conn, server_project, server_admin
):
    _login(server_client)
    run_id = _run_with_report(server_conn, server_project.slug)

    page = server_client.get(f"/runs/{run_id}/report/preview")

    assert page.status_code == 200, page.text
    assert f'src="/runs/{run_id}/report?inline=1"' in page.text
    assert re.search(r"<iframe[^>]*\bsandbox\b", page.text), "iframe 必须带 sandbox"
    assert "allow-scripts" not in page.text, "sandbox 绝不能放开脚本"
    assert f'href="/runs/{run_id}/report"' in page.text, "预览页要有下载入口"
    assert MARK in server_client.get(f"/runs/{run_id}/report?inline=1").text


def test_preview_records_its_own_audit_action(server_client, server_conn, server_project, server_admin):
    """审计不重不漏：`?inline=1` 只写 `preview_report`，不带参数只写 `download_report`。"""
    _login(server_client)
    run_id = _run_with_report(server_conn, server_project.slug)

    server_client.get(f"/runs/{run_id}/report/preview")
    # 预览页**外壳**自己不写审计：真实浏览器里紧接着就是 iframe 那次 `?inline=1` 请求，
    # 外壳再记一条就是重复计数（模板注释与 spec §3 都钉了这条）。写审计的是下面那次。
    assert _audit_rows(server_conn, "preview_report") == [], "预览页外壳不该自己写审计"
    server_client.get(f"/runs/{run_id}/report?inline=1")
    assert _audit_rows(server_conn, "preview_report") == [{"kind": "http", "rebuilt": False}]
    assert _audit_rows(server_conn, "download_report") == []

    server_client.get(f"/runs/{run_id}/report")
    assert _audit_rows(server_conn, "download_report") == [{"kind": "http", "rebuilt": False}]
    assert len(_audit_rows(server_conn, "preview_report")) == 1, "预览审计被重复写了"


# ==================== Task 3：归档报告与主机监控报告的 inline 与预览页 ====================


def test_archived_report_inline_and_preview_page(
    server_client, server_conn, server_project, server_admin
):
    _login(server_client)
    name = "预览用例_2026-09-17.html"
    _write_report_file(server_project.slug, name)

    inline = server_client.get(f"/projects/{server_project.slug}/reports/{name}?inline=1")
    assert inline.status_code == 200
    assert inline.headers["content-disposition"].startswith("inline;")
    assert MARK in inline.text

    page = server_client.get(f"/projects/{server_project.slug}/reports/{name}/preview")
    assert page.status_code == 200, page.text
    # 路径段必须**百分号编码**（与列表页的 `| urlencode` 同口径）：不编码时 `#`/`?` 会截断 URL，
    # 症状是"预览 404"，且中文名在属性里原样出现只是"看起来能用"。
    from urllib.parse import quote

    assert f"/projects/{server_project.slug}/reports/{quote(name)}?inline=1" in page.text
    assert f"/projects/{server_project.slug}/reports/{quote(name)}" in page.text
    assert re.search(r"<iframe[^>]*\bsandbox\b", page.text)
    assert "allow-scripts" not in page.text


def test_archived_report_download_keeps_the_rfc5987_chinese_filename(
    server_client, server_project, server_admin
):
    """归档报告**下载**的 `filename*` 必须是百分号编码的真名，不能是字面量 `{quote(...)}`。

    回归：那行 f-string 用单引号包裹却含 `''` ⇒ 字符串被截断，`{quote(target.name)}` 落在
    非 f 片段里被**字面**发出（响应头实测 `filename*=UTF-8{quote(target.name)}`），
    中文文件名因此静默退化成 ASCII 兜底。
    """
    from urllib.parse import quote

    _login(server_client)
    name = "中文名_2026-09-15.html"
    _write_report_file(server_project.slug, name)

    response = server_client.get(f"/projects/{server_project.slug}/reports/{quote(name)}")

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;"), disposition
    assert f"filename*=UTF-8''{quote(name)}" in disposition, disposition
    assert "{quote(" not in disposition, f"f-string 又被空引号截断了：{disposition}"


def test_archived_report_preview_refuses_escaping_paths(
    server_client, server_project, server_admin
):
    """借预览口做路径穿越必须 404（复用 `paths.contained_report_file`，不另写校验）。"""
    _login(server_client)
    assert (
        server_client.get(
            f"/projects/{server_project.slug}/reports/..%2F..%2Fsecret.key/preview"
        ).status_code
        == 404
    )


def test_archived_report_preview_encodes_special_characters_in_the_filename(
    server_client, server_project, server_admin
):
    """文件名里的 `#` / `?` 必须被百分号编码：不编码时 URL 会被当 fragment 截断，
    症状是"预览 404"（而不是报错），排查方向会被完全带偏。"""
    from urllib.parse import quote

    _login(server_client)
    name = "带#号_2026-09-16.html"
    _write_report_file(server_project.slug, name)

    page = server_client.get(f"/projects/{server_project.slug}/reports/{quote(name)}/preview")

    assert page.status_code == 200, page.text
    assert "%23" in page.text, "`#` 没有被编码 —— 浏览器会把它后面当 fragment"
    assert "?inline=1" in page.text


def test_monitoring_preview_meta_has_an_absolute_generation_time(
    server_client, server_project, server_admin
):
    """「生成时间」要是**绝对时间**（报告是现生成的，但恒显示「刚刚」等于没信息）。"""
    from datetime import datetime

    _login(server_client)

    page = server_client.get(f"/projects/{server_project.slug}/monitoring/report/preview")

    assert page.status_code == 200
    assert "生成时间" in page.text
    assert f"{datetime.now().astimezone():%Y-%m-%d}" in page.text, "生成时间必须是绝对日期"
    assert "刚刚" not in page.text


def test_monitoring_report_inline_and_preview_page(
    server_client, server_conn, server_project, server_admin
):
    from iims_server.dao import host_monitor as host_dao

    _login(server_client)
    host_dao.upsert_asset(all_scope(), server_conn, server_project.slug, "10.0.0.9", "应用服务器", "腾讯云", "")

    inline = server_client.get(f"/projects/{server_project.slug}/monitoring/report?inline=1")
    assert inline.status_code == 200
    assert inline.headers["content-disposition"].startswith("inline;")
    assert "10.0.0.9" in inline.text

    page = server_client.get(f"/projects/{server_project.slug}/monitoring/report/preview")
    assert page.status_code == 200, page.text
    assert f"/projects/{server_project.slug}/monitoring/report?inline=1" in page.text
    assert re.search(r"<iframe[^>]*\bsandbox\b", page.text)


# ==================== Task 4：周报（xlsx）的服务端表格预览 ====================


def test_weekly_report_preview_error_does_not_leak_the_template_path(
    server_client, server_project, server_admin, monkeypatch
):
    """模板缺失时预览页 **500 + 不含路径的中文**（与下载口同款脱敏）。

    回归：预览页曾把异常文本原样返回，而它含服务端绝对路径 —— 任何 `VIEW_REPORTS` 用户都看得到。
    """
    from iims_server.reporter import xlsx_weekly

    _login(server_client)
    monkeypatch.setattr(xlsx_weekly, "TEMPLATE_PATH", xlsx_weekly.TEMPLATE_PATH.parent / "nope.xlsx")

    page = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report/preview")

    assert page.status_code == 500
    assert "模板缺失" in page.text, "要给出可操作的中文原因"
    assert "nope.xlsx" not in page.text and "/" not in page.text, f"响应体不该含路径：{page.text!r}"


def test_weekly_report_preview_renders_tables(
    server_client, server_conn, server_project, server_admin
):
    _login(server_client)

    page = server_client.get(f"/projects/{server_project.slug}/monitoring/weekly-report/preview")

    assert page.status_code == 200, page.text
    for name in ("报告摘要", "巡检详情", "风险预判与建议", "本周处置跟踪"):
        assert name in page.text, f"预览页缺少「{name}」表"
    assert "近似预览" in page.text, "必须写明这是近似预览"
    assert "colspan" in page.text, "合并单元格没有被还原（A1:H1 那种大标题）"
    assert f"/projects/{server_project.slug}/monitoring/weekly-report" in page.text, "要有下载入口"
    assert "sandbox" not in page.text, "周报是服务端转的表格，不该有 iframe"


def test_weekly_report_preview_passes_the_week_through_and_is_audited(
    server_client, server_conn, server_project, server_admin
):
    _login(server_client)

    page = server_client.get(
        f"/projects/{server_project.slug}/monitoring/weekly-report/preview?week=2026-09-09"
    )

    assert page.status_code == 200
    assert "2026-09-07 ~ 2026-09-13" in page.text, "元信息要写出解析后的具体区间"
    assert "week=2026-09-09" in page.text, "下载链接要带上同一个 week"
    assert _audit_rows(server_conn, "preview_weekly_report") == [
        {"week": "2026-09-07 ~ 2026-09-13", "hosts": 0}
    ]


# ==================== Task 5：四个预览入口接进页面（入口只增不减） ====================


def test_preview_entries_open_in_a_new_window_and_downloads_stay_in_place(
    server_client, server_conn, server_project, server_admin
):
    """预览入口一律**新开窗口**，下载入口留在当前窗口（用户口径）。

    回归：「查看报告」曾指向**下载**路由（点下去直接下载，而文案写的是"查看"）。
    """
    from urllib.parse import quote

    slug = server_project.slug
    _login(server_client)
    run_id = _run_with_report(server_conn, slug)

    detail = server_client.get(f"/runs/{run_id}").text
    assert f'href="/runs/{run_id}/report/preview" target="_blank" rel="noopener"' in detail
    assert f'href="/runs/{run_id}/report"' in detail, "下载入口仍要在"
    assert f'href="/runs/{run_id}/report" target=' not in detail, "下载不该新开窗口"

    project_page = server_client.get(f"/projects/{slug}").text
    assert (
        f'href="/runs/{run_id}/report/preview" target="_blank" rel="noopener"' in project_page
    ), "卡片上的「查看报告」必须指预览（不是下载）且新开窗口"

    monitoring = server_client.get(f"/projects/{slug}/monitoring").text
    assert f'href="/projects/{slug}/monitoring/report/preview" target="_blank"' in monitoring
    assert f'href="/projects/{slug}/monitoring/report"' in monitoring
    assert 'formtarget="_blank"' in monitoring, "「预览周报」要新开窗口"
    assert 'formtarget="_self"' in monitoring, "「下载 Excel」留在当前窗口"

    # 2026-12-07：按日归档报告段从巡检历史页移除；预览路由本身仍在（Task 3 单独钉）。
    reports = server_client.get(f"/projects/{slug}/reports").text
    archived = f'href="/projects/{slug}/reports/{quote("报告预览_2026-09-18.html")}/preview"'
    assert archived not in reports
    assert f'href="/runs/{run_id}/report/preview" target="_blank"' in reports


def test_entry_points_link_to_preview_and_download(
    server_client, server_conn, server_project, server_admin
):
    """四个入口都在页面上，且预览/下载两个地址都在（不能只留一个）。"""
    slug = server_project.slug
    _login(server_client)
    run_id = _run_with_report(server_conn, slug)

    # ⚠️ 断言必须带 `href="` 前缀：光比路径子串的话，`/x/report` 会被 `/x/report/preview`
    # 顺带满足 —— 下载链接真被删掉时用例照样绿（等于没测）。
    detail = server_client.get(f"/runs/{run_id}").text
    assert f'href="/runs/{run_id}/report/preview"' in detail
    assert f'href="/runs/{run_id}/report"' in detail

    monitoring = server_client.get(f"/projects/{slug}/monitoring").text
    assert f'href="/projects/{slug}/monitoring/report/preview"' in monitoring
    assert f'href="/projects/{slug}/monitoring/report"' in monitoring
    assert f'formaction="/projects/{slug}/monitoring/weekly-report/preview"' in monitoring
    assert f'formaction="/projects/{slug}/monitoring/weekly-report"' in monitoring

    # 巡检历史页现在给的是轮次报告入口 + 批量归档表单（按日报告段已移除）。
    reports = server_client.get(f"/projects/{slug}/reports").text
    assert f'href="/runs/{run_id}/report/preview"' in reports
    assert f'action="/projects/{slug}/reports/archive-batch' in reports


# ==================== 终审评审：预览页元信息与空主机 inline 头的回归 ====================


def test_run_preview_shows_the_verdict(server_client, server_conn, server_project, server_admin):
    """轮次预览页的元信息要有「结论」（= 轮次状态的中文），不能只有时间。"""
    _login(server_client)
    run_id = _run_with_report(server_conn, server_project.slug)   # 这条轮次是 status='ok'

    page = server_client.get(f"/runs/{run_id}/report/preview")

    assert page.status_code == 200
    assert "结论" in page.text and "正常" in page.text


def test_monitoring_inline_headers_also_on_the_empty_project_page(
    server_client, server_project, server_admin
):
    """0 台启用主机时那条中文提示页**也要**有 inline 头（口径是"`?inline=1` 一律 inline + CSP"）。"""
    _login(server_client)

    response = server_client.get(f"/projects/{server_project.slug}/monitoring/report?inline=1")

    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith("inline;")
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"


def test_contained_report_file_rejects_escape_and_directories():
    """包含性校验的**唯一实现**在 `paths`：越界、目录、不存在的相对路径一律 None。

    这是"用户可控文件名"那条路上唯一的守门函数，所以它自己要被直接钉住
    （不再只靠下载路由的间接覆盖）。

    ⚠️ **鉴别力是刻意的**：三个越界向量指向的文件都必须**真实存在**。早先的写法只给一个
    ``reports/演示项目/../../etc/passwd``，而它从不创建 ⇒ ``not target.is_file()`` 就先返回
    ``None``，包含性判断整段删掉用例照样绿（评审用变异测试实测：1861 passed）。
    先真建报告根之外的文件，包含性才成为**唯一**能挡住它的判定。
    """
    outside = paths.data_dir() / "etc" / "passwd"        # 报告根之外，且**真实存在**
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("root:x:0:0::/root:/bin/sh\n", encoding="utf-8")

    assert paths.contained_report_file("reports/演示项目/../../etc/passwd") is None
    assert paths.contained_report_file(str(outside)) is None                 # 绝对路径
    link = paths.reports_dir() / "演示项目" / "escape.sql"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    assert paths.contained_report_file("reports/演示项目/escape.sql") is None  # 符号链接

    # 成功路径也要钉语义：返回**绝对、已 resolve** 的路径（不是原样拼接的相对路径）
    rel_ok = _write_report_file("演示项目", "ok.sql", "select 1;")
    assert paths.contained_report_file(rel_ok) == (
        paths.reports_dir() / "演示项目" / "ok.sql"
    ).resolve()
    assert paths.contained_report_file("reports/演示项目") is None          # 目录不是普通文件
    assert paths.contained_report_file("reports/演示项目/nope.sql") is None
    assert paths.contained_report_file("") is None


def test_contained_report_file_treats_malformed_input_as_unavailable():
    """畸形输入**失败即关闭**：一律返回 ``None``，绝不把异常抛给调用方。

    回归（三类都实测过，每一类都曾冒到路由层变成 **500**，与公开契约"``None`` = 不可用
    （调用方转 404）"矛盾）：

    - NUL 字节：``resolve()`` 抛 ``ValueError: embedded null byte``；
    - 超长文件名：``is_file()`` 抛 ``OSError: [Errno 63] File name too long``；
    - **符号链接环**：``resolve()`` 抛 ``RuntimeError: Symlink loop from ...``
      （``pathlib._raise_symlink_loop``）——它**不是** ``OSError``，所以只收
      ``(ValueError, OSError)`` 的那个版本漏掉它（复审实测：报告目录内自指链接 ⇒ 500）。
    """
    assert paths.contained_report_file("reports/演示项目/a\x00b.html") is None
    assert paths.contained_report_file("reports/演示项目/" + "x" * 5000 + ".html") is None

    loop = paths.reports_dir() / "演示项目" / "loop.html"
    loop.parent.mkdir(parents=True, exist_ok=True)
    loop.symlink_to(loop)                                  # 自指 → Path.resolve() 抛 RuntimeError
    assert paths.contained_report_file("reports/演示项目/loop.html") is None


def test_run_report_download_refuses_an_escaping_report_path(
    server_client, server_conn, server_project, server_admin
):
    """轮次报告下载口是**唯一能带着越界路径走到包含性守卫**的 HTTP 入口：被篡改的 `report_path` 越界 ⇒ 404 无泄漏。

    措辞要准：归档报告下载口对**普通文件名**其实**会**调用守卫（探针实测
    `reports/<slug>/不存在.html` 计到 1 次），只是它的越界 URL 在进路由**之前**就被解码 /
    规范化（`%2F` → `/`、`.` 段被折叠），多出来的路径段让 `{filename}` 根本不匹配 ⇒ 那个
    404 是**路由**给出的，守卫收到的永远不是越界路径（评审对守卫下探针实测 `guard_calls=[]`）。
    轮次报告口从 DB 的 `report_path` 直接拼路径、**不经过**路径参数规范化，所以是唯一能
    真正把越界路径交给守卫的入口。

    鉴别力：删掉包含性判断后，这条会 **200 并把 canary 读出来**。
    """
    canary = "CANARY-ESCAPE-7f3a"
    outside = paths.data_dir() / "secret.txt"        # 报告根之外，且**真实存在**
    outside.write_text(canary, encoding="utf-8")

    _login(server_client)
    # 刻意**不**写 `item_result` 行：`executor.read_run_report` 返回 None ⇒ 走磁盘 `report_path` 分支
    # （与 `_run_with_report` 同款，只是路径由本用例故意写成越界的）。
    run_id = runs_dao.create(
        slug=server_project.slug, kind="http", triggered_by=None, conn=server_conn
    )
    server_conn.execute(
        "UPDATE inspection_run SET status='ok', finished_at=?, report_path=? WHERE id=?",
        (now_text(), f"reports/{server_project.slug}/../../secret.txt", run_id),
    )
    server_conn.commit()

    response = server_client.get(f"/runs/{run_id}/report")

    assert response.status_code == 404, response.text
    assert canary not in response.text
