# tests/test_server_host_collect.py
"""采集编排（`iims_server/host_collect.py`）：读凭据 → 采集 → 落库 → per-host 结果。

这一层是"凭据持久化"真正生效的地方（规划 §0 的 M7）：``host_credential`` 表与 DAO 早就写好了，
但采集端点一直从**请求体**读密码，于是"一次配好天天跑"是句空话。

**绝不连真网**：采集函数由参数注入（``collector=...``），全部用例喂假采集器。
**绝不泄漏明文**：有一条用例用 ``caplog`` 钉住"密码不出现在任何日志里"。
"""

from __future__ import annotations

import logging
from datetime import datetime

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import agent_collect, host_collect, secretstore
from iims_server.collector.ssh_collector import COLLECTION_COMMANDS, HostInfo, MetricResult
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope, for_projects

_IP = "10.196.104.4"
_OTHER_IP = "10.196.104.8"
_PASSWORD = "SmokeP@ss123"
_NOW = datetime(2026, 9, 17, 10, 0, 0)

_ALL_METRICS = [s.name for s in COLLECTION_COMMANDS]


@pytest.fixture
def key() -> bytes:
    return core_secrets.generate_key()


def _save_credential(conn, slug, key, *, password=_PASSWORD, key_path=None):
    return host_dao.upsert_credential(
        all_scope(),
        conn,
        slug,
        master_key=key,
        now=_NOW,
        username="root",
        password=password,
        key_path=key_path,
    )


def _results(ip: str, *, ok: int = len(_ALL_METRICS)) -> list[MetricResult]:
    """前 ``ok`` 个指标成功，其余失败。"""
    out: list[MetricResult] = []
    for index, name in enumerate(_ALL_METRICS):
        if index < ok:
            out.append(MetricResult(ip=ip, metric=name, value=1.0))
        else:
            out.append(MetricResult(ip=ip, metric=name, error="采集失败: 无输出"))
    return out


def _fake_collector(mapping: dict[str, list[MetricResult]], calls: list | None = None):
    """假采集器，签名与 ``ssh_collector.collect_all_hosts`` 一致：**每台主机各自的凭据**。

    ``calls`` 里记三元组 ``(hosts, credentials_by_ip, kwargs)``——凭据是"每台的"，
    断言必须能看见它，否则"所有主机共用一套凭据"的回归会悄悄溜过。
    """

    def _collect(hosts, credentials_by_ip, **kwargs):
        if calls is not None:
            calls.append((hosts, credentials_by_ip, kwargs))
        return {host.ip: mapping.get(host.ip, _results(host.ip)) for host in hosts}

    return _collect


# ---------- 凭据装载 ----------

def test_load_credentials_raises_when_never_configured(server_conn, server_project, key):
    with pytest.raises(host_collect.CredentialUnavailable) as err:
        host_collect.load_credentials(
            all_scope(), server_conn, server_project.slug, _IP, master_key=key
        )

    assert "SSH 凭据" in str(err.value)


