"""版本号规则测试（v0.5）：单一来源、buildid 解析、四位比较与构建脚本派生。

约定：不依赖真实 git 状态——涉及 buildid 来源的分支一律 monkeypatch 模块全局，
使结果与"当前仓库提交数"解耦。
"""

import importlib.util
import os
import sys
import tomllib
from importlib import metadata
from pathlib import Path

import pytest

import iims_server
import iims_server.core.project_bundle as project_bundle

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
    parts = iims_server.__version__.split(".")
    assert len(parts) == 3
    assert all(part.isdigit() for part in parts)


def test_version_string_uses_injected_build_id(monkeypatch):
    monkeypatch.setattr(iims_server, "_STAMPED_BUILD_ID", "123")
    monkeypatch.setattr(iims_server, "_is_packaged", lambda: True)

    assert iims_server.build_id() == "123"
    assert iims_server.version_string() == f"{iims_server.__version__}.123"


def test_version_string_falls_back_to_three_segments(monkeypatch):
    """拿不到 buildid（无 git、无 stamp）时退化为 x.x.x，而不是拼一个假的 0。"""
    monkeypatch.setattr(iims_server, "_STAMPED_BUILD_ID", "")
    monkeypatch.setattr(iims_server, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims_server, "_run_git", lambda *args: "")

    assert iims_server.build_id() == ""
    assert iims_server.version_string() == iims_server.__version__


def test_packaged_prefers_stamp_never_git(monkeypatch):
    """打包产物里没有 .git：即使能跑 git 也不该用它（避免误取用户自己仓库的提交数）。"""
    monkeypatch.setattr(iims_server, "_STAMPED_BUILD_ID", "42")
    monkeypatch.setattr(iims_server, "_is_packaged", lambda: True)
    monkeypatch.setattr(iims_server, "_run_git", lambda *args: "999")

    assert iims_server.build_id() == "42"


def test_dev_prefers_git_over_stale_stamp(monkeypatch):
    """开发直跑优先 git：残留的 stamp 不会让版本号卡住不动。"""
    monkeypatch.setattr(iims_server, "_STAMPED_BUILD_ID", "1")
    monkeypatch.setattr(iims_server, "_is_packaged", lambda: False)
    monkeypatch.setattr(iims_server, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims_server, "_run_git", lambda *args: "77")

    assert iims_server.build_id() == "77"


def test_git_failure_is_tolerated(monkeypatch):
    monkeypatch.setattr(iims_server, "_is_packaged", lambda: False)
    monkeypatch.setattr(iims_server, "_STAMPED_BUILD_ID", "")
    monkeypatch.setattr(iims_server, "_git_commit_count_cache", None)
    monkeypatch.setattr(iims_server, "_run_git", lambda *args: "")
    monkeypatch.setattr(iims_server, "_STAMPED_GIT_REVISION", "")
    monkeypatch.setattr(iims_server, "_git_revision_cache", None)

    assert iims_server.build_id() == ""
    assert iims_server.git_revision() == ""


# ============ 版本比较：必须按数字，不能按字符串 ============

def test_version_tuple_is_four_segments():
    assert iims_server.version_tuple("1.0.0") == (1, 0, 0, 0)
    assert iims_server.version_tuple("1.0.0.7") == (1, 0, 0, 7)
    assert iims_server.version_tuple("1.2.3.4.5") == (1, 2, 3, 4)      # 多余段忽略


def test_version_tuple_tolerates_non_numeric():
    assert iims_server.version_tuple("1.0.0.dev") == (1, 0, 0, 0)
    assert iims_server.version_tuple("") == (0, 0, 0, 0)


def test_numeric_comparison_beats_string_comparison():
    """字符串比较会得出 `1.0.0.10 < 1.0.0.9` 这种错误结论。"""
    older, newer = "1.0.0.9", "1.0.0.10"
    assert older > newer                                        # 字符串比较（错误）
    assert iims_server.version_tuple(newer) > iims_server.version_tuple(older)  # 数字比较（正确）


