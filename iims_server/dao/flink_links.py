"""iims_server/dao/flink_links.py — Flink CDC 链路 DAO：`flink_link`（链路配置，表为唯一权威）
/ `flink_link_credential`（可选反向代理 Basic Auth）/ `flink_check`（巡检轮次结论，车道 a 独有）
/ `flink_metrics`（定时车道裸指标）/ `zk_metrics`（ZK 节点裸值）。

**scope 约束**：所有按项目取数的函数把 ``scope`` 放在第一个位置参数且不给默认值——
漏传即 ``TypeError``（防线 1，`tests/test_server_memberships.py` 自动扫描本模块）。

两条既有约定（与 `host_monitor` 同款）：

1. **时间戳走 `models.now_text()`**（本地时区 + 偏移）；窗口过滤是字符串比较，
   不许混入 `datetime.utcnow() …Z` 口径。
2. **秘密只存密文**：`flink_link_credential.auth_password_enc` 走 `secretstore`，
   AAD record_id 绑 **link_id 本身**——把 A 链路的密文搬给 B 链路会响亮解密失败。
   现场 Flink REST 无认证（方案 §5.0），本表只服务「前面挂了开了 Basic Auth 的
   反向代理」的集群；留空 = 不带 Authorization 头。

**车道 a 落库边界（方案 §6.0，test_flink_lane_split 钉住）**：

- `flink_check` **只由巡检轮次写**：`run_id NOT NULL`，参数就是
  `flink_verdict.FlinkCheck`（数据契约的唯一出处）；
- `flink_metrics` / `zk_metrics` 只装**裸值**：任何调用点传进来带结论字段的字典都是
  违规，这里按"只写给定的 numeric"兜底——判定层的出口是 `numeric_metrics()`，
  编排层传它的返回值。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime

from .. import db, secretstore
from ..flink_verdict import FlinkCheck
from ..models import now_text
from .projects import SecretKeyUnavailableError
from .scope import Scope

__all__ = [
    "FlinkLink",
    "LinkCredential",
    "DEFAULT_SCHEMA_CHANGE_BEHAVIOR",
    "SCHEMA_CHANGE_BEHAVIORS",
    "parse_endpoints",
    "list_links",
    "get_link",
    "create_link",
    "update_link",
    "delete_link",
    "set_enabled",
    "get_credential",
    "upsert_credential",
    "insert_check",
    "latest_check",
    "list_checks",
    "list_check_records",
    "latest_metric_snapshot",
    "insert_flink_metrics",
    "insert_zk_metrics",
    "distinct_zk_endpoint_sets",
    "FlinkCheckRecord",
    "MetricSnapshot",
]


#: `schema_change_behavior` 的合法闭集（Flink CDC pipeline 的取值；空串 = 未录入，
#: #12b 不适用——SQL 作业形态下 DDL 不会自动同步）。
SCHEMA_CHANGE_BEHAVIORS = ("lenient", "exception", "evolve", "try_evolve", "ignore")
DEFAULT_SCHEMA_CHANGE_BEHAVIOR = "lenient"


def parse_endpoints(text: str) -> list[str]:
    """逗号/空白分隔的端点串 → 去重且保序的列表（`rest_urls` / `zk_endpoints` 共用）。

    DAO 层只做**拆分**，不做格式校验（那是路由层的事）；空串返回空列表。
    """
    seen: dict[str, None] = {}
    for piece in (text or "").replace(";", ",").split(","):
        piece = piece.strip()
        if piece:
            seen.setdefault(piece, None)
    return list(seen)


class FlinkLink:
    """一条数据同步链路的配置读模型。

    ``enabled`` / ``id`` 等承重字段**不给默认值**（与 `AssetInfo` 同一理由）：
    某个 ``SELECT`` 忘了带列时宁可在这里响亮失败，也不要静默退回把停用链路
    伪装成启用。
    """

    __slots__ = (
        "id", "name", "rest_urls", "cluster", "job_name", "zk_endpoints",
        "source_kind", "target_kind", "db_instance_id", "schema_change_behavior",
        "consistency_tables", "shared_storage", "enabled", "created_at", "updated_at",
    )

    def __init__(
        self,
        id: str,  # noqa: A002
        name: str,
        rest_urls: str,
        cluster: str,
        job_name: str,
        zk_endpoints: str,
        source_kind: str,
        target_kind: str,
        db_instance_id: str,
        schema_change_behavior: str,
        consistency_tables: str,
        shared_storage: str,
        enabled: bool,
        created_at: str,
        updated_at: str,
    ) -> None:
        self.id = id
        self.name = name
        self.rest_urls = rest_urls
        self.cluster = cluster
        self.job_name = job_name
        self.zk_endpoints = zk_endpoints
        self.source_kind = source_kind
        self.target_kind = target_kind
        self.db_instance_id = db_instance_id
        self.schema_change_behavior = schema_change_behavior
        self.consistency_tables = consistency_tables
        self.shared_storage = shared_storage
        self.enabled = enabled
        self.created_at = created_at
        self.updated_at = updated_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "FlinkLink":
        return cls(
            id=row["id"],
            name=row["name"],
            rest_urls=row["rest_urls"] or "",
            cluster=row["cluster"] or "",
            job_name=row["job_name"] or "",
            zk_endpoints=row["zk_endpoints"] or "",
            source_kind=row["source_kind"] or "",
            target_kind=row["target_kind"] or "",
            db_instance_id=row["db_instance_id"] or "",
            schema_change_behavior=row["schema_change_behavior"] or "",
            consistency_tables=row["consistency_tables"] or "[]",
            shared_storage=row["shared_storage"] or "",
            enabled=bool(row["enabled"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def rest_url_list(self) -> list[str]:
        """:meth:`parse_endpoints` 的链路便捷入口（采集器每轮全部探测）。"""
        return parse_endpoints(self.rest_urls)

    def zk_endpoint_list(self) -> list[str]:
        """ZK 端点列表（空列表 = 本链路不巡 ZK）。"""
        return parse_endpoints(self.zk_endpoints)

    def consistency_table_list(self) -> list[str]:
        """抽检表清单（JSON 数组；P2 才消费，本期只存不用）。"""
        try:
            value = json.loads(self.consistency_tables or "[]")
        except ValueError:
            return []
        return [str(item) for item in value if item] if isinstance(value, list) else []


@dataclass(frozen=True)
class LinkCredential:
    """反向代理 Basic Auth 的**密文**读模型（``""`` = 未设置，绝不持明文）。"""

    auth_user: str
    auth_password_enc: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "LinkCredential":
        return cls(
            auth_user=row["auth_user"] or "",
            auth_password_enc=row["auth_password_enc"] or "",
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class FlinkCheckRecord:
    """一条 `flink_check` 行 + 展示要用的时间/轮次元数据。

    `list_checks()` 只还原 `FlinkCheck`（给判级层当 prior 用，**不带时间**）；
    链路详情页要按轮次浏览，所以另给一份带 `collected_at` / `run_id` 的读模型。
    """

    id: int
    run_id: int
    collected_at: str
    verdict: str
    severity: str
    check: FlinkCheck


@dataclass(frozen=True)
class MetricSnapshot:
    """定时车道的一条裸指标快照（**不含任何结论字段**，车道 a 边界）。"""

    collected_at: str
    metrics: dict[str, float]


# ---------- 内部助手 ----------

def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise PermissionError(f"项目不存在：{project_id}")


def _ts(now: datetime | None) -> str:
    return now_text(now)


def _require_link(conn: sqlite3.Connection, project_id: str, link_id: str) -> None:
    """链路必须已登记：否则撞复合外键的报错不可操作，先自己抛中文错。"""
    if conn.execute(
        "SELECT 1 FROM flink_link WHERE scope = ? AND id = ?", (project_id, link_id)
    ).fetchone() is None:
        raise PermissionError(f"链路不存在：{link_id}")


# ---------- 链路 CRUD ----------

def list_links(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *, only_enabled: bool = False
) -> list[FlinkLink]:
    """项目的全部链路（列表页口径）；``only_enabled=True`` 供采集/报告使用（停用不巡）。"""
    scope.require(project_id)
    sql = "SELECT * FROM flink_link WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY name", (project_id,)).fetchall()
    return [FlinkLink.from_row(row) for row in rows]


def get_link(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str
) -> FlinkLink | None:
    """按 (项目, 链路 id) 取一条；越权抛 ``PermissionError``，不存在返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM flink_link WHERE scope = ? AND id = ?", (project_id, link_id)
    ).fetchone()
    return FlinkLink.from_row(row) if row is not None else None


