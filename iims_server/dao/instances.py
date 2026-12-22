# iims_server/dao/instances.py
"""数据库巡检 DAO：`db_instance` 表（S2 计划 Task 7）。

**权威**：数据库巡检以 SQLite 表为唯一权威，服务端不写也不读每项目的
``db_instances.json``（S2 计划 §0.2 第 9 条）。导入（Task 8）走本模块的
`replace_all` / `merge_by_name` **整组写入**，避免导入走 N 层事务。

六条要一直守住的约定：

1. **`scope` 是第一个位置参数且无默认值**（防线 1，``tests/test_server_memberships.py``
   的元用例遍历整个 ``dao/`` 目录钉住它）；每个函数先 ``scope.require(project_id)``，
   越权一律 ``PermissionError``，与"项目不存在"不可区分。
2. **每个按 id 取数的函数都同时按 `project_id` 过滤**：``db_instance.id`` 是**全局**
   ``PRIMARY KEY``，只按 id 查会让"对自己项目 B 有权"的调用者用 A 的 id 改掉 A 的行
   （授权项目之间的 IDOR，Task 6 评审 F1）。用例
   ``test_cross_project_instance_id_cannot_be_read_or_written`` 对"逐字段不变"下断言。
3. **校验复用 core**：``core.db_models.validate_instance`` 的结果原样翻成中文
   `ValidationError`——本模块**不另写**一套 kind / host / port / 超时规则。
   ``port=None`` 按 ``core.config.DB_DEFAULT_PORTS[kind]`` 取默认值。
4. **`system` 永远显式写 `core.models.system_of(name)`**，绝不依赖列默认值 ``''``
   （那是 ``system_of()`` 永远产生不了的值，Task 1 评审第 2 条）。
5. **时间戳显式写**：每条 INSERT 自带 ``created_at``/``updated_at``，每条 UPDATE 显式刷
   ``updated_at``（DDL 没有 DB 默认值，漏写直接 ``IntegrityError``）。
6. **密码落库即密文，明文只存在于本次调用的内存里**（规格 §8.4）：
   - ``create`` / ``replace_all`` / ``merge_by_name`` 的新增行：**先算出行 id**
     （``uuid4().hex``）再 ``encrypt_secret(..., record_id=<该 id>, project_id=<slug>)``
     ——AAD 里的 ``record_id`` 就是行的主键，这是"密文绑记录"的落地方式；
   - ``update``：``password=None`` → **该列不进 SET，密文逐字节不变**；``password=""`` →
     **显式清空**（列置 ``""``，Task 4 的"空串 = 没有秘密"）；非空 → 用**既有行 id**
     重新加密（换成新 uuid 会让那一行此后再也解不开）；
   - ``merge_by_name`` 命中本地同名行时同样用**既有行 id** 重新加密；
   - **读函数只返回 `password_enc`，本模块不提供任何"顺手解密"的读接口**（防止将来有人
     在列表页解密让明文进模板/日志）。解密只在 S3 执行器需要连库时做一次。

``project_id`` 是 **slug**（FK → ``project(slug)``），不是 ``Project.project_id``（uuid4）——
写 uuid 会被外键拒（Task 1 评审的 Important 发现；守卫用例见
``tests/test_server_dao_instances.py::test_system_and_project_id_follow_task1_constraints``）。
AAD 的 `project_id` 也必须是 slug（§0.2 第 13 条：混用 slug 与 uuid 会让解密抛
"密钥不匹配"这种极具误导性的错误）。

领域错误的四种表现：写不进去（重名）→ `DuplicateNameError`；字段不合法 → `ValidationError`；
按 id 改/取一条不存在的行 → `InstanceNotFoundError`；项目不存在 → `ProjectNotFoundError`
（继承 ``PermissionError``，路由统一 404）；另外 ``delete`` / ``delete_many`` /
``set_enabled_many`` 在"不受限 + 确实没有这些行"时返回 ``False`` / ``0``。

**`IntegrityError` 的归因是收窄的**（Task 6 评审 F3）：只有 ``UNIQUE constraint failed`` 才翻成
`DuplicateNameError`，``FOREIGN KEY constraint failed`` 才翻成 `ProjectNotFoundError`，其余
（例如 ``note=None`` 撞 ``note TEXT NOT NULL``）**原样抛出**让真因可见。

**存在性检查与取行都在同一层事务内**（Task 6 评审 F2/F4）：``db.transaction`` 不可嵌套，
所以是"把检查搬进去"，不是"外面再包一层事务"。``BEGIN IMMEDIATE`` 的写锁 + 同事务内的
复查，保证并发删行/删项目不会退化成裸 `TypeError` / `IntegrityError`（500）。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from typing import Iterable, Sequence

from iims_server.core import db_models as core_db_models
from iims_server.core import models as core_models
from iims_server.core.config import DB_DEFAULT_PORTS

from .. import db, secretstore
from ..models import DbInstance, NewInstance, now_text
from .projects import ProjectNotFoundError
from .scope import Scope

__all__ = [
    "DuplicateNameError",
    "InstanceNotFoundError",
    "ValidationError",
    "list_for_project",
    "get",
    "count_for_project",
    "create",
    "update",
    "delete",
    "set_enabled_many",
    "delete_many",
    "replace_all",
    "merge_by_name",
]


class DuplicateNameError(Exception):
    """同一项目里已有同名数据库巡检（``UNIQUE (project_id, name)``）。"""


class InstanceNotFoundError(PermissionError):
    """数据库巡检不存在（或不在可见范围内）。

    刻意继承 ``PermissionError``：路由层已有"越权 → 404"的统一处理器，这样"不存在"与
    "无权"对外字节一致，没有存在性 oracle（与 ``projects.ProjectNotFoundError`` 同一决定）。
    """


class ValidationError(Exception):
    """字段校验没通过；消息是 ``core.db_models.validate_instance`` 的中文错误（单条）。"""


# ---------- 内部助手 ----------

def _resolve_port(kind: str, port: int | None) -> int | None:
    """`port=None` → 按 kind 取默认端口；未知 kind 保持 None，让 core 报"类型"错误。

    先解析再校验，所以 ``kind="postgres", port=None`` 拿到的仍是「类型必须是 MySQL、Redis
    或 Doris」（如果这里返回 0/None 之外的兜底值，用户会先看到一条无关的端口报错）。
    """
    if port is not None:
        return port
    return DB_DEFAULT_PORTS.get(kind, port)


def _validate(
    *, name: str, kind: str, host: str, port: int | None, timeout_seconds: float
) -> None:
    """复用 core 的规则：构造一个临时 core `DbInstance` 跑 ``validate_instance``。

    ``validate_instance`` 是**单条**消息（与 ``validate_target`` 返回 list 不同），所以这里
    不做 ``；`` 拼接，原样翻成领域异常。密码传占位串——``validate_instance`` **不看密码内容**，
    绝不要把真实口令放进这个探针对象（它在内存里多活一份没有任何好处）。
    """
    probe = core_db_models.DbInstance(
        name=name,
        kind=kind,
        host=host,
        port=port,
        username="",
        password="占位",
        database="",
        timeout_seconds=timeout_seconds,
    )
    message = core_db_models.validate_instance(probe, existing=None)
    if message:
        raise ValidationError(message)


def _validate_item(item: NewInstance) -> None:
    _validate(
        name=item.name,
        kind=item.kind,
        host=item.host,
        port=_resolve_port(item.kind, item.port),
        timeout_seconds=item.timeout_seconds,
    )


def _fetch(conn: sqlite3.Connection, project_id: str, instance_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM db_instance WHERE project_id = ? AND id = ?", (project_id, instance_id)
    ).fetchone()


def _rows_for_project(conn: sqlite3.Connection, project_id: str) -> list[sqlite3.Row]:
    """本地行（只要 id / name）：`merge_by_name` 的匹配集合。

    单独成函数是为了能被"取行必须在事务内"的用例 monkeypatch 观测（评审 F4）。
    """
    return conn.execute(
        "SELECT id, name FROM db_instance WHERE project_id = ?", (project_id,)
    ).fetchall()


def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    """项目行必须存在（FK 会兜底，但裸的 ``FOREIGN KEY constraint failed`` 不可操作）。

    只在**会 INSERT 行**的函数里调（create / replace_all / merge_by_name）：批量改删
    在项目不存在时返回 0 更贴近 ``int``/``bool`` 的返回契约。

    **必须在写函数自己的那层事务内调用**（评审 F4）：检查与 INSERT 之间隔着事务边界时，
    并发删项目会让 FK 失败穿到页面（单 worker + 线程池下可达）。
    """
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")


def _encrypt(password: str, master_key: bytes, instance_id: str, project_id: str) -> str:
    """加密一行的口令：AAD 的 ``record_id`` **必须**是这一行的主键，``project_id`` 是 slug。

    空串按"没有这个秘密"原样返回 ``""``（``secretstore.encrypt_secret`` 的既定约定），
    所以 ``password=""`` 落库就是 ``""``。
    """
    return secretstore.encrypt_secret(
        password, master_key, record_id=instance_id, project_id=project_id
    )


def _insert(
    conn: sqlite3.Connection,
    project_id: str,
    item: NewInstance,
    master_key: bytes,
    ts: str,
) -> str:
    """插一行并返回新 id；``system`` 显式由 ``system_of(name)`` 派生。

    **行 id 先算出来再加密**（计划 Task 7 的硬要求）：AAD 里的 ``record_id`` 就是它，
    没有 id 就无从绑定。明文只在这里的局部变量里存在，落库的是密文。
    """
    instance_id = uuid.uuid4().hex
    password_enc = _encrypt(item.password, master_key, instance_id, project_id)
    conn.execute(
        "INSERT INTO db_instance"
        "(id, project_id, name, system, kind, host, port, username, password_enc,"
        " database, timeout_seconds, enabled, note, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            instance_id,
            project_id,
            item.name,
            core_models.system_of(item.name),
            item.kind,
            item.host,
            _resolve_port(item.kind, item.port),
            item.username,
            password_enc,
            item.database,
            item.timeout_seconds,
            int(item.enabled),
            item.note,
            ts,
            ts,
        ),
    )
    return instance_id


def _update_row(
    conn: sqlite3.Connection,
    project_id: str,
    instance_id: str,
    item: NewInstance,
    password_enc: str | None,
    ts: str,
) -> None:
    """刷一行（id / created_at 不动；``system`` 按新 name 重算，``updated_at`` 显式刷新）。

    ``password_enc=None`` = **不动密码列**（该列不进 SET）：这是"留空不修改"在 SQL 层的
    唯一表达方式。``""`` 与密文都是**要写**的值（显式清空 / 重新加密），两者不能混。
    ``item.password`` 在这里**不被读取**——口令已由调用方加密好经 ``password_enc`` 传入，
    这个 DTO 只提供非密码列。
    """
    assignments = [
        "name=?",
        "system=?",
        "kind=?",
        "host=?",
        "port=?",
        "username=?",
        "database=?",
        "timeout_seconds=?",
        "enabled=?",
        "note=?",
        "updated_at=?",
    ]
    values: list[object] = [
        item.name,
        core_models.system_of(item.name),
        item.kind,
        item.host,
        _resolve_port(item.kind, item.port),
        item.username,
        item.database,
        item.timeout_seconds,
        int(item.enabled),
        item.note,
        ts,
    ]
    if password_enc is not None:
        assignments.append("password_enc=?")
        values.append(password_enc)
    values.extend((project_id, instance_id))
    conn.execute(
        f"UPDATE db_instance SET {', '.join(assignments)} WHERE project_id=? AND id=?", values
    )


def _in_clause(ids: Iterable[str]) -> tuple[str, list[str]]:
    values = list(ids)
    return ",".join("?" for _ in values), values


# 下面两个归因助手与 `targets.py` 的同名函数一字不差（SQLite 的错误文本与表无关）。
# 刻意各自保留一份：跨 DAO 模块 import 私有助手会让"改 targets 顺手影响 instances"，
# 而这两行代码的重复成本远低于那条隐式耦合。
def _is_unique_violation(exc: sqlite3.IntegrityError) -> bool:
    """只认 ``UNIQUE constraint failed``（Task 6 评审 F3）。"""
    return "UNIQUE" in str(exc)


def _is_missing_project(exc: sqlite3.IntegrityError) -> bool:
    """只认 ``FOREIGN KEY constraint failed``：它是"项目行在检查之后消失了"的唯一信号。"""
    return "FOREIGN KEY" in str(exc)


# ---------- 读 ----------

def list_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[DbInstance]:
    """项目的全部数据库巡检，**`ORDER BY system, name`**（页面与报告的分组口径一致）。

    只返回 ``password_enc``（密文）；**没有**"顺便解密"的开关参数。
    """
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM db_instance WHERE project_id = ? ORDER BY system, name", (project_id,)
    ).fetchall()
    return [DbInstance.from_row(row) for row in rows]


def get(
    scope: Scope, conn: sqlite3.Connection, project_id: str, instance_id: str
) -> DbInstance | None:
    """按 (项目, id) 取一条；越权抛 ``PermissionError``，不受限时不存在返回 ``None``。"""
    scope.require(project_id)
    row = _fetch(conn, project_id, instance_id)
    return DbInstance.from_row(row) if row is not None else None


def count_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> int:
    """项目的数据库巡检条数（页头概览用）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM db_instance WHERE project_id = ?", (project_id,)
    ).fetchone()
    return int(row["n"])


