"""project_bundle 模块离线测试：加密导出、解析校验、三种导入模式与备份。

约定：全部离线；只重定向数据目录，不触碰真实用户配置。
"""

import json
from pathlib import Path

import pytest

import iims_server.core.config as config
import iims_server.core.db_config as db_config
import iims_server.core.project_bundle as pb
import iims_server.core.projects as projects
import iims_server.core.report as report_module
from iims_server.core.db_models import DbInstance
from iims_server.core.models import Target

PASSPHRASE = "口令-123456"


@pytest.fixture
def bundle_env(monkeypatch, tmp_path):
    """固定所有路径全局（含 storage.apply 会改写的那些），并建好数据目录。"""
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(config, "TARGETS_PATH", data_dir / "targets.json")
    monkeypatch.setattr(config, "SHARE_PATH", data_dir / "share.json")
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    monkeypatch.setattr(db_config, "DATA_DIR", data_dir)
    monkeypatch.setattr(report_module, "REPORTS_DIR", reports_dir)
    config.ensure_dirs()
    return tmp_path


def _make_project(name, *, targets=(), instances=(), webhook="", customer="", project_id=None):
    """建项目并写入检查项/分享配置（targets/instances 传字典列表）。"""
    project = projects.create_project(name, customer=customer, project_id=project_id)
    directory = projects.project_dir(project.slug)
    config.write_json_atomic(directory / "targets.json", list(targets))
    config.write_json_atomic(directory / db_config.INSTANCES_FILENAME, list(instances))
    if webhook:
        config.write_json_atomic(directory / "share.json", {"feishu_webhook": webhook})
    return project


def _target(name, url=None, **extra):
    data = {"name": name, "url": url or f"https://{name}.example.com",
            "expected_status": None, "timeout_seconds": 5.0, "enabled": True,
            "note": "", "skip_verify": True}
    data.update(extra)
    return data


def _instance(name, password="secret", **extra):
    data = {"name": name, "kind": "mysql", "host": "10.0.0.1", "port": 3306,
            "username": "root", "password": password, "database": "portal",
            "timeout_seconds": 5.0, "enabled": True, "note": ""}
    data.update(extra)
    return data


def _export(selected, path, *, include_secrets=True, passphrase=PASSPHRASE):
    return pb.export_bundle(selected, path, passphrase=passphrase,
                            include_secrets=include_secrets)


def _switch_to_fresh_dir(tmp_path, name="target"):
    """切到另一个干净的数据目录，模拟"把包搬到另一台机器"。

    同一个数据目录里导出再导入会命中同一个 project_id（默认走「合并」），
    要验证「新建/覆盖」必须换目录。fixture 的 monkeypatch 会在用例结束时还原。
    """
    data_dir = tmp_path / name
    config.DATA_DIR = data_dir
    config.REPORTS_DIR = tmp_path / f"{name}-reports"
    db_config.DATA_DIR = data_dir
    config.ensure_dirs()
    return data_dir


# ============ 往返与字段 ============

def test_roundtrip_keeps_all_fields(bundle_env, tmp_path):
    project = _make_project(
        "甲项目", customer="客户甲",
        targets=[_target("甲系统-首页", note="主站", skip_verify=False, enabled=False,
                         timeout_seconds=3.5, expected_status=200)],
        instances=[_instance("甲系统-库", database="portal")],
        webhook="https://hook.example.com",
    )
    out = _export([project], tmp_path / "包.iims.json")

    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    assert bundle.encrypted is True
    assert len(bundle.projects) == 1
    entry = bundle.projects[0]
    assert (entry.name, entry.customer, entry.project_id) == ("甲项目", "客户甲", project.project_id)
    assert entry.source_slug == project.slug
    target = entry.targets[0]
    assert (target.name, target.note, target.skip_verify, target.enabled) == (
        "甲系统-首页", "主站", False, False
    )
    assert target.timeout_seconds == 3.5 and target.expected_status == 200
    instance = entry.db_instances[0]
    assert (instance.name, instance.database, instance.password) == ("甲系统-库", "portal", "secret")
    assert entry.share["feishu_webhook"] == "https://hook.example.com"


