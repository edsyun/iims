# tests/test_server_dao_targets.py
"""HTTP 检查项 DAO（`http_target` 表）：scope 第一位 + 校验复用 core + 整组写入。

**刻意不写 `pytest.importorskip("fastapi")`**：本模块只 import 标准库 + `iims_server.db`
（stdlib sqlite3）与 core 的纯 dataclass/函数，不 import fastapi/TestClient。按 S2 计划 §C
第 7 条（Task 4 评审 F3 订正），只测纯逻辑的模块在桌面端 ``.venv`` 里应当**真跑**而不是跳过——
"校验复用 core""merge_by_name 与 core 同语义"这类口径正需要两端都检查。

时间戳一律用显式 ``now`` 求期望值（``now_text(_NOW)``），不写死 "+08:00"：口径由
``iims_server.models.now_text()`` 定义，测试跟着它走。
"""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime

import pytest

from iims_server.core import models as core_models
from iims_server.core import project_bundle
from iims_server.core import projects as core_projects
from iims_server.dao import projects as projects_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import NewTarget, now_text

#: 建行时传的"当前时刻"（naive 由 now_text 按本地时区补齐）
_NOW = datetime(2026, 9, 16, 11, 30, 0)
#: 改行时传的"当前时刻"（与 _NOW 不同，才能看出 updated_at 真的刷新了）
_LATER = datetime(2026, 9, 16, 12, 0, 0)
#: 一条字段齐全的默认输入（`create` 的关键字参数**全是必填**，按计划给的接口形状）
_FIELDS = {
    "name": "门户系统-首页",
    "url": "https://example.com/",
    "expected_status": 200,
    "timeout_seconds": 5.0,
    "skip_verify": True,
    "enabled": True,
    "note": "",
}


def _create(conn, project_id, *, now=None, **overrides):
    return targets_dao.create(all_scope(), conn, project_id, now=now, **{**_FIELDS, **overrides})


def _second_project(conn, name="另一个项目"):
    return projects_dao.create(all_scope(), conn, name=name)


def _names(conn, project_id):
    return [row.name for row in targets_dao.list_for_project(all_scope(), conn, project_id)]


def _row_snapshot(conn, target_id):
    """整行的字典（逐字段比对用）。

    刻意**不**用 `HttpTarget` 读模型：读模型会把列差异抹平（`system or ""`、`bool(...)`），
    而"越权写有没有真的落库"必须看**列**。
    """
    row = conn.execute(
        "SELECT id, project_id, name, system, url, expected_status, timeout_seconds,"
        " skip_verify, enabled, note, created_at, updated_at FROM http_target WHERE id = ?",
        (target_id,),
    ).fetchone()
    return dict(row) if row is not None else None


# ---------- 校验与派生 ----------

def test_create_derives_system_from_name(server_conn, server_project):
    """`system` 永远显式写 `system_of(name)`，不依赖列默认值 `''`（Task 1 评审第 2 条）。"""
    grouped = _create(server_conn, server_project.slug, name="门户系统-首页")
    lonely = _create(server_conn, server_project.slug, name="孤单名字")

    assert grouped.system == core_models.system_of("门户系统-首页") == "门户系统"
    assert lonely.system == core_models.system_of("孤单名字") == "未分组"
    # 不只是读模型：**列里**落的也必须是 system_of 的值（`''` 是它永远产生不了的值）
    rows = server_conn.execute(
        "SELECT name, system FROM http_target WHERE project_id = ?", (server_project.slug,)
    ).fetchall()
    assert {row["name"]: row["system"] for row in rows} == {
        "门户系统-首页": "门户系统",
        "孤单名字": "未分组",
    }