def create_link(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    rest_urls: str,
    cluster: str = "",
    job_name: str = "",
    zk_endpoints: str = "",
    source_kind: str = "mysql",
    target_kind: str = "doris",
    db_instance_id: str = "",
    schema_change_behavior: str = "",
    consistency_tables: str = "[]",
    shared_storage: str = "",
    enabled: bool = True,
    now: datetime | None = None,
) -> FlinkLink:
    """新增链路；``name`` 项目内唯一（``UNIQUE (scope, name)``，重复抛 ``ValueError``）。

    ``schema_change_behavior`` 只接受 :data:`SCHEMA_CHANGE_BEHAVIORS` 闭集或空串
    （校验在 DAO 做而不是路由层：它与 #12b 的判级口径绑定，闭集漂移等于判级漂移）。
    """
    scope.require(project_id)
    if schema_change_behavior and schema_change_behavior not in SCHEMA_CHANGE_BEHAVIORS:
        raise ValueError(
            f"schema_change_behavior 必须是 {'/'.join(SCHEMA_CHANGE_BEHAVIORS)} 或留空："
            f"{schema_change_behavior}"
        )
    link_id = uuid.uuid4().hex
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO flink_link (scope, id, name, rest_urls, cluster, job_name,"
                " zk_endpoints, source_kind, target_kind, db_instance_id,"
                " schema_change_behavior, consistency_tables, shared_storage, enabled,"
                " created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id, link_id, name, rest_urls, cluster, job_name,
                    zk_endpoints, source_kind, target_kind, db_instance_id,
                    schema_change_behavior, consistency_tables, shared_storage,
                    int(bool(enabled)), ts, ts,
                ),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名链路已存在：{name}") from exc
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"项目不存在：{project_id}") from exc
        raise
    return get_link(scope, conn, project_id, link_id)  # type: ignore[return-value]


