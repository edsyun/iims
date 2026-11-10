# iims_server/k8s_collect.py
"""K8s 巡检采集的**编排层**（设计 §5，与 `flink_collect.py` 同构）。

形状与 Flink 五段里的编排段一致：collector 纯 HTTP、本模块管凭据装配与失败映射、
`k8s_verdict` 纯函数判级。**S1c 边界**：DAO（迁移 0023）与落库在 S2 接入——本模块
现在把 `K8sCollectOutcome(raw, check)` 备齐，S2 的 `dispatch(scope, conn, …)` 只做
"读表构造 spec + 落库"两件事，不再改本模块的失败语义。

三条硬约束在这一层的落点：

1. **失败映射表**（§5，逐类不同）：
   * 凭据装载失败（密文解不开/文件读不了）→ `ok=False + error`，**一个请求都不发**，
     绝不退化成匿名继续；
   * 集群/控制台不可达（版本探针连接失败）→ `cluster_unreachable` 标志整轮一次；
   * 免认证探针通、认证探针 401/403 → `credential_invalid`——**"可达性"与
     "凭据有效性"分开判**（抑制规则 7），文案互不冒充；
   * 单 API 组 403/404 → gaps，依赖它的判据项**不输出**，其余照常；
   * T2 代理不可用 → `gaps["prometheus"]`，K11 退兜底、K23 整项不输出；
   * 超时 → 停在本轮已完成部分（A10，**绝不拖垮整轮一键巡检**）。
2. **A15 逐 API 组能力探测先行**：每轮先 8 组 `?limit=1` 三态探测，
   discovery 组未放行时快照一个切片请求都不发、只记 gaps——K17/K18 因此
   "不输出结论"，**绝不回退成"0 后端判 F"**（与"删 endpoints"是因果条款）。
3. **凭据只从注入的 provider 拿**：S2 走 `k8s_cluster_credential` 密文解密、
   兜底走 `k8s_auth.load_token_file`——明文不进 argv、不进日志、不进报告，
   异常文案永不带 header 值（测试逐字段扫 token 残留）。

`K8S_COLLECT_LOCK` **刻意不与** `COLLECTION_LOCK` / `FLINK_COLLECT_LOCK` 共用
（Flink 同构理由：各写各的表，不该互相堵）；轮次路径阻塞获取，定时路径非阻塞、
抢不到跳过本轮（跳过本身不算失败，留给下一个 tick）。
"""

from __future__ import annotations

import logging
import threading
import time
import dataclasses
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

from .collector import k8s_prom as prom_mod
from .collector import k8s_snapshot as snapshot_mod
from .collector.k8s_auth import K8sCredentialUnavailable
from .collector.k8s_client import (
    K8sApiAbsentError,
    K8sClient,
    K8sCredentialError,
    K8sUnreachableError,
)
from .k8s_verdict import K8sCheck, K8sRaw, K8sScopeConfig, numeric_metrics, verdict

__all__ = [
    "K8S_COLLECT_LOCK",
    "K8sClusterSpec",
    "K8sCollectOutcome",
    "collect_cluster",
    "collect_all",
]

logger = logging.getLogger(__name__)

#: K8s 采集串行锁（获取/跳过语义与 FLINK_COLLECT_LOCK 同构，见模块 docstring）。
K8S_COLLECT_LOCK = threading.Lock()


@dataclass(frozen=True)
class K8sClusterSpec:
    """一轮采集所需的全部配置事实（S2 起由 `dao/k8s_clusters` 按列读出，字段一一对应）。

    `monitoring_*` 三列是**明文路由事实不是秘密**（§3.3）；token 永远不在本结构里，
    只经 `provider` 注入。
    """

    cluster_id: str
    name: str
    base_url: str
    scope: K8sScopeConfig
    ca_path: str | None = None
    auth_mode: str = "static_token"
    monitoring_namespace: str = "kubesphere-monitoring-system"
    prometheus_service: str = "prometheus-k8s"
    prometheus_port: int = 9090
    deadline_seconds: float | None = 60.0


