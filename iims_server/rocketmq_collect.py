# iims_server/rocketmq_collect.py
"""RocketMQ 集群采集的**编排层**（车道 a 的唯一落库口，设计 §6 编排行 / §6.1 契约）：

1. **凭据装载**：KubeSphere token 与 Dashboard 口令从 `rocketmq_cluster_credential`
   解密（AAD 绑集群 id）——明文只作实参在本次调用内存活，**不进日志、不进报告**。
   凭据坏掉绝不退化成"匿名继续"：A 面没 token 就读不到原生 K8s API（设计 A2）。
2. **跨轮派生**：Pod 重启增量需要**上一轮**的存量（`prior.state`）——采集器没有
   prior，判定层只认数值，所以派生只发生在这一层。
3. **车道分派**：``run_id=None`` = 定时车道，只写 `rocketmq_metrics` 裸指标（含
   ``lane_a_ok`` 健康位，``verdict()`` **不会被调用**）；``run_id`` 给了 = 巡检轮次，
   判级并写 `rocketmq_check`。边界由 `tests/test_rocketmq_collect.py` 钉住。
4. **采集失败契约（设计 §6.1）**：A 面失败时只写 ``lane_a_ok=0`` + ``lane_a_error``
   （错误分类 1-5），**对应业务指标 key 一律不写**（绝不写 0 / `-`）；轮次车道读到
   ``ok=0`` 必出 ``fail``——失败本身就是一个结论，绝不静默降级成「跳过该检查项」。

分层边界与 `flink_collect` 完全同构：collector 纯采集、dao 纯 SQL、本模块管凭据与
落库、`rocketmq_verdict` 纯函数。本模块**不许**引用 INTERNAL 哨兵（scope 由
executor / scheduler 传入，守卫 `tests/test_server_scope.py` 扫全部源码）。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime

from . import secretstore
from .collector.rocketmq_collector import RocketMQCredentials, check_cluster as _check_cluster
from .dao import host_monitor as host_dao
from .dao import rocketmq_clusters as rocketmq_dao
from .dao.scope import Scope
from .rocketmq_verdict import MqCheck, MqRaw, numeric_metrics, verdict as _verdict

__all__ = [
    "ROCKETMQ_COLLECT_LOCK",
    "RocketMQCredentialUnavailable",
    "RocketMQCollectOutcome",
    "collect_cluster",
    "dispatch",
]

logger = logging.getLogger(__name__)

#: RocketMQ 采集串行锁。**刻意不与** `host_collect.COLLECTION_LOCK` 共用（与
#: `FLINK_COLLECT_LOCK` 同一理由）：那张锁是"SSH/主机表专用"；RocketMQ 写的是
#: `rocketmq_metrics` / `rocketmq_check`，不该被主机采集堵住，也不该堵住主机采集。
#: 轮次路径阻塞获取（用户点了按钮等一下）；定时路径非阻塞获取、抢不到跳过。
ROCKETMQ_COLLECT_LOCK = threading.Lock()


class RocketMQCredentialUnavailable(Exception):
    """集群凭据缺失或不可用；``str(err)`` 是可直接展示的中文原因。"""


@dataclass(frozen=True)
class RocketMQCollectOutcome:
    """一个集群这一轮采集的结果（轮次 / 定时两车道共用一个形状）。"""

    cluster_id: str
    cluster_name: str
    #: 至少拿到了 MqRaw（部分成功也算 True——探测类失败在 raw 里以事件键承载）。
    ok: bool
    #: 轮次车道才有（``'ok' | 'fail'``）；定时车道 ``None``（车道 a：不判级）。
    verdict: str | None = None
    severity: str | None = None
    #: ``None`` = 全程无异常；非空 = 凭据/采集层失败的中文原因（采集内失败在 raw.messages）。
    error: str | None = None
    #: 本轮写进裸指标表的键数（两车道都计）。
    metrics_saved: int = 0
    #: 轮次车道才有：本轮的裸指标与判定结果，供 executor 接告警引擎 / 时序 / 报告卡片。
    raw: MqRaw | None = None
    check: MqCheck | None = None


# ---------------------------------------------------------------------------
# 错误分类（设计 §6.1：lane_a_error 数值化 1-5）
# ---------------------------------------------------------------------------

def _classify_error(reason: str) -> float:
    """把失败原因归进 §6.1 的错误分类闭集（认不出的归 1 连接失败）。

    依赖 `rocketmq_client` 的措辞：401 文案含「凭据不可用」→ 2，403 文案含
    「权限不足」→ 5——所以客户端 401/403 **必须分开说**，合并文案会让 2 不可达。
    """
    text = str(reason)
    if "权限不足" in text or "403" in text:
        return 5.0
    if "凭据" in text or "认证" in text or "401" in text:
        return 2.0
    if "超时" in text or "Timeout" in text or "timed out" in text:
        return 3.0
    if "不是 JSON" in text or "形状" in text:
        return 4.0
    return 1.0


# ---------------------------------------------------------------------------
# 凭据与主机指标装载
# ---------------------------------------------------------------------------

def _cluster_credentials(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
    master_key: bytes | None,
) -> RocketMQCredentials:
    """解密 A 面凭据；**ks_token 缺失或解不开抛 `RocketMQCredentialUnavailable`**。

    A 面读原生 K8s API 必须带只读 token（设计 A2：浏览器 cookie 不构成服务端凭据），
    没有它整套采集不可能成功——这属于「凭据坏掉绝不匿名继续」的口径。
    """
    record = rocketmq_dao.get_credential(scope, conn, project_id, cluster_id)
    enc = record.ks_token_enc if record is not None else ""
    if not enc:
        raise RocketMQCredentialUnavailable(
            f"KubeSphere token 未配置（集群 {cluster_id}）：请在集群页保存只读凭据"
        )
    key = secretstore.load_master_key() if master_key is None else master_key
    ok, value = secretstore.decrypt_or_reason(
        enc, key, record_id=cluster_id, project_id=project_id
    )
    if not ok or not value:
        raise RocketMQCredentialUnavailable(
            f"KubeSphere token 不可用（集群 {cluster_id}）：{value or '密文为空'}；"
            "请重新保存一次凭据"
        )
    return RocketMQCredentials(ks_token=value)


def _host_disk_from_metrics(
    scope: Scope, conn: sqlite3.Connection, project_id: str, hosts: list[str],
) -> dict[str, float | None]:
    """pv_hosts 的根分区使用率（R15b 数据源，复用主机 OS 指标，**绝不另采一份**）。

    缺指标的主机值为 ``None``——采集器据此记「底层分区不可观测」，不造 0。
    """
    disk: dict[str, float | None] = {}
    for host in hosts:
        try:
            summary = host_dao.get_metrics_summary(scope, conn, project_id, host)
        except Exception:  # noqa: BLE001 —— 主机指标读不到不影响 MQ 采集
            summary = {}
        raw = summary.get("disk_usage")
        try:
            disk[host] = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            disk[host] = None
    return disk


# ---------------------------------------------------------------------------
# 跨轮派生
# ---------------------------------------------------------------------------

def _derive_cross_round(raw: MqRaw, prior: MqCheck | None) -> MqRaw:
    """用 prior.state 派生 Pod 重启增量（采集器只报存量最大值，增量在这里算）。

    Pod 重建会把 restartCount 清零：差值为负按 0 截断（新 Pod 的重启历史就是 0，
    不是"没采到"）。
    """
    if prior is None or not prior.state:
        return raw
    current = raw.numeric.get("pod_restarts_total_max")
    prev = prior.state.get("pod_restarts_total_max")
    if current is None or prev is None:
        return raw
    numeric = dict(raw.numeric)
    numeric["pod_restarts_delta"] = max(0.0, float(current) - float(prev))
    return replace(raw, numeric=numeric)


# ---------------------------------------------------------------------------
# 单集群采集 + 落库
# ---------------------------------------------------------------------------

def collect_cluster(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster,
    *,
    run_id: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
    collector=None,
    tcp_probe=None,
    http_probe=None,
) -> RocketMQCollectOutcome:
    """采一个集群并按车道落库；**调用方必须已持有 `ROCKETMQ_COLLECT_LOCK`**。

    Args:
        run_id: ``None`` = 定时车道（只写裸指标）；给了 = 巡检轮次（判级 + `rocketmq_check`）。
        collector: 采集实现（默认 `collector.rocketmq_collector.check_cluster`；测试注入假采集器）。
    """
    scope.require(project_id)
    cluster_id = str(getattr(cluster, "id", ""))
    cluster_name = str(getattr(cluster, "name", ""))
    try:
        creds = _cluster_credentials(scope, conn, project_id, cluster_id, master_key)
    except RocketMQCredentialUnavailable as exc:
        return _fail_outcome(
            scope, conn, project_id, cluster, cluster_id, cluster_name,
            run_id=run_id, now=now, reason=str(exc),
        )

    implementation = collector or _check_cluster
    try:
        raw = implementation(
            cluster,
            creds=creds,
            host_disk=_host_disk_from_metrics(
                scope, conn, project_id, _pv_hosts_of(cluster),
            ),
            _tcp_probe=tcp_probe,
            _http_probe=http_probe,
        )
    except Exception as exc:  # noqa: BLE001 —— 采集失败本身就是结论（§6.1）
        logger.exception("集群 %s 采集失败", cluster_name)
        reason = f"KubeSphere API 采集失败：{exc}"
        return _fail_outcome(
            scope, conn, project_id, cluster, cluster_id, cluster_name,
            run_id=run_id, now=now, reason=reason,
        )

    # 车道健康位（设计 §6.1）：成功 = lane_a_ok 1；业务 key 全部来自采集器，绝不补 0。
    enriched = numeric_metrics(raw)
    enriched["lane_a_ok"] = 1.0
    enriched["lane_a_error"] = 0.0

    saved = 0
    if run_id is None:
        # —— 定时车道：只写裸指标，**绝不**调用 verdict（车道 a 硬边界） ——
        enriched["collected_ts"] = _ts_float(now)
        rocketmq_dao.insert_metrics(scope, conn, project_id, cluster_id, enriched, now=now)
        saved = len(enriched)
        return RocketMQCollectOutcome(
            cluster_id=cluster_id, cluster_name=cluster_name,
            ok=True, metrics_saved=saved,
        )

    # —— 巡检轮次：跨轮派生 → 判级 → 落 `rocketmq_check` ——
    prior = rocketmq_dao.latest_check(scope, conn, project_id, cluster_id)
    enriched["collected_ts"] = _ts_float(now)
    raw = replace(
        raw,
        numeric=enriched,
        messages=list(raw.messages),
    )
    enriched_raw = _derive_cross_round(raw, prior)
    check = _verdict(enriched_raw, prior=prior)
    rocketmq_dao.insert_check(
        scope, conn, project_id, cluster_id, run_id=run_id, check=check, now=now,
    )
    return RocketMQCollectOutcome(
        cluster_id=cluster_id, cluster_name=cluster_name, ok=True,
        verdict=check.verdict, severity=check.severity,
        raw=enriched_raw, check=check,
    )


def _fail_outcome(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster,
    cluster_id: str,
    cluster_name: str,
    *,
    run_id: int | None,
    now: datetime | None,
    reason: str,
) -> RocketMQCollectOutcome:
    """采集失败的统一出口：落 ``lane_a_ok=0`` + 错误分类（业务 key 绝不写）。

    轮次车道据此合成带 ``cluster_unreachable`` 的 raw 并判 ``fail``——
    「定时车道不判级」不等于「定时车道可以丢掉失败」，轮次读到必出结论（设计 §6.1）。
    """
    error_code = _classify_error(reason)
    lane_numeric: dict[str, float] = {"lane_a_ok": 0.0, "lane_a_error": error_code}
    rocketmq_dao.insert_metrics(scope, conn, project_id, cluster_id, lane_numeric, now=now)
    if run_id is None:
        return RocketMQCollectOutcome(
            cluster_id=cluster_id, cluster_name=cluster_name,
            ok=False, error=reason, metrics_saved=len(lane_numeric),
        )
    synthetic = MqRaw(
        cluster_id=cluster_id,
        numeric={"lane_a_ok": 0.0, "lane_a_error": error_code},
        metrics={},
        messages=[reason],
    )
    check = _verdict(synthetic)
    rocketmq_dao.insert_check(
        scope, conn, project_id, cluster_id, run_id=run_id, check=check, now=now,
    )
    return RocketMQCollectOutcome(
        cluster_id=cluster_id, cluster_name=cluster_name,
        ok=False, error=reason, metrics_saved=len(lane_numeric),
        verdict=check.verdict, severity=check.severity,
        raw=synthetic, check=check,
    )


def _pv_hosts_of(cluster) -> list[str]:
    getter = getattr(cluster, "pv_host_list", None)
    return [str(host) for host in (getter() if callable(getter) else [])]


def _ts_float(now: datetime | None) -> float:
    return (now or datetime.now().astimezone()).timestamp()


# ---------------------------------------------------------------------------
# 分发入口（两车道的统一调用点）
# ---------------------------------------------------------------------------

def dispatch(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    run_id: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
    blocking: bool = True,
    collector=None,
    tcp_probe=None,
    http_probe=None,
) -> list[RocketMQCollectOutcome]:
    """采本项目**启用的**全部集群；抢不到锁时（``blocking=False``）返回空列表。"""
    scope.require(project_id)
    if not blocking and not ROCKETMQ_COLLECT_LOCK.acquire(blocking=False):
        logger.info("RocketMQ 定时采集：上一轮仍在运行，本轮跳过（%s）", project_id)
        return []
    if blocking:
        ROCKETMQ_COLLECT_LOCK.acquire()
    try:
        clusters = rocketmq_dao.list_clusters(scope, conn, project_id, only_enabled=True)
        if not clusters:
            return []
        outcomes: list[RocketMQCollectOutcome] = []
        for cluster in clusters:
            try:
                outcomes.append(
                    collect_cluster(
                        scope, conn, project_id, cluster, run_id=run_id,
                        master_key=master_key, now=now,
                        collector=collector, tcp_probe=tcp_probe, http_probe=http_probe,
                    )
                )
            except Exception as exc:  # noqa: BLE001 —— 单集群失败不影响其它集群
                logger.exception("集群 %s 的采集编排失败", getattr(cluster, "name", "?"))
                outcomes.append(
                    RocketMQCollectOutcome(
                        cluster_id=str(getattr(cluster, "id", "")),
                        cluster_name=str(getattr(cluster, "name", "")),
                        ok=False,
                        error=f"编排失败：{exc}",
                    )
                )
        return outcomes
    finally:
        ROCKETMQ_COLLECT_LOCK.release()