def test_export_writes_encrypted_only_and_hides_content(bundle_env, tmp_path):
    marker = "P@ssw0rd-唯一标记"
    project = _make_project("甲项目", targets=[_target("甲系统-首页")],
                            instances=[_instance("甲系统-库", password=marker)],
                            webhook="https://hook.example.com")
    out = _export([project], tmp_path / "包.iims.json")

    raw = out.read_text(encoding="utf-8")
    payload = json.loads(raw)

    assert payload["encrypted"] is True
    assert payload["contains_secrets"] is True
    assert payload["format"] == pb.FORMAT and payload["format_version"] == pb.FORMAT_VERSION
    assert payload["kdf"]["algorithm"] == "scrypt" and payload["cipher"]["algorithm"] == "AES-256-GCM"
    # 明文里搜不到任何敏感内容（口令值、名称、内网 IP、webhook）
    for secret in (marker, "甲项目", "甲系统-首页", "10.0.0.1", "hook.example.com"):
        assert secret not in raw, secret


def test_export_requires_projects_and_passphrase(bundle_env, tmp_path):
    project = _make_project("甲项目")
    with pytest.raises(pb.BundleError):
        _export([], tmp_path / "空.iims.json")
    with pytest.raises(pb.BundleError):
        pb.export_bundle([project], tmp_path / "包.iims.json", passphrase="  ")


def test_export_all_projects_into_one_bundle(bundle_env, tmp_path):
    """导出全部项目：一个包里装 3 个项目、共 6 条示例检查项（按系统拆分）。"""
    initialized = projects.initialize_projects()
    assert [projects.count_project_items(p.slug)[0] for p in initialized.created] == [2, 2, 2]

    out = _export(projects.load_projects(), tmp_path / "全部.iims.json")

    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    assert len(bundle.projects) == 3
    assert bundle.item_count() == 6
    assert sorted(p.item_count() for p in bundle.projects) == [2, 2, 2]


# ============ 口令与篡改 ============

def test_wrong_passphrase_and_missing_passphrase(bundle_env, tmp_path):
    project = _make_project("甲项目", targets=[_target("甲系统-首页")])
    out = _export([project], tmp_path / "包.iims.json")

    with pytest.raises(pb.BundlePassphraseRequired):
        pb.read_bundle(out)
    with pytest.raises(pb.BundleDecryptError):
        pb.read_bundle(out, passphrase="错误口令")


@pytest.mark.parametrize("mutate", ["format_version", "ciphertext", "contains_secrets"])
def test_tampering_is_detected(bundle_env, tmp_path, mutate):
    """信封头参与 AAD：改版本、改密文、改 contains_secrets 都会解密失败。"""
    project = _make_project("甲项目", targets=[_target("甲系统-首页")])
    out = _export([project], tmp_path / "包.iims.json")
    payload = json.loads(out.read_text(encoding="utf-8"))

    if mutate == "format_version":
        payload["format_version"] = pb.FORMAT_VERSION      # 值不变也应"被认证"，这里改成相同值不触发
        payload["format_version"] = 99                      # 改成不支持的值
    elif mutate == "ciphertext":
        raw = bytearray(pb._unb64(payload["payload"], "payload"))
        raw[-1] ^= 0x01
        payload["payload"] = pb._b64(bytes(raw))
    else:
        payload["contains_secrets"] = not payload["contains_secrets"]
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    if mutate == "format_version":
        with pytest.raises(pb.BundleFormatError):
            pb.read_bundle(out, passphrase=PASSPHRASE)
    else:
        with pytest.raises(pb.BundleDecryptError):
            pb.read_bundle(out, passphrase=PASSPHRASE)


def test_kdf_parameters_are_bounded(bundle_env, tmp_path):
    """恶意包不能让我们申请巨量内存。"""
    project = _make_project("甲项目")
    out = _export([project], tmp_path / "包.iims.json")
    payload = json.loads(out.read_text(encoding="utf-8"))
    payload["kdf"]["n"] = 2 ** 20
    payload["kdf"]["r"] = 16
    out.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(pb.BundleFormatError):
        pb.read_bundle(out, passphrase=PASSPHRASE)


# ============ 剥离凭据 ============

def test_strip_secrets_omits_keys(bundle_env, tmp_path):
    project = _make_project("甲项目", instances=[_instance("甲系统-库")], webhook="https://hook")
    out = _export([project], tmp_path / "包.iims.json", include_secrets=False)

    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    assert bundle.contains_secrets is False
    entry = bundle.projects[0]
    assert "password" not in entry.db_instances[0].__dict__ or entry.db_instances[0].password == ""
    assert entry.share == {}


