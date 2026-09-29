"""iims_server/agent_collect.py — 主机上报通道的**编排层**（令牌 / 心跳 / 受理 / 下发）。

夹在 `agent_protocol`（纯编解码）、`dao/host_agent`（纯 SQL）、`collector`（纯解析）与
`web/routes_agent`（纯 HTTP）之间，放它们都不该管的事：

1. **令牌**：生成 / 轮换 / 吊销 / 鉴权。**只存 sha256**，明文只在 `generate_token` 的
    返回值里活一次（页面刷新即不可再见）；日志只打项目与 ip。
2. **心跳判定**：谁能采、谁不能采，判定优先级是**闭集**（disabled → method_not_agent →
    agent_outdated → 有待采请求 → no_request），要采时用 `COLLECTION_COMMANDS` 渲染命令清单。
3. **受理上报**：把主机的原始输出翻译成 `MetricResult`（**复用** `parse_metric_output`），
    再交给 `dao/host_agent.finish_report` 与"消费待采请求"**同事务**落库。

**服务端仍是调度唯一权威**：主机侧没有自己的时刻表，什么时候采由这里发。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .agent_protocol import HeartbeatRequest, ReportRequest
from .collector.ssh_collector import (
    COLLECTION_COMMANDS,
    MetricResult,
    parse_metric_output,
)
from .dao import host_agent as agent_dao
from .dao import host_monitor as host_dao
from .dao.scope import Scope
from .models import now_text, parse_text

__all__ = [
    "AGENT_HEARTBEAT_SECONDS",
    "AGENT_MIN_VERSION",
    "AGENT_MAX_BODY_BYTES",
    "AGENT_REQUEST_KINDS",
    "AGENT_REQUEST_TTL_SECONDS",
    "AGENT_STALE_HOURS",
    "TOKEN_PREFIX",
    "AgentIdentity",
    "HeartbeatPlan",
    "ReportOutcome",
    "ReportRejected",
    "TokenIssued",
    "accept_report",
    "authenticate",
    "generate_token",
    "hash_token",
    "heartbeat",
    "issue_requests",
    "is_stale",
    # 从 collector 转出：两条通道共用同一个解析函数，"只有一个"这条要能一眼看到
    "parse_metric_output",
    "revoke_token",
]

logger = logging.getLogger(__name__)

#: 心跳周期（秒）。下发给主机，也决定"立即采集"的最迟响应时间：1 分钟。
AGENT_HEARTBEAT_SECONDS = 60
#: 待采请求的有效期（秒）。6 小时 = 主机断电/维护窗口错过当天时刻，开机后仍能补上；
#: 同一天的定时请求与手动请求**互相覆盖**（单槽，不排队）。
AGENT_REQUEST_TTL_SECONDS = 6 * 3600
#: 展示用的「逾期未上报」阈值（小时）：一天 + 2 小时容差。
#: **只用于页面黄标**，绝不进 `core/host_thresholds.host_verdict`（不改变任何红黄牌定级）。
AGENT_STALE_HOURS = 26
#: 服务端要求的最低 agent 版本（十进制整数比较；空值/非数字视为过旧）。
AGENT_MIN_VERSION = 1
#: 上报/心跳请求体上限（字节）。超限 413，不解析。
AGENT_MAX_BODY_BYTES = 1024 * 1024
#: 待采请求的 kind 闭集（`manual` = 页面上点的「立即采集/一键采集」，`scheduled` = 定时）。
AGENT_REQUEST_KINDS = ("manual", "scheduled")
#: 令牌前缀（便于在日志/配置里一眼认出它是什么，也便于将来加前缀扫描护栏）。
TOKEN_PREFIX = "iims_agent_"


@dataclass(frozen=True)
class AgentIdentity:
    """已通过令牌鉴权的主机身份（**不含令牌明文**）。"""

    project_id: str
    ip: str


@dataclass(frozen=True)
class TokenIssued:
    """一次令牌生成的返回值：``token`` 是**明文**，只在这一刻存在。"""

    token: str
    created_at: str


def hash_token(token: str) -> str:
    """令牌 → 落库用的 sha256 十六进制串。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str, *, now: datetime | None = None
) -> TokenIssued:
    """生成（或轮换）令牌：返回**明文一次**；库里只留哈希，同时把主机切到 agent 方式。"""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    agent_dao.upsert_token(
        scope, conn, project_id, ip, token_hash=hash_token(token), now=now
    )
    logger.info("主机 %s（项目 %s）已生成上报令牌", ip, project_id)
    return TokenIssued(token=token, created_at=now_text(now))


