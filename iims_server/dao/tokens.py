# iims_server/dao/tokens.py
"""用户邮件令牌（迁移 0049）：邮箱核验与密码重置链接的一次性凭据。

**本模块只做 SQL 与事务边界**（与 ``dao/mfa.py`` 同一分工）：TTL 取值、发邮件、
"账号是否启用（enabled）"等策略校验都在调用方——邮件链接是"未登录可达"的入口，
令牌可用性与账号状态的检查必须由同一处消费逻辑完成，DAO 不读 user 表。

哈希口径（**库里只存哈希，令牌明文只出现在邮件里**）：

- ``token_hash = HMAC-SHA256(服务端主密钥, 令牌明文)`` 的 hex，唯一构造点是
  :func:`token_digest`；主密钥由调用方传 ``secretstore.load_master_key()``，
  本模块不读路径、不做降级；
- 为什么是 HMAC 而不是裸 sha256（``api_token`` / ``host_agent`` 先例）：邮件令牌以
  链接形式经公网投递、且"未登录也可消费"，裸哈希在"库被拖走"时仍可被离线枚举；
  HMAC 让攻击者还必须同时拿到密钥文件（与系统 SMTP 密码同一把主密钥，
  本特性本来就依赖它，不新增部署要求）；
- 为什么不是"每令牌随机盐"：表结构没有盐列（规格固定），且每令牌盐会破坏
  "按哈希查询"（查询端拿不到盐）。HMAC 以**部署**为盐，确定性查询成立；
- 主密钥轮换会使存量未消费令牌全部失效——失败方向安全：用户重新申请链接即可。

替换语义（规格固定）：同一 ``user_id + purpose`` 签发新令牌时，**同一事务**里把
未消费的旧令牌全部置 ``consumed_at``（旧邮件里的链接即点即失效），再插入新行。
"""

from __future__ import annotations

import hashlib
import hmac
import sqlite3
import uuid
from datetime import datetime, timedelta

from .. import db
from ..models import UserEmailToken, now_text

__all__ = [
    "PURPOSE_VERIFY_EMAIL",
    "PURPOSE_PASSWORD_RESET",
    "PURPOSES",
    "RESEND_COOLDOWN_SECONDS",
    "token_digest",
    "create",
    "find_by_hash",
    "consume",
    "consume_in_tx",
    "revoke_all",
    "revoke_all_in_tx",
    "latest_for",
    "purge_expired",
]

#: 邮箱核验（绑定/更换邮箱后确认对该地址的控制权）。
PURPOSE_VERIFY_EMAIL = "verify_email"
#: 密码重置（未登录自助找回）。
PURPOSE_PASSWORD_RESET = "password_reset"

#: purpose 闭集（与迁移 0049 的 CHECK 约束一致）。新增取值必须走**新迁移**改 CHECK
#: （迁移只追加，不许回改 0049），同时扩这里。
PURPOSES = (PURPOSE_VERIFY_EMAIL, PURPOSE_PASSWORD_RESET)

#: 同一 ``user_id + purpose`` 的**重发冷却**（D3 拍板，2026-12-19：5 分钟内不可重复
#: 创建令牌）。令牌签发必然伴随一封邮件，没有冷却等于给"反复点申请"开了一条邮件
#: 轰炸通道；换地址重发的正确姿势是等冷却过后再申请（届时 ``create`` 的替换语义
#: 会把旧链接作废）。D3 邮箱核验用它；D4 密码重置若需冷却沿用同一常量，不要另立数值。
RESEND_COOLDOWN_SECONDS = 300


def token_digest(plaintext: str, master_key: bytes) -> str:
    """令牌明文 → 库里存储的哈希（唯一构造点，口径见模块说明）。

    ``master_key`` 为空（含 ``None``）直接抛 ``ValueError``：密钥不可读时
    "拒绝签发 / 拒绝校验"（fail-closed）远好于静默用空密钥算出一个可伪造的哈希。
    本函数只做哈希，**不生成明文**——明文由调用方用高熵随机源生成（如
    ``secrets.token_urlsafe(32)``）并只放进邮件。
    """
    if not master_key:
        raise ValueError("服务端主密钥不可读：无法签发/校验邮件令牌")
    if not isinstance(plaintext, str) or not plaintext:
        raise ValueError("令牌明文必须是非空字符串")
    return hmac.new(master_key, plaintext.encode("utf-8"), hashlib.sha256).hexdigest()


