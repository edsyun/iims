# iims_server/dao/k8s_clusters.py
"""K8s 集群 DAO：`k8s_cluster`（集群配置，表为唯一权威）/ `k8s_cluster_credential`
（SA token 密文）/ `k8s_check`（巡检轮次结论）。

**scope 约束**：所有按项目取数的函数把 ``scope`` 放在第一个位置参数且不给默认值——
漏传即 ``TypeError``（防线 1，`tests/test_server_memberships.py` 自动扫描本模块）。

三条既有约定：

1. **时间戳走 `models.now_text()`**（本地时区 + 偏移）；窗口过滤是字符串比较。
2. **秘密只存密文**：``k8s_cluster_credential.token_enc`` 走 `secretstore`，
   AAD record_id 绑 **cluster_id 本身**——把 A 集群的密文搬给 B 集群会响亮解密失败。
   token **绝不回显**（列表 / 编辑页只显示"已配置 / 未配置"），轮换走独立入口。
3. **`k8s_check` 只由巡检轮次写**：``run_id`` 承重、无默认（与 `flink_check` 同一口径）。

**为什么 CA 明文、token 密文**：CA 证书是公开资料（自签集群要显式带上，设计文档
§2.1），不是秘密；token 是静态 Bearer 凭据，泄漏即可冒用（官方明确保留意见）。
两者的加密边界不同，不要"图省事"一起加密或一起明文。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime

from .. import db, secretstore
from ..k8s_verdict import K8sCheck
from ..models import now_text
from .projects import SecretKeyUnavailableError
from .scope import Scope

__all__ = [
    "K8sCluster",
    "K8sClusterCredential",
    "K8sCheckRecord",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_LIST_LIMIT",
    "MAX_LIST_LIMIT",
    "validate_api_server",
    "parse_namespaces",
    "list_clusters",
    "get_cluster",
    "create_cluster",
    "update_cluster",
    "delete_cluster",
    "set_enabled",
    "record_test",
    "get_credential",
    "upsert_credential",
    "insert_check",
    "latest_check",
    "latest_state",
    "list_checks",
    "list_check_records",
    "checks_for_run",
]

#: 采集默认值（设计文档 §5.1：超时 10 s / 单次 list 上限 500）。
DEFAULT_TIMEOUT_SECONDS = 10.0
DEFAULT_LIST_LIMIT = 500
#: 单次 list 上限的硬上限（配太大等于把巡检做成压测，§7 风险红线）。
MAX_LIST_LIMIT = 5000


def validate_api_server(value: str) -> str:
    """apiserver 地址校验：**必须 https://**（§5.1 红线，明文 http 直接拒）。

    返回去尾斜杠的规范值；非法抛 ``ValueError``（中文、可直接展示）。
    """
    text = (value or "").strip().rstrip("/")
    if not text:
        raise ValueError("apiserver 地址不能为空")
    if not text.lower().startswith("https://"):
        raise ValueError(
            "apiserver 地址必须是 https:// 开头（不接受 http：token 会在传输中泄露）"
        )
    if len(text) <= len("https://") or "/" in text[len("https://"):].split("?")[0]:
        raise ValueError(
            "apiserver 地址只需要协议 + 主机 + 端口，例如 https://10.0.0.1:6443"
        )
    return text


def parse_namespaces(text: str) -> list[str]:
    """逗号/空白分隔的命名空间串 → 去重保序列表（空串 = 全部命名空间）。"""
    seen: dict[str, None] = {}
    for piece in (text or "").replace(";", ",").split(","):
        piece = piece.strip()
        if piece:
            seen.setdefault(piece, None)
    return list(seen)


class K8sCluster:
    """一个集群配置的读模型。

    ``enabled`` / ``id`` 等承重字段**不给默认值**（与 `FlinkLink` 同一理由）：
    某个 ``SELECT`` 忘了带列时宁可响亮失败，也不要把停用集群伪装成启用。
    """

    __slots__ = (
        "id", "name", "api_server", "ca_cert", "namespaces", "timeout_seconds",
        "list_limit", "kubesphere_url", "enabled", "last_test_ok", "last_test_at",
        "last_test_message", "version", "node_count", "note", "created_at", "updated_at",
    )

    def __init__(
        self,
        id: str,  # noqa: A002
        name: str,
        api_server: str,
        ca_cert: str,
        namespaces: str,
        timeout_seconds: float,
        list_limit: int,
        kubesphere_url: str,
        enabled: bool,
        last_test_ok: bool,
        last_test_at: str,
        last_test_message: str,
        version: str,
        node_count: int,
        note: str,
        created_at: str,
        updated_at: str,
    ) -> None:
        self.id = id
        self.name = name
        self.api_server = api_server
        self.ca_cert = ca_cert
        self.namespaces = namespaces
        self.timeout_seconds = timeout_seconds
        self.list_limit = list_limit
        self.kubesphere_url = kubesphere_url
        self.enabled = enabled
        self.last_test_ok = last_test_ok
        self.last_test_at = last_test_at
        self.last_test_message = last_test_message
        self.version = version
        self.node_count = node_count
        self.note = note
        self.created_at = created_at
        self.updated_at = updated_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "K8sCluster":
        return cls(
            id=row["id"],
            name=row["name"],
            api_server=row["api_server"] or "",
            ca_cert=row["ca_cert"] or "",
            namespaces=row["namespaces"] or "",
            timeout_seconds=float(row["timeout_seconds"] or DEFAULT_TIMEOUT_SECONDS),
            list_limit=int(row["list_limit"] or DEFAULT_LIST_LIMIT),
            kubesphere_url=row["kubesphere_url"] or "",
            enabled=bool(row["enabled"]),
            last_test_ok=bool(row["last_test_ok"]),
            last_test_at=row["last_test_at"] or "",
            last_test_message=row["last_test_message"] or "",
            version=row["version"] or "",
            node_count=int(row["node_count"] or 0),
            note=row["note"] or "",
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def namespace_list(self) -> list[str]:
        """命名空间范围（空列表 = 全部）。"""
        return parse_namespaces(self.namespaces)


@dataclass(frozen=True)
class K8sClusterCredential:
    """SA token 的**密文**读模型（``""`` = 未配置，绝不持明文）。"""

    token_enc: str
    token_updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "K8sClusterCredential":
        return cls(
            token_enc=row["token_enc"] or "",
            token_updated_at=row["token_updated_at"] or "",
        )


@dataclass(frozen=True)
class K8sCheckRecord:
    """一条 `k8s_check` 行 + 展示要用的时间/轮次元数据。"""

    id: int
    run_id: int
    collected_at: str
    verdict: str
    check: K8sCheck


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


def _validate_limits(timeout_seconds: float, list_limit: int) -> None:
    if not 1 <= float(timeout_seconds) <= 120:
        raise ValueError(f"采集超时必须在 1-120 秒之间：{timeout_seconds}")
    if not 1 <= int(list_limit) <= MAX_LIST_LIMIT:
        raise ValueError(f"单次 list 上限必须在 1-{MAX_LIST_LIMIT} 之间：{list_limit}")


# ---------- 集群 CRUD ----------

def list_clusters(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, only_enabled: bool = False,
) -> list[K8sCluster]:
    """项目的全部集群；``only_enabled=True`` 供采集使用（停用不采）。"""
    scope.require(project_id)
    sql = "SELECT * FROM k8s_cluster WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY name", (project_id,)).fetchall()
    return [K8sCluster.from_row(row) for row in rows]


def get_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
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
    api_server: str,
    ca_cert: str = "",
    namespaces: str = "",
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    list_limit: int = DEFAULT_LIST_LIMIT,
    kubesphere_url: str = "",
    enabled: bool = False,
    note: str = "",
    now: datetime | None = None,
) -> K8sCluster:
    """新增集群；``name`` 项目内唯一（``UNIQUE (scope, name)``，重复抛 ``ValueError``）。

    **默认停用**（``enabled=False``）：设计文档 §5.1 要求「测试连接成功前不可启用」，
    新建即启用等于绕过门槛。
    """
    scope.require(project_id)
    if not (name or "").strip():
        raise ValueError("集群名称不能为空")
    api_server = validate_api_server(api_server)
    _validate_limits(timeout_seconds, list_limit)
    cluster_id = uuid.uuid4().hex
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO k8s_cluster (scope, id, name, api_server, ca_cert,"
                " namespaces, timeout_seconds, list_limit, kubesphere_url, enabled,"
                " note, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id, cluster_id, name.strip(), api_server, ca_cert or "",
                    namespaces or "", float(timeout_seconds), int(list_limit),
                    kubesphere_url or "", int(bool(enabled)), note or "", ts, ts,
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
    api_server: str,
    ca_cert: str,
    namespaces: str,
    timeout_seconds: float,
    list_limit: int,
    kubesphere_url: str,
    enabled: bool,
    note: str,
    now: datetime | None = None,
) -> K8sCluster:
    """整行更新集群配置（表单口径：所有可编辑字段一次写入）。

    ⚠️ **启用的门槛在路由层**（``last_test_ok`` 为假时不允许置 1）；DAO 不做业务判断，
    只落事实——这样 CLI / 导入路径也能复用同一写入点，不用另起一份。
    """
    scope.require(project_id)
    if not (name or "").strip():
        raise ValueError("集群名称不能为空")
    api_server = validate_api_server(api_server)
    _validate_limits(timeout_seconds, list_limit)
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            conn.execute(
                "UPDATE k8s_cluster SET name=?, api_server=?, ca_cert=?, namespaces=?,"
                " timeout_seconds=?, list_limit=?, kubesphere_url=?, enabled=?, note=?,"
                " updated_at=? WHERE scope=? AND id=?",
                (
                    name.strip(), api_server, ca_cert or "", namespaces or "",
                    float(timeout_seconds), int(list_limit), kubesphere_url or "",
                    int(bool(enabled)), note or "", ts, project_id, cluster_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名集群已存在：{name}") from exc
        raise
    return get_cluster(scope, conn, project_id, cluster_id)  # type: ignore[return-value]


def delete_cluster(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
) -> bool:
    """删除集群；凭据行由复合外键级联清掉。历史 `k8s_check` 保留
    （它对 `project(slug)` 建外键、不对 cluster 建——配置删除不该毁掉巡检历史）。

    集群内的只读 ServiceAccount **不会被删**：需人工到集群吊销（页面会提醒）。
    """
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
    """启用/停用一个集群（停用 = 巡检轮次不再采集，历史保留）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE k8s_cluster SET enabled = ?, updated_at = ? WHERE scope = ? AND id = ?",
            (int(bool(enabled)), _ts(now), project_id, cluster_id),
        )
    return cursor.rowcount > 0


