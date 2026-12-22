# iims_server/dao/mfa.py
"""组合鉴别（M1）的状态存取：因子、恢复码、受限挑战、绑定许可。

**本模块只做 SQL 与事务边界，不做策略判断**（阈值、窗口、能力校验都在
``iims_server/mfa.py`` 服务层）。这样"什么时候锁定""谁能签发许可"只有一处实现，
而事务边界只有一处——两者混在一起时，最容易出现的 bug 是"在事务里调用另一个
DAO 函数"，那会直接 ``OperationalError: cannot start a transaction within a
transaction``（``db.transaction`` 明确不可嵌套，见其文档）。

因此凡是"多张表必须一起变"的动作（激活因子、重置因子、核销许可）都在本模块写成
**一个**函数、**一层**事务，服务层只调用一次。

时间一律 ``models.now_text()`` 写入、``models.parse_text()`` 比较——不做字符串比较
（``dao/sessions.py`` 头注释记录的"跨偏移字符串序 ≠ 时间序"边界在这里同样成立）。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from .. import db
from ..models import now_text, parse_text

__all__ = [
    "FactorRow",
    "ChallengeRow",
    "PermitRow",
    "PermitInvalid",
    "get_factor",
    "start_pending",
    "activate_binding",
    "reset_factor",
    "reset_factor_in_tx",
    "consume_totp_step",
    "clear_failures",
    "replace_recovery_codes",
    "count_unused_recovery_codes",
    "consume_recovery_code",
    "create_challenge",
    "get_challenge",
    "consume_challenge",
    "register_challenge_failure",
    "create_permit",
    "find_permit",
    "revoke_pending_permits",
    "delete_expired",
]

#: 因子状态
STATE_PENDING = "pending"
STATE_ACTIVE = "active"
STATE_RESET = "reset"

#: 挑战用途
PURPOSE_LOGIN = "login"
PURPOSE_BIND = "bind"
PURPOSE_PASSWORD = "password"


class PermitInvalid(Exception):
    """绑定许可不可用（过期 / 已核销 / 版本不符 / 不属于该用户）。

    刻意只给一个异常类型、**不区分原因**：许可明文本身就是凭据，把"这个许可存在但过期了"
    与"根本没有这个许可"分开回答，等于给攻击者一个枚举通道。
    """


@dataclass(frozen=True)
class FactorRow:
    user_id: str
    state: str
    secret_enc: str
    pending_secret_enc: str
    created_at: str
    activated_at: str | None = None
    reset_at: str | None = None
    #: 执行重置的管理员 id（空串 = 从未被重置）。供 ``issue_permit`` 拦自环。
    reset_by: str = ""
    pending_expires_at: str | None = None
    last_used_step: int | None = None

    @property
    def is_active(self) -> bool:
        return self.state == STATE_ACTIVE and bool(self.secret_enc)

    @property
    def has_pending(self) -> bool:
        """存在未过期的候选种子（首次绑定或更换验证器进行中）。"""
        return bool(self.pending_secret_enc)

    @property
    def is_pending(self) -> bool:
        return self.state == STATE_PENDING

    def pending_expired(self, now: datetime | None = None) -> bool:
        expires = parse_text(self.pending_expires_at)
        if expires is None:
            return True
        return expires <= (now or datetime.now().astimezone())


@dataclass(frozen=True)
class ChallengeRow:
    id: str
    user_id: str
    purpose: str
    csrf_token: str
    created_at: str
    expires_at: str
    failed_attempts: int = 0
    consumed_at: str | None = None
    ip: str = ""
    user_agent: str = ""
    #: 受限态改密完成后往哪走：``""`` / ``"session"`` / ``"bind"``
    next_step: str = ""

    def is_expired(self, now: datetime | None = None) -> bool:
        expires = parse_text(self.expires_at)
        if expires is None:
            return True
        return expires <= (now or datetime.now().astimezone())

    @property
    def is_consumed(self) -> bool:
        return bool(self.consumed_at)


@dataclass(frozen=True)
class PermitRow:
    id: str
    user_id: str
    purpose: str
    credential_version: int
    issued_by: str
    created_at: str
    expires_at: str
    consumed_at: str | None = None

    def is_expired(self, now: datetime | None = None) -> bool:
        expires = parse_text(self.expires_at)
        if expires is None:
            return True
        return expires <= (now or datetime.now().astimezone())


# ---------- 因子 ----------


def get_factor(conn: sqlite3.Connection, user_id: str) -> FactorRow | None:
    row = conn.execute(
        "SELECT * FROM user_mfa_factor WHERE user_id = ?", (user_id,)
    ).fetchone()
    if row is None:
        return None
    return FactorRow(
        user_id=row["user_id"],
        state=row["state"],
        secret_enc=row["secret_enc"] or "",
        pending_secret_enc=row["pending_secret_enc"] or "",
        created_at=row["created_at"],
        activated_at=row["activated_at"],
        reset_at=row["reset_at"],
        reset_by=row["reset_by"] or "",
        pending_expires_at=row["pending_expires_at"],
        last_used_step=row["last_used_step"],
    )


def start_pending(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    secret_enc: str,
    expires_at: str,
    now: datetime | None = None,
) -> bool:
    """写入**候选**种子（``pending_secret_enc``），不动已确认的 ``secret_enc``。

    这是"更换验证器"能安全中断的关键：旧因子在整个更换过程中继续有效，
    新因子确认成功才原子替换（PRD §4.3 第 2 条"中途失败不撤销仍有效的旧因子"）。

    首次绑定（库里没有行）时插入 ``state='pending'`` 的行；已有行则只更新候选种子与
    过期时间，并把 ``last_used_step`` 清空——新种子对应新的时间步序列，沿用旧步号会
    让新验证器的第一个码被误判为重放。
    """
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO user_mfa_factor"
            "(user_id, state, secret_enc, pending_secret_enc, created_at, "
            "pending_expires_at, last_used_step) "
            "VALUES (?, 'pending', '', ?, ?, ?, NULL) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "pending_secret_enc = excluded.pending_secret_enc, "
            "pending_expires_at = excluded.pending_expires_at, "
            "last_used_step = NULL, "
            "created_at = CASE WHEN user_mfa_factor.state = 'pending' "
            "THEN excluded.created_at ELSE user_mfa_factor.created_at END",
            (user_id, secret_enc, now_text(now), expires_at),
        )
    return True


def activate_binding(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    permit_id: str,
    recovery_hashes: list[str],
    last_used_step: int | None = None,
    challenge_id: str | None = None,
    now: datetime | None = None,
) -> int:
    """确认因子：核销许可 + 激活因子 + 整组重发恢复码 + 提升凭据版本，**一个事务**。

    返回新的 ``credential_version``。任一步不成立即整体回滚——"许可已核销但因子没激活"
    会让用户既不能绑定也不能重试，是最糟的中间态。

    ``permit_id`` 必须是**已经通过服务层校验**的许可 id；这里再校验一次"未核销"
    作为纵深（并发两次提交同一个许可时，只有一次能拿到 rowcount=1）。

    ``last_used_step`` 是**刚用来确认绑定的那个时间步**，随激活一起落库。少了它，
    用户可以在绑定成功后 30 秒内拿同一个验证码再去登录一次——绑定这一步本身
    没有"消费时间步"的语义，重放防线就只存在于登录路径上。
    """
    moment = now_text(now)
    with db.transaction(conn):
        consumed = conn.execute(
            "UPDATE mfa_bind_permit SET consumed_at = ? "
            "WHERE id = ? AND user_id = ? AND consumed_at IS NULL",
            (moment, permit_id, user_id),
        )
        if consumed.rowcount != 1:
            raise PermitInvalid("绑定许可不可用")
        activated = conn.execute(
            "UPDATE user_mfa_factor SET state = 'active', activated_at = ?, "
            "secret_enc = pending_secret_enc, pending_secret_enc = '', "
            "pending_expires_at = NULL, reset_at = NULL, last_used_step = ? "
            "WHERE user_id = ? AND pending_secret_enc <> ''",
            (moment, last_used_step, user_id),
        )
        if activated.rowcount != 1:
            raise PermitInvalid("没有待确认的因子")
        conn.execute("DELETE FROM mfa_recovery_code WHERE user_id = ?", (user_id,))
        for digest in recovery_hashes:
            conn.execute(
                "INSERT INTO mfa_recovery_code(user_id, code_hash, created_at) "
                "VALUES (?, ?, ?)",
                (user_id, digest, moment),
            )
        conn.execute(
            "UPDATE user SET credential_version = credential_version + 1, "
            "mfa_failed_attempts = 0, mfa_locked_until = NULL WHERE id = ?",
            (user_id,),
        )
        # 首次绑定/更换因子成功后，撤掉该用户其他受限挑战（PRD v4 §4.2）。
        # 当前绑定挑战由路由随后消费；这里只删“其他”，否则 `_consume_quietly`
        # 会返回 False，把刚绑定成功的请求误判成受限态失效。
        if challenge_id:
            conn.execute(
                "DELETE FROM mfa_challenge WHERE user_id = ? AND id <> ?",
                (user_id, challenge_id),
            )
        else:
            conn.execute("DELETE FROM mfa_challenge WHERE user_id = ?", (user_id,))
        row = conn.execute(
            "SELECT credential_version FROM user WHERE id = ?", (user_id,)
        ).fetchone()
    return int(row["credential_version"]) if row else 1


def reset_factor(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    reset_by: str,
    now: datetime | None = None,
) -> int:
    """管理重置：撤销旧因子与恢复码，进入 ``reset`` 待重绑，提升凭据版本。

    **保留一行**（``state='reset'``、``secret_enc=''``）而不是删表：删除会让该用户回到
    "从未绑定"，在准备模式下就等于退回"仅密码可登录"（PRD §9.1 明确禁止）。

    ``reset_by`` 必须落库：``issue_permit`` 要靠它拦"刚删掉旧因子的人又来发新因子"。
    只写审计是不够的——审计是事后可查，这条约束要**事前**生效。
    """
    moment = now_text(now)
    with db.transaction(conn):
        return reset_factor_in_tx(conn, user_id=user_id, reset_by=reset_by, moment=moment)


def reset_factor_in_tx(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    reset_by: str,
    moment: str,
) -> int:
    """``reset_factor`` 的**调用方事务**版本（M2 审批执行与吊销会话/令牌同事务）。

    ``moment`` 由调用方给（已是 ``now_text`` 形状），保证审批记录的 ``executed_at``
    与因子/许可的作废时刻是同一秒。
    """
    conn.execute("DELETE FROM mfa_recovery_code WHERE user_id = ?", (user_id,))
    conn.execute(
        "INSERT INTO user_mfa_factor"
        "(user_id, state, secret_enc, pending_secret_enc, created_at, reset_at, "
        "reset_by, pending_expires_at, last_used_step) "
        "VALUES (?, 'reset', '', '', ?, ?, ?, NULL, NULL) "
        "ON CONFLICT(user_id) DO UPDATE SET "
        "state = 'reset', secret_enc = '', pending_secret_enc = '', "
        "reset_at = excluded.reset_at, reset_by = excluded.reset_by, "
        "pending_expires_at = NULL, last_used_step = NULL",
        (user_id, moment, moment, reset_by),
    )
    conn.execute(
        "UPDATE user SET credential_version = credential_version + 1, "
        "mfa_failed_attempts = 0, mfa_locked_until = NULL WHERE id = ?",
        (user_id,),
    )
    # 旧许可全部作废：重置后必须由另一名管理员重新签发，不能沿用重置前的许可。
    conn.execute(
        "UPDATE mfa_bind_permit SET consumed_at = ? "
        "WHERE user_id = ? AND consumed_at IS NULL",
        (moment, user_id),
    )
    # 重置后撤销该用户全部受限挑战（PRD v4 §4.3 第 4 条）：旧登录/绑定挑战
    # 不能在新因子建立前继续兑换。
    conn.execute("DELETE FROM mfa_challenge WHERE user_id = ?", (user_id,))
    row = conn.execute(
        "SELECT credential_version FROM user WHERE id = ?", (user_id,)
    ).fetchone()
    return int(row["credential_version"]) if row else 1


def consume_totp_step(
    conn: sqlite3.Connection, *, user_id: str, step: int
) -> bool:
    """原子消费时间步（防重放，MFA-04）：已被消费过返回 False。

    ``UPDATE ... WHERE last_used_step < :step`` 是唯一的正确写法：先 SELECT 再 UPDATE
    时两个并发请求都能读到旧值，于是同一个验证码可以换两个会话。
    """
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE user_mfa_factor SET last_used_step = ? "
            "WHERE user_id = ? AND state = 'active' "
            "AND (last_used_step IS NULL OR last_used_step < ?)",
            (step, user_id, step),
        )
    return cursor.rowcount == 1


def clear_failures(conn: sqlite3.Connection, user_id: str) -> bool:
    """第二因子验证成功：清零账号级计数与锁定；返回是否**解除过一把锁**。

    **只清 MFA 两列**。密码两列由 ``users_dao.register_success`` 在完整登录成功时清，
    两者刻意不互相代劳（见设计 §3.1）。只要库里有非空 ``mfa_locked_until``（含已到期
    的旧值），本次成功就是锁解除后的第一次验证，返回 True 供补 ``mfa_unlocked`` 审计；
    清空后再次调用返回 False。
    """
    with db.transaction(conn):
        row = conn.execute(
            "SELECT mfa_locked_until FROM user WHERE id = ?", (user_id,)
        ).fetchone()
        until = parse_text(row["mfa_locked_until"]) if row and row["mfa_locked_until"] else None
        unlocked = until is not None
        conn.execute(
            "UPDATE user SET mfa_failed_attempts = 0, mfa_locked_until = NULL "
            "WHERE id = ?",
            (user_id,),
        )
    return unlocked


# ---------- 恢复码 ----------


def replace_recovery_codes(
    conn: sqlite3.Connection, *, user_id: str, digests: list[str], now: datetime | None = None
) -> int:
    """整组替换恢复码并提升凭据版本（重发时旧的**全部**失效，PRD §4.3 第 2 条）。

    返回新的 ``credential_version``。版本提升与恢复码替换在同一事务：只换码不提版本，
    旧绑定许可/旧凭据仍可能被沿用；只提版本不换码，旧恢复码又没失效。
    """
    moment = now_text(now)
    with db.transaction(conn):
        conn.execute("DELETE FROM mfa_recovery_code WHERE user_id = ?", (user_id,))
        for digest in digests:
            conn.execute(
                "INSERT INTO mfa_recovery_code(user_id, code_hash, created_at) "
                "VALUES (?, ?, ?)",
                (user_id, digest, moment),
            )
        conn.execute(
            "UPDATE user SET credential_version = credential_version + 1 WHERE id = ?",
            (user_id,),
        )
        row = conn.execute(
            "SELECT credential_version FROM user WHERE id = ?", (user_id,)
        ).fetchone()
    return int(row["credential_version"]) if row else 1


def count_unused_recovery_codes(conn: sqlite3.Connection, user_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM mfa_recovery_code "
        "WHERE user_id = ? AND used_at IS NULL",
        (user_id,),
    ).fetchone()
    return int(row["c"]) if row else 0


def consume_recovery_code(
    conn: sqlite3.Connection, *, user_id: str, digest: str, now: datetime | None = None
) -> bool:
    """原子消费一个恢复码；已用过返回 False（并发同码只有一个成功）。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE mfa_recovery_code SET used_at = ? "
            "WHERE user_id = ? AND code_hash = ? AND used_at IS NULL",
            (now_text(now), user_id, digest),
        )
    return cursor.rowcount == 1


