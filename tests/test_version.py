"""版本号规则测试（v0.5）：单一来源、buildid 解析、四位比较与构建脚本派生。

约定：不依赖真实 git 状态——涉及 buildid 来源的分支一律 monkeypatch 模块全局，
使结果与"当前仓库提交数"解耦。
"""

import importlib.util
import os
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

import iims
import iims.core.project_bundle as project_bundle

ROOT = Path(__file__).resolve().parent.parent


def _load_stamp_build():
    """按路径加载 scripts/stamp_build.py（它不是包，无法直接 import）。"""
    spec = importlib.util.spec_from_file_location(
        "iims_stamp_build", ROOT / "scripts" / "stamp_build.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ============ 版本字符串 ============

def test_release_version_is_three_segments():
    parts = iims.__version__.split(".")
    assert len(parts) == 3
    assert all(part.isdigit() for part in parts)


def test_version_string_uses_injected_build_id(monkeypatch):
    monkeypatch.setattr(iims, "_STAMPED_BUILD_ID", "123")
    monkeypatch.setattr(iims, "_is_packaged", lambda: True)

    assert iims.build_id() == "123"
    assert iims.version_string() == f"{iims.__version__}.123"


def test_version_string_falls_back_to_three_segments(monkeypatch):
    """拿不到 buildid（无 git、无 stamp）时退化为 x.x.x，而不是拼一个假的 0。"""
    monkeypatch.setattr(iims, "_STAMPED_BUILD_ID", "")
    monkeypatch.setattr(iims, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims, "_run_git", lambda *args: "")

    assert iims.build_id() == ""
    assert iims.version_string() == iims.__version__


def test_packaged_prefers_stamp_never_git(monkeypatch):
    """打包产物里没有 .git：即使能跑 git 也不该用它（避免误取用户自己仓库的提交数）。"""
    monkeypatch.setattr(iims, "_STAMPED_BUILD_ID", "42")
    monkeypatch.setattr(iims, "_is_packaged", lambda: True)
    monkeypatch.setattr(iims, "_run_git", lambda *args: "999")

    assert iims.build_id() == "42"


def test_dev_prefers_git_over_stale_stamp(monkeypatch):
    """开发直跑优先 git：残留的 stamp 不会让版本号卡住不动。"""
    monkeypatch.setattr(iims, "_STAMPED_BUILD_ID", "1")
    monkeypatch.setattr(iims, "_is_packaged", lambda: False)
    monkeypatch.setattr(iims, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims, "_run_git", lambda *args: "77")

    assert iims.build_id() == "77"


def test_git_failure_is_tolerated(monkeypatch):
    monkeypatch.setattr(iims, "_is_packaged", lambda: False)
    monkeypatch.setattr(iims, "_STAMPED_BUILD_ID", "")
    monkeypatch.setattr(iims, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims, "_run_git", lambda *args: "")
    monkeypatch.setattr(iims, "_STAMPED_GIT_REVISION", "")
    monkeypatch.setattr(iims, "_git_revision_cache", None)

    assert iims.build_id() == ""
    assert iims.git_revision() == ""


# ============ 版本比较：必须按数字，不能按字符串 ============

def test_version_tuple_is_four_segments():
    assert iims.version_tuple("0.4.0") == (0, 4, 0, 0)
    assert iims.version_tuple("0.4.0.7") == (0, 4, 0, 7)
    assert iims.version_tuple("1.2.3.4.5") == (1, 2, 3, 4)      # 多余段忽略


def test_version_tuple_tolerates_non_numeric():
    assert iims.version_tuple("0.4.0.dev") == (0, 4, 0, 0)
    assert iims.version_tuple("") == (0, 0, 0, 0)


def test_numeric_comparison_beats_string_comparison():
    """字符串比较会得出 `0.4.0.10 < 0.4.0.9` 这种错误结论。"""
    older, newer = "0.4.0.9", "0.4.0.10"
    assert older > newer                                        # 字符串比较（错误）
    assert iims.version_tuple(newer) > iims.version_tuple(older)  # 数字比较（正确）


# ============ 单一来源：pyproject 不再写死版本 ============

def test_pyproject_reads_version_from_package():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    assert "version" not in project, "pyproject 不应再写死版本号（会与代码漂移）"
    assert project["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "iims.__version__"


def test_installed_metadata_matches_package_version():
    """可编辑安装后，元数据里的版本必须与 iims.__version__ 一致。"""
    try:
        installed = metadata.version("iims")
    except metadata.PackageNotFoundError:  # pragma: no cover - 未安装时跳过
        pytest.skip("iims 未安装，跳过元数据版本校验")
    assert installed == iims.__version__


def test_no_version_hardcoded_in_build_scripts():
    """三个构建脚本都必须派生版本，不许再出现写死的版本字符串。"""
    for name in ("build_app.sh", "build_app_linux.sh", "build_app_windows.bat"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "stamp_build.py" in text, f"{name} 没有调用 stamp_build.py"
        assert '"0.' not in text and "=0." not in text, f"{name} 里仍有写死的版本号"


# ============ 构建脚本的版本派生（scripts/stamp_build.py）============

def test_stamp_build_windows_file_version():
    stamp = _load_stamp_build()
    assert stamp.app_version() == iims.__version__
    assert stamp.file_version().startswith(f"{iims.__version__}.")
    # Windows FILEVERSION 每段 ≤65535
    for part in stamp.file_version().split("."):
        assert 0 <= int(part) <= 65535


def test_stamp_build_windows_file_version_takes_modulo(monkeypatch):
    """构建号超过 65535 时按取模处理（7 万 → 4464），不能让 Nuitka 报错。"""
    monkeypatch.setenv("BUILD_ID", "70000")
    stamp = _load_stamp_build()

    assert stamp.full_version() == f"{iims.__version__}.70000"
    assert stamp.file_version() == f"{iims.__version__}.4464"


def test_stamp_build_without_build_id_uses_zero(monkeypatch):
    monkeypatch.setenv("BUILD_ID", "")
    stamp = _load_stamp_build()
    monkeypatch.setattr(stamp, "build_id", lambda: "")

    assert stamp.full_version() == iims.__version__
    assert stamp.file_version() == f"{iims.__version__}.0"


def test_stamp_build_writes_importable_module(monkeypatch, tmp_path):
    stamp = _load_stamp_build()
    target = tmp_path / "_buildinfo.py"
    monkeypatch.setattr(stamp, "BUILDINFO_PATH", target)
    monkeypatch.setenv("BUILD_ID", "12345")

    stamp.write_buildinfo()

    namespace: dict = {}
    exec(target.read_text(encoding="utf-8"), namespace)   # noqa: S102 - 校验生成的模块可用
    assert namespace["BUILD_ID"] == "12345"
    assert namespace["BUILD_TIME"]
    assert "GIT_REVISION" in namespace


def test_stamp_build_clean_removes_file(monkeypatch, tmp_path):
    stamp = _load_stamp_build()
    target = tmp_path / "_buildinfo.py"
    target.write_text("BUILD_ID = '1'", encoding="utf-8")
    monkeypatch.setattr(stamp, "BUILDINFO_PATH", target)

    assert stamp.main(["--clean"]) == 0
    assert not target.exists()


def test_stamp_build_shell_vars_output(monkeypatch, capsys):
    stamp = _load_stamp_build()
    monkeypatch.setenv("BUILD_ID", "9")

    assert stamp.main(["--shell-vars"]) == 0

    output = capsys.readouterr().out
    assert "APP_VERSION=" in output and "FILE_VERSION=" in output
    assert f"FULL_VERSION={iims.__version__}.9" in output


def test_stamp_build_bat_vars_uses_crlf(monkeypatch, tmp_path):
    """Windows 批处理必须能 call 这个文件，行尾用 CRLF。"""
    stamp = _load_stamp_build()
    target = tmp_path / "vars.bat"
    monkeypatch.setenv("BUILD_ID", "9")

    assert stamp.main(["--bat-vars", str(target)]) == 0

    raw = target.read_bytes()
    assert raw.count(b"\r\n") == 4
    assert b'set "FULL_VERSION=' in raw


# ============ 配置包里的 app_version（放 payload，不动 AAD）============

def test_bundle_payload_records_app_version(tmp_path, monkeypatch):
    import iims.core.config as config
    import iims.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.ensure_dirs()
    project = projects.create_project("甲项目")

    payload = project_bundle.build_payload([project])

    assert payload["app_version"] == iims.version_string()


def test_bundle_app_version_stays_inside_encrypted_payload(tmp_path, monkeypatch):
    """app_version 必须放 payload：信封头参与 AAD，加字段会让旧读者解密失败。"""
    import json

    import iims.core.config as config
    import iims.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.ensure_dirs()
    project = projects.create_project("甲项目")
    package = tmp_path / "包.iims.json"

    project_bundle.export_bundle([project], package, passphrase="pw")

    envelope = json.loads(package.read_text(encoding="utf-8"))
    assert "app_version" not in envelope, "app_version 不能出现在信封头（会破坏旧版本兼容）"
    bundle = project_bundle.read_bundle(package, passphrase="pw")
    assert bundle.app_version == iims.version_string()