def record_test(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    ok: bool,
    message: str = "",
    version: str = "",
    node_count: int = 0,
    now: datetime | None = None,
) -> None:
    """记录一次「测试连接」结果（启用门槛与列表页的事实来源）。

    失败时**保留**上次成功的版本/节点数不动？不——失败即清空版本，避免列表页把
    上一次成功的版本当成当前事实。`last_test_message` 存可展示的中文原因。
    """
    scope.require(project_id)
    with db.transaction(conn):
        _require_cluster(conn, project_id, cluster_id)
        conn.execute(
            "UPDATE k8s_cluster SET last_test_ok=?, last_test_at=?, last_test_message=?,"
            " version=?, node_count=?, updated_at=? WHERE scope=? AND id=?",
            (
                int(bool(ok)), _ts(now), message or "",
                version if ok else "", int(node_count) if ok else 0,
                _ts(now), project_id, cluster_id,
            ),
        )


# ---------- SA token（密文） ----------

def get_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
) -> K8sClusterCredential | None:
    """取集群的 SA token（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM k8s_cluster_credential WHERE scope = ? AND cluster_id = ?",
        (project_id, cluster_id),
    ).fetchone()
    return K8sClusterCredential.from_row(row) if row is not None else None


def upsert_credential(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    token: str | None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> K8sClusterCredential:
    """写入 SA token；返回写入后的密文行。

    ``token`` 三态（与 `host_monitor.upsert_credential` / `FlinkLink` 完全同构）：

    - ``None`` = **不修改**，保留库里现有密文（编辑页留空 = 保持不变）；
    - ``""`` = **显式清空**（等于删凭据，页面不该给这个入口，但 DAO 支持）；
    - 其它 = 加密后落库（AAD record_id 绑 cluster_id，搬运会响亮失败）。

    要写非空密文而密钥不可读时抛 `SecretKeyUnavailableError`——**绝不**退化成写空串。
    """
    scope.require(project_id)
    ts = _ts(now)
    key: bytes | None = None
    if token not in (None, ""):
        # 只有真要加密时才读密钥；且**留在事务之外**（load_master_key 是文件 I/O，
        # 不能攥着 BEGIN IMMEDIATE 的写锁去读盘）。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密 SA token（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )
    try:
        with db.transaction(conn):
            _require_cluster(conn, project_id, cluster_id)
            existing = conn.execute(
                "SELECT * FROM k8s_cluster_credential WHERE scope = ? AND cluster_id = ?",
                (project_id, cluster_id),
            ).fetchone()
            current = existing["token_enc"] if existing is not None else ""
            if token is None:
                new_token = current
            elif token == "":
                new_token = ""
            else:
                new_token = secretstore.encrypt_secret(
                    token, key, record_id=cluster_id, project_id=project_id
                )
            if existing is None:
                conn.execute(
                    "INSERT INTO k8s_cluster_credential"
                    " (scope, cluster_id, token_enc, token_updated_at)"
                    " VALUES (?, ?, ?, ?)",
                    (project_id, cluster_id, new_token, ts),
                )
            else:
                conn.execute(
                    "UPDATE k8s_cluster_credential SET token_enc=?, token_updated_at=?"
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
    return K8sClusterCredential.from_row(row)


# ---------- 巡检轮次结论（k8s_check） ----------

def insert_check(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    cluster_id: str,
    *,
    run_id: int,
    check: K8sCheck,
    now: datetime | None = None,
) -> int:
    """落一条轮次结论；返回行 id。**只由巡检轮次调用**（``run_id`` 承重，无默认）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO k8s_check (scope, cluster_id, run_id, collected_at, verdict,"
            " metrics_json, groups_json, findings_json, warnings_json,"
            " fail_reasons_json, messages_json, actions_json, state_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id, cluster_id, int(run_id), _ts(now), check.verdict,
                json.dumps(check.metrics, ensure_ascii=False),
                json.dumps(check.groups, ensure_ascii=False),
                json.dumps(check.findings, ensure_ascii=False),
                json.dumps(check.warnings, ensure_ascii=False),
                json.dumps(check.fail_reasons, ensure_ascii=False),
                json.dumps(check.messages, ensure_ascii=False),
                json.dumps(check.actions, ensure_ascii=False),
                json.dumps(_state_of(check), ensure_ascii=False),
            ),
        )
    return int(cursor.lastrowid or 0)


