"""cli 模块离线测试：参数解析、目标读取、巡检生成报告、退出码与飞书分享。

全部通过 monkeypatch 隔离网络（checkers.check_target）与分享发送
（share.send_feishu_webhook），报告一律写入 tmp_path，避免污染真实目录。
同时验证 CLI 不依赖 Qt：本文件不 import PySide6。
"""

import io
import json
import sys
from datetime import datetime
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
    assert args.project is None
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


def test_build_parser_version_prints_full_version(capsys):
    """--version 打印规则里的完整版本号 x.x.x[.buildid]。"""
    import iims

    with pytest.raises(SystemExit):
        _args(["--version"])

    output = capsys.readouterr().out.strip()
    assert output == f"iims {iims.version_string()}"
    assert output.startswith("iims " + iims.__version__)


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


# ============ 项目化（v0.3）：--project 与项目报告目录 ============

def _setup_project(monkeypatch, tmp_path, *, name="中免海南", slug="p-0001"):
    """把数据/报告目录重定向到临时目录，并建一个含 2 个目标的启用项目。"""
    import iims.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    project = projects.create_project(name, slug=slug)
    config.write_json_atomic(
        projects.project_dir(slug) / "targets.json",
        [
            {"name": "甲站", "url": "https://a.example.com", "enabled": True},
            {"name": "乙站", "url": "https://b.example.com", "enabled": True},
        ],
    )
    return projects, project


def test_main_unknown_project_returns_error(monkeypatch, tmp_path, capsys):
    """--project 指向不存在的项目：非 0 退出，并列出可用 slug 便于改正。"""
    import iims.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    projects.create_project("已有", slug="p-0001")

    assert cli.main(["--project", "p-9999", "--list-targets"]) == cli.EXIT_ERROR
    captured = capsys.readouterr()
    assert "项目不存在：p-9999" in captured.err
    assert "p-0001" in captured.err


def test_main_writes_report_into_project_dir(monkeypatch, tmp_path, capsys):
    """指定项目巡检：报告落在 <REPORTS_DIR>/<slug>/<项目名>_<日期>.html，内容带项目名。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    projects, project = _setup_project(monkeypatch, tmp_path)

    code = cli.main(["--project", project.slug, "--quiet"])

    assert code == cli.EXIT_OK
    written = sorted((tmp_path / "reports" / project.slug).glob("*.html"))
    assert len(written) == 1
    today = f"{datetime.now().astimezone():%Y-%m-%d}"
    assert written[0].name == f"{project.name}_{today}.html"
    assert "中免海南" in written[0].read_text(encoding="utf-8")


def test_main_defaults_to_last_opened_project(monkeypatch, tmp_path):
    """不带 --project 时使用上次打开的项目（其报告目录）。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    projects, project = _setup_project(monkeypatch, tmp_path)
    projects.set_last_slug(project.slug)

    assert cli.main(["--quiet"]) == cli.EXIT_OK
    assert list((tmp_path / "reports" / project.slug).glob("*.html"))


def test_main_falls_back_to_legacy_layout_without_projects(monkeypatch, tmp_path):
    """没有任何项目时退回旧布局：报告直接落在 REPORTS_DIR 根目录。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)

    assert cli.main(["--quiet"]) == cli.EXIT_OK
    assert list((tmp_path / "reports").glob("*.html"))


def test_main_resets_active_project_after_run(monkeypatch, tmp_path):
    """项目作用域是进程级全局：一次调用结束后必须复位，避免污染后续调用。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    projects, project = _setup_project(monkeypatch, tmp_path)

    cli.main(["--project", project.slug, "--quiet"])

    assert config.ACTIVE_PROJECT is None


# ============ 数据存储目录（v0.3） ============


@pytest.fixture
def storage_env(monkeypatch, tmp_path):
    """固定 storage.apply() 会改写的路径全局，避免副作用泄漏给其它用例。"""
    import iims.core.db_config as db_config
    import iims.core.report as report_module

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "TARGETS_PATH", tmp_path / "cfg" / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", tmp_path / "cfg" / "share.json")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path / "cfg")
    monkeypatch.setattr(report_module, "REPORTS_DIR", tmp_path / "reports")
    return tmp_path


