# iims_server/collector/k8s_snapshot.py
"""T1 清单快照：一次拉取、多判据共用、**唯一拼路径处**（设计 §3.4）。

本模块是 K8s 侧 URL 常量的**唯一宿主**——判定层、DAO、路由都不许再拼路径；
`tests/test_k8s_client_readonly.py` 全仓扫 `/apis/` 字面量，出现第二处即红。

三条契约要点：

1. **A15 能力探测先行**（与"删 endpoints 回退"是因果条款）：`probe_capabilities()`
   按 8 组各打一次 `?limit=1`，**403=未授权 / 404=未注册 / 200=可读**（空集合也算
   可读）三态结论不同；探测形态**一律 GET**——绝不借道 authorization 自审子资源
   当机器判据（那是写形态，破 A1 红线，D17 追加约束）；
   `endpointslices` 未放行时快照只记 `gaps["endpointslices"]`，
   判定层 K17/K18 **不输出结论**，绝不回退成"0 后端判 F"。
2. **空集合与取不到在数据结构上不同**（F14/抑制规则 8）：200 空 → 正常入元组
   （事实"0 个"）；4xx/5xx/超时/分页不齐 → `gaps[资源] = 中文原因`。两者不许互冒充，
   且**凡没取到的资源必有 gaps 条目**——空元组永远只代表"现网真的 0 个"。
3. **单向降级 + 认证失败上限**：单资源失败只进 gaps；连续两次 401/403 说明 token
   中途失效（§3.2），置 `credential_invalid` 标志后**不再发起任何请求**，未取资源
   全部记 gaps——一次配错绝不放大成逐对象几十条（判定层对标志早退，双保险）。

**为什么集群级 list、不按命名空间扇出**：K4 判级口径是"节点全量 Pod"，本就需集群级
list；扇出到 14 个命名空间会把 20 次变 200 次并破坏"同一快照"语义。endpointslices
例外按设计表走**命名空间 + labelSelector**（DevOps verbatim 实测形态），只对
"入口清单 ∪ Ingress 后端"逐服务取**全部分片**——10a 的聚合契约由采集层凑齐。

**首期拉取集**：判定层现在消费的全部资源（apps 三形态、ingresses、L4 治理七组
`LIGHT_GROUPS`——消费者唯一是 `k8s_verdict._governance`，只统计不判级；
ingressclasses 供 K19c 现况行）；`storageclasses` 仍**只登记路径 + 能力探测**，
没有消费者就不取——没有消费者的取数就是无主数据（§11-N11 双向约束：这既不
成为提前取数的理由，也不成为删项的理由）。
"""

from __future__ import annotations

import time
from typing import Any, Iterable, Mapping

from . import k8s_client as client_mod
from .k8s_client import K8sApiAbsentError, K8sClient, K8sCredentialError, K8sUnreachableError
from ..k8s_models import (
    EndpointSliceInfo,
    EventInfo,
    IngressInfo,
    LightObjectInfo,
    NamespaceInfo,
    NodeInfo,
    PodInfo,
    PvInfo,
    PvcInfo,
    ServiceInfo,
    WorkloadInfo,
)
from ..k8s_verdict import K8sRaw, split_entry_ident

__all__ = [
    "CORE_LIST_RESOURCES",
    "GROUPED_LIST_PATHS",
    "WORKLOAD_KINDS",
    "ENDPOINTSILICE_NS_PATH",
    "SERVICE_NAME_LABEL",
    "VERSION_PROBE_PATHS",
    "LIVENESS_PROBE_PATH",
    "CAPABILITY_PROBES",
    "probe_version",
    "probe_capabilities",
    "build_snapshot",
]

#: core 组清单（`/api/v1/<资源>`）。events **只走 core**（草案 v2 已删 events.k8s.io）。
CORE_LIST_RESOURCES: tuple[str, ...] = (
    "nodes", "pods", "namespaces", "services", "events",
    "persistentvolumes", "persistentvolumeclaims",
)

