"""数据库实例配置持久化：db_instances.json 的 JSON 存取。

复用 core/config.py 的通用助手（backup_corrupt_file / read_json_list_with_status /
write_json_atomic），因此与 targets.json、share.json 的行为一致：按 DATA_DIR 现值
计算路径、损坏即改名备份并静默回退、保存走原子写。core 层不依赖 Qt。
"""

from __future__ import annotations

from pathlib import Path

from .config import (
    DATA_DIR,
    read_json_list_with_status,
    write_json_atomic,
)
from .db_models import DbInstance, validate_instance

__all__ = [
    "DATA_DIR",
    "load_instances",
    "load_instances_with_status",
    "save_instances",
]

#: 实例配置文件名（与 targets.json 同目录）
INSTANCES_FILENAME = "db_instances.json"


def ensure_dirs() -> None:
    """确保数据目录存在（按 DATA_DIR 的现值）。"""
    DATA_DIR.mkdir(parents=True, exist_ok=True)


def _instances_path() -> Path:
    # 按 DATA_DIR 的“现值”计算，使测试可通过 monkeypatch DATA_DIR 重定向读写位置。
    return DATA_DIR / INSTANCES_FILENAME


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


def save_instances(instances: list[DbInstance]) -> None:
    """把实例列表写入 db_instances.json（原子写：临时文件 + os.replace）。"""
    ensure_dirs()
    write_json_atomic(_instances_path(), [i.to_dict() for i in instances])
