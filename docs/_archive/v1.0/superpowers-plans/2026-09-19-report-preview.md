# 巡检报告管理端预览 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 四类报告（轮次 / 历史按日 / 主机监控 / 周报）都能在服务端 UI 里**直接看**，不必先下载再打开；下载入口与行为一个字节不改。

**Architecture:** 三个 HTML 内容路由加一个 `?inline=1` 参数（`attachment` ↔ `inline` + 收紧的 CSP），复用它做 iframe 源；**四个薄预览页**共用 `report_preview.html`（HTML 类内嵌 `sandbox` iframe，周报类渲染 xlsx 转出的表格）。审计与响应头都收进**各一个** helper，避免安全/审计逻辑在多处复制。

**Tech Stack:** Python 3.11 / FastAPI + Jinja2 / SQLite / pytest（`.venv311`）/ `openpyxl`（已在 `[server]` extras）

**Spec:** `docs/superpowers/specs/2026-09-19-report-preview-design.md`

---

## 文件结构

| 文件 | 职责 | 变更 |
| --- | --- | --- |
| `iims_server/reporter/xlsx_preview.py` | xlsx → 预览表格结构（**纯函数**，不碰 DB） | **新建** |
| `iims_server/web/templates/report_preview.html` | 四个预览页共用的外壳（元信息 + 下载/返回 + iframe 或表格） | **新建** |
| `iims_server/web/routes_inspection.py` | `inline_report_headers()` / `audit_report_read()` 两个 helper + 轮次/归档两个内容路由加 `inline` + 两个预览页 | 改 |
| `iims_server/web/routes_monitoring.py` | 主机监控内容路由加 `inline` + 两个预览页（监控报告 / 周报） | 改 |
| `iims_server/dao/audit.py` | `ACTION_LABELS` 加两条 | 改 |
| `templates/run_detail.html`、`project_reports.html`、`project_monitoring.html` | 四个入口 | 改 |
| `tests/test_server_projects_isolation.py` | `_PAGE_TEMPLATES` 加 4 条（26→30）+ `_PAGES_EXCEPTIONS` 加 4 条 | 改 |
| `tests/test_server_report_preview.py` | 本计划的用例 | **新建** |
| `AGENTS.md` | §3/§4 补预览口径 | 改 |

**两条贯穿全程的硬约束（写代码时随时回看）**：

1. **`inline=False` 的代码路径与响应头逐字不变** —— 既有下载用例就是这条不变式的证据。
2. **每个 `audit_dao.record(action=...)` 必须是常量字符串**（`tests/test_server_audit_labels.py` 的 AST 守卫）；
   所以审计只收进 `audit_report_read()` 一个 helper，里面用 `if inline: … else: …` **两次字面量调用**，
   而不是 `action=... if inline else ...`。

---

## Task 1: xlsx → 预览表格结构

**Files:**
- Create: `iims_server/reporter/xlsx_preview.py`
- Test: `tests/test_server_report_preview.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/test_server_report_preview.py
"""四类报告的管理端预览：内容服务的 inline 形态、四个预览页、xlsx→表格转换、审计不重不漏。

分四块钉：
1. **转换契约**（`workbook_to_sheets`：合并区 → rowspan/colspan、表头数据驱动、空行不渲染）；
2. **内容服务**（`?inline=1` → inline + CSP；不带参数 → 逐字仍是 attachment）；
3. **预览页**（四个页面 200、外壳正确、iframe 必须带 sandbox）；
4. **审计与权限**（预览写 preview_*、下载写 download_*、两者不同时出现；越权 404）。
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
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
    # 表头靠"整行加粗"数据驱动：资产表表头那一行 header=True，标题行也是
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

    assert len(detail["columns"]) == 14
    assert abs(sum(detail["columns"]) - 100) < 1.0, detail["columns"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q`
Expected: FAIL —— `ModuleNotFoundError: No module named 'iims_server.reporter.xlsx_preview'`

- [ ] **Step 3: 写实现**

