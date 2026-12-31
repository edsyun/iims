# iims_server/web/routes_email.py
"""邮件令牌驱动的匿名页面（迁移 0049：D3 ``/email/verify`` 邮箱核验 + D4 密码重置；
迁移 0050：限流账本落库，Issue #6 A1）。

**为什么匿名可达**：邮件链接点开的那一刻用户多半不在浏览器会话里（邮件客户端
独立上下文），消费端不能要求登录；凭据完全由"链接里的令牌明文"承担——它只有
持有邮件的人拿得到，且库里只存 HMAC 哈希（``dao.tokens``）。

D3（邮箱核验）与 D4（忘记密码 / 重置密码）是**同一形态**（邮件链接 → 确认页 /
表单页 → 原子消费 → 统一结果页），共享 CSRF 模式、响应头 helper 与统一失败文案，
放同一模块防止分家漂移。

三个安全要点（写代码前先记住）：

1. **GET 不给令牌枚举 oracle**：核验确认页对任何非空 token 都渲染同一张表单，
   不在 GET 上查库区分"存在/不存在"。重置页不同——表单必须先回答"链接可不可用"，
   否则用户对着死表单填两遍密码；它靠令牌明文的 256 位熵 + 统一失败文案把枚举面
   压到与 D3 同级（见 ``reset_password_form`` 的注释）。
2. **CSRF 复用登录前双提交模式**：匿名请求没有会话，表单 token 绑在签名 cookie 上
   （``routes_auth`` 是唯一实现源，这里 import 复用而不是复制）。
3. **响应头**：仓库没有统一加安全响应头的中间件（``app.py`` 只给静态资源加了
   no-cache），而这些页面的 URL 与页面里带着令牌明文——必须显式
   ``Cache-Control: no-store``（不进任何缓存）与 ``Referrer-Policy: no-referrer``
   （点出站链接不把 token 泄给 Referer），本模块的每条响应都过 :func:`_no_store`。
"""

from __future__ import annotations

import logging
import secrets as pysecrets
import sqlite3
import threading
import time
from datetime import datetime
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response

from .. import auth as server_auth
from .. import db, rbac
from ..core import auth as core_auth
from ..dao import api_tokens
from ..dao import audit as audit_dao
from ..dao import global_roles as global_roles_dao
from ..dao import rate_limit as rate_limit_dao
from ..dao import sessions as sessions_dao
from ..dao import settings as settings_dao
from ..dao import system_smtp as system_smtp_dao
from ..dao import tokens as tokens_dao
from ..dao import users as users_dao
from ..models import User, UserEmailToken, parse_text
from ..smtp_settings import email_domain, validate_email_address
from ..system_mailer import absolute_site_link, send_system_mail
from . import deps
from .rendering import render
from .routes_auth import _CSRF_MAX_AGE, _login_csrf_token, _set_csrf_cookie

__all__ = ["router"]

router = APIRouter()

_logger = logging.getLogger(__name__)

#: D3 邮箱核验的统一失败文案：过期 / 已用 / 被替换 / 篡改 / 快照地址已不可用 **共用
#: 同一句**——把"这个令牌存在但过期了"与"根本没有这个令牌"分开回答，等于给攻击者
#: 一个枚举通道（与 ``dao.tokens.consume`` 不区分原因是同一取舍）。
_FAIL_MESSAGE = "链接无效或已失效，请登录后在「设置 → 邮箱绑定」重新发起验证"


def _no_store(response: Response) -> Response:
    """给匿名验证页的响应补安全头（原因见模块 docstring 第 3 条，每条响应都过这里）。"""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


def _confirm_page(request: Request, *, token: str, error: str = "") -> Response:
    """确认页：登录前 CSRF 双提交模式（token 绑在签名 cookie 上，表单带回同一值）。"""
    form_token, rotate = _login_csrf_token(request)
    response = render(
        request,
        "email_verify.html",
        state="confirm",
        token=token,
        error=error,
        # 显式传入：匿名请求下 render() 的 setdefault 只会给空串（登录页同款问题）。
        csrf_token=form_token,
    )
    if rotate:
        _set_csrf_cookie(response, request, form_token)
    return _no_store(response)


def _result_page(request: Request, *, state: str) -> Response:
    """结果页（``success`` / ``failure``）：无表单、无敏感值，只带结果文案。"""
    response = render(request, "email_verify.html", state=state, error="", token="")
    return _no_store(response)


@router.get("/email/verify")
def email_verify_form(
    request: Request,
    token: str = "",
) -> Response:
    """展示确认页。**刻意不查库**（模块 docstring 第 1 条）：非空 token 一律给确认页，
    空 token 直接给统一失败页（没有可确认的东西，也没有区分的必要）。"""
    if not token:
        return _result_page(request, state="failure")
    return _confirm_page(request, token=token)