def test_contains_secrets_false_when_nothing_sensitive(bundle_env, tmp_path):
    """没有密码、没有 webhook 时不说假话。"""
    project = _make_project("甲项目", targets=[_target("甲系统-首页")], instances=[_instance("x", password="")])
    out = _export([project], tmp_path / "包.iims.json")

    assert json.loads(out.read_text(encoding="utf-8"))["contains_secrets"] is False


# ============ 明文包与拒绝整包 ============

def _plain_bundle(tmp_path, **overrides):
    payload = {
        "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION, "encrypted": False,
        "contains_secrets": False, "projects": [{
            "name": "手写项目", "customer": "手写客户",
            "targets": [_target("手写系统-首页")], "db_instances": [], "share": {},
        }],
    }
    payload.update(overrides)
    path = tmp_path / "明文.iims.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def test_plaintext_bundle_is_readable(bundle_env, tmp_path):
    bundle = pb.read_bundle(_plain_bundle(tmp_path))

    assert bundle.encrypted is False
    assert bundle.projects[0].name == "手写项目"
    assert bundle.projects[0].targets[0].url.startswith("https://")


@pytest.mark.parametrize(
    "content,expect",
    [
        ("{ 不是 json", "不是合法的 JSON"),
        ("[1, 2, 3]", "顶层必须是 JSON 对象"),
        (json.dumps({"format": "别的东西", "format_version": 1, "encrypted": False}), "不是 IIMS 项目配置包"),
        (json.dumps({"format": pb.FORMAT, "format_version": 99, "encrypted": False}), "版本"),
        (json.dumps({"format": pb.FORMAT, "format_version": 1}), "encrypted 标记"),
        (json.dumps({"format": pb.FORMAT, "format_version": 1, "encrypted": False}), "projects 列表"),
    ],
)
def test_reject_broken_files(bundle_env, tmp_path, content, expect):
    path = tmp_path / "坏.iims.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(pb.BundleFormatError) as exc:
        pb.read_bundle(path)

    assert expect in str(exc.value)


def test_reject_oversized_file(bundle_env, tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "MAX_FILE_BYTES", 64)
    path = _plain_bundle(tmp_path, projects=[])

    with pytest.raises(pb.BundleFormatError) as exc:
        pb.read_bundle(path)

    assert "过大" in str(exc.value)


def test_reject_too_many_projects(bundle_env, tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "MAX_PROJECTS", 1)
    path = _plain_bundle(tmp_path, projects=[
        {"name": "A", "targets": [], "db_instances": []},
        {"name": "B", "targets": [], "db_instances": []},
    ])

    with pytest.raises(pb.BundleFormatError):
        pb.read_bundle(path)


def test_reject_too_many_items(bundle_env, tmp_path, monkeypatch):
    monkeypatch.setattr(pb, "MAX_ITEMS_PER_PROJECT", 1)
    path = _plain_bundle(tmp_path, projects=[{
        "name": "A", "db_instances": [],
        "targets": [_target("s-1"), _target("s-2")],
    }])

    with pytest.raises(pb.BundleFormatError):
        pb.read_bundle(path)


def test_missing_file_raises_format_error(bundle_env, tmp_path):
    with pytest.raises(pb.BundleFormatError):
        pb.read_bundle(tmp_path / "不存在.iims.json")


# ============ 条目级跳过与未知字段 ============

def test_invalid_items_are_skipped_and_counted(bundle_env, tmp_path):
    path = _plain_bundle(tmp_path, projects=[{
        "name": "甲项目",
        "targets": [
            _target("好项"),
            {"name": "坏项", "url": "ftp://nope.example.com"},      # URL 非法
            {"url": "https://no-name.example.com"},                  # 缺名称
        ],
        "db_instances": [
            _instance("好库"),
            {"name": "坏库", "kind": "mysql", "host": "", "port": 3306},   # 缺 host
        ],
    }])

    bundle = pb.read_bundle(path)

    assert bundle.skipped == 3
    assert len(bundle.projects[0].targets) == 1
    assert len(bundle.projects[0].db_instances) == 1