@dataclass(frozen=True)
class K8sCollectOutcome:
    """一个集群这一轮采集的结果（形状对齐 `FlinkCollectOutcome`）。"""

    cluster_id: str
    cluster_name: str
    #: 至少拿到了 K8sRaw（部分成功也算 True——不可达也会产出带 fail 标志的 raw）。
    #: False 只属于"请求都没发出去"的凭据装载失败。
    ok: bool
    error: str | None = None
    raw: K8sRaw | None = None
    check: K8sCheck | None = None
    #: 本轮 T1/T2 拍平的裸指标（S2 落库车道直接用；定时车道只取它、不取 check）。
    metrics: dict[str, float] | None = None


def _flagged_raw(cluster_id: str, flag: str, reason: str, elapsed_ms: float) -> K8sRaw:
    """K1 两形态的极简 raw：只带标志与一条原因，判定层按标志早退（抑制规则 7）。"""
    return K8sRaw(
        cluster_id=cluster_id,
        gaps={"probe": reason},
        flags=frozenset({flag}),
        elapsed_ms=elapsed_ms,
    )


def collect_cluster(
    spec: K8sClusterSpec,
    *,
    provider: Any = None,
    now: datetime | None = None,
    prior: K8sCheck | None = None,
    snapshotter: Callable[..., K8sRaw] = snapshot_mod.build_snapshot,
    prom_round: Callable[..., tuple[dict, str]] = prom_mod.run_prom_round,
    clock: Callable[[], float] = time.monotonic,
    fail_keys: frozenset[str] | None = None,
) -> K8sCollectOutcome:
    """采一个集群的一轮快照 → raw + check（判定纯函数当场可算，落库归 S2）。

    Args:
        provider: 认证 provider（`authorization_header()` 回调）。None = 匿名——
            对只读 SA 的通道来说匿名即凭据缺失，**当场拒绝不发请求**。
        prior: 上一轮的 `K8sCheck`（状态类两轮链输入；S2 从 DAO 读）。
        snapshotter / prom_round / clock: 测试注入点（AGENTS.md §2 第 2 条：
            测试绝不连真实集群，这里连真实时钟都不必）。
    """
    start = clock()

    def outcome(**kw: Any) -> K8sCollectOutcome:
        kw.setdefault("cluster_id", spec.cluster_id)
        kw.setdefault("cluster_name", spec.name)
        return K8sCollectOutcome(**kw)

    if provider is None:
        return outcome(
            ok=False,
            error="未注入认证 provider：K8s 只读通道不允许匿名继续",
        )

    try:
        client = K8sClient(
            spec.base_url, provider=provider, ca_path=spec.ca_path,
        )
    except ValueError as exc:                      # base 归一化拒绝（scheme/userinfo）
        return outcome(ok=False, error=f"端点配置不合法：{exc}")

    # ---- 1) 免认证版本探针：先把"不可达"从所有结论里摘出去 --------------------
    try:
        snapshot_mod.probe_version(client)
    except K8sUnreachableError as exc:
        raw = _flagged_raw(spec.cluster_id, "cluster_unreachable", str(exc),
                           (clock() - start) * 1000.0)
        return outcome(ok=True, raw=raw, check=verdict(raw, cfg=spec.scope, prior=prior,
                                                       now=now, fail_keys=fail_keys))
    except K8sApiAbsentError as exc:
        # console 通道版本面都不在 = 通道形态错配，按不可达口径报（不冒充"可达但没版本"）。
        raw = _flagged_raw(spec.cluster_id, "cluster_unreachable",
                           f"版本探针未注册（{exc}）：检查端点是 console 还是 apiserver",
                           (clock() - start) * 1000.0)
        return outcome(ok=True, raw=raw, check=verdict(raw, cfg=spec.scope, prior=prior,
                                                       now=now, fail_keys=fail_keys))

    # ---- 2) 认证存活探针：可达性已过，401/403 只剩"凭据失效"一种解释 ----------
    try:
        client.get(snapshot_mod.LIVENESS_PROBE_PATH, limit=1)
    except K8sCredentialError as exc:
        raw = _flagged_raw(spec.cluster_id, "credential_invalid", str(exc),
                           (clock() - start) * 1000.0)
        return outcome(ok=True, raw=raw, check=verdict(raw, cfg=spec.scope, prior=prior,
                                                       now=now, fail_keys=fail_keys))
    except K8sUnreachableError as exc:
        raw = _flagged_raw(spec.cluster_id, "cluster_unreachable", str(exc),
                           (clock() - start) * 1000.0)
        return outcome(ok=True, raw=raw, check=verdict(raw, cfg=spec.scope, prior=prior,
                                                       now=now, fail_keys=fail_keys))

    # ---- 3) A15 逐 API 组三态探测先行（K17 的前置条件，不是并列项）------------
    try:
        caps = snapshot_mod.probe_capabilities(client)
    except K8sUnreachableError as exc:
        raw = _flagged_raw(spec.cluster_id, "cluster_unreachable",
                           f"能力探测阶段失联：{exc}", (clock() - start) * 1000.0)
        return outcome(ok=True, raw=raw, check=verdict(raw, cfg=spec.scope, prior=prior,
                                                       now=now, fail_keys=fail_keys))

    # ---- 4) T1 清单快照 --------------------------------------------------------
    try:
        raw = snapshotter(
            client,
            cluster_id=spec.cluster_id,
            entry_ids=tuple(spec.scope.entry_services),
            caps=caps,
            deadline_seconds=spec.deadline_seconds,
            clock=clock,
        )
    except K8sUnreachableError as exc:
        raw = _flagged_raw(spec.cluster_id, "cluster_unreachable",
                           f"快照阶段集群/控制台不可达：{exc}",
                           (clock() - start) * 1000.0)
    except K8sCredentialError as exc:
        raw = _flagged_raw(spec.cluster_id, "credential_invalid",
                           f"快照阶段凭据/权限异常：{exc}", (clock() - start) * 1000.0)

    # ---- 5) T2 代理一轮（3 条查询、同一时刻；凭据已挂就整段跳过不再锤）--------
    gaps = dict(raw.gaps)
    prom: dict[str, dict[str, float]] = {}
    if "credential_invalid" not in raw.flags:
        at = (now or datetime.now().astimezone()).timestamp()
        prom, gap_reason = prom_round(
            client,
            namespace=spec.monitoring_namespace,
            service=spec.prometheus_service,
            port=spec.prometheus_port,
            at=at,
        )
        if gap_reason:
            gaps["prometheus"] = gap_reason
    raw = dataclasses.replace(raw, prom=prom, gaps=gaps)

    check = verdict(raw, cfg=spec.scope, prior=prior, now=now, fail_keys=fail_keys)
    return outcome(ok=True, raw=raw, check=check, metrics=numeric_metrics(raw))


