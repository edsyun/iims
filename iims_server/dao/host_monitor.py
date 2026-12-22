"""iims_server/dao/host_monitor.py — 主机巡检 DAO：`host_assets` / `host_metrics` /
`host_credential`（项目级默认）与 `host_credential_override`（主机级覆盖）。

**scope 约束**：所有查询函数把 ``scope`` 放在第一个位置参数且不给默认值——
漏传即 ``TypeError``，而不是静默返回全部数据（防线 1，见 ``tests/test_server_memberships.py``）。

两条要一直守住的约定：

1. **`scope` 是第一个位置参数且无默认值**（每个函数先 ``scope.require(project_id)``，
   越权一律 ``PermissionError``，与"项目不存在"不可区分）；
2. **时间戳走 ``models.now_text()``**（本地时区 + 偏移），与全仓一致——**不要**再用
   ``datetime.utcnow()`` 拼 ``…Z``：``list_metrics`` 的窗口过滤是**字符串比较**，
   两套口径混存会让排序与筛选悄悄出错（这条真实发生过，见规划 §0 的 M8）。

`host_assets` 的**主键是 `(scope, ip)`，没有 `id` 列**——写"取现有行"一律按这两列，
别再写 ``SELECT id FROM host_assets``（那会让两个写函数 100% 抛 ``OperationalError``，
而它曾经在 1293 条全绿的测试下潜伏，见规划 §0 的 F3）。

``project_id`` 是 **slug**（FK → ``project(slug)``），不是 ``Project.project_id``（uuid4）。
两张凭据表的秘密字段（``password_enc`` / ``key_path_enc``）**只存密文**，加解密一律走
`iims_server.secretstore`。record_id 不是"固定"的：项目级用固定哨兵串
（``HOST_CREDENTIAL_RECORD_ID`` / ``HOST_KEY_RECORD_ID``），主机级覆盖把 record_id 绑到
**ip 本身**（``<ip>`` / ``<ip>#key``）——这样把 A 机的密文搬进 B 机的覆盖行会响亮地解密失败，
而不是"某台机器忽然用了别人的密码"。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Sequence

from .. import db, secretstore
from ..models import now_text
from .projects import SecretKeyUnavailableError
from .scope import Scope

__all__ = [
    "HOST_CREDENTIAL_RECORD_ID",
    "HOST_KEY_RECORD_ID",
    "DEFAULT_CREDENTIAL_USERNAME",
    "AssetInfo",
    "MetricInfo",
    "HostCredential",
    "list_assets",
    "count_for_project",
    "get_asset",
    "upsert_asset",
    "replace_assets",
    "delete_asset",
    "import_assets",
    "set_enabled_many",
    "insert_metrics",
    "insert_metrics_rows",
    "list_metrics",
    "get_metrics_summary",
    "latest_collected_at",
    "latest_usage",
    "WATER_METRICS",
    "weekly_peaks",
    "weekly_latest",
    "list_metrics_daily",
    "compute_metric_stats",
    "get_credential",
    "upsert_credential",
    "delete_credential",
    "ResolvedCredential",
    "list_override_ips",
    "get_credential_override",
    "upsert_credential_override",
    "delete_credential_override",
    "resolve_credential",
    "override_password_record_id",
    "override_key_record_id",
]

#: 项目级 SSH 密码密文的 AAD 记录标识（`core.secrets.record_aad("host_credential", slug)`）。
HOST_CREDENTIAL_RECORD_ID = "host_credential"
#: 私钥路径密文的 AAD 记录标识。与密码**刻意不同**：两个字段的密文一旦被互换，
#: AAD 对不上会响亮地解密失败，而不是"密码框里显示了一条路径"。
HOST_KEY_RECORD_ID = "host_credential_key"
#: `host_credential.username` 的缺省值（与 DDL 的 ``DEFAULT 'root'`` 一致）。
DEFAULT_CREDENTIAL_USERNAME = "root"


def override_password_record_id(ip: str) -> str:
    """主机级覆盖的密码密文 AAD 记录标识 = **ip 本身**。

    为什么不复用项目级的 `HOST_CREDENTIAL_RECORD_ID`：那样把 A 机的密码密文复制到 B 机的
    覆盖行里**仍然解得开**，症状是"某台机器忽然用了别人的密码"→ 认证失败，而没人会想到
    是密文被搬运过。绑上 ip 之后这种搬运会响亮地解密失败。

    为什么不会撞上项目级哨兵串：`ip` 经 `ipaddress.IPv4Address` 校验（写入口与 CSV 导入
    共用同一条判定），只可能含数字与点，结构上不可能等于 `"host_credential"`。
    """
    return ip


def override_key_record_id(ip: str) -> str:
    """主机级覆盖的私钥路径密文 AAD 记录标识（`"{ip}#key"`）。

    与密码的**刻意不同**：两个字段的密文一旦被互换，AAD 对不上会响亮失败，而不是
    "密码框里显示了一条路径"。`#` 不可能出现在合法 IPv4 里，所以也不会与某个 ip 的
    密码记录标识相同。
    """
    return f"{ip}#key"


class AssetInfo:
    """主机资产信息。

    唯一的预期构造入口是 :meth:`from_row`——它逐列显式取值，漏了列会立刻 ``IndexError``。
    ``enabled`` **刻意不给默认值**：若将来某个 ``SELECT`` 忘了带 ``enabled`` 列，我们宁可
    在读模型这里响亮地失败，也不要静默退回 ``True`` 把一台已停用的主机伪装成启用。
    ``collection_method``（闭集 ``{ssh, agent}``）出于**同一个理由**也不给默认值。
    """

    __slots__ = ("ip", "type", "environment", "notes", "updated_at", "enabled",
                 "collection_method")

    def __init__(
        self,
        ip: str,
        type: str,  # noqa: A002
        environment: str,
        notes: str,
        updated_at: str,
        enabled: bool,
        collection_method: str,
    ) -> None:
        self.ip = ip
        self.type = type
        self.environment = environment
        self.notes = notes
        self.updated_at = updated_at
        self.enabled = enabled
        self.collection_method = collection_method

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "AssetInfo":
        return cls(
            ip=row["ip"],
            type=row["type"],
            environment=row["environment"],
            notes=row["notes"] or "",
            updated_at=row["updated_at"],
            # 列是 INTEGER 0/1；读模型一律给 bool（页面直接判真假）
            enabled=bool(row["enabled"]),
            # 与 `enabled` 同样**不给默认值**：某个 SELECT 忘了带列时宁可在这里响亮失败，
            # 也不要静默退回 'ssh'，把一台上报模式的主机伪装成"该走 SSH"。
            collection_method=row["collection_method"],
        )


class MetricInfo:
    """主机指标信息。"""

    __slots__ = ("id", "ip", "metric", "value", "text_value", "collected_at")

    def __init__(
        self,
        id: int,  # noqa: A002
        ip: str,
        metric: str,
        value: float | None,
        text_value: str | None,
        collected_at: str,
    ) -> None:
        self.id = id
        self.ip = ip
        self.metric = metric
        self.value = value
        self.text_value = text_value
        self.collected_at = collected_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "MetricInfo":
        return cls(
            id=row["id"],
            ip=row["ip"],
            metric=row["metric"],
            value=row["value"],
            text_value=row["text_value"],
            collected_at=row["collected_at"],
        )


class HostCredential:
    """SSH 凭据的**密文**读模型（项目级默认与主机级覆盖**共用**，刻意不区分来源）。

    ``password_enc`` / ``key_path_enc`` 一律是 ``secretstore`` 产出的密文（``""`` = 未设置），
    本类**绝不**持有明文——页面要用 ``decrypt_or_reason`` 自行解密并渲染三态。
    来源由 :class:`ResolvedCredential` 携带（DAO 只回密文，不回"这是哪来的"）。

    ``port`` 是**项目级默认与主机级覆盖共有**的字段（项目级 v8 起有该列、主机级 v7 起有）。
    两处语义一致：存整数、默认 22、不加密不进 AAD。从行构造时若该列不存在（旧库 / 旧测试夹具）
    则 ``port = 0``（表示"未设"，采集时按 22 处理，与"已设为 22"等价）；
    生效端口 = 主机级覆盖非空时用覆盖端口，否则用项目级端口（见 :func:`resolve_credential`）。
    端口**不是秘密**——不加密、不进 AAD。
    """

    __slots__ = ("username", "password_enc", "key_path_enc", "port", "updated_at")

    def __init__(
        self,
        username: str,
        password_enc: str,
        key_path_enc: str,
        updated_at: str,
        port: int = 0,
    ) -> None:
        self.username = username
        self.password_enc = password_enc
        self.key_path_enc = key_path_enc
        self.port = port
        self.updated_at = updated_at

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "HostCredential":
        return cls(
            username=row["username"],
            password_enc=row["password_enc"] or "",
            key_path_enc=row["key_path_enc"] or "",
            # 旧库 / 旧测试夹具可能没有 port 列 → 0 = "未设"，采集器按 22 处理
            port=row["port"] if "port" in row.keys() else 0,
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class ResolvedCredential:
    """一台主机**实际生效**的凭据（密文形态）与它的来源。

    ``source``：``"override"`` = 用了主机级覆盖；``"project"`` = 回退到项目级默认；
    ``"none"`` = 两处都没配（``credential is None``）。

    用 ``Literal`` 而不是裸 ``str``：详情页会拿它 ``== "override"`` 比较，写错字面量会
    静默走 else 分支、把项目级凭据显示成"已生效的覆盖"，`Literal` 至少让类型检查器看见。

    **只持有密文**——解密是 `host_collect` 的事（与 `dao/instances.py` 同一条边界）。
    """

    credential: HostCredential | None
    source: Literal["override", "project", "none"]


# ---------- 内部助手 ----------

def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    """项目行必须存在（FK 会兜底，但裸的 ``FOREIGN KEY constraint failed`` 不可操作）。"""
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise PermissionError(f"项目不存在：{project_id}")


def _ts(now: datetime | None) -> str:
    """写入用的时间戳：显式传入则以它为准（测试要确定性），否则取当前时刻。

    一律经 ``models.now_text()``，**不再**自带 ``…Z`` 口径（见模块 docstring 第 2 条）。
    """
    return now_text(now)


def _resolve_secret(
    value: str | None, current: str, *, key: bytes | None, record_id: str, project_id: str
) -> str:
    """三态语义的**唯一**实现：``None`` = 保留现值 / ``""`` = 显式清空 / 有值 = 加密后落库。

    项目级默认与主机级覆盖共用这一份：原先两处各有一个逐字相同的闭包，改一处忘另一处
    就会让两条路径的语义悄悄分叉（本文件正是因为这种不对称才让覆盖路径修好了、项目级还漏着）。

    ``key`` 允许是 ``None``——只有"有值"那一路会用到它，而调用方在需要加密时必然已经
    检查过密钥可读性（``None`` 会在更早处抛 `SecretKeyUnavailableError`）；纯"清空/保留"
    因此不依赖密钥文件是否存在。
    """
    if value is None:
        return current
    if value == "":
        return ""
    return secretstore.encrypt_secret(
        value, key, record_id=record_id, project_id=project_id
    )


# ---------- 资产表操作 ----------

def list_assets(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    only_enabled: bool = False,
) -> list[AssetInfo]:
    """项目的全部主机资产，**`ORDER BY ip`**。

    ``only_enabled=True`` 只返回启用主机——报告与采集用这个口径（停用 = 不纳入巡检范围）；
    列表页用默认（含停用），否则用户没法把一台停用的机器改回启用。
    """
    scope.require(project_id)
    sql = "SELECT * FROM host_assets WHERE scope = ?"
    if only_enabled:
        sql += " AND enabled = 1"
    rows = conn.execute(sql + " ORDER BY ip", (project_id,)).fetchall()
    return [AssetInfo.from_row(row) for row in rows]


def count_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> int:
    """项目的主机资产条数（含停用，页头概览与导出选择列表共用）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM host_assets WHERE scope = ?", (project_id,)
    ).fetchone()
    return int(row["n"])