```python
# iims_server/reporter/xlsx_preview.py
"""把周报 xlsx 转成可交给 Jinja 的**预览表格结构**（纯函数、不碰 DB）。

为什么需要它：浏览器不能原生渲染 xlsx，而"在管理端预览"要求不下载也能看。这里**只还原结构**
（合并区、表头、列宽比例、空行），**不还原**颜色 / 数字格式 / 换行 —— 那是 Excel 的能力，
预览页会如实写明"近似预览"（`report_preview.html` 的 `note`）。

两处刻意的形状：

1. **`openpyxl` 延迟到函数内 import**：与 `xlsx_weekly.render_weekly_workbook` 同一条口径——
   顶层 import 会让"没装依赖"变成 import 期崩溃，而不是一句可操作的中文错误。
2. **表头靠数据判定**（整行非空格全为粗体），**不写死行号**：模板一改行号，写死的就会静静错位。
   实测清理后的模板里，"大标题 / 章节标题 / 表头"三类恰好都是粗体行，副标题（报告周期那行）不是。
"""

from __future__ import annotations

from io import BytesIO
from typing import Any

__all__ = ["MAX_PREVIEW_ROWS", "workbook_to_sheets"]

#: 单表渲染上限（超过就只渲染前 N 行并置 `truncated`）。当前最大 61 台 × 14 列，正常触发不了；
#: 写它是防御性的：将来数据量涨了，页面不会变成几万行的 DOM。
MAX_PREVIEW_ROWS = 500


def _column_widths(sheet) -> list[float]:  # noqa: ANN001
    """每列宽度的**百分比**（按该表总宽归一化；拿不到宽度就给均分）。"""
    from openpyxl.utils import get_column_letter

    raw: list[float] = []
    for index in range(1, sheet.max_column + 1):
        dimension = sheet.column_dimensions.get(get_column_letter(index))
        width = getattr(dimension, "width", None)
        raw.append(float(width) if width else 0.0)
    total = sum(raw)
    if total <= 0:
        even = round(100.0 / max(1, len(raw)), 2)
        return [even] * len(raw)
    return [round(width / total * 100, 2) for width in raw]


def _filled_cells(sheet, row: int) -> list[Any]:  # noqa: ANN001
    return [
        sheet.cell(row=row, column=column)
        for column in range(1, sheet.max_column + 1)
        if sheet.cell(row=row, column=column).value not in (None, "")
    ]


def workbook_to_sheets(content: bytes) -> list[dict[str, Any]]:
    """把 xlsx 字节转成 ``[{"name", "columns", "rows", "truncated"}]``。

    每格是 ``{"text", "colspan", "rowspan", "header", "skip"}``；被合并区覆盖的非左上格
    ``skip=True``（模板里**不输出**该 ``<td>``，否则表格会多出空格子）。空行不渲染；
    **不裁空列**（裁了会与表头错位）。
    """
    from openpyxl import load_workbook

    workbook = load_workbook(BytesIO(content))
    sheets: list[dict[str, Any]] = []

    for name in workbook.sheetnames:
        sheet = workbook[name]
        columns = _column_widths(sheet)

        spans: dict[tuple[int, int], tuple[int, int]] = {}
        covered: set[tuple[int, int]] = set()
        for merged in sheet.merged_cells.ranges:
            spans[(merged.min_row, merged.min_col)] = (
                merged.max_row - merged.min_row + 1,
                merged.max_col - merged.min_col + 1,
            )
            for row in range(merged.min_row, merged.max_row + 1):
                for column in range(merged.min_col, merged.max_col + 1):
                    if (row, column) != (merged.min_row, merged.min_col):
                        covered.add((row, column))

        rows: list[list[dict[str, Any]]] = []
        truncated = False
        for row in range(1, sheet.max_row + 1):
            filled = _filled_cells(sheet, row)
            if not filled:
                continue                      # 空行不渲染
            if len(rows) >= MAX_PREVIEW_ROWS:
                truncated = True
                break
            header = all(bool(getattr(cell.font, "bold", False)) for cell in filled)
            cells: list[dict[str, Any]] = []
            for column in range(1, sheet.max_column + 1):
                if (row, column) in covered:
                    cells.append({"skip": True})
                    continue
                rowspan, colspan = spans.get((row, column), (1, 1))
                value = sheet.cell(row=row, column=column).value
                cells.append(
                    {
                        "text": "" if value is None else str(value),
                        "colspan": colspan,
                        "rowspan": rowspan,
                        "header": header,
                        "skip": False,
                    }
                )
            rows.append(cells)

        sheets.append({"name": name, "columns": columns, "rows": rows, "truncated": truncated})

    return sheets
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q`
Expected: `2 passed`

- [ ] **Step 5: 提交**

```bash
git add iims_server/reporter/xlsx_preview.py tests/test_server_report_preview.py
git commit -m "feat(reporter): xlsx→预览表格结构（合并区还原 + 表头数据驱动 + 空行不渲染）"
```

---

## Task 2: 两个 helper + 轮次报告的 inline 与预览页

**Files:**
- Modify: `iims_server/web/routes_inspection.py`（helper、`download_run_report`、新预览页路由）
- Create: `iims_server/web/templates/report_preview.html`
- Test: `tests/test_server_report_preview.py`

- [ ] **Step 1: 写失败测试**（追加到 `tests/test_server_report_preview.py`）

```python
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

    # ① 打开**预览页外壳**本身**不写**审计（报告字节还没发出去）
    server_client.get(f"/runs/{run_id}/report/preview")
    assert _audit_rows(server_conn, "preview_report") == []
    # ② 真正读报告的是 iframe 那次 `?inline=1` 请求 ⇒ 只有它写 `preview_report`
    server_client.get(f"/runs/{run_id}/report?inline=1")
    assert _audit_rows(server_conn, "preview_report") == [{"kind": "http", "rebuilt": False}]
    assert _audit_rows(server_conn, "download_report") == []

    server_client.get(f"/runs/{run_id}/report")
    assert _audit_rows(server_conn, "download_report") == [{"kind": "http", "rebuilt": False}]
    assert len(_audit_rows(server_conn, "preview_report")) == 1, "预览审计被重复写了"
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q -k "inline or preview_page or own_audit"`
Expected: FAIL —— `/runs/{id}/report/preview` 404（路由不存在）、`inline` 未生效

- [ ] **Step 3: 加两个 helper**

在 `iims_server/web/routes_inspection.py` 的 `_contained_report_file` **之后**插入：

