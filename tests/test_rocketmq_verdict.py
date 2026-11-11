# tests/test_rocketmq_verdict.py
"""RocketMQ 判定层单测（零 I/O，照 test_flink_verdict 形态）。

四条不可让步的口径各有一条用例：取不到 ≠ 正常、fail 与红色预警分离、
红灯必带处置、无 prior 不判跨轮（宁可少报不造假红灯）。
"""

from __future__ import annotations

from datetime import datetime, timezone

from iims_server.rocketmq_verdict import (
    MqCheck,
    MqRaw,
    numeric_metrics,
    verdict,
)

NOW = datetime(2026, 11, 9, 22, 0, 0, tzinfo=timezone.utc)


def _healthy(**overrides) -> MqRaw:
    """造一条**满键**的 MqRaw；传 None 表示该项缺 key（取不到）。"""
    numeric = {
        "workload_replica_total": 12.0,
        "workload_replica_ready": 12.0,
        "pod_not_ready": 0.0,
        "pod_restarts_total_max": 0.0,
        "warning_events_1h": 0.0,
        "broker_group_total": 3.0,
        "broker_group_incomplete_count": 0.0,
        "broker_group_same_node": 0.0,
        "expected_broker_groups": 3.0,
        "ns_pod_total": 3.0,
        "ns_pod_ready_count": 3.0,
        "ns_pod_not_ready": 0.0,
        "nodeport_reachable_count": 4.0,
        "nodeport_total": 4.0,
        "nodeport_unreachable": 0.0,
        "ns_vip_unreachable": 0.0,
        "dashboard_http_fail": 0.0,
    }
    metrics = {
        "副本基线": "12/12",
        "NS 就绪": "3/3",
        "车道健康": "A ✓",
    }
    for key, value in overrides.items():
        if value is None:
            numeric.pop(key, None)
        else:
            numeric[key] = value
    return MqRaw(
        cluster_id="c1",
        numeric=numeric,
        metrics=metrics,
        messages=[],
        flags=frozenset({"ns_shallow_only"}),
        elapsed_ms=100.0,
    )


def _check(raw: MqRaw, **kwargs) -> MqCheck:
    return verdict(raw, now=NOW, **kwargs)


# ---- 健康路径 ----------------------------------------------------------------


def test_healthy_cluster_is_ok_with_shallow_annotation():
    """全绿的集群 verdict=ok，且浅层校验标注必须出现在 messages（误报抑制 10）。"""
    check = _check(_healthy())
    assert check.verdict == "ok"
    assert check.severity == "ok"
    assert check.needs_attention is False
    assert any("仅浅层" in message for message in check.messages)


# ---- fail 路径（进轮次异常通知） ----------------------------------------------


def test_replica_baseline_mismatch_is_fail():
    check = _check(_healthy(workload_replica_ready=11.0))
    assert check.verdict == "fail"
    assert any("副本未达基线" in reason for reason in check.fail_reasons)
    assert check.actions  # 红灯必带处置


def test_broker_group_incomplete_is_fail_with_manual_intervention_note():
    """缺 master 的组判 fail，文案必须写明「无自动切主、需人工介入」（设计 J1）。"""
    check = _check(_healthy(broker_group_incomplete_count=1.0))
    assert check.verdict == "fail"
    assert any("人工介入" in text for text in check.fail_reasons + check.actions)


def test_broker_group_count_mismatch_is_fail():
    check = _check(_healthy(broker_group_total=2.0))
    assert check.verdict == "fail"


def test_ns_pod_not_ready_is_fail():
    check = _check(_healthy(ns_pod_ready_count=2.0, ns_pod_not_ready=1.0))
    assert check.verdict == "fail"


def test_ns_vip_unreachable_is_fail():
    check = _check(_healthy(ns_vip_unreachable=1.0))
    assert check.verdict == "fail"


def test_node_label_missing_is_fail():
    check = _check(_healthy(node_label_missing=1.0))
    assert check.verdict == "fail"


def test_broker_role_invalid_is_fail():
    check = _check(_healthy(broker_role_invalid=1.0))
    assert check.verdict == "fail"
    assert any("静默" in text for text in check.fail_reasons + check.actions)


def test_lane_a_failed_is_fail_and_business_metrics_absent():
    """采集失败契约（§6.1）：lane_a_ok=0 必出 fail，错误分类进文案。"""
    raw = MqRaw(
        cluster_id="c1",
        numeric={"lane_a_ok": 0.0, "lane_a_error": 2.0},
        metrics={},
        messages=[],
    )
    check = _check(raw)
    assert check.verdict == "fail"
    assert any("认证失败" in text for text in check.fail_reasons)


def test_cluster_unreachable_is_fail():
    check = _check(_healthy(cluster_unreachable=1.0))
    assert check.verdict == "fail"


# ---- 红色预警 / 黄标（不进轮次异常通知） --------------------------------------


def test_r20_unreachable_defaults_to_warning_not_fail():
    """设计 A3：Q9 未确认业务入口前，R20 只判黄、不判红。"""
    check = _check(_healthy(nodeport_unreachable=1.0, nodeport_reachable_count=3.0))
    assert check.verdict == "ok"
    assert check.severity == "warning"
    assert not check.alerts  # 黄档进 warnings，不进 alerts


