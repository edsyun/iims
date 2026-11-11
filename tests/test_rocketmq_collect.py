# tests/test_rocketmq_collect.py
"""RocketMQ 编排层：车道 a 边界 + 采集失败契约（设计 §6.1，照 test_flink_lane_split 形态）。

- **定时车道**（``run_id=None``）：只写裸指标（含 ``lane_a_ok``），**绝不**调
  ``verdict()``、**绝不**写 ``rocketmq_check``、**绝不**发通知。
- **巡检轮次车道**（``run_id`` 给了）：判级 + 写 ``rocketmq_check``；``verdict='fail'``
  计入整轮结论（executor 接线由 executor 段保证，本文件钉 outcome 形状）。
- **采集失败契约**：失败时只落 ``lane_a_ok=0`` + ``lane_a_error``（业务 key 绝不写 0）；
  轮次车道读到必出 ``fail``。
"""

from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest

from iims_server import rocketmq_collect
from iims_server.collector.rocketmq_client import RocketMQUnreachableError
from iims_server.dao import rocketmq_clusters as rocketmq_dao
from iims_server.dao.rocketmq_clusters import ClusterCredential, RocketmqCluster
from iims_server.dao.scope import for_projects
from iims_server.rocketmq_verdict import MqCheck, MqRaw
from iims_server.rocketmq_collect import ROCKETMQ_COLLECT_LOCK, RocketMQCredentials


def _make_cluster(cluster_id: str = "c1", name: str = "测试集群") -> RocketmqCluster:
    """构造一个假集群配置（只读模型，不碰数据库）。"""
    return RocketmqCluster(
        id=cluster_id, name=name,
        ks_api_url="http://ks.example:30880",
        dashboard_url="http://10.178.8.113:31028",
        nodeport_endpoints="10.178.8.113:31028",
        namespace="rocketmq",
        pv_paths="[]",
        broker_groups="{}",
        pv_hosts="[]",
        core_topics="[]",
        core_consumer_groups="[]",
        expected_broker_groups=3,
        r20_business_impact=False,
        enabled=True,
        created_at="2026-11-09T00:00:00+08:00",
        updated_at="2026-11-09T00:00:00+08:00",
    )


def _fake_raw(cluster, *, creds=None, host_disk=None, _tcp_probe=None, _http_probe=None,
              **kwargs) -> MqRaw:
    """假采集器输出：带裸指标与 lane 键由编排层补（这里只给业务键）。"""
    return MqRaw(
        cluster_id=cluster.id,
        numeric={
            "workload_replica_total": 12.0, "workload_replica_ready": 12.0,
            "pod_not_ready": 0.0, "pod_restarts_total_max": 0.0,
            "warning_events_1h": 0.0, "broker_group_total": 3.0,
        },
        metrics={"副本基线": "12/12"},
        messages=[],
        flags=frozenset({"ns_shallow_only"}),
        elapsed_ms=120.0,
    )


def _patch_dao(inserted_metrics: list, inserted_checks: list, cluster):
    """统一打桩 rocketmq_dao 的四个函数（照 flink lane 测试的 patch 形态）。"""
    def mock_insert_metrics(scope, conn, project_id, cluster_id, numeric, *, now=None):
        inserted_metrics.append({"cluster_id": cluster_id, "numeric": numeric})
        return 1

    def mock_insert_check(scope, conn, project_id, cluster_id, *, run_id, check, now=None):
        inserted_checks.append({"cluster_id": cluster_id, "run_id": run_id, "check": check})
        return 1

    def mock_list_clusters(scope, conn, project_id, *, only_enabled=False):
        return [cluster] if (not only_enabled or cluster.enabled) else []

    def mock_latest_check(scope, conn, project_id, cluster_id):
        return None

    return (
        patch.object(rocketmq_dao, "insert_metrics", side_effect=mock_insert_metrics),
        patch.object(rocketmq_dao, "insert_check", side_effect=mock_insert_check),
        patch.object(rocketmq_dao, "list_clusters", side_effect=mock_list_clusters),
        patch.object(rocketmq_dao, "latest_check", side_effect=mock_latest_check),
    )


