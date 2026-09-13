"""cli 模块离线测试：参数解析、目标读取、巡检生成报告、退出码与飞书分享。

全部通过 monkeypatch 隔离网络（checkers.check_target）与分享发送
（share.send_feishu_webhook），报告一律写入 tmp_path，避免污染真实目录。
同时验证 CLI 不依赖 Qt：本文件不 import PySide6。
"""

import io
import json
import sys
from pathlib import Path

import pytest

import iims.cli as cli
import iims.__main__ as entry
import iims.core.checkers as checkers
import iims.core.config as config
import iims.core.share as share
from iims.core.models import Target, TargetCheck


# ============ 辅助构造 ============

def _ok_check(target: Target) -> TargetCheck:
    return TargetCheck(target=target, verdict="ok", http_status=200,
                       elapsed_ms=10.0, dns_ok=True)


def _fail_check(target: Target) -> TargetCheck:
    return TargetCheck(target=target, verdict="fail", http_status=500,
                       elapsed_ms=20.0, dns_ok=True,
                       messages=["状态码不符合预期：实际 500，预期 200"])


def _targets_file(tmp_path: Path, *, enabled: bool = True) -> Path:
    path = tmp_path / "targets.json"
    path.write_text(
        json.dumps(
            [
                {"name": "甲站", "url": "https://a.example.com", "enabled": enabled},
                {"name": "乙站", "url": "https://b.example.com", "enabled": enabled},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return path


def _args(argv: list[str]):
    return cli.build_parser().parse_args(argv)


# ============ build_parser ============

def test_build_parser_defaults():
    args = _args([])
    assert args.concurrency == config.DEFAULT_CONCURRENCY
    assert args.targets is None
    assert args.output_dir is None
    assert args.timeout is None
    assert args.webhook is None
    assert args.list_targets is False
    assert args.share_feishu is False
    assert args.quiet is False


def test_build_parser_has_no_format_option():
    """报告只有 HTML 一种格式，--format 已移除（传了应报错而非静默忽略）。"""
    assert not hasattr(_args([]), "format")
    with pytest.raises(SystemExit) as exc:
        _args(["-f", "md"])
    assert exc.value.code == 2


def test_build_parser_version_exits_zero():
    with pytest.raises(SystemExit) as exc:
        _args(["--version"])
    assert exc.value.code == 0


# ============ _list_targets ============

def test_list_targets_from_file(tmp_path):
    path = _targets_file(tmp_path, enabled=True)
    out = io.StringIO()
    code = cli._list_targets(_args(["--list-targets", "--targets", str(path)]), out=out)
    assert code == cli.EXIT_OK
    lines = out.getvalue().strip().splitlines()
    assert lines[0] == "启用\t甲站\thttps://a.example.com"
    assert lines[1] == "启用\t乙站\thttps://b.example.com"


def test_list_targets_marks_disabled(tmp_path):
    path = _targets_file(tmp_path, enabled=False)
    out = io.StringIO()
    cli._list_targets(_args(["--targets", str(path), "--list-targets"]), out=out)
    assert all(line.startswith("停用\t") for line in out.getvalue().strip().splitlines())


def test_list_targets_defaults_when_no_config(monkeypatch, tmp_path):
    """未指定 --targets 且无配置文件时，回退为内置默认 46 项。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    out = io.StringIO()
    code = cli._list_targets(_args(["--list-targets"]), out=out)
    assert code == cli.EXIT_OK
    assert len(out.getvalue().strip().splitlines()) == 46


def test_list_targets_missing_file_returns_error(tmp_path):
    err = io.StringIO()
    code = cli._list_targets(
        _args(["--list-targets", "--targets", str(tmp_path / "nope.json")]), err=err
    )
    assert code == cli.EXIT_ERROR
    assert "读取目标清单失败" in err.getvalue()


# ============ _run_inspect：正常路径 ============

def test_run_inspect_ok_writes_html_and_exit_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    out, err = io.StringIO(), io.StringIO()
    reports = tmp_path / "reports"
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(reports)]),
        out=out, err=err,
    )
    assert code == cli.EXIT_OK
    suffixes = sorted(p.suffix for p in reports.iterdir())
    assert suffixes == [".html"]
    assert "巡检完成" in out.getvalue()
    assert "目标数：2" in out.getvalue()
    assert "异常：0" in out.getvalue()


def test_run_inspect_fail_returns_unhealthy(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _fail_check)
    out = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r")]),
        out=out, err=io.StringIO(),
    )
    assert code == cli.EXIT_UNHEALTHY
    text = out.getvalue()
    assert "异常：2" in text
    assert "异常明细：" in text
    assert "状态码不符合预期：实际 500，预期 200" in text


def test_run_inspect_html_report_is_self_contained(monkeypatch, tmp_path):
    """落盘的是自包含 HTML 报告（内联样式，无外链资源）。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    reports = tmp_path / "r"
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(reports)]),
        out=io.StringIO(), err=io.StringIO(),
    )
    assert code == cli.EXIT_OK
    written = list(reports.iterdir())
    assert [p.suffix for p in written] == [".html"]
    content = written[0].read_text(encoding="utf-8")
    assert content.startswith("<!DOCTYPE html>")
    assert "<style>" in content and "<link" not in content