#: 非 core 组清单路径（组/版本被 F13/F15 实测钉死，无 v1beta 分支；
#: `policy/v1beta1` 实测 404 不写兼容分支，`autoscaling/v2beta2` 虽通但禁用）。
#: 前四项有首期消费者；其余为 S2 展示项预登记（探测表已覆盖同组）。
GROUPED_LIST_PATHS: dict[str, str] = {
    "deployments": "/apis/apps/v1/deployments",
    "statefulsets": "/apis/apps/v1/statefulsets",
    "daemonsets": "/apis/apps/v1/daemonsets",
    "ingresses": "/apis/networking.k8s.io/v1/ingresses",
    "jobs": "/apis/batch/v1/jobs",
    "cronjobs": "/apis/batch/v1/cronjobs",
    "ingressclasses": "/apis/networking.k8s.io/v1/ingressclasses",
    "storageclasses": "/apis/storage.k8s.io/v1/storageclasses",
    "poddisruptionbudgets": "/apis/policy/v1/poddisruptionbudgets",
    "horizontalpodautoscalers": "/apis/autoscaling/v2/horizontalpodautoscalers",
    "resourcequotas": "/api/v1/resourcequotas",
    "limitranges": "/api/v1/limitranges",
}

#: apps 三形态 → WorkloadInfo.kind（副本语义差异在解析层抹平）。
WORKLOAD_KINDS: dict[str, str] = {
    "deployments": "Deployment",
    "statefulsets": "StatefulSet",
    "daemonsets": "DaemonSet",
}

#: L4 治理汇总三项（K25/K28 汇总提示 + K27 数字）与 K26/K19c 现况行的清单组——
#: 消费方唯一在 `k8s_verdict._governance`（只统计不判级），解析形态统一走
#: `LightObjectInfo`（只留标识）。§11-N11 的 7 条路径全在这里，`storageclasses`
#: 仍只登记 + 探测（K22 的消费者是 PV，不需要它）。
LIGHT_GROUPS: tuple[str, ...] = (
    "resourcequotas", "limitranges",
    "horizontalpodautoscalers", "poddisruptionbudgets",
    "jobs", "cronjobs", "ingressclasses",
)

#: EndpointSlice 按命名空间 + labelSelector 取该 Service 的**全部分片**（设计 §3.4 表）。
ENDPOINTSILICE_NS_PATH = "/apis/discovery.k8s.io/v1/namespaces/{ns}/endpointslices"
SERVICE_NAME_LABEL = "kubernetes.io/service-name"

#: K1 免认证版本探针：console 通道 `/kapis/version`；6443 回退 `/version`（F15）。
#: 通道形态由 base 的 scheme 判定（http=console NodePort，https=apiserver 直连）。
VERSION_PROBE_PATHS: dict[str, str] = {"console": "/kapis/version", "apiserver": "/version"}

#: K1 需认证存活探针（F15 实测 200；不用 nonResourceURLs）。
LIVENESS_PROBE_PATH = "/api/v1/nodes"

#: A15 逐 API 组探测点：组名 → 探测路径（每组一次 `?limit=1`）。core 组用 nodes，
#: discovery 组用**命名空间级**形态（default 必然存在；Role/ClusterRole 两种授权都放行）。
CAPABILITY_PROBES: dict[str, str] = {
    "core": "/api/v1/nodes",
    "apps": "/apis/apps/v1/deployments",
    "discovery": "/apis/discovery.k8s.io/v1/namespaces/default/endpointslices",
    "batch": "/apis/batch/v1/jobs",
    "networking": "/apis/networking.k8s.io/v1/ingresses",
    "storage": "/apis/storage.k8s.io/v1/storageclasses",
    "policy": "/apis/policy/v1/poddisruptionbudgets",
    "autoscaling": "/apis/autoscaling/v2/horizontalpodautoscalers",
}

#: 三态结论（K17 前置探测的机器可读形态；路由测试连通页按此渲染中文）。
CAP_READABLE, CAP_FORBIDDEN, CAP_ABSENT = "readable", "forbidden", "absent"


