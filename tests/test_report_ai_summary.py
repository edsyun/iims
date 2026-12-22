# tests/test_report_ai_summary.py
"""`core/report.py` 的「AI 摘要」区块渲染（纯函数，全部离线零 I/O）。

钉住的口径（规划稿 S1 / flink P0 DoD ⑥ 同款）：
- ``ai_summary=None``（未启用）→ **整段不出现**，输出与旧版逐字节一致（关键词级守卫
  + `write_html_report` 透传）；
- ``ok`` 形态 → 正文逐行成段 + 「AI 生成」标识 + 免责脚注；
- ``unavailable`` 形态 → 「AI 解读不可得：原因」如实降级；
- 坏载荷（无有效内容）→ 空串，绝不渲染空壳。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from iims_server.core import report as core_report
from iims_server.core.models import InspectionReport, Target, TargetCheck


def _report() -> InspectionReport:
    check = TargetCheck(
        target=Target(name="门户首页", url="https://example.com"),
        verdict="ok", elapsed_ms=12.0, http_status=200, messages=[],
    )
    started = datetime(2026, 11, 19, 12, 0)
    return InspectionReport(started_at=started, finished_at=started, checks=[check])


def _ai(status="ok", content="总体正常。", reason="", model="qwen2.5-7b"):
    return {
        "status": status, "content": content, "reason": reason,
        "model": model, "generated_at": "2026-11-19T12:01:00+08:00",
    }


def test_none_means_block_absent_and_legacy_output_unchanged():
    html = core_report.render_html(_report())
    assert "ai-summary" not in html
    assert "AI 摘要" not in html
    assert "AI 生成" not in html


def test_empty_payloads_render_nothing():
    assert core_report._render_ai_summary(None) == ""
    assert core_report._render_ai_summary({}) == ""
    # 只有 status 没有内容也没有原因 → 空壳不渲染
    assert core_report._render_ai_summary({"status": "ok"}) == ""


def test_ok_payload_renders_tagged_block():
    html = core_report.render_html(_report(), ai_summary=_ai())
    assert '<section class="ai-summary">' in html
    assert "AI 摘要" in html
    assert "AI 生成 · qwen2.5-7b" in html
    assert "<p>总体正常。</p>" in html
    assert "仅供参考" in html and "以本报告数据为准" in html


def test_multiline_content_becomes_paragraphs_and_is_escaped():
    payload = _ai(content="第一行\n第二行 <script>alert(1)</script>")
    html = core_report._render_ai_summary(payload)
    assert "<p>第一行</p>" in html
    assert "<script>" not in html  # AI 输出也是不可信输入，照常转义
    assert "&lt;script&gt;" in html


def test_unavailable_payload_renders_reason():
    html = core_report.render_html(
        _report(), ai_summary=_ai(status="unavailable", reason="超时（30 秒上限）")
    )
    assert "AI 解读不可得：超时（30 秒上限）" in html
    assert "总体正常。" not in html


def test_write_html_report_passes_summary_through(tmp_path):
    path = core_report.write_html_report(
        _report(), None, reports_dir=tmp_path,
        project_name="AI摘要项目", ai_summary=_ai(),
    )
    html = Path(path).read_text(encoding="utf-8")
    assert '<section class="ai-summary">' in html
    # 样式随区块一起进内联 CSS
    assert ".ai-summary" in html.split("<style>")[1].split("</style>")[0]


def test_block_sits_in_overview_area_not_in_footer():
    """页脚字符串被 share.py 的正则抠数（「正常/异常/预警」+ 日期），AI 区块绝不能插进去。"""
    html = core_report.render_html(_report(), ai_summary=_ai())
    footer_pos = html.rfind("<footer")
    assert footer_pos > 0
    assert html.rfind('class="ai-summary"') < footer_pos