def test_load_credentials_returns_decrypted_password(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert creds.username == "root"
    assert creds.password == _PASSWORD
    assert creds.key_path is None


def test_load_credentials_raises_when_the_key_file_is_unreadable(
    server_conn, server_project, key, monkeypatch
):
    """密钥读不出来时**不许**带着空密码去连——那会表现成"密码错误"，让人往错方向查。"""
    _save_credential(server_conn, server_project.slug, key)
    monkeypatch.setattr(secretstore, "load_master_key", lambda: None)

    with pytest.raises(host_collect.CredentialUnavailable) as err:
        host_collect.load_credentials(all_scope(), server_conn, server_project.slug, _IP)

    assert "密钥" in str(err.value)


def test_load_credentials_raises_when_ciphertext_cannot_be_decrypted(
    server_conn, server_project, key
):
    _save_credential(server_conn, server_project.slug, key)

    with pytest.raises(host_collect.CredentialUnavailable) as err:
        host_collect.load_credentials(
            all_scope(),
            server_conn,
            server_project.slug,
            _IP,
            master_key=core_secrets.generate_key(),
        )

    assert "解" in str(err.value) or "密钥" in str(err.value)


def test_key_path_takes_precedence_over_password(server_conn, server_project, key):
    """两个都配了时用密钥登录（密码不再传给 paramiko，避免被当成 key 的 passphrase）。"""
    _save_credential(server_conn, server_project.slug, key, key_path="/home/iims/.ssh/id_ed25519")

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert creds.key_path == "/home/iims/.ssh/id_ed25519"
    assert creds.password is None


def test_load_credentials_rejects_out_of_scope_project(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    with pytest.raises(PermissionError):
        host_collect.load_credentials(
            for_projects([]), server_conn, server_project.slug, _IP, master_key=key
        )


def test_load_credentials_uses_the_host_override_when_present(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.upsert_credential_override(
        all_scope(),
        server_conn,
        server_project.slug,
        _IP,
        master_key=key,
        username="ops",
        password="HostP@ss",
        key_path=None,
    )

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert (creds.username, creds.password) == ("ops", "HostP@ss")


def test_load_credentials_falls_back_to_the_project_default(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )

    creds = host_collect.load_credentials(
        all_scope(), server_conn, server_project.slug, _IP, master_key=key
    )

    assert (creds.username, creds.password) == ("root", "ProjectP@ss")


def test_broken_override_does_not_fall_back_to_the_project_default(
    server_conn, server_project, key
):
    """覆盖坏掉时**绝不**改用项目级默认去连——那会以错误身份登录，比失败更糟。"""
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.upsert_credential_override(
        all_scope(),
        server_conn,
        server_project.slug,
        _IP,
        master_key=key,
        username="ops",
        password="HostP@ss",
        key_path=None,
    )

    # ⚠️ 关键在于**项目级默认必须是可以解开的**，否则这条用例证明不了"不回退"：
    # 上一版传了一把错密钥，结果连项目默认也解不开 —— 一个「悄悄回退到项目默认」的实现
    # 同样会抛 CredentialUnavailable，用例照样通过（评审实测过）。所以这里保持密钥正确，
    # 只把**覆盖自己的密文**弄坏（篡改最后一个字符 → 认证标签校验失败）。
    saved = host_dao.get_credential_override(all_scope(), server_conn, server_project.slug, _IP)
    tampered = saved.password_enc[:-1] + ("A" if saved.password_enc[-1] != "A" else "B")
    server_conn.execute(
        "UPDATE host_credential_override SET password_enc = ? WHERE scope = ? AND ip = ?",
        (tampered, server_project.slug, _IP),
    )
    # 项目级默认用同一把密钥仍然解得开（这才让"回退"成为可行选项，用例才有区分度）
    assert secretstore.decrypt_or_reason(
        host_dao.get_credential(all_scope(), server_conn, server_project.slug).password_enc,
        key,
        record_id=host_dao.HOST_CREDENTIAL_RECORD_ID,
        project_id=server_project.slug,
    ) == (True, "ProjectP@ss")

    with pytest.raises(host_collect.CredentialUnavailable) as err:
        host_collect.load_credentials(
            all_scope(), server_conn, server_project.slug, _IP, master_key=key
        )

    message = str(err.value)
    assert "覆盖" in message
    # 绝不许把项目默认的凭据拿出来用（消息里也不能出现"项目级默认凭据"这个来源）
    assert "项目级默认凭据" not in message


# ---------- 采集编排 ----------

def test_collect_saves_metrics_and_reports_success(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    outcomes = host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}),
    )

    assert [o.ip for o in outcomes] == [_IP]
    assert outcomes[0].ok is True
    assert outcomes[0].metrics_saved == len(COLLECTION_COMMANDS)
    assert outcomes[0].error is None
    # 真的落库了
    assert len(host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP)) == len(
        COLLECTION_COMMANDS
    )


