# tests/test_k8s_verdict_contract.py
"""S1 契约骨架单测：`k8s_models` 纯解析 + `k8s_verdict` 现算/K17 判据。

全部离线、零 I/O（AGENTS.md §2 第 2 条、产品 A3）：判定层是纯函数，直接用
dataclass / 假 JSON dict 构造输入，不发任何 HTTP、不连集群、不落盘。

覆盖的是**契约与实测钉死的形态规则**（F11 / F12 / 10a / 10b / seq=136 verbatim
定稿后的映射表三态），不是 26 项判据本体（规则体在 S1b）：

- `endpoints: null` 与 `[]` 归一为同一个空集合（F11）；
- 条件位三态 `None`/`True`/`False`，缺 `serving` 键 ≠ 值为假（F12）；
- `_serving_backends()` 三族：IP 族计数、Hostname/FQDN 排除、表外取值 → 未评估；
- 读 `serving` 不读 `ready`，缺 `serving` 回退 `ready`；
- 全分片聚合：一片空、另一片有后端 → 不得判悬空（10a）；
- `derive_status()` 现算 verdict/severity；`fail_keys` 覆盖生效；
- 承诺量解析失败返回 `None`（不用 0 冒充）+ effective requests 公式。
"""

from __future__ import annotations

from iims_server import k8s_models as m
from iims_server import k8s_verdict as v


# ---- k8s_models：数量与时间解析（AGENTS.md §4 第 3 条：拿不到 = None）----------


def test_cpu_quantity_parses_and_never_fakes_zero():
    assert m.parse_cpu_quantity("100m") == 0.1
    assert m.parse_cpu_quantity("2") == 2.0
    # 解析不了必须 None，不能塌成 0——0 会被当成"没要 CPU"参与求和
    assert m.parse_cpu_quantity("garbage") is None
    assert m.parse_cpu_quantity("") is None
    assert m.parse_cpu_quantity(None) is None
    assert m.parse_cpu_quantity(True) is None          # bool 是 int 子类，必须挡掉


def test_memory_quantity_binary_and_decimal():
    assert m.parse_memory_quantity("2Gi") == 2 * 1024**3
    assert m.parse_memory_quantity("500M") == 500 * 1000**2
    assert m.parse_memory_quantity("1024") == 1024.0
    assert m.parse_memory_quantity("2Xi") is None       # 未知后缀不猜


def test_api_time_utc_no_local_timezone():
    # 带 Z 与带 +00:00 必须解析成同一 epoch（K11/K13/K20 的 24h 窗口靠它）
    assert m.parse_api_time("2026-11-10T02:34:07Z") == m.parse_api_time("2026-11-10T02:34:07+00:00")
    assert m.parse_api_time("not-a-time") is None
    assert m.parse_api_time("") is None


# ---- k8s_models：F11 endpoints:null 与 [] 归一 --------------------------------


def _raw_slice(address_type, endpoints):
    return {
        "apiVersion": "discovery.k8s.io/v1",       # 顶层有；item 上也可能没有（读侧不依赖）
        "kind": "EndpointSlice",
        "metadata": {"name": "s-1", "namespace": "ns",
                     "labels": {"kubernetes.io/service-name": "svc"}},
        "addressType": address_type,
        "endpoints": endpoints,
    }


def test_endpoints_null_and_empty_normalize_to_same_empty_tuple():
    """F11：现网真实悬空服务就是 `endpoints: null`，朴素迭代会 TypeError。"""
    null_form = m.EndpointSliceInfo.from_api(_raw_slice("IPv4", None))
    empty_form = m.EndpointSliceInfo.from_api(_raw_slice("IPv4", []))
    assert null_form.endpoints == () == empty_form.endpoints
    # 归一后判定层看不到 None 形态：两者必须走同一条判据
    assert v._serving_backends([null_form]) == v._serving_backends([empty_form])


def test_slice_does_not_read_item_apiversion_kind():
    """seq=127 样本纪律：item 上 apiVersion/kind 缺失（apiserver 真实行为）不影响解析。"""
    obj = _raw_slice("IPv4", [{"conditions": {"ready": True, "serving": True}}])
    obj.pop("apiVersion")
    obj.pop("kind")
    parsed = m.EndpointSliceInfo.from_api(obj)
    assert parsed.service_name == "svc" and parsed.address_type == "IPv4"


