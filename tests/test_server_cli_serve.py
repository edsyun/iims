# tests/test_server_cli_serve.py
"""`serve` 子命令：argparse 契约、双来源取值、单 worker 硬约束（全部离线，不真正起服）。

**双来源取值规则**（计划 §2.2）：CLI ``--host``/``--port`` > ``IIMS_LISTEN_*`` 环境变量 > 默认
(``127.0.0.1`` / ``DEFAULT_LISTEN_PORT``)。所以 **argparse 层的默认值是 `None`**（"没传就用环境变量兜"），
真正的回退发生在 ``_serve_host()`` / ``_serve_port()`` 里——本文件按这个分层断言，
不要断言 ``parsed.port == DEFAULT_LISTEN_PORT``（那会把环境变量覆盖能力测没）。
"""

from __future__ import annotations

import pytest


def _cli():
    """取 cli 模块（并确保 server extra 已装）。"""
    pytest.importorskip("uvicorn")  # noqa: F841  提前失败，避免没装 server extra 时报错
    from iims_server import cli

    return cli


def test_cli_serve_parses_and_defers_host_port_to_env(capsys):
    """argparse 层：四个 flag 都在，且 host/port/log_level **保持 `None`**（回退交给取值函数）。"""
    cli = _cli()
    parsed = cli._build_parser().parse_args(["serve"])
    assert parsed.command == "serve"
    assert parsed.host is None
    assert parsed.port is None
    assert parsed.workers == 1
    # log_level 与 host/port 同一条分层规则（2026-11-08 日志设计）：argparse 默认 None，
    # 没传就由 _serve_log_level 用 IIMS_LOG_LEVEL 兜底（没有环境变量时回 info）
    assert parsed.log_level is None
    assert cli._serve_log_level(parsed) == "info"


def test_serve_host_and_port_fall_back_to_defaults(monkeypatch):
    """没有 CLI 参数、没有环境变量 → 回环 + ``DEFAULT_LISTEN_PORT``（本机裸跑默认只听回环）。"""
    cli = _cli()
    monkeypatch.delenv("IIMS_LISTEN_HOST", raising=False)
    monkeypatch.delenv("IIMS_LISTEN_PORT", raising=False)
    parsed = cli._build_parser().parse_args(["serve"])
    assert cli._serve_host(parsed) == "127.0.0.1"
    # 从 cli 模块取常量，断言硬编码值随常量同步
    from iims_server.cli import DEFAULT_LISTEN_PORT

    assert cli._serve_port(parsed) == DEFAULT_LISTEN_PORT


def test_serve_host_and_port_take_env_then_cli_wins(monkeypatch):
    """环境变量可覆盖默认；CLI 参数压过环境变量（计划 §2.2 的优先级表）。"""
    cli = _cli()
    monkeypatch.setenv("IIMS_LISTEN_HOST", "0.0.0.0")   # 容器 entrypoint 的用法
    monkeypatch.setenv("IIMS_LISTEN_PORT", "9000")
    parsed = cli._build_parser().parse_args(["serve"])
    assert cli._serve_host(parsed) == "0.0.0.0"
    assert cli._serve_port(parsed) == 9000

    parsed_cli = cli._build_parser().parse_args(
        ["serve", "--host", "127.0.0.1", "--port", "8123"]
    )
    assert cli._serve_host(parsed_cli) == "127.0.0.1"
    assert cli._serve_port(parsed_cli) == 8123


def test_cli_serve_rejects_multi_worker(capsys):
    """`serve --workers 2` 退 1 + 中文提示（server-ops.md §6 的单 worker 硬约束）。"""
    cli = _cli()
    assert cli.main(["serve", "--workers", "2"]) == 1
    output = capsys.readouterr().err
    assert "单 worker" in output or "约束" in output


def test_cli_serve_unknown_suboption_exits_2(capsys):
    """`serve --frobnicate` 退 2（argparse 自己处理）。"""
    cli = _cli()
    assert cli.main(["serve", "--frobnicate"]) == 2


def test_cli_serve_default_workers_is_one(capsys):
    """不带 --workers 时默认值是 1（合法值，不会触发拒绝）。"""
    cli = _cli()
    parsed = cli._build_parser().parse_args(["serve"])
    assert parsed.workers == 1


def test_cli_serve_listed_in_usage(capsys):
    """`iims-server --help` 输出含 serve 命令。"""
    from iims_server import cli

    assert cli.main(["--help"]) == 0
    output = capsys.readouterr().out
    assert "serve" in output


def test_cli_serve_help_lists_all_flags(capsys):
    """serve 子命令必须包含计划 §2.2 要求的四个 flag。"""
    cli = _cli()
    parsed = cli._build_parser().parse_args(["serve"])
    for name in ("host", "port", "workers", "log_level"):
        assert hasattr(parsed, name), name


def test_serve_subcommand_in_commands_dict():
    """serve 必须在 _COMMANDS 中（main() 路由到它）。"""
    from iims_server import cli

    assert "serve" in cli._COMMANDS


def test_serve_subcommand_exists_in_parser():
    """serve 子解析器存在（_build_parser 能解析 serve）。"""
    cli = _cli()
    parsed = cli._build_parser().parse_args(["serve"])
    assert parsed.command == "serve"


def test_default_listen_port_is_8642():
    """DEFAULT_LISTEN_PORT 必须等于 8642（2026-09-16 用户决议）。"""
    from iims_server.cli import DEFAULT_LISTEN_PORT

    assert DEFAULT_LISTEN_PORT == 8642