def probe_version(client: K8sClient) -> Mapping[str, Any]:
    """免认证版本探针——把"不可达"与"凭据失效"分开（§3.4 表）。"""
    return client.get(VERSION_PROBE_PATHS[client.channel], authenticated=False)


def probe_capabilities(client: K8sClient) -> dict[str, str]:
    """8 组逐一探测：403/404/200 三态结论**必须不同**（A15）。

    连接类失败不在这里消化——它属于 K1「不可达」，向上抛给编排层整轮判定；
    401 与 403 同归 `forbidden`（401 = token 失效，探测语境下与权限不足同处置，
    凭据上限由快照阶段把关）。
    """
    caps: dict[str, str] = {}
    for group, path in CAPABILITY_PROBES.items():
        try:
            client.get(path, limit=1)
            caps[group] = CAP_READABLE
        except K8sApiAbsentError:
            caps[group] = CAP_ABSENT
        except K8sCredentialError:
            caps[group] = CAP_FORBIDDEN
    return caps


def _discovery_gap(caps: Mapping[str, str] | None) -> str:
    """A15 结论 → endpointslices 的 gaps 原因（可读则空串）。"""
    if caps is None:
        return ""
    cap = caps.get("discovery", CAP_READABLE)
    if cap == CAP_FORBIDDEN:
        return "discovery.k8s.io/v1 未授权（403）：请核对 ClusterRole 是否含 endpointslices"
    if cap == CAP_ABSENT:
        return "discovery.k8s.io/v1 未注册（404）：集群版本过旧或 API 组未启用"
    return ""


