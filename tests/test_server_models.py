"""服务端读模型（`project` / `http_target` / `db_instance`）与到 `core` 模型的映射口径。

本模块**只依赖标准库**与 `iims_server.core` 的纯 dataclass（库行来自 `server_conn` 夹具），
桌面端 ``.venv`` 也会执行它，所以刻意**不写** ``pytest.importorskip("fastapi")``——
它连 fastapi 都不 import，加跳过只会让这条口径在桌面端永远不被检查。

`from_row` 的用例一律**真库真读**：`server_conn` 插真实行，再把 `sqlite3.Row` 喂给
`from_row`。手工构造 dict 会让"列名写错""NULL 与 0 混淆"在测试里隐身——`sqlite3.Row`
取错列名会当场 `IndexError`，dict 不会。
"""

from __future__ import annotations

import sqlite3

import pytest

from iims_server.core import db_models as core_db_models
from iims_server.core import models as core_models
from iims_server.core.config import DB_DEFAULT_PORTS
from iims_server.models import (
    DbInstance,
    HttpTarget,
    NewInstance,
    NewTarget,
    Project,
    SystemSmtp,
    UserEmailToken,
    as_core_instance,
    as_core_target,
)

#: 两条时间戳 NOT NULL 且**没有 DB 默认值**（Task 1 评审第 3 条），插入必须自带。
_AT = "2026-09-16T10:00:00+08:00"
#: 与 ``_AT`` **不同**的第二条时间戳：``created_at`` / ``updated_at`` 各自钉具体值，
#: 两组都写同一个值会让"两列读反/复制同一列"在用例里隐身。
_AT_LATER = "2026-09-16T11:30:00+08:00"

#: 各表的最小可插入行（键 = 列名）。默认值刻意取"core 磁盘模型的默认值"。
_PROJECT = {
    "slug": "demo",
    "project_id": "0" * 32,
    "name": "演示项目",
    "customer": "",
    "note": "",
    "enabled": 1,
    "feishu_webhook_enc": "",
    "created_at": _AT,
    "updated_at": _AT,
}
_TARGET = {
    "id": "t" * 32,
    # ⚠️ 存的是 **slug**（FK → project(slug)），不是 project.project_id（uuid）：
    # 写成 uuid 会被 FK 拒，JOIN ... ON t.project_id = p.project_id 会静默拿到空集。
    "project_id": "demo",
    "name": "门户-首页",
    "system": "门户",
    "url": "https://example.test/",
    "expected_status": None,
    "timeout_seconds": 5.0,
    "skip_verify": 1,
    "enabled": 1,
    "note": "",
    "created_at": _AT,
    "updated_at": _AT,
}
_INSTANCE = {
    "id": "d" * 32,
    "project_id": "demo",  # 同上：slug，不是 uuid
    "name": "订单库-主库",
    "system": "订单库",
    "kind": "mysql",
    "host": "10.0.0.1",
    "port": 3306,
    "username": "inspector",
    "password_enc": "",
    "database": "",
    "timeout_seconds": 5.0,
    "enabled": 1,
    "note": "",
    "created_at": _AT,
    "updated_at": _AT,
}


def _insert(conn, table: str, key: str, defaults: dict, **overrides) -> sqlite3.Row:
    """插一行真实数据并读回 ``sqlite3.Row``。"""
    values = {**defaults, **overrides}
    columns = ", ".join(values)
    marks = ", ".join(f":{name}" for name in values)
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", values)
    conn.commit()
    return conn.execute(f"SELECT * FROM {table} WHERE {key} = ?", (values[key],)).fetchone()


def _insert_project(conn, **overrides) -> sqlite3.Row:
    return _insert(conn, "project", "slug", _PROJECT, **overrides)


def test_project_from_row_coerces_types_and_hides_ciphertext(server_conn):
    """``enabled`` 由库里的 0/1 收敛成 bool；密文可读（DAO 要解密）但**不进 repr**。"""
    cipher = "v1:PROJECT-WEBHOOK-CIPHERTEXT"
    disabled = Project.from_row(
        _insert_project(
            server_conn,
            enabled=0,
            feishu_webhook_enc=cipher,
            customer="某客户",
            note="内部备注",
            updated_at=_AT_LATER,
        )
    )
    enabled = Project.from_row(_insert_project(server_conn, slug="demo2", project_id="1" * 32))

    assert disabled.slug == "demo" and disabled.name == "演示项目"
    # project_id 是 core 的项目身份（uuid4 hex，32 位 hex），**不是** slug。
    # 检查项表的 project_id 存的却是 slug（见 _TARGET/_INSTANCE），两种含义混用会静默出错：
    # 映射写错时 as_core_target/as_core_instance 都不带 project_id，现有用例一条都不会红，
    # 而 Task 8 的 bundle_key = project_id or name 会因此把同一个项目建成两个。
    assert disabled.project_id == "0" * 32
    assert disabled.project_id != disabled.slug and len(disabled.project_id) == 32
    assert enabled.project_id == "1" * 32
    assert disabled.customer == "某客户" and disabled.note == "内部备注"
    assert disabled.created_at == _AT and disabled.updated_at == _AT_LATER
    assert disabled.enabled is False  # 库里是 0
    assert enabled.enabled is True  # 库里是 1
    assert disabled.feishu_webhook_enc == cipher  # 字段本身照读，解密在 secretstore
    assert cipher not in repr(disabled)
    assert "feishu_webhook_enc=" not in repr(disabled)