def test_unknown_fields_are_ignored(bundle_env, tmp_path):
    path = _plain_bundle(tmp_path, projects=[{
        "name": "甲项目", "未来字段": {"x": 1},
        "targets": [dict(_target("甲系统-首页"), future_key="v2")],
        "db_instances": [], "share": {},
    }])

    bundle = pb.read_bundle(path)

    assert bundle.projects[0].targets[0].name == "甲系统-首页"


def test_project_without_name_is_skipped(bundle_env, tmp_path):
    path = _plain_bundle(tmp_path, projects=[
        {"targets": [], "db_instances": []},
        {"name": "  ", "targets": [], "db_instances": []},
        {"name": "正常", "targets": [_target("正常-1")], "db_instances": []},
    ])

    bundle = pb.read_bundle(path)

    assert [p.name for p in bundle.projects] == ["正常"]
    assert bundle.skipped == 2


# ============ 分类与默认模式 ============

def test_classify_defaults(bundle_env, tmp_path):
    existing = _make_project("已有项目", targets=[_target("已有-1")])
    other = _make_project("别的项目")
    out_export = _export([existing, other], tmp_path / "包.iims.json")
    bundle = pb.read_bundle(out_export, passphrase=PASSPHRASE)

    plans = {plan.incoming.name: plan for plan in pb.classify(bundle)}

    # project_id 命中 → 预选合并
    assert plans["已有项目"].match_kind == "id"
    assert plans["已有项目"].default_mode == "merge"
    assert plans["已有项目"].merge_updated == 1
    # 全新 → 新建
    assert plans["别的项目"].match_kind == "id" or plans["别的项目"].conflict()
    assert plans["别的项目"].matched is not None


def test_classify_name_only_match_defaults_to_new(bundle_env, tmp_path):
    source = _make_project("甲项目", targets=[_target("甲-1")])
    out = _export([source], tmp_path / "包.iims.json")
    # 造一份"同名但不同 project_id"的包（模拟别人给的配置）
    payload = json.loads(out.read_text(encoding="utf-8"))
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    renamed = pb.replace(bundle, projects=(
        pb.replace(bundle.projects[0], project_id=""),)) if False else None

    # 直接构造：把包里 project_id 清掉，再对同名项目分类
    plain = tmp_path / "同名.iims.json"
    plain.write_text(json.dumps({
        "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION, "encrypted": False,
        "contains_secrets": False,
        "projects": [{"name": "甲项目", "targets": [_target("甲-1")], "db_instances": []}],
    }, ensure_ascii=False), encoding="utf-8")

    plan = pb.classify(pb.read_bundle(plain))[0]

    assert plan.match_kind == "name"
    assert plan.default_mode == "new"


# ============ 新建 ============

def test_import_new_creates_project_and_keeps_id(bundle_env, tmp_path):
    source = _make_project("甲项目", targets=[_target("甲-1")], customer="客户甲")
    out = _export([source], tmp_path / "包.iims.json")
    _switch_to_fresh_dir(tmp_path)                      # 另一台机器
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    report = pb.import_bundle(bundle)

    assert len(report.created) == 1
    created = report.created[0]
    assert created.name == "甲项目" and created.customer == "客户甲"
    assert created.project_id == source.project_id
    assert [t.name for t in config.load_targets_from(
        projects.project_dir(created.slug) / "targets.json")] == ["甲-1"]


def test_import_new_does_not_reuse_slug_of_same_name(bundle_env, tmp_path):
    """同名项目并存，slug 不复用（否则会继承对方报告目录）。"""
    source = _make_project("甲项目", targets=[_target("甲-1")])
    out = _export([source], tmp_path / "包.iims.json")
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    bundle = pb.Bundle(projects=tuple(
        pb.BundleProject(name="甲项目", targets=(Target(name="甲-1", url="https://a.example.com"),),
                         db_instances=(), share={}) for _ in range(1)
    ))

    report = pb.import_bundle(bundle)

    assert len(projects.load_projects()) == 2
    assert report.created[0].slug != source.slug


# ============ 覆盖 ============