# ---- k8s_models：F12 条件位三态 ------------------------------------------------


def test_endpoint_conditions_tri_state_none_vs_false():
    absent = m.EndpointInfo.from_api({"conditions": {"ready": True}})
    assert absent.serving is None                     # 键不存在（现网 12 个系统切片形态）
    assert absent.ready is True
    false_form = m.EndpointInfo.from_api({"conditions": {"ready": True, "serving": False}})
    assert false_form.serving is False                # 明确为假——与 None 是两种输入
    no_conditions = m.EndpointInfo.from_api({})
    assert (no_conditions.ready, no_conditions.serving, no_conditions.terminating) == (None, None, None)


# ---- k8s_verdict：_serving_backends 三族（seq=118 + seq=127 撤回后定稿）--------


def _slice(address_type, *endpoints):
    return m.EndpointSliceInfo(
        namespace="ns", name="s", service_name="svc", address_type=address_type,
        endpoints=tuple(m.EndpointInfo(**e) for e in endpoints))


def test_ip_family_counts_by_table_only():
    # verbatim 定稿（seq=136）：现网 31/31 是 IPv4；IPv6 上游同族登记（现网 0 例）。
    # 判族只查 ADDRESS_TYPE_FAMILY，不猜大小写、不看 endpoint 级 hostname 字段。
    for literal in ("IPv4", "IPv6"):
        count, uneval = v._serving_backends([_slice(literal, {"serving": True})])
        assert count == 1 and uneval == [], literal
    # v1beta1 时代的 `IP` **不在表内**——落到未评估分支才是可审计行为（不静默计数、
    # 也不静默排除）。集群若升级出这个写法，报告会明说"未评估"而不是给个假 P/F。
    count, uneval = v._serving_backends([_slice("IP", {"serving": True})])
    assert count == 0 and len(uneval) == 1


def test_hostname_and_fqdn_excluded_not_unevaluated():
    """排除族：明确"已评估但不计数"，绝不能混进未评估清单（那是另一档）。"""
    count, uneval = v._serving_backends([
        _slice("Hostname", {"serving": True}),
        _slice("FQDN", {"serving": True}),
    ])
    assert count == 0 and uneval == []


def test_out_of_table_address_type_goes_unevaluated():
    """seq=127 点名的唯一与字面量之争无关的防线：表外取值 → 未评估、不判 F、不丢弃。"""
    sl = _slice("IPv9-unknown", {"serving": True})
    count, uneval = v._serving_backends([sl])
    assert count == 0
    assert uneval and "ns/s" in uneval[0] and "IPv9-unknown" in uneval[0]


def test_reads_serving_not_ready():
    # serving=false 但 ready=true：滚动窗口里"仍就绪但已停止承接"→ 不计
    count, _ = v._serving_backends([_slice("IPv4", {"ready": True, "serving": False})])
    assert count == 0
    # serving=true 但 terminating=true：仍在承接流量 → 计（读 serving 的核心理由）
    count, _ = v._serving_backends([_slice("IPv4", {"serving": True, "terminating": True})])
    assert count == 1


def test_missing_serving_key_falls_back_to_ready():
    """F12：缺 serving 键（现网 12 个系统切片）回退数 ready is True，不得出悬空。"""
    count, uneval = v._serving_backends([_slice("IPv4", {"ready": True, "serving": None})])
    assert count == 1 and uneval == []
    # 但 ready 明确为 False 时不回退成 True
    count, _ = v._serving_backends([_slice("IPv4", {"ready": False, "serving": None})])
    assert count == 0


def test_multi_shard_aggregation_one_empty_not_dangling():
    """10a 主句：一片为空、另一片有 serving 后端 → 全分片聚合后不得判悬空。"""
    empty_shard = m.EndpointSliceInfo(namespace="ns", name="a", service_name="svc",
                                      address_type="IPv4", endpoints=())
    live_shard = _slice("IPv4", {"serving": True}, {"serving": True})
    count, uneval = v._serving_backends([empty_shard, live_shard])
    assert count == 2 and uneval == []


