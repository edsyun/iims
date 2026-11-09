# tests/test_flink_verdict.py
"""T0 判定层单测：**零 I/O**，不连 Flink、不碰数据库、不用任何 fixture。

刻意只写裸 ``test_xxx()`` 函数 + ``assert``，不依赖 pytest 特性——这样在没有装
pytest 的环境里也能用一个三行的 runner 直接跑（见本轮交付说明）。

2026-11-09 按修订版现场事实 + 车道 a 决策重写：契约从三值 verdict 改成
IIMS 二值 verdict + 卡片三色，重启预算 / checkpoint 0 容忍 / GC 口径全部对齐 §6.2。
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta, timezone

from iims_server.flink_verdict import (
    DEFAULT_FLINK_THRESHOLDS,
    FAIL_HIT_KEYS,
    FlinkCheck,
    FlinkRaw,
    MANDATORY_METRICS,
    RESTART_GRACE_SECONDS,
    numeric_metrics,
    verdict,
)

NOW = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone(timedelta(hours=8)))
_T0 = NOW.timestamp()


def _healthy(**overrides) -> FlinkRaw:
    """一轮完全健康的指标。传 ``None`` 表示「这一项没采到」（模拟缺 key）。"""
    numeric = {
        "job_running": 1.0,
        "lag_seconds": 5.0,
        "binlog_days_left": 7.0,
        # 现场策略配置（§5.0）：fixed-delay 3 次终身不回血 + checkpoint 0 容忍
        "restart_policy_fixed_delay": 1.0,
        "restart_attempts": 3.0,
        "restarts_total": 0.0,
        "restarts_1h": 0.0,
        "checkpoint_tolerable_failed": 0.0,
        "checkpoint_failed_recent": 0.0,
        "checkpoint_duration_ratio": 0.2,
        "checkpoint_size_growth_24h": 0.01,
        "backpressure_ms_per_sec": 10.0,
        "gc_time_ms_per_sec": 10.0,
        "old_gc_delta": 0.0,
        "tasks_missing": 0.0,
        "shared_storage_used_pct": 20.0,
        "num_records_in_errors": 0.0,
        "consistency_diff_buckets": 0.0,
        "binlog_purged": 0.0,
        "schema_drift": 0.0,
        "sink_stalled": 0.0,
        "tm_oom_signal": 0.0,
        "jm_unreachable_count": 0.0,
    }
    for key, value in overrides.items():
        if value is None:
            numeric.pop(key, None)
        else:
            numeric[key] = float(value)
    return FlinkRaw(link_id="link-1", numeric=numeric)


def _check(raw=None, **kwargs) -> FlinkCheck:
    kwargs.setdefault("now", NOW)
    return verdict(raw or _healthy(), **kwargs)


# ---- 基线 / 契约 ------------------------------------------------------------


def test_healthy_is_ok_with_no_actions():
    result = _check()
    assert result.verdict == "ok", result.messages
    assert result.severity == "ok", result.messages
    assert result.warnings == []
    assert result.alerts == []
    assert result.actions == []
    assert result.fail_reasons == []
    assert result.is_fail is False
    assert result.needs_attention is False


def test_every_default_threshold_has_both_levels():
    # 「越小越糟」的档位（binlog 余量）critical 数值必然小于 warning，方向要分开验。
    lower_is_worse = {"flink_binlog_days_left"}
    for metric, levels in DEFAULT_FLINK_THRESHOLDS.items():
        assert set(levels) == {"warning", "critical"}, metric
        if metric in lower_is_worse:
            assert levels["critical"] <= levels["warning"], metric
        else:
            assert levels["critical"] >= levels["warning"], metric


def test_display_thresholds_are_fixed_not_overridable():
    # §12.3 第 11 项：展示定级不随项目告警阈值漂移，因此判定层不收 thresholds 参数。
    assert "thresholds" not in inspect.signature(verdict).parameters
    assert "fail_keys" in inspect.signature(verdict).parameters  # 结论映射仍可拍板替换


def test_fail_hit_keys_cover_only_unavailable_or_data_loss():
    assert {"job_not_running", "binlog_purged", "schema_drift", "zk_quorum_lost"} <= FAIL_HIT_KEYS
    assert "backpressure_ms_per_sec" not in FAIL_HIT_KEYS
    assert "checkpoint_failed_zero_tolerance" not in FAIL_HIT_KEYS


def test_numeric_metrics_returns_a_copy():
    raw = _healthy(lag_seconds=12)
    snapshot = numeric_metrics(raw)
    snapshot["lag_seconds"] = 999
    assert raw.numeric["lag_seconds"] == 12


def test_timed_lane_output_has_no_verdict_fields():
    # 车道 a：定时车道只写裸指标，绝不产出判级/告警字段。
    values = numeric_metrics(_healthy(lag_seconds=601))
    assert values["lag_seconds"] == 601
    assert all(isinstance(v, float) for v in values.values())
    for forbidden in ("verdict", "severity", "warnings", "alerts", "actions", "fail_reasons"):
        assert forbidden not in values


# ---- 「取不到 ≠ 正常」 -------------------------------------------------------


def test_missing_mandatory_metric_is_warn_not_ok():
    result = _check(_healthy(lag_seconds=None))
    assert result.verdict == "ok"          # 缺失不等于 fail
    assert result.severity == "warning"    # 但绝不是绿
    assert any("未采集到" in w for w in result.warnings)
    assert any("lag_seconds" in w for w in result.warnings)
    assert any("取不到 ≠ 正常" in m for m in result.messages)


def test_explicit_zero_is_not_treated_as_missing():
    result = _check(_healthy(lag_seconds=0, checkpoint_failed_recent=0))
    assert result.verdict == "ok", (result.warnings, result.messages)
    assert result.severity == "ok"


def test_all_mandatory_keys_are_declared():
    assert "job_running" in MANDATORY_METRICS
    assert "lag_seconds" in MANDATORY_METRICS


def test_missing_restart_policy_is_conservative_and_disclosed():
    result = _check(_healthy(restart_policy_fixed_delay=None, restarts_total=1))
    assert any("fixed-delay" in m and "保守" in m for m in result.messages)
    assert any("重启预算" in w and "剩" in w for w in result.warnings)


def test_missing_tolerable_is_conservative():
    result = _check(_healthy(checkpoint_tolerable_failed=None, checkpoint_failed_recent=1))
    assert any("0 容忍" in m for m in result.messages)
    assert result.severity == "critical"


def test_missing_numrestarts_is_warn_not_healthy():
    result = _check(_healthy(restarts_total=None))
    assert result.severity == "warning"
    assert any("numRestarts" in w for w in result.warnings)


# ---- 阈值分档（红色预警 ≠ fail） ---------------------------------------------


def test_lag_warning_and_critical_is_attention_not_fail():
    warn = _check(_healthy(lag_seconds=61))
    assert warn.verdict == "ok" and warn.severity == "warning"
    critical = _check(_healthy(lag_seconds=600))
    assert critical.verdict == "ok"           # 红色预警不进飞书轮次异常通知
    assert critical.severity == "critical"
    assert critical.alerts and critical.needs_attention


def test_binlog_days_left_is_lower_is_worse():
    assert _check(_healthy(binlog_days_left=0.5)).severity == "warning"   # < 24h
    critical = _check(_healthy(binlog_days_left=0.25))                    # < 6h
    assert critical.severity == "critical" and critical.verdict == "ok"


def test_worst_level_wins():
    result = _check(_healthy(lag_seconds=61, tm_oom_signal=1))
    assert result.severity == "critical"
    assert result.verdict == "ok"
    assert any("消费延迟" in w for w in result.warnings)
    assert any("TM" in a for a in result.alerts)


def test_fail_keys_can_be_replaced_by_review_decision():
    # §12.3 第 1 项若改判「所有红灯都进群」，只换一组常量，机制不动。
    assert _check(_healthy(lag_seconds=600)).verdict == "ok"
    changed = _check(_healthy(lag_seconds=600), fail_keys={"lag_seconds"})
    assert changed.verdict == "fail"
    assert changed.fail_reasons


def test_alerts_and_warnings_are_separate_channels():
    result = _check(_healthy(lag_seconds=61, backpressure_ms_per_sec=950))
    assert result.severity == "critical" and result.verdict == "ok"
    assert len(result.warnings) == 1 and "消费延迟" in result.warnings[0]
    assert len(result.alerts) == 1 and "反压" in result.alerts[0]


def test_duration_ratio_and_state_growth_are_warning_only():
    # #15/#16：只做先行黄标，红档留给 #14 的终态 FAILED 判据。
    result = _check(_healthy(checkpoint_duration_ratio=0.99,
                             checkpoint_size_growth_24h=0.9))
    assert result.severity == "warning"
    assert result.verdict == "ok"
    assert len(result.warnings) == 2


def test_shared_storage_watermark_thresholds():
    assert _check(_healthy(shared_storage_used_pct=75)).severity == "warning"
    assert _check(_healthy(shared_storage_used_pct=85)).severity == "critical"


# ---- 事件：fail 档 -----------------------------------------------------------


def test_binlog_purged_is_fail_with_actionable_action():
    result = _check(_healthy(binlog_purged=1))
    assert result.verdict == "fail"
    text = " ".join(result.actions)
    assert "重跑全量" in text
    assert "latest-offset" in text
    assert any("位点" in r for r in result.fail_reasons)


def test_all_fail_events_are_fail_with_actions():
    for key in ("binlog_purged", "schema_drift", "schema_change_ignore", "log_bin_off",
                "cluster_unreachable", "zk_quorum_lost"):
        result = _check(_healthy(**{key: 1}))
        assert result.verdict == "fail", key
        assert result.actions, key
        assert result.fail_reasons, key


def test_job_not_running_is_fail_with_action():
    result = _check(_healthy(job_running=0))
    assert result.verdict == "fail"
    assert any("cancel" in a or "exceptions" in a for a in result.actions)


def test_schema_drift_action_mentions_ddl():
    result = _check(_healthy(schema_drift=1))
    assert result.verdict == "fail"
    assert any("DDL" in a for a in result.actions)


def test_cluster_unreachable_and_zk_quorum_are_fail_with_ha_actions():
    cluster = _check(_healthy(cluster_unreachable=1))
    assert cluster.verdict == "fail"
    assert any("两台 JM" in a or ".132" in a for a in cluster.actions)
    zk = _check(_healthy(zk_quorum_lost=1))
    assert zk.verdict == "fail"
    assert any("quorum" in a for a in zk.actions)


def test_fail_reasons_are_recorded_and_explained():
    result = _check(_healthy(binlog_purged=1))
    assert any("Binlog 消费位点已被清除" in m for m in result.messages)
    assert any("Binlog 消费位点已被清除" in r for r in result.fail_reasons)


# ---- 事件：红色预警档 --------------------------------------------------------


def test_red_warning_events_never_fail():
    for key in ("sink_stalled", "tm_oom_signal", "jm_unreachable_count", "zk_node_down",
                "tm_below_baseline", "slot_below_baseline",
                "shared_storage_unwritable", "shared_storage_mismatch"):
        result = _check(_healthy(**{key: 1}))
        assert result.verdict == "ok", key
        assert result.severity == "critical", key
        assert result.alerts, key


def test_single_jm_unreachable_is_attention_not_fail():
    result = _check(_healthy(jm_unreachable_count=1))
    assert result.verdict == "ok"
    assert any("HA" in a for a in result.alerts)


def test_legacy_container_oomkilled_is_not_a_standalone_signal():
    # Standalone 没有 OOMKilled（那是容器状态）；采集器必须报 tm_oom_signal。
    assert _check(_healthy(oomkilled=1)).severity == "ok"
    assert _check(_healthy(tm_oom_signal=1)).severity == "critical"
    assert any("TM id" in a for a in _check(_healthy(tm_oom_signal=1)).actions)


def test_heap_usage_pct_is_display_only():
    # G1 锯齿形，空载 standby JM 实测 66%；瞬时堆%不参与判级，改看 GC 口径。
    assert _check(_healthy(heap_usage_pct=99)).severity == "ok"
    assert _check(_healthy(old_gc_delta=1)).severity == "warning"
    assert _check(_healthy(gc_time_ms_per_sec=250)).severity == "warning"
    assert _check(_healthy(gc_time_ms_per_sec=550)).severity == "critical"


def test_notices_only_in_messages_never_alert():
    # #24 安全基线 / #25 checkpoint 保留：只进报告，不发通知、不改结论。
    result = _check(_healthy(web_submit_enabled=1, externalized_checkpoints_disabled=1))
    assert result.verdict == "ok" and result.severity == "ok"
    assert result.warnings == [] and result.alerts == []
    assert any("web.submit.enable" in m for m in result.messages)
    assert any("externalization" in m for m in result.messages)


# ---- 现场事实 1：fixed-delay 重启预算 ----------------------------------------


def test_fixed_delay_first_restart_warns_with_remaining_budget():
    result = _check(_healthy(restarts_total=1))
    assert result.severity == "warning"
    assert any("剩 2/3" in w and "终身不回血" in w for w in result.warnings)


def test_fixed_delay_penultimate_restart_is_critical_not_fail():
    result = _check(_healthy(restarts_total=2))
    assert result.severity == "critical" and result.verdict == "ok"
    assert any("再失败一次" in a and "FAILED" in a for a in result.alerts)
    assert any("savepoint" in a or "重跑全量" in a for a in result.actions)


def test_fixed_delay_budget_exhaustion_removes_restart_grace():
    raw = FlinkRaw(link_id="link-1",
                   numeric=_healthy(job_running=0, restarts_total=3).numeric,
                   flags=frozenset({"restarting"}))
    result = _check(raw)  # 首次观测本应在宽限窗内，但预算已用尽 → 不豁免
    assert result.verdict == "fail"
    assert any("作业状态非 RUNNING" in m or "作业持续重启" in m for m in result.fail_reasons)


def test_recoverable_policy_uses_hourly_restarts_not_lifetime_budget():
    warn = _check(_healthy(restart_policy_fixed_delay=0, restarts_1h=4, restarts_total=9))
    assert warn.severity == "warning"
    assert not any("重启预算" in w for w in warn.warnings)
    critical = _check(_healthy(restart_policy_fixed_delay=0, restarts_1h=6))
    assert critical.severity == "critical"


# ---- 现场事实 2：checkpoint 0 容忍 -------------------------------------------


def test_zero_tolerance_one_checkpoint_failure_is_critical():
    result = _check(_healthy(checkpoint_failed_recent=1))
    assert result.severity == "critical" and result.verdict == "ok"
    assert any("failover" in a and "重启预算" in a for a in result.alerts)


def test_tolerable_cluster_one_failure_is_warning():
    result = _check(_healthy(checkpoint_tolerable_failed=3, checkpoint_failed_recent=1))
    assert result.severity == "warning"
    assert result.alerts == []


def test_tolerable_cluster_three_failures_is_critical():
    result = _check(_healthy(checkpoint_tolerable_failed=3, checkpoint_failed_recent=3))
    assert result.severity == "critical"


def test_checkpoint_failure_streak_of_three_rounds_is_critical():
    prior = FlinkCheck(verdict="ok", state={"ts": _T0 - 60,
                                            "checkpoint_failed_streak": 2.0})
    result = _check(_healthy(checkpoint_tolerable_failed=3, checkpoint_failed_recent=1),
                    prior=prior)
    assert result.severity == "critical"
    assert any("连续" in a for a in result.alerts)


def test_checkpoint_in_progress_is_not_counted_as_failure():
    raw = FlinkRaw(link_id="link-1", numeric=_healthy().numeric,
                   flags=frozenset({"checkpoint_in_progress"}))
    result = _check(raw)
    assert result.verdict == "ok" and result.severity == "ok"
    assert any("IN_PROGRESS" in m for m in result.messages)


# ---- 抑制 1：重启宽限窗 ------------------------------------------------------


def test_restarting_first_observation_is_warn_not_fail():
    raw = FlinkRaw(link_id="link-1", numeric=_healthy(job_running=0).numeric,
                   flags=frozenset({"restarting"}))
    result = _check(raw)
    assert result.verdict == "ok" and result.severity == "warning"
    assert any("宽限窗" in w for w in result.warnings)


def test_restarting_beyond_grace_is_fail():
    prior = FlinkCheck(verdict="ok", state={
        "ts": _T0 - 60, "restarting_since": _T0 - RESTART_GRACE_SECONDS - 60,
    })
    raw = FlinkRaw(link_id="link-1", numeric=_healthy(job_running=0).numeric,
                   flags=frozenset({"restarting"}))
    result = _check(raw, prior=prior)
    assert result.verdict == "fail"
    assert any("超过 30 分钟" in m for m in result.messages)


# ---- 抑制 2：全量阶段 --------------------------------------------------------


def test_snapshot_stage_ignores_lag():
    raw = FlinkRaw(
        link_id="link-1",
        numeric=_healthy(lag_seconds=99999, snapshot_progress=0.4).numeric,
        flags=frozenset({"snapshot"}),
    )
    result = _check(raw)
    assert result.verdict == "ok" and result.severity == "ok", (result.warnings, result.messages)
    assert any("延迟类判据不适用" in m for m in result.messages)


def test_snapshot_stall_is_critical_not_fail():
    stalled_at = _T0 - 11 * 60
    prior = FlinkCheck(verdict="ok", state={
        "ts": stalled_at, "snapshot_progress": 0.4,
        "snapshot_progress_since": stalled_at,
    })
    raw = FlinkRaw(
        link_id="link-1",
        numeric=_healthy(snapshot_progress=0.4).numeric,
        flags=frozenset({"snapshot"}),
    )
    result = _check(raw, prior=prior)
    assert result.verdict == "ok" and result.severity == "critical"
    assert any("快照进度" in a for a in result.alerts)


def test_snapshot_stage_requires_progress_metric():
    raw = FlinkRaw(link_id="link-1", numeric=_healthy().numeric,
                   flags=frozenset({"snapshot"}))
    result = _check(raw)
    assert result.severity == "warning"
    assert any("snapshot_progress" in w for w in result.warnings)


# ---- 抑制 3/4：一致性二次复核 ------------------------------------------------


def test_consistency_first_diff_waits_for_reconfirm():
    result = _check(_healthy(consistency_diff_buckets=2))
    assert result.verdict == "ok" and result.severity == "warning"
    assert any("二次复核" in w for w in result.warnings)


def test_consistency_reconfirmed_diff_is_fail():
    raw = FlinkRaw(link_id="link-1",
                   numeric=_healthy(consistency_diff_buckets=2).numeric,
                   flags=frozenset({"consistency_reconfirmed"}))
    result = _check(raw)
    assert result.verdict == "fail"
    assert any("savepoint" in a for a in result.actions)


# ---- 跨轮状态 ---------------------------------------------------------------


def test_slope_requires_prior():
    raw = _healthy(lag_slope_seconds_per_min=999)
    assert _check(raw).severity == "ok"
    prior = FlinkCheck(verdict="ok", state={"ts": _T0 - 60, "lag_seconds": 5.0})
    assert _check(raw, prior=prior).severity == "critical"


def test_record_errors_escalate_when_growing_across_rounds():
    first = _check(_healthy(num_records_in_errors=1, num_records_in_errors_delta=1))
    assert first.severity == "warning"
    second = _check(_healthy(num_records_in_errors=2, num_records_in_errors_delta=1),
                    prior=first)
    assert second.severity == "critical"
    assert any("schema" in a for a in second.actions)


def test_state_is_json_serializable_and_carries_cross_round_keys():
    result = _check()
    json.dumps(result.state)
    assert "ts" in result.state
    assert "lag_seconds" in result.state
    assert "checkpoint_failed_streak" in result.state


def test_metrics_and_messages_are_passed_through():
    raw = _healthy()
    object.__setattr__(raw, "metrics", {"作业状态": "RUNNING", "消费延迟": "5 s"})
    object.__setattr__(raw, "messages", ["未找到 source 算子，延迟指标不可得"])
    result = _check(raw)
    assert result.metrics["消费延迟"] == "5 s"
    assert "未找到 source 算子，延迟指标不可得" in result.messages