def test_create_roundtrip_including_null_expected_status(server_conn, server_project):
    """`expected_status=None` 进 `None` 出（列里是 NULL，不是 0）。"""
    slug = server_project.slug
    any_2xx = _create(
        server_conn,
        slug,
        name="A系统-任意",
        expected_status=None,
        timeout_seconds=1.5,
        skip_verify=False,
        enabled=False,
        note="备注",
    )
    assert any_2xx.expected_status is None
    raw = server_conn.execute(
        "SELECT expected_status FROM http_target WHERE id = ?", (any_2xx.id,)
    ).fetchone()
    # `or 0` 之类的收敛会把"任意 2xx 即正常"反转成"必须返回 0"
    assert raw["expected_status"] is None
    assert (
        any_2xx.timeout_seconds,
        any_2xx.skip_verify,
        any_2xx.enabled,
        any_2xx.note,
    ) == (1.5, False, False, "备注")
    assert targets_dao.get(all_scope(), server_conn, slug, any_2xx.id) == any_2xx

    exact = _create(server_conn, slug, name="B系统-精确", expected_status=404)
    assert exact.expected_status == 404


@pytest.mark.parametrize(
    "field, value, expected_text",
    [
        ("name", "", "名称不能为空"),
        ("url", "ftp://example.com", "URL 必须以 http:// 或 https:// 开头"),
        ("url", "https://", "URL 缺少主机名"),
        ("expected_status", 999, "期望状态码必须是 100~599 的整数"),
        ("timeout_seconds", 0, "超时时间必须大于 0 秒"),
    ],
)
def test_validation_reuses_core_rules(server_conn, server_project, field, value, expected_text):
    """中文 `ValidationError`，文案**逐字**等于 `core.models.validate_target` 的拼接结果。"""
    with pytest.raises(targets_dao.ValidationError) as excinfo:
        _create(server_conn, server_project.slug, **{field: value})

    fields = {**_FIELDS, field: value}
    core_args = {key: fields[key] for key in ("name", "url", "expected_status", "timeout_seconds")}
    assert str(excinfo.value) == "；".join(core_models.validate_target(**core_args))
    assert expected_text in str(excinfo.value)
    # 校验失败不落任何行
    assert targets_dao.count_for_project(all_scope(), server_conn, server_project.slug) == 0


def test_validation_joins_multiple_core_errors(server_conn, server_project):
    """多项同时不合法 → 用 `；` 拼成一条中文消息（页面只显示一行提示）。"""
    with pytest.raises(targets_dao.ValidationError) as excinfo:
        _create(server_conn, server_project.slug, name="   ", url="ftp://example.com")
    assert str(excinfo.value) == "名称不能为空；URL 必须以 http:// 或 https:// 开头"


# ---------- 重名与领域错误 ----------

def test_duplicate_name_in_same_project_rejected_but_other_project_ok(server_conn, server_project):
    slug = server_project.slug
    other = _second_project(server_conn)
    _create(server_conn, slug)

    with pytest.raises(targets_dao.DuplicateNameError) as excinfo:
        _create(server_conn, slug, url="https://example.com/2")
    assert str(excinfo.value) == "同名检查项已存在：门户系统-首页"

    # 另一个项目里同名允许：UNIQUE 是 (project_id, name)，不是全局唯一
    elsewhere = _create(server_conn, other.slug)
    assert elsewhere.project_id == other.slug
    assert targets_dao.count_for_project(all_scope(), server_conn, slug) == 1

    # update 改名撞上已有名字：同样翻成领域错误，而不是裸的 IntegrityError
    second = _create(server_conn, slug, name="门户系统-关于")
    with pytest.raises(targets_dao.DuplicateNameError) as excinfo:
        targets_dao.update(all_scope(), server_conn, slug, second.id, **_FIELDS)
    assert str(excinfo.value) == "同名检查项已存在：门户系统-首页"
    assert targets_dao.get(all_scope(), server_conn, slug, second.id).name == "门户系统-关于"