def create(
    conn: sqlite3.Connection,
    *,
    user_id: str,
    email_snapshot: str,
    purpose: str,
    token_hash: str,
    ttl_minutes: int,
    ip: str = "",
    now: datetime | None = None,
) -> UserEmailToken:
    """签发一条令牌，并在**同一事务**里作废该用户同用途的未消费旧令牌（替换旧链接）。

    ``token_hash`` 必须来自 :func:`token_digest`（明文令牌绝不进本模块的任何参数以外
    的地方——它连这里都不该出现，签发方算完哈希就只把明文放进邮件）。
    ``email_snapshot`` 存签发时的地址（规范化后）；之后用户改了邮箱不回写。
    """
    if purpose not in PURPOSES:
        raise ValueError(f"未知令牌用途：{purpose}（闭集见 PURPOSES）")
    if not token_hash:
        raise ValueError("token_hash 不能为空（库里只存哈希，明文绝不入库）")
    moment = now or datetime.now().astimezone()
    created_at = now_text(moment)
    expires_at = now_text(moment + timedelta(minutes=max(1, int(ttl_minutes))))
    token_id = uuid.uuid4().hex
    # 惰性清理（审查 H，2026-12-20）：签发前顺手删掉已过宽限期的旧行。表没有
    # retention 登记（见迁移 0049 注释），`purge_expired` 又没有周期任务挂点——
    # 挂在唯一的高频写路径（签发）上，行数被"宽限期 × 签发频率"自然封顶，
    # 不需要专门的后台任务。独立小事务（与下面的替换事务不可嵌套）。
    purge_expired(conn, now=moment)
    with db.transaction(conn):
        # 替换旧链接：同 user+purpose 的未消费旧令牌全部作废（与 dao.mfa.create_permit
        # 的"重发即失效"同款；放同一事务里，"旧链接失效"与"新链接可用"同生同死）。
        conn.execute(
            "UPDATE user_email_token SET consumed_at = ? "
            "WHERE user_id = ? AND purpose = ? AND consumed_at IS NULL",
            (created_at, user_id, purpose),
        )
        conn.execute(
            "INSERT INTO user_email_token"
            "(id, user_id, email_snapshot, purpose, token_hash, created_at, expires_at, ip) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (
                token_id,
                user_id,
                email_snapshot,
                purpose,
                token_hash,
                created_at,
                expires_at,
                ip,
            ),
        )
    return UserEmailToken(
        id=token_id,
        user_id=user_id,
        email_snapshot=email_snapshot,
        purpose=purpose,
        token_hash=token_hash,
        created_at=created_at,
        expires_at=expires_at,
        consumed_at=None,
        ip=ip,
    )


def find_by_hash(conn: sqlite3.Connection, token_hash: str) -> UserEmailToken | None:
    """按哈希查令牌；不存在返回 ``None``。

    是否过期 / 已消费由调用方用行上的 ``is_expired`` / ``is_consumed`` 判定——
    本函数是纯读取，不做策略。
    """
    row = conn.execute(
        "SELECT * FROM user_email_token WHERE token_hash = ?", (token_hash,)
    ).fetchone()
    return UserEmailToken.from_row(row) if row else None


def consume(
    conn: sqlite3.Connection, token_hash: str, *, now: datetime | None = None
) -> UserEmailToken | None:
    """原子消费：未消费且未过期的令牌才置 ``consumed_at``；成功返回消费后的行。

    返回 ``None`` = 令牌不存在 / 已消费（重放）/ 已过期——**刻意不区分原因**
    （与 ``dao.mfa.PermitInvalid`` 同一取舍）：把"这个令牌存在但过期了"与
    "根本没有这个令牌"分开回答，等于给攻击者一个枚举通道。
    过期判定用 ``parse_text`` 比较（跨偏移的字符串序 ≠ 时间序，见
    ``dao/sessions.py`` 头注释的已知边界）；``UPDATE`` 里再带一次
    ``consumed_at IS NULL`` 守住并发双击（单 worker 下理论不可达，纵深防御）。
    """
    moment = now or datetime.now().astimezone()
    with db.transaction(conn):
        return consume_in_tx(conn, token_hash, now=moment)