def update_link(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    link_id: str,
    *,
    name: str,
    rest_urls: str,
    cluster: str,
    job_name: str,
    zk_endpoints: str,
    source_kind: str,
    target_kind: str,
    db_instance_id: str,
    schema_change_behavior: str,
    consistency_tables: str,
    shared_storage: str,
    enabled: bool,
    now: datetime | None = None,
) -> FlinkLink:
    """整行更新链路配置（表单提交口径：所有可编辑字段一次写入）。"""
    scope.require(project_id)
    if schema_change_behavior and schema_change_behavior not in SCHEMA_CHANGE_BEHAVIORS:
        raise ValueError(
            f"schema_change_behavior 必须是 {'/'.join(SCHEMA_CHANGE_BEHAVIORS)} 或留空："
            f"{schema_change_behavior}"
        )
    ts = _ts(now)
    try:
        with db.transaction(conn):
            _require_link(conn, project_id, link_id)
            conn.execute(
                "UPDATE flink_link SET name=?, rest_urls=?, cluster=?, job_name=?,"
                " zk_endpoints=?, source_kind=?, target_kind=?, db_instance_id=?,"
                " schema_change_behavior=?, consistency_tables=?, shared_storage=?,"
                " enabled=?, updated_at=? WHERE scope=? AND id=?",
                (
                    name, rest_urls, cluster, job_name, zk_endpoints, source_kind,
                    target_kind, db_instance_id, schema_change_behavior,
                    consistency_tables, shared_storage, int(bool(enabled)),
                    ts, project_id, link_id,
                ),
            )
    except sqlite3.IntegrityError as exc:
        if "UNIQUE" in str(exc):
            raise ValueError(f"同名链路已存在：{name}") from exc
        raise
    return get_link(scope, conn, project_id, link_id)  # type: ignore[return-value]


def delete_link(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str
) -> bool:
    """删除链路；凭据行由复合外键级联清掉。历史 `flink_check` / `flink_metrics` 保留
    （它们对 `project(slug)` 建外键、不对 link 建——配置删除不该毁掉巡检历史）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM flink_link WHERE scope = ? AND id = ?", (project_id, link_id)
        )
    return cursor.rowcount > 0


def set_enabled(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str, *,
    enabled: bool, now: datetime | None = None,
) -> bool:
    """启用/停用一条链路（停用 = 定时车道与巡检轮次都不再采集）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE flink_link SET enabled = ?, updated_at = ? WHERE scope = ? AND id = ?",
            (int(bool(enabled)), _ts(now), project_id, link_id),
        )
    return cursor.rowcount > 0


# ---------- 反向代理 Basic Auth（可选） ----------

