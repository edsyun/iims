# tests/test_k8s_snapshot_offline.py
"""T1 快照离线行为面（设计 §3.4）：三态探测、分页、空集合 vs 取不到、认证上限、时限。

一台假 apiserver 演完所有形态；`caps`/`clock` 注入让 A15 先行与 A10 超时都不必等真网络。
"""

from __future__ import annotations

from datetime import datetime, timezone

from iims_server.collector import k8s_client as kc
from iims_server.collector import k8s_snapshot as snap
from iims_server.collector.k8s_auth import K8sTokenProvider
from iims_server.collector.k8s_client import K8sClient, K8sUnreachableError
from iims_server.k8s_verdict import K8sScopeConfig, verdict
from tests.support.k8s_fake_apiserver import FakeApiserver, list_payload

NOW = datetime(2026, 11, 10, 4, 0, 0, tzinfo=timezone.utc)

NODE = {"metadata": {"name": "master-1", "labels": {"node-role.kubernetes.io/master": ""}},
        "spec": {},
        "status": {"conditions": [{"type": "Ready", "status": "True"}],
                   "allocatable": {"cpu": "4", "memory": "8Gi"},
                   "capacity": {"pods": "110", "cpu": "4", "memory": "8Gi"}}}
POD = {"metadata": {"name": "gw-1", "namespace": "dfr"},
       "spec": {"nodeName": "master-1",
                "containers": [{"name": "gw", "readinessProbe": {"tcpSocket": {"port": 80}},
                                "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                                              "limits": {"cpu": "500m", "memory": "512Mi"}}}]},
       "status": {"phase": "Running", "qosClass": "Burstable", "startTime": "2026-11-09T00:00:00Z",
                  "containerStatuses": [{"name": "gw", "ready": True, "restartCount": 0,
                                         "state": {"running": {}}}]}}
SERVICE = {"metadata": {"name": "gateway", "namespace": "dfr"},
           "spec": {"type": "NodePort", "selector": {"app": "gw"}, "clusterIP": "10.0.0.9",
                    "ports": [{"port": 80, "nodePort": 30080}]}}
NS_DFR = {"metadata": {"name": "dfr",
                       "labels": {"kubesphere.io/workspace": "platform"}}}
SLICE = {"metadata": {"name": "gateway-abc", "namespace": "dfr",
                      "labels": {"kubernetes.io/service-name": "gateway"}},
         "addressType": "IPv4",
         "endpoints": [{"addresses": ["10.10.0.9"],
                        "conditions": {"ready": True, "serving": True, "terminating": False}}],
         "ports": [{"port": 80}]}

HEALTHY = {
    "/api/v1/nodes": list_payload([NODE]),
    "/api/v1/pods": list_payload([POD]),
    "/api/v1/namespaces": list_payload([NS_DFR]),
    "/api/v1/services": list_payload([SERVICE]),
    "/api/v1/events": list_payload([]),                       # F14 式"0 个"
    "/api/v1/persistentvolumes": list_payload([]),
    "/api/v1/persistentvolumeclaims": list_payload([]),
    "/apis/apps/v1/deployments": list_payload([{
        "metadata": {"name": "gateway", "namespace": "dfr"},
        "spec": {"replicas": 1}, "status": {"readyReplicas": 1}}]),
    "/apis/apps/v1/statefulsets": list_payload([]),
    "/apis/apps/v1/daemonsets": list_payload([]),
    "/apis/networking.k8s.io/v1/ingresses": list_payload([]),  # F10：现网 Ingress 0 条
    # L4 治理七组（§11-N11 路径；现网事实：rq/lr/hpa/pdb/jobs/cronjobs 全 0 个）
    "/api/v1/resourcequotas": list_payload([]),
    "/api/v1/limitranges": list_payload([]),
    "/apis/autoscaling/v2/horizontalpodautoscalers": list_payload([]),
    "/apis/policy/v1/poddisruptionbudgets": list_payload([]),
    "/apis/batch/v1/jobs": list_payload([]),
    "/apis/batch/v1/cronjobs": list_payload([]),
    "/apis/networking.k8s.io/v1/ingressclasses": list_payload([]),
}


def healthy_server() -> FakeApiserver:
    fake = FakeApiserver()
    for path, payload in HEALTHY.items():
        fake.route(path, payload)
    fake.route("/apis/discovery.k8s.io/v1/namespaces/dfr/endpointslices",
               lambda params: list_payload([SLICE]) if params.get(
                   "labelSelector") == "kubernetes.io/service-name=gateway"
               else list_payload([]))
    return fake


def build(fake: FakeApiserver, monkeypatch, **kw):
    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": fake.handle})
    client = K8sClient("http://console.test:30880", provider=K8sTokenProvider("tk"))
    return snap.build_snapshot(client, **kw)


CFG = K8sScopeConfig(in_scope=frozenset({"dfr"}),
                     workspace_of={"dfr": "platform"},
                     entry_services=frozenset({"platform/dfr/gateway"}))


# ---- 快乐路径：结构齐全、无 gaps、切片按 labelSelector 点名 --------------------

def test_healthy_snapshot_fills_all_fields(monkeypatch):
    fake = healthy_server()
    raw = build(fake, monkeypatch, entry_ids=["platform/dfr/gateway"])
    assert raw.gaps == {} and raw.flags == frozenset()
    assert [n.name for n in raw.nodes] == ["master-1"]
    assert [p.name for p in raw.pods] == ["gw-1"]
    assert [s.name for s in raw.services] == ["gateway"]
    assert raw.extras["ingresses"] == ()
    # L4 七组全部**给了键**（空 = 事实 0 个，不是缺数；verdict 治理项因此可判"全 0"）
    for key in snap.LIGHT_GROUPS:
        assert raw.extras[key] == (), key
    # 空集合是"事实 0 个"：元组为空但**不进 gaps**（F14/抑制规则 8）
    assert raw.events == () and raw.pvs == () and raw.pvcs == ()
    assert len(raw.workloads) == 1 and raw.workloads[0].kind == "Deployment"
    assert len(raw.endpoint_slices) == 1
    assert raw.endpoint_slices[0].service_name == "gateway"
    sel = fake.params_for("/apis/discovery.k8s.io/v1/namespaces/dfr/endpointslices")
    assert sel["labelSelector"] == "kubernetes.io/service-name=gateway"
    assert sel["limit"] == 500


def test_light_group_parsed_into_extras_with_namespace(monkeypatch):
    fake = healthy_server()
    fake.routes["/api/v1/resourcequotas"] = list_payload([
        {"metadata": {"name": "rq-main", "namespace": "dfr"}}])
    raw = build(fake, monkeypatch)
    (item,) = raw.extras["resourcequotas"]
    assert (item.namespace, item.name) == ("dfr", "rq-main")


def test_light_group_absent_group_records_gap_not_zero(monkeypatch):
    fake = healthy_server()
    fake.fail_with("/apis/policy/v1/poddisruptionbudgets", 404)
    raw = build(fake, monkeypatch)
    assert "policy/v1" in raw.gaps["poddisruptionbudgets"]
    assert "poddisruptionbudgets" not in raw.extras   # 未注册 ≠ 0 个：键都不给


def test_events_pulled_with_warning_selector_only(monkeypatch):
    fake = healthy_server()
    build(fake, monkeypatch)
    params = fake.params_for("/api/v1/events")
    assert params["fieldSelector"] == "type=Warning"          # events 只走 core（§3.4）


# ---- 分页：continue 收齐 / 超上限记缺数 ----------------------------------------

def test_pagination_collects_all_pages(monkeypatch):
    fake = healthy_server()
    page = {"a": {"metadata": {"continue": "t1"}, "items": [dict(POD, metadata={**POD["metadata"], "name": "p-a"})]},
            "t1": {"metadata": {}, "items": [dict(POD, metadata={**POD["metadata"], "name": "p-b"})]}}

    def pods(params):
        token = params.get("continue") or None
        return page["a"] if token is None else page.get(token, page["a"])

    fake.routes["/api/v1/pods"] = pods
    raw = build(fake, monkeypatch)
    assert sorted(p.name for p in raw.pods) == ["p-a", "p-b"]


def test_pagination_over_max_pages_records_gap(monkeypatch):
    fake = healthy_server()
    fake.routes["/api/v1/pods"] = lambda params: {
        "metadata": {"continue": "never-ending"}, "items": [POD]}
    raw = build(fake, monkeypatch, max_pages=2)
    assert raw.pods == ()
    assert "分页超过" in raw.gaps["pods"]


# ---- 三态与降级：404/403/超时 各归各位 ----------------------------------------

def test_single_resource_403_is_gap_not_round_failure(monkeypatch):
    fake = healthy_server()
    fake.fail_with("/api/v1/pods", 403, reason="Forbidden")
    raw = build(fake, monkeypatch)
    assert raw.pods == () and "未授权" in raw.gaps["pods"]
    assert raw.nodes and raw.services                        # 其余照常（单向降级）
    assert "credential_invalid" not in raw.flags             # 一次 403 不上限


def test_two_consecutive_credential_errors_stop_the_round(monkeypatch):
    fake = healthy_server()
    fake.fail_with("/api/v1/pods", 401)
    fake.fail_with("/api/v1/namespaces", 401)
    raw = build(fake, monkeypatch)
    assert "credential_invalid" in raw.flags                 # §3.2 认证失败上限
    assert "/api/v1/services" not in fake.paths_called()     # 之后一个请求都不发
    assert "认证失败上限" in raw.gaps["services"]
    assert "未授权" in raw.gaps["pods"]


def test_credential_streak_resets_on_success(monkeypatch):
    fake = healthy_server()
    fake.fail_with("/api/v1/pods", 403)
    fake.fail_with("/apis/apps/v1/daemonsets", 403)          # 中间隔了成功资源
    raw = build(fake, monkeypatch)
    assert "credential_invalid" not in raw.flags             # 两段孤立 403 ≠ 连续失效
    assert "未授权" in raw.gaps["pods"] and "未授权" in raw.gaps["daemonsets"]


def test_group_absent_404_recorded_as_not_registered(monkeypatch):
    fake = healthy_server()
    fake.fail_with("/apis/networking.k8s.io/v1/ingresses", 404)
    raw = build(fake, monkeypatch)
    assert "API 未注册" in raw.gaps["ingresses"]


def test_deadline_stops_with_completed_part_kept(monkeypatch):
    import itertools

    fake = healthy_server()
    clock = itertools.count(step=5.0).__next__              # 每次读数前进 5 s
    raw = build(fake, monkeypatch, deadline_seconds=10, clock=clock)
    assert raw.nodes                                          # 已到手的保留
    assert "超过单轮时限" in raw.gaps["pods"]                  # 未到的全部记缺数
    assert "本轮不完整" in raw.gaps["services"]


# ---- A15 先行：discovery 未放行 → gaps + 一个切片请求都不发 → K17/K18 不输出 ----

def test_discovery_forbidden_gap_blocks_slice_requests(monkeypatch):
    fake = healthy_server()
    raw = build(fake, monkeypatch, entry_ids=["platform/dfr/gateway"],
                caps={"discovery": "forbidden"})
    assert "未授权" in raw.gaps["endpointslices"]
    assert not [p for p in fake.paths_called() if "endpointslices" in p]
    assert raw.endpoint_slices == ()


def test_verdict_does_not_conclude_when_endpointslices_gapped(monkeypatch):
    """判定层直接吃这份快照：K17/K18 **不给任何后端结论**，更不出现 fail。"""
    fake = healthy_server()
    raw = build(fake, monkeypatch, entry_ids=["platform/dfr/gateway"],
                caps={"discovery": "forbidden"})
    check = verdict(raw, cfg=CFG, now=NOW)
    keys = {h["key"] for h in check.hits}
    assert "entry_service_no_backend" not in keys
    assert "service_no_backend" not in keys
    assert "incomplete" in keys                               # 缺数被点名，不静默
    assert check.verdict != "fail"
    assert any("绝不回退" in m for m in check.messages)


def test_verdict_happy_snapshot_concludes_normally(monkeypatch):
    fake = healthy_server()
    raw = build(fake, monkeypatch, entry_ids=["platform/dfr/gateway"])
    check = verdict(raw, cfg=CFG, now=NOW)
    keys = {h["key"] for h in check.hits}
    assert "entry_service_no_backend" not in keys             # 就绪端点在，K17 不命中
    assert "cluster_unreachable" not in keys


# ---- 探测函数本体 ---------------------------------------------------------------

def test_probe_version_channel_paths(monkeypatch):
    fake = FakeApiserver().route("/kapis/version", {"gitVersion": "v1.25.16"})
    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": fake.handle})
    assert snap.probe_version(K8sClient("http://console.test:1"))["gitVersion"] == "v1.25.16"
    fake2 = FakeApiserver().route("/version", {"gitVersion": "v1.25.16"})
    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": fake2.handle})
    assert snap.probe_version(K8sClient("https://api.test:6443"))["gitVersion"] == "v1.25.16"


def test_probe_capabilities_three_states_are_distinct(monkeypatch):
    fake = FakeApiserver()
    for group, path in snap.CAPABILITY_PROBES.items():
        if group == "apps":
            fake.fail_with(path, 403)
        elif group == "policy":
            fake.fail_with(path, 404)
        else:
            fake.route(path, list_payload([]))                # 200 空集合 = 可读
    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": fake.handle})
    caps = snap.probe_capabilities(K8sClient("http://console.test:1"))
    assert caps["core"] == "readable" and caps["discovery"] == "readable"
    assert caps["apps"] == "forbidden"
    assert caps["policy"] == "absent"
    assert caps["apps"] != caps["policy"] != caps["core"]     # 三态结论互不混同（A15）


def test_probe_capabilities_propagates_unreachability(monkeypatch):
    fake = FakeApiserver().fail_connect("/api/v1/nodes", times=99)
    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": fake.handle})
    import pytest
    with pytest.raises(K8sUnreachableError):
        snap.probe_capabilities(K8sClient("http://console.test:1"))