def test_import_overwrite_replaces_and_backs_up(bundle_env, tmp_path):
    source = _make_project("甲项目", targets=[_target("甲-1"), _target("甲-2")],
                           webhook="https://hook")
    out = _export([source], tmp_path / "包.iims.json")

    _switch_to_fresh_dir(tmp_path)
    local = _make_project("甲项目", targets=[_target("本地独有")],
                          project_id=source.project_id)
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]
    assert plan.match_kind == "id" and plan.overwrite_removed == 1

    report = pb.import_bundle(bundle, modes={plan.key: "overwrite"})

    assert len(report.overwritten) == 1
    names = [t.name for t in config.load_targets_from(
        projects.project_dir(local.slug) / "targets.json")]
    assert names == ["甲-1", "甲-2"]                     # 本地独有条目被替换掉
    assert report.backup_dir is not None and report.backup_dir.is_dir()
    backup_targets = report.backup_dir / config.PROJECTS_DIRNAME / local.slug / "targets.json"
    assert json.loads(backup_targets.read_text(encoding="utf-8"))[0]["name"] == "本地独有"


# ============ 合并 ============

def test_import_merge_add_update_keep_rules(bundle_env, tmp_path):
    source = _make_project(
        "甲项目", targets=[_target("甲-1", url="https://new.example.com"), _target("甲-2")],
        webhook="https://new-hook",
    )
    out = _export([source], tmp_path / "包.iims.json")

    _switch_to_fresh_dir(tmp_path)
    local = _make_project(
        "甲项目",
        targets=[_target("甲-1", url="https://old.example.com"), _target("本地独有")],
        project_id=source.project_id,
    )
    config.write_json_atomic(projects.project_dir(local.slug) / "share.json",
                            {"feishu_webhook": "https://old-hook"})
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]
    assert (plan.merge_added, plan.merge_updated, plan.merge_kept) == (1, 1, 1)

    report = pb.import_bundle(bundle, modes={plan.key: "merge"})

    assert len(report.merged) == 1
    targets = {t.name: t for t in config.load_targets_from(
        projects.project_dir(local.slug) / "targets.json")}
    assert set(targets) == {"甲-1", "本地独有", "甲-2"}     # 新增 + 更新 + 保留
    assert targets["甲-1"].url == "https://new.example.com"  # 同名以包为准
    share = json.loads((projects.project_dir(local.slug) / "share.json").read_text(encoding="utf-8"))
    assert share["feishu_webhook"] == "https://new-hook"


def test_import_merge_keeps_local_name(bundle_env, tmp_path):
    """合并保留本地项目名：用户可能有意改过名，不该被包改回去。"""
    source = _make_project("包里的名字", targets=[_target("甲-1")])
    out = _export([source], tmp_path / "包.iims.json")
    _switch_to_fresh_dir(tmp_path)
    local = _make_project("本地改过的名字", project_id=source.project_id)
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]

    pb.import_bundle(bundle, modes={plan.key: "merge"})

    assert projects.load_projects()[0].name == "本地改过的名字"


def test_import_merge_empty_webhook_does_not_clear_local(bundle_env, tmp_path):
    """不含凭据的包合并时，不能把本地已配置的 webhook 清空。"""
    source = _make_project("甲项目", targets=[_target("甲-1")], webhook="https://hook")
    out = _export([source], tmp_path / "包.iims.json", include_secrets=False)
    _switch_to_fresh_dir(tmp_path)
    local = _make_project("甲项目", project_id=source.project_id)
    config.write_json_atomic(projects.project_dir(local.slug) / "share.json",
                            {"feishu_webhook": "https://keep-me"})
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]

    pb.import_bundle(bundle, modes={plan.key: "merge"})

    share = json.loads((projects.project_dir(local.slug) / "share.json").read_text(encoding="utf-8"))
    assert share["feishu_webhook"] == "https://keep-me"


def test_import_merge_preserves_local_only_instances(bundle_env, tmp_path):
    source = _make_project("甲项目", instances=[_instance("甲-库")])
    out = _export([source], tmp_path / "包.iims.json")
    _switch_to_fresh_dir(tmp_path)
    local = _make_project("甲项目", instances=[_instance("本地-库")],
                          project_id=source.project_id)
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]

    pb.import_bundle(bundle, modes={plan.key: "merge"})

    names = [i.name for i in db_config.load_instances_from(
        projects.project_dir(local.slug) / db_config.INSTANCES_FILENAME)]
    assert set(names) == {"甲-库", "本地-库"}


