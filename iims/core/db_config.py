"""数据库巡检配置持久化：db_instances.json 的 JSON 存取。

复用 core/config.py 的通用助手（backup_corrupt_file / read_json_list_with_status /
write_json_atomic），因此与 targets.json、share.json 的行为一致：按 DATA_DIR 现值
计算路径、损坏即改名备份并静默回退、保存走原子写。core 层不依赖 Qt。

项目化（v0.3）：路径 = config.scoped_root(DATA_DIR) / db_instances.json。
基目录仍是本模块的 DATA_DIR（保留既有 monkeypatch 点），项目维度从
config.ACTIVE_PROJECT 的现值叠加。
"""

from __future__ import annotations

import json
from pathlib import Path

from . import config
from .config import (
    DATA_DIR,
    read_json_list_with_status,
    write_json_atomic,
)
from .db_models import DbInstance, validate_instance

__all__ = [
    "DATA_DIR",
    "load_instances",
    "load_instances_from",
    "load_instances_with_status",
    "save_instances",
]

#: 实例配置文件名（与 targets.json 同目录）
INSTANCES_FILENAME = "db_instances.json"


def ensure_dirs() -> None:
    """确保当前作用域的配置目录存在（按 DATA_DIR 与 ACTIVE_PROJECT 的现值）。"""
    config.scoped_root(DATA_DIR).mkdir(parents=True, exist_ok=True)


def _instances_path() -> Path:
    # 基目录按本模块 DATA_DIR 的现值（保留这个 monkeypatch 点），
    # 项目维度按 config.ACTIVE_PROJECT 的现值叠加，故切换项目立即生效。
    return config.scoped_root(DATA_DIR) / INSTANCES_FILENAME


def _parse_instance(item) -> DbInstance | None:
    """把单个 JSON 元素解析为合法 DbInstance；非字典或字段非法时返回 None。"""
    if not isinstance(item, dict):
        return None
    try:
        instance = DbInstance.from_dict(item)
    except (TypeError, ValueError):
        return None
    if validate_instance(instance):
        # 字段非法（名称/类型/主机/端口/超时），跳过该项
        return None
    return instance


def load_instances_with_status() -> tuple[list[DbInstance], bool]:
    """读取实例列表，返回 (instances, recovered_from_corruption)。

    recovered_from_corruption 为 True 表示本次发生过「整文件损坏恢复」
    （JSON 无法解析 / 顶层不是 list / 读取失败，原文件被改名备份并返回空列表）。
    文件不存在（首次运行，默认为空数组）或仅个别项非法不算恢复。
    """
    return read_json_list_with_status(
        _instances_path(), _parse_instance, default_factory=list
    )


def load_instances() -> list[DbInstance]:
    """读取实例列表（保持既有语义，详见 load_instances_with_status）。"""
    return load_instances_with_status()[0]


def load_instances_from(path: Path | str) -> list[DbInstance]:
    """从显式指定的文件读取实例列表（供迁移等按路径指定的场景使用）。

    与 load_instances_with_status 的差别：不做「损坏即备份并静默回退」，
    文件不存在/不可读抛 OSError，内容非法 JSON 或顶层不是数组抛 ValueError；
    仅个别元素非法时跳过该元素。
    """
    text = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"文件不是合法 JSON：{exc}") from exc
    if not isinstance(data, list):
        raise ValueError("文件顶层必须是 JSON 数组")
    parsed = (_parse_instance(item) for item in data)
    return [instance for instance in parsed if instance is not None]


def save_instances(instances: list[DbInstance]) -> None:
    """把实例列表写入 db_instances.json（原子写：临时文件 + os.replace）。"""
    ensure_dirs()
    write_json_atomic(_instances_path(), [i.to_dict() for i in instances])
