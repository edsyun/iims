"""iims_server/dao/k8s_clusters.py — K8s 集群 DAO：`k8s_cluster`（集群连接与范围配置，
表为唯一权威）/ `k8s_expect_empty` / `k8s_entry_service`（人工事实白名单，判定层抑制
规则 1 与 K17 的配置事实）/ `k8s_cluster_credential`（只读 SA token 密文）/
`k8s_check`（巡检轮次命中集，车道 a 独有）/ `k8s_metrics`（定时车道裸指标）。

**scope 约束**：所有按项目取数的函数把 ``scope`` 放在第一个位置参数且不给默认值——
漏传即 ``TypeError``（防线 1，`tests/test_server_memberships.py` 自动扫描本模块）。

四条既有约定（与 `rocketmq_clusters` / `flink_links` 同款）：

1. **时间戳走 `models.now_text()`**（本地时区 + 偏移）；窗口过滤是字符串比较。
2. **秘密只存密文**：`token_enc` 走 `secretstore`，AAD record_id 绑 **cluster_id 本身**
   ——把密文搬给别的集群会响亮解密失败。
3. **车道 a 落库边界（与 RocketMQ 刻意不同的一处）**：`k8s_check` **只存命中集**
   （`hits_json`）与 `fail_keys_fingerprint`，**没有 verdict / severity 列**——
   `k8s_verdict` 模块约束 1（档位与 verdict 一律现算、不入库）。任何读取方重建结论的
   唯一入口是 `k8s_verdict.derive_status()`，本模块的 `_check_from_row` 是唯一调用点；
   `fail_keys` 取集群**当前**口径，指纹不一致（口径变更过）由读取方标注，DAO 不猜。
4. `k8s_metrics` 只装**裸值**（含 `lane_*` 健康位）：任何调用点传进来带结论字段的
   字典都是违规。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime

from .. import db, secretstore
from ..k8s_verdict import (
    K8S_FAIL_KEYS,
    K8sCheck,
    K8sScopeConfig,
    derive_status,
    fail_keys_fingerprint,
)
from ..models import now_text
from .projects import SecretKeyUnavailableError
from .scope import Scope

__all__ = [
    "K8sCluster",
    "ClusterCredential",
    "CheckRow",
    "parse_ident_list",
    "list_clusters",
    "get_cluster",
    "create_cluster",
    "update_cluster",
    "delete_cluster",
    "set_enabled",
    "list_expect_empty",
    "list_entry_services",
    "replace_expect_empty",
    "replace_entry_services",
    "scope_config_for",
    "fail_keys_for",
    "get_credential",
    "upsert_credential",
    "insert_check",
    "latest_check_row",
    "list_check_rows",
    "list_check_rows_for_run",
    "insert_metrics",
]


def parse_ident_list(text: str) -> list[str]:
    """多行文本 → 三段式标识列表（去重保序；`k8s_expect_empty` / `k8s_entry_service` 共用）。

    每行一条 `工作空间/命名空间/名称`（两段式 `命名空间/名称` 也合法——
    `k8s_verdict.split_entry_ident` 的输入契约）；空行与 `#` 注释行跳过。
    DAO 层只做**拆分**，不做段数校验（那是路由层的事）。
    """
    seen: dict[str, None] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        seen.setdefault(line, None)
    return list(seen)


class K8sCluster:
    """一个 K8s 集群的配置读模型。

    ``enabled`` / ``id`` 等承重字段**不给默认值**（与 `RocketmqCluster` 同一理由）：
    某个 ``SELECT`` 忘了带列时宁可在这里响亮失败，也不要静默退回把停用集群
    伪装成启用。
    """

    __slots__ = (
        "id", "name", "base_url", "auth_mode", "monitoring_namespace",
        "prometheus_service", "prometheus_port", "deadline_seconds",
        "expected_master_count", "expected_worker_count", "event_window_seconds",
        "fail_keys_json", "in_scope_json", "token_file_path",
        "enabled", "created_at", "updated_at",
    )

    def __init__(
        self,
        id: str,  # noqa: A002
        name: str,
        base_url: str,
        auth_mode: str,
        monitoring_namespace: str,
        prometheus_service: str,
        prometheus_port: int,
        deadline_seconds: float,
        expected_master_count: int | None,
        expected_worker_count: int | None,
        event_window_seconds: float,
        fail_keys_json: str,
        in_scope_json: str,
        token_file_path: str,
        enabled: bool,
        created_at: str,
        updated_at: str,
    ) -> None:
        self.id = id
        self.name = name
        self.base_url = base_url
        self.auth_mode = auth_mode
        self.monitoring_namespace = monitoring_namespace
        self.prometheus_service = prometheus_service
        self.prometheus_port = int(prometheus_port)
        self.deadline_seconds = float(deadline_seconds)
        self.expected_master_count = (
            int(expected_master_count) if expected_master_count is not None else None
        )
        self.expected_worker_count = (
            int(expected_worker_count) if expected_worker_count is not None else None
        )
        self.event_window_seconds = float(event_window_seconds)
        self.fail_keys_json = fail_keys_json
        self.in_scope_json = in_scope_json
        self.token_file_path = token_file_path
        self.enabled = enabled
        self.created_at = created_at
        self.updated_at = updated_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "K8sCluster":
        return cls(
            id=row["id"],
            name=row["name"],
            base_url=row["base_url"] or "",
            auth_mode=row["auth_mode"] or "static_token",
            monitoring_namespace=row["monitoring_namespace"]
            or "kubesphere-monitoring-system",
            prometheus_service=row["prometheus_service"] or "prometheus-k8s",
            prometheus_port=row["prometheus_port"] if row["prometheus_port"] else 9090,
            deadline_seconds=row["deadline_seconds"] if row["deadline_seconds"] else 60.0,
            expected_master_count=row["expected_master_count"],
            expected_worker_count=row["expected_worker_count"],
            event_window_seconds=(
                row["event_window_seconds"] if row["event_window_seconds"] else 86400.0
            ),
            fail_keys_json=row["fail_keys_json"] or "[]",
            in_scope_json=row["in_scope_json"] or "[]",
            token_file_path=row["token_file_path"] or "",
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _json_list(self, text: str) -> list[str]:
        try:
            value = json.loads(text or "[]")
        except ValueError:
            return []
        return [str(item) for item in value if item] if isinstance(value, list) else []

    def in_scope_list(self) -> list[str]:
        """命名空间白名单（空 = 全集群范围，平台级车道）。"""
        return self._json_list(self.in_scope_json)

    def fail_keys_list(self) -> list[str]:
        """fail 口径覆盖（空列表 = 用 `K8S_FAIL_KEYS` 默认口径）。"""
        return self._json_list(self.fail_keys_json)

    def deadline_or_none(self) -> float | None:
        """快照截止秒数；``<=0`` = 不限（`K8sClusterSpec.deadline_seconds` 的 ``None`` 形态）。"""
        return self.deadline_seconds if self.deadline_seconds > 0 else None


@dataclass(frozen=True)
class ClusterCredential:
    """集群凭据的**密文**读模型（``""`` = 未设置，绝不持明文）。"""

    token_enc: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "ClusterCredential":
        return cls(
            token_enc=row["token_enc"] or "",
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class CheckRow:
    """一条 `k8s_check` 行的读模型：重建后的结论 + 当轮口径指纹。

    ``check.verdict`` / ``check.severity`` 是**现算值**（`derive_status(hits,
    fail_keys=集群当前口径)`）——历史轮次按今天的口径重述，采集那一刻的口径看
    ``fingerprint``（读取方与集群当前指纹比对，不一致要出「口径已变更」标注，
    §4.8 验收判据 1）。``fingerprint`` 为空串 = 老数据无指纹（不比对、不标注）。
    """

    check: K8sCheck
    fingerprint: str
    collected_at: str
    cluster_id: str
    run_id: int


# ---------- 内部助手 ----------

def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise PermissionError(f"项目不存在：{project_id}")


def _ts(now: datetime | None) -> str:
    return now_text(now)


def _require_cluster(conn: sqlite3.Connection, project_id: str, cluster_id: str) -> None:
    """集群必须已登记：否则撞复合外键的报错不可操作，先自己抛中文错。"""
    if conn.execute(
        "SELECT 1 FROM k8s_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
    ).fetchone() is None:
        raise PermissionError(f"集群不存在：{cluster_id}")


def _whitelist_rows(
    conn: sqlite3.Connection, project_id: str, cluster_id: str, table: str
) -> list[str]:
    """人工事实白名单的行式读取（`k8s_expect_empty` / `k8s_entry_service` 共用）。"""
    rows = conn.execute(
        f"SELECT ident FROM {table} WHERE scope = ? AND cluster_id = ? ORDER BY ident",
        (project_id, cluster_id),
    ).fetchall()
    return [row["ident"] for row in rows]


def _replace_whitelist(
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    table: str,
    idents: list[str],
    now: datetime | None,
) -> None:
    """白名单整组替换（单事务由调用方开；重复 ident 由主键去重，写入前先 dedupe）。"""
    conn.execute(
        f"DELETE FROM {table} WHERE scope = ? AND cluster_id = ?", (project_id, cluster_id)
    )
    ts = _ts(now)
    for ident in dict.fromkeys(idents):  # 去重保序
        conn.execute(
            f"INSERT INTO {table} (scope, cluster_id, ident, created_at) VALUES (?, ?, ?, ?)",
            (project_id, cluster_id, ident, ts),
        )


def _fail_keys_of(conn: sqlite3.Connection, project_id: str, cluster_id: str) -> frozenset[str]:
    """集群当前 fail 口径（`fail_keys_json` 覆盖；空/集群已删 = `K8S_FAIL_KEYS` 默认）。"""
    row = conn.execute(
        "SELECT fail_keys_json FROM k8s_cluster WHERE scope = ? AND id = ?",
        (project_id, cluster_id),
    ).fetchone()
    if row is None:
        return K8S_FAIL_KEYS
    try:
        value = json.loads(row["fail_keys_json"] or "[]")
    except ValueError:
        return K8S_FAIL_KEYS
    keys = frozenset(str(item) for item in value) if isinstance(value, list) else frozenset()
    return keys or K8S_FAIL_KEYS


def _check_from_row(
    row: sqlite3.Row, fail_keys: frozenset[str]
) -> CheckRow:
    """把 `k8s_check` 行还原成 `CheckRow`（结论唯一入口 `derive_status`，见模块约束 3）。"""
    try:
        hits = json.loads(row["hits_json"] or "[]")
        metrics = json.loads(row["metrics_json"] or "{}")
        state = json.loads(row["state_json"] or "{}")
    except ValueError:
        hits, metrics, state = [], {}, {}
    hits = [h for h in hits if isinstance(h, dict)] if isinstance(hits, list) else []
    verdict, severity = derive_status(hits, fail_keys=fail_keys)
    return CheckRow(
        check=K8sCheck(
            verdict=verdict,
            severity=severity,
            hits=hits,
            metrics=metrics if isinstance(metrics, dict) else {},
            warnings=list(_load_list(row["warnings_json"])),
            alerts=list(_load_list(row["alerts_json"])),
            messages=list(_load_list(row["messages_json"])),
            actions=list(_load_list(row["actions_json"])),
            fail_reasons=list(_load_list(row["fail_reasons_json"])),
            pending_manual=list(_load_list(row["pending_manual_json"])),
            state=state if isinstance(state, dict) else {},
            alert_keys=list(_load_list(row["alert_keys_json"])),
            warning_keys=list(_load_list(row["warning_keys_json"])),
        ),
        fingerprint=str(row["fail_keys_fingerprint"] or ""),
        collected_at=row["collected_at"],
        cluster_id=row["cluster_id"],
        run_id=int(row["run_id"]),
    )


def _load_list(text: str | None) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


# ---------- 集群 CRUD ----------

def list_clusters(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, only_enabled: bool = False
) -> list[K8sCluster]:
    """项目的全部集群（列表页口径）；``only_enabled=True`` 供采集/报告使用（停用不巡）。"""
    scope.require(project_id)
    sql = "SELECT * FROM k8s_cluster WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY name", (project_id,)).fetchall()
    return [K8sCluster.from_row(row) for row in rows]


def get_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> K8sCluster | None:
    """按 (项目, 集群 id) 取一条；越权抛 ``PermissionError``，不存在返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM k8s_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
    ).fetchone()
    return K8sCluster.from_row(row) if row is not None else None