# ---------- 挑战 ----------


def create_challenge(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    purpose: str,
    csrf_token: str,
    ttl_minutes: int,
    ip: str = "",
    user_agent: str = "",
    next_step: str = "",
    now: datetime | None = None,
) -> ChallengeRow:
    """建一个受限挑战。

    同一用户**不清理**历史挑战：多个浏览器同时登录是正常场景，清理会让先登录的那个
    莫名失效。过期与已消费的挑战由 :func:`delete_expired` 统一回收。
    """
    challenge_id = uuid.uuid4().hex
    moment = now or datetime.now().astimezone()
    expires_at = now_text(moment + timedelta(minutes=max(1, int(ttl_minutes))))
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO mfa_challenge"
            "(id, user_id, purpose, csrf_token, created_at, expires_at, ip, user_agent, "
            "next_step) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                challenge_id,
                user_id,
                purpose,
                csrf_token,
                now_text(moment),
                expires_at,
                ip[:200],
                user_agent[:300],
                next_step,
            ),
        )
    return ChallengeRow(
        id=challenge_id,
        user_id=user_id,
        purpose=purpose,
        csrf_token=csrf_token,
        created_at=now_text(moment),
        expires_at=expires_at,
        ip=ip[:200],
        user_agent=user_agent[:300],
        next_step=next_step,
    )


