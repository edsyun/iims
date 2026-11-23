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

from typing import TYPE_CHECKING

import logging
import threading
import time
import dataclasses
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Iterable

from .collector import k8s_prom as prom_mod
from .collector import k8s_snapshot as snapshot_mod
from .collector.k8s_auth import (
    K8sCredentialUnavailable,
    K8sTokenProvider,
    load_token_file,
)
from .collector.k8s_client import (
    K8sApiAbsentError,
    K8sClient,
    K8sCredentialError,
    K8sUnreachableError,
)
from . import secretstore
from .dao.scope import Scope
from .k8s_verdict import K8sCheck, K8sRaw, K8sScopeConfig, numeric_metrics, verdict

if TYPE_CHECKING:
    import sqlite3  # noqa: TC002 —— 仅注解使用；编排层运行时禁 sqlite3（守卫 test_k8s_client_readonly）

__all__ = [
    "K8S_COLLECT_LOCK",
    "K8sClusterSpec",
    "K8sCollectOutcome",
    "collect_cluster",
    "collect_all",
    "dispatch",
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
    # 载荷保留给 K7 装配出口（版本探针载荷 → 报告行，设计稿附录 A）——此前的实现
    # 取后即弃，版本号从未进过报告。
    try:
        version_payload = dict(snapshot_mod.probe_version(client) or {})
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
    return outcome(ok=True, raw=raw, check=_with_version_row(check, version_payload, raw),
                   metrics=numeric_metrics(raw))


#: K7 版本行里 kubelet 去重版本的展示上限（`_GOVERN_LIST_CAP` 同思路：汇总不刷屏）
_VERSION_KUBELET_CAP = 5


def _with_version_row(check: K8sCheck, payload: dict, raw: K8sRaw) -> K8sCheck:
    """K7 装配出口（设计稿附录 A：**版本探针载荷 → 报告行**）。

    K7 在 `K_ITEM_PHASE` 归 `PHASE_S2` 的语义是"装配"不是"判级"：只把端点版本
    （``gitVersion``）与节点 kubelet 版本集合**摆进** ``check.metrics``（"组件版本"
    一行），不出任何 fail / 告警键。落库与重建都走 ``metrics_json``
    （`dao/k8s_clusters` 的 ``insert_check`` / ``_check_from_row``），"落盘那份"
    与"从 DB 重建那份"不分叉。拿不到的部分不写（AGENTS §4 第 3 条）；
    载荷与 kubelet 版本都缺 → 原样返回，不写空行。
    """
    parts: list[str] = []
    endpoint = str((payload or {}).get("gitVersion") or "").strip()
    if endpoint:
        parts.append(f"端点 {endpoint}")
    kubelets = sorted({
        node.kubelet_version for node in (raw.nodes or ())
        if getattr(node, "kubelet_version", "")
    })
    if kubelets:
        shown = "、".join(kubelets[:_VERSION_KUBELET_CAP])
        more = "…" if len(kubelets) > _VERSION_KUBELET_CAP else ""
        parts.append(f"kubelet {shown}{more}")
    if not parts:
        return check
    return dataclasses.replace(check, metrics={**check.metrics, "组件版本": "；".join(parts)})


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


# ---------------------------------------------------------------------------
# S2 落库编排：读表构造 spec + 落库（两车道的统一调用点，与 rocketmq_collect.dispatch
# 同构）。本节**只追加**：上方 S1c 的失败语义（探测顺序 / 标志 / 映射表）一行未动。
# ---------------------------------------------------------------------------

_LANE_ERROR_CREDENTIAL = 2.0   # 凭据缺失/解不开（§6.1 错误分类同款数值）
_LANE_ERROR_UNREACHABLE = 1.0  # 连接失败/编排异常（认不出的兜底归 1）


def _cluster_provider(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster,
    master_key: bytes | None,
):
    """装配认证 provider：①密文入库（主通道）→ ③挂载目录 token 文件（兜底）。

    两级都不给（未配置且无 token_file_path）抛 `K8sCredentialUnavailable`——
    **绝不**退化成匿名继续（k8s 只读通道匿名即凭据缺失，collect_cluster 也会挡，
    这里先挡是为了让"没配凭据"与"凭据失效"在落库前就有中文原因）。
    明文只在内存实参里存活，不进日志、不进报告。
    """
    from .dao import k8s_clusters as k8s_dao  # 函数内延迟导入：dao 依赖保持单向（dao 不 import 本模块）

    record = k8s_dao.get_credential(scope, conn, project_id, cluster.id)
    enc = record.token_enc if record is not None else ""
    if enc:
        key = secretstore.load_master_key() if master_key is None else master_key
        ok, value = secretstore.decrypt_or_reason(
            enc, key, record_id=cluster.id, project_id=project_id
        )
        if not ok or not value:
            raise K8sCredentialUnavailable(
                f"K8s token 不可用（集群 {cluster.name}）：{value or '密文为空'}；"
                "请重新保存一次凭据"
            )
        return K8sTokenProvider(value)
    if cluster.token_file_path:
        # 兜底通道③：权限位过宽 / 文件缺失由 load_token_file 给中文原因。
        return K8sTokenProvider(load_token_file(cluster.token_file_path))
    raise K8sCredentialUnavailable(
        f"K8s token 未配置（集群 {cluster.name}）：请在集群页保存只读 SA token"
        "（或在配置里登记挂载目录 token 文件路径）"
    )


def _lane_fail(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster,
    *,
    run_id: int | None,
    cfg: K8sScopeConfig,
    fail_keys: frozenset[str],
    flag: str,
    error_code: float,
    reason: str,
    now: datetime | None,
) -> K8sCollectOutcome:
    """采集前失败的统一出口（凭据/编排层，一个请求都没发出去）。

    定时车道只写 ``lane_a_ok=0`` + 错误分类（业务 key 绝不写）；轮次车道据此合成
    带 ``flag`` 的 raw 并判级落 `k8s_check`——「定时车道不判级」不等于「定时车道
    可以丢掉失败」，轮次读到必出结论（K1 两形态：凭据失效 ≠ 集群宕机）。
    """
    from .dao import k8s_clusters as k8s_dao  # 同 _cluster_provider：延迟导入保持单向

    lane_numeric: dict[str, float] = {"lane_a_ok": 0.0, "lane_a_error": error_code}
    k8s_dao.insert_metrics(scope, conn, project_id, cluster.id, lane_numeric, now=now)
    if run_id is None:
        return K8sCollectOutcome(
            cluster_id=cluster.id, cluster_name=cluster.name,
            ok=False, error=reason,
        )
    synthetic = _flagged_raw(cluster.id, flag, reason, 0.0)
    check = verdict(synthetic, cfg=cfg, fail_keys=fail_keys)
    k8s_dao.insert_check(
        scope, conn, project_id, cluster.id, run_id=run_id, check=check,
        fail_keys=fail_keys, now=now,
    )
    return K8sCollectOutcome(
        cluster_id=cluster.id, cluster_name=cluster.name,
        ok=False, error=reason,
        raw=synthetic, check=check,
    )


def dispatch(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    run_id: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
    blocking: bool = True,
    collector: Callable[..., K8sRaw] | None = None,
    prom_round: Callable[..., tuple[dict, str]] | None = None,
) -> list[K8sCollectOutcome]:
    """采本项目**启用的**全部集群并按车道落库；抢不到锁时（``blocking=False``）返回空列表。

    车道分派（与 `rocketmq_collect.dispatch` 同构）：

    - ``run_id=None`` = 定时车道：只写 `k8s_metrics` 裸指标（含 lane_* 健康位），
      **绝不**写 `k8s_check`、绝不发通知；
    - ``run_id`` 给了 = 巡检轮次：判级（`collect_cluster` 内调 `verdict`）并写
      `k8s_check`（只落 hits + 口径指纹，结论现算口径见 dao 模块说明）。

    Args:
        collector / prom_round: 测试注入点（AGENTS.md §2 第 2 条：测试绝不连真实集群）。
    """
    from .dao import k8s_clusters as k8s_dao  # 延迟导入保持单向（dao 不 import 本模块）

    scope.require(project_id)
    if not blocking and not K8S_COLLECT_LOCK.acquire(blocking=False):
        logger.info("K8s 定时采集：上一轮仍在运行，本轮跳过（%s）", project_id)
        return []
    if blocking:
        K8S_COLLECT_LOCK.acquire()
    try:
        clusters = k8s_dao.list_clusters(scope, conn, project_id, only_enabled=True)
        if not clusters:
            return []
        outcomes: list[K8sCollectOutcome] = []
        for cluster in clusters:
            fail_keys = k8s_dao.fail_keys_for(scope, conn, project_id, cluster)
            cfg = k8s_dao.scope_config_for(scope, conn, project_id, cluster)
            try:
                provider = _cluster_provider(scope, conn, project_id, cluster, master_key)
            except K8sCredentialUnavailable as exc:
                outcomes.append(_lane_fail(
                    scope, conn, project_id, cluster,
                    run_id=run_id, cfg=cfg, fail_keys=fail_keys,
                    flag="credential_invalid",
                    error_code=_LANE_ERROR_CREDENTIAL, reason=str(exc), now=now,
                ))
                continue
            except Exception as exc:  # noqa: BLE001 —— provider 装配保险丝
                logger.exception("集群 %s 凭据装配失败", cluster.name)
                outcomes.append(_lane_fail(
                    scope, conn, project_id, cluster,
                    run_id=run_id, cfg=cfg, fail_keys=fail_keys,
                    flag="cluster_unreachable",
                    error_code=_LANE_ERROR_UNREACHABLE, reason=f"凭据装配失败：{exc}",
                    now=now,
                ))
                continue

            # prior 取**最后一轮**（跨轮状态链：K17 摘流 streak 的输入），先于采集取——
            # 本轮写库之后 `latest_check_row` 就是本轮自己了。
            prior_row = k8s_dao.latest_check_row(scope, conn, project_id, cluster.id)
            prior = prior_row.check if prior_row is not None else None
            spec = K8sClusterSpec(
                cluster_id=cluster.id,
                name=cluster.name,
                base_url=cluster.base_url,
                scope=cfg,
                auth_mode=cluster.auth_mode,
                monitoring_namespace=cluster.monitoring_namespace,
                prometheus_service=cluster.prometheus_service,
                prometheus_port=cluster.prometheus_port,
                deadline_seconds=cluster.deadline_or_none(),
            )
            try:
                outcome = collect_cluster(
                    spec,
                    provider=provider,
                    prior=prior,
                    now=now,
                    snapshotter=collector or snapshot_mod.build_snapshot,
                    prom_round=prom_round or prom_mod.run_prom_round,
                    fail_keys=fail_keys,
                )
            except Exception as exc:  # noqa: BLE001 —— 单集群失败不影响其它集群
                logger.exception("集群 %s 的采集编排失败", cluster.name)
                outcomes.append(_lane_fail(
                    scope, conn, project_id, cluster,
                    run_id=run_id, cfg=cfg, fail_keys=fail_keys,
                    flag="cluster_unreachable",
                    error_code=_LANE_ERROR_UNREACHABLE, reason=f"编排失败：{exc}",
                    now=now,
                ))
                continue

            # 裸指标口径（对齐 rocketmq_collect §6.1）：采集**真的跑过**（flags 空，
            # 哪怕有 gaps）才写业务 key；探测类早退（不可达/凭据失效的 flagged raw）
            # 只写 lane 失败位——把 nodes=0 写进快照会冒充"集群 0 节点"的事实。
            flags = outcome.raw.flags if outcome.raw is not None else frozenset({"orchestration"})
            if not flags:
                numeric = dict(outcome.metrics) if outcome.metrics else numeric_metrics(outcome.raw)
                numeric["lane_a_ok"] = 1.0
                numeric["lane_a_error"] = 0.0
            else:
                numeric = {
                    "lane_a_ok": 0.0,
                    "lane_a_error": (
                        _LANE_ERROR_CREDENTIAL if "credential_invalid" in flags
                        else _LANE_ERROR_UNREACHABLE
                    ),
                }
            if run_id is None:
                # —— 定时车道：只写裸指标，**绝不**写 check 表（车道 a 硬边界） ——
                numeric["collected_ts"] = _ts_float(now)
                k8s_dao.insert_metrics(scope, conn, project_id, cluster.id, numeric, now=now)
                outcomes.append(K8sCollectOutcome(
                    cluster_id=outcome.cluster_id, cluster_name=outcome.cluster_name,
                    ok=outcome.ok, error=outcome.error,
                    raw=outcome.raw, check=outcome.check,
                ))
            else:
                # —— 巡检轮次：判级已在 collect_cluster 内完成，落 `k8s_check` ——
                k8s_dao.insert_check(
                    scope, conn, project_id, cluster.id,
                    run_id=run_id, check=outcome.check, fail_keys=fail_keys, now=now,
                )
                outcomes.append(outcome)
        return outcomes
    finally:
        K8S_COLLECT_LOCK.release()


def _ts_float(now: datetime | None) -> float:
    return (now or datetime.now().astimezone()).timestamp()
