"""config 模块离线测试：目标列表持久化与容错（monkeypatch DATA_DIR 到临时目录）。"""

import json
from pathlib import Path

import pytest

import iims.core.config as config
from iims.core.models import Target, validate_target


def test_save_load_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    targets = [
        Target(name="示例站", url="https://example.com", expected_status=None,
               timeout_seconds=5.0, enabled=True, note="中文备注"),
        Target(name="API", url="https://api.example.com/ping", expected_status=200,
               timeout_seconds=3.5, enabled=False),
    ]
    config.save_targets(targets)
    targets_file = tmp_path / "targets.json"
    assert targets_file.exists()
    assert config.load_targets() == targets
    # 内容为 UTF-8、含中文、带缩进
    text = targets_file.read_text(encoding="utf-8")
    assert "中文备注" in text
    assert "    " in text


def test_load_missing_file_falls_back_to_defaults(monkeypatch, tmp_path):
    """配置缺失时回退为内置默认清单，且读取不写盘。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    loaded = config.load_targets()
    assert [t.name for t in loaded] == [t.name for t in config.default_targets()]
    assert len(loaded) == 46
    assert not (tmp_path / "targets.json").exists()


def test_default_targets_content():
    """内置默认清单：46 个目标（8 个海南日销品 + 19 个新零售平台 + 19 个市内店），客户为"中免海南"，字段合法且默认跳过校验。"""
    targets = config.default_targets()
    assert len(targets) == 46
    assert {t.name for t in targets} == {
        "海南日销品26版系统-管理端应用",
        "海南日销品26版系统-会员服务",
        "海南日销品26版系统-网关服务",
        "海南日销品26版系统-文件存储",
        "海南日销品26版系统-安全服务",
        "海南日销品26版系统-平台服务",
        "海南日销品26版系统-收银服务",
        "海南日销品26版系统-营销服务",
        "新零售平台26版系统-管理端应用",
        "新零售平台26版系统-会员服务",
        "新零售平台26版系统-网关服务",
        "新零售平台26版系统-文件存储",
        "新零售平台26版系统-安全服务",
        "新零售平台26版系统-平台服务",
        "新零售平台26版系统-收银服务",
        "新零售平台26版系统-营销服务",
        "新零售平台26版系统-价签同步服务",
        "新零售平台26版系统-数据同步",
        "新零售平台26版系统-冷库查询",
        "新零售平台26版系统-日志服务",
        "新零售平台26版系统-产品服务",
        "新零售平台26版系统-外部系统接口",
        "新零售平台26版系统-统计服务",
        "新零售平台26版系统-基础服务",
        "新零售平台26版系统-长链接服务",
        "新零售平台26版系统-报表服务",
        "新零售平台26版系统-任务服务",
        "新零售平台26版系统市内店-管理端应用",
        "新零售平台26版系统市内店-会员服务",
        "新零售平台26版系统市内店-网关服务",
        "新零售平台26版系统市内店-文件存储",
        "新零售平台26版系统市内店-安全服务",
        "新零售平台26版系统市内店-平台服务",
        "新零售平台26版系统市内店-收银服务",
        "新零售平台26版系统市内店-营销服务",
        "新零售平台26版系统市内店-价签同步服务",
        "新零售平台26版系统市内店-数据同步",
        "新零售平台26版系统市内店-冷库查询",
        "新零售平台26版系统市内店-日志服务",
        "新零售平台26版系统市内店-产品服务",
        "新零售平台26版系统市内店-外部系统接口",
        "新零售平台26版系统市内店-统计服务",
        "新零售平台26版系统市内店-基础服务",
        "新零售平台26版系统市内店-长链接服务",
        "新零售平台26版系统市内店-报表服务",
        "新零售平台26版系统市内店-任务服务",
    }
    assert {t.url for t in targets} == {
        "https://posapi.cdf-hn.com/adm/#/login",
        "https://posapi.cdf-hn.com/member/status",
        "https://posapi.cdf-hn.com/status",
        "https://posapi.cdf-hn.com/oss/status",
        "https://posapi.cdf-hn.com/security/status",
        "https://posapi.cdf-hn.com/pms/status",
        "https://posapi.cdf-hn.com/pos/status",
        "https://posapi.cdf-hn.com/marketing/status",
        "https://possvc.cdf-hn.com/adm/#/login",
        "https://possvc.cdf-hn.com/member/status",
        "https://possvc.cdf-hn.com/status",
        "https://possvc.cdf-hn.com/oss/status",
        "https://possvc.cdf-hn.com/security/status",
        "https://possvc.cdf-hn.com/pms/status",
        "https://possvc.cdf-hn.com/pos/status",
        "https://possvc.cdf-hn.com/marketing/status",
        "https://possvc.cdf-hn.com/starfish/status",
        "https://possvc.cdf-hn.com/keeper/status",
        "https://possvc.cdf-hn.com/cole/status",
        "https://possvc.cdf-hn.com/log/status",
        "https://possvc.cdf-hn.com/product/status",
        "https://possvc.cdf-hn.com/bus/status",
        "https://possvc.cdf-hn.com/stats/status",
        "https://possvc.cdf-hn.com/base/status",
        "https://possvc.cdf-hn.com/wss/status",
        "https://possvc.cdf-hn.com/lowcode/status",
        "https://possvc.cdf-hn.com/job/status",
        "https://posstore.cdf-hn.com/adm/#/login",
        "https://posstore.cdf-hn.com/member/status",
        "https://posstore.cdf-hn.com/status",
        "https://posstore.cdf-hn.com/oss/status",
        "https://posstore.cdf-hn.com/security/status",
        "https://posstore.cdf-hn.com/pms/status",
        "https://posstore.cdf-hn.com/pos/status",
        "https://posstore.cdf-hn.com/marketing/status",
        "https://posstore.cdf-hn.com/starfish/status",
        "https://posstore.cdf-hn.com/keeper/status",
        "https://posstore.cdf-hn.com/cole/status",
        "https://posstore.cdf-hn.com/log/status",
        "https://posstore.cdf-hn.com/product/status",
        "https://posstore.cdf-hn.com/bus/status",
        "https://posstore.cdf-hn.com/stats/status",
        "https://posstore.cdf-hn.com/base/status",
        "https://posstore.cdf-hn.com/wss/status",
        "https://posstore.cdf-hn.com/lowcode/status",
        "https://posstore.cdf-hn.com/job/status",
    }
    assert all(t.note == "中免海南" for t in targets)
    assert all(t.enabled and t.skip_verify for t in targets)
    assert all(
        not validate_target(t.name, t.url, t.expected_status, t.timeout_seconds)
        for t in targets
    )
    # 每次返回全新对象，避免调用方改动污染内置默认
    fresh = config.default_targets()
    fresh[0].name = "被改动"
    assert config.default_targets()[0].name == "海南日销品26版系统-管理端应用"


def test_skip_verify_roundtrip(monkeypatch, tmp_path):
    """skip_verify 开关应持久化；缺该字段时回退为默认 True（默认跳过校验）。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.save_targets([Target(name="内网站", url="https://intra.example.com", skip_verify=True)])
    loaded = config.load_targets()
    assert len(loaded) == 1 and loaded[0].skip_verify is True
    # 旧配置文件缺字段 → 回退为默认 True
    (tmp_path / "targets.json").write_text(
        json.dumps([{"name": "老配置", "url": "https://old.example.com"}], ensure_ascii=False),
        encoding="utf-8",
    )
    legacy = config.load_targets()
    assert len(legacy) == 1 and legacy[0].skip_verify is True


