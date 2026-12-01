# iims_server/totp.py
"""TOTP（RFC 6238）封装：**全仓唯一的验证码算法入口**。

为什么不自研：TOTP 看起来只有"HMAC + 取模 + 截断"三步，但窗口判定、常量时间比较、
前导零补位、base32 填充四件事每一件都能写出"大多数时候对"的实现，而错误只在
个别验证码上暴露。用经过维护的标准实现（``pyotp``）比自己写 30 行更安全，也更好审计。

参数是**产品参数，不是合规结论**（PRD §4.1）：6 位、30 秒周期、允许前后各一个时间步。
三者写死在本模块，**不提供按项目/按用户放宽的入口**——"放宽窗口"是最常见的
"临时兼容一下"式削弱，PRD §3 明确不可配。

三条硬边界：

1. **种子与验证码绝不进日志/审计/异常文案**。本模块不 import logging，也不把
   入参拼进异常消息；
2. **验证返回命中的时间步**（而不是 bool）：调用方要用它做原子防重放
   （``last_used_step``）。返回 bool 会迫使调用方自己再算一遍步号，两处算法必然漂移；
3. **二维码由本服务生成**（``segno``，纯 Python，SVG data URI），不调用任何外部
   二维码服务——那会把 otpauth URI（含种子）发给第三方。
"""

from __future__ import annotations

import base64
import os
import re
from datetime import datetime

import pyotp
import segno

__all__ = [
    "DIGITS",
    "INTERVAL_SECONDS",
    "VALID_WINDOW",
    "SECRET_BYTES",
    "ISSUER",
    "generate_secret",
    "provisioning_uri",
    "qr_data_uri",
    "current_step",
    "verify",
    "normalize_code",
]

#: 验证码位数（产品参数，固定）
DIGITS = 6
#: 时间步长度（秒，产品参数，固定）
INTERVAL_SECONDS = 30
#: 允许的时间步窗口：前后各 1 步（产品参数，固定）
VALID_WINDOW = 1
#: 种子字节数。20 字节 = 160 bit，base32 后 32 字符——满足 ``pyotp`` 的 112 bit 下限，
#: 也与 Google Authenticator / 1Password 等常见实现一致。
SECRET_BYTES = 20
#: otpauth URI 的 issuer（手机端显示的应用名）
ISSUER = "IIMS"

_CODE_RE = re.compile(r"^\d{6}$")


def generate_secret() -> str:
    """生成新种子：base32、去掉 ``=`` 填充（多数验证器不接受填充符）。"""
    raw = base64.b32encode(os.urandom(SECRET_BYTES)).decode("ascii")
    return raw.rstrip("=")


def provisioning_uri(secret: str, *, username: str) -> str:
    """``otpauth://totp/...`` URI（二维码内容）。

    只在这里拼 URI：调用方手拼会漏 URL 编码，含 ``@``/空格/中文的用户名会让
    手机端解析失败或显示成乱码。``pyotp`` 内部已做 ``quote``。
    """
    return pyotp.TOTP(
        secret, digits=DIGITS, interval=INTERVAL_SECONDS, issuer=ISSUER, name=username
    ).provisioning_uri()


def qr_data_uri(uri: str) -> str:
    """把 URI 渲染成 ``data:image/svg+xml;base64,...``，供 ``<img src>`` 直接使用。

    用 SVG 而不是 PNG：``segno`` 的 SVG 输出**不需要 Pillow**，服务端依赖保持纯 Python。
    二维码容量足够（otpauth URI 通常 < 200 字节），纠错级别用 M（默认）。
    """
    return segno.make(uri, error="m").svg_data_uri()


def current_step(now: datetime | None = None) -> int:
    """当前时间步（Unix 秒 / 30，向下取整）。"""
    moment = now or datetime.now().astimezone()
    return int(moment.timestamp()) // INTERVAL_SECONDS


def normalize_code(raw: str) -> str:
    """去掉用户输入里的空格与连字符（手机端复制常带分隔）；非 6 位数字返回空串。

    返回空串而不是抛异常：调用方统一按"验证码格式不对"处理，与"验证码错误"走同一条
    失败计数路径——否则格式错误可以无限重试而不计次。
    """
    cleaned = re.sub(r"[\s-]", "", raw or "")
    return cleaned if _CODE_RE.match(cleaned) else ""


def verify(secret: str, code: str, *, now: datetime | None = None) -> int | None:
    """校验验证码；命中返回**匹配的时间步**，不命中返回 ``None``。

    返回步号而不是 bool 是为了原子防重放：调用方拿它做
    ``UPDATE ... WHERE last_used_step IS NULL OR last_used_step < :step``，
    同一时间步的第二个请求 rowcount 为 0（PRD MFA-04）。

    时间步的选取：先算当前步 ``step``，再在 ``step-1 / step / step+1`` 里找命中的那个。
    ``pyotp`` 的 ``verify`` 只回答"窗口内是否有匹配"，不告诉是哪一步，所以这里
    逐个比对——**只比 3 个候选**，代价可忽略。
    """
    normalized = normalize_code(code)
    if not normalized or not secret:
        return None
    totp = pyotp.TOTP(secret, digits=DIGITS, interval=INTERVAL_SECONDS)
    step = current_step(now)
    moment = now or datetime.now().astimezone()
    if not totp.verify(normalized, for_time=moment, valid_window=VALID_WINDOW):
        return None
    for candidate in range(step - VALID_WINDOW, step + VALID_WINDOW + 1):
        if candidate <= 0:
            continue
        if pyotp.utils.strings_equal(
            normalized, str(totp.generate_otp(candidate))
        ):
            return candidate
    # 走到这里说明 pyotp 的窗口判定与逐候选比对不一致（版本行为漂移）：
    # 保守返回当前步，让调用方照常记录已消费步号，绝不返回 None 之外的"通过"。
    return step