# ============ 报告与异常 ============

def test_import_report_summary(bundle_env, tmp_path):
    source = _make_project("甲项目", targets=[_target("甲-1")])
    out = _export([source], tmp_path / "包.iims.json")
    _switch_to_fresh_dir(tmp_path)
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    report = pb.import_bundle(bundle)

    text = report.summary()
    assert "新建 1 个项目" in text and "1 条配置项" in text


def test_import_rejects_unknown_mode(bundle_env, tmp_path):
    source = _make_project("甲项目", targets=[_target("甲-1")])
    out = _export([source], tmp_path / "包.iims.json")
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)
    plan = pb.classify(bundle)[0]

    with pytest.raises(pb.BundleError) as exc:
        pb.import_bundle(bundle, modes={plan.key: "乱来"})

    assert "未知的导入模式" in str(exc.value)


def test_import_failure_cleans_up_and_restores_registry(bundle_env, tmp_path, monkeypatch):
    """中途失败：本次新建的目录被清理、注册表回到导入前（不留垃圾）。"""
    first = _make_project("甲项目", targets=[_target("甲-1")])
    second = _make_project("乙项目", targets=[_target("乙-1")])
    out = _export([first, second], tmp_path / "包.iims.json")
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    # 清空本机项目，模拟"干净环境导入"
    import shutil
    projects.save_projects([])
    for directory in (projects.project_dir(first.slug), projects.project_dir(second.slug)):
        shutil.rmtree(directory, ignore_errors=True)

    real_write = pb._write_project_files
    calls = {"n": 0}

    def flaky(slug, incoming, *, merge):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("模拟写入失败")
        return real_write(slug, incoming, merge=merge)

    monkeypatch.setattr(pb, "_write_project_files", flaky)

    with pytest.raises(RuntimeError):
        pb.import_bundle(bundle)

    assert projects.load_projects() == [], "注册表应回到导入前"
    assert list((config.DATA_DIR / config.PROJECTS_DIRNAME).glob("p-*")) == [], "新建目录应被清理"


# ============ 与项目初始化联动 ============

def test_export_then_import_roundtrip_of_initialized_projects(bundle_env, tmp_path):
    """初始化的 3 个项目 → 导出 → 干净目录导入 → 项目数与检查项数一致。"""
    initialized = projects.initialize_projects()
    out = _export(initialized.created, tmp_path / "全部.iims.json")

    # 换一个干净的数据目录
    fresh = tmp_path / "fresh"
    config.DATA_DIR = fresh
    config.REPORTS_DIR = tmp_path / "fresh-reports"
    db_config.DATA_DIR = fresh
    config.ensure_dirs()
    bundle = pb.read_bundle(out, passphrase=PASSPHRASE)

    report = pb.import_bundle(bundle)

    assert len(report.created) == 3
    counts = [projects.count_project_items(p.slug)[0] for p in report.created]
    assert sorted(counts) == [2, 2, 2]
    assert sum(counts) == 6


# ---------- 主机清单的**存在性**语义（presence，不是"空不空"） ----------
#
# `host_assets` 键缺失与"显式空列表"是**两件不同的事**：
#   缺失 = 导出端不管主机（桌面端 / CLI 走 core 的 build_payload，没传 host_assets）
#   空列表 = 导出端管主机，而这个项目确实没有主机（服务端导出的包）
# 导入端按 `hosts_known` 区分：前者**不动**本地主机，后者整组替换。
# 混为一谈会在 overwrite 导入时静默清空本地主机及其凭据/令牌（真实踩到过）。


def test_build_payload_omits_hosts_key_when_caller_has_no_host_data(bundle_env, tmp_path):
    """``host_assets=None``（默认；桌面端 / CLI）⇒ payload 里**没有**该键。"""
    project = _make_project("无主机数据项目", targets=[_target("甲-门户")])

    payload = pb.build_payload([project], include_secrets=True)
    entry = payload["projects"][0]
    assert "host_assets" not in entry, "不掌握主机清单的导出端不该写这个键"


