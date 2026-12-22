# tests/test_server_dao_instances.py
"""数据库实例 DAO（`db_instance` 表）：密码落库即密文、AAD 绑行、留空不修改、显式清空。

**刻意不写 `pytest.importorskip("fastapi")`**：本模块只 import 标准库 + `iims_server.db`
（stdlib sqlite3）、`iims_server.secretstore`（纯标准库 + `core.secrets`）与 core 的纯
dataclass/函数，不 import fastapi/TestClient。按 S2 计划 §C 第 7 条，只测纯逻辑的模块在桌面端
``.venv`` 里应当**真跑**而不是跳过——"密文绑记录""留空不修改"这类最关键的口径正需要两端都检查。

时间戳一律用显式 ``now`` 求期望值（``now_text(_NOW)``），不写死 "+08:00"：口径由
``iims_server.models.now_text()`` 定义，测试跟着它走。
"""

from __future__ import annotations

import inspect
import sqlite3
from datetime import datetime

import pytest

from iims_server.core import db_models as core_db_models
from iims_server.core import models as core_models
from iims_server.core import project_bundle
from iims_server.core import projects as core_projects
from iims_server.core import secrets as core_secrets
from iims_server import secretstore
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import NewInstance, now_text

#: 建行时传的"当前时刻"（naive 由 now_text 按本地时区补齐）
_NOW = datetime(2026, 9, 16, 11, 30, 0)
#: 改行时传的"当前时刻"（与 _NOW 不同，才能看出 updated_at 真的刷新了）
_LATER = datetime(2026, 9, 16, 12, 0, 0)
#: scope 越权用例用的占位密钥（等长 32 字节；越权在 `scope.require()` 就抛，走不到加密）
_ZERO_KEY = b"\x00" * 32
#: 一条字段齐全的默认输入（`create` 的关键字参数**全是必填**，按计划给的接口形状）
_FIELDS = {
    "name": "订单系统-主库",
    "kind": "mysql",
    "host": "10.0.0.1",
    "port": 3306,
    "username": "inspect",
    "password": "s3cret-明文",
    "database": "orders",
    "timeout_seconds": 5.0,
    "enabled": True,
    "note": "",
}


@pytest.fixture
def key() -> bytes:
    """AES-256-GCM 主密钥（32 字节），与 `tests/test_server_secretstore.py` 同源。"""
    return core_secrets.generate_key()


def _create(conn, project_id, key, *, now=None, **overrides):
    return instances_dao.create(
        all_scope(), conn, project_id, master_key=key, now=now, **{**_FIELDS, **overrides}
    )


def _second_project(conn, name="另一个项目"):
    return projects_dao.create(all_scope(), conn, name=name)


def _names(conn, project_id):
    return [row.name for row in instances_dao.list_for_project(all_scope(), conn, project_id)]


