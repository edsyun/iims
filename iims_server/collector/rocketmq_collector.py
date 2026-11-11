# iims_server/collector/rocketmq_collector.py
"""RocketMQ 集群 A 面（KubeSphere/k8s 只读 API + NodePort 探测）采集器。

产出 :class:`~iims_server.rocketmq_verdict.MqRaw`；判定全部在 `rocketmq_verdict`
（collector 不判级，只算数与摆事实）。注入点（AGENTS.md §2 第 2 条：测试绝不连真实
集群）：``_client_factory``（假 K8s 客户端）/ ``_tcp_probe`` / ``_http_probe``
（假探测）/ ``_now``（注入时钟）。

P0 判据覆盖（设计 §9：R1–R5、R6a、R15b、R17–R20）：

- **R1/R2**：workload ready vs desired、Pod Ready/restartCount（跨轮增量由编排层用
  prior.state 派生，采集器只报存量最大值）；
- **R3**：近 1h Warning 事件计数；
- **R4**：按 **Pod 名尾号**动态重算 `broker-g0/1/2` 分组配对与跨节点——**每轮现算，
  不缓存拓扑**（设计 J8/误报抑制 9）；
- **R5/R17/R18**：配置基线（探针缺失、软反亲和、配额、emptyDir、ACL、QoS、preStop、
  Dashboard 弱口令明文、镜像/label 漂移、brokerRole 合法性、堆/limit 比、
  nodeSelector 依赖的节点 label）——只报告不代改；
- **R6a**：浅层 NS 就绪（Pod Ready + VIP 探测），永远置 ``ns_shallow_only`` flag
  （协议级一致性是 P1 的 R6b，绝不冒充）；
- **R15b**：PV 底层分区水位走**宿主机 OS 指标**（目录型 PV 口径；挂载点级 df 等
  B2′ agent 指令段，P1）；
- **R19/R20**：车道健康位与四入口 NodePort 探测（P0 = TCP + Dashboard HTTP）。

「取不到 ≠ 0」：任何一项算不出来就不进 ``numeric``（缺 key 本身是信息），
核心资源（pods/workloads/events）读不到直接抛
`RocketMQUnreachableError`——**采集失败本身就是一个结论**（设计 §3 结论 2）。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..rocketmq_verdict import MqRaw
from .rocketmq_client import (
    KubeSphereClient,
    RocketMQUnreachableError,
    probe_dashboard_http,
    probe_nodeport_tcp,
)

__all__ = [
    "RocketMQCredentials",
    "check_cluster",
]

#: nodeSelector 依赖的节点 label（设计 R5：丢失直接 Pending，判红）。
_NODE_ROLE_LABEL = "dfr.io/role"
_NODE_ROLE_EXPECTED = "middleware"

#: NS NodePort（R6a 的「VIP 路由存在性」判据端口）。
NS_NODEPORT = 31871

#: brokerRole 的合法闭集（启动脚本 `init_broker_role` 只沿用这三个，其余静默回落
#: ASYNC_MASTER——设计 R17：写错的值会静默变主）。
_VALID_BROKER_ROLES = frozenset({"SLAVE", "SYNC_MASTER", "ASYNC_MASTER"})

_XMX_RE = re.compile(r"-Xmx(\d+)([MG])", re.IGNORECASE)
_MEM_RE = re.compile(r"^(\d+)(Mi|Gi|M|G)$")


@dataclass(frozen=True)
class RocketMQCredentials:
    """A 面凭据（解密后的明文只在本次调用内存活，不进日志/报告）。"""

    ks_token: str = ""


# ---------------------------------------------------------------------------
# K8s JSON 的小工具（全部容错：形状不对返回缺省，绝不抛）
# ---------------------------------------------------------------------------

def _items(payload: Any) -> list[dict]:
    if not isinstance(payload, dict):
        return []
    items = payload.get("items")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def _parse_k8s_time(text: Any) -> datetime | None:
    """RFC3339（``2026-11-09T13:24:07Z``）→ aware datetime；解析失败返回 None。

    带时区后缀解析**成功**但结果 naive 的字段（老版本/非标来源可能省略 Z）按 UTC
    兜底：`fromisoformat` 不报错但 naive 与 aware 比较 TypeError，沿 `collect_cluster`
    的 except 变成"整集群不可达"假红灯——比宽口径糟得多。
    """
    if not isinstance(text, str) or not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _pod_ready(pod: dict) -> bool:
    status = pod.get("status") or {}
    for condition in status.get("conditions") or []:
        if isinstance(condition, dict) and condition.get("type") == "Ready":
            return condition.get("status") == "True"
    return False


def _pod_restarts(pod: dict) -> float:
    status = pod.get("status") or {}
    total = 0.0
    for cs in status.get("containerStatuses") or []:
        if isinstance(cs, dict):
            try:
                total += float(cs.get("restartCount") or 0)
            except (TypeError, ValueError):
                continue
    return total


def _pod_node(pod: dict) -> str:
    return str((pod.get("spec") or {}).get("nodeName") or "")


def _owner_name(pod: dict) -> str:
    for owner in (pod.get("metadata") or {}).get("ownerReferences") or []:
        if isinstance(owner, dict) and owner.get("name"):
            return str(owner["name"])
    return ""


def _memory_bytes(text: Any) -> float | None:
    """``16Gi`` / ``2048Mi`` / ``600M`` / ``2G`` → 字节数；解析失败 None。"""
    match = _MEM_RE.match(str(text or ""))
    if not match:
        return None
    value, unit = match.group(1), match.group(2)
    mult = {"M": 1024 ** 2, "Mi": 1024 ** 2, "G": 1024 ** 3, "Gi": 1024 ** 3}[unit]
    return float(value) * mult


def _xmx_bytes(spec: dict) -> float | None:
    """从容器 command / args / env 里抠 ``-Xmx2048M`` → 字节数；抠不到 None。"""
    texts: list[str] = []
    for container in spec.get("containers") or []:
        if not isinstance(container, dict):
            continue
        texts.extend(str(piece) for piece in container.get("command") or [])
        texts.extend(str(piece) for piece in container.get("args") or [])
        for env in container.get("env") or []:
            if isinstance(env, dict):
                texts.append(str(env.get("value") or ""))
    for text in texts:
        match = _XMX_RE.search(text)
        if match:
            value, unit = match.group(1), match.group(2).upper()
            mult = 1024 ** 2 if unit == "M" else 1024 ** 3
            return float(value) * mult
    return None


def _env_value(spec: dict, name: str) -> str:
    """按名取容器 env（大小写不敏感）；取不到空串。"""
    for container in spec.get("containers") or []:
        if not isinstance(container, dict):
            continue
        for env in container.get("env") or []:
            if isinstance(env, dict) and str(env.get("name") or "").lower() == name.lower():
                return str(env.get("value") or "")
    return ""


# ---------------------------------------------------------------------------
# 采集主入口
# ---------------------------------------------------------------------------

def check_cluster(
    cluster,
    *,
    creds: RocketMQCredentials | None = None,
    host_disk: dict[str, float | None] | None = None,
    _client_factory: Callable[[str], Any] | None = None,
    _tcp_probe: Callable[[str, int], bool] | None = None,
    _http_probe: Callable[[str], bool] | None = None,
    _now: Callable[[], float] = time.time,
) -> MqRaw:
    """采一个 RocketMQ 集群（A 面），返回 ``rocketmq_verdict.MqRaw``。

    Args:
        cluster: `dao.rocketmq_clusters.RocketmqCluster`（鸭子类型：用到
            ``ks_api_url / namespace / dashboard_url / nodeport_list() /
            pv_path_rows() / pv_host_list() / expected_broker_groups /
            r20_business_impact``）。
        host_disk: ``{宿主机: 根分区使用率%}``（编排层从 `host_metrics` 取；缺的
            主机值为 ``None``）——R15b 的数据来源。
        _client_factory: ``base_url → 客户端``（默认 `KubeSphereClient`；测试注入假客户端）。
        _tcp_probe: ``(host, port) → bool``（默认 `probe_nodeport_tcp`）。
        _http_probe: ``url → bool``（默认 `probe_dashboard_http`）。
    """
    started = _now()
    creds = creds or RocketMQCredentials()
    tcp_probe = _tcp_probe or probe_nodeport_tcp
    http_probe = _http_probe or probe_dashboard_http

    numeric: dict[str, float] = {}
    metrics: dict[str, str] = {}
    messages: list[str] = []
    base = (getattr(cluster, "ks_api_url", "") or "").strip()
    ns = (getattr(cluster, "namespace", "") or "rocketmq").strip()
    if not base:
        raise RocketMQUnreachableError(
            "KubeSphere API 地址未配置（rocketmq_cluster.ks_api_url 为空）"
        )
    client_factory = _client_factory or (
        lambda url: KubeSphereClient(url, token=creds.ks_token)
    )
    client = client_factory(base)

    # ---- A 面：核心资源（读不到 = 集群不可达，直接抛） -----------------------
    pods = _items(client.get(f"/api/v1/namespaces/{ns}/pods"))
    statefulsets = _items(client.get(f"/apis/apps/v1/namespaces/{ns}/statefulsets"))
    deployments = _items(client.get(f"/apis/apps/v1/namespaces/{ns}/deployments"))
    events = _items(client.get(f"/api/v1/namespaces/{ns}/events"))

    # ---- A 面：可选资源（读不到单向降级：记 message，不造 0） ----------------
    quotas: list[dict] | None = None
    configmaps: list[dict] | None = None
    nodes: list[dict] | None = None
    try:
        quotas = _items(client.get(f"/api/v1/namespaces/{ns}/resourcequotas"))
    except RocketMQUnreachableError as exc:
        messages.append(f"ResourceQuota 读取失败，配额基线项跳过（{exc}）")
    try:
        configmaps = _items(client.get(f"/api/v1/namespaces/{ns}/configmaps"))
    except RocketMQUnreachableError as exc:
        messages.append(f"ConfigMap 读取失败，ACL / Dashboard 基线项跳过（{exc}）")
    try:
        nodes = _items(client.get("/api/v1/nodes"))
    except RocketMQUnreachableError as exc:
        messages.append(f"节点列表读取失败，nodeSelector label 校验跳过（{exc}）")

    now_dt = datetime.fromtimestamp(_now(), tz=timezone.utc)

    # ---- R1/R2：workload 副本基线 + Pod 状态 ---------------------------------
    workloads = _collect_workloads(statefulsets, deployments)
    replica_total = sum(item["desired"] for item in workloads)
    replica_ready = sum(item["ready"] for item in workloads)
    numeric["workload_replica_total"] = float(replica_total)
    numeric["workload_replica_ready"] = float(replica_ready)

    restarts_max = 0.0
    not_ready = 0
    for pod in pods:
        restarts_max = max(restarts_max, _pod_restarts(pod))
        if not _pod_ready(pod):
            not_ready += 1
    numeric["pod_not_ready"] = float(not_ready)
    numeric["pod_restarts_total_max"] = float(restarts_max)
    metrics["副本基线"] = f"{replica_ready:g}/{replica_total:g}"
    metrics["Pod 未就绪"] = f"{not_ready:g}"
    metrics["Pod 重启累计（最大）"] = f"{restarts_max:g}"

    # ---- R3：近 1h Warning 事件 ----------------------------------------------
    hour_ago = now_dt - timedelta(hours=1)
    recent = 0
    seen_events: list[str] = []
    for event in events:
        if str(event.get("type") or "") != "Warning":
            continue
        when = (
            _parse_k8s_time(event.get("lastTimestamp"))
            or _parse_k8s_time(event.get("firstTimestamp"))
            or _parse_k8s_time(event.get("eventTime"))
        )
        if when is None or when < hour_ago:
            continue
        recent += 1
        if len(seen_events) < 3:
            obj = (event.get("involvedObject") or {}).get("name", "?")
            seen_events.append(f"{obj}:{event.get('reason', '?')}")
    numeric["warning_events_1h"] = float(recent)
    metrics["Warning 事件（近 1h）"] = f"{recent:g}"
    if seen_events:
        messages.append("近期 Warning 事件：" + "、".join(seen_events))

    # ---- R4：按 Pod 名尾号动态重算 broker 分组（每轮现算，不缓存） -------------
    groups = _broker_groups_from_pods(pods)
    group_total = len(groups)
    incomplete = sum(
        1 for group in groups.values()
        if group.get("master") is None or group.get("slave") is None
    )
    same_node = sum(
        1 for group in groups.values()
        if group.get("master") is not None and group.get("slave") is not None
        and group["master"] == group["slave"]
    )
    numeric["broker_group_total"] = float(group_total)
    numeric["broker_group_incomplete_count"] = float(incomplete)
    numeric["broker_group_same_node"] = float(same_node)
    expected_groups = int(getattr(cluster, "expected_broker_groups", 0) or 0)
    if expected_groups > 0:
        numeric["expected_broker_groups"] = float(expected_groups)
    metrics["broker 分组"] = f"{group_total:g} 组 · 缺配对 {incomplete:g}"
    if same_node:
        metrics["同组主从同节点"] = f"{same_node:g} 组"

    # ---- R6a：NS 浅层就绪 ------------------------------------------------------
    ns_pods = [p for p in pods if "nameserver" in _owner_name(p).lower()]
    ns_ready = sum(1 for pod in ns_pods if _pod_ready(pod))
    numeric["ns_pod_total"] = float(len(ns_pods))
    numeric["ns_pod_ready_count"] = float(ns_ready)
    numeric["ns_pod_not_ready"] = float(len(ns_pods) - ns_ready)
    metrics["NS 就绪"] = f"{ns_ready:g}/{len(ns_pods):g}"
    metrics["NS 一致性"] = "仅浅层（未做协议级）"
    flags = {"ns_shallow_only"}

    # ---- R17/R18/R5：配置基线（只报告不代改） ---------------------------------
    baseline = _config_baseline(workloads, configmaps)
    numeric.update(baseline)
    if quotas is not None:
        numeric["no_quota"] = 0.0 if quotas else 1.0
    if baseline.get("broker_role_invalid"):
        metrics["brokerRole"] = f"非法 {baseline['broker_role_invalid']:g} 个"
    if baseline.get("image_label_drift"):
        metrics["镜像/label"] = f"漂移 {baseline['image_label_drift']:g} 个"
    if baseline.get("broker_heap_ratio") is not None:
        metrics["堆/limit 比"] = f"{baseline['broker_heap_ratio']:g}"
    for key, label in (
        ("no_liveness_probe", "无 livenessProbe"),
        ("no_readiness_probe", "无 readinessProbe"),
        ("readiness_tcp_only", "readiness 仅 TCP"),
        ("soft_antiaffinity_baseline", "软反亲和"),
        ("no_quota", "无配额"),
        ("ns_log_emptydir", "NS 日志 emptyDir"),
        ("acl_disabled", "ACL 未启用"),
        ("burstable_qos", "Burstable QoS"),
        ("prestop_relative_path", "preStop 相对路径"),
        ("dashboard_password_plaintext", "Dashboard 口令明文"),
        ("dashboard_securitycontext_empty", "Dashboard securityContext 空"),
    ):
        if baseline.get(key) or numeric.get(key) == 1.0:
            metrics[label] = "是（基线项）"

    # ---- R5：nodeSelector 依赖的节点 label ------------------------------------
    pv_hosts = _pv_hosts(cluster)
    pv_rows = _pv_rows(cluster)
    if nodes is not None:
        if pv_hosts:
            numeric["node_label_missing"] = float(_node_label_missing(nodes, pv_hosts))
        else:
            messages.append("未登记 pv_paths，nodeSelector 节点 label 校验跳过")

    # ---- R20：NodePort 入口探测（P0 = TCP + Dashboard HTTP） ------------------
    endpoints = _parse_nodeports(getattr(cluster, "nodeport_list", lambda: [])())
    probe_results = [(host, port, bool(tcp_probe(host, port))) for host, port in endpoints]
    reachable = sum(1 for _h, _p, ok in probe_results if ok)
    unreachable = len(probe_results) - reachable
    numeric["nodeport_reachable_count"] = float(reachable)
    numeric["nodeport_total"] = float(len(probe_results))
    numeric["nodeport_unreachable"] = float(unreachable)
    metrics["客户端入口"] = f"{reachable:g}/{len(probe_results):g} 端口"
    if int(bool(getattr(cluster, "r20_business_impact", False))):
        numeric["r20_business_impact"] = 1.0
    if not endpoints:
        messages.append("未登记 NodePort 端点，R20 入口探测跳过")

    dashboard_url = (getattr(cluster, "dashboard_url", "") or "").strip()
    if dashboard_url:
        dashboard_ok = bool(http_probe(dashboard_url))
        numeric["dashboard_http_fail"] = 0.0 if dashboard_ok else 1.0
        metrics["Dashboard"] = "可达" if dashboard_ok else "不可达"
    else:
        messages.append("未登记 dashboard_url，Dashboard HTTP 探测跳过")

    # NS VIP（31871）单独判定：R6a 的「路由存在性」判据（复用上面的探测结果）
    ns_vip_results = [ok for _h, port, ok in probe_results if port == NS_NODEPORT]
    if ns_vip_results:
        ns_vip_ok = all(ns_vip_results)
        numeric["ns_vip_unreachable"] = 0.0 if ns_vip_ok else 1.0
        metrics["NS VIP"] = "可达" if ns_vip_ok else "不可达"
    else:
        messages.append(
            f"端点清单里没有 {NS_NODEPORT}（NS VIP），R6a 的 VIP 判据未覆盖"
        )

    # ---- R15b：PV 底层分区（宿主机 OS 指标口径） ------------------------------
    disk = host_disk or {}
    pcts = [
        float(disk[host]) for host in pv_hosts
        if disk.get(host) is not None
    ]
    if pv_hosts:
        if pcts:
            numeric["pv_partition_used_pct"] = max(pcts)
            metrics["PV 底层分区"] = f"{max(pcts):g}%（宿主机口径）"
        numeric["pv_partition_hosts_missing"] = float(len(pv_hosts) - len(pcts))
        if len(pcts) < len(pv_hosts):
            messages.append(
                f"{len(pv_hosts) - len(pcts)} 台 PV 宿主机缺少 OS 指标，底层分区水位不完整"
            )
        fs_marks = {str(row.get("fs") or "") for row in pv_rows}
        if "fs" in fs_marks:
            messages.append(
                "存在独立文件系统 PV：挂载点级 df 由 B2′ agent 指令段提供（P1），"
                "当前按宿主机分区口径近似"
            )
        else:
            messages.append(
                "按目录型 PV 口径取宿主机根分区水位"
                "（独立 FS 判定见人工取证，设计 §5.1 第 4 步）"
            )
    else:
        messages.append("未登记 pv_paths，R15b 容量判据未覆盖")

    metrics["车道健康"] = "A ✓ · B1/B2′/B3′ 未启用"
    elapsed_ms = (_now() - started) * 1000.0
    return MqRaw(
        cluster_id=str(getattr(cluster, "id", "")),
        numeric=numeric,
        metrics=metrics,
        messages=messages,
        flags=frozenset(flags),
        elapsed_ms=elapsed_ms,
    )


# ---------------------------------------------------------------------------
# 结构化提取（从 JSON 到中间形态）
# ---------------------------------------------------------------------------

def _collect_workloads(statefulsets: list[dict], deployments: list[dict]) -> list[dict]:
    """STS + Deployment → 统一的 workload 中间形态（探针 / 反亲和 / 基线判定共用）。"""
    workloads: list[dict] = []
    for kind, items in (("statefulset", statefulsets), ("deployment", deployments)):
        for item in items:
            metadata = item.get("metadata") or {}
            spec = item.get("spec") or {}
            status = item.get("status") or {}
            template_spec = (spec.get("template") or {}).get("spec") or {}
            try:
                desired = float(
                    spec.get("replicas") if spec.get("replicas") is not None else 1
                )
            except (TypeError, ValueError):
                desired = 1.0
            ready = status.get("readyReplicas")
            try:
                ready_f = float(ready) if ready is not None else 0.0
            except (TypeError, ValueError):
                ready_f = 0.0
            workloads.append({
                "kind": kind,
                "name": str(metadata.get("name") or ""),
                "labels": metadata.get("labels") or {},
                "desired": desired,
                "ready": ready_f,
                "template_spec": template_spec,
            })
    return workloads


def _config_baseline(
    workloads: list[dict], configmaps: list[dict] | None
) -> dict[str, float]:
    """R5/R17/R18 基线计数。configmaps 为 ``None``（读取失败）时相关项不出 key。"""
    out: dict[str, float] = {}
    no_liveness = 0
    no_readiness = 0
    tcp_readiness = 0
    soft_antiaffinity = 0
    burstable = 0
    prestop_relative = 0
    role_invalid = 0
    drift = 0
    heap_ratio = 0.0
    for workload in workloads:
        spec = workload["template_spec"]
        containers = [c for c in spec.get("containers") or [] if isinstance(c, dict)]
        if not containers:
            continue
        if all(not container.get("livenessProbe") for container in containers):
            no_liveness += 1
        # 「无 readinessProbe」与「只探 TCP」是两种不同的盲区，分开计数（此前 `not probe`
        # 会被并进 tcp_readiness，对完全没探针的 workload 是事实性错报——无探针的
        # 盲区是"启动即 Ready"，不只是 60s 探测间隔）
        if all(not container.get("readinessProbe") for container in containers):
            no_readiness += 1
        elif any(
            probe.get("tcpSocket") is not None and not probe.get("httpGet")
            for probe in (c.get("readinessProbe") or {} for c in containers) if probe
        ):
            tcp_readiness += 1
        affinity = (spec.get("affinity") or {}).get("podAntiAffinity") or {}
        if affinity.get("preferredDuringSchedulingIgnoredDuringExecution") and not affinity.get(
            "requiredDuringSchedulingIgnoredDuringExecution"
        ):
            soft_antiaffinity += 1

        first = containers[0]
        requests = (first.get("resources") or {}).get("requests") or {}
        limits = (first.get("resources") or {}).get("limits") or {}
        if requests.get("memory") and limits.get("memory") and requests["memory"] != limits["memory"]:
            burstable += 1
        if workload["name"].lower().find("broker") >= 0:
            xmx = _xmx_bytes(spec)
            limit_bytes = _memory_bytes(limits.get("memory"))
            if xmx and limit_bytes:
                heap_ratio = max(heap_ratio, xmx / limit_bytes)
        lifecycle = (first.get("lifecycle") or {}).get("preStop") or {}
        command = " ".join(
            str(piece) for piece in (lifecycle.get("exec") or {}).get("command") or []
        )
        if _relative_mqshutdown(command):
            prestop_relative += 1

        env_role = _env_value(spec, "brokerRole").strip()
        if env_role and env_role not in _VALID_BROKER_ROLES:
            role_invalid += 1
        label_version = str((workload["labels"] or {}).get("version") or "")
        image = str(first.get("image") or "")
        image_tail = image.rsplit("/", 1)[-1]
        image_tag = image_tail.rsplit(":", 1)[-1] if ":" in image_tail else ""
        if label_version and image_tag and label_version != image_tag:
            drift += 1

    counts: dict[str, float] = {
        "no_liveness_probe": float(no_liveness),
        "no_readiness_probe": float(no_readiness),
        "readiness_tcp_only": float(tcp_readiness),
        "soft_antiaffinity_baseline": float(soft_antiaffinity),
        "burstable_qos": float(burstable),
        "prestop_relative_path": float(prestop_relative),
        "broker_role_invalid": float(role_invalid),
        "image_label_drift": float(drift),
    }
    if heap_ratio > 0:
        counts["broker_heap_ratio"] = round(heap_ratio, 4)

    dashboard_spec = _dashboard_template_spec(workloads)
    if dashboard_spec is not None and not (dashboard_spec.get("securityContext") or {}):
        counts["dashboard_securitycontext_empty"] = 1.0
    ns_spec = _workload_template_spec(workloads, "nameserver")
    if ns_spec is not None and any(
        isinstance(volume, dict) and volume.get("emptyDir") is not None
        for volume in ns_spec.get("volumes") or []
    ):
        counts["ns_log_emptydir"] = 1.0
    if configmaps is not None:
        acl_enabled = any(
            "aclEnable=true" in str(value)
            for cm in configmaps for value in (cm.get("data") or {}).values()
        )
        counts["acl_disabled"] = 0.0 if acl_enabled else 1.0
        counts["dashboard_password_plaintext"] = (
            1.0 if _dashboard_users_properties_plaintext(configmaps) else 0.0
        )
    return counts


def _dashboard_users_properties_plaintext(configmaps: list[dict]) -> bool:
    """Dashboard 的 users.properties 由 ConfigMap 以明文 data 提供（设计 R18）。"""
    for cm in configmaps:
        metadata = cm.get("metadata") or {}
        name = str(metadata.get("name") or "").lower()
        data = cm.get("data") or {}
        has_users = any("users.properties" in str(key) for key in data)
        if has_users and "dashboard" in name:
            return True
    return False


def _relative_mqshutdown(command: str) -> bool:
    """preStop 命令里 mqshutdown 是否按**相对路径**调用（`./mqshutdown` / 裸名字）。

    判定按 token 而不是子串：`./mqshutdown` 含 `/mqshutdown`，子串比对会把相对路径
    误判成绝对路径（实测踩到）。绝对路径以 ``/`` 开头（如
    ``/home/rocketmq/rocketmq/bin/mqshutdown``）；``./`` 开头与裸名字都算相对。
    """
    for token in command.split():
        if "mqshutdown" not in token:
            continue
        return not token.startswith("/")
    return False


def _dashboard_template_spec(workloads: list[dict]) -> dict | None:
    for workload in workloads:
        if "dashboard" in workload["name"].lower():
            return workload["template_spec"]
    return None


def _workload_template_spec(workloads: list[dict], needle: str) -> dict | None:
    for workload in workloads:
        if needle in workload["name"].lower():
            return workload["template_spec"]
    return None


def _broker_groups_from_pods(pods: list[dict]) -> dict[str, dict[str, str | None]]:
    """按 **Pod 名尾号**（`MY_POD_NAME##*-` 同款规则）动态重算 broker 分组。

    返回 ``{"0": {"master": 节点|None, "slave": 节点|None}}``——值存 **nodeName**，
    供同节点判定；Pod 重建/重调度每轮都重算，绝不缓存（设计 J8）。
    """
    groups: dict[str, dict[str, str | None]] = {}
    for pod in pods:
        owner = _owner_name(pod).lower()
        name = str((pod.get("metadata") or {}).get("name") or "")
        if "broker" not in owner or not name:
            continue
        suffix = name.rsplit("-", 1)[-1]
        if not suffix.isdigit():
            continue
        if "master" in owner:
            role = "master"
        elif "replica" in owner:
            role = "slave"
        else:
            continue
        group = groups.setdefault(suffix, {"master": None, "slave": None})
        group[role] = _pod_node(pod)
    return groups


def _pv_hosts(cluster) -> list[str]:
    getter = getattr(cluster, "pv_host_list", None)
    return [str(host) for host in (getter() if callable(getter) else [])]


def _pv_rows(cluster) -> list[dict]:
    getter = getattr(cluster, "pv_path_rows", None)
    rows = getter() if callable(getter) else []
    return [row for row in rows if isinstance(row, dict)]


def _parse_nodeports(endpoints: list[str]) -> list[tuple[str, int]]:
    """``host:port`` 列表 → (host, int(port))；解析不了的端点跳过（路由层已校验格式）。"""
    pairs: list[tuple[str, int]] = []
    for endpoint in endpoints:
        host, _, port_text = endpoint.rpartition(":")
        if not host or not port_text.isdigit():
            continue
        pairs.append((host, int(port_text)))
    return pairs


def _node_label_missing(nodes: list[dict], pv_hosts: list[str]) -> int:
    """统计 pv_hosts 里有多少台节点的 role label 不是预期值（节点找不到也算缺）。"""
    by_name: dict[str, dict] = {}
    for node in nodes:
        metadata = node.get("metadata") or {}
        name = str(metadata.get("name") or "")
        if name:
            by_name[name] = node
    missing = 0
    for host in pv_hosts:
        node = by_name.get(host)
        if node is None:
            # 宿主机登记名与节点名可能带域名/IP 差异：退化为包含匹配（唯一命中才认）
            candidates = [
                item for name, item in by_name.items()
                if host in name or name in host
            ]
            node = candidates[0] if len(candidates) == 1 else None
        labels = ((node.get("metadata") or {}).get("labels") or {}) if node else {}
        if str(labels.get(_NODE_ROLE_LABEL) or "") != _NODE_ROLE_EXPECTED:
            missing += 1
    return missing
