# iims_server/dao/targets.py
"""应用巡检 DAO：`http_target` 表（S2 计划 Task 6）。

**权威**：检查项以 SQLite 表为唯一权威，服务端不写也不读每项目的 ``targets.json``
（S2 计划 §0.2 第 9 条）。导入（Task 8）走本模块的 `replace_all` / `merge_by_name`
**整组写入**，避免导入走 N 层事务。

四条要一直守住的约定：

1. **`scope` 是第一个位置参数且无默认值**（防线 1，``tests/test_server_memberships.py``
   的元用例遍历整个 ``dao/`` 目录钉住它）；每个函数先 ``scope.require(project_id)``，
   越权一律 ``PermissionError``，与"项目不存在"不可区分。
2. **校验复用 core**：``core.models.validate_target`` 的结果用 ``；`` 拼成中文
   `ValidationError`——本模块**不另写**一套 URL / 状态码 / 超时规则。
3. **`system` 永远显式写 `core.models.system_of(name)`**，绝不依赖列默认值 ``''``
   （那是 ``system_of()`` 永远产生不了的值，Task 1 评审第 2 条）。
4. **时间戳显式写**：每条 INSERT 自带 ``created_at``/``updated_at``，每条 UPDATE 显式刷
   ``updated_at``（DDL 没有 DB 默认值，漏写直接 ``IntegrityError``）。

``project_id`` 是 **slug**（FK → ``project(slug)``），不是 ``Project.project_id``（uuid4）——
写 uuid 会被外键拒（Task 1 评审的 Important 发现；守卫用例见
``tests/test_server_dao_targets.py::test_project_id_column_holds_a_slug_not_a_uuid``）。

领域错误的三种表现：写不进去（重名）→ `DuplicateNameError`；字段不合法 → `ValidationError`；
项目不存在 → `ProjectNotFoundError`（继承 ``PermissionError``，路由统一 404）；另外
``delete`` / ``delete_many`` / ``set_enabled_many`` 在"不受限 + 确实没有这些行"时返回
``False`` / ``0``（越权仍是 ``PermissionError``，因为 ``scope.require()`` 先跑）。

**`IntegrityError` 的归因是收窄的**（Task 6 评审 F3）：只有 ``UNIQUE constraint failed`` 才翻成
`DuplicateNameError`，``FOREIGN KEY constraint failed`` 才翻成 `ProjectNotFoundError`，其余
（例如 ``note=None`` 撞 ``note TEXT NOT NULL``）**原样抛出**让真因可见——无差别归因会把
"NOT NULL 违约"报成"同名检查项已存在"，既撒谎又藏 bug。

**存在性检查与取行都在同一层事务内**（Task 6 评审 F2/F4）：``db.transaction`` 不可嵌套，
所以是"把检查搬进去"，不是"外面再包一层事务"。``BEGIN IMMEDIATE`` 的写锁 + 同事务内的
复查，保证并发删行/删项目不会退化成裸 `TypeError` / `IntegrityError`（500）。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime
from typing import Iterable, Sequence

from iims_server.core import models as core_models

from .. import db
from ..models import HttpTarget, NewTarget, now_text
from .projects import ProjectNotFoundError
from .scope import Scope

__all__ = [
    "DuplicateNameError",
    "TargetNotFoundError",
    "ValidationError",
    "list_for_project",
    "get",
    "count_for_project",
    "create",
    "update",
    "delete",
    "set_enabled_many",
    "set_link_mode_many",
    "delete_many",
    "replace_all",
    "merge_by_name",
]


class DuplicateNameError(Exception):
    """同一项目里已有同名检查项（``UNIQUE (project_id, name)``）。"""


class TargetNotFoundError(PermissionError):
    """检查项不存在（或不在可见范围内）。

    刻意继承 ``PermissionError``：路由层已有"越权 → 404"的统一处理器，这样"不存在"与
    "无权"对外字节一致，没有存在性 oracle（与 ``projects.ProjectNotFoundError`` 同一决定）。
    """


class ValidationError(Exception):
    """字段校验没通过；消息是 ``core.models.validate_target`` 的中文错误 ``；`` 拼接。"""


# ---------- 内部助手 ----------

def _validate(name: str, url: str, expected_status: int | None, timeout_seconds) -> None:
    """复用 core 的规则；有错就拼成一条中文消息（页面只显示一行提示）。"""
    errors = core_models.validate_target(name, url, expected_status, timeout_seconds)
    if errors:
        raise ValidationError("；".join(errors))


def _validate_item(item: NewTarget) -> None:
    _validate(item.name, item.url, item.expected_status, item.timeout_seconds)


def _fetch(conn: sqlite3.Connection, project_id: str, target_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM http_target WHERE project_id = ? AND id = ?", (project_id, target_id)
    ).fetchone()


def _require_project(conn: sqlite3.Connection, project_id: str) -> None:
    """项目行必须存在（FK 会兜底，但裸的 ``FOREIGN KEY constraint failed`` 不可操作）。

    只在**会 INSERT 行**的函数里调（create / replace_all / merge_by_name）：批量改删
    在项目不存在时返回 0 更贴近 ``int``/``bool`` 的返回契约（与 ``projects.delete`` 未命中
    返回 ``False`` 同款）。

    **必须在写函数自己的那层事务内调用**（评审 F4）：检查与 INSERT 之间隔着事务边界时，
    并发删项目会让 FK 失败穿到页面（单 worker + 线程池下可达）。
    """
    if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")


def _insert(conn: sqlite3.Connection, project_id: str, item: NewTarget, ts: str) -> str:
    """插一行并返回新 id；``system`` 显式由 ``system_of(name)`` 派生。"""
    target_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO http_target"
        "(id, project_id, name, system, url, expected_status, timeout_seconds,"
        " skip_verify, enabled, note, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            target_id,
            project_id,
            item.name,
            core_models.system_of(item.name),
            item.url,
            item.expected_status,
            item.timeout_seconds,
            int(item.skip_verify),
            int(item.enabled),
            item.note,
            ts,
            ts,
        ),
    )
    return target_id


def _update_row(
    conn: sqlite3.Connection, project_id: str, target_id: str, item: NewTarget, ts: str
) -> None:
    """刷一行（id / created_at 不动；``system`` 按新 name 重算，``updated_at`` 显式刷新）。"""
    conn.execute(
        "UPDATE http_target SET name=?, system=?, url=?, expected_status=?,"
        " timeout_seconds=?, skip_verify=?, enabled=?, note=?, updated_at=?"
        " WHERE project_id=? AND id=?",
        (
            item.name,
            core_models.system_of(item.name),
            item.url,
            item.expected_status,
            item.timeout_seconds,
            int(item.skip_verify),
            int(item.enabled),
            item.note,
            ts,
            project_id,
            target_id,
        ),
    )


def _in_clause(ids: Iterable[str]) -> tuple[str, list[str]]:
    values = list(ids)
    return ",".join("?" for _ in values), values


def _is_unique_violation(exc: sqlite3.IntegrityError) -> bool:
    """只认 ``UNIQUE constraint failed``（Task 6 评审 F3）。

    无差别地把 ``IntegrityError`` 说成"同名检查项已存在"会**撒谎**：``note=None``
    （类型契约外，撞 ``note TEXT NOT NULL``）也会走到这里。
    """
    return "UNIQUE" in str(exc)


def _is_missing_project(exc: sqlite3.IntegrityError) -> bool:
    """只认 ``FOREIGN KEY constraint failed``：它是"项目行在检查之后消失了"的唯一信号。"""
    return "FOREIGN KEY" in str(exc)


# ---------- 读 ----------

def list_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[HttpTarget]:
    """项目的全部检查项，**`ORDER BY system, name`**（页面与报告的分组口径一致）。"""
    scope.require(project_id)
    rows = conn.execute(
        "SELECT * FROM http_target WHERE project_id = ? ORDER BY system, name", (project_id,)
    ).fetchall()
    return [HttpTarget.from_row(row) for row in rows]


def get(
    scope: Scope, conn: sqlite3.Connection, project_id: str, target_id: str
) -> HttpTarget | None:
    """按 (项目, id) 取一条；越权抛 ``PermissionError``，不受限时不存在返回 ``None``。"""
    scope.require(project_id)
    row = _fetch(conn, project_id, target_id)
    return HttpTarget.from_row(row) if row is not None else None


def count_for_project(scope: Scope, conn: sqlite3.Connection, project_id: str) -> int:
    """项目的检查项条数（页头概览用）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM http_target WHERE project_id = ?", (project_id,)
    ).fetchone()
    return int(row["n"])


