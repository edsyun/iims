"""db_config 模块离线测试：数据库实例配置持久化与容错。

沿用 test_config.py 的做法：monkeypatch DATA_DIR 到临时目录，
不触碰真实用户配置。覆盖默认空列表、往返、原子写、损坏备份与字段容错。
"""

import json
import os
from pathlib import Path

import pytest

import iims_server.core.db_config as db_config
from iims_server.core.db_models import DbInstance


def _sample_instances() -> list[DbInstance]:
    return [
        DbInstance(name="海南日销品26版系统-订单库", kind="mysql", host="10.0.0.1",
                   port=3306, username="root", password="p@ss", database="portal",
                   timeout_seconds=5.0, enabled=True, note="中文备注"),
        DbInstance(name="新零售平台26版系统-缓存", kind="redis", host="10.0.0.2",
                   port=6379, password="redis-secret", database="", enabled=False),
        DbInstance(name="新零售平台26版系统-分析库", kind="doris", host="10.0.0.3",
                   port=9030, username="doris", database="ods"),
    ]


def test_load_missing_file_returns_empty_and_does_not_write(monkeypatch, tmp_path):
    """配置缺失时返回空列表（默认内容为空数组），且读取不写盘。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    assert db_config.load_instances() == []
    assert not (tmp_path / "db_instances.json").exists()
    items, recovered = db_config.load_instances_with_status()
    assert items == [] and recovered is False


def test_save_load_roundtrip(monkeypatch, tmp_path):
    """保存后可原样读回；文件为 UTF-8、含中文、带缩进。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    instances = _sample_instances()
    db_config.save_instances(instances)
    instances_file = tmp_path / "db_instances.json"
    assert instances_file.exists()
    assert db_config.load_instances() == instances
    text = instances_file.read_text(encoding="utf-8")
    assert "中文备注" in text
    assert "    " in text


def test_save_empty_list_writes_empty_array(monkeypatch, tmp_path):
    """保存空列表写出 []，读回仍为空列表。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    db_config.save_instances([])
    instances_file = tmp_path / "db_instances.json"
    assert json.loads(instances_file.read_text(encoding="utf-8")) == []
    assert db_config.load_instances() == []


def test_save_uses_atomic_replace(monkeypatch, tmp_path):
    """保存走「临时文件 + 原子替换」：调用 os.replace 且不残留临时文件。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    calls: list[tuple[str, str]] = []
    real_replace = os.replace

    def spy(src, dst):
        calls.append((str(src), str(dst)))
        return real_replace(src, dst)

    # 原子写实现位于 config.write_json_atomic，故 spy 全局 os.replace 即可拦截
    monkeypatch.setattr(os, "replace", spy)
    db_config.save_instances(_sample_instances())

    assert len(calls) == 1
    src, dst = calls[0]
    assert dst == str(tmp_path / "db_instances.json")
    assert src != dst  # 先写临时文件再替换
    assert Path(src).parent == tmp_path  # 同目录，保证替换为原子操作
    assert not Path(src).exists()  # 临时文件已被替换掉
    assert list(tmp_path.glob("*.tmp")) == []


def test_load_corrupt_json_backup(monkeypatch, tmp_path):
    """JSON 无法解析：备份改名、回退空列表、recovered 为 True。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    instances_file = tmp_path / "db_instances.json"
    instances_file.write_text("{{{ this is not json", encoding="utf-8")

    items, recovered = db_config.load_instances_with_status()
    assert items == [] and recovered is True
    backups = list(tmp_path.glob("db_instances.json.corrupt-*.json"))
    assert len(backups) == 1
    assert not instances_file.exists()  # 原文件仅被改名备份
    assert backups[0].read_text(encoding="utf-8") == "{{{ this is not json"


def test_load_top_level_not_list_backup(monkeypatch, tmp_path):
    """顶层不是 JSON 数组：同样备份并回退空列表。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    (tmp_path / "db_instances.json").write_text('{"a": 1}', encoding="utf-8")

    items, recovered = db_config.load_instances_with_status()
    assert items == [] and recovered is True
    assert len(list(tmp_path.glob("db_instances.json.corrupt-*.json"))) == 1


def test_load_empty_file_returns_empty(monkeypatch, tmp_path):
    """空文件视为损坏（无法解析）——备份后回退空列表。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    (tmp_path / "db_instances.json").write_text("", encoding="utf-8")

    items, recovered = db_config.load_instances_with_status()
    assert items == [] and recovered is True
    assert len(list(tmp_path.glob("db_instances.json.corrupt-*.json"))) == 1


def test_load_skips_invalid_items_without_backup(monkeypatch, tmp_path):
    """个别项非法（空名称 / 类型不支持 / 非字典）跳过，但不触发整体备份。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    payload = [
        {"name": "good", "kind": "mysql", "host": "10.0.0.1", "port": 3306},
        {"name": "", "kind": "mysql", "host": "10.0.0.1", "port": 3306},
        {"name": "bad-kind", "kind": "oracle", "host": "10.0.0.1", "port": 1521},
        {"name": "bad-port", "kind": "mysql", "host": "10.0.0.1", "port": 70000},
        "not-a-dict",
    ]
    (tmp_path / "db_instances.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    items, recovered = db_config.load_instances_with_status()
    assert [i.name for i in items] == ["good"]
    assert recovered is False
    assert (tmp_path / "db_instances.json").exists()  # 未触发整体备份


def test_load_missing_fields_use_defaults(monkeypatch, tmp_path):
    """缺失字段容错：端口按类型取默认值、enabled 默认 True、超时默认 5 秒。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    payload = [
        {"name": "redis-default-port", "kind": "redis", "host": "10.0.0.9"},
    ]
    (tmp_path / "db_instances.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )

    loaded = db_config.load_instances()
    assert len(loaded) == 1
    inst = loaded[0]
    assert inst.port == 6379
    assert inst.enabled is True
    assert inst.timeout_seconds == 5.0
    assert (inst.username, inst.password, inst.database, inst.note) == ("", "", "", "")


def test_load_with_status_recovered_false_for_valid_file(monkeypatch, tmp_path):
    """合法文件：recovered 为 False。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    db_config.save_instances(_sample_instances())
    items, recovered = db_config.load_instances_with_status()
    assert recovered is False
    assert len(items) == 3


def test_save_then_load_preserves_password(monkeypatch, tmp_path):
    """密码按设计以明文持久化并可读回（界面/报告层负责不展示）。"""
    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    db_config.save_instances(
        [DbInstance(name="x", kind="mysql", host="h", port=3306, password="s3cr3t")]
    )
    assert db_config.load_instances()[0].password == "s3cr3t"
    assert "s3cr3t" in (tmp_path / "db_instances.json").read_text(encoding="utf-8")


def test_instances_scoped_to_active_project(monkeypatch, tmp_path):
    """设置活动项目后实例配置落在项目目录；db_config.DATA_DIR 仍是 monkeypatch 点。"""
    import iims_server.core.config as config

    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", "p-0001")
    db_config.save_instances(_sample_instances())

    project_file = tmp_path / "projects" / "p-0001" / "db_instances.json"
    assert project_file.exists()
    assert not (tmp_path / "db_instances.json").exists()
    assert len(db_config.load_instances()) == 3


def test_instances_fall_back_without_project(monkeypatch, tmp_path):
    """未设活动项目时退回旧布局（DB_INSTANCES 落在 DATA_DIR 下）。"""
    import iims_server.core.config as config

    monkeypatch.setattr(db_config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE_PROJECT", None)
    db_config.save_instances(_sample_instances())
    assert (tmp_path / "db_instances.json").exists()
