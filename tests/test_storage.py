"""storage 模块离线测试：存储布局、设置读写与路径生效。

注意：`storage.apply()` 会改写 config / db_config / report 的模块级路径（这是它的职责），
因此用例统一用 monkeypatch 固定这些全局，测试结束后自动恢复。
"""

import json
from pathlib import Path

import pytest

import iims_server.core.config as config
import iims_server.core.db_config as db_config
import iims_server.core.report as report
import iims_server.core.storage as storage


@pytest.fixture
def storage_env(monkeypatch, tmp_path):
    """固定所有路径全局与项目作用域，避免用例之间互相污染。"""
    legacy = tmp_path / "legacy"
    monkeypatch.setattr(config, "DATA_DIR", legacy)
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "legacy-reports")
    monkeypatch.setattr(config, "TARGETS_PATH", legacy / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", legacy / "share.json")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    monkeypatch.setattr(db_config, "DATA_DIR", legacy)
    monkeypatch.setattr(report, "REPORTS_DIR", tmp_path / "legacy-reports")
    return tmp_path


# ============ 布局 ============

def test_default_layout_keeps_legacy_paths():
    """默认位置 = 历史布局：配置在平台默认目录、报告在 ~/Documents/巡检报告。"""
    layout = storage.default_layout()
    assert layout.data_dir == config._default_data_dir()
    assert layout.reports_dir == Path.home() / "Documents" / "巡检报告"


def test_custom_layout_splits_config_and_reports(tmp_path):
    layout = storage.custom_layout(tmp_path / "IIMS数据")
    assert layout.data_dir == tmp_path / "IIMS数据" / "config"
    assert layout.reports_dir == tmp_path / "IIMS数据" / "reports"


def test_custom_layout_expands_user():
    layout = storage.custom_layout("~/某目录")
    assert layout.data_dir == Path.home() / "某目录" / "config"


def test_display_root_for_custom_and_default(tmp_path):
    custom = storage.custom_layout(tmp_path / "root")
    assert storage.display_root(custom) == tmp_path / "root"
    # 默认布局下报告不在同一个根里，只能展示配置目录
    assert storage.display_root(storage.default_layout()) == config._default_data_dir()


# ============ 设置的读写 ============

def test_not_configured_when_settings_missing(storage_env):
    assert storage.settings_path().parent.exists() is False
    assert storage.is_configured() is False
    assert storage.load() is None


def test_save_then_load_roundtrip(storage_env, tmp_path):
    layout = storage.custom_layout(tmp_path / "root")
    storage.save(layout)

    assert storage.settings_path().exists()
    assert storage.is_configured() is True
    assert storage.load() == layout
    # 落盘内容是 UTF-8 JSON，且记录了可读的绝对路径
    payload = json.loads(storage.settings_path().read_text(encoding="utf-8"))
    assert payload["data_dir"] == str(layout.data_dir)
    assert payload["reports_dir"] == str(layout.reports_dir)


def test_save_creates_settings_dir(storage_env, tmp_path):
    assert storage.settings_path().parent.exists() is False
    storage.save(storage.default_layout())
    assert storage.settings_path().parent.is_dir()


def test_load_corrupt_returns_none(storage_env):
    storage.settings_path().parent.mkdir(parents=True, exist_ok=True)
    storage.settings_path().write_text("{ 不是 json", encoding="utf-8")
    assert storage.load() is None
    assert storage.is_configured() is False


@pytest.mark.parametrize(
    "payload",
    [
        {"version": 1, "reports_dir": "/tmp/r"},          # 缺 data_dir
        {"version": 1, "data_dir": "  ", "reports_dir": "/tmp/r"},
        {"version": 1, "data_dir": "/tmp/d"},             # 缺 reports_dir
        ["不是对象"],
    ],
)
def test_load_invalid_fields_returns_none(storage_env, payload):
    storage.settings_path().parent.mkdir(parents=True, exist_ok=True)
    storage.settings_path().write_text(json.dumps(payload), encoding="utf-8")
    assert storage.load() is None


def test_clear_removes_settings(storage_env, tmp_path):
    storage.save(storage.custom_layout(tmp_path / "root"))
    storage.clear()
    assert storage.is_configured() is False
    storage.clear()  # 再删一次不应抛异常


# ============ 生效（apply） ============

def test_apply_updates_all_path_holders(storage_env, tmp_path):
    layout = storage.custom_layout(tmp_path / "root")

    storage.apply(layout)

    assert config.DATA_DIR == tmp_path / "root" / "config"
    assert config.REPORTS_DIR == tmp_path / "root" / "reports"
    assert config.TARGETS_PATH == config.DATA_DIR / "targets.json"
    assert config.SHARE_PATH == config.DATA_DIR / "share.json"
    assert db_config.DATA_DIR == config.DATA_DIR
    assert report.REPORTS_DIR == config.REPORTS_DIR
    # 配置目录被创建（报告目录按需在写报告时创建）
    assert config.DATA_DIR.is_dir()


def test_apply_redirects_real_writes(storage_env, tmp_path):
    """生效后，配置与报告确实写到新目录（而不是只改了常量）。"""
    layout = storage.custom_layout(tmp_path / "root")
    storage.apply(layout)

    config.save_share_config({"feishu_webhook": "https://hook"})
    assert (layout.data_dir / "share.json").exists()
    assert config.load_share_config()["feishu_webhook"] == "https://hook"

    assert config.reports_dir() == layout.reports_dir
    config.set_active_project("p-0001")
    assert config.reports_dir() == layout.reports_dir / "p-0001"
    config.set_active_project(None)


def test_apply_is_idempotent(storage_env, tmp_path):
    layout = storage.custom_layout(tmp_path / "root")
    storage.apply(layout)
    storage.apply(layout)
    assert config.DATA_DIR == layout.data_dir


# ============ 校验 ============

def test_validate_accepts_writable_dirs(storage_env, tmp_path):
    assert storage.validate(storage.custom_layout(tmp_path / "root")) == []


def test_validate_rejects_path_that_is_a_file(storage_env, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    layout = storage.StorageLayout(
        data_dir=blocker / "config", reports_dir=tmp_path / "reports"
    )
    errors = storage.validate(layout)
    assert errors and "配置目录" in errors[0]


def test_validate_reports_both_dirs(storage_env, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    layout = storage.StorageLayout(
        data_dir=blocker / "config", reports_dir=blocker / "reports"
    )
    errors = storage.validate(layout)
    assert len(errors) == 2


# ============ 已有数据提示 ============

def test_existing_data_hint_empty_for_fresh_dir(storage_env, tmp_path):
    assert storage.existing_data_hint(storage.custom_layout(tmp_path / "root")) == ""


def test_existing_data_hint_counts_projects(storage_env, tmp_path):
    layout = storage.custom_layout(tmp_path / "root")
    layout.data_dir.mkdir(parents=True, exist_ok=True)
    (layout.data_dir / "projects.json").write_text(
        json.dumps([{"slug": "p-0001", "name": "甲"}, {"slug": "p-0002", "name": "乙"}]),
        encoding="utf-8",
    )
    hint = storage.existing_data_hint(layout)
    assert "2 个项目" in hint and "不会覆盖" in hint


def test_existing_data_hint_detects_legacy_layout(storage_env, tmp_path):
    layout = storage.custom_layout(tmp_path / "root")
    layout.data_dir.mkdir(parents=True, exist_ok=True)
    (layout.data_dir / "targets.json").write_text("[]", encoding="utf-8")
    assert "升级前的布局" in storage.existing_data_hint(layout)