def test_run_inspect_quiet_prints_only_report_paths(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    out = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"), "-q"]),
        out=out, err=io.StringIO(),
    )
    assert code == cli.EXIT_OK
    lines = out.getvalue().strip().splitlines()
    assert len(lines) == 1  # 只有 HTML 一份报告
    assert lines[0].endswith(".html")
    assert all(Path(line).exists() for line in lines)


def test_run_inspect_timeout_overrides_target(monkeypatch, tmp_path):
    seen = {}

    def fake_check(target):
        seen["timeout"] = target.timeout_seconds
        return _ok_check(target)

    monkeypatch.setattr(checkers, "check_target", fake_check)
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"),
               "--timeout", "2.5", "-q"]),
        out=io.StringIO(), err=io.StringIO(),
    )
    assert code == cli.EXIT_OK
    assert seen["timeout"] == 2.5


def test_run_inspect_progress_goes_to_stderr(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    out, err = io.StringIO(), io.StringIO()
    cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r")]),
        out=out, err=err,
    )
    # 进度写 stderr，stdout 只承载结果
    assert "[1/2]" in err.getvalue()
    assert "[1/2]" not in out.getvalue()


# ============ _run_inspect：参数与配置错误 ============

def test_run_inspect_invalid_concurrency(tmp_path):
    err = io.StringIO()
    code = cli._run_inspect(_args(["--concurrency", "0"]), out=io.StringIO(), err=err)
    assert code == cli.EXIT_ERROR
    assert "--concurrency" in err.getvalue()


def test_run_inspect_invalid_timeout(tmp_path):
    err = io.StringIO()
    code = cli._run_inspect(_args(["--timeout", "0"]), out=io.StringIO(), err=err)
    assert code == cli.EXIT_ERROR
    assert "--timeout" in err.getvalue()


def test_run_inspect_missing_targets_file(tmp_path):
    err = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(tmp_path / "nope.json"), "-o", str(tmp_path / "r")]),
        out=io.StringIO(), err=err,
    )
    assert code == cli.EXIT_ERROR
    assert "读取目标清单失败" in err.getvalue()


def test_run_inspect_invalid_json_targets_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{{{ not json", encoding="utf-8")
    err = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(bad), "-o", str(tmp_path / "r")]),
        out=io.StringIO(), err=err,
    )
    assert code == cli.EXIT_ERROR
    assert "读取目标清单失败" in err.getvalue()


def test_run_inspect_no_enabled_targets(tmp_path):
    err = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path, enabled=False)),
               "-o", str(tmp_path / "r")]),
        out=io.StringIO(), err=err,
    )
    assert code == cli.EXIT_ERROR
    assert "没有已启用的巡检目标" in err.getvalue()
    assert not (tmp_path / "r").exists()  # 未生成任何报告


# ============ _run_inspect：飞书分享 ============

def test_share_feishu_without_webhook_returns_error(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")  # 无 share.json
    err = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"),
               "--share-feishu"]),
        out=io.StringIO(), err=err,
    )
    assert code == cli.EXIT_ERROR
    assert "未配置飞书机器人 Webhook" in err.getvalue()


def test_share_feishu_success(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    sent = {}
    monkeypatch.setattr(
        share, "send_feishu_webhook",
        lambda url, text: sent.update(url=url, text=text),
    )
    out = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"),
               "--share-feishu", "--webhook", "https://open.feishu.cn/hook/abc"]),
        out=out, err=io.StringIO(),
    )
    assert code == cli.EXIT_OK
    assert sent["url"] == "https://open.feishu.cn/hook/abc"
    assert "【IIMS 智能巡检管理系统报告】" in sent["text"]
    assert "已分享到飞书群" in out.getvalue()


def test_share_feishu_uses_configured_webhook(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    config.save_share_config({"feishu_webhook": "https://open.feishu.cn/hook/cfg"})
    sent = {}
    monkeypatch.setattr(
        share, "send_feishu_webhook",
        lambda url, text: sent.update(url=url),
    )
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"),
               "--share-feishu"]),
        out=io.StringIO(), err=io.StringIO(),
    )
    assert code == cli.EXIT_OK
    assert sent["url"] == "https://open.feishu.cn/hook/cfg"


def test_share_feishu_failure_returns_error(monkeypatch, tmp_path):
    monkeypatch.setattr(checkers, "check_target", _ok_check)

    def boom(url, text):
        raise share.ShareError("网络错误")

    monkeypatch.setattr(share, "send_feishu_webhook", boom)
    err = io.StringIO()
    code = cli._run_inspect(
        _args(["--targets", str(_targets_file(tmp_path)), "-o", str(tmp_path / "r"),
               "--share-feishu", "--webhook", "https://open.feishu.cn/hook/abc"]),
        out=io.StringIO(), err=err,
    )
    assert code == cli.EXIT_ERROR
    assert "飞书分享失败" in err.getvalue()


# ============ __main__ 分发：有参数走 CLI（不触发 Qt） ============

def test_dunder_main_dispatches_to_cli(monkeypatch):
    captured = {}

    def fake_cli_main(argv):
        captured["argv"] = argv
        return 0

    monkeypatch.setattr(cli, "main", fake_cli_main)
    monkeypatch.setattr(sys, "argv", ["iims", "--list-targets"])
    assert entry.main() == 0
    assert captured["argv"] == ["--list-targets"]
