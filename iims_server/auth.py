# iims_server/auth.py
"""服务端认证：用户名/密码策略、登录与锁定、会话令牌签名、CSRF 比对。

与桌面端的差异（**刻意**，桌面版已冻结）：
- 桌面端 auth.json 是"使用门槛"，文件损坏 fail-open（不锁人）；
- 服务端是真正的访问控制 → 密码记录损坏 **fail-closed**（拒绝登录）。
共用的是 ``core.auth`` 的 PBKDF2 纯函数；策略与 fail 方向各自一套。

两处安全细节：
1. 用户不存在时也跑一次 PBKDF2 假校验——否则"响应快 = 用户不存在"就是用户名枚举侧信道；
   邮箱兜底匹配（issue #6 B8）沿用同一口径：邮箱未命中 / 资格不满足同样陪跑，
   与"用户不存在"逐字同文案（见 ``authenticate_password``）；
2. 会话签名密钥由主密钥派生，不直接复用（同一把密钥不跨用途）。

**已知取舍（时间侧信道）**：停用/锁定的账号在 PBKDF2 之前就返回（见 ``authenticate``），
因此比"密码错误"更快；而这两条路径**本来就**用不同的错误文案（「账号已停用」/「账号已锁定」）
回答，攻击者由文案即可得知账号存在，计时没有多泄露任何东西。真正需要等时的是
"用户不存在 vs 密码错误"——那两条的文案被刻意做成完全一致，所以必须陪跑一次派生。
"""

from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
from datetime import datetime
from functools import lru_cache
from secrets import token_urlsafe

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from iims_server.core import auth as core_auth

from .dao import settings as settings_dao
from .dao import users as users_dao
from .models import User

__all__ = [
    "USERNAME_PATTERN",
    "AuthError",
    "UsernameError",
    "PasswordPolicyError",
    "InvalidCredentials",
    "AccountLocked",
    "AccountDisabled",
    "normalize_username",
    "validate_username",
    "password_policy_errors",
    "make_password_record",
    "decoy_password_derivation",
    "reset_decoy_record_cache",
    "authenticate",
    "authenticate_password",
    "generate_master_key",
    "signing_key",
    "sign_session_id",
    "unsign_session_id",
    "sign_stepup_id",
    "unsign_stepup_id",
    "sign_csrf_token",
    "verify_csrf_token",
    "csrf_matches",
]

#: 用户名规则：3~32 位，字母/数字/点/下划线/连字符，必须字母或数字开头（全小写存储）
USERNAME_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")

_SIGNING_SALT = b"iims-session-v1"
_SERIALIZER_SALT = "iims-session-id"


@lru_cache(maxsize=1)
def _dummy_record() -> dict:
    """用户不存在时用来"陪跑"一次 PBKDF2 的假记录。

    懒加载（``lru_cache``）：PBKDF2 是 26 万次迭代，放模块级会让每次 import 都烧约 0.1 秒。
    缓存的只是**记录**；每次 ``verify_password_record`` 仍会真跑一遍派生，等时代价就在这里。
    """
    return core_auth.make_password_record("not-a-real-password", salt=b"\x00" * 16)


def reset_decoy_record_cache() -> None:
    """作废假记录缓存：下次陪跑按**当时**的密码强度重建。

    ``_dummy_record`` 里固化的 PBKDF2 迭代数是**首建时** ``core_auth.ITERATIONS``
    的现值；之后哪怕强度档位上调（现在改 ``ITERATIONS`` 常量、将来若改为 settings
    驱动的 ``password_*`` 策略），缓存也不会跟着变——"用户不存在"的陪跑代价就会
    与真实密码校验失衡，计时侧信道又回来了。密码策略相关的 settings 写入口
    （``dao/settings.set``，键名 ``password_`` 前缀）调用这里作废缓存；测试里
    monkeypatch ``ITERATIONS`` 模拟强度变更也走同一条入口。
    """
    _dummy_record.cache_clear()


class AuthError(Exception):
    """本模块所有错误的基类。"""


class UsernameError(AuthError):
    """用户名不符合规则。"""


class PasswordPolicyError(AuthError):
    """密码不符合策略。"""


class InvalidCredentials(AuthError):
    """用户名或密码错误（**统一措辞**，不区分是哪一个错）。"""


