# tests/test_server_ssh_collector.py
"""SSH 采集层（`iims_server/collector/ssh_collector.py`）：清单、换算、成败判定、失败上报。

**绝不连真网**（AGENTS.md §2 第 2 条）：全部用例用假 SSH 客户端，通过
``monkeypatch.setattr(ssh_collector, "_open_ssh_client", ...)`` 注入。生产代码里那个工厂
是**唯一**的 SSH 构造点（它顺带集中了 ``AutoAddPolicy`` 这个安全取舍），所以测试不必去
伪造 ``paramiko`` 的 API 形状。

本文件回归规划 §0 里 4 条真实的采集缺陷：

- M3 ``disk_capacity_tb`` 恒为 0（把 ``df -h`` 的 ``500G`` 当 500 再除以 1024）；
- M4 ``memory_capacity_gb`` 用 KiB 当 GB（16 GiB 机器报 **16384**，差 1024 倍）；
- M5 任何非空 stderr 都被当成失败（``systemctl`` 的告警会让"已部署应用"常年 fail）；
- M6 ``collect_all_hosts`` 吞掉线程异常，失败主机既不进结果也不计数。

另外补一条原实现必错的语义：``over_80_partitions`` 在**健康主机**上本来就该输出空——
旧逻辑把"空输出"一律判成失败，于是每台正常机器都挂着一条"采集失败: 无输出"。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from iims_server.collector import ssh_collector as sc
from iims_server.collector.ssh_collector import CollectCredentials

#: 16 个指标的**期望名单**（顺序即采集顺序）。这张表是刻意的硬编码：
#: 它让"顺手删/加一个指标"变成红灯，而不是悄悄改变报告口径。
EXPECTED_METRICS = (
    "system_type",
    "kernel_version",
    "cpu_cores",
    "memory_capacity_gb",
    "disk_capacity_tb",
    "deployed_apps",
    "autostart_missing",
    "cpu_usage",
    "memory_usage",
    "disk_usage",
    "inode_usage",
    "cpu_loadavg",
    "cpu_loadavg_5",
    "cpu_loadavg_15",
    "partition_usage",
    "over_80_partitions",
)

#: 1 GiB（字节）
_GIB = 1024**3


def _spec(name: str) -> sc.MetricSpec:
    return next(s for s in sc.COLLECTION_COMMANDS if s.name == name)


def _command_of(name: str) -> str:
    return _spec(name).command


# ---------- 假 SSH 客户端 ----------


class _FakeChannel:
    """``stdout`` 的角色：既要 ``.read()`` 又要 ``.channel.recv_exit_status()``。"""

    def __init__(self, data: bytes, exit_code: int) -> None:
        self._data = data
        self.channel = self
        self._exit_code = exit_code

    def read(self) -> bytes:
        return self._data

    def recv_exit_status(self) -> int:
        return self._exit_code


class _FakeSSHClient:
    """按命令文本查表返回 (stdout, stderr, exit_code)；查不到就返回空+退出码 0。"""

    def __init__(
        self,
        responses: dict[str, tuple[str, str, int]] | None = None,
        connect_error: Exception | None = None,
    ) -> None:
        self.responses = responses or {}
        self.connect_error = connect_error
        self.connect_kwargs: dict[str, object] = {}
        self.executed: list[tuple[str, int | None]] = []
        self.closed = False
        self.host_key_policy: object | None = None

    def set_missing_host_key_policy(self, policy: object) -> None:
        self.host_key_policy = policy

    def connect(self, **kwargs: object) -> None:
        self.connect_kwargs = kwargs
        if self.connect_error is not None:
            raise self.connect_error

    def exec_command(self, command: str, timeout: int | None = None):
        self.executed.append((command, timeout))
        stdout, stderr, code = self.responses.get(command, ("", "", 0))
        return None, _FakeChannel(stdout.encode(), code), _FakeChannel(stderr.encode(), 0)

    def close(self) -> None:
        self.closed = True


def _client_factory(client: _FakeSSHClient):
    def _open() -> _FakeSSHClient:
        return client

    return _open


def _default_responses(**overrides: str) -> dict[str, tuple[str, str, int]]:
    """给 16 条命令都造一个"成功且有输出"的默认响应，再按指标名覆盖。"""
    responses: dict[str, tuple[str, str, int]] = {}
    for spec in sc.COLLECTION_COMMANDS:
        responses[spec.command] = ("1" if spec.is_numeric else "ok", "", 0)
    for name, stdout in overrides.items():
        responses[_command_of(name)] = (stdout, "", 0)
    return responses


# ---------- 清单 ----------

def test_collection_specs_are_the_sixteen_documented_metrics():
    assert tuple(s.name for s in sc.COLLECTION_COMMANDS) == EXPECTED_METRICS
    assert len({s.name for s in sc.COLLECTION_COMMANDS}) == 16


def test_every_spec_has_a_unique_chinese_label_and_a_command():
    """标签由**采集清单**提供，前端不再手抄第二份指标清单（规划 §0 的 F13）。"""
    labels = [s.label for s in sc.COLLECTION_COMMANDS]
    assert all(labels), "有指标没写中文标签"
    assert len(set(labels)) == 16
    assert all(s.command.strip() for s in sc.COLLECTION_COMMANDS)


def test_six_text_metrics_and_ten_numeric():
    """6 个文本指标（系统/内核/已部署应用/未设开机自启/各分区使用率/超阈值分区）+ 10 个数值指标。

    这个 6/10 的划分是**契约**：文本走 ``text_value``、数值走 ``value``，前端与报告都据此
    分派（拿不到的指标显示「-」，绝不用 0 冒充）。
    """
    text = [s.name for s in sc.COLLECTION_COMMANDS if not s.is_numeric]
    numeric = [s.name for s in sc.COLLECTION_COMMANDS if s.is_numeric]
    assert text == [
        "system_type",
        "kernel_version",
        "deployed_apps",
        "autostart_missing",
        "partition_usage",
        "over_80_partitions",
    ]
    assert len(numeric) == 10


def test_only_the_generated_metrics_allow_empty_output():
    """只有"本来就可能是空"的两个指标允许空输出（健康主机没有超阈值分区）。"""
    assert {s.name for s in sc.COLLECTION_COMMANDS if s.allow_empty} == {
        "deployed_apps",
        "over_80_partitions",
        "autostart_missing",
    }


def test_over_threshold_command_is_built_from_the_single_threshold_constant():
    """80 这个数只能有一处（规划 §0 的 F12）：命令由常量生成，UI 也读同一个常量。"""
    assert sc.HOST_DISK_WARN_PERCENT == 80
    assert f"$5+0>{sc.HOST_DISK_WARN_PERCENT} " in _command_of("over_80_partitions")


# ---------- 单位换算（M3 / M4）----------

def test_memory_capacity_is_gib_not_mib(monkeypatch):
    """``free -b`` 的字节数换算成 GiB（旧实现把 KiB 当 GB，16 GiB 报成 16384）。"""
    client = _FakeSSHClient(_default_responses(memory_capacity_gb=str(16 * _GIB)))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["memory_capacity_gb"].value == pytest.approx(16.0)
    assert "free -b" in _command_of("memory_capacity_gb")


def test_disk_capacity_is_tb_not_zero(monkeypatch):
    """``df -B1`` 的字节数换算成 TB；旧实现（``df -h`` 的 ``500G`` ÷ 1024）恒为 0。"""
    client = _FakeSSHClient(_default_responses(disk_capacity_tb=str(500 * _GIB)))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["disk_capacity_tb"].value == pytest.approx(500 / 1024, abs=1e-6)
    assert _spec("disk_capacity_tb").scale == pytest.approx(1 / 1024**4)


def test_600_gib_disk_is_about_half_a_tb(monkeypatch):
    """单位换算的"量级"断言：500 GiB 必须落在 0.4–0.6 TB，0 和 500 都要被判错。"""
    client = _FakeSSHClient(_default_responses(disk_capacity_tb=str(500 * _GIB)))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert 0.4 < results["disk_capacity_tb"].value < 0.6


def test_three_loadavg_metrics_parse_proc_loadavg_fields(monkeypatch):
    """AC1：/proc/loadavg 的 $1/$2/$3 分别落到三个负载指标且数值正确（两位小数精度内）。"""
    client = _FakeSSHClient(
        _default_responses(
            cpu_loadavg="0.64",
            cpu_loadavg_5="0.97",
            cpu_loadavg_15="0.96",
        )
    )
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "db", "云"))}

    assert results["cpu_loadavg"].value == pytest.approx(0.64)
    assert results["cpu_loadavg_5"].value == pytest.approx(0.97)
    assert results["cpu_loadavg_15"].value == pytest.approx(0.96)
    # 命令分别取 /proc/loadavg 的不同字段
    assert _command_of("cpu_loadavg").endswith("'{print $1}' /proc/loadavg")
    assert _command_of("cpu_loadavg_5").endswith("'{print $2}' /proc/loadavg")
    assert _command_of("cpu_loadavg_15").endswith("'{print $3}' /proc/loadavg")


# ---------- 成败判定（M5）----------

def test_nonzero_exit_code_is_a_failure(monkeypatch):
    responses = _default_responses()
    responses[_command_of("cpu_usage")] = ("", "bash: top: command not found", 127)
    client = _FakeSSHClient(responses)
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["cpu_usage"].value is None
    assert "top: command not found" in results["cpu_usage"].error


def test_zero_exit_with_stderr_warning_is_a_success(monkeypatch):
    """退出码 0 时 stderr 只是告警，不算失败（旧实现 ``if stderr`` 让它常年 fail）。"""
    responses = _default_responses(deployed_apps="nginx.service\nmysqld.service")
    responses[_command_of("deployed_apps")] = (
        "nginx.service\nmysqld.service",
        "Warning: some services could not be listed",
        0,
    )
    client = _FakeSSHClient(responses)
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["deployed_apps"].error is None
    assert "nginx.service" in results["deployed_apps"].text_value


def test_over_threshold_metric_accepts_empty_output(monkeypatch):
    """健康主机没有超 80% 的分区 → 空输出是**正常结果**，不是"采集失败: 无输出"。"""
    client = _FakeSSHClient(_default_responses(over_80_partitions=""))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["over_80_partitions"].error is None
    assert results["over_80_partitions"].text_value == ""


def test_numeric_metric_with_empty_output_is_a_failure(monkeypatch):
    client = _FakeSSHClient(_default_responses(cpu_usage=""))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["cpu_usage"].error is not None
    assert "无输出" in results["cpu_usage"].error


def test_unparsable_numeric_output_is_a_failure(monkeypatch):
    client = _FakeSSHClient(_default_responses(cpu_cores="not-a-number"))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["cpu_cores"].error is not None
    assert "无法解析数值" in results["cpu_cores"].error


def test_long_text_values_are_truncated(monkeypatch):
    """文本指标的输出要截断（``systemctl`` 在大机器上能吐几十 KB，天天存库不合适）。"""
    huge = "\n".join(f"svc-{i}.service" for i in range(5000))
    client = _FakeSSHClient(_default_responses(deployed_apps=huge))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    text = results["deployed_apps"].text_value
    assert len(text) <= sc.MAX_TEXT_CHARS + len(sc.TRUNCATED_MARKER)
    assert text.endswith(sc.TRUNCATED_MARKER)


# ---------- 连接层 ----------

def test_connect_failure_marks_all_sixteen_metrics(monkeypatch):
    client = _FakeSSHClient(connect_error=OSError("Connection refused"))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))

    assert len(results) == len(sc.COLLECTION_COMMANDS)
    assert [r.metric for r in results] == list(EXPECTED_METRICS)
    assert all(r.error for r in results)
    assert "Connection refused" in results[0].error
    assert client.closed, "连接失败也必须 close（否则会漏文件描述符）"


def test_connect_uses_short_timeouts(monkeypatch):
    """快失败是"同步采集能成立"的前提（规划 §6.4）：连接 5s、单命令 10s。"""
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))

    assert sc.COLLECT_CONNECT_TIMEOUT == 5
    assert sc.COLLECT_COMMAND_TIMEOUT == 10
    assert client.connect_kwargs["timeout"] == 5
    assert client.connect_kwargs["banner_timeout"] == 5
    assert all(timeout == 10 for _, timeout in client.executed)


def test_client_gets_autoadd_policy(monkeypatch):
    """host key 采用 TOFU（首次连接自动信任）：这是**有意**的取舍，用例钉住它。"""
    import paramiko

    monkeypatch.setattr(sc.paramiko, "SSHClient", lambda: _FakeSSHClient(_default_responses()))
    opened = sc._open_ssh_client()

    assert isinstance(opened.host_key_policy, paramiko.AutoAddPolicy)


# ---------- 批量采集（M6）----------

def _hosts(*ips: str) -> list[sc.HostInfo]:
    return [sc.HostInfo(ip, "应用服务器", "腾讯云") for ip in ips]


def _creds_for(*ips: str, username: str = "root") -> dict[str, CollectCredentials]:
    """给这几台主机各造一份"密码登录"的凭据（按台取凭据的最低配数据）。"""
    return {
        ip: CollectCredentials(username=username, password="pw", key_path=None) for ip in ips
    }


def test_collect_all_hosts_covers_every_host(monkeypatch):
    """每台主机都要在结果里（旧实现会静默丢掉抛异常的那台）。"""
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))
    hosts = _hosts("10.0.0.1", "10.0.0.2", "10.0.0.3")

    results = sc.collect_all_hosts(hosts, _creds_for("10.0.0.1", "10.0.0.2", "10.0.0.3"))

    assert set(results) == {h.ip for h in hosts}


def test_collect_all_hosts_reports_hosts_that_raise(monkeypatch):
    """某台主机在采集期抛异常：它必须带着全部 error 结果出现在报表里。"""
    def _boom(host, *args, **kwargs):
        if host.ip == "10.0.0.2":
            raise RuntimeError("线程里炸了")
        return [sc.MetricResult(ip=host.ip, metric=m, value=1.0) for m in EXPECTED_METRICS]

    monkeypatch.setattr(sc, "collect_host_metrics", _boom)

    results = sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1", "10.0.0.2"))

    assert len(results["10.0.0.2"]) == len(sc.COLLECTION_COMMANDS)
    assert all("线程里炸了" in (r.error or "") for r in results["10.0.0.2"])
    # 成功的那台不受影响
    assert all(r.error is None for r in results["10.0.0.1"])


def test_collect_all_hosts_respects_time_budget(monkeypatch):
    """预算用尽后**不再派发**，未采集的主机以明确原因上报（而不是静默缺失）。"""
    called: list[str] = []

    def _slow(host, *args, **kwargs):
        called.append(host.ip)
        return [sc.MetricResult(ip=host.ip, metric=m, value=1.0) for m in EXPECTED_METRICS]

    monkeypatch.setattr(sc, "collect_host_metrics", _slow)

    results = sc.collect_all_hosts(
        _hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1", "10.0.0.2"), budget_seconds=0
    )

    assert called == [], "预算为 0 时不该派发任何主机"
    assert set(results) == {"10.0.0.1", "10.0.0.2"}
    assert all("时间预算" in (r.error or "") for r in results["10.0.0.1"])
    assert len(results["10.0.0.1"]) == len(sc.COLLECTION_COMMANDS)


def test_collect_all_hosts_returns_empty_for_no_hosts():
    assert sc.collect_all_hosts([], {}) == {}


def test_collect_all_hosts_uses_each_hosts_own_credentials(monkeypatch):
    """每台主机用**各自**的凭据（旧签名是"一套凭据给所有主机"）。

    ``_open_ssh_client`` 不带参数，所以只能按调用顺序收集客户端，再看每台主机
    ``connect()`` 时用的用户名——断言"两个用户名都出现过"，而不是"只有其中一个"。
    """
    opened: list[_FakeSSHClient] = []

    def _open() -> _FakeSSHClient:
        client = _FakeSSHClient(_default_responses())
        opened.append(client)
        return client

    monkeypatch.setattr(sc, "_open_ssh_client", _open)

    creds = {
        "10.0.0.1": CollectCredentials(username="alice", password="pw-a", key_path=None),
        "10.0.0.2": CollectCredentials(username="bob", password="pw-b", key_path=None),
    }
    sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), creds, max_workers=1)

    seen = {client.connect_kwargs["username"] for client in opened}
    assert seen == {"alice", "bob"}, f"每台主机该用各自的用户名，实际只见到 {seen}"


def test_collect_all_hosts_fails_hosts_without_credentials(monkeypatch):
    """映射里缺凭据的主机单独失败，**不影响**其它主机，也不去连它。"""
    opened: list[_FakeSSHClient] = []

    def _open():
        client = _FakeSSHClient(_default_responses())
        opened.append(client)
        return client

    monkeypatch.setattr(sc, "_open_ssh_client", _open)

    results = sc.collect_all_hosts(_hosts("10.0.0.1", "10.0.0.2"), _creds_for("10.0.0.1"))

    assert all(r.error is None for r in results["10.0.0.1"])
    assert len(results["10.0.0.2"]) == len(sc.COLLECTION_COMMANDS)
    assert all("凭据" in (r.error or "") for r in results["10.0.0.2"])
    # ⚠️ 核心不变量是"**不去连它**"：只断言指标条数不够——"先连上再失败"的实现也能满足
    # 上面三条。缺凭据的主机必须在 `collect_host_metrics`（也就是建连）**之前**就被拦下，
    # 所以"只开了一个客户端"才是这条用例真正要钉的东西。
    assert len(opened) == 1, f"只有 1 台主机有凭据，却开了 {len(opened)} 个 SSH 客户端"


# ---------- v7：主机级 SSH 端口 ----------


def test_collect_host_metrics_passes_port_through_to_sshclient(monkeypatch):
    """``collect_host_metrics(..., port=2222)`` → ``client.connect(..., port=2222)``。

    SSH 端口是 v7 起的新参数：覆盖行里填了非 22 端口时，``CollectCredentials.ssh_port``
    把它带进采集器、再传给 paramiko。这条用例钉"端口不丢"——不会被忘在某个 helper 里。
    """
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    sc.collect_host_metrics(
        sc.HostInfo("10.0.0.1", "应用服务器", "腾讯云"),
        username="ops",
        password="P",
        key_filename=None,
        port=2222,
    )

    assert client.connect_kwargs["port"] == 2222


def test_collect_host_metrics_defaults_to_port_22(monkeypatch):
    """不传 ``port`` → 0 → paramiko 默认（22）。这是历史行为的护栏：传 ``port=0``
    与不传等价，与 paramiko 的 ``port`` 形参同语义。
    """
    client = _FakeSSHClient(_default_responses())
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用服务器", "腾讯云"))

    # paramiko 的 ``port`` 形参默认 22，但 ``collect_host_metrics`` 总是**显式**传
    # ``port=0``（``or host.ssh_port`` 兜底后）；paramiko 收到 0 也按 22 处理。
    assert client.connect_kwargs.get("port") == 0, (
        "未传 port 时显式传 0 → paramiko 按默认 22 处理；这条用例钉住显式传 0"
    )


def test_collect_all_hosts_propagates_credential_port(monkeypatch):
    """``collect_all_hosts`` 把 ``credentials.ssh_port`` 传给 ``collect_host_metrics``。

    优先级：覆盖里的端口 > 主机静态信息里的端口；都没有（都 0）→ 0（paramiko 默认 22）。
    """
    opened: list[_FakeSSHClient] = []

    def _open():
        client = _FakeSSHClient(_default_responses())
        opened.append(client)
        return client

    monkeypatch.setattr(sc, "_open_ssh_client", _open)

    hosts = [
        sc.HostInfo("10.0.0.1", "应用服务器", "腾讯云", ssh_port=0),  # 默认
        sc.HostInfo("10.0.0.2", "应用服务器", "腾讯云", ssh_port=8022),  # 主机级
    ]
    creds = {
        # 主机 1 凭据里设了 2222 → 用 2222
        "10.0.0.1": CollectCredentials(username="root", password="p", key_path=None, ssh_port=2222),
        # 主机 2 凭据里没设（0）→ 用主机级的 8022
        "10.0.0.2": CollectCredentials(username="root", password="p", key_path=None, ssh_port=0),
    }
    sc.collect_all_hosts(hosts, creds)

    # ``_FakeSSHClient`` 不存 host 属性——只能按打开顺序与"对 _FakeSSHClient 的
    # connect_kwargs 做断言"两个索引拼起来：先开 10.0.0.1、后开 10.0.0.2，
    # 所以 ``opened[0].connect_kwargs["port"] == 2222``，依此类推。
    assert opened[0].connect_kwargs.get("port") == 2222, "主机 1 用覆盖里设的 2222"
    assert opened[1].connect_kwargs.get("port") == 8022, "主机 2 用主机静态信息里的 8022"


# ---------- 第 7 个指标：未设开机自启（运行中但 is-enabled=disabled）----------


def test_autostart_command_is_posix_and_always_exits_zero():
    """命令末尾必须有 `; true`。

    **承重**：采集层"成败看退出码"（本模块 docstring 第 3 条），而 `while read … done` 的退出码
    是**循环体最后一次执行**的状态——最后一台服务恰好不是 disabled 时整条命令返回非 0，
    于是**健康主机被判成采集失败**（随机复现）。这条用例把它钉死。

    同时钉住"不许用 bash 专有语法"：`exec_command` 的执行环境不保证 bash，
    进程替换 `<(...)` 在 `sh` 下直接语法错。
    """
    command = _command_of("autostart_missing")
    assert command.rstrip().endswith("; true")
    assert "systemctl is-enabled" in command
    assert "<(" not in command and ">(" not in command


def test_autostart_metric_accepts_empty_output(monkeypatch):
    """一台服务都配好了自启 ⇒ 空输出是**正常结果**，不是"采集失败: 无输出"。"""
    client = _FakeSSHClient(_default_responses(autostart_missing=""))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert results["autostart_missing"].error is None
    assert results["autostart_missing"].text_value == ""


def test_autostart_metric_keeps_the_service_list(monkeypatch):
    client = _FakeSSHClient(_default_responses(autostart_missing="redis.service\npos-push.service"))
    monkeypatch.setattr(sc, "_open_ssh_client", _client_factory(client))

    results = {r.metric: r for r in sc.collect_host_metrics(sc.HostInfo("10.0.0.1", "应用", "云"))}

    assert "pos-push.service" in results["autostart_missing"].text_value


# ---------- 解析口径公开化（两条采集通道共用一份实现） ----------


def test_parse_metric_output_is_public_and_matches_the_shared_spec():
    """两条采集通道（SSH / 主机上报）必须共用**同一个**解析函数。

    口径漂移的现实形态：上报通道自己写一份 float/空输出判定，于是"SSH 算失败、上报算成功"，
    同一台机器换条通道结论就变了。这条用例钉住"只有一个解析函数"。
    """
    spec = _spec("cpu_cores")
    ok = sc.parse_metric_output("10.0.0.1", spec, "8", "", 0)
    assert (ok.metric, ok.value, ok.text_value, ok.error) == ("cpu_cores", 8.0, None, None)

    # 空输出（且 allow_empty=False）算失败；stderr 非空但退出码 0 **不算**失败
    assert sc.parse_metric_output("10.0.0.1", spec, "", "warning: x", 0).error == "采集失败: 无输出"
    assert sc.parse_metric_output("10.0.0.1", spec, "8", "warning: x", 0).error is None

    # 传输层失败用 exit_code=None 表达（与 SSH 通道同语义）
    assert "采集失败" in sc.parse_metric_output("10.0.0.1", spec, "", "boom", None).error


def test_metric_scale_is_applied_by_the_parser_not_the_caller():
    """单位换算发生在解析层（`MetricSpec.scale`）——上报通道不许自己乘一遍。"""
    spec = _spec("memory_capacity_gb")
    result = sc.parse_metric_output("10.0.0.1", spec, str(16 * 1024**3), "", 0)
    assert result.value == 16.0