def _state_of(check: K8sCheck) -> dict:
    """跨轮快照：pending PVC 的**机器键**（下一轮判定「连续多轮仍 Pending」用）。

    键形如 ``pvc_pending:<ns>/<name>``——用键而不是文案：文案会改写/截断，
    拿文案当键会让跨轮升级静默失效（与 `FlinkCheck.alert_keys` 同一理由）。
    """
    return {
        "pending_pvcs": [
            str(f.get("key") or "") for f in check.findings
            if str(f.get("key") or "").startswith("pvc_pending:")
        ]
    }


def _load_list(text: str | None) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _check_from_row(row: sqlite3.Row) -> K8sCheck:
    """把 `k8s_check` 行还原成 `K8sCheck`（报告重建 / 下一轮 prior 的来源）。"""
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
        groups = json.loads(row["groups_json"] or "{}")
    except ValueError:
        metrics, groups = {}, {}
    return K8sCheck(
        verdict=row["verdict"],
        metrics=metrics if isinstance(metrics, dict) else {},
        groups=groups if isinstance(groups, dict) else {},
        findings=[f for f in _load_list(row["findings_json"]) if isinstance(f, dict)],
        warnings=list(_load_list(row["warnings_json"])),
        fail_reasons=list(_load_list(row["fail_reasons_json"])),
        messages=list(_load_list(row["messages_json"])),
        actions=list(_load_list(row["actions_json"])),
    )


