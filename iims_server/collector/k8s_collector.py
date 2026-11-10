# iims_server/collector/k8s_collector.py
"""K8s 集群的**纯采集层**：kube-apiserver 只读端点 → `k8s_verdict.K8sRaw`。

分层边界（与 `flink_collector` / `host_collect` 的分工一致）：

- 本模块**只采集**：不碰 SQLite、不解密凭据、不做结论升级（G5 强制 warn 在
  `k8s_verdict`，PVC 跨轮升级在 `k8s_collect`）。产出 `k8s_verdict.K8sRaw`，
  方向只能是 collector → verdict，绝不反过来 import。
- **测试不连真集群**：``_client`` 注入假客户端（AGENTS.md §2 第 2 条）；
  本模块只 import 标准库 + `requests`（经 `k8s_client`）。

**硬规则（设计文档 §3 / §7）**：

1. **只发 GET**：`K8sClient` 只暴露 ``get()``；端点全部是 list 类只读资源。
2. **limit 分页 + 总量上限**：每次请求带 ``limit``，按 ``metadata.continue``
   续翻，累计条数到 ``list_limit`` 即停——大集群上 ``list pods`` 全量拉取有
   性能风险，别把巡检做成压测（§7）。截断时在 messages 说明，绝不假装看全了。
3. **G1 失败短路**：``/version`` 都打不通时其余组**不发请求**（设计文档 §3
   「连不上时整组不发请求」），直接产出带 G1 fail 的 raw。
4. **G5 只发 warn**：事件/配额噪声大，一期只提示不判红（§3）；判定层还会再
   强制降级一次，但采集器自己就别发。
5. **聚合不罗列**：工作负载按对象聚合、同类 Pod 按原因聚合，findings 文本里
   只点前几个名字（行高有界），数量进 ``metrics``。
6. **命名空间范围**：``cluster.namespace_list()`` 非空时按命名空间逐个 list
   （收敛 ``list`` 规模的口径由配置决定，§5.1），空 = 全命名空间。
"""

from __future__ import annotations

import time
from typing import Any

from ..k8s_verdict import (
    BAD_WAIT_REASONS,
    INCOMPLETE_ACTION,
    K8sRaw,
    OOM_ACTION,
    POD_WAIT_ACTION,
)
from .k8s_client import K8sApiError, K8sClient

__all__ = [
    "check_cluster",
    "probe_connection",
    "DEFAULT_EVENT_WINDOW_MINUTES",
    "QUOTA_NEAR_RATIO",
]

#: G5 Warning 事件的回看口径说明用（一期不做时间窗过滤——events 的
#: lastTimestamp 语义随版本漂移，计数口径如实写「本轮拉到的 Warning 事件」）。
DEFAULT_EVENT_WINDOW_MINUTES = 30

#: 配额使用率逼近上限的告示线（只 warn，§3 G5）。
QUOTA_NEAR_RATIO = 0.9

#: 每类 findings 的条数上限（超出合并成一条计数说明，行高有界）。
_MAX_FINDINGS_PER_GROUP = 20