def _credentials_patch():
    """跳过 secretstore：直接返回可用凭据（凭据链路另有 DAO 用例覆盖）。"""
    return patch.object(
        rocketmq_collect,
        "_cluster_credentials",
        lambda *a, **kw: RocketMQCredentials(ks_token="test-token"),
    )


# ---------------------------------------------------------------------------
# 定时车道
# ---------------------------------------------------------------------------


def test_scheduled_lane_writes_metrics_with_lane_ok_never_verdict(tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    cluster = _make_cluster()
    inserted_metrics: list = []
    inserted_checks: list = []
    patches = _patch_dao(inserted_metrics, inserted_checks, cluster)

    verdict_calls: list = []
    with patches[0], patches[1], patches[2], patches[3], _credentials_patch(), \
         patch.object(rocketmq_collect, "_verdict", side_effect=verdict_calls.append):
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project",
            run_id=None,
            collector=_fake_raw,
        )

    assert len(inserted_metrics) == 1
    numeric = inserted_metrics[0]["numeric"]
    assert numeric["lane_a_ok"] == 1.0
    assert "workload_replica_total" in numeric
    assert inserted_checks == []  # 定时车道绝不写 rocketmq_check
    assert verdict_calls == []    # 定时车道绝不调 verdict
    assert outcomes[0].verdict is None and outcomes[0].check is None
    conn.close()


# ---------------------------------------------------------------------------
# 巡检轮次车道
# ---------------------------------------------------------------------------


def test_round_lane_verdicts_and_writes_check(tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    cluster = _make_cluster()
    inserted_metrics: list = []
    inserted_checks: list = []
    patches = _patch_dao(inserted_metrics, inserted_checks, cluster)

    with patches[0], patches[1], patches[2], patches[3], _credentials_patch():
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project",
            run_id=42,
            collector=_fake_raw,
        )

    assert len(inserted_checks) == 1
    assert inserted_checks[0]["run_id"] == 42
    assert inserted_checks[0]["check"].verdict == "ok"
    assert outcomes[0].verdict == "ok"
    assert outcomes[0].check is not None
    assert outcomes[0].raw is not None
    conn.close()


# ---------------------------------------------------------------------------
# 采集失败契约（设计 §6.1）
# ---------------------------------------------------------------------------


def _raising_collector(cluster, **kwargs):
    raise RocketMQUnreachableError("ks.example 连接失败：ConnectionError")


def test_failure_writes_lane_keys_only_no_business_keys(tmp_path):
    """失败时业务 key 一律不写：metrics 行只有 lane_a_ok / lane_a_error（且≠0）。"""
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    cluster = _make_cluster()
    inserted_metrics: list = []
    inserted_checks: list = []
    patches = _patch_dao(inserted_metrics, inserted_checks, cluster)

    with patches[0], patches[1], patches[2], patches[3], _credentials_patch():
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project",
            run_id=None,
            collector=_raising_collector,
        )

    assert outcomes[0].ok is False
    assert "采集失败" in outcomes[0].error
    numeric = inserted_metrics[0]["numeric"]
    assert numeric == {"lane_a_ok": 0.0, "lane_a_error": 1.0}  # 1 = 连接失败
    assert inserted_checks == []
    conn.close()


def test_failure_in_round_lane_must_produce_fail(tmp_path):
    """轮次车道读到 lane_a_ok=0 必出 fail——「不判级」不等于「可以丢掉失败」。"""
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    cluster = _make_cluster()
    inserted_metrics: list = []
    inserted_checks: list = []
    patches = _patch_dao(inserted_metrics, inserted_checks, cluster)

    with patches[0], patches[1], patches[2], patches[3], _credentials_patch():
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project",
            run_id=7,
            collector=_raising_collector,
        )

    assert outcomes[0].ok is False
    assert outcomes[0].verdict == "fail"
    assert outcomes[0].check is not None
    assert outcomes[0].check.verdict == "fail"
    assert len(inserted_checks) == 1
    assert inserted_checks[0]["check"].fail_reasons
    conn.close()