def test_collect_reports_total_failure_without_saving(server_conn, server_project, key):
    """连接失败：全部指标都错 ⇒ 一条都不写，但**主机依然出现在结果里**。"""
    _save_credential(server_conn, server_project.slug, key)

    outcomes = host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP, ok=0)}),
    )

    assert len(outcomes) == 1
    assert outcomes[0].ok is False
    assert outcomes[0].metrics_saved == 0
    assert "无输出" in outcomes[0].error
    assert host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP) == []


def test_collect_saves_partial_results_and_flags_them(server_conn, server_project, key):
    """部分失败：成功的照写（单向降级），但结果上要标出"部分未采集"。"""
    _save_credential(server_conn, server_project.slug, key)

    outcomes = host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP, ok=10)}),
    )

    assert outcomes[0].ok is True
    assert outcomes[0].metrics_saved == 10
    # 失败的条数 = 全量指标数 − 成功的 10 条（不写死，否则加指标就会红一次）
    assert f"{len(COLLECTION_COMMANDS) - 10}/{len(COLLECTION_COMMANDS)} 条失败" in outcomes[0].error
    assert "部分" in outcomes[0].error
    assert len(host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP)) == 10


def test_collect_covers_every_requested_host(server_conn, server_project, key):
    """``len(outcomes) == len(ips)``——这是"采集了 N 台、只回来 M 台"那类 bug 的护栏。"""
    _save_credential(server_conn, server_project.slug, key)
    ips = [_IP, _OTHER_IP, "10.0.0.9"]

    outcomes = host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        ips,
        master_key=key,
        collector=_fake_collector({ip: _results(ip) for ip in ips}),
    )

    assert sorted(o.ip for o in outcomes) == sorted(ips)


def test_collect_passes_asset_type_and_environment_to_the_collector(
    server_conn, server_project, key
):
    """主机静态信息取自已登记的资产（不是请求体里传来的，也不是 hosts.json）。"""
    _save_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "数据库服务器", "自建机房", "主库"
    )
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    hosts, _creds, _kwargs = calls[0]
    assert isinstance(hosts[0], HostInfo)
    assert (hosts[0].type, hosts[0].environment, hosts[0].notes) == (
        "数据库服务器",
        "自建机房",
        "主库",
    )


def test_collect_uses_placeholder_metadata_for_an_unregistered_ip(
    server_conn, server_project, key
):
    """采集一台还没登记的主机：元数据用「未知」，指标照样入库（会自动补资产行）。"""
    _save_credential(server_conn, server_project.slug, key)
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    hosts, _creds, _kwargs = calls[0]
    assert (hosts[0].type, hosts[0].environment) == ("未知", "未知")
    assert host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP) is not None


def test_collect_passes_decrypted_credentials_to_the_collector(server_conn, server_project, key):
    """解密后的明文只以**实参**形式交给采集器，不进日志、不进模板。"""
    _save_credential(server_conn, server_project.slug, key)
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    _hosts, credentials_by_ip, _kwargs = calls[0]
    assert credentials_by_ip[_IP].username == "root"
    assert credentials_by_ip[_IP].password == _PASSWORD


