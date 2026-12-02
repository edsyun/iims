# iims_server/mfa.py
"""组合鉴别（M1）的**策略层**：登录判定、绑定、验证、恢复码、许可、重置。

本模块只放"什么时候允许什么"，SQL 与事务边界在 ``dao/mfa.py``，HTTP 与模板在
``web/routes_auth.py`` / ``web/routes_me.py`` / ``web/routes_admin.py``。

三条设计约束（详见 ``docs/designs/2026-12-01-mfa-identity-design.md``）：

1. **受限态不是会话**：本模块返回的"挑战"只能换到 ``iims_stepup`` cookie，
   永远不能换到 ``iims_session``——签发完整会话是路由层在"因子验证成功"之后单独做的事；
2. **两级失败计数分开**：挑战级（单个挑战作废）与账号级（跨挑战累计锁定）都记，
   且账号级写的是 ``mfa_locked_until`` 而不是 ``locked_until``（后者会被密码步成功清掉）；
3. **种子与恢复码绝不回读**：绑定页只在 ``pending`` 期间显示种子，激活后任何页面都
   只显示"已绑定 + 最近绑定时间"；恢复码只在生成那一次返回明文。

审计由调用方写（路由层掌握 ``ip`` 与操作者），本模块**不写审计**——否则同一动作会在
两处各记一条，而"哪个是真的"没人能回答。
"""

from __future__ import annotations

import hashlib
import sqlite3
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import secretstore, totp
from .dao import mfa as mfa_dao
from .dao import settings as settings_dao
from .dao import users as users_dao
from .models import User, now_text

__all__ = [
    "MODE_PREPARE",
    "MODE_ENFORCED",
    "MFA_SECRET_PURPOSE",
    "POLICY_RANGES",
    "REQUIRE_SESSION",
    "REQUIRE_LOGIN",
    "REQUIRE_BIND",
    "CodeInvalid",
    "VerifyResult",
    "Policy",
    "policy",
    "login_requirement",
    "generate_recovery_codes",
    "hash_recovery_code",
    "digest_permit",
    "issue_permit",
    "resolve_permit",
    "start_binding",
    "confirm_binding",
    "verify_factor",
    "regenerate_recovery_codes",
    "reset_factor",
    "bind_secret_for_display",
    "status_for",
]

#: 全局模式取值（``app_setting.mfa_mode``）
MODE_PREPARE = "prepare"
MODE_ENFORCED = "enforced"

#: 用户维度 AAD 的用途串。**上线后不可改**（改了已存密文全解不开）。
MFA_SECRET_PURPOSE = "totp"

#: 恢复码数量（PRD §4.3 第 1 条固定 10 个）
RECOVERY_CODE_COUNT = 10
#: 恢复码随机字节数：10 字节 ≈ 80 bit，配合 sha256 摘要足以抵抗离线爆破
RECOVERY_CODE_BYTES = 10

#: 设置项的允许范围（A08：越界拒绝）。键 → (最小, 最大)。
#: **只有**这几个键可配；"关闭锁定""无限挑战""放宽窗口"刻意没有对应键。
POLICY_RANGES: dict[str, tuple[int, int]] = {
    "mfa_challenge_ttl_minutes": (1, 5),
    "mfa_challenge_max_failures": (3, 5),
    "mfa_account_max_failures": (3, 5),
    "mfa_lock_minutes": (15, 60),
}

#: 绑定许可 TTL 的夹紧范围。它不是用户可配策略（没有页面写入），但库值可能被
#: 手工改成 0/超大；0 会让许可立即过期，超大等于长期有效。读的时候夹到安全区间。
PERMIT_TTL_MINUTES_RANGE: tuple[int, int] = (5, 120)

#: 登录判定结果（`login_requirement` 的返回值）
REQUIRE_SESSION = "session"
REQUIRE_LOGIN = "login"
REQUIRE_BIND = "bind"


@dataclass(frozen=True)
class Policy:
    mode: str
    challenge_ttl_minutes: int
    challenge_max_failures: int
    account_max_failures: int
    lock_minutes: int
    permit_ttl_minutes: int

    @property
    def enforced(self) -> bool:
        return self.mode == MODE_ENFORCED