def test_missing_token_is_credential_failure_with_lane_keys(tmp_path):
    """ks_token 未配置 = 凭据失败：同样落 lane 键 + 中文原因，绝不匿名继续。"""
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    cluster = _make_cluster()
    inserted_metrics: list = []
    inserted_checks: list = []
    patches = _patch_dao(inserted_metrics, inserted_checks, cluster)

    def mock_get_credential(scope, conn, project_id, cluster_id):
        return None  # 没配过凭据

    with patches[0], patches[1], patches[2], patches[3], \
         patch.object(rocketmq_dao, "get_credential", side_effect=mock_get_credential):
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project",
            run_id=None,
            collector=_fake_raw,
        )

    assert outcomes[0].ok is False
    assert "token" in outcomes[0].error
    assert inserted_metrics[0]["numeric"]["lane_a_ok"] == 0.0
    assert inserted_metrics[0]["numeric"]["lane_a_error"] == 2.0  # 认证失败
    conn.close()


# ---------------------------------------------------------------------------
# 锁与派生
# ---------------------------------------------------------------------------


def test_dispatch_non_blocking_returns_empty_when_lock_held(tmp_path):
    conn = sqlite3.connect(tmp_path / "test.db")
    conn.row_factory = sqlite3.Row
    scope = for_projects(["test-project"])
    with ROCKETMQ_COLLECT_LOCK:
        outcomes = rocketmq_collect.dispatch(
            scope, conn, "test-project", run_id=None, blocking=False,
        )
    assert outcomes == []
    conn.close()


def test_cross_round_derives_restart_delta_from_prior_state(tmp_path):
    """增量派生：prior.state 存量 3、本轮存量 5 → delta 2；Pod 重建清零按 0 截断。"""
    raw = MqRaw(cluster_id="c1", numeric={"pod_restarts_total_max": 5.0})
    prior = MqCheck(verdict="ok", state={"pod_restarts_total_max": 3.0})
    enriched = rocketmq_collect._derive_cross_round(raw, prior)
    assert enriched.numeric["pod_restarts_delta"] == 2.0

    rebuilt = MqRaw(cluster_id="c1", numeric={"pod_restarts_total_max": 1.0})
    enriched2 = rocketmq_collect._derive_cross_round(rebuilt, prior)
    assert enriched2.numeric["pod_restarts_delta"] == 0.0  # 负差截断，绝不造假增长

    no_prior = rocketmq_collect._derive_cross_round(raw, None)
    assert "pod_restarts_delta" not in no_prior.numeric


def test_error_classification_closure():
    classify = rocketmq_collect._classify_error
    assert classify("HTTP 403 返回：权限不足") == 5.0
    assert classify("凭据不可用") == 2.0
    assert classify("请求超时 Timeout") == 3.0
    assert classify("返回的不是 JSON") == 4.0
    assert classify("连接失败：ConnectionError") == 1.0
    assert classify("乱七八糟") == 1.0


def test_client_401_403_real_messages_classify_into_2_and_5(monkeypatch):
    """客户端 401/403 的真实报文必须归进错误分类的 2 / 5 两档。

    坏 token（401）与权限不足（403）的处置方向不同（换 token vs 申请授权）——
    客户端分文案、分类器分档，两头任何一头合并都会让其中一档不可达。
    """
    from iims_server.collector.rocketmq_client import KubeSphereClient

    class _Resp:
        def __init__(self, code: int) -> None:
            self.status_code = code

        def json(self):  # pragma: no cover - 401/403 分支不会走到这里
            return {}

    client = KubeSphereClient("http://ks.example:30880", token="token-x")
    for code, expected in ((401, 2.0), (403, 5.0)):
        monkeypatch.setattr("requests.get", lambda *a, **k: _Resp(code))
        with pytest.raises(RocketMQUnreachableError) as exc_info:
            client.get("/api/v1/namespaces/ns/pods")
        reason = str(exc_info.value)
        assert str(code) in reason  # 状态码本身要在文案里可见
        assert rocketmq_collect._classify_error(reason) == expected
