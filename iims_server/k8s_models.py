# iims_server/k8s_models.py
"""K8s 清单对象 → 判据所需字段的**纯解析层**（S1 契约骨架，设计稿 §3.5）。

职责边界（只做这一件事）：把 ``kube-apiserver`` / ks-console 代理返回的 JSON 对象
裁剪成判定层需要的 dataclass。**解析即脱敏**——没挑出来的字段压根进不了内存，
所以"零采集"不依赖任何后续过滤：

* 不读 Secret（连键名都不读）；不读 ConfigMap 的**值**；不读容器日志；
* Endpoint 只留三个条件位，**不留地址**（Pod IP 属归属信息，§7.4 最小披露）；
* 容器只留资源承诺与状态原因，**不留 env 值、不留镜像仓库地址以外的字段**。

三条实测钉死的形态规则（设计稿 F11 / F12 / K4 口径五项）：

1. **``endpoints: null`` 与 ``[]`` 归一为空元组**（F11：现网真实悬空服务就是这个形态，
   朴素迭代直接 ``TypeError``，而 K17 是本期唯一新增 fail 项）；
2. **条件位是三态**：``ready`` / ``serving`` / ``terminating`` 的类型是
   ``Optional[bool]``，``None`` = **键不存在**（F12：现网 12 个系统切片就没有 ``serving`` 键），
   与"值为假"是两种输入。回退规则属于判定层，解析层**不许替它补默认值**；
3. **数量解析失败返回 ``None``，不用 0 冒充**（AGENTS.md §4 第 3 条）。

本模块**零 I/O**，可脱离 HTTP 直接用 dataclass 构造单测（产品 A3 的前置条件）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

__all__ = [
    "EFFECTIVE_RESOURCE_SPEC_VERSION",
    "parse_cpu_quantity",
    "parse_memory_quantity",
    "parse_api_time",
    "NodeInfo",
    "PodInfo",
    "WorkloadInfo",
    "ServiceInfo",
    "EndpointInfo",
    "EndpointSliceInfo",
    "EventInfo",
    "NamespaceInfo",
    "PvInfo",
    "PvcInfo",
    "StorageClassInfo",
    "IngressInfo",
    "LightObjectInfo",
    "resource_names",
    "label_values",
]

#: 承诺量口径版本号（设计稿 K4①：Init/侧车口径以 K8s 官方 effective requests/limits 为准）。
#: 报告与留档引用该常量的**语义**而不是数字，口径变更时这里加一行注释、值加一。
EFFECTIVE_RESOURCE_SPEC_VERSION = "k8s-effective-v1"

_CPU_SUFFIXES = {
    "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
}
_MEM_SUFFIXES = {
    "": 1.0,
    "k": 1000.0, "M": 1000.0**2, "G": 1000.0**3, "T": 1000.0**4, "P": 1000.0**5, "E": 1000.0**6,
    "Ki": 1024.0, "Mi": 1024.0**2, "Gi": 1024.0**3, "Ti": 1024.0**4, "Pi": 1024.0**5, "Ei": 1024.0**6,
}
_QUANTITY_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?)(?P<suffix>[A-Za-z]*)$")

_NUMBERED = (int, float)


def _match_quantity(value: Any) -> tuple[float, str] | None:
    """``"256Mi"`` → ``(256.0, "Mi")``；数字原样 → ``(float, "")``；解析不了 → ``None``。"""
    if isinstance(value, bool):        # bool 是 int 子类，混进来会造出假承诺量
        return None
    if isinstance(value, _NUMBERED):
        return float(value), ""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    matched = _QUANTITY_RE.match(text)
    if matched is None:
        return None
    return float(matched.group("num")), matched.group("suffix")


def parse_cpu_quantity(value: Any) -> float | None:
    """CPU 承诺量 → **核数**（``"100m"`` → ``0.1``）。拿不到返回 ``None``，不许当 0。"""
    matched = _match_quantity(value)
    if matched is None:
        return None
    number, suffix = matched
    factor = _CPU_SUFFIXES.get(suffix)
    return None if factor is None else number * factor


def parse_memory_quantity(value: Any) -> float | None:
    """内存承诺量 → **字节**（``"2Gi"`` → ``2147483648.0``）。拿不到返回 ``None``。"""
    matched = _match_quantity(value)
    if matched is None:
        return None
    number, suffix = matched
    factor = _MEM_SUFFIXES.get(suffix)
    return None if factor is None else number * factor


def parse_api_time(value: Any) -> float | None:
    """K8s 时间戳（RFC3339，可能带 ``Z``）→ UTC epoch 秒；解析不了返回 ``None``。

    K11/K13/K20 的窗口口径全靠它，**不许用本地时区**（跨时区会把 24h 窗口算歪）。
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _spec(obj: Mapping[str, Any]) -> Mapping[str, Any]:
    value = obj.get("spec")
    return value if isinstance(value, Mapping) else {}


