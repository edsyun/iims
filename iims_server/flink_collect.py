# iims_server/flink_collect.py
"""Flink CDC 链路采集的**编排层**（车道 a 的唯一落库口）：

1. **凭据装载**：源库口令从 `db_instance` 解密（AAD 绑实例 id）、反向代理 Basic Auth
   从 `flink_link_credential` 解密（AAD 绑链路 id）——明文只作实参在本次调用内存活，
   **不进日志、不进报告**。凭据坏掉绝不退化成"匿名继续"：源库连不上会把 binlog 项
   判成 fail（假故障），文案点明是哪一环坏。
2. **共享存储探针（#23）**：``flink_link.shared_storage`` 非空时，对 ``rest_urls`` 里的
   每台 JM 主机走 SSH 各查一次文件系统类型 / 水位 / 可写性（命令属于 Flink 采集器，
   **不加进** `COLLECTION_COMMANDS`——那是 16 个 OS 指标的唯一权威）。两机类型不一致
   或非网络文件系统 = 假 HA（红色预警），水位 / 不可写各有阈值（判定在 verdict 层）。
3. **跨轮派生**：斜率（lag 上升速率）、Old GC 增量、TM id 集合比对需要**上一轮**的
   观测——采集器没有 prior，判定层只收数值，所以派生只发生在这一层。
4. **车道分派**：``run_id=None`` = 定时车道，只写 `flink_metrics` / `zk_metrics` 裸指标
   （`verdict()` **不会被调用**）；``run_id`` 给了 = 巡检轮次，判级并写 `flink_check`。
   边界由 `tests/test_flink_lane_split.py` 钉住。

分层边界与 `host_collect` 完全同构：collector 纯采集、dao 纯 SQL、本模块管凭据与落库、
`flink_verdict` 纯函数。本模块**不许**引用 INTERNAL 哨兵（scope 由 executor /
scheduler 传入，守卫 `tests/test_server_scope.py` 扫全部源码）。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from dataclasses import dataclass, replace
from datetime import datetime
from urllib.parse import urlsplit

import paramiko

from . import secretstore
from .collector.flink_collector import FlinkCredentials, check_link as _check_link
from .collector.ssh_collector import CollectCredentials, _execute_command, _open_ssh_client
from .collector.zk_collector import ZkQuorumResult, check_quorum as _check_quorum
from .dao import flink_links as flink_dao
from .dao import instances as instances_dao
from .dao.scope import Scope
from .flink_verdict import FlinkCheck, FlinkRaw, numeric_metrics, verdict as _verdict

__all__ = [
    "FLINK_COLLECT_LOCK",
    "FlinkCredentialUnavailable",
    "FlinkCollectOutcome",
    "collect_link",
    "dispatch",
    "probe_shared_storage",
]

logger = logging.getLogger(__name__)

#: Flink 采集串行锁。**刻意不与** `host_collect.COLLECTION_LOCK` 共用：那张锁是
#"SSH/主机表专用"（两路并发会灌重复 host_metrics 行）；Flink 写的是
#`flink_metrics` / `flink_check`，没有那个唯一索引问题，不该被主机采集堵住，
#也不该堵住主机采集。轮次路径阻塞获取（用户点了按钮等一下）；定时路径
#非阻塞获取、抢不到跳过（跳过本身不算失败，留给下一个 tick）。
FLINK_COLLECT_LOCK = threading.Lock()

#: 判定为「网络文件系统」的 stat -f %T 类型（假 HA 判定的白名单）。
_NETWORK_FS_TYPES = {"nfs", "nfs4", "cifs", "smb2", "smb3", "ceph", "glusterfs", "lustre"}


class FlinkCredentialUnavailable(Exception):
    """链路凭据缺失或不可用；``str(err)`` 是可直接展示的中文原因。"""


@dataclass(frozen=True)
class FlinkCollectOutcome:
    """一条链路这一轮采集的结果（轮次 / 定时两车道共用一个形状）。"""

    link_id: str
    link_name: str
    #: 至少拿到了 FlinkRaw（部分成功也算 True——集群不可达也会产出带 fail 键的 raw）。
    ok: bool
    #: 轮次车道才有（``'ok' | 'fail'``）；定时车道 ``None``（车道 a：不判级）。
    verdict: str | None = None
    severity: str | None = None
    #: ``None`` = 全程无异常；非空 = 凭据/探针层失败的中文原因（采集层失败在 raw.messages）。
    error: str | None = None
    #: 本轮写进裸指标表的键数（两车道都计）。
    metrics_saved: int = 0
    #: 轮次车道才有：本轮的裸指标与判定结果，供 executor 接告警引擎 / 时序 / 报告卡片。
    raw: FlinkRaw | None = None
    check: FlinkCheck | None = None


# ---------------------------------------------------------------------------
# 凭据
# ---------------------------------------------------------------------------

def _proxy_credentials(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str,
    master_key: bytes | None,
) -> FlinkCredentials:
    """解密反向代理 Basic Auth；没配返回无认证凭据，**解不开抛 `FlinkCredentialUnavailable`**。"""
    record = flink_dao.get_credential(scope, conn, project_id, link_id)
    if record is None or not record.auth_password_enc:
        return FlinkCredentials()
    key = secretstore.load_master_key() if master_key is None else master_key
    ok, value = secretstore.decrypt_or_reason(
        record.auth_password_enc, key, record_id=link_id, project_id=project_id
    )
    if not ok:
        raise FlinkCredentialUnavailable(
            f"代理凭据不可用（链路 {link_id}）：{value}；请重新保存一次凭据"
        )
    return FlinkCredentials(auth_user=record.auth_user, auth_password=value or "")


def _source_sql_adapter(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link, master_key: bytes | None,
):
    """源库只读 SQL 适配 ``statement → [row dicts]`` 与连接本身；关联不了返回 ``(None, 原因)``。

    连接由**调用方**负责关闭（返回值里带上）。AAD 与写入端一致（实例 id + slug），
    写错会抛"密钥不匹配"这种极具误导性的错误，所以这里照 `executor._load_items` 的口径取。
    """
    db_instance_id = getattr(link, "db_instance_id", "") or ""
    if not db_instance_id:
        return None, "未关联源库（flink_link.db_instance_id 为空），binlog 位点不可校验"
    row = instances_dao.get(scope, conn, project_id, db_instance_id)
    if row is None:
        return None, f"关联的源库实例不存在（id={db_instance_id}），binlog 项跳过"
    if getattr(row, "kind", "") not in ("mysql", "mariadb"):
        # Doris 复用 MySQL 协议，但 binlog 是 MySQL 语义；其它类型不查。
        return None, f"源库类型为 {row.kind}，binlog 位点检查只适用于 MySQL"
    key = secretstore.load_master_key() if master_key is None else master_key
    if key is None:
        return None, "密钥不可读，无法解密源库口令，binlog 项跳过"
    password = secretstore.decrypt_secret(
        row.password_enc, key, record_id=row.id, project_id=project_id
    )
    from .models import as_core_instance

    instance = as_core_instance(row, password)
    from iims_server.core.db_checkers import open_mysql_connection

    try:
        connection = open_mysql_connection(instance)
    except Exception as exc:  # noqa: BLE001 —— 连不上是"采集失败"不是崩溃
        return None, f"源库连不上（{exc.__class__.__name__}），binlog 项跳过"

    def sql(statement: str) -> list[dict]:
        cursor = connection.cursor()
        try:
            cursor.execute(statement)
            columns = [d[0] for d in cursor.description] if cursor.description else []
            return [dict(zip(columns, row)) for row in cursor.fetchall()]
        finally:
            cursor.close()

    return sql, ""


# ---------------------------------------------------------------------------
# 共享存储探针（#23）
# ---------------------------------------------------------------------------

def probe_shared_storage(
    hosts: list[str],
    path: str,
    *,
    creds_by_host: dict[str, CollectCredentials],
    timeout: int = 10,
    _connect=None,
    _exec=None,
) -> tuple[dict[str, float], list[str]]:
    """在两台（或 N 台）JM 上各查一次共享存储；返回 ``(numeric 键, messages)``。

    ``_connect(host, creds) → client`` 与 ``_exec(client, cmd) → (out, err, code)`` 是
    测试注入点（AGENTS.md §2 第 2 条：测试绝不连真实主机）。判定口径（方案 #23）：

    - 文件系统类型不一致，或任一台不是网络文件系统 → ``shared_storage_mismatch = 1``；
    - 任一台不可写 / 命令超时（exit_code is None）→ ``shared_storage_unwritable = 1``；
    - 水位取各台最大值进 ``shared_storage_used_pct``（阈值判定在 verdict 层）。
    """
    numeric: dict[str, float] = {}
    messages: list[str] = []
    connect = _connect or _default_connect
    execute = _exec or _execute_command

    fs_types: dict[str, str] = {}
    worst_pct = 0.0
    for host in hosts:
        creds = creds_by_host.get(host)
        if creds is None:
            messages.append(f"共享存储探测跳过：{host} 没有 SSH 凭据（主机巡检里先配好）")
            numeric["shared_storage_unwritable"] = 1.0
            continue
        client = None
        try:
            client = connect(host, creds)
            out, _err, code = execute(client, f"stat -f -c '%T' {path}", timeout=timeout)
            if code != 0:
                messages.append(f"{host} 上 {path} 的文件系统类型取不到（exit={code}）")
                numeric["shared_storage_unwritable"] = 1.0
                continue
            fs_types[host] = out.strip()
            df_out, _df_err, df_code = execute(client, f"df -P {path}", timeout=timeout)
            if df_code == 0 and df_out:
                pct = _df_usage_pct(df_out)
                if pct is not None and pct > worst_pct:
                    worst_pct = pct
            # 写探针 + 删除（探测性写入，绝不留文件）
            probe_cmd = (
                f"touch {path}/.iims-probe && rm -f {path}/.iims-probe && echo ok"
            )
            out2, _err2, code2 = execute(client, probe_cmd, timeout=timeout)
            if code2 != 0 or out2.strip() != "ok":
                messages.append(f"{host} 上 {path} 不可写（写探针失败）")
                numeric["shared_storage_unwritable"] = 1.0
        except Exception as exc:  # noqa: BLE001 —— SSH 挂死按不可写处理，不拖垮采集
            messages.append(f"{host} SSH 探测失败：{exc.__class__.__name__}")
            numeric["shared_storage_unwritable"] = 1.0
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass

    if len(fs_types) >= 2:
        unique = set(fs_types.values())
        if len(unique) > 1:
            messages.append(
                f"两机的文件系统类型不一致（{fs_types}）：HA 依赖的共享存储可能不是同一份"
            )
            numeric["shared_storage_mismatch"] = 1.0
        else:
            fs_type = unique.pop()
            if fs_type.lower() not in _NETWORK_FS_TYPES:
                messages.append(
                    f"共享存储类型是 {fs_type}（非网络文件系统）：切主后作业无法恢复（假 HA）"
                )
                numeric["shared_storage_mismatch"] = 1.0
    elif fs_types:
        messages.append("只有一台主机取到了文件系统类型，两机比对无法完成")
        numeric["shared_storage_unwritable"] = 1.0

    if worst_pct > 0:
        numeric["shared_storage_used_pct"] = round(worst_pct, 1)
    return numeric, messages


def _default_connect(host: str, creds: CollectCredentials):
    """SSH 连接（与 ssh_collector 同一套 paramiko 形态）。"""

    client = _open_ssh_client()
    # Flink 磁盘检查沿用既有信任方式，项目级指纹策略由主机巡检单独装配。
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    kwargs: dict = {"timeout": 10}
    if creds.key_path:
        kwargs["key_filename"] = creds.key_path
    if creds.password:
        kwargs["password"] = creds.password
    client.connect(host, port=creds.ssh_port or 22, username=creds.username, **kwargs)
    return client


def _df_usage_pct(df_output: str) -> float | None:
    """``df -P`` 输出 → 挂载点一行的 Use% 数值（取最后一行的倒数第二列）。"""
    lines = [line for line in df_output.strip().splitlines() if line.strip()]
    if len(lines) < 2:
        return None
    parts = lines[-1].split()
    if len(parts) < 5 or not parts[-2].endswith("%"):
        return None
    try:
        return float(parts[-2][:-1])
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 跨轮派生
# ---------------------------------------------------------------------------

def _derive_cross_round(raw: FlinkRaw, prior: FlinkCheck | None) -> FlinkRaw:
    """用 prior.state 派生三个跨轮键（采集器没有 prior，verdict 只认数值）：

    - ``lag_slope_seconds_per_min``：延迟上升斜率（§4.2 #6）——没有上一轮不派生
      （verdict 层也不会判斜率）；
    - ``old_gc_delta``：Old GC 次数本轮增量（§6.2：不看瞬时堆%）；
    - ``tm_oom_signal``：TM id 集合与上一轮不同 = 有 TM 重启过（#20，内核 OOM killer
      不留 dump，这是唯一能同时覆盖两种死法的信号）。
    """
    if prior is None or not prior.state:
        return raw
    numeric = dict(raw.numeric)
    messages = list(raw.messages)
    prev_state = prior.state
    prev_ts = prev_state.get("ts")
    now_ts = numeric.get("collected_ts")
    if now_ts is None:
        # 直接构造 raw 调用（单测）可能没带 collected_ts：兜底取当前时刻
        now_ts = datetime.now().astimezone().timestamp()
        numeric["collected_ts"] = now_ts
    if (
        "lag_seconds" in numeric
        and prev_state.get("lag_seconds") is not None
        and prev_ts is not None and now_ts is not None and now_ts > prev_ts
    ):
        minutes = max((now_ts - prev_ts) / 60.0, 1e-6)
        numeric["lag_slope_seconds_per_min"] = max(
            0.0, (numeric["lag_seconds"] - prev_state["lag_seconds"]) / minutes
        )
    if "old_gc_count" in numeric and prev_state.get("old_gc_count") is not None:
        numeric["old_gc_delta"] = max(
            0.0, numeric["old_gc_count"] - prev_state["old_gc_count"]
        )
    if "tm_id_set_hash" in numeric and prev_state.get("tm_id_set_hash") is not None:
        if numeric["tm_id_set_hash"] != prev_state["tm_id_set_hash"]:
            numeric["tm_oom_signal"] = 1.0
            messages.append(
                "TM id 集合与上一轮不同（有 TM 进程重启过：可能是堆 OOM，"
                "更可能是内核 OOM killer 杀了 RocksDB 原生内存超限的进程）"
            )
    return replace(raw, numeric=numeric, messages=messages)


# ---------------------------------------------------------------------------
# 单链路采集 + 落库
# ---------------------------------------------------------------------------

def collect_link(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    link,
    *,
    run_id: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
    collector=None,
    quorum_probe=None,
) -> FlinkCollectOutcome:
    """采一条链路并按车道落库；**调用方必须已持有 `FLINK_COLLECT_LOCK`**。

    Args:
        run_id: ``None`` = 定时车道（只写裸指标）；给了 = 巡检轮次（判级 + `flink_check`）。
        collector: 采集实现（默认 `collector.flink_collector.check_link`；测试注入假采集器）。
        quorum_probe: ZK quorum 探测（默认 `zk_collector.check_quorum`；测试注入假结果）。
    """
    scope.require(project_id)
    messages: list[str] = []
    try:
        creds = _proxy_credentials(scope, conn, project_id, link.id, master_key)
    except FlinkCredentialUnavailable as exc:
        return FlinkCollectOutcome(
            link_id=link.id, link_name=link.name, ok=False, error=str(exc),
        )

    sql, sql_reason = _source_sql_adapter(scope, conn, project_id, link, master_key)
    if sql_reason:
        messages.append(sql_reason)

    shared_numeric: dict[str, float] = {}
    shared_storage = getattr(link, "shared_storage", "") or ""
    if shared_storage:
        hosts = _hosts_from_rest_urls(link.rest_url_list())
        resolved: dict[str, CollectCredentials] = {}
        for host in hosts:
            try:
                resolved[host] = _resolve_ssh_creds(
                    scope, conn, project_id, host, master_key,
                )
            except Exception as exc:  # noqa: BLE001 —— 没配凭据的 JM 跳过并在 messages 说明
                messages.append(f"共享存储探测跳过：{host} 的 SSH 凭据不可用（{exc}）")
        if resolved:
            shared_numeric, shared_messages = probe_shared_storage(
                list(resolved), shared_storage, creds_by_host=resolved,
            )
            messages.extend(shared_messages)
        else:
            messages.append(
                "共享存储探测未执行：各 JM 都没有可用的 SSH 凭据"
                "（请在主机巡检里登记并配置凭据）"
            )

    implementation = collector or _check_link
    try:
        raw = implementation(
            link,
            creds=creds,
            _sql=sql,
            _quorum=quorum_probe,
        )
    except Exception as exc:  # noqa: BLE001 —— 采集器自己兜底大部分异常，这里是保险丝
        logger.exception("链路 %s 采集失败", link.name)
        return FlinkCollectOutcome(
            link_id=link.id, link_name=link.name, ok=False,
            error=f"采集过程出错：{exc}",
        )

    raw = replace(
        raw,
        numeric={**shared_numeric, **raw.numeric},
        messages=raw.messages + [m for m in messages if m not in raw.messages],
    )

    saved = 0
    if run_id is None:
        # —— 定时车道：只写裸指标，**绝不**调用 verdict（车道 a 硬边界） ——
        numeric = numeric_metrics(raw)
        numeric["collected_ts"] = _ts_float(now)
        flink_dao.insert_flink_metrics(scope, conn, project_id, link.id, numeric, now=now)
        saved = len(numeric)
        return FlinkCollectOutcome(
            link_id=link.id, link_name=link.name, ok=True, metrics_saved=saved,
        )

    # —— 巡检轮次：跨轮派生 → 判级 → 落 `flink_check` ——
    prior = flink_dao.latest_check(scope, conn, project_id, link.id)
    enriched = dict(raw.numeric)
    enriched["collected_ts"] = _ts_float(now)
    raw = replace(raw, numeric=enriched)
    enriched_raw = _derive_cross_round(raw, prior)
    check = _verdict(enriched_raw, prior=prior)
    flink_dao.insert_check(
        scope, conn, project_id, link.id, run_id=run_id, check=check, now=now,
    )
    return FlinkCollectOutcome(
        link_id=link.id, link_name=link.name, ok=True,
        verdict=check.verdict, severity=check.severity,
        raw=enriched_raw, check=check,
    )


def _resolve_ssh_creds(
    scope: Scope, conn: sqlite3.Connection, project_id: str, host: str,
    master_key: bytes | None,
) -> CollectCredentials:
    """复用主机巡检的凭据解析（覆盖 → 项目默认），失败抛中文异常。"""
    from .host_collect import CredentialUnavailable, load_credentials

    try:
        return load_credentials(scope, conn, project_id, host, master_key=master_key)
    except CredentialUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CredentialUnavailable(str(exc)) from exc


def _hosts_from_rest_urls(rest_urls: list[str]) -> list[str]:
    """REST 地址列表 → 去重保序的主机名/IP（共享存储探针的 SSH 目标）。"""
    hosts: list[str] = []
    for url in rest_urls:
        host = urlsplit(url if "//" in url else f"//{url}").hostname
        if host and host not in hosts:
            hosts.append(host)
    return hosts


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
    quorum_probe=None,
) -> list[FlinkCollectOutcome]:
    """采本项目**启用的**全部链路；抢不到锁时（``blocking=False``）返回空列表。

    同一 ZK 端点组只采一次（§5.5）：``quorum_probe`` 被包成按端点组缓存的单例，
    引用同一组 ZK 的多条链路共享同一份结果。
    """
    scope.require(project_id)
    if not blocking and not FLINK_COLLECT_LOCK.acquire(blocking=False):
        logger.info("Flink 定时采集：上一轮仍在运行，本轮跳过（%s）", project_id)
        return []
    if blocking:
        FLINK_COLLECT_LOCK.acquire()
    try:
        links = flink_dao.list_links(scope, conn, project_id, only_enabled=True)
        if not links:
            return []

        cache: dict[tuple[str, ...], ZkQuorumResult] = {}

        def cached_quorum(endpoints: list[str]) -> ZkQuorumResult:
            key = tuple(sorted(endpoints))
            if key not in cache:
                cache[key] = (quorum_probe or _check_quorum)(list(endpoints))
            return cache[key]

        outcomes: list[FlinkCollectOutcome] = []
        for link in links:
            try:
                outcomes.append(
                    collect_link(
                        scope, conn, project_id, link, run_id=run_id,
                        master_key=master_key, now=now,
                        collector=collector, quorum_probe=cached_quorum,
                    )
                )
            except Exception as exc:  # noqa: BLE001 —— 单链路失败不影响其它链路
                logger.exception("链路 %s 的采集编排失败", link.name)
                outcomes.append(
                    FlinkCollectOutcome(
                        link_id=link.id, link_name=link.name, ok=False,
                        error=f"编排失败：{exc}",
                    )
                )

        # ZK 裸指标落库（两车道都写：它是原始数据，不是结论）
        for endpoints, result in cache.items():
            for node in result.nodes:
                node_metrics = {"reachable": 1.0 if node.reachable else 0.0}
                if node.mode is not None:
                    node_metrics["is_leader"] = 1.0 if node.mode == "leader" else 0.0
                else:
                    node_metrics["mode_unavailable"] = 1.0
                node_metrics.update(node.metrics)
                flink_dao.insert_zk_metrics(
                    scope, conn, project_id, node.endpoint, node_metrics, now=now,
                )
        return outcomes
    finally:
        FLINK_COLLECT_LOCK.release()
