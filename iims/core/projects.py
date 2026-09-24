"""项目管理：projects.json 注册表 + 每个项目独立的配置与报告目录（v0.3）。

一个「项目」在数据上就是一组文件：

    <DATA_DIR>/projects/<slug>/targets.json        # HTTPS 巡检目标
    <DATA_DIR>/projects/<slug>/db_instances.json   # 数据库实例
    <DATA_DIR>/projects/<slug>/share.json          # 分享配置
    <REPORTS_DIR>/<slug>/YYYY-MM-DD.html           # 该项目的报告

于是「切换项目」只是改 ``config.ACTIVE_PROJECT`` 的值——模型层、巡检引擎与报告
渲染都不需要知道「项目」这个概念。slug 一旦创建不再随改名变化，避免中文/空格/
``..`` 造成的路径穿越与改名断链。

**初始数据按系统拆成多个项目**：内置默认清单（46 个 HTTPS 目标）按名称前缀
（``models.system_of``，即「系统名-应用名」）分组，每个系统初始化成一个项目，
项目名 = 系统名（当前默认清单 → 3 个项目：8 / 19 / 19 项）。旧布局的
``targets.json`` / ``db_instances.json`` 若存在，同样按系统分发到对应项目。

core 层不依赖 Qt；JSON 存取复用 config 的通用助手（原子写 + 损坏备份 + 静默回退）。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable, Sequence

from . import config, db_config
from .models import Target, system_of

__all__ = [
    "Project",
    "ProjectError",
    "UnknownProjectError",
    "InitializationResult",
    "PROJECTS_FILENAME",
    "LAST_FILENAME",
    "is_safe_slug",
    "make_slug",
    "group_by_system",
    "default_target_groups",
    "projects_root",
    "project_dir",
    "project_reports_dir",
    "load_projects",
    "load_projects_with_status",
    "save_projects",
    "get_project",
    "create_project",
    "rename_project",
    "delete_project",
    "retire_default_projects",
    "ensure_project_dir",
    "count_project_items",
    "load_last_slug",
    "set_last_slug",
    "resolve_active_slug",
    "initialize_projects",
    "legacy_report_files",
    "archive_legacy_reports",
]

#: 项目注册表文件名（与 targets.json 同目录）
PROJECTS_FILENAME = "projects.json"
#: 记录「上次打开的项目」的单行文本文件名
LAST_FILENAME = "last_project"

#: slug 只允许 ASCII 字母数字与 . _ -，便于安全地做目录名
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
#: 报告文件名（仅这类文件会被当作"旧报告"归档）
_REPORT_NAME_RE = re.compile(r"\d{4}-\d{2}-\d{2}\.html")


class ProjectError(Exception):
    """项目操作中的可预期错误（名称为空、slug 非法、重名等）。"""


class UnknownProjectError(ProjectError):
    """指定的 slug 不在注册表中。"""

    def __init__(self, slug: str) -> None:
        super().__init__(f"项目不存在：{slug}")
        self.slug = slug


@dataclass
class Project:
    """一个项目：稳定的 slug（目录名）+ 可改的显示名。"""

    slug: str
    name: str
    customer: str = ""
    note: str = ""
    created_at: str = ""
    #: 稳定标识（uuid4 hex）：导出/导入时用于识别「同一个项目」。
    #: 老注册表没有这个字段，`load_projects_with_status()` 会懒补齐并落盘一次。
    project_id: str = ""

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "name": self.name,
            "customer": self.customer,
            "note": self.note,
            "created_at": self.created_at,
            "project_id": self.project_id,
        }

    @classmethod
    def from_dict(cls, data) -> "Project":
        """从 JSON 字典构造；字段非法时抛 ValueError（由调用方决定是否跳过）。"""
        if not isinstance(data, dict):
            raise ValueError("项目必须是 JSON 对象")
        slug = data.get("slug")
        name = data.get("name")
        if not isinstance(slug, str) or not is_safe_slug(slug):
            raise ValueError("项目 slug 非法")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("项目名称不能为空")
        return cls(
            slug=slug,
            name=name.strip(),
            customer=str(data.get("customer") or "").strip(),
            note=str(data.get("note") or "").strip(),
            created_at=str(data.get("created_at") or "").strip(),
            project_id=str(data.get("project_id") or "").strip(),
        )


@dataclass
class InitializationResult:
    """项目初始化结果（created 为空表示本次未初始化：注册表已存在或没有可用数据）。"""

    created: list[Project] = field(default_factory=list)
    legacy_reports: list[Path] = field(default_factory=list)

    def performed(self) -> bool:
        return bool(self.created)


# ============ slug 与路径 ============

def is_safe_slug(slug: str) -> bool:
    """slug 是否是安全的单层目录名（拒绝空、超长、含分隔符、`.`/`..`、结尾点）。"""
    if not slug or len(slug) > 64:
        return False
    if not _SLUG_RE.fullmatch(slug) or slug.endswith("."):
        return False
    return slug not in (".", "..")


def make_slug(name: str, existing: Iterable[str]) -> str:
    """生成唯一且稳定的 slug：``p-0001``；名称含 ASCII 词时附安全尾缀（如 ``p-0001-hainan``）。

    唯一性按 ``p-%04d`` 前缀判定（含已带尾缀的 slug），因此不会与既有项目冲突。
    ``existing`` 应传 ``_taken_slugs()``——**只传注册表是不够的**：删项目时若保留了报告，
    复用同一个 slug 会让新项目凭空继承旧项目的报告目录。
    """
    taken = list(existing)
    index = 1
    while True:
        base = f"p-{index:04d}"
        if not any(s == base or s.startswith(f"{base}-") for s in taken):
            break
        index += 1
    suffix = _slug_suffix(name)
    return f"{base}-{suffix}" if suffix else base


def _taken_slugs() -> set[str]:
    """已被占用的 slug：注册表 ∪ 仍在磁盘上的项目配置目录 ∪ 报告目录。

    后两者覆盖「删了项目但保留数据」的情况：如果只按注册表判重，新建项目会复用
    同一个 slug，从而把上一个项目遗留的报告目录当成自己的（历史列表凭空多出旧报告）。
    顺带也避开报告根目录下用户自建的同名目录。
    """
    taken = {project.slug for project in load_projects()}
    for root in (projects_root(), Path(config.REPORTS_DIR)):
        try:
            taken.update(entry.name for entry in root.iterdir() if entry.is_dir())
        except OSError:
            continue
    return taken


def _slug_suffix(name: str) -> str:
    """从名称中提取第一个 ASCII 词作为可读尾缀；提取不到则返回空串。"""
    match = re.search(r"[A-Za-z][A-Za-z0-9]{1,15}", name or "")
    return match.group(0).lower() if match else ""


def projects_root() -> Path:
    """项目目录的根：<DATA_DIR>/projects（按现值计算）。"""
    return config.DATA_DIR / config.PROJECTS_DIRNAME


def project_dir(slug: str) -> Path:
    """某个项目的配置目录（不保证存在）。"""
    return projects_root() / slug


def project_reports_dir(slug: str) -> Path:
    """某个项目的报告目录（不保证存在）。"""
    return Path(config.REPORTS_DIR) / slug


def ensure_project_dir(slug: str) -> Path:
    """确保项目配置目录存在并返回它。"""
    if not is_safe_slug(slug):
        raise ProjectError(f"项目标识非法：{slug}")
    path = project_dir(slug)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _projects_path() -> Path:
    return config.DATA_DIR / PROJECTS_FILENAME


def _last_path() -> Path:
    return config.DATA_DIR / LAST_FILENAME


def _ensure_data_dir() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)


# ============ 注册表读写 ============

def _parse_project(item) -> Project | None:
    """把单个 JSON 元素解析为合法 Project；非字典或字段非法时返回 None。"""
    try:
        return Project.from_dict(item)
    except ValueError:
        return None


def load_projects_with_status() -> tuple[list[Project], bool]:
    """读取项目注册表，返回 (projects, recovered_from_corruption)。

    文件不存在（首次运行，默认为空列表）或仅个别项非法不算恢复；
    整文件损坏时改名备份并返回空列表。读出的项目保证都有 `project_id`（缺的会懒补齐）。
    """
    items, recovered = config.read_json_list_with_status(
        _projects_path(), _parse_project, default_factory=list
    )
    return _backfill_project_ids(items), recovered


def _backfill_project_ids(items: list[Project]) -> list[Project]:
    """给缺 `project_id` 的老项目补一个 uuid4 并落盘一次（幂等）。

    只在确实有缺失时才写盘；只读场景（写失败）不抛异常——内存里仍返回补齐后的对象，
    下次成功写入时再持久化。老项目因此不需要手写迁移脚本。
    """
    if not any(not project.project_id for project in items):
        return items

    taken = {project.project_id for project in items if project.project_id}
    patched: list[Project] = []
    for project in items:
        if project.project_id:
            patched.append(project)
            continue
        new_id = uuid.uuid4().hex
        while new_id in taken:      # 极端情况下的重复保护
            new_id = uuid.uuid4().hex
        taken.add(new_id)
        patched.append(replace(project, project_id=new_id))
    try:
        save_projects(patched)
    except OSError:
        pass
    return patched


def load_projects() -> list[Project]:
    """读取项目注册表（保持既有语义，详见 load_projects_with_status）。"""
    return load_projects_with_status()[0]


def save_projects(projects: list[Project]) -> None:
    """把项目注册表原子写入 projects.json。"""
    _ensure_data_dir()
    config.write_json_atomic(_projects_path(), [p.to_dict() for p in projects])


def get_project(slug: str | None) -> Project | None:
    """按 slug 查项目；不存在返回 None。"""
    if not slug:
        return None
    for project in load_projects():
        if project.slug == slug:
            return project
    return None


# ============ 项目增删改 ============

def create_project(
    name: str,
    *,
    slug: str | None = None,
    customer: str = "",
    note: str = "",
    seed_defaults: bool = False,
    copy_from: str | None = None,
    project_id: str | None = None,
) -> Project:
    """新建项目目录并登记到注册表，返回新项目。

    - ``seed_defaults=True``：写入内置默认巡检清单（46 个 HTTPS 目标）。
    - ``copy_from=<slug>``：复制来源项目的三个配置文件（不存在则跳过）。
    - ``project_id``：导入配置包时沿用包里的稳定标识；若已被现有项目占用则改为新生成
      （避免两个项目共享同一 id），传 None 时总是新生成。
    - 先落项目目录、后写注册表，避免注册表指向不存在的目录。
    """
    name = (name or "").strip()
    if not name:
        raise ProjectError("项目名称不能为空")

    projects = load_projects()
    if slug is None:
        slug = make_slug(name, _taken_slugs())
    if not is_safe_slug(slug):
        raise ProjectError(f"项目标识非法：{slug}")
    if any(p.slug == slug for p in projects):
        raise ProjectError(f"项目标识已存在：{slug}")
    if project_dir(slug).exists() or project_reports_dir(slug).exists():
        # 显式指定 slug 时也要挡住"复用留有数据的目录"，否则会继承上一个项目的配置/报告
        raise ProjectError(f"项目标识已被磁盘上的目录占用：{slug}")

    taken_ids = {p.project_id for p in projects if p.project_id}
    if not project_id or project_id in taken_ids:
        project_id = uuid.uuid4().hex

    project = Project(
        slug=slug,
        name=name,
        customer=(customer or "").strip(),
        note=(note or "").strip(),
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        project_id=project_id,
    )
    target_dir = ensure_project_dir(slug)

    if copy_from:
        source_dir = project_dir(copy_from)
        for filename in ("targets.json", "db_instances.json", "share.json"):
            source = source_dir / filename
            if source.exists():
                shutil.copy2(source, target_dir / filename)
    if seed_defaults:
        config.write_json_atomic(
            target_dir / "targets.json",
            [t.to_dict() for t in config.default_targets()],
        )

    save_projects([*projects, project])
    return project


def rename_project(slug: str, new_name: str) -> Project:
    """只改显示名；slug（目录名与历史报告路径）与 ``project_id``（项目身份）都保持不变。

    ``project_id`` 必须一起带过去：它是配置包导入识别"同一个项目"的依据
    （``bundle_key = project_id or name``）。重建对象时丢掉它会让落盘的注册表
    出现空 id，下次 ``load_projects()`` 的懒补齐就会**换成另一个 uuid**——
    同一个包导两次会变成两个项目。
    """
    new_name = (new_name or "").strip()
    if not new_name:
        raise ProjectError("项目名称不能为空")
    projects = load_projects()
    for index, project in enumerate(projects):
        if project.slug == slug:
            projects[index] = Project(
                slug=project.slug,
                name=new_name,
                customer=project.customer,
                note=project.note,
                created_at=project.created_at,
                project_id=project.project_id,
            )
            save_projects(projects)
            return projects[index]
    raise UnknownProjectError(slug)


def delete_project(slug: str, *, delete_reports: bool = False) -> None:
    """删除项目：移除注册表条目并删除其配置目录（默认保留报告）。"""
    if not is_safe_slug(slug):
        raise ProjectError(f"项目标识非法：{slug}")
    projects = load_projects()
    remaining = [p for p in projects if p.slug != slug]
    if len(remaining) == len(projects):
        raise UnknownProjectError(slug)

    save_projects(remaining)
    _remove_tree_within(project_dir(slug), projects_root())
    if delete_reports:
        _remove_tree_within(project_reports_dir(slug), Path(config.REPORTS_DIR))


def _remove_tree_within(path: Path, root: Path) -> None:
    """删除 path（必须位于 root 之内，防越权删除）；不存在则无操作。"""
    try:
        root_resolved = root.resolve()
        path_resolved = path.resolve()
    except OSError:
        return
    if path_resolved == root_resolved or root_resolved not in path_resolved.parents:
        # 路径不在允许范围内：拒绝删除（宁可留下垃圾目录，也不误删用户数据）
        return
    shutil.rmtree(path_resolved, ignore_errors=True)


def retire_default_projects(slugs: Sequence[str]) -> list[str]:
    """删除一批「本轮自动初始化出来的默认项目」，返回实际删除的 slug 列表。

    用于**「导入配置包即替代默认初始化」**：首次启动会先按系统建好 N 个默认项目，
    用户若在随后的项目选择器里导入了配置包，这些默认项目就应当让位。

    安全边界（调用方必须遵守）：
    - 只传**本轮** `initialize_projects()` 刚创建的那些 slug，绝不传用户既有项目；
    - 只删配置目录与注册表条目，**保留报告目录**（用户可能已把历史报告归档进去）；
      报告目录为空时会顺手删掉空目录，避免它继续占用 slug；
    - slug 已不在注册表时跳过（幂等），单个失败不影响其余。
    """
    retired: list[str] = []
    for slug in list(slugs):
        if get_project(slug) is None:
            continue
        try:
            delete_project(slug)
        except ProjectError:
            continue
        reports = project_reports_dir(slug)
        if reports.is_dir():
            try:
                if not any(reports.iterdir()):
                    reports.rmdir()
            except OSError:
                pass
        retired.append(slug)
    return retired


def count_project_items(slug: str) -> tuple[int, int]:
    """统计项目的 (HTTPS 目标数, 数据库实例数)，用于界面展示；读不到时返回 (0, 0)。"""
    directory = project_dir(slug)

    def _count(filename: str) -> int:
        path = directory / filename
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return 0
        return len(data) if isinstance(data, list) else 0

    return _count("targets.json"), _count("db_instances.json")


# ============ 记住/解析当前项目 ============

def load_last_slug() -> str | None:
    """读取"上次打开的项目"slug；文件缺失/为空/不可读时返回 None。"""
    try:
        text = _last_path().read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def set_last_slug(slug: str) -> None:
    """记录"上次打开的项目"（原子写，失败静默——它只是便利信息）。"""
    _ensure_data_dir()
    handle = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=config.DATA_DIR,
        prefix=f".{LAST_FILENAME}.", suffix=".tmp", delete=False,
    )
    try:
        with handle:
            handle.write(slug)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(handle.name, _last_path())
    except OSError:
        try:
            os.unlink(handle.name)
        except OSError:
            pass


def resolve_active_slug(explicit: str | None = None) -> str | None:
    """解析本次要使用的项目 slug。

    优先级：显式指定（必须存在，否则抛 UnknownProjectError）→ 上次打开的项目 →
    None（表示按旧布局/单项目运行）。
    """
    known = {p.slug for p in load_projects()}
    if explicit:
        if explicit not in known:
            raise UnknownProjectError(explicit)
        return explicit
    last = load_last_slug()
    return last if last in known else None


# ============ 按系统分组与初始化 ============

def group_by_system(items: Sequence) -> list[tuple[str, list]]:
    """按名称前缀（``models.system_of`` 的「系统名-应用名」规则）分组。

    返回 ``[(系统名, [条目, ...]), ...]``，**保持首次出现的顺序**，便于稳定地生成
    项目顺序与 slug。名称不含分隔符时归入「未分组」。Target 与 DbInstance 都有
    ``name`` 字段，因此两者共用本函数。
    """
    order: list[str] = []
    groups: dict[str, list] = {}
    for item in items:
        system = system_of(getattr(item, "name", ""))
        if system not in groups:
            groups[system] = []
            order.append(system)
        groups[system].append(item)
    return [(system, groups[system]) for system in order]


def default_target_groups() -> list[tuple[str, list[Target]]]:
    """把内置默认清单按系统分组（当前为 3 组：8 / 19 / 19，共 46 项）。"""
    return group_by_system(config.default_targets())


def _read_legacy_targets() -> list[Target]:
    """初始化时的目标来源：旧布局 targets.json（若有）否则内置默认清单。

    旧文件损坏时按既有约定改名备份并回退为内置清单，不让首次启动直接失败。
    """
    path = config.DATA_DIR / "targets.json"
    if not path.exists():
        return config.default_targets()
    try:
        return config.load_targets_from(path)
    except (OSError, ValueError):
        config.backup_corrupt_file(path)
        return config.default_targets()


def _read_legacy_instances() -> list:
    """初始化时的实例来源：旧布局 db_instances.json（若有）否则空列表。"""
    path = config.DATA_DIR / db_config.INSTANCES_FILENAME
    if not path.exists():
        return []
    try:
        return db_config.load_instances_from(path)
    except (OSError, ValueError):
        config.backup_corrupt_file(path)
        return []


def initialize_projects() -> InitializationResult:
    """首次运行初始化项目：**按系统把初始数据拆成多个项目**。

    - 幂等：``projects.json`` 已存在时直接返回空结果（不做任何事）。
    - 数据来源：旧布局的 ``targets.json``（否则内置默认清单）+ ``db_instances.json``（否则空）。
    - 每个系统一个项目，项目名 = 系统名；各自写入属于自己的巡检项目（目标 / 实例）。
    - 旧 ``share.json`` 存在时复制到每个项目（分享配置不丢）。
    - 旧配置与旧报告**保留在原处不删除**，便于人工核对；已写入项目的只是分发结果。
    """
    if _projects_path().exists():
        return InitializationResult()

    targets = _read_legacy_targets()
    instances = _read_legacy_instances()
    target_groups = group_by_system(targets)
    instance_groups = {system: items for system, items in group_by_system(instances)}

    # 项目顺序：先按目标出现的系统顺序，再补只有实例的系统
    names = [system for system, _ in target_groups]
    names.extend(system for system in instance_groups if system not in names)
    if not names:
        # 显式配置为空（如 targets.json 为 []）：不凭空造项目
        return InitializationResult()

    targets_by_system = dict(target_groups)
    legacy_share = config.DATA_DIR / "share.json"
    created: list[Project] = []
    for system in names:
        project = create_project(system)
        target_dir = ensure_project_dir(project.slug)
        if targets_by_system.get(system):
            config.write_json_atomic(
                target_dir / "targets.json",
                [t.to_dict() for t in targets_by_system[system]],
            )
        if instance_groups.get(system):
            config.write_json_atomic(
                target_dir / db_config.INSTANCES_FILENAME,
                [i.to_dict() for i in instance_groups[system]],
            )
        if legacy_share.exists():
            try:
                shutil.copy2(legacy_share, target_dir / "share.json")
            except OSError:
                pass
        created.append(project)

    set_last_slug(created[0].slug)
    return InitializationResult(created=created, legacy_reports=legacy_report_files())


def legacy_report_files() -> list[Path]:
    """列出报告根目录下的旧报告（仅 ``YYYY-MM-DD.html``，不含项目子目录）。"""
    root = Path(config.REPORTS_DIR)
    if not root.is_dir():
        return []
    return sorted(
        p for p in root.glob("*.html") if _REPORT_NAME_RE.fullmatch(p.name)
    )


def archive_legacy_reports(slug: str) -> list[Path]:
    """把旧报告移动到项目报告目录（只移动不解析）；返回移动后的路径列表。"""
    destination_dir = project_reports_dir(slug)
    moved: list[Path] = []
    for source in legacy_report_files():
        destination_dir.mkdir(parents=True, exist_ok=True)
        destination = destination_dir / source.name
        try:
            if destination.exists():
                # 同名报告已存在：保留项目内那份，旧文件不覆盖
                continue
            os.replace(source, destination)
        except OSError:
            continue
        moved.append(destination)
    return moved