# ---------- 写 ----------

def create(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str,
    url: str,
    expected_status: int | None,
    timeout_seconds: float,
    skip_verify: bool,
    enabled: bool,
    note: str,
    now: datetime | None = None,
) -> HttpTarget:
    """新增一条检查项；重名 → `DuplicateNameError`，字段不合法 → `ValidationError`。

    ``project_id`` 必须是**已存在**的项目 slug：DAO 层给中文的
    ``项目不存在：…``（继承 ``PermissionError``），不让裸的 FK 报错漏到页面。
    """
    scope.require(project_id)
    item = NewTarget(
        name=name,
        url=url,
        expected_status=expected_status,
        timeout_seconds=timeout_seconds,
        skip_verify=skip_verify,
        enabled=enabled,
        note=note,
    )
    _validate_item(item)

    ts = now_text(now)
    try:
        with db.transaction(conn):
            # 项目存在性检查**在事务内**：放事务外时并发删项目会让 INSERT 撞外键，
            # 页面拿到的是裸的 `FOREIGN KEY constraint failed`（500）而不是中文的
            # `项目不存在：…`；收窄归因（F3）之前它还会被误报成"同名检查项已存在"。
            _require_project(conn, project_id)
            target_id = _insert(conn, project_id, item, ts)
            row = _fetch(conn, project_id, target_id)
    except sqlite3.IntegrityError as exc:
        # **收窄归因**：只翻译真的重名与外键失败，其余原样抛（评审 F3）。
        if _is_unique_violation(exc):
            raise DuplicateNameError(f"同名检查项已存在：{name}") from exc
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return HttpTarget.from_row(row)