# ---------- 写 ----------

def create(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    kind: str,
    host: str,
    port: int | None,
    username: str,
    password: str,
    database: str,
    timeout_seconds: float,
    enabled: bool,
    note: str,
    master_key: bytes,
    now: datetime | None = None,
) -> DbInstance:
    """新增一条数据库巡检；重名 → `DuplicateNameError`，字段不合法 → `ValidationError`。

    ``password`` 是**明文**，只存在于本次调用的内存里：行 id 先算出来，再用它当 AAD 的
    ``record_id`` 加密。``password=""`` → 列也是 ``""``（"没有这个秘密"）。

    ``project_id`` 必须是**已存在**的项目 slug：DAO 层给中文的 ``项目不存在：…``
    （继承 ``PermissionError``），不让裸的 FK 报错漏到页面。
    """
    scope.require(project_id)
    resolved_port = _resolve_port(kind, port)
    _validate(name=name, kind=kind, host=host, port=resolved_port, timeout_seconds=timeout_seconds)
    item = NewInstance(
        name=name,
        kind=kind,
        host=host,
        port=resolved_port,
        username=username,
        password=password,
        database=database,
        timeout_seconds=timeout_seconds,
        enabled=enabled,
        note=note,
    )

    ts = now_text(now)
    try:
        with db.transaction(conn):
            # 项目存在性检查**在事务内**：放事务外时并发删项目会让 INSERT 撞外键，
            # 页面拿到的是裸的 `FOREIGN KEY constraint failed`（500）而不是中文的
            # `项目不存在：…`；收窄归因（F3）之前它还会被误报成"同名数据库巡检已存在"。
            _require_project(conn, project_id)
            instance_id = _insert(conn, project_id, item, master_key, ts)
            row = _fetch(conn, project_id, instance_id)
    except sqlite3.IntegrityError as exc:
        # **收窄归因**：只翻译真的重名与外键失败，其余原样抛（评审 F3）。
        if _is_unique_violation(exc):
            raise DuplicateNameError(f"同名数据库巡检已存在：{name}") from exc
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return DbInstance.from_row(row)