def test_r20_unreachable_with_business_impact_is_fail():
    """r20_business_impact=true 时入口不可达判红（设计 A3 的红档开关）。"""
    check = _check(_healthy(
        nodeport_unreachable=1.0, nodeport_reachable_count=3.0, r20_business_impact=1.0,
    ))
    assert check.verdict == "fail"
    assert any("业务" in reason for reason in check.fail_reasons)


def test_same_node_replica_pair_is_warning():
    check = _check(_healthy(broker_group_same_node=1.0))
    assert check.verdict == "ok"
    assert check.severity == "warning"
    assert check.warning_keys == ["broker_group_same_node"]


def test_config_baseline_drift_is_warning():
    """配置基线漂移只出黄（设计 R5：只报告不代改、不阻塞）。"""
    check = _check(_healthy(
        no_liveness_probe=5.0, acl_disabled=1.0, dashboard_password_plaintext=1.0,
    ))
    assert check.verdict == "ok"
    assert check.severity == "warning"
    assert len(check.warnings) >= 3


def test_pv_partition_used_pct_warns_at_80():
    check = _check(_healthy(pv_partition_used_pct=85.0))
    assert check.verdict == "ok"
    assert check.severity == "warning"
    assert any("PV 底层分区" in text for text in check.warnings)


# ---- 完整性与跨轮 -------------------------------------------------------------


def test_missing_mandatory_metrics_warns_not_ok_silent():
    """取不到 ≠ 正常：缺关键指标至少 warn（健康输入缺 key 时不能静默全绿）。"""
    raw = _healthy(
        workload_replica_ready=None, ns_pod_ready_count=None,
        nodeport_reachable_count=None,
    )
    check = _check(raw)
    assert any("未采集到" in text for text in check.warnings + check.messages)


def test_missing_mandatory_not_double_reported_on_lane_failure():
    """车道失败时业务 key 全缺是预期，完整性告警不重复刷（lane 分支已单独 fail）。"""
    raw = MqRaw(
        cluster_id="c1",
        numeric={"lane_a_ok": 0.0, "lane_a_error": 1.0},
        metrics={},
        messages=[],
    )
    check = _check(raw)
    assert check.verdict == "fail"
    assert not any(h.key == "incomplete" for h in [])  # 结构性占位：完整性项未进 warnings
    assert all("巡检完整性" not in text for text in check.warnings)


def test_restart_delta_needs_prior():
    """无 prior 不判重启增量（宁可少报一次，不造假红灯）。"""
    check = _check(_healthy(pod_restarts_delta=2.0))
    assert check.verdict == "ok"
    assert not any("重启" in text for text in check.warnings)


def test_restart_delta_with_prior_is_warning_then_growing_is_fail():
    # 上一轮已有 +1 增量（prior 的 state 里存了 pod_restarts_delta）
    prior = _check(_healthy(pod_restarts_total_max=1.0, pod_restarts_delta=1.0))
    # 本轮继续涨 → 红
    raw = _healthy(pod_restarts_total_max=3.0, pod_restarts_delta=2.0)
    check = verdict(raw, prior=prior, now=NOW)
    assert check.verdict == "fail"
    assert any("连续" in text for text in check.fail_reasons)
    # 上一轮无增量、本轮 +1 → 黄
    prior_clean = _check(_healthy())
    check2 = verdict(
        _healthy(pod_restarts_total_max=1.0, pod_restarts_delta=1.0),
        prior=prior_clean, now=NOW,
    )
    assert check2.verdict == "ok"
    assert check2.severity == "warning"


def test_warning_event_streak_requires_three_rounds():
    """Warning 事件单轮黄、连续 3 轮红（设计 R3）；红档轮不再补同现象的黄。"""
    first = _check(_healthy(warning_events_1h=2.0))
    assert first.verdict == "ok"
    assert first.state["warning_event_streak"] == 1.0
    # 连续性不足的单轮：走阈值黄档
    assert "warning_events_1h" in first.warning_keys

    second = verdict(_healthy(warning_events_1h=2.0), prior=first, now=NOW)
    assert second.verdict == "ok"
    assert second.state["warning_event_streak"] == 2.0

    third = verdict(_healthy(warning_events_1h=2.0), prior=second, now=NOW)
    assert third.verdict == "fail"
    assert any("连续" in text for text in third.fail_reasons)
    # 红档已在第 4 段判过，同一现象不再从阈值表补一档黄（避免双发）
    assert "warning_events_1h" not in third.warning_keys

    # 事件消失后 streak 清零
    recovered = verdict(_healthy(), prior=third, now=NOW)
    assert recovered.state["warning_event_streak"] == 0.0


def test_numeric_metrics_is_plain_copy_without_verdict():
    raw = _healthy()
    numeric = numeric_metrics(raw)
    assert numeric == raw.numeric
    assert numeric is not raw.numeric
    assert "verdict" not in numeric and "severity" not in numeric