def get_asset(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> AssetInfo | None:
    """按 (项目, ip) 取一条；越权抛 ``PermissionError``，不受限时不存在返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_assets WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    return AssetInfo.from_row(row) if row is not None else None


def upsert_asset(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    type: str,  # noqa: A002
    environment: str,
    notes: str,
    now: datetime | None = None,
    *,
    collection_method: str | None = None,
) -> AssetInfo:
    """新增或更新主机资产；返回写入后的行。

    ``project_id`` 必须是**已存在**的项目 slug。
    用一条 ``INSERT … ON CONFLICT(scope, ip) DO UPDATE`` 完成（主键就是这两列），
    **不要**再"先 SELECT 再分支"——那版实现查的是不存在的 ``id`` 列。

    ``collection_method``：``None`` = **不改**（表单只改元数据时不许顺手重置采集方式）；
    给了值就一起写。合法性（闭集 ``{ssh, agent}``）由**路由层**校验——DAO 只负责落库，
    与 `enabled` 的分工一致。
    """
    scope.require(project_id)
    ts = _ts(now)

    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            conn.execute(
                "INSERT INTO host_assets"
                " (scope, ip, type, environment, notes, updated_at, collection_method)"
                " VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, 'ssh'))"
                " ON CONFLICT(scope, ip) DO UPDATE SET"
                "   type = excluded.type,"
                "   environment = excluded.environment,"
                "   notes = excluded.notes,"
                "   updated_at = excluded.updated_at,"
                "   collection_method = COALESCE(?, host_assets.collection_method)",
                (project_id, ip, type, environment, notes, ts, collection_method, collection_method),
            )

            row = conn.execute(
                "SELECT * FROM host_assets WHERE scope = ? AND ip = ?", (project_id, ip)
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"项目不存在：{project_id}") from exc
        raise

    return AssetInfo.from_row(row)


def delete_asset(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> tuple[bool, int]:
    """删除一条资产**及它的全部指标**；返回 ``(是否删到资产, 删掉的指标条数)``。

    为什么要在同一事务里顺手删指标：``host_metrics`` 只对 ``project(slug)`` 建了外键，
    **没有**指向 ``host_assets(scope, ip)`` 的外键，所以数据库不会级联——只删资产会让
    该主机的历史指标变成永久孤儿（列表里看不到、报告里也不出现，却一直占着库）。

    注意**两种子行的机制不同**：`host_metrics` 没有外键，必须在这里显式删；而
    `host_credential_override` 有复合外键 `(scope, ip) → host_assets` 且 `db.connect` 开着
    `PRAGMA foreign_keys=ON`，删资产那一句会把它级联清掉，**不需要**在这里手删。

    越权仍是 ``PermissionError``；未命中返回 ``(False, 0)``（两者必须可区分）。
    """
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM host_metrics WHERE scope = ? AND ip = ?", (project_id, ip)
        )
        metrics_removed = cursor.rowcount
        cursor = conn.execute(
            "DELETE FROM host_assets WHERE scope = ? AND ip = ?", (project_id, ip)
        )
    return cursor.rowcount > 0, max(metrics_removed, 0)


def import_assets(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    rows: Sequence[tuple[str, str, str, str]],
    now: datetime | None = None,
) -> tuple[int, int]:
    """**单事务**批量导入主机资产；返回 ``(新增数, 更新数)``。

    行级校验（IP 格式、列数、重复行）由 ``iims_server/host_csv.py`` 在**调用本函数之前**
    做完——本函数只管落库，所以它能在**一个事务**里完成，从而真正实现"任一行失败整批回滚"。

    **不是**全量替换：没出现在 ``rows`` 里的主机原样保留（导入是"按行 upsert"）。
    也**不删**任何东西。

    Args:
        scope: 项目作用域。
        conn: SQLite 连接。
        project_id: 项目 slug（必须已存在）。
        rows: ``[(ip, type, environment, notes), ...]``。
        now: 写入时间（默认当前时刻）。

    Returns:
        ``(新增数, 更新数)``。
    """
    scope.require(project_id)
    if not rows:
        # 空批次也要验项目存在与越权，否则"没导任何东西"会静默成功
        scope.require(project_id)
        _require_project(conn, project_id)
        return 0, 0

    ts = _ts(now)

    with db.transaction(conn):
        _require_project(conn, project_id)
        existing = {
            row["ip"]
            for row in conn.execute(
                "SELECT ip FROM host_assets WHERE scope = ?", (project_id,)
            ).fetchall()
        }

        for ip, host_type, environment, notes in rows:
            conn.execute(
                "INSERT INTO host_assets (scope, ip, type, environment, notes, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(scope, ip) DO UPDATE SET"
                "   type = excluded.type,"
                "   environment = excluded.environment,"
                "   notes = excluded.notes,"
                "   updated_at = excluded.updated_at",
                (project_id, ip, host_type, environment, notes, ts),
            )

    updated = sum(1 for ip, *_ in rows if ip in existing)
    return len(rows) - updated, updated


def replace_assets(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    rows: Sequence[tuple[str, str, str, str, str, bool]],
    *,
    merge: bool,
    now: datetime | None = None,
) -> int:
    """配置包导入用的**整组**主机资产写入（**单事务**）；返回写入的条目数。

    ``rows``：``[(ip, type, environment, notes, collection_method, enabled), ...]``。
    校验（IPv4、采集方式闭集）由调用方在**调用本函数之前**做完（与 `import_assets` 同款分工），
    所以这里能在**一个事务**里做完，真正实现"要么全成、要么全不成"。

    两种语义：

    - ``merge=True``：只 upsert 给定条目，**不删**任何本地主机（包里没有的本地主机保留）；
    - ``merge=False``（overwrite / new）：给定条目 upsert 之后，把**不在给定集合里**的本地
      主机删掉（整组替换），使包成为权威。

    三条**刻意**的行为，都是踩过坑之后定下来的：

    1. **只删 ``host_assets`` 行，绝不删 ``host_metrics``**。`delete_asset`（列表页的"删除主机"）
       会顺手删指标，那是"用户主动删掉一台机器"的语义；导入是**配置操作**，不该毁掉时序历史。
       指标即便暂时没有对应资产行也留在库里，重新导入同一台机器即可继续用。
    2. **行还在的主机，其主机级 SSH 凭据（``host_credential_override``）与 agent 令牌
       （``host_agent``）不受影响**——这正是"整组替换"与"先删光再重建"的关键区别：
       后者会把**每一台**主机都删一遍，于是凭据与令牌被外键级联清掉，而导入备份并不包含
       这两张表 ⇒ **不可恢复的数据丢失**（真实发生过）。
    3. 真正被移除（不在给定集合里）的主机，其覆盖凭据与 agent 令牌仍会由外键级联删除——
       那是对的：这台机器已不属于本项目，留着它的密码与令牌才是问题。指标按第 1 条保留。

    越权一律 ``PermissionError``；项目不存在同样（与其它写函数一致，不可区分）。
    """
    scope.require(project_id)
    ts = _ts(now)

    try:
        with db.composable_transaction(conn):
            _require_project(conn, project_id)
            for ip, host_type, environment, notes, collection_method, enabled in rows:
                conn.execute(
                    "INSERT INTO host_assets"
                    " (scope, ip, type, environment, notes, updated_at,"
                    "  collection_method, enabled)"
                    " VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, 'ssh'), ?)"
                    " ON CONFLICT(scope, ip) DO UPDATE SET"
                    "   type = excluded.type,"
                    "   environment = excluded.environment,"
                    "   notes = excluded.notes,"
                    "   updated_at = excluded.updated_at,"
                    "   collection_method = COALESCE(?, host_assets.collection_method),"
                    "   enabled = excluded.enabled",
                    (
                        project_id, ip, host_type, environment, notes, ts,
                        collection_method, int(bool(enabled)), collection_method,
                    ),
                )
            if not merge:
                # 先取**写入之后**的现存 ip 集合，再逐台删掉不在包内的。
                # 刻意不用 `DELETE ... WHERE ip NOT IN (...)`：占位符个数随主机数增长，
                # 大项目（上限 5000）会撞 SQLite 的变量数上限（"too many SQL variables"）。
                existing = {
                    row["ip"]
                    for row in conn.execute(
                        "SELECT ip FROM host_assets WHERE scope = ?", (project_id,)
                    ).fetchall()
                }
                for ip in sorted(existing - {row[0] for row in rows}):
                    # 只删资产行——**不删指标**（见第 1 条）；它的覆盖凭据与 agent 令牌
                    # 由外键级联删除（见第 3 条）。
                    conn.execute(
                        "DELETE FROM host_assets WHERE scope = ? AND ip = ?",
                        (project_id, ip),
                    )
    except sqlite3.IntegrityError as exc:
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"项目不存在：{project_id}") from exc
        raise

    return len(rows)


def set_enabled_many(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ips: Sequence[str],
    *,
    enabled: bool,
    now: datetime | None = None,
) -> int:
    """批量启用/停用主机，返回命中的行数。

    空列表返回 0（``IN ()`` 是 SQLite 的语法错误，必须短路）。跨项目或不存在的 ip
    既不命中也不报错——``WHERE scope = ?`` 兜住，与 `instances.set_enabled_many` 同语义。

    返回的是**命中**行数（SQL 的 ``rowcount``），**不是"实际发生变化"的行数**：对一批本来就已停用
    的主机再点一次"停用所选"，返回值仍是这批主机的条数（SQLite 的 ``UPDATE`` 会计入匹配行，不论值
    是否改变）。页面文案据此按"这 N 台现在的状态"来表达，不要写成"改变了 N 台"。
    这是与 `instances.set_enabled_many` 一致的口径（幂等操作按命中数反馈）。
    """
    scope.require(project_id)
    if not ips:
        return 0
    placeholders = ",".join("?" * len(ips))
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE host_assets SET enabled = ?, updated_at = ?"
            f" WHERE scope = ? AND ip IN ({placeholders})",
            (int(bool(enabled)), _ts(now), project_id, *ips),
        )
    return cursor.rowcount


# ---------- 指标表操作 ----------


def insert_metrics_rows(
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metrics: Sequence[tuple[str, float | None, str | None]],
    ts: str,
) -> None:
    """**不做 scope 校验、不开事务**的裸插入（调用方必须已经在事务里）。

    只为跨模块复用而公开：``insert_metrics``（自带事务）与
    ``dao/host_agent.finish_report``（**必须与"消费待采请求"同一个事务**）共用同一段 SQL。
    抄第二份的话，"自动补资产行"这条语义迟早只在一个调用点成立。
    """
    conn.execute(
        "INSERT INTO host_assets (scope, ip, type, environment, notes, updated_at)"
        " VALUES (?, ?, '未知', '未知', '', ?)"
        " ON CONFLICT(scope, ip) DO NOTHING",
        (project_id, ip, ts),
    )
    metrics = list(metrics)
    if not metrics:
        return
    placeholders = ",".join(["(?, ?, ?, ?, ?, ?)"] * len(metrics))
    values: list[object] = []
    for metric_name, value, text_value in metrics:
        values.extend([project_id, ip, metric_name, value, text_value, ts])
    conn.execute(
        "INSERT INTO host_metrics (scope, ip, metric, value, text_value, collected_at)"
        f" VALUES {placeholders}",
        values,
    )


def insert_metrics(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metrics: Sequence[tuple[str, float | None, str | None]],
    now: datetime | None = None,
) -> int:
    """批量插入指标；返回插入的条数。

    资产行不存在时**自动补一行**「类型=未知 / 环境=未知」——手工触发采集时主机可能还没
    登记，不补就会让指标成为孤儿。已存在时**只保证存在**，绝不覆盖它的
    ``type``/``environment``/``notes``/``updated_at``（那是用户在表单里维护的）。

    Args:
        scope: 项目作用域。
        conn: SQLite 连接。
        project_id: 项目 slug。
        ip: 主机 IP 地址。
        metrics: ``[(metric_name, value, text_value), ...]`` 列表（可为空）。
        now: 采集时间（默认当前时间）。

    Returns:
        插入的条数。
    """
    scope.require(project_id)
    ts = _ts(now)

    with db.transaction(conn):
        _require_project(conn, project_id)
        insert_metrics_rows(conn, project_id, ip, metrics, ts)

    return len(metrics)


def list_metrics(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    days: int = 7,
    now: datetime | None = None,
) -> list[MetricInfo]:
    """查询主机的历史指标（最近 N 天，默认 7 天），**最新在前**。

    ``ORDER BY collected_at DESC, id DESC``：``now_text`` 是**秒**精度，同一秒内写两次
    （手工补采）时只按时间排序的顺序未定义，必须再用自增 ``id`` 破并列，
    否则"补采一次"会读回旧值。

    ``now`` 只为测试要确定性；窗口相对它计算（与写入口径同为 ``now_text``）。
    """
    scope.require(project_id)

    reference = now or datetime.now()
    cutoff = now_text(reference - timedelta(days=days))

    rows = conn.execute(
        "SELECT * FROM host_metrics WHERE scope = ? AND ip = ? AND collected_at >= ?"
        " ORDER BY collected_at DESC, id DESC",
        (project_id, ip, cutoff),
    ).fetchall()

    return [MetricInfo.from_row(row) for row in rows]


def weekly_peaks(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metric: str,
    start: str,
    end: str,
) -> dict[str, MetricInfo]:
    """窗口内每台主机**峰值**那一条（``{ip: MetricInfo}``）。

    窗口**左闭右开** ``[start, end)``；``start`` / ``end`` 与 ``collected_at`` 同为
    :func:`iims_server.models.now_text` 口径（本地时区、秒精度、带偏移），沿用既有的
    **字符串比较**（与 :func:`list_metrics` 完全一致）。

    ``ORDER BY value DESC, collected_at ASC, id ASC``：并列时取**最早**出现的那次——
    确定性是承重的，报告"落盘那份"与"从 DB 重建那份"要求逐字节一致。
    窗口内没有任何数据的主机**不出现在返回值里**（由调用方按主机清单补「未采集」行）。
    """
    scope.require(project_id)

    rows = conn.execute(
        """SELECT ip, id, metric, value, text_value, collected_at FROM (
               SELECT ip, id, metric, value, text_value, collected_at,
                      ROW_NUMBER() OVER (
                          PARTITION BY ip ORDER BY value DESC, collected_at ASC, id ASC
                      ) AS rn
                 FROM host_metrics
                WHERE scope = ? AND metric = ? AND collected_at >= ? AND collected_at < ?
           ) WHERE rn = 1""",
        (project_id, metric, start, end),
    ).fetchall()
    return {row["ip"]: MetricInfo.from_row(row) for row in rows}


def weekly_latest(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    metrics: Sequence[str],
    start: str,
    end: str,
) -> dict[str, dict[str, MetricInfo]]:
    """窗口内**每台主机 × 每个指标**的最新一条（``{ip: {metric: MetricInfo}}``）。

    破并列口径与 :func:`list_metrics` 一致（``collected_at DESC, id DESC``）：``now_text``
    只到秒，同一秒补采两次时只按时间排序是未定义的。
    """
    scope.require(project_id)
    wanted = list(metrics)
    if not wanted:
        return {}

    placeholders = ",".join("?" * len(wanted))
    rows = conn.execute(
        f"""SELECT ip, id, metric, value, text_value, collected_at FROM (
                SELECT ip, id, metric, value, text_value, collected_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY ip, metric ORDER BY collected_at DESC, id DESC
                       ) AS rn
                  FROM host_metrics
                 WHERE scope = ? AND metric IN ({placeholders})
                   AND collected_at >= ? AND collected_at < ?
            ) WHERE rn = 1""",
        (project_id, *wanted, start, end),
    ).fetchall()

    result: dict[str, dict[str, MetricInfo]] = {}
    for row in rows:
        result.setdefault(row["ip"], {})[row["metric"]] = MetricInfo.from_row(row)
    return result


def latest_collected_at(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> str | None:
    """项目内**最近一次**采集时刻（概览卡的"上次采集"）；一条指标都没有时返回 ``None``。

    一条 SQL 解决，避免概览页对每台主机各查一次（N+1）。
    """
    scope.require(project_id)
    row = conn.execute(
        "SELECT MAX(collected_at) AS latest FROM host_metrics WHERE scope = ?", (project_id,)
    ).fetchone()
    return row["latest"] if row is not None else None


def get_metrics_summary(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> dict[str, float | str | None]:
    """获取主机最新指标摘要（每个 metric 取最近一条）。

    并列时同样用 ``id DESC`` 破并列（理由见 :func:`list_metrics`）。

    Returns:
        {metric_name: value} 字典。
    """
    scope.require(project_id)

    # 每个 metric 取最新一条（使用窗口函数）
    rows = conn.execute(
        """SELECT metric, value, text_value, collected_at
           FROM (
               SELECT metric, value, text_value, collected_at,
                      ROW_NUMBER() OVER (
                          PARTITION BY metric ORDER BY collected_at DESC, id DESC
                      ) as rn
               FROM host_metrics
               WHERE scope = ? AND ip = ?
           ) WHERE rn = 1""",
        (project_id, ip),
    ).fetchall()

    return {
        row["metric"]: (row["value"] if row["value"] is not None else row["text_value"])
        for row in rows
    }


#: 概览页「主机资源水位」要的两个指标（水位 = 容量类百分比，不含 CPU 这种瞬时值）。
WATER_METRICS: tuple[str, ...] = ("disk_usage", "memory_usage")


def latest_usage(
    scope: Scope,
    conn: sqlite3.Connection,
    metrics: Sequence[str] = WATER_METRICS,
) -> list[dict]:
    """可见项目里**每台启用主机**的最新水位——首页总览用，**一条 SQL**。

    为什么单开一个：总览是跨项目的，若沿用 :func:`get_metrics_summary` 就要
    「项目 × 主机」各查一次（N+1），项目一多首页会明显变慢。

    返回 ``[{"slug", "ip", "disk_usage": float|None, "memory_usage": ...}, …]``，
    按 ``(slug, ip)`` 升序（顺序稳定，页面与测试都对得上）。

    - **只算启用主机**：停用 = 不纳入巡检范围（与采集/报告同口径），水位图里不该出现；
    - **LEFT JOIN**：一台指标都没采到的主机**仍然出现**，对应指标为 ``None``——
      首页要能看出"有这台机器但没采到"，而不是让它悄悄消失；
    - 指标值只取 ``value``（数值列）：这两个指标都是数值型，文本列是给
      ``system_type`` 那类用的，混进来会变成字符串百分比。
    """
    wanted = list(metrics)
    if not wanted:
        return []
    visible = scope.visible_ids()
    # 空集合 = 什么都看不到（新用户没授权）：不能拼 `IN ()`（语法错误），直接回空。
    if visible is not None and not visible:
        return []

    placeholders = ",".join("?" * len(wanted))
    params: list[object] = list(wanted)
    scope_clause = ""
    if visible is not None:
        ids = list(visible)
        scope_clause = " AND a.scope IN (%s)" % ",".join("?" * len(ids))
        params.extend(ids)

    rows = conn.execute(
        f"""
        SELECT slug, ip, metric, value FROM (
            SELECT a.scope AS slug, a.ip AS ip, m.metric AS metric, m.value AS value,
                   ROW_NUMBER() OVER (
                       PARTITION BY a.scope, a.ip, m.metric
                       ORDER BY m.collected_at DESC, m.id DESC
                   ) AS rn
              FROM host_assets a
              LEFT JOIN host_metrics m
                     ON m.scope = a.scope AND m.ip = a.ip AND m.metric IN ({placeholders})
             WHERE a.enabled = 1{scope_clause}
        ) WHERE rn = 1
        """,
        params,
    ).fetchall()

    buckets: dict[tuple[str, str], dict] = {}
    for row in rows:
        item = buckets.setdefault(
            (row["slug"], row["ip"]),
            {"slug": row["slug"], "ip": row["ip"], **{name: None for name in wanted}},
        )
        if row["metric"] in item:  # LEFT JOIN 没匹配上时 metric 为 NULL
            item[row["metric"]] = row["value"]
    return [buckets[key] for key in sorted(buckets)]


# ---------- 项目级 SSH 凭据 ----------

def get_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> HostCredential | None:
    """取项目级 SSH 凭据（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_credential WHERE scope = ?", (project_id,)
    ).fetchone()
    return HostCredential.from_row(row) if row is not None else None