def test_integrity_error_is_not_misattributed_to_duplicate_name(server_conn, server_project):
    """评审 Minor-2：`IntegrityError` **只在 `UNIQUE` 违约时**才翻成"同名检查项已存在"。

    `note=None` 在类型契约外（`NewTarget.note: str`），但它撞的是 `note TEXT NOT NULL`；
    无差别归因会把它报成"同名检查项已存在：…"（评审实测的反例），既撒谎又把真 bug 藏起来。

    **选择的行为：原样抛出 `sqlite3.IntegrityError`**（`NOT NULL constraint failed:` 自带真因）。
    理由：这是调用方的**编程错误**（路由永远传 `str`），不是用户可操作的领域错误；翻成
    `DuplicateNameError` 会让"参数写错"表现成"名字重复"，翻成 `ValidationError` 又会把
    类型契约外的东西说成"用户输入不合法"。让 500 + 原始 SQLite 消息指向真因最省事。
    """
    slug = server_project.slug

    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        _create(server_conn, slug, name="A系统-一", note=None)
    assert not isinstance(excinfo.value, targets_dao.DuplicateNameError)
    assert "NOT NULL" in str(excinfo.value) and "note" in str(excinfo.value)

    created = _create(server_conn, slug, name="A系统-一")
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        targets_dao.update(all_scope(), server_conn, slug, created.id, **{**_FIELDS, "note": None})
    assert not isinstance(excinfo.value, targets_dao.DuplicateNameError)
    assert "NOT NULL" in str(excinfo.value)
    # 事务回滚：失败的那次 update 没留下半截改动
    assert targets_dao.get(all_scope(), server_conn, slug, created.id) == created

    # 对照：真重名**仍然**是中文领域错误（收窄归因不等于把翻译删掉）
    with pytest.raises(targets_dao.DuplicateNameError) as dup:
        _create(server_conn, slug, name="A系统-一")
    assert str(dup.value) == "同名检查项已存在：A系统-一"


# ---------- CRUD 与批量 ----------

def test_crud_and_batch_operations(server_conn, server_project):
    slug = server_project.slug
    b = _create(server_conn, slug, name="B系统-二", now=datetime(2020, 1, 1))
    a2 = _create(server_conn, slug, name="A系统-二", now=datetime(2020, 1, 1))
    a1 = _create(server_conn, slug, name="A系统-一", now=datetime(2020, 1, 1))

    # ORDER BY system, name：先按派生出的 system 分组，组内按 name
    assert _names(server_conn, slug) == ["A系统-一", "A系统-二", "B系统-二"]
    assert targets_dao.count_for_project(all_scope(), server_conn, slug) == 3
    assert targets_dao.get(all_scope(), server_conn, slug, a1.id) == a1
    assert targets_dao.get(all_scope(), server_conn, slug, "不存在的-id") is None

    updated = targets_dao.update(
        all_scope(),
        server_conn,
        slug,
        b.id,
        name="B系统-二改",
        url="https://example.com/b",
        expected_status=None,
        timeout_seconds=9.0,
        skip_verify=False,
        enabled=False,
        note="改过",
        now=_LATER,
    )
    assert (updated.name, updated.system, updated.expected_status, updated.enabled) == (
        "B系统-二改",
        "B系统",
        None,
        False,
    )
    assert updated.updated_at == now_text(_LATER) != updated.created_at

    # 编辑不存在的 id：给领域错误（PermissionError → 路由统一 404），不是静默成功
    with pytest.raises(PermissionError):
        targets_dao.update(all_scope(), server_conn, slug, "不存在的-id", **_FIELDS)

    # 批量启停：只算真正命中的 id；空 id 列表是 0（SQL 的 `IN ()` 是语法错误，必须短路）
    assert targets_dao.set_enabled_many(all_scope(), server_conn, slug, [a1.id, a2.id], False) == 2
    assert targets_dao.set_enabled_many(all_scope(), server_conn, slug, [a1.id, "不存在"], True) == 1
    assert targets_dao.set_enabled_many(all_scope(), server_conn, slug, [], False) == 0
    assert targets_dao.get(all_scope(), server_conn, slug, a1.id).enabled is True
    assert targets_dao.get(all_scope(), server_conn, slug, a2.id).enabled is False
    # 批量启停也显式刷 updated_at（DDL 没有 DB 默认值）
    assert targets_dao.get(all_scope(), server_conn, slug, a1.id).updated_at != now_text(
        datetime(2020, 1, 1)
    )

    # 批量删除返回删除数；已删的不再计数
    assert targets_dao.delete_many(all_scope(), server_conn, slug, [a1.id, a2.id]) == 2
    assert targets_dao.delete_many(all_scope(), server_conn, slug, [a1.id]) == 0
    assert targets_dao.delete_many(all_scope(), server_conn, slug, []) == 0

    assert targets_dao.delete(all_scope(), server_conn, slug, b.id) is True
    assert targets_dao.delete(all_scope(), server_conn, slug, b.id) is False
    assert targets_dao.count_for_project(all_scope(), server_conn, slug) == 0


