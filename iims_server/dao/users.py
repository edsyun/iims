# iims_server/dao/users.py
"""用户表的读写。

**用户不是项目作用域的**，所以本模块的函数**不接 scope**——"谁能看用户列表"是
能力问题（超管专属），由 rbac 层在路由入口判定，不是行级过滤。
（项目作用域的 DAO，如 memberships.list_for_project，才必须把 scope 放在第一个位置参数。）

密码记录整份以 JSON 存进 ``user.password_json``（core.auth 的记录格式），
所以任何新增字段（比如将来换算法）都不需要改表。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta

from .. import db
from ..models import User, UserDirectoryEntry, now_text
from . import tokens as tokens_dao

__all__ = [
    "UserExistsError",
    "EmailTakenError",
    "create",
    "get",
    "get_by_username",
    "get_by_email",
    "normalize_email",
    "list_all",
    "list_directory",
    "count",
    "set_enabled",
    "set_enabled_in_tx",
    "set_default_project",
    "set_password",
    "set_password_in_tx",
    "set_email",
    "clear_email",
    "mark_email_verified",
    "register_failure",
    "register_success",
    "register_password_step_success",
    "delete",
    "delete_in_tx",
]


class UserExistsError(Exception):
    """用户名已被占用（把 sqlite3 的唯一约束翻成领域错误，便于页面提示）。"""


class EmailTakenError(Exception):
    """邮箱已被其他账号绑定（把 idx_user_email 的唯一索引翻成领域错误，便于页面提示）。"""


def normalize_email(raw: str | None) -> str | None:
    """邮箱规范化（唯一入口）：去首尾空格 + 转小写；空值/全空白返回 ``None``（= 未绑定）。

    ``set_email`` / ``get_by_email`` 都经它——库里存的永远是规范化值，
    "大小写不敏感的等值查询"的实质是**写入端统一**，不是查询端做什么特殊比较。
    库层 ``idx_user_email``（lower(email) 表达式唯一索引）以同一口径兜底重复。
    """
    if raw is None:
        return None
    normalized = raw.strip().lower()
    return normalized or None


def create(
    conn: sqlite3.Connection,
    *,
    username: str,
    password_record: dict,
    display_name: str = "",
    is_superadmin: bool = False,
    must_change_password: bool = False,
    now: datetime | None = None,
) -> User:
    """新建用户；用户名重复抛 ``UserExistsError``。"""
    user_id = uuid.uuid4().hex
    created_at = now_text(now)
    try:
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO user(id, username, display_name, password_json, "
                "must_change_password, is_superadmin, enabled, failed_attempts, created_at) "
                "VALUES (?,?,?,?,?,?,1,0,?)",
                (
                    user_id,
                    username,
                    display_name,
                    json.dumps(password_record, ensure_ascii=False),
                    int(bool(must_change_password)),
                    int(bool(is_superadmin)),
                    created_at,
                ),
            )
    except sqlite3.IntegrityError as exc:
        raise UserExistsError(f"用户名已存在：{username}") from exc
    return User(
        id=user_id,
        username=username,
        display_name=display_name,
        password=password_record,
        must_change_password=must_change_password,
        is_superadmin=is_superadmin,
        created_at=created_at,
    )


def get(conn: sqlite3.Connection, user_id: str) -> User | None:
    row = conn.execute("SELECT * FROM user WHERE id = ?", (user_id,)).fetchone()
    return User.from_row(row) if row else None


def get_by_username(conn: sqlite3.Connection, username: str) -> User | None:
    row = conn.execute("SELECT * FROM user WHERE username = ?", (username,)).fetchone()
    return User.from_row(row) if row else None


def get_by_email(conn: sqlite3.Connection, email: str) -> User | None:
    """按邮箱查用户（规范化后等值查询，大小写不敏感）；未绑定/不存在返回 ``None``。

    找回密码 / 邮箱核验的入口查询：邮箱在库里只存规范化值（见 :func:`normalize_email`），
    这里同样先规范化再比较。命中多个账号在库层就不可能（``idx_user_email`` 唯一索引）。
    """
    normalized = normalize_email(email)
    if normalized is None:
        return None
    row = conn.execute("SELECT * FROM user WHERE email = ?", (normalized,)).fetchone()
    return User.from_row(row) if row else None


def list_all(conn: sqlite3.Connection) -> list[User]:
    rows = conn.execute("SELECT * FROM user ORDER BY username").fetchall()
    return [User.from_row(row) for row in rows]


def list_directory(conn: sqlite3.Connection) -> list[UserDirectoryEntry]:
    """账号选择 / 用户名解析的最小投影（M2）；**不读密码摘要与会话材料**。"""
    rows = conn.execute(
        "SELECT id, username, display_name, enabled, is_superadmin "
        "FROM user ORDER BY username"
    ).fetchall()
    return [
        UserDirectoryEntry(
            id=row["id"],
            username=row["username"],
            display_name=row["display_name"] or "",
            enabled=bool(row["enabled"]),
            is_superadmin=bool(row["is_superadmin"]),
        )
        for row in rows
    ]


def count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) AS c FROM user").fetchone()["c"])


def set_enabled(conn: sqlite3.Connection, user_id: str, enabled: bool) -> bool:
    """启用/停用；返回是否命中了用户。"""
    with db.transaction(conn):
        return set_enabled_in_tx(conn, user_id, enabled)


def set_enabled_in_tx(
    conn: sqlite3.Connection, user_id: str, enabled: bool
) -> bool:
    """在调用方事务里启用/停用（M2 审批执行与吊销会话/令牌同事务）。"""
    cursor = conn.execute(
        "UPDATE user SET enabled = ? WHERE id = ?", (int(bool(enabled)), user_id)
    )
    return cursor.rowcount > 0


def set_password(
    conn: sqlite3.Connection,
    user_id: str,
    password_record: dict,
    *,
    must_change_password: bool = False,
) -> bool:
    """替换密码记录；同时清零失败计数与锁定（管理员重置就该把锁一起解开）。"""
    with db.transaction(conn):
        return set_password_in_tx(
            conn, user_id, password_record, must_change_password=must_change_password
        )


def set_password_in_tx(
    conn: sqlite3.Connection,
    user_id: str,
    password_record: dict,
    *,
    must_change_password: bool = False,
) -> bool:
    """在**调用方已打开的事务**里替换密码记录（语义与 :func:`set_password` 一致）。

    D4 自助重置要求"消费令牌 + 改密 + 吊销会话/令牌"同一事务落库，而
    ``db.transaction`` 不可嵌套——拆出 ``_in_tx`` 版本（与 ``set_enabled_in_tx``
    / ``delete_in_tx`` 同一惯例）；独立改密仍走 :func:`set_password`。
    **不动** ``email`` / ``email_verified_at`` / ``credential_version`` 与 MFA 因子：
    自助重置只换密码，邮箱核验状态与第二因子原样保留（任务拍板）。

    **改密即失效**（审查 E，2026-12-20）：同一事务里作废该用户全部未消费邮件令牌
    （``password_reset`` 与 ``verify_email``，见 ``dao.tokens.revoke_all_in_tx``）。
    本函数是**所有**改密路径（/me 改密、受限登录态强制改密、管理员重置、邮件自助
    重置）的唯一汇合点，在这里作废是单点保证——旧重置/核验链接在改密成功的那一刻
    统一变成失败页，不存在"某条路径忘了吊销"的窗口。
    """
    cursor = conn.execute(
        "UPDATE user SET password_json = ?, must_change_password = ?, "
        "failed_attempts = 0, locked_until = NULL WHERE id = ?",
        (
            json.dumps(password_record, ensure_ascii=False),
            int(bool(must_change_password)),
            user_id,
        ),
    )
    tokens_dao.revoke_all_in_tx(conn, user_id)
    return cursor.rowcount > 0


def register_failure(
    conn: sqlite3.Connection,
    user_id: str,
    *,
    threshold: int,
    lock_minutes: int,
    now: datetime | None = None,
) -> User | None:
    """记一次登录失败；达到阈值则锁定并**把计数清零**（下一轮从 0 开始数）。"""
    user = get(conn, user_id)
    if user is None:
        return None
    moment = now or datetime.now().astimezone()
    attempts = user.failed_attempts + 1
    locked_until = user.locked_until
    if attempts >= threshold:
        locked_until = now_text(moment + timedelta(minutes=lock_minutes))
        attempts = 0
    with db.transaction(conn):
        conn.execute(
            "UPDATE user SET failed_attempts = ?, locked_until = ? WHERE id = ?",
            (attempts, locked_until, user_id),
        )
    return get(conn, user_id)


def register_success(
    conn: sqlite3.Connection, user_id: str, now: datetime | None = None
) -> None:
    """**完整**登录成功：清零密码失败计数、解除密码锁定、记录最后登录时间。

    组合鉴别（M1）下这个函数只在**第二因子也通过之后**调用。密码步单独成功请用
    :func:`register_password_step_success`——两者的差别是"要不要记 last_login_at"，
    以及"能不能代表一次完整认证"。``mfa_failed_attempts`` / ``mfa_locked_until``
    **不在这里清零**：它们是第二因子计数，由 ``dao.mfa`` 在因子验证成功时清。
    """
    with db.transaction(conn):
        conn.execute(
            "UPDATE user SET failed_attempts = 0, locked_until = NULL, last_login_at = ? "
            "WHERE id = ?",
            (now_text(now), user_id),
        )


def register_password_step_success(
    conn: sqlite3.Connection, user_id: str, now: datetime | None = None
) -> None:
    """**密码步**成功：只清密码计数与密码锁定，不记 ``last_login_at``。

    为什么要拆出来（M1，PRD MFA-05）：``register_success`` 会一并清 ``locked_until``，
    而组合鉴别流程里"密码正确"只代表进入受限态。若此时就调用 ``register_success``，
    掌握密码的一方每次提交正确密码都会刷新最后登录时间，审计上无法区分
    "只过了密码"和"完成组合鉴别"。

    **不清** ``mfa_failed_attempts`` / ``mfa_locked_until``：那正是 MFA-05 要防的
    "密码正确即可把第二因子失败计数清零"。列隔离 + 函数隔离，两道都留着。
    """
    with db.transaction(conn):
        conn.execute(
            "UPDATE user SET failed_attempts = 0, locked_until = NULL WHERE id = ?",
            (user_id,),
        )


def set_email(conn: sqlite3.Connection, user_id: str, email: str) -> bool:
    """绑定/更换邮箱（规范化后存储，迁移 0049）；返回是否命中了用户。

    两条刻意的语义：

    - **地址变化时同时清空 ``email_verified_at``**：核验状态属于"对旧地址的控制权
      已验证"，换地址不能继承——否则把邮箱改成别人的还能带着"已核验"往下走。
    - 地址未变化时保持核验状态（重复提交同一地址是幂等操作，不该把已核验的账号
      打回未核验）。

    规范化后与**其他账号**的邮箱撞车抛 ``EmailTakenError``（库层 ``idx_user_email``
    兜底，这里只负责把它翻成领域错误）；空/全空白邮箱抛 ``ValueError``
    （清邮箱请显式走 :func:`clear_email`，别让"表单漏填"静默变成"解除绑定"）。
    """
    normalized = normalize_email(email)
    if normalized is None:
        raise ValueError("邮箱不能为空（清除邮箱请用 clear_email）")
    try:
        with db.transaction(conn):
            row = conn.execute("SELECT email FROM user WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                return False
            if normalize_email(row["email"]) != normalized:
                conn.execute(
                    "UPDATE user SET email = ?, email_verified_at = NULL WHERE id = ?",
                    (normalized, user_id),
                )
    except sqlite3.IntegrityError as exc:
        raise EmailTakenError(f"邮箱已被其他账号使用：{normalized}") from exc
    return True


def clear_email(conn: sqlite3.Connection, user_id: str) -> bool:
    """解除邮箱绑定：``email`` 与 ``email_verified_at`` 一起清空——地址没了，
    核验状态无所依附。用户不存在返回 ``False``；本来就没绑也照常返回 ``True``（幂等）。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE user SET email = NULL, email_verified_at = NULL WHERE id = ?",
            (user_id,),
        )
    return cursor.rowcount > 0


