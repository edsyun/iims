# iims_server/bundle_import.py
"""配置包导入适配器（S2 计划 Task 8）：解析 → 预览 → 落库 → `system` 回填 → slug 有条件沿用。

**为什么不直接复用 `core.project_bundle.import_bundle()`**（计划 §0.2 第 9/12 条）：

- 它把结果写进每个项目的 ``targets.json`` / ``db_instances.json``，而服务端的检查项在
  **表**里（表是唯一权威，服务端既不读也不写那两个文件）；
- 它的 `classify()` 计数是**读文件**算出来的，服务端目录里没有这些文件，会算出错的合并计数。

但它仍是**冲突语义的预言机**（按 name 合并、同名以包为准、本地独有保留、share 只被非空覆盖、
overwrite 整组替换）：本模块只做"表口径的等价实现"，并由
``tests/test_server_bundle_import.py::test_import_matches_core_oracle_for_all_three_modes``
逐字段比对两种落点。

**唯一的写入口**：项目走 ``dao.projects``（单一写入点），检查项走 ``dao.targets`` /
``dao.instances`` 的 `replace_all` / `merge_by_name`——本模块**不写任何写 SQL**
（INSERT/UPDATE/DELETE 全经 DAO），读取只用 ``SELECT``；也不自己推导 ``system``
（三个 DAO 内部已显式 ``system_of(name)``）。

**审计**：`apply` **不写**审计（Task 5 的决定）：审计行由路由层在落库后插，适配器只返回
core 的 `ImportReport` 与"服务端自己的备份目录"供页面展示。

**口令**：包里的 ``db_instances[*].password`` 是内存里的明文，读取后**立即**交给
``instances`` DAO 加密；本模块不把它写进任何预览结构、日志、审计或备份。
`preview()` 返回的 `Bundle` 是**剥掉凭据的副本**（见 `_without_secrets`）——core 的解析结果
里带着内存明文，而"预览结构里不放明文"是硬边界。

**备份**：`overwrite` / `merge` 命中已有项目时，把受影响项目的**现有行快照**写到
``<IIMS_DATA_DIR>/backups/<时间戳>/<slug>.json``（服务端自己的备份，不是 core 的文件备份），
路径经 `ImportReport.backup_dir` 返回。快照里只有密文列，没有明文。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Mapping, Sequence

from iims_server.core import config as core_config
from iims_server.core import project_bundle as core_bundle
from iims_server.core import projects as core_projects

from . import db, paths
from .dao import host_agent as agent_dao
from .dao import host_monitor as host_dao
from .dao import instances as instances_dao
from .dao import projects as projects_dao
from .dao import targets as targets_dao
from .dao.scope import Scope
from .models import NewInstance, NewTarget

__all__ = ["PlannedProject", "PreviewResult", "preview", "apply"]

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlannedProject:
    """一个待导入项目的计划（预览与落库共用同一份计算，保证两边一致）。

    ``added/updated/kept/removed`` 是**表口径**的合并计数（按去重后的身份键算，与
    ``core.project_bundle._merge_counts`` 同口径；应用巡检与数据库巡检按 ``name``、
    主机资产按 ``ip``，分组求和）：新增 / 覆盖 / 本地保留 / 整组替换时被删掉。
    ``targets`` / ``instances`` / ``hosts`` 是包内条数。

    **主机只在包带主机清单时才计入增量**（``incoming.hosts_known``）：桌面端 / CLI 的包
    不含主机信息，导入时也不动本地主机，算进来会让预览与实际落库不一致。

    ``passwords_cleared``（评审 F1）是 **merge 会清掉的现有口令条数**：同名实例在包内
    ``password == ""`` 而本地 ``password_enc`` 非空时，``merge_by_name`` 会用空串覆盖那一行
    （Task 7 的密码语义：``""`` = 显式清空），所以"包不含密码"**不是**判断依据——
    ``contains_secrets=True`` 的包里某条实例口令本来就是空时，同样会清掉本地口令。
    只有 merge 会这样（overwrite 是整组替换、new 没有本地行），所以非 merge 恒为 0。

    ``match_kind``（评审 F4）是命中的方式：``"id"``（同一项目）/ ``"name"``（仅同名）/
    ``""``（未命中）。取的就是 core `ImportPlan.match_kind` 的口径。"仅同名命中预选 merge"
    是本适配器的刻意差异，页面要能据此提示"本地存在同名但身份不同的项目，将按合并处理"。
    """

    key: str                 # bundle_key：project_id or name
    name: str
    mode: str                # "new" | "overwrite" | "merge"
    matched_slug: str        # 命中的本地项目（new 时为空）
    added: int
    updated: int
    kept: int
    removed: int
    targets: int
    instances: int
    hosts: int
    slug_to_use: str         # 预览里就能看到"这次会用哪个 slug"
    slug_reused: bool
    passwords_cleared: int   # merge 会清掉的现有口令条数（见 docstring）
    match_kind: str          # "id" | "name" | ""（与 core `ImportPlan.match_kind` 同口径）
    #: 包内带哈希的上报令牌个数（预览提示与审计用）。是**包内容**计数：merge 下本地已有
    #: 令牌的不会真被覆盖，实际写入数以 ``ImportReport.agent_tokens_restored`` 为准。
    agent_tokens: int = 0


@dataclass(frozen=True)
class PreviewResult:
    """预览结果。``bundle`` 是 core 解析结果的**去凭据副本**（同类型、结构不变）。"""

    bundle: core_bundle.Bundle
    planned: tuple[PlannedProject, ...]
    contains_secrets: bool
    skipped: int


# ---------- 本地现状：注册表 / 目录 / 表 ----------


def _registry_slugs() -> set[str]:
    """``projects.json`` 里的 slug 集合（**按原始 JSON 读**，不触发 core 的懒补齐写盘）。

    `preview()` 必须只读，而 `core.projects.load_projects()` 在"有条目缺 project_id"时
    会顺手落盘一次。判 slug 是否被占用只需要 slug 字段本身，所以这里自己读。
    """
    path = Path(core_config.DATA_DIR) / core_projects.PROJECTS_FILENAME
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return set()
    if not isinstance(data, list):
        return set()
    return {
        str(item["slug"])
        for item in data
        if isinstance(item, dict) and item.get("slug")
    }


def _taken_slugs() -> set[str]:
    """已被占用的 slug：注册表 ∪ 项目配置目录 ∪ 报告目录（core `_taken_slugs` 的口径）。

    三处都要看：只看注册表时，"删了项目但保留了报告目录/配置目录"的 slug 会在预览里被
    判成"空闲"，而 `core.projects.create_project()` 随后用
    ``项目标识已被磁盘上的目录占用`` 拒绝它——那就是**假预览**。
    """
    taken = _registry_slugs()
    for root in (core_projects.projects_root(), Path(core_config.REPORTS_DIR)):
        try:
            taken.update(entry.name for entry in root.iterdir() if entry.is_dir())
        except OSError:
            continue
    return taken


def _local_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """本地项目的表行（**表**才是服务端项目元数据的权威）。"""
    return conn.execute("SELECT * FROM project ORDER BY slug").fetchall()


def _match_incoming(incoming: core_bundle.BundleProject, by_id: dict, by_name: dict):
    """匹配本地项目：先按 `project_id`，再按 `name`（容忍身份漂移）。

    返回 ``(row, match_kind)``；不命中返回 ``(None, "")``。同名歧义（本地有多个同名项目）
    不猜——抛中文错误让用户先把本地整理干净（与"两个 incoming 命中同一个本地项目"同款）。
    """
    if incoming.project_id and incoming.project_id in by_id:
        return by_id[incoming.project_id], "id"
    matches = by_name.get(incoming.name)
    if not matches:
        return None, ""
    if len(matches) > 1:
        raise core_bundle.BundleError(
            f"本地有 {len(matches)} 个同名项目「{incoming.name}」，无法确定导入哪一个；"
            "请先在服务端把重名项目改名或删除"
        )
    return matches[0], "name"


def _reject_duplicate_names(incoming: core_bundle.BundleProject) -> None:
    """包内同名检查项：`new` / `overwrite` 走 `replace_all`，而表有
    ``UNIQUE (project_id, name)``（core 的文件口径没有这个约束）。

    在**写任何东西之前**就翻成中文可操作错误，比落库到一半再回滚更干净。

    ``label`` 里的前导空格是刻意的（F6）：中文与拉丁字母之间要有空格，否则会输出
    「多个同名应用巡检」；「数据库巡检」是纯中文，不加空格。
    """
    for label, items in (
        (" 应用巡检", incoming.targets),
        ("数据库巡检", incoming.db_instances),
    ):
        seen: set[str] = set()
        for item in items:
            if item.name in seen:
                raise core_bundle.BundleError(
                    f"配置包项目「{incoming.name}」里有多个同名{label}「{item.name}」；"
                    "同一项目内的检查项名称必须唯一，请在配置包里改名后重试"
                )
            seen.add(item.name)


def _key_counts(local: Sequence, incoming: Sequence, key) -> tuple[int, int, int]:
    """``(新增, 更新, 保留)``——按去重后的**键**集合算（与 core `_merge_counts` 同口径）。

    ``key`` 把条目映射成身份：应用巡检 / 数据库巡检用 ``name``（各自的表有
    ``UNIQUE (project_id, name)``），主机资产用 ``ip``。主机**没有** ``name`` 字段，
    沿用按 name 的写法会把所有主机塌成同一个 ``""`` 键，计数退化成 0/1/0。
    """
    local_keys = {key(item) for item in local}
    new_keys = {key(item) for item in incoming}
    return len(new_keys - local_keys), len(new_keys & local_keys), len(local_keys - new_keys)


def _name_key(item) -> str:
    """检查项 / 实例的身份键。"""
    return getattr(item, "name", "")


def _ip_key(item) -> str:
    """主机资产的身份键（主键是 ``(scope, ip)``）。"""
    return getattr(item, "ip", "")


def _agent_token_count(incoming: core_bundle.BundleProject) -> int:
    """包内带哈希的上报令牌个数（预览提示与审计计数用）。

    非法哈希已在 core 解析时清洗成空串，所以"非空"就是"可迁移"。
    """
    return sum(1 for asset in incoming.host_assets or () if asset.agent_token_hash)


def _build_plan(
    bundle: core_bundle.Bundle,
    scope: Scope,
    conn: sqlite3.Connection,
    *,
    modes: Mapping[str, str] | None = None,
) -> tuple[PlannedProject, ...]:
    """算计划：匹配 + 模式解析 + 计数 + slug 决策（`preview` 与 `apply` 共用）。

    ``modes is None`` 表示"全部用默认模式"（预览的形态）：命中 → ``merge``，未命中 → ``new``。
    默认模式与 core 的 `ImportPlan` **有一处刻意的差异**：仅 **name 命中**时 core 预选 ``new``，
    而本适配器预选 ``merge``。理由是 Task 5 评审 F3-1 的前向要求——`project_id` 在两次启动
    之间可能漂移，预选 ``new`` 会让"同一个包导两次"退化成"新建两个项目"，破坏 §A 第 3 条的
    幂等承诺；``merge`` 失败方向可自愈（且 overwrite/merge 有备份，新建没有）。
    显式传 ``modes`` 仍然完全照 core 的三种模式语义执行。

    **slug 决策**：命中 → 本地 slug（不改）；未命中 → ``source_slug`` 安全且空闲才沿用，
    否则按原规则重新分配（``make_slug``）。**顺序分配**：同一批里的多个新项目会依次占用
    自己分到的 slug（``taken`` 累加），所以预览给出的 ``slug_to_use`` 就是落库结果。
    """
    rows = _local_rows(conn)
    by_id = {row["project_id"]: row for row in rows if row["project_id"]}
    by_name: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        by_name.setdefault(row["name"], []).append(row)

    taken = _taken_slugs()
    claimed: dict[str, str] = {}
    planned: list[PlannedProject] = []

    for incoming in bundle.projects:
        _reject_duplicate_names(incoming)
        key = core_bundle.bundle_key(incoming)
        matched, match_kind = _match_incoming(incoming, by_id, by_name)
        default_mode = "merge" if matched is not None else "new"
        mode = default_mode if modes is None else modes.get(key, default_mode)
        if mode not in core_bundle.IMPORT_MODES:
            raise core_bundle.BundleError(f"未知的导入模式：{mode}")
        if matched is None:
            mode = "new"          # 没有可覆盖/合并的对象，退回新建（与 core 同）

        if mode == "new":
            matched_slug = ""
            source_slug = (incoming.source_slug or "").strip()
            if source_slug and core_projects.is_safe_slug(source_slug) and source_slug not in taken:
                slug = source_slug
            else:
                slug = core_projects.make_slug(incoming.name, taken)
            taken.add(slug)
            total = len(incoming.targets) + len(incoming.db_instances)
            added, updated, kept, removed = total, 0, 0, 0
            passwords_cleared = 0
            agent_tokens = _agent_token_count(incoming)
        else:
            matched_slug = slug = matched["slug"]
            if slug in claimed:
                raise core_bundle.BundleError(
                    f"配置包里有多个项目命中同一个本地项目「{matched['name']}」"
                    f"（{claimed[slug]} 与 {key}）；请把包内重复的项目提前合并或改名"
                )
            claimed[slug] = key
            scope.require(slug)     # 可见性先跑：越权与不存在不可区分（fail-closed）
            local_targets = targets_dao.list_for_project(scope, conn, slug)
            local_instances = instances_dao.list_for_project(scope, conn, slug)
            groups = [
                (local_targets, incoming.targets, _name_key),
                (local_instances, incoming.db_instances, _name_key),
            ]
            # 只有包**带主机清单**时才算主机增量：不带主机信息的包（桌面端 / CLI 导出）
            # 根本不会动本地主机，把它们算进"新增/覆盖/保留"会让预览与实际落库对不上。
            if incoming.hosts_known:
                groups.append(
                    (host_dao.list_assets(scope, conn, slug), incoming.host_assets, _ip_key)
                )
            added = updated = kept = 0
            for local, new, key_of in groups:
                group_added, group_updated, group_kept = _key_counts(local, new, key_of)
                added += group_added
                updated += group_updated
                kept += group_kept
            removed = kept if mode == "overwrite" else 0
            agent_tokens = _agent_token_count(incoming)
            # F1：merge 的"包内口令为空 + 本地同名行有密文"= 本次会清掉的口令条数。
            # 只看 `mode == "merge"`：overwrite 是整组替换（口令必然全换，另有备份与二次确认），
            # new 没有本地行。判据是**行级**的，所以 `contains_secrets=True` 也照样计入。
            if mode == "merge":
                local_enc = {item.name: item.password_enc for item in local_instances}
                passwords_cleared = sum(
                    1
                    for inc in incoming.db_instances
                    if inc.password == "" and local_enc.get(inc.name)
                )
            else:
                passwords_cleared = 0

        planned.append(PlannedProject(
            key=key,
            name=incoming.name,
            mode=mode,
            matched_slug=matched_slug,
            added=added,
            updated=updated,
            kept=kept,
            removed=removed,
            targets=len(incoming.targets),
            instances=len(incoming.db_instances),
            hosts=len(incoming.host_assets),
            slug_to_use=slug,
            slug_reused=bool(incoming.source_slug) and slug == incoming.source_slug,
            passwords_cleared=passwords_cleared,
            match_kind=match_kind,
            agent_tokens=agent_tokens,
        ))
    return tuple(planned)


def _without_secrets(bundle: core_bundle.Bundle) -> core_bundle.Bundle:
    """去掉凭据的副本（同类型）：密码置空串、share 置空、上报令牌哈希置空。

    core 的 `Bundle` 里留着内存明文（`DbInstance.password` 是普通字段，`repr` 也会带出来），
    而预览结果要交给页面/日志，所以**不进预览**。真正的明文只在 `apply` 内部从
    `read_bundle()` 到 DAO 加密之间存活。令牌**哈希**虽不可逆，但它是"验证某个明文
    是否正确"的凭据形态，同样按"预览结构里不放秘密"的硬边界清掉。
    """
    return replace(bundle, projects=tuple(
        replace(
            project,
            db_instances=tuple(replace(item, password="") for item in project.db_instances),
            share={},
            host_assets=tuple(
                replace(item, agent_token_hash="", agent_token_created_at="")
                for item in project.host_assets
            ),
        )
        for project in bundle.projects
    ))


# ---------- 预览 ----------


def preview(
    path: Path | str,
    *,
    passphrase: str | None,
    scope: Scope,
    conn: sqlite3.Connection,
    modes: Mapping[str, str] | None = None,
) -> PreviewResult:
    """只读：解析包 + 按表算计划与计数（不落库、不写盘、不改全局）。

    口令错误/文件过大/结构非法由 `core.project_bundle.read_bundle()` 抛中文 `BundleError`；
    包内同名检查项、本地同名歧义等由本模块抛同族的 `BundleError`。

    ``modes``（Task 13 新增的**可选关键字**，默认 `None` = 全部用默认模式）与
    :func:`apply` 的同名参数逐字同义，走的是同一个 `_build_plan`：页面在第 4 步提交模式后
    用它重算一遍预览，确认闸门（覆盖 / 清空口令）与最终落库因此**看的是同一份计划**，
    不会出现"确认了 A、落库了 B"。
    """
    bundle = core_bundle.read_bundle(path, passphrase=passphrase)
    return PreviewResult(
        bundle=_without_secrets(bundle),
        planned=_build_plan(bundle, scope, conn, modes=modes),
        contains_secrets=bool(bundle.contains_secrets),
        skipped=bundle.skipped,
    )


# ---------- 备份（服务端自己的行快照）----------


def _snapshot_rows(conn: sqlite3.Connection, slug: str) -> dict:
    """一个项目的现有行快照（密文原样，没有明文）。

    ``host_credential_override`` 与 ``host_agent`` **必须一起快照**：它们是覆盖导入时
    唯一会被外键级联删掉、且**无法从包里恢复**的两张表（主机级 SSH 凭据密文、agent
    令牌哈希——都只有密文/哈希，没有明文，备份里也不会出现口令）。少了它们，
    失败路径上"原数据已备份到 …，可手工恢复"就是一句假话。
    """
    project = conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()
    targets = conn.execute(
        "SELECT * FROM http_target WHERE project_id = ? ORDER BY id", (slug,)
    ).fetchall()
    instances = conn.execute(
        "SELECT * FROM db_instance WHERE project_id = ? ORDER BY id", (slug,)
    ).fetchall()
    hosts = conn.execute(
        "SELECT * FROM host_assets WHERE scope = ? ORDER BY ip", (slug,)
    ).fetchall()
    host_overrides = conn.execute(
        "SELECT * FROM host_credential_override WHERE scope = ? ORDER BY ip", (slug,)
    ).fetchall()
    host_agents = conn.execute(
        "SELECT * FROM host_agent WHERE scope = ? ORDER BY ip", (slug,)
    ).fetchall()
    return {
        "slug": slug,
        "backed_up_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "project": dict(project) if project is not None else None,
        "http_targets": [dict(row) for row in targets],
        "db_instances": [dict(row) for row in instances],
        "host_assets": [dict(row) for row in hosts],
        "host_credential_overrides": [dict(row) for row in host_overrides],
        "host_agents": [dict(row) for row in host_agents],
    }


def _backup_directory() -> Path:
    stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    return Path(paths.data_dir()) / "backups" / stamp


def _restore_registry_entry(slug: str, before: core_projects.Project | None) -> None:
    """回滚受影响的条目，保留其它项目的注册信息。"""
    projects = core_projects.load_projects()
    for index, project in enumerate(projects):
        if project.slug == slug:
            if project == before:
                return
            if before is None:
                del projects[index]
            else:
                projects[index] = before
            core_projects.save_projects(projects)
            return
    if before is not None:
        core_projects.save_projects([*projects, before])


# ---------- 落库 ----------


def _as_core_project(row: sqlite3.Row) -> core_projects.Project:
    """表行 → core `Project`（`ImportReport` 的三个列表用的是 core 类型）。"""
    return core_projects.Project(
        slug=row["slug"],
        name=row["name"],
        customer=row["customer"] or "",
        note=row["note"] or "",
        created_at=row["created_at"] or "",
        project_id=row["project_id"],
    )


def _row_of(conn: sqlite3.Connection, slug: str) -> sqlite3.Row:
    return conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()


def _new_targets(incoming: core_bundle.BundleProject) -> list[NewTarget]:
    """core 的 `Target` → 写入 DTO（`system` 由 DAO 按 name 派生，不在这里算）。"""
    return [
        NewTarget(
            name=item.name,
            url=item.url,
            expected_status=item.expected_status,
            timeout_seconds=item.timeout_seconds,
            skip_verify=item.skip_verify,
            enabled=item.enabled,
            note=item.note,
        )
        for item in incoming.targets
    ]


def _new_instances(incoming: core_bundle.BundleProject) -> list[NewInstance]:
    """core 的 `DbInstance` → 写入 DTO（``password`` 是明文，交给 DAO 立即加密）。"""
    return [
        NewInstance(
            name=item.name,
            kind=item.kind,
            host=item.host,
            port=item.port,
            username=item.username,
            password=item.password,
            database=item.database,
            timeout_seconds=item.timeout_seconds,
            enabled=item.enabled,
            note=item.note,
        )
        for item in incoming.db_instances
    ]


def _write_hosts(
    scope: Scope,
    conn: sqlite3.Connection,
    slug: str,
    incoming: core_bundle.BundleProject,
    *,
    merge: bool,
    report: core_bundle.ImportReport,
) -> int:
    """整组写入主机资产 + 还原上报令牌（包内不带主机清单时**什么都不做**）。

    ``incoming.hosts_known is False`` ⇒ 导出端根本不管主机（桌面端 / CLI 的包只有
    ``targets``/``db_instances``/``share`` 三个键），此时**必须原样保留本地主机**：
    包里的空列表不代表"这个项目没有主机"。把两者混为一谈，会在 ``overwrite`` 导入时
    静默清空本地主机及其凭据与令牌（真实踩到过，见 ``BundleProject.hosts_known``）。

    ``merge=False``（overwrite / new）交给 ``host_dao.replace_assets`` 做整组替换：
    只删**不在包内**的资产行，**不删指标**，也不动仍在的主机的覆盖凭据与 agent 令牌
    （细节见该 DAO 的 docstring）。

    **上报令牌哈希随包迁移**：包内条目带非空 ``agent_token_hash`` 的，在资产行落定之后
    逐台交给 ``agent_dao.restore_token`` 还原——overwrite / new 以包为准（本地哈希不同
    = 轮换），merge 只填空。包内键缺失/为空的主机**绝不动本地令牌**（与上面"不动本地
    主机"同一教条：包是配置事实的搬运工，不做吊销）。还原失败方向与计数写在
    ``report.agent_tokens_restored`` / ``agent_tokens_conflicts``；conflict（哈希已被
    别的项目的主机占用）只跳过不失败——导入不能因为一个边缘冲突整轮挂掉。

    凭据（host_credential / host_credential_override）本身**不随包导入**——它们是 SSH
    密码密文，跨机器搬运会触发 AAD 错配（``override_password_record_id(ip)`` 把
    record_id 绑到 ip），且本来就是机密的"哪台机器用哪个口令"的源真相——迁移时由
    用户在新机器上重新配。令牌哈希是**无盐 sha256**（不可逆、不绑本机密钥），所以可以搬。
    """
    if not incoming.hosts_known:
        _logger.info(
            "配置包里没有主机清单信息（导出端不管主机），保留项目 %s 的现有主机", slug
        )
        return 0
    rows = [
        (
            asset.ip,
            asset.type,
            asset.environment,
            asset.notes,
            asset.collection_method,
            bool(asset.enabled),
        )
        for asset in incoming.host_assets or ()
    ]
    written = host_dao.replace_assets(scope, conn, slug, rows, merge=merge)
    for asset in incoming.host_assets or ():
        if not asset.agent_token_hash:
            continue
        outcome = agent_dao.restore_token(
            scope, conn, slug, asset.ip,
            token_hash=asset.agent_token_hash,
            token_created_at=asset.agent_token_created_at,
            overwrite=not merge,
        )
        if outcome == "written":
            report.agent_tokens_restored += 1
        elif outcome == "conflict":
            report.agent_tokens_conflicts += 1
            _logger.warning(
                "项目 %s 主机 %s 的上报令牌未迁移：该令牌哈希已被其他主机的行占用", slug, asset.ip
            )
    return written


def _write_items(
    scope: Scope,
    conn: sqlite3.Connection,
    slug: str,
    incoming: core_bundle.BundleProject,
    *,
    merge: bool,
    master_key: bytes,
) -> None:
    """整组写入检查项：`replace_all`（覆盖/新建）或 `merge_by_name`（合并）。"""
    targets = _new_targets(incoming)
    instances = _new_instances(incoming)
    if merge:
        targets_dao.merge_by_name(scope, conn, slug, targets)
        instances_dao.merge_by_name(scope, conn, slug, instances, master_key)
    else:
        targets_dao.replace_all(scope, conn, slug, targets)
        instances_dao.replace_all(scope, conn, slug, instances, master_key)


def _write_webhook(
    scope: Scope, conn: sqlite3.Connection, slug: str, incoming: core_bundle.BundleProject,
    *, clear_when_empty: bool, master_key: bytes,
) -> None:
    """写项目 webhook（与 core 的 share 语义一致：overwrite 整组替换——空值也清空；
    merge **只被非空覆盖**，包内为空时保留本地已配置的 webhook）。

    密文由 `projects_dao.set_webhook_enc` 加密，密钥来源是 ``apply`` 收到的
    ``master_key``（评审 F7）：检查项口令与 webhook 因此**用同一把 key**，S6 `rekey`
    窗口里不会出现"实例解得开、webhook 解不开"。包内为空且不需要清空时**不写**，
    避免一次无意义的 UPDATE。
    """
    share = incoming.share or {}
    feishu = str(share.get("feishu_webhook") or "").strip()
    wecom = str(share.get("wecom_webhook") or "").strip()
    if feishu or clear_when_empty:
        projects_dao.set_webhook_enc(scope, conn, slug, feishu, master_key=master_key)
    # 旧版/无凭据包没有这个键；不能因为升级导入就清空本地新配置。
    if wecom or (clear_when_empty and "wecom_webhook" in share):
        projects_dao.set_wecom_webhook_enc(scope, conn, slug, wecom, master_key=master_key)


def _translate(exc: Exception, incoming: core_bundle.BundleProject) -> Exception:
    """领域错误 → 中文 `BundleError`；`PermissionError` 与 core 的 `BundleError` 原样穿出。

    ``sqlite3.Error`` 也必须翻掉：裸的 `IntegrityError` 文案不该出现在页面上（Task 8
    用例第 10 条）。权限异常不能包：路由层要靠它统一转 404。
    """
    name = incoming.name
    if isinstance(exc, (targets_dao.DuplicateNameError, instances_dao.DuplicateNameError)):
        return core_bundle.BundleError(
            f"导入项目「{name}」失败：{exc}。同一项目内的检查项名称必须唯一，"
            "请在配置包里改名后重试"
        )
    if isinstance(exc, (targets_dao.ValidationError, instances_dao.ValidationError)):
        return core_bundle.BundleError(f"导入项目「{name}」失败：{exc}")
    if isinstance(exc, (projects_dao.ProjectWriteError, projects_dao.SecretKeyUnavailableError)):
        return core_bundle.BundleError(f"导入项目「{name}」失败：{exc}")
    if isinstance(exc, sqlite3.Error):
        return core_bundle.BundleError(f"导入项目「{name}」失败：数据库写入出错（{exc}）")
    return exc


def _rollback_new_project(scope: Scope, conn: sqlite3.Connection, slug: str) -> None:
    """删掉本次刚建的项目（表行 + json 条目 + 配置目录），不留半个项目在库里。

    失败只记日志：原异常才是调用方要看到的，回滚失败属于需要人工核对的严重情况。
    """
    try:
        projects_dao.delete(scope, conn, slug)
    except Exception:      # noqa: BLE001 —— 回滚失败不能让原异常被顶掉
        _logger.exception("导入失败后回滚新建项目「%s」也没成功，请人工核对", slug)


def _create_project(
    planned: PlannedProject,
    incoming: core_bundle.BundleProject,
    scope: Scope,
    conn: sqlite3.Connection,
) -> sqlite3.Row:
    """新建项目（单一写入点）；`slug` 被竞态占用时**防御性回退**到重新分配。

    预览里的 `slug_to_use` 是按"当时的三处占用情况"算的；真落到磁盘前目录被别人建出来
    （或报告目录被占）时 core 会抛 `ProjectWriteError`。此时不能让导入失败——退回
    ``slug=None``（core 按原规则重新分配）。触发条件：两个进程/请求同时导入，
    或预览与落库之间有人手工建了同名目录。
    """
    def _create(slug: str | None) -> sqlite3.Row:
        project = projects_dao.create(
            scope, conn,
            name=incoming.name,
            customer=incoming.customer,
            note=incoming.note,
            slug=slug,
            # 沿用包里的稳定身份，让"重复导入"能识别出同一个项目（core 的 _create_new 同款）
            project_id=incoming.project_id or None,
            # 导航模块：包内带值 → 以包为准（DAO 闭集 + 非空校验）；
            # 旧包没带该键（空元组）→ None = DAO 默认全启用
            enabled_modules=list(incoming.enabled_modules) or None,
        )
        return _row_of(conn, project.slug)

    try:
        return _create(planned.slug_to_use or None)
    except projects_dao.ProjectWriteError:
        _logger.warning("项目标识「%s」在落库时已不可用，改为按规则重新分配", planned.slug_to_use)
        return _create(None)


def _apply_one(
    planned: PlannedProject,
    incoming: core_bundle.BundleProject,
    *,
    scope: Scope,
    conn: sqlite3.Connection,
    master_key: bytes,
    report: core_bundle.ImportReport,
    backup_dir: Path | None,
) -> None:
    """应用一个项目的计划（每个项目一组写；失败时回滚当前项目）。"""
    if planned.mode == "new":
        try:
            row = _create_project(planned, incoming, scope, conn)
        except Exception as exc:      # noqa: BLE001 —— 连"建项目"失败也要翻成中文
            translated = _translate(exc, incoming)
            if translated is exc:
                raise
            raise translated from exc
        slug = row["slug"]
        try:
            _write_webhook(
                scope, conn, slug, incoming, clear_when_empty=False, master_key=master_key,
            )
            _write_items(scope, conn, slug, incoming, merge=False, master_key=master_key)
            _write_hosts(scope, conn, slug, incoming, merge=False, report=report)
        except Exception as exc:      # noqa: BLE001 —— 统一翻译 + 回滚
            _rollback_new_project(scope, conn, slug)
            translated = _translate(exc, incoming)
            if translated is exc:
                raise
            raise translated from exc
        report.created.append(_as_core_project(row))
        return

    slug = planned.matched_slug
    merge = planned.mode == "merge"
    project_before = None
    registry_touched = False
    try:
        with db.transaction(conn):
            scope.require(slug)
            local = _row_of(conn, slug)
            if local is None:
                raise projects_dao.ProjectNotFoundError(f"项目不存在：{slug}")
            if backup_dir is not None:
                backup_dir.mkdir(parents=True, exist_ok=True)
                core_config.write_json_atomic(backup_dir / f"{slug}.json", _snapshot_rows(conn, slug))
                report.backup_dir = backup_dir

            _write_webhook(scope, conn, slug, incoming, clear_when_empty=not merge, master_key=master_key)
            _write_items(scope, conn, slug, incoming, merge=merge, master_key=master_key)
            _write_hosts(scope, conn, slug, incoming, merge=merge, report=report)
            # projects.json 在 SQLite 事务之外，最后再改。若刷表或提交失败，则补偿恢复该条目。
            project_before = next((p for p in core_projects.load_projects() if p.slug == slug), None)
            registry_touched = True
            customer, note = incoming.customer, incoming.note
            if merge:
                customer = customer or local["customer"]
                note = note or local["note"]
            # 导航模块：包内带值 → 以包为准（DAO 闭集 + 非空校验）；
            # 旧包没带该键（空元组）→ merge 保留本地值，overwrite 回退默认全启用
            if incoming.enabled_modules:
                enabled_modules: list[str] | None = list(incoming.enabled_modules)
            elif merge:
                enabled_modules = None          # 不改：包没带该键，保留本地
            else:
                enabled_modules = list(projects_dao.PROJECT_NAV_MODULES)
            projects_dao.update_metadata(
                scope, conn, slug, name=None if merge else incoming.name,
                customer=customer, note=note, enabled_modules=enabled_modules,
            )
            project = _as_core_project(_row_of(conn, slug))
    except Exception as exc:      # noqa: BLE001 —— 回滚登记表后统一翻译
        if registry_touched:
            try:
                _restore_registry_entry(slug, project_before)
            except OSError as restore_error:
                raise core_bundle.BundleError(
                    f"导入项目「{incoming.name}」失败，且无法恢复 projects.json 中的项目条目"
                ) from restore_error
        translated = _translate(exc, incoming)
        if translated is exc:
            raise
        raise translated from exc

    if planned.mode == "overwrite":
        report.overwritten.append(project)
    else:
        report.merged.append(project)


def apply(
    path: Path | str,
    *,
    passphrase: str | None,
    modes: Mapping[str, str],
    scope: Scope,
    conn: sqlite3.Connection,
    master_key: bytes,
    backup: bool = True,
) -> core_bundle.ImportReport:
    """把配置包落进服务端库（表口径），返回 core 的 `ImportReport` 供路由写审计与页面展示。

    - ``modes``：``{bundle_key: mode}``；缺省的项目用 `_build_plan` 给的默认模式；
      非法模式值抛中文 `BundleError`（复用 core 的异常类）；
    - **不写审计**（Task 5 的决定），也不碰 ``audit_log``；
    - ``overwrite`` / ``merge`` 逐项目备份、逐项目提交（``backup=False`` 关闭备份）；
    - 中途失败时回滚当前项目，之前已完成的项目保留。
    """
    bundle = core_bundle.read_bundle(path, passphrase=passphrase)
    planned = _build_plan(bundle, scope, conn, modes=modes)
    report = core_bundle.ImportReport(skipped=bundle.skipped)
    backup_dir = _backup_directory() if backup else None

    # `_build_plan` 与 `bundle.projects` 一一对应且同序，用 zip 而不是按 key 建索引
    # （包内两个项目带同一个 project_id 时，索引会静默串项）。
    for item, incoming in zip(planned, bundle.projects):
        try:
            _apply_one(
                item, incoming, scope=scope, conn=conn, master_key=master_key,
                report=report, backup_dir=backup_dir,
            )
        except core_bundle.BundleError as exc:
            if report.backup_dir is not None:
                # 与 core.import_bundle 同款：把"能救回来"的信息放在错误里，别让用户以为数据没了
                raise core_bundle.BundleError(
                    f"{exc}；已有项目备份位于 {report.backup_dir}，可手工恢复"
                ) from exc
            raise
        except PermissionError:
            # **先放行权限异常**（评审 F8）：路由层靠它统一转 404（`ProjectNotFoundError` /
            # `InstanceNotFoundError` / `scope.require()` 都继承 `PermissionError`），
            # 包成 `BundleError` 会把 404 变成 500 并改写对外语义。
            raise
        except Exception as exc:      # noqa: BLE001 —— core 对**所有**异常都追加备份提示
            if report.backup_dir is not None:
                raise core_bundle.BundleError(
                    f"导入失败：{exc}；已有项目备份位于 {report.backup_dir}，可手工恢复"
                ) from exc
            raise
        report.items += incoming.item_count()
    return report