def revoke_token(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> bool:
    """吊销令牌并把采集方式切回 ssh（同一事务，见 DAO 的说明）。"""
    removed = agent_dao.clear_token(scope, conn, project_id, ip)
    if removed:
        logger.info("主机 %s（项目 %s）的上报令牌已吊销", ip, project_id)
    return removed


def authenticate(conn: sqlite3.Connection, token: str) -> AgentIdentity | None:
    """令牌 → 身份；**只读**（心跳的时间戳由 `heartbeat` 写）。

    失败一律返回 ``None``（路由转 401 并给统一文案）：**不区分**"令牌不存在"与"主机已被删除"，
    因为后者会让攻击者知道某个令牌曾经存在。
    """
    token = (token or "").strip()
    if not token:
        return None
    state = agent_dao.find_by_token_hash(conn, hash_token(token))
    if state is None:
        return None
    return AgentIdentity(project_id=state.scope, ip=state.ip)


# ---------- 心跳、下发与受理 ----------


@dataclass(frozen=True)
class HeartbeatPlan:
    """一次心跳的答复：要采就带待采请求与**命令清单**，不采就带闭集里的原因。"""

    collect: bool
    reason: str = ""
    request_id: str = ""
    expires_at: str = ""
    metrics: tuple[tuple[str, str], ...] = ()


#: 心跳"不采"的原因闭集（页面与主机日志都直接显示，所以是稳定的英文标识）。
_HEARTBEAT_REASONS = ("disabled", "method_not_agent", "agent_outdated", "no_request")


class ReportRejected(Exception):
    """上报被拒（HTTP 层用它决定状态码）：``status`` + 中文原因。"""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


@dataclass(frozen=True)
class ReportOutcome:
    """一次受理的结果：写进库的条数、未采集的条数、以及给主机日志看的中文摘要。"""

    saved: int
    failed: int
    error: str = ""


def _parse_version(text: str) -> int | None:
    """agent 版本号 → 整数；空值/非数字返回 ``None``（视为过旧）。"""
    try:
        return int((text or "").strip())
    except ValueError:
        return None


def heartbeat(
    scope: Scope,
    conn: sqlite3.Connection,
    identity: AgentIdentity,
    request: HeartbeatRequest,
    *,
    now: datetime | None = None,
) -> HeartbeatPlan:
    """一次心跳：写心跳时间戳 → 判定"能不能采" → 要采就渲染命令清单。

    判定优先级是**闭集**（先命中先返回）：``disabled`` → ``method_not_agent`` →
    ``agent_outdated`` → 有未过期的待采请求 → ``no_request``。
    "停用优先"这条尤其重要：停用 = 不纳入巡检范围（服务端事实），它压过一切。
    """
    scope.require(identity.project_id)
    agent_dao.set_heartbeat(
        scope, conn, identity.project_id, identity.ip,
        agent_version=request.agent_version, now=now,
    )

    asset = host_dao.get_asset(scope, conn, identity.project_id, identity.ip)
    if asset is None or not asset.enabled:
        return HeartbeatPlan(collect=False, reason="disabled")
    if asset.collection_method != "agent":
        return HeartbeatPlan(collect=False, reason="method_not_agent")
    version = _parse_version(request.agent_version)
    if version is None or version < AGENT_MIN_VERSION:
        logger.info(
            "主机 %s 的 agent 版本过旧（%s），不下发采集", identity.ip, request.agent_version or "空"
        )
        return HeartbeatPlan(collect=False, reason="agent_outdated")

    state = agent_dao.get_agent(scope, conn, identity.project_id, identity.ip)
    if state is None or not state.pending:
        return HeartbeatPlan(collect=False, reason="no_request")
    if parse_text(state.request_expires_at) is None or not _not_expired(state.request_expires_at, now):
        return HeartbeatPlan(collect=False, reason="no_request")
    return HeartbeatPlan(
        collect=True,
        request_id=state.request_id,
        expires_at=state.request_expires_at,
        metrics=tuple((spec.name, spec.command) for spec in COLLECTION_COMMANDS),
    )


def _not_expired(expires_at: str, now: datetime | None) -> bool:
    """`request_expires_at` 是否还在未来（字符串比较，两端口径都是 `now_text`）。"""
    reference = now or datetime.now(timezone.utc).astimezone()
    return expires_at > now_text(reference)


def issue_requests(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: list[str],
    *,
    kind: str,
    now: datetime | None = None,
) -> list[str]:
    """为这些主机写下待采请求（**总是覆盖**旧槽），返回**真正写成功**的 ip 列表。

    写不进去的两种情形：没生成过令牌（`token_hash = ''`）、主机不存在。
    调用方（`host_collect.dispatch_collection`）据此把它们报成"还没生成令牌"，
    而不是静默消失。
    """
    if kind not in AGENT_REQUEST_KINDS:
        raise ValueError(f"未知的采集请求类型：{kind}（只支持 {AGENT_REQUEST_KINDS}）")
    scope.require(project_id)
    reference = now or datetime.now(timezone.utc).astimezone()
    expires_at = now_text(reference + timedelta(seconds=AGENT_REQUEST_TTL_SECONDS))
    issued: list[str] = []
    for ip in ips:
        if agent_dao.set_request(
            scope, conn, project_id, ip,
            request_id=uuid4().hex, kind=kind, expires_at=expires_at, now=reference,
        ):
            issued.append(ip)
        else:
            logger.info("主机 %s 没有上报令牌，跳过下发（项目 %s）", ip, project_id)
    return issued


def _summarize(failed: list[MetricResult]) -> str:
    """失败摘要（**不含任何凭据/命令原文**，只带指标名与第一句原因）。"""
    return f"{len(failed)} 个指标未采集：{failed[0].error}"


def accept_report(
    scope: Scope,
    conn: sqlite3.Connection,
    identity: AgentIdentity,
    request: ReportRequest,
    *,
    now: datetime | None = None,
) -> ReportOutcome:
    """受理一次上报：校验 → 解析（**复用 SSH 通道的解析函数**）→ 与消费请求同事务落库。

    三条规则：

    1. **未知指标名整批拒绝**（400）：脏数据进来会污染报告，且事后无法分辨；
    2. **缺失的指标补 `"主机未返回该指标"`**：报告要说真话，而不是"这台机器没这个指标"；
    3. **单向降级**：部分失败不影响其余指标的落库（AGENTS.md §4 第 2 条）。

    Raises:
        ReportRejected: 403（主机已停用）/ 400（未知指标）/ 409（请求不存在、已过期、已消费）。
    """
    scope.require(identity.project_id)
    asset = host_dao.get_asset(scope, conn, identity.project_id, identity.ip)
    if asset is None or not asset.enabled:
        raise ReportRejected(403, "该主机已停用或不存在：停用期间不接受上报（历史数据保留）")

    specs = {spec.name: spec for spec in COLLECTION_COMMANDS}
    unknown = sorted({item.name for item in request.results if item.name not in specs})
    if unknown:
        raise ReportRejected(
            400,
            f"未知的指标名：{', '.join(unknown)}（本服务端只接受 {len(specs)} 个指标，"
            "命令清单由心跳下发）",
        )

    seen: set[str] = set()
    results: list[MetricResult] = []
    for item in request.results:
        if item.name in seen:
            # 同一次上报里的重复指标行：只认第一条（否则一轮就灌两行）
            continue
        seen.add(item.name)
        # **关键字传参**：`stdout` / `stderr` 顺序传反是**静默错误**（对 allow_empty 的文本指标
        # 会得到"成功但空值"，告警清单被悄悄丢掉），而线协议数据类的字段序恰好与解析函数不同。
        results.append(
            parse_metric_output(
                identity.ip,
                specs[item.name],
                stdout=item.stdout,
                stderr=item.stderr,
                exit_code=item.exit_code,
            )
        )
    for spec in COLLECTION_COMMANDS:
        if spec.name not in seen:
            results.append(
                MetricResult(ip=identity.ip, metric=spec.name, error="主机未返回该指标")
            )

    failed = [item for item in results if item.error is not None]
    saved_rows = [(item.metric, item.value, item.text_value) for item in results if item.error is None]
    error = _summarize(failed) if failed else ""
    try:
        saved = agent_dao.finish_report(
            scope, conn, identity.project_id, identity.ip,
            request_id=request.request_id, metrics=saved_rows, error=error, now=now,
        )
    except agent_dao.ReportConflict as exc:
        raise ReportRejected(409, str(exc)) from exc
    logger.info(
        "主机 %s 上报受理：成功 %d / 失败 %d（项目 %s）",
        identity.ip, len(saved_rows), len(failed), identity.project_id,
    )
    return ReportOutcome(saved=saved, failed=len(failed), error=error)


def is_stale(state: agent_dao.AgentState, *, now: datetime | None = None) -> bool:
    """展示用：这台上报主机多久没上报了（`last_report_at` 为空 = 从未上报 ⇒ 逾期）。

    **只喂页面黄标**：绝不参与 `host_verdict` 的红黄牌定级（设计 §6 第 6 条）。
    """
    # 与 models._now 同逻辑：naive 按本地时间补时区，与 parse_text 返回的 aware 可比较
    reference = _as_local(now) if now is not None else datetime.now().astimezone()
    last = parse_text(state.last_report_at)
    if last is None:
        return True
    return last < reference - timedelta(hours=AGENT_STALE_HOURS)


def _as_local(moment: datetime) -> datetime:
    """naive 按本地时间补时区（与 models._as_local 同语义）。"""
    return moment.astimezone() if moment.tzinfo is None else moment