def get_challenge(conn: sqlite3.Connection, challenge_id: str) -> ChallengeRow | None:
    row = conn.execute(
        "SELECT * FROM mfa_challenge WHERE id = ?", (challenge_id,)
    ).fetchone()
    if row is None:
        return None
    return ChallengeRow(
        id=row["id"],
        user_id=row["user_id"],
        purpose=row["purpose"],
        csrf_token=row["csrf_token"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        failed_attempts=int(row["failed_attempts"] or 0),
        consumed_at=row["consumed_at"],
        ip=row["ip"] or "",
        user_agent=row["user_agent"] or "",
        next_step=row["next_step"] or "",
    )


def consume_challenge(
    conn: sqlite3.Connection, challenge_id: str, *, now: datetime | None = None
) -> bool:
    """原子消费挑战；已被消费/并发消费返回 False（MFA-02 的"重复消费拒绝"）。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE mfa_challenge SET consumed_at = ? "
            "WHERE id = ? AND consumed_at IS NULL",
            (now_text(now), challenge_id),
        )
    return cursor.rowcount == 1


def register_challenge_failure(
    conn: sqlite3.Connection,
    *,
    challenge_id: str,
    user_id: str,
    account_threshold: int,
    lock_minutes: int,
    now: datetime | None = None,
) -> tuple[int, bool]:
    """记一次第二因子失败：挑战级 + 账号级同时 +1，返回 ``(挑战级次数, 是否已锁定)``。

    **两级必须都记**：只记挑战级 → 换一个新挑战即可重置（重新登录拿新挑战）；
    只记账号级 → 无法表达"这个挑战已作废"。

    账号级达阈值时写 ``mfa_locked_until``（**不是** ``locked_until``：后者是密码锁，
    ``register_success`` 会清它，共用一列等于让"密码正确"解掉第二因子锁定）。
    """
    moment = now or datetime.now().astimezone()
    with db.transaction(conn):
        conn.execute(
            "UPDATE mfa_challenge SET failed_attempts = failed_attempts + 1 "
            "WHERE id = ?",
            (challenge_id,),
        )
        row = conn.execute(
            "SELECT failed_attempts FROM mfa_challenge WHERE id = ?", (challenge_id,)
        ).fetchone()
        challenge_failures = int(row["failed_attempts"]) if row else 0

        conn.execute(
            "UPDATE user SET mfa_failed_attempts = mfa_failed_attempts + 1 WHERE id = ?",
            (user_id,),
        )
        account = conn.execute(
            "SELECT mfa_failed_attempts FROM user WHERE id = ?", (user_id,)
        ).fetchone()
        locked = False
        if account and int(account["mfa_failed_attempts"]) >= account_threshold:
            conn.execute(
                "UPDATE user SET mfa_failed_attempts = 0, mfa_locked_until = ? "
                "WHERE id = ?",
                (
                    now_text(moment + timedelta(minutes=max(1, int(lock_minutes)))),
                    user_id,
                ),
            )
            # 锁定时把该用户**所有**挑战一起作废：只锁当前挑战会让预建的其他挑战
            # 继续可用（N 个挑战 = N 倍尝试）。当前挑战也删掉，路由侧的
            # `_consume_quietly` 会返回 False 并按锁定路径处理。
            conn.execute("DELETE FROM mfa_challenge WHERE user_id = ?", (user_id,))
            locked = True
    return challenge_failures, locked


# ---------- 绑定许可 ----------


def create_permit(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    purpose: str,
    token_digest: str,
    credential_version: int,
    issued_by: str,
    ttl_minutes: int,
    now: datetime | None = None,
) -> PermitRow:
    """写入一条许可摘要，并**作废该用户同用途的未核销旧许可**（重发即失效）。"""
    permit_id = uuid.uuid4().hex
    moment = now or datetime.now().astimezone()
    expires_at = now_text(moment + timedelta(minutes=max(1, int(ttl_minutes))))
    with db.transaction(conn):
        conn.execute(
            "UPDATE mfa_bind_permit SET consumed_at = ? "
            "WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL",
            (now_text(moment), user_id, purpose),
        )
        conn.execute(
            "INSERT INTO mfa_bind_permit"
            "(id, user_id, purpose, token_digest, credential_version, issued_by, "
            "created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
            (
                permit_id,
                user_id,
                purpose,
                token_digest,
                int(credential_version),
                issued_by,
                now_text(moment),
                expires_at,
            ),
        )
    return PermitRow(
        id=permit_id,
        user_id=user_id,
        purpose=purpose,
        credential_version=int(credential_version),
        issued_by=issued_by,
        created_at=now_text(moment),
        expires_at=expires_at,
    )


def find_permit(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    purpose: str,
    token_digest: str,
) -> PermitRow | None:
    """按摘要查许可；**只返回该用户的**（摘要绑定用户，跨用户查不到）。"""
    row = conn.execute(
        "SELECT * FROM mfa_bind_permit "
        "WHERE user_id = ? AND purpose = ? AND token_digest = ?",
        (user_id, purpose, token_digest),
    ).fetchone()
    if row is None:
        return None
    return PermitRow(
        id=row["id"],
        user_id=row["user_id"],
        purpose=row["purpose"],
        credential_version=int(row["credential_version"] or 0),
        issued_by=row["issued_by"],
        created_at=row["created_at"],
        expires_at=row["expires_at"],
        consumed_at=row["consumed_at"],
    )


def revoke_pending_permits(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> int:
    """作废该用户全部未核销许可（停用账号、重置因子时调用）。"""
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE mfa_bind_permit SET consumed_at = ? "
            "WHERE user_id = ? AND consumed_at IS NULL",
            (now_text(now), user_id),
        )
    return cursor.rowcount


def delete_expired(
    conn: sqlite3.Connection, *, now: datetime | None = None, grace_days: int = 1
) -> tuple[int, int]:
    """清理**已过期**的挑战与许可，返回 ``(挑战数, 许可数)``。

    只删过期行，且留一天宽限：审计排查"昨天为什么绑定失败"需要看到那条过期挑战。
    未确认的因子与恢复码**绝不在清理范围内**（那是认证材料，与账号同生命周期）。
    """
    moment = now or datetime.now().astimezone()
    cutoff = now_text(moment - timedelta(days=max(0, int(grace_days))))
    with db.transaction(conn):
        challenges = conn.execute(
            "DELETE FROM mfa_challenge WHERE expires_at < ?", (cutoff,)
        )
        permits = conn.execute(
            "DELETE FROM mfa_bind_permit WHERE expires_at < ?", (cutoff,)
        )
    return challenges.rowcount, permits.rowcount
