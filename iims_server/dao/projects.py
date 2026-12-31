# iims_server/dao/projects.py
"""项目 DAO：`project` 表的**单一写入点** + 启动时的幂等对账。

**权威划分（S2 计划 §0.2 第 9/10 条）**：`project` 表是服务端项目元数据的权威，但
`core` 的 ``projects.json`` 与每项目目录仍是"slug/目录语义"的载体（``core.projects``
的每个函数都会读写它，``make_slug`` 还要靠它判重）。所以：

- **建项目只有一个入口**（本模块的 `create`）：内部调 ``core.projects.create_project()``
  （分配 slug / 建目录 / 写 projects.json），再在同一动作里插 `project` 行。
  半失败（json 写了、行没插进去）由 `reconcile` 自愈——这是**刻意的**失败方向。
- **进程启动时跑一次 `reconcile`**（幂等）：json 有表没有 → 采纳；表有 json 没有 →
  物化；两边都有 → 把 json 的 ``name``/``customer``/``note``/``project_id`` 同步进表。
  服务器独有的 ``enabled`` / ``feishu_webhook_enc`` / ``schedule_*``（v6 加的六个调度列）
  **永远不被 json 覆盖**：json 里根本没有这些字段，`reconcile` 的 INSERT/UPDATE 也都不带它们
  ——所以往 `project` 表加这类"服务端事实"的列是安全的，这是加列前要看的依据。
- 检查项**不在**本表对账：`http_target` / `db_instance` 以 SQLite 表为唯一权威，
  服务端不写也不读每项目的 ``targets.json`` / ``db_instances.json``（§0.2 第 9 条）。

时间口径：`created_at` / `updated_at` 一律走 ``models.now_text()`（本地时区 + 偏移）。
DDL 没有 DB 默认值，所以**每条 INSERT 都自带两个时间戳、每条 UPDATE 都显式刷
``updated_at``**——漏写直接 ``IntegrityError``（Task 1 评审第 3 条）。**唯一的例外是
`set_schedule_state`**：调度状态写回不刷 ``updated_at``：那是项目元数据的口径，不是上次采集
时间（若天天刷，`project_detail.html` 的「更新时间」列会变成"上次采集时间"）。

行级防线：带 scope 的函数把 ``scope`` 放在**第一个位置参数且无默认值**（防线 1）；
`scope.require()` 先跑，越权与不存在都表现成 ``PermissionError``/``None``，不泄露存在性
（**唯一的第三种表现是 `delete` 未命中返回 `False`**：它照样先跑 `scope.require()`，
越权仍是 ``PermissionError``，只有"不受限 + 确实没有这一行"才走到 ``False``）。
**唯一的例外是 `create`**：建项目是**全局**动作，路由层用全局能力 ``MANAGE_PROJECTS``
把关，所以它的 scope **不参与行级过滤**；保留这个参数是为了 DAO 形状统一，以及给将来
"只能在自己的项目组里建项目"（若真出现）留落点。
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from iims_server.core import projects as core_projects

from .. import db, secretstore
from ..models import DEFAULT_NAV_MODULES, NOTIFY_SCENES, Project, now_text
from .scope import Scope

__all__ = [
    "WEBHOOK_RECORD_ID",
    "WECOM_WEBHOOK_RECORD_ID",
    "SMTP_RECORD_ID",
    "PROJECT_NAV_GROUPS",
    "PROJECT_NAV_MODULES",
    "PROJECT_NOTIFY_SCENES",
    "ProjectWriteError",
    "ProjectNotFoundError",
    "SecretKeyUnavailableError",
    "ReconcileResult",
    "reconcile",
    "list_visible",
    "list_management_directory",
    "get_management",
    "get",
    "delete_management",
    "create",
    "update_metadata",
    "delete",
    "set_webhook_enc",
    "webhook_enc",
    "set_wecom_webhook_enc",
    "wecom_webhook_enc",
    "set_smtp_config",
    "smtp_config",
    "SCHEDULE_TIME_RE",
    "SCHEDULE_FREQUENCY_VALUES",
    "WEEKLY_DAY_VALUES",
    "WEEKLY_DAY_LABELS",
    "list_schedules",
    "list_weekly_report_schedules",
    "weekly_report_view",
    "set_schedule_config",
    "set_schedule_state",
    "set_weekly_report_config",
    "set_weekly_report_state",
]

#: 项目 webhook 密文的 AAD 记录标识（`core.secrets.record_aad("feishu_webhook", slug)`）。
#: Task 10 页面解密（`secretstore.decrypt_or_reason(...)`）必须用**同一个**值。
WEBHOOK_RECORD_ID = "feishu_webhook"

# 企业微信 webhook 的 AAD 记录标识，不能与飞书共用。
WECOM_WEBHOOK_RECORD_ID = "wecom_webhook"

#: 项目 SMTP 密码密文的 AAD 记录标识（与 webhook 同模式：AAD 绑 slug）。
SMTP_RECORD_ID = "smtp_password"

#: 项目二级导航的 4 组 17 个入口（2026-12-07 需求变更：全部支持按项目开关，不再只
#: 限「巡检执行」组）。组名 / 入口 key / 入口中文文案与 `_project_nav_macro.html` 的
#: groups 结构一一对应，供表单渲染与测试断言复用。
PROJECT_NAV_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("巡检执行", (
        ("targets", "应用巡检"),
        ("instances", "数据库巡检"),
        ("monitoring", "主机巡检"),
        ("flink", "数据同步"),
        ("rocketmq", "消息队列"),
        ("k8s", "K8s 集群"),
    )),
    ("监控看板", (
        ("logs", "日志监控"),
        ("ngx", "入口看板"),
        ("api-stats", "接口调用分析"),
        ("sync-check", "数据对账"),
    )),
    ("资产容量", (
        ("table-stats", "表空间一览"),
        ("cmdb", "资产台账"),
    )),
    ("运营闭环", (
        ("deploy", "部署管理"),
        ("alerts", "告警管理"),
        ("todos", "运维待办"),
        ("trend", "趋势分析"),
        ("reports", "巡检历史"),
    )),
)

#: 17 个入口 key 的闭集（迁移 0047、0051）。
#: 顺序 = PROJECT_NAV_GROUPS 的权威顺序。
PROJECT_NAV_MODULES = tuple(key for _, entries in PROJECT_NAV_GROUPS for key, _ in entries)

#: 消息推送场景的闭集（迁移 0048），与 `models.NOTIFY_SCENES` 是同一份内容的两处引用：
#: 校验用本常量（DAO 层权威），模型侧常量负责 from_row 默认值与页面文案。
PROJECT_NOTIFY_SCENES = NOTIFY_SCENES


class ProjectWriteError(Exception):
    """项目写不进去（沿用 core 的中文文案）。

    **涵盖两类失败**，所以刻意不叫 ``ProjectExistsError``（那会把第一类误导成"已存在"）：

    1. **slug 非法**：``is_safe_slug()`` 不过（如 ``a/b``）——``create(slug=...)`` 显式传值时才会出现；
    2. **slug 不可用**：已被注册表占用（``项目标识已存在：…``）或已被磁盘目录占用
       （``项目标识已被磁盘上的目录占用：…``）。

    路由层只需按"中文可操作错误"呈现（Task 10：重渲染 200），不必区分两者。
    """


class ProjectNotFoundError(PermissionError):
    """项目不存在（或不在可见范围内）。

    刻意继承 ``PermissionError``：路由层已经有"越权 → 404"的统一处理器
    （``web/app.py``），这样"不存在"与"无权"对外**字节一致**，没有存在性 oracle，
    也不会因为没人接住而 500。
    """


class SecretKeyUnavailableError(Exception):
    """主密钥不可读，无法加密 webhook——宁可中文报错，也不静默写入空密文。"""


@dataclass(frozen=True)
class ReconcileResult:
    """一次对账的计数（可反复调用，第二次应全为 0）。"""

    adopted: int      # json 有、表没有 → 补行（运维手工拷数据目录后的自愈路径）
    materialized: int  # 表有、json 没有 → 补 json 条目 + 建目录
    synced: int       # 两边都有 → 把 json 的 name/customer/note/project_id 同步进表


# ---------- 内部助手 ----------

def _fetch(conn: sqlite3.Connection, slug: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()


def _row_to_json_project(row: sqlite3.Row) -> core_projects.Project:
    """把表行折成 core 的 ``Project``（物化 json 条目时用）。"""
    return core_projects.Project(
        slug=row["slug"],
        name=row["name"],
        customer=row["customer"] or "",
        note=row["note"] or "",
        created_at=row["created_at"] or "",
        project_id=row["project_id"],
    )


def _ensure_json_entry(conn: sqlite3.Connection, slug: str) -> None:
    """保证 ``projects.json`` 里有这个 slug 的条目（表独有 → 按表行补一条）。

    对账的"物化"半边在单个项目上的复用：`update_metadata` / `delete` 都要改 json，
    而 json 里没有条目时 core 的 ``rename_project`` / ``delete_project`` 会抛
    ``UnknownProjectError``。这里补齐后两边就一致了。
    """
    projects = core_projects.load_projects()
    if any(project.slug == slug for project in projects):
        return
    row = _fetch(conn, slug)
    if row is None:
        return
    core_projects.save_projects([*projects, _row_to_json_project(row)])


def _replace_json_fields(
    slug: str, *, customer: str | None = None, note: str | None = None
) -> None:
    """直接改 ``projects.json`` 里的 customer/note（core 没有对应 API）。"""
    projects = core_projects.load_projects()
    for index, project in enumerate(projects):
        if project.slug != slug:
            continue
        projects[index] = replace(
            project,
            customer=project.customer if customer is None else customer,
            note=project.note if note is None else note,
        )
        core_projects.save_projects(projects)
        return


# ---------- 对账 ----------

def reconcile(conn: sqlite3.Connection, *, now: datetime | None = None) -> ReconcileResult:
    """幂等对齐 `project` 表与 ``projects.json``（可在 lifespan 与测试里反复调用）。

    调度：先调 ``core.projects.load_projects()``，它会**给缺 project_id 的老条目录盘补
    uuid**（``_backfill_project_ids``）。少了这一步，从 ``Project.from_dict`` 取到的空串
    project_id 会撞 ``project_id NOT NULL UNIQUE``（Task 1 评审第 4 条）。

    权威方向：``name``/``customer``/``note``/``project_id`` 以 json 为准（json → 表）；
    ``enabled``/``feishu_webhook_enc``/``schedule_*`` 是服务端独有列，json 里根本没有这些
    字段（``schedule_*`` 是 v6 加的六个调度列，同样只由本模块的写函数维护），所以**永远
    不被覆盖**——下面的 INSERT 只写建行必需的前缀列、UPDATE 只写元数据列，两条都不带它们。
    schema 版本不符（库没建 / 库比程序新 / 只跑到 0001）时
    **直接返回全 0、什么都不碰**——迁移只由 CLI 显式执行，对账不许替它干活。
    """
    if db.schema_version(conn) != db.SCHEMA_VERSION:
        return ReconcileResult(0, 0, 0)

    ts = now_text(now)
    # ① 先让 core 的懒补齐落盘（见 docstring）；返回值里已经带上了补齐后的 id
    json_projects = core_projects.load_projects()
    json_by_slug = {project.slug: project for project in json_projects}
    rows = conn.execute("SELECT * FROM project ORDER BY slug").fetchall()
    known_slugs = {row["slug"] for row in rows}

    adopted = materialized = synced = 0
    merged: list[core_projects.Project] = list(json_projects)
    with db.transaction(conn):
        # ② json 有、表没有 → 采纳（项目身份沿用 json 的 project_id）
        for project in json_projects:
            if project.slug in known_slugs:
                continue
            conn.execute(
                "INSERT INTO project"
                "(slug, project_id, name, customer, note, enabled, feishu_webhook_enc,"
                " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    project.slug,
                    project.project_id,
                    project.name,
                    project.customer,
                    project.note,
                    1,
                    "",
                    project.created_at or ts,
                    ts,
                ),
            )
            adopted += 1
        # ③ 表 → json：表有 json 没有 → 物化；两边都有且字段不同 → 同步
        for row in rows:
            slug = row["slug"]
            project = json_by_slug.get(slug)
            if project is None:
                materialized += 1
                merged.append(_row_to_json_project(row))
                core_projects.ensure_project_dir(slug)
                continue
            if (
                project.name,
                project.customer,
                project.note,
                project.project_id,
            ) != (row["name"], row["customer"] or "", row["note"] or "", row["project_id"]):
                conn.execute(
                    "UPDATE project SET name=?, customer=?, note=?, project_id=?, updated_at=?"
                    " WHERE slug=?",
                    (
                        project.name,
                        project.customer,
                        project.note,
                        project.project_id,
                        ts,
                        slug,
                    ),
                )
                synced += 1
        if materialized:
            core_projects.save_projects(merged)
    return ReconcileResult(adopted, materialized, synced)


# ---------- 读 ----------


@dataclass(frozen=True)
class ProjectDirectoryEntry:
    """项目注册管理所需的**最小投影**（PRD v4 §5.1.2）。

    只有标识、名称、启用状态——不含报告、检查项、配置密文或账号可见性。
    系统管理员按 ``MANAGE_PROJECTS`` 取得这份目录，不把全量 ``Scope`` 交给业务 DAO。
    """

    slug: str
    name: str
    enabled: bool


def list_management_directory(conn: sqlite3.Connection) -> list[ProjectDirectoryEntry]:
    """最小管理目录（**不接 Scope**，唯一使用点是项目注册页与授权页项目下拉）。"""
    rows = conn.execute(
        "SELECT slug, name, enabled FROM project ORDER BY slug"
    ).fetchall()
    return [
        ProjectDirectoryEntry(
            slug=row["slug"], name=row["name"], enabled=bool(row["enabled"])
        )
        for row in rows
    ]


def get_management(
    conn: sqlite3.Connection, project_id: str
) -> ProjectDirectoryEntry | None:
    """按 slug 取最小投影；不存在返回 ``None``（不做 Scope 校验，调用方已持全局能力）。"""
    row = conn.execute(
        "SELECT slug, name, enabled FROM project WHERE slug = ?", (project_id,)
    ).fetchone()
    if row is None:
        return None
    return ProjectDirectoryEntry(
        slug=row["slug"], name=row["name"], enabled=bool(row["enabled"])
    )


def list_visible(scope: Scope, conn: sqlite3.Connection) -> list[Project]:
    """当前用户可见的项目（不受限 → 全部；空集合 → 什么都看不到）。"""
    if scope.is_unrestricted:
        rows = conn.execute("SELECT * FROM project ORDER BY slug").fetchall()
        return [Project.from_row(row) for row in rows]
    visible = scope.visible_ids() or frozenset()
    if not visible:
        return []
    placeholders = ",".join("?" for _ in visible)
    rows = conn.execute(
        f"SELECT * FROM project WHERE slug IN ({placeholders}) ORDER BY slug",
        tuple(sorted(visible)),
    ).fetchall()
    return [Project.from_row(row) for row in rows]


def get(scope: Scope, conn: sqlite3.Connection, project_id: str) -> Project | None:
    """按 slug 取项目；越权抛 ``PermissionError``，不受限时不存在返回 ``None``。

    ``scope.require()`` **先跑**：越权的 slug 无论存在与否都得到同一个
    ``PermissionError``，不给调用方任何存在性线索。
    """
    scope.require(project_id)
    row = _fetch(conn, project_id)
    return Project.from_row(row) if row is not None else None


# ---------- 写 ----------

def create(
    scope: Scope,
    conn: sqlite3.Connection,
    *,
    name: str,
    customer: str = "",
    note: str = "",
    slug: str | None = None,
    project_id: str | None = None,
    enabled_modules: list[str] | None = None,
    notify_scenes: list[str] | None = None,
    now: datetime | None = None,
) -> Project:
    """**单一写入点**：建目录 + 写 projects.json（core）+ 插 `project` 行。

    ``scope`` 不参与行级过滤：建项目是**全局**动作，路由层用全局能力
    ``MANAGE_PROJECTS`` 把关（见模块 docstring）；保留它是为了 DAO 形状统一。

    ``project_id`` 是 core 的项目身份（uuid4 hex）：只有**配置包导入**会显式传它
    （沿用包里的稳定标识，让"同一个包导两次"能识别出同一个项目，见 Task 8）；它已被
    现有项目占用时 core 会改为新生成（两个项目不会共享同一身份）。手工新建一律传 ``None``。
    ``enabled_modules``：启用的导航入口列表（16 入口闭集 + 至少保留 1 个，与
    ``update_metadata`` 同口径）；``None`` = 默认全启用。只有**配置包导入**会显式传它。
    ``notify_scenes``：消息推送场景（三场景闭集，**允许全关**）；``None`` = 默认全开。

    失败方向：先由 core 落盘（目录 + json），再插行。若进程在两次写之间被杀，
    结果是"json 有、表没有"→ 下次启动的 `reconcile` 会把行补上（自愈）。
    名称空 → ``ValueError``；slug 非法 / 冲突 / 目录被占用 → `ProjectWriteError`（中文文案）。

    ⚠️ **半失败（抛异常但 json/目录已经落盘）之后，请勿在本进程内重试**：单看
    "表里没有这个 slug" 会以为没建过，于是以**新的 slug** 再建一次 —— json 里因此
    多出一个孤儿项目，下次启动的 `reconcile` 会把它一并采纳，表现为"重复项目"。
    正确处置：**重启进程**（`reconcile` 会把孤儿补进表并恢复一致），或先跑一次对账
    再决定是否重试。这也正是"半失败可自愈"的方向只对**下一次启动**成立的原因。
    """
    name = (name or "").strip()
    if not name:
        raise ValueError("项目名称不能为空")
    # enabled_modules 校验与 update_metadata 同口径：闭集 + 至少保留 1 个；None = 默认全启用
    if enabled_modules is not None:
        unknown = [m for m in enabled_modules if m not in PROJECT_NAV_MODULES]
        if unknown:
            raise ValueError(f"未知的导航模块：{', '.join(unknown)}")
        if not enabled_modules:
            raise ValueError("至少保留一个导航入口")
    modules_json = json.dumps(enabled_modules) if enabled_modules else json.dumps(
        list(DEFAULT_NAV_MODULES)
    )
    # notify_scenes 校验：闭集；**允许全关**（三个场景都不推送是合法选择），
    # 所以这里不能用 `if notify_scenes` 判空——空列表是有效值，必须显式判 None。
    if notify_scenes is not None:
        unknown_scenes = [s for s in notify_scenes if s not in PROJECT_NOTIFY_SCENES]
        if unknown_scenes:
            raise ValueError(f"未知的推送场景：{', '.join(unknown_scenes)}")
        scenes_json = json.dumps(list(notify_scenes))
    else:
        scenes_json = json.dumps(list(PROJECT_NOTIFY_SCENES))
    try:
        core_project = core_projects.create_project(
            name, slug=slug, customer=customer, note=note, project_id=project_id
        )
    except core_projects.ProjectError as exc:
        raise ProjectWriteError(str(exc)) from exc

    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO project"
            "(slug, project_id, name, customer, note, enabled, feishu_webhook_enc,"
            " created_at, updated_at, enabled_modules_json, notify_scenes_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                core_project.slug,
                core_project.project_id,
                core_project.name,
                core_project.customer,
                core_project.note,
                1,
                "",
                # created_at 用 core 的（json 才是创建时间的权威）；空则退化为本次时刻
                core_project.created_at or ts,
                ts,
                modules_json,
                scenes_json,
            ),
        )
        row = _fetch(conn, core_project.slug)
    return Project.from_row(row)


def update_metadata(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    name: str | None = None,
    customer: str | None = None,
    note: str | None = None,
    enabled: bool | None = None,
    enabled_modules: list[str] | None = None,
    notify_scenes: list[str] | None = None,
    now: datetime | None = None,
) -> Project:
    """改项目元数据（``None`` = 不改这一项）；slug 与 project_id 永远不变。

    **先写 json 再刷表**：`reconcile` 的同步方向是 json → 表，所以 json 才是
    ``name``/``customer``/``note`` 的权威。先写 json 的失败方向是"改动生效"（下次
    对账把表补上）；反过来先刷表，一旦崩溃就会被对账把改动"回滚"回去。

    ``enabled_modules``：启用的导航入口列表；校验闭集 + 至少保留 1 个（§6 澄清问题 1）。
    ``notify_scenes``：消息推送场景（迁移 0048）；校验闭集，**允许全关**（全关 = 该项目
    不推送任何通知，报告与待办照常生成）。``None`` = 不改这一项——与"传空列表全关"
    是两种不同语义，别用 ``if notify_scenes`` 混为一谈。
    """
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")

    new_name = row["name"]
    if name is not None:
        new_name = (name or "").strip()
        if not new_name:
            raise ValueError("项目名称不能为空")
    new_customer = row["customer"] if customer is None else (customer or "").strip()
    new_note = row["note"] if note is None else (note or "").strip()
    new_enabled = bool(row["enabled"]) if enabled is None else bool(enabled)

    # enabled_modules 校验：闭集 + 至少保留 1 个（16 个全关拒绝）
    new_enabled_modules: list[str] | None = None
    if enabled_modules is not None:
        unknown = [m for m in enabled_modules if m not in PROJECT_NAV_MODULES]
        if unknown:
            raise ValueError(f"未知的导航模块：{', '.join(unknown)}")
        if not enabled_modules:
            raise ValueError("至少保留一个导航入口")
        new_enabled_modules = list(enabled_modules)

    # notify_scenes 校验：闭集，**允许全关**（空列表是有效值，见 create 的同款说明）
    new_notify_scenes: list[str] | None = None
    if notify_scenes is not None:
        unknown_scenes = [s for s in notify_scenes if s not in PROJECT_NOTIFY_SCENES]
        if unknown_scenes:
            raise ValueError(f"未知的推送场景：{', '.join(unknown_scenes)}")
        new_notify_scenes = list(notify_scenes)

    # ① json 侧：表独有项目先物化出条目，core 才认得它
    _ensure_json_entry(conn, project_id)
    if name is not None:
        # 复用 core 的改名（本次修复后它保留 project_id）
        core_projects.rename_project(project_id, new_name)
    if customer is not None or note is not None:
        _replace_json_fields(project_id, customer=new_customer, note=new_note)

    # ② 表侧：每条 UPDATE 显式刷 updated_at
    # 两个可选块（导航入口 / 推送场景）各自独立，四种组合都要覆盖，所以按"是否需要写
    # 该列"动态拼 SET 子句——比手写四条 UPDATE 分支更不容易漏。
    sets = ["name=?", "customer=?", "note=?", "enabled=?"]
    params: list[Any] = [new_name, new_customer, new_note, 1 if new_enabled else 0]
    if new_enabled_modules is not None:
        sets.append("enabled_modules_json=?")
        params.append(json.dumps(new_enabled_modules))
    if new_notify_scenes is not None:
        sets.append("notify_scenes_json=?")
        params.append(json.dumps(new_notify_scenes))
    sets.append("updated_at=?")
    params.extend([now_text(now), project_id])
    with db.composable_transaction(conn):
        conn.execute(f"UPDATE project SET {', '.join(sets)} WHERE slug=?", params)
        row = _fetch(conn, project_id)
    return Project.from_row(row)


def delete(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    delete_reports: bool = False,
) -> bool:
    """删除项目（json 条目 + 配置目录 [+ 报告目录] + 表行）；未命中返回 ``False``。

    **两次写的顺序是刻意的**：先动 core（json + 目录），再删表行。中途崩溃留下的状态是
    "表行还在、json/目录已没" → 下次 `reconcile` 按表把 json 与目录**补回来**，表现为
    "这次删除没生效"，再删一次即可；检查项（FK ``ON DELETE CASCADE``）一条都不会丢。
    反过来先删表行，崩溃会让 json 把项目"复活"而检查项已经没了——那是丢数据的失败方向。

    触发条件：进程在两次写之间被杀（单 worker + SQLite 无跨资源事务，无法原子化）。
    处置：重新删除一次；若要强行对齐，跑一次对账再删。
    """
    scope.require(project_id)
    return _delete_rows(conn, project_id, delete_reports=delete_reports)


def delete_management(
    conn: sqlite3.Connection, project_id: str, *, delete_reports: bool = False
) -> bool:
    """删除项目注册（**无 Scope**，只给 ``MANAGE_PROJECTS`` 的项目注册页用）。

    与 :func:`delete` 共用同一段写入顺序；差异只在"不做行级校验"——系统管理员本来
    就没有项目数据权限，要求他先拿到 Scope 才能删注册，等于把项目数据权当成了删除权。
    该函数**不是**通用 DAO：业务路由一律走带 scope 的 :func:`delete`。
    """
    return _delete_rows(conn, project_id, delete_reports=delete_reports)


def _delete_rows(
    conn: sqlite3.Connection, project_id: str, *, delete_reports: bool
) -> bool:
    """删除实现（调用方负责权限校验）：先 core 后表行，顺序见 :func:`delete`。"""
    if _fetch(conn, project_id) is None:
        return False
    # 表独有项目（materialize 还没跑）在 json 里没有条目，core 会拒绝删除 → 先物化
    _ensure_json_entry(conn, project_id)
    core_projects.delete_project(project_id, delete_reports=delete_reports)
    with db.transaction(conn):
        conn.execute("DELETE FROM project WHERE slug = ?", (project_id,))
    return True


def set_webhook_enc(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    token: str,
    *,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> None:
    """写飞书 webhook 密文；``token=""`` 表示显式清空（不是"不修改"）。

    密钥来源（评审 F7）：``master_key=None``（默认）按调用时读 ``IIMS_SECRET_KEY_PATH``
    （``secretstore.load_master_key()``）——**老路径逐字节不变**；显式传入时用传入的那把，
    让"用请求里/装配期的那把 key 写 webhook"与检查项口令**同源**（S6 `rekey` 窗口里不会
    出现"实例解得开、webhook 解不开"）。密钥不可读且要写非空密文时抛
    `SecretKeyUnavailableError`——**绝不**退化成写空串（那会把"加密失败"伪装成"用户没设置"）。
    AAD 固定为 ``record_aad("feishu_webhook", slug)``（§0.2 第 13 条：项目身份一律用 slug）。
    """
    scope.require(project_id)
    if _fetch(conn, project_id) is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")

    if token == "":
        encrypted = ""
    else:
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密飞书 webhook（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )
        encrypted = secretstore.encrypt_secret(
            token, key, record_id=WEBHOOK_RECORD_ID, project_id=project_id
        )

    with db.composable_transaction(conn):
        conn.execute(
            "UPDATE project SET feishu_webhook_enc=?, updated_at=? WHERE slug=?",
            (encrypted, now_text(now), project_id),
        )


def webhook_enc(scope: Scope, conn: sqlite3.Connection, project_id: str) -> str:
    """取 webhook 密文（``""`` = 没设置）；页面用 `secretstore` 解密，这里绝不返回明文。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return row["feishu_webhook_enc"] or ""