```python
#: `?inline=1`（预览）时追加到报告响应上的安全头。
#:
#: - `default-src 'none'` 覆盖了 `script-src` ⇒ **归档报告里的脚本即使被直接打开也不会执行**
#:   （历史报告是磁盘上的任意 HTML，可能来自桌面端或手工拷入，这是本功能唯一真正的风险点）；
#: - `style-src 'unsafe-inline'` 是必需的：报告全用内联样式；
#: - `frame-ancestors 'self'` 既允许我们自己的预览页内嵌，又挡住别的站点嵌入（点击劫持）；
#: - `nosniff` 禁止内容类型嗅探。
#: **刻意不给 `img-src`**：我们生成的报告里没有图片；将来真要放图/外链，必须来这里显式放开。
_INLINE_REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'"


def inline_report_headers(filename: str) -> dict[str, str]:
    """预览（`inline=True`）时**覆盖**报告响应的 `Content-Disposition` 并加安全头。

    `inline=False`（下载）**完全不经过它** —— 那条路逐字保持改前行为，既有下载用例就是证据。
    文件名仍按 RFC 5987 给 UTF-8 真名（HTTP 头是 latin-1，中文直接塞会 `UnicodeEncodeError`），
    这样"预览时另存为"拿到的还是正确文件名。
    """
    ascii_name = filename.encode("ascii", "ignore").decode("ascii") or "report.html"
    return {
        "content-disposition": (
            f'inline; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(filename)}'
        ),
        "content-security-policy": _INLINE_REPORT_CSP,
        "x-content-type-options": "nosniff",
    }


def audit_report_read(
    conn: sqlite3.Connection,
    *,
    inline: bool,
    user: User,
    object_type: str,
    object_id: str,
    project_id: str,
    detail: dict,
    ip: str,
) -> None:
    """报告**被读出去**时的审计：下载 → ``download_report``，预览 → ``preview_report``。

    ⚠️ `action` 必须是**常量字符串**：`tests/test_server_audit_labels.py` 用 `ast` 扫全部
    `audit_dao.record(action=...)` 调用点，写成变量或条件表达式会让标签检查漏掉它（守卫会响亮失败）。
    所以这里刻意 `if/else` **两次字面量调用**，而不是 `action=... if inline else ...` ——
    把这条规则留在**一个**地方，比在三处路由里各写一遍更不容易破。
    """
    common = {
        "user_id": user.id,
        "object_type": object_type,
        "object_id": str(object_id),
        "project_id": project_id,
        "detail": detail,
        "ip": ip,
    }
    if inline:
        audit_dao.record(conn, action="preview_report", **common)
    else:
        audit_dao.record(conn, action="download_report", **common)
```

- [ ] **Step 4: 改轮次报告路由（`inline` + 走 helper）**

`download_run_report` 的签名加 `inline: bool = Query(False)`（`Query` 若未 import 就从 `fastapi` 引入），
并把函数体里的两处审计与两处响应构造改成：

```python
    rebuilt = executor.read_run_report(run_id, conn=conn)
    if rebuilt is not None:
        html, filename = rebuilt
        audit_report_read(
            conn,
            inline=inline,
            user=user,
            object_type="run",
            object_id=run_id,
            project_id=row["project_slug"],
            detail={"kind": row["kind"], "rebuilt": True},
            ip=deps.client_ip(request),
        )
        headers = {"content-disposition": (
            f'attachment; filename="{filename.encode("ascii", "ignore").decode("ascii") or f"run{run_id}.html"}"; '
            f"filename*=UTF-8''{quote(filename)}"
        )}
        if inline:
            headers.update(inline_report_headers(filename))
        return Response(content=html, media_type="text/html", headers=headers)
```
（⚠️ 上面那段是为了让你看清改动位置；**实现时**把 `headers` 那句保持原来的两行写法不动、
只在末尾加 `if inline: headers.update(inline_report_headers(filename))` ——
`inline=False` 时必须逐字等于改前。）

文件回落那条分支同样处理：

```python
    audit_report_read(
        conn,
        inline=inline,
        user=user,
        object_type="run",
        object_id=run_id,
        project_id=row["project_slug"],
        detail={"kind": row["kind"], "rebuilt": False},
        ip=deps.client_ip(request),
    )
    response = FileResponse(
        target,
        media_type="text/html",
        filename=target.name,
        content_disposition_type="attachment",
    )
    if inline:
        response.headers.update(inline_report_headers(target.name))
    return response
```

- [ ] **Step 5: 加模板**

新建 `iims_server/web/templates/report_preview.html`：