def policy(conn: sqlite3.Connection) -> Policy:
    """读当前策略。**每次现读**，不做进程内缓存——策略变更要立即生效。

    库里的值可能是手工改过的（运维直接 UPDATE），所以范围校验在这里再夹一次：
    越界值按**默认值**处理而不是按边界夹紧。理由：越界通常意味着配置被写坏，
    夹到边界会给出一个"看起来生效了"的错误安全感（例如写了 0 分钟被夹成 1 分钟，
    运维以为设成了"立即过期"）。
    """
    mode = settings_dao.get(conn, "mfa_mode")
    if mode not in (MODE_PREPARE, MODE_ENFORCED):
        mode = MODE_PREPARE

    def _int(key: str) -> int:
        raw = settings_dao.get(conn, key)
        low, high = POLICY_RANGES[key]
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return settings_dao.default_int(key)
        return value if low <= value <= high else settings_dao.default_int(key)

    raw_permit_ttl = settings_dao.get_int(conn, "mfa_permit_ttl_minutes")
    permit_low, permit_high = PERMIT_TTL_MINUTES_RANGE
    return Policy(
        mode=mode,
        challenge_ttl_minutes=_int("mfa_challenge_ttl_minutes"),
        challenge_max_failures=_int("mfa_challenge_max_failures"),
        account_max_failures=_int("mfa_account_max_failures"),
        lock_minutes=_int("mfa_lock_minutes"),
        permit_ttl_minutes=min(max(raw_permit_ttl, permit_low), permit_high),
    )


def login_requirement(conn: sqlite3.Connection, user: User) -> str:
    """密码通过后的下一步：``session`` / ``login`` / ``bind``（设计 §1.2 判定表）。

    **准备模式不等于第二因子可跳过**：只要该用户自己已完成绑定，就必须过第二因子；
    反之准备模式下"从未绑定"的账号仍走密码登录（存量兼容），否则升级当天全员被锁在门外。
    """
    factor = mfa_dao.get_factor(conn, user.id)
    current = policy(conn)
    if factor is not None and factor.state == mfa_dao.STATE_ACTIVE:
        return REQUIRE_LOGIN
    if factor is not None and factor.state == mfa_dao.STATE_RESET:
        return REQUIRE_BIND
    if current.enforced:
        return REQUIRE_BIND
    return REQUIRE_SESSION


# ---------- 恢复码 ----------


def hash_recovery_code(user_id: str, code: str) -> str:
    """恢复码摘要：``sha256("<user_id>:<code>")``。

    为什么用 sha256 而不是 PBKDF2：恢复码是 80 bit 随机值，离线爆破不可行，慢哈希
    只带来"重发 10 个码要算 10×26 万次"的延迟。绑定用户 id 是为了防止 A 用户的码
    在 B 用户处命中（同一串码在不同用户下摘要不同）。
    """
    return hashlib.sha256(f"{user_id}:{code}".encode("utf-8")).hexdigest()


def generate_recovery_codes(user_id: str) -> tuple[list[str], list[str]]:
    """生成一组恢复码，返回 ``(明文列表, 摘要列表)``；**明文只在此刻存在**。"""
    plaintext: list[str] = []
    digests: list[str] = []
    for _ in range(RECOVERY_CODE_COUNT):
        # 去掉易混淆字符（0/o/1/l）会让熵下降，但恢复码是人工抄写的，
        # 抄错一次的代价高于熵损失；80 bit 降到约 76 bit 仍远超爆破门槛。
        raw = secrets.token_hex(RECOVERY_CODE_BYTES).upper()
        code = "-".join(raw[i : i + 4] for i in range(0, len(raw), 4))
        plaintext.append(code)
        digests.append(hash_recovery_code(user_id, code))
    return plaintext, digests


def normalize_recovery_code(raw: str) -> str:
    """恢复码规范化：去空白、转大写、去掉分隔符后按 4 位一组重排。

    用户抄写/粘贴时大小写与分隔符都不稳定，规范化后摘要才稳定。格式不对返回空串
    （与"码错误"走同一条失败计数路径，避免格式错误可以无限重试）。
    """
    compact = "".join(ch for ch in (raw or "").upper() if ch.isalnum())
    if len(compact) != RECOVERY_CODE_BYTES * 2 or not all(
        ch in "0123456789ABCDEF" for ch in compact
    ):
        return ""
    return "-".join(compact[i : i + 4] for i in range(0, len(compact), 4))


# ---------- 绑定许可 ----------


