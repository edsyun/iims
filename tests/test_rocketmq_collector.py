# tests/test_rocketmq_collector.py
"""A 面采集器单测：假 K8s 客户端注入（AGENTS §2 第 2 条：绝不连真实集群）。

覆盖：R1 副本基线、R2 Pod 状态、R3 事件窗口、R4 动态分组（含同节点漂移）、
R5/R17/R18 基线计数、R6a 浅层 flag、R15b 宿主机口径、R20 探测，
以及「取不到 ≠ 0」与「核心资源读不到 = 不可达」两条硬口径。
"""

from __future__ import annotations

import pytest

from iims_server.collector.rocketmq_client import RocketMQUnreachableError
from iims_server.collector.rocketmq_collector import check_cluster


# ---------------------------------------------------------------------------
# 假 K8s JSON 素材
# ---------------------------------------------------------------------------

def _pod(name, node, *, ready=True, restarts=0.0, owner="rocketmq-nameserver"):
    return {
        "metadata": {"name": name, "ownerReferences": [{"kind": "StatefulSet", "name": owner}]},
        "spec": {"nodeName": node},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"restartCount": restarts}],
        },
    }


def _workload(name, *, kind="statefulset", replicas=3, ready=None, version="5.5.02",
              image="registry.example.com/apache/rocketmq:5.5.02", role=None):
    containers = [{
        "name": "main", "image": image,
        "env": ([{"name": "brokerRole", "value": role}] if role else []),
        "resources": {"requests": {"memory": "2Gi"}, "limits": {"memory": "16Gi"}},
        "livenessProbe": {"tcpSocket": {"port": 10911}},
        "readinessProbe": {"tcpSocket": {"port": 10911}},
        "lifecycle": {"preStop": {"exec": {"command": ["sh", "-c", "sleep 5; ./mqshutdown broker"]}}},
    }]
    return {
        "metadata": {"name": name, "labels": {"version": version}},
        "spec": {"replicas": replicas, "template": {"spec": {
            "containers": containers,
            "affinity": {"podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [{"weight": 5}],
            }},
            "nodeSelector": {"dfr.io/role": "middleware"},
            "volumes": ([{"name": "logs", "emptyDir": {}}] if "nameserver" in name else []),
        }}},
        "status": {"readyReplicas": replicas if ready is None else ready},
        "_kind": kind,
    }


def _wrap(kind, items):
    return {"kind": kind, "apiVersion": "v1", "items": items}


def _healthy_routes():
    sts = [
        _workload("rocketmq-nameserver", replicas=3),
        _workload("rocketmq-broker-master", replicas=3, role="ASYNC_MASTER"),
        _workload("rocketmq-broker-replica-id1", replicas=3, role="SLAVE"),
    ]
    dep = [
        _workload("rocketmq-proxy", kind="deployment", replicas=2),
        _workload("rocketmq-dashboard", kind="deployment", replicas=1),
    ]
    pods = [
        _pod("rocketmq-nameserver-0", "demo-08"),
        _pod("rocketmq-nameserver-1", "demo-09"),
        _pod("rocketmq-nameserver-2", "demo-10"),
        _pod("rocketmq-broker-master-0", "demo-09", owner="rocketmq-broker-master"),
        _pod("rocketmq-broker-master-1", "demo-08", owner="rocketmq-broker-master"),
        _pod("rocketmq-broker-master-2", "demo-10", owner="rocketmq-broker-master"),
        _pod("rocketmq-broker-replica-id1-0", "demo-08", owner="rocketmq-broker-replica-id1"),
        _pod("rocketmq-broker-replica-id1-1", "demo-10", owner="rocketmq-broker-replica-id1"),
        _pod("rocketmq-broker-replica-id1-2", "demo-09", owner="rocketmq-broker-replica-id1"),
        _pod("rocketmq-proxy-x", "demo-09", owner="rocketmq-proxy"),
        _pod("rocketmq-proxy-y", "demo-10", owner="rocketmq-proxy"),
        _pod("rocketmq-dashboard-0", "demo-10", owner="rocketmq-dashboard"),
    ]
    return {
        "/api/v1/namespaces/rocketmq/pods": _wrap("PodList", pods),
        "/apis/apps/v1/namespaces/rocketmq/statefulsets": _wrap("StatefulSetList", sts),
        "/apis/apps/v1/namespaces/rocketmq/deployments": _wrap("DeploymentList", dep),
        "/api/v1/namespaces/rocketmq/events": _wrap("EventList", []),
        "/api/v1/namespaces/rocketmq/resourcequotas": _wrap("ResourceQuotaList", []),
        "/api/v1/namespaces/rocketmq/configmaps": _wrap("ConfigMapList", [
            {"metadata": {"name": "rocketmq-dashboard-cm"},
             "data": {"users.properties": "admin=pass,1"}},
            {"metadata": {"name": "rocketmq-server-config"},
             "data": {"broker-base.conf": "fileReservedTime=48\ndeleteWhen=04"}},
        ]),
        "/api/v1/nodes": _wrap("NodeList", [
            {"metadata": {"name": f"demo-{n:02d}", "labels": {"dfr.io/role": "middleware"}}}
            for n in (8, 9, 10)
        ]),
    }