def build_snapshot(
    client: K8sClient,
    *,
    cluster_id: str = "",
    entry_ids: Iterable[str] = (),
    caps: Mapping[str, str] | None = None,
    deadline_seconds: float | None = 60.0,
    clock=time.monotonic,
    page_limit: int = client_mod.LIST_PAGE_LIMIT,
    max_pages: int = 4,
) -> K8sRaw:
    """拉一轮 T1 清单 → `K8sRaw`（判定层的唯一输入，零判级语义）。

    Args:
        entry_ids: 入口清单三段式标识（`工作空间/命名空间/名称`）——格式解析复用
            判定层唯一实现 `split_entry_ident`，这里**不再写第二份**。
        caps: A15 探测结论；给了就先筛（discovery 组未放行直接记 gaps，
            一个切片请求都不发）。

    gaps 的资源键与 `K8sRaw` 字段/extras 键同名（"endpointslices" 是判定层
    §4.4 钉死的探测结论键）。
    """
    gaps: dict[str, str] = {}
    flags: set[str] = set()
    start = clock()
    cred_streak = 0

    def expired() -> bool:
        return deadline_seconds is not None and (clock() - start) >= deadline_seconds

    def take(path: str, *, key: str, **params: Any) -> list[dict] | None:
        """分页拉一个 list 资源；任何没取齐的形态都留 gaps 痕迹，返回 None。"""
        nonlocal cred_streak
        if "credential_invalid" in flags:
            gaps.setdefault(key, "认证失败上限已达，本轮未发起请求（整轮按凭据结论处理）")
            return None
        if expired():
            gaps.setdefault(key, f"超过单轮时限 {deadline_seconds:.0f} s，本轮不完整（A10）")
            return None
        items: list[dict] = []
        token: str | None = None
        for _page in range(max_pages):
            query = dict(params, limit=page_limit)
            if token:
                query["continue"] = token
            try:
                payload = client.get(path, **query)
            except K8sApiAbsentError as exc:
                gaps.setdefault(key, f"API 未注册（{exc}）")
                return None
            except K8sCredentialError as exc:
                cred_streak += 1
                gaps.setdefault(key, f"未授权（{exc}）")
                if cred_streak >= 2:                      # §3.2 认证失败上限
                    flags.add("credential_invalid")
                return None
            except K8sUnreachableError as exc:
                gaps.setdefault(key, str(exc))
                return None
            cred_streak = 0                                   # 任一成功即回零
            if not isinstance(payload, Mapping):
                gaps.setdefault(key, "响应不是 JSON 对象（形态异常）")
                return None
            rows = payload.get("items")
            if not isinstance(rows, list):
                gaps.setdefault(key, "响应缺少 items 列表（形态异常）")
                return None
            items.extend(r for r in rows if isinstance(r, dict))
            meta = payload.get("metadata")
            token = meta.get("continue") if isinstance(meta, Mapping) else None
            if not token:
                return items
        gaps.setdefault(key, f"分页超过 {max_pages} 页未取齐，本轮不完整")
        return None

    def fetch_core(resource: str, **params: Any) -> list[dict] | None:
        return take(f"/api/v1/{resource}", key=resource, **params)

    def fetch_group(key: str) -> list[dict] | None:
        return take(GROUPED_LIST_PATHS[key], key=key)

    # ---- 1) core 组：nodes/pods/namespaces/services/events/pv/pvc --------------
    rows = fetch_core("nodes")
    nodes = () if rows is None else tuple(NodeInfo.from_api(r) for r in rows)
    rows = fetch_core("pods")
    pods = () if rows is None else tuple(PodInfo.from_api(r) for r in rows)
    rows = fetch_core("namespaces")
    namespaces = () if rows is None else tuple(NamespaceInfo.from_api(r) for r in rows)
    rows = fetch_core("services")
    services = () if rows is None else tuple(ServiceInfo.from_api(r) for r in rows)
    # events 只按 fieldSelector=type=Warning 拉；窗口增量在判定层过滤（§3.4）
    rows = fetch_core("events", fieldSelector="type=Warning")
    events = () if rows is None else tuple(EventInfo.from_api(r) for r in rows)
    rows = fetch_core("persistentvolumes")
    pvs = () if rows is None else tuple(PvInfo.from_api(r) for r in rows)
    rows = fetch_core("persistentvolumeclaims")
    pvcs = () if rows is None else tuple(PvcInfo.from_api(r) for r in rows)

    # ---- 2) apps 三形态 + ingresses（路径全部取自 GROUPED_LIST_PATHS 常量表）----
    workloads: list[WorkloadInfo] = []
    for key, kind in WORKLOAD_KINDS.items():
        rows = fetch_group(key)
        if rows is not None:
            workloads.extend(WorkloadInfo.from_api(kind, r) for r in rows)
    rows = fetch_group("ingresses")
    ingresses = () if rows is None else tuple(IngressInfo.from_api(r) for r in rows)

    # ---- 2b) L4 治理清单组（K25/K28 消费者 + K26 预登记；失败只记 gaps）--------
    extras: dict[str, tuple] = {"ingresses": ingresses}
    for key in LIGHT_GROUPS:
        rows = fetch_group(key)
        if rows is not None:
            extras[key] = tuple(LightObjectInfo.from_api(r) for r in rows)

    # ---- 3) endpointslices：A15 先行，未放行只记 gaps，绝不回退判 F ------------
    slices: list[EndpointSliceInfo] = []
    want = {(ns, name) for ns, name, _ws in (split_entry_ident(e) for e in entry_ids)}
    for ing in ingresses:
        want.update((ing.namespace, svc) for svc in ing.backend_services)
    discovery_gap = _discovery_gap(caps)
    if discovery_gap:
        gaps["endpointslices"] = discovery_gap
    else:
        for ns, svc in sorted(want):
            rows = take(
                ENDPOINTSILICE_NS_PATH.format(ns=ns),
                key="endpointslices",
                labelSelector=f"{SERVICE_NAME_LABEL}={svc}",
            )
            if rows is None:
                break          # gaps 已记（权限/超时/上限），不再逐服务放大
            slices.extend(EndpointSliceInfo.from_api(r) for r in rows)

    return K8sRaw(
        cluster_id=cluster_id,
        nodes=nodes, pods=pods, workloads=tuple(workloads), services=services,
        endpoint_slices=tuple(slices), events=events, pvs=pvs, pvcs=pvcs,
        namespaces=namespaces, extras=extras, gaps=gaps,
        flags=frozenset(flags), elapsed_ms=round((clock() - start) * 1000.0, 1),
    )
