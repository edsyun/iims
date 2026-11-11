"""iims_server/dao/rocketmq_clusters.py — RocketMQ 集群 DAO：`rocketmq_cluster`（集群配置，
表为唯一权威）/ `rocketmq_cluster_credential`（KubeSphere token + Dashboard 专用账号，P1 的
B1 消费）/ `rocketmq_check`（巡检轮次结论，车道 a 独有）/ `rocketmq_metrics`（定时车道裸指标）。

**scope 约束**：所有按项目取数的函数把 ``scope`` 放在第一个位置参数且不给默认值——
漏传即 ``TypeError``（防线 1，`tests/test_server_memberships.py` 自动扫描本模块）。

三条既有约定（与 `flink_links` 同款）：

1. **时间戳走 `models.now_text()`**（本地时区 + 偏移）；窗口过滤是字符串比较。
2. **秘密只存密文**：`ks_token_enc` / `dashboard_password_enc` 走 `secretstore`，
   AAD record_id 绑 **cluster_id 本身**——把密文搬给别的集群会响亮解密失败。
3. **车道 a 落库边界**：`rocketmq_check` 只由巡检轮次写（``run_id NOT NULL``，参数就是
   `rocketmq_verdict.MqCheck`）；`rocketmq_metrics` 只装**裸值**（含 `lane_*` 健康位，
   设计 §6.1），任何调用点传进来带结论字段的字典都是违规。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime

from .. import db, secretstore
from ..models import now_text
from ..rocketmq_verdict import MqCheck
from .projects import SecretKeyUnavailableError
from .scope import Scope

__all__ = [
    "RocketmqCluster",
    "ClusterCredential",
    "parse_endpoint_list",
    "parse_pv_paths",
    "list_clusters",
    "get_cluster",
    "create_cluster",
    "update_cluster",
    "delete_cluster",
    "set_enabled",
    "get_credential",
    "upsert_credential",
    "insert_check",
    "latest_check",
    "list_checks",
    "insert_metrics",
]


def parse_endpoint_list(text: str) -> list[str]:
    """逗号/空白分隔的端点串 → 去重且保序的列表（`nodeport_endpoints` 等共用）。

    DAO 层只做**拆分**，不做格式校验（那是路由层的事）；空串返回空列表。
    """
    seen: dict[str, None] = {}
    for piece in (text or "").replace(";", ",").replace("|", ",").split(","):
        piece = piece.strip()
        if piece:
            seen.setdefault(piece, None)
    return list(seen)


def parse_pv_paths(text: str) -> list[dict]:
    """`pv_paths` 表单原文 → JSON 行清单。

    每行 ``host|路径[|fs]``（``fs`` = ``dir`` 目录型 / ``fs`` 独立文件系统，来自人工取证，
    设计 §5.1 第 4 步）；空行、`#` 注释行与**缺路径的行**跳过（host 单独一行无法构成
    采集目标，静默吞掉会让人以为登记成功了）。返回可 JSON 序列化的字典列表。
    """
    rows: list[dict] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [piece.strip() for piece in line.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            continue
        fs = parts[2] if len(parts) > 2 else ""
        rows.append({
            "host": parts[0],
            "path": parts[1],
            "fs": fs if fs in ("dir", "fs") else "",
        })
    return rows


class RocketmqCluster:
    """一个 RocketMQ 集群的配置读模型。

    ``enabled`` / ``id`` 等承重字段**不给默认值**（与 `FlinkLink` 同一理由）：
    某个 ``SELECT`` 忘了带列时宁可在这里响亮失败，也不要静默退回把停用集群
    伪装成启用。
    """

    __slots__ = (
        "id", "name", "ks_api_url", "dashboard_url", "nodeport_endpoints",
        "namespace", "pv_paths", "broker_groups", "pv_hosts", "core_topics",
        "core_consumer_groups", "expected_broker_groups", "r20_business_impact",
        "enabled",
        "created_at", "updated_at",
    )

    def __init__(
        self,
        id: str,  # noqa: A002
        name: str,
        ks_api_url: str,
        dashboard_url: str,
        nodeport_endpoints: str,
        namespace: str,
        pv_paths: str,
        broker_groups: str,
        pv_hosts: str,
        core_topics: str,
        core_consumer_groups: str,
        expected_broker_groups: int,
        r20_business_impact: bool,
        enabled: bool,
        created_at: str,
        updated_at: str,
    ) -> None:
        self.id = id
        self.name = name
        self.ks_api_url = ks_api_url
        self.dashboard_url = dashboard_url
        self.nodeport_endpoints = nodeport_endpoints
        self.namespace = namespace
        self.pv_paths = pv_paths
        self.broker_groups = broker_groups
        self.pv_hosts = pv_hosts
        self.core_topics = core_topics
        self.core_consumer_groups = core_consumer_groups
        self.expected_broker_groups = expected_broker_groups
        self.r20_business_impact = r20_business_impact
        self.enabled = enabled
        self.created_at = created_at
        self.updated_at = updated_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RocketmqCluster":
        return cls(
            id=row["id"],
            name=row["name"],
            ks_api_url=row["ks_api_url"] or "",
            dashboard_url=row["dashboard_url"] or "",
            nodeport_endpoints=row["nodeport_endpoints"] or "",
            namespace=row["namespace"] or "rocketmq",
            pv_paths=row["pv_paths"] or "[]",
            broker_groups=row["broker_groups"] or "{}",
            pv_hosts=row["pv_hosts"] or "[]",
            core_topics=row["core_topics"] or "[]",
            core_consumer_groups=row["core_consumer_groups"] or "[]",
            expected_broker_groups=int(row["expected_broker_groups"] or 0),
            r20_business_impact=bool(row["r20_business_impact"]),
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def nodeport_list(self) -> list[str]:
        """NodePort 探测端点列表（``host:port``，R20 每轮全探）。"""
        return parse_endpoint_list(self.nodeport_endpoints)

    def pv_path_rows(self) -> list[dict]:
        """`pv_paths` JSON → 字典列表（空/坏 JSON 返回空列表，绝不抛）。"""
        try:
            value = json.loads(self.pv_paths or "[]")
        except ValueError:
            return []
        return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []

    def pv_host_list(self) -> list[str]:
        """PV 所在宿主机列表——**从 `pv_paths` 派生**（单一来源，避免与 pv_hosts 列漂移）。"""
        hosts: list[str] = []
        for row in self.pv_path_rows():
            host = str(row.get("host") or "")
            if host and host not in hosts:
                hosts.append(host)
        return hosts

    def core_topic_list(self) -> list[str]:
        try:
            value = json.loads(self.core_topics or "[]")
        except ValueError:
            return []
        return [str(item) for item in value if item] if isinstance(value, list) else []

    def core_consumer_group_list(self) -> list[str]:
        try:
            value = json.loads(self.core_consumer_groups or "[]")
        except ValueError:
            return []
        return [str(item) for item in value if item] if isinstance(value, list) else []


@dataclass(frozen=True)
class ClusterCredential:
    """集群凭据的**密文**读模型（``""`` = 未设置，绝不持明文）。"""

    dashboard_user: str
    ks_token_enc: str
    dashboard_password_enc: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ClusterCredential":
        return cls(
            dashboard_user=row["dashboard_user"] or "",
            ks_token_enc=row["ks_token_enc"] or "",
            dashboard_password_enc=row["dashboard_password_enc"] or "",
            updated_at=row["updated_at"],
        )


# ---------- 内部助手 ----------

def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise PermissionError(f"项目不存在：{project_id}")


def _ts(now: datetime | None) -> str:
    return now_text(now)


def _require_cluster(conn: sqlite3.Connection, project_id: str, cluster_id: str) -> None:
    """集群必须已登记：否则撞复合外键的报错不可操作，先自己抛中文错。"""
    if conn.execute(
        "SELECT 1 FROM rocketmq_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
    ).fetchone() is None:
        raise PermissionError(f"集群不存在：{cluster_id}")


# ---------- 集群 CRUD ----------

def list_clusters(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, only_enabled: bool = False
) -> list[RocketmqCluster]:
    """项目的全部集群（列表页口径）；``only_enabled=True`` 供采集/报告使用（停用不巡）。"""
    scope.require(project_id)
    sql = "SELECT * FROM rocketmq_cluster WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY name", (project_id,)).fetchall()
    return [RocketmqCluster.from_row(row) for row in rows]


def get_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> RocketmqCluster | None:
    """按 (项目, 集群 id) 取一条；越权抛 ``PermissionError``，不存在返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM rocketmq_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
    ).fetchone()
    return RocketmqCluster.from_row(row) if row is not None else None