def test_http_target_from_row_keeps_null_expected_status(server_conn):
    """NULL 的 ``expected_status`` 必须还原成 ``None``（"期望任意 2xx"），不能塌成 0。"""
    _insert_project(server_conn)
    any_2xx = HttpTarget.from_row(
        _insert(server_conn, "http_target", "id", _TARGET, updated_at=_AT_LATER)
    )
    exact = HttpTarget.from_row(
        _insert(
            server_conn,
            "http_target",
            "id",
            _TARGET,
            id="t2" + "0" * 30,
            name="门户-探活",
            expected_status=204,
            timeout_seconds=1.5,
            skip_verify=0,
            enabled=0,
        )
    )

    assert any_2xx.expected_status is None  # 不是 0——`or 0` 会把它变成"必须 0"
    assert any_2xx.skip_verify is True  # 库默认 1，与 core.models.Target 一致
    assert any_2xx.timeout_seconds == 5.0 and isinstance(any_2xx.timeout_seconds, float)
    assert any_2xx.id == "t" * 32
    # 这就是 slug，不是 uuid：http_target.project_id 是 FK → project(slug)，
    # 不是 project.project_id（32 位 hex）——写成 uuid 会被 FK 拒，JOIN 会静默拿到空集。
    assert any_2xx.project_id == "demo"
    assert any_2xx.system == "门户"
    assert any_2xx.created_at == _AT and any_2xx.updated_at == _AT_LATER
    assert exact.expected_status == 204
    assert exact.timeout_seconds == 1.5
    assert exact.skip_verify is False
    assert exact.enabled is False


def test_db_instance_from_row_hides_password_ciphertext(server_conn):
    """``password_enc`` 不进 repr；``port`` / ``timeout_seconds`` 类型收敛；``database`` 是文本。"""
    cipher = "v1:DB-PASSWORD-CIPHERTEXT"
    _insert_project(server_conn)
    redis = DbInstance.from_row(
        _insert(
            server_conn,
            "db_instance",
            "id",
            _INSTANCE,
            name="缓存-主库",
            system="缓存",
            kind="redis",
            port=6379,
            password_enc=cipher,
            database="3",  # Redis 的 db index 是**字符串**（db_checkers 按 isdigit 解析）
            timeout_seconds=2.5,
            enabled=0,
            updated_at=_AT_LATER,
        )
    )

    assert redis.password_enc == cipher  # 字段本身照读
    assert cipher not in repr(redis)
    assert "password_enc=" not in repr(redis)
    assert redis.id == "d" * 32
    assert redis.project_id == "demo"  # slug，不是 uuid（同 HttpTarget.project_id）
    # system 是 S2 出口标准"按系统分组"的回填依赖（DAO 始终写 system_of(name)）；
    # 模型层照读、不推导——若这里"顺手补推导"，DAO 漏写就再也看不出来了。
    assert redis.system == "缓存"
    assert redis.created_at == _AT and redis.updated_at == _AT_LATER
    assert redis.port == 6379 and isinstance(redis.port, int)
    assert redis.timeout_seconds == 2.5 and isinstance(redis.timeout_seconds, float)
    assert redis.database == "3" and isinstance(redis.database, str)
    assert redis.enabled is False


def test_as_core_target_matches_core_dataclass(server_conn):
    """映射口径用 **core dataclass 的相等性**钉死（逐字段 assert 会漏字段）。"""
    _insert_project(server_conn)
    default = as_core_target(
        HttpTarget.from_row(_insert(server_conn, "http_target", "id", _TARGET))
    )
    custom = as_core_target(
        HttpTarget.from_row(
            _insert(
                server_conn,
                "http_target",
                "id",
                _TARGET,
                id="t2" + "0" * 30,
                name="门户-探活",
                url="https://example.test/health",
                expected_status=204,
                timeout_seconds=1.5,
                skip_verify=0,
                enabled=0,
                note="备注",
            )
        )
    )

    assert default == core_models.Target(
        name="门户-首页",
        url="https://example.test/",
        expected_status=None,
        timeout_seconds=5.0,
        enabled=True,
        note="",
        skip_verify=True,
    )
    assert custom == core_models.Target(
        name="门户-探活",
        url="https://example.test/health",
        expected_status=204,
        timeout_seconds=1.5,
        enabled=False,
        note="备注",
        skip_verify=False,
    )