def test_skip_verify_default_and_explicit_off(monkeypatch, tmp_path):
    """默认跳过校验；显式关闭应持久化为 False 并原样读回。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    assert Target(name="默认站", url="https://default.example.com").skip_verify is True
    config.save_targets(
        [Target(name="严格站", url="https://strict.example.com", skip_verify=False)]
    )
    loaded = config.load_targets()
    assert len(loaded) == 1 and loaded[0].skip_verify is False


def test_load_corrupt_json_backup(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    targets_file = tmp_path / "targets.json"
    targets_file.write_text("{{{ this is not json", encoding="utf-8")
    assert config.load_targets() == []
    backups = list(tmp_path.glob("targets.json.corrupt-*.json"))
    assert len(backups) == 1
    assert not targets_file.exists()  # 原文件仅被改名备份


def test_load_top_level_not_list_backup(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    targets_file = tmp_path / "targets.json"
    targets_file.write_text('{"a": 1}', encoding="utf-8")
    assert config.load_targets() == []
    assert len(list(tmp_path.glob("targets.json.corrupt-*.json"))) == 1


def test_load_skip_invalid_items(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    payload = [
        {"name": "good", "url": "https://ok.example.com", "expected_status": None,
         "timeout_seconds": 5.0, "enabled": True, "note": ""},
        {"name": "http-ok", "url": "http://ok.example.com"},   # http 现在是合法的
        {"name": "", "url": "https://noname.example.com"},          # 名称为空 → 跳过
        {"name": "bad-timeout", "url": "https://slow.example.com",
         "timeout_seconds": -1},                                    # 超时非法 → 跳过
        "not-a-dict",                                               # 非字典 → 跳过
    ]
    (tmp_path / "targets.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    loaded = config.load_targets()
    names = [t.name for t in loaded]
    assert "good" in names
    assert "http-ok" in names
    assert (tmp_path / "targets.json").exists()  # 个别项非法不触发整体备份


def test_load_empty_file(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    (tmp_path / "targets.json").write_text("", encoding="utf-8")
    assert config.load_targets() == []


# ============ load_targets_from：按显式路径读取（供命令行使用） ============

def test_load_targets_from_reads_valid_file(tmp_path):
    """从显式路径读取：字段完整解析，中文与缩进无关。"""
    path = tmp_path / "custom.json"
    path.write_text(
        json.dumps(
            [
                {"name": "甲站", "url": "https://a.example.com",
                 "expected_status": 200, "timeout_seconds": 3.0,
                 "enabled": False, "note": "备注"},
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    loaded = config.load_targets_from(path)
    assert len(loaded) == 1
    t = loaded[0]
    assert (t.name, t.url, t.expected_status, t.timeout_seconds,
            t.enabled, t.note) == (
        "甲站", "https://a.example.com", 200, 3.0, False, "备注")


def test_load_targets_from_filters_invalid_items(tmp_path):
    """非法项（空名称 / 非字典）被跳过，http 和 https 都合法。"""
    path = tmp_path / "custom.json"
    path.write_text(
        json.dumps(
            [
                {"name": "good", "url": "https://ok.example.com"},
                {"name": "http-ok", "url": "http://ok.example.com"},  # http 现在是合法的
                {"name": "", "url": "https://noname.example.com"},
                "not-a-dict",
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    names = [t.name for t in config.load_targets_from(path)]
    assert "good" in names
    assert "http-ok" in names


def test_load_targets_from_missing_raises_oserror(tmp_path):
    """文件不存在时抛 OSError（不静默回退）。"""
    with pytest.raises(OSError):
        config.load_targets_from(tmp_path / "nope.json")


def test_load_targets_from_invalid_json_raises(tmp_path):
    """内容不是合法 JSON 时抛 ValueError。"""
    path = tmp_path / "bad.json"
    path.write_text("{{{ not json", encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_targets_from(path)


def test_load_targets_from_non_list_raises(tmp_path):
    """顶层不是 JSON 数组时抛 ValueError。"""
    path = tmp_path / "obj.json"
    path.write_text('{"a": 1}', encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_targets_from(path)


def test_load_targets_from_does_not_backup_or_touch_source(tmp_path):
    """损坏文件不被改名备份，原文件保持原样（与 load_targets 语义区分）。"""
    path = tmp_path / "bad.json"
    path.write_text("{{{ not json", encoding="utf-8")
    with pytest.raises(ValueError):
        config.load_targets_from(path)
    assert path.exists()
    assert list(tmp_path.glob("*.corrupt-*.json")) == []



def test_validate_target_rules():
    # 合法（支持 http 和 https）
    assert validate_target("a", "https://example.com", None, 5.0) == []
    assert validate_target("a", "https://example.com", 599, 0.5) == []
    assert validate_target("a", "http://example.com", None, 5.0) == []
    assert validate_target("a", "http://10.0.0.1:8080/path", None, 5.0) == []
    # 非法
    assert validate_target("", "https://example.com", None, 5.0) != []
    assert validate_target("a", "ftp://example.com", None, 5.0) != []
    assert validate_target("a", "not-a-url", None, 5.0) != []
    assert validate_target("a", "https://", None, 5.0) != []
    assert validate_target("a", "https://example.com", 700, 5.0) != []
    assert validate_target("a", "https://example.com", 200.5, 5.0) != []
    assert validate_target("a", "https://example.com", None, 0) != []


def _fake_platform(monkeypatch, name: str) -> None:
    """把 config 模块内的 sys 替换为仅含 platform 属性的桩对象。

    只改写 config 命名空间里的 sys 名字，不触碰全局 sys 模块。
    """

    class _StubSys:
        platform = name

    monkeypatch.setattr(config, "sys", _StubSys)


def test_data_dir_windows_uses_appdata(monkeypatch, tmp_path):
    """Windows 下配置目录取 %APPDATA%\\IIMS。"""
    _fake_platform(monkeypatch, "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert config._default_data_dir() == tmp_path / "Roaming" / "IIMS"


def test_data_dir_windows_falls_back_without_appdata(monkeypatch):
    """Windows 未设置 %APPDATA% 时回退到用户目录下的 AppData\\Roaming。"""
    _fake_platform(monkeypatch, "win32")
    monkeypatch.delenv("APPDATA", raising=False)
    expected = Path.home() / "AppData" / "Roaming" / "IIMS"
    assert config._default_data_dir() == expected


def test_data_dir_macos_uses_application_support(monkeypatch):
    """macOS 下配置目录取 ~/Library/Application Support/IIMS。"""
    _fake_platform(monkeypatch, "darwin")
    expected = Path.home() / "Library" / "Application Support" / "IIMS"
    assert config._default_data_dir() == expected


def test_data_dir_linux_uses_xdg(monkeypatch, tmp_path):
    """其他类 Unix 下配置目录优先取 $XDG_DATA_HOME。"""
    _fake_platform(monkeypatch, "linux")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    assert config._default_data_dir() == tmp_path / "share" / "IIMS"


def test_data_dir_linux_falls_back_without_xdg(monkeypatch):
    """其他类 Unix 未设置 $XDG_DATA_HOME 时回退到 ~/.local/share。"""
    _fake_platform(monkeypatch, "linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    expected = Path.home() / ".local" / "share" / "IIMS"
    assert config._default_data_dir() == expected


# ============ 项目作用域（v0.3） ============
# 约定：ACTIVE_PROJECT 是进程级全局，用例用 monkeypatch 设置即可自动复位。


def test_active_root_scopes_under_project(monkeypatch, tmp_path):
    """设置活动项目后，配置根目录收窄为 DATA_DIR/projects/<slug>。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")
    assert config.active_root() == tmp_path / "projects" / "p-0001"
    assert config.scoped_root(tmp_path) == tmp_path / "projects" / "p-0001"