def set_wecom_webhook_enc(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    token: str,
    *,
    master_key: bytes | None = None,
    now: datetime | None = None,
) -> None:
    """写企业微信 webhook 密文；空串表示显式清空。"""
    scope.require(project_id)
    if _fetch(conn, project_id) is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    if token == "":
        encrypted = ""
    else:
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密企业微信 webhook（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )
        encrypted = secretstore.encrypt_secret(
            token, key, record_id=WECOM_WEBHOOK_RECORD_ID, project_id=project_id
        )
    with db.composable_transaction(conn):
        conn.execute(
            "UPDATE project SET wecom_webhook_enc=?, updated_at=? WHERE slug=?",
            (encrypted, now_text(now), project_id),
        )


def wecom_webhook_enc(scope: Scope, conn: sqlite3.Connection, project_id: str) -> str:
    """取企业微信 webhook 密文，不在 DAO 层解密。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    try:
        return row["wecom_webhook_enc"] or ""
    except (KeyError, IndexError):
        return ""


# ---------- 定时采集的调度配置（S4） ----------

#: `schedule_time` 的合法形态：`HH:MM` 24 小时制。**只在服务端定义一处**，
#: 路由层与 DAO 共用（两处各写一份正则迟早会漂移）。
#: 用 ``\Z`` 而不是 ``$``：``$`` 也匹配**结尾换行之前**，`"02:00\n"` 会被放进来。
SCHEDULE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d\Z")

#: `schedule_frequency` 的合法值闭集：`daily`（每天一次，按 `schedule_time` 触发）/
#: `hourly`（每小时整点触发）。**只在服务端定义一处**，路由层与 DAO 共用。
SCHEDULE_FREQUENCY_VALUES = frozenset({"daily", "hourly"})

#: `schedule_last_error` 的**保留**上限（不含省略号）。多主机失败时 `str(exc)` 可能很长，
#: 不截断会把 project 行撑大，而这一列只是给页面显示一行。
#: 超过上限时存 `text[:_MAX_ERROR_CHARS] + "…"`，**入库值最多 501 字（500 + 省略号）**；
#: 恰好等于 500 的**不动**（见 `test_set_schedule_state_truncates_and_roundtrips`）。
#: 别把这里的 500/501 当成"差一"改掉——这是刻意钉住的边界。
_MAX_ERROR_CHARS = 500


def _truncate_error(text: str) -> str:
    if len(text) <= _MAX_ERROR_CHARS:
        return text
    return text[:_MAX_ERROR_CHARS] + "…"


def list_inspection_schedules(scope: Scope, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """定时**巡检**的到期判断用：``slug / schedule_enabled / schedule_time / schedule_frequency / inspect_last_run_at``。

    与 :func:`list_schedules`（宿主采集）刻意分开：两者共用同一份"到点"配置，
    但 last-run 各记各的（共用会让"巡检跑了"把"今天的采集"顶掉）。
    """
    return list(
        conn.execute(
            "SELECT slug, schedule_enabled, schedule_time, schedule_frequency, inspect_last_run_at "
            "FROM project WHERE enabled = 1 ORDER BY slug"
        ).fetchall()
    )


def set_inspect_state(
    scope: Scope,
    conn: sqlite3.Connection,
    slug: str,
    *,
    run_at: str | None = None,
    error: str | None = None,
) -> None:
    """写回定时**巡检**的 last-run / last-error（``None`` = 不动该列）。

    ``error`` 走 :func:`_truncate_error` 截断——与宿主采集的 ``set_schedule_state`` **共用**同一份
    口径（一条异常文本可能很长，页面与库里都不该被撑爆）。
    """
    scope.require(slug)
    sets: list[str] = []
    params: list[object] = []
    if run_at is not None:
        sets.append("inspect_last_run_at = ?")
        params.append(run_at)
    if error is not None:
        sets.append("inspect_last_error = ?")
        params.append(_truncate_error(error))
    if not sets:
        return
    params.append(slug)
    with db.transaction(conn):
        conn.execute(f"UPDATE project SET {', '.join(sets)} WHERE slug = ?", params)


def list_schedules(scope: Scope, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """全部项目的调度配置行（调度器用，`ORDER BY slug`）。

    `scope.visible_ids() is None`（不受限）⇒ **不过滤**，取全部；否则只取集合内的 slug。
    **空集合是"什么都看不到"，与 `None` 是两回事**——`Scope` 的 docstring 特意强调过这一点。
    """
    base = (
        "SELECT slug, schedule_enabled, schedule_time, schedule_frequency, schedule_last_run_at "
        "FROM project"
    )
    ids = scope.visible_ids()
    if ids is None:
        return list(conn.execute(base + " ORDER BY slug").fetchall())
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return list(
        conn.execute(
            f"{base} WHERE slug IN ({marks}) ORDER BY slug", tuple(sorted(ids))
        ).fetchall()
    )


def schedule_view(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> dict[str, Any]:
    """调度配置 + 上一轮结果的视图（页面与测试用）。**绝不返回任何密文/口令**。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return {
        "enabled": bool(row["schedule_enabled"]),
        "time": row["schedule_time"] or "02:00",
        "frequency": row["schedule_frequency"] or "daily",
        "last_run_at": row["schedule_last_run_at"] or "",
        "last_ok": int(row["schedule_last_ok"] or 0),
        "last_failed": int(row["schedule_last_failed"] or 0),
        "last_error": row["schedule_last_error"] or "",
        # 定时**巡检**的 last-run 与采集**分开**记（同一份"到点"配置，两件事各记各的）
        "inspect_last_run_at": row["inspect_last_run_at"] or "",
        "inspect_last_error": row["inspect_last_error"] or "",
    }