def digest_permit(token: str) -> str:
    """许可明文 → 摘要。与恢复码同一算法，但**不加用户前缀**：

    许可摘要要在"还不知道是哪个用户"的时候查（用户提交许可，服务端才去匹配），
    所以摘要本身必须自足。代价是跨用户碰撞——由 ``UNIQUE`` 约束与 160 bit 熵兜住。
    """
    return hashlib.sha256((token or "").strip().encode("utf-8")).hexdigest()


def issue_permit(
    conn: sqlite3.Connection,
    *,
    actor: User,
    target: User,
    purpose: str,
    now: datetime | None = None,
) -> tuple[str, mfa_dao.PermitRow]:
    """签发一次性绑定许可，返回 ``(明文, 行)``；明文**只在此刻存在**。

    两条硬约束（M1 用它们代替 M2 的审批框架，设计 §3.2）：

    1. **不得为本人签发**——否则"绑定许可"退化成"自己给自己发钥匙"，
       首次绑定的"独立交付渠道"要求形同虚设；
    2. 目标账号必须启用。

    **能力校验不在这里**：路由依赖（`MANAGE_IDENTITY_POLICY`）是第一道，CLI 是离线
    信任域。新增调用方必须先完成能力校验，不能把本函数当成授权入口。

    返回值里的明文由调用方交付（页面显示一次 / CLI 打到 stdout），库里只有摘要。

    ``target`` 的**启用状态与凭据版本一律从库里重读**，不用入参对象上的值：
    入参可能是路由层在几行之前取出的快照，而"刚被停用的账号"必须立刻拒绝签发。
    许可绑定的是重读到的 ``credential_version``，否则一旦期间改过密码，
    许可就会绑定一个过期的版本号，反而更难排查。
    """
    if actor.id == target.id:
        raise PermissionError("不得为本人签发绑定许可")
    fresh = users_dao.get(conn, target.id)
    if fresh is None:
        raise PermissionError("目标账号不存在，不能签发绑定许可")
    if not fresh.enabled:
        raise PermissionError("目标账号已停用，不能签发绑定许可")
    # 重置人不得随后签发重绑许可：否则"删掉旧因子"与"交付新因子"落在同一个人身上，
    # 职责分离只剩形式。CLI 通道的 issued_by 是 ``offline-cli``，与任何真实管理员 id
    # 都不相等，因此宿主 root 永远能兜底（那本来就是更高的信任域）。
    factor = mfa_dao.get_factor(conn, fresh.id)
    if (
        factor is not None
        and factor.state == mfa_dao.STATE_RESET
        and factor.reset_by
        and factor.reset_by == actor.id
    ):
        raise PermissionError("不得由重置执行人签发重绑许可，请由另一名管理员操作")
    token = secrets.token_urlsafe(32)
    row = mfa_dao.create_permit(
        conn,
        user_id=fresh.id,
        purpose=purpose,
        token_digest=digest_permit(token),
        credential_version=fresh.credential_version,
        issued_by=actor.id,
        ttl_minutes=policy(conn).permit_ttl_minutes,
        now=now,
    )
    return token, row


def issue_self_service_permit(
    conn: sqlite3.Connection,
    *,
    user: User,
    now: datetime | None = None,
) -> tuple[str, mfa_dao.PermitRow]:
    """自助更换验证器的许可：**唯一**由用户本人签发的情形（PRD §4.3 第 2 条）。

    与 ``issue_permit`` 的区别只有一条：不校验"签发人 ≠ 目标"，因为签发人就是目标本人。
    这条豁免不是漏洞，而是**把"重新验证当前密码 + 当前因子"折成了一张许可**——
    调用方必须先完成再鉴别才能走到这里；``/me/mfa/rebind`` 就是这么用的。

    为什么不让自助换绑绕开许可机制：``activate_binding`` 的原子性建立在"核销许可"
    之上。为自助路径开一个"无许可也能激活"的分支，等于在激活这个最关键的事务里
    加一条没有守卫的入口——省下的只是一个 token 的存储，代价是两套激活语义。

    **要求当前因子是 active**：从未绑定（``none``）或已被重置（``reset``）的账号
    必须走管理员签发，否则"仅掌握密码"就能给自己发钥匙。
    """
    factor = mfa_dao.get_factor(conn, user.id)
    if factor is None or factor.state != mfa_dao.STATE_ACTIVE or not factor.is_active:
        raise PermissionError("当前没有可用的验证器，不能自助更换；请联系管理员签发绑定许可")
    token = secrets.token_urlsafe(32)
    row = mfa_dao.create_permit(
        conn,
        user_id=user.id,
        purpose="rebind",
        token_digest=digest_permit(token),
        credential_version=user.credential_version,
        issued_by=user.id,
        ttl_minutes=policy(conn).permit_ttl_minutes,
        now=now,
    )
    return token, row


