# tests/test_server_web_deps.py
"""``deps.client_ip``：真实客户端 IP 的取法（规格 §9.3）。

放在这里而不是 ``test_server_web_admin_users.py``：它是与具体页面无关的 deps 助手，
Task 16 的授权/审计页同样吃它。

完全离线、不起 TestClient：``client_ip`` 只读 ``request.client.host`` 与 ``request.headers``，
用一个最小桩对象即可精确构造"对端是谁 / XFF 是什么"的每一组组合。headers 用**真的**
``starlette.datastructures.Headers``（不是 dict）：重复的同名 ``X-Forwarded-For`` 在真实请求里
是两条独立字段，dict 根本表达不出来，``getlist`` 的行为也就无从验证。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")

from starlette.datastructures import Headers  # noqa: E402

from iims_server.web import deps  # noqa: E402


def _request(peer: str | None, forwarded: str | list[str] | None = None):
    """最小请求桩：``client_ip`` 只用到 ``.client.host`` 与 ``.headers``。

    ``forwarded`` 传 ``str`` = 一条头；传 ``list[str]`` = **多条**同名头。
    """
    client = None if peer is None else SimpleNamespace(host=peer)
    if forwarded is None:
        headers = Headers({})
    elif isinstance(forwarded, str):
        headers = Headers({"x-forwarded-for": forwarded})
    else:
        headers = Headers(raw=[(b"x-forwarded-for", value.encode()) for value in forwarded])
    return SimpleNamespace(client=client, headers=headers)


def test_forwarded_for_is_trusted_from_loopback_and_takes_rightmost():
    """回环对端 + 多段 XFF → 取**最右**那条。

    最左边是客户端自己伪造的（nginx 的 ``$proxy_add_x_forwarded_for`` 只做追加），
    取最左等于让攻击者随便改审计里的来源 IP——这条断言就是钉住"不是最左"。
    """
    assert deps.client_ip(_request("127.0.0.1", "1.2.3.4, 10.0.0.9")) == "10.0.0.9"


def test_repeated_forwarded_for_headers_take_rightmost():
    """**多条同名** XFF 头同样要取最右。

    ``Headers.get`` 只返回第一条（框架未文档化的行为），所以实现必须用 ``getlist``——
    否则攻击者只要多发一条 ``X-Forwarded-For`` 就能把审计里的 IP 写成自己想要的。
    """
    assert deps.client_ip(_request("127.0.0.1", ["1.2.3.4", "10.0.0.9"])) == "10.0.0.9"


def test_forwarded_for_is_ignored_from_non_loopback():
    """直连（或别的代理）送来的 XFF 一律不采信，用真实对端地址。"""
    assert deps.client_ip(_request("203.0.113.7", "1.2.3.4")) == "203.0.113.7"


def test_without_forwarded_for_falls_back_to_peer():
    assert deps.client_ip(_request("127.0.0.1")) == "127.0.0.1"
    assert deps.client_ip(_request("203.0.113.7")) == "203.0.113.7"


def test_missing_client_is_empty_string():
    assert deps.client_ip(_request(None)) == ""
    # 连 XFF 都不看：没有对端就无从判断"是不是我方 nginx"
    assert deps.client_ip(_request(None, "1.2.3.4")) == ""


@pytest.mark.parametrize("peer", ["::1", "::ffff:127.0.0.1"])
def test_ipv6_loopback_is_trusted(peer):
    """IPv6 回环（以及双栈监听下的 IPv4 映射形式）同样算回环。"""
    assert deps.client_ip(_request(peer, "1.2.3.4")) == "1.2.3.4"


def test_forwarded_entries_are_trimmed_and_blanks_dropped():
    assert deps.client_ip(_request("127.0.0.1", " 1.2.3.4 ,, 10.0.0.9 ")) == "10.0.0.9"
    # 全空 → 退回对端地址
    assert deps.client_ip(_request("127.0.0.1", " , , ")) == "127.0.0.1"


def test_trusted_proxy_accepts_configured_exact_ip_and_normalizes_client(monkeypatch):
    monkeypatch.setenv("IIMS_TRUSTED_PROXY_IPS", "192.0.2.20, * , 203.0.113.0/24")
    assert deps.client_ip(_request("::ffff:c000:214", "2001:DB8:0000::15")) == "2001:db8::15"
    assert deps.client_ip(_request("192.0.2.20", "::ffff:192.0.2.25")) == "192.0.2.25"
    assert deps.client_ip(_request("203.0.113.10", "192.0.2.25")) == "203.0.113.10"
    assert deps.client_ip(_request("127.0.0.1", "192.0.2.25")) == "127.0.0.1"


def test_invalid_last_forwarded_ip_does_not_make_earlier_entries_trusted(monkeypatch):
    monkeypatch.delenv("IIMS_TRUSTED_PROXY_IPS", raising=False)
    assert deps.client_ip(_request("127.0.0.1", "192.0.2.25, bad")) == "127.0.0.1"
    assert deps.client_ip(_request("127.0.0.1", "fe80::1%en1")) == "127.0.0.1"
    monkeypatch.setenv("IIMS_TRUSTED_PROXY_IPS", "")
    assert deps.client_ip(_request("127.0.0.1", "192.0.2.25")) == "127.0.0.1"
