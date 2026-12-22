# iims_server/collector/k8s_prom.py
"""T2：apiserver **服务代理**查集群内 Prometheus（设计 §3.3，K11/K23 的唯一权威）。

四条形同虚设不得开口子的约束：

1. 路径固定 `/api/v1/namespaces/{ns}/services/http:{svc}:{port}/proxy/api/v1/query`
   （F15 实测 200 的形态），**只允许 GET + query 参数**；
2. `{ns}`/`{svc}` 不在注入的白名单里就**直接拒绝发起请求**——客户端内部第二道闸，
   把 RBAC 的宽口子在代码里收住（Q13② 原话落成代码约束）；
3. **不许按 label 自行搜索服务**——目标只有 `(namespace, service)` 点名一种来源；
4. 三条查询共用**同一个 `time=`**（本轮快照 UTC 时刻），避免 K11 与 K23 取自
   两个瞬间造成同一轮内部不自洽。

一轮调用数固定 **3**（重启窗口 / PVC used / PVC capacity），与对象数无关。
代理取不到 → 调用方记 `gaps["prometheus"]`：K11 退原生 lastState 兜底、
K23 整项不输出（A13③），**绝不把降级当正常、绝不填 0**。

代理目标三元组（namespace/service/port）是**项目级明文字段**不是密文（§3.3 四条
理由：路由事实、非秘密、多项目各指自己的监控栈、配错的后果是被 RBAC 403 而不是
扩大代理面）——白名单集合就由这三列构造，配置面与权限面同向。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from .k8s_client import K8sClient

__all__ = [
    "PROMQL_RESTARTS_24H",
    "PROMQL_PVC_USED",
    "PROMQL_PVC_CAPACITY",
    "PROM_PROXY_PATH",
    "K8sPromTargetRejected",
    "prom_query",
    "run_prom_round",
]

#: 固定 PromQL 模板（产品 §6 阈值数字锁的两个数据源 + 重启 24h 窗口增量）。
#: 名称按 DevOps 样本定稿：capacity 序列是 `kubelet_volume_stats_capacity_bytes`。
PROMQL_RESTARTS_24H = "increase(kube_pod_container_status_restarts_total[24h])"
PROMQL_PVC_USED = "kubelet_volume_stats_used_bytes"
PROMQL_PVC_CAPACITY = "kubelet_volume_stats_capacity_bytes"

#: F15 实测 200 的代理路径形态；`scheme` 前缀 `http:` 是 services/{scheme}:{name}:{port}
#: 代理语法的一部分（端口名或显式端口都走这一条）。
PROM_PROXY_PATH = "/api/v1/namespaces/{ns}/services/http:{svc}:{port}/proxy/api/v1/query"


class K8sPromTargetRejected(Exception):
    """代理目标不在白名单——**请求根本没有发出去**，第二道闸的拒绝也要可展示。"""


def _vector_idents(promql: str, metric: Mapping[str, Any]) -> str | None:
    """一条序列的标签集 → 判定层认得的对象标识。

    重启按**容器级** `ns/pod/container`（K11 阈值语义落在容器上）；
    PVC 两条按 `ns/pvc`（与判定层 `_pvc_key` 同形）。认不出必需标签的序列
    直接跳过——宁可少一个点，不猜标识。
    """
    ns = str(metric.get("namespace", ""))
    if "restarts" in promql:
        pod = str(metric.get("pod", ""))
        container = str(metric.get("container", ""))
        if ns and pod and container:
            return f"{ns}/{pod}/{container}"
        return None
    pvc = str(metric.get("persistentvolumeclaim", ""))
    if ns and pvc:
        return f"{ns}/{pvc}"
    return None


def _sample_value(pair: Any) -> float | None:
    """``[ts, "12.0"]`` → float；NaN/Inf/形态不对一律 None（拿不到 ≠ 0）。"""
    try:
        value = float(pair[1])
    except (TypeError, ValueError, IndexError):
        return None
    return value if math.isfinite(value) else None


def prom_query(
    client: K8sClient,
    *,
    allowed: frozenset[tuple[str, str]],
    namespace: str,
    service: str,
    port: int,
    promql: str,
    at: float,
) -> dict[str, float]:
    """一次白名单校验过的 T2 查询 → `{对象标识 → 值}`。

    `allowed` 由编排层用 `k8s_cluster` 三列构造；不在表内 → `K8sPromTargetRejected`，
    **在任何网络调用之前**抛出。
    """
    if (namespace, service) not in allowed:
        raise K8sPromTargetRejected(
            f"T2 代理目标 {namespace}/{service} 不在白名单：拒绝发起请求"
            "（代理只能指向配置的 Prometheus 服务，Q13②）"
        )
    path = PROM_PROXY_PATH.format(ns=namespace, svc=service, port=port)
    payload = client.get(path, query=promql, time=f"{at:.3f}")
    data = payload.get("data") if isinstance(payload, Mapping) else None
    result = data.get("result") if isinstance(data, Mapping) else None
    if not isinstance(result, list):
        raise ValueError("Prometheus 响应缺少 data.result 列表")
    out: dict[str, float] = {}
    for item in result:
        if not isinstance(item, Mapping):
            continue
        ident = _vector_idents(promql, item.get("metric") or {})
        value = _sample_value(item.get("value"))
        if ident and value is not None:
            out[ident] = value
    return out


def run_prom_round(
    client: K8sClient,
    *,
    namespace: str,
    service: str,
    port: int,
    at: float,
) -> tuple[dict[str, dict[str, float]], str]:
    """固定三条查询一轮跑完 → ``(raw.prom 内容, gaps 原因)``。

    白名单按 §3.3 由这三列构造（`(namespace, service)` 单元素集合）；任何一条
    失败**不中断其余两条**（单向降级），但整体失败原因只记第一条——判定层只查
    `gaps["prometheus"]` 一个键。全部失败也算这轮代理不可用。

    Returns:
        ``(prom, gap_reason)``：prom 的键为判定层钉死的三个指标名
        （k8s_container_restarts_24h / k8s_pvc_used_bytes / k8s_pvc_capacity_bytes）；
        **取不到的键直接缺席**，不填 0（A13③）。
    """
    allowed = frozenset({(namespace, service)})
    plan = (
        ("k8s_container_restarts_24h", PROMQL_RESTARTS_24H),
        ("k8s_pvc_used_bytes", PROMQL_PVC_USED),
        ("k8s_pvc_capacity_bytes", PROMQL_PVC_CAPACITY),
    )
    prom: dict[str, dict[str, float]] = {}
    gap_reason = ""
    for key, promql in plan:
        try:
            prom[key] = prom_query(
                client, allowed=allowed, namespace=namespace, service=service,
                port=port, promql=promql, at=at,
            )
        except Exception as exc:  # noqa: BLE001 —— 代理失败是"取不到"，不是崩溃
            if not gap_reason:
                gap_reason = f"T2 代理查询失败（{key}）：{exc}"
    return prom, gap_reason