class FakeClient:
    """按 path 表应答的假客户端（与 test_flink_collector 的 FakeClient 同形态）。"""

    def __init__(self, routes, base=""):
        self._routes = routes
        self.base = base

    def get(self, path, **params):
        if path not in self._routes:
            raise RocketMQUnreachableError(f"{self.base}{path} 返回 HTTP 404")
        return self._routes[path]


def _cluster(pv_hosts=("demo-08", "demo-09", "demo-10")):
    """鸭子类型的假集群配置（只提供采集器用到的面）。"""
    pv_paths = [
        {"host": host, "path": f"/home/demo/rocketmq/local-pv-{i}", "fs": "dir"}
        for i, host in enumerate(pv_hosts, start=1)
    ]

    class _Cluster:
        id = "c1"
        name = "rocketmq-helm"
        ks_api_url = "http://ks.example:30880"
        dashboard_url = "http://192.0.2.113:31028"
        namespace = "rocketmq"
        expected_broker_groups = 3
        r20_business_impact = False

        def nodeport_list(self):
            return [
                "192.0.2.113:31028", "192.0.2.113:31871",
                "192.0.2.113:30945", "192.0.2.113:31337",
            ]

        def pv_host_list(self):
            return list(pv_hosts)

        def pv_path_rows(self):
            return list(pv_paths)

    return _Cluster()


def _run(routes=None, *, cluster=None, host_disk=None, tcp=None, http=None,
         now=lambda: 1.0):
    routes = routes if routes is not None else _healthy_routes()
    cluster = cluster or _cluster()
    return check_cluster(
        cluster,
        host_disk=host_disk,
        _client_factory=lambda base: FakeClient(routes, base),
        _tcp_probe=tcp or (lambda host, port: True),
        _http_probe=http or (lambda url: True),
        _now=now,
    )


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------


def test_healthy_cluster_replicas_and_groups():
    raw = _run()
    assert raw.numeric["workload_replica_total"] == 12.0
    assert raw.numeric["workload_replica_ready"] == 12.0
    assert raw.numeric["broker_group_total"] == 3.0
    assert raw.numeric["broker_group_incomplete_count"] == 0.0
    assert raw.numeric["ns_pod_ready_count"] == 3.0
    assert "副本基线" in raw.metrics
    assert raw.metrics["NS 一致性"] == "仅浅层（未做协议级）"
    assert "ns_shallow_only" in raw.flags  # R6a 永远浅层标注（误报抑制 10）


def test_same_node_drift_detected_dynamically():
    """R4 每轮现算：把 g1 的 master 与 replica 挪到同一节点 → same_node=1。"""
    routes = _healthy_routes()
    pods = routes["/api/v1/namespaces/rocketmq/pods"]["items"]
    pods[4] = _pod("rocketmq-broker-master-1", "demo-10", owner="rocketmq-broker-master")
    raw = _run(routes)
    assert raw.numeric["broker_group_same_node"] == 1.0


def test_replica_mismatch_and_pod_not_ready():
    routes = _healthy_routes()
    dep = routes["/apis/apps/v1/namespaces/rocketmq/deployments"]["items"]
    dep[0]["status"]["readyReplicas"] = 1  # proxy 2/1
    routes["/api/v1/namespaces/rocketmq/pods"]["items"][0]["status"]["conditions"] = [
        {"type": "Ready", "status": "False"}
    ]
    raw = _run(routes)
    assert raw.numeric["workload_replica_ready"] == 11.0
    assert raw.numeric["pod_not_ready"] == 1.0