def create_cluster(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    base_url: str,
    auth_mode: str = "static_token",
    monitoring_namespace: str = "kubesphere-monitoring-system",
    prometheus_service: str = "prometheus-k8s",
    prometheus_port: int = 9090,
    deadline_seconds: float = 60.0,
    expected_master_count: int | None = None,
    expected_worker_count: int | None = None,
    event_window_seconds: float = 86400.0,
    fail_keys_json: str = "[]",
    in_scope_json: str = "[]",
    token_file_path: str = "",
    enabled: bool = True,
    expect_empty: list[str] | None = None,
    entry_services: list[str] | None = None,
    now: datetime | None = None,
) -> K8sCluster:
    """新增集群；``name`` 项目内唯一（``UNIQUE (scope, name)``，重复抛 ``ValueError``）。

    ``expected_master_count`` / ``expected_worker_count`` 是 K3 拓扑基线（配置事实不是
    阈值）；``None`` = 未录入（K3 不做台数比对）。白名单两表在同一事务里整组写入。
    """
    scope.require(project_id)
    cluster_id = uuid.uuid4().hex
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO k8s_cluster (scope, id, name, base_url, auth_mode,"
                " monitoring_namespace, prometheus_service, prometheus_port,"
                " deadline_seconds, expected_master_count, expected_worker_count,"
                " event_window_seconds, fail_keys_json, in_scope_json, token_file_path,"
                " enabled, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id, cluster_id, name, base_url, auth_mode,
                    monitoring_namespace, prometheus_service, int(prometheus_port),
                    float(deadline_seconds),
                    None if expected_master_count is None else int(expected_master_count),
                    None if expected_worker_count is None else int(expected_worker_count),
                    float(event_window_seconds), fail_keys_json, in_scope_json,
                    token_file_path, int(bool(enabled)), ts, ts,
                ),
            )
            if expect_empty:
                _replace_whitelist(conn, project_id, cluster_id, "k8s_expect_empty",
                                   expect_empty, now)
            if entry_services:
                _replace_whitelist(conn, project_id, cluster_id, "k8s_entry_service",
                                   entry_services, now)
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
    base_url: str,
    auth_mode: str,
    monitoring_namespace: str,
    prometheus_service: str,
    prometheus_port: int,
    deadline_seconds: float,
    expected_master_count: int | None,
    expected_worker_count: int | None,
    event_window_seconds: float,
    fail_keys_json: str,
    in_scope_json: str,
    token_file_path: str,
    enabled: bool,
    expect_empty: list[str] | None = None,
    entry_services: list[str] | None = None,
    now: datetime | None = None,
) -> K8sCluster:
    """整行更新集群配置（表单提交口径：所有可编辑字段一次写入）。

    ``expect_empty`` / ``entry_services`` 给了（含空列表）就整组替换；``None`` = 不动
    （只改基本信息的调用点不必先读出两份白名单再原样写回）。
    """
    scope.require(project_id)
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            conn.execute(
                "UPDATE k8s_cluster SET name=?, base_url=?, auth_mode=?,"
                " monitoring_namespace=?, prometheus_service=?, prometheus_port=?,"
                " deadline_seconds=?, expected_master_count=?, expected_worker_count=?,"
                " event_window_seconds=?, fail_keys_json=?, in_scope_json=?,"
                " token_file_path=?, enabled=?, updated_at=? WHERE scope=? AND id=?",
                (
                    name, base_url, auth_mode, monitoring_namespace, prometheus_service,
                    int(prometheus_port), float(deadline_seconds),
                    None if expected_master_count is None else int(expected_master_count),
                    None if expected_worker_count is None else int(expected_worker_count),
                    float(event_window_seconds), fail_keys_json, in_scope_json,
                    token_file_path, int(bool(enabled)),
                    ts, project_id, cluster_id,
                ),
            )
            if expect_empty is not None:
                _replace_whitelist(conn, project_id, cluster_id, "k8s_expect_empty",
                                   expect_empty, now)
            if entry_services is not None:
                _replace_whitelist(conn, project_id, cluster_id, "k8s_entry_service",
                                   entry_services, now)
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名集群已存在：{name}") from exc
        raise
    return get_cluster(scope, conn, project_id, cluster_id)  # type: ignore[return-value]