def collect_all(
    specs: Iterable[K8sClusterSpec],
    *,
    provider_for: Callable[[K8sClusterSpec], Any],
    blocking: bool = True,
    **kw: Any,
) -> list[K8sCollectOutcome]:
    """锁内逐集群采集（S2 的 dispatch 把"读表 + 落库"包在外面，本函数只管锁与熔断）。

    抢不到锁且 `blocking=False`（定时车道）→ 返回空列表跳过本轮；
    单集群编排异常 → `logger.exception` + error 结论，**不影响其它集群**（§5 表末行）。
    """
    if not blocking and not K8S_COLLECT_LOCK.acquire(blocking=False):
        logger.info("K8s 定时采集：上一轮仍在运行，本轮跳过")
        return []
    if blocking:
        K8S_COLLECT_LOCK.acquire()
    try:
        outcomes: list[K8sCollectOutcome] = []
        for spec in specs:
            try:
                outcomes.append(collect_cluster(spec, provider=provider_for(spec), **kw))
            except K8sCredentialUnavailable as exc:      # provider 构造失败：没发请求
                outcomes.append(K8sCollectOutcome(
                    cluster_id=spec.cluster_id, cluster_name=spec.name,
                    ok=False, error=str(exc),
                ))
            except Exception as exc:  # noqa: BLE001 —— 编排保险丝，单集群不拖垮别人
                logger.exception("集群 %s 采集编排失败", spec.name)
                outcomes.append(K8sCollectOutcome(
                    cluster_id=spec.cluster_id, cluster_name=spec.name,
                    ok=False, error=f"编排失败：{exc}",
                ))
        return outcomes
    finally:
        K8S_COLLECT_LOCK.release()