def test_build_payload_includes_hosts_key_when_supplied(bundle_env, tmp_path):
    """给了 ``host_assets``（哪怕是空 dict）⇒ 每个项目都带该键（空项目带空列表）。"""
    from iims_server.core.models import HostAsset

    project = _make_project("带主机数据项目", targets=[_target("甲-门户")])

    payload = pb.build_payload(
        [project],
        include_secrets=True,
        host_assets={project.slug: [HostAsset(ip="10.0.0.10", type="linux")]},
    )
    entry = payload["projects"][0]
    assert [h["ip"] for h in entry["host_assets"]] == ["10.0.0.10"]

    # 同一个包里另一个项目没有主机时，键仍在（值是空列表）——这是"权威"的含义
    other = _make_project("另一个项目", targets=[_target("乙-门户")])
    payload2 = pb.build_payload([other], include_secrets=True, host_assets={})
    assert payload2["projects"][0]["host_assets"] == []


def test_read_bundle_reports_whether_hosts_are_known(bundle_env, tmp_path):
    """``hosts_known``：键在 ⇒ True（哪怕空列表）；键缺 ⇒ False。"""
    def _write(path, entry):
        path.write_text(
            json.dumps({
                "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION,
                "encrypted": False, "contains_secrets": False, "projects": [entry],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    base = {"project_id": "p-x", "name": "项目", "targets": [], "db_instances": [], "share": {}}

    without = tmp_path / "without.iims.json"
    _write(without, dict(base))
    bundle = pb.read_bundle(without)
    assert bundle.projects[0].hosts_known is False
    assert bundle.projects[0].host_assets == ()

    with_empty = tmp_path / "with-empty.iims.json"
    _write(with_empty, {**base, "host_assets": []})
    bundle2 = pb.read_bundle(with_empty)
    assert bundle2.projects[0].hosts_known is True, "空列表也是**权威**的主机清单"
    assert bundle2.projects[0].host_assets == ()

    with_host = tmp_path / "with-host.iims.json"
    _write(with_host, {**base, "host_assets": [{"ip": "10.0.0.10"}]})
    bundle3 = pb.read_bundle(with_host)
    assert bundle3.projects[0].hosts_known is True
    assert [h.ip for h in bundle3.projects[0].host_assets] == ["10.0.0.10"]


def test_seal_envelope_matches_export_bundle_output(bundle_env, tmp_path):
    """``seal_envelope`` 是服务端"内存出包"的公开入口，与 ``export_bundle`` 同源。"""
    project = _make_project("信封项目", targets=[_target("甲-门户")])

    path = _export([project], tmp_path / "file.iims.json")
    from_file = json.loads(path.read_text(encoding="utf-8"))

    payload = pb.build_payload([project], include_secrets=True)
    sealed = pb.seal_envelope(payload, PASSPHRASE)

    assert sealed["encrypted"] is True
    assert sealed["contains_secrets"] == from_file["contains_secrets"]
    # 用同一口令能解回同一份 payload（信封头参与 AAD，格式必须完全一致）
    assert pb._open(sealed, PASSPHRASE) == pb._open(from_file, PASSPHRASE)


def test_seal_envelope_requires_passphrase(bundle_env):
    """空口令 ⇒ 中文 `BundleError`（与 `export_bundle` 同一条口径）。"""
    with pytest.raises(pb.BundleError):
        pb.seal_envelope({"projects": []}, "   ")


# ---------- 上报令牌哈希随包迁移（v1.1.4） ----------
#
# `host_assets[*]` 新增两个可选键：`agent_token_hash`（64 位小写 hex）与
# `agent_token_created_at`。**非空才写**（与实例 password 键省略约定一致）；
# 键缺失/为空在导入端都表示"不动本地令牌"。

_TOKEN_HASH = "a" * 64
_BAD_HASHES = ["", "zzz", "a" * 63, "a" * 64 + "x", "0x" + "a" * 62]


def test_host_asset_token_fields_roundtrip(bundle_env, tmp_path):
    """带令牌哈希的主机条目：解析保留、to_dict 回写、创建时间随行。"""
    from iims_server.core.models import HostAsset

    asset = HostAsset(ip="10.0.0.10", agent_token_hash=_TOKEN_HASH,
                      agent_token_created_at="2026-11-08T10:00:00+08:00")
    assert asset.to_dict()["agent_token_hash"] == _TOKEN_HASH
    assert asset.to_dict()["agent_token_created_at"] == "2026-11-08T10:00:00+08:00"

    restored = HostAsset.from_dict(asset.to_dict())
    assert restored.agent_token_hash == _TOKEN_HASH
    assert restored.agent_token_created_at == "2026-11-08T10:00:00+08:00"


def test_host_asset_without_token_omits_the_keys(bundle_env):
    """没令牌 ⇒ to_dict **不写**这两个键（不是空串冒充）。"""
    from iims_server.core.models import HostAsset

    data = HostAsset(ip="10.0.0.10").to_dict()
    assert "agent_token_hash" not in data
    assert "agent_token_created_at" not in data


def test_host_asset_sanitizes_malformed_token_hash(bundle_env):
    """非法哈希（缺键/非 hex/长度不对）一律清洗成空串，**绝不丢主机**。

    大写 hex 不算非法：清洗前统一小写化（服务端 ``hexdigest()`` 本来就是小写，
    宽进严出只针对"形状"，不针对大小写）。
    """
    from iims_server.core.models import HostAsset

    for bad in _BAD_HASHES:
        asset = HostAsset.from_dict({"ip": "10.0.0.10", "agent_token_hash": bad})
        assert asset.agent_token_hash == "", f"非法哈希 {bad!r} 应被清洗"
        assert asset.ip == "10.0.0.10", "主机条目本身必须保留"

    upper = HostAsset.from_dict({"ip": "10.0.0.10", "agent_token_hash": "A" * 64})
    assert upper.agent_token_hash == "a" * 64, "大写 hex 规范化为小写"


def test_host_asset_rejects_non_hex64_token_hash(bundle_env):
    """形状守卫：非 64 位 hex 的垃圾值一律清洗成空串。"""
    from iims_server.core.models import HostAsset

    for bad in ["", "zzz", "a" * 63, "a" * 64 + "x", "0x" + "a" * 62, None, 12345]:
        asset = HostAsset.from_dict({"ip": "10.0.0.10", "agent_token_hash": bad})
        assert asset.agent_token_hash == ""


def test_plaintext_bundle_with_token_hash_is_readable(bundle_env, tmp_path):
    """手写明文包带令牌键：解析出哈希；加密封包后解回一致（AAD 不受影响）。"""
    def _write(path, entry):
        path.write_text(
            json.dumps({
                "format": pb.FORMAT, "format_version": pb.FORMAT_VERSION,
                "encrypted": False, "contains_secrets": False, "projects": [entry],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    path = tmp_path / "tokens.iims.json"
    _write(path, {
        "project_id": "p-t", "name": "令牌项目", "targets": [], "db_instances": [],
        "share": {},
        "host_assets": [{
            "ip": "10.0.0.10", "type": "linux", "environment": "production",
            "enabled": True, "notes": "", "collection_method": "agent",
            "agent_token_hash": _TOKEN_HASH,
            "agent_token_created_at": "2026-11-08T10:00:00+08:00",
        }],
    })
    bundle = pb.read_bundle(path)
    entry = bundle.projects[0]
    assert entry.hosts_known is True
    assert [h.agent_token_hash for h in entry.host_assets] == [_TOKEN_HASH]

    # 服务端 seal_envelope 出包 → read_bundle 解回：令牌字段原样保留
    sealed = pb.seal_envelope({"app_version": "", "projects": [{
        "project_id": "p-t", "name": "令牌项目", "targets": [], "db_instances": [],
        "share": {}, "host_assets": [entry.host_assets[0].to_dict()],
    }]}, PASSPHRASE)
    sealed_path = tmp_path / "sealed.iims.json"
    sealed_path.write_text(json.dumps(sealed, ensure_ascii=False), encoding="utf-8")
    bundle2 = pb.read_bundle(sealed_path, passphrase=PASSPHRASE)
    assert bundle2.projects[0].host_assets[0].agent_token_hash == _TOKEN_HASH


def test_import_report_summary_mentions_tokens():
    """ImportReport 摘要：令牌计数 >0 才显示；冲突单独成句。"""
    report = pb.ImportReport(items=3, agent_tokens_restored=2, agent_tokens_conflicts=1)
    text = report.summary()
    assert "迁移上报令牌 2 个" in text
    assert "1 个上报令牌因已被其他主机占用而跳过" in text

    plain = pb.ImportReport(items=3)
    assert "令牌" not in plain.summary()
