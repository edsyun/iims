# tests/test_k8s_prom_offline.py
"""T2 代理行为面（设计 §3.3）：白名单拒发、固定路径、同一时刻、向量解析与降级。"""

from __future__ import annotations

import pytest

from iims_server.collector import k8s_client as kc
from iims_server.collector import k8s_prom as prom
from iims_server.collector.k8s_auth import K8sTokenProvider
from iims_server.collector.k8s_client import K8sClient
from tests.support.k8s_fake_apiserver import FakeApiserver, FakeResponse

PROXY = "/api/v1/namespaces/kubesphere-monitoring-system/services/" \
        "http:prometheus-k8s:9090/proxy/api/v1/query"
ALLOWED = frozenset({("kubesphere-monitoring-system", "prometheus-k8s")})


def make_client(fake: FakeApiserver, monkeypatch) -> K8sClient:
    fake.install(monkeypatch, kc)
    return K8sClient("http://console.test:30880", provider=K8sTokenProvider("tk"))


def vector(*series: tuple[dict, str]) -> dict:
    return {"status": "success", "data": {"resultType": "vector", "result": [
        {"metric": m, "value": [1730000000.0, v]} for m, v in series]}}


def test_target_not_in_whitelist_rejected_before_any_request(monkeypatch):
    fake = FakeApiserver()
    client = make_client(fake, monkeypatch)
    with pytest.raises(prom.K8sPromTargetRejected):
        prom.prom_query(client, allowed=frozenset(), namespace="ns", service="svc",
                        port=9090, promql="up", at=1.0)
    assert fake.calls == []                                # 请求根本没发出去（Q13②）


def test_query_path_and_params_are_fixed(monkeypatch):
    fake = FakeApiserver().route(PROXY, vector(
        ({"namespace": "dfr", "pod": "redis-0", "container": "redis"}, "2")))
    client = make_client(fake, monkeypatch)
    out = prom.prom_query(client, allowed=ALLOWED,
                          namespace="kubesphere-monitoring-system",
                          service="prometheus-k8s", port=9090,
                          promql=prom.PROMQL_RESTARTS_24H, at=1730000000.0)
    assert out == {"dfr/redis-0/redis": 2.0}
    params = fake.params_for(PROXY)
    assert params["query"] == prom.PROMQL_RESTARTS_24H
    assert params["time"] == "1730000000.000"              # 快照 UTC 时刻入参


def test_round_uses_one_shared_time_and_three_calls(monkeypatch):
    fake = FakeApiserver().route(PROXY, lambda params: vector(
        ({"namespace": "dfr", "persistentvolumeclaim": "data-redis-0"}, "1024")
        if "volume_stats" in params["query"] else
        ({"namespace": "dfr", "pod": "redis-0", "container": "redis"}, "1")))
    client = make_client(fake, monkeypatch)
    prom_map, gap = prom.run_prom_round(
        client, namespace="kubesphere-monitoring-system", service="prometheus-k8s",
        port=9090, at=1730000000.5)
    assert gap == ""
    assert set(prom_map) == {"k8s_container_restarts_24h", "k8s_pvc_used_bytes",
                             "k8s_pvc_capacity_bytes"}
    assert prom_map["k8s_pvc_used_bytes"] == {"dfr/data-redis-0": 1024.0}
    calls = [c for c in fake.calls if c["path"] == PROXY]
    assert len(calls) == 3                                  # 一轮固定 3 条
    assert {c["params"]["time"] for c in calls} == {"1730000000.500"}  # 同一时刻


def test_nan_and_bad_shapes_are_dropped_not_zero(monkeypatch):
    fake = FakeApiserver().route(PROXY, {
        "status": "success", "data": {"result": [
            {"metric": {"namespace": "dfr", "pod": "a", "container": "c"},
             "value": [0.0, "NaN"]},                        # 增量窗口可能 NaN
            {"metric": {"namespace": "dfr", "pod": "b"},    # 缺 container → 猜不出标识
             "value": [0.0, "4"]},
            {"metric": {"namespace": "dfr", "pod": "b", "container": "c"},
             "value": [0.0, "4"]},
        ]}})
    client = make_client(fake, monkeypatch)
    out = prom.prom_query(client, allowed=ALLOWED,
                          namespace="kubesphere-monitoring-system",
                          service="prometheus-k8s", port=9090,
                          promql=prom.PROMQL_RESTARTS_24H, at=1.0)
    assert out == {"dfr/b/c": 4.0}                          # NaN/缺标签序列被剔除


def test_failed_query_degrades_to_gap_not_zero_fill(monkeypatch):
    fake = FakeApiserver().route(
        PROXY, lambda params: {"error": "boom"} if "used" in params["query"]
        else vector(({"namespace": "dfr", "pod": "r", "container": "c"}, "1")))
    client = make_client(fake, monkeypatch)
    prom_map, gap = prom.run_prom_round(
        client, namespace="kubesphere-monitoring-system", service="prometheus-k8s",
        port=9090, at=1.0)
    # used/capacity 响应形态不对 → 该键缺席 + gap 记录第一条失败原因
    assert "k8s_container_restarts_24h" in prom_map
    assert "k8s_pvc_used_bytes" not in prom_map
    assert "T2 代理查询失败" in gap
    assert "tk" not in gap                                   # 原因不带 token