def create_cluster(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    ks_api_url: str,
    dashboard_url: str = "",
    nodeport_endpoints: str = "",
    namespace: str = "rocketmq",
    pv_paths: str = "[]",
    broker_groups: str = "{}",
    pv_hosts: str = "[]",
    core_topics: str = "[]",
    core_consumer_groups: str = "[]",
    expected_broker_groups: int = 0,
    r20_business_impact: bool = False,
    enabled: bool = True,
    now: datetime | None = None,
) -> RocketmqCluster:
    """新增集群；``name`` 项目内唯一（``UNIQUE (scope, name)``，重复抛 ``ValueError``）。

    ``expected_broker_groups`` 是预期分组形状的组数（设计 §6：配置只存预期形状，
    Pod 名与节点每轮现算）；``0`` = 未录入（R4 不做组数比对，只查组内配对完整性）。
    """
    scope.require(project_id)
    cluster_id = uuid.uuid4().hex
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO rocketmq_cluster (scope, id, name, ks_api_url, dashboard_url,"
                " nodeport_endpoints, namespace, pv_paths, broker_groups, pv_hosts,"
                " core_topics, core_consumer_groups, expected_broker_groups,"
                " r20_business_impact, enabled, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id, cluster_id, name, ks_api_url, dashboard_url,
                    nodeport_endpoints, namespace, pv_paths, broker_groups, pv_hosts,
                    core_topics, core_consumer_groups, int(expected_broker_groups),
                    int(bool(r20_business_impact)), int(bool(enabled)), ts, ts,
                ),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名集群已存在：{name}") from exc
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"项目不存在：{project_id}") from exc
        raise
    return get_cluster(scope, conn, project_id, cluster_id)  # type: ignore[return-value]