class AccountLocked(AuthError):
    """账号被锁定（消息里带解锁时间，登录页要显示）。"""


class AccountDisabled(AuthError):
    """账号已停用。"""


def normalize_username(raw: str) -> str:
    """规范化为存储形式：去空白 + 转小写（用户名大小写不敏感）。"""
    return (raw or "").strip().lower()


def validate_username(raw: str) -> str:
    """校验并返回规范化用户名；不合规则抛 ``UsernameError``。"""
    name = normalize_username(raw)
    if not USERNAME_PATTERN.match(name):
        raise UsernameError(
            "用户名只能是 3~32 位的小写字母、数字、点、下划线或连字符，并以字母或数字开头"
        )
    return name


def password_policy_errors(
    password: str,
    *,
    min_length: int | None = None,
    require_letter_digit: bool | None = None,
) -> list[str]:
    """返回策略错误列表（空 = 通过）；默认值对应规格 §15 U4。

    ``None`` 表示"按 ``settings_dao.DEFAULTS`` 的**现值**取默认"（调用时读取，不写死）：
    默认值只有一个来源，运维按规格 U4 把 ``password_min_length`` 调大后，
    忘了显式传参的调用点也不会静默退回 10 位。带连接的调用点应当显式传
    ``settings_dao.get_int/get_bool``（库里的覆盖值优先于默认值）。
    """
    password = password or ""
    if min_length is None:
        min_length = settings_dao.default_int("password_min_length")
    if require_letter_digit is None:
        require_letter_digit = settings_dao.default_bool("password_require_letter_digit")
    errors: list[str] = []
    if len(password) < min_length:
        errors.append(f"密码至少 {min_length} 位")
    if password != password.strip():
        errors.append("密码首尾不能有空格")
    if require_letter_digit and not (
        re.search(r"[A-Za-z]", password) and re.search(r"\d", password)
    ):
        errors.append("密码必须同时包含字母与数字")
    return errors


def make_password_record(
    password: str,
    *,
    min_length: int | None = None,
    require_letter_digit: bool | None = None,
) -> dict:
    """按服务端策略校验后生成密码记录（复用的是 core 的纯函数）。

    两个策略参数的 ``None`` 语义同 ``password_policy_errors``：取 ``DEFAULTS`` 现值。
    """
    errors = password_policy_errors(
        password, min_length=min_length, require_letter_digit=require_letter_digit
    )
    if errors:
        raise PasswordPolicyError("；".join(errors))
    return core_auth.make_password_record(password)


def _lookup_user(conn: sqlite3.Connection, username: str) -> User | None:
    """按规范化用户名取用户；**行本身坏了也返回 None**（当作"无此用户"）。

    第一道防线在 ``User.from_row``：``password_json`` 不是合法 JSON 时它退化为空记录
    （这样 ``/admin/users`` 之类的读取路径不会 500）。这里再兜一层：万一将来 ``from_row``
    新增了别的会抛 ``ValueError`` 的解析，登录也不该因此 500——收成 ``None`` 后走的就是
    "用户不存在"那条路：同样的措辞、同样陪跑一次 PBKDF2，时序与文案都不泄露任何东西。

    注意只吞 ``ValueError``：``sqlite3.Error``（表缺失、连接关闭）必须照常冒泡，
    那是运维故障，不该伪装成"用户不存在"。
    """
    try:
        return users_dao.get_by_username(conn, normalize_username(username))
    except ValueError:
        return None


def _lookup_user_by_email(conn: sqlite3.Connection, email: str) -> User | None:
    """登录的邮箱兜底查找（issue #6 B8）：只认「启用中且邮箱已核验」的账号。

    「启用中且已核验」两项条件与找回密码资格一致（设计 §2）；登录兜底不限制
    高权限账号，找回密码的高权限排除仍只作用于匿名重置链路。
    邮箱已绑定但**未核验**、或账号**已停用**的，一律当作"无此用户"返回 ``None``——
    调用方随后走的就是统一失败路径（同文案 + 同陪跑），不给枚举者
    "该邮箱存在账号"的任何可区分信号（停用账号用邮箱登录**不会**答「账号已停用」，
    否则文案本身就成了邮箱枚举 oracle）。

    复用 ``users_dao.get_by_email``（规范化后等值查询，命中多行由库层
    ``idx_user_email`` 唯一索引兜底，应用层不查重）；与 :func:`_lookup_user` 同样
    只吞 ``ValueError``，``sqlite3.Error`` 照常冒泡。
    """
    try:
        user = users_dao.get_by_email(conn, email)
    except ValueError:
        return None
    if user is None or not user.enabled or not user.email_verified_at:
        return None
    return user


