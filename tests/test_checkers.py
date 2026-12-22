"""checkers 模块离线测试：全部通过 monkeypatch 注入，不访问真实网络。

新增的自签名证书回归用例会在本机 127.0.0.1 起临时 HTTPS 服务
（使用 tests/fixtures/ 下预生成的固定证书），仍不依赖外部网络。
"""

import http.server
import socket
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import certifi
import pytest
import requests

import iims_server.core.checkers as checkers
from iims_server.core.models import Target

_FIXTURES_DIR = Path(__file__).parent / "fixtures"

# 与实现一致：证书 notAfter 使用英文三字母月份（恒为 UTC/GMT）
_MONTHS = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]

# 固定的“当前 UTC 时刻”，保证证书到期判定确定可控
NOW = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)


def _not_after(dt: datetime) -> str:
    """把 UTC datetime 格式化成 openssl 风格 notAfter 字符串。"""
    return (
        f"{_MONTHS[dt.month - 1]} {dt.day:02d} {dt.hour:02d}:"
        f"{dt.minute:02d}:{dt.second:02d} {dt.year} GMT"
    )


def _target(**overrides) -> Target:
    data = dict(name="测试站", url="https://example.com",
                expected_status=None, timeout_seconds=5.0)
    data.update(overrides)
    return Target(**data)


def _dns_ok(host: str):
    return True, ["93.184.216.34"]


def _probe_ok(url: str, timeout: float, verify: bool = True):
    return 200, 150.0


def _cert_ok(host: str, port: int = 443, timeout: float | None = None, verify: bool = True):
    return {"notAfter": _not_after(NOW + timedelta(days=400))}


def _run_check(target: Target, dns=None, probe=None, cert=None, now=NOW):
    """按 check_target 的注入点组装一次完整巡检。"""
    return checkers.check_target(
        target,
        now=now,
        _dns=dns or _dns_ok,
        _probe=probe or _probe_ok,
        _cert=cert or _cert_ok,
    )


# ---------- resolve_dns ----------

def test_resolve_dns_ok(monkeypatch):
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.2.3.4", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("5.6.7.8", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("1.2.3.4", 443)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: infos)
    ok, ips = checkers.resolve_dns("example.com")
    assert ok is True
    assert ips == ["1.2.3.4", "5.6.7.8"]  # 结果已去重


def test_resolve_dns_failure(monkeypatch):
    def _boom(*a, **k):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", _boom)
    ok, ips = checkers.resolve_dns("no-such-host.invalid")
    assert ok is False
    assert ips == []


# ---------- https_probe ----------

def test_https_probe_ok(monkeypatch):
    closed = []
    resp = SimpleNamespace(status_code=200, elapsed=timedelta(seconds=0.12))
    resp.close = lambda: closed.append(True)
    monkeypatch.setattr(requests, "get", lambda *a, **k: resp)
    status, elapsed_ms = checkers.https_probe("https://example.com", timeout=2.0)
    assert status == 200
    assert abs(elapsed_ms - 120.0) < 1e-6  # 毫秒
    assert closed == [True]  # 响应已关闭


def test_https_probe_raises_timeout(monkeypatch):
    def _boom(*a, **k):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "get", _boom)
    with pytest.raises(requests.Timeout):
        checkers.https_probe("https://example.com", timeout=1.0)


# ---------- parse_cert_not_after ----------

def test_parse_cert_not_after():
    expires, days = checkers.parse_cert_not_after(
        "Jan 10 00:00:00 2027 GMT",
        now=datetime(2027, 1, 4, tzinfo=timezone.utc),
    )
    assert expires == datetime(2027, 1, 10, 0, 0, tzinfo=timezone.utc)
    assert abs(days - 6.0) < 1e-9


def test_parse_cert_not_after_invalid():
    with pytest.raises(ValueError):
        checkers.parse_cert_not_after("not-a-real-time", now=NOW)


# ---------- check_target 各分支 ----------

def test_check_all_ok():
    check = _run_check(_target())
    assert check.is_ok()
    assert check.warning is False
    assert check.cert_expired is False
    assert check.http_status == 200
    assert check.elapsed_ms == 150.0
    assert check.dns_ok is True
    assert check.dns_ips == ["93.184.216.34"]
    assert check.cert_days_left is not None and check.cert_days_left > 7
    assert check.messages == []


def test_check_status_mismatch_fails():
    def probe(url, timeout, verify=True):
        return 503, 100.0

    check = _run_check(_target(expected_status=200), probe=probe)
    assert not check.is_ok()
    assert any("状态码不符合预期" in m for m in check.messages)