def upsert_credential(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    username: str,
    password: str | None,
    key_path: str | None,
    port: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> HostCredential:
    """新增或更新项目级 SSH 凭据；返回写入后的密文行。

    两个秘密参数是三态（与 `projects.set_webhook_enc` 的语义保持一致）：

    - ``None`` = **不修改**，保留库里现有密文（表单留空）；
    - ``""`` = **显式清空**（用户在"清除"复选框上打了勾）；
    - 其它 = 加密后落库。

    端口字段 ``port`` **不走三态**（端口永远有值，不可能"清空"）：``None`` = 保留现有值
    （表单留空时路由层把空串转 ``None``）；``int`` = 写新值（1-65535，路由层校验）。
    与主机级覆盖的端口语义**完全对称**（见 :func:`upsert_credential_override`）。

    要写非空密文而密钥不可读时抛 `SecretKeyUnavailableError`——**绝不**退化成写空串
    （那会把"加密失败"伪装成"用户没设置"，凭据悄悄丢了）。AAD 用固定 record_id +
    ``project_id``（slug），与 webhook 同一条链路。
    """

    scope.require(project_id)
    ts = _ts(now)

    key: bytes | None = None
    if password not in (None, "") or key_path not in (None, ""):
        # 只有真的要加密时才去读密钥；纯"清空/保留"不该因为密钥文件缺失而失败。
        # 密钥读取**刻意留在事务之外**：`load_master_key()` 是文件 I/O，而 `db.transaction`
        # 一进来就 BEGIN IMMEDIATE 拿了写锁——不能攥着写锁去读盘。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    with db.transaction(conn):
        _require_project(conn, project_id)
        # "现有行"必须在事务内、拿到写锁之后再读。在事务外读到的 existing 会过期，
        # 三个后果都是真的：
        #   1) 两个并发首写都看到 existing is None → 第二个 INSERT 撞 UNIQUE 约束
        #      （那不是 FOREIGN KEY 错，逃出去就是 500）；
        #   2) 并发删除后 existing 仍为真 → UPDATE 命中 0 行 → 下面 fetchone() 返回
        #      None → `HostCredential.from_row(None)` → TypeError 500；
        #   3) 最严重的是**静默复活**：线程 1 传 "" 清空密码，线程 2 基于过期的
        #      "保留"（None）把**旧密文**写回去，管理员刚清掉的秘密又活过来了。
        existing = conn.execute(
            "SELECT * FROM host_credential WHERE scope = ?", (project_id,)
        ).fetchone()
        current_password = existing["password_enc"] if existing is not None else ""
        current_key_path = existing["key_path_enc"] if existing is not None else ""
        # 端口有 DDL 默认 22，所以"没有该列的旧库"在 v8 迁移后也会拿到 22，
        # 这里只在有值时才写——避免给"占位 None"硬塞 22 把用户输入清空。
        current_port = existing["port"] if existing is not None else 22
        new_port = current_port if port is None else port

        new_password = _resolve_secret(
            password,
            current_password,
            key=key,
            record_id=HOST_CREDENTIAL_RECORD_ID,
            project_id=project_id,
        )
        new_key_path = _resolve_secret(
            key_path,
            current_key_path,
            key=key,
            record_id=HOST_KEY_RECORD_ID,
            project_id=project_id,
        )

        if existing is None:
            conn.execute(
                "INSERT INTO host_credential"
                " (scope, username, password_enc, key_path_enc, port, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (project_id, username, new_password, new_key_path, new_port, ts),
            )
        else:
            conn.execute(
                "UPDATE host_credential SET username=?, password_enc=?, key_path_enc=?,"
                " port=?, updated_at=? WHERE scope=?",
                (username, new_password, new_key_path, new_port, ts, project_id),
            )
        row = conn.execute(
            "SELECT * FROM host_credential WHERE scope = ?", (project_id,)
        ).fetchone()

    return HostCredential.from_row(row)


def delete_credential(scope: Scope, conn: sqlite3.Connection, project_id: str) -> bool:
    """删除项目级 SSH 凭据；未命中返回 ``False``（越权仍是 ``PermissionError``）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM host_credential WHERE scope = ?", (project_id,)
        )
    return cursor.rowcount > 0


# ---------- 主机级凭据覆盖（稀疏：有行 = 覆盖，无行 = 回退项目级默认）----------


def list_override_ips(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> frozenset[str]:
    """有覆盖的主机 ip 集合。**一条查询**，供列表页打"本机凭据"标记用（避免逐台查一遍）。

    过滤条件必须与 :func:`resolve_credential` 对"算不算已配置"的定义**保持同步**：两个密文列
    至少一个非空串（``""`` 在 `secretstore` 里就是"没有这个秘密"）。否则一台"覆盖行存在但
    两个字段都被清空"的主机会被列表页打上「本机凭据」，而详情页说"生效来源 = 项目默认"——
    同一个问题两个答案。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT ip FROM host_credential_override"
        " WHERE scope = ? AND (password_enc <> '' OR key_path_enc <> '')",
        (project_id,),
    ).fetchall()
    return frozenset(row["ip"] for row in rows)