def set_schedule_config(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    enabled: bool,
    time: str,
    frequency: str = "daily",
    now: datetime | None = None,
) -> None:
    """写"定时采集"的开关、时刻与频率（用户动作，路由层会记审计）。

    `time` 必须匹配 `SCHEDULE_TIME_RE`：**在 DAO 再挡一次**（路由层也挡），
    因为坏值一旦落库，表现是"开关开着但永远不跑"，最难查。

    `frequency` 必须是 `SCHEDULE_FREQUENCY_VALUES` 中的值（`daily` / `hourly`）。
    **hourly 模式下保留 schedule_time 原值**：用户从 hourly 切回 daily 时原时刻还在，
    避免"改个频率把时刻丢了"。只有 daily 模式才真正更新 schedule_time。
    """
    scope.require(project_id)
    if frequency not in SCHEDULE_FREQUENCY_VALUES:
        raise ValueError(f"频率必须是 {sorted(SCHEDULE_FREQUENCY_VALUES)} 之一：{frequency!r}")
    if not SCHEDULE_TIME_RE.match(time or ""):
        raise ValueError(f"时刻格式必须是 HH:MM（24 小时制）：{time!r}")
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    # hourly 模式保留原时刻，daily 模式用传入值
    effective_time = time if frequency == "daily" else (row["schedule_time"] or "02:00")
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET schedule_enabled=?, schedule_time=?, schedule_frequency=?, "
            "updated_at=? WHERE slug=?",
            (1 if enabled else 0, effective_time, frequency, now_text(now), project_id),
        )