def test_update_row_deleted_mid_transaction_is_a_domain_error_not_type_error(
    server_conn, server_project, monkeypatch
):
    """评审 Minor-1：`update` 的取行在**事务内**，并发删除窗口不能退化成 `TypeError`。

    评审实测：取行预检在事务外时，并发删除会让 `_update_row` 写 0 行、随后的 `_fetch`
    返回 `None`，`HttpTarget.from_row(None)` 抛
    `TypeError: 'NoneType' object is not subscriptable`（500），而不是"不存在"的 404。

    确定性制造窗口：monkeypatch `_update_row`，在真正写行**之前**删掉该行。修复前这条
    必然拿到 `TypeError`；修复后是 `TargetNotFoundError`（继承 `PermissionError` → 路由 404）。
    """
    slug = server_project.slug
    created = _create(server_conn, slug, now=_NOW)
    real_update_row = targets_dao._update_row

    def vanishing_update_row(conn, project_id, target_id, item, ts):
        conn.execute("DELETE FROM http_target WHERE id = ?", (target_id,))
        real_update_row(conn, project_id, target_id, item, ts)

    monkeypatch.setattr(targets_dao, "_update_row", vanishing_update_row)

    with pytest.raises(targets_dao.TargetNotFoundError) as excinfo:
        targets_dao.update(all_scope(), server_conn, slug, created.id, **_FIELDS)
    assert not isinstance(excinfo.value, TypeError)
    assert str(excinfo.value) == f"检查项不存在：{created.id}"
    # 领域错误是在事务内抛的 → 连 monkeypatch 插进去的删除也被回滚，不会留下半截状态
    assert targets_dao.get(all_scope(), server_conn, slug, created.id) == created


# ---------- 防线 1：scope 第一位 + 每个函数都拒绝越权 ----------

#: 每个带 scope 的函数各一条调用（参数尽量合法，确保拒绝来自 scope 而不是别的早退分支）
_SCOPED_CALLS = {
    "list_for_project": lambda scope, conn, slug: targets_dao.list_for_project(scope, conn, slug),
    "get": lambda scope, conn, slug: targets_dao.get(scope, conn, slug, "t-1"),
    "count_for_project": lambda scope, conn, slug: targets_dao.count_for_project(scope, conn, slug),
    "create": lambda scope, conn, slug: targets_dao.create(scope, conn, slug, **_FIELDS),
    "update": lambda scope, conn, slug: targets_dao.update(scope, conn, slug, "t-1", **_FIELDS),
    "delete": lambda scope, conn, slug: targets_dao.delete(scope, conn, slug, "t-1"),
    "set_enabled_many": lambda scope, conn, slug: targets_dao.set_enabled_many(
        scope, conn, slug, ["t-1"], False
    ),
    "set_link_mode_many": lambda scope, conn, slug: targets_dao.set_link_mode_many(
        scope, conn, slug, ["t-1"], True
    ),
    "delete_many": lambda scope, conn, slug: targets_dao.delete_many(scope, conn, slug, ["t-1"]),
    "replace_all": lambda scope, conn, slug: targets_dao.replace_all(scope, conn, slug, []),
    "merge_by_name": lambda scope, conn, slug: targets_dao.merge_by_name(scope, conn, slug, []),
}