def resolve_permit(
    conn: sqlite3.Connection,
    *,
    user: User,
    token: str,
    purpose: str,
    now: datetime | None = None,
) -> mfa_dao.PermitRow:
    """校验许可并返回行；不可用一律抛 ``PermitInvalid``（**不区分原因**）。

    四项都要成立：属于该用户、用途匹配、未核销未过期、**凭据版本未变**。
    版本比对是"期间发生过因子变更则许可作废"的落点：管理员签发许可后用户又做了一次
    更换，旧许可不能再用。
    """
    digest = digest_permit(token)
    if not token or not digest:
        raise mfa_dao.PermitInvalid("绑定许可不可用")
    row = mfa_dao.find_permit(
        conn, user_id=user.id, purpose=purpose, token_digest=digest
    )
    if row is None or row.consumed_at or row.is_expired(now):
        raise mfa_dao.PermitInvalid("绑定许可不可用")
    if row.credential_version != user.credential_version:
        raise mfa_dao.PermitInvalid("绑定许可不可用")
    return row


# ---------- 绑定 ----------


def start_binding(
    conn: sqlite3.Connection,
    *,
    user: User,
    permit: mfa_dao.PermitRow,
    master_key: bytes,
    now: datetime | None = None,
) -> tuple[str, str, str]:
    """生成待确认种子，返回 ``(secret, otpauth_uri, qr_data_uri)``。

    种子立刻落库（``pending``）而不是放在 cookie/表单里：否则用户刷新页面就会拿到第二个
    种子，两个都可能被扫进手机，而只有一个能通过确认——失败原因对用户完全不可解释。

    **候选种子不覆盖已确认的种子**（``dao.mfa.start_pending`` 只写
    ``pending_secret_enc``）：更换验证器中途放弃时，旧验证器继续可用——这是
    "中途失败不撤销仍有效的旧因子"（PRD §4.3 第 2 条）的落点。
    """
    secret = totp.generate_secret()
    encrypted = secretstore.encrypt_user_secret(
        secret, master_key, user_id=user.id, purpose=MFA_SECRET_PURPOSE
    )
    mfa_dao.start_pending(
        conn,
        user_id=user.id,
        secret_enc=encrypted,
        expires_at=_pending_expiry(conn, now),
        now=now,
    )
    uri = totp.provisioning_uri(secret, username=user.username)
    return secret, uri, totp.qr_data_uri(uri)


def _pending_expiry(conn: sqlite3.Connection, now: datetime | None) -> str:
    moment = now or datetime.now().astimezone()
    minutes = policy(conn).challenge_ttl_minutes
    return now_text(moment + timedelta(minutes=minutes))


def bind_secret_for_display(
    conn: sqlite3.Connection,
    *,
    user: User,
    master_key: bytes,
    now: datetime | None = None,
) -> str | None:
    """取**待确认**种子的明文，用于刷新绑定页时重新显示二维码。

    只在 ``pending`` 且未过期时返回；已激活返回 ``None``——"页面刷新不反复暴露已绑定种子"
    （MFA-06）由这一条保证，而不是靠模板不渲染。
    """
    factor = mfa_dao.get_factor(conn, user.id)
    if factor is None or not factor.has_pending or factor.pending_expired(now):
        return None
    try:
        return secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose=MFA_SECRET_PURPOSE
        )
    except Exception:
        # 解不开就是解不开（密钥缺失/不匹配）。**不降级成"未绑定"**：
        # 那会让"主密钥坏了"表现为"所有人第二因子消失"（PRD §9.4 故障关闭）。
        return None