def consume_in_tx(
    conn: sqlite3.Connection, token_hash: str, *, now: datetime | None = None
) -> UserEmailToken | None:
    """在**调用方已打开的事务**里原子消费（判定口径与 :func:`consume` 逐字一致）。

    D4 密码重置要求"消费令牌 + 改密 + 吊销会话/令牌"在**同一个事务**里落库，
    而 ``db.transaction`` 不可嵌套——所以把判定+UPDATE 抽成这个 ``_in_tx`` 版本
    （与 ``dao.sessions.revoke_all_in_tx`` / ``api_tokens.revoke_all_in_tx`` 同一
    拆分惯例）；独立消费仍走 :func:`consume`。
    """
    moment = now or datetime.now().astimezone()
    row = find_by_hash(conn, token_hash)
    if row is None or row.is_consumed or row.is_expired(moment):
        return None
    cursor = conn.execute(
        "UPDATE user_email_token SET consumed_at = ? "
        "WHERE token_hash = ? AND consumed_at IS NULL",
        (now_text(moment), token_hash),
    )
    if cursor.rowcount != 1:
        return None
    return find_by_hash(conn, token_hash)


def revoke_all_in_tx(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> int:
    """在**调用方已打开的事务**里作废该用户**全部**未消费邮件令牌，返回作废行数。

    「改密即失效」（审查 E，2026-12-20）：任何一次成功改密——``/me`` 改密、
    受限登录态的强制改密（首登改密）、管理员重置、邮件链接自助重置——都必须让
    该用户现存的 ``password_reset`` 与 ``verify_email`` 未消费令牌**全部失效**
    （消费或作废，置 ``consumed_at`` 即统一失败页）。所有改密路径都汇到
    ``dao.users.set_password_in_tx``，在那里调用本函数是**单点保证**，新增改密
    入口不可能忘记。对两个 purpose 一起作废是刻意的：密码已随"可能泄露"存疑，
    同账号挂着的核验链接同样不该再被消费。
    """
    cursor = conn.execute(
        "UPDATE user_email_token SET consumed_at = ? "
        "WHERE user_id = ? AND consumed_at IS NULL",
        (now_text(now or datetime.now().astimezone()), user_id),
    )
    return cursor.rowcount


def revoke_all(
    conn: sqlite3.Connection, user_id: str, *, now: datetime | None = None
) -> int:
    """独立作废该用户全部未消费令牌（自开事务）；事务内组合用 :func:`revoke_all_in_tx`。"""
    with db.transaction(conn):
        return revoke_all_in_tx(conn, user_id, now=now)


def latest_for(
    conn: sqlite3.Connection, *, user_id: str, purpose: str
) -> UserEmailToken | None:
    """该用户同用途**最近签发**的一条令牌（无论是否已消费/过期）；没有返回 ``None``。

    供"重发冷却"读取（见 :data:`RESEND_COOLDOWN_SECONDS`）：调用方拿 ``created_at``
    与当前时刻算时间差，本函数不做策略（与"策略在调用方"的模块分工一致）。
    ``created_at`` 是带偏移的 ISO 文本，同一部署内偏移一致，字典序 = 时间序
    （跨偏移比较的已知边界见 ``dao/sessions.py`` 头注释）。
    """
    if purpose not in PURPOSES:
        raise ValueError(f"未知令牌用途：{purpose}（闭集见 PURPOSES）")
    row = conn.execute(
        "SELECT * FROM user_email_token WHERE user_id = ? AND purpose = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (user_id, purpose),
    ).fetchone()
    return UserEmailToken.from_row(row) if row else None


def purge_expired(
    conn: sqlite3.Connection, *, now: datetime | None = None, grace_days: int = 1
) -> int:
    """清理**已过期**的令牌，返回删除行数。

    与 ``dao.mfa.delete_expired`` 同款：只删 ``expires_at`` 已过的行，留
    ``grace_days`` 天宽限（排障要看"昨天那封邮件里的链接为什么没点"）；
    已消费但未过期的行保留（消费时刻也是排障线索）。比较是 TEXT 字典序，
    边界同 ``dao/sessions.py`` 头注释。
    """
    moment = now or datetime.now().astimezone()
    cutoff = now_text(moment - timedelta(days=max(0, int(grace_days))))
    with db.transaction(conn):
        cursor = conn.execute("DELETE FROM user_email_token WHERE expires_at < ?", (cutoff,))
    return cursor.rowcount
