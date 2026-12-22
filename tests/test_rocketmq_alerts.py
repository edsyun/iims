# tests/test_rocketmq_alerts.py
"""告警引擎的 RocketMQ 接入：纯阈值通道 + verdict 红色预警直发 + fail 跳过。"""

from __future__ import annotations

from iims_server import alert_engine
from iims_server.dao import alert_rules as rules_dao
from iims_server.dao.scope import all_scope
from iims_server.rocketmq_verdict import MqCheck, MqRaw


def _raw(**numeric) -> MqRaw:
    return MqRaw(cluster_id="c1", numeric=numeric)


def _check(**kwargs) -> MqCheck:
    return MqCheck(**{"verdict": "ok", **kwargs})


def test_threshold_metrics_trigger_from_alert_rules(server_conn, server_project):
    """纯阈值：Warning 事件 2 → warning（默认档 1/5）；6 → critical。"""
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(), _raw(warning_events_1h=2.0))],
    )
    assert [(t.metric, t.level) for t in triggers] == [
        ("rocketmq_warning_events_1h", "warning"),
    ]

    hot = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(), _raw(warning_events_1h=6.0))],
    )
    assert hot[0].level == "critical"


def test_warning_only_metrics_direct_fire_as_warning(server_conn, server_project):
    """warning_only 双指标不进阈值比较（照 Flink checkpoint_duration_ratio 先例）。

    PV 水位 95（判定层 critical 档以上的数）也只能发 warning 邮件——黄档由
    verdict.warning_keys 直发，卡片黄、邮件黄，不分叉；critical 邮件只会由
    阈值表里的「纯阈值」指标与 alert_keys 红档产生。
    """
    check = _check(
        warning_keys=["pv_partition_used_pct"],
        warnings=["PV 底层分区水位 95，超过 warning 阈值 80"],
    )
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", check, _raw(pv_partition_used_pct=95.0))],
    )
    assert [(t.metric, t.level) for t in triggers] == [
        ("pv_partition_used_pct", "warning"),
    ]


def test_project_override_changes_threshold(server_conn, server_project):
    """项目级覆盖 alert_rules 后，触发档位随之变化（告警侧允许覆盖的口径）。"""
    rules_dao.set_rule(
        all_scope(), server_conn, server_project.slug,
        metric="rocketmq_warning_events_1h", level="critical", threshold=3.0,
    )
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(), _raw(warning_events_1h=4.0))],
    )
    assert triggers[0].level == "critical"


def test_nodeport_unreachable_has_no_critical_tier(server_conn, server_project):
    """R20 只有黄档（设计 A3：业务影响未确认不判红），critical 档不存在。

    2 个 NodePort 不可达也只能发 warning 邮件——红档走 ``r20_business_impact``
    事件直发（人的判断，不设数值档）；缺档整档跳过，不许靠 get_threshold 的
    80.0 兜底把 warning 升成 critical。
    """
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(), _raw(nodeport_unreachable=2.0))],
    )
    assert [(t.metric, t.level) for t in triggers] == [
        ("rocketmq_nodeport_unreachable", "warning"),
    ]


def test_fail_check_is_skipped_entirely(server_conn, server_project):
    """已判 fail 的集群不再进告警引擎（轮次异常通知负责，双发是噪声）。"""
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(verdict="fail"), _raw(pv_partition_used_pct=95.0))],
    )
    assert triggers == []


def test_alert_keys_direct_fire_with_machine_keys(server_conn, server_project):
    """verdict 红色预警直发：alert_keys 与 alerts 逐位对应，metric 用机器键。"""
    check = _check(alert_keys=["broker_group_same_node"], alerts=["主从同节点（软反亲和漂移）"])
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug, [("rocketmq-helm", check, _raw())],
    )
    assert [(t.metric, t.level) for t in triggers] == [
        ("broker_group_same_node", "critical"),
    ]


def test_missing_numeric_key_is_not_triggered(server_conn, server_project):
    """取不到 ≠ 0：裸值缺 key 不触发阈值告警。"""
    triggers = alert_engine.check_rocketmq_alerts(
        all_scope(), server_conn, server_project.slug,
        [("rocketmq-helm", _check(), _raw())],
    )
    assert triggers == []


def test_registered_in_default_thresholds_and_labels():
    """alert_rules 的派生登记：默认值与展示定级同源、上限与中文标签齐全。

    warning_only 双指标（PV 水位 / 堆占比）刻意**不在**登记表里——登记进来
    就会按 critical 发邮件、与卡片黄档分叉（照 Flink checkpoint_duration_ratio 先例）。
    """
    for metric in (
        "rocketmq_pod_restarts_delta", "rocketmq_warning_events_1h",
        "rocketmq_nodeport_unreachable",
    ):
        assert metric in rules_dao.DEFAULT_THRESHOLDS
        assert metric in rules_dao.METRIC_LABELS
        assert metric in rules_dao.METRIC_MAX_THRESHOLDS
    for excluded in ("rocketmq_pv_partition_used_pct", "rocketmq_broker_heap_ratio"):
        assert excluded not in rules_dao.DEFAULT_THRESHOLDS
        assert excluded not in alert_engine._ROCKETMQ_METRIC_SOURCES
    # 默认值派生自展示定级（一处字面量、一处引用）
    assert rules_dao.DEFAULT_THRESHOLDS["rocketmq_warning_events_1h"] == {
        "warning": 1.0, "critical": 5.0,
    }
    # R20 单档登记本身要钉住：一旦有人顺手补回 critical 档，
    # 告警邮件就会绕过设计 A3（业务影响未确认不判红）——test_nodeport_unreachable_has_no_critical_tier 钉行为，这里钉源头
    assert rules_dao.DEFAULT_THRESHOLDS["rocketmq_nodeport_unreachable"] == {
        "warning": 1.0,
    }


def test_object_label_resolution():
    """告警对象中文名：规则页标签优先，回落 RocketMQ 检查项标签，再回落原样 key。"""
    assert alert_engine._family_item_label("rocketmq_warning_events_1h") == (
        "RocketMQ 近 1h Warning 事件数"
    )
    # warning_only 指标走机器键（无前缀），从判定层 ITEM_LABELS 回落
    assert alert_engine._family_item_label("pv_partition_used_pct") == "PV 底层分区水位"
    assert alert_engine._family_item_label("node_label_missing") == (
        "nodeSelector 依赖的节点 label 已丢失（会直接 Pending）"
    )
    assert alert_engine._family_item_label("unknown_key") == "unknown_key"