def confirm_binding(
    conn: sqlite3.Connection,
    *,
    user: User,
    code: str,
    permit_id: str,
    master_key: bytes,
    challenge_id: str | None = None,
    now: datetime | None = None,
) -> list[str]:
    """确认绑定：校验验证码 → 原子激活 → 返回**一次性**恢复码明文。

    失败抛 ``CodeInvalid``/``PermissionError``；成功返回 10 个恢复码（只此一次）。
    会话与令牌的吊销由调用方做（它掌握 ``sessions_dao`` 与审计），本模块只负责数据。
    """
    factor = mfa_dao.get_factor(conn, user.id)
    if factor is None or not factor.has_pending or factor.pending_expired(now):
        raise CodeInvalid("绑定已超时，请重新获取绑定许可")
    try:
        secret = secretstore.decrypt_user_secret(
            factor.pending_secret_enc, master_key, user_id=user.id, purpose=MFA_SECRET_PURPOSE
        )
    except Exception as exc:  # 密钥缺失/不匹配：故障关闭，不放行
        raise CodeInvalid("密钥不可读，无法完成绑定，请联系管理员") from exc
    step = totp.verify(secret, code, now=now)
    if step is None:
        raise CodeInvalid("验证码不正确，请确认手机时间准确后重试")
    plaintext, digests = generate_recovery_codes(user.id)
    # 时间步随激活一起落库（不在这里单独 consume）：此刻行还是 ``pending``，
    # ``consume_totp_step`` 只认 ``active``，先调它必然 false——"绑定完的第一个码
    # 不能立刻拿去登录"这条防线由 ``activate_binding`` 写入的 ``last_used_step`` 承担。
    mfa_dao.activate_binding(
        conn,
        user_id=user.id,
        permit_id=permit_id,
        recovery_hashes=digests,
        last_used_step=step,
        challenge_id=challenge_id,
        now=now,
    )
    return plaintext


# ---------- 验证 ----------


class CodeInvalid(Exception):
    """验证码/恢复码不正确，或绑定已超时。消息可直接展示给用户。"""


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    method: str  # "totp" | "recovery" | ""
    reason: str  # 失败原因（中文，可直接展示）
    locked: bool = False
    challenge_exhausted: bool = False
    #: 本次成功是否刚好解除一个仍有效的账号锁（用于补 `mfa_unlocked` 审计）
    unlocked: bool = False


def verify_factor(
    conn: sqlite3.Connection,
    *,
    user: User,
    challenge: mfa_dao.ChallengeRow,
    code: str,
    master_key: bytes,
    now: datetime | None = None,
) -> VerifyResult:
    """验证第二因子（TOTP 或恢复码），失败时**同时**推进两级失败计数。

    成功路径会：消费时间步（防重放）或消费恢复码（原子单次），然后清账号级计数。
    注意"挑战消费"不在这里做——那是路由层在签发会话前最后一步，避免"挑战已消费但
    会话签发失败"导致用户被卡死。
    """
    current = policy(conn)
    # 锁定判定必须进验证入口，而不是只在密码步：攻击者可以先预建多个挑战，
    # 用其中一个触发账号锁，再拿另一个继续试。`user` 可能是挑战创建时的快照，
    # 所以这里从库里重读一次。
    fresh = users_dao.get(conn, user.id)
    if fresh is None:
        return VerifyResult(False, "", "账号不可用，请重新登录", False, False)
    if fresh.is_locked(now):
        return VerifyResult(False, "", "账号已锁定，请稍后再试或联系管理员", False, False)
    factor = mfa_dao.get_factor(conn, user.id)
    if factor is None or factor.state != mfa_dao.STATE_ACTIVE:
        return VerifyResult(False, "", "该账号尚未绑定验证器", False, False)

    ok, method, reason = False, "", ""
    try:
        secret = secretstore.decrypt_user_secret(
            factor.secret_enc, master_key, user_id=user.id, purpose=MFA_SECRET_PURPOSE
        )
    except Exception:
        # 密钥不可读：**故障关闭**，不当作"未绑定"放行（PRD §9.4）
        return VerifyResult(False, "", "密钥不可读，无法验证第二因子，请联系管理员")

    normalized = totp.normalize_code(code)
    if normalized:
        step = totp.verify(secret, normalized, now=now)
        if step is not None:
            if mfa_dao.consume_totp_step(conn, user_id=user.id, step=step):
                ok, method = True, "totp"
            else:
                reason = "该验证码已使用，请等待下一个验证码"
        else:
            reason = "验证码不正确，请确认手机时间准确后重试"
    else:
        recovery = normalize_recovery_code(code)
        if recovery and mfa_dao.consume_recovery_code(
            conn,
            user_id=user.id,
            digest=hash_recovery_code(user.id, recovery),
            now=now,
        ):
            ok, method = True, "recovery"
        else:
            reason = "验证码或恢复码不正确"

    if ok:
        unlocked = mfa_dao.clear_failures(conn, user.id)
        return VerifyResult(True, method, "", unlocked=unlocked)

    failures, locked = mfa_dao.register_challenge_failure(
        conn,
        challenge_id=challenge.id,
        user_id=user.id,
        account_threshold=current.account_max_failures,
        lock_minutes=current.lock_minutes,
        now=now,
    )
    exhausted = failures >= current.challenge_max_failures
    return VerifyResult(False, "", reason, locked, exhausted)


