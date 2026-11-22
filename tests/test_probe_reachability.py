"""S0 探针：只读、离线。TCP 用本机临时监听端口，HTTP 注入假检查函数。"""

from __future__ import annotations

import re
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import probe_server_reachability as probe  # noqa: E402

from iims_server.core import config, db_config, projects  # noqa: E402
from iims_server.core.models import Target, TargetCheck  # noqa: E402


@pytest.fixture
def closed_port():
    """占一个端口后立刻释放，得到一个几乎肯定没人监听的端口号。"""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def open_port():
    """本机真实监听端口（不涉及外网，离线可跑）。"""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    yield sock.getsockname()[1]
    sock.close()


@pytest.fixture
def projects_data(monkeypatch, tmp_path):
    """在临时数据目录里造两个项目，绝不读开发者真实数据目录（AGENTS §2 第 3 条）。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    projects.save_projects(
        [
            projects.Project(slug="proj-a", name="项目甲"),
            projects.Project(slug="proj-b", name="项目乙"),
        ]
    )
    for slug, name in (("proj-a", "甲-门户"), ("proj-b", "乙-门户")):
        config.set_active_project(slug)
        config.save_targets([Target(name=name, url=f"https://{slug}.invalid/")])
    config.set_active_project(None)
    return tmp_path


@pytest.fixture
def legacy_data(monkeypatch, tmp_path):
    """旧版布局：数据目录根下有 targets.json、没有 projects.json（v0.3 之前）。

    此时 ``projects.load_projects()`` 必然返回 []，配置却完全可用，探针必须回退探根作用域。
    """
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.save_targets([Target(name="旧版-门户", url="https://legacy.invalid/")])
    assert not (config.DATA_DIR / "projects.json").exists()
    return tmp_path


def test_tcp_probe_ok_on_listening_port(open_port):
    ok, detail = probe.tcp_probe("127.0.0.1", open_port, timeout=2.0)
    assert ok is True
    assert "可连接" in detail


def test_tcp_probe_fails_on_closed_port(closed_port):
    ok, detail = probe.tcp_probe("127.0.0.1", closed_port, timeout=1.0)
    assert ok is False
    assert "失败" in detail or "超时" in detail


def test_tcp_probe_rejects_empty_host():
    ok, detail = probe.tcp_probe("", 3306)
    assert ok is False and "未配置" in detail


def _fake_check_ok(target, *args, **kwargs):
    return TargetCheck(target=target, verdict="ok", dns_ok=True, http_status=200)


def test_probe_http_reports_ok():
    target = Target(name="门户-前端", url="https://example.invalid/")
    rows = probe.probe_http([target], _check=_fake_check_ok)
    assert len(rows) == 1
    assert rows[0].reachable is True and rows[0].kind == "http"


def test_probe_http_reports_failure_with_reason():
    target = Target(name="门户-前端", url="https://example.invalid/")

    def _fake_check(target, *args, **kwargs):
        return TargetCheck(target=target, verdict="fail", messages=["DNS 解析失败"])

    rows = probe.probe_http([target], _check=_fake_check)
    assert rows[0].reachable is False
    assert "DNS 解析失败" in rows[0].detail


def test_probe_http_skips_disabled():
    target = Target(name="停用项", url="https://example.invalid/", enabled=False)
    assert probe.probe_http([target], _check=_fake_check_ok) == []


def test_probe_http_calls_on_row_for_each_item():
    """每探完一项立刻回调，否则 46 个失败目标（每个重试 ~10s）看起来像卡死。"""
    target = Target(name="门户-前端", url="https://example.invalid/")
    seen = []
    rows = probe.probe_http(
        [target], project="proj-a", on_row=seen.append, _check=_fake_check_ok
    )
    assert seen == rows
    assert seen[0].project == "proj-a"


def test_probe_db_uses_tcp_probe_only():
    from iims_server.core.db_models import DbInstance

    calls = []

    def _fake_tcp(host, port, timeout=5.0):
        calls.append((host, port))
        return True, "TCP 可连接"

    instance = DbInstance(name="订单-MySQL", kind="mysql", host="10.0.0.5", port=3306)
    rows = probe.probe_db([instance], _probe=_fake_tcp)
    assert calls == [("10.0.0.5", 3306)]
    assert rows[0].endpoint == "10.0.0.5:3306" and rows[0].reachable is True


def test_probe_db_calls_on_row_for_each_item():
    from iims_server.core.db_models import DbInstance

    seen = []

    def _fake_tcp(host, port, timeout=5.0):
        return True, "TCP 可连接"

    instance = DbInstance(name="订单-MySQL", kind="mysql", host="10.0.0.5", port=3306)
    rows = probe.probe_db(
        [instance], project="proj-a", on_row=seen.append, _probe=_fake_tcp
    )
    assert seen == rows
    assert seen[0].project == "proj-a"


def test_summarize_counts_and_lists_failures():
    rows = [
        probe.ProbeRow("http", "a", "https://a/", True, "正常"),
        probe.ProbeRow("tcp", "b", "10.0.0.9:3306", False, "连接超时"),
    ]
    stats = probe.summarize(rows)
    assert stats["total"] == 2 and stats["ok"] == 1
    assert [row.name for row in stats["failed"]] == ["b"]


def test_format_row_ok_line_has_prefix_kind_and_project():
    row = probe.ProbeRow("http", "门户-前端", "https://a/", True, "正常", "proj-a")
    line = probe.format_row(row)
    assert line.startswith("OK  ")
    assert re.search(r"\[http\s*\]", line)
    assert "[proj-a]" in line
    assert "https://a/" in line and line.endswith("正常")


def test_format_row_fail_line_keeps_long_name_on_one_line():
    """单行格式不依赖其它行算列宽，长名称只会让行变长，不会破坏格式。"""
    long_name = "非常长的实例名称" * 20
    row = probe.ProbeRow("db", long_name, "10.0.0.9:3306", False, "连接超时", "proj-a")
    line = probe.format_row(row)
    assert line.startswith("FAIL")
    assert re.search(r"\[db\s*\]", line)
    assert "\n" not in line
    assert long_name in line and "10.0.0.9:3306" in line and line.endswith("连接超时")


def test_parse_hosts_accepts_list_and_rejects_garbage():
    assert probe._parse_hosts("10.0.0.5:3306, redis.local:6379") == [
        ("10.0.0.5", 3306),
        ("redis.local", 6379),
    ]
    with pytest.raises(SystemExit):
        probe._parse_hosts("10.0.0.5")


def test_parse_hosts_strips_ipv6_brackets():
    """[::1]:3306 的方括号不能带进 create_connection，否则会被当成 DNS 名报假故障。"""
    assert probe._parse_hosts("[::1]:3306") == [("::1", 3306)]
    with pytest.raises(SystemExit):
        probe._parse_hosts("[::1]")


def test_select_projects_rejects_unknown_slug(projects_data):
    """--project 写错时必须直接失败，不能静默什么都不探（那会被误读成"S0 通过"）。"""
    with pytest.raises(SystemExit):
        probe._select_projects("没有这个项目")


def test_main_exit_code_is_1_when_something_unreachable(monkeypatch, capsys):
    monkeypatch.setattr(probe, "probe_http", lambda *a, **k: [])
    monkeypatch.setattr(probe, "probe_db", lambda *a, **k: [])
    monkeypatch.setattr(probe, "tcp_probe", lambda host, port, timeout=5.0: (False, "连接失败：拒绝"))
    assert probe.main(["--skip-http", "--skip-db", "--hosts", "10.0.0.9:3306"]) == 1
    assert "不可达清单" in capsys.readouterr().out


def test_main_exit_code_is_2_when_nothing_probed(capsys):
    """两个 --skip 且没有 --hosts 时必须退 2。

    结论走 stdout（这是运行结论，不是警告——`> log` 不能把它丢掉）。
    这种退化调用**根本没读配置**，所以不能说"已检查…根作用域"（那是假话）。
    """
    assert probe.main(["--skip-http", "--skip-db"]) == 2
    captured = capsys.readouterr()
    assert "S0 结论" in captured.out and "--skip-" in captured.out
    assert "根作用域" not in captured.out
    assert "S0 结论" not in captured.err


def test_main_data_dir_reads_the_given_directory(tmp_path, monkeypatch, capsys):
    """--data-dir 必须真的改变读取位置，而不是只打印。

    背景（真实踩过）：候选机上把配置拷到别处后，若不显式指定目录，探针会去读平台默认目录——
    而那里可能正好有一份陈旧（甚至生产）配置，于是悄悄探了一批不相干的目标。
    """
    copied = tmp_path / "copied"
    copied.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", copied)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.save_targets([Target(name="拷来的-门户", url="https://copied.invalid/")])

    # 把进程的默认目录指到"另一个"地方，证明命中的确实是 --data-dir 指定的那份
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", elsewhere)
    monkeypatch.setattr(db_config, "DATA_DIR", elsewhere)

    seen: list[str] = []

    def _fake_probe_http(targets, **kwargs):
        names = [target.name for target in targets]
        seen.extend(names)
        return [probe.ProbeRow("http", name, "https://x.invalid/", True, "正常") for name in names]

    monkeypatch.setattr(probe, "probe_http", _fake_probe_http)
    monkeypatch.setattr(probe, "probe_db", lambda *a, **k: [])

    assert probe.main(["--data-dir", str(copied), "--skip-db"]) == 0
    assert seen == ["拷来的-门户"]
    assert str(copied) in capsys.readouterr().out  # 启动行要打印真实读取的目录


def test_main_data_dir_must_exist(tmp_path):
    """目录不存在时硬失败：否则 core 会回退到 46 个内置目标，等于静默探错东西。"""
    with pytest.raises(SystemExit):
        probe.main(["--data-dir", str(tmp_path / "nope"), "--skip-db"])


def test_main_exit_code_is_2_when_config_read_but_empty(legacy_data, capsys):
    """非退化情形：配置确实读到了，只是里面没有启用的目标——结论要说明查过哪些作用域。"""
    config.save_targets([])  # 旧版根作用域里的清单是空的
    assert probe.main(["--skip-db"]) == 2
    captured = capsys.readouterr()
    assert "S0 结论" in captured.out and "根作用域" in captured.out
    assert "S0 结论" not in captured.err


def test_main_exit_code_is_0_when_all_reachable(open_port, capsys):
    host = f"127.0.0.1:{open_port}"
    assert probe.main(["--skip-http", "--skip-db", "--hosts", host]) == 0
    assert "S0 结论：全部可达" in capsys.readouterr().out


def test_main_probes_every_project_and_restores_active(projects_data, monkeypatch, capsys):
    """D1：默认遍历所有已登记项目（S0 出口标准是"46 个全通"），且用完还原 ACTIVE_PROJECT。"""
    seen = []

    def _fake_probe_http(targets, *, project="", on_row=None, **kwargs):
        seen.append((project, config.ACTIVE_PROJECT, [t.name for t in targets]))
        rows = [probe.ProbeRow("http", t.name, t.url, True, "正常", project) for t in targets]
        for row in rows:
            if on_row is not None:
                on_row(row)
        return rows

    monkeypatch.setattr(probe, "probe_http", _fake_probe_http)
    config.set_active_project("proj-b")  # 探针之前是"另一个项目"，跑完必须还原它

    assert probe.main(["--skip-db"]) == 0
    assert [item[0] for item in seen] == ["proj-a", "proj-b"]
    assert seen[0][1] == "proj-a" and seen[1][1] == "proj-b"  # 探测时确实切到了对应项目
    assert seen[0][2] == ["甲-门户"] and seen[1][2] == ["乙-门户"]
    assert config.ACTIVE_PROJECT == "proj-b"
    out = capsys.readouterr().out
    assert "[proj-a]" in out and "[proj-b]" in out


def test_main_project_flag_limits_to_one_project(projects_data, monkeypatch, capsys):
    seen = []

    def _fake_probe_http(targets, *, project="", on_row=None, **kwargs):
        seen.append(project)
        rows = [probe.ProbeRow("http", "占位", "https://x.invalid/", True, "正常", project)]
        if on_row is not None:
            on_row(rows[0])
        return rows

    monkeypatch.setattr(probe, "probe_http", _fake_probe_http)
    assert probe.main(["--skip-db", "--project", "proj-b"]) == 0
    assert seen == ["proj-b"]
    out = capsys.readouterr().out
    assert "[proj-b]" in out and "[proj-a]" not in out


def test_select_projects_falls_back_to_root_scope_without_registry(legacy_data):
    """旧版布局：一个项目都没登记时返回 [""]（空串 = 不切项目、探当前/根作用域）。"""
    assert probe._select_projects("") == [""]
    with pytest.raises(SystemExit):
        probe._select_projects("proj-a")  # 显式点名未登记项目仍要硬失败，不回退


def test_scope_header_shows_enabled_counts_and_empty_scope():
    assert probe._scope_header("项目 p-0001", http_total=12, db_total=3) == (
        "—— 项目 p-0001（将探测 HTTP 12 / DB 3）——"
    )
    assert probe._scope_header("项目 p-0001", http_total=0, db_total=0) == (
        "—— 项目 p-0001（没有启用中的目标）——"
    )
    assert probe._scope_header("项目 p-0001", http_total=5, db_total=None) == (
        "—— 项目 p-0001（将探测 HTTP 5）——"
    )


def test_main_probes_legacy_root_scope_exactly_once(legacy_data, monkeypatch, capsys):
    """旧版布局（根 targets.json、无 projects.json）必须被探测，而不是拒绝并退 2。

    且根作用域恰好探一次、不切任何项目、跑完 ACTIVE_PROJECT 原样保留。
    """
    seen = []
    switches = []
    real_set = config.set_active_project

    def _spy_set(slug):
        switches.append(slug)
        real_set(slug)

    def _fake_probe_http(targets, *, project="", on_row=None, **kwargs):
        seen.append((project, config.ACTIVE_PROJECT, [t.name for t in targets]))
        rows = [probe.ProbeRow("http", t.name, t.url, True, "正常", project) for t in targets]
        for row in rows:
            if on_row is not None:
                on_row(row)
        return rows

    monkeypatch.setattr(config, "set_active_project", _spy_set)
    monkeypatch.setattr(probe, "probe_http", _fake_probe_http)

    assert probe.main(["--skip-db"]) == 0
    assert seen == [("", None, ["旧版-门户"])]  # 只探一次根作用域，且探测时未切项目
    assert [slug for slug in switches if slug] == []
    assert config.ACTIVE_PROJECT is None
    out = capsys.readouterr().out
    assert "旧版布局（根作用域）" in out and "将探测 HTTP 1" in out
    assert f"数据目录 {config.DATA_DIR}" in out


def test_main_legacy_root_scope_failure_returns_1(legacy_data, monkeypatch, capsys):
    def _fake_probe_http(targets, *, project="", on_row=None, **kwargs):
        row = probe.ProbeRow(
            "http", "旧版-门户", "https://legacy.invalid/", False, "接口异常", project
        )
        if on_row is not None:
            on_row(row)
        return [row]

    monkeypatch.setattr(probe, "probe_http", _fake_probe_http)
    assert probe.main(["--skip-db"]) == 1
    assert "不可达清单" in capsys.readouterr().out


def test_compact_detail_drops_retry_noise_and_truncates():
    """汇总清单只留最后一段失败原因：46 个失败目标照抄全部重试文本就没人看了。"""
    noisy = (
        "第 1 次尝试失败：连接失败/无法访问：boom，5 秒后重试...；"
        "第 2 次尝试失败：连接失败/无法访问：boom，5 秒后重试...；"
        "接口异常（3 次尝试均失败）：连接失败/无法访问：boom"
    )
    assert probe._compact_detail(noisy) == "接口异常（3 次尝试均失败）：连接失败/无法访问：boom"
    assert probe._compact_detail("DNS 解析失败") == "DNS 解析失败"
    assert probe._compact_detail("") == ""
    long_text = "x" * 400
    compacted = probe._compact_detail(long_text, limit=50)
    assert len(compacted) == 50 and compacted.endswith("…")


def test_format_row_accepts_detail_override():
    """进度行与汇总清单共用同一个行格式，只是详情可以换（清单用压过的）。"""
    row = probe.ProbeRow("http", "门户-前端", "https://a.invalid/", False, "很长很长的原始详情")
    assert "很长很长的原始详情" in probe.format_row(row)
    assert probe.format_row(row, detail="压过的") .endswith("压过的")