def latest_check(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
) -> K8sCheck | None:
    """该集群**最近一条**轮次结论；没有返回 ``None``。

    并列破序用 ``id DESC``（``now_text`` 只到秒，同一秒两轮只按时间排序是未定义的）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, cluster_id),
    ).fetchone()
    return _check_from_row(row) if row is not None else None


def latest_state(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str,
) -> dict:
    """该集群最近一条结论的跨轮快照（``state_json``）；没有返回 ``{}``。

    单独取而不塞进 :class:`K8sCheck`：state 是**给下一轮用的机器数据**，不是展示
    字段（与 `flink_check.state` 的分工一致），混进读模型容易被报告误渲染。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT state_json FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, cluster_id),
    ).fetchone()
    if row is None:
        return {}
    try:
        value = json.loads(row["state_json"] or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def list_checks(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str, *,
    limit: int = 20,
) -> list[K8sCheck]:
    """该集群最近 N 条轮次结论（**最新在前**；不带时间）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, cluster_id, int(limit)),
    ).fetchall()
    return [_check_from_row(row) for row in rows]


def list_check_records(
    scope: Scope, conn: sqlite3.Connection, project_id: str, cluster_id: str, *,
    limit: int = 20,
) -> list[K8sCheckRecord]:
    """该集群最近 N 条轮次结论（**最新在前**，带时间/轮次，详情页用）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM k8s_check WHERE scope = ? AND cluster_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, cluster_id, int(limit)),
    ).fetchall()
    return [
        K8sCheckRecord(
            id=int(row["id"]), run_id=int(row["run_id"]),
            collected_at=row["collected_at"], verdict=row["verdict"],
            check=_check_from_row(row),
        )
        for row in rows
    ]


def checks_for_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int,
) -> list[tuple[K8sCluster, K8sCheck]]:
    """某一轮的全部集群结论（按集群名排序）——报告重建 / 审计用。

    集群已删除的结论跳过（配置删除不该让重建报错，也不该凭空造一个无名集群）。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT c.*, ch.verdict AS verdict, ch.metrics_json, ch.groups_json,"
        " ch.findings_json, ch.warnings_json, ch.fail_reasons_json, ch.messages_json,"
        " ch.actions_json, ch.state_json"
        " FROM k8s_check ch JOIN k8s_cluster c"
        " ON c.scope = ch.scope AND c.id = ch.cluster_id"
        " WHERE ch.scope = ? AND ch.run_id = ? ORDER BY c.name",
        (project_id, int(run_id)),
    ).fetchall()
    return [(K8sCluster.from_row(row), _check_from_row(row)) for row in rows]
