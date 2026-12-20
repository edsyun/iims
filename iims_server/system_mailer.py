# iims_server/system_mailer.py
"""系统级 SMTP 发信服务（密码重置 / 邮箱核验邮件的发送通道，迁移 0049 的 D2 部分）。

与项目级通知（``email_notify``）的三点不同，写代码前先记住：

1. **单次短超时**：密码重置请求在等回复，绝不能像告警邮件那样重试 3 次、每次间隔
   5 分钟（3×300s 会把一次"忘记密码"卡死 15 分钟）。连接超时 30s（与项目级同值）
   或更短，失败直接返回结果对象，由调用方决定怎么呈现。
2. **配置来源是系统级单行**（``dao.system_smtp``，AAD 绑 ``system:smtp``），
   不走"项目 slug → project.smtp_*"那条路——密码重置发生在"还没登录"的时刻，
   走不通"先选项目再取配置"的路径。
3. **enabled=False 或配置缺失是正常态**：返回明确的「未配置/未启用」结果，
   **不发信**——调用方（D4 的链接 helper、页面测试按钮）按自己的场景提示。

秘密边界：SMTP 密码解密后**只在内存里用一次**，绝不进日志、审计或返回值；
日志只记 host/port/收件人个数与错误归类，异常原文只进运行日志（不属于审计）。
收件人地址本身是运维排障的合理信息，但**发信日志只记个数或域名**、不逐个记录
地址（日志文件的读者面比审计页宽，PII 面收敛一处是一处；需要逐个地址定位时
看收件人拒绝的 SMTP 归类文案即可）。
"""

from __future__ import annotations

import logging
import smtplib  # noqa: F401 —— 测试 monkeypatch `system_mailer.smtplib.SMTP(_SSL)`，模块属性必须保留
import sqlite3
import ssl
from dataclasses import dataclass
from email.mime.text import MIMEText
from urllib.parse import urlsplit

from . import run_notice, secretstore
from .dao import system_smtp as system_smtp_dao
from .smtp_settings import classify_smtp_error, smtp_connection_plan

__all__ = [
    "SYSTEM_SMTP_TIMEOUT_SECONDS",
    "SystemMailResult",
    "load_system_smtp",
    "send_system_mail",
    "valid_base_url",
    "absolute_site_link",
]

_logger = logging.getLogger(__name__)

#: 建连 + 发送的总超时（秒）。密码重置是**用户在前台等**的交互（与告警重试不同），
#: 刻意取项目级的 30s 下限——再长一次"忘记密码"的 POST 就会顶着浏览器超时走。
SYSTEM_SMTP_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class SystemMailResult:
    """一次系统邮件发送尝试的结果。

    ``error_code`` 是**归类码**（稳定字符串，页面与日志都只出现这个，不出异常原文）；
    ``message`` 是面向用户的中文归类文案；两者都**绝不包含**密码、令牌或异常 str。
    """

    sent: bool
    error_code: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        """发送成功与否（与 ``EmailNotifyOutcome.sent`` 同名的布尔语义）。"""
        return self.sent


# ---------- 结果码（稳定字符串：页面 / 日志 / 将来的监控都按码说话） ----------

_CODE_SENT = "sent"
#: 未配置（system_smtp 行不存在）或 enabled=False：**正常态**，不算错误。
_CODE_DISABLED = "disabled"
#: 配置存在但字段不满足发信前提（如缺 host / 缺密码但服务器要求认证）。
_CODE_INCOMPLETE = "incomplete"
#: 密文解不开（换过密钥 / 被篡改 / AAD 对不上）。
_CODE_DECRYPT = "decrypt"
#: 其余一律落到 smtp_settings.classify_smtp_error 的中文归类。
_CODE_SEND = "send"

#: 未配置 / 未启用的固定中文文案（结果对象与页面共用，别处不许再拼一遍）。
REASON_NOT_CONFIGURED = "系统邮件通道未配置，请先在系统设置中配置 SMTP"
REASON_NOT_ENABLED = "系统邮件通道未启用"


def load_system_smtp(
    conn: sqlite3.Connection, *, master_key: bytes | None = None
) -> tuple[system_smtp_dao.SystemSmtp | None, str, str]:
    """读系统 SMTP 配置并解密密码，返回 ``(配置行, 密码明文, 不可用原因)``。

    - 行不存在 → ``(None, "", REASON_NOT_CONFIGURED)``；
    - 行存在但 ``enabled=False`` → ``(行, "", REASON_NOT_ENABLED)``；
    - 密钥不可读或密文解不开 → ``(行, "", "密文无法解密…")``（配置页据此提示重存）。

    供配置页展示「已设置/未设置」与发送路径共用：**密码明文只在这里被解出一次**，
    调用方用完即弃，绝不落日志/审计/模板上下文。
    """
    row = system_smtp_dao.get(conn)
    if row is None:
        return None, "", REASON_NOT_CONFIGURED
    if not row.enabled:
        return row, "", REASON_NOT_ENABLED
    if not row.host:
        # enabled=True 却没 host：配置不完整，同样按未就绪处理（不发信）
        return row, "", "系统邮件通道配置不完整（缺少 SMTP 服务器地址）"
    key = master_key if master_key is not None else secretstore.load_master_key()
    if key is None:
        return row, "", "密钥不可读（IIMS_SECRET_KEY_PATH），无法解密 SMTP 密码"
    try:
        password = system_smtp_dao.decrypt_password(row.password_enc, key)
    except Exception:  # noqa: BLE001 —— 解密失败按"配置坏掉"降级，绝不把异常带出去
        _logger.warning("系统 SMTP 密码密文解不开（重新保存一次即可）")
        return row, "", "SMTP 密码密文无法解密（请重新保存一次）"
    return row, password, ""