def set_schedule_state(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    ok: int,
    failed: int,
    error: str,
    now: datetime | None = None,
) -> None:
    """调度器写回**上一轮定时采集**的结果（`INTERNAL` scope 调用，**不记审计**）。

    刻意**不做存在性检查**：项目可能在两轮之间被删掉，此时必须静默 no-op、**绝不抛**——
    否则未来的调度器 tick 会每轮刷一行错误日志（而 slug 始终来自 `list_schedules`，
    删掉的项目下一轮就不会再出现在候选里，"写不中"是正常的收尾状态）。
    """
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET schedule_last_run_at=?, schedule_last_ok=?, "
            "schedule_last_failed=?, schedule_last_error=? WHERE slug=?",
            (now_text(now), int(ok), int(failed), _truncate_error(error), project_id),
        )


# ---------- 周报定时邮件（迁移 0026，2026-11-13 设计） ----------

#: `weekly_report_day` 的合法值闭集：**ISO weekday**（1=周一..7=周日）。
#: 不用 cron 的 0-6——0/7 双义是经典误配源；页面标签是唯一中文映射，别处不得再写一份。
WEEKLY_DAY_VALUES = frozenset({1, 2, 3, 4, 5, 6, 7})
WEEKLY_DAY_LABELS: dict[int, str] = {
    1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日",
}


