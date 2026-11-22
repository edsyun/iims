# tests/test_report_rocketmq.py
"""`core/report.py` 的「RocketMQ 巡检」可选分区（照 test_report_flink 形态）。

最承重的两条（设计 §9 P0 DoD 第 ⑥ 条）：
- **不传 ``rocketmq_report`` 时输出逐字节不变**（共用渲染器，桌面端 v1.0 冻结）；
- 无集群（rocketmq_report 为空 dict / clusters 空）不渲染分区，不出现空壳。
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
    started = datetime(2026, 11, 9, 12, 0, 0, tzinfo=timezone.utc)
    return InspectionReport(started_at=started, finished_at=started, checks=[check])


def _mq_payload(**overrides) -> dict:
    cluster = {
        "name": "rocketmq-helm",
        "verdict": "fail",
        "severity": "critical",
        "metrics": {
            "副本基线": "12/12", "broker 分组": "3 组 · 缺配对 1",
            "NS 就绪": "3/3", "车道健康": "A ✓",
        },
        "warnings": [],
        "alerts": [],
        "fail_reasons": ["1 个 broker 组缺 master 或缺 slave（观测 3 组）"],
        "messages": ["NS 一致性仅浅层校验（Pod Ready + VIP 存在），未做协议级路由比对"],
        "actions": ["本集群无自动切主：缺 master 的组可读不可写，需人工介入恢复"],
        "elapsed_ms": 4200.0,
    }
    cluster.update(overrides)
    return {
        "clusters": [cluster], "note": "",
        "total": 1, "fail": 1, "attention": 0, "warning": 0,
    }


# ---- 逐字节兼容（最承重） -------------------------------------------------------


def test_without_rocketmq_report_output_is_byte_identical():
    """不传 ``rocketmq_report``（旧调用形态）→ 输出与不传前逐字节一致。"""
    report = _report()
    html_without = core_report.render_html(report)
    html_none = core_report.render_html(report, rocketmq_report=None)
    assert html_without == html_none
    assert "RocketMQ 巡检" not in html_without


def test_empty_rocketmq_payload_renders_no_section():
    """空载荷（没登记集群的项目）→ 不渲染分区、不出现空壳。"""
    report = _report()
    for payload in (None, {}, {"clusters": [], "note": ""}):
        html = core_report.render_html(report, rocketmq_report=payload)
        assert "RocketMQ 巡检" not in html, f"载荷 {payload!r} 不应渲染分区"


# ---- 分区渲染 ------------------------------------------------------------------


def test_fail_cluster_renders_card_with_actions():
    html = core_report.render_html(_report(), rocketmq_report=_mq_payload())
    assert "RocketMQ 巡检" in html
    assert "rocketmq-helm" in html
    assert "异常" in html
    assert "处置：" in html  # 红灯必须带处置建议
    assert "副本基线" in html  # 指标网格动态铺排
    assert "需人工介入" in html


def test_shallow_annotation_surfaces_in_report():
    """R6a 浅层标注必须可见——「3 个 Pod Ready」不许被读成「三 NS 路由一致」。"""
    html = core_report.render_html(_report(), rocketmq_report=_mq_payload())
    assert "仅浅层" in html


def test_attention_cluster_uses_needs_attention_badge():
    payload = _mq_payload(
        verdict="ok", fail_reasons=[],
        alerts=["broker 组内主从落在同一节点"], actions=["申请把反亲和升为 required"],
    )
    html = core_report.render_html(_report(), rocketmq_report=payload)
    assert "需关注" in html


def test_warning_cluster_shows_warning_badge():
    payload = _mq_payload(
        verdict="ok", severity="warning", fail_reasons=[],
        warnings=["无 livenessProbe（基线项）"], actions=[],
    )
    html = core_report.render_html(_report(), rocketmq_report=payload)
    assert "预警" in html


def test_orchestration_note_is_rendered_even_without_clusters():
    """编排层失败（note 非空、无 clusters）→ 分区出现并如实说明，不静默消失。"""
    payload = {"clusters": [], "note": "RocketMQ 集群未完成采集：rocketmq-helm"}
    html = core_report.render_html(_report(), rocketmq_report=payload)
    assert "RocketMQ 巡检" in html
    assert "未完成采集" in html


def test_broken_metrics_shape_does_not_crash():
    payload = _mq_payload(metrics="not-a-dict")
    html = core_report.render_html(_report(), rocketmq_report=payload)
    assert "RocketMQ 巡检" in html
    assert "未采集到指标" in html


def test_write_html_report_passes_rocketmq_payload(tmp_path):
    path = core_report.write_html_report(
        _report(), reports_dir=tmp_path, rocketmq_report=_mq_payload(),
    )
    assert "RocketMQ 巡检" in path.read_text(encoding="utf-8")