def update(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    target_id: str,
    *,
    name: str,
    url: str,
    expected_status: int | None,
    timeout_seconds: float,
    skip_verify: bool,
    enabled: bool,
    note: str,
    now: datetime | None = None,
) -> HttpTarget:
    """整体覆盖一条检查项（表单是"整行提交"）；``id`` 与 ``created_at`` 永不变。

    不存在（或越权）→ ``PermissionError``；重名 → `DuplicateNameError`。
    """
    scope.require(project_id)
    item = NewTarget(
        name=name,
        url=url,
        expected_status=expected_status,
        timeout_seconds=timeout_seconds,
        skip_verify=skip_verify,
        enabled=enabled,
        note=note,
    )
    _validate_item(item)

    ts = now_text(now)
    try:
        with db.transaction(conn):
            # 取行与写行必须**同一层事务**（评审 F2）：预检放事务外时，并发删除窗口里
            # `_update_row` 写 0 行、随后的 `_fetch` 返回 None，`from_row(None)` 抛
            # `TypeError` → 500，而不是"不存在"的 404。
            if _fetch(conn, project_id, target_id) is None:
                raise TargetNotFoundError(f"检查项不存在：{target_id}")
            _update_row(conn, project_id, target_id, item, ts)
            row = _fetch(conn, project_id, target_id)
            if row is None:
                # 同一事务 + BEGIN IMMEDIATE 的写锁下到不了这里；这是兜底，保证**任何**
                # 情况下都是领域错误，而不是 from_row(None) 的 TypeError。
                raise TargetNotFoundError(f"检查项不存在：{target_id}")
    except sqlite3.IntegrityError as exc:
        if _is_unique_violation(exc):
            raise DuplicateNameError(f"同名检查项已存在：{name}") from exc
        raise
    return HttpTarget.from_row(row)


def delete(scope: Scope, conn: sqlite3.Connection, project_id: str, target_id: str) -> bool:
    """删除一条；未命中返回 ``False``（越权仍是 ``PermissionError``：``scope.require()`` 先跑）。"""
    scope.require(project_id)
    with db.transaction(conn):
        cursor = conn.execute(
            "DELETE FROM http_target WHERE project_id = ? AND id = ?", (project_id, target_id)
        )
    return cursor.rowcount > 0


def set_enabled_many(
    scope: Scope, conn: sqlite3.Connection, project_id: str, target_ids: Sequence[str], enabled: bool
) -> int:
    """批量启停，返回命中的行数；空 id 列表返回 0（SQL 的 ``IN ()`` 是语法错误，必须短路）。"""
    scope.require(project_id)
    if not target_ids:
        return 0
    placeholders, values = _in_clause(target_ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"UPDATE http_target SET enabled=?, updated_at=?"
            f" WHERE project_id=? AND id IN ({placeholders})",
            (int(bool(enabled)), now_text(), project_id, *values),
        )
    return cursor.rowcount