def update(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    instance_id: str,
    *,
    name: str,
    kind: str,
    host: str,
    port: int | None,
    username: str,
    password: str | None = None,
    database: str,
    timeout_seconds: float,
    enabled: bool,
    note: str,
    master_key: bytes,
    now: datetime | None = None,
) -> DbInstance:
    """整体覆盖一条数据库巡检（表单是"整行提交"）；``id`` 与 ``created_at`` 永不变。

    **普通字段全是必填关键字、只有 ``password`` 可为 ``None``**（见偏差记录：计划代码块把普通
    字段也写成可选，那会让"整行提交"与"局部修改"两种语义混在同一个函数里，且校验无从下手）。
    ``password`` 的三种语义：``None`` → 不修改（该列不进 SET，密文逐字节不变）；
    ``""`` → 显式清空；非空 → 用**既有行 id** 重新加密。

    不存在（或越权）→ `InstanceNotFoundError`；重名 → `DuplicateNameError`。
    """
    scope.require(project_id)
    resolved_port = _resolve_port(kind, port)
    _validate(name=name, kind=kind, host=host, port=resolved_port, timeout_seconds=timeout_seconds)
    # DTO 只带非密码列：口令经 `_encrypt` 单独处理，绝不放进会被到处传的 DTO。
    item = NewInstance(
        name=name,
        kind=kind,
        host=host,
        port=resolved_port,
        username=username,
        password="",
        database=database,
        timeout_seconds=timeout_seconds,
        enabled=enabled,
        note=note,
    )

    ts = now_text(now)
    try:
        with db.transaction(conn):
            # 取行与写行必须**同一层事务**（评审 F2）：预检放事务外时，并发删除窗口里
            # `_update_row` 写 0 行、随后的 `_fetch` 返回 None，`from_row(None)` 抛
            # `TypeError` → 500，而不是"不存在"的 404。
            if _fetch(conn, project_id, instance_id) is None:
                raise InstanceNotFoundError(f"数据库巡检不存在：{instance_id}")
            # None = 不动密码列；"" 与密文都是要写的值（Task 7 的三条密码语义）
            password_enc = (
                None if password is None else _encrypt(password, master_key, instance_id, project_id)
            )
            _update_row(conn, project_id, instance_id, item, password_enc, ts)
            row = _fetch(conn, project_id, instance_id)
            if row is None:
                # 同一事务 + BEGIN IMMEDIATE 的写锁下到不了这里；这是兜底，保证**任何**
                # 情况下都是领域错误，而不是 from_row(None) 的 TypeError。
                raise InstanceNotFoundError(f"数据库巡检不存在：{instance_id}")
    except sqlite3.IntegrityError as exc:
        if _is_unique_violation(exc):
            raise DuplicateNameError(f"同名数据库巡检已存在：{name}") from exc
        raise
    return DbInstance.from_row(row)