def _scoped_function_names():
    return {
        name
        for name, func in vars(targets_dao).items()
        if inspect.isfunction(func)
        and getattr(func, "__module__", "") == targets_dao.__name__
        and any(
            param.name == "scope" for param in inspect.signature(func).parameters.values()
        )
    }


def test_scope_enforcement_table_covers_every_scoped_function():
    """参数表不许漏函数：新加一个带 scope 的函数而不写越权用例 → 这里红。"""
    assert _scoped_function_names() == set(_SCOPED_CALLS)


@pytest.mark.parametrize("func_name", sorted(_SCOPED_CALLS))
def test_scope_is_enforced_on_every_function(server_conn, server_project, func_name):
    """防线 1 的验收：**每个**函数（不是只测 list）在 scope 不含该项目时必须拒绝。"""
    blocked = for_projects(["别的项目"])
    with pytest.raises(PermissionError):
        _SCOPED_CALLS[func_name](blocked, server_conn, server_project.slug)


# ---------- 授权项目之间的 IDOR（Task 6 评审 F1，Critical 缺口） ----------

def test_cross_project_target_id_cannot_be_read_or_written(server_conn, server_project):
    """对项目 B 有权的调用者，拿 A 的 `target_id` 什么也读不到、什么也改不掉。

    **这条用例是评审实测反例的堵漏**：把 `update` 的取行检查与 `_update_row` 的
    `WHERE project_id=?` **一起**去掉后，`for_projects([B.slug])` 的调用者用
    `project_id=B.slug` + A 的 `target_id` 能把 A 的行真的改成 `越权改名` /
    `https://evil/`，而 Task 6 的全量用例仍然全绿（"服务端权限隔离"于是只由
    `scope.require(project_id)` 这一层撑着）。

    断言分两层，缺一不可：
    ① 每个按 id 取数的公开函数都拒绝（`get` → None，其余 → 领域错误 / 0 / False）；
    ② A、B 两行**逐字段**与调用前完全一致——"行还在"是不够的：反例里行也还在，只是被改了。
    """
    a = server_project
    b = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    a_row = _create(server_conn, a.slug, name="A系统-一", now=_NOW)
    b_row = _create(
        server_conn, b.slug, name="B系统-一", url="https://b.example.com/", now=_NOW
    )

    before_a = _row_snapshot(server_conn, a_row.id)
    before_b = _row_snapshot(server_conn, b_row.id)
    assert before_a is not None and before_b is not None
    assert before_a["project_id"] == a.slug and before_b["project_id"] == b.slug

    # 越权载荷刻意与两行都不同：真落库时，逐字段断言必然看得见
    evil = {**_FIELDS, "name": "越权改名", "url": "https://evil/", "note": "越权备注"}

    for scope, project_id, target_id in (
        (for_projects([b.slug]), b.slug, a_row.id),  # 对 B 有权、对 A 无权
        (for_projects([a.slug]), a.slug, b_row.id),  # 反向：对 A 有权、对 B 无权
    ):
        assert targets_dao.get(scope, server_conn, project_id, target_id) is None
        with pytest.raises(targets_dao.TargetNotFoundError):
            targets_dao.update(scope, server_conn, project_id, target_id, **evil)
        assert targets_dao.delete(scope, server_conn, project_id, target_id) is False
        assert targets_dao.set_enabled_many(scope, server_conn, project_id, [target_id], False) == 0
        assert targets_dao.delete_many(scope, server_conn, project_id, [target_id]) == 0

    assert _row_snapshot(server_conn, a_row.id) == before_a
    assert _row_snapshot(server_conn, b_row.id) == before_b

    # 纵深防御（**白盒**）：`id` 是全局 `PRIMARY KEY`，跨项目同 id 在生产里不可能出现，
    # 所以"从 `_update_row` 的 WHERE 里删掉 project_id"只能直接打这条语句才观察得到。
    # 评审实测"只去掉 WHERE 里的 project_id（保留预检）也全绿"——这一句就是那条漏网的
    # 变异的唯一探针：调用点全部失守时，写语句自身仍必须带 project_id。
    targets_dao._update_row(
        server_conn,
        b.slug,
        a_row.id,
        NewTarget(name="白盒越权", url="https://evil/"),
        now_text(_LATER),
    )
    assert _row_snapshot(server_conn, a_row.id) == before_a