def update_cluster(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    name: str,
    ks_api_url: str,
    dashboard_url: str,
    nodeport_endpoints: str,
    namespace: str,
    pv_paths: str,
    broker_groups: str,
    pv_hosts: str,
    core_topics: str,
    core_consumer_groups: str,
    expected_broker_groups: int,
    r20_business_impact: bool,
    enabled: bool,
    now: datetime | None = None,
) -> RocketmqCluster:
    """整行更新集群配置（表单提交口径：所有可编辑字段一次写入）。"""
    scope.require(project_id)
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            conn.execute(
                "UPDATE rocketmq_cluster SET name=?, ks_api_url=?, dashboard_url=?,"
                " nodeport_endpoints=?, namespace=?, pv_paths=?, broker_groups=?, pv_hosts=?,"
                " core_topics=?, core_consumer_groups=?, expected_broker_groups=?,"
                " r20_business_impact=?, enabled=?, updated_at=? WHERE scope=? AND id=?",
                (
                    name, ks_api_url, dashboard_url, nodeport_endpoints, namespace,
                    pv_paths, broker_groups, pv_hosts, core_topics, core_consumer_groups,
                    int(expected_broker_groups), int(bool(r20_business_impact)),
                    int(bool(enabled)),
                    ts, project_id, cluster_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名集群已存在：{name}") from exc
        raise
    return get_cluster(scope, conn, project_id, cluster_id)  # type: ignore[return-value]


def delete_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> bool:
    """删除集群；凭据行由复合外键级联清掉。历史 `rocketmq_check` / `rocketmq_metrics` 保留
    （它们对 `project(slug)` 建外键、不对 cluster 建——配置删除不该毁掉巡检历史）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM rocketmq_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
        )
    return cursor.rowcount > 0


def set_enabled(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str, *,
    enabled: bool, now: datetime | None = None,
) -> bool:
    """启用/停用一个集群（停用 = 定时车道与巡检轮次都不再采集）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE rocketmq_cluster SET enabled = ?, updated_at = ?"
            " WHERE scope = ? AND id = ?",
            (int(bool(enabled)), _ts(now), project_id, cluster_id),
        )
    return cursor.rowcount > 0


# ---------- 凭据（KubeSphere token + Dashboard 专用账号） ----------

def get_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> ClusterCredential | None:
    """取集群凭据（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM rocketmq_cluster_credential WHERE scope = ? AND cluster_id = ?",
        (project_id, cluster_id),
    ).fetchone()
    return ClusterCredential.from_row(row) if row is not None else None


def upsert_credential(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    dashboard_user: str,
    ks_token: str | None,
    dashboard_password: str | None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> ClusterCredential:
    """写入集群凭据；返回写入后的密文行。

    ``ks_token`` / ``dashboard_password`` 各自三态（与 `flink_links.upsert_credential`
    完全同构）：``None`` = 不修改保留现有密文；``""`` = 显式清空；其它 = 加密落库
    （AAD record_id 绑 cluster_id，搬运会响亮失败）。要写非空密文而密钥不可读时抛
    `SecretKeyUnavailableError`——**绝不**退化成写空串。
    """
    scope.require(project_id)
    ts = _ts(now)

    key: bytes | None = None
    if (ks_token not in (None, "")) or (dashboard_password not in (None, "")):
        # 只有真的要加密时才读密钥；且**留在事务之外**（load_master_key 是文件 I/O，
        # 不能攥着 BEGIN IMMEDIATE 的写锁去读盘——与 flink_links 同一条纪律）。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密集群凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            existing = conn.execute(
                "SELECT * FROM rocketmq_cluster_credential WHERE scope = ? AND cluster_id = ?",
                (project_id, cluster_id),
            ).fetchone()
            current = existing if existing is not None else None
            current_token = current["ks_token_enc"] if current is not None else ""
            current_password = current["dashboard_password_enc"] if current is not None else ""
            if ks_token is None:
                new_token = current_token
            elif ks_token == "":
                new_token = ""
            else:
                new_token = secretstore.encrypt_secret(
                    ks_token, key, record_id=cluster_id, project_id=project_id
                )
            if dashboard_password is None:
                new_password = current_password
            elif dashboard_password == "":
                new_password = ""
            else:
                new_password = secretstore.encrypt_secret(
                    dashboard_password, key, record_id=cluster_id, project_id=project_id
                )
            if existing is None:
                conn.execute(
                    "INSERT INTO rocketmq_cluster_credential"
                    " (scope, cluster_id, dashboard_user, ks_token_enc,"
                    "  dashboard_password_enc, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (project_id, cluster_id, dashboard_user, new_token, new_password, ts),
                )
            else:
                conn.execute(
                    "UPDATE rocketmq_cluster_credential SET dashboard_user=?, ks_token_enc=?,"
                    " dashboard_password_enc=?, updated_at=? WHERE scope=? AND cluster_id=?",
                    (dashboard_user, new_token, new_password, ts, project_id, cluster_id),
                )
            row = conn.execute(
                "SELECT * FROM rocketmq_cluster_credential WHERE scope = ? AND cluster_id = ?",
                (project_id, cluster_id),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"集群不存在：{cluster_id}") from exc
        raise
    return ClusterCredential.from_row(row)


# ---------- 巡检轮次结论（rocketmq_check，车道 a 独有） ----------

def insert_check(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    run_id: int,
    check: MqCheck,
    now: datetime | None = None,
) -> int:
    """落一条轮次结论；返回行 id。**只由巡检轮次调用**（``run_id`` 承重，无默认）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO rocketmq_check (scope, cluster_id, run_id, collected_at, verdict,"
            " severity, metrics_json, warnings_json, alerts_json, fail_reasons_json,"
            " messages_json, actions_json, state_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id, cluster_id, int(run_id), _ts(now), check.verdict, check.severity,
                json.dumps(check.metrics, ensure_ascii=False),
                json.dumps(check.warnings, ensure_ascii=False),
                json.dumps(check.alerts, ensure_ascii=False),
                json.dumps(check.fail_reasons, ensure_ascii=False),
                json.dumps(check.messages, ensure_ascii=False),
                json.dumps(check.actions, ensure_ascii=False),
                json.dumps(check.state, ensure_ascii=False),
            ),
        )
    return int(cursor.lastrowid or 0)


