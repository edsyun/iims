# tests/test_k8s_verdict_rules.py
"""判定规则体单测：项清单与批次阶段以 `v.K_ITEM_PHASE` 唯一登记表为准
（happy/error/edge + 11 条抑制逐条对号；本文件不自写项数，一律引用登记表/快照）。

全部离线零 I/O（产品 A3）：直接构造 `K8sRaw`/`K8sScopeConfig` dataclass，
假 HTTP 覆盖不到的抑制规则**只有靠这一层才能钉死**——这正是判定层必须
是纯函数的原因（设计稿 §4 头注）。

用例点名与 §4.4「抑制规则 → 实现位置 → 点名用例」表对齐；
K17 缺 `terminating` 键的定档按 v4.7 实现（归态①）——该断言已由产品定稿，
不再是"建议读法"。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from iims_server import k8s_verdict as v
from iims_server.k8s_models import (
    EndpointInfo,
    EndpointSliceInfo,
    EventInfo,
    IngressInfo,
    LightObjectInfo,
    NodeInfo,
    PodInfo,
    PvcInfo,
    PvInfo,
    ServiceInfo,
    StorageClassInfo,
    WorkloadInfo,
)

NOW = datetime(2026, 11, 10, 4, 0, tzinfo=timezone.utc)
TS = NOW.timestamp()
GIB = 1024**3


def cfg(**kw) -> v.K8sScopeConfig:
    base = dict(in_scope=frozenset({"dfr"}), workspace_of={"dfr": "wt"})
    base.update(kw)
    return v.K8sScopeConfig(**base)


def node(name="n1", ready="True", mem_alloc=64 * GIB, cpu_alloc=16.0,
         pods_cap=110, master=False, unsched=False, pressure=("False", "False", "False")) -> NodeInfo:
    return NodeInfo(name=name, ready=ready, memory_pressure=pressure[0],
                    disk_pressure=pressure[1], pid_pressure=pressure[2],
                    unschedulable=unsched, master=master, allocatable_cpu=cpu_alloc,
                    allocatable_memory=mem_alloc, capacity_pods=pods_cap,
                    kubelet_version="v1.25.16")


def pod(ns="dfr", name="p", nname="n1", phase="Running", lim_m=1 * GIB, lim_c=1.0,
        req_m=1 * GIB, req_c=1.0, owner=("StatefulSet", "redis"), restarts=(0,),
        wait=(), term=(), codes=(), live=True, ready_p=True, created=None,
        anti=False, tsc=False, pvc=(), pinned=()) -> PodInfo:
    return PodInfo(namespace=ns, name=name, phase=phase, node_name=nname,
                   owner_kind=owner[0] if owner else "", owner_name=owner[1] if owner else "",
                   qos_class="Burstable", ready_containers=1, total_containers=1,
                   requests_cpu=req_c, requests_memory=req_m, limits_cpu=lim_c,
                   limits_memory=lim_m, restarts=restarts, waiting_reasons=wait,
                   terminated_reasons=term, terminated_exit_codes=codes,
                   started_at=None, created_at=created, has_readiness_probe=ready_p,
                   has_liveness_probe=live, has_startup_probe=False, host_network=False,
                   pinned_node_labels=pinned, has_pod_anti_affinity=anti,
                   has_topology_spread=tsc, mounted_pvc_names=pvc)


def slice_for(svc, eps=(), ns="dfr", addr="IPv4", name=None) -> EndpointSliceInfo:
    return EndpointSliceInfo(namespace=ns, name=name or f"{svc}-s1", service_name=svc,
                             address_type=addr, endpoints=tuple(eps))


def svc(ns="dfr", name="gateway-svc", type_="NodePort", headless=False,
        selector_empty=False, node_ports=(19000,)) -> ServiceInfo:
    return ServiceInfo(namespace=ns, name=name, type_=type_, headless=headless,
                       selector_empty=selector_empty, node_ports=node_ports, ports=(80,))


def wl(kind="Deployment", ns="dfr", name="adm", desired=2, ready=2, deadline=False) -> WorkloadInfo:
    return WorkloadInfo(kind=kind, namespace=ns, name=name, desired=desired, ready=ready,
                        unavailable=(desired or 0) - (ready or 0),
                        progress_deadline_exceeded=deadline)


def keys(check: v.K8sCheck, key: str) -> list[dict]:
    return [h for h in check.hits if h["key"] == key]


# ---- K1：整轮一次、两键两文案（抑制规则 7）------------------------------------


def test_k1_unreachable_and_credential_are_distinct_single_fail_keys():
    r1 = v.verdict(v.K8sRaw(cluster_id="c", flags=frozenset({"cluster_unreachable"})), cfg=cfg(), now=NOW)
    r2 = v.verdict(v.K8sRaw(cluster_id="c", flags=frozenset({"credential_invalid"})), cfg=cfg(), now=NOW)
    assert r1.verdict == "fail" and r2.verdict == "fail"
    assert [h["key"] for h in r1.hits] == ["cluster_unreachable"]      # 整轮只报一条
    assert [h["key"] for h in r2.hits] == ["credential_invalid"]
    assert "凭据" in r2.fail_reasons[0] and "不可达" not in r2.fail_reasons[0]


def test_k1_early_return_skips_object_checks():
    raw = v.K8sRaw(cluster_id="c", flags=frozenset({"credential_invalid"}),
                   pods=(pod(wait=("CrashLoopBackOff",)),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert len(ck.hits) == 1                       # 配错 token 绝不放大成逐对象告警（§4 第 5 条）


# ---- K2/K3 ------------------------------------------------------------------


def test_k2_not_ready_fail_pressure_cordon_red():
    ck = v.verdict(v.K8sRaw(cluster_id="c", nodes=(node(ready="False"),)), cfg=cfg(), now=NOW)
    assert ck.verdict == "fail" and keys(ck, "node_not_ready")
    ck2 = v.verdict(v.K8sRaw(cluster_id="c", nodes=(node(unsched=True),)), cfg=cfg(), now=NOW)
    assert ck2.verdict == "ok"                      # 人为封盘是 R 不是 F
    assert "非故障" in keys(ck2, "node_unschedulable")[0]["text"]
    ck3 = v.verdict(v.K8sRaw(cluster_id="c", nodes=(node(pressure=("True", "False", "False")),)),
                    cfg=cfg(), now=NOW)
    assert keys(ck3, "node_not_ready_risk") and ck3.verdict == "ok"


def test_k3_empty_nodes_list_is_red_not_fail_and_flagged_unevaluated():
    """D6/D-15：节点清单为空 → R + 未评估标注，绝不升 fail（K1 已握有同源 F 语义）。"""
    ck = v.verdict(v.K8sRaw(cluster_id="c"), cfg=cfg(), now=NOW)
    assert ck.verdict == "ok"
    hit = keys(ck, "nodes_list_empty")[0]
    assert hit["level"] == "critical" and "未评估" in hit["text"]


# ---- K4/K5/K6 ---------------------------------------------------------------


def test_k4_overcommit_levels_and_scope_minimal_disclosure():
    pods = (pod(lim_m=20 * GIB, name="a"), pod(lim_m=100 * GIB, name="b", owner=("St", "big")),
            pod(lim_m=30 * GIB, name="secretive", ns="otherproj"))   # 范围外 30Gi
    raw = v.K8sRaw(cluster_id="c", nodes=(node(mem_alloc=64 * GIB),), pods=pods)
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    hit = keys(ck, "limits_overcommit")[0]
    assert hit["level"] == "critical" and "234%" in hit["text"]        # 150Gi/64Gi，现算非留档
    assert "requests 占比" in hit["text"]                             # 两语言同屏并列
    # §7.4：范围内给前 3 贡献者，范围外**只给聚合**——名字绝不出现
    assert "dfr/b" in hit["text"] and "secretive" not in str(ck.hits) and "otherproj" not in str(ck.hits)
    assert "范围外负载贡献" in hit["text"]


def test_k4_warn_band_and_no_second_authority_language():
    raw = v.K8sRaw(cluster_id="c", nodes=(node(mem_alloc=64 * GIB),),
                   pods=(pod(lim_m=58 * GIB),))                       # 90.6%
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck, "limits_overcommit")[0]["level"] == "warning"


def test_k5_pod_capacity_levels_and_missing_denominator():
    pods = tuple(pod(name=f"p{i}") for i in range(111))
    raw = v.K8sRaw(cluster_id="c", nodes=(node(),), pods=pods)
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck, "pod_count_capacity")[0]["level"] == "critical"
    raw2 = v.K8sRaw(cluster_id="c", nodes=(node(pods_cap=None),), pods=pods)
    ck2 = v.verdict(raw2, cfg=cfg(), now=NOW)
    assert not keys(ck2, "pod_count_capacity")                        # 缺分母不冒充


def test_k6_workspace_redline_only_no_warning_band():
    raw = v.K8sRaw(cluster_id="c", nodes=(node(mem_alloc=64 * GIB),),
                   pods=(pod(lim_m=70 * GIB),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    hits = keys(ck, "workspace_overcommit")
    assert hits and hits[0]["level"] == "critical"
    assert "warning" not in v.DEFAULT_K8S_THRESHOLDS["k8s_workspace_limits_pct"]


# ---- K8/K9/K15 --------------------------------------------------------------


def test_k8_whitelist_zero_and_unwhitelisted_and_partial_two_rounds():
    w = wl(desired=0, ready=0)
    raw = v.K8sRaw(cluster_id="c", workloads=(w,))
    ck = v.verdict(raw, cfg=cfg(expect_empty=frozenset({"wt/dfr/adm"})), now=NOW)
    assert not keys(ck, "workload_scaled_to_zero")                    # 白名单内静默+计数
    ck2 = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck2, "workload_scaled_to_zero")[0]["level"] == "critical"
    part = v.K8sRaw(cluster_id="c", workloads=(wl(desired=2, ready=1),))
    r1 = v.verdict(part, cfg=cfg(), now=NOW)
    assert keys(r1, "workload_ready_partial")[0]["level"] == "warning"  # 首轮 Y 待确认
    r2 = v.verdict(part, cfg=cfg(), prior=r1, now=NOW)
    assert keys(r2, "workload_ready_partial")[0]["level"] == "critical"  # 连续两轮才 R
    zero = v.K8sRaw(cluster_id="c", workloads=(wl(desired=3, ready=0),))
    assert v.verdict(zero, cfg=cfg(), now=NOW).verdict == "fail"      # ready=0 且 desired>0


def test_k9_gap_one_is_stateful_gap_two_is_fail_immediately():
    ds1 = v.K8sRaw(cluster_id="c", workloads=(wl(kind="DaemonSet", desired=8, ready=7),))
    r1 = v.verdict(ds1, cfg=cfg(), now=NOW)
    assert keys(r1, "daemonset_gap")[0]["level"] == "warning"        # fail 类不豁免,状态类要两轮
    r2 = v.verdict(ds1, cfg=cfg(), prior=r1, now=NOW)
    assert keys(r2, "daemonset_gap")[0]["level"] == "critical"
    ds2 = v.K8sRaw(cluster_id="c", workloads=(wl(kind="DaemonSet", desired=8, ready=6),))
    assert v.verdict(ds2, cfg=cfg(), now=NOW).verdict == "fail"       # 缺口≥2 当轮 F


def test_k15_progress_deadline_exceeded_red():
    raw = v.K8sRaw(cluster_id="c", workloads=(wl(deadline=True),))
    assert keys(v.verdict(raw, cfg=cfg(), now=NOW), "rollout_stalled")


# ---- K10/K11 ----------------------------------------------------------------


def test_k10_abnormal_wait_and_job_and_evicted_suppression():
    raw = v.K8sRaw(cluster_id="c", pods=(
        pod(wait=("CrashLoopBackOff",), name="a"),
        pod(phase="Succeeded", name="job-pod"),
        pod(phase="Failed", name="evic", term=("Evicted",)),
    ))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck, "pod_abnormal_wait")
    assert "Evicted" in str(ck.messages) and "job-pod" not in str(ck.hits)


def test_k11_restart_three_sources_and_new_baseline_never_recovered():
    """A13②/D12 联动：increase()≥5 R、本轮原生增量 Y、归零=新基线绝不判恢复。"""
    raw = v.K8sRaw(cluster_id="c", pods=(pod(restarts=(0,), name="redis-node-0"),),
                   prom={"k8s_container_restarts_24h": {"dfr/redis-node-0": 264.0}})
    prior = v.K8sCheck(verdict="ok", state={"rb:wt/dfr/redis-node-0": 1421.0})
    ck = v.verdict(raw, cfg=cfg(), prior=prior, now=NOW)
    txt = str(ck.hits) + str(ck.messages)
    assert "新基线" in txt and "已恢复" in txt and "负增长" in txt    # 三句钉死
    assert not any("本轮重启" in h["text"] for h in ck.hits)          # 归零不报负增量
    assert keys(ck, "container_restarts")[0]["text"].find("264") >= 0  # 窗口口径仍 R


def test_k11_proxy_down_degrades_with_note_not_normal():
    raw = v.K8sRaw(cluster_id="c", pods=(pod(),), gaps={"prometheus": "代理路径 404"})
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    hits = keys(ck, "container_restarts")
    assert hits and "不可得" in hits[0]["text"]                        # 不许把降级当正常


def test_k11_oom_points_to_node_overcommit():
    raw = v.K8sRaw(cluster_id="c", pods=(pod(term=("OOMKilled",), codes=(137,)),),
                   nodes=(node(mem_alloc=10 * GIB),), )
    ck = v.verdict(raw, cfg=cfg(in_scope=frozenset()), now=NOW)
    oom = [h for h in ck.hits if "OOMKilled" in h["text"]]
    assert oom and "超配" in oom[0]["text"] and oom[0]["level"] == "critical"


# ---- K12/K13/K14/K15 --------------------------------------------------------


def test_k12_same_node_red_and_spread_no_false_red():
    """Nacos 实证：恰好分散+无反亲和 → 只 Y 不 R（证明不误报）；同机全聚 → R。"""
    spread = v.K8sRaw(cluster_id="c", pods=(
        pod(name="a", nname="n1"), pod(name="b", nname="n2")))
    ck = v.verdict(spread, cfg=cfg(), now=NOW)
    assert keys(ck, "replica_concentration")[0]["level"] == "warning"  # 已分散→Y
    same = v.K8sRaw(cluster_id="c", pods=(pod(name="a"), pod(name="b")))
    ck2 = v.verdict(same, cfg=cfg(), now=NOW)
    hit = keys(ck2, "replica_concentration")[0]
    assert hit["level"] == "critical" and "topologySpreadConstraints" in hit["action"]


def test_k13_pending_deadline_engineering_default_labelled():
    raw = v.K8sRaw(cluster_id="c", pods=(pod(phase="Pending", created=TS - 400),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    hit = keys(ck, "pending_overdue")[0]
    assert "工程默认值" in hit["text"]
    fresh = v.K8sRaw(cluster_id="c", pods=(pod(phase="Pending", created=TS - 60),))
    assert not keys(v.verdict(fresh, cfg=cfg(), now=NOW), "pending_overdue")


def test_k14_liveness_missing_is_warning_once_per_owner():
    raw = v.K8sRaw(cluster_id="c", pods=(pod(live=False, name="b1"), pod(live=False, name="b2")))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert len(keys(ck, "probe_missing")) == 1                        # 按 owner 聚合不刷屏
    assert "liveness" in keys(ck, "probe_missing")[0]["text"]


# ---- K17：两态 + 未评估 + 回退（D12/v4.7 核心，逐分支点名）--------------------


ENTRY = frozenset({"wt/dfr/gateway-svc"})


def _entry_raw(eps, addr="IPv4", gaps=None):
    return v.K8sRaw(cluster_id="c", services=(svc(),),
                    endpoint_slices=(slice_for("gateway-svc", eps, addr=addr),),
                    gaps=gaps or {})


def test_k17_state1_null_endpoints_and_empty_give_same_fail():
    """10b①：真 null 与 [] 同一 F；F×2 现场基线（dfr 两个悬空 NodePort）的形态。

    （解析层已把 `null` 归一成 `()`，判定层输入里两者同形——归一本身由
    `test_endpoints_null_and_empty_normalize_to_same_empty_tuple` 钉住，这里锁结论。）
    """
    ck = v.verdict(_entry_raw(()), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.verdict == "fail" and keys(ck, "entry_service_no_backend")
    assert "不在摘流" in ck.fail_reasons[0]


def test_k17_state2_draining_chain_never_escalates_to_fail():
    """态②：全 serving=false 且全 terminating=true → Y→R→卡住换文案，档位仍 R 不升 F。"""
    eps = (EndpointInfo(ready=False, serving=False, terminating=True),)
    r1 = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert r1.verdict == "ok" and keys(r1, "entry_service_draining")[0]["level"] == "warning"
    r2 = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), prior=r1, now=NOW)
    assert r2.verdict == "ok" and keys(r2, "entry_service_draining")[0]["level"] == "critical"
    assert "正在被摘流" in keys(r2, "entry_service_draining")[0]["text"]
    r3 = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), prior=r2, now=NOW)
    assert r3.verdict == "ok"                                         # 持续跨轮绝不升 F
    stuck = keys(r3, "entry_service_draining")[0]["text"]
    assert "卡在 terminating" in stuck


def test_k17_two_state_wordings_are_distinct_constants():
    eps = (EndpointInfo(ready=False, serving=False, terminating=True),)
    drain = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), prior=v.K8sCheck(verdict="ok", state={"streak:drain:wt/dfr/gateway-svc": 1.0}), now=NOW)
    plain = v.verdict(_entry_raw(()), cfg=cfg(entry_services=ENTRY), now=NOW)
    dtxt, ptxt = drain.hits and next(h["text"] for h in drain.hits if h["key"] == "entry_service_draining"), plain.fail_reasons[0]
    assert "摘流" in dtxt and "不在摘流" in ptxt                      # 两套文案不得互换
    assert "正在被摘流" not in ptxt and "请核对 selector" not in dtxt


def test_k17_missing_terminating_key_is_state1_with_fallback_note():
    """v4.7 定稿：缺 terminating 键=无法证明摘流→归态①；豁免只由显式 true 支撑。"""
    eps = (EndpointInfo(ready=False, serving=False, terminating=None),)
    ck = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.verdict == "fail"
    assert any("无 serving/terminating 语义" in m for m in ck.messages)


def test_k17_mixed_endpoints_never_exempt():
    """混合态（一个 terminating=true + 一个非 terminating）归态①——非 terminating 者无法用摘流解释。"""
    eps = (EndpointInfo(ready=False, serving=False, terminating=True),
           EndpointInfo(ready=False, serving=False, terminating=False))
    assert v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), now=NOW).verdict == "fail"


def test_k17_serving_true_beats_terminating_for_count():
    eps = (EndpointInfo(ready=False, serving=True, terminating=True),)
    ck = v.verdict(_entry_raw(eps), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.verdict == "ok" and not keys(ck, "entry_service_no_backend")  # 仍接流量=不算悬空


def test_k17_hostname_shard_not_counted_and_out_of_table_unevaluated():
    """10a：Hostname 族排除（计数 0 但"已评估"→ 走态① F）；表外字面量 → 未评估绝不判 F。"""
    eps = (EndpointInfo(ready=True, serving=True),)
    ck = v.verdict(_entry_raw(eps, addr="Hostname"), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.verdict == "fail"                                      # 好地址被防御性条款排除→悬空
    uneval = v.verdict(_entry_raw(eps, addr="IPv9"), cfg=cfg(entry_services=ENTRY), now=NOW)
    assert uneval.verdict != "fail" and keys(uneval, "entry_service_unevaluated")


def test_k17_api_absent_not_evaluated_never_zero_backends():
    """A15 因果条款：endpointslices 未放行 → K17 整项不输出、只记原因，绝不回退判 F。"""
    ck = v.verdict(_entry_raw((), gaps={"endpointslices": "403 forbidden"}),
                   cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.verdict == "ok" and not keys(ck, "entry_service_no_backend")
    assert any("endpointslices" in m for m in ck.messages)


def test_k17_entry_registered_but_service_missing():
    ck = v.verdict(v.K8sRaw(cluster_id="c", endpoint_slices=()),
                   cfg=cfg(entry_services=ENTRY), now=NOW)
    assert keys(ck, "entry_service_unevaluated") and ck.verdict == "ok"


def test_k17_headless_exempt_only_by_clusterip_none():
    """v4.8 护栏：豁免唯一依据是 Service.spec.clusterIP is None，不引标签。"""
    raw = v.K8sRaw(cluster_id="c", services=(svc(headless=True),), endpoint_slices=())
    ck = v.verdict(raw, cfg=cfg(entry_services=ENTRY), now=NOW)
    assert not keys(ck, "entry_service_no_backend")                   # headless 语义正常


# ---- K18/K19/K19b/K19c ------------------------------------------------------


def test_k18_selector_idle_service_is_y_with_manual_wording():
    raw = v.K8sRaw(cluster_id="c",
                   services=(svc(type_="ClusterIP", node_ports=()),),
                   endpoint_slices=(slice_for("gateway-svc", ()),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    hit = keys(ck, "service_no_backend_selector")[0]
    assert hit["level"] == "warning" and "请人工核对" in hit["text"]   # D-13：首期只 Y


def test_k18_selector_empty_and_headless_not_judged():
    raw = v.K8sRaw(cluster_id="c", services=(svc(selector_empty=True), svc(headless=True)),
                   endpoint_slices=())
    assert not keys(v.verdict(raw, cfg=cfg(), now=NOW), "service_no_backend_selector")


def test_k19_dangling_nodeport_adjacent_to_entry_is_red():
    raw = v.K8sRaw(cluster_id="c",
                   services=(svc(name="gateway-svc", node_ports=(18000,)),
                             svc(name="legacy-svc", node_ports=(18001,))),
                   endpoint_slices=(slice_for("gateway-svc", (EndpointInfo(serving=True),)),
                                    slice_for("legacy-svc", (), ns="dfr", name="legacy-x")))
    ck = v.verdict(raw, cfg=cfg(entry_services=frozenset({"wt/dfr/gateway-svc"})), now=NOW)
    hit = keys(ck, "nodeport_confusable")
    assert hit and hit[0]["level"] == "critical" and "极易误连" in hit[0]["text"]


def test_k19b_manual_check_is_separate_and_deduplicated():
    raw = v.K8sRaw(cluster_id="c", services=(svc(),), endpoint_slices=(slice_for("gateway-svc", ()),))
    ck = v.verdict(raw, cfg=cfg(entry_services=ENTRY), now=NOW)
    assert ck.pending_manual and "keepalived" in ck.pending_manual[0]  # 独立区块不是小字
    assert len(ck.pending_manual) == len(set(ck.pending_manual))


def test_k19c_ingress_empty_set_no_red_and_no_pass_as_normal_wording():
    ck = v.verdict(v.K8sRaw(cluster_id="c", extras={"ingresses": ()}), cfg=cfg(), now=NOW)
    assert ck.verdict == "ok"
    assert not any("未发现 Ingress 异常" in m for m in ck.messages)     # 空集合≠通过（规则 8）
    assert any("仅统计" in m for m in ck.messages)


def test_k19c_ingress_pointing_empty_backend_reports_like_k17():
    raw = v.K8sRaw(cluster_id="c",
                   services=(svc(type_="ClusterIP", node_ports=()),),
                   extras={"ingresses": (IngressInfo(namespace="dfr", name="web",
                                                     backend_services=("gateway-svc",)),)},
                   endpoint_slices=(slice_for("gateway-svc", ()),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck, "service_no_backend")                              # 配了入口没后端


# ---- K20/K21/K22/K23/K24 ----------------------------------------------------


def test_k20_window_based_not_absolute_count():
    """规则 2：老事件绝对 count 再大也不判红；窗口内 BackOff 判 R。"""
    old = EventInfo(type_="Warning", reason="BackOff", namespace="dfr", object_kind="Pod",
                    object_name="x", count=36862, first_ts=TS - 90 * 86400, last_ts=TS - 40 * 86400,
                    message="老故障")
    fresh = EventInfo(type_="Warning", reason="BackOff", namespace="dfr", object_kind="Pod",
                      object_name="y", count=3, first_ts=TS - 60, last_ts=TS - 10, message="Back-off")
    ck = v.verdict(v.K8sRaw(cluster_id="c", events=(old, fresh)),
                   cfg=cfg(event_window_seconds=86400), now=NOW)
    hits = keys(ck, "warning_events")
    assert len(hits) == 1 and "dfr/y" in hits[0]["text"]
    assert "展示值" in hits[0]["text"]                                 # 累计数写明不参与判级


def test_k20_out_of_scope_events_aggregate_only():
    ev = EventInfo(type_="Warning", reason="BackOff", namespace="other", object_kind="Pod",
                   object_name="secret-pod", count=5, first_ts=TS - 60, last_ts=TS - 10,
                   message="带别人 Pod 名的原文")
    ck = v.verdict(v.K8sRaw(cluster_id="c", events=(ev,)), cfg=cfg(), now=NOW)
    assert "secret-pod" not in str(ck.hits) + str(ck.messages)          # §7.4 ③：原文不落
    assert any("范围外" in m for m in ck.messages)


def test_k20_failed_scheduling_not_double_reported():
    ev = EventInfo(type_="Warning", reason="FailedScheduling", namespace="dfr", object_kind="Pod",
                   object_name="p", count=1, first_ts=TS - 5, last_ts=TS - 5, message="够不了")
    ck = v.verdict(v.K8sRaw(cluster_id="c", events=(ev,)), cfg=cfg(), now=NOW)
    assert not keys(ck, "warning_events")                               # 走 K13 唯一出口


def test_k21_lost_fail_pending_red_bound_quiet():
    bound = PvcInfo(namespace="dfr", name="ok", phase="Bound", volume_name="pv", storage_class="local", access_modes=(), claim_capacity=None)
    lost = PvcInfo(namespace="dfr", name="bad", phase="Lost", volume_name="pv2", storage_class="local", access_modes=(), claim_capacity=None)
    pend = PvcInfo(namespace="dfr", name="wait", phase="Pending", volume_name="", storage_class="local", access_modes=(), claim_capacity=None)
    ck = v.verdict(v.K8sRaw(cluster_id="c", pvcs=(bound, lost, pend)), cfg=cfg(), now=NOW)
    assert ck.verdict == "fail" and keys(ck, "pvc_lost") and keys(ck, "pvc_pending")
    assert "ok" not in str([h["text"] for h in ck.hits])                # 负向断言：Bound 不出卡


def test_k23_coverage_three_numbers_and_unmounted_not_missing():
    """K23 覆盖度：未挂载无 stats 属正常**不记缺数**；已挂载无 stats 记缺数不判红。"""
    used_cap = {"dfr/data-0": 20 * GIB}
    raw = v.K8sRaw(cluster_id="c",
                   pvcs=(PvcInfo(namespace="dfr", name="data-0", phase="Bound", volume_name="pv",
                                 storage_class="local", access_modes=("ReadWriteOnce",), claim_capacity=20 * GIB),
                         PvcInfo(namespace="dfr", name="unmounted", phase="Bound", volume_name="pv2",
                                 storage_class="local", access_modes=(), claim_capacity=5 * GIB),
                         PvcInfo(namespace="dfr", name="mounted-nostats", phase="Bound", volume_name="pv3",
                                 storage_class="local", access_modes=(), claim_capacity=5 * GIB)),
                   pods=(pod(pvc=("mounted-nostats",), name="consumer"),),
                   prom={"k8s_pvc_used_bytes": {"dfr/data-0": 18 * GIB},
                         "k8s_pvc_capacity_bytes": used_cap})
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    usage = keys(ck, "pvc_usage")[0]
    assert usage["level"] == "critical" and "90%" in usage["text"]
    assert "数据可靠性" in usage["text"] and "20.0 Gi" in usage["text"]   # 三数并列+后果
    assert ck.metrics["pvc_coverage"] == "1/3 有用量（未挂载的卷 kubelet 不导出，属正常）"
    nostats = [m for m in ck.messages if "mounted-nostats" in m]
    assert nostats and "不判红" in nostats[0]
    assert not any("unmounted" in m for m in ck.messages)               # 未挂载不记缺数


def test_k22_local_pv_and_no_provisioner_is_note_only():
    raw = v.K8sRaw(cluster_id="c",
                   pvs=(PvInfo(name="local-1", phase="Bound", storage_class="local",
                               reclaim_policy="Retain", capacity=100 * GIB, node_names=("demo-08",)),),
                   extras={"storageclasses": (StorageClassInfo(name="local", provisioner="kubernetes.io/no-provisioner"),)})
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert ck.verdict == "ok" and not keys(ck, "pvc_lost")
    assert "无法漂移" in str(ck.messages) and "local_pv" in ck.metrics   # 架构现状提示


def test_k24_released_pv_is_advisory_only():
    raw = v.K8sRaw(cluster_id="c", pvs=(PvInfo(name="ghost", phase="Released", storage_class="", reclaim_policy="", capacity=None, node_names=()),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    assert keys(ck, "pv_residual")[0]["level"] == "warning" and ck.verdict == "ok"


# ---- 跨节：最小披露 / 现算一致性 / fail 集合合同 ------------------------------


def test_scope_leak_negative_assertion_across_all_channels():
    """A14：范围外对象名在 hits/messages/actions/metrics/pending_manual 任一出口都不出现。"""
    raw = v.K8sRaw(cluster_id="c",
                   nodes=(node(),),
                   pods=(pod(ns="otherproj", name="tenant-x", lim_m=50 * GIB),
                         pod(ns="otherproj", name="tenant-y", lim_m=40 * GIB),
                         pod(name="mine", lim_m=30 * GIB)),
                   services=(svc(ns="otherproj", name="their-svc"),),
                   events=(EventInfo(type_="Warning", reason="BackOff", namespace="otherproj",
                                     object_kind="Pod", object_name="tenant-x", count=2,
                                     first_ts=TS - 5, last_ts=TS - 5, message="x"),))
    ck = v.verdict(raw, cfg=cfg(), now=NOW)
    for channel in (ck.hits, ck.messages, ck.actions, ck.metrics, ck.pending_manual,
                    ck.warnings, ck.alerts, ck.fail_reasons):
        assert "tenant-x" not in str(channel) and "otherproj" not in str(channel)


def test_verdict_and_derive_status_never_diverge():
    """§4.6 ④：K8sCheck 自带结论与从 hits 现算的结论必须永远一致（重建一致性）。"""
    raw = v.K8sRaw(cluster_id="c", services=(svc(),), endpoint_slices=(slice_for("gateway-svc", ()),),
                   nodes=(node(ready="False"),))
    ck = v.verdict(raw, cfg=cfg(entry_services=ENTRY), now=NOW)
    assert v.derive_status(ck.hits) == (ck.verdict, ck.severity)
    # 口径变更后同一 hits 立即重述（护栏场景：fail 键少一个 → 从 fail 降需关注）
    shrunk = v.derive_status(ck.hits, fail_keys=["node_not_ready"])
    assert shrunk[0] == "fail"                                          # node_not_ready 仍在
    shrunk2 = v.derive_status(ck.hits, fail_keys=["nothing"])
    assert shrunk2[0] == "ok" and shrunk2[1] == "critical"              # 历史被重述，靠标注可见


def test_fail_keys_contract_unchanged():
    assert len(v.K8S_FAIL_KEYS) == 7                                    # 6 项 7 键（K1 占两键）
    for key in v.K8S_FAIL_KEYS:
        assert key in v.ITEM_LABELS


def test_numeric_metrics_only_judging_caliber_and_never_grades():
    raw = v.K8sRaw(cluster_id="c", nodes=(node(mem_alloc=64 * GIB),),
                   pods=(pod(lim_m=20 * GIB, nname="n1"), pod(lim_m=10 * GIB, nname="n1")))
    m = v.numeric_metrics(raw)
    assert m["k8s:n1:limits_mem_pct"] == 46.9                       # 节点全量口径（判级那条）
    assert m["k8s:pods:total"] == 2.0 and m["k8s:nodes:total"] == 1.0
    assert not any("verdict" in k or "severity" in k for k in m)     # 绝不判级


# ---- S2 前置装配：K_ITEM_PHASE 登记表 + L4 三项统计形态（§11-N10/N11）----------
# v4.9 归属口径：判定层对 K25/K27/K28 **只统计、只出汇总提示、不出判级键**；
# 红绿灯与用例断言归 S2 报告/Web 装配出口。这里钉的是"形态正确"，不是"键已就位"。

GOV_CFG = dict(in_scope=frozenset({"p1", "p2", "p3", "p4", "p5"}),
               workspace_of={f"p{i}": f"ws{i}" for i in range(1, 6)})
GOV_KEYS = ("ingresses", "resourcequotas", "limitranges", "horizontalpodautoscalers",
            "poddisruptionbudgets", "jobs", "cronjobs", "ingressclasses")


def gov_extras(**overrides) -> dict:
    """五项目"治理清单全采集、全 0"的 extras 形态（真实快照成功即给键）。"""
    extras = {k: () for k in GOV_KEYS}
    extras.update(overrides)
    return extras


def _p0_snapshot() -> dict:
    return json.loads(
        (Path(__file__).parent / "fixtures" / "k8s-inspection-p0-items.json")
        .read_text(encoding="utf-8"))


def test_item_phase_registry_matches_product_snapshot():
    """P0 键集比对**带出处的需求快照**（§11-N13/N14/N15）——"实现登记表 vs 需求冻结件"，
    不是两份摘录互相抄；"26"的字面量只存在于快照文件一处。出处按两字段读：
    `items_from`=清单抽取自的版本，`verified_against`=最后逐项核对至的版本。"""
    snapshot = _p0_snapshot()
    assert set(v.K_ITEM_PHASE) == set(snapshot["items"])   # 少一项/多一项都当场红
    assert set(v.K_ITEM_PHASE.values()) == {v.PHASE_S1B, v.PHASE_S2}
    # 结构断言（§11-N15）：两字段**键名**都必须在——改名片面化就红，不靠 .get 容错
    assert "items_from" in snapshot and "verified_against" in snapshot
    assert snapshot["items_from"]["sha256"] and snapshot["verified_against"]["sha256"]
    # K23 围栏（§11-N15）：该行判级列是粗体 `**P0**`，任何按 `| P0` 前缀匹配的管道
    # 会**静默**漏掉它——快照必须含 K23，形态警告在 extraction 里点名。
    assert "K23" in snapshot["items"]
    # **负向钉**：L4 三项没有判定键——谁"顺手"加键就是偏离 D1（只进报告不判级）
    assert "quota_absence" not in v.ITEM_LABELS
    assert "governance_absence" not in v.ITEM_LABELS


def test_phase_s2_membership_is_frozen_at_four_by_product():
    """v5.0 起产品写死 `PHASE_S2` 集为 {K7, K25, K27, K28}（"4 项"而非"3 项"）——
    谁改动归属，登记表与这条断言两边同时红（快照 items 保证成员，本条保证归属）。
    比对**不引用 `verified_against` 的版本字面量**（§11-N15）：该字段每轮核对都要前进，
    钉死版本会让每次"无变化核对"都红一次。"""
    assert {k for k, p in v.K_ITEM_PHASE.items() if p == v.PHASE_S2} == \
        {"K7", "K25", "K27", "K28"}


def test_frozen_five_projects_all_zero_emits_exactly_one_summary_each():
    """产品稿 §8.2「五项目治理清单全 0」场景行（按行内容定位，不写裸行号，D20③）
    的判定层半边：各**一条**汇总提示，零判级键、零红灯。"""
    ck = v.verdict(v.K8sRaw(cluster_id="c", extras=gov_extras()),
                   cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)
    q = [m for m in ck.messages if "ResourceQuota / LimitRange" in m]
    g = [m for m in ck.messages if "HPA / PDB / Ingress" in m]
    assert len(q) == 1 and len(g) == 1                    # **一条**，不是 5 条
    assert "5/5" in q[0] and "5/5" in g[0]
    assert not keys(ck, "quota_absence") and not keys(ck, "governance_absence")
    assert ck.verdict == "ok"                             # 统计形态不碰红绿灯
    assert "未发现 Ingress 异常" not in " ".join(ck.messages)   # 空集合当通过：禁


def test_k27_project_summary_and_qos_carry_caliber_labels():
    raw = v.K8sRaw(cluster_id="c", extras=gov_extras(
        resourcequotas=(LightObjectInfo(namespace="p1", name="q1"),)),
        pods=(pod(ns="p1", name="a"), pod(ns="p2", name="b"), pod(ns="p2", name="c")))
    ck = v.verdict(raw, cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)
    assert "（范围/运行态）" in ck.metrics["pods_by_workspace"]
    assert "ws2 2" in ck.metrics["pods_by_workspace"] and "合计 3" in ck.metrics["pods_by_workspace"]
    assert "Burstable 3" in ck.metrics["qos_distribution"]
    q = [m for m in ck.messages if "ResourceQuota / LimitRange" in m]
    assert len(q) == 1 and "4/5" in q[0]                  # 已配置的项目不进缺失列表
    assert "ws1" not in q[0].split("：")[1]


def test_governance_skips_when_lists_unavailable_not_as_zero():
    """gap（取不到）≠ 空清单（0 个）≠ 未采集（无键）：三种输入三种行为。"""
    ck = v.verdict(v.K8sRaw(cluster_id="c", extras=gov_extras(),
                            gaps={"resourcequotas": "未授权（403）"}),
                   cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)
    assert not any("ResourceQuota / LimitRange" in m and "未配置" in m for m in ck.messages)
    assert any("K25 本轮不可得" in m for m in ck.messages)
    assert any("HPA / PDB / Ingress" in m for m in ck.messages)   # 其余组仍照常统计
    ck2 = v.verdict(v.K8sRaw(cluster_id="c", extras={}),   # 本批未采集：静默不判不刷屏
                    cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)
    assert not any("K25" in m or "K28" in m or "ResourceQuota" in m for m in ck2.messages)


def test_jobs_and_ingressclass_counts_are_this_round_observation():
    ck = v.verdict(v.K8sRaw(cluster_id="c", extras=gov_extras(
        jobs=tuple(LightObjectInfo("p1", f"j{i}") for i in range(3)))),
        cfg=v.K8sScopeConfig(**GOV_CFG), now=NOW)
    assert ck.metrics["jobs_overview"] == "Jobs 3 / CronJobs 0（范围计数，K26 预登记不判级）"
    assert "本轮所见" in ck.metrics["ingressclass_overview"]      # 措辞口径：不固化因果
    assert not keys(ck, "jobs_overview")


def test_k19c_nodeport_claim_is_conditional_on_evidence():
    """"入口走 NodePort"只在范围内确有 NodePort Service 时指认，否则中性措辞。"""
    with_np = v.verdict(v.K8sRaw(cluster_id="c", extras=gov_extras(),
                                 services=(svc(name="gw", node_ports=(30080,)),)),
                        cfg=cfg(), now=NOW)
    assert any("范围内存在 NodePort Service" in m for m in with_np.messages)
    neutral = v.verdict(v.K8sRaw(cluster_id="c", extras=gov_extras(),
                                 services=(svc(name="api", type_="ClusterIP",
                                               node_ports=()),)),
                        cfg=cfg(), now=NOW)
    notes = [m for m in neutral.messages if "Ingress 0 条" in m]
    assert notes and "NodePort" not in notes[0]            # 不指认、不编因果
    assert "空集合 ≠ 故障" in notes[0]