# ---------- id / 时间戳 / slug 的守卫 ----------

def test_update_does_not_change_id_or_created_at(server_conn, server_project):
    slug = server_project.slug
    created = _create(server_conn, slug, now=_NOW, name="旧系统-一")
    updated = targets_dao.update(
        all_scope(),
        server_conn,
        slug,
        created.id,
        name="新系统-一",
        url="https://example.com/new",
        expected_status=204,
        timeout_seconds=7.0,
        skip_verify=False,
        enabled=False,
        note="改",
        now=_LATER,
    )
    assert updated.id == created.id
    assert updated.created_at == created.created_at == now_text(_NOW)
    assert updated.updated_at == now_text(_LATER) != updated.created_at
    assert (updated.name, updated.system, updated.url, updated.expected_status) == (
        "新系统-一",
        "新系统",
        "https://example.com/new",
        204,
    )
    row = server_conn.execute(
        "SELECT created_at, updated_at FROM http_target WHERE id = ?", (created.id,)
    ).fetchone()
    assert (row["created_at"], row["updated_at"]) == (now_text(_NOW), now_text(_LATER))


def test_project_id_column_holds_a_slug_not_a_uuid(server_conn, server_project):
    """`http_target.project_id` 存 slug（FK → `project(slug)`），**不是** `project.project_id`。

    Task 1 评审的 Important 发现：写 uuid 会被外键拒；写成 `JOIN ... ON t.project_id =
    p.project_id` 则会静默拿到空集。这条守卫把列语义钉住。
    """
    slug = server_project.slug
    assert core_projects.is_safe_slug(slug)  # 能进列的必须是 is_safe_slug() 能过的 slug
    assert server_project.project_id != slug

    created = _create(server_conn, slug)
    assert created.project_id == slug
    stored = server_conn.execute(
        "SELECT project_id FROM http_target WHERE id = ?", (created.id,)
    ).fetchone()
    assert stored["project_id"] == slug

    # ① 直接把 uuid 塞进列 → 被**外键**拒（证明列指向 project(slug)，不是随便一个 TEXT）
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        server_conn.execute(
            "INSERT INTO http_target"
            "(id, project_id, name, system, url, expected_status, timeout_seconds,"
            " skip_verify, enabled, note, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "raw-uuid-row",
                server_project.project_id,
                "门户系统-首页",
                "门户系统",
                "https://example.com/",
                None,
                5.0,
                1,
                1,
                "",
                "2026-09-16T10:00:00+08:00",
                "2026-09-16T10:00:00+08:00",
            ),
        )
    assert "FOREIGN KEY" in str(excinfo.value)

    # ② 走 DAO 也一样进不去，而且给的是中文领域错误（不是裸的 FK 报错）
    with pytest.raises(PermissionError) as daoinfo:
        _create(server_conn, server_project.project_id, name="另一个系统-一")
    assert str(daoinfo.value) == f"项目不存在：{server_project.project_id}"
    assert targets_dao.count_for_project(all_scope(), server_conn, slug) == 1


# ---------- 导入用的整组写入 ----------