def _check_from_row(row: sqlite3.Row) -> MqCheck:
    """把 `rocketmq_check` 行还原成 `MqCheck`（``verdict(prior=…)`` 的跨轮状态来源）。"""
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
        state = json.loads(row["state_json"] or "{}")
    except ValueError:
        metrics, state = {}, {}
    return MqCheck(
        verdict=row["verdict"],
        severity=row["severity"],
        metrics=metrics if isinstance(metrics, dict) else {},
        warnings=list(_load_list(row["warnings_json"])),
        alerts=list(_load_list(row["alerts_json"])),
        messages=list(_load_list(row["messages_json"])),
        actions=list(_load_list(row["actions_json"])),
        fail_reasons=list(_load_list(row["fail_reasons_json"])),
        state=state if isinstance(state, dict) else {},
    )


def _load_list(text: str | None) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def latest_check(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> MqCheck | None:
    """该集群**最近一条**轮次结论（``verdict(prior=…)`` 的 prior）；没有返回 ``None``。

    并列破序用 ``id DESC``（``now_text`` 只到秒，同一秒两轮时只按时间排序是未定义的）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM rocketmq_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, cluster_id),
    ).fetchone()
    return _check_from_row(row) if row is not None else None


def list_checks(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str, *,
    limit: int = 20,
) -> list[MqCheck]:
    """该集群最近 N 条轮次结论（**最新在前**；集群详情页用）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM rocketmq_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, cluster_id, int(limit)),
    ).fetchall()
    return [_check_from_row(row) for row in rows]