def _status(obj: Mapping[str, Any]) -> Mapping[str, Any]:
    value = obj.get("status")
    return value if isinstance(value, Mapping) else {}


def _meta(obj: Mapping[str, Any]) -> Mapping[str, Any]:
    value = obj.get("metadata")
    return value if isinstance(value, Mapping) else {}


def label_values(obj: Mapping[str, Any]) -> dict[str, str]:
    """metadata.labels（缺失/非映射 → 空 dict）。工作空间归属由 ``kubesphere.io/workspace`` 派生。"""
    labels = _meta(obj).get("labels")
    return {str(k): str(v) for k, v in labels.items()} if isinstance(labels, Mapping) else {}


def _names(nodes: Any) -> tuple[str, ...]:
    """节点名集合：只取名字，不取地址与 ``nodeInfo``（内部标识一律不进内存）。"""
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        return ()
    out = []
    for item in nodes:
        if isinstance(item, Mapping):
            name = item.get("name")
            if name:
                out.append(str(name))
    return tuple(out)


def _conditions(obj: Mapping[str, Any]) -> dict[str, str]:
    """``status.conditions`` → ``{type: status}``（K8s 的 status 是字符串 "True"/"False"/"Unknown"）。"""
    items = _status(obj).get("conditions")
    out: dict[str, str] = {}
    if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
        for item in items:
            if isinstance(item, Mapping) and item.get("type"):
                out[str(item["type"])] = str(item.get("status", ""))
    return out