def test_replace_all_and_merge_by_name_counts(server_conn, server_project):
    slug = server_project.slug

    items = [
        NewTarget(name="A系统-一", url="https://a/1"),
        NewTarget(name="B系统-一", url="https://b/1"),
    ]
    assert targets_dao.replace_all(all_scope(), server_conn, slug, items, now=_NOW) == 2
    assert _names(server_conn, slug) == ["A系统-一", "B系统-一"]
    # 整组写入也走同一条派生：system 显式落 system_of(name)
    assert (
        server_conn.execute(
            "SELECT system FROM http_target WHERE name = 'B系统-一'"
        ).fetchone()["system"]
        == "B系统"
    )

    # 整组替换：上一批没在 items 里的行全没了
    assert (
        targets_dao.replace_all(
            all_scope(), server_conn, slug, [NewTarget(name="C系统-一", url="https://c/1")], now=_NOW
        )
        == 1
    )
    assert _names(server_conn, slug) == ["C系统-一"]
    assert targets_dao.replace_all(all_scope(), server_conn, slug, [], now=_NOW) == 0
    assert targets_dao.count_for_project(all_scope(), server_conn, slug) == 0

    # merge_by_name：按 name 匹配；同名以传入项为准（更新）、本地独有保留
    local_a = _create(server_conn, slug, now=_NOW, name="A系统-一", url="https://local/a")
    local_b = _create(server_conn, slug, now=_NOW, name="B系统-一", url="https://local/b")
    added, updated, kept = targets_dao.merge_by_name(
        all_scope(),
        server_conn,
        slug,
        [
            NewTarget(name="B系统-一", url="https://incoming/b", timeout_seconds=9.0),
            NewTarget(name="C系统-一", url="https://incoming/c"),
            NewTarget(name="C系统-一", url="https://incoming/c2"),  # 包内重名：后者为准
        ],
        now=_LATER,
    )
    assert (added, updated, kept) == (1, 1, 1)
    rows = {row.name: row for row in targets_dao.list_for_project(all_scope(), server_conn, slug)}
    assert sorted(rows) == ["A系统-一", "B系统-一", "C系统-一"]
    # 更新：id / created_at 保持本地行，字段与 updated_at 用传入项
    assert rows["B系统-一"].id == local_b.id
    assert rows["B系统-一"].created_at == now_text(_NOW)
    assert rows["B系统-一"].updated_at == now_text(_LATER)
    assert (rows["B系统-一"].url, rows["B系统-一"].timeout_seconds) == ("https://incoming/b", 9.0)
    # 本地独有：原样保留（连 updated_at 都不动）
    assert rows["A系统-一"] == local_a
    # 新增的取包内最后一项（与 core.project_bundle._merge_by_name 同为"后者覆盖"）
    assert rows["C系统-一"].url == "https://incoming/c2"


def test_merge_by_name_counts_match_core_oracle(server_conn, server_project):
    """计数与"谁赢"逐条对齐 `core.project_bundle` 的私有预言机（Task 8 的等价性同源）。

    **顺序无法对齐**：DAO 一律 `ORDER BY system, name`，不保留 core 文件口径的
    "本地顺序 + 新增追加"（见本任务偏差记录）。
    """
    local = [
        NewTarget(name="A系统-一", url="https://local/a"),
        NewTarget(name="B系统-一", url="https://local/b"),
    ]
    incoming = [
        NewTarget(name="B系统-一", url="https://incoming/b"),
        NewTarget(name="C系统-一", url="https://incoming/c"),
    ]
    assert targets_dao.replace_all(all_scope(), server_conn, server_project.slug, local) == 2
    got = targets_dao.merge_by_name(all_scope(), server_conn, server_project.slug, incoming)
    assert got == project_bundle._merge_counts(local, incoming)

    oracle = {item.name: item for item in project_bundle._merge_by_name(local, incoming)}
    rows = {
        row.name: row
        for row in targets_dao.list_for_project(all_scope(), server_conn, server_project.slug)
    }
    assert set(rows) == set(oracle)
    assert rows["B系统-一"].url == oracle["B系统-一"].url  # 同名以传入项为准
    assert rows["A系统-一"].url == oracle["A系统-一"].url  # 本地独有保留


