# tests/test_server_dao_projects.py
"""项目 DAO：单一写入点 + 幂等启动对账 + 行级 scope。

**刻意不写 `pytest.importorskip("fastapi")`**：本模块只 import 标准库 + `iims_server.db`
（stdlib sqlite3）与 core 的纯 dataclass，不 import fastapi/TestClient。按 S2 计划 §C 第 7 条
（Task 4 评审 F3 订正），只测纯逻辑的模块在桌面端 `.venv` 里应当**真跑**而不是跳过——
"单一写入点 + 对账幂等"这类口径正需要两端都检查。

时间戳一律用显式 `now` 求期望值（`now_text(_NOW)`），不写死 "+08:00"：口径由
`iims_server.models.now_text()` 定义，测试跟着它走。
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import Project, now_text

#: 写行用的固定时间戳（**表**的 INSERT 必须自带时间戳：DDL 没有 DB 默认值）
_TS = "2026-09-16T10:00:00+08:00"
#: 用例里传的"当前时刻"（naive 会被 now_text 按本地时区补齐）
_NOW = datetime(2026, 9, 16, 11, 30, 0)
#: webhook 密文的 AAD 记录标识（与 DAO 里的常量一致；Task 10 解密时也用这个值）
WEBHOOK_RECORD_ID = "feishu_webhook"


# ---------- 夹具与助手 ----------

@pytest.fixture
def data_dir():
    """服务端数据目录（autouse 夹具已把 IIMS_DATA_DIR 重定向到临时目录，按现值取）。"""
    return paths.data_dir()


@pytest.fixture
def master_key():
    """写一把真主密钥到 IIMS_SECRET_KEY_PATH；webhook 加解密用例用。"""
    from iims_server.core import secrets as core_secrets

    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    return key


def _insert_project_row(
    conn,
    slug,
    project_id,
    name,
    *,
    customer="",
    note="",
    enabled=1,
    webhook="",
    created_at=_TS,
    updated_at=_TS,
):
    """直接插一行 `project`（模拟"表有、json 没有"或"运维手工造的库"）。"""
    conn.execute(
        "INSERT INTO project"
        "(slug, project_id, name, customer, note, enabled, feishu_webhook_enc,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (slug, project_id, name, customer, note, enabled, webhook, created_at, updated_at),
    )


def _row(conn, slug):
    return conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]


def _raw_json(data_dir):
    return json.loads((data_dir / "projects.json").read_text(encoding="utf-8"))


def _json_entry(data_dir, slug):
    for item in _raw_json(data_dir):
        if item.get("slug") == slug:
            return item
    return None


def _write_raw_json(data_dir, items):
    from iims_server.core import config as core_config

    data_dir.mkdir(parents=True, exist_ok=True)
    core_config.write_json_atomic(data_dir / "projects.json", items)


# ============ reconcile：权威划分 ============

def test_reconcile_adopts_json_only_project(server_conn, data_dir):
    """json 有、表没有 → 采纳（插行，`project_id` 沿用 json 的）。"""
    from iims_server.core import projects as core_projects

    core_projects.save_projects(
        [
            core_projects.Project(
                slug="p-0001",
                name="门户系统",
                customer="示例客户",
                note="从桌面端拷来的",
                created_at=_TS,
                project_id="a" * 32,
            )
        ]
    )

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert (result.adopted, result.materialized, result.synced) == (1, 0, 0)
    row = _row(server_conn, "p-0001")
    assert row is not None
    assert (row["name"], row["customer"], row["note"]) == ("门户系统", "示例客户", "从桌面端拷来的")
    assert row["project_id"] == "a" * 32           # 沿用 json 的身份，不新生成
    assert row["created_at"] == _TS                # json 的创建时间被保留
    assert row["updated_at"] == now_text(_NOW)
    assert row["enabled"] == 1
    assert row["feishu_webhook_enc"] == ""


def test_reconcile_materializes_table_only_project(server_conn, data_dir):
    """表有、json 没有 → 物化（补 json 条目 + 建项目目录）。"""
    _insert_project_row(
        server_conn, "p-0009", "b" * 32, "数据库巡检", customer="内部", note="只存在于表"
    )

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert (result.adopted, result.materialized, result.synced) == (0, 1, 0)
    entry = _json_entry(data_dir, "p-0009")
    assert entry is not None
    assert (entry["name"], entry["customer"], entry["note"]) == ("数据库巡检", "内部", "只存在于表")
    assert entry["project_id"] == "b" * 32
    assert entry["created_at"] == _TS
    from iims_server.core import projects as core_projects

    assert core_projects.project_dir("p-0009").is_dir()


def test_reconcile_syncs_json_metadata_into_table(server_conn, data_dir):
    """两边都有 → json 的 name/customer/note/project_id 同步进表。"""
    from iims_server.core import projects as core_projects

    _insert_project_row(server_conn, "p-0001", "c" * 32, "旧名", customer="旧客户")
    core_projects.save_projects(
        [
            core_projects.Project(
                slug="p-0001",
                name="新名",
                customer="新客户",
                note="新备注",
                created_at=_TS,
                project_id="d" * 32,
            )
        ]
    )

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert (result.adopted, result.materialized, result.synced) == (0, 0, 1)
    row = _row(server_conn, "p-0001")
    assert (row["name"], row["customer"], row["note"]) == ("新名", "新客户", "新备注")
    assert row["project_id"] == "d" * 32
    assert row["updated_at"] == now_text(_NOW)


def test_reconcile_is_idempotent(server_conn, data_dir):
    """连跑两次：第二次三项计数全 0，且表内容与 projects.json 字节都不变。"""
    from iims_server.core import projects as core_projects

    # 三类一次凑齐：json-only（采纳）、table-only（物化）、两边都有且不同（同步）
    core_projects.save_projects(
        [
            core_projects.Project(
                slug="p-0001", name="json 独有", created_at=_TS, project_id="a" * 32
            ),
            core_projects.Project(
                slug="p-0002", name="json 里的新名", created_at=_TS, project_id="b" * 32
            ),
        ]
    )
    _insert_project_row(server_conn, "p-0002", "b" * 32, "表里的旧名")
    _insert_project_row(server_conn, "p-0003", "c" * 32, "表独有")

    first = projects_dao.reconcile(server_conn, now=_NOW)
    assert (first.adopted, first.materialized, first.synced) == (1, 1, 1)

    rows_before = [dict(r) for r in server_conn.execute("SELECT * FROM project ORDER BY slug")]
    json_before = (data_dir / "projects.json").read_bytes()

    second = projects_dao.reconcile(server_conn, now=_NOW)

    assert second == projects_dao.ReconcileResult(0, 0, 0)
    assert [dict(r) for r in server_conn.execute("SELECT * FROM project ORDER BY slug")] == rows_before
    assert (data_dir / "projects.json").read_bytes() == json_before

    # 第三次也一样（不是"只幂等一次"）
    assert projects_dao.reconcile(server_conn, now=_NOW) == projects_dao.ReconcileResult(0, 0, 0)


def test_reconcile_second_run_does_not_write_json(server_conn, data_dir, monkeypatch):
    """**评审 F1 / 非空跑证明**：第二次对账三项全 0 时**不调用** `save_projects`。

    为什么不能只断言 `projects.json` 字节不变：内容确定时"多写一次"写出的字节也完全相同
    （原子写 + 同样的字段顺序），字节断言**抓不到**这件事——实测把 `reconcile` 末尾的
    `if materialized:` 去掉（无条件 `save_projects(merged)`），只靠字节断言的既有用例
    全绿。所以这里直接计数写盘调用。
    """
    from iims_server.core import projects as core_projects

    calls: list[list[str]] = []
    real_save = core_projects.save_projects

    def counting_save(items):
        calls.append([project.slug for project in items])
        return real_save(items)

    monkeypatch.setattr(core_projects, "save_projects", counting_save)

    # 三类一次凑齐，让第一次对账同时走采纳 / 物化 / 同步
    core_projects.save_projects(
        [
            core_projects.Project(
                slug="p-0001", name="json 独有", created_at=_TS, project_id="a" * 32
            ),
            core_projects.Project(
                slug="p-0002", name="json 里的新名", created_at=_TS, project_id="b" * 32
            ),
        ]
    )
    _insert_project_row(server_conn, "p-0002", "b" * 32, "表里的旧名")
    _insert_project_row(server_conn, "p-0003", "c" * 32, "表独有")
    calls.clear()                                       # 上面的落盘是夹具，不算对账的写

    first = projects_dao.reconcile(server_conn, now=_NOW)
    assert (first.adopted, first.materialized, first.synced) == (1, 1, 1)
    assert calls == [["p-0001", "p-0002", "p-0003"]]   # 第一次：物化时才写盘（且只写一次）

    calls.clear()
    json_before = (data_dir / "projects.json").read_bytes()

    second = projects_dao.reconcile(server_conn, now=_NOW)

    assert second == projects_dao.ReconcileResult(0, 0, 0)
    assert calls == [], f"第二次对账不该写盘，实际调用了 {len(calls)} 次 save_projects"
    assert (data_dir / "projects.json").read_bytes() == json_before


def test_reconcile_never_clobbers_server_only_columns(server_conn, data_dir):
    """服务器独有的 `enabled` / `feishu_webhook_enc` / `schedule_*` 永远不被 json 覆盖。

    `schedule_*`（v6 加的六个调度列）是这里**最要命**的一条：json 里根本没有这些字段，
    一旦 `reconcile` 的 INSERT/UPDATE 顺手带上它们，**每个项目的调度配置都会在启动时被清空**，
    而且是静默的。所以六个列全部写成非默认值、对账后逐一断言原样保留。
    """
    from iims_server.core import projects as core_projects

    _insert_project_row(
        server_conn, "p-0001", "a" * 32, "旧名", enabled=0, webhook="v1.SERVER-ONLY"
    )
    # 六个调度列全给非默认值：默认是 0/02:00/空/0/0/空，随便"覆盖"都会被这条断言抓住。
    server_conn.execute(
        "UPDATE project SET schedule_enabled=1, schedule_time='03:15',"
        " schedule_last_run_at='2026-09-17T03:15:00+08:00',"
        " schedule_last_ok=2, schedule_last_failed=1, schedule_last_error='boom'"
        " WHERE slug='p-0001'"
    )
    core_projects.save_projects(
        [core_projects.Project(slug="p-0001", name="新名", created_at=_TS, project_id="a" * 32)]
    )

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert result.synced == 1
    row = _row(server_conn, "p-0001")
    assert row["name"] == "新名"                     # 该同步的同步了
    assert row["enabled"] == 0                       # 没被 json 覆盖（json 里根本没有这两个字段）
    assert row["feishu_webhook_enc"] == "v1.SERVER-ONLY"
    # schedule_* 同样一个字节都不许动（六个都断言，别只查两个）
    assert row["schedule_enabled"] == 1
    assert row["schedule_time"] == "03:15"
    assert row["schedule_last_run_at"] == "2026-09-17T03:15:00+08:00"
    assert row["schedule_last_ok"] == 2
    assert row["schedule_last_failed"] == 1
    assert row["schedule_last_error"] == "boom"


def test_reconcile_backfills_missing_project_ids_first(server_conn, data_dir):
    """老注册表缺 `project_id`：必须先让 core 的懒补齐落盘，再按补齐后的 id 插行。

    直接拿 ``Project.from_dict`` 的空串去插会撞 ``project_id NOT NULL UNIQUE``
    （两行都是 ``''``；即使只有一行也会把项目身份写成空串）。所以这里放**两条**缺失条目，
    并断言补齐后的 id 非空、互不相同，且已写回 projects.json。
    """
    _write_raw_json(
        data_dir,
        [
            {"slug": "p-0001", "name": "老项目甲", "created_at": _TS},
            {"slug": "p-0002", "name": "老项目乙", "created_at": _TS},
        ],
    )

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert (result.adopted, result.materialized, result.synced) == (2, 0, 0)
    first = _row(server_conn, "p-0001")
    second = _row(server_conn, "p-0002")
    assert first["project_id"] and second["project_id"]
    assert first["project_id"] != second["project_id"]
    # 懒补齐真的落盘了：文件里的 id 与表里一致（下次启动不会再换）
    assert _json_entry(data_dir, "p-0001")["project_id"] == first["project_id"]
    assert _json_entry(data_dir, "p-0002")["project_id"] == second["project_id"]


def test_reconcile_skips_when_schema_missing(server_conn, tmp_path):
    """schema 缺失（或版本不符）→ 不抛、返回全 0（保护 §0.2 第 11 条）。"""
    empty = db.connect(tmp_path / "empty.db")
    try:
        assert projects_dao.reconcile(empty, now=_NOW) == projects_dao.ReconcileResult(0, 0, 0)
    finally:
        empty.close()

    # 版本不符（只有 0001）同样跳过：不能去查还不存在的 project 表
    old = db.connect(tmp_path / "v1.db")
    try:
        db.migrate(old, target=1)
        assert projects_dao.reconcile(old, now=_NOW) == projects_dao.ReconcileResult(0, 0, 0)
    finally:
        old.close()


# ============ create：单一写入点 ============

def test_create_project_is_the_single_write_point(server_conn, data_dir):
    """一次调用后：表有行、projects.json 有条目、`projects/<slug>/` 存在、报告目录**不**建。"""
    from iims_server.core import projects as core_projects

    project = projects_dao.create(
        all_scope(),
        server_conn,
        name="门户系统-首页",
        customer="示例客户",
        note="备注",
        now=_NOW,
    )

    row = _row(server_conn, project.slug)
    assert row is not None
    assert isinstance(project, Project)
    assert (row["name"], row["customer"], row["note"]) == ("门户系统-首页", "示例客户", "备注")
    assert row["project_id"] == project.project_id
    assert row["enabled"] == 1 and row["feishu_webhook_enc"] == ""
    # created_at 来自 core（json 的权威创建时间），updated_at 是本次写入时刻
    assert row["created_at"] == project.created_at
    assert row["created_at"]  # 非空
    assert row["updated_at"] == now_text(_NOW)

    assert _json_entry(data_dir, project.slug)["project_id"] == project.project_id
    assert core_projects.project_dir(project.slug).is_dir()
    assert not core_projects.project_reports_dir(project.slug).exists()


def test_create_rejects_duplicate_and_occupied_slug(server_conn):
    """两条失败路径各一例，且都是**中文领域错误**（不把 core 的异常直接漏给路由）。"""
    projects_dao.create(all_scope(), server_conn, name="甲", slug="p-0001")

    with pytest.raises(projects_dao.ProjectWriteError) as duplicate:
        projects_dao.create(all_scope(), server_conn, name="甲副本", slug="p-0001")
    assert "项目标识已存在：p-0001" in str(duplicate.value)

    from iims_server.core import projects as core_projects

    core_projects.project_dir("p-0002").mkdir(parents=True, exist_ok=True)
    with pytest.raises(projects_dao.ProjectWriteError) as occupied:
        projects_dao.create(all_scope(), server_conn, name="乙", slug="p-0002")
    assert "已被磁盘上的目录占用：p-0002" in str(occupied.value)
    # 失败没有留下半行
    assert _row(server_conn, "p-0002") is None


def test_create_rejects_illegal_slug_as_project_write_error(server_conn):
    """**评审 Minor-7**：`ProjectWriteError` 覆盖的第二类失败——slug 本身非法。

    旧名 `ProjectExistsError` 会把"项目标识非法：a/b"报成"已经存在"，误导调用方；
    改名后这里把两类失败都钉在同一个（语义正确的）异常上。
    """
    with pytest.raises(projects_dao.ProjectWriteError) as excinfo:
        projects_dao.create(all_scope(), server_conn, name="斜杠", slug="a/b")
    assert "项目标识非法：a/b" in str(excinfo.value)


def test_create_rejects_blank_name_in_chinese(server_conn):
    """空名是**入参非法**（ValueError），不是"已存在"——与 update_metadata 同一口径。"""
    with pytest.raises(ValueError) as excinfo:
        projects_dao.create(all_scope(), server_conn, name="   ")
    assert "项目名称不能为空" in str(excinfo.value)


# ============ 读：scope 过滤与不泄露存在性 ============

def test_list_visible_and_get_are_scope_gated(server_conn):
    projects_dao.create(all_scope(), server_conn, name="甲", slug="p-0001")
    projects_dao.create(all_scope(), server_conn, name="乙", slug="p-0002")

    assert [p.slug for p in projects_dao.list_visible(all_scope(), server_conn)] == [
        "p-0001",
        "p-0002",
    ]
    assert [p.slug for p in projects_dao.list_visible(for_projects(["p-0002"]), server_conn)] == [
        "p-0002"
    ]
    # 没有任何授权 → 什么都看不到（fail-closed，不是"看到全部"）
    assert projects_dao.list_visible(for_projects([]), server_conn) == []

    assert projects_dao.get(all_scope(), server_conn, "p-0001").slug == "p-0001"
    # 不受限时"不存在"就是 None
    assert projects_dao.get(all_scope(), server_conn, "p-9999") is None
    # 越权 → PermissionError（不是 None、也不是空列表）
    with pytest.raises(PermissionError):
        projects_dao.get(for_projects(["p-0002"]), server_conn, "p-0001")
    # **不泄露存在性**：越权 + 不存在同样先撞 scope.require
    with pytest.raises(PermissionError):
        projects_dao.get(for_projects(["p-0002"]), server_conn, "p-9999")


# ============ update_metadata ============

def test_update_metadata_keeps_slug_and_project_id(server_conn, data_dir):
    """改名后 slug/project_id 不变（core 的修复在服务端链路上也生效），且 json 同步。"""
    created = projects_dao.create(all_scope(), server_conn, name="旧名", customer="旧客户")

    updated = projects_dao.update_metadata(
        all_scope(),
        server_conn,
        created.slug,
        name="新名",
        customer="新客户",
        note="新备注",
        now=_NOW,
    )

    assert updated.slug == created.slug
    assert updated.project_id == created.project_id
    assert updated.name == "新名"
    assert (updated.customer, updated.note) == ("新客户", "新备注")
    assert updated.created_at == created.created_at
    assert updated.updated_at == now_text(_NOW)

    # 再读一次身份也不变；json 里也是新值 + 同一个 id（否则下次对账会把旧名同步回表）
    assert projects_dao.get(all_scope(), server_conn, created.slug).project_id == created.project_id
    entry = _json_entry(data_dir, created.slug)
    assert entry["name"] == "新名" and entry["project_id"] == created.project_id
    assert (entry["customer"], entry["note"]) == ("新客户", "新备注")


def test_update_metadata_writes_json_before_table(server_conn, data_dir, monkeypatch):
    """**评审 F2 / 非空跑证明**：`update_metadata` 的写序必须是"先 json、后刷表"。

    实测把两步交换（先刷表后写 json）后**没有任何用例变红**（29 passed 全绿），而偏差记录
    却声称这条失败方向"已写进 docstring"——声称有、实际没有守卫。这里让**第二步（刷表）
    失败**，把失败方向钉死：json 已是新名、表还是旧名，下一次 `reconcile` 把表补齐
    （= 表落后于 json，可自愈；交换顺序则 json 与表都还是旧名，本用例立刻红）。
    """
    from contextlib import contextmanager

    created = projects_dao.create(all_scope(), server_conn, name="旧名")

    @contextmanager
    def _fail(conn):
        raise RuntimeError("模拟刷表那步失败")
        yield  # pragma: no cover —— 只是为了让它是生成器

    real_transaction = projects_dao.db.transaction
    monkeypatch.setattr(projects_dao.db, "transaction", _fail)
    with pytest.raises(RuntimeError):
        projects_dao.update_metadata(all_scope(), server_conn, created.slug, name="新名")
    monkeypatch.setattr(projects_dao.db, "transaction", real_transaction)

    # ① json 先写：已经是新名；② 表后刷且失败：还是旧名
    assert _json_entry(data_dir, created.slug)["name"] == "新名"
    assert _row(server_conn, created.slug)["name"] == "旧名"
    assert _row(server_conn, created.slug)["project_id"] == created.project_id  # 身份没丢

    # 失败方向 = 表落后于 json：下一步对账把它收敛成新名
    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert result.synced == 1
    assert _row(server_conn, created.slug)["name"] == "新名"
    assert projects_dao.reconcile(server_conn, now=_NOW) == projects_dao.ReconcileResult(0, 0, 0)


def test_update_metadata_enabled_and_blank_name(server_conn):
    created = projects_dao.create(all_scope(), server_conn, name="甲")

    disabled = projects_dao.update_metadata(all_scope(), server_conn, created.slug, enabled=False)
    assert disabled.enabled is False
    assert _row(server_conn, created.slug)["enabled"] == 0

    with pytest.raises(ValueError):
        projects_dao.update_metadata(all_scope(), server_conn, created.slug, name="   ")
    # 校验失败不改行
    assert _row(server_conn, created.slug)["name"] == "甲"


def test_update_metadata_on_missing_project_is_permission_error(server_conn):
    """不存在与越权都表现成 PermissionError（路由层统一 404，无存在性 oracle）。"""
    with pytest.raises(PermissionError):
        projects_dao.update_metadata(all_scope(), server_conn, "p-9999", name="x")


# ============ delete ============

def test_delete_cascades_items_and_removes_json_entry(server_conn, data_dir):
    from iims_server.core import projects as core_projects

    created = projects_dao.create(all_scope(), server_conn, name="待删")
    slug = created.slug
    server_conn.execute(
        "INSERT INTO http_target(id, project_id, name, system, url, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("t" * 32, slug, "门户系统-首页", "门户系统", "https://example.com", _TS, _TS),
    )
    server_conn.execute(
        "INSERT INTO db_instance(id, project_id, name, system, kind, host, port,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        ("d" * 32, slug, "门户系统-库", "门户系统", "mysql", "10.0.0.1", 3306, _TS, _TS),
    )
    reports = core_projects.project_reports_dir(slug)
    reports.mkdir(parents=True, exist_ok=True)
    (reports / "2026-09-16.html").write_text("报告", encoding="utf-8")

    assert projects_dao.delete(all_scope(), server_conn, slug) is True

    assert _row(server_conn, slug) is None
    assert _count(server_conn, "http_target") == 0      # FK 级联清掉检查项
    assert _count(server_conn, "db_instance") == 0
    assert _json_entry(data_dir, slug) is None          # json 条目移除
    assert not core_projects.project_dir(slug).exists()  # 配置目录删除
    assert (reports / "2026-09-16.html").exists()        # 默认保留报告

    # delete_reports=True → 报告目录也删掉
    second = projects_dao.create(all_scope(), server_conn, name="再删一个")
    second_reports = core_projects.project_reports_dir(second.slug)
    second_reports.mkdir(parents=True, exist_ok=True)
    (second_reports / "2026-09-16.html").write_text("报告", encoding="utf-8")
    assert projects_dao.delete(all_scope(), server_conn, second.slug, delete_reports=True) is True
    assert not second_reports.exists()


def test_delete_missing_returns_false(server_conn):
    assert projects_dao.delete(all_scope(), server_conn, "p-9999") is False


def test_delete_crash_between_writes_is_healed_by_reconcile(server_conn, data_dir, monkeypatch):
    """**实测** delete 的两次写窗口（不是推断）：第二步失败 → 对账把项目补回来。

    顺序是"先 core（json + 目录）、后删表行"，所以崩溃后的落地状态是"删除没生效"：
    项目还在、检查项一条不丢（失败方向安全）；再删一次即可。
    """
    from contextlib import contextmanager

    from iims_server.core import projects as core_projects

    created = projects_dao.create(all_scope(), server_conn, name="待删")
    slug = created.slug
    server_conn.execute(
        "INSERT INTO http_target(id, project_id, name, system, url, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?)",
        ("t" * 32, slug, "门户系统-首页", "门户系统", "https://example.com", _TS, _TS),
    )

    @contextmanager
    def _crash(conn):
        raise RuntimeError("模拟两次写之间进程被杀")
        yield  # pragma: no cover —— 只是为了让它是生成器

    real_transaction = projects_dao.db.transaction
    monkeypatch.setattr(projects_dao.db, "transaction", _crash)
    with pytest.raises(RuntimeError):
        projects_dao.delete(all_scope(), server_conn, slug)
    monkeypatch.setattr(projects_dao.db, "transaction", real_transaction)

    # 第一半已完成：json 条目与配置目录没了；第二半没做：表行与检查项还在
    assert _json_entry(data_dir, slug) is None
    assert not core_projects.project_dir(slug).exists()
    assert _row(server_conn, slug) is not None
    assert _count(server_conn, "http_target") == 1

    result = projects_dao.reconcile(server_conn, now=_NOW)

    assert result.materialized == 1
    assert _json_entry(data_dir, slug)["project_id"] == created.project_id
    assert core_projects.project_dir(slug).is_dir()
    assert _count(server_conn, "http_target") == 1     # 级联没跑，检查项一条不丢

    # 窗口期过后再删一次即可
    assert projects_dao.delete(all_scope(), server_conn, slug) is True
    assert _row(server_conn, slug) is None
    assert _count(server_conn, "http_target") == 0


# ============ webhook 密文 ============

def test_set_webhook_enc_encrypts_bound_to_slug(server_conn, master_key):
    from iims_server.core import secrets as core_secrets
    from iims_server import secretstore

    created = projects_dao.create(all_scope(), server_conn, name="甲")
    plaintext = "https://open.feishu.cn/open-apis/bot/v2/hook/abcdef"

    projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, plaintext, now=_NOW)

    stored = projects_dao.webhook_enc(all_scope(), server_conn, created.slug)
    assert stored.startswith("v1.")
    assert plaintext not in stored
    assert (
        secretstore.decrypt_secret(
            stored, master_key, record_id=WEBHOOK_RECORD_ID, project_id=created.slug
        )
        == plaintext
    )
    # AAD 绑到项目：换个 slug 解不开
    with pytest.raises(core_secrets.DecryptError):
        secretstore.decrypt_secret(
            stored, master_key, record_id=WEBHOOK_RECORD_ID, project_id="p-9999"
        )
    assert _row(server_conn, created.slug)["updated_at"] == now_text(_NOW)


def test_set_webhook_enc_empty_token_clears(server_conn, master_key):
    created = projects_dao.create(all_scope(), server_conn, name="甲")
    projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, "https://x")
    assert projects_dao.webhook_enc(all_scope(), server_conn, created.slug)

    projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, "")

    assert projects_dao.webhook_enc(all_scope(), server_conn, created.slug) == ""


def test_set_webhook_enc_without_key_is_chinese_error(server_conn):
    """密钥不可读时不允许静默写入空密文，也不把明文落库。"""
    created = projects_dao.create(all_scope(), server_conn, name="甲")
    assert not paths.secret_key_file().exists()

    with pytest.raises(projects_dao.SecretKeyUnavailableError) as excinfo:
        projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, "https://x")
    assert "密钥" in str(excinfo.value)
    assert projects_dao.webhook_enc(all_scope(), server_conn, created.slug) == ""


def test_set_webhook_enc_master_key_overrides_env_key(
    server_conn, master_key, monkeypatch, tmp_path
):
    """F7：显式 ``master_key`` 用它；不传时仍读 ``IIMS_SECRET_KEY_PATH``（老路径逐字节不变）。

    两条路都要钉住：只测"传了就生效"会让"不传时的行为被顺手改掉"隐身，反之亦然。
    """
    from iims_server.core import secrets as core_secrets
    from iims_server import secretstore

    created = projects_dao.create(all_scope(), server_conn, name="甲")
    other_key = core_secrets.generate_key()
    other_path = tmp_path / "other" / "secret.key"
    core_secrets.write_key(other_path, other_key)
    monkeypatch.setenv("IIMS_SECRET_KEY_PATH", str(other_path))     # 环境里换成 B

    def _decrypt(token, key):
        return secretstore.decrypt_secret(
            token, key, record_id=WEBHOOK_RECORD_ID, project_id=created.slug
        )

    # 不传 master_key → 用环境里的 B（既有用例的路径，行为不变）
    projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, "https://env")
    env_enc = projects_dao.webhook_enc(all_scope(), server_conn, created.slug)
    assert _decrypt(env_enc, other_key) == "https://env"
    with pytest.raises(core_secrets.DecryptError):
        _decrypt(env_enc, master_key)

    # 显式传 A → 用 A，环境里是 B 也解不开
    projects_dao.set_webhook_enc(
        all_scope(), server_conn, created.slug, "https://explicit", master_key=master_key
    )
    explicit_enc = projects_dao.webhook_enc(all_scope(), server_conn, created.slug)
    assert _decrypt(explicit_enc, master_key) == "https://explicit"
    with pytest.raises(core_secrets.DecryptError):
        _decrypt(explicit_enc, other_key)

    # 显式清空仍然不需要任何密钥（"没有秘密"不是加密失败）
    monkeypatch.delenv("IIMS_SECRET_KEY_PATH", raising=False)
    projects_dao.set_webhook_enc(all_scope(), server_conn, created.slug, "")
    assert projects_dao.webhook_enc(all_scope(), server_conn, created.slug) == ""


def test_webhook_enc_on_missing_project_is_permission_error(server_conn):
    with pytest.raises(PermissionError):
        projects_dao.webhook_enc(all_scope(), server_conn, "p-9999")


# ============ scope 第一位（防线 1）与越权参数化 ============

def test_every_scoped_dao_function_puts_scope_first_without_default():
    """Task 6 会把这条守卫泛化到整个 `dao/`；本模块先自证合格。"""
    import inspect

    checked = 0
    for name, func in vars(projects_dao).items():
        if not inspect.isfunction(func):
            continue
        params = list(inspect.signature(func).parameters.values())
        if any(param.name == "scope" for param in params):
            assert params[0].name == "scope", f"{name} 的 scope 不在第一位"
            assert params[0].default is inspect.Parameter.empty, f"{name} 给 scope 加了默认值"
            checked += 1
    assert checked >= 6, f"应覆盖到全部带 scope 的函数，实际只扫到 {checked} 个"


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(lambda scope, conn, slug: projects_dao.get(scope, conn, slug), id="get"),
        pytest.param(
            lambda scope, conn, slug: projects_dao.update_metadata(scope, conn, slug, name="x"),
            id="update_metadata",
        ),
        pytest.param(
            lambda scope, conn, slug: projects_dao.delete(scope, conn, slug), id="delete"
        ),
        pytest.param(
            lambda scope, conn, slug: projects_dao.set_webhook_enc(scope, conn, slug, "t"),
            id="set_webhook_enc",
        ),
        pytest.param(
            lambda scope, conn, slug: projects_dao.webhook_enc(scope, conn, slug),
            id="webhook_enc",
        ),
    ],
)
def test_scope_is_enforced_on_every_function(server_conn, call):
    """拿一个不含该项目的 scope 调每个函数：全部 `PermissionError`（防线 1 的验收）。"""
    created = projects_dao.create(all_scope(), server_conn, name="甲")
    outsider = for_projects(["p-9999"])

    with pytest.raises(PermissionError):
        call(outsider, server_conn, created.slug)


def test_list_visible_empty_scope_returns_nothing_and_reconcile_takes_no_scope(server_conn):
    """`list_visible` 是过滤（空集合 → 空列表）；`reconcile` 是启动动作，不接 scope。"""
    import inspect

    projects_dao.create(all_scope(), server_conn, name="甲")
    assert projects_dao.list_visible(for_projects([]), server_conn) == []
    assert "scope" not in inspect.signature(projects_dao.reconcile).parameters


# ============ 与 core 的一致性 ============

def test_create_slug_matches_core_registry(server_conn, data_dir):
    """create 走的就是 core 的注册表：slug 分配与 core 规则一致（p-0001-<ascii 尾缀>）。"""
    from iims_server.core import projects as core_projects

    created = projects_dao.create(all_scope(), server_conn, name="hainan prod")
    assert created.slug == "p-0001-hainan"
    assert core_projects.get_project(created.slug).project_id == created.project_id


# ============ 调度配置：读与写（S4 定时采集的数据接口） ============
#
# 夹具一律用 `server_conn`（conftest 里那个**不 import fastapi** 的库夹具），**不用**
# `server_app`：后者内部有 `pytest.importorskip("fastapi")`，桌面端 `.venv` 没有 fastapi，
# 用它会把这些 DAO 用例**静默跳过**——而本模块的模块 docstring 明确要求它们真跑
# （Task 1 已踩过同一个坑）。

#: 非法时刻：空串 / 缺前导零 / 越界小时 / 越界分钟 / 没有冒号 / 非数字 /
#: 尾部换行（`$` 会匹配结尾换行之前，必须用 `\Z` 才挡得住）。
_TIME_RE_CASES = ("", "2:00", "24:00", "02:60", "0200", "aa:bb", "02:00\n")


def test_schedule_defaults_and_config_roundtrip(server_conn):
    project = projects_dao.create(all_scope(), server_conn, name="调度项目")

    view = projects_dao.schedule_view(all_scope(), server_conn, project.slug)
    assert view == {
        "enabled": False,
        "time": "02:00",
        "frequency": "daily",
        "last_run_at": "",
        "last_ok": 0,
        "last_failed": 0,
        "last_error": "",
                "inspect_last_run_at": "",
                "inspect_last_error": "",
    }

    projects_dao.set_schedule_config(
        all_scope(), server_conn, project.slug, enabled=True, time="03:15"
    )
    view = projects_dao.schedule_view(all_scope(), server_conn, project.slug)
    assert view["enabled"] is True
    assert view["time"] == "03:15"
    assert view["frequency"] == "daily"

    # 测试 hourly 模式
    projects_dao.set_schedule_config(
        all_scope(), server_conn, project.slug, enabled=True, time="03:15", frequency="hourly"
    )
    view = projects_dao.schedule_view(all_scope(), server_conn, project.slug)
    assert view["frequency"] == "hourly"
    assert view["time"] == "03:15"  # hourly 模式保留原时刻


@pytest.mark.parametrize("bad", _TIME_RE_CASES)
def test_set_schedule_config_rejects_bad_time(server_conn, bad):
    """非法时刻要被**响亮拒绝**（DAO 兜底；路由层也校验一次）。

    不挡的话，坏值会一直躺在库里，调度器 `due_projects` 每次都跳过它——
    "开关打开了但永远不跑"，是最难查的那种坏。
    """
    project = projects_dao.create(all_scope(), server_conn, name=f"坏时刻 {bad!r}")
    with pytest.raises(ValueError):
        projects_dao.set_schedule_config(
            all_scope(), server_conn, project.slug, enabled=True, time=bad
        )


def test_set_schedule_config_requires_scope(server_conn):
    mine = projects_dao.create(all_scope(), server_conn, name="我的")
    other = projects_dao.create(all_scope(), server_conn, name="别人的")
    narrow = for_projects([mine.slug])
    with pytest.raises(PermissionError):
        projects_dao.set_schedule_config(
            narrow, server_conn, other.slug, enabled=True, time="02:00"
        )


def test_set_schedule_state_truncates_and_roundtrips(server_conn):
    """写回结果能往返；`last_error` 的截断边界**钉死**（上限不动 / 超过 = 上限 + 省略号）。

    只断言 `len < 900` 太松：改成截到 100 也照样通过。这里把两边都钉住——
    恰好等于 `_MAX_ERROR_CHARS` 的**不动**，超过的存 `_MAX_ERROR_CHARS` 字 + 一个省略号。
    """
    project = projects_dao.create(all_scope(), server_conn, name="状态项目")
    projects_dao.set_schedule_state(
        all_scope(), server_conn, project.slug, ok=3, failed=1, error="boom"
    )
    view = projects_dao.schedule_view(all_scope(), server_conn, project.slug)
    assert view["last_ok"] == 3
    assert view["last_failed"] == 1
    assert view["last_run_at"]  # 写回了时间戳
    assert view["last_error"] == "boom"

    # 恰好等于上限：**不动**
    projects_dao.set_schedule_state(
        all_scope(), server_conn, project.slug, ok=0, failed=1, error="x" * projects_dao._MAX_ERROR_CHARS
    )
    assert projects_dao.schedule_view(all_scope(), server_conn, project.slug)["last_error"] == (
        "x" * projects_dao._MAX_ERROR_CHARS
    )

    # 超过上限：截到上限 + 省略号（长度 = 上限 + 1）
    projects_dao.set_schedule_state(
        all_scope(), server_conn, project.slug, ok=0, failed=1, error="x" * 900
    )
    truncated = projects_dao.schedule_view(all_scope(), server_conn, project.slug)["last_error"]
    assert truncated == "x" * projects_dao._MAX_ERROR_CHARS + "…"
    assert len(truncated) == projects_dao._MAX_ERROR_CHARS + 1


def test_set_schedule_state_missing_project_is_silent_noop(server_conn):
    """项目在两轮之间被删掉 → `set_schedule_state` 必须**静默 no-op、不抛**。

    slug 始终来自 `list_schedules`；若这里对"写不中"抛错，未来的调度器 tick 会对每个
    已删除的项目每轮刷一行错误日志，把日志淹掉。
    """
    projects_dao.set_schedule_state(
        all_scope(), server_conn, "p-9999-ghost", ok=0, failed=0, error=""
    )
    assert _row(server_conn, "p-9999-ghost") is None  # 确实什么都没写


def test_list_schedules_respects_scope(server_conn):
    """`visible_ids() is None` = 不过滤；**空集合是"什么都看不到"**（两者别搞混）。"""
    a = projects_dao.create(all_scope(), server_conn, name="A")
    b = projects_dao.create(all_scope(), server_conn, name="B")

    rows = projects_dao.list_schedules(all_scope(), server_conn)
    all_slugs = {row["slug"] for row in rows}
    assert {a.slug, b.slug} <= all_slugs
    # 这一行是未来 `due_projects(rows, now)` 的数据接口：列集必须**恰好**是这些
    # （多一列少一列都会让调度器的读取口径漂移；按行取列名，不用位置索引）。
    assert set(rows[0].keys()) == {
        "slug",
        "schedule_enabled",
        "schedule_time",
        "schedule_frequency",
        "schedule_last_run_at",
    }

    assert [r["slug"] for r in projects_dao.list_schedules(for_projects([a.slug]), server_conn)] == [
        a.slug
    ]
    assert projects_dao.list_schedules(for_projects([]), server_conn) == []