def set_link_mode_many(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    target_ids: Sequence[str],
    link_mode: bool,
) -> int:
    """批量切换判定口径，返回命中的行数；空 id 列表返回 0。

    ``link_mode=True`` → ``expected_status=ANY_HTTP_STATUS(0)``，任意 HTTP 响应即链路通；
    ``False`` → 只把当前处于链路模式的行改回 ``NULL``（期望任意 2xx），
    精确匹配其它状态码的行不受影响。切回不保留「切之前」的精确码，见部署说明。
    """
    scope.require(project_id)
    if not target_ids:
        return 0
    placeholders, values = _in_clause(target_ids)
    with db.transaction(conn):
        if link_mode:
            cursor = conn.execute(
                f"UPDATE http_target SET expected_status=?, updated_at=?"
                f" WHERE project_id=? AND id IN ({placeholders})",
                (core_models.ANY_HTTP_STATUS, now_text(), project_id, *values),
            )
        else:
            cursor = conn.execute(
                f"UPDATE http_target SET expected_status=NULL, updated_at=?"
                f" WHERE project_id=? AND expected_status=? AND id IN ({placeholders})",
                (now_text(), project_id, core_models.ANY_HTTP_STATUS, *values),
            )
    return cursor.rowcount


def delete_many(
    scope: Scope, conn: sqlite3.Connection, project_id: str, target_ids: Sequence[str]
) -> int:
    """批量删除，返回删除的行数；空 id 列表返回 0。"""
    scope.require(project_id)
    if not target_ids:
        return 0
    placeholders, values = _in_clause(target_ids)
    with db.transaction(conn):
        cursor = conn.execute(
            f"DELETE FROM http_target WHERE project_id=? AND id IN ({placeholders})",
            (project_id, *values),
        )
    return cursor.rowcount


# ---------- 导入（Task 8）：整组写入，各自只开一层事务 ----------

def replace_all(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    items: Sequence[NewTarget],
    now: datetime | None = None,
) -> int:
    """整组替换：先清空该项目的检查项，再按 ``items`` 顺序插入；返回写入条数。

    **一层事务**（导入适配器不写每项目文件，所以这里就是唯一的落点；写成"循环调 create"
    会走 N 层事务，违反 Task 8 的"整组写入一次事务"）。载荷内同名 → `DuplicateNameError`
    且整组回滚（Task 8 用例第 10 条要中文可操作错误）。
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
            conn.execute("DELETE FROM http_target WHERE project_id = ?", (project_id,))
            seen: set[str] = set()
            for item in items:
                if item.name in seen:
                    raise DuplicateNameError(f"同名检查项已存在：{item.name}")
                seen.add(item.name)
                _insert(conn, project_id, item, ts)
    except sqlite3.IntegrityError as exc:
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return len(items)


def merge_by_name(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    items: Sequence[NewTarget],
    now: datetime | None = None,
) -> tuple[int, int, int]:
    """按 ``name`` 合并：同名以传入项为准（更新）、本地独有保留；返回 ``(added, updated, kept)``。

    计数与"谁赢"的口径逐条对齐 ``core.project_bundle._merge_counts`` / ``_merge_by_name``
    （Task 8 的导入等价性以 core 为预言机）：计数按**去重后的 name 集合**算，包内同名
    **后者覆盖**。**顺序不对齐**——本 DAO 一律 ``ORDER BY system, name``，不保留 core 的
    "本地顺序 + 新增追加"（那是文件口径的展示约定）。

    同样只开**一层事务**。
    """
    scope.require(project_id)
    for item in items:
        _validate_item(item)

    incoming: dict[str, NewTarget] = {}
    for item in items:
        incoming[item.name] = item  # 包内同名：后者覆盖（与 core._merge_by_name 同）

    ts = now_text(now)
    try:
        with db.composable_transaction(conn):
            # 项目检查与本地行 SELECT 都搬进事务（评审 F4）：放外面时并发删项目/删行
            # 会让后续 INSERT 撞外键，裸的 IntegrityError 直接 500。
            _require_project(conn, project_id)
            rows = conn.execute(
                "SELECT * FROM http_target WHERE project_id = ?", (project_id,)
            ).fetchall()
            local_names = {row["name"] for row in rows}
            incoming_names = set(incoming)
            added = len(incoming_names - local_names)
            updated = len(incoming_names & local_names)
            kept = len(local_names - incoming_names)

            local_ids = {row["name"]: row["id"] for row in rows}
            for name, item in incoming.items():
                target_id = local_ids.get(name)
                if target_id is None:
                    _insert(conn, project_id, item, ts)
                else:
                    _update_row(conn, project_id, target_id, item, ts)
    except sqlite3.IntegrityError as exc:
        if _is_missing_project(exc):
            raise ProjectNotFoundError(f"项目不存在：{project_id}") from exc
        raise
    return (added, updated, kept)