def get_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str
) -> LinkCredential | None:
    """取链路的代理凭据（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM flink_link_credential WHERE scope = ? AND link_id = ?",
        (project_id, link_id),
    ).fetchone()
    return LinkCredential.from_row(row) if row is not None else None


def upsert_credential(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    link_id: str,
    *,
    auth_user: str,
    password: str | None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> LinkCredential:
    """写入链路的代理凭据；返回写入后的密文行。

    ``password`` 三态（与 `host_monitor.upsert_credential` 完全同构）：

    - ``None`` = **不修改**，保留库里现有密文（表单留空）；
    - ``""`` = **显式清空**；
    - 其它 = 加密后落库（AAD record_id 绑 link_id，搬运会响亮失败）。

    要写非空密文而密钥不可读时抛 `SecretKeyUnavailableError`——**绝不**退化成写空串。
    """
    scope.require(project_id)
    ts = _ts(now)

    key: bytes | None = None
    if password not in (None, ""):
        # 只有真的要加密时才读密钥；且**留在事务之外**（load_master_key 是文件 I/O，
        # 不能攥着 BEGIN IMMEDIATE 的写锁去读盘——与 host_monitor 同一条纪律）。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密代理凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    try:
        with db.transaction(conn):
            _require_link(conn, project_id, link_id)
            existing = conn.execute(
                "SELECT * FROM flink_link_credential WHERE scope = ? AND link_id = ?",
                (project_id, link_id),
            ).fetchone()
            current_password = existing["auth_password_enc"] if existing is not None else ""
            if password is None:
                new_password = current_password
            elif password == "":
                new_password = ""
            else:
                new_password = secretstore.encrypt_secret(
                    password, key, record_id=link_id, project_id=project_id
                )
            if existing is None:
                conn.execute(
                    "INSERT INTO flink_link_credential"
                    " (scope, link_id, auth_user, auth_password_enc, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (project_id, link_id, auth_user, new_password, ts),
                )
            else:
                conn.execute(
                    "UPDATE flink_link_credential SET auth_user=?, auth_password_enc=?,"
                    " updated_at=? WHERE scope=? AND link_id=?",
                    (auth_user, new_password, ts, project_id, link_id),
                )
            row = conn.execute(
                "SELECT * FROM flink_link_credential WHERE scope = ? AND link_id = ?",
                (project_id, link_id),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"链路不存在：{link_id}") from exc
        raise
    return LinkCredential.from_row(row)


# ---------- 巡检轮次结论（flink_check，车道 a 独有） ----------

def insert_check(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    link_id: str,
    *,
    run_id: int,
    check: FlinkCheck,
    now: datetime | None = None,
) -> int:
    """落一条轮次结论；返回行 id。**只由巡检轮次调用**（``run_id`` 承重，无默认）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO flink_check (scope, link_id, run_id, collected_at, verdict,"
            " severity, metrics_json, warnings_json, alerts_json, fail_reasons_json,"
            " messages_json, actions_json, state_json)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_id, link_id, int(run_id), _ts(now), check.verdict, check.severity,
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


def _check_from_row(row: sqlite3.Row) -> FlinkCheck:
    """把 `flink_check` 行还原成 `FlinkCheck`（``verdict(prior=…)`` 的跨轮状态来源）。"""
    try:
        metrics = json.loads(row["metrics_json"] or "{}")
        state = json.loads(row["state_json"] or "{}")
    except ValueError:
        metrics, state = {}, {}
    return FlinkCheck(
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
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str
) -> FlinkCheck | None:
    """该链路**最近一条**轮次结论（``verdict(prior=…)`` 的 prior）；没有返回 ``None``。

    并列破序用 ``id DESC``（``now_text`` 只到秒，同一秒两轮时只按时间排序是未定义的）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM flink_check WHERE scope = ? AND link_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, link_id),
    ).fetchone()
    return _check_from_row(row) if row is not None else None


def list_checks(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str, *,
    limit: int = 20,
) -> list[FlinkCheck]:
    """该链路最近 N 条轮次结论（**最新在前**；判级层取 prior 用，不带时间）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM flink_check WHERE scope = ? AND link_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, link_id, int(limit)),
    ).fetchall()
    return [_check_from_row(row) for row in rows]


