# tests/test_report_k8s.py
"""`core/report.py` 的「K8s 集群巡检」分区 + **K7/K25/K27/K28 的 S2 装配出口断言**。

背景（K8s 设计 §4.7 / §10、v1.2 路线图 §1「K8s 收尾」）：这四项标 `PHASE_S2` 是
**批次归属不是未做**，判定层对 L4（K25/K27/K28）刻意「只统计、只出一条汇总提示、
不出判级键」，红绿灯的验收落点在**报告 / Web 装配出口**。此前全仓测试对
``k8s_report`` 零引用，装配出口没有断言，本文件补齐。

出口分工：
- **报告出口**：`executor._k8s_cluster_item` / `_k8s_report_payload` → `render_html`
  → `_k8s_card` / `_k8s_section`（本文件 A、B 两组）；
- **Web 报告预览出口**：`read_run_report` 走
  `executor._k8s_report_payload_from_run` 按 run_id 重建同一份载荷（本文件 C 组）。

诚实边界：**K7 的规则体仍属 S2 批次**，`k8s_verdict.verdict()` 当前不产出「展示版本 /
实际版本」判级行；本文件只钉「版本探针载荷 → 报告指标行」的**装配通路**，不宣称 K7
规则体已实现（`v.K_ITEM_PHASE["K7"] is v.PHASE_S2` 同步断言）。全部离线零 I/O。
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from iims_server.core import report as core_report
from iims_server.core.models import InspectionReport, Target, TargetCheck
from iims_server import k8s_verdict as v
from iims_server.k8s_models import NodeInfo
from iims_server.dao.scope import all_scope

NOW = datetime(2026, 11, 13, 4, 0, tzinfo=timezone.utc)
GIB = 1024**3

# 五项目「治理清单全采集、全 0」场景（与 test_k8s_verdict_rules.py 的 GOV_CFG 同形态；
# 测试文件之间不互相 import，构造口径以 k8s_verdict._governance 的输入契约为准）。
GOV_CFG = dict(in_scope=frozenset({"p1", "p2", "p3", "p4", "p5"}),
               workspace_of={f"p{i}": f"ws{i}" for i in range(1, 6)})
GOV_KEYS = ("ingresses", "resourcequotas", "limitranges", "horizontalpodautoscalers",
            "poddisruptionbudgets", "jobs", "cronjobs", "ingressclasses")


def _report() -> InspectionReport:
    check = TargetCheck(
        target=Target(name="门户首页", url="https://example.com"),
        verdict="ok", elapsed_ms=12.0, http_status=200, messages=[],
    )
    started = datetime(2026, 11, 13, 12, 0, 0, tzinfo=timezone.utc)
    return InspectionReport(started_at=started, finished_at=started, checks=[check])


def _card(**overrides) -> dict:
    """报告卡片的字段表（形状与 `executor._k8s_cluster_item` 输出一致）。"""
    item = {
        "name": "prod-k8s", "verdict": "ok", "severity": "ok",
        "metrics": {"节点总数": "3", "未就绪节点": "0"},
        "warnings": [], "alerts": [], "fail_reasons": [], "messages": [],
        "actions": [], "pending_manual": [], "elapsed_ms": 4200.0,
    }
    item.update(overrides)
    return item


def _payload(cluster: dict) -> dict:
    return {"clusters": [cluster], "note": "", "total": 1,
            "fail": 0, "attention": 0, "warning": 0}


def _ready_node(ready: str = "True") -> NodeInfo:
    """一台正常节点：**避开 K3 `nodes_list_empty` 的 critical 未评估标注**。

    判定层既有行为（test_k8s_verdict_rules.py::test_k3_empty_nodes_list_is_red_...）：
    节点清单为空会点亮「需关注」，那与 L4 无关。要断言「L4 不点亮红绿灯」，
    必须先把输入清成绿灯基线，否则会把 K3 的灯误算到 L4 头上。
    """
    return NodeInfo(
        name="n1", ready=ready, memory_pressure="False", disk_pressure="False",
        pid_pressure="False", unschedulable=False, master=False,
        allocatable_cpu=16.0, allocatable_memory=64 * GIB, capacity_pods=110,
        kubelet_version="v1.25.16",
    )


def _governance_check(**raw_overrides) -> v.K8sCheck:
    """判定层真实产出：五项目治理清单全 0 + 一台正常节点 → 各一条 L4 汇总提示、
    零判级键、绿灯。"""
    extras = {k: () for k in GOV_KEYS}
    extras.update(raw_overrides.pop("extras", {}))
    raw_overrides.setdefault("nodes", (_ready_node(),))
    raw = v.K8sRaw(cluster_id="c", extras=extras, **raw_overrides)
    return v.verdict(raw, cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)


def _baseline_check() -> v.K8sCheck:
    """同一个集群 / 同一台节点，但治理清单**本批未采集**（既不给键也不记 gap）
    → L4 静默不判。与 `_governance_check()` 只差 L4 三项，是红绿灯差分基线。"""
    return v.verdict(
        v.K8sRaw(cluster_id="c", nodes=(_ready_node(),)),
        cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW,
    )


def _k8s_badge(html: str) -> str:
    """只取 K8s 分区内第一张卡片的结论徽标（避免撞上报告其它分区的 badge）。"""
    tail = html.split("<h2>K8s 集群巡检</h2>", 1)[1]
    match = re.search(r'<span class="badge badge-[a-z]+">[^<]+</span>', tail)
    assert match, "K8s 卡片缺少结论徽标"
    return match.group(0)


def _payload_from_check(check: v.K8sCheck) -> dict:
    """走**生产装配路径**（不是手搓 dict）：executor 的当轮装配入口。"""
    from iims_server import executor

    raw = SimpleNamespace(elapsed_ms=4200.0)
    return executor._k8s_report_payload([("prod-k8s", check, raw)], "")


# ---- A 组：分区渲染与逐字节兼容（照 test_report_rocketmq.py 形态）-----------------


def test_without_k8s_report_output_is_byte_identical():
    """不传 ``k8s_report``（旧调用形态）→ 输出与不传前逐字节一致。"""
    report = _report()
    html_without = core_report.render_html(report)
    assert html_without == core_report.render_html(report, k8s_report=None)
    assert "K8s 集群巡检" not in html_without


def test_empty_k8s_payload_renders_no_section():
    for payload in (None, {}, {"clusters": [], "note": ""}):
        html = core_report.render_html(_report(), k8s_report=payload)
        assert "K8s 集群巡检" not in html, f"载荷 {payload!r} 不应渲染分区"


def test_note_only_still_renders_audible_section():
    """采集编排整轮失败（只有 note）也要出声，不许静默消失。"""
    html = core_report.render_html(
        _report(), k8s_report={"clusters": [], "note": "K8s 集群采集过程出错（本轮跳过）"})
    assert "K8s 集群巡检" in html
    assert "本轮未采集到集群" in html
    assert "K8s 集群采集过程出错" in html
    # 2026-12-09 全平铺：无 details 折叠，标题条与说明直接铺开
    assert "<details" not in html
    assert '<section class="panel-flat">' in html


def test_fail_cluster_renders_red_badge_actions_and_open_details():
    cluster = _card(verdict="fail", severity="critical",
                    fail_reasons=["1 个节点 NotReady"],
                    actions=["检查节点 kubelet 与云主机状态"])
    html = core_report.render_html(_report(), k8s_report=_payload(cluster))
    assert "K8s 集群巡检" in html and "prod-k8s" in html
    assert 'class="db-card db-fail"' in html
    assert 'badge-fail">异常' in html
    # 2026-12-09 全平铺：异常卡片与处置建议直接铺开，无 details 折叠
    assert "处置：" in html and "<details" not in html
    assert '<section class="panel-flat">' in html


def test_k19b_pending_manual_is_its_own_block():
    """K19b 独立成区块，不许塞进处置建议小字。"""
    cluster = _card(pending_manual=["集群外上游指向需人工确认"],
                    actions=["确认后补登记"])
    html = core_report.render_html(_report(), k8s_report=_payload(cluster))
    assert "<strong>待人工确认：</strong>集群外上游指向需人工确认" in html
    assert "<strong>处置：</strong>确认后补登记" in html
    assert html.index("待人工确认：") < html.index("处置：")


# ---- B 组：S2 装配出口（K7 / K25 / K27 / K28）-----------------------------------


def test_k7_version_probe_row_reaches_report_grid_without_grading():
    """K7「展示版本 vs 实际版本」的**装配通路**：版本探针载荷作为 metrics 行进报告，
    且不因该行改变卡片颜色。K7 规则体仍属 S2（登记表断言同步钉住）。"""
    assert v.K_ITEM_PHASE["K7"] == v.PHASE_S2, "K7 归属被改动：S2 批次不应被误标为已实现"
    check = _governance_check()
    with_version = replace(check, metrics={
        "展示版本": "v1.25.16（控制台）", "实际版本": "v1.25.16（apiserver）",
        **check.metrics,
    })
    payload = _payload_from_check(with_version)
    item = payload["clusters"][0]
    assert item["metrics"]["展示版本"] == "v1.25.16（控制台）"
    assert item["verdict"] == "ok" and item["severity"] == "ok"

    html = core_report.render_html(_report(), k8s_report=payload)
    assert "展示版本" in html and "v1.25.16（控制台）" in html
    assert "实际版本" in html
    assert 'badge-ok">正常' in html          # 版本行不是判级键，不点亮红黄灯
    assert "<details" not in html             # 全平铺：无折叠，正常板块也直接铺开


def test_l4_governance_summaries_reach_report_and_keep_green_light():
    """K25/K27/K28 装配出口：判定层真实产出的汇总提示与两行统计**在报告里可见**，
    但红绿灯仍由 verdict/severity 决定 —— L4 不出判级键、不点亮卡片。"""
    check = _governance_check()
    baseline = _baseline_check()
    # 判定层差分：只差 L4 三项 → verdict / severity / 命中键**逐项相同**。
    # 这是「L4 不点亮红绿灯」的机械保证，比单看一个 severity 值更有牙。
    assert check.verdict == baseline.verdict == "ok"
    assert check.severity == baseline.severity == "ok"
    assert [h["key"] for h in check.hits] == [h["key"] for h in baseline.hits] == []
    assert not any(h["key"].startswith(("quota_", "governance_")) for h in check.hits)
    quota = [m for m in check.messages if "ResourceQuota / LimitRange" in m]
    hpa = [m for m in check.messages if "HPA / PDB / Ingress" in m]
    assert len(quota) == 1 and len(hpa) == 1
    assert set(check.messages) - set(baseline.messages) == set(quota + hpa)

    payload = _payload_from_check(check)
    assert (payload["total"], payload["fail"], payload["attention"], payload["warning"]) \
        == (1, 0, 0, 0)
    item = payload["clusters"][0]
    assert item["messages"] == list(check.messages)       # 装配层全量透传，不吞提示
    assert "pods_by_workspace" in item["metrics"] and "qos_distribution" in item["metrics"]

    html = core_report.render_html(_report(), k8s_report=payload)
    assert "K8s 集群巡检" in html
    assert "5/5 个项目未配置 ResourceQuota / LimitRange" in html   # K25
    assert "每项目容器组数量（范围/运行态）" in html                  # K27
    assert "QoS 分布（范围/运行态）" in html                          # K27
    assert "5/5 个项目 HPA / PDB / Ingress" in html                 # K28
    assert html.count("ResourceQuota / LimitRange") == 1            # 汇总一条，不逐项目刷屏
    assert html.count("HPA / PDB / Ingress") == 1
    assert 'class="db-card db-ok"' in html
    assert _k8s_badge(html) == '<span class="badge badge-ok">正常</span>'
    baseline_html = core_report.render_html(
        _report(), k8s_report=_payload_from_check(baseline))
    assert _k8s_badge(baseline_html) == _k8s_badge(html)   # L4 只多出提示，灯不变
    assert "5/5 个项目未配置" not in baseline_html
    assert "<details" not in html             # 全平铺：无折叠，汇总提示直接铺开


def test_l4_summary_never_creates_red_light_red_comes_from_real_hit():
    """同一张卡片叠加真实 fail 命中时：红灯来自 `node_not_ready`，L4 提示照常可见，
    且不会把 L4 文案写进 fail_reasons（判级键与汇总提示两条通道不混）。"""
    check = _governance_check(nodes=(_ready_node("False"),))
    assert check.verdict == "fail" and any(h["key"] == "node_not_ready" for h in check.hits)
    assert any("HPA / PDB / Ingress" in m for m in check.messages)

    html = core_report.render_html(_report(), k8s_report=_payload_from_check(check))
    assert 'badge-fail">异常' in html
    assert "5/5 个项目 HPA / PDB / Ingress" in html
    assert "<details" not in html             # 全平铺：异常卡片与提示直接铺开，无折叠
    assert all("HPA / PDB / Ingress" not in r for r in check.fail_reasons)


# ---- C 组：Web 报告预览出口（按 run_id 历史重建）---------------------------------


def test_run_rebuild_carries_same_s2_payload(monkeypatch):
    """轮次报告重建（Web 预览取数路径）与当轮装配**同一份口径**：L4 提示、
    版本行、绿灯结论全部还在，不因落库只存 hits 而丢失 S2 汇总提示。"""
    from iims_server import executor

    check = replace(_governance_check(), metrics={
        "展示版本": "v1.25.16", **_governance_check().metrics,
    })
    row = SimpleNamespace(check=check, fingerprint="", cluster_id="c")
    monkeypatch.setattr(
        executor.k8s_dao, "list_check_rows_for_run",
        lambda scope, conn, slug, *, run_id: [("prod-k8s", row)],
    )
    monkeypatch.setattr(executor.k8s_dao, "list_clusters",
                        lambda scope, conn, slug: [])

    rebuilt = executor._k8s_report_payload_from_run(
        all_scope(), None, "demo", run_id=42)
    live = _payload_from_check(check)
    assert rebuilt is not None
    assert rebuilt["clusters"][0]["messages"] == live["clusters"][0]["messages"]
    assert rebuilt["clusters"][0]["metrics"] == live["clusters"][0]["metrics"]
    assert rebuilt["clusters"][0]["verdict"] == live["clusters"][0]["verdict"]
    assert rebuilt["clusters"][0]["elapsed_ms"] == 0.0   # 运行期字段不持久化

    html = core_report.render_html(_report(), k8s_report=rebuilt)
    assert "5/5 个项目未配置 ResourceQuota / LimitRange" in html
    assert "展示版本" in html
    assert 'badge-ok">正常' in html


def test_run_rebuild_without_rows_returns_none(monkeypatch):
    """没有 k8s_check 行的轮次 → 载荷 None，不渲染空壳分区。"""
    from iims_server import executor

    monkeypatch.setattr(executor.k8s_dao, "list_check_rows_for_run",
                        lambda scope, conn, slug, *, run_id: [])
    assert executor._k8s_report_payload_from_run(
        all_scope(), None, "demo", run_id=42) is None


@pytest.mark.parametrize("phase_key", ["K7", "K25", "K27", "K28"])
def test_s2_four_items_keep_their_batch_registration(phase_key):
    """四条 S2 归属登记表守卫：把「批次归属」误读成「未做」而删项会当场红。"""
    assert v.K_ITEM_PHASE[phase_key] == v.PHASE_S2
    assert v.PHASE_S2 == "S2 装配"