def _domain(addr: str) -> str:
    """收件人地址 → 域名（日志口径：只记域名或个数，不逐个记录地址，见模块 docstring）。"""
    return (urlsplit(f"//{addr.rsplit('@', 1)[-1]}").hostname or "").lower()


def send_system_mail(
    subject: str,
    body: str,
    recipients: list[str],
    *,
    purpose: str,
    conn: sqlite3.Connection,
) -> SystemMailResult:
    """用系统级 SMTP 配置发一封**纯文本**邮件（单次短超时、不重试）。

    Args:
        subject: 邮件主题（页面会展示的内容原样进入邮件头）。
        body: 纯文本正文（D4 的完整链接 helper 在此之上组装）。
        recipients: 收件人列表（调用方先经 ``smtp_settings.normalize_recipients``
            规范化——本函数不再去重，保证"传几个发几个"的直觉语义）。
        purpose: 用途标记（如 ``"test"`` / ``"password_reset"``），**只进日志**，
            让运维能区分"这封系统邮件是谁发的"，不参与收件人或主题的组装。
        conn: 数据库连接（读 system_smtp 单行配置）。

    Returns:
        SystemMailResult：成功或归类失败。**绝不抛异常**——调用方（Web 路由）直接
        把 ``message`` 渲染出来；异常原文只进运行日志（不属于审计，详见路由注释）。
    """
    row, password, reason = load_system_smtp(conn)
    if row is None or reason:
        # reason 非空 = 未配置 / 未启用 / 配置不完整 / 密文解不开：一律不发信。
        # 前两种是正常态（disabled），后两种才算配置缺陷（incomplete）。
        code = (
            _CODE_DISABLED
            if reason in (REASON_NOT_CONFIGURED, REASON_NOT_ENABLED)
            else _CODE_INCOMPLETE
        )
        _logger.info("系统邮件未发出（purpose=%s）：%s", purpose, reason)
        return SystemMailResult(sent=False, error_code=code, message=reason)

    # 收件人规范化职责在调用方；这里只挡"空列表"这个结构性错误（没地址可发）。
    if not recipients:
        return SystemMailResult(
            sent=False, error_code=_CODE_INCOMPLETE, message="收件人列表为空"
        )

    # 发件人 fail-closed（审查 B，2026-12-20）：from_addr 缺失**绝不回退**到收件人或
    # SMTP user 当发件人（项目级 email_notify 的"空 = 用 user"回退语义**不适用**于
    # 系统通道——用"申请者自己填的收件人"发信等于伪造发件人，用 SMTP user 发信则把
    # 认证身份暴露成发件身份）。直接拒发，按配置缺陷归类，页面提示重存配置。
    if not row.from_addr:
        return SystemMailResult(
            sent=False,
            error_code=_CODE_INCOMPLETE,
            message="发件人地址未配置，请在系统设置中补全后重新保存",
        )

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = row.from_addr
    msg["To"] = ", ".join(recipients)

    domains = sorted({_domain(addr) for addr in recipients})
    try:
        # 连接方式与项目级同一份口径（smtp_connection_plan：465+TLS → SMTP_SSL、
        # 其他 starttls、否则明文）；单次发送、不重试、短超时。
        conn_cls, use_starttls, implicit_tls = smtp_connection_plan(row.port, row.use_tls)
        # 证书校验（审查 N1，2026-12-20）：两条加密路径都必须显式传
        # ``ssl.create_default_context()``（系统信任库 + 主机名匹配）。smtplib 的
        # 默认 context 是 ``ssl._create_stdlib_context()``——CERT_NONE 且
        # check_hostname=False，等于接受任意证书：链路虽加密，中间人却可以出示
        # 自己的证书接管会话，截获 SMTP 凭据与含重置令牌的正文。**不提供跳过
        # 校验的开关**：自签名证书的部署要么换受信 CA 签发、要么把证书导入系统
        # 信任库（见 docs/dev/server-ops.md「SMTP 服务器证书校验」），不由代码放宽。
        tls_context = ssl.create_default_context()
        # 构造器参数：仅隐式 TLS（465）把 context 交给 SMTP_SSL——TLS 在构造器里
        # 完成；明文 SMTP 的构造器不收 context，升级动作在 starttls() 里传。
        ctor_kwargs: dict = {"timeout": SYSTEM_SMTP_TIMEOUT_SECONDS}
        if implicit_tls:
            ctor_kwargs["context"] = tls_context
        server = conn_cls(row.host, row.port, **ctor_kwargs)
        try:
            # STARTTLS 必须**先协商、后认证、再发信**（审查 A，2026-12-20）：在明文
            # 连接上先 login/sendmail 会把凭据与信件内容暴露给中间人；协商失败时异常
            # 直接穿出，绝不降级明文继续发（下面的 except 按归类返回，不会走到
            # login/sendmail）。协商失败的归类见 classify_smtp_error 的 TLS 分支。
            if use_starttls:
                server.starttls(context=tls_context)
            if row.user and password:
                server.login(row.user, password)
            elif row.user:
                # 配了用户名但密码为空：按免认证中继处理（不尝试 AUTH），记一条提示
                # 避免运维以为认证配置生效了（审查 B：日志不误报认证失败）。
                _logger.info("系统 SMTP 未配置密码，按免认证中继发送（不尝试 AUTH）")
            server.sendmail(row.from_addr, recipients, msg.as_string())
        finally:
            try:
                server.quit()
            except Exception:  # noqa: BLE001 —— 清理失败不影响结果判定
                pass
    except Exception as exc:  # noqa: BLE001 —— 发送失败折成结果对象，绝不外抛
        _logger.warning(
            "系统邮件发送失败（purpose=%s，host=%s:%s，收件人 %d 个 / 域名 %s）：%s",
            purpose, row.host, row.port, len(recipients), ",".join(domains),
            type(exc).__name__,
        )
        return SystemMailResult(
            sent=False, error_code=_CODE_SEND, message=classify_smtp_error(exc)
        )

    _logger.info(
        "系统邮件已发送（purpose=%s，host=%s:%s，收件人 %d 个 / 域名 %s）",
        purpose, row.host, row.port, len(recipients), ",".join(domains),
    )
    return SystemMailResult(
        sent=True, error_code=_CODE_SENT, message=f"邮件已发送到 {len(recipients)} 个收件人"
    )