def list_check_records(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str, *,
    limit: int = 20,
) -> list[FlinkCheckRecord]:
    """该链路最近 N 条轮次结论（**最新在前**，带时间/轮次，链路详情页用）。

    与 `list_checks` 共用 `_check_from_row` 与同一套排序（``collected_at DESC, id DESC``：
    `now_text` 只到秒，同秒两轮必须按 id 破序），不新写一份还原逻辑。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM flink_check WHERE scope = ? AND link_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT ?",
        (project_id, link_id, int(limit)),
    ).fetchall()
    return [
        FlinkCheckRecord(
            id=int(row["id"]),
            run_id=int(row["run_id"]),
            collected_at=row["collected_at"],
            verdict=row["verdict"],
            severity=row["severity"],
            check=_check_from_row(row),
        )
        for row in rows
    ]


def list_checks_for_run(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    run_id: int,
) -> list[tuple[str, FlinkCheck]]:
    """某一轮次写入的全部链路结论，``[(链路名, check), …]``（按写入顺序）。

    报告重建路径专用（``executor.read_run_report``）：``flink_check.run_id`` 无外键
    （刻意的，0022 注释），清理轮次不会带走它们，所以按 run_id 查是唯一入口。
    链路名 LEFT JOIN `flink_link` 现取——链路在该轮之后被删掉时回落 ``link_id``
    （名字没了但结论还得展示）；排序按 ``ck.id`` 即写入顺序，与当轮装配的
    `executor._flink_report_payload` 顺序一致。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT COALESCE(l.name, ck.link_id) AS link_name, ck.*"
        " FROM flink_check ck"
        " LEFT JOIN flink_link l ON l.scope = ck.scope AND l.id = ck.link_id"
        " WHERE ck.scope = ? AND ck.run_id = ?"
        " ORDER BY ck.id",
        (project_id, int(run_id)),
    ).fetchall()
    return [(row["link_name"], _check_from_row(row)) for row in rows]


# ---------- 定时车道裸指标（flink_metrics / zk_metrics） ----------

def insert_flink_metrics(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    link_id: str,
    numeric: dict[str, float],
    *,
    now: datetime | None = None,
) -> int:
    """落一条定时车道的**裸指标**快照；返回行 id。

    参数名刻意叫 ``numeric``（= `flink_verdict.numeric_metrics()` 的返回值）：
    编排层把整个 raw 传进来这里也不会收——本函数只写数字字典，结论字段
    （verdict/severity/…）在表结构上就不存在。
    """
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO flink_metrics (scope, link_id, collected_at, metrics_json)"
            " VALUES (?, ?, ?, ?)",
            (project_id, link_id, ts, json.dumps(numeric, ensure_ascii=False)),
        )
    return int(cursor.lastrowid or 0)


def latest_metric_snapshot(
    scope: Scope, conn: sqlite3.Connection, project_id: str, link_id: str
) -> MetricSnapshot | None:
    """该链路**最近一次定时采集**的裸指标（没有定时数据时返回 ``None``）。

    只读 `flink_metrics`——轮次结论在 `flink_check`，两条车道不混。并列破序同
    `latest_check`（``collected_at DESC, id DESC``）。坏 JSON / 非数值键一律跳过，
    页面拿不到值就是「没采到」，绝不把 ``0`` 冒充正常值。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT collected_at, metrics_json FROM flink_metrics"
        " WHERE scope = ? AND link_id = ?"
        " ORDER BY collected_at DESC, id DESC LIMIT 1",
        (project_id, link_id),
    ).fetchone()
    if row is None:
        return None
    try:
        raw = json.loads(row["metrics_json"] or "{}")
    except ValueError:
        raw = {}
    numeric = {
        str(key): float(value)
        for key, value in (raw.items() if isinstance(raw, dict) else [])
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    return MetricSnapshot(collected_at=row["collected_at"], metrics=numeric)


def insert_zk_metrics(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    node_id: str,
    metrics: dict[str, float],
    *,
    now: datetime | None = None,
) -> int:
    """落一台 ZK 的裸指标（``node_id`` = ``host:port``）；返回行 id。"""
    scope.require(project_id)
    ts = _ts(now)
    with db.transaction(conn):
        cursor = conn.execute(
            "INSERT INTO zk_metrics (scope, node_id, collected_at, metrics_json)"
            " VALUES (?, ?, ?, ?)",
            (project_id, node_id, ts, json.dumps(metrics, ensure_ascii=False)),
        )
    return int(cursor.lastrowid or 0)


def distinct_zk_endpoint_sets(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> list[list[str]]:
    """本项目**启用的**链路引用的去重后 ZK 端点组（同一组只采一次）。

    分组键是端点集合的**排序元组**——顺序无关（`a,b,c` 与 `c,b,a` 是同一个集群）。
    返回按首端点排序（顺序稳定，测试与日志都对得上）。
    """
    scope.require(project_id)
    groups: dict[tuple[str, ...], list[str]] = {}
    for link in list_links(scope, conn, project_id, only_enabled=True):
        endpoints = link.zk_endpoint_list()
        if not endpoints:
            continue
        groups.setdefault(tuple(sorted(endpoints)), endpoints)
    return [groups[key] for key in sorted(groups)]