def delete_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> bool:
    """删除集群；凭据与两份白名单由复合外键级联清掉。历史 `k8s_check` / `k8s_metrics`
    保留（它们对 `project(slug)` 建外键、不对 cluster 建——配置删除不该毁掉巡检历史）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM k8s_cluster WHERE scope = ? AND id = ?", (project_id, cluster_id)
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
            "UPDATE k8s_cluster SET enabled = ?, updated_at = ?"
            " WHERE scope = ? AND id = ?",
            (int(bool(enabled)), _ts(now), project_id, cluster_id),
        )
    return cursor.rowcount > 0


# ---------- 人工事实白名单 ----------

def list_expect_empty(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> list[str]:
    """「预期为 0」白名单（抑制规则 1 的人工事实）。"""
    scope.require(project_id)
    return _whitelist_rows(conn, project_id, cluster_id, "k8s_expect_empty")


def list_entry_services(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> list[str]:
    """对外入口清单（K17 成立的人工事实）。"""
    scope.require(project_id)
    return _whitelist_rows(conn, project_id, cluster_id, "k8s_entry_service")


def replace_expect_empty(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
    idents: list[str], *, now: datetime | None = None,
) -> None:
    """「预期为 0」白名单整组替换（表单提交口径）。"""
    scope.require(project_id)
    with db.transaction(conn):
        _require_cluster(conn, project_id, cluster_id)
        _replace_whitelist(conn, project_id, cluster_id, "k8s_expect_empty", idents, now)


def replace_entry_services(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
    idents: list[str], *, now: datetime | None = None,
) -> None:
    """对外入口清单整组替换（表单提交口径）。"""
    scope.require(project_id)
    with db.transaction(conn):
        _require_cluster(conn, project_id, cluster_id)
        _replace_whitelist(conn, project_id, cluster_id, "k8s_entry_service", idents, now)


# ---------- 判定层配置装配 ----------

def scope_config_for(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster: K8sCluster
) -> K8sScopeConfig:
    """集群行 + 两份白名单 → `K8sScopeConfig`（判定层 `verdict(cfg=…)` 的唯一入口）。

    `workspace_of` 刻意不在这里装配：namespace → 工作空间映射由**快照现取**
    （`kubesphere.io/workspace` 标签派生，§4.7），不是配置事实。
    """
    scope.require(project_id)
    return K8sScopeConfig(
        in_scope=frozenset(cluster.in_scope_list()),
        expect_empty=frozenset(list_expect_empty(scope, conn, project_id, cluster.id)),
        entry_services=frozenset(list_entry_services(scope, conn, project_id, cluster.id)),
        expected_master_count=cluster.expected_master_count,
        expected_worker_count=cluster.expected_worker_count,
        event_window_seconds=cluster.event_window_seconds,
    )


def fail_keys_for(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster: K8sCluster
) -> frozenset[str]:
    """集群当前 fail 口径（`fail_keys_json` 覆盖，闭集校验在路由层；空 = 默认）。"""
    scope.require(project_id)
    return _fail_keys_of(conn, project_id, cluster.id)


# ---------- 凭据（只读 SA token） ----------

def get_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> ClusterCredential | None:
    """取集群凭据（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM k8s_cluster_credential WHERE scope = ? AND cluster_id = ?",
        (project_id, cluster_id),
    ).fetchone()
    return ClusterCredential.from_row(row) if row is not None else None


