"""检查器：DNS 解析、HTTP 探测、证书获取与单项判定。

全部为普通函数，不依赖任何 Qt 符号。模块顶部保留对 socket / ssl /
requests 的模块级引用（内部通过 `requests.get(...)` 等方式调用），
便于测试 monkeypatch。
"""

from __future__ import annotations

import os
import socket
import ssl
import tempfile
import warnings
from datetime import datetime, timezone
from urllib.parse import urlparse

import certifi
import requests

try:  # requests 依赖 urllib3；此处仅用于抑制 verify=False 的告警
    from urllib3.exceptions import InsecureRequestWarning
except ImportError:  # pragma: no cover - 依赖异常时降级为不抑制
    InsecureRequestWarning = None

from .config import CERT_WARN_DAYS, DEFAULT_TIMEOUT_SECONDS
from .models import ANY_HTTP_STATUS, Target, TargetCheck

__all__ = [
    "resolve_dns",
    "fetch_certificate",
    "parse_cert_not_after",
    "https_probe",
    "check_target",
]

# 证书 notAfter 为 openssl 风格（恒为 UTC/GMT），月份是英文三字母，
# 按固定关键字手工解析可避免 %b 受 locale 影响。
_MONTH_MAP = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}


def _make_ssl_context(verify: bool) -> ssl.SSLContext:
    """构建 TLS 客户端上下文。

    verify=True 使用 certifi 信任库并做链/主机名校验（默认安全）；
    verify=False 用于内网自签名场景：不做任何链与主机名校验，
    但仍允许读取对端证书（用于到期/临期预警）。
    """
    if verify:
        # 必须与 requests 使用同一 CA bundle（certifi）：requests 的探测
        # 走 certifi，而系统默认信任库在某些 Python/macOS 组合下可能为空
        # （create_default_context 加载 0 张证书），会导致公共可信证书
        # 在证书检查环节被误判为“无法获取本地颁发者证书”而错报异常。
        return ssl.create_default_context(cafile=certifi.where())
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _decode_unverified_der(der: bytes) -> dict:
    """把 CERT_NONE 下取到的服务端证书 DER 解码成字段字典。

    说明：Python 在未校验（CERT_NONE）的 TLS 连接上调用
    getpeercert() 只返回空 dict（仅 binary_form 可取到原始证书），
    因此这里转成 PEM 后借用 CPython 稳定存在的内部解码入口
    ssl._ssl._test_decode_cert 还原 notAfter 等字段。
    """
    pem = ssl.DER_cert_to_PEM_cert(der).encode("utf-8")
    fd, path = tempfile.mkstemp(suffix=".pem", prefix="iims-cert-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        return ssl._ssl._test_decode_cert(path)  # noqa: SLF001 - CPython 内部解码入口
    finally:
        try:
            os.unlink(path)
        except OSError:  # pragma: no cover - 清理失败不影响主流程
            pass


def resolve_dns(host: str) -> tuple[bool, list[str]]:
    """解析主机名的 IPv4/IPv6 地址列表。

    成功返回 (True, 去重后的 IP 列表)；任何 OSError（含 gaierror）
    返回 (False, [])，不抛异常。
    """
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False, []
    ips: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return True, ips


def fetch_certificate(
    host: str,
    port: int = 443,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    verify: bool = True,
) -> dict:
    """建立 TLS 连接并取回服务端证书。

    返回 dict，至少包含 'notAfter'（openssl 原始时间字符串，
    形如 'Jan 10 00:00:00 2027 GMT'）。校验失败/握手失败/连接失败
    会抛出 ConnectionError / ssl.SSLError / OSError 等明确异常，
    由调用方统一捕获。函数内设置 socket 默认超时，并保证关闭底层 socket。

    verify=False 时不校验证书链/主机名（内网自签名场景），但依然
    尝试取回 notAfter 供到期判定使用。
    """
    socket.setdefaulttimeout(timeout)
    context = _make_ssl_context(verify)
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        ssl_sock = context.wrap_socket(sock, server_hostname=host)
    except BaseException:
        # wrap_socket 失败（校验/握手/连接异常）时关闭底层连接并原样上抛
        sock.close()
        raise
    with ssl_sock:
        if verify:
            cert = ssl_sock.getpeercert()
        else:
            der = ssl_sock.getpeercert(binary_form=True)
            cert = _decode_unverified_der(der) if der else {}
    not_after = cert.get("notAfter") if cert else None
    if not not_after:
        raise ConnectionError("证书中缺少 notAfter 到期时间字段")
    return {"notAfter": not_after}


def parse_cert_not_after(not_after_raw: str, now: datetime | None = None) -> tuple[datetime, float]:
    """把 openssl 风格 notAfter 解析为 (UTC datetime, 剩余天数=剩余秒/86400)。

    证书时间恒为 UTC/GMT，这里按固定英文月份关键字手工解析，避免
    locale 影响（不使用 time.strftime('%b')）；解析失败抛 ValueError。
    `now` 仅用于测试注入，缺省取当前 UTC 时间。
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        parts = str(not_after_raw).strip().split()
        # parts 形如 ['Jan', '10', '00:00:00', '2027', 'GMT']
        month = _MONTH_MAP[parts[0]]
        day = int(parts[1])
        hour, minute, second = (int(x) for x in parts[2].split(":"))
        year = int(parts[3])
        expires_utc = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc)
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"无法解析证书到期时间: {not_after_raw!r}") from exc
    remaining_days = (expires_utc - now).total_seconds() / 86400.0
    return expires_utc, remaining_days


def https_probe(
    url: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    verify: bool = True,
) -> tuple[int, float]:
    """发起 HTTPS GET 探测，返回 (状态码, 耗时毫秒)。

    连接/超时/SSL/DNS 等异常原样抛给调用方，由 engine/check_target
    统一转成中文消息；成功时响应立即关闭。

    verify=False 时不校验对端证书（内网自签名场景），并抑制
    urllib3 的 InsecureRequestWarning。
    """
    with warnings.catch_warnings():
        if not verify and InsecureRequestWarning is not None:
            warnings.simplefilter("ignore", InsecureRequestWarning)
        resp = requests.get(
            url, timeout=timeout, allow_redirects=True, verify=verify, stream=True
        )
    try:
        return resp.status_code, resp.elapsed.total_seconds() * 1000.0
    finally:
        resp.close()


def check_target(
    target: Target,
    now: datetime | None = None,
    _dns=resolve_dns,
    _probe=https_probe,
    _cert=fetch_certificate,
    max_attempts: int = 3,
) -> TargetCheck:
    """对单个目标执行完整巡检并给出判定。

    执行顺序：DNS 解析 → HTTP 探测（计时） → 证书检查。
    任一判定条件不满足即 verdict='fail'；证书临期（<= 阈值且未过期）
    置 warning=True（不改变 ok）。

    为应对网络抖动，HTTP 探测采用重试机制：
    - 成功 1 次即判定成功
    - 连续失败 ``max_attempts`` 次（默认 3）才判定为异常
    - 每次失败后等待 5 秒再重试

    ``max_attempts=1`` 用于交互式的即时连通性测试（Web 表单的「测试连通性」按钮）：
    重试 3 次最坏要 3×超时 + 10 秒等待，按钮场景等不起，失败原因当场给一次就够。

    注入参数 _dns / _probe / _cert 便于离线测试替换网络相关实现；
    `now` 为当前 UTC 时刻，测试可注入确定值。
    """
    import time as _time
    
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    messages: list[str] = []
    verdict = "ok"
    warning = False
    http_status: int | None = None
    elapsed_ms: float | None = None
    dns_ok = False
    dns_ips: list[str] = []
    cert_not_after: str | None = None
    cert_days_left: float | None = None
    cert_expired = False

    try:
        parsed_url = urlparse(target.url)
    except ValueError:
        parsed_url = None
    host = parsed_url.hostname if parsed_url else None
    if not host:
        return TargetCheck(target=target, verdict="fail", messages=["URL 无法解析出主机名"])
    try:
        port = parsed_url.port or 443  # URL 显式端口优先（内网常用非 443）
    except ValueError:
        return TargetCheck(target=target, verdict="fail", messages=["URL 端口无效"])

    # 1) DNS 解析：失败则直接判 fail 并跳过后续步骤
    try:
        dns_ok, dns_ips = _dns(host)
    except OSError as exc:  # 注入函数若直接抛底层异常，捕获其文本作为原因
        messages.append(f"DNS 解析失败：{exc}")
    if not dns_ok:
        if not messages:
            messages.append("DNS 解析失败")
        return TargetCheck(target=target, verdict="fail", dns_ok=False, messages=messages)

    # 2) HTTP 探测（带重试机制，应对网络抖动）
    verify = not target.skip_verify
    
    # 最多尝试 max_attempts 次（默认 3），每次失败后等待 5 秒
    attempt = 0
    last_error = None
    
    while attempt < max_attempts:
        attempt += 1
        try:
            http_status, elapsed_ms = _probe(target.url, timeout=target.timeout_seconds, verify=verify)
            # 成功：跳出循环，继续后续检查
            break
        except requests.Timeout as exc:
            last_error = f"请求超时（超过 {target.timeout_seconds}s）"
        except requests.exceptions.SSLError as exc:
            last_error = f"TLS 握手/证书验证失败：{exc}"
        except requests.exceptions.ConnectionError as exc:
            last_error = f"连接失败/无法访问：{exc}"
        except requests.RequestException as exc:
            last_error = f"请求失败：{exc}"
        
        # 如果不是最后一次尝试，等待 5 秒后重试
        if attempt < max_attempts:
            messages.append(f"第 {attempt} 次尝试失败：{last_error}，5 秒后重试...")
            _time.sleep(5)
    
    # 如果所有尝试都失败（单次尝试不带「N 次尝试均失败」的后缀）
    if last_error is not None:
        suffix = "" if max_attempts <= 1 else f"（{max_attempts} 次尝试均失败）"
        messages.append(f"接口异常{suffix}：{last_error}")
        return TargetCheck(
            target=target, verdict="fail", dns_ok=True, dns_ips=dns_ips,
            http_status=http_status, elapsed_ms=elapsed_ms, messages=messages,
        )

    # 3) 状态码判定，三种口径：
    #    - ANY_HTTP_STATUS(0)：链路通，2xx/3xx/4xx/5xx 只要拿到响应就算 ok
    #    - None：期望任意 2xx
    #    - 100~599：精确匹配这一个码
    # 注意 bool 必须排除：False == 0，不排除会被误当成链路模式。
    link_mode = (
        target.expected_status == ANY_HTTP_STATUS
        and not isinstance(target.expected_status, bool)
    )
    if link_mode:
        status_ok = http_status is not None
        expected_desc = "任意响应（链路通）"
    elif target.expected_status is None:
        status_ok = http_status is not None and 200 <= http_status < 300
        expected_desc = "2xx"
    else:
        status_ok = http_status == target.expected_status
        expected_desc = str(target.expected_status)
    if not status_ok:
        verdict = "fail"
        messages.append(f"状态码不符合预期：实际 {http_status}，预期 {expected_desc}")

    # 4) 响应耗时阈值：毫秒超过 timeout_seconds*1000 视为异常。
    #    链路通口径只看「有没有响应」，慢响应仍算通，仅留提示。
    if elapsed_ms is not None and elapsed_ms > target.timeout_seconds * 1000:
        if link_mode:
            messages.append(
                f"响应耗时超阈值（超过 {target.timeout_seconds}s，链路通口径仅提示）"
            )
        else:
            verdict = "fail"
            messages.append(f"响应超时（超过 {target.timeout_seconds}s）")

    # 5) 证书检查：过期判 fail；临期（未过期且 <= 阈值）在 ok 时置 warning
    try:
        cert_info = _cert(host, port=port, timeout=target.timeout_seconds, verify=verify) or {}
        not_after_raw = cert_info.get("notAfter")
        if not not_after_raw:
            raise ValueError("证书缺少 notAfter 到期时间字段")
        expires_utc, days_left = parse_cert_not_after(not_after_raw, now=now)
        cert_days_left = days_left
        cert_not_after = expires_utc.astimezone().strftime("%Y-%m-%d %H:%M")
        if days_left < 0:
            cert_expired = True
            if link_mode:
                # 链路通口径下证书问题只留提示，不改变 ok
                messages.append(f"证书已于 {cert_not_after} 过期（链路通口径仅提示）")
            else:
                verdict = "fail"
                messages.append(f"证书已于 {cert_not_after} 过期")
        elif days_left <= CERT_WARN_DAYS and verdict == "ok":
            warning = True
            messages.append(f"证书将于 {cert_not_after} 到期（剩余 {int(days_left)} 天）")
    except Exception as exc:
        # HTTP 成功但证书获取/解析失败（http:// 地址必然走到这里）：
        # - 链路通口径：只记录消息
        # - skip_verify=True 且拿到 2xx（内网/自签名场景）时仅记录消息，不改变 ok
        # - 否则兜底判 fail
        if link_mode:
            messages.append(f"证书检查失败（链路通口径仅提示）：{exc}")
        elif target.skip_verify and http_status is not None and 200 <= http_status < 300:
            messages.append(f"证书检查失败（已跳过链校验）：{exc}")
        else:
            verdict = "fail"
            messages.append(f"证书检查失败：{exc}")

    return TargetCheck(
        target=target,
        verdict=verdict,
        warning=warning,
        http_status=http_status,
        elapsed_ms=elapsed_ms,
        dns_ok=True,
        dns_ips=dns_ips,
        cert_not_after=cert_not_after,
        cert_days_left=cert_days_left,
        cert_expired=cert_expired,
        messages=messages,
    )