def decoy_password_derivation(candidate: str = "") -> None:
    """跑一次与真实密码校验**同代价**的 PBKDF2"陪跑"（结果丢弃）。

    给匿名页面的防枚举用（D4 忘记密码申请页首用）：邮箱不存在 / 不满足重置资格的
    响应也必须烧掉一次派生，否则"响应快 = 邮箱不存在"就成了 ``authenticate_password``
    模块说明里同一个侧信道——只是枚举对象从用户名换成了邮箱。公开成函数而不是让
    路由摸 ``_dummy_record``：陪跑语义的实现细节（假记录缓存）留在本模块。
    """
    core_auth.verify_password_record(candidate or "not-a-real-password", _dummy_record())


def authenticate_password(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    *,
    now: datetime | None = None,
) -> User:
    """**密码步**：校验并返回用户，但**不签发会话、不记 last_login_at**。

    组合鉴别（M1）下这是登录流程的第一段：成功只代表"可以进入受限态"，不代表登录完成。
    与 :func:`authenticate` 的差别只有一处——成功后调用
    ``register_password_step_success``（只清密码计数）而不是 ``register_success``
    （还记 last_login_at）。密码失败仍走同一个 ``register_failure``，所以
    "密码错误 5 次锁定"的行为逐字不变。

    **登录标识**（issue #6 B8）：先按用户名精确匹配（现状不变）；未命中且输入形如
    邮箱（含 ``@``）时，按规范化邮箱在「启用中且邮箱已核验」的账号里兜底匹配
    （见 :func:`_lookup_user_by_email`）。邮箱命中后，锁定 / 密码校验 / 失败计数
    与用户名登录走同一批后续分支；未命中、未核验或已停用则回到"用户不存在"的
    统一失败路径（同文案 + 一次同代价派生），不新增可区分信号。

    锁定判定包含**第二因子锁定**（``User.is_locked`` 同时看两列）：账号因 TOTP 连续错误
    被锁时，掌握密码也不该放行——否则攻击者只要知道密码就能继续试。
    """
    user = _lookup_user(conn, username)
    if user is None and "@" in username:
        # 邮箱兜底：用户名规则（USERNAME_PATTERN）不允许 @，含 @ 的输入必然在
        # 用户名上未命中，这里才查邮箱——顺序保证"用户名优先"的现状不变。
        user = _lookup_user_by_email(conn, username)
    if user is None:
        # 陪跑一次同代价的派生，避免"响应快 = 用户不存在"
        core_auth.verify_password_record(password or "", _dummy_record())
        raise InvalidCredentials("用户名或密码错误")
    if not user.enabled:
        raise AccountDisabled("账号已停用，请联系管理员")
    if user.is_locked(now):
        raise AccountLocked(f"账号已锁定，请于 {user.lock_deadline()} 之后重试")
    try:
        matched = core_auth.verify_password_record(password or "", user.password)
    except ValueError:
        matched = False  # fail-closed：记录坏了就是登录失败（与桌面端相反）
    if not matched:
        users_dao.register_failure(
            conn,
            user.id,
            threshold=settings_dao.get_int(conn, "login_max_failures"),
            lock_minutes=settings_dao.get_int(conn, "login_lock_minutes"),
            now=now,
        )
        raise InvalidCredentials("用户名或密码错误")
    users_dao.register_password_step_success(conn, user.id, now=now)
    return users_dao.get(conn, user.id)