def delete(scope: Scope, conn: sqlite3.Connection, project_id: str, instance_id: str) -> bool:
    """删除一条；未命中返回 ``False``（越权仍是 ``PermissionError``：``scope.require()`` 先跑）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM db_instance WHERE project_id = ? AND id = ?", (project_id, instance_id)
        )
    return cursor.rowcount > 0


def set_enabled_many(
    scope: Scope, conn: sqlite3.Connection, project_id: str, instance_ids: Sequence[str], enabled: bool
) -> int:
    """批量启停，返回命中的行数；空 id 列表返回 0（SQL 的 ``IN ()`` 是语法错误，必须短路）。"""
    scope.require(project_id)
    if not instance_ids:
        return 0
    placeholders, values = _in_clause(instance_ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE db_instance SET enabled=?, updated_at=?"
            f" WHERE project_id=? AND id IN ({placeholders})",
            (int(bool(enabled)), now_text(), project_id, *values),
        )
    return cursor.rowcount


def delete_many(
    scope: Scope, conn: sqlite3.Connection, project_id: str, instance_ids: Sequence[str]
) -> int:
    """批量删除，返回删除的行数；空 id 列表返回 0。"""
    scope.require(project_id)
    if not instance_ids:
        return 0
    placeholders, values = _in_clause(instance_ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"DELETE FROM db_instance WHERE project_id=? AND id IN ({placeholders})",
            (project_id, *values),
        )
    return cursor.rowcount


# ---------- 导入（Task 8）：整组写入，各自只开一层事务 ----------

def replace_all(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    items: Sequence[NewInstance],
    master_key: bytes,
    now: datetime | None = None,
) -> int:
    """整组替换：先清空该项目的实例，再按 ``items`` 顺序插入；返回写入条数。

    **一层事务**（导入适配器不写每项目文件，所以这里就是唯一的落点；写成"循环调 create"
    会走 N 层事务，违反 Task 8 的"整组写入一次事务"）。载荷内同名 → `DuplicateNameError`
    且整组回滚。每行的口令用它**自己的新行 id** 当 AAD 加密。
    """
    scope.require(project_id)
    for item in items:
        _validate_item(item)

    ts = now_text(now)
    try:
        with db.composable_transaction(conn):
            # 项目检查与整组写入**同一层事务**（评审 F4）：检查放事务外时，并发删项目
            # 会让 INSERT 撞外键、裸的 IntegrityError 直接 500。
            _require_project(conn, project_id)
            conn.execute("DELETE FROM db_instance WHERE project_id = ?", (project_id,))
            seen: set[str] = set()
            for item in items:
                if item.name in seen:
                    raise DuplicateNameError(f"同名数据库巡检已存在：{item.name}")
                seen.add(item.name)
                _insert(conn, project_id, item, master_key, ts)
    except sqlite3.IntegrityError as exc:
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return len(items)


def merge_by_name(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    items: Sequence[NewInstance],
    master_key: bytes,
    now: datetime | None = None,
) -> tuple[int, int, int]:
    """按 ``name`` 合并：同名以传入项为准（更新）、本地独有保留；返回 ``(added, updated, kept)``。

    计数与"谁赢"的口径逐条对齐 ``core.project_bundle._merge_counts`` / ``_merge_by_name``
    （Task 8 的导入等价性以 core 为预言机）：计数按**去重后的 name 集合**算，包内同名
    **后者覆盖**。**顺序不对齐**——本 DAO 一律 ``ORDER BY system, name``，不保留 core 的
    "本地顺序 + 新增追加"（那是文件口径的展示约定）。

    同名命中的行口令用**既有行 id** 重新加密（不是新 uuid）——否则更新过的行此后再也解不开。
    同样只开**一层事务**。
    """
    scope.require(project_id)
    for item in items:
        _validate_item(item)

    incoming: dict[str, NewInstance] = {}
    for item in items:
        incoming[item.name] = item  # 包内同名：后者覆盖（与 core._merge_by_name 同）

    ts = now_text(now)
    try:
        with db.composable_transaction(conn):
            # 项目检查与本地行 SELECT 都搬进事务（评审 F4）：放外面时并发删项目/删行
            # 会让后续 INSERT 撞外键，裸的 IntegrityError 直接 500。
            _require_project(conn, project_id)
            rows = _rows_for_project(conn, project_id)
            local_names = {row["name"] for row in rows}
            incoming_names = set(incoming)
            added = len(incoming_names - local_names)
            updated = len(incoming_names & local_names)
            kept = len(local_names - incoming_names)

            local_ids = {row["name"]: row["id"] for row in rows}
            for name, item in incoming.items():
                instance_id = local_ids.get(name)
                if instance_id is None:
                    _insert(conn, project_id, item, master_key, ts)
                else:
                    password_enc = _encrypt(item.password, master_key, instance_id, project_id)
                    _update_row(conn, project_id, instance_id, item, password_enc, ts)
    except sqlite3.IntegrityError as exc:
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return (added, updated, kept)