```html
{% extends "base.html" %}
{% block title %}{{ title }} · IIMS 服务器版{% endblock %}
{% block content %}
<h1>{{ title }}</h1>
{% if meta %}
<p class="muted">
  {% for label, value in meta %}{{ label }}：<span class="mono">{{ value }}</span>{% if not loop.last %} · {% endif %}{% endfor %}
</p>
{% endif %}
{# 预览页自身**不写审计**：报告字节是 iframe 那次 `?inline=1` 请求发的，那里已经记了
   `preview_report`；在这里再记一次就是重复计数。 #}
<p class="actions">
  <a class="btn primary" href="{{ download_url }}">下载</a>
  <a class="btn" href="{{ back_url }}">返回</a>
</p>
<p class="muted">{{ note }}</p>
{% if iframe_url %}
{# ⚠️ `sandbox` 是承重的，且**绝不能**加 `allow-scripts` / `allow-same-origin`：
   历史按日报告是磁盘上的任意 HTML（桌面端拷入/手工丢入），禁用脚本后它连"带着会话同源发请求"
   都做不到。报告只有内联 CSS，所以关掉脚本不影响观感。 #}
<iframe src="{{ iframe_url }}" sandbox title="{{ title }}"
        style="width:100%; height:78vh; border:1px solid #d0d5dd; border-radius:8px; background:#fff;"></iframe>
{% else %}
{% for sheet in sheets %}
<section class="card">
  <h2>{{ sheet.name }}</h2>
  {% if sheet.truncated %}<p class="muted">该表过长，仅预览前 {{ sheet.rows | length }} 行；完整内容请下载 xlsx。</p>{% endif %}
  <div style="overflow-x:auto;">
    <table class="table">
      <colgroup>{% for width in sheet.columns %}<col style="width: {{ width }}%">{% endfor %}</colgroup>
      <tbody>
        {% for row in sheet.rows %}
        <tr>{% for cell in row %}{% if not cell.skip %}{% if cell.header %}<th{% if cell.colspan > 1 %} colspan="{{ cell.colspan }}"{% endif %}{% if cell.rowspan > 1 %} rowspan="{{ cell.rowspan }}"{% endif %}>{{ cell.text }}</th>{% else %}<td{% if cell.colspan > 1 %} colspan="{{ cell.colspan }}"{% endif %}{% if cell.rowspan > 1 %} rowspan="{{ cell.rowspan }}"{% endif %}>{{ cell.text }}</td>{% endif %}{% endif %}{% endfor %}</tr>
        {% endfor %}
      </tbody>
    </table>
  </div>
</section>
{% endfor %}
{% endif %}
{% endblock %}
```

- [ ] **Step 6: 加轮次报告预览页路由**

在 `routes_inspection.py` 的 `download_run_report` **之后**插入：

> ⚠️ **`/runs/*` 上不许挂 `dependencies=_REQUIRE_VIEW`**：它是 `deps.require_project(...)`，只从
> **路径参数**取 `project_id`，而 `/runs/*` 没有这个参数 ⇒ 依赖解析期 `RuntimeError` → **500**
> （该文件开头第 38-41 行已写明这条规则，下载路由本身也没挂）。授权照下载同款走
> `_visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)`（越权/不存在 → 统一 404）。

```python
@router.get("/runs/{run_id}/report/preview")
def preview_run_report(
    request: Request,
    run_id: int,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """轮次报告的**管理端预览页**（外壳：元信息 + 下载/返回 + 沙箱 iframe）。

    权限与下载一致（``VIEW_REPORTS``）；报告不存在时与下载**同口径 404**，不另造错误语义。
    """
    row = _visible_run(request, run_id, scope, conn, rbac.Capability.VIEW_REPORTS)
    project = projects_dao.get(scope, conn, row["project_slug"])
    if project is None or not row["report_path"]:
        return PlainTextResponse("该轮次没有报告（已停止或执行失败）", status_code=404)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 巡检轮次 #{run_id}",
        meta=[
            ("项目", project.name),
            ("轮次", f"#{run_id}"),
            ("类型", "HTTP 巡检" if row["kind"] == "http" else "数据库巡检"),
            ("开始", row["started_at"]),
            ("完成", row["finished_at"] or "—"),
        ],
        iframe_url=f"/runs/{run_id}/report?inline=1",
        download_url=f"/runs/{run_id}/report",
        back_url=f"/runs/{run_id}",
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )
```

（`render` / `projects_dao` 若该模块未 import，按该文件既有 import 风格补上。）

- [ ] **Step 6b: 两条必须顺手做的改动（否则守卫会红）**

(a) **`ACTION_LABELS` 提前加一行**（原计划放在 Task 5，但本任务的 Step 7 要求
`test_server_audit_labels.py` 全过，而那条守卫是**双向**扫描——加了动作没标签就红）：
`iims_server/dao/audit.py` 里加 `"preview_report": "预览报告",`。
（`preview_weekly_report` **留到 Task 4** 用到时才加；早了就是孤儿标签，同样会红。）

(b) **页面清单登记**（同一条道理：本任务新增了"会渲染页面的 GET"，两条源码扫描护栏立刻会红，
**不许把红旗留到下一个提交**）：`tests/test_server_projects_isolation.py` 的 `_PAGE_TEMPLATES` 末尾加

```python
    ("report_preview_run", "/runs/{run_id}/report/preview"),
```
并把唯一那处写死计数改成 `assert len(pages) == len(_PAGE_TEMPLATES) == 27, ...`；
`_PAGES_EXCEPTIONS` 加一条（键 `_canonical_route("/runs/{run_id}/report/preview")`，理由：
"纯只读外壳：只有一个 `<iframe sandbox>` 与两个 `<a>`，且**它自身不写审计**（字节由 iframe 那次
`?inline=1` 请求发出去、在那边记 `preview_report`）；没有任何 `<form>`，所以不进 PAGES"）。

> **后续任务的计数推进**：Task 3 加 2 条（27→29）、Task 4 加 1 条（29→30）。
> **每个提交都必须是全绿的** —— 这是本仓库的硬约定（曾经因为"半提交"让 `develop` 红过一整天）。