def test_collect_with_no_hosts_is_a_noop(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    outcomes = host_collect.collect_hosts(
        all_scope(), server_conn, server_project.slug, [], master_key=key
    )

    assert outcomes == []


def test_collect_rejects_out_of_scope_project(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    with pytest.raises(PermissionError):
        host_collect.collect_hosts(
            for_projects([]), server_conn, server_project.slug, [_IP], master_key=key
        )


def test_collect_rejects_blank_ips(server_conn, server_project, key):
    _save_credential(server_conn, server_project.slug, key)

    outcomes = host_collect.collect_hosts(
        all_scope(), server_conn, server_project.slug, ["", "   "], master_key=key
    )

    assert outcomes == []


# ---------- 秘密不进日志 ----------

def test_plaintext_password_never_reaches_the_logs(server_conn, server_project, key, caplog):
    """``caplog`` 级别放到 DEBUG：任何一条日志都不许出现明文密码或私钥路径。"""
    _save_credential(server_conn, server_project.slug, key)

    with caplog.at_level(logging.DEBUG):
        host_collect.collect_hosts(
            all_scope(),
            server_conn,
            server_project.slug,
            [_IP],
            master_key=key,
            collector=_fake_collector({_IP: _results(_IP, ok=0)}),
        )

    blob = "\n".join(record.getMessage() for record in caplog.records)
    assert _PASSWORD not in blob


def test_no_credentials_means_no_request_is_made(server_conn, server_project, key):
    """没配凭据时**不能**去连主机：抛 CredentialUnavailable 而不是"带着 None 试一次"。"""
    called: list = []

    with pytest.raises(host_collect.CredentialUnavailable):
        host_collect.collect_hosts(
            all_scope(),
            server_conn,
            server_project.slug,
            [_IP],
            master_key=key,
            collector=_fake_collector({}, called),
        )

    assert called == []


def test_collect_creates_asset_rows_only_for_successful_hosts(
    server_conn, server_project, key
):
    """失败的主机不该因为它"被采集过"而在资产列表里冒出来（那会污染清单）。"""
    _save_credential(server_conn, server_project.slug, key)

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP, _OTHER_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP), _OTHER_IP: _results(_OTHER_IP, ok=0)}),
    )

    assert host_dao.get_asset(all_scope(), server_conn, server_project.slug, _IP) is not None
    assert host_dao.get_asset(all_scope(), server_conn, server_project.slug, _OTHER_IP) is None