def test_check_non_2xx_when_no_expected_fails():
    def probe(url, timeout, verify=True):
        return 404, 100.0

    check = _run_check(_target(), probe=probe)
    assert not check.is_ok()
    assert any("状态码不符合预期" in m and "2xx" in m for m in check.messages)


def test_check_request_timeout_fails():
    def probe(url, timeout, verify=True):
        raise requests.Timeout()

    check = _run_check(_target(), probe=probe)
    assert not check.is_ok()
    assert any("请求超时" in m for m in check.messages)
    assert check.http_status is None


def test_check_cert_expired_fails():
    def cert(host, port=443, timeout=None, verify=True):
        return {"notAfter": _not_after(NOW - timedelta(days=10))}

    check = _run_check(_target(), cert=cert)
    assert not check.is_ok()
    assert check.cert_expired is True
    assert any("过期" in m for m in check.messages)


def test_check_cert_warning_keeps_ok():
    def cert(host, port=443, timeout=None, verify=True):
        return {"notAfter": _not_after(NOW + timedelta(days=6))}

    check = _run_check(_target(), cert=cert)
    assert check.is_ok()
    assert check.warning is True
    assert check.cert_expired is False
    assert check.cert_days_left is not None and 0 < check.cert_days_left <= 7
    assert any("证书将于" in m for m in check.messages)


def test_check_dns_failure_fails_and_skips_probe():
    probed = {"n": 0}

    def dns(host):
        return False, []

    def probe(url, timeout, verify=True):
        probed["n"] += 1
        return 200, 10.0

    check = _run_check(_target(), dns=dns, probe=probe)
    assert not check.is_ok()
    assert any("DNS 解析失败" in m for m in check.messages)
    assert probed["n"] == 0  # DNS 失败后不再做后续探测


def test_check_dns_exception_fails():
    def dns(host):
        raise socket.gaierror(-2, "Name or service not known")

    check = _run_check(_target(), dns=dns)
    assert not check.is_ok()
    assert any("DNS 解析失败" in m for m in check.messages)


def test_check_slow_response_fails():
    def probe(url, timeout, verify=True):
        return 200, 8000.0  # 8s > 5s 阈值

    check = _run_check(_target(timeout_seconds=5.0), probe=probe)
    assert not check.is_ok()
    assert any("响应超时" in m for m in check.messages)


def test_check_cert_fetch_error_fails():
    def cert(host, port=443, timeout=None, verify=True):
        raise ConnectionError("自签名证书")

    check = _run_check(_target(skip_verify=False), cert=cert)
    assert not check.is_ok()
    assert any("证书检查失败" in m for m in check.messages)


def test_check_cert_error_tolerated_when_skip_verify_on():
    def cert(host, port=443, timeout=None, verify=True):
        raise ConnectionError("无法获取证书")

    check = _run_check(_target(skip_verify=True), cert=cert)
    assert check.is_ok()
    assert any("证书检查失败（已跳过链校验）" in m for m in check.messages)


# ---------- 自签名 / 内网证书（skip_verify 开关）回归 ----------

def _start_self_signed_server():
    """在本机 127.0.0.1 随机端口起一个使用固定自签名证书的 HTTPS 服务。"""
    httpd = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), http.server.SimpleHTTPRequestHandler
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(
        str(_FIXTURES_DIR / "selfsigned.crt"),
        str(_FIXTURES_DIR / "selfsigned.key"),
    )
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd


def _self_signed_url(httpd) -> str:
    return f"https://127.0.0.1:{httpd.server_address[1]}/"


def test_https_probe_passes_verify_flag(monkeypatch):
    """skip_verify 应把 verify=False 透传给 requests.get。"""
    seen = {}
    resp = SimpleNamespace(status_code=200, elapsed=timedelta(seconds=0.1))
    resp.close = lambda: None

    def fake_get(url, **kwargs):
        seen.update(kwargs)
        return resp

    monkeypatch.setattr(requests, "get", fake_get)
    status, _ms = checkers.https_probe("https://example.com", timeout=2.0, verify=False)
    assert status == 200
    assert seen.get("verify") is False


def test_https_probe_self_signed_skip_verify_ok():
    """verify=False 时对自签名服务应能正常完成 GET。"""
    httpd = _start_self_signed_server()
    try:
        status, elapsed_ms = checkers.https_probe(_self_signed_url(httpd), timeout=3.0, verify=False)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert status == 200
    assert elapsed_ms >= 0


