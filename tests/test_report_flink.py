# tests/test_report_flink.py
"""T6 用例：`core/report.py` 的「数据同步巡检」可选分区。

最承重的两条：
- **不传 ``flink_report`` 时输出逐字节不变**（共用渲染器，桌面端 v1.0 冻结）；
- 无链路（flink_report 为空 dict / links 空）不渲染分区，不出现空壳。
"""

from __future__ import annotations

from datetime import datetime, timezone

from iims_server.core.models import InspectionReport, Target, TargetCheck
from iims_server.core import report as core_report


def _report() -> InspectionReport:
    check = TargetCheck(
        target=Target(name="门户首页", url="https://example.com"),
        verdict="ok",
        elapsed_ms=12.0,
        http_status=200,
        messages=[],
    )
    started = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)
    return InspectionReport(started_at=started, finished_at=started, checks=[check])


def _flink_payload(**overrides) -> dict:
    link = {
        "name": "订单库→Doris",
        "verdict": "fail",
        "severity": "critical",
        "metrics": {"作业状态": "RUNNING", "消费延迟": "31 min", "反压": "780 ms/s"},
        "warnings": [],
        "alerts": [],
        "fail_reasons": ["作业状态非 RUNNING"],
        "messages": ["延迟持续上升 47 分钟"],
        "actions": ["查 /jobs/{jid}/exceptions 根异常，确认原因后再决定恢复方式"],
        "elapsed_ms": 3200.0,
    }
    link.update(overrides)
    return {"links": [link], "note": "", "total": 1, "fail": 1, "attention": 0, "warning": 0}


# ---- 逐字节兼容（最承重） -------------------------------------------------------


def test_without_flink_report_output_is_byte_identical():
    """不传 ``flink_report``（旧调用形态）→ 输出与旧版逐字节一致。"""
    report = _report()
    html_old = core_report.render_html(report)
    html_new = core_report.render_html(report, flink_report=None)
    assert html_old == html_new
    assert "数据同步巡检" not in html_old


def test_empty_flink_payload_renders_no_section():
    """空载荷（没登记链路的项目）→ 不渲染分区、不出现空壳。"""
    report = _report()
    for payload in (None, {}, {"links": [], "note": ""}):
        html = core_report.render_html(report, flink_report=payload)
        assert "数据同步巡检" not in html, f"载荷 {payload!r} 不应渲染分区"


# ---- 分区渲染 ------------------------------------------------------------------


def test_fail_link_renders_card_with_actions():
    html = core_report.render_html(_report(), flink_report=_flink_payload())
    assert "数据同步巡检" in html
    assert "订单库→Doris" in html
    assert "异常" in html
    assert "处置：" in html  # 红灯必须带处置建议
    assert "消费延迟" in html  # 指标网格动态铺排
    assert "延迟持续上升 47 分钟" in html


def test_attention_link_uses_needs_attention_badge():
    """红色预警（severity=critical、verdict=ok）显示「需关注」，不是「异常」。"""
    payload = _flink_payload(
        verdict="ok", fail_reasons=[],
        alerts=["重启预算仅剩 1/3 次"], actions=["立刻查 /jobs/{jid}/exceptions 消除根因"],
    )
    html = core_report.render_html(_report(), flink_report=payload)
    assert "需关注" in html
    assert "重启预算仅剩 1/3 次" in html


def test_warning_link_shows_warning_badge():
    payload = _flink_payload(verdict="ok", severity="warning", fail_reasons=[],
                             warnings=["反压 780 ms/s，超过黄档 500"], actions=[])
    html = core_report.render_html(_report(), flink_report=payload)
    assert "预警" in html


def test_orchestration_note_is_rendered_even_without_links():
    """编排层失败（note 非空、无 links）→ 分区出现并如实说明，不静默消失。"""
    payload = {"links": [], "note": "Flink 链路未完成采集：订单库→Doris"}
    html = core_report.render_html(_report(), flink_report=payload)
    assert "数据同步巡检" in html
    assert "Flink 链路未完成采集" in html


def test_broken_metrics_shape_does_not_crash():
    """metrics 形状坏掉（detail_json 往返）→ 按「没有指标」处理，不 500。"""
    payload = _flink_payload(metrics="not-a-dict")
    html = core_report.render_html(_report(), flink_report=payload)
    assert "数据同步巡检" in html
    assert "未采集到指标" in html


def test_write_html_report_passes_flink_payload(tmp_path):
    path = core_report.write_html_report(
        _report(), reports_dir=tmp_path, flink_report=_flink_payload(),
    )
    assert "数据同步巡检" in path.read_text(encoding="utf-8")