def upsert_credential(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    token: str | None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> ClusterCredential:
    """写入集群凭据；返回写入后的密文行。

    ``token`` 三态（与 `rocketmq_clusters.upsert_credential` 完全同构）：
    ``None`` = 不修改保留现有密文；``""`` = 显式清空；其它 = 加密落库
    （AAD record_id 绑 cluster_id，搬运会响亮失败）。要写非空密文而密钥不可读时抛
    `SecretKeyUnavailableError`——**绝不**退化成写空串。
    """
    scope.require(project_id)
    ts = _ts(now)

    key: bytes | None = None
    if token not in (None, ""):
        # 只有真的要加密时才读密钥；且**留在事务之外**（load_master_key 是文件 I/O，
        # 不能攥着 BEGIN IMMEDIATE 的写锁去读盘——与 flink/rocketmq 同一条纪律）。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密集群凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            existing = conn.execute(
                "SELECT * FROM k8s_cluster_credential WHERE scope = ? AND cluster_id = ?",
                (project_id, cluster_id),
            ).fetchone()
            current_token = existing["token_enc"] if existing is not None else ""
            if token is None:
                new_token = current_token
            elif token == "":
                new_token = ""
            else:
                new_token = secretstore.encrypt_secret(
                    token, key, record_id=cluster_id, project_id=project_id
                )
            if existing is None:
                conn.execute(
                    "INSERT INTO k8s_cluster_credential (scope, cluster_id, token_enc,"
                    " updated_at) VALUES (?, ?, ?, ?)",
                    (project_id, cluster_id, new_token, ts),
                )
            else:
                conn.execute(
                    "UPDATE k8s_cluster_credential SET token_enc=?, updated_at=?"
                    " WHERE scope=? AND cluster_id=?",
                    (new_token, ts, project_id, cluster_id),
                )
            row = conn.execute(
                "SELECT * FROM k8s_cluster_credential WHERE scope = ? AND cluster_id = ?",
                (project_id, cluster_id),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"集群不存在：{cluster_id}") from exc
        raise
    return ClusterCredential.from_row(row)