def test_main_storage_dir_flag_redirects_config_and_reports(
    monkeypatch, tmp_path, storage_env
):
    """--storage-dir：配置落 DIR/config、报告落 DIR/reports。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    root = tmp_path / "存放处"

    code = cli.main(
        ["--storage-dir", str(root), "--targets", str(_targets_file(tmp_path)), "--quiet"]
    )

    assert code == cli.EXIT_OK
    assert (root / "config").is_dir()
    assert len(list((root / "reports").glob("*.html"))) == 1
    # 旧位置不应再被写入
    assert not (tmp_path / "reports").exists()


def test_main_uses_saved_storage_settings(monkeypatch, tmp_path, storage_env):
    """未传 --storage-dir 时，用桌面端保存的设置。"""
    import iims.core.storage as storage

    monkeypatch.setattr(checkers, "check_target", _ok_check)
    root = tmp_path / "settings-root"
    storage.save(storage.custom_layout(root))

    assert cli.main(["--targets", str(_targets_file(tmp_path)), "--quiet"]) == cli.EXIT_OK

    assert len(list((root / "reports").glob("*.html"))) == 1


def test_main_without_settings_keeps_legacy_layout(
    monkeypatch, tmp_path, storage_env
):
    """没有任何设置时不改动路径（老脚本 / cron 行为不变）。"""
    monkeypatch.setattr(checkers, "check_target", _ok_check)

    assert cli.main(["--targets", str(_targets_file(tmp_path)), "--quiet"]) == cli.EXIT_OK

    assert len(list((tmp_path / "reports").glob("*.html"))) == 1


def test_main_storage_dir_works_with_project(monkeypatch, tmp_path, storage_env):
    """存储目录 + 项目：报告落 <storage>/reports/<slug>/。"""
    import iims.core.projects as projects
    import iims.core.storage as storage

    monkeypatch.setattr(checkers, "check_target", _ok_check)
    root = tmp_path / "存放处"
    storage.apply(storage.custom_layout(root))
    project = projects.create_project("中免海南", slug="p-0001")
    config.write_json_atomic(
        projects.project_dir("p-0001") / "targets.json",
        [{"name": "甲站", "url": "https://a.example.com", "enabled": True}],
    )

    code = cli.main(["--project", project.slug, "--quiet"])

    assert code == cli.EXIT_OK
    assert len(list((root / "reports" / "p-0001").glob("*.html"))) == 1


def test_main_invalid_storage_dir_returns_error(tmp_path, storage_env):
    """--storage-dir 指向不可用路径：非 0 退出且不改动任何路径。"""
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")

    code = cli.main(
        ["--storage-dir", str(blocker), "--targets", str(_targets_file(tmp_path))]
    )

    assert code == cli.EXIT_ERROR


# ============ 项目配置包：导出 / 导入（v0.4） ============

def _bundle_project(name, targets=(), password=""):
    """在当前数据目录里建一个项目（含检查项）。"""
    import iims.core.config as config
    import iims.core.db_config as db_config
    import iims.core.projects as projects

    project = projects.create_project(name)
    directory = projects.project_dir(project.slug)
    config.write_json_atomic(directory / "targets.json", list(targets))
    if password:
        config.write_json_atomic(directory / db_config.INSTANCES_FILENAME, [
            {"name": f"{name}-库", "kind": "mysql", "host": "10.0.0.1",
             "port": 3306, "username": "root", "password": password},
        ])
    return project


def _target(name):
    return {"name": name, "url": f"https://{name}.example.com",
            "timeout_seconds": 5.0, "enabled": True}


def test_export_requires_project_or_all(monkeypatch, tmp_path, storage_env, capsys):
    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    _bundle_project("甲项目")

    code = cli.main(["--export-projects", str(tmp_path / "包.iims.json")])

    assert code == cli.EXIT_ERROR
    assert "--all" in capsys.readouterr().err


def test_export_all_and_import_roundtrip(monkeypatch, tmp_path, storage_env, capsys):
    """导出全部 → 换干净目录导入 → 项目与检查项数一致。"""
    import iims.core.config as config
    import iims.core.project_bundle as pb
    import iims.core.projects as projects

    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "部署口令")
    _bundle_project("甲项目", targets=[_target("甲-1"), _target("甲-2")])
    _bundle_project("乙项目", targets=[_target("乙-1")])
    package = tmp_path / "全部.iims.json"

    assert cli.main(["--export-projects", str(package), "--all"]) == cli.EXIT_OK
    assert "已导出全部项目" in capsys.readouterr().out
    # 包是加密的，明文里搜不到项目名
    assert "甲项目" not in package.read_text(encoding="utf-8")

    # 换到"另一台机器"
    fresh = tmp_path / "fresh"
    config.DATA_DIR = fresh
    config.REPORTS_DIR = tmp_path / "fresh-reports"
    import iims.core.db_config as db_config
    db_config.DATA_DIR = fresh
    config.ensure_dirs()

    assert cli.main(["--import-projects", str(package)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "新建：甲项目" in out and "新建：乙项目" in out
    assert [p.name for p in projects.load_projects()] == ["甲项目", "乙项目"]
    counts = [projects.count_project_items(p.slug)[0] for p in projects.load_projects()]
    assert counts == [2, 1]


def test_export_no_secrets_omits_passwords(monkeypatch, tmp_path, storage_env):
    import iims.core.project_bundle as pb

    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    _bundle_project("甲项目", targets=[_target("甲-1")], password="s3cret")
    package = tmp_path / "无凭据.iims.json"

    assert cli.main(["--export-projects", str(package), "--all", "--no-secrets"]) == cli.EXIT_OK

    bundle = pb.read_bundle(package, passphrase="pw")
    assert bundle.contains_secrets is False
    assert bundle.projects[0].db_instances[0].password == ""


def test_export_single_project_by_slug(monkeypatch, tmp_path, storage_env, capsys):
    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    first = _bundle_project("甲项目", targets=[_target("甲-1")])
    _bundle_project("乙项目", targets=[_target("乙-1")])
    package = tmp_path / "甲.iims.json"

    code = cli.main(["--export-projects", str(package), "--project", first.slug])

    assert code == cli.EXIT_OK
    assert "甲项目" in capsys.readouterr().out


def test_export_unknown_project(monkeypatch, tmp_path, storage_env, capsys):
    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    code = cli.main(["--export-projects", str(tmp_path / "x.json"), "--project", "p-9999"])
    assert code == cli.EXIT_ERROR


def test_import_wrong_passphrase(monkeypatch, tmp_path, storage_env, capsys):
    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "对的")
    _bundle_project("甲项目", targets=[_target("甲-1")])
    package = tmp_path / "包.iims.json"
    cli.main(["--export-projects", str(package), "--all"])

    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "错的")
    code = cli.main(["--import-projects", str(package)])

    assert code == cli.EXIT_ERROR
    assert "口令错误" in capsys.readouterr().err


def test_import_without_passphrase_and_without_tty(monkeypatch, tmp_path, storage_env, capsys):
    """非交互环境（cron）没给环境变量时应报错，而不是挂住等输入。"""
    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    _bundle_project("甲项目", targets=[_target("甲-1")])
    package = tmp_path / "包.iims.json"
    cli.main(["--export-projects", str(package), "--all"])

    monkeypatch.delenv("IIMS_BUNDLE_PASSPHRASE", raising=False)
    code = cli.main(["--import-projects", str(package)])

    assert code == cli.EXIT_ERROR
    assert "IIMS_BUNDLE_PASSPHRASE" in capsys.readouterr().err


def test_import_broken_file_returns_error(tmp_path, storage_env, capsys):
    bad = tmp_path / "坏.json"
    bad.write_text("{ 不是 json", encoding="utf-8")

    assert cli.main(["--import-projects", str(bad)]) == cli.EXIT_ERROR
    assert "JSON" in capsys.readouterr().err


def test_import_mode_merge(monkeypatch, tmp_path, storage_env, capsys):
    import iims.core.config as config
    import iims.core.projects as projects

    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    source = _bundle_project("甲项目", targets=[_target("甲-1"), _target("甲-2")])
    package = tmp_path / "包.iims.json"
    cli.main(["--export-projects", str(package), "--all"])

    # 本地改一条、留一条独有，再合并
    config.write_json_atomic(projects.project_dir(source.slug) / "targets.json",
                            [_target("本地独有")])
    assert cli.main(["--import-projects", str(package), "--mode", "merge"]) == cli.EXIT_OK

    names = sorted(t.name for t in config.load_targets_from(
        projects.project_dir(source.slug) / "targets.json"))
    assert names == sorted(["本地独有", "甲-1", "甲-2"])
    assert "合并：" in capsys.readouterr().out


def test_import_mode_overwrite_removes_local_only(monkeypatch, tmp_path, storage_env):
    import iims.core.config as config
    import iims.core.projects as projects

    monkeypatch.setenv("IIMS_BUNDLE_PASSPHRASE", "pw")
    source = _bundle_project("甲项目", targets=[_target("甲-1")])
    package = tmp_path / "包.iims.json"
    cli.main(["--export-projects", str(package), "--all"])
    config.write_json_atomic(projects.project_dir(source.slug) / "targets.json",
                            [_target("本地独有")])

    assert cli.main(["--import-projects", str(package), "--mode", "overwrite"]) == cli.EXIT_OK

    names = [t.name for t in config.load_targets_from(
        projects.project_dir(source.slug) / "targets.json")]
    assert names == ["甲-1"]
    backups = list((config.DATA_DIR / "backups").glob("*/projects/*/targets.json"))
    assert backups, "覆盖前应有备份"


def test_import_plaintext_bundle_needs_no_passphrase(monkeypatch, tmp_path, storage_env, capsys):
    """明文包（手写/测试）不需要口令。"""
    import json as _json
    monkeypatch.delenv("IIMS_BUNDLE_PASSPHRASE", raising=False)
    package = tmp_path / "明文.iims.json"
    package.write_text(_json.dumps({
        "format": "iims-project-bundle", "format_version": 1, "encrypted": False,
        "contains_secrets": False,
        "projects": [{"name": "手写项目", "targets": [_target("手写-1")], "db_instances": []}],
    }, ensure_ascii=False), encoding="utf-8")

    assert cli.main(["--import-projects", str(package)]) == cli.EXIT_OK
    assert "新建：手写项目" in capsys.readouterr().out