def get_credential_override(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> HostCredential | None:
    """取一台主机的主机级覆盖（密文形态）；没配过返回 ``None``。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?", (project_id, ip)
    ).fetchone()
    return HostCredential.from_row(row) if row is not None else None


def upsert_credential_override(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    *,
    username: str,
    password: str | None,
    key_path: str | None,
    port: int | None = None,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> HostCredential:
    """新增或更新主机级覆盖；返回写入后的密文行。

    三态语义与 :func:`upsert_credential` **完全同构**（密码 / 私钥路径）：

    - ``None`` = **不修改**，保留库里现有密文（表单留空）；
    - ``""`` = **显式清空**该字段（"清除"复选框）；
    - 其它 = 加密后落库。

    端口字段 ``port`` 不走三态（端口**永远有值**，不可能"清空"）：``None`` = 保留现有值
    （表单留空时路由层把空串转 ``None``）；``int`` = 写新值（1-65535，路由层校验）。

    要写非空密文而密钥不可读时抛 `SecretKeyUnavailableError`——**绝不**退化成写空串
    （那会把"加密失败"伪装成"用户没设置"，凭据悄悄丢了）。AAD 按 ip 绑定，理由见
    `override_password_record_id` / `override_key_record_id`。

    主机必须已登记：否则撞的是复合外键，报错不可操作，这里先给出中文的
    ``主机不存在：<ip>``。
    """
    scope.require(project_id)
    ts = _ts(now)

    key: bytes | None = None
    if password not in (None, "") or key_path not in (None, ""):
        # 只有真的要加密时才去读密钥；纯"清空/保留"不该因为密钥文件缺失而失败。
        # 密钥读取**刻意留在事务之外**（与 `upsert_credential` 对称）：它是文件 I/O，
        # 不能攥着 BEGIN IMMEDIATE 拿到的写锁去读盘。
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密该主机的 SSH 凭据（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )

    try:
        with db.transaction(conn):
            _require_project(conn, project_id)
            # 主机必须已登记：否则撞外键时的报错不可操作，先自己抛中文错
            if conn.execute(
                "SELECT 1 FROM host_assets WHERE scope = ? AND ip = ?", (project_id, ip)
            ).fetchone() is None:
                raise PermissionError(f"主机不存在：{ip}")
            # "现有行"同样在事务内、拿到写锁之后再读——理由与 `upsert_credential` 完全一样
            # （并发首写撞 UNIQUE / 并发删除导致 `from_row(None)` / 静默复活刚被清空的秘密）。
            # 这两处必须一起改：只修一边正是当初覆盖路径修好了、项目级还漏着的原因。
            existing = conn.execute(
                "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?",
                (project_id, ip),
            ).fetchone()
            current_password = existing["password_enc"] if existing is not None else ""
            current_key_path = existing["key_path_enc"] if existing is not None else ""
            # 端口有 DDL 默认 22，所以"没有该列的旧库"在 v7 迁移后也会拿到 22，
            # 这里只在有值时才写——避免给"占位 None"硬塞 22 把用户输入清空。
            current_port = existing["port"] if existing is not None else 22
            new_port = current_port if port is None else port

            new_password = _resolve_secret(
                password,
                current_password,
                key=key,
                record_id=override_password_record_id(ip),
                project_id=project_id,
            )
            new_key_path = _resolve_secret(
                key_path,
                current_key_path,
                key=key,
                record_id=override_key_record_id(ip),
                project_id=project_id,
            )

            if existing is None:
                conn.execute(
                    "INSERT INTO host_credential_override"
                    " (scope, ip, username, password_enc, key_path_enc, port, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (project_id, ip, username, new_password, new_key_path, new_port, ts),
                )
            else:
                conn.execute(
                    "UPDATE host_credential_override SET username=?, password_enc=?,"
                    " key_path_enc=?, port=?, updated_at=? WHERE scope=? AND ip=?",
                    (username, new_password, new_key_path, new_port, ts, project_id, ip),
                )
            row = conn.execute(
                "SELECT * FROM host_credential_override WHERE scope = ? AND ip = ?",
                (project_id, ip),
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        # 兜底（**不可达**）：上一句主机存在性检查已在同一事务里挡掉了外键失败，这一支是
        # 计划要求的 belt-and-braces——别在这里找能触发它的路径。
        if "FOREIGN KEY" in str(exc):
            raise PermissionError(f"主机不存在：{ip}") from exc
        raise

    return HostCredential.from_row(row)


def delete_credential_override(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> bool:
    """删除主机级覆盖（= 回退项目级默认）；未命中返回 ``False``（越权仍 `PermissionError`）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM host_credential_override WHERE scope = ? AND ip = ?", (project_id, ip)
        )
    return cursor.rowcount > 0