def _row_snapshot(conn, instance_id):
    """整行的字典（逐字段比对用，**含密文列**）。

    刻意**不**用 `DbInstance` 读模型：读模型会把列差异抹平（`system or ""`、`bool(...)`），
    而"越权写有没有真的落库"必须看**列**——密码列尤其不能漏。
    """
    row = conn.execute(
        "SELECT id, project_id, name, system, kind, host, port, username, password_enc,"
        " database, timeout_seconds, enabled, note, created_at, updated_at"
        " FROM db_instance WHERE id = ?",
        (instance_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _decrypt(instance, key, project_id):
    """用**行自己的 id** 解它的密文（AAD = record_aad(row.id, slug)）。"""
    return secretstore.decrypt_secret(
        instance.password_enc, key, record_id=instance.id, project_id=project_id
    )


# ---------- 密码三条语义 ----------

def test_create_encrypts_password_and_never_stores_plaintext(server_conn, server_project, key):
    """库里 ≠ 明文、以 `v1.` 开头、能用 `secretstore` 按**行 id** 解回原文。"""
    slug = server_project.slug
    created = _create(server_conn, slug, key)

    raw = server_conn.execute(
        "SELECT password_enc FROM db_instance WHERE id = ?", (created.id,)
    ).fetchone()
    assert raw["password_enc"] == created.password_enc
    assert raw["password_enc"] != "s3cret-明文"
    assert raw["password_enc"].startswith("v1.")
    # 明文绝不落库：整张表的每一列都扫一遍，任何一个单元格里都不许出现它
    table = server_conn.execute("SELECT * FROM db_instance").fetchall()
    assert not any("s3cret-明文" in str(value) for row in table for value in tuple(row))
    # 读模型也不带明文
    assert "s3cret-明文" not in created.password_enc
    assert "s3cret-明文" not in repr(created)
    # AAD 绑定到"行 id + 项目 slug"，用行 id 能解回原文
    assert _decrypt(created, key, slug) == "s3cret-明文"

    # 空串 = 没有这个秘密：列也是空串（Task 4 的约定）
    blank = _create(server_conn, slug, key, name="订单系统-备用", password="")
    assert blank.password_enc == ""
    assert _row_snapshot(server_conn, blank.id)["password_enc"] == ""


def test_update_with_none_keeps_ciphertext_byte_identical(server_conn, server_project, key):
    """**留空不修改的判据**：`password=None` → 该列**不进 SET**，密文逐字节不变。"""
    slug = server_project.slug
    created = _create(server_conn, slug, key, password="原密码")
    before = _row_snapshot(server_conn, created.id)

    updated = instances_dao.update(
        all_scope(),
        server_conn,
        slug,
        created.id,
        master_key=key,
        now=_LATER,
        **{**_FIELDS, "name": created.name, "password": None, "host": "10.0.0.9"},
    )
    assert updated.password_enc == before["password_enc"]
    assert _row_snapshot(server_conn, created.id)["password_enc"] == before["password_enc"]
    # 同一行的**其他**字段确实改了（不是整条 UPDATE 没跑）
    assert updated.host == "10.0.0.9"
    assert updated.updated_at == now_text(_LATER) != updated.created_at
    # 密文仍能解回原密码（没有被别的值覆盖）
    assert _decrypt(updated, key, slug) == "原密码"


def test_update_with_empty_string_clears_password(server_conn, server_project, key):
    """`password=""` → **显式清空**（列置 `""`），与 `None` 的"不修改"是两回事。"""
    slug = server_project.slug
    created = _create(server_conn, slug, key, password="原密码")
    assert created.password_enc.startswith("v1.")

    updated = instances_dao.update(
        all_scope(),
        server_conn,
        slug,
        created.id,
        master_key=key,
        now=_LATER,
        **{**_FIELDS, "name": created.name, "password": ""},
    )
    assert updated.password_enc == ""
    assert _row_snapshot(server_conn, created.id)["password_enc"] == ""
    assert secretstore.decrypt_or_reason(
        updated.password_enc, key, record_id=created.id, project_id=slug
    ) == (False, secretstore.NOT_SET)


def test_ciphertext_is_bound_to_its_row(server_conn, server_project, key):
    """AAD 绑行：把 A 的密文手工搬到 B 行 → 用 B 的 id 解密**必须失败**。

    这条把"AAD 绑定"从 `secretstore` 的单元级提升到**真实行级**：跨行搬运（备份恢复错位、
    手改库、join 写错）在解密时立刻暴露，而不是先悄悄解出别人的密码。
    """
    slug = server_project.slug
    a = _create(server_conn, slug, key, name="A系统-主库", password="A的秘密")
    b = _create(server_conn, slug, key, name="B系统-主库", password="B的秘密")

    assert _decrypt(b, key, slug) == "B的秘密"
    server_conn.execute(
        "UPDATE db_instance SET password_enc = ? WHERE id = ?", (a.password_enc, b.id)
    )
    moved = instances_dao.get(all_scope(), server_conn, slug, b.id)
    with pytest.raises(core_secrets.DecryptError):
        _decrypt(moved, key, slug)
    # 反证：这段密文确实属于 A 行（换成 A 的 id 就解得开），不是"密文本身坏了"
    assert secretstore.decrypt_secret(
        moved.password_enc, key, record_id=a.id, project_id=slug
    ) == "A的秘密"

    # **update 重新加密必须用既有行 id**：用新 uuid 加密的话这里解不开
    updated = instances_dao.update(
        all_scope(),
        server_conn,
        slug,
        a.id,
        master_key=key,
        now=_LATER,
        **{**_FIELDS, "name": a.name, "password": "A的新秘密"},
    )
    assert updated.id == a.id
    assert _decrypt(updated, key, slug) == "A的新秘密"


# ---------- 校验与派生 ----------

@pytest.mark.parametrize(
    "field, value, expected_text",
    [
        ("name", "", "名称不能为空"),
        ("kind", "postgres", "类型必须是 MySQL、Redis 或 Doris"),
        ("host", "   ", "主机不能为空"),
        ("port", 70000, "端口必须是 1~65535 的整数"),
        ("port", 0, "端口必须是 1~65535 的整数"),
        ("timeout_seconds", 0, "超时时间必须大于 0 秒"),
    ],
)
def test_kind_and_port_validation_reuses_core_rules(
    server_conn, server_project, key, field, value, expected_text
):
    """中文 `ValidationError`，文案**逐字**等于 `core.db_models.validate_instance` 的结果。

    `validate_instance` 返回**单条**消息（不是 list，与 `validate_target` 不同），
    所以这里不做 `；` 拼接——DAO 只是把它原样翻成领域异常。
    """
    with pytest.raises(instances_dao.ValidationError) as excinfo:
        _create(server_conn, server_project.slug, key, **{field: value})

    fields = {**_FIELDS, field: value}
    probe = core_db_models.DbInstance(
        name=fields["name"],
        kind=fields["kind"],
        host=fields["host"],
        port=fields["port"],
        username="",
        password="占位",
        database="",
        timeout_seconds=fields["timeout_seconds"],
    )
    assert str(excinfo.value) == core_db_models.validate_instance(probe, existing=None)
    assert expected_text in str(excinfo.value)
    # 校验失败不落任何行
    assert instances_dao.count_for_project(all_scope(), server_conn, server_project.slug) == 0


@pytest.mark.parametrize(
    "kind, expected_port",
    [("mysql", 3306), ("redis", 6379), ("doris", 9030)],
)
def test_default_port_by_kind(server_conn, server_project, key, kind, expected_port):
    """`port=None` → 按 `core.config.DB_DEFAULT_PORTS[kind]` 取（不是写死 3306）。"""
    from iims_server.core.config import DB_DEFAULT_PORTS

    created = _create(
        server_conn, server_project.slug, key, name="门户系统-一", kind=kind, port=None
    )
    assert created.port == expected_port == DB_DEFAULT_PORTS[kind]
    assert _row_snapshot(server_conn, created.id)["port"] == expected_port

    # 显式端口不被覆盖
    explicit = _create(
        server_conn, server_project.slug, key, name="门户系统-二", kind=kind, port=15432
    )
    assert explicit.port == 15432


def test_create_roundtrip_and_database_is_text(server_conn, server_project, key):
    """逐字段往返；`database` 必须是 **TEXT**（Redis 把它当 db index 字符串解析）。"""
    slug = server_project.slug
    created = _create(
        server_conn,
        slug,
        key,
        name="缓存系统-主库",
        kind="redis",
        host="10.1.1.1",
        port=6379,
        username="",
        password="",
        database="3",  # 不是 3，是 "3"
        timeout_seconds=2.5,
        enabled=False,
        note="只读账号",
    )
    assert (
        created.name,
        created.system,
        created.kind,
        created.host,
        created.port,
        created.username,
        created.password_enc,
        created.database,
        created.timeout_seconds,
        created.enabled,
        created.note,
    ) == ("缓存系统-主库", "缓存系统", "redis", "10.1.1.1", 6379, "", "", "3", 2.5, False, "只读账号")
    # 列类型是 TEXT（`SELECT typeof(...)` 是 SQLite 的权威口径）
    assert server_conn.execute(
        "SELECT typeof(database) AS t FROM db_instance WHERE id = ?", (created.id,)
    ).fetchone()["t"] == "text"
    assert instances_dao.get(all_scope(), server_conn, slug, created.id) == created


# ---------- 重名与领域错误 ----------

def test_duplicate_name_in_same_project_rejected_but_other_project_ok(server_conn, server_project, key):
    slug = server_project.slug
    other = _second_project(server_conn)
    _create(server_conn, slug, key)

    with pytest.raises(instances_dao.DuplicateNameError) as excinfo:
        _create(server_conn, slug, key, host="10.0.0.2")
    assert str(excinfo.value) == "同名数据库巡检已存在：订单系统-主库"

    # 另一个项目里同名允许：UNIQUE 是 (project_id, name)，不是全局唯一
    elsewhere = _create(server_conn, other.slug, key)
    assert elsewhere.project_id == other.slug
    assert instances_dao.count_for_project(all_scope(), server_conn, slug) == 1

    # update 改名撞上已有名字：同样翻成领域错误，而不是裸的 IntegrityError
    second = _create(server_conn, slug, key, name="订单系统-从库")
    with pytest.raises(instances_dao.DuplicateNameError) as excinfo:
        instances_dao.update(
            all_scope(), server_conn, slug, second.id, master_key=key, **_FIELDS
        )
    assert str(excinfo.value) == "同名数据库巡检已存在：订单系统-主库"
    assert instances_dao.get(all_scope(), server_conn, slug, second.id).name == "订单系统-从库"


def test_integrity_error_is_not_misattributed_to_duplicate_name(server_conn, server_project, key):
    """`IntegrityError` **只在 `UNIQUE` 违约时**才翻成"同名数据库巡检已存在"（Task 6 F3）。

    `note=None` 在类型契约外（`NewInstance.note: str`），撞的是 `note TEXT NOT NULL`；
    无差别归因会把它报成"同名"，既撒谎又把真 bug 藏起来。行为：原样抛 `sqlite3.IntegrityError`。
    """
    slug = server_project.slug
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        _create(server_conn, slug, key, name="A系统-一", note=None)
    assert not isinstance(excinfo.value, instances_dao.DuplicateNameError)
    assert "NOT NULL" in str(excinfo.value) and "note" in str(excinfo.value)

    created = _create(server_conn, slug, key, name="A系统-一")
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        instances_dao.update(
            all_scope(),
            server_conn,
            slug,
            created.id,
            master_key=key,
            **{**_FIELDS, "name": "A系统-一", "note": None},
        )
    assert not isinstance(excinfo.value, instances_dao.DuplicateNameError)
    assert "NOT NULL" in str(excinfo.value)
    # 事务回滚：失败的那次 update 没留下半截改动
    assert instances_dao.get(all_scope(), server_conn, slug, created.id) == created

    # 对照：真重名**仍然**是中文领域错误（收窄归因不等于把翻译删掉）
    with pytest.raises(instances_dao.DuplicateNameError) as dup:
        _create(server_conn, slug, key, name="A系统-一")
    assert str(dup.value) == "同名数据库巡检已存在：A系统-一"


# ---------- CRUD 与批量 ----------

def test_crud_and_batch_operations(server_conn, server_project, key):
    slug = server_project.slug
    b = _create(server_conn, slug, key, name="B系统-二", now=datetime(2020, 1, 1))
    a2 = _create(server_conn, slug, key, name="A系统-二", now=datetime(2020, 1, 1))
    a1 = _create(server_conn, slug, key, name="A系统-一", now=datetime(2020, 1, 1))

    # ORDER BY system, name：先按派生出的 system 分组，组内按 name
    assert _names(server_conn, slug) == ["A系统-一", "A系统-二", "B系统-二"]
    assert instances_dao.count_for_project(all_scope(), server_conn, slug) == 3
    assert instances_dao.get(all_scope(), server_conn, slug, a1.id) == a1
    assert instances_dao.get(all_scope(), server_conn, slug, "不存在的-id") is None

    updated = instances_dao.update(
        all_scope(),
        server_conn,
        slug,
        b.id,
        name="B系统-二改",
        kind="doris",
        host="10.0.0.7",
        port=9030,
        username="reader",
        password=None,
        database="audit",
        timeout_seconds=9.0,
        enabled=False,
        note="改过",
        master_key=key,
        now=_LATER,
    )
    assert (updated.name, updated.system, updated.kind, updated.host, updated.port) == (
        "B系统-二改",
        "B系统",
        "doris",
        "10.0.0.7",
        9030,
    )
    assert (updated.username, updated.database, updated.timeout_seconds, updated.enabled) == (
        "reader",
        "audit",
        9.0,
        False,
    )
    assert updated.updated_at == now_text(_LATER) != updated.created_at

    # 编辑不存在的 id：给领域错误（PermissionError → 路由统一 404），不是静默成功
    with pytest.raises(instances_dao.InstanceNotFoundError):
        instances_dao.update(all_scope(), server_conn, slug, "不存在的-id", master_key=key, **_FIELDS)

    # 批量启停：只算真正命中的 id；空 id 列表是 0（SQL 的 `IN ()` 是语法错误，必须短路）
    assert instances_dao.set_enabled_many(all_scope(), server_conn, slug, [a1.id, a2.id], False) == 2
    assert instances_dao.set_enabled_many(all_scope(), server_conn, slug, [a1.id, "不存在"], True) == 1
    assert instances_dao.set_enabled_many(all_scope(), server_conn, slug, [], False) == 0
    assert instances_dao.get(all_scope(), server_conn, slug, a1.id).enabled is True
    assert instances_dao.get(all_scope(), server_conn, slug, a2.id).enabled is False
    # 批量启停也显式刷 updated_at（DDL 没有 DB 默认值）
    assert instances_dao.get(all_scope(), server_conn, slug, a1.id).updated_at != now_text(
        datetime(2020, 1, 1)
    )

    # 批量删除返回删除数；已删的不再计数
    assert instances_dao.delete_many(all_scope(), server_conn, slug, [a1.id, a2.id]) == 2
    assert instances_dao.delete_many(all_scope(), server_conn, slug, [a1.id]) == 0
    assert instances_dao.delete_many(all_scope(), server_conn, slug, []) == 0

    assert instances_dao.delete(all_scope(), server_conn, slug, b.id) is True
    assert instances_dao.delete(all_scope(), server_conn, slug, b.id) is False
    assert instances_dao.count_for_project(all_scope(), server_conn, slug) == 0


def test_update_row_deleted_mid_transaction_is_a_domain_error_not_type_error(
    server_conn, server_project, key, monkeypatch
):
    """`update` 的取行在**事务内**并在 UPDATE 后复查：并发删除窗口不能退化成 `TypeError`。

    确定性制造窗口：monkeypatch `_update_row`，在真正写行**之前**删掉该行。修复前必然
    走到 `DbInstance.from_row(None)` 的 `TypeError`（500）；现在必须是 `InstanceNotFoundError`
    （继承 `PermissionError` → 路由 404）。
    """
    slug = server_project.slug
    created = _create(server_conn, slug, key, now=_NOW)
    real_update_row = instances_dao._update_row

    def vanishing_update_row(conn, project_id, instance_id, item, password_enc, ts):
        conn.execute("DELETE FROM db_instance WHERE id = ?", (instance_id,))
        real_update_row(conn, project_id, instance_id, item, password_enc, ts)

    monkeypatch.setattr(instances_dao, "_update_row", vanishing_update_row)

    with pytest.raises(instances_dao.InstanceNotFoundError) as excinfo:
        instances_dao.update(
            all_scope(), server_conn, slug, created.id, master_key=key, **_FIELDS
        )
    assert not isinstance(excinfo.value, TypeError)
    assert str(excinfo.value) == f"数据库巡检不存在：{created.id}"
    # 领域错误是在事务内抛的 → 连 monkeypatch 插进去的删除也被回滚，不会留下半截状态
    assert instances_dao.get(all_scope(), server_conn, slug, created.id) == created


# ---------- 防线 1：scope 第一位 + 每个函数都拒绝越权 ----------

#: 每个带 scope 的函数各一条调用（参数尽量合法，确保拒绝来自 scope 而不是别的早退分支）
_SCOPED_CALLS = {
    "list_for_project": lambda scope, conn, slug: instances_dao.list_for_project(scope, conn, slug),
    "get": lambda scope, conn, slug: instances_dao.get(scope, conn, slug, "i-1"),
    "count_for_project": lambda scope, conn, slug: instances_dao.count_for_project(scope, conn, slug),
    "create": lambda scope, conn, slug: instances_dao.create(
        scope, conn, slug, master_key=_ZERO_KEY, **_FIELDS
    ),
    "update": lambda scope, conn, slug: instances_dao.update(
        scope, conn, slug, "i-1", master_key=_ZERO_KEY, **_FIELDS
    ),
    "delete": lambda scope, conn, slug: instances_dao.delete(scope, conn, slug, "i-1"),
    "set_enabled_many": lambda scope, conn, slug: instances_dao.set_enabled_many(
        scope, conn, slug, ["i-1"], False
    ),
    "delete_many": lambda scope, conn, slug: instances_dao.delete_many(scope, conn, slug, ["i-1"]),
    "replace_all": lambda scope, conn, slug: instances_dao.replace_all(
        scope, conn, slug, [], master_key=_ZERO_KEY
    ),
    "merge_by_name": lambda scope, conn, slug: instances_dao.merge_by_name(
        scope, conn, slug, [], master_key=_ZERO_KEY
    ),
}


def _scoped_function_names():
    return {
        name
        for name, func in vars(instances_dao).items()
        if inspect.isfunction(func)
        and getattr(func, "__module__", "") == instances_dao.__name__
        and any(param.name == "scope" for param in inspect.signature(func).parameters.values())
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


# ---------- 授权项目之间的 IDOR（Task 6 评审 F1，Critical 教训） ----------

def test_cross_project_instance_id_cannot_be_read_or_written(server_conn, server_project, key):
    """对项目 B 有权的调用者，拿 A 的 `instance_id` 什么也读不到、什么也改不掉。

    这条用例是 Task 6 评审实测反例的堵漏：`db_instance.id` 是**全局** `PRIMARY KEY`，
    所以只要 `get`/`update`/`delete`/两个批量函数里任何一处忘了按 `project_id` 过滤，
    "对 B 有权"的调用者就能用 A 的 id 读到/改掉 A 的行，而 scope 那层防线**照样全绿**。

    断言分两层，缺一不可：
    ① 每个按 id 取数的公开函数都拒绝（`get` → None，其余 → 领域错误 / 0 / False）；
    ② A、B 两行**逐字段**（含 `password_enc`）与调用前完全一致——"行还在"不算数。

    越权载荷里带 `password="越权口令"`：真落库时密文列必然变，"逐字段"至少两处看得见。
    """
    a = server_project
    b = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    a_row = _create(server_conn, a.slug, key, name="A系统-一", now=_NOW)
    b_row = _create(server_conn, b.slug, key, name="B系统-一", host="10.9.9.9", now=_NOW)

    before_a = _row_snapshot(server_conn, a_row.id)
    before_b = _row_snapshot(server_conn, b_row.id)
    assert before_a is not None and before_b is not None
    assert before_a["project_id"] == a.slug and before_b["project_id"] == b.slug

    evil = {
        **_FIELDS,
        "name": "越权改名",
        "host": "evil.example.com",
        "note": "越权备注",
        "password": "越权口令",
    }

    for scope, project_id, instance_id in (
        (for_projects([b.slug]), b.slug, a_row.id),  # 对 B 有权、对 A 无权
        (for_projects([a.slug]), a.slug, b_row.id),  # 反向：对 A 有权、对 B 无权
    ):
        assert instances_dao.get(scope, server_conn, project_id, instance_id) is None
        with pytest.raises(instances_dao.InstanceNotFoundError):
            instances_dao.update(
                scope, server_conn, project_id, instance_id, master_key=key, **evil
            )
        assert instances_dao.delete(scope, server_conn, project_id, instance_id) is False
        assert (
            instances_dao.set_enabled_many(scope, server_conn, project_id, [instance_id], False) == 0
        )
        assert instances_dao.delete_many(scope, server_conn, project_id, [instance_id]) == 0

    assert _row_snapshot(server_conn, a_row.id) == before_a
    assert _row_snapshot(server_conn, b_row.id) == before_b

    # 纵深防御（**白盒**）：`id` 是全局 `PRIMARY KEY`，跨项目同 id 在生产里不可能出现，
    # 所以"从 `_update_row` 的 WHERE 里删掉 project_id"只能直接打这条语句才观察得到。
    instances_dao._update_row(
        server_conn,
        b.slug,
        a_row.id,
        NewInstance(name="白盒越权", kind="mysql", host="evil.example.com", port=3306),
        None,  # password_enc=None = 不动密码列
        now_text(_LATER),
    )
    assert _row_snapshot(server_conn, a_row.id) == before_a


# ---------- id / 时间戳 / slug 的守卫 ----------

def test_update_does_not_change_id_or_created_at(server_conn, server_project, key):
    slug = server_project.slug
    created = _create(server_conn, slug, key, now=_NOW, name="旧系统-一")
    updated = instances_dao.update(
        all_scope(),
        server_conn,
        slug,
        created.id,
        name="新系统-一",
        kind="redis",
        host="10.2.2.2",
        port=6380,
        username="u",
        password=None,
        database="1",
        timeout_seconds=7.0,
        enabled=False,
        note="改",
        master_key=key,
        now=_LATER,
    )
    assert updated.id == created.id
    assert updated.created_at == created.created_at == now_text(_NOW)
    assert updated.updated_at == now_text(_LATER) != updated.created_at
    assert (updated.name, updated.system, updated.kind, updated.port) == (
        "新系统-一",
        "新系统",
        "redis",
        6380,
    )
    row = server_conn.execute(
        "SELECT created_at, updated_at FROM db_instance WHERE id = ?", (created.id,)
    ).fetchone()
    assert (row["created_at"], row["updated_at"]) == (now_text(_NOW), now_text(_LATER))


def test_system_and_project_id_follow_task1_constraints(server_conn, server_project, key):
    """`system` 永远显式写 `system_of(name)`；`project_id` 存 **slug**（FK）而不是 uuid。"""
    slug = server_project.slug
    grouped = _create(server_conn, slug, key, name="门户系统-主库")
    lonely = _create(server_conn, slug, key, name="孤单名字")

    assert grouped.system == core_models.system_of("门户系统-主库") == "门户系统"
    assert lonely.system == core_models.system_of("孤单名字") == "未分组"
    # 不只是读模型：**列里**落的也必须是 system_of 的值（`''` 是它永远产生不了的值）
    rows = server_conn.execute(
        "SELECT name, system FROM db_instance WHERE project_id = ?", (slug,)
    ).fetchall()
    assert {row["name"]: row["system"] for row in rows} == {
        "门户系统-主库": "门户系统",
        "孤单名字": "未分组",
    }

    # project_id 是 slug：能进列的必须是 is_safe_slug() 能过的值
    assert core_projects.is_safe_slug(slug)
    assert grouped.project_id == slug
    assert server_project.project_id != slug
    assert grouped.project_id != server_project.project_id

    # ① 直接把 uuid 塞进列 → 被**外键**拒（证明列指向 project(slug)）
    with pytest.raises(sqlite3.IntegrityError) as excinfo:
        server_conn.execute(
            "INSERT INTO db_instance"
            "(id, project_id, name, system, kind, host, port, username, password_enc,"
            " database, timeout_seconds, enabled, note, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "raw-uuid-row",
                server_project.project_id,
                "门户系统-首页",
                "门户系统",
                "mysql",
                "10.0.0.1",
                3306,
                "",
                "",
                "",
                5.0,
                1,
                "",
                "2026-09-16T10:00:00+08:00",
                "2026-09-16T10:00:00+08:00",
            ),
        )
    assert "FOREIGN KEY" in str(excinfo.value)

    # ② 走 DAO 也一样进不去，而且给的是中文领域错误（不是裸的 FK 报错）
    with pytest.raises(PermissionError) as daoinfo:
        _create(server_conn, server_project.project_id, key, name="另一个系统-一")
    assert str(daoinfo.value) == f"项目不存在：{server_project.project_id}"
    assert instances_dao.count_for_project(all_scope(), server_conn, slug) == 2


# ---------- 读函数不给明文 ----------

def test_list_never_returns_decrypted_password(server_conn, server_project, key):
    """读函数只给 `password_enc`：**没有任何"顺手解密"的读接口**。

    否则将来有人在列表页解密 → 明文进模板/日志。密文只能在 S3 执行器拿到假连接的那一刻解。
    """
    slug = server_project.slug
    created = _create(server_conn, slug, key, password="绝不能明文外泄")

    listed = instances_dao.list_for_project(all_scope(), server_conn, slug)[0]
    fetched = instances_dao.get(all_scope(), server_conn, slug, created.id)
    assert listed.password_enc == fetched.password_enc == created.password_enc
    assert listed.password_enc.startswith("v1.")
    assert "绝不能明文外泄" not in listed.password_enc
    assert "绝不能明文外泄" not in repr(listed)
    assert "绝不能明文外泄" not in repr(fetched)

    # 公开函数里不允许出现任何"解密 / 取明文"的名字
    public = {
        name
        for name, func in vars(instances_dao).items()
        if inspect.isfunction(func)
        and getattr(func, "__module__", "") == instances_dao.__name__
        and not name.startswith("_")
    }
    assert not [name for name in public if "decrypt" in name or "plain" in name]
    # 读函数也没有第二个"要不要解密"的开关参数
    for name in ("list_for_project", "get"):
        params = inspect.signature(getattr(instances_dao, name)).parameters
        assert not [p for p in params if "decrypt" in p or "plain" in p]


# ---------- 导入用的整组写入 ----------

def _item(name, *, kind="mysql", host="10.0.0.1", port=3306, password="", **rest):
    return NewInstance(name=name, kind=kind, host=host, port=port, password=password, **rest)


def test_replace_all_and_merge_by_name_counts(server_conn, server_project, key):
    slug = server_project.slug

    items = [
        _item("A系统-一", password="甲口令"),
        _item("B系统-一", kind="redis", host="10.0.0.2", port=6379, password="乙口令"),
    ]
    assert instances_dao.replace_all(all_scope(), server_conn, slug, items, master_key=key, now=_NOW) == 2
    assert _names(server_conn, slug) == ["A系统-一", "B系统-一"]
    # 整组写入也走同一条派生：system 显式落 system_of(name)
    assert (
        server_conn.execute(
            "SELECT system FROM db_instance WHERE name = 'B系统-一'"
        ).fetchone()["system"]
        == "B系统"
    )
    # 整组写入的密码同样各自绑到**自己的行 id**
    stored = {row.name: row for row in instances_dao.list_for_project(all_scope(), server_conn, slug)}
    assert _decrypt(stored["A系统-一"], key, slug) == "甲口令"
    assert _decrypt(stored["B系统-一"], key, slug) == "乙口令"

    # 整组替换：上一批没在 items 里的行全没了
    assert (
        instances_dao.replace_all(
            all_scope(), server_conn, slug, [_item("C系统-一")], master_key=key, now=_NOW
        )
        == 1
    )
    assert _names(server_conn, slug) == ["C系统-一"]
    assert instances_dao.replace_all(all_scope(), server_conn, slug, [], master_key=key, now=_NOW) == 0
    assert instances_dao.count_for_project(all_scope(), server_conn, slug) == 0

    # merge_by_name：按 name 匹配；同名以传入项为准（更新）、本地独有保留
    local_a = _create(server_conn, slug, key, now=_NOW, name="A系统-一", password="本地甲")
    local_b = _create(server_conn, slug, key, now=_NOW, name="B系统-一", password="本地乙")
    added, updated, kept = instances_dao.merge_by_name(
        all_scope(),
        server_conn,
        slug,
        [
            _item("B系统-一", host="10.0.0.9", password="包内乙"),
            _item("C系统-一", password="包内丙"),
            _item("C系统-一", host="10.0.0.10", password="包内丙2"),  # 包内重名：后者为准
        ],
        master_key=key,
        now=_LATER,
    )
    assert (added, updated, kept) == (1, 1, 1)
    rows = {row.name: row for row in instances_dao.list_for_project(all_scope(), server_conn, slug)}
    assert sorted(rows) == ["A系统-一", "B系统-一", "C系统-一"]
    # 更新：id / created_at 保持本地行，字段与 updated_at 用传入项
    assert rows["B系统-一"].id == local_b.id
    assert rows["B系统-一"].created_at == now_text(_NOW)
    assert rows["B系统-一"].updated_at == now_text(_LATER)
    assert rows["B系统-一"].host == "10.0.0.9"
    # **密码用既有行 id 重新加密**（新 uuid 会让这行再也解不开）
    assert _decrypt(rows["B系统-一"], key, slug) == "包内乙"
    # 本地独有：原样保留（连 updated_at 与密文都不动）
    assert rows["A系统-一"] == local_a
    assert _decrypt(rows["A系统-一"], key, slug) == "本地甲"
    # 新增的取包内最后一项（与 core.project_bundle._merge_by_name 同为"后者覆盖"）
    assert rows["C系统-一"].host == "10.0.0.10"
    assert _decrypt(rows["C系统-一"], key, slug) == "包内丙2"


def test_merge_by_name_counts_match_core_oracle(server_conn, server_project, key):
    """计数与"谁赢"逐条对齐 `core.project_bundle` 的私有预言机（Task 8 的等价性同源）。

    **顺序无法对齐**：DAO 一律 `ORDER BY system, name`，不保留 core 文件口径的
    "本地顺序 + 新增追加"（见本任务偏差记录）。
    """
    local = [_item("A系统-一", password="本地甲"), _item("B系统-一", password="本地乙")]
    incoming = [_item("B系统-一", host="10.0.0.9", password="包内乙"), _item("C系统-一", password="包内丙")]
    assert instances_dao.replace_all(
        all_scope(), server_conn, server_project.slug, local, master_key=key
    ) == 2
    got = instances_dao.merge_by_name(
        all_scope(), server_conn, server_project.slug, incoming, master_key=key
    )
    assert got == project_bundle._merge_counts(local, incoming)

    oracle = {item.name: item for item in project_bundle._merge_by_name(local, incoming)}
    rows = {
        row.name: row
        for row in instances_dao.list_for_project(all_scope(), server_conn, server_project.slug)
    }
    assert set(rows) == set(oracle)
    assert rows["B系统-一"].host == oracle["B系统-一"].host  # 同名以传入项为准
    assert rows["A系统-一"].host == oracle["A系统-一"].host  # 本地独有保留
    assert _decrypt(rows["B系统-一"], key, server_project.slug) == "包内乙"
    assert _decrypt(rows["A系统-一"], key, server_project.slug) == "本地甲"


def test_replace_all_rejects_duplicate_names_atomically(server_conn, server_project, key):
    """包内同名 → 中文领域错误，且**一条都不写**（整组事务回滚）。"""
    slug = server_project.slug
    _create(server_conn, slug, key, name="旧系统-保留")
    with pytest.raises(instances_dao.DuplicateNameError) as excinfo:
        instances_dao.replace_all(
            all_scope(),
            server_conn,
            slug,
            [_item("A系统-一"), _item("A系统-一", host="10.0.0.2")],
            master_key=key,
        )
    assert str(excinfo.value) == "同名数据库巡检已存在：A系统-一"
    # 回滚：DELETE 也没生效，旧行还在
    assert _names(server_conn, slug) == ["旧系统-保留"]


@pytest.mark.parametrize("op", ["create", "replace_all", "merge_by_name"])
def test_project_vanishing_mid_write_is_a_domain_error_not_raw_integrity_error(
    server_conn, server_project, key, monkeypatch, op
):
    """项目行在"检查之后、写行之前"消失 → 中文领域错误，不是裸 `IntegrityError`。

    三个会 INSERT 的函数（`create` / `replace_all` / `merge_by_name`）的项目检查都已在
    **同一层事务**内；再加一层"外键失败 → `ProjectNotFoundError`"的翻译兜底——这样无论
    窗口怎么来的，页面拿到的都是既有的 404 处理器认得的 `PermissionError`。
    """
    slug = server_project.slug
    real_require_project = instances_dao._require_project

    def vanishing_project(conn, project_id):
        real_require_project(conn, project_id)
        conn.execute("DELETE FROM project WHERE slug = ?", (project_id,))

    monkeypatch.setattr(instances_dao, "_require_project", vanishing_project)

    call = {
        "create": lambda: _create(server_conn, slug, key, name="A系统-一"),
        "replace_all": lambda: instances_dao.replace_all(
            all_scope(), server_conn, slug, [_item("A系统-一")], master_key=key
        ),
        "merge_by_name": lambda: instances_dao.merge_by_name(
            all_scope(), server_conn, slug, [_item("A系统-一")], master_key=key
        ),
    }[op]

    with pytest.raises(instances_dao.ProjectNotFoundError) as excinfo:
        call()
    assert str(excinfo.value) == f"项目不存在：{slug}"
    assert not isinstance(excinfo.value, sqlite3.IntegrityError)


def test_replace_all_and_merge_by_name_open_exactly_one_transaction(
    server_conn, server_project, key, monkeypatch
):
    """整组写入必须是**一层**事务，不能写成"循环调 create"（否则导入走 N 层事务）。"""
    calls: list[int] = []
    real_transaction = instances_dao.db.transaction

    def counting_transaction(conn):
        calls.append(1)
        return real_transaction(conn)

    monkeypatch.setattr(instances_dao.db, "transaction", counting_transaction)

    items = [_item("A系统-一"), _item("B系统-一")]
    assert (
        instances_dao.replace_all(all_scope(), server_conn, server_project.slug, items, master_key=key)
        == 2
    )
    assert calls == [1]

    calls.clear()
    added, updated, kept = instances_dao.merge_by_name(
        all_scope(), server_conn, server_project.slug, [_item("C系统-一")], master_key=key
    )
    assert (added, updated, kept) == (1, 0, 2)
    assert calls == [1]


def test_project_check_and_local_select_run_inside_their_transaction(
    server_conn, server_project, key, monkeypatch
):
    """项目检查与本地行 SELECT 都必须在**同一层事务内**（Task 6 评审 F4）。

    判据用 ``sqlite3.Connection.in_transaction``：`db.transaction` 一进来就
    `BEGIN IMMEDIATE`，所以"检查发生在事务内"就等价于那一刻 `in_transaction is True`。
    这是"把检查/取行搬到事务外"这一变异的**确定性探针**——`FOREIGN KEY` 翻译兜底会让
    "并发删项目"的观测量变得不可区分（都得到 `ProjectNotFoundError`），而事务归属不会。
    """
    slug = server_project.slug
    marks: list[tuple[str, bool]] = []
    real_require = instances_dao._require_project
    real_rows = instances_dao._rows_for_project

    def recording_require(conn, project_id):
        marks.append(("project_check", conn.in_transaction))
        return real_require(conn, project_id)

    def recording_rows(conn, project_id):
        marks.append(("local_select", conn.in_transaction))
        return real_rows(conn, project_id)

    monkeypatch.setattr(instances_dao, "_require_project", recording_require)
    monkeypatch.setattr(instances_dao, "_rows_for_project", recording_rows)

    instances_dao.replace_all(all_scope(), server_conn, slug, [_item("A系统-一")], master_key=key)
    assert marks and all(in_tx for _, in_tx in marks), marks
    assert [kind for kind, _ in marks] == ["project_check"]  # replace_all 不做本地 SELECT

    marks.clear()
    instances_dao.merge_by_name(all_scope(), server_conn, slug, [_item("B系统-一")], master_key=key)
    assert marks and all(in_tx for _, in_tx in marks), marks
    assert [kind for kind, _ in marks] == ["project_check", "local_select"]