# ---- k8s_verdict：derive_status 现算（§4.6 第④层，唯一推导入口）---------------


def _hit(key, level):
    return {"key": key, "level": level, "label": key, "text": key, "action": ""}


def test_derive_status_verdict_requires_fail_key_on_critical():
    # critical 命中且在 fail 集合 → fail
    assert v.derive_status([_hit("node_not_ready", "critical")]) == ("fail", "critical")
    # critical 命中但不在 fail 集合 → 只是"需关注"，整轮仍 ok
    assert v.derive_status([_hit("k8s_something_red", "critical")]) == ("ok", "critical")
    # 只有 warning → ok/warning
    assert v.derive_status([_hit("whatever", "warning")]) == ("ok", "warning")
    # 空命中 → ok/ok
    assert v.derive_status([]) == ("ok", "ok")


def test_derive_status_accepts_hit_objects_and_dicts_and_override_keys():
    hits = [v.Hit("entry_service_no_backend", "critical", "对外入口后端", "无后端", "查 nginx"),
            _hit("incomplete", "warning")]
    assert v.derive_status(hits) == ("fail", "critical")
    # 覆盖 fail_keys（项目配置生效路径）：把该键摘出后同一批命中降为"需关注"
    assert v.derive_status(hits, fail_keys=["node_not_ready"])[0] == "ok"


def test_fail_keys_fingerprint_stable_and_order_insensitive():
    a = v.fail_keys_fingerprint(["x", "y", "z"])
    b = v.fail_keys_fingerprint(["z", "x", "y", "x"])       # 乱序 + 重复 → 同指纹
    c = v.fail_keys_fingerprint(["x", "y"])
    assert a == b and a != c and len(a) == 12


def test_all_fail_keys_have_item_labels():
    """每个 fail 键都要有中文名，否则报告卡片会显示裸键（漏登记从红）。"""
    for key in v.K8S_FAIL_KEYS:
        assert key in v.ITEM_LABELS, key


# ---- k8s_models：effective requests（K4 承诺量口径五项之一）--------------------


def test_effective_request_max_sum_vs_init_peak():
    pod = {
        "metadata": {"name": "p", "namespace": "ns"},
        "spec": {
            "containers": [
                {"resources": {"requests": {"cpu": "500m", "memory": "1Gi"}}},
                {"resources": {"requests": {"cpu": "500m", "memory": "1Gi"}}},
            ],
            # init 峰值 4Gi > Σ 普通内存 2Gi → effective = 4Gi（init 串行按峰值计入 max）
            "initContainers": [
                {"resources": {"requests": {"cpu": "1", "memory": "4Gi"}}},
            ],
        },
        "status": {"phase": "Running"},
    }
    info = m.PodInfo.from_api(pod)
    assert info.requests_memory == 4 * 1024**3
    assert info.requests_cpu == 1.0                       # Σ 普通 1.0 与 init 1.0 取 max


def test_native_sidecar_counted_in_sum_and_peak():
    pod = {
        "metadata": {"name": "p", "namespace": "ns"},
        "spec": {
            "containers": [{"resources": {"requests": {"memory": "1Gi"}}}],
            # restartPolicy: Always 的 init = 原生侧车，同时进 Σ
            "initContainers": [{"restartPolicy": "Always",
                                "resources": {"requests": {"memory": "1Gi"}}}],
        },
        "status": {"phase": "Running"},
    }
    # Σ = 普通 1Gi + 侧车 1Gi = 2Gi，峰值 = 侧车 1Gi → max = 2Gi
    assert m.PodInfo.from_api(pod).requests_memory == 2 * 1024**3


def test_workload_images_read_from_template_spec():
    dep = {
        "metadata": {"name": "d", "namespace": "ns"},
        "spec": {"replicas": 2, "template": {"spec": {"containers": [{"image": "redis:7"}]}}},
        "status": {"readyReplicas": 2, "replicas": 2},
    }
    w = m.WorkloadInfo.from_api("Deployment", dep)
    assert w.desired == 2 and w.ready == 2 and w.images == ("redis:7",)