@router.post("/email/verify")
def email_verify_submit(
    request: Request,
    token: str = Form(""),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Response:
    """消费令牌并完成邮箱核验（原子消费 → 快照可用性校验 → 落库 → 审计）。

    为什么先 ``find_by_hash`` 预检用途再 ``consume``：``password_reset`` 令牌绝不能
    从邮箱核验入口消费——白消费会烧掉别人重置链接。预检只是廉价前置（不改变原子性，
    真正的"未消费且未过期才置 consumed_at"由 ``consume`` 在单事务里回答）。

    落库顺序 = 先 ``set_email`` 再 ``mark_email_verified``：两个 DAO 各自一层事务且
    ``db.transaction`` 不可嵌套（``change_password`` 的已知窗口同款），中途挂掉留下
    "已绑定未核验"——失败方向安全（找回密码只认"已核验"），重新申请一次验证即恢复。

    换绑通知发给**旧**地址（主人拍板）：旧地址取自消费前的 ``user.email``——这正是
    申请端（``POST /me/email``）不写地址的原因，旧地址必须活到消费时刻。通知是
    best-effort：核验已成功，通知发不出去不影响结果（``send_system_mail`` 归类失败、
    绝不抛异常）。
    """
    cookie_token = request.cookies.get(deps.CSRF_COOKIE, "")
    if not (
        server_auth.verify_csrf_token(
            cookie_token, request.app.state.master_key, max_age_seconds=_CSRF_MAX_AGE
        )
        and server_auth.csrf_matches(csrf_token, cookie_token)
    ):
        # CSRF 不过：表单过期/被改——回到确认页重试（token 还在隐藏域里，不损失）。
        # 空 token 走下面那条统一失败分支，不在这里渲染"空表单"。
        if token:
            return _confirm_page(request, token=token, error="表单已过期或校验失败，请重新提交")
        return _result_page(request, state="failure")

    if not token:
        return _result_page(request, state="failure")

    token_hash = tokens_dao.token_digest(token, request.app.state.master_key)
    row = tokens_dao.find_by_hash(conn, token_hash)
    if row is None or row.purpose != tokens_dao.PURPOSE_VERIFY_EMAIL:
        _audit_verify_failed(conn, request, reason="token_invalid")
        return _result_page(request, state="failure")
    consumed = tokens_dao.consume(conn, token_hash)
    if consumed is None:
        # 过期 / 已用 / 重放（dao.consume 刻意不区分原因，审计同一粒度）。
        _audit_verify_failed(conn, request, reason="token_invalid")
        return _result_page(request, state="failure")

    user = users_dao.get(conn, consumed.user_id)
    if user is None or not user.enabled:
        # 令牌消费了但账号不可用（删除由外键 CASCADE 连带清令牌，所以这里只剩停用）：
        # 统一失败页（细节不区分，与令牌不可用同一句话）。
        _audit_verify_failed(conn, request, reason="account_unavailable")
        return _result_page(request, state="failure")

    # 快照地址占用裁决（审查 F 改写，2026-12-20）：签发到消费之间它可能被别的账号
    # 占走。占用分两种：
    # - 占用者**已核验** → 真所有权，后来者失败（统一失败页）；
    # - 占用者**未核验** → 未核验的地址不构成所有权（资格模型：先到先得只对
    #   "已核验"成立，否则"填了别人的邮箱但一直不点验证邮件"会把真主人永久
    #   锁在门外——审查 F 点名的"永久占用死锁"）。后来者核验胜出：清掉原占用
    #   者的未核验记录、作废其未消费令牌，唯一索引随之腾出。
    # 两次检查之间不是同一事务，最终裁决是下面的 set_email 唯一索引——并发下
    # 输家拿到 EmailTakenError，同样走统一失败页。
    holder = users_dao.get_by_email(conn, consumed.email_snapshot)
    if holder is not None and holder.id != consumed.user_id:
        if holder.email_verified_at:
            _audit_verify_failed(conn, request, reason="email_conflict")
            return _result_page(request, state="failure")
        users_dao.clear_email(conn, holder.id)
        tokens_dao.revoke_all(conn, holder.id)

    old_email = user.email
    try:
        users_dao.set_email(conn, consumed.user_id, consumed.email_snapshot)
    except users_dao.EmailTakenError:
        _audit_verify_failed(conn, request, reason="email_conflict")
        return _result_page(request, state="failure")
    users_dao.mark_email_verified(conn, consumed.user_id)

    rebind = bool(old_email and old_email != consumed.email_snapshot)
    if rebind:
        # 变更通知（主人拍板首期就做）：正文**不含新地址**，只提示"已变更 + 联系管理员"；
        # 收件人是旧地址——本人若没操作，从旧邮箱就能看到警报。
        send_system_mail(
            "[IIMS] 邮箱变更通知",
            "你的 IIMS 账号（用户名：" + user.username + "）的绑定邮箱已变更。\n\n"
            "如非本人操作，请立即联系管理员处理。",
            [old_email],
            purpose="email_change_notice",
            conn=conn,
        )

    # 审计：detail 只记域名与 rebind 布尔——完整邮箱是 PII、令牌明文/哈希是凭据材料，
    # 都绝不进审计（test_server_audit_secrets 的全表扫描盯着）。
    audit_dao.record(
        conn,
        action="email_verified",
        user_id=consumed.user_id,
        object_type="user",
        object_id=consumed.user_id,
        detail={
            "domain": email_domain(consumed.email_snapshot),
            "rebind": rebind,
        },
        ip=deps.client_ip(request),
    )
    return _result_page(request, state="success")


# ==================== D4：忘记密码 / 重置密码（匿名闭环，2026-12-19） ====================
#
# 与 D3 的差别（主人拍板口径）：
# - 重置链接 15 分钟有效；**仅打开链接不消耗令牌**，提交新密码才原子消费；
# - 改密成功吊销该用户全部会话与全部 API Token，保留 MFA（因子/恢复码/
#   credential_version/email_verified_at 都不动）；
# - 资格首期范围：仅「启用中的本地账号」且邮箱「已核验且唯一」；is_superadmin 与
#   持有全局职责的高权限账号不走自助重置（申请时按统一响应处理，不发邮件），
#   历史无邮箱/未核验/重复邮箱账号照旧走管理员重置；
# - 防枚举：申请页对格式正确邮箱**统一响应**（文案一致 + 不发信路径陪跑同代价
#   哈希），差异只体现在"邮件到没到"。

#: 重置令牌有效期（分钟）：任务拍板 15 分钟，与邮箱核验令牌同一拍板值。
_RESET_TOKEN_TTL_MINUTES = 15

#: 申请页统一文案（防枚举承重墙）：命中资格与否、SMTP 是否就绪、base_url 是否合法，
#: 只要邮箱格式合法，响应**逐字节一致**——"这个邮箱有没有账号"唯一的可靠信号是
#: 邮件到没到，响应本身不提供第二个信号。
_UNIFIED_REQUEST_MESSAGE = (
    "如果该邮箱符合重置条件，你将收到一封邮件；请在 15 分钟内通过邮件里的链接"
    "设置新密码。若未收到，请检查垃圾箱，或稍后重试、联系系统管理员。"
)
#: 格式校验失败附加的提示：**无账号信息**（任务拍板：不得出现"账号不存在/未核验"
#: 字样；格式是输入的属性，不是账号的属性，所以这一行不构成枚举 oracle）。
_FORMAT_NOTE = "邮箱格式不正确，请检查后重新输入。"

#: 限流（任务拍板 N=5 / 15 分钟窗口，两个维度各自计数）：与重发冷却的分工——
#: **冷却防骚扰**（同一个已命中邮箱 5 分钟内不再发信），**限流防滥用**（同一来源
#: IP 或同一目标邮箱 15 分钟内最多 5 次申请，拦住批量枚举与邮件轰炸）。
_RESET_RATE_LIMIT = 5
_RESET_RATE_WINDOW_SECONDS = 15 * 60

#: 限流账本（迁移 0050，Issue #6 A1）：键 ``(维度, 取值)``——申请页记 ``("ip", ip)``
#: 与 ``("email", 规范化邮箱)``；重置提交失败另有 ``("reset_ip", ip)`` 与
#: ``("reset_token", 令牌哈希)`` 两维（审查 D）。账本落库（``dao.rate_limit``）：
#: **重启不再清零**（此前是已知边界——重启后窗口重新计数，等于给攻击者一个
#: "触发重启即重置计数"的口子），窗口与阈值语义不变（同窗口同阈值、滑动窗口、
#: 只给被放行的请求记账）。单 worker 部署（AGENTS §2 禁多 worker）下 SQLite 即
#: 全局账本，匿名页流量低、本地库读写微秒级，不再要内存缓存层（过度设计）。
#: 行只活在窗口内：闸前检查分批惰性删窗口外的旧行（`dao.rate_limit`），行数由
#: 窗口封顶；键数另有 :data:`_MAX_RATE_KEYS` 上限（审查 H / 审查修复 P2-①）：
#: 仅在记账引入新键时淘汰最旧首次出现的整个键（已有键追加跳过 trim 写事务，
#: 审查修复 P3-3），与原进程内实现同语义（见 ``dao.rate_limit.trim_to_max_keys``）。
#:
#: 墙钟跳变风险（审查 P2-②，仅说明、不改行为）：``hit_at`` 是 ``time.time()``
#: 纪元秒，向后校正 Δ 会把窗口/计数延长约 Δ（回拨多久就多锁多久），向前校正 Δ
#: 会让旧行提前出窗、累计次数一次性清零；最坏情形与缓解思路见 ``dao.rate_limit``
#: 模块说明。键列明文邮箱的 PII 边界（审查 P2-③）同见该模块说明。
_MAX_RATE_KEYS = 4096
_EMAIL_RATE_KINDS = ("ip", "email", "reset_ip", "reset_token")
_rate_lock = threading.Lock()


def _rate_count_any(conn: sqlite3.Connection, keys: tuple[tuple[str, str], ...], *, now: float) -> bool:
    """滑动窗口内任一维度已满 :data:`_RESET_RATE_LIMIT` → True（**只查不记**）。

    查之前顺手做一次分批惰性清理（删窗口外的旧行，账本行数被封顶）；没有旧行时
    清理函数的只读预检直接返回、不进写事务（审查修复 P3-3）。

    **DB 故障语义（审查 P2-④，fail-closed）**：限流账本是安全闸门，SQLite 抛
    ``OperationalError`` 等异常时**不降级放行**、不回退进程内计数、不把读不到计数
    当作 0——异常原样上抛由框架给 500，请求不进入发信 / 令牌消费路径。
    """
    rate_limit_dao.prune_older_than(
        conn, cutoff=now - _RESET_RATE_WINDOW_SECONDS, kinds=_EMAIL_RATE_KINDS
    )
    for key in keys:
        if (
            rate_limit_dao.count_hits(
                conn, key, window_seconds=_RESET_RATE_WINDOW_SECONDS, now=now
            )
            >= _RESET_RATE_LIMIT
        ):
            return True
    return False


def _rate_touch(conn: sqlite3.Connection, *keys: tuple[str, str]) -> None:
    """给失败尝试记账（**只记不判**，审查 D）：重置提交失败的每个失败路径调用。

    与 :func:`_rate_blocked` 的分工：申请页"放行即记账"（挡批量枚举），重置页
    "失败才记账"（挡对同一令牌的暴力尝试）——成功路径绝不记账，正常用户只提交
    一次就成功，永远碰不到这把闸。记账与键数封顶同在一把锁里（与进程内版一致）；
    仅在本次记账引入新键时调封顶（已有键追加不可能超限，审查修复 P3-3）。
    DB 故障同样 fail-closed（异常上抛 → 500，不吞掉放行）。
    """
    with _rate_lock:
        new_keys = rate_limit_dao.record_hits(conn, keys, now=time.time())
        if new_keys:
            rate_limit_dao.trim_to_max_keys(conn, max_keys=_MAX_RATE_KEYS, kinds=_EMAIL_RATE_KINDS)


def _rate_blocked(conn: sqlite3.Connection, *keys: tuple[str, str]) -> bool:
    """重置提交的闸前检查（只查不记）：满格后直接给失败页，不再处理提交（也不区分
    令牌是否有效——"被限流"本身不能变成令牌有效性的 oracle）。"""
    with _rate_lock:
        return _rate_count_any(conn, keys, now=time.time())


def _rate_limited(conn: sqlite3.Connection, *keys: tuple[str, str]) -> bool:
    """滑动窗口限流：任一维度满 :data:`_RESET_RATE_LIMIT` 次返回 True。

    只给**被放行**的请求计数（被拒的不再追加）：窗口滑走后配额自然恢复。
    调用点必须在**资格判定之前**且对格式合法与否都计数——只给"会发信的请求"
    计数的话，"被限流"本身就成了资格 oracle。查与记在同一把进程锁里完成
    （检查-后-记账不被并发请求插队，满格判定与迁移前逐字一致）；仅在本次记账引入
    新键时调键数封顶、超限才淘汰最旧键（审查 P2-① / 审查修复 P3-3），DB 故障
    fail-closed 由异常上抛为 500。
    """
    now = time.time()
    with _rate_lock:
        if _rate_count_any(conn, keys, now=now):
            return True
        new_keys = rate_limit_dao.record_hits(conn, keys, now=now)
        if new_keys:
            rate_limit_dao.trim_to_max_keys(conn, max_keys=_MAX_RATE_KEYS, kinds=_EMAIL_RATE_KINDS)
    return False


class _TokenRaceError(Exception):
    """令牌在"预检"与"事务内消费"之间被并发请求消费掉（重放 / 双击）。

    只作控制流用：从单事务里跳出（回滚未完成的写入），调用方换统一失败页。"""


def _audit_reset_failed(
    conn: sqlite3.Connection, request: Request, *, reason: str, object_id: str = ""
) -> None:
    """重置提交失败的拒绝审计（审查 I，2026-12-20）。``reason`` 是固定枚举串
    （token_invalid / target_unavailable / token_race），令牌明文/哈希与邮箱地址
    绝不进审计；匿名访客的 ``ip`` 列是唯一归属。``action`` 是字面量——审计标签
    AST 守卫（test_server_audit_labels）要求每个调用点可静态识别。"""
    audit_dao.record(
        conn,
        action="password_reset_failed",
        object_type="user",
        object_id=object_id,
        detail={"reason": reason},
        ip=deps.client_ip(request),
    )


def _audit_verify_failed(
    conn: sqlite3.Connection, request: Request, *, reason: str
) -> None:
    """核验消费失败的拒绝审计（口径与 :func:`_audit_reset_failed` 一致；
    被拒的尝试往往连令牌都不存在，``object_id`` 留空）。"""
    audit_dao.record(
        conn,
        action="email_verify_failed",
        object_type="user",
        detail={"reason": reason},
        ip=deps.client_ip(request),
    )


def _high_privilege(conn: sqlite3.Connection, user: User) -> bool:
    """高权限账号不走自助重置（任务拍板）：超管或持有任一全局职责的账号。

    三类全局职责账号掌握站点级管理能力，重置链接一旦被截获等于站点失守；它们的
    密码找回走管理员重置。``user_global_role`` 一人一职责且 role_code 闭集就是
    这三类（迁移 0041 的 CHECK），``current`` 返回非空即持有。
    """
    if user.is_superadmin:
        return True
    return global_roles_dao.current(conn, user.id) in rbac.GLOBAL_ROLES


def _self_reset_eligible(conn: sqlite3.Connection, user: User | None) -> bool:
    """账号级自助重置资格（任务首期范围）：启用中、邮箱已核验、非高权限。

    邮箱「唯一」由 ``idx_user_email`` 唯一索引在库层兜底（``get_by_email`` 至多
    命中一行），不必在应用层再查一遍。
    """
    if user is None or not user.enabled or not user.email_verified_at:
        return False
    return not _high_privilege(conn, user)


def _reset_target(conn: sqlite3.Connection, row: UserEmailToken) -> User | None:
    """令牌指向账号的**当前**资格复核（GET 与 POST 共用同一口径）。

    在 :func:`_self_reset_eligible` 之上追加"邮箱未变更"：令牌里的快照地址必须
    仍是该账号当前绑定的地址——申请之后换绑过（或管理员清了绑定）的链接一律作废。
    任何一条不满足返回 ``None``，调用方渲染**同一张**失败页：停用 / 换绑邮箱 /
    提权在响应上不可区分（避免暴露账号状态，任务拍板）。
    """
    user = users_dao.get(conn, row.user_id)
    if not _self_reset_eligible(conn, user):
        return None
    if (users_dao.normalize_email(row.email_snapshot) or "") != (user.email or ""):
        return None
    return user


def _usable_reset_row(
    conn: sqlite3.Connection, master_key: bytes, token: str
) -> UserEmailToken | None:
    """按明文取"当前可用"的密码重置令牌：存在、用途正确、未消费、未过期。

    ``password_reset`` 令牌绝不能从别的入口消费，用途预检是廉价前置（真正的
    "未消费且未过期才置 consumed_at"由事务内的 ``consume_in_tx`` 回答）。
    """
    if not token:
        return None
    row = tokens_dao.find_by_hash(conn, tokens_dao.token_digest(token, master_key))
    if row is None or row.purpose != tokens_dao.PURPOSE_PASSWORD_RESET:
        return None
    if row.is_consumed or row.is_expired():
        return None
    return row


def _policy_hint(conn: sqlite3.Connection) -> str:
    """新密码表单的策略提示（读现值；与登录前策略同一来源 ``settings``）。"""
    hint = f"至少 {settings_dao.get_int(conn, 'password_min_length')} 位"
    if settings_dao.get_bool(conn, "password_require_letter_digit"):
        hint += "，且同时包含字母与数字"
    return hint


# ---------- 忘记密码（申请页：登录页「忘记密码？」的落点） ----------


def _forgot_form_page(request: Request, *, error: str = "", status: int = 200) -> Response:
    """申请页表单（登录前 CSRF 双提交：token 绑在签名 cookie 上，表单带回同一值）。"""
    form_token, rotate = _login_csrf_token(request)
    response = render(
        request,
        "forgot_password.html",
        state="form",
        error=error,
        message="",
        note="",
        # 显式传入：匿名请求下 render() 的 setdefault 只会给空串（登录页同款问题）。
        csrf_token=form_token,
    )
    response.status_code = status
    if rotate:
        _set_csrf_cookie(response, request, form_token)
    return _no_store(response)


def _forgot_result_page(
    request: Request, *, note: str = "", throttled: bool = False
) -> Response:
    """申请结果页：默认渲染统一文案（防枚举承重墙，见 _UNIFIED_REQUEST_MESSAGE）。"""
    if throttled:
        response = render(
            request,
            "forgot_password.html",
            state="sent",
            error="",
            message="请求太频繁，请 15 分钟后再试。",
            note="",
        )
        response.status_code = 429
        return _no_store(response)
    response = render(
        request,
        "forgot_password.html",
        state="sent",
        error="",
        message=_UNIFIED_REQUEST_MESSAGE,
        note=note,
    )
    return _no_store(response)


@router.get("/forgot-password")
def forgot_password_form(request: Request) -> Response:
    """申请页（匿名可达；登录页「忘记密码？」链到这里）。"""
    return _forgot_form_page(request)


@router.post("/forgot-password")
def forgot_password_submit(
    request: Request,
    email: str = Form(""),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Response:
    """申请自助重置（匿名闭环第一段）：限流 → 格式 → 资格 → 冷却 → 门禁 → 发信。

    分支与响应的对应关系（防枚举是这条路由的承重墙）：

    - CSRF 失败 → 400 回表单（与登录页同口径，枚举者过不了这关）；
    - 限流 → 429「请求太频繁」（任务拍板允许与统一文案不同：限流对资格命中与否
      **都**计数，它本身不泄露资格）；
    - 格式非法 → 统一文案 + 无账号信息的格式提示（任务拍板允许的差异）；
    - 资格未命中 → 统一文案 + 拒绝审计 ``password_reset_refused``（第二轮复核 L4
      收口：与 login_failed 同粒度，reason 固定枚举不区分未命中原因，完整邮箱
      绝不进审计）；
    - 其余所有"不发信"路径（冷却 / 通道未就绪 / base_url 缺失）→ **逐字节一致**
      的统一文案，且都陪跑一次同代价 PBKDF2 再返回（见 ``no_send``）——资格已
      命中、只是没发信，不属于"凭据尝试被拒"，不写拒绝审计；
    - 命中且发信 → 同一统一文案（发信路径本身就慢，"邮件到没到"是唯一可靠信号）。
    """
    cookie_token = request.cookies.get(deps.CSRF_COOKIE, "")
    if not (
        server_auth.verify_csrf_token(
            cookie_token, request.app.state.master_key, max_age_seconds=_CSRF_MAX_AGE
        )
        and server_auth.csrf_matches(csrf_token, cookie_token)
    ):
        return _forgot_form_page(
            request, error="表单已过期或校验失败，请重新提交", status=400
        )

    ip = deps.client_ip(request)
    normalized = users_dao.normalize_email(email)

    def no_send() -> Response:
        """所有"这个请求最终没发信"路径的统一收口：先陪跑一次同代价派生再渲染。

        陪跑 = ``auth.decoy_password_derivation``（登录 ``authenticate_password``
        "用户不存在"分支的手法）：资格未命中本身是纯读库（毫秒级就返回），不发
        这一次陪跑，攻击者拿自己知道资格的账号对比响应耗时（真发信路径至少多出
        令牌写入与 SMTP 往返）就能在等邮件之前预先筛掉不合格地址。烧掉同一段
        PBKDF2 之后，四条不发信路径耗时相近且明显"做了事"；命中且真发信的路径
        由 SMTP 主导，"邮件到没到"仍是唯一可靠信号。
        """
        server_auth.decoy_password_derivation()
        return _forgot_result_page(request)

    # 限流先于一切资格判定（维度：来源 IP + 目标邮箱）；格式非法的邮箱没有
    # 规范化值，只计 IP 维度。
    rate_keys = [("ip", ip)]
    if normalized:
        rate_keys.append(("email", normalized))
    if _rate_limited(conn, *rate_keys):
        return _forgot_result_page(request, throttled=True)

    if validate_email_address(email or ""):
        return _forgot_result_page(request, note=_FORMAT_NOTE)

    user = users_dao.get_by_email(conn, normalized)
    if not _self_reset_eligible(conn, user):
        # 不存在 / 停用 / 未绑邮箱 / 未核验 / 高权限：同一响应、同一耗时（见 no_send）。
        # 拒绝审计（第二轮复核 L4 收口，2026-12-20）：匿名凭据尝试被拒必须留痕——
        # 与 login_failed 同一粒度。detail 只有固定枚举 reason 与收件域名（完整邮箱
        # 是 PII，绝不进审计）；无资格目标可归属，user_id / object_id 留空，ip 列是
        # 唯一归属。reason 刻意**不区分**未命中原因：审计页不该比统一响应更能区分
        # "不存在 / 停用 / 未核验 / 高权限"。写入有界：能走到这里的请求已被上面的
        # 限流放行（同 IP 15 分钟至多 5 次），刷不成审计洪水。
        audit_dao.record(
            conn,
            action="password_reset_refused",
            object_type="user",
            detail={"reason": "no_eligible_target", "domain": email_domain(normalized)},
            ip=ip,
        )
        return no_send()

    # 重发冷却（复用 dao.tokens 的常量与 latest_for，与邮箱核验同一数值）：5 分钟内
    # 不重复发信。**响应仍是统一文案**——在这里提示"申请太频繁"等于告诉枚举者
    # "该邮箱命中资格"（D3 的 /me 页面在登录后、可以明说，匿名页不行）。
    latest = tokens_dao.latest_for(
        conn, user_id=user.id, purpose=tokens_dao.PURPOSE_PASSWORD_RESET
    )
    if latest is not None:
        created = parse_text(latest.created_at)
        if created is not None and (
            datetime.now().astimezone() - created
        ).total_seconds() < tokens_dao.RESEND_COOLDOWN_SECONDS:
            return no_send()

    # 通道门禁：未配置/未启用不建令牌也不发信（与 routes_home._mail_channel_ready
    # 同一结构口径：行存在 + enabled + host，不解密密码——建一条永远发不出邮件的
    # 令牌只会留下点不开的链接）。运维在运行日志能看到通道未配置告警（任务拍板）。
    smtp_row = system_smtp_dao.get(conn)
    if not (smtp_row and smtp_row.enabled and smtp_row.host):
        _logger.warning(
            "密码重置邮件未发送：系统邮件通道未配置或未启用（收件域名 %s）",
            email_domain(normalized) or "unknown",
        )
        return no_send()

    # 签发令牌（替换旧链接由 create 在同一事务完成：冷却过后再申请，旧邮件里的
    # 链接即失效）。明文只进邮件，库里只存 HMAC 哈希（dao.tokens 的硬边界）。
    plaintext = pysecrets.token_urlsafe(32)
    tokens_dao.create(
        conn,
        user_id=user.id,
        email_snapshot=normalized,
        purpose=tokens_dao.PURPOSE_PASSWORD_RESET,
        token_hash=tokens_dao.token_digest(plaintext, request.app.state.master_key),
        ttl_minutes=_RESET_TOKEN_TTL_MINUTES,
        ip=ip,
    )

    # 链接 = valid_base_url（IIMS_BASE_URL 校验）+ context_path（缺前缀补一次且
    # 只补一次）+ 站内路径；base_url 缺失/非法时 absolute_site_link 返回空串 →
    # 拒发整封邮件（主人拍板：发一条点不开的相对链接比不发更糟）。令牌已入库
    # （冷却已生效），运维修好部署地址后重新申请即可。
    link = absolute_site_link(
        f"/reset-password?token={quote(plaintext, safe='')}",
        context_path=request.app.state.context_path,
    )
    sent = False
    if link:
        outcome = send_system_mail(
            "[IIMS] 密码重置",
            "有请求正在为 IIMS 账号（用户名：" + user.username + "）重置密码。\n\n"
            "请在 15 分钟内点击下面的链接设置新密码（链接只能使用一次）：\n"
            + link
            + "\n\n仅打开链接不会重置密码，需要在打开的页面里提交新密码。\n"
            "如果这不是你本人的操作，请忽略本邮件，密码不会发生变化。",
            [normalized],
            purpose="password_reset",
            conn=conn,
        )
        sent = outcome.sent
        if not outcome.sent:
            # 归类原因只进运行日志（send_system_mail 已记）；申请者侧仍看统一文案，
            # 否则"SMTP 坏了"会变成一条资格 oracle。
            _logger.warning(
                "密码重置邮件发送失败（收件域名 %s）", email_domain(normalized) or "unknown"
            )
    else:
        _logger.warning(
            "密码重置邮件未发送：IIMS_BASE_URL 未配置或非法（收件域名 %s）",
            email_domain(normalized) or "unknown",
        )

    # 审计（资格命中且令牌已建才写）：申请者是匿名访客，``ip`` 列是唯一归属信息；
    # detail 只记目标账号 user_id、收件域名与是否发出——完整邮箱是 PII、令牌明文
    # 与哈希是凭据材料，都绝不进（test_server_audit_secrets 的全表扫描盯着；记
    # 域名是拍板允许的排障最低限度："发往哪个域的邮件没到"）。
    audit_dao.record(
        conn,
        action="password_reset_requested",
        object_type="user",
        object_id=user.id,
        detail={
            "user_id": user.id,
            "domain": email_domain(normalized),
            "sent": sent,
        },
        ip=ip,
    )
    return _forgot_result_page(request)


# ---------- 重置密码（邮件链接消费端） ----------


def _reset_form_page(
    request: Request, conn: sqlite3.Connection, *, token: str, error: str, status: int = 200
) -> Response:
    """设置新密码表单页（登录前 CSRF 双提交；令牌在隐藏域里随表单走）。"""
    form_token, rotate = _login_csrf_token(request)
    response = render(
        request,
        "reset_password.html",
        state="form",
        token=token,
        error=error,
        csrf_token=form_token,
        policy_hint=_policy_hint(conn),
    )
    response.status_code = status
    if rotate:
        _set_csrf_cookie(response, request, form_token)
    return _no_store(response)


def _reset_result_page(
    request: Request, *, state: str, status: int = 200
) -> Response:
    """结果页（``success`` / ``failure``）：无表单、无敏感值，只带结果文案。

    失败页对"无效 / 过期 / 已用 / 被替换 / 账号不可用"**共用同一句**（任务拍板
    「链接无效或已过期，请重新申请」），不区分原因细节。限流满格同样渲染这张
    失败页（状态码 429）——若把"被限流"与"令牌无效"在响应上区分开，等于告诉
    持有有效链接的攻击者"再多试几次就通了"。"""
    response = render(
        request, "reset_password.html", state=state, token="", error=""
    )
    response.status_code = status
    return _no_store(response)


@router.get("/reset-password")
def reset_password_form(
    request: Request,
    token: str = "",
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Response:
    """展示设置新密码表单。**GET 查库但不消耗令牌**（任务拍板）：链接可以重复打开、
    反复对照密码策略，只有提交才消费。

    与 D3 ``/email/verify`` 的"GET 不查库"**刻意不同**：核验页只是一颗"确认"按钮，
    存在性由 POST 的原子消费回答；这里的表单必须先回答"链接可不可用"，否则用户
    对着一张死表单填两遍密码。枚举面靠两层压平：令牌明文是 256 位随机（逐个试探
    不可行），失败页对一切不可用原因共用同一文案（不泄露原因细节）。
    停用账号同样走到统一失败页（``_reset_target`` 复核，不暴露账号状态）。
    """
    row = _usable_reset_row(conn, request.app.state.master_key, token)
    if row is None or _reset_target(conn, row) is None:
        return _reset_result_page(request, state="failure")
    return _reset_form_page(request, conn, token=token, error="")


@router.post("/reset-password")
def reset_password_submit(
    request: Request,
    token: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
    csrf_token: str = Form(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Response:
    """消费令牌并完成密码重置（匿名闭环第二段）。

    落库顺序 = **单事务**里原子消费令牌 → 改密 → 吊销全部会话与 API Token
    （``db.transaction`` 不可嵌套，三个 ``_in_tx`` 版本在同一外层事务里组合；
    中途失败整体回滚，不会出现"令牌烧了密码没改"）。MFA 因子 / 恢复码 /
    credential_version / email_verified_at 都不在写入列里——自助重置不动它们
    （任务拍板；也**不照抄** ``/me`` 改密只吊销会话的做法，这里连 API Token
    一起吊销：凭据材料已经随"密码可能泄露"一起存疑）。

    改密通知邮件在**事务外**发（best-effort）：正文不含链接也不含密码；发送失败
    只进运行日志（send_system_mail 已记归类原因），绝不影响已落库的重置结果——
    密码已经改了，通知是锦上添花。

    **提交失败也计入限流**（审查 D，2026-12-20）：令牌无效、资格不符、表单校验
    失败、并发抢消费——每个失败路径都往 ``("reset_ip", ip)`` 与
    ``("reset_token", 令牌哈希)`` 两维记账（``_rate_touch``），满格（同一窗口
    ``_RESET_RATE_LIMIT`` 次）后一律给统一失败页（429），不再区分令牌是否有效。
    没有这一层，"仅提交才消费"的 GET 宽容就成了对同一令牌无成本暴力试策略的通道。
    成功路径不记账；CSRF 失败不记账（表单重试路径，不是凭据尝试）。

    **失败审计**（审查 I）：令牌消费层面的失败（无效 / 资格不符 / 并发抢消费）
    写 ``password_reset_failed`` 审计（detail 固定键 ``reason``，取固定枚举串，
    绝不含令牌/邮箱/异常原文；匿名访客的 ``ip`` 列是唯一归属）——与登录失败
    ``login_failed`` 同一粒度：匿名凭据尝试被拒必须留痕，运维才能回答"有没有人
    在试重置链接"。表单校验失败（两次不一致 / 策略不符 / 与当前密码相同）**不写**
    审计：提交者此刻已持有效令牌（凭据门槛已过），失败是填写问题而非安全事件，
    写了只会稀释审计页的信号；滥用面由上面的限流账本兜住。
    """
    ip = deps.client_ip(request)
    # 限流键（审查 D）：IP + 令牌哈希两维。空令牌没有哈希，只记 IP 维。
    # （token_digest 对空串抛 ValueError，必须先判空。）
    if token:
        token_hash = tokens_dao.token_digest(token, request.app.state.master_key)
        fail_keys = [("reset_ip", ip), ("reset_token", token_hash)]
    else:
        token_hash = ""
        fail_keys = [("reset_ip", ip)]

    cookie_token = request.cookies.get(deps.CSRF_COOKIE, "")
    csrf_ok = server_auth.verify_csrf_token(
        cookie_token, request.app.state.master_key, max_age_seconds=_CSRF_MAX_AGE
    ) and server_auth.csrf_matches(csrf_token, cookie_token)
    row = _usable_reset_row(conn, request.app.state.master_key, token)
    if not csrf_ok:
        # 表单过期/被改：令牌仍可用就回表单重试（隐藏域里令牌不损失，D3 同款）；
        # 没有可用令牌就给统一失败页（不向无 CSRF 的探针泄露"令牌是否有效"）。
        # 刻意**不记账**：这是表单重试路径，不是凭据尝试。
        if row is not None and _reset_target(conn, row) is not None:
            return _reset_form_page(
                request,
                conn,
                token=token,
                error="表单已过期或校验失败，请重新提交",
                status=400,
            )
        return _reset_result_page(request, state="failure")

    if _rate_blocked(conn, *fail_keys):
        # 满格（审查 D）：统一失败页 + 429。不查令牌、不渲染表单——限流闸门
        # 不能被"提交合法表单"绕过，也不能泄露令牌当前是否有效。
        return _reset_result_page(request, state="failure", status=429)

    if row is None:
        _rate_touch(conn, *fail_keys)
        _audit_reset_failed(conn, request, reason="token_invalid")
        return _reset_result_page(request, state="failure")
    user = _reset_target(conn, row)
    if user is None:
        # 停用 / 换绑邮箱（快照对不上）/ 提权 / 核验被清：统一失败页（任务拍板：
        # 停用账号在 GET 与 POST 都按统一失败处理，避免暴露账号状态）。
        _rate_touch(conn, *fail_keys)
        _audit_reset_failed(
            conn, request, reason="target_unavailable", object_id=row.user_id
        )
        return _reset_result_page(request, state="failure")

    # ---- 表单校验（失败回表单页，**不消耗令牌**：用户可以改完再提交一次）----
    # 每个失败路径都计入限流（审查 D）：策略试错也是对令牌的暴力尝试。
    if new_password != confirm_password:
        _rate_touch(conn, *fail_keys)
        return _reset_form_page(
            request, conn, token=token, error="两次输入的新密码不一致"
        )
    try:
        same_as_current = core_auth.verify_password_record(new_password or "", user.password)
    except ValueError:
        same_as_current = False
    if same_as_current:
        # "不能与当前密码相同"：拿新密码对旧密码记录做一次校验（任务拍板用
        # verify_password_record 实现，不另存"旧密码"或历史表）。
        _rate_touch(conn, *fail_keys)
        return _reset_form_page(
            request, conn, token=token, error="新密码不能与当前密码相同"
        )
    try:
        record = server_auth.make_password_record(
            new_password,
            min_length=settings_dao.get_int(conn, "password_min_length"),
            require_letter_digit=settings_dao.get_bool(conn, "password_require_letter_digit"),
        )
    except server_auth.PasswordPolicyError as exc:
        _rate_touch(conn, *fail_keys)
        return _reset_form_page(request, conn, token=token, error=str(exc))

    # ---- 单事务：消费令牌 + 改密 + 吊销 ----
    # 失败安全顺序与 /me 改密同一取舍：先消费再改密再吊销，中途失败整体回滚；
    # 唯一的"部分成功"形态是"全没发生"（失败方向安全）。
    try:
        with db.transaction(conn):
            consumed = tokens_dao.consume_in_tx(conn, row.token_hash)
            if consumed is None:
                # 并发双击 / 重放：另一请求已经消费了同一个令牌。
                raise _TokenRaceError()
            users_dao.set_password_in_tx(conn, user.id, record, must_change_password=False)
            sessions_dao.revoke_all_in_tx(conn, user.id)
            api_tokens.revoke_all_in_tx(conn, user.id)
    except _TokenRaceError:
        # 并发抢消费也是提交失败（审查 D）：记账 + 审计后给统一失败页。
        _rate_touch(conn, *fail_keys)
        _audit_reset_failed(
            conn, request, reason="token_race", object_id=row.user_id
        )
        return _reset_result_page(request, state="failure")

    # ---- 改密通知邮件（事务外，best-effort；失败不影响重置结果）----
    send_system_mail(
        "[IIMS] 密码重置成功通知",
        "你的 IIMS 账号（用户名：" + user.username + "）的密码刚刚通过「忘记密码」"
        "邮件链接完成重置。\n\n如果不是你本人的操作，请立即联系系统管理员。",
        [user.email],
        purpose="password_changed",
        conn=conn,
    )

    # 审计：成功才写；detail 只记目标账号 user_id（令牌明文/哈希与新旧密码绝不进）。
    audit_dao.record(
        conn,
        action="password_reset_completed",
        object_type="user",
        object_id=user.id,
        detail={"user_id": user.id},
        ip=deps.client_ip(request),
    )
    return _reset_result_page(request, state="success")
