# iims_server/smtp_settings.py
"""SMTP 邮件通知配置的纯函数工具（无 DB、无网络依赖）。

页面保存路由、CLI 与装载端（``email_notify.load_smtp_config``）共用同一份实现，
避免收件人解析、表单校验与异常归类在不同调用点漂移。

三个函数都是**纯函数**：相同输入永远相同输出，不读全局状态，便于单测。
"""

from __future__ import annotations

import re
import smtplib
import socket
import ssl

__all__ = [
    "normalize_recipients",
    "validate_recipients",
    "validate_smtp_form",
    "classify_smtp_error",
]

#: 收件人分隔符：英文逗号、中文逗号、英文分号、中文分号（U+FF1B）、换行
_RECIPIENT_SPLIT = re.compile("[,，;；\n]+")

#: 不允许出现在 host / user / from / 收件人地址里的字符：CR、LF 与控制字符（U+0000–U+001F、U+007F）
_CRLF_CONTROL = re.compile(r"[\r\n\x00-\x1f\x7f]")

#: host 不允许出现的字符：空白、``/``、``@``
_HOST_FORBIDDEN = re.compile(r"[\s/@]")

#: 邮箱基础校验：local@domain，两段都不为空，不含空白与 CRLF
_EMAIL_BASIC = re.compile(r"^[^\s@]+@[^\s@]+$")

#: 协议前缀检测（smtp:// / mail:// 等）
_PROTOCOL_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


def normalize_recipients(raw: str) -> list[str]:
    """把用户输入的收件人字符串规范化为去重保序的邮箱列表。

    支持的分隔符：英文逗号 ``,``、中文逗号 ``，``、英文分号 ``;``、中文分号 ``；``、换行。
    每个地址去首尾空白；空串跳过；重复地址只保留首次出现。

    >>> normalize_recipients("a@x.com，b@y.com; c@x.com")
    ['a@x.com', 'b@y.com', 'c@x.com']
    >>> normalize_recipients("a@x.com, a@x.com, b@y.com")
    ['a@x.com', 'b@y.com']
    >>> normalize_recipients("")
    []
    """
    seen: set[str] = set()
    result: list[str] = []
    for part in _RECIPIENT_SPLIT.split(raw):
        addr = part.strip()
        if addr and addr not in seen:
            seen.add(addr)
            result.append(addr)
    return result


def validate_recipients(raw: str) -> str:
    """校验收件人字符串，返回中文错误或空串（空串 = 通过）。

    校验规则（保存路径与测试路径共用同一实现，避免口径漂移）：
    - 空串允许（语义 = 暂停通知 / 不覆盖）
    - 最多 50 个地址
    - 每个地址 ≤ 254 字符
    - 每个地址不含 CR / LF / 控制字符
    - 每个地址符合基础邮箱格式（local@domain）

    >>> validate_recipients("")
    ''
    >>> validate_recipients("a@x.com, b@y.com")
    ''
    >>> validate_recipients("not-an-email")
    '第 1 个收件人不是合法邮箱：not-an-email'
    >>> validate_recipients("a@x.com\\rb@y.com")
    '第 2 个收件人包含非法字符（换行或控制字符）'
    """
    if not raw or not raw.strip():
        return ""
    addrs = normalize_recipients(raw)
    if not addrs:
        return ""
    if len(addrs) > 50:
        return f"收件人最多 50 个（当前 {len(addrs)} 个）"
    for i, addr in enumerate(addrs, 1):
        if len(addr) > 254:
            return f"第 {i} 个收件人地址过长（最多 254 字符）"
        if _CRLF_CONTROL.search(addr):
            return f"第 {i} 个收件人包含非法字符（换行或控制字符）"
        if not _EMAIL_BASIC.match(addr):
            return f"第 {i} 个收件人不是合法邮箱：{addr}"
    return ""