def list_checks_for_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    run_id: int,
) -> list[tuple[str, MqCheck]]:
    """某一轮次写入的全部集群结论，``[(集群名, check), …]``（按写入顺序）。

    报告重建路径专用（``executor.read_run_report``）：``rocketmq_check.run_id`` 无外键
    （刻意的，0023 注释），清理轮次不会带走它们，所以按 run_id 查是唯一入口。
    集群名 LEFT JOIN `rocketmq_cluster` 现取——集群在该轮之后被删掉时回落
    ``cluster_id``（名字没了但结论还得展示）；排序按 ``ck.id`` 即写入顺序，与当轮
    装配的 `executor._rocketmq_report_payload` 顺序一致。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT COALESCE(c.name, ck.cluster_id) AS cluster_name, ck.*"
        " FROM rocketmq_check ck"
        " LEFT JOIN rocketmq_cluster c ON c.scope = ck.scope AND c.id = ck.cluster_id"
        " WHERE ck.scope = ? AND ck.run_id = ?"
        " ORDER BY ck.id",
        (project_id, int(run_id)),
    ).fetchall()
    return [(row["cluster_name"], _check_from_row(row)) for row in rows]


# ---------- 定时车道裸指标（rocketmq_metrics） ----------

def insert_metrics(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    numeric: dict[str, float],
    *,
    now: datetime | None = None,
) -> int:
    """落一条定时车道的**裸指标**快照；返回行 id。

    参数名刻意叫 ``numeric``（= `rocketmq_verdict.numeric_metrics()` 的返回值 +
    `lane_*` 健康位）：编排层把整个 raw 传进来这里也不会收——本函数只写数字字典，
    结论字段（verdict/severity/…）在表结构上就不存在。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO rocketmq_metrics (scope, cluster_id, collected_at, metrics_json)"
            " VALUES (?, ?, ?, ?)",
            (project_id, cluster_id, ts, json.dumps(numeric, ensure_ascii=False)),
        )
    return int(cursor.lastrowid or 0)