def test_as_core_instance_matches_core_dataclass(server_conn):
    """明文口令与 ``database`` 字符串（Redis db index）都**原样**进 core 模型。"""
    _insert_project(server_conn)
    row = DbInstance.from_row(
        _insert(
            server_conn,
            "db_instance",
            "id",
            _INSTANCE,
            kind="redis",
            port=6379,
            database="3",
            timeout_seconds=2.5,
            enabled=0,
            note="备注",
        )
    )

    assert as_core_instance(row, "明文口令") == core_db_models.DbInstance(
        name="订单库-主库",
        kind="redis",
        host="10.0.0.1",
        port=6379,
        username="inspector",
        password="明文口令",
        database="3",
        timeout_seconds=2.5,
        enabled=False,
        note="备注",
    )


def _project_with_webhook(cipher: str) -> Project:
    return Project(slug="demo", project_id="0" * 32, name="演示项目", feishu_webhook_enc=cipher)


def _instance_with_password(cipher: str) -> DbInstance:
    return DbInstance(id="d" * 32, project_id="demo", name="订单库-主库", password_enc=cipher)


def _new_instance_with_password(plaintext: str) -> NewInstance:
    return NewInstance(
        name="订单库-主库", kind="mysql", host="10.0.0.1", port=3306, password=plaintext
    )


def _email_token_with_hash(token_hash: str) -> UserEmailToken:
    return UserEmailToken(
        id="t" * 32,
        user_id="u" * 32,
        email_snapshot="alice@example.com",
        purpose="password_reset",
        token_hash=token_hash,
        created_at="2026-12-19T10:00:00+08:00",
        expires_at="2026-12-19T10:30:00+08:00",
    )


def _system_smtp_with_cipher(cipher: str) -> SystemSmtp:
    return SystemSmtp(
        host="smtp.example.com", port=465, user="no-reply@example.com",
        password_enc=cipher, from_addr="no-reply@example.com",
    )


@pytest.mark.parametrize(
    ("build", "field_name"),
    [
        (_project_with_webhook, "feishu_webhook_enc"),
        (_instance_with_password, "password_enc"),
        (_new_instance_with_password, "password"),
        (_email_token_with_hash, "token_hash"),
        (_system_smtp_with_cipher, "password_enc"),
    ],
    ids=["project", "db_instance", "new_instance", "email_token", "system_smtp"],
)
def test_repr_of_all_new_models_never_contains_credential_fields(build, field_name):
    """密文/凭据字段（含写入 DTO 里的**明文**口令、邮件令牌哈希）都不得进 repr——
    密文进 repr 就是"密文进日志"。

    同时断言密文本身与 ``字段名=``：后者挡住"换个值照样泄"的整类问题，也是
    ``User.password`` / ``SessionRow.csrf_token`` 既有用例的同款写法。
    """
    cipher = f"v1:{field_name}-SENSITIVE"
    text = repr(build(cipher))
    assert cipher not in text
    assert f"{field_name}=" not in text


def test_write_dtos_default_to_the_core_disk_model_values():
    """写入 DTO 与读模型的默认值必须与 `core` **同源**（引用常量，不写字面量副本）。

    读模型（``DbInstance``）的默认值也在本条守卫内：``kind`` / ``port`` 曾经是
    ``SUPPORTED_KINDS[0]`` 与 ``DB_DEFAULT_PORTS["mysql"]`` 的**字面副本**——core 改了默认
    端口这里会悄悄漂移。断言写成"等于 core 的常量"而不是写死 3306，语义就是"以 core 为准"。
    """
    target = NewTarget(name="门户-首页", url="https://example.test/")
    assert target.expected_status is None
    assert target.timeout_seconds == 5.0
    assert target.skip_verify is True  # core.models.Target 的默认也是 True
    assert target.enabled is True and target.note == ""

    instance = NewInstance(name="订单库-主库", kind="mysql", host="10.0.0.1", port=3306)
    assert instance.username == "" and instance.password == ""  # password 是明文，仅内存
    assert instance.database == "" and instance.timeout_seconds == 5.0
    assert instance.enabled is True and instance.note == ""

    # 读模型的构造默认值（DAO 插入时仍显式给值，这里只钉"默认不漂移"）
    blank = DbInstance(id="d" * 32, project_id="demo", name="订单库-主库")
    assert blank.kind == core_db_models.SUPPORTED_KINDS[0]
    assert blank.port == DB_DEFAULT_PORTS["mysql"]  # 改引用 DB_DEFAULT_PORTS["redis"] 即红
    assert blank.timeout_seconds == 5.0 and blank.enabled is True
    assert blank.database == "" and blank.username == "" and blank.password_enc == ""