- [ ] **Step 7: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q`
Expected: `5 passed`
Run: `.venv311/bin/python -m pytest tests/test_server_inspection.py tests/test_server_report_merge.py tests/test_server_audit_labels.py tests/test_server_projects_isolation.py -q`
Expected: 全过（**下载路径没被改动**的证据）

- [ ] **Step 8: 提交**

```bash
git add iims_server/web/routes_inspection.py iims_server/web/templates/report_preview.html tests/test_server_report_preview.py
git commit -m "feat(web): 报告预览外壳 + 轮次报告 ?inline=1（inline 头 + 预览审计）"
```

---

## Task 3: 归档报告与主机监控报告的预览

**Files:**
- Modify: `iims_server/web/routes_inspection.py`（归档内容路由 + 预览页）、`iims_server/web/routes_monitoring.py`（监控内容路由 + 预览页）
- Test: `tests/test_server_report_preview.py`

- [ ] **Step 1: 写失败测试**（追加）

```python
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
    assert f"/projects/{server_project.slug}/reports/{name}?inline=1" in page.text
    assert re.search(r"<iframe[^>]*\bsandbox\b", page.text)
    assert "allow-scripts" not in page.text


def test_archived_report_preview_refuses_escaping_paths(
    server_client, server_project, server_admin
):
    """借预览口做路径穿越必须 404（复用 `_contained_report_file`，不另写校验）。"""
    _login(server_client)
    assert (
        server_client.get(
            f"/projects/{server_project.slug}/reports/..%2F..%2Fsecret.key/preview"
        ).status_code
        == 404
    )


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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q -k "archived or monitoring_report_inline"`
Expected: FAIL —— 两个预览页 404、`inline` 未生效

- [ ] **Step 3: 改归档报告内容路由**

`download_archived_report` 的签名加 `inline: bool = Query(False)`；把它的审计换成 `audit_report_read(...)`
（`object_type="project"`、`object_id=project.slug`、`project_id=project.slug`、
`detail={"kind": "archived", "rebuilt": False}`），并在返回前加：

```python
    response = FileResponse(
        target,
        media_type="text/html",
        headers={"content-disposition": (
            f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(target.name)}'
        )},
    )
    if inline:
        response.headers.update(inline_report_headers(target.name))
    return response
```

- [ ] **Step 4: 加归档报告预览页路由**

在归档内容路由**之后**插入：

```python
@router.get(
    "/projects/{project_id}/reports/{filename}/preview", dependencies=_REQUIRE_VIEW
)
def preview_archived_report(
    request: Request,
    project_id: str,
    filename: str,
    scope: Scope = Depends(deps.get_scope),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    """历史报告的**管理端预览页**。

    路径包含性校验**复用** :func:`_contained_report_file`（安全逻辑只有一份：越界、不存在、
    非普通文件一律 404，不泄露路径细节）。
    """
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    target = _contained_report_file(f"reports/{project.slug}/{filename}")
    if target is None:
        return PlainTextResponse("报告文件不存在或不可访问", status_code=404)
    encoded = quote(filename)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · {filename}",
        meta=[
            ("项目", project.name),
            ("文件", filename),
            ("大小", f"{max(1, round(target.stat().st_size / 1024))} KB"),
        ],
        iframe_url=f"/projects/{project.slug}/reports/{encoded}?inline=1",
        download_url=f"/projects/{project.slug}/reports/{encoded}",
        back_url=f"/projects/{project.slug}/reports",
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )
```

- [ ] **Step 5: 改主机监控内容路由 + 加预览页**

`export_report` 加 `inline: bool = Query(False)`；审计换成
`audit_report_read(..., action 由 inline 决定, object_type="project", object_id=project.slug,
detail={"kind": "monitoring", "rebuilt": True}, ...)`，并在 disposition 之后加：

```python
    if inline:
        response.headers.update(inline_report_headers(filename))
```
（`export_report` 现在**没有**审计调用 —— 它只导出 HTML；本任务顺带给它补上
`audit_report_read(...)`（`object_type="project"`、`detail={"kind": "monitoring", "rebuilt": True}`），
这样"预览监控报告"也有审计。**注意**：`ACTION_LABELS` 的两条新标签在 Task 5 的登记里加，
本任务先加实现，跑测试时若 `test_server_audit_labels.py` 报缺标签，就把 Task 5 的标签**提前到这里**加。）

再加预览页路由：

```python
@router.get(
    "/projects/{project_id}/monitoring/report/preview", dependencies=_REQUIRE_VIEW
)
def preview_monitoring_report(
    request: Request,
    project_id: str,
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """主机监控报告的**管理端预览页**（外壳 + 沙箱 iframe）。"""
    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)
    hosts = host_dao.list_assets(scope, conn, project_id, only_enabled=True)
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 主机监控 · {project.name}",
        meta=[("项目", project.name), ("已启用主机", f"{len(hosts)} 台")],
        iframe_url=f"/projects/{project.slug}/monitoring/report?inline=1",
        download_url=f"/projects/{project.slug}/monitoring/report",
        back_url=f"/projects/{project.slug}/monitoring",
        note="预览对脚本做了安全限制；要看原始效果请下载后本地打开。",
    )