# ---------- 巡检轮次命中集（k8s_check，车道 a 独有） ----------

def insert_check(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    run_id: int,
    check: K8sCheck,
    fail_keys: frozenset[str] | None = None,
    now: datetime | None = None,
) -> int:
    """落一条轮次命中集；返回行 id。**只由巡检轮次调用**（``run_id`` 承重，无默认）。

    只取 ``check.hits``（结论字段落库是 k8s_verdict 模块约束 1 明令禁止的）；
    ``fail_keys`` 是当轮判定实际用的口径（``None`` = 默认），落库前算成指纹——
    重建视图拿它和当前配置比，不一致要出「口径已变更」标注（§4.8）。
    """
    scope.require(project_id)
    keys = K8S_FAIL_KEYS if fail_keys is None else frozenset(fail_keys)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO k8s_check (scope, cluster_id, run_id, collected_at,"
            " hits_json, fail_keys_fingerprint, metrics_json, warnings_json,"
            " alerts_json, messages_json, actions_json, fail_reasons_json,"
            " pending_manual_json, state_json, alert_keys_json, warning_keys_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id, cluster_id, int(run_id), _ts(now),
                json.dumps(check.hits, ensure_ascii=False),
                fail_keys_fingerprint(keys),
                json.dumps(check.metrics, ensure_ascii=False),
                json.dumps(check.warnings, ensure_ascii=False),
                json.dumps(check.alerts, ensure_ascii=False),
                json.dumps(check.messages, ensure_ascii=False),
                json.dumps(check.actions, ensure_ascii=False),
                json.dumps(check.fail_reasons, ensure_ascii=False),
                json.dumps(check.pending_manual, ensure_ascii=False),
                json.dumps(check.state, ensure_ascii=False),
                json.dumps(check.alert_keys, ensure_ascii=False),
                json.dumps(check.warning_keys, ensure_ascii=False),
            ),
        )
    return int(cursor.lastrowid or 0)