def verify_with_one_off_challenge(
    conn: sqlite3.Connection,
    *,
    user: User,
    code: str,
    csrf_token: str,
    ip: str,
    user_agent: str,
    master_key: bytes,
    now: datetime | None = None,
) -> VerifyResult:
    """已登录用户的**一次性再鉴别**：造一个 ``purpose='login'`` 挑战，验完即消费。

    为什么必须造挑战：失败计数、账号锁定、时间步防重放三件事都挂在挑战上；"裸验一次码"
    等于开一条不计失败次数的旁路（``/me/mfa/rebind`` 的既有实现就是这个理由）。
    挑战消费由本函数负责——再鉴别成功不需要签发会话，所以没有"消费失败卡死"的窗口。
    """
    current = policy(conn)
    challenge = mfa_dao.create_challenge(
        conn,
        user_id=user.id,
        purpose=mfa_dao.PURPOSE_LOGIN,
        csrf_token=csrf_token,
        ttl_minutes=current.challenge_ttl_minutes,
        ip=ip,
        user_agent=user_agent,
        now=now,
    )
    result = verify_factor(
        conn,
        user=user,
        challenge=challenge,
        code=code,
        master_key=master_key,
        now=now,
    )
    if result.ok:
        mfa_dao.consume_challenge(conn, challenge.id)
    return result


# ---------- 自助操作 ----------


def regenerate_recovery_codes(
    conn: sqlite3.Connection, *, user: User, now: datetime | None = None
) -> list[str]:
    """重发恢复码：**保留**现有 TOTP 种子，只整组替换恢复码。

    同时提升 ``credential_version``（旧绑定许可随版本比对失效）。调用方负责吊销
    已有会话/Token 并换发新会话；本函数不做认证判断。
    """
    plaintext, digests = generate_recovery_codes(user.id)
    mfa_dao.replace_recovery_codes(
        conn, user_id=user.id, digests=digests, now=now
    )
    return plaintext


def reset_factor(
    conn: sqlite3.Connection,
    *,
    actor: User,
    target: User,
    now: datetime | None = None,
) -> None:
    """管理重置因子：撤销旧因子/恢复码/许可，进入 ``reset`` 待重绑。

    **执行人不得是目标本人**（PRD §4.3 第 4 条"发起人、审批人、目标用户两两不同"在 M1 的
    最小落点）。M2 接入审批后，审批人约束由审批记录承担，这条继续保留。

    执行人同时落库到 ``reset_by``：随后 ``issue_permit`` 会拒绝同一个人为这个账号签发
    重绑许可——职责分离要事前生效，不能只靠事后翻审计。

    **能力校验不在这里**：路由依赖（`MANAGE_IDENTITY_POLICY`）与 M2 审批是授权入口，
    CLI 是离线信任域。新增调用方必须先完成能力校验。
    """
    if actor.id == target.id:
        raise PermissionError("不得重置本人的第二因子")
    mfa_dao.reset_factor(conn, user_id=target.id, reset_by=actor.id, now=now)


def status_for(conn: sqlite3.Connection, user: User) -> dict[str, object]:
    """个人设置页/管理页需要的绑定状态（**不含任何因子材料**）。"""
    factor = mfa_dao.get_factor(conn, user.id)
    state = factor.state if factor is not None else "none"
    return {
        "state": state,
        "bound": state == mfa_dao.STATE_ACTIVE,
        "activated_at": factor.activated_at if factor is not None else None,
        "reset_at": factor.reset_at if factor is not None else None,
        "recovery_remaining": mfa_dao.count_unused_recovery_codes(conn, user.id),
        "enforced": policy(conn).enforced,
    }