```

- [ ] **Step 6: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q`
Expected: `8 passed`
Run: `.venv311/bin/python -m pytest tests/test_server_inspection.py tests/test_server_web_monitoring.py -q`
Expected: 全过

- [ ] **Step 6b: 两条页面清单登记（27 → 29）**

`tests/test_server_projects_isolation.py`：`_PAGE_TEMPLATES` 末尾加

```python
    ("report_preview_archived", "/projects/{slug}/reports/{filename}/preview"),
    ("report_preview_monitoring", "/projects/{slug}/monitoring/report/preview"),
```
写死计数 `== 27` 改成 `== 29`；`_PAGES_EXCEPTIONS` 加两条（键分别是
`_canonical_route("/projects/{project_id}/reports/{filename}/preview")` 与
`_canonical_route("/projects/{project_id}/monitoring/report/preview")`，理由同 Task 2 那条：
纯只读外壳、无 `<form>`、自身不写审计）。

- [ ] **Step 6c: `preview_report` 的标签在 Task 2 已加过，本任务不要再加**

（`export_report` 补的审计走 `audit_report_read`，用的就是 `preview_report` / `download_report`
两个已有动作，不需要新标签。）

- [ ] **Step 7: 提交**

```bash
git add iims_server/web/routes_inspection.py iims_server/web/routes_monitoring.py tests/test_server_projects_isolation.py tests/test_server_report_preview.py
git commit -m "feat(web): 归档报告与主机监控报告的 ?inline=1 与预览页（含监控报告补审计）"
```

---

## Task 4: 周报预览页（表格）

**Files:**
- Modify: `iims_server/web/routes_monitoring.py`
- Test: `tests/test_server_report_preview.py`