def mark_email_verified(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> bool:
    """把 ``email_verified_at`` 标为当前时刻（邮件令牌消费成功后的落库点，D3）。

    **只标时刻，不动 ``email`` 列**：地址由 :func:`set_email` 负责（调用方先
    ``set_email`` 再调本函数，两个动作各一层事务且 ``db.transaction`` 不可嵌套——
    中途挂掉会留下"已绑定未核验"，失败方向安全：找回密码只认"已核验"，
    不会放大权限，重新申请一次验证即可恢复）。用户不存在返回 ``False``。
    """
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE user SET email_verified_at = ? WHERE id = ?",
            (now_text(now), user_id),
        )
    return cursor.rowcount > 0


def set_default_project(conn: sqlite3.Connection, user_id: str, slug: str) -> bool:
    """写入用户的首页默认项目偏好（迁移 0036）；**空串 = 清除**回平铺视图。

    刻意不在这里校验 slug 是否存在/有权：那是路由层的职责（授权随时会变，
    校验口径属于请求），DAO 只管"把上次的选择写下来"——首页每次 GET 都会
    重新校验，失权即静默回退平铺，列里留着旧值无害。
    """
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE user SET default_project = ? WHERE id = ?", (slug, user_id)
        )
    return cursor.rowcount > 0


def delete(conn: sqlite3.Connection, user_id: str) -> bool:
    """删除用户（membership 与 session 由外键 CASCADE 一起清掉）。"""
    with db.transaction(conn):
        return delete_in_tx(conn, user_id)


def delete_in_tx(conn: sqlite3.Connection, user_id: str) -> bool:
    """在调用方事务里删除用户（M2 审批执行与审计同事务）。"""
    cursor = conn.execute("DELETE FROM user WHERE id = ?", (user_id,))
    return cursor.rowcount > 0
