"""数据存储目录设置：首次启动可选择「配置 + 每日报告」的存放位置（v0.3）。

两种布局：

- **默认（未设置 / 老用户升级）**：保持历史布局——配置在平台默认应用目录，
  报告在 ``~/Documents/巡检报告``。**不做任何搬迁**。
- **自定义**：选定一个「数据存储根目录」S，配置放 ``S/config``，报告放 ``S/reports``。

设置文件本身**必须放在固定位置**（平台默认应用目录下的 ``settings.json``），
否则会出现"要先读设置才知道设置在哪"的循环依赖。

约定：
- 本模块只在启动流程（``main.py`` / ``cli.py``）里被**显式调用**，导入期不改动任何路径，
  因此测试可以安全 import（`tests/conftest.py` 会把 ``SETTINGS_DIR`` 重定向到临时目录）。
- ``apply()`` 会同步 config / db_config / report 三处的模块级路径——它们各自持有
  monkeypatch 点（见 AGENTS.md §2 第 5 条），换目录时必须一起改，否则会出现
  "配置在新目录、报告还写旧目录"这类半生效状态。

core 层不依赖 Qt。
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import config, db_config, report

__all__ = [
    "CONFIG_SUBDIR",
    "REPORTS_SUBDIR",
    "SETTINGS_FILENAME",
    "SETTINGS_DIR",
    "StorageLayout",
    "default_layout",
    "custom_layout",
    "suggested_root",
    "settings_path",
    "is_configured",
    "load",
    "save",
    "clear",
    "apply",
    "validate",
    "describe",
    "display_root",
    "existing_data_hint",
]

#: 自定义存储根目录下的两个子目录名
CONFIG_SUBDIR = "config"
REPORTS_SUBDIR = "reports"
#: 设置文件名
SETTINGS_FILENAME = "settings.json"

#: 设置文件所在目录（固定位置，指向平台默认应用目录）。
#: 这是可 monkeypatch 的模块级名字：测试与冒烟必须重定向它，避免读写真实用户目录。
SETTINGS_DIR: Path = config._default_data_dir()


@dataclass(frozen=True)
class StorageLayout:
    """一份存储布局：配置目录 + 报告目录。"""

    data_dir: Path
    reports_dir: Path

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "data_dir": str(self.data_dir),
            "reports_dir": str(self.reports_dir),
        }

    @classmethod
    def from_dict(cls, data) -> "StorageLayout":
        """从 JSON 字典构造；字段非法时抛 ValueError（由调用方决定回退）。"""
        if not isinstance(data, dict):
            raise ValueError("设置必须是 JSON 对象")
        data_dir = data.get("data_dir")
        reports_dir = data.get("reports_dir")
        if not isinstance(data_dir, str) or not data_dir.strip():
            raise ValueError("data_dir 非法")
        if not isinstance(reports_dir, str) or not reports_dir.strip():
            raise ValueError("reports_dir 非法")
        return cls(Path(data_dir).expanduser(), Path(reports_dir).expanduser())


def settings_path() -> Path:
    """设置文件的完整路径（按 SETTINGS_DIR 的现值计算）。"""
    return Path(SETTINGS_DIR) / SETTINGS_FILENAME


def default_layout() -> StorageLayout:
    """历史布局：配置在平台默认应用目录，报告在 ~/Documents/巡检报告。"""
    return StorageLayout(
        data_dir=config._default_data_dir(),
        reports_dir=Path.home() / "Documents" / "巡检报告",
    )


def custom_layout(root: str | Path) -> StorageLayout:
    """自定义布局：配置放 <root>/config，报告放 <root>/reports。"""
    base = Path(root).expanduser()
    return StorageLayout(
        data_dir=base / CONFIG_SUBDIR, reports_dir=base / REPORTS_SUBDIR
    )


def suggested_root() -> Path:
    """首次运行时给「自定义目录」预填的建议值（用户可见、易备份）。"""
    return Path.home() / "Documents" / "IIMS"


def is_configured() -> bool:
    """是否已保存过存储目录设置（决定要不要弹首次引导）。"""
    return load() is not None


def load() -> StorageLayout | None:
    """读取已保存的布局；文件缺失/损坏/字段非法时返回 None（按未配置处理）。"""
    path = settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    try:
        return StorageLayout.from_dict(data)
    except ValueError:
        return None


def save(layout: StorageLayout) -> None:
    """把布局原子写入 settings.json（父目录不存在时创建）。"""
    directory = Path(SETTINGS_DIR)
    directory.mkdir(parents=True, exist_ok=True)
    config.write_json_atomic(settings_path(), layout.to_dict())


def clear() -> None:
    """删除设置文件（下次启动会重新引导）；文件不存在时无操作。"""
    try:
        settings_path().unlink()
    except OSError:
        pass


def validate(layout: StorageLayout) -> list[str]:
    """校验布局是否可用，返回错误列表（空表示通过）。

    会尝试创建目录并写入一个临时文件，确保"能选"就等于"能用"；
    失败时给出可操作的中文提示。
    """
    errors: list[str] = []
    for label, path in (("配置目录", layout.data_dir), ("报告目录", layout.reports_dir)):
        if not str(path).strip():
            errors.append(f"{label}不能为空")
            continue
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append(f"{label}无法创建：{path}（{exc}）")
            continue
        if not path.is_dir():
            errors.append(f"{label}不是目录：{path}")
            continue
        try:
            handle = tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=path, prefix=".iims-write-test-", delete=False
            )
            with handle:
                handle.write("ok")
            os.unlink(handle.name)
        except OSError as exc:
            errors.append(f"{label}不可写：{path}（{exc}）")
    return errors


def apply(layout: StorageLayout) -> None:
    """把布局落到进程内所有路径持有者上（config / db_config / report）。

    之后所有读写都会走新目录；``config.DATA_DIR`` 是配置与项目的根，
    ``config.REPORTS_DIR`` 是报告根（项目维度由 ``config.reports_dir()`` 再叠加）。
    """
    config.DATA_DIR = Path(layout.data_dir)
    config.REPORTS_DIR = Path(layout.reports_dir)
    # 兼容用的旧别名常量：同步保持一致，避免留下指向旧位置的半个引用
    config.TARGETS_PATH = config.DATA_DIR / "targets.json"
    config.SHARE_PATH = config.DATA_DIR / "share.json"
    db_config.DATA_DIR = config.DATA_DIR
    report.REPORTS_DIR = config.REPORTS_DIR
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)


def describe(layout: StorageLayout) -> str:
    """给界面用的一行说明。"""
    return f"配置：{layout.data_dir}\n报告：{layout.reports_dir}"


def display_root(layout: StorageLayout) -> Path:
    """界面展示用的「存储根目录」。

    自定义布局返回根目录（``<root>/config`` 与 ``<root>/reports`` 的公共父级）；
    默认布局返回配置目录（历史布局下报告在 ~/Documents/巡检报告，不属于同一个根）。
    """
    if (
        layout.reports_dir.name == REPORTS_SUBDIR
        and layout.data_dir.name == CONFIG_SUBDIR
        and layout.data_dir.parent == layout.reports_dir.parent
    ):
        return layout.data_dir.parent
    return layout.data_dir


def existing_data_hint(layout: StorageLayout) -> str:
    """若目标位置已有数据则返回提示文案，否则空串（供界面避免误覆盖）。"""
    data_dir = Path(layout.data_dir)
    try:
        data = json.loads((data_dir / "projects.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        if (data_dir / "targets.json").exists():
            return "该目录已有单项目配置（升级前的布局），将直接沿用。"
        return ""
    if isinstance(data, list) and data:
        return f"该目录已有 {len(data)} 个项目，将直接沿用（不会覆盖）。"
    return ""