def test_active_root_returns_data_dir_without_project(monkeypatch, tmp_path):
    """未设活动项目时退回旧布局（active_root == DATA_DIR）。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    assert config.active_root() == tmp_path
    assert config.scoped_root(tmp_path) == tmp_path


def test_targets_scoped_to_active_project(monkeypatch, tmp_path):
    """目标的读写落在当前项目目录，不污染旧布局路径。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")
    target = Target(name="示例站", url="https://example.com")
    config.save_targets([target])

    project_file = tmp_path / "projects" / "p-0001" / "targets.json"
    assert project_file.exists()
    assert not (tmp_path / "targets.json").exists()
    assert config.load_targets() == [target]


def test_share_scoped_to_active_project(monkeypatch, tmp_path):
    """分享配置同样按项目隔离。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0002")
    config.save_share_config({"feishu_webhook": "https://example.com/hook"})

    project_file = tmp_path / "projects" / "p-0002" / "share.json"
    assert project_file.exists()
    assert config.load_share_config()["feishu_webhook"] == "https://example.com/hook"


def test_reports_dir_scoped_to_active_project(monkeypatch, tmp_path):
    """报告目录按项目派生一层子目录；未设项目时退回根目录。"""
    monkeypatch.setattr(config, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")
    assert config.reports_dir() == tmp_path / "reports" / "p-0001"

    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    assert config.reports_dir() == tmp_path / "reports"


def test_set_active_project_normalizes_empty_to_none():
    """set_active_project 把 None/空串统一归一为 None（退回旧布局）。"""
    try:
        config.set_active_project("p-0009")
        assert config.ACTIVE_PROJECT == "p-0009"
        config.set_active_project("")
        assert config.ACTIVE_PROJECT is None
        config.set_active_project(None)
        assert config.ACTIVE_PROJECT is None
    finally:
        config.set_active_project(None)


def test_ensure_dirs_creates_project_dir(monkeypatch, tmp_path):
    """ensure_dirs 创建当前项目目录（含中间目录）。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")
    config.ensure_dirs()
    assert (tmp_path / "data" / "projects" / "p-0001").is_dir()