def test_replace_all_rejects_duplicate_names_atomically(server_conn, server_project):
    """包内同名 → 中文领域错误，且**一条都不写**（整组事务回滚）。"""
    slug = server_project.slug
    _create(server_conn, slug, name="旧系统-保留")
    with pytest.raises(targets_dao.DuplicateNameError) as excinfo:
        targets_dao.replace_all(
            all_scope(),
            server_conn,
            slug,
            [NewTarget(name="A系统-一", url="https://a/1"), NewTarget(name="A系统-一", url="https://a/2")],
        )
    assert str(excinfo.value) == "同名检查项已存在：A系统-一"
    # 回滚：DELETE 也没生效，旧行还在
    assert _names(server_conn, slug) == ["旧系统-保留"]


@pytest.mark.parametrize("op", ["create", "replace_all", "merge_by_name"])
def test_project_vanishing_mid_write_is_a_domain_error_not_raw_integrity_error(
    server_conn, server_project, monkeypatch, op
):
    """评审 Minor-3：项目行在"检查之后、写行之前"消失 → 中文领域错误，不是裸 `IntegrityError`。

    三个会 INSERT 的函数（`create` / `replace_all` / `merge_by_name`）的项目检查都已在
    **同一层事务**内；再加一层"外键失败 → `ProjectNotFoundError`"的翻译兜底——这样
    无论窗口怎么来的，页面拿到的都是既有的 404 处理器认得的 `PermissionError`。

    确定性制造窗口：`_require_project` 通过后立刻删掉项目行（`ON DELETE CASCADE` 顺手清掉
    检查项），随后的 INSERT 必然撞 `FOREIGN KEY constraint failed`。
    """
    slug = server_project.slug
    real_require_project = targets_dao._require_project

    def vanishing_project(conn, project_id):
        real_require_project(conn, project_id)
        conn.execute("DELETE FROM project WHERE slug = ?", (project_id,))

    monkeypatch.setattr(targets_dao, "_require_project", vanishing_project)

    call = {
        "create": lambda: _create(server_conn, slug, name="A系统-一"),
        "replace_all": lambda: targets_dao.replace_all(
            all_scope(), server_conn, slug, [NewTarget(name="A系统-一", url="https://a/1")]
        ),
        "merge_by_name": lambda: targets_dao.merge_by_name(
            all_scope(), server_conn, slug, [NewTarget(name="A系统-一", url="https://a/1")]
        ),
    }[op]

    with pytest.raises(targets_dao.ProjectNotFoundError) as excinfo:
        call()
    assert str(excinfo.value) == f"项目不存在：{slug}"
    # 不是没翻译过的 sqlite3.IntegrityError（评审判定：那种 500 在单 worker + 线程池下可达）
    assert not isinstance(excinfo.value, sqlite3.IntegrityError)


def test_replace_all_and_merge_by_name_open_exactly_one_transaction(
    server_conn, server_project, monkeypatch
):
    """整组写入必须是**一层**事务，不能写成"循环调 create"（否则导入走 N 层事务）。"""
    calls: list[int] = []
    real_transaction = targets_dao.db.transaction

    def counting_transaction(conn):
        calls.append(1)
        return real_transaction(conn)

    monkeypatch.setattr(targets_dao.db, "transaction", counting_transaction)

    items = [
        NewTarget(name="A系统-一", url="https://a/1"),
        NewTarget(name="B系统-一", url="https://b/1"),
    ]
    assert targets_dao.replace_all(all_scope(), server_conn, server_project.slug, items) == 2
    assert calls == [1]

    calls.clear()
    added, updated, kept = targets_dao.merge_by_name(
        all_scope(),
        server_conn,
        server_project.slug,
        [NewTarget(name="C系统-一", url="https://c/1")],
    )
    assert (added, updated, kept) == (1, 0, 2)
    assert calls == [1]