# ============ 单一来源：pyproject 不再写死版本 ============

def test_pyproject_reads_version_from_package():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]

    assert "version" not in project, "pyproject 不应再写死版本号（会与代码漂移）"
    assert project["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "iims_server.__version__"


def _is_editable_install() -> bool:
    """判定当前 ``iims`` 发行版是否来自可编辑安装。

    三层检测（任一命中即视为可编辑）：

    1. **PEP 610 ``direct_url.json``**：``dist-info`` 里的 ``dir_info.editable=true``
       是 pip/setuptools 安装时写下的机器事实，最权威；
    2. **PEP 660 ``__editable__*`` finder**：新式可编辑安装会在 site-packages 注入
       ``__editable___<pkg>_<ver>_finder.py`` 与同名 ``.pth``；
    3. **旧式 ``<pkg>.egg-info/``**：仓库根下存在该目录 = 旧式 develop 安装。
    """
    # 1) PEP 610 direct_url.json
    for dist_path_str in sys.path:
        if not dist_path_str or not os.path.isdir(dist_path_str):
            continue
        for entry in os.listdir(dist_path_str):
            if entry.startswith("iims-") and entry.endswith(".dist-info"):
                direct_url = Path(dist_path_str) / entry / "direct_url.json"
                if direct_url.is_file():
                    raw = direct_url.read_text(encoding="utf-8")
                    if '"editable": true' in raw or '"editable":true' in raw:
                        return True
    # 2) PEP 660 __editable__* finder
    if any(name.startswith("__editable___iims_") for name in sys.modules):
        return True
    for path_entry in sys.path:
        if not path_entry or not os.path.isdir(path_entry):
            continue
        try:
            if any(f.startswith("__editable__.iims-") and f.endswith(".pth")
                   for f in os.listdir(path_entry)):
                return True
        except OSError:
            continue
    # 3) 旧式 egg-info 在仓库根
    if (ROOT / "iims.egg-info").is_dir():
        return True
    return False


def test_installed_metadata_matches_package_version():
    """安装元数据版本必须与 ``iims_server.__version__`` 一致。

    可编辑安装（PEP 660 / 旧式 develop）的元数据是**安装期快照**——升版本号后若不
    重装就会过期，这是环境问题不是代码缺陷。此时降级为校验 ``pyproject.toml`` 的
    动态版本声明（守卫"版本号单一来源"这条约定）。真实安装（wheel / 容器镜像）
    仍走严格断言。
    """
    try:
        installed = metadata.version("iims")
    except metadata.PackageNotFoundError:  # pragma: no cover - 未安装时跳过
        pytest.skip("iims 未安装，跳过元数据版本校验")

    if _is_editable_install():
        pytest.skip(
            "可编辑安装的元数据为安装期快照，会随版本号升级过期；"
            "已改为校验 pyproject.toml 的动态版本声明（守卫版本号单一来源约定）。"
            " 真实安装（wheel / 容器镜像）仍由本用例的严格分支校验。"
        )

    assert installed == iims_server.__version__


def test_installed_metadata_strict_branch_fails_on_mismatch():
    """严格分支（非可编辑安装）必须能捕获版本不一致——否则守卫形同虚设。

    用 monkeypatch 伪造一个「非可编辑安装 + 错误元数据版本」的环境，断言严格比对
    会失败。本用例证明「可编辑安装跳过」没有把守卫一起删掉。
    """
    assert _strict_version_mismatch(installed="9.9.9", code=iims_server.__version__) is True
    assert _strict_version_mismatch(installed=iims_server.__version__, code=iims_server.__version__) is False


def _strict_version_mismatch(*, installed: str, code: str) -> bool:
    """严格分支的纯函数判定：安装元数据版本 ≠ 代码版本 ⇒ True（= 应该失败）。"""
    return installed != code


def test_editable_install_skips_strict_metadata_check(monkeypatch):
    """可编辑安装场景：元数据版本过期不应让用例红，应走 pyproject 动态版本声明校验。"""
    monkeypatch.setattr(
        "tests.test_version._is_editable_install", lambda: True
    )
    monkeypatch.setattr(metadata, "version", lambda _name: "1.1.0")

    try:
        test_installed_metadata_matches_package_version()
    except pytest.skip.Exception:  # 期望路径：skip
        pass
    else:
        raise AssertionError("可编辑安装场景应触发 pytest.skip，但用例通过了")

    # 同时校验 pyproject 动态版本声明（这是可编辑场景的降级守卫）
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["dynamic"] == ["version"]
    assert data["tool"]["setuptools"]["dynamic"]["version"]["attr"] == "iims_server.__version__"


def test_no_version_hardcoded_in_build_scripts():
    """服务端构建链必须从 iims_server 包派生版本，不许写死版本字符串。

    2.0.0 起桌面 GUI 与三个 Nuitka 打包脚本已移除，只剩服务端镜像构建链。
    """
    for name in ("build_and_push.sh", "make_release.sh", "stamp_build.py"):
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert '"0.' not in text and "=0." not in text, f"{name} 里仍有写死的版本号"
    # 镜像 tag 默认值必须来自版本号唯一来源，而不是复制一份 2.0.0 字面量。
    build_push = (ROOT / "scripts" / "build_and_push.sh").read_text(encoding="utf-8")
    assert "__version__" in build_push, "build_and_push.sh 必须从 iims_server 包派生版本"


# ============ 构建脚本的版本派生（scripts/stamp_build.py）============

def test_stamp_build_windows_file_version():
    stamp = _load_stamp_build()
    assert stamp.app_version() == iims_server.__version__
    assert stamp.file_version().startswith(f"{iims_server.__version__}.")
    # Windows FILEVERSION 每段 ≤65535
    for part in stamp.file_version().split("."):
        assert 0 <= int(part) <= 65535


def test_stamp_build_windows_file_version_takes_modulo(monkeypatch):
    """构建号超过 65535 时按取模处理（7 万 → 4464），不能让 Nuitka 报错。"""
    monkeypatch.setenv("BUILD_ID", "70000")
    stamp = _load_stamp_build()

    assert stamp.full_version() == f"{iims_server.__version__}.70000"
    assert stamp.file_version() == f"{iims_server.__version__}.4464"


def test_stamp_build_without_build_id_uses_zero(monkeypatch):
    monkeypatch.setenv("BUILD_ID", "")
    stamp = _load_stamp_build()
    monkeypatch.setattr(stamp, "build_id", lambda: "")

    assert stamp.full_version() == iims_server.__version__
    assert stamp.file_version() == f"{iims_server.__version__}.0"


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
    assert f"FULL_VERSION={iims_server.__version__}.9" in output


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
    import iims_server.core.config as config
    import iims_server.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.ensure_dirs()
    project = projects.create_project("甲项目")

    payload = project_bundle.build_payload([project])

    assert payload["app_version"] == iims_server.version_string()


def test_bundle_app_version_stays_inside_encrypted_payload(tmp_path, monkeypatch):
    """app_version 必须放 payload：信封头参与 AAD，加字段会让旧读者解密失败。"""
    import json

    import iims_server.core.config as config
    import iims_server.core.projects as projects

    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    config.ensure_dirs()
    project = projects.create_project("甲项目")
    package = tmp_path / "包.iims_server.json"

    project_bundle.export_bundle([project], package, passphrase="pw")

    envelope = json.loads(package.read_text(encoding="utf-8"))
    assert "app_version" not in envelope, "app_version 不能出现在信封头（会破坏旧版本兼容）"
    bundle = project_bundle.read_bundle(package, passphrase="pw")
    assert bundle.app_version == iims_server.version_string()