# ---------- 守卫：`iims.core` 不再"再导出"路径常量 ----------


@pytest.mark.parametrize("name", ["DATA_DIR", "REPORTS_DIR", "TARGETS_PATH", "SHARE_PATH"])
def test_iims_core_does_not_reexport_path_constants(name):
    """`iims.core` 绝不导出这四个路径常量。

    `from .config import DATA_DIR` 是 import 期的**值拷贝**：绑 `config` 对它无效，
    于是它看起来像"现值"、实际永远是旧值（AGENTS.md §2 第 5 条）——服务端
    `bind_core_paths()` 与测试重定向都会踩空。S2 Task 2 评审（F4）决定删除，
    需要路径请用 `iims.core.config.<NAME>`（模块属性，按调用时读现值）。
    """
    import iims.core

    assert not hasattr(iims.core, name), (
        f"iims.core.{name} 又出现了：它是 `from .config import {name}` 的值拷贝，"
        f"绑定 `iims.core.config` 对它无效（看似现值、实为旧值）。"
        f"请改用 `iims.core.config.{name}`。"
    )


def test_db_metrics_history_path_follows_project(tmp_path, monkeypatch):
    """快照路径按 DATA_DIR 与 ACTIVE_PROJECT 的现值计算（不是模块常量）。"""
    from iims.core import config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    config.set_active_project(None)
    try:
        assert config.db_metrics_history_path() == tmp_path / "db_metrics_history.jsonl"
        config.set_active_project("demo")
        assert (
            config.db_metrics_history_path()
            == tmp_path / "projects" / "demo" / "db_metrics_history.jsonl"
        )
    finally:
        config.set_active_project(None)