def _resource_map(container: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    resources = container.get("resources")
    if not isinstance(resources, Mapping):
        return {}
    value = resources.get(key)
    return value if isinstance(value, Mapping) else {}


def _effective_request(containers: Sequence[Mapping[str, Any]],
                       init_containers: Sequence[Mapping[str, Any]],
                       key: str) -> float | None:
    """K8s 官方 effective requests/limits：**``max(Σ 普通容器, max 单个 init 容器)``**。

    K4 的"Init 不参与求和"指的是**不做 Σ**（init 串行执行，只按峰值计入 max），
    不是把 init 整条忽略——按官方口径忽略 init 会把超配率系统性算小，
    正好放过 11-04 那类"调度放行、峰值抢占"的成因。
    原生侧车（``restartPolicy: Always`` 的 init 容器）按 K8s 语义**同时**计入 Σ 与 max。
    """
    total = 0.0
    summed_any = False
    peak = 0.0
    peaked_any = False
    for item in containers:
        value = _match_value(item, key)
        if value is not None:
            total += value
            summed_any = True
    for item in init_containers:
        value = _match_value(item, key)
        if value is None:
            continue
        peaked_any = True
        peak = max(peak, value)
        if item.get("restartPolicy") == "Always":       # 原生侧车：也算常驻容器
            total += value
            summed_any = True
    if not summed_any and not peaked_any:
        return None
    return max(total, peak)


def _match_value(container: Mapping[str, Any], key: str) -> float | None:
    """容器某一资源键的承诺量数值（CPU 核 / 内存字节）；拿不到 → ``None``。

    ``key`` 形如 ``requests_cpu`` / ``limits_memory``：资源类型由**是否含 cpu** 判，
    桶（requests/limits）由前缀判。早前写成 ``key == "cpu"`` 会让所有 CPU 键落到内存，
    K4 的 CPU 超配率直接等于内存——契约单测 `test_effective_request_max_sum_vs_init_peak` 钉住。
    """
    wanted = "cpu" if "cpu" in key else "memory"
    bucket = "requests" if key.startswith("requests") else "limits"
    raw = _resource_map(container, bucket)
    value = raw.get(wanted) if isinstance(raw, Mapping) else None
    return parse_cpu_quantity(value) if wanted == "cpu" else parse_memory_quantity(value)


def _containers(pod_spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = pod_spec.get("containers")
    return [c for c in items if isinstance(c, Mapping)] if isinstance(
        items, Sequence) and not isinstance(items, (str, bytes)) else []


def _init_containers(pod_spec: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    items = pod_spec.get("initContainers")
    return [c for c in items if isinstance(c, Mapping)] if isinstance(
        items, Sequence) and not isinstance(items, (str, bytes)) else []


@dataclass(frozen=True)
class NodeInfo:
    """core nodes 清单一行 → K2/K3/K4/K5/K6 的判据输入。"""

    name: str
    ready: str                                       # Condition 原值："True"/"False"/"Unknown"
    memory_pressure: str
    disk_pressure: str
    pid_pressure: str
    unschedulable: bool                              # K2「人为封盘」
    master: bool                                     # 角色由 label 判，不由名字猜
    allocatable_cpu: float | None                    # K4/K6 分母（核）
    allocatable_memory: float | None                 # K4/K6 分母（字节）
    capacity_pods: int | None                        # K5 分母（实测 110；缺了才允许用缺省并标注）
    kubelet_version: str
    not_ready_taints: tuple[str, ...] = ()           # 只留 taint key，不留值

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "NodeInfo":
        conditions = _conditions(obj)
        spec = _spec(obj)
        status = _status(obj)
        labels = label_values(obj)
        allocatable = status.get("allocatable") or {}
        capacity = status.get("capacity") or {}
        taints = []
        raw_taints = spec.get("taints")
        if isinstance(raw_taints, Sequence) and not isinstance(raw_taints, (str, bytes)):
            for item in raw_taints:
                if isinstance(item, Mapping) and item.get("effect") == "NoSchedule":
                    taints.append(str(item.get("key", "")))
        pods = capacity.get("pods")
        return cls(
            name=str(_meta(obj).get("name", "")),
            ready=conditions.get("Ready", ""),
            memory_pressure=conditions.get("MemoryPressure", ""),
            disk_pressure=conditions.get("DiskPressure", ""),
            pid_pressure=conditions.get("PIDPressure", ""),
            unschedulable=bool(spec.get("unschedulable", False)),
            master=("node-role.kubernetes.io/master" in labels
                    or "node-role.kubernetes.io/control-plane" in labels),
            allocatable_cpu=parse_cpu_quantity(allocatable.get("cpu") if isinstance(allocatable, Mapping) else None),
            allocatable_memory=parse_memory_quantity(
                allocatable.get("memory") if isinstance(allocatable, Mapping) else None),
            capacity_pods=int(pods) if isinstance(pods, (str, int, float)) and str(pods).isdigit() else None,
            kubelet_version=str(status.get("nodeInfo", {}).get("kubeletVersion", ""))
            if isinstance(status.get("nodeInfo"), Mapping) else "",
            not_ready_taints=tuple(t for t in taints if t),
        )


@dataclass(frozen=True)
class PodInfo:
    """``/api/v1/pods`` 一行 → K4/K5/K10/K11/K12/K13/K14/K26/K27 的判据输入。"""

    namespace: str
    name: str
    phase: str
    node_name: str
    owner_kind: str
    owner_name: str
    qos_class: str
    ready_containers: int
    total_containers: int
    requests_cpu: float | None
    requests_memory: float | None
    limits_cpu: float | None
    limits_memory: float | None
    restarts: tuple[int, ...]                        # 逐容器绝对值：**只展示，不判级**（§5 第 9 条）
    waiting_reasons: tuple[str, ...]                 # CrashLoopBackOff / ImagePullBackOff …
    terminated_reasons: tuple[str, ...]              # OOMKilled / Error …
    terminated_exit_codes: tuple[int, ...]           # 137 与 OOMKilled 同档但不同文案
    started_at: float | None                         # 仅已进入 Running 的 Pod 有；**不是 K13 的基准**
    created_at: float | None                         # K13 Pending 时限基准：metadata.creationTimestamp
    has_readiness_probe: bool
    has_liveness_probe: bool
    has_startup_probe: bool
    host_network: bool
    pinned_node_labels: tuple[str, ...] = ()         # K12：hostname 硬绑定用 nodeSelector/affinity 判
    has_pod_anti_affinity: bool = False              # K12：spec.affinity.podAntiAffinity（required/preferred 任一）
    has_topology_spread: bool = False                # K12：spec.topologySpreadConstraints 非空
    mounted_pvc_names: tuple[str, ...] = ()          # K23 覆盖度：spec.volumes[].persistentVolumeClaim.claimName

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "PodInfo":
        meta = _meta(obj)
        spec = _spec(obj)
        status = _status(obj)
        containers = _containers(spec)
        init_containers = _init_containers(spec)
        waiting: list[str] = []
        terminated: list[str] = []
        exit_codes: list[int] = []
        restarts: list[int] = []
        ready = 0
        for item in status.get("containerStatuses") or []:
            if not isinstance(item, Mapping):
                continue
            restarts.append(int(item.get("restartCount") or 0))
            if bool(item.get("ready", False)):
                ready += 1
            state = item.get("state")
            if isinstance(state, Mapping):
                wait = state.get("waiting")
                if isinstance(wait, Mapping) and wait.get("reason"):
                    waiting.append(str(wait["reason"]))
                term = state.get("terminated")
                if isinstance(term, Mapping):
                    if term.get("reason"):
                        terminated.append(str(term["reason"]))
                    code = term.get("exitCode")
                    if isinstance(code, _NUMBERED) and not isinstance(code, bool):
                        exit_codes.append(int(code))
            last = item.get("lastState")            # 崩溃后的 lastState 才是 K11 文案的证据
            if isinstance(last, Mapping):
                previous = last.get("terminated")
                if isinstance(previous, Mapping) and previous.get("reason"):
                    terminated.append(str(previous["reason"]))
                    code = previous.get("exitCode")
                    if isinstance(code, _NUMBERED) and not isinstance(code, bool):
                        exit_codes.append(int(code))
        owners = meta.get("ownerReferences")
        owner_kind = owner_name = ""
        if isinstance(owners, Sequence) and not isinstance(owners, (str, bytes)):
            for item in owners:
                if isinstance(item, Mapping) and bool(item.get("controller", False)):
                    owner_kind, owner_name = str(item.get("kind", "")), str(item.get("name", ""))
                    break
        return cls(
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            phase=str(status.get("phase", "")),
            node_name=str(spec.get("nodeName", "")),
            owner_kind=owner_kind,
            owner_name=owner_name,
            qos_class=str(status.get("qosClass", "")),
            ready_containers=ready,
            total_containers=len(containers),
            requests_cpu=_effective_request(containers, init_containers, "requests_cpu"),
            requests_memory=_effective_request(containers, init_containers, "requests_memory"),
            limits_cpu=_effective_request(containers, init_containers, "limits_cpu"),
            limits_memory=_effective_request(containers, init_containers, "limits_memory"),
            restarts=tuple(restarts),
            waiting_reasons=tuple(dict.fromkeys(waiting)),
            terminated_reasons=tuple(dict.fromkeys(terminated)),
            terminated_exit_codes=tuple(exit_codes),
            started_at=parse_api_time(status.get("startTime")),
            has_readiness_probe=any(
                isinstance(c.get("readinessProbe"), Mapping) for c in containers),
            has_liveness_probe=any(isinstance(c.get("livenessProbe"), Mapping) for c in containers),
            has_startup_probe=any(isinstance(c.get("startupProbe"), Mapping) for c in containers),
            host_network=bool(spec.get("hostNetwork", False)),
            pinned_node_labels=_pinned_nodes(spec),
            created_at=parse_api_time(meta.get("creationTimestamp")),
            has_pod_anti_affinity=_has_pod_anti_affinity(spec),
            has_topology_spread=_has_topology_spread(spec),
            mounted_pvc_names=_mounted_pvc_names(spec),
        )


def _has_pod_anti_affinity(pod_spec: Mapping[str, Any]) -> bool:
    """K12：`spec.affinity.podAntiAffinity` 里 required 或 preferred 任一非空即算"有反亲和"。

    只判**存在性**——判据"无强制反亲和但已分散 → Y"由判定层结合分布事实决定，
    这里不做 required/preferred 的二次拆分（首期文案用不上，拆了反而锁死口径）。
    """
    affinity = pod_spec.get("affinity")
    if not isinstance(affinity, Mapping):
        return False
    anti = affinity.get("podAntiAffinity")
    if not isinstance(anti, Mapping):
        return False
    for key in ("requiredDuringSchedulingIgnoredDuringExecution",
                "preferredDuringSchedulingIgnoredDuringExecution"):
        items = anti.get(key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)) and items:
            return True
    return False


def _has_topology_spread(pod_spec: Mapping[str, Any]) -> bool:
    """K12：`spec.topologySpreadConstraints` 非空。"""
    tsc = pod_spec.get("topologySpreadConstraints")
    return isinstance(tsc, Sequence) and not isinstance(tsc, (str, bytes)) and len(tsc) > 0


def _mounted_pvc_names(pod_spec: Mapping[str, Any]) -> tuple[str, ...]:
    """K23 覆盖度判定的输入：Pod 声明挂载的 PVC 名集合（`spec.volumes[].persistentVolumeClaim.claimName`）。

    **只认这个来源**——"未挂载的卷 kubelet 不导出 stats 属正常"这条规则要靠它把
    "无 stats 且未挂载（正常）"与"无 stats 但已挂载（记缺数）"分开；没有它，K23 会
    把未挂载的卷当成缺数误报。
    """
    volumes = pod_spec.get("volumes")
    out: list[str] = []
    if isinstance(volumes, Sequence) and not isinstance(volumes, (str, bytes)):
        for vol in volumes:
            if not isinstance(vol, Mapping):
                continue
            claim = vol.get("persistentVolumeClaim")
            if isinstance(claim, Mapping) and claim.get("claimName"):
                out.append(str(claim["claimName"]))
    return tuple(dict.fromkeys(out))


def _pinned_nodes(pod_spec: Mapping[str, Any]) -> tuple[str, ...]:
    """K12 的"hostname 写死节点"：nodeSelector 与 required 亲和里的 ``kubernetes.io/hostname``。"""
    found: list[str] = []
    selector = pod_spec.get("nodeSelector")
    if isinstance(selector, Mapping) and selector.get("kubernetes.io/hostname"):
        found.append(str(selector["kubernetes.io/hostname"]))
    affinity = pod_spec.get("affinity")
    if isinstance(affinity, Mapping):
        node = affinity.get("nodeAffinity")
        if isinstance(node, Mapping):
            required = (node.get("requiredDuringSchedulingIgnoredDuringExecution") or {})
            for term in (required.get("nodeSelectorTerms") or []):
                if not isinstance(term, Mapping):
                    continue
                for expr in term.get("matchExpressions") or []:
                    if (isinstance(expr, Mapping)
                            and expr.get("key") == "kubernetes.io/hostname"
                            and isinstance(expr.get("values"), Sequence)
                            and not isinstance(expr.get("values"), (str, bytes))):
                        found.extend(str(v) for v in expr["values"])
    return tuple(dict.fromkeys(found))


@dataclass(frozen=True)
class WorkloadInfo:
    """Deployment / StatefulSet / DaemonSet 三合一（副本语义差异在这一层抹平）。"""

    kind: str
    namespace: str
    name: str
    desired: int | None
    ready: int | None
    unavailable: int | None
    replicasets_ready: int | None = None             # Deployment 的 status.replicas（就绪数对照用）
    progress_deadline_exceeded: bool = False         # K15
    images: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, kind: str, obj: Mapping[str, Any]) -> "WorkloadInfo":
        meta = _meta(obj)
        spec = _spec(obj)
        status = _status(obj)
        def _int(key: str) -> int | None:
            value = spec.get(key) if key in spec else status.get(key)
            if isinstance(value, _NUMBERED) and not isinstance(value, bool):
                return int(value)
            return None
        if kind == "DaemonSet":
            desired, ready, unavailable = (
                _int("desiredNumberScheduled"), _int("numberReady"), _int("numberUnavailable"))
        else:
            desired, ready, unavailable = _int("replicas"), _int("readyReplicas"), _int("unavailableReplicas")
        progressed = "False"
        items = status.get("conditions")
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if isinstance(item, Mapping) and item.get("reason") == "ProgressDeadlineExceeded":
                    progressed = str(item.get("status", ""))
        images: list[str] = []
        template = spec.get("template")
        # 工作负载的容器在 spec.template.spec.containers（比 Pod 多一层 template）
        for container in _containers(_spec(template) if isinstance(template, Mapping) else {}):
            image = container.get("image")
            if image:
                images.append(str(image))
        return cls(
            kind=kind,
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            desired=desired,
            ready=ready,
            unavailable=unavailable,
            replicasets_ready=_int("replicas") if kind == "Deployment" else None,
            progress_deadline_exceeded=progressed == "True",
            images=tuple(images),
        )


@dataclass(frozen=True)
class ServiceInfo:
    """``/api/v1/services`` 一行 → K17/K18/K19 的判据输入（**不含任何后端地址**）。"""

    namespace: str
    name: str
    type_: str
    headless: bool                                   # clusterIP 为 None → 语义正常，K17/K18 排除
    selector_empty: bool                             # K18：selector 为空 = 人工 Endpoints，不判残留
    node_ports: tuple[int, ...]
    ports: tuple[int, ...]

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "ServiceInfo":
        meta = _meta(obj)
        spec = _spec(obj)
        selector = spec.get("selector")
        node_ports: list[int] = []
        ports: list[int] = []
        items = spec.get("ports")
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if not isinstance(item, Mapping):
                    continue
                if isinstance(item.get("port"), _NUMBERED) and not isinstance(item.get("port"), bool):
                    ports.append(int(item["port"]))
                node = item.get("nodePort")
                if isinstance(node, _NUMBERED) and not isinstance(node, bool):
                    node_ports.append(int(node))
        return cls(
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            type_=str(spec.get("type", "")),
            headless=spec.get("clusterIP") is None,
            selector_empty=not (isinstance(selector, Mapping) and len(selector) > 0),
            node_ports=tuple(node_ports),
            ports=tuple(ports),
        )


@dataclass(frozen=True)
class EndpointInfo:
    """EndpointSlice 里一个端点的**条件位**，三态：``None`` = 键不存在（F12）。

    刻意不存地址：Pod IP 对判据没用（只需计数），存下来就是§7.4 说的归属信息。
    """

    ready: bool | None = None
    serving: bool | None = None
    terminating: bool | None = None

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "EndpointInfo":
        conditions = obj.get("conditions")
        conditions = conditions if isinstance(conditions, Mapping) else {}

        def _tri(key: str) -> bool | None:
            """只在键存在时给布尔值；**缺键就是 ``None``**，由判定层决定怎么回退。"""
            return bool(conditions[key]) if key in conditions else None

        return cls(ready=_tri("ready"), serving=_tri("serving"), terminating=_tri("terminating"))


@dataclass(frozen=True)
class EndpointSliceInfo:
    """一个 EndpointSlice **分片**。``endpoints`` 永远是元组，**``null`` 归一为 ``()``**（F11）。"""

    namespace: str
    name: str
    service_name: str                                # label kubernetes.io/service-name
    address_type: str                                # verbatim 定稿：现网 31/31 为 "IPv4"（v1beta1 才是 "IP"）；判族只看这里，不看 endpoint 级 hostname
    endpoints: tuple[EndpointInfo, ...] = ()

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "EndpointSliceInfo":
        # EndpointSlice **没有 spec 子对象**——addressType / endpoints / ports 都是**顶层**
        # 字段（见 verbatim 实测样本）。从 spec 读会把每个切片都解析成空，K17 恒判悬空。
        meta = _meta(obj)
        labels = label_values(obj)
        raw = obj.get("endpoints")                   # 现网悬空服务在这里是 null（F11）
        endpoints: list[EndpointInfo] = []
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            for item in raw:
                if isinstance(item, Mapping):
                    endpoints.append(EndpointInfo.from_api(item))
        return cls(
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            service_name=str(labels.get("kubernetes.io/service-name", "")),
            address_type=str(obj.get("addressType", "")),
            endpoints=tuple(endpoints),              # None / [] → 同一个空集合，判定层看不到差异
        )


@dataclass(frozen=True)
class EventInfo:
    """core ``events`` 一行 → K20/K13 的判据输入。``count`` 是累计值，**只展示不判级**。"""

    type_: str                                       # Warning / Normal
    reason: str
    namespace: str
    object_kind: str
    object_name: str
    count: int
    first_ts: float | None
    last_ts: float | None
    message: str                                     # 原文只允许在**范围内**落库（§7.4 ②/③）

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "EventInfo":
        meta = _meta(obj)
        involved = obj.get("involvedObject")
        involved = involved if isinstance(involved, Mapping) else {}
        count = obj.get("count")
        return cls(
            type_=str(obj.get("type", "")),
            reason=str(obj.get("reason", "")),
            namespace=str(meta.get("namespace", "")),
            object_kind=str(involved.get("kind", "")),
            object_name=str(involved.get("name", "")),
            count=int(count) if isinstance(count, _NUMBERED) and not isinstance(count, bool) else 0,
            first_ts=parse_api_time(obj.get("firstTimestamp")),
            last_ts=parse_api_time(obj.get("lastTimestamp") or obj.get("eventTime")),
            message=str(obj.get("message", "")),
        )


@dataclass(frozen=True)
class NamespaceInfo:
    """工作空间归属的唯一派生入口：``kubesphere.io/workspace`` 标签（§4.7，不需要 KS 权限）。"""

    name: str
    phase: str
    workspace: str                                   # 标签缺失 → ""，由判定层记「未标记工作空间」

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "NamespaceInfo":
        labels = label_values(obj)
        return cls(
            name=str(_meta(obj).get("name", "")),
            phase=str(_status(obj).get("phase", "")),
            workspace=str(labels.get("kubesphere.io/workspace", "")),
        )


@dataclass(frozen=True)
class PvcInfo:
    namespace: str
    name: str
    phase: str                                       # Bound / Pending / Lost
    volume_name: str
    storage_class: str
    access_modes: tuple[str, ...]
    claim_capacity: float | None                     # 申请容量：与 K23 的**卷容量**分列展示，不许互冒充

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "PvcInfo":
        meta = _meta(obj)
        spec = _spec(obj)
        status = _status(obj)
        requests = (_resource_map({"resources": spec.get("resources")}, "requests")
                    if isinstance(spec.get("resources"), Mapping) else {})
        modes = spec.get("accessModes")
        return cls(
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            phase=str(status.get("phase", "")),
            volume_name=str(spec.get("volumeName", "")),
            storage_class=str(spec.get("storageClassName", "")),
            access_modes=tuple(str(m) for m in modes) if isinstance(
                modes, Sequence) and not isinstance(modes, (str, bytes)) else (),
            claim_capacity=parse_memory_quantity(requests.get("storage") if isinstance(
                requests, Mapping) else None),
        )


@dataclass(frozen=True)
class PvInfo:
    name: str
    phase: str
    storage_class: str
    reclaim_policy: str
    capacity: float | None
    node_names: tuple[str, ...]                      # K22：local PV 绑死哪几台（只留节点名）

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "PvInfo":
        spec = _spec(obj)
        status = _status(obj)
        affinity = spec.get("nodeAffinity")
        names: list[str] = []
        if isinstance(affinity, Mapping):
            terms = affinity.get("required")
            terms = terms.get("nodeSelectorTerms") if isinstance(terms, Mapping) else None
            if isinstance(terms, Sequence) and not isinstance(terms, (str, bytes)):
                for term in terms:
                    if not isinstance(term, Mapping):
                        continue
                    for expr in term.get("matchExpressions") or []:
                        if (isinstance(expr, Mapping)
                                and expr.get("key") == "kubernetes.io/hostname"
                                and isinstance(expr.get("values"), Sequence)
                                and not isinstance(expr.get("values"), (str, bytes))):
                            names.extend(str(v) for v in expr["values"])
        return cls(
            name=str(_meta(obj).get("name", "")),
            phase=str(status.get("phase", "")),
            storage_class=str(spec.get("storageClassName", "")),
            reclaim_policy=str(spec.get("persistentVolumeReclaimPolicy", "")),
            capacity=parse_memory_quantity(
                (status.get("capacity") or {}).get("storage")
                if isinstance(status.get("capacity"), Mapping) else None),
            node_names=tuple(dict.fromkeys(n for n in names if n)),
        )


@dataclass(frozen=True)
class StorageClassInfo:
    """K22 的 ``no-provisioner`` 判定字段**只在这个对象上**（PV 里只有名字字符串）。"""

    name: str
    provisioner: str

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "StorageClassInfo":
        return cls(name=str(_meta(obj).get("name", "")), provisioner=str(obj.get("provisioner", "")))


@dataclass(frozen=True)
class IngressInfo:
    """K19c 唯一判级例外的输入：Ingress 条数 > 0 时其 backend 指向的 Service 名集合。

    只留后端服务名（同命名空间内匹配），**不留 host/path/TLS**——首期判据只有
    "配了入口却没后端"这一条，TLS/到期/路由有效性是后期（产品 K19c 行）。
    """

    namespace: str
    name: str
    backend_services: tuple[str, ...] = ()

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "IngressInfo":
        meta = _meta(obj)
        spec = _spec(obj)
        names: list[str] = []

        def _collect(service_ref: Any) -> None:
            if isinstance(service_ref, Mapping) and service_ref.get("name"):
                names.append(str(service_ref["name"]))

        default_backend = spec.get("defaultBackend")
        if isinstance(default_backend, Mapping):
            _collect(default_backend.get("service"))
        for rule in spec.get("rules") or []:
            if not isinstance(rule, Mapping):
                continue
            http = rule.get("http")
            if not isinstance(http, Mapping):
                continue
            for path in http.get("paths") or []:
                if not isinstance(path, Mapping):
                    continue
                backend = path.get("backend")
                if isinstance(backend, Mapping):
                    _collect(backend.get("service"))
        return cls(
            namespace=str(meta.get("namespace", "")),
            name=str(meta.get("name", "")),
            backend_services=tuple(dict.fromkeys(names)),
        )


@dataclass(frozen=True)
class LightObjectInfo:
    """治理类清单对象（quota/limitrange/hpa/pdb/job/cronjob）的**最小形态**：只留标识。

    K25/K28 只判"该范围内有没有"——spec 细节（配额硬顶、PDB 布尔、job 完成状态）
    一个都不进内存（解析即脱敏的同一纪律）。名字带命名空间是因为归属由它派生，
    集群级对象（如 PV 形态的资源）ns 为空串。
    """

    namespace: str
    name: str

    @classmethod
    def from_api(cls, obj: Mapping[str, Any]) -> "LightObjectInfo":
        meta = _meta(obj)
        return cls(namespace=str(meta.get("namespace", "")),
                   name=str(meta.get("name", "")))


def resource_names(items: Any) -> tuple[str, ...]:
    """清单里全部对象名，用于「0 个 vs 取不到」的区分（§3.4：200 空集合是**事实 0 个**）。"""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return ()
    out = []
    for item in items:
        if isinstance(item, Mapping):
            name = _meta(item).get("name")
            if name:
                out.append(str(name))
    return tuple(out)