def test_collect_is_per_project(server_conn, server_project, key):
    """凭据按项目读：B 项目的凭据不该被拿来做 A 项目的采集。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    _save_credential(server_conn, server_project.slug, key, password="P@ss-alpha")
    _save_credential(server_conn, other.slug, key, password="P@ss-beta")
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        other.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    assert calls[0][1][_IP].password == "P@ss-beta"


def test_collect_hosts_skips_disabled_hosts_without_connecting(
    server_conn, server_project, key
):
    """停用主机被**服务端**拦下（不能只靠页面上不勾），且一个请求都不发。"""
    _save_credential(server_conn, server_project.slug, key)
    host_dao.upsert_asset(
        all_scope(), server_conn, server_project.slug, _IP, "应用服务器", "腾讯云", ""
    )
    host_dao.set_enabled_many(
        all_scope(), server_conn, server_project.slug, [_IP], enabled=False
    )
    calls: list = []

    outcomes = host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP)}, calls),
    )

    assert calls == [], "停用主机不该触发任何采集调用"
    assert len(outcomes) == 1
    assert outcomes[0].ok is False
    assert "停用" in outcomes[0].error
    assert host_dao.list_metrics(all_scope(), server_conn, server_project.slug, _IP) == []


def test_collect_hosts_passes_per_host_credentials(server_conn, server_project, key):
    """两台主机各自拿到自己的凭据（一台覆盖、一台回退）。"""
    _save_credential(server_conn, server_project.slug, key, password="ProjectP@ss")
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", ""
        )
    host_dao.upsert_credential_override(
        all_scope(),
        server_conn,
        server_project.slug,
        _IP,
        master_key=key,
        username="ops",
        password="HostP@ss",
        key_path=None,
    )
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP, _OTHER_IP],
        master_key=key,
        collector=_fake_collector(
            {_IP: _results(_IP), _OTHER_IP: _results(_OTHER_IP)}, calls
        ),
    )

    _hosts, credentials_by_ip, _kwargs = calls[0]
    assert credentials_by_ip[_IP].username == "ops"
    assert credentials_by_ip[_OTHER_IP].username == "root"


def test_collect_hosts_resolves_every_credential_before_dispatching(
    server_conn, server_project, key
):
    """一台主机的凭据坏掉时，**其它台也一个请求都不发**——凭据先全部解析完再派发。"""
    _save_credential(server_conn, server_project.slug, key)
    for ip in (_IP, _OTHER_IP):
        host_dao.upsert_asset(
            all_scope(), server_conn, server_project.slug, ip, "应用服务器", "腾讯云", ""
        )
    host_dao.upsert_credential_override(
        all_scope(),
        server_conn,
        server_project.slug,
        _OTHER_IP,
        master_key=core_secrets.generate_key(),  # 用另一把密钥写 → 采集时解不开
        username="ops",
        password="HostP@ss",
        key_path=None,
    )
    calls: list = []

    with pytest.raises(host_collect.CredentialUnavailable):
        host_collect.collect_hosts(
            all_scope(),
            server_conn,
            server_project.slug,
            [_IP, _OTHER_IP],
            master_key=key,
            collector=_fake_collector({_IP: _results(_IP), _OTHER_IP: _results(_OTHER_IP)}, calls),
        )

    assert calls == [], "凭据没解析完就不该派发任何采集"


def test_duplicate_ips_are_collected_once(server_conn, server_project, key):
    """手工构造的 POST 可以带一堆重复的 `ip=`：同一台主机只许采一次。

    不去重就会给同一台机器发多轮 SSH、往 `host_metrics` 灌重复行（那张表没有唯一索引兜底），
    页面上还会看到同一条结果出现好几次。
    """
    _save_credential(server_conn, server_project.slug, key)
    calls: list = []

    host_collect.collect_hosts(
        all_scope(),
        server_conn,
        server_project.slug,
        [_IP, _IP, f" {_IP} ", _OTHER_IP],
        master_key=key,
        collector=_fake_collector({_IP: _results(_IP), _OTHER_IP: _results(_OTHER_IP)}, calls),
    )

    hosts, _credentials, _kwargs = calls[0]
    assert [host.ip for host in hosts] == [_IP, _OTHER_IP], (
        f"重复（含带空格的重复）ip 应只采一次：{[host.ip for host in hosts]}"
    )


# ---------- Task 10：唯一分流点 ----------


def test_dispatch_splits_ssh_and_agent_hosts(server_conn, server_project):
    """**唯一分流点**：SSH 主机走同步采集，agent 主机只下发请求，两边互不干扰。"""
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.1", "应用服务器", "腾讯云", "")
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.2", "应用服务器", "腾讯云", "")
    agent_collect.generate_token(all_scope(), server_conn, slug, "10.0.0.2")

    collected: list[list[str]] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        collected.append(list(ips))
        return [
            host_collect.HostCollectOutcome(ip=ip, ok=True, metrics_saved=14, error=None)
            for ip in ips
        ]

    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.1", "10.0.0.2"],
        kind="manual", collector=fake_collect,
    )
    assert collected == [["10.0.0.1"]]
    assert result.pending == ["10.0.0.2"]
    assert [outcome.ip for outcome in result.outcomes] == ["10.0.0.1"]


def test_dispatch_reports_agent_hosts_without_a_token_instead_of_dropping_them(
    server_conn, server_project
):
    """方式被改成 agent 但还没生成令牌：**说出来**，不要静默消失。"""
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(
        all_scope(), server_conn, slug, "10.0.0.3", "应用服务器", "腾讯云", "",
        collection_method="agent",
    )
    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.3"], kind="manual", collector=lambda *a, **k: []
    )
    assert result.pending == []
    assert len(result.outcomes) == 1
    assert "令牌" in result.outcomes[0].error


def test_dispatch_skips_disabled_hosts_on_both_channels(server_conn, server_project):
    """停用主机**两边都不进**（SSH 不采、agent 也不下发），但仍然出一条说明。"""
    slug = server_project.slug  # 夹具返回 Project 对象
    host_dao.upsert_asset(all_scope(), server_conn, slug, "10.0.0.4", "应用服务器", "腾讯云", "")
    host_dao.set_enabled_many(all_scope(), server_conn, slug, ["10.0.0.4"], enabled=False)
    result = host_collect.dispatch_collection(
        all_scope(), server_conn, slug, ["10.0.0.4"], kind="manual", collector=lambda *a, **k: []
    )
    assert result.pending == []
    assert result.outcomes[0].error.startswith("已停用")
