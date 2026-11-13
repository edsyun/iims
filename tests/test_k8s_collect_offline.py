# tests/test_k8s_collect_offline.py
"""编排层失败映射表逐行验（设计 §5）：全部离线、一台假 apiserver 演完六种形态。

重点不是"跑通了"，而是**每条失败路径的结论形状**：
不可达与凭据互不冒充（抑制规则 7）、A15 未放行时 K17 不给后端结论（A9/A15 因果）、
token 在一切可见文案 0 命中（红线由结构保证）、锁与熔断不破别人一轮巡检（A10）。
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone

import pytest

from iims_server import k8s_collect as kc_collect
from iims_server.collector import k8s_client as kc
from iims_server.collector.k8s_auth import K8sCredentialUnavailable, K8sTokenProvider
from tests.support.k8s_fake_apiserver import FakeApiserver, list_payload
from tests.test_k8s_snapshot_offline import HEALTHY, NOW, SLICE

from iims_server.k8s_models import NodeInfo
from iims_server.k8s_verdict import K8sCheck, K8sScopeConfig, K8sRaw

TOKEN = "t0k3n-sup3r-s3cr3t"
PROXY = "/api/v1/namespaces/kubesphere-monitoring-system/services/" \
        "http:prometheus-k8s:9090/proxy/api/v1/query"
CFG = K8sScopeConfig(in_scope=frozenset({"dfr"}),
                     workspace_of={"dfr": "platform"},
                     entry_services=frozenset({"platform/dfr/gateway"}))


def full_cluster() -> FakeApiserver:
    fake = FakeApiserver()
    for path, payload in HEALTHY.items():
        fake.route(path, payload)
    fake.route("/kapis/version", {"gitVersion": "v1.25.16", "platform": "linux/amd64"})
    fake.route("/version", {"gitVersion": "v1.25.16"})
    fake.route("/apis/discovery.k8s.io/v1/namespaces/default/endpointslices",
               list_payload([]))
    fake.route("/apis/discovery.k8s.io/v1/namespaces/dfr/endpointslices",
               lambda params: list_payload([SLICE]) if params.get(
                   "labelSelector") == "kubernetes.io/service-name=gateway"
               else list_payload([]))
    fake.route(PROXY, lambda params: {"status": "success", "data": {"result": [
        {"metric": {"namespace": "dfr", "pod": "gw-1", "container": "gw"},
         "value": [1730000000.0, "1"]},
        {"metric": {"namespace": "dfr", "persistentvolumeclaim": "data-redis-0"},
         "value": [1730000000.0, "512"]},
    ]}})
    return fake


def spec(base="http://console.test:30880", **kw) -> kc_collect.K8sClusterSpec:
    kw.setdefault("scope", CFG)
    return kc_collect.K8sClusterSpec(cluster_id="c1", name="prod-cluster",
                                     base_url=base, **kw)


def collect(fake: FakeApiserver, monkeypatch, s=None, **kw):
    fake.install(monkeypatch, kc)
    return kc_collect.collect_cluster(s or spec(), provider=K8sTokenProvider(TOKEN),
                                      now=NOW, **kw)


def keys(check) -> set[str]:
    return {h["key"] for h in check.hits}


# ---- 快乐轮：raw+check+metrics 三件齐 ----------------------------------------

def test_happy_round_produces_raw_check_metrics(monkeypatch):
    outcome = collect(full_cluster(), monkeypatch)
    assert outcome.ok and outcome.error is None
    assert outcome.raw is not None and outcome.check is not None
    assert "cluster_unreachable" not in keys(outcome.check)
    assert "credential_invalid" not in keys(outcome.check)
    assert "entry_service_no_backend" not in keys(outcome.check)   # 就绪端点在
    assert any(k.startswith("k8s:master-1:") for k in outcome.metrics)
    assert set(outcome.raw.prom) == {"k8s_container_restarts_24h",
                                     "k8s_pvc_used_bytes", "k8s_pvc_capacity_bytes"}


# ---- K7 装配出口：版本探针载荷 → 报告行（S2 收尾断言，设计稿附录 A）-----------

def test_version_probe_payload_reaches_report_row(monkeypatch):
    """快乐轮：端点 gitVersion 进 check.metrics["组件版本"]（此前取后即弃）。"""
    outcome = collect(full_cluster(), monkeypatch)
    row = outcome.check.metrics.get("组件版本", "")
    assert "端点 v1.25.16" in row


def test_early_unreachable_round_has_no_version_row(monkeypatch):
    """版本探针失败的早退轮：没有版本行，也不冒充值。"""
    fake = full_cluster()
    fake.fail_connect("/kapis/version", times=99)
    outcome = collect(fake, monkeypatch)
    assert "组件版本" not in outcome.check.metrics


def test_version_row_unit_endpoint_plus_kubelet_and_frozen_check():
    """直接单测 `_with_version_row`：端点 + kubelet 两段齐全；K8sCheck 是 frozen——
    原 check 不得被就地改动（replace 语义）。"""
    node = NodeInfo(name="m1", ready="True", memory_pressure="False",
                    disk_pressure="False", pid_pressure="False", unschedulable=False,
                    master=True, allocatable_cpu=8.0, allocatable_memory=1.0,
                    capacity_pods=110, kubelet_version="v1.25.16")
    ck = K8sCheck(verdict="ok")
    out = kc_collect._with_version_row(ck, {"gitVersion": "v1.25.16"},
                                       K8sRaw(cluster_id="c", nodes=(node,)))
    assert "端点 v1.25.16" in out.metrics["组件版本"]
    assert "kubelet v1.25.16" in out.metrics["组件版本"]
    assert "组件版本" not in ck.metrics


def test_version_row_omitted_when_nothing_obtained():
    """载荷与 kubelet 都拿不到 → 不写空行（拿不到的指标不冒充，AGENTS §4 第 3 条）。"""
    out = kc_collect._with_version_row(K8sCheck(verdict="ok"), {},
                                       K8sRaw(cluster_id="c"))
    assert "组件版本" not in out.metrics


# ---- §5 失败映射表逐行 --------------------------------------------------------

def test_console_unreachable_is_cluster_flag_only_and_early(monkeypatch):
    fake = full_cluster()
    fake.fail_connect("/kapis/version", times=99)
    outcome = collect(fake, monkeypatch)
    assert "cluster_unreachable" in keys(outcome.check)
    assert "credential_invalid" not in keys(outcome.check)          # 两 key 互不冒充
    assert outcome.check.verdict == "fail"
    assert fake.paths_called() == ["/kapis/version", "/kapis/version"]  # 重试 1 次即止


def test_reachable_but_credential_dead_is_separate_conclusion(monkeypatch):
    fake = full_cluster()
    fake.fail_with("/api/v1/nodes", 401, reason="Unauthorized")
    outcome = collect(fake, monkeypatch)
    assert "credential_invalid" in keys(outcome.check)
    assert "cluster_unreachable" not in keys(outcome.check)         # 抑制规则 7
    assert "凭据无效或权限不足" in outcome.check.fail_reasons[0]


def test_discovery_forbidden_k17_gives_no_backend_conclusion(monkeypatch):
    fake = full_cluster()
    fake.fail_with("/apis/discovery.k8s.io/v1/namespaces/default/endpointslices",
                   403, reason="Forbidden")
    outcome = collect(fake, monkeypatch)
    k = keys(outcome.check)
    assert "entry_service_no_backend" not in k and "service_no_backend" not in k
    assert "incomplete" in k and outcome.check.verdict != "fail"
    # 探测点被 403 挡下后，**一个逐服务切片请求都不发**（因果条款）
    slice_calls = [p for p in fake.paths_called()
                   if p.endswith("endpointslices") and "/namespaces/dfr/" in p]
    assert slice_calls == []


def test_deadline_degrades_only_this_partition(monkeypatch):
    fake = full_cluster()
    ticks = itertools.count(step=5.0)
    outcome = collect(fake, monkeypatch, s=spec(deadline_seconds=10),
                      clock=lambda: next(ticks))
    assert outcome.ok and outcome.raw.nodes                       # 已到部分保留
    assert any("超过单轮时限" in g for g in outcome.raw.gaps.values())


def test_invalid_base_never_leaves_the_process(monkeypatch):
    fake = full_cluster()
    outcome = collect(fake, monkeypatch, s=spec(base="http://u:p@console.test:1"))
    assert outcome.ok is False and "端点配置不合法" in outcome.error
    assert fake.calls == []


def test_no_provider_refuses_anonymous_continuation(monkeypatch):
    fake = full_cluster()
    fake.install(monkeypatch, kc)
    outcome = kc_collect.collect_cluster(spec(), provider=None)
    assert outcome.ok is False and "匿名" in outcome.error
    assert fake.calls == []


# ---- token 红线：一切可见文案 0 命中 -------------------------------------------

def test_token_absent_from_every_visible_string(monkeypatch):
    for fuzzer, s in (
        (lambda f: f.fail_with("/api/v1/nodes", 401), None),
        (lambda f: f.fail_connect("/kapis/version", times=99), None),
        (lambda f: None, spec(base="https://api.test:6443")),
    ):
        fake = full_cluster()
        fuzzer(fake)
        outcome = collect(fake, monkeypatch, s=s)
        blob = " ".join(filter(None, [
            outcome.error or "",
            *[str(v) for v in (outcome.raw.gaps.values() if outcome.raw else [])],
            *([_all_texts(outcome.check)] if outcome.check else [""]),
        ]))
        assert TOKEN not in blob


def _all_texts(check) -> str:
    parts: list[str] = []
    for hit in check.hits:
        parts.extend(hit.values())
    for field in ("messages", "warnings", "actions", "fail_reasons",
                  "pending_manual"):
        parts.extend(getattr(check, field))
    parts.extend(check.metrics.values())
    return " ".join(str(p) for p in parts)


# ---- 锁与熔断（A10：绝不拖垮整轮一键巡检）--------------------------------------

def test_non_blocking_skips_when_lock_held(monkeypatch):
    fake = full_cluster()
    fake.install(monkeypatch, kc)
    with kc_collect.K8S_COLLECT_LOCK:
        assert kc_collect.collect_all([spec()], provider_for=lambda s: object(),
                                      blocking=False) == []
    assert fake.calls == []                                       # 跳过=零请求


def test_provider_failure_isolated_per_cluster():
    def provider_for(s):
        if s.cluster_id == "bad":
            raise K8sCredentialUnavailable("token 文件为空")
        return K8sTokenProvider(TOKEN)

    specs = [kc_collect.K8sClusterSpec(cluster_id="bad", name="b", base_url="http://h:1",
                                       scope=CFG),
             kc_collect.K8sClusterSpec(cluster_id="worse", name="w",
                                       base_url="ftp://h:1", scope=CFG)]
    outcomes = kc_collect.collect_all(specs, provider_for=provider_for)
    bad, worse = outcomes
    assert bad.ok is False and "token 文件为空" in bad.error
    assert worse.ok is False and "端点配置不合法" in worse.error     # 熔断逐集群独立