- [ ] **Step 1: 写失败测试**（追加）

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q -k weekly_report_preview`
Expected: FAIL —— 404

- [ ] **Step 3: 加周报预览页路由**

在 `export_weekly_report` **之后**插入（`iims_server/web/routes_monitoring.py`）：

```python
@router.get(
    "/projects/{project_id}/monitoring/weekly-report/preview", dependencies=_REQUIRE_VIEW
)
def preview_weekly_report(
    request: Request,
    project_id: str,
    week: str = Query(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    scope: Scope = Depends(deps.get_scope),
):
    """周报的**管理端预览页**：服务端把 xlsx 转成表格（浏览器不能原生渲染 xlsx）。

    这是四个预览页里**唯一自己写审计**的一个（`preview_weekly_report`）：表格是它渲染的，
    没有第二次请求；另外三个 HTML 预览页只是外壳，字节由 iframe 那次 `?inline=1` 发出去、
    由那边记 `preview_report`——**同一次浏览只留一条审计**。
    """
    from ..reporter.xlsx_preview import workbook_to_sheets
    from ..reporter.xlsx_weekly import WeeklyReportUnavailable, render_weekly_workbook
    from ..weekly_report import build_weekly_report, resolve_week

    project = projects_dao.get(scope, conn, project_id)
    if project is None:
        return _not_found(request)

    window = resolve_week(week or None)
    report = build_weekly_report(scope, conn, project, window=window)
    try:
        sheets = workbook_to_sheets(render_weekly_workbook(report))
    except WeeklyReportUnavailable as exc:
        _logger.exception("周报预览生成失败：%s", exc)
        return PlainTextResponse(str(exc), status_code=500)

    audit_dao.record(
        conn,
        action="preview_weekly_report",
        user_id=user.id,
        object_type="project",
        object_id=project.slug,
        project_id=project.slug,
        detail={"week": window.label, "hosts": len(report.hosts)},
        ip=deps.client_ip(request),
    )
    download = f"/projects/{project.slug}/monitoring/weekly-report"
    if week:
        download = f"{download}?week={quote(week)}"
    return render(
        request,
        "report_preview.html",
        active="projects",
        title=f"报告预览 · 周巡检报告 · {project.name}",
        meta=[("项目", project.name), ("报告周期", window.label), ("纳入主机", f"{len(report.hosts)} 台")],
        sheets=sheets,
        download_url=download,
        back_url=f"/projects/{project.slug}/monitoring",
        note="近似预览：不还原颜色、数字格式与换行；正式填报请下载 xlsx。",
    )
```

- [ ] **Step 4: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py -q`
Expected: `10 passed`

- [ ] **Step 4b: 一条登记（29 → 30）+ 一条审计标签**

(a) `tests/test_server_projects_isolation.py`：`_PAGE_TEMPLATES` 末尾加

```python
    ("report_preview_weekly", "/projects/{slug}/monitoring/weekly-report/preview"),
```
写死计数 `== 29` 改成 `== 30`；`_PAGES_EXCEPTIONS` 加一条
（键 `_canonical_route("/projects/{project_id}/monitoring/weekly-report/preview")`，理由：
"外壳 + 服务端转出的表格，**既没有 `<iframe>` 也没有 `<form>`**，且**它自己写** `preview_weekly_report`
审计（表格是它渲染的，没有第二次请求）"）。

(b) `iims_server/dao/audit.py` 的 `ACTION_LABELS` 加 `"preview_weekly_report": "预览周报",`
（**这是本任务才用到的新动作**；`preview_report` 在 Task 2 已加过，别重复）。

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py tests/test_server_audit_labels.py tests/test_server_projects_isolation.py -q`
Expected: 全过

- [ ] **Step 5: 提交**

```bash
git add iims_server/web/routes_monitoring.py iims_server/dao/audit.py tests/test_server_projects_isolation.py tests/test_server_report_preview.py
git commit -m "feat(web): 周报预览页（xlsx→表格，近似预览说明 + preview_weekly_report 审计）"
```

---

## Task 5: 四个入口（登记与标签已随页面落地）

> 计划初稿把"页面清单登记 + 两个审计标签"全压在本任务，结果是**前面两个提交在 develop 上是红的**
> ——那违背"每个提交全绿"的硬约定。现已改成**随页面落地就登记**：Task 2 加 1 条（26→27）、
> Task 3 加 2 条（27→29）、Task 4 加 1 条（29→30）并在各自提交里带上对应的审计标签。
> 所以**本任务不再改** `audit.py` 与隔离套件，只做入口 + 核对。

**Files:**
- Modify: `templates/run_detail.html`、`templates/project_reports.html`、`templates/project_monitoring.html`
- Test: `tests/test_server_report_preview.py`

- [ ] **Step 1: 四个入口**

(a) `templates/run_detail.html`：把报告卡片里的下载链接改成预览为主、下载为次：

```html
  <p>
    <a class="btn primary" href="/runs/{{ run.id }}/report/preview">预览本轮报告</a>
    <a class="btn" href="/runs/{{ run.id }}/report">下载本轮报告（HTML）</a>
  </p>
```

(b) `templates/project_reports.html`：表格操作列改成两个链接，并改页面说明：

```html
        <td>
          <a href="/projects/{{ project.slug }}/reports/{{ report.name | urlencode }}/preview">预览</a>
          · <a href="/projects/{{ project.slug }}/reports/{{ report.name | urlencode }}">下载</a>
        </td>
```
页面说明里"想看**某一轮**的原始结果请到那一轮的详情页下载"改成"…请到那一轮的详情页**预览或下载**"。

(c) `templates/project_monitoring.html`：报告按钮改成两个：

```html
    <a class="btn" href="/projects/{{ project.slug }}/monitoring/report/preview">预览报告</a>
    <a class="btn" href="/projects/{{ project.slug }}/monitoring/report">下载报告</a>
```

(d) 同文件的周报表单：给现有提交按钮加 `formaction`，并**新增**一个预览按钮：

```html
    <button type="submit" class="btn primary"
            formaction="/projects/{{ project.slug }}/monitoring/weekly-report/preview">预览周报</button>
    <button type="submit" class="btn"
            formaction="/projects/{{ project.slug }}/monitoring/weekly-report">下载 Excel</button>
```
（`formaction` 覆盖 form 的 action 且**保留 `week` 字段**，不需要 JS。该表单本身就是 GET，
所以两个按钮都只是"换个提交地址"。）

- [ ] **Step 2: 核对登记与标签都已就位（不再新增，只验证）**

```bash
grep -c "report_preview_" tests/test_server_projects_isolation.py      # 期望 4（_PAGE_TEMPLATES 的条目名）
grep -n "monitoring/report/preview\|weekly-report/preview" tests/test_server_projects_isolation.py   # 期望 6（3 清单 + 3 豁免键…含 archived 共 8 处 preview 键）
grep -n "== 30" tests/test_server_projects_isolation.py                # 期望命中且是 == 30
grep -n "preview_report\|preview_weekly_report" iims_server/dao/audit.py   # 期望命中两行
```
⚠️ **别用 `grep -c "report_preview_"` 去数"8 处登记"**：只有 `_PAGE_TEMPLATES` 的条目名带这个前缀，
`_PAGES_EXCEPTIONS` 的键是 `_canonical_route(...)` 后的**路由字符串**（`/projects/{project_id}/…/preview`，
注意是 `project_id` 不是 `slug`），字面上不含 `report_preview_`。**四个预览页在两处都齐全即通过**；
为了让计数凑数字而给豁免键改名是污染结构。

若发现有缺：补在它该在的那个任务的语义下（页面缺登记就补登记并同步计数；标签缺就补标签），
并在报告里说明是谁漏的。

- [ ] **Step 3: 跑测试确认通过**

Run: `.venv311/bin/python -m pytest tests/test_server_report_preview.py tests/test_server_projects_isolation.py tests/test_server_audit_labels.py tests/test_server_web_nested_forms.py tests/test_server_web_projects.py tests/test_server_weekly_report.py -q`
Expected: 全过（页面清单计数、嵌套 form、审计标签三条守卫都在里面）。
⚠️ **`tests/test_server_weekly_report.py` 不能漏**：它有一条用例断言监控页上的按钮文案
（原「导出周报（Excel）」），本任务把它改成「预览周报」+「下载 Excel」两个按钮 ⇒ 那条会红，
按新文案**最小修正**即可（保留它对 `action=` 的断言）。

- [ ] **Step 4: 提交**

```bash
git add iims_server/web/templates/run_detail.html \
        iims_server/web/templates/project_reports.html iims_server/web/templates/project_monitoring.html
git commit -m "feat(web): 四个报告预览入口（轮次/历史/监控/周报）"
```

---

## Task 6: 文档同步与整轮验证

**Files:**
- Modify: `AGENTS.md`

- [ ] **Step 1: `AGENTS.md` §3 补预览**

在 `weekly_report.py` 那段**之后**加：

```markdown
  **报告预览**：四类报告都能在管理端直接看 —— `GET /runs/{id}/report/preview`、
  `/projects/{id}/reports/{filename}/preview`、`/projects/{id}/monitoring/report/preview`、
  `/projects/{id}/monitoring/weekly-report/preview`（都是 `VIEW_REPORTS`，外壳 = 元信息 +
  下载/返回 + **沙箱 iframe** 或 xlsx 转出的表格）。三个 HTML 内容路由加了 `?inline=1`
  （`Content-Disposition: inline` + `default-src 'none'` 的 CSP + `nosniff`），**下载路径不变**。
  审计：预览写 `preview_report` / `preview_weekly_report`，与下载分列；**同一次浏览只留一条**
  （HTML 三页由 iframe 那次请求记，周报预览页自己记）。
```

- [ ] **Step 2: `AGENTS.md` §4 补一句安全口径**

在 §4 第 6 条末尾（讲报告的地方）加：

```markdown
   报告**预览**对脚本做了硬限制（iframe `sandbox` 不带 `allow-scripts` + inline 响应的
   `default-src 'none'`）：**历史按日报告是磁盘上的任意 HTML**（桌面端拷入/手工丢入），
   这是刻意的安全边界 —— 依赖脚本或外链图片的旧报告在预览里会不完整，出口是"下载后本地打开"。
```

- [ ] **Step 3: 整轮验证（四条，把真实统计行贴进报告）**

```bash
.venv311/bin/python -m pytest tests/test_server_report_preview.py -q
.venv311/bin/python -m pytest -q --ignore=tests/test_ui.py -m "not browser"
.venv311/bin/python scripts/smoke_server.py
.venv311/bin/python -m pytest -m browser -q --ignore=tests/test_ui.py
```
Expected：周报预览用例全过；默认套件 `0 failed`；冒烟 **63 项通过，0 项失败**；浏览器车道 `26 passed`。
（⚠️ 不要在跑全量套件的同时提交：`test_server_package.py::test_module_entry_point_prints_version`
会因提交改计数而假红，见 `docs/dev/pitfalls.md` §7.6。）

- [ ] **Step 4: 手工看一眼（唯一无法自动化的部分）**

真起一个服务，登录后逐个点四个「预览」入口：报告正文能看、报告样式与下载后打开一致、
预览页有下载按钮、返回链接回到正确页面。**并随手验一条负例**：把一份归档报告临时改成含
`<script>alert(1)</script>`，确认预览里**脚本不执行**（页面无弹窗），再删掉那个文件。

- [ ] **Step 5: 提交**

```bash
git add AGENTS.md
git commit -m "docs: 报告预览的入口、audit 分列与 sandbox 安全边界"
```

---

## 自审记录（写计划时逐条核对）

| 检查 | 结果 |
| --- | --- |
| spec §1（三个内容路由 + inline + 头 + 审计） | Task 2（轮次）、Task 3（归档 + 监控）；`inline_report_headers()` / `audit_report_read()` 两个 helper 只在 Task 2 定义一次 |
| spec §2（四个预览页 + 元信息 + `note` + sandbox + 只在周报页写审计） | Task 2（轮次）、Task 3（归档/监控）、Task 4（周报）；四条 `note` 文案都在代码里写全 |
| spec §3（xlsx 转换 8 条规则） | Task 1 的实现逐条对应（合并区/表头数据驱动/列宽百分比/空行不渲染/不裁空列/纯文本/近似说明/500 行上限） |
| spec §4（四个入口 + 三处登记） | Task 5（①-④ 入口、`_PAGE_TEMPLATES` 26→30、`_PAGES_EXCEPTIONS` 4 条、`ACTION_LABELS` 2 条） |
| spec §5（错误处理） | Task 2 Step 6 的 404 分支（无报告）、Task 3 Step 4 的 404（归档不可用）、Task 4 Step 3 的 500（模板缺失） |
| spec §6（安全） | Task 2 Step 3 的 CSP 常量与注释、Step 5 模板里的 `sandbox` 注释、Task 2 Step 1 的 `allow-scripts not in page.text` 断言 |
| spec §7（测试） | Task 1/2/3/4/5 各带用例；"既有下载用例全绿"在 Task 2 Step 7 显式跑 |
| spec §8（不做的事） | 计划里没有搜索/PDF/分享/缩略图/改报告 HTML/删下载入口/改桌面端 |
| 有无占位符 | 无 TBD/TODO；唯一"实施时按实际改写"的是 Task 5 Step 3 末尾关于 `/runs/...` 占位符的**核对指引**（给了判据与先例要求），不是"自行设计" |
| 类型一致性 | `workbook_to_sheets` / `inline_report_headers` / `audit_report_read` / `report_preview.html` 的参数名（`meta`/`iframe_url`/`sheets`/`download_url`/`back_url`/`note`/`title`）全程同名同形 |
| 承重约束是否显式写出 | 是：开头"两条贯穿全程的硬约束"（下载路径逐字不变、审计 action 必须字面量） |