def test_warning_events_within_one_hour():
    import time as time_mod
    from datetime import datetime, timedelta, timezone

    now = datetime.now(tz=timezone.utc)
    fresh = (now - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
    stale = (now - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    routes = _healthy_routes()
    routes["/api/v1/namespaces/rocketmq/events"] = _wrap("EventList", [
        {"type": "Warning", "lastTimestamp": fresh, "involvedObject": {"name": "proxy-a"},
         "reason": "Unhealthy"},
        {"type": "Warning", "lastTimestamp": stale, "involvedObject": {"name": "proxy-old"},
         "reason": "Unhealthy"},
        {"type": "Normal", "lastTimestamp": fresh, "involvedObject": {"name": "x"},
         "reason": "Pulled"},
    ])
    raw = _run(routes, now=time_mod.time)
    assert raw.numeric["warning_events_1h"] == 1.0
    assert any("proxy-a" in message for message in raw.messages)


def test_image_label_drift_and_invalid_role():
    routes = _healthy_routes()
    sts = routes["/apis/apps/v1/namespaces/rocketmq/statefulsets"]["items"]
    sts[1]["metadata"]["labels"]["version"] = "5.4.0"  # 镜像 5.5.02 → 漂移
    sts[2]["spec"]["template"]["spec"]["containers"][0]["env"] = [
        {"name": "brokerRole", "value": "slave"}  # 非法值（大小写敏感闭集）
    ]
    raw = _run(routes)
    assert raw.numeric["image_label_drift"] >= 1.0
    assert raw.numeric["broker_role_invalid"] == 1.0


def test_config_baseline_counts_present():
    raw = _run()
    # 现场基线：全部无 liveness（素材里故意有，所以为 0）——这里断言探针齐全时为 0
    assert raw.numeric["no_liveness_probe"] == 0.0
    # Burstable：request 2Gi != limit 16Gi → 全部 workload 命中
    assert raw.numeric["burstable_qos"] == 5.0
    # preStop 相对路径（./mqshutdown）→ 命中
    assert raw.numeric["prestop_relative_path"] == 5.0
    # Dashboard 口令明文在 ConfigMap
    assert raw.numeric["dashboard_password_plaintext"] == 1.0
    # ACL：broker-base.conf 无 aclEnable=true
    assert raw.numeric["acl_disabled"] == 1.0
    # 无配额
    assert raw.numeric["no_quota"] == 1.0
    # 软反亲和
    assert raw.numeric["soft_antiaffinity_baseline"] == 5.0


def test_node_label_missing_is_counted():
    routes = _healthy_routes()
    routes["/api/v1/nodes"]["items"][2]["metadata"]["labels"] = {}
    raw = _run(routes, host_disk={"demo-08": 30.0, "demo-09": 40.0, "demo-10": 50.0})
    assert raw.numeric["node_label_missing"] == 1.0
    assert raw.numeric["pv_partition_used_pct"] == 50.0


def test_no_readiness_probe_is_not_counted_as_tcp_only():
    """"无 readinessProbe"与"只探 TCP"是两种盲区，分开计数。

    此前 `not probe` 会被并进 tcp_readiness——对完全没探针的 workload 是事实性
    错报（无探针的盲区是"启动即 Ready"，不只是探测间隔）。
    """
    routes = _healthy_routes()
    sts = routes["/apis/apps/v1/namespaces/rocketmq/statefulsets"]["items"]
    deps = routes["/apis/apps/v1/namespaces/rocketmq/deployments"]["items"]
    del sts[0]["spec"]["template"]["spec"]["containers"][0]["readinessProbe"]  # 无探针
    deps[0]["spec"]["template"]["spec"]["containers"][0]["readinessProbe"] = {
        "httpGet": {"path": "/health", "port": 8081},
    }
    raw = _run(routes)
    assert raw.numeric["no_readiness_probe"] == 1.0
    # 其余 3 个仍是仅 TCP（默认素材），换 httpGet 的那个两种都不算
    assert raw.numeric["readiness_tcp_only"] == 3.0


def test_pv_partition_missing_host_is_not_zero():
    """取不到 ≠ 0：缺指标的主机进 missing 计数，绝不把水位当 0。"""
    raw = _run(host_disk={"demo-08": 30.0})
    assert raw.numeric["pv_partition_used_pct"] == 30.0
    assert raw.numeric["pv_partition_hosts_missing"] == 2.0


def test_r20_probes_count_unreachable():
    def tcp(host, port):
        return port != 30945  # 只有 30945 不通

    raw = _run(tcp=tcp)
    assert raw.numeric["nodeport_reachable_count"] == 3.0
    assert raw.numeric["nodeport_unreachable"] == 1.0
    assert "r20_business_impact" not in raw.numeric  # 默认 False 不落键
    assert raw.numeric["ns_vip_unreachable"] == 0.0  # 31871 通


def test_ns_vip_unreachable_and_dashboard_fail():
    raw = _run(
        tcp=lambda host, port: port not in (31871, 30945),
        http=lambda url: False,
    )
    assert raw.numeric["ns_vip_unreachable"] == 1.0
    assert raw.numeric["dashboard_http_fail"] == 1.0


def test_unreachable_core_resource_raises():
    """核心资源 404 = A 面不可达：直接抛（采集失败本身就是一个结论）。"""
    routes = _healthy_routes()
    routes.pop("/api/v1/namespaces/rocketmq/pods")
    with pytest.raises(RocketMQUnreachableError):
        _run(routes)


def test_optional_resources_degrade_with_message_not_zero():
    """可选资源（配额/CM/节点）读不到：单向降级记 message，绝不造 0 冒充健康。"""
    routes = _healthy_routes()
    for path in ("/api/v1/nodes", "/api/v1/namespaces/rocketmq/resourcequotas"):
        routes.pop(path)
    raw = _run(routes)
    assert any("节点列表读取失败" in m for m in raw.messages)
    assert any("ResourceQuota" in m for m in raw.messages)
    assert "node_label_missing" not in raw.numeric  # 读不到就不判（不造 0）


def test_heap_ratio_parsed_from_broker_env():
    routes = _healthy_routes()
    sts = routes["/apis/apps/v1/namespaces/rocketmq/statefulsets"]["items"]
    broker = sts[1]
    container = broker["spec"]["template"]["spec"]["containers"][0]
    container["env"].append({"name": "JAVA_OPT", "value": "-Xms2048M -Xmx2048M"})
    raw = _run(routes)
    assert raw.numeric["broker_heap_ratio"] == pytest.approx(2048 * 1024 ** 2 / (16 * 1024 ** 3), rel=1e-3)
