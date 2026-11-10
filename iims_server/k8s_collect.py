# iims_server/k8s_collect.py
"""K8s 集群采集的**编排层**（唯一落库口）：

1. **凭据装载**：SA token 从 `k8s_cluster_credential` 解密（AAD 绑 cluster_id）——
   明文只作实参在本次调用内存活，**不进日志、不进报告、不进 argv**。凭据解不开
   绝不退化成"匿名继续"：直接返回带中文原因的失败 outcome（连接失败与凭据坏的
   处置完全不同，混在一起运维会查错方向）。
2. **跨轮派生**：PVC「连续多轮仍 Pending」需要上一轮观测（设计文档 §3 G4）。
   采集器只能看到本轮快照，所以升级成 ``fail`` 只发生在本层：上一轮同样 Pending
   的 PVC，这一轮把 warn finding 改写为 fail 并补处置建议。
3. **判级与落库**：``verdict()`` 判出 ok/fail 后写 `k8s_check`；``run_id`` 承重，
   **一期没有定时车道**（设计文档 §4 只要求轮次分区；分钟级实时告警属于外部
   Prometheus，§5 非目标）。

分层边界与 `flink_collect` 同构：collector 纯采集、dao 纯 SQL、本模块管凭据与落库、
`k8s_verdict` 纯函数。本模块**不许**引用 INTERNAL 哨兵（scope 由 executor 传入，
守卫 `tests/test_server_scope.py` 扫全部源码）。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime

from . import secretstore
from .collector.k8s_collector import check_cluster as _check_cluster
from .dao import k8s_clusters as k8s_dao
from .dao.scope import Scope
from .k8s_verdict import K8sCheck, K8sRaw, verdict as _verdict

__all__ = [
    "K8S_COLLECT_LOCK",
    "K8sCredentialUnavailable",
    "K8sCollectOutcome",
    "collect_cluster",
    "dispatch",
]

logger = logging.getLogger(__name__)

#: K8s 采集串行锁。**刻意不与** `host_collect.COLLECTION_LOCK` 共用：那张锁是
#: "SSH/主机表专用"（并发会灌重复 host_metrics 行）；K8s 写的是 `k8s_check`，
#: 没有那个唯一索引问题，不该被主机采集堵住，也不该堵住主机采集。
K8S_COLLECT_LOCK = threading.Lock()


class K8sCredentialUnavailable(Exception):
    """集群凭据缺失或不可用；``str(err)`` 是可直接展示的中文原因。"""


@dataclass(frozen=True)
class K8sCollectOutcome:
    """一个集群这一轮采集的结果。"""

    cluster_id: str
    cluster_name: str
    #: 至少拿到了 K8sRaw（集群不可达也会产出带 G1 fail 的 raw，同样算 True）。
    ok: bool
    #: ``'ok' | 'fail'``；凭据坏掉时为 ``None``（没走到判级）。
    verdict: str | None = None
    #: ``None`` = 全程无异常；非空 = 凭据层失败的中文原因（采集层失败在 raw.messages）。
    error: str | None = None
    raw: K8sRaw | None = None
    check: K8sCheck | None = None


# ---------------------------------------------------------------------------
# 凭据
# ---------------------------------------------------------------------------

def _sa_token(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
    master_key: bytes | None,
) -> str:
    """解密 SA token；没配或解不开都抛 `K8sCredentialUnavailable`（绝不匿名继续）。"""
    record = k8s_dao.get_credential(scope, conn, project_id, cluster_id)
    if record is None or not record.token_enc:
        raise K8sCredentialUnavailable(
            "未配置 SA Token：请用「更换 Token」录入只读 ServiceAccount 的令牌"
        )
    key = secretstore.load_master_key() if master_key is None else master_key
    ok, value = secretstore.decrypt_or_reason(
        record.token_enc, key, record_id=cluster_id, project_id=project_id
    )
    if not ok:
        raise K8sCredentialUnavailable(
            f"SA Token 不可用（集群 {cluster_id}）：{value}；请重新保存一次凭据"
        )
    return value or ""


# ---------------------------------------------------------------------------
# 跨轮派生：PVC 连续多轮 Pending → 升级为 fail
# ---------------------------------------------------------------------------

def _derive_cross_round(raw: K8sRaw, prior_state: dict) -> K8sRaw:
    """上一轮同样未 Bound 的 PVC，本轮把 warn 升级成 fail（设计文档 §3 G4）。

    只升级**同一对象**（机器键 ``pvc_pending:<ns>/<name>`` 相同），不做"同类数量
    增加"这类推断——那需要基线，一期不做（宁可少报一次，不造假红灯）。
    """
    previous = {
        str(key) for key in (prior_state or {}).get("pending_pvcs") or []
        if str(key)
    }
    if not previous:
        return raw
    findings: list[dict] = []
    upgraded: list[str] = []
    for finding in raw.findings:
        key = str(finding.get("key") or "")
        if (
            finding.get("severity") == "warn"
            and key.startswith("pvc_pending:")
            and key in previous
        ):
            upgraded.append(str(finding.get("text") or key))
            findings.append({
                **finding,
                "severity": "fail",
                "text": f"{finding.get('text') or key}（上一轮同样未 Bound，已持续多轮）",
            })
        else:
            findings.append(finding)
    if not upgraded:
        return raw
    messages = list(raw.messages) + [
        f"{len(upgraded)} 个 PVC 连续两轮未 Bound，本轮升级为异常（设计文档 §3 G4）"
    ]
    return replace(raw, findings=findings, messages=messages)


# ---------------------------------------------------------------------------
# 单集群采集 + 落库
# ---------------------------------------------------------------------------

def collect_cluster(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster,
    *,
    run_id: int,
    master_key: bytes | None = None,
    now: datetime | None = None,
    collector=None,
) -> K8sCollectOutcome:
    """采一个集群、判级并落 `k8s_check`；**调用方必须已持有 `K8S_COLLECT_LOCK`**。

    Args:
        run_id: 巡检轮次 id（承重，无默认——一期没有定时车道）。
        collector: 采集实现（默认 `collector.k8s_collector.check_cluster`；
            测试注入假采集器，绝不连真实集群）。
    """
    scope.require(project_id)
    try:
        token = _sa_token(scope, conn, project_id, cluster.id, master_key)
    except K8sCredentialUnavailable as exc:
        return K8sCollectOutcome(
            cluster_id=cluster.id, cluster_name=cluster.name, ok=False, error=str(exc),
        )

    implementation = collector or _check_cluster
    try:
        raw = implementation(cluster, token=token)
    except Exception as exc:  # noqa: BLE001 —— 采集器自己兜底大部分异常，这里是保险丝
        logger.exception("K8s 集群 %s 采集失败", cluster.name)
        return K8sCollectOutcome(
            cluster_id=cluster.id, cluster_name=cluster.name, ok=False,
            error=f"采集过程出错：{exc}",
        )

    prior_state = k8s_dao.latest_state(scope, conn, project_id, cluster.id)
    enriched = _derive_cross_round(raw, prior_state)
    check = _verdict(enriched)
    k8s_dao.insert_check(
        scope, conn, project_id, cluster.id, run_id=run_id, check=check, now=now,
    )
    return K8sCollectOutcome(
        cluster_id=cluster.id, cluster_name=cluster.name, ok=True,
        verdict=check.verdict, raw=enriched, check=check,
    )


# ---------------------------------------------------------------------------
# 分发入口（executor 的唯一调用点）
# ---------------------------------------------------------------------------

def dispatch(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    run_id: int,
    master_key: bytes | None = None,
    now: datetime | None = None,
    blocking: bool = True,
    collector=None,
) -> list[K8sCollectOutcome]:
    """采本项目**启用的**全部集群；抢不到锁时（``blocking=False``）返回空列表。

    与 `flink_collect.dispatch` 的唯一差别：**没有定时车道**（``run_id`` 必填），
    一期 K8s 只在巡检轮次采集（设计文档 §4）。
    """
    scope.require(project_id)
    if not blocking and not K8S_COLLECT_LOCK.acquire(blocking=False):
        logger.info("K8s 采集：上一轮仍在运行，本轮跳过（%s）", project_id)
        return []
    if blocking:
        K8S_COLLECT_LOCK.acquire()
    try:
        clusters = k8s_dao.list_clusters(scope, conn, project_id, only_enabled=True)
        if not clusters:
            return []
        outcomes: list[K8sCollectOutcome] = []
        for cluster in clusters:
            try:
                outcomes.append(
                    collect_cluster(
                        scope, conn, project_id, cluster, run_id=run_id,
                        master_key=master_key, now=now, collector=collector,
                    )
                )
            except Exception as exc:  # noqa: BLE001 —— 单集群失败不影响其它集群
                logger.exception("集群 %s 的采集编排失败", cluster.name)
                outcomes.append(
                    K8sCollectOutcome(
                        cluster_id=cluster.id, cluster_name=cluster.name, ok=False,
                        error=f"编排失败：{exc}",
                    )
                )
        return outcomes
    finally:
        K8S_COLLECT_LOCK.release()