def validate_smtp_form(values: dict) -> dict[str, str]:
    """校验 SMTP 配置表单字段，返回 ``{字段名: 中文错误}``；空 dict 表示通过。

    ``values`` 的键（全部可选，缺失视为空串）：

    - ``host``：SMTP 服务器，必填（清空分支由调用方提前拦截，不进本函数）
    - ``port``：端口，必填，整数 1–65535
    - ``user``：用户名，必填
    - ``password``：密码，可空；**不 strip**（空白可以是合法密码字符）
    - ``from_addr``：发件人，可空（空 = 使用 user）
    - ``recipients``：收件人原始字符串，可空（空 = 暂停通知，允许保存）
    - ``clear_smtp``：清空标志，调用方提前处理，本函数不校验

    返回的键名与表单 ``name`` 属性一一对应，方便前端定位到出错字段。
    """
    errors: dict[str, str] = {}

    host = (values.get("host") or "").strip()
    if not host:
        errors["host"] = "SMTP 服务器不能为空"
    elif len(host) > 255:
        errors["host"] = "SMTP 服务器地址过长（最多 255 字符）"
    elif _PROTOCOL_PREFIX.match(host):
        errors["host"] = "只填服务器主机名或 IP，不要带 smtp:// 等协议前缀"
    elif _HOST_FORBIDDEN.search(host):
        errors["host"] = "服务器地址不能包含空白、/ 或 @"

    port_raw = values.get("port", "")
    if isinstance(port_raw, str):
        port_raw = port_raw.strip()
    if not port_raw:
        errors["port"] = "端口不能为空"
    else:
        try:
            port_val = int(port_raw)
            if port_val < 1 or port_val > 65535:
                errors["port"] = "端口必须是 1–65535 的整数"
        except (ValueError, TypeError):
            errors["port"] = "端口必须是 1–65535 的整数"

    user = (values.get("user") or "").strip()
    if not user:
        errors["user"] = "用户名不能为空"
    elif len(user) > 255:
        errors["user"] = "用户名过长（最多 255 字符）"
    elif _CRLF_CONTROL.search(user):
        errors["user"] = "用户名不能包含换行或控制字符"

    # 密码**不 strip**：空白可以是合法密码字符
    password = values.get("password") or ""
    if len(password) > 256:
        errors["password"] = "密码过长（最多 256 字符）"

    from_addr_raw = values.get("from_addr") or ""
    from_addr = from_addr_raw.strip()
    if from_addr_raw and from_addr != from_addr_raw:
        # 首尾有空白：strip 后保存的是干净值，但原始输入含空白不算非法（前端可能补了空格）
        pass
    if from_addr:
        if len(from_addr) > 254:
            errors["from_addr"] = "发件人地址过长（最多 254 字符）"
        elif _CRLF_CONTROL.search(from_addr_raw):
            errors["from_addr"] = "发件人地址不能包含换行或控制字符"
        elif not _EMAIL_BASIC.match(from_addr):
            errors["from_addr"] = "发件人必须是邮箱地址（如 alerts@example.com）"

    recipients_raw = values.get("recipients") or ""
    recipients_error = validate_recipients(recipients_raw)
    if recipients_error:
        errors["recipients"] = recipients_error

    return errors


def classify_smtp_error(exc: Exception) -> str:
    """把 SMTP 发送异常归类为面向用户的中文原因。

    映射口径（与设计稿 §8.4 第 3 条一致）：

    - ``SMTPAuthenticationError`` → 认证失败
    - ``ssl.SSLError`` / ``ssl.SSLCertVerificationError`` → TLS 证书校验失败
    - ``ConnectionRefusedError`` / ``socket.gaierror`` / ``TimeoutError`` / ``socket.timeout`` → 连接失败
    - ``SMTPRecipientsRefused`` → 收件人拒绝
    - ``SMTPSenderRefused`` → 发件人拒绝
    - 其它 → ``发送失败：<异常类型名>``（保留类型名便于运维排查新问题）

    **绝不**把原始异常消息拼进返回值——Python 异常文本可能包含服务器地址、
    用户名等敏感信息，归类后只给中文文案。
    """
    # 认证失败（4xx/5xx SMTP AUTH）
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return "认证失败（请检查用户名 / 密码或授权码）"

    # SMTP 协议层（必须在 OSError 之前检查：SMTPException 是 OSError 的子类）
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "收件人拒绝（服务器不接受该收件人地址）"
    if isinstance(exc, smtplib.SMTPSenderRefused):
        return "发件人拒绝（服务器不接受该发件人地址）"

    # TLS / SSL 证书
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "TLS 证书校验失败（自签证书请换用受信证书）"
    if isinstance(exc, ssl.SSLError):
        return "TLS 连接失败（请检查加密方式与端口是否匹配）"

    # 连接层
    if isinstance(exc, ConnectionRefusedError):
        return "连接失败（服务器拒绝连接，请检查地址与端口）"
    if isinstance(exc, socket.gaierror):
        return "连接失败（无法解析服务器地址，请检查主机名）"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "连接失败（连接超时，请检查网络与防火墙）"
    if isinstance(exc, OSError):
        # 其它 socket / 网络层错误（如 connection reset）归入连接失败
        return "连接失败（网络错误，请检查服务器可达性）"

    # 兜底：保留异常类型名（不含消息体，避免泄露敏感信息）
    return f"发送失败：{type(exc).__name__}"