def set_weekly_report_config(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    enabled: bool,
    day: int,
    time: str,
    now: datetime | None = None,
) -> None:
    """写「周报定时邮件」的开关、星期与时刻（用户动作，路由层会记审计）。

    `day` 必须 ∈ `WEEKLY_DAY_VALUES`（ISO weekday），`time` 匹配 `SCHEDULE_TIME_RE`
    （与定时采集共用同一份时刻格式）——坏值在 DAO 再挡一次（路由层也挡）：
    坏值落库的表现是"开关开着但永远不跑"，最难查。
    """
    scope.require(project_id)
    if day not in WEEKLY_DAY_VALUES:
        raise ValueError(f"星期必须是 1-7（1=周一..7=周日）：{day!r}")
    if not SCHEDULE_TIME_RE.match(time or ""):
        raise ValueError(f"时刻格式必须是 HH:MM（24 小时制）：{time!r}")
    if _fetch(conn, project_id) is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET weekly_report_enabled=?, weekly_report_day=?, "
            "weekly_report_time=?, updated_at=? WHERE slug=?",
            (1 if enabled else 0, int(day), time, now_text(now), project_id),
        )


def list_weekly_report_schedules(scope: Scope, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """周报**定时邮件**的候选行（调度器用）：项目启用 ∧ 周报启用的行，`ORDER BY slug`。

    与 `list_schedules` / `list_inspection_schedules` 刻意三分：三份调度配置共用
    "到点"思路，但 last-run 各记各的（AGENTS §4.4）。
    """
    base = (
        "SELECT slug, weekly_report_day, weekly_report_time, weekly_report_last_run_at "
        "FROM project WHERE enabled = 1 AND weekly_report_enabled = 1"
    )
    ids = scope.visible_ids()
    if ids is None:
        return list(conn.execute(base + " ORDER BY slug").fetchall())
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return list(
        conn.execute(
            f"{base} AND slug IN ({marks}) ORDER BY slug", tuple(sorted(ids))
        ).fetchall()
    )


def set_weekly_report_state(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    error: str = "",
    now: datetime | None = None,
) -> None:
    """调度器写回**上一次周报发送**的结果（`INTERNAL` scope 调用，不记审计）。

    与 `set_schedule_state` 同一存在性口径：项目在两轮之间被删掉时静默 no-op、绝不抛。
    `run_at` 在**尝试后总是写入**（含失败），`error` 只在失败时非空（D2：失败不重试，
    下周再试；原因在监控页可见）。
    """
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET weekly_report_last_run_at=?, "
            "weekly_report_last_error=? WHERE slug=?",
            (now_text(now), _truncate_error(error), project_id),
        )