def latest_check_row(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str
) -> CheckRow | None:
    """该集群**最近一条**轮次结论（``verdict(prior=…)`` 的 prior）；没有返回 ``None``。

    并列破序用 ``id DESC``（``now_text`` 只到秒，同一秒两轮时只按时间排序是未定义的）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, cluster_id),
    ).fetchone()
    if row is None:
        return None
    return _check_from_row(row, _fail_keys_of(conn, project_id, cluster_id))


def list_check_rows(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str, *,
    limit: int = 20,
) -> list[CheckRow]:
    """该集群最近 N 条轮次结论（**最新在前**；详情/历史视图用）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, cluster_id, int(limit)),
    ).fetchall()
    keys = _fail_keys_of(conn, project_id, cluster_id)
    return [_check_from_row(row, keys) for row in rows]


def list_check_rows_for_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    run_id: int,
) -> list[tuple[str, CheckRow]]:
    """某一轮次写入的全部集群结论，``[(集群名, CheckRow), …]``（按写入顺序）。

    报告重建路径专用（``executor.read_run_report``）：``k8s_check.run_id`` 无外键
    （刻意的，0024 注释），清理轮次不会带走它们，所以按 run_id 查是唯一入口。
    集群名与 fail 口径 LEFT JOIN `k8s_cluster` 现取——集群在该轮之后被删掉时回落
    ``cluster_id`` + 默认口径（名字没了但结论还得展示）；排序按 ``ck.id`` 即写入
    顺序，与当轮装配的 `executor._k8s_report_payload` 顺序一致。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT COALESCE(c.name, ck.cluster_id) AS cluster_name,"
        " COALESCE(c.fail_keys_json, '[]') AS fail_keys_json, ck.*"
        " FROM k8s_check ck"
        " LEFT JOIN k8s_cluster c ON c.scope = ck.scope AND c.id = ck.cluster_id"
        " WHERE ck.scope = ? AND ck.run_id = ?"
        " ORDER BY ck.id",
        (project_id, int(run_id)),
    ).fetchall()
    out: list[tuple[str, CheckRow]] = []
    for row in rows:
        try:
            value = json.loads(row["fail_keys_json"] or "[]")
        except ValueError:
            value = []
        keys = frozenset(str(item) for item in value) if isinstance(value, list) else frozenset()
        out.append((row["cluster_name"], _check_from_row(row, keys or K8S_FAIL_KEYS)))
    return out


# ---------- 定时车道裸指标（k8s_metrics） ----------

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

    参数名刻意叫 ``numeric``（= `k8s_verdict.numeric_metrics()` 的返回值 +
    `lane_*` 健康位）：编排层把整个 raw 传进来这里也不会收——本函数只写数字字典，
    结论字段（hits/verdict/…）在表结构上就不存在。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO k8s_metrics (scope, cluster_id, collected_at, metrics_json)"
            " VALUES (?, ?, ?, ?)",
            (project_id, cluster_id, ts, json.dumps(numeric, ensure_ascii=False)),
        )
    return int(cursor.lastrowid or 0)
