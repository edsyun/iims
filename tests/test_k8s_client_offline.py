# tests/test_k8s_client_offline.py
"""K8sClient 离线行为面（设计 §3.1）：归一化、异常三分、重试、认证头、TLS 形态。

全部走注入的假传输——没有任何真实 socket（AGENTS.md §2 第 2 条）。
"""

from __future__ import annotations

import pytest
import requests

from iims_server.collector import k8s_client as kc
from iims_server.collector.k8s_auth import K8sTokenProvider
from tests.support.k8s_fake_apiserver import FakeResponse

BASE = "http://console.test:30880"


def make_client(base=BASE, **kw) -> kc.K8sClient:
    provider = kw.pop("provider", K8sTokenProvider("t0k3n-abc"))
    return kc.K8sClient(base, provider=provider, **kw)


def install(monkeypatch, handler) -> list[dict]:
    seen: list[dict] = []

    def spy(url, params=None, headers=None, timeout=None, verify=None):
        seen.append({"url": url, "params": params, "headers": headers,
                     "timeout": timeout, "verify": verify})
        return handler(url, params, headers, timeout, verify)

    monkeypatch.setattr(kc, "_TRANSPORT", {"GET": spy})
    return seen


# ---- base 归一化（F3/F4）------------------------------------------------------

def test_normalize_strips_deeplink_and_keeps_origin():
    got = kc._normalize_base("http://h.test:30880/k8s/clusters/host?foo=1#frag")
    assert got == "http://h.test:30880"


def test_normalize_rejects_userinfo_and_bad_scheme():
    with pytest.raises(ValueError):
        kc._normalize_base("https://user:pass@h.test")
    with pytest.raises(ValueError):
        kc._normalize_base("ftp://h.test")
    with pytest.raises(ValueError):
        kc._normalize_base("//h.test")            # 无 scheme


def test_channel_derivation_follows_scheme():
    assert make_client().channel == "console"
    assert kc.K8sClient("https://api.test:6443").channel == "apiserver"


# ---- 异常三分法（K1 的承重结构）------------------------------------------------

def test_401_and_403_map_to_credential_error(monkeypatch):
    client = make_client()
    for code in (401, 403):
        def h(url, params=None, headers=None, timeout=None, verify=None, _c=code):
            return FakeResponse(_c, {"reason": "Forbidden"})

        monkeypatch.setattr(kc, "_TRANSPORT", {"GET": h})
        with pytest.raises(kc.K8sCredentialError) as exc:
            client.get("/api/v1/pods")
        assert "凭据无效或权限不足" in str(exc.value)
        assert "t0k3n-abc" not in str(exc.value)      # 文案永不带 token


def test_404_maps_to_api_absent_not_failure(monkeypatch):
    install(monkeypatch, lambda *a: FakeResponse(404, {"reason": "NotFound"}))
    with pytest.raises(kc.K8sApiAbsentError):
        make_client().get("/apis/policy/v1/poddisruptionbudgets")


def test_5xx_and_nonjson_map_to_unreachable(monkeypatch):
    install(monkeypatch, lambda *a: FakeResponse(503, {"reason": "Unavailable"}))
    with pytest.raises(kc.K8sUnreachableError):
        make_client().get("/api/v1/nodes")
    install(monkeypatch, lambda *a: FakeResponse(200, None, not_json=True))
    with pytest.raises(kc.K8sUnreachableError) as exc:
        make_client().get("/api/v1/nodes")
    assert "不是 JSON" in str(exc.value)              # console 登录页形态


# ---- 重试口径：只重试连接类，4xx/5xx 一次都不重 ------------------------------

def test_connection_error_retries_once_then_raises(monkeypatch):
    attempts: list[int] = []

    def flaky(url, params=None, headers=None, timeout=None, verify=None):
        attempts.append(1)
        raise requests.ConnectionError("拒连")

    install(monkeypatch, flaky)
    with pytest.raises(kc.K8sUnreachableError):
        make_client().get("/api/v1/nodes")
    assert len(attempts) == 2


def test_connection_error_first_try_success_uses_single_retry_budget(monkeypatch):
    attempts: list[int] = []

    def once_flaky(url, params=None, headers=None, timeout=None, verify=None):
        attempts.append(1)
        if len(attempts) == 1:
            raise requests.ConnectionError("瞬断")
        return FakeResponse(200, {"items": []})

    install(monkeypatch, once_flaky)
    assert make_client().get("/api/v1/nodes") == {"items": []}
    assert len(attempts) == 2


def test_http_error_status_is_not_retried(monkeypatch):
    seen = install(monkeypatch, lambda *a: FakeResponse(403, {"reason": "Forbidden"}))
    with pytest.raises(kc.K8sCredentialError):
        make_client().get("/api/v1/nodes")
    assert len(seen) == 1                             # 4xx 不重（同一 token 不再送一遍）


# ---- 认证头 / 参数 / TLS 形态 --------------------------------------------------

def test_authorization_header_present_for_authenticated_and_absent_for_version_probe(monkeypatch):
    seen = install(monkeypatch, lambda *a: FakeResponse(200, {"gitVersion": "v1.25.16"}))
    client = make_client()
    client.get("/kapis/version", authenticated=False)
    client.get("/api/v1/nodes")
    assert "Authorization" not in seen[0]["headers"]
    assert seen[1]["headers"]["Authorization"] == "Bearer t0k3n-abc"


def test_none_params_filtered_and_limit_kept(monkeypatch):
    seen = install(monkeypatch, lambda *a: FakeResponse(200, {"items": []}))
    make_client().get("/api/v1/pods", limit=500, continue_token=None)
    assert seen[0]["params"] == {"limit": 500}


def test_https_requires_ca_or_system_chain(monkeypatch):
    seen = install(monkeypatch, lambda *a: FakeResponse(200, {"items": []}))
    client = kc.K8sClient("https://api.test:6443", provider=K8sTokenProvider("tk"),
                          ca_path="/etc/iims/ca.pem")
    client.get("/version")
    assert seen[-1]["verify"] == "/etc/iims/ca.pem"
    seen.clear()
    kc.K8sClient("https://api.test:6443", provider=K8sTokenProvider("tk")).get("/version")
    assert seen[-1]["verify"] is True                 # 系统信任链——没有关校验的开关
    with pytest.raises(TypeError):                    # 形态层面就不存在 verify=False 入口
        kc.K8sClient("https://api.test:6443", verify=False)


def test_default_timeout_is_ten_seconds(monkeypatch):
    seen = install(monkeypatch, lambda *a: FakeResponse(200, {"items": []}))
    make_client().get("/api/v1/nodes")
    assert seen[0]["timeout"] == kc.DEFAULT_TIMEOUT_SECONDS == 10.0