def authenticate(
    conn: sqlite3.Connection,
    username: str,
    password: str,
    *,
    now: datetime | None = None,
) -> User:
    """校验并返回用户；失败抛 ``InvalidCredentials`` / ``AccountLocked`` / ``AccountDisabled``。

    **这是"只验密码"的兼容入口**（保留给不需要第二因子的调用点：CLI 自检、既有测试、
    组合鉴别未启用时的登录）。它会在成功后调用 ``register_success`` 记 last_login_at，
    因此**新代码不要用它来代表"登录完成"**——Web 登录走
    ``authenticate_password`` + 第二因子，两者都通过才算登录（见 ``web/routes_auth.py``）。

    顺序刻意如此：**先判停用与锁定**（不消耗 PBKDF2），再校验密码；密码错误才计失败次数。
    停用/锁定因此比密码错误更快返回，代价见模块说明（这两条路径本来就带不同文案）。
    """
    user = authenticate_password(conn, username, password, now=now)
    users_dao.register_success(conn, user.id, now=now)
    return users_dao.get(conn, user.id)


def generate_master_key() -> bytes:
    """生成新的 AES 主密钥（CLI ``init`` 用；与 core.secrets.KEY_BYTES 一致）。"""
    from iims_server.core import secrets as core_secrets

    return core_secrets.generate_key()


def signing_key(master_key: bytes) -> bytes:
    """从主密钥派生会话签名密钥（**不直接复用**主密钥）。"""
    return hashlib.sha256(_SIGNING_SALT + master_key).digest()


def _serializer(master_key: bytes) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(signing_key(master_key), salt=_SERIALIZER_SALT)


def sign_session_id(session_id: str, master_key: bytes) -> str:
    """把会话 id 签成 cookie 值（cookie 里不含用户信息与权限）。"""
    return _serializer(master_key).dumps(session_id)


def unsign_session_id(
    token: str, master_key: bytes, *, max_age_seconds: int
) -> str | None:
    """校验 cookie；签名错/过期/被改一律返回 ``None``。"""
    if not token:
        return None
    try:
        return _serializer(master_key).loads(token, max_age=max_age_seconds)
    except (BadSignature, SignatureExpired):
        return None


_CSRF_SALT = "iims-csrf-v1"


#: 受限登录态（step-up）签名用的独立 salt。**必须与会话不同**：同一个 cookie 值如果
#: 既能当会话又能当挑战，就等于"受限态凭据可被当成完整会话"，M1 的结构性隔离立刻失效。
_STEPUP_SALT = "iims-stepup-id"


def _stepup_serializer(master_key: bytes) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        hashlib.sha256(b"iims-stepup-v1" + master_key).digest(), salt=_STEPUP_SALT
    )


def sign_stepup_id(challenge_id: str, master_key: bytes) -> str:
    """把**受限挑战 id** 签成 cookie 值（``iims_stepup``）。

    受限态刻意不是会话：挑战行没有 CSRF 之外任何会话能力，``get_current_user`` 也只读
    ``iims_session``。因此"未完成第二因子的 cookie 不能被业务认证接受"是**结构性**的，
    不依赖任何 if 判断（设计 §1.3）。
    """
    return _stepup_serializer(master_key).dumps(challenge_id)


def unsign_stepup_id(
    token: str, master_key: bytes, *, max_age_seconds: int
) -> str | None:
    """校验受限态 cookie；签名错/过期/被改一律 ``None``。"""
    if not token:
        return None
    try:
        return _stepup_serializer(master_key).loads(token, max_age=max_age_seconds)
    except (BadSignature, SignatureExpired):
        return None


def _csrf_serializer(master_key: bytes) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(signing_key(master_key) + b"-csrf", salt=_CSRF_SALT)


def sign_csrf_token(master_key: bytes) -> str:
    """签发登录前的 CSRF token（登录页用；此时还没有会话可绑定）。"""
    return _csrf_serializer(master_key).dumps(token_urlsafe(16))


def verify_csrf_token(
    token: str, master_key: bytes, *, max_age_seconds: int = 3600
) -> bool:
    """校验登录前的 CSRF token；过期/被改/为空一律 False。"""
    if not token:
        return False
    try:
        _csrf_serializer(master_key).loads(token, max_age=max_age_seconds)
    except (BadSignature, SignatureExpired):
        return False
    return True


def csrf_matches(submitted: str, expected: str) -> bool:
    """CSRF token 比对；任一侧为空一律不通过（避免"空 == 空"意外放行）。"""
    if not submitted or not expected:
        return False
    return hmac.compare_digest(submitted, expected)
