# iims_server/host_collect.py
"""主机指标采集的**编排层**：读凭据 → 采集 → 落库 → 每台主机的结构化结果。

夹在 `collector`（纯 SSH）、`dao`（纯 SQL）与 `web`（纯 HTTP）之间，放三件它们都不该管的事：

1. **凭据装载**：按台解析生效来源（主机级覆盖 → 项目级默认），从 `host_credential` /
   `host_credential_override` 取密文、解密、决定"用密码还是用私钥"。
   凭据没配或解不开时抛 :class:`CredentialUnavailable`——**绝不**带着空密码去连，
   否则用户看到的是"密码错误"，会往完全错的方向排查；覆盖坏掉时也**绝不**退回项目级默认
   （那会以错误身份登录，比失败更糟，见设计 §8）。
2. **采集编排**：把"要采哪几台"翻成 `HostInfo`（元数据取自已登记的资产），**服务端**拦掉
   停用主机，再调批量采集、把成功的指标落库。部分失败照写（单向降级，AGENTS.md §4 第 2 条）。
3. **结果收敛**：每台主机一条 :class:`HostCollectOutcome`，让页面能显示
   "✅ 14 个指标已保存 / ❌ 连接超时"，而不是只有两个说不清的总数。

**秘密边界**：明文凭据只作为实参在 :func:`collect_hosts` 内部存活，不进日志、不进模板上下文。
本模块的日志只打 ip 与条数。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Sequence

from . import agent_collect, db, secretstore
from .collector.ssh_collector import (
    COLLECTION_COMMANDS,
    CollectCredentials,
    HostInfo,
    MetricResult,
    SecurityError,
    collect_all_hosts,
)
from .dao import host_keys_dao
from .dao import host_monitor as host_dao
from .dao.scope import Scope

__all__ = [
    "CredentialUnavailable",
    "CollectCredentials",
    "DispatchResult",
    "HostCollectOutcome",
    "load_credentials",
    "collect_hosts",
    "dispatch_collection",
]

logger = logging.getLogger(__name__)

#: 指标总数（页面上的 "14 个指标"）。从采集清单派生，**不再手写一遍**。
TOTAL_METRICS = len(COLLECTION_COMMANDS)

#: 采集串行锁：**手动采集与定时采集共用同一把**。
#:
#: 为什么需要：两路采集会同时开 SSH 并同时写 `host_metrics`，而那张表**没有唯一索引兜底**
#: （重复行不会被挡，只会让图表出现同一个时间点的两条数据）。
#:
#: 为什么放在调用点而不是 `collect_hosts` 内部：`collect_hosts` 保持"纯干活、无隐式全局状态"，
#: 测试注入假采集器时不该被一把真锁影响。手动路径（「立即采集」路由）**阻塞获取**，
#: 用户多等一会儿；定时路径（`scheduler._run_one`）**非阻塞获取**，抢不到就跳过本轮、
#: 且**不写 last-run**——这样 10 分钟窗口内的后续 tick 还有机会补上（见 `scheduler` 的说明）。
COLLECTION_LOCK = threading.Lock()


class CredentialUnavailable(Exception):
    """SSH 凭据缺失或不可用；``str(err)`` 是可直接展示给用户的中文原因。"""


@dataclass(frozen=True)
class HostCollectOutcome:
    """单台主机这一轮采集的结果。"""

    ip: str
    #: 是否至少存下了 1 个指标（部分成功也算 True，见 ``error`` 的补充说明）。
    ok: bool
    #: 真正写进 ``host_metrics`` 的指标条数。
    metrics_saved: int
    #: ``None`` = 14 个指标全成功；非空 = 失败原因或"部分未采集"的说明。
    error: str | None


def load_credentials(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    master_key: bytes | None = None,
) -> CollectCredentials:
    """装载并解密**一台主机实际生效**的 SSH 凭据（主机级覆盖 → 项目级默认）。

    Args:
        scope: 项目作用域。
        conn: SQLite 连接。
        project_id: 项目 slug。
        ip: 主机 IP（决定用覆盖还是回退）。
        master_key: 主密钥；``None`` 时按**调用时**的 ``IIMS_SECRET_KEY_PATH`` 现读
            （AGENTS.md §2 第 5 条：路径不固化）。

    Returns:
        :class:`CollectCredentials`。

    Raises:
        PermissionError: 越权。
        CredentialUnavailable: 两处都没配、密钥读不出来，或密文解不开。文案会点明是
            **覆盖**还是**项目默认**坏掉了。
    """
    resolved = host_dao.resolve_credential(scope, conn, project_id, ip)
    if resolved.credential is None:
        raise CredentialUnavailable(
            f"尚未配置 SSH 凭据（{ip} 没有主机级覆盖，项目也没有默认凭据）："
            "请在主机巡检页填写登录用户名与密码（或服务端私钥路径）"
        )

    record = resolved.credential
    if resolved.source == "override":
        # AAD 的记录标识必须与写入端一致（覆盖绑 ip、项目级用固定哨兵串），否则解不开。
        # 这也是"把 A 机的密文搬进 B 机的覆盖行"会响亮失败的原因。
        password_record_id = host_dao.override_password_record_id(ip)
        key_record_id = host_dao.override_key_record_id(ip)
        where = f"{ip} 的主机级覆盖"
    else:
        password_record_id = host_dao.HOST_CREDENTIAL_RECORD_ID
        key_record_id = host_dao.HOST_KEY_RECORD_ID
        where = "项目级默认凭据"

    key = secretstore.load_master_key() if master_key is None else master_key

    password_ok, password_value = secretstore.decrypt_or_reason(
        record.password_enc, key, record_id=password_record_id, project_id=project_id
    )
    key_ok, key_path_value = secretstore.decrypt_or_reason(
        record.key_path_enc, key, record_id=key_record_id, project_id=project_id
    )

    if not password_ok and not key_ok:
        # ⚠️ 这里**绝不**回退到另一层：覆盖坏掉却改用项目级默认，会以错误身份登录，
        # 比直接失败更糟（"认证失败"会让人往密码错的方向查）。文案点明坏在哪一层。
        # 变量名带 `_value` 而不是 `password`/`key_path`：这两个分支拿到的是**中文原因**
        # 而不是口令/路径，名字太像值会让人误读成"这里在打印私钥路径"。
        reason = key_path_value if record.key_path_enc else password_value
        raise CredentialUnavailable(
            f"SSH 凭据不可用（{where}）：{reason}；"
            "请检查 IIMS_SECRET_KEY_PATH 与密钥文件是否完好，或重新保存一次凭据"
        )

    if key_ok:
        # 私钥优先：密码此时可能只是"没清掉的历史值"
        return CollectCredentials(
            username=record.username,
            password=None,
            key_path=key_path_value,
            ssh_port=record.port,
        )
    return CollectCredentials(
        username=record.username,
        password=password_value,
        key_path=None,
        ssh_port=record.port,
    )


def _outcome(ip: str, results: list[MetricResult]) -> HostCollectOutcome:
    """把 14 条指标结果收敛成一条 :class:`HostCollectOutcome`。"""
    saved = [r for r in results if r.error is None]
    failed = [r for r in results if r.error is not None]

    if not failed:
        return HostCollectOutcome(ip=ip, ok=True, metrics_saved=len(saved), error=None)
    if saved:
        return HostCollectOutcome(
            ip=ip,
            ok=True,
            metrics_saved=len(saved),
            error=f"部分指标未采集（{len(failed)}/{len(results)} 条失败）：{failed[0].error}",
        )
    return HostCollectOutcome(
        ip=ip,
        ok=False,
        metrics_saved=0,
        error=f"{len(results)} 个指标全部未采集：{failed[0].error}",
    )


def collect_hosts(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: Sequence[str],
    *,
    master_key: bytes | None = None,
    now: datetime | None = None,
    collector: Callable[..., dict[str, list[MetricResult]]] | None = None,
    **collector_kwargs: object,
) -> list[HostCollectOutcome]:
    """采集指定主机的指标并落库。

    只采集**启用**的主机：停用是"不纳入巡检范围"的服务端事实，请求体里手工塞进来的停用 ip
    会被记为一条"已停用，跳过采集"的结果，**不发任何请求**。每台启用主机用自己的凭据
    （主机级覆盖 → 项目级默认）。

    Args:
        scope: 项目作用域。
        conn: SQLite 连接。
        project_id: 项目 slug。
        ips: 要采集的主机 IP（空白项被忽略；顺序不保证）。
        master_key: 主密钥（``None`` = 现读密钥文件）。
        now: 采集时间戳（测试要确定性用）。
        collector: 批量采集实现；``None`` = 默认 `collect_all_hosts`。
            **默认值刻意写成 ``None`` 而不是直接写函数对象**：写成函数对象会在 ``def`` 时把
            它绑死，测试 monkeypatch ``host_collect.collect_all_hosts`` 就不再生效
            （AGENTS.md §2 第 2 条要求测试能注入假采集器、绝不连真网）。
        **collector_kwargs: 透传给 ``collector``（超时、并发、时间预算）。

    Returns:
        **每台被请求的主机一条**结果（顺序与``ips``无关）：启用主机是采集结果，
        停用主机是一条 ``ok=False`` 的跳过说明。

    Raises:
        PermissionError: 越权。
        CredentialUnavailable: 任一启用主机的凭据缺失/不可用——此时**一个请求都不会发出去**
            （先解析完所有凭据再采集，避免"前一半连上了、后一半因缺凭据失败"的半截状态）。
    """
    # `dict.fromkeys` 去重且保序：手工构造的 POST 可以带一堆重复的 `ip=`，不去重就会
    # 把同一台主机采好几轮、往 `host_metrics` 里灌重复行（那张表没有唯一索引兜底）。
    requested = list(dict.fromkeys(ip.strip() for ip in ips if ip and ip.strip()))
    if not requested:
        # 空批次也要验越权，否则"越权 + 没选主机"会静默返回空
        scope.require(project_id)
        return []

    # 只有**启用**的主机才纳入采集范围。刻意在这里再挡一次（而不是只靠页面上不勾）：
    # 手工构造的 POST 也必须挡得住——停用是"不纳入巡检范围"的服务端事实。
    #
    # 判定刻意**只看"有资产行且 enabled=0"**，而不是简单的 ``requested - enabled``：
    # 没登记过的 ip 不在启用集合里，却也不是"停用"（``insert_metrics`` 会自动补一行资产）。
    # 用差集会把"采集一台还没登记的主机"（本文件既有用例）误报成"已停用"，也会让编排层
    # 谎报原因。"停用"必须是真的有那一行、且那一行被关掉了。
    assets = {asset.ip: asset for asset in host_dao.list_assets(scope, conn, project_id)}
    skipped = [ip for ip in requested if ip in assets and not assets[ip].enabled]
    active = [ip for ip in requested if ip not in skipped]

    # 先为每台启用主机解析**各自**的凭据：任一环节不可用都要在**发出请求之前**失败。
    # 逐台调用 resolve_credential 只做两次本地 SQLite 点查（覆盖 + 项目默认），单测友好；
    # 刻意不预取整表再逐台解密——那会把"覆盖 vs 项目默认"的选择逻辑复制出第二份。
    credentials_by_ip = {
        ip: load_credentials(scope, conn, project_id, ip, master_key=master_key)
        for ip in active
    }

    hosts = [
        HostInfo(
            ip=ip,
            type=assets[ip].type if ip in assets else "未知",
            environment=assets[ip].environment if ip in assets else "未知",
            notes=assets[ip].notes if ip in assets else "",
        )
        for ip in active
    ]

    if hosts and collector is None:
        # 在调用方线程读出当前数据库路径，采集线程各自创建短连接。
        db_file = conn.execute(
            "SELECT file FROM pragma_database_list WHERE name = 'main'"
        ).fetchone()[0]

        def verify_host_key(ip: str, port: int, fingerprint: str) -> None:
            if not db_file:
                raise SecurityError("SSH 指纹需要持久化数据库，已停止连接")
            try:
                with closing(db.connect(db_file)) as worker_conn:
                    stored = host_keys_dao.get(scope, worker_conn, project_id, ip, port)
                    if stored is None:
                        if host_keys_dao.replace(
                            scope, worker_conn, project_id, ip, port,
                            expected_revision=0, fingerprint=fingerprint,
                        ):
                            return
                        # 另一连接抢先记录时，按已落库的指纹判定。
                        stored = host_keys_dao.get(scope, worker_conn, project_id, ip, port)
            except (sqlite3.Error, OSError, ValueError):
                raise SecurityError("SSH 主机指纹无法读取或保存，已停止连接，请检查巡检数据库") from None
            if stored != fingerprint:
                raise SecurityError("SSH 主机密钥指纹已变化，已停止连接，请核对并更新主机指纹")

        collector_kwargs["verify_host_key"] = verify_host_key

    # 默认实现**在这里**才取（``collector or collect_all_hosts`` 读的是模块全局），
    # 所以测试 monkeypatch ``host_collect.collect_all_hosts`` 仍然生效；写成函数默认值
    # 就会在 ``def`` 时把原函数绑死。
    results = (
        (collector or collect_all_hosts)(hosts, credentials_by_ip, **collector_kwargs)
        if hosts
        else {}
    )

    outcomes: list[HostCollectOutcome] = [
        HostCollectOutcome(
            ip=ip,
            ok=False,
            metrics_saved=0,
            error="已停用，跳过采集（如需采集请先在列表页启用该主机）",
        )
        for ip in skipped
    ]
    for host in hosts:
        metrics = results.get(host.ip, [])
        outcome = _outcome(host.ip, metrics)
        saved = [(m.metric, m.value, m.text_value) for m in metrics if m.error is None]
        if saved:
            host_dao.insert_metrics(scope, conn, project_id, host.ip, saved, now=now)
        outcomes.append(outcome)
        logger.info(
            "主机 %s 采集落库：成功 %d / 共 %d", host.ip, outcome.metrics_saved, len(metrics)
        )

    return outcomes


@dataclass(frozen=True)
class DispatchResult:
    """一次分流的两个结果桶。

    ``outcomes`` 只装**同步**（SSH）结果与"已停用，跳过采集"；
    ``pending`` 装"已下发、等待主机上报"的 ip。两者**刻意不混**：
    把"已下发"伪装成"成功"会让页面上的成功率说谎，伪装成"失败"会让人去查根本不存在的问题。
    """

    outcomes: list[HostCollectOutcome]
    pending: list[str]


def dispatch_collection(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: Sequence[str],
    *,
    kind: str,
    now: datetime | None = None,
    master_key: bytes | None = None,
    collector: Callable[..., dict[str, list[MetricResult]]] | None = None,
    issue: Callable[..., list[str]] | None = None,
    **collector_kwargs: object,
) -> DispatchResult:
    """**全仓唯一**的"按采集方式分流"入口（手动 / 定时 / 巡检三个调用点都走它）。

    绝不把这段判断抄到调用点：三份 ``if method == 'agent'`` 必然漂移，
    症状是"某条路径把 agent 主机也塞进 SSH 采集"，于是那几台永远报连接失败。

    - ``ssh`` 拨 → :func:`collect_hosts`（原样；``COLLECTION_LOCK`` 仍由调用点持有）；
    - ``agent`` 拨 → :func:`agent_collect.issue_requests`（**只写待采槽，不碰 `host_metrics`**，
      所以不需要那把采集锁）；
    - 停用主机两边都不进（与既有"已停用，跳过采集"的 outcome 一字不差）；
    - 方式是 agent 但**没有令牌**的主机 → 一条明确说明的 outcome（不静默消失）。
    """
    requested = list(dict.fromkeys(ip.strip() for ip in ips if ip and ip.strip()))
    if not requested:
        scope.require(project_id)
        return DispatchResult(outcomes=[], pending=[])

    assets = {asset.ip: asset for asset in host_dao.list_assets(scope, conn, project_id)}
    ssh_ips: list[str] = []
    agent_ips: list[str] = []
    skipped: list[str] = []
    for ip in requested:
        asset = assets.get(ip)
        if asset is not None and not asset.enabled:
            skipped.append(ip)
        elif asset is not None and asset.collection_method == "agent":
            agent_ips.append(ip)
        else:
            ssh_ips.append(ip)

    outcomes: list[HostCollectOutcome] = [
        HostCollectOutcome(
            ip=ip,
            ok=False,
            metrics_saved=0,
            error="已停用，跳过采集（如需采集请先在列表页启用该主机）",
        )
        for ip in skipped
    ]
    if ssh_ips:
        outcomes.extend(
            (collector or collect_hosts)(
                scope, conn, project_id, ssh_ips, master_key=master_key, now=now, **collector_kwargs
            )
        )

    pending: list[str] = []
    if agent_ips:
        pending = (issue or agent_collect.issue_requests)(
            scope, conn, project_id, agent_ips, kind=kind, now=now
        )
        for ip in agent_ips:
            if ip in pending:
                continue
            outcomes.append(
                HostCollectOutcome(
                    ip=ip,
                    ok=False,
                    metrics_saved=0,
                    error="该主机是上报模式但还没有令牌：请在主机详情页生成上报令牌后再采集",
                )
            )
    return DispatchResult(outcomes=outcomes, pending=pending)