def weekly_report_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """周报定时邮件配置 + 上次发送结果的视图（监控页用）。**绝不返回任何密文**。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    day = int(row["weekly_report_day"] or 1)
    return {
        "enabled": bool(row["weekly_report_enabled"]),
        "day": day,
        "day_label": WEEKLY_DAY_LABELS.get(day, str(day)),
        "time": row["weekly_report_time"] or "08:00",
        "last_run_at": row["weekly_report_last_run_at"] or "",
        "last_error": row["weekly_report_last_error"] or "",
    }


# ---------- 接口调用分析跑批（迁移 0032，2026-11-17） ----------


def list_api_daily_candidates(scope: Scope, conn: sqlite3.Connection) -> list[str]:
    """接口调用**跑批**的候选项目 slug（调度器用，`INTERNAL` scope 调用）。

    候选 = 项目启用 ∧ 有至少一台**已启用**的 Doris 实例——数据在
    `demo_db.log_record`，没有 Doris 实例的项目不是候选（也不写 last_error，
    否则纯巡检项目会每天被记一条"失败"噪音）。与 `list_weekly_report_schedules`
    刻意分开：第四组调度，last-run 各记各的（AGENTS §4.4）。
    """
    base = (
        "SELECT DISTINCT p.slug AS slug FROM project p"
        " JOIN db_instance i ON i.project_id = p.slug AND i.kind = 'doris'"
        " AND i.enabled = 1"
        " WHERE p.enabled = 1"
    )
    ids = scope.visible_ids()
    if ids is None:
        return [str(row["slug"]) for row in conn.execute(base + " ORDER BY p.slug")]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return [
        str(row["slug"])
        for row in conn.execute(
            f"{base} AND p.slug IN ({marks}) ORDER BY p.slug", tuple(sorted(ids))
        )
    ]


def set_api_daily_state(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    error: str = "",
    now: datetime | None = None,
) -> None:
    """写回**上一次接口调用跑批**的结果（调度器 / 手动补算共用，不记审计）。

    与 `set_weekly_report_state` 同一口径：`run_at` 在**尝试后总是写入**（含失败），
    `error` 只在失败时非空；项目在两轮之间被删掉时静默 no-op、绝不抛。
    """
    scope.require(project_id)
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET api_daily_last_run_at=?, api_daily_last_error=?"
            " WHERE slug=?",
            (now_text(now), _truncate_error(error), project_id),
        )


def api_daily_state_view(scope: Scope, conn: sqlite3.Connection, project_id: str) -> dict[str, str]:
    """上次接口调用跑批结果的视图（看板页用）：空 error = 上次尝试成功。"""
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return {
        "last_run_at": row["api_daily_last_run_at"] or "",
        "last_error": row["api_daily_last_error"] or "",
    }


# ---------- SMTP 邮件通知配置（v17） ----------


def set_smtp_config(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    *,
    host: str,
    port: int = 465,
    user: str = "",
    password: str = "",
    from_addr: str = "",
    use_tls: bool = True,
    recipients: str = "",
    master_key: bytes | None = None,
    now: datetime | None = None,
    preserve_password: bool = False,
) -> None:
    """写项目的 SMTP 邮件通知配置。

    密码加密存储（AAD 绑 slug），与 webhook 同模式。``password=""`` 表示清空密码；
    ``password`` 为非空串时会加密后存储。``preserve_password=True`` 时保留现有密文
    （用于部分更新场景，CLI 未提供新密码也不清空时）。

    Args:
        scope: 项目作用域。
        conn: 数据库连接。
        project_id: 项目 slug。
        host: SMTP 服务器地址。
        port: SMTP 端口（默认 465）。
        user: SMTP 用户名。
        password: SMTP 密码（明文，会被加密存储）；空串表示清空。
        from_addr: 发件人地址；空串时默认使用 user。
        use_tls: 是否启用 TLS/SSL。
        recipients: 收件人列表（逗号分隔）。
        master_key: 显式传入的密钥；None 时从环境变量读取。
        now: 时间戳（测试用）。
        preserve_password: 保留现有密码密文（用于部分更新，优先级高于 password 参数）。
    """
    scope.require(project_id)
    if _fetch(conn, project_id) is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")

    # 密码处理：preserve_password 优先，其次加密新密码，最后清空
    if preserve_password:
        # 保留现有密文（部分更新场景）
        existing = _fetch(conn, project_id)
        password_enc = existing["smtp_password_enc"] or ""
    elif password:
        key = secretstore.load_master_key() if master_key is None else master_key
        if key is None:
            raise SecretKeyUnavailableError(
                "密钥不可读，无法加密 SMTP 密码（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）"
            )
        password_enc = secretstore.encrypt_secret(
            password, key, record_id=SMTP_RECORD_ID, project_id=project_id
        )
    else:
        password_enc = ""

    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET smtp_host=?, smtp_port=?, smtp_user=?, "
            "smtp_password_enc=?, smtp_from=?, smtp_use_tls=?, smtp_recipients=?, "
            "updated_at=? WHERE slug=?",
            (
                host,
                int(port),
                user,
                password_enc,
                from_addr or user,
                1 if use_tls else 0,
                recipients,
                now_text(now),
                project_id,
            ),
        )


def smtp_config(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> dict[str, Any]:
    """读取项目的 SMTP 配置（密码返回密文，由调用方解密）。

    Returns:
        包含 SMTP 配置字段的字典；项目不存在时抛 ProjectNotFoundError。
    """
    scope.require(project_id)
    row = _fetch(conn, project_id)
    if row is None:
        raise ProjectNotFoundError(f"项目不存在：{project_id}")
    return {
        "host": row["smtp_host"] or "",
        "port": int(row["smtp_port"] or 465),
        "user": row["smtp_user"] or "",
        "password_enc": row["smtp_password_enc"] or "",
        "from_addr": row["smtp_from"] or "",
        "use_tls": bool(row["smtp_use_tls"]),
        "recipients": row["smtp_recipients"] or "",
    }