def test_fetch_certificate_self_signed_skip_verify_returns_notafter():
    """verify=False 时仍应取回自签名证书的 notAfter（用于到期/临期判定）。"""
    httpd = _start_self_signed_server()
    try:
        info = checkers.fetch_certificate("127.0.0.1", port=httpd.server_address[1],
                                          timeout=3.0, verify=False)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert info.get("notAfter")


def test_check_self_signed_skip_verify_ok():
    """开启 skip_verify 后，自签名目标应判为可用且带证书到期信息。"""
    httpd = _start_self_signed_server()
    try:
        target = Target(name="内网自签名站", url=_self_signed_url(httpd), skip_verify=True)
        check = checkers.check_target(target)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert check.is_ok(), check.messages
    assert check.http_status == 200
    assert check.cert_not_after is not None
    assert check.cert_days_left is not None
    assert not check.cert_expired
    assert not any("证书检查失败" in m for m in check.messages)


# ---------- 信任库一致性回归（证书检查须与 requests 使用同一 CA bundle） ----------

def test_ssl_context_verify_true_uses_certifi_store():
    """verify=True 的信任库必须非空，且与 certifi（requests 所用）完全一致。

    回归：此前用无参 ssl.create_default_context()，在部分 Python/macOS
    组合下会加载 0 张证书，导致公共可信证书在证书检查环节被误判为
    “unable to get local issuer certificate”而错报异常——此时 HTTP 探测
    （requests 走 certifi）却已返回 200，出现结论自相矛盾。
    """
    ctx = checkers._make_ssl_context(True)
    expected = ssl.create_default_context(cafile=certifi.where())

    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert ctx.cert_store_stats()["x509_ca"] > 0          # 信任库非空
    assert ctx.cert_store_stats() == expected.cert_store_stats()


def test_ssl_context_verify_false_disables_checks():
    """verify=False 必须关闭链与主机名校验（内网/自签名场景）。"""
    ctx = checkers._make_ssl_context(False)
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


def test_fetch_certificate_self_signed_verify_true_rejected():
    """修信任库后，自签名证书在 verify=True 下仍须被拒绝（安全语义不放宽）。"""
    httpd = _start_self_signed_server()
    try:
        with pytest.raises(ssl.SSLError):
            checkers.fetch_certificate(
                "127.0.0.1", port=httpd.server_address[1], timeout=3.0, verify=True
            )
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_check_self_signed_without_skip_verify_fails():
    """未开启 skip_verify 的自签名目标应判异常（保持严格校验）。"""
    httpd = _start_self_signed_server()
    try:
        target = Target(name="自签名严格校验", url=_self_signed_url(httpd), skip_verify=False)
        check = checkers.check_target(target)
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert not check.is_ok()


# ---------- check_target 的重试次数（Web「测试连通性」的免重试模式） ----------


def test_check_target_max_attempts_1_probes_once(monkeypatch):
    """max_attempts=1（Web 表单「测试连通性」口径）：probe 只调一次、不留重试痕迹。

    重试 3 次最坏 3×超时 + 10 秒等待，交互按钮等不起；失败原因当场给一次就够。
    """
    monkeypatch.setattr(time, "sleep", lambda _s: None)  # 兜底：绝不真等
    calls: list[str] = []

    def _probe(url, timeout, verify=True):
        calls.append(url)
        raise requests.exceptions.ConnectionError("connection refused")

    check = checkers.check_target(
        _target(), _dns=_dns_ok, _probe=_probe, _cert=_cert_ok, max_attempts=1
    )
    assert len(calls) == 1
    assert check.verdict == "fail"
    joined = "".join(check.messages)
    assert "3 次尝试" not in joined
    assert "5 秒后重试" not in joined
    assert "connection refused" in joined


def test_check_target_default_retries_three_times(monkeypatch):
    """默认口径不变（巡检轮次）：失败重试 3 次、汇总消息带「（3 次尝试均失败）」。"""
    monkeypatch.setattr(time, "sleep", lambda _s: None)  # 只验次数，不真等 10 秒
    calls: list[str] = []

    def _probe(url, timeout, verify=True):
        calls.append(url)
        raise requests.exceptions.ConnectionError("connection refused")

    check = checkers.check_target(_target(), _dns=_dns_ok, _probe=_probe, _cert=_cert_ok)
    assert len(calls) == 3
    assert "（3 次尝试均失败）" in check.messages[-1]