#: ``valid_base_url`` 的探针路径：借 ``run_notice.absolute_link`` 的完整校验语义
#: （scheme 必须 http/https、禁 userinfo、主机名字符白名单、禁空白与 ``?#\<>``），
#: 校验通过后把探针尾巴剥掉就是规范化 base——**不复制**校验规则本身，避免两处漂移。
_BASE_URL_PROBE = "/healthz"


def valid_base_url(base_url: str | None = None) -> str:
    """校验部署级 ``IIMS_BASE_URL``：合法返回**去尾斜杠**的地址，缺失或非法返回 ``""``。

    口径（主人拍板，2026-12-19）：邮件里的链接生成**必须**用 ``IIMS_BASE_URL``，
    缺失或非法时**拒绝发信**——发出去一条点不开的相对链接比不发更糟。
    D2 范围只有本 helper（配置项校验）；D4 的完整链接 helper 在此之上组装正文
    （``valid_base_url()`` 为空 ⇒ 整封邮件不发，返回「部署地址未配置」的结果）。

    ``base_url`` 传 ``None`` 时读环境变量 ``IIMS_BASE_URL``（与 ``run_notice``
    同一来源），便于测试 monkeypatch。
    """
    probe = run_notice.absolute_link(_BASE_URL_PROBE, base_url)
    if not probe:
        return ""
    return probe[: -len(_BASE_URL_PROBE)]


def absolute_site_link(
    path: str, *, context_path: str = "", base_url: str | None = None
) -> str:
    """把**站内绝对路径**拼成邮件正文里可点的部署级链接（D3 邮箱核验首用，D4 复用）。

    返回 ``""`` = ``IIMS_BASE_URL`` 缺失或非法（:func:`valid_base_url` 的判定）——
    调用方据此**拒发整封邮件**（主人拍板：发一条点不开的相对链接比不发更糟），
    并把请求照常保存（令牌已入库、冷却已生效），运维修好部署地址后重新发起即可。

    ``context_path`` 的拼接规则（与通知链接 ``run_notice.absolute_link`` 的部署约定
    对齐）：``IIMS_BASE_URL`` 的配置口径是"子路径部署时**包含**前缀"（``server-ops.md``
    / 用户手册的环境变量表、2026-12-07 飞书设计稿"原样保留一次"）。但运维漏填前缀时
    整条链接会 404，所以这里以 ``endswith`` 判定**补一次且只补一次**：base 已以前缀
    结尾就原样保留（不产生 ``/iims/iims`` 双前缀），没带才补上。

    Args:
        path: 站内绝对路径（含查询串；令牌明文等参数由调用方先做 URL 编码）。
        context_path: 部署前缀（``request.app.state.context_path``；可空）。
        base_url: 传 ``None`` 时读环境变量 ``IIMS_BASE_URL``（与 :func:`valid_base_url`
            同一来源，便于测试 monkeypatch）。
    """
    base = valid_base_url(base_url)
    if not base:
        return ""
    prefix = (context_path or "").strip("/")
    if prefix and not base.rstrip("/").endswith("/" + prefix):
        base = base.rstrip("/") + "/" + prefix
    return f"{base}{path}"