def resolve_credential(
    scope: Scope, conn: sqlite3.Connection, project_id: str, ip: str
) -> ResolvedCredential:
    """解析一台主机**实际生效**的凭据（密文形态）与来源。

    回退规则只有这一处实现（才好单测）：主机级覆盖**非空**就用它，否则回退项目级默认，
    两处都没有 → ``("none", None)``。

    "非空"指两个秘密列里至少有一个非空串：覆盖行存在但两个字段都被清空，等于没配
    （`""` 在 `secretstore` 的语义就是"没有这个秘密"）。
    """
    scope.require(project_id)
    override = get_credential_override(scope, conn, project_id, ip)
    if override is not None and (override.password_enc or override.key_path_enc):
        return ResolvedCredential(credential=override, source="override")
    project_level = get_credential(scope, conn, project_id)
    if project_level is not None and (
        project_level.password_enc or project_level.key_path_enc
    ):
        return ResolvedCredential(credential=project_level, source="project")
    return ResolvedCredential(credential=None, source="none")


# ---------- 时序聚合查询（v1.1 趋势基线） ----------


def list_metrics_daily(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metric: str,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> list[dict]:
    """按日聚合指标数据（趋势图用）。

    每日取该指标的平均值，返回按日期升序排列的列表。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        ip: 主机 IP。
        metric: 指标名称（如 'cpu_usage'）。
        days: 时间窗口（天数，默认 7）。
        now: 参考时间（测试用）。

    Returns:
        [{"date": "2026-11-01", "value": 72.5, "count": 4}, ...]
        value 是该日的平均值；count 是该日的采样点数。
    """
    scope.require(project_id)
    reference = now or datetime.now()
    cutoff = now_text(reference - timedelta(days=days))

    # SQLite 的 date() 函数提取日期部分，按日分组求平均
    rows = conn.execute(
        """SELECT DATE(collected_at) as day, AVG(value) as avg_value, COUNT(*) as cnt
           FROM host_metrics
           WHERE scope = ? AND ip = ? AND metric = ?
                 AND collected_at >= ? AND value IS NOT NULL
           GROUP BY DATE(collected_at)
           ORDER BY day ASC""",
        (project_id, ip, metric, cutoff),
    ).fetchall()

    return [
        {"date": row["day"], "value": round(row["avg_value"], 2) if row["avg_value"] else None, "count": row["cnt"]}
        for row in rows
    ]


def compute_metric_stats(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    ip: str,
    metric: str,
    *,
    days: int = 7,
    now: datetime | None = None,
) -> dict:
    """计算指标在时间窗口内的统计值（均值、最大值、最小值、当前值）。

    用于趋势基线展示：当前值 vs 历史均值，以及偏离度计算。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        ip: 主机 IP。
        metric: 指标名称。
        days: 时间窗口（天数）。
        now: 参考时间。

    Returns:
        {
            "current": 75.6,      # 最新一条的值
            "avg": 70.2,          # 窗口内平均值
            "max": 85.3,          # 窗口内最大值
            "min": 58.1,          # 窗口内最小值
            "deviation": 7.7,     # 偏离度百分比：(current - avg) / avg * 100
            "sample_count": 28,   # 采样点数
        }
        如果没有数据，所有值返回 None。
    """
    scope.require(project_id)
    reference = now or datetime.now()
    cutoff = now_text(reference - timedelta(days=days))

    row = conn.execute(
        """SELECT
               AVG(value) as avg_val,
               MAX(value) as max_val,
               MIN(value) as min_val,
               COUNT(*) as cnt
           FROM host_metrics
           WHERE scope = ? AND ip = ? AND metric = ?
                 AND collected_at >= ? AND value IS NOT NULL""",
        (project_id, ip, metric, cutoff),
    ).fetchone()

    if not row or row["cnt"] == 0:
        return {
            "current": None,
            "avg": None,
            "max": None,
            "min": None,
            "deviation": None,
            "sample_count": 0,
        }

    avg_val = row["avg_val"]
    max_val = row["max_val"]
    min_val = row["min_val"]
    count = row["cnt"]

    # 获取最新一条的值作为 current
    latest = conn.execute(
        """SELECT value FROM host_metrics
           WHERE scope = ? AND ip = ? AND metric = ? AND value IS NOT NULL
           ORDER BY collected_at DESC, id DESC
           LIMIT 1""",
        (project_id, ip, metric),
    ).fetchone()

    current = latest["value"] if latest else None

    # 计算偏离度
    deviation = None
    if current is not None and avg_val is not None and avg_val != 0:
        deviation = round((current - avg_val) / avg_val * 100, 1)

    return {
        "current": round(current, 2) if current is not None else None,
        "avg": round(avg_val, 2) if avg_val is not None else None,
        "max": round(max_val, 2) if max_val is not None else None,
        "min": round(min_val, 2) if min_val is not None else None,
        "deviation": deviation,
        "sample_count": count,
    }