#: findings 文本里最多点名的对象数（其余用「等 N 个」收口）。
_MAX_NAMES_IN_TEXT = 5


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _item_list(payload: Any) -> list[dict]:
    """list 端点响应 → items（非预期形状返回空列表，不崩采集）。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return []
    return [item for item in payload["items"] if isinstance(item, dict)]


def _continue_token(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    return str((payload.get("metadata") or {}).get("continue") or "")


def _list_all(client, path: str, total_limit: int, notes: list[str]) -> list[dict]:
    """分页拉全一个 list 端点；累计到 ``total_limit`` 停并记一条截断说明。"""
    items: list[dict] = []
    params: dict[str, Any] = {"limit": min(500, total_limit)}
    while True:
        payload = client.get(path, **params)
        items.extend(_item_list(payload))
        token = _continue_token(payload)
        if not token or len(items) >= total_limit:
            if token:
                notes.append(
                    f"{path} 超过单轮采集上限 {total_limit} 条，本轮按已有数据判定"
                    "（如需看全请调大「单次 list 上限」）"
                )
            return items
        params["limit"] = min(500, total_limit - len(items))
        params["continue"] = token


def _scoped_paths(namespaces: list[str], cluster_path: str, ns_path_fmt: str) -> list[str]:
    """命名空间范围 → list 端点路径列表（空范围 = 全命名空间的单条路径）。"""
    if namespaces:
        return [ns_path_fmt.format(ns=ns) for ns in namespaces]
    return [cluster_path]


def _names(entries: list[str], limit: int = _MAX_NAMES_IN_TEXT) -> str:
    """对象名列表 → 「a、b、c 等 N 个」短文本（数量 > limit 时收口）。"""
    if len(entries) <= limit:
        return "、".join(entries)
    return "、".join(entries[:limit]) + f" 等 {len(entries)} 个"


def _add_finding(findings: list[dict], group: str, key: str, severity: str,
                 text: str, action: str = "") -> None:
    findings.append({
        "group": group, "key": key, "severity": severity, "text": text,
        "action": action,
    })


def _chunked_findings(entries: list[str], render, *, group: str, key: str,
                      severity: str, action: str, findings: list[dict]) -> None:
    """长列表按 ``_MAX_FINDINGS_PER_GROUP`` 切块生成 findings（数量截断不静默）。"""
    size = _MAX_FINDINGS_PER_GROUP
    for i in range(0, len(entries), size):
        _add_finding(findings, group, key, severity, render(entries[i:i + size]), action)


def _pod_ref(obj: dict) -> str:
    metadata = obj.get("metadata") or {}
    return f"{metadata.get('namespace') or ''}/{metadata.get('name') or ''}"


def _condition(node: dict, cond_type: str) -> dict:
    for cond in (node.get("status") or {}).get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == cond_type:
            return cond
    return {}


# ---------------------------------------------------------------------------
# 分组采集（每组一个函数；G1 失败时不再进入后续组）
# ---------------------------------------------------------------------------

def _collect_nodes(client, total_limit: int, findings: list[dict],
                   metrics: dict[str, str], notes: list[str]) -> None:
    """G2 节点：Ready / 三项 Pressure / unschedulable / kubelet 版本一致性。"""
    nodes = _list_all(client, "/api/v1/nodes", total_limit, notes)
    total = len(nodes)
    not_ready: list[str] = []
    pressured: list[str] = []
    unschedulable: list[str] = []
    kubelet_versions: set[str] = set()
    for node in nodes:
        name = str((node.get("metadata") or {}).get("name") or "?")
        if str(_condition(node, "Ready").get("status") or "") != "True":
            not_ready.append(name)
        for pressure in ("MemoryPressure", "DiskPressure", "PIDPressure"):
            if str(_condition(node, pressure).get("status") or "") == "True":
                pressured.append(f"{name}({pressure})")
        if bool((node.get("spec") or {}).get("unschedulable")):
            unschedulable.append(name)
        kubelet = str(((node.get("status") or {}).get("nodeInfo") or {}).get(
            "kubeletVersion") or "")
        if kubelet:
            kubelet_versions.add(kubelet)

    metrics["节点"] = f"{total - len(not_ready)}/{total} Ready"
    if not_ready:
        _add_finding(
            findings, "G2", "node_not_ready", "fail",
            f"{len(not_ready)} 个节点 NotReady：{_names(not_ready)}",
            "逐个 describe 看 Ready=False 的原因（kubelet 掉线 / 容器运行时异常），"
            "先恢复节点再关注其上工作负载的重新调度",
        )
    if pressured:
        _add_finding(
            findings, "G2", "node_pressure", "fail",
            f"{len(pressured)} 个节点处于压力状态：{_names(pressured)}",
            "MemoryPressure 查内存回收、DiskPressure 查 kubelet 根目录与镜像垃圾回收、"
            "PIDPressure 查进程数上限；压力解除前该节点会拒绝新 Pod",
        )
    if unschedulable:
        _add_finding(
            findings, "G2", "node_unschedulable", "fail",
            f"{len(unschedulable)} 个节点被标记不可调度：{_names(unschedulable)}",
            "确认是维护中的 cordon 还是被遗留；维护结束后记得 uncordon",
        )
    if len(kubelet_versions) > 1:
        _add_finding(
            findings, "G2", "kubelet_version_mixed", "fail",
            f"kubelet 版本不一致：{'、'.join(sorted(kubelet_versions))}",
            "升级要做完：按官方「先 kubelet 后控制面」的顺序补齐到同一版本",
        )


def _collect_workloads(client, namespaces: list[str], total_limit: int,
                       findings: list[dict], metrics: dict[str, str],
                       notes: list[str]) -> None:
    """G3 工作负载：副本不齐 + 异常等待原因 + OOMKilled。重启次数只记指标不判级。"""
    unready: list[str] = []
    bad_pods: dict[str, list[str]] = {reason: [] for reason in BAD_WAIT_REASONS}
    oom_pods: list[str] = []
    restart_peak = 0

    pod_paths = _scoped_paths(namespaces, "/api/v1/pods", "/api/v1/namespaces/{ns}/pods")
    for path in pod_paths:
        for pod in _list_all(client, path, total_limit, notes):
            ref = _pod_ref(pod)
            for status in (pod.get("status") or {}).get("containerStatuses") or []:
                if not isinstance(status, dict):
                    continue
                try:
                    restart_peak = max(restart_peak, int(status.get("restartCount") or 0))
                except (TypeError, ValueError):
                    pass
                waiting = (status.get("state") or {}).get("waiting") or {}
                reason = str(waiting.get("reason") or "")
                if reason in bad_pods and ref not in bad_pods[reason]:
                    bad_pods[reason].append(ref)
                last = (status.get("lastState") or {}).get("terminated") or {}
                if str(last.get("reason") or "") == "OOMKilled" and ref not in oom_pods:
                    oom_pods.append(ref)

    #: (核心路径, 命名空间路径模板, 对象类别名)。daemonset 的 desired 语义
    #: 是 numberDesiredNumberReady 配对，见下面取值。
    workload_kinds = (
        ("/apis/apps/v1/deployments", "/apis/apps/v1/namespaces/{ns}/deployments", "Deployment"),
        ("/apis/apps/v1/statefulsets", "/apis/apps/v1/namespaces/{ns}/statefulsets", "StatefulSet"),
        ("/apis/apps/v1/daemonsets", "/apis/apps/v1/namespaces/{ns}/daemonsets", "DaemonSet"),
    )
    for cluster_path, ns_fmt, kind_label in workload_kinds:
        for path in _scoped_paths(namespaces, cluster_path, ns_fmt):
            for item in _list_all(client, path, total_limit, notes):
                spec = item.get("spec") or {}
                status = item.get("status") or {}
                if kind_label == "DaemonSet":
                    desired = int(status.get("desiredNumberScheduled") or 0)
                    ready = int(status.get("numberReady") or 0)
                else:
                    desired = int(spec.get("replicas") or 0)
                    ready = int(status.get("readyReplicas") or 0)
                if desired <= 0:
                    continue  # 缩容到 0 是主动行为，不是故障
                if ready < desired:
                    unready.append(
                        f"{_pod_ref(item)}:{kind_label}({ready}/{desired})"
                    )

    bad_total = sum(len(v) for v in bad_pods.values()) + len(oom_pods)
    metrics["异常工作负载"] = str(len(unready))
    metrics["异常 Pod"] = str(bad_total)
    metrics["单容器最大重启"] = str(restart_peak) + (
        "（基线未建立，暂不判级）" if restart_peak else ""
    )
    notes.append(
        "容器重启次数只记录不判级：一期未建立跨轮基线（设计文档 §3 G3），"
        "连续几轮观察后再定阈值"
    )
    if unready:
        _chunked_findings(
            unready,
            lambda batch: f"{len(unready)} 个工作负载副本不齐：{_names(batch)}",
            group="G3", key="workload_unready", severity="fail",
            action=("describe 看缺的副本卡在哪：Pending 查调度与资源、"
                    "Running 未就绪查就绪探针；扩容前先确认节点余量"),
            findings=findings,
        )
    for reason, refs in bad_pods.items():
        if refs:
            _chunked_findings(
                refs,
                lambda batch, r=reason: f"{len(refs)} 个 Pod {r}：{_names(batch)}",
                group="G3", key=f"pod_{reason}", severity="fail",
                action=POD_WAIT_ACTION, findings=findings,
            )
    if oom_pods:
        _chunked_findings(
            oom_pods,
            lambda batch: f"{len(oom_pods)} 个 Pod 曾被 OOMKilled：{_names(batch)}",
            group="G3", key="pod_oomkilled", severity="fail",
            action=OOM_ACTION, findings=findings,
        )


def _collect_storage_services(client, namespaces: list[str], total_limit: int,
                              findings: list[dict], metrics: dict[str, str],
                              notes: list[str]) -> None:
    """G4 存储与服务：Pending PVC（跨轮升级在编排层）/ 有 selector 却无 Endpoint。"""
    pvc_paths = _scoped_paths(
        namespaces, "/api/v1/persistentvolumeclaims",
        "/api/v1/namespaces/{ns}/persistentvolumeclaims",
    )
    pending_pvcs: list[str] = []
    for path in pvc_paths:
        for pvc in _list_all(client, path, total_limit, notes):
            phase = str((pvc.get("status") or {}).get("phase") or "")
            if phase and phase != "Bound":
                pending_pvcs.append(_pod_ref(pvc))
    metrics["Pending PVC"] = str(len(pending_pvcs))
    # 每个 Pending PVC 一条 finding（键带对象名）：跨轮升级成 fail 需要机器键，
    # 文案做不到（见 `dao.k8s_clusters._state_of`）。数量通常很小，不用切块。
    for ref in pending_pvcs[:_MAX_FINDINGS_PER_GROUP]:
        _add_finding(
            findings, "G4", f"pvc_pending:{ref}", "warn",
            f"PVC {ref} 未 Bound",
            ("describe 看 Events：无匹配 StorageClass / PV 容量不足是常见原因；"
             "连续多轮仍 Pending 会升级为 fail"),
        )
    if len(pending_pvcs) > _MAX_FINDINGS_PER_GROUP:
        _add_finding(
            findings, "G4", "pvc_pending_overflow", "warn",
            f"另有 {len(pending_pvcs) - _MAX_FINDINGS_PER_GROUP} 个 PVC 未 Bound（未逐个列出）",
            "先按前几条排查共性原因（StorageClass / PV 余量）",
        )

    svc_paths = _scoped_paths(
        namespaces, "/api/v1/services", "/api/v1/namespaces/{ns}/services",
    )
    dead_services: list[str] = []
    dead_endpoints: list[str] = []
    for ns_path in svc_paths:
        ns = ns_path.split("/namespaces/")[1].split("/")[0] \
            if "/namespaces/" in ns_path else ""
        services = _list_all(client, ns_path, total_limit, notes)
        ep_path = (f"/api/v1/namespaces/{ns}/endpoints"
                   if ns else "/api/v1/endpoints")
        eps = {
            str((e.get("metadata") or {}).get("name") or ""): e
            for e in _list_all(client, ep_path, total_limit, notes)
        }
        for svc in services:
            metadata = svc.get("metadata") or {}
            name = str(metadata.get("name") or "?")
            if not (svc.get("spec") or {}).get("selector"):
                continue  # headless / 手工管 Endpoints 的服务不判
            subsets = (eps.get(name) or {}).get("subsets") or []
            if not any(isinstance(s, dict) and s.get("addresses") for s in subsets):
                dead_services.append(f"{ns}/{name}")
        for ep_name, ep in eps.items():
            subsets = ep.get("subsets") or []
            # 有 subsets（对象在）但没有任何就绪地址——与"根本没有 Endpoints 对象"互补
            if subsets and not any(
                isinstance(s, dict) and s.get("addresses") for s in subsets
            ):
                dead_endpoints.append(f"{ns}/{ep_name}")
    metrics["无 Endpoint 服务"] = str(len(dead_services))
    if dead_services:
        _chunked_findings(
            dead_services,
            lambda batch: f"{len(dead_services)} 个 Service 无可用 Endpoint：{_names(batch)}",
            group="G4", key="service_no_endpoint", severity="fail",
            action=("selector 与 Pod label 是否对得上、后端 Pod 是否全部未就绪；"
                    "流量正打在一个空服务上，访问必然失败"),
            findings=findings,
        )
    if dead_endpoints:
        _chunked_findings(
            dead_endpoints,
            lambda batch: f"{len(dead_endpoints)} 个 Endpoints 无就绪地址：{_names(batch)}",
            group="G4", key="endpoints_not_ready", severity="fail",
            action=("Endpoints 存在但 readyAddresses 为空：后端容器未通过就绪探针，"
                    "按 G3 的工作负载线索继续查"),
            findings=findings,
        )


def _collect_events_quotas(client, namespaces: list[str], total_limit: int,
                           findings: list[dict], metrics: dict[str, str],
                           notes: list[str]) -> None:
    """G5 事件与配额：**只发 warn**（§3：噪声最大，先观察一轮）。"""
    warning_events = 0
    reason_counts: dict[str, int] = {}
    for path in _scoped_paths(namespaces, "/api/v1/events", "/api/v1/namespaces/{ns}/events"):
        try:
            events = _list_all(client, path, total_limit, notes)
        except K8sApiError:  # noqa: PERF203 —— 事件取不到不影响其它组
            notes.append(f"Warning 事件采集失败（该路径 {path}）")
            continue
        for event in events:
            if str(event.get("type") or "") != "Warning":
                continue
            warning_events += 1
            reason = str(event.get("reason") or "Unknown")
            reason_counts[reason] = reason_counts.get(reason, 0) + 1
    metrics["Warning 事件"] = str(warning_events)
    if warning_events:
        top = sorted(reason_counts.items(), key=lambda kv: -kv[1])[:3]
        top_text = "、".join(f"{reason}×{count}" for reason, count in top)
        _add_finding(
            findings, "G5", "warning_events", "warn",
            f"本轮拉到 Warning 事件 {warning_events} 条（Top：{top_text}）；"
            "一期只提示不判红，连续多轮高位时再人工介入",
        )

    near: list[str] = []
    quota_paths = _scoped_paths(
        namespaces, "/api/v1/resourcequotas", "/api/v1/namespaces/{ns}/resourcequotas",
    )
    for path in quota_paths:
        for quota in _list_all(client, path, total_limit, notes):
            status = quota.get("status") or {}
            hard, used = status.get("hard") or {}, status.get("used") or {}
            for resource, cap in hard.items():
                cap_v = _qty(cap)
                used_v = _qty(used.get(resource))
                if cap_v and used_v is not None and used_v / cap_v >= QUOTA_NEAR_RATIO:
                    near.append(f"{_pod_ref(quota)}:{resource}({_short(used_v)}/{_short(cap_v)})")
    metrics["配额逼近上限"] = str(len(near))
    if near:
        _chunked_findings(
            near,
            lambda batch: f"{len(near)} 项配额使用率 ≥ 90%：{_names(batch)}",
            group="G5", key="quota_near_limit", severity="warn",
            action=("配额逼近上限后新 Pod 会被拒：评估是否扩配额或清理僵尸负载；"
                    "一期只提示不判红"),
            findings=findings,
        )


def _short(value: float) -> str:
    return f"{value:g}"


def _qty(value: Any) -> float | None:
    """K8s Quantity 宽松转 float（``100Mi`` / ``"2"`` / ``"80%"``）。

    后缀按 1024 进制处理 Ki/Mi/Gi/Ti、十进制 K/M/G/T；带 % 的按百分比数值；
    解析不了的形状返回 ``None``（不算 0——"取不到 ≠ 正常"）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("%"):
            return float(text[:-1])
        multipliers = {
            "Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40,
            "K": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9, "T": 10 ** 12,
        }
        for suffix, factor in multipliers.items():
            if text.endswith(suffix):
                return float(text[: -len(suffix)]) * factor
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def check_cluster(cluster, *, token: str, _client: K8sClient | None = None) -> K8sRaw:
    """采一个集群并产出 :class:`K8sRaw`（无结论；判定在 `k8s_verdict`）。

    Args:
        cluster: `dao.k8s_clusters.K8sCluster` 读模型（鸭子类型，测试可给假对象）；
            需要 ``id`` / ``api_server`` / ``ca_cert`` / ``timeout_seconds`` /
            ``list_limit`` / ``namespace_list()``。
        token: SA token 明文（只进请求头，绝不进日志 / 异常）。
        _client: 测试注入点（假客户端）；默认按集群配置构造 `K8sClient`。
    """
    started = time.monotonic()
    findings: list[dict] = []
    metrics: dict[str, str] = {}
    notes: list[str] = []
    namespaces = cluster.namespace_list()
    total_limit = max(1, int(getattr(cluster, "list_limit", 500) or 500))
    version = ""
    client = _client or K8sClient(
        cluster.api_server, token,
        ca_pem=getattr(cluster, "ca_cert", "") or "",
        timeout=float(getattr(cluster, "timeout_seconds", 10.0) or 10.0),
    )
    try:
        try:
            payload = client.get("/version")
            version = str(payload.get("gitVersion") or "") if isinstance(payload, dict) else ""
        except K8sApiError as exc:
            # G1 失败短路（设计文档 §3）：其余组不发请求
            _add_finding(
                findings, "G1", "cluster_unreachable", "fail",
                f"集群不可达：{exc}",
                "先按「测试连接」的失败文案处理连通性；连通后本轮其余分组才能采集",
            )
            metrics["K8s 版本"] = "-"
            return K8sRaw(
                cluster_id=cluster.id, version="", metrics=metrics,
                findings=findings, messages=notes,
                elapsed_ms=(time.monotonic() - started) * 1000,
            )
        if not version:
            notes.append("/version 返回里没有 gitVersion 字段，版本号显示为空")
        metrics["K8s 版本"] = version or "-"
        _collect_nodes(client, total_limit, findings, metrics, notes)
        _collect_workloads(client, namespaces, total_limit, findings, metrics, notes)
        _collect_storage_services(client, namespaces, total_limit, findings, metrics, notes)
        _collect_events_quotas(client, namespaces, total_limit, findings, metrics, notes)
    except K8sApiError as exc:
        # 分组中途挂掉（网络抖动 / 单组 403）：如实降级，绝不当成"该组健康"
        notes.append(f"部分分组未完成采集：{exc}")
        _add_finding(
            findings, "G1", "collection_incomplete", "fail",
            f"本轮采集不完整：{exc}", INCOMPLETE_ACTION,
        )
    finally:
        client.close()
    return K8sRaw(
        cluster_id=cluster.id, version=version, metrics=metrics,
        findings=findings, messages=notes,
        elapsed_ms=(time.monotonic() - started) * 1000,
    )


def probe_connection(cluster, *, token: str, _client: K8sClient | None = None) -> dict:
    """「测试连接」：只读打 ``/version`` + 一次带 limit 的 ``list nodes``（§5.1）。

    Returns:
        ``{"ok": bool, "version": str, "node_count": int, "elapsed_ms": float,
          "error": str}``——成功前「启用」不可用（门槛在路由层）；权限最小化的
        403 反向验证**不放进页面**，由平台方按设计文档 §2.1 自检执行。
    """
    started = time.monotonic()
    client = _client or K8sClient(
        cluster.api_server, token,
        ca_pem=getattr(cluster, "ca_cert", "") or "",
        timeout=float(getattr(cluster, "timeout_seconds", 10.0) or 10.0),
    )
    try:
        payload = client.get("/version")
        version = str(payload.get("gitVersion") or "") if isinstance(payload, dict) else ""
        nodes = client.get("/api/v1/nodes", **{"limit": 500})
        node_count = len(_item_list(nodes))
        return {
            "ok": True, "version": version, "node_count": node_count,
            "elapsed_ms": (time.monotonic() - started) * 1000, "error": "",
        }
    except K8sApiError as exc:
        return {
            "ok": False, "version": "", "node_count": 0,
            "elapsed_ms": (time.monotonic() - started) * 1000, "error": str(exc),
        }
    finally:
        client.close()
