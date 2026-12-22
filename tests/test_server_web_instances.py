# tests/test_server_web_instances.py
"""数据库实例页面：``/projects/{project_id}/instances``（列表 + 增改删 + 批量）。

四条与 Task 10/11 一致的口径：无能力 / 越权 → **404**（HTML，且越权、不存在项目、
不属于本项目的 ``instance_id`` 三者**字节一致** ⇒ 无存在性 oracle）；CSRF → **400**；
表单校验失败 → **200** 原地重渲染 + 中文 error + **回填用户输入**；成功 → **303**。

**密码是硬边界**（规格 §8.4 / §A 第 6 条 / AGENTS §2 第 6 条）：
明文与**密文**都永不进入任何响应体（列表不显示 ``password_enc``、表单的密码框 ``value=""``）；
表单的「留空 = 不修改」与显式「清空密码」是两条**不同**的语义；路由**绝不** ``.strip()``
口令（``" "`` 是合法口令字符，必须原样加密）。

**三态文案**：``ok=True`` → 「已设置」；``ok=False`` 时才比 ``secretstore`` 的原因常量
（``NOT_SET`` → 「未设置」，``KEY_UNREADABLE`` / ``DECRYPT_FAILED`` → 「不可读（密钥问题）」）。
⚠️ **先判 ``ok`` 再判原因**——反过来的话，一个恰好等于常量文案的**真口令**
（用户真把密码设成 ``"未设置"``）会被显示成「未设置」（Task 4 评审 F4 的规格点）。

**分组**：按 DAO 持久化的 ``db_instance.system`` 列（写入时由 ``core.system_of(name)`` 派生），
顺序由 ``ORDER BY system, name`` 决定；分组行只有 ``class="group-row"`` 一个 colspan 标题格，
**结构上没有** checkbox / 链接 / 按钮 ⇒ 不可能被批量选中（对齐桌面端"分组行不可选中"）。
"""

from __future__ import annotations

import html
import json
import re
import uuid

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import db_models as core_db_models  # noqa: E402
from iims_server.core import models as core_models  # noqa: E402
from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import settings as settings_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf, inline_event_handlers  # noqa: E402

PASSWORD = "Secret123456"
#: 页面三态文案（诊断口径见 routes_instances 的常量；这里刻意**另写一份**，
#: 让"文案被改"这件事在测试里响亮失败，而不是两边共用一个被改坏的字面量）。
PASSWORD_SET_LABEL = "已设置"
PASSWORD_NOT_SET_LABEL = "未设置"
PASSWORD_UNREADABLE_LABEL = "不可读（密钥问题）"

#: 本模块**全部** POST 路由（路径模板；``{pid}``/``{iid}`` 由用例填真实值）。
#: 下面 ``test_post_route_table_covers_every_instances_post_route`` 扫 ``router.routes`` 证明这张表是全量。
POST_ROUTES = [
    ("instance_create", "/projects/{pid}/instances"),
    ("instance_edit", "/projects/{pid}/instances/{iid}/edit"),
    ("instance_delete", "/projects/{pid}/instances/{iid}/delete"),
    ("instance_batch", "/projects/{pid}/instances/batch"),
    ("instance_test", "/projects/{pid}/instances/test"),
    ("slow_sql_window_save", "/projects/{pid}/instances/slow-sql-window"),
]


# ---------- 夹具与助手 ----------


@pytest.fixture
def world(server_app, server_admin):
    """两用户三项目（超管 ``root`` 由 ``server_admin`` 另建）：

    - ``alice`` 是 ``alpha`` 与 ``gamma`` 的项目管理员（``EDIT_PROJECT``，没有全局能力）；
    - ``bob`` 是 ``beta`` 的只读访客（能看不能写）。

    ``gamma`` 是**同一个人有两个项目**的场景：跨项目 ``instance_id`` 的 IDOR 用例必须在这种
    情况下才可判别——只挂在"对 beta 完全无授权"上的话，``scope`` 本身就会挡住，路由即使
    忽略路径里的 ``project_id`` 也测不出来（与 Task 11 同款理由）。
    """
    conn = db.connect(paths.db_file())
    record = core_auth.make_password_record(PASSWORD)
    alice = users_dao.create(conn, username="alice", password_record=record)
    bob = users_dao.create(conn, username="bob", password_record=record)
    alpha = projects_dao.create(all_scope(), conn, name="甲项目")
    beta = projects_dao.create(all_scope(), conn, name="乙项目")
    gamma = projects_dao.create(all_scope(), conn, name="丙项目")
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="project_admin")
    grants.grant(conn, user_id=alice.id, project_id=gamma.slug, role_code="project_admin")
    grants.grant(conn, user_id=bob.id, project_id=beta.slug, role_code="viewer")
    conn.close()
    return {
        "alice": alice,
        "bob": bob,
        "alpha": alpha.slug,
        "beta": beta.slug,
        "gamma": gamma.slug,
    }


def _login_as(client, username: str, password: str = PASSWORD) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str = "/me") -> str:
    """当前会话的有效 CSRF（从页面隐藏域取，与真实浏览器提交的值同源）。"""
    return extract_csrf(client.get(path).text)


def _list_url(slug: str) -> str:
    return f"/projects/{slug}/instances"


def _make_instance(slug: str, name: str, *, password: str = "", **overrides) -> str:
    """直接走 DAO 造一条数据库实例（页面用例的夹具数据），返回 ``instance_id``。"""
    conn = db.connect(paths.db_file())
    try:
        row = instances_dao.create(
            all_scope(),
            conn,
            slug,
            name=name,
            kind=overrides.get("kind", "mysql"),
            host=overrides.get("host", "10.0.0.1"),
            port=overrides.get("port"),
            username=overrides.get("username", "root"),
            password=password,
            database=overrides.get("database", ""),
            timeout_seconds=overrides.get("timeout_seconds", 5.0),
            enabled=overrides.get("enabled", True),
            note=overrides.get("note", ""),
            master_key=secretstore.load_master_key(),
        )
        return row.id
    finally:
        conn.close()


def _instances_of(slug: str) -> list[dict]:
    """该项目的实例原始列（排序与页面同源：``ORDER BY system, name``）。"""
    conn = db.connect(paths.db_file())
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM db_instance WHERE project_id = ? ORDER BY system, name", (slug,)
            ).fetchall()
        ]
    finally:
        conn.close()


def _instance_row(slug: str, instance_id: str) -> dict | None:
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT * FROM db_instance WHERE project_id = ? AND id = ?", (slug, instance_id)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _decrypt(slug: str, row: dict) -> str:
    """把一行的密文解回明文（AAD 用**行 id** 与 **slug**，与 DAO 写入时同源）。"""
    return secretstore.decrypt_secret(
        row["password_enc"],
        secretstore.load_master_key(),
        record_id=row["id"],
        project_id=slug,
    )


def _audit_rows() -> list[dict]:
    conn = db.connect(paths.db_file())
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT action, project_id, object_type, object_id, detail_json, ip"
                " FROM audit_log ORDER BY id"
            ).fetchall()
        ]
    finally:
        conn.close()


def _audit_actions() -> list[str]:
    return [row["action"] for row in _audit_rows()]


def _form(**overrides) -> dict:
    """一组合法的实例表单原值（用例按需覆盖单个字段）。"""
    data = {
        "name": "缓存系统-主库",
        "kind": "mysql",
        "host": "10.0.0.5",
        "port": "",
        "username": "root",
        "password": "",
        "database": "",
        "timeout_seconds": "",
        "enabled": "1",
        "note": "",
    }
    data.update(overrides)
    return data


# ---------- 页面结构解析（用模板标记断言，不断言整页字符串） ----------

_TR_RE = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.S)
_SYSTEM_RE = re.compile(r'data-system="([^"]*)"')
_INSTANCE_ID_RE = re.compile(r'data-instance-id="([^"]*)"')
_NAME_RE = re.compile(r'<td class="instance-name">(.*?)</td>', re.S)
_PASSWORD_RE = re.compile(r'<td class="password-state">(.*?)</td>', re.S)
_GROUP_CELL_RE = re.compile(r'<th[^>]*colspan="(\d+)"[^>]*scope="colgroup"', re.S)
#: 数据行的每个 ``<td>``（本页的 td 不嵌套，非贪婪够用）；按列序取"选择格 / 操作格"。
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S)


def _rows(page_text: str) -> list[dict]:
    """把表格里的 ``<tr>`` 解析成结构化行：分组行 / 数据行。"""
    parsed: list[dict] = []
    for attrs, body in _TR_RE.findall(page_text):
        system_match = _SYSTEM_RE.search(attrs)
        system = html.unescape(system_match.group(1)) if system_match else None
        if 'data-group-row="1"' in attrs:
            cell = _GROUP_CELL_RE.search(body)
            parsed.append(
                {
                    "kind": "group",
                    "system": system,
                    "body": body,
                    "colspan": int(cell.group(1)) if cell else None,
                }
            )
        elif "data-instance-id=" in attrs:
            instance_id = _INSTANCE_ID_RE.search(attrs).group(1)
            name_match = _NAME_RE.search(body)
            password_match = _PASSWORD_RE.search(body)
            parsed.append(
                {
                    "kind": "row",
                    "system": system,
                    "id": instance_id,
                    "name": html.unescape(name_match.group(1).strip()) if name_match else None,
                    "password_label": (
                        html.unescape(password_match.group(1).strip())
                        if password_match
                        else None
                    ),
                    "body": body,
                }
            )
    return parsed


def _groups(page_text: str) -> list[dict]:
    """``[{"system": ..., "rows": [name, ...]}, ...]``，按页面顺序。"""
    groups: list[dict] = []
    for row in _rows(page_text):
        if row["kind"] == "group":
            groups.append(
                {
                    "system": row["system"],
                    "rows": [],
                    "body": row["body"],
                    "colspan": row["colspan"],
                }
            )
        else:
            assert groups, "出现了没有分组标题的数据行"
            assert row["system"] == groups[-1]["system"], "数据行列的 system 与所在分组不一致"
            groups[-1]["rows"].append(row["name"])
    return groups


def _row_by_id(page_text: str, instance_id: str) -> dict:
    """按 ``data-instance-id`` 取数据行（找不到就响亮失败，别让 ``next()`` 的 ``StopIteration`` 当护栏）。"""
    matches = [
        row for row in _rows(page_text) if row["kind"] == "row" and row["id"] == instance_id
    ]
    assert len(matches) == 1, f"页面上应有且仅有一条 data-instance-id={instance_id} 的数据行"
    return matches[0]


def _cells(row: dict) -> list[str]:
    """数据行的各 ``<td>`` 内容，按列序（列数与表头一致时 len == 10）。"""
    return _TD_RE.findall(row["body"])


# ---------- 1. 硬边界：密码永不回显 ----------


def test_password_never_appears_in_any_response(server_client, world):
    """新增 / 编辑 / 列表 / **校验失败重渲染** 的响应里，都搜不到明文**与密文**。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    created = server_client.post(
        _list_url(alpha), data={"csrf_token": token, **_form(password=PASSWORD)},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    assert PASSWORD not in created.headers.get("location", "")

    row = _instances_of(alpha)[0]
    ciphertext = row["password_enc"]
    assert ciphertext and ciphertext.startswith("v1.")
    instance_id = row["id"]

    responses = {
        "列表页": server_client.get(_list_url(alpha)),
        "编辑表单": server_client.get(f"{_list_url(alpha)}/{instance_id}/edit"),
        "新建表单": server_client.get(f"{_list_url(alpha)}/new"),
        # 校验失败（空主机）的 **200 重渲染**：提交里带着口令，页面同样不许回显
        "校验失败重渲染": server_client.post(
            _list_url(alpha),
            data={"csrf_token": token, **_form(name="坏系统-坏实例", host="", password=PASSWORD)},
            follow_redirects=False,
        ),
    }
    for label, response in responses.items():
        assert response.status_code in (200, 303), f"{label} 状态码异常：{response.status_code}"
        body = response.text
        assert PASSWORD not in body, f"{label} 回显了明文口令"
        assert ciphertext not in body, f"{label} 回显了密文"
        assert "password_enc" not in body, f"{label} 泄露了 password_enc 字段名/值"

    # 密码框是 type=password 且 value 恒为空（不是"填了旧值再打码"）
    form = responses["编辑表单"].text
    assert '<input type="password" name="password" value=""' in form


def test_password_blank_keeps_existing_ciphertext(server_client, world):
    """编辑时口令**留空 = 不修改**：库里密文**逐字节不变**，且仍能解回原文。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", password=PASSWORD)
    before = _instance_row(alpha, instance_id)
    assert _decrypt(alpha, before) == PASSWORD

    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            **_form(name="缓存系统-主库", host="10.0.0.9", password=""),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text

    after = _instance_row(alpha, instance_id)
    assert after["password_enc"] == before["password_enc"], "留空必须保留原密文（逐字节）"
    assert _decrypt(alpha, after) == PASSWORD
    assert after["host"] == "10.0.0.9"  # 其它字段照常整行覆盖


def test_space_password_is_stored_not_treated_as_clear(server_client, world):
    """口令为 ``" "`` → 落库是**密文**（不是 ``""``）、解回 ``" "``、页面「已设置」。

    这条证明**路由没有 ``.strip()``**：strip 之后 ``" "`` 会变成空串，新建语义（不设置）
    就会把它静默当成"没填密码"，页面显示「未设置」——空白是合法口令字符，不能被这样吞掉。
    """
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={"csrf_token": _csrf(server_client), **_form(name="空白口令系统-一", password=" ")},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text

    row = _instances_of(alpha)[0]
    assert row["password_enc"] != "", "空白口令被当成清空了（路由 strip 了吗？）"
    assert row["password_enc"].startswith("v1.")
    assert _decrypt(alpha, row) == " "

    page = server_client.get(_list_url(alpha))
    assert _row_by_id(page.text, row["id"])["password_label"] == PASSWORD_SET_LABEL


def test_explicit_clear_sets_empty(server_client, world):
    """勾「清空密码」→ 列变 ``""``，页面显示「未设置」。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", password=PASSWORD)

    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            **_form(name="缓存系统-主库", password="", clear_password="1"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert _instance_row(alpha, instance_id)["password_enc"] == ""

    page = server_client.get(_list_url(alpha))
    assert _row_by_id(page.text, instance_id)["password_label"] == PASSWORD_NOT_SET_LABEL


def test_clear_wins_over_non_empty_password(server_client, world):
    """**矛盾输入的最终语义**：勾了「清空」时忽略输入框（显式清空优先，与 Task 10 的 webhook 同款）。

    这是本任务选定的语义（见偏差记录）：同一个"密码表单形状"在项目 webhook 与实例口令两处
    保持一致，勾选是**显式**动作、输入框是被忽略的那一个。用例同时钉住相反方向：不勾清空时
    非空口令一定写进去（下面 ``test_space_password_...`` 覆盖空白口令）。
    """
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", password=PASSWORD)

    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            **_form(name="缓存系统-主库", password="新口令-别写进去", clear_password="1"),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    after = _instance_row(alpha, instance_id)
    assert after["password_enc"] == "", "勾选「清空」时输入框里的口令必须被忽略"
    assert "新口令-别写进去" not in json.dumps(after, ensure_ascii=False, default=str)


# ---------- 2. 三态：先判 ok、再判原因 ----------


@pytest.mark.parametrize(
    "constant",
    [
        secretstore.NOT_SET,
        secretstore.KEY_UNREADABLE,
        secretstore.DECRYPT_FAILED,
    ],
    ids=["NOT_SET", "KEY_UNREADABLE", "DECRYPT_FAILED"],
)
def test_password_equal_to_status_constant_still_shows_set(server_client, world, constant):
    """**先判 ``ok`` 的守卫**：真口令恰好等于状态常量文案时，仍必须显示「已设置」。

    判定顺序反过来（先比原因常量）时，这三个参数里**每一个**都会把真口令显示成常量文案
    （``"未设置"`` / ``"密钥不可读"`` / ``"密文无法解密…"``）——正是规格点名的缺陷。
    """
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-同名口令", password=constant)
    # 前提：这个口令真的以密文入库（不是"未设置"的空串）
    assert _decrypt(alpha, _instance_row(alpha, instance_id)) == constant

    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200
    row = _row_by_id(page.text, instance_id)
    assert row["password_label"] == PASSWORD_SET_LABEL, (
        f"口令恰好等于常量 {constant!r} 时被误判成读取状态"
    )


def test_key_missing_degrades_to_unreadable_but_200(server_client, world):
    """删掉密钥文件后列表页 **200** + 「不可读（密钥问题）」，**绝不 500**。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", password=PASSWORD)

    _login_as(server_client, "alice")
    assert _row_by_id(server_client.get(_list_url(alpha)).text, instance_id)[
        "password_label"
    ] == PASSWORD_SET_LABEL

    paths.secret_key_file().unlink()  # 密钥文件缺失（不是空串：密文还在）
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200, "密钥不可读时页面必须降级为 200，不是 500"
    assert _row_by_id(page.text, instance_id)["password_label"] == PASSWORD_UNREADABLE_LABEL
    assert PASSWORD_SET_LABEL not in page.text.split(instance_id)[1].split("</tr>")[0]
    # 密文本身照旧在库里（降级是**读取**侧的事，不破坏数据）
    assert _instance_row(alpha, instance_id)["password_enc"].startswith("v1.")


def test_write_with_password_while_key_missing_is_chinese_200_and_no_write(
    server_client, world
):
    """密钥不可读时**写非空口令** → 200 中文错误 + 零写入（**绝不**退化成写空串）。

    与上面那条是**读取**侧的降级相对：写入侧如果把"加密失败"写成 ``password_enc = ""``，
    页面会显示「未设置」——把一次保存失败伪装成"用户本来就没设密码"，比 500 更危险。
    """
    alpha = world["alpha"]
    existing = _make_instance(alpha, "缓存系统-已有", password=PASSWORD)
    before = _instances_of(alpha)
    paths.secret_key_file().unlink()

    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={"csrf_token": _csrf(server_client), **_form(name="缓存系统-新", password=PASSWORD)},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "密钥不可读" in response.text
    assert PASSWORD not in response.text
    assert [row["id"] for row in _instances_of(alpha)] == [existing]
    assert _instances_of(alpha) == before

    # 留空口令的编辑仍然可用（不需要密钥），密文逐字节不变
    blank = server_client.post(
        f"{_list_url(alpha)}/{existing}/edit",
        data={"csrf_token": _csrf(server_client), **_form(name="缓存系统-已有", password="")},
        follow_redirects=False,
    )
    assert blank.status_code == 303
    assert _instance_row(alpha, existing)["password_enc"] == before[0]["password_enc"]


# ---------- 3. kind / port ----------


def test_kind_select_and_default_port_by_kind(server_client, world):
    """``kind`` 用 ``<select>``（中文标签）；``port`` 留空时**服务端**按 kind 兜底默认端口。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")

    form = server_client.get(f"{_list_url(alpha)}/new")
    assert form.status_code == 200
    assert "<select" in form.text
    for kind in core_db_models.SUPPORTED_KINDS:
        assert f'<option value="{kind}"' in form.text, f"缺少类型选项：{kind}"
        assert core_db_models.KIND_LABELS[kind] in form.text
    # 默认选中 core 的第一个支持类型
    assert f'<option value="{core_db_models.SUPPORTED_KINDS[0]}" selected' in form.text

    token = _csrf(server_client)
    for index, kind in enumerate(core_db_models.SUPPORTED_KINDS):
        response = server_client.post(
            _list_url(alpha),
            data={
                "csrf_token": token,
                **_form(name=f"类型系统-{kind}", kind=kind, port=""),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        stored = {row["name"]: row for row in _instances_of(alpha)}[f"类型系统-{kind}"]
        assert stored["kind"] == kind
        from iims_server.core.config import DB_DEFAULT_PORTS

        assert stored["port"] == DB_DEFAULT_PORTS[kind], f"{kind} 的默认端口没兜对"

    # 显式端口优先于默认端口
    explicit = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            **_form(name="类型系统-指定端口", kind="redis", port="6380"),
        },
        follow_redirects=False,
    )
    assert explicit.status_code == 303
    stored = {row["name"]: row for row in _instances_of(alpha)}["类型系统-指定端口"]
    assert (stored["kind"], stored["port"]) == ("redis", 6380)


def test_edit_form_backfills_kind_and_port(server_client, world):
    """编辑表单回填现有 kind（选中）与端口；``database`` 提示写清 Redis 的 db index 口径。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", kind="redis", port=6380, database="3")
    _login_as(server_client, "alice")
    form = server_client.get(f"{_list_url(alpha)}/{instance_id}/edit")
    assert form.status_code == 200
    assert '<option value="redis" selected' in form.text
    assert 'value="6380"' in form.text
    assert 'value="3"' in form.text
    assert "db index" in form.text


# ---------- 4. 校验失败：200 + 中文 + 回填 ----------


@pytest.mark.parametrize(
    ("overrides", "message", "backfill"),
    [
        ({"name": ""}, "名称不能为空", None),
        ({"kind": "postgres"}, "类型必须是 MySQL、Redis 或 Doris", 'value="postgres"'),
        ({"host": ""}, "主机不能为空", None),
        ({"port": "70000"}, "端口必须是 1~65535 的整数", 'value="70000"'),
        ({"port": "0"}, "端口必须是 1~65535 的整数", 'value="0"'),
        ({"port": "abc"}, "端口必须是 1~65535 的整数", 'value="abc"'),
        # ``int("nan")`` / ``int("inf")`` 都解析失败；留在这里是为了把"非数字"这一类一次钉全
        ({"port": "nan"}, "端口必须是 1~65535 的整数", 'value="nan"'),
        ({"port": "inf"}, "端口必须是 1~65535 的整数", 'value="inf"'),
        # 非有限 **float**：``float("nan")`` 解析成功、``core.validate_instance`` 的 ``<= 0``
        # 对 nan 判 False 会放行，而 sqlite 把 NaN 存成 NULL、撞 ``timeout_seconds REAL NOT NULL``
        # ⇒ 500（与 Task 11 评审 I-1 同一机理）。路由层必须自己收口。
        ({"timeout_seconds": "nan"}, "超时时间必须大于 0 秒", 'value="nan"'),
        ({"timeout_seconds": "inf"}, "超时时间必须大于 0 秒", 'value="inf"'),
        ({"timeout_seconds": "五秒"}, "超时时间必须大于 0 秒", 'value="五秒"'),
        ({"timeout_seconds": "0"}, "超时时间必须大于 0 秒", 'value="0"'),
    ],
)
def test_validation_errors_are_chinese_200_with_rerender(
    server_client, world, overrides, message, backfill
):
    """未知 kind / 端口越界或非数字 / 空主机 / 非有限超时 → **200** 中文提示 + 回填，零写入。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={"csrf_token": _csrf(server_client), **_form(**overrides)},
        follow_redirects=False,
    )
    assert response.status_code == 200, "表单校验失败必须是 200 重渲染，不是 303/400/500"
    assert message in response.text
    # 其余字段照常回填（别把表单清空）；名称自己就是被清空的那个字段时跳过这条
    if "name" not in overrides:
        assert 'value="缓存系统-主库"' in response.text
    if backfill is not None:
        assert backfill in response.text, f"未回填用户输入：{backfill}"
    assert _instances_of(alpha) == []


def test_duplicate_name_conflict_is_chinese_200(server_client, world):
    """同项目重名 → **200** + 中文可操作提示，且库里原行**一字未改**。"""
    alpha = world["alpha"]
    _make_instance(alpha, "缓存系统-主库", host="10.0.0.1")
    before = _instances_of(alpha)

    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={"csrf_token": _csrf(server_client), **_form(name="缓存系统-主库", host="10.0.0.2")},
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "同名数据库巡检已存在：缓存系统-主库" in response.text
    assert _instances_of(alpha) == before


# ---------- 5. 分组 / 列表结构 ----------


def test_list_groups_by_system_and_orders(server_client, world):
    """按持久化的 ``system`` 分组、组内按 ``name``；分组行**结构上不可操作**。"""
    alpha = world["alpha"]
    _make_instance(alpha, "乙系统-二号")
    _make_instance(alpha, "乙系统-一号")
    _make_instance(alpha, "甲系统-唯一")
    _make_instance(alpha, "无分隔符实例")  # → system_of() = 未分组
    ungrouped = core_models.system_of("无分隔符实例")

    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200

    groups = _groups(page.text)
    assert [group["system"] for group in groups] == sorted(["乙系统", "甲系统", ungrouped])
    assert [group["rows"] for group in groups] == [
        ["乙系统-一号", "乙系统-二号"],
        ["无分隔符实例"],
        ["甲系统-唯一"],
    ]
    assert len(groups) == 3

    for group in groups:
        body = group["body"]
        for forbidden in ("<input", "<button", "<form", "<select", "<a "):
            assert forbidden not in body, f"分组行里出现了 {forbidden}"
        assert 'class="tag"' in body
        assert group["colspan"] == 10


def test_full_row_and_password_states(server_client, world):
    """整行的列结构 + 三种密码状态在同一次渲染里各就各位。"""
    alpha = world["alpha"]
    set_id = _make_instance(alpha, "甲系统-已设", password=PASSWORD)
    empty_id = _make_instance(alpha, "甲系统-未设")

    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    set_row = _row_by_id(page.text, set_id)
    empty_row = _row_by_id(page.text, empty_id)
    assert len(_cells(set_row)) == 10
    assert set_row["password_label"] == PASSWORD_SET_LABEL
    assert empty_row["password_label"] == PASSWORD_NOT_SET_LABEL
    assert "<input" in set_row["body"]  # 数据行才有批量 checkbox


# ---------- 6. 批量 ----------


def test_batch_operations(server_client, world):
    """一次 POST 影响多行；回列表页用 ``?batch=<op>&hits=<n>`` 提示命中数。"""
    alpha = world["alpha"]
    first = _make_instance(alpha, "门户系统-一")
    second = _make_instance(alpha, "门户系统-二")
    third = _make_instance(alpha, "门户系统-三")
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    disabled = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable", "instance_id": [first, second]},
        follow_redirects=False,
    )
    assert disabled.status_code == 303
    assert disabled.headers["location"] == f"{_list_url(alpha)}?batch=disable&hits=2"
    assert "已停用 2 个数据库巡检" in server_client.get(disabled.headers["location"]).text
    stored = {row["id"]: row for row in _instances_of(alpha)}
    assert (stored[first]["enabled"], stored[second]["enabled"], stored[third]["enabled"]) == (0, 0, 1)

    enabled = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "enable", "instance_id": [first, second]},
        follow_redirects=False,
    )
    assert enabled.headers["location"].endswith("?batch=enable&hits=2")
    assert "已启用 2 个数据库巡检" in server_client.get(enabled.headers["location"]).text

    removed = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "instance_id": [first, second]},
        follow_redirects=False,
    )
    assert removed.headers["location"].endswith("?batch=delete&hits=2")
    assert [row["id"] for row in _instances_of(alpha)] == [third]

    # 一个都没勾：不报错，提示命中 0（DAO 对空 id 列表短路返回 0）
    empty = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable"},
        follow_redirects=False,
    )
    assert empty.headers["location"] == f"{_list_url(alpha)}?batch=disable&hits=0"
    assert "已停用 0 个数据库巡检" in server_client.get(empty.headers["location"]).text

    # 未知 op：200 中文提示（闭集合，避免把自由文本反显到页面）
    bogus = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "explode", "instance_id": [third]},
        follow_redirects=False,
    )
    assert bogus.status_code == 200
    assert "未知的批量操作" in bogus.text
    assert _instances_of(alpha)[0]["enabled"] == 1


def test_batch_cross_project_id_is_a_noop_like_a_missing_id(server_client, world):
    """批量里的跨项目 ``instance_id``：**既不命中也不报错**（303 + hits=0），与"不存在的 id"完全等价。"""
    alpha, gamma = world["alpha"], world["gamma"]
    alpha_id = _make_instance(alpha, "甲系统-自己的")
    gamma_id = _make_instance(gamma, "丙系统-同僚")
    alpha_before = _instances_of(alpha)
    gamma_before = _instances_of(gamma)

    _login_as(server_client, "alice")
    token = _csrf(server_client)
    foreign = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "instance_id": [gamma_id]},
        follow_redirects=False,
    )
    missing = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "instance_id": [uuid.uuid4().hex]},
        follow_redirects=False,
    )
    assert foreign.status_code == missing.status_code == 303
    assert foreign.headers["location"] == f"{_list_url(alpha)}?batch=delete&hits=0"
    assert foreign.headers["location"] == missing.headers["location"]
    assert server_client.get(foreign.headers["location"]).text == server_client.get(
        missing.headers["location"]
    ).text

    assert _instances_of(alpha) == alpha_before
    assert _instances_of(gamma) == gamma_before
    assert _instance_row(alpha, alpha_id) is not None
    assert _instance_row(gamma, gamma_id) is not None


# ---------- 7. 只读访客 / 非成员 ----------


def test_viewer_readonly(server_client, world):
    """``viewer`` 有 ``VIEW_REPORTS``（列表 200）但没有 ``EDIT_PROJECT``（连新建表单都 404）。"""
    beta = world["beta"]
    instance_id = _make_instance(beta, "门户系统-只读", password=PASSWORD)
    before = _instances_of(beta)

    _login_as(server_client, "bob")
    page = server_client.get(_list_url(beta))
    assert page.status_code == 200
    assert "门户系统-只读" in page.text
    assert "新建数据库实例" not in page.text
    assert "启用所选" not in page.text

    assert server_client.get(f"{_list_url(beta)}/new").status_code == 404, (
        "只读访客不该拿到新建表单（该路由挂 EDIT_PROJECT）"
    )

    # 渲染层：选择格为空、操作格是「—」，10 列结构不变
    row = _row_by_id(page.text, instance_id)
    cells = _cells(row)
    assert len(cells) == 10
    assert cells[0].strip() == "" and "<input" not in cells[0]
    assert cells[-1].strip() == "—"
    assert "<a " not in cells[-1] and "<form" not in cells[-1] and "<button" not in cells[-1]

    token = _csrf(server_client)
    for path, data in (
        (_list_url(beta), _form(name="越权", password="越权口令")),
        (f"{_list_url(beta)}/{instance_id}/edit", _form(name="越权改")),
        (f"{_list_url(beta)}/{instance_id}/delete", {}),
        (f"{_list_url(beta)}/batch", {"op": "delete", "instance_id": [instance_id]}),
    ):
        response = server_client.post(
            path, data={"csrf_token": token, **data}, follow_redirects=False
        )
        assert response.status_code == 404, f"{path} 没被能力拦下"
    assert _instances_of(beta) == before


def test_non_member_404(server_client, world):
    """无权限、项目不存在、跨项目 ``instance_id`` → **响应字节一致**（无存在性 oracle）+ 零副作用。"""
    alpha, beta, gamma = world["alpha"], world["beta"], world["gamma"]
    beta_id = _make_instance(beta, "乙系统-机密", password="机密口令")
    gamma_id = _make_instance(gamma, "丙系统-同僚")
    alpha_id = _make_instance(alpha, "甲系统-自己的")
    alpha_before = _instances_of(alpha)
    beta_before = _instances_of(beta)
    gamma_before = _instances_of(gamma)

    _login_as(server_client, "alice")
    token = _csrf(server_client)

    unauthorised = server_client.get(_list_url(beta))
    missing = server_client.get(_list_url("no-such-slug-at-all"))
    assert unauthorised.status_code == missing.status_code == 404
    assert unauthorised.text == missing.text
    assert "乙系统-机密" not in unauthorised.text

    # IDOR：alice 对 alpha 有 EDIT，但拿的是 **gamma（她也有权）的 instance_id**
    foreign_delete = server_client.post(
        f"{_list_url(alpha)}/{gamma_id}/delete", data={"csrf_token": token},
        follow_redirects=False,
    )
    missing_delete = server_client.post(
        f"{_list_url(alpha)}/{uuid.uuid4().hex}/delete", data={"csrf_token": token},
        follow_redirects=False,
    )
    assert foreign_delete.status_code == missing_delete.status_code == 404
    assert foreign_delete.text == missing_delete.text
    assert foreign_delete.text == unauthorised.text

    foreign_edit = server_client.post(
        f"{_list_url(alpha)}/{gamma_id}/edit",
        data={"csrf_token": token, **_form(name="越权改名", password="越权口令")},
        follow_redirects=False,
    )
    assert foreign_edit.status_code == 404
    assert foreign_edit.text == unauthorised.text
    assert server_client.get(f"{_list_url(alpha)}/{gamma_id}/edit").status_code == 404

    assert _instances_of(alpha) == alpha_before
    assert _instances_of(beta) == beta_before
    assert _instances_of(gamma) == gamma_before
    assert _instance_row(alpha, alpha_id) is not None
    assert _instance_row(beta, beta_id) is not None
    assert _instance_row(gamma, gamma_id) is not None


# ---------- 8. CSRF ----------


def test_post_route_table_covers_every_instances_post_route(server_app):
    """非空跑护栏：``POST_ROUTES`` 必须是本模块**全部** POST 路由（不是"我记得的那几条"）。"""
    from iims_server.web import routes_instances

    found = set()
    for route in routes_instances.router.routes:
        if "POST" not in getattr(route, "methods", set()):
            continue
        found.add(
            route.path.replace("{project_id}", "{pid}").replace("{instance_id}", "{iid}")
        )
    assert len(found) >= 4, f"扫到的 POST 路由太少，扫描方式可能失效：{found}"
    assert found == {path for _, path in POST_ROUTES}, f"POST_ROUTES 没覆盖全部路由：{found}"


@pytest.mark.parametrize("name,path", POST_ROUTES, ids=[n for n, _ in POST_ROUTES])
def test_csrf_on_every_post(server_client, world, name, path):
    """错误 token → **400**（不是 200、不是 303），且没有任何写入。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "CSRF 实例")
    before = _instances_of(alpha)

    _login_as(server_client, "alice")
    response = server_client.post(
        path.format(pid=alpha, iid=instance_id),
        data={
            "csrf_token": "not-the-token",
            **_form(name="被 CSRF 挡下", password="不该落库"),
            "op": "delete",
            "instance_id": [instance_id],
        },
        follow_redirects=False,
    )
    assert response.status_code == 400, f"{name} 没校验 CSRF"
    assert _instances_of(alpha) == before


# ---------- 9. 审计 ----------


def test_audit(server_client, world):
    """create / update / delete / batch 各一行；``detail`` 只记结构事实，绝不放口令。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    created = server_client.post(
        _list_url(alpha),
        data={"csrf_token": token, **_form(name="缓存系统-审计", password=PASSWORD)},
        follow_redirects=False,
    )
    assert created.status_code == 303
    instance_id = _instances_of(alpha)[0]["id"]

    edited = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={
            "csrf_token": token,
            **_form(name="缓存系统-审计", host="10.0.0.77", port="3307", password=PASSWORD),
        },
        follow_redirects=False,
    )
    assert edited.status_code == 303

    batched = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable", "instance_id": [instance_id]},
        follow_redirects=False,
    )
    assert batched.status_code == 303

    deleted = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/delete", data={"csrf_token": token},
        follow_redirects=False,
    )
    assert deleted.status_code == 303

    actions = _audit_actions()
    for action in ("create_instance", "update_instance", "delete_instance", "batch_instances"):
        assert action in actions, f"缺少审计动作：{action}"

    rows = {
        row["action"]: row
        for row in _audit_rows()
        if row["action"]
        in ("create_instance", "update_instance", "delete_instance", "batch_instances")
    }
    assert len(rows) == 4
    for row in rows.values():
        assert row["project_id"] == alpha
        assert row["ip"] == "testclient", row["action"]
        assert row["object_type"] == "instance"
    assert rows["create_instance"]["object_id"] == instance_id
    assert rows["update_instance"]["object_id"] == instance_id
    assert rows["delete_instance"]["object_id"] == instance_id
    assert rows["batch_instances"]["object_id"] == ""  # 批量没有单一对象

    create_detail = json.loads(rows["create_instance"]["detail_json"])
    assert set(create_detail) == {"name", "system", "password_changed"}
    assert create_detail["password_changed"] is True

    update_detail = json.loads(rows["update_instance"]["detail_json"])
    assert set(update_detail) == {"changed", "password_changed"}
    assert update_detail["changed"] == ["host", "port"]
    assert update_detail["password_changed"] is True

    assert set(json.loads(rows["delete_instance"]["detail_json"])) == {"name"}
    assert json.loads(rows["batch_instances"]["detail_json"]) == {"op": "disable", "hits": 1}


def test_audit_password_changed_covers_all_five_input_paths(server_client, world):
    """审计的 ``password_changed`` 必须如实反映**五种**输入路径（三态语义的唯一可观测出口）。

    **评审实测的缺口**：把 ``routes_instances.py`` 里 ``password_changed`` 的三分支改成恒
    ``True``，本模块 45 passed（含审计的 63 passed）**全绿**——当时只有"带新口令"这一条
    被断言到（``test_audit`` 的 create/update 都是带口令），``False`` 的两条（留空不改 /
    本来就无口令时勾清空）零覆盖。所以这条把五种路径一次钉全：

    1. 新建带口令 → ``True``；
    2. 编辑**留空**（未改）→ ``False``（且 ``changed`` 里不含 ``password``）；
    3. 编辑**改了口令** → ``True``；
    4. 勾「清空」（原本**有**口令）→ ``True``；
    5. 勾「清空」（原本**没有**口令）→ ``False``（清空一个空口令不是变更）。

    口径与计划偏差记录第 8 条一致：留空 → ``false``；显式清空 → 原来有口令才算 ``true``；
    新口令 → ``true``（即使明文与旧值相同，也因为重新加密而算"变更"）。
    """
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def flags(action: str) -> list:
        return [
            json.loads(row["detail_json"])["password_changed"]
            for row in _audit_rows()
            if row["action"] == action
        ]

    def update_audit() -> list[dict]:
        return [row for row in _audit_rows() if row["action"] == "update_instance"]

    # ① 新建带口令 → True
    created = server_client.post(
        _list_url(alpha),
        data={"csrf_token": token, **_form(name="缓存系统-审计", password=PASSWORD)},
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    instance_id = _instances_of(alpha)[0]["id"]
    cipher_before = _instance_row(alpha, instance_id)["password_enc"]
    assert cipher_before.startswith("v1.")
    assert flags("create_instance") == [True]

    def edit(**overrides):
        response = server_client.post(
            f"{_list_url(alpha)}/{instance_id}/edit",
            data={"csrf_token": token, **_form(name="缓存系统-审计", **overrides)},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text

    # ② 编辑留空（未改）→ False，且密文逐字节不变、changed 里不含 password
    edit(password="", host="10.0.0.9")
    assert flags("update_instance") == [False]
    assert "password" not in json.loads(update_audit()[-1]["detail_json"])["changed"]
    assert _instance_row(alpha, instance_id)["password_enc"] == cipher_before

    # ③ 编辑改了口令 → True
    edit(password="换过的口令-2")
    assert flags("update_instance") == [False, True]
    cipher_after_change = _instance_row(alpha, instance_id)["password_enc"]
    assert cipher_after_change != cipher_before

    # ④ 勾「清空」（原本有口令）→ True
    edit(password="", clear_password="1")
    assert flags("update_instance") == [False, True, True]
    assert _instance_row(alpha, instance_id)["password_enc"] == ""

    # ⑤ 勾「清空」（原本就没口令）→ False
    edit(password="", clear_password="1")
    assert flags("update_instance") == [False, True, True, False]
    assert _instance_row(alpha, instance_id)["password_enc"] == ""

    # 整段跑完只有这 5 条审计动作（没有别的写操作混进来，flags 的下标才可信）
    assert len(update_audit()) == 4


@pytest.mark.parametrize(
    "needle",
    ["plaintext_before", "plaintext_after", "cipher_before", "cipher_after"],
)
def test_audit_details_never_contain_the_plaintext_password(server_client, world, needle):
    """**参数化全表扫描**：任何审计行的 ``detail_json`` 都不含明文口令，也不含密文。

    造实例（口令 P1）→ 改一次口令（P2）→ 留空保存一次 → 批量 → 删除，然后扫**整张审计表**。
    四个参数分别搜：第一次的明文 / 第二次的明文 / 第一次写入的密文 / 第二次写入的密文。
    ``detail`` 只允许 ``password_changed`` 这类**布尔结构事实**（Task 15 第 2 条的硬要求）。
    """
    alpha = world["alpha"]
    first, second = "审计口令-甲-9f3a", "审计口令-乙-71c2"
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    server_client.post(
        _list_url(alpha), data={"csrf_token": token, **_form(name="缓存系统-审计", password=first)},
        follow_redirects=False,
    )
    instance_id = _instances_of(alpha)[0]["id"]
    first_cipher = _instance_row(alpha, instance_id)["password_enc"]

    server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={"csrf_token": token, **_form(name="缓存系统-审计", password=second)},
        follow_redirects=False,
    )
    second_cipher = _instance_row(alpha, instance_id)["password_enc"]
    assert first_cipher != second_cipher

    server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={"csrf_token": token, **_form(name="缓存系统-审计", password="")},
        follow_redirects=False,
    )
    server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable", "instance_id": [instance_id]},
        follow_redirects=False,
    )
    server_client.post(
        f"{_list_url(alpha)}/{instance_id}/delete", data={"csrf_token": token},
        follow_redirects=False,
    )

    secret = {
        "plaintext_before": first,
        "plaintext_after": second,
        "cipher_before": first_cipher,
        "cipher_after": second_cipher,
    }[needle]
    rows = _audit_rows()
    assert rows, "没有审计行，扫描无意义"
    for row in rows:
        assert secret not in row["detail_json"], (
            f"审计 {row['action']} 的 detail 泄露了 {needle}"
        )


def test_failed_form_is_not_audited(server_client, world):
    """校验失败 / 重名 / CSRF：没有动作发生 ⇒ 不插审计。"""
    alpha = world["alpha"]
    _make_instance(alpha, "缓存系统-已有")
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    before = _audit_actions()

    bad = server_client.post(
        _list_url(alpha),
        data={"csrf_token": token, **_form(name="坏实例", host="", password=PASSWORD)},
        follow_redirects=False,
    )
    assert bad.status_code == 200
    duplicate = server_client.post(
        _list_url(alpha),
        data={"csrf_token": token, **_form(name="缓存系统-已有", password=PASSWORD)},
        follow_redirects=False,
    )
    assert duplicate.status_code == 200
    csrf_bad = server_client.post(
        _list_url(alpha), data={"csrf_token": "nope", **_form(password=PASSWORD)},
        follow_redirects=False,
    )
    assert csrf_bad.status_code == 400
    assert _audit_actions() == before


# ---------- 10. 编辑稳定性 / 转义 ----------


def test_edit_does_not_change_id(server_client, world):
    """编辑整行覆盖，但 ``id`` / ``created_at`` / 编辑页 URL 全部稳定。"""
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-原", host="10.0.0.1", port=3306)
    before = _instance_row(alpha, instance_id)

    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/{instance_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            **_form(
                name="缓存系统-新",
                kind="doris",
                host="10.0.0.8",
                port="9031",
                database="analytics",
                timeout_seconds="3",
                enabled="1",
                note="改过",
            ),
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == _list_url(alpha)

    after = _instance_row(alpha, instance_id)
    assert after["id"] == before["id"]
    assert after["created_at"] == before["created_at"]
    assert after["project_id"] == alpha
    assert (after["name"], after["kind"], after["host"], after["port"]) == (
        "缓存系统-新",
        "doris",
        "10.0.0.8",
        9031,
    )
    assert after["timeout_seconds"] == 3.0
    assert after["database"] == "analytics"
    assert after["note"] == "改过"
    # 密码留空 → 密文没动（整行覆盖不含密码列）
    assert after["password_enc"] == before["password_enc"]


def _assert_only_theme_script(html: str, *, extra_scripts: int = 0) -> None:
    """整页只允许 base.html 的两段**第一方**主题脚本 + 页面自带的固定第一方脚本。

    2026-11-12 起 base.html 有 ``<head>`` 防 FOUC 脚本 + 尾部切换器各一段；
    2026-11-16 起表单页（``instance_form.html``）自带一段固定防抖脚本（``extra_scripts=1``，
    零 Jinja 插值）。XSS 守卫语义不变：任何被注入的 ``<script``（用户 payload 走了
    ``|safe``、模板新加脚本……）都会让计数超出预期而变红。
    """
    assert html.count("<script") == 2 + extra_scripts, (
        f"页面 <script 数量异常（疑似注入）：{html.count('<script')}"
    )
    assert html.count('try{if(localStorage.getItem("iims-theme")') == 1, "缺少 head 防FOUC 主题脚本"
    assert html.count("/* 主题切换") == 1, "缺少尾部主题切换脚本"


def test_free_text_fields_are_escaped(server_client, world):
    """名称 / 备注里的 ``'`` ``"`` ``>`` ``{{`` 走模板 autoescape，不产生可执行标记。"""
    alpha = world["alpha"]
    payload = "\"> <script>alert(1)</script> {{7*7}}"
    instance_id = _make_instance(alpha, "转义系统-基线", note=payload)
    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200
    _assert_only_theme_script(page.text)
    assert "{{7*7}}" not in page.text
    row = _row_by_id(page.text, instance_id)
    assert row["name"] == "转义系统-基线"
    # 「备注」不显示在列表上（无泄露面）；编辑表单里也必须转义
    form = server_client.get(f"{_list_url(alpha)}/{instance_id}/edit")
    _assert_only_theme_script(form.text, extra_scripts=1)  # 表单页自带固定防抖脚本
    assert "&#39;" in form.text or "&#34;" in form.text


#: 模板自己写死的两个内联 confirm（**固定中文、零 Jinja 插值**，见 Task 10 评审 F1 与
#: Task 12 评审修复 F1）：它们是本页唯一允许出现的内联事件处理器。任何**多出来的**
#: （尤其是 ``aria-label`` 被 ``|safe`` 打破口后注入的 ``onerror=``）都会让断言红；
#: 集合相等也顺带证明两个确认框**依然存在**（F1 要求"保留现有 UX"，不是删掉了事）。
ALLOWED_INLINE_HANDLERS = {
    ("form", "onsubmit", "return confirm('确定删除该数据库巡检？该操作不可恢复。');"),
    ("button", "onclick", "return confirm('确定删除所选数据库巡检？该操作不可恢复。');"),
}


@pytest.mark.parametrize(
    "payload,escaped",
    [
        ("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ("\"'><img src=x onerror=alert(1)>", "&lt;img src=x onerror=alert(1)&gt;"),
    ],
    ids=["script", "img-onerror"],
)
def test_list_name_column_and_aria_label_are_autoescaped(server_client, world, payload, escaped):
    """**名称列**（本页最显眼的输出面）必须走 autoescape，不能产生可执行标记。

    评审实测缺口：原 ``test_free_text_fields_are_escaped`` 只把 payload 放在 ``note`` 上，
    而 ``note`` **不显示在列表**（只在编辑表单）——给 ``project_instances.html`` 的
    ``{{ row.name }}`` 加 ``|safe``，本模块照样 45 passed 全绿。所以这里把 payload 放进
    **名称**，覆盖它出现的每一个位置：``td.instance-name``（文本）、选择框的 ``aria-label``
    （**属性位置**——最容易被 ``|safe`` 打破口的地方）、以及分组标题 ``.tag``
    （``system_of(name)`` 从名称派生，名称带 ``-`` 让标题也带上 payload）。
    """
    alpha = world["alpha"]
    instance_id = _make_instance(alpha, payload + "-主库")
    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200

    # 正向：payload 真的渲染了，且是**转义后**的形态（不是被静默丢掉，那样断言语义就空了）
    assert escaped in page.text, f"名称列没出现转义后的 payload：{escaped!r}"
    # 反向：整页除第一方主题脚本外没有可执行形态（裸 <script / 裸 <img / onerror 注入）
    _assert_only_theme_script(page.text)
    assert "<img" not in page.text, "名称列出现可执行的 <img>"
    handlers = inline_event_handlers(page.text)
    assert set(handlers) == ALLOWED_INLINE_HANDLERS, (
        f"内联事件处理器集合与模板里的两个固定 confirm 不一致（多出来的就是注入的）：{handlers}"
    )
    assert payload not in page.text, "payload 原样出现在页面上（某个插值加了 |safe？）"

    row = _row_by_id(page.text, instance_id)
    label = re.search(r'aria-label="([^"]*)"', row["body"])
    assert label, "数据行应有 aria-label 选择框"
    assert not set(label.group(1)) & {'"', "'", "<", ">"}, (
        f"aria-label 属性值里出现裸的引号/尖括号：{label.group(1)!r}"
    )


def test_edit_form_context_carries_no_password_material(server_client, world, monkeypatch):
    """编辑表单的**模板上下文**里没有 ``password_enc``，也没有 ``DbInstance`` 本体。

    **评审实测的事实**：``_form_page`` 原来把整只 ``DbInstance`` 递进模板上下文（模板当时
    只用 ``instance.id``，所以**没有实际泄露**），但模块 docstring 声称"``password_enc``
    从不进模板上下文"因此只对列表页成立。响应体断言（``test_password_never_appears_in_any_response``）
    挡不住"上下文里有密文、只是模板暂时没渲染"这类将来会变成泄露的东西——所以这条**在渲染层
    抓上下文**：把 ``routes_instances.render`` 换成记账的 spy，直接检查传进模板的字典。

    顺带钉住"换成小 dict 之后模板仍然工作"：编辑表单的 ``action`` 必须指向这一行。
    """
    from iims_server.web import routes_instances

    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "缓存系统-主库", password=PASSWORD)
    ciphertext = _instance_row(alpha, instance_id)["password_enc"]
    assert ciphertext.startswith("v1.")

    captured: dict = {}
    original_render = routes_instances.render

    def spy_render(request, name, **context):
        captured.update(context)
        return original_render(request, name, **context)

    monkeypatch.setattr(routes_instances, "render", spy_render)
    _login_as(server_client, "alice")
    page = server_client.get(f"{_list_url(alpha)}/{instance_id}/edit")
    assert page.status_code == 200

    # 非空跑：spy 必须真的抓到上下文（否则"没抓到也算过"）
    assert captured, "没抓到模板上下文，spy 失效"
    assert "password_enc" not in captured
    assert not any(hasattr(value, "password_enc") for value in captured.values()), (
        "模板上下文里仍有带 password_enc 的对象（DbInstance 本体）"
    )
    assert ciphertext not in repr(captured), "上下文里出现了这一行的密文"
    # 密文也不该出现在响应体里（与上面那条互补：这条是"渲染后"的兜底）
    assert ciphertext not in page.text and "password_enc" not in page.text
    # 小 dict 之后模板照样拿得到 id：编辑表单的 action 指向这一行
    assert f'action="/projects/{alpha}/instances/{instance_id}/edit"' in page.text


def test_project_detail_links_to_instances(server_client, world):
    """详情页的「数据库实例」入口必须指向 ``/projects/{project_id}/instances``。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    detail = server_client.get(f"/projects/{alpha}")
    assert detail.status_code == 200
    assert f'href="/projects/{alpha}/instances"' in detail.text


# ---------- 连通性测试（POST .../instances/test，不落库、不记审计） ----------


def _stub_connectivity(result):
    """构造一个替代 ``core_db_checkers.check_db_connectivity`` 的桩（记录调用 + 固定返回）。"""
    def probe(instance, **kwargs):
        probe.captured = {"instance": instance, "kwargs": kwargs}
        return result

    probe.captured = {}
    return probe


def test_instance_test_success_banner_and_no_writes(server_client, world, monkeypatch):
    """成功横幅带版本号；探测按**表单**值（端口留空 = 类型默认）；不落库、无审计。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    audit_before = _audit_actions()

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="ok", elapsed_ms=45.0, version="8.0.36", messages=[],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={"csrf_token": token, "instance_id": "", **_form()},
    )
    assert response.status_code == 200
    assert "连通性测试成功" in response.text
    assert "服务器版本 8.0.36" in response.text
    assert "耗时 45 ms" in response.text
    # 探测按表单值：host 来自表单、端口留空 = 类型默认 3306
    probe_instance = stub.captured["instance"]
    assert probe_instance.host == "10.0.0.5"
    assert probe_instance.port == 3306
    assert probe_instance.kind == "mysql"
    # 不落库、无审计
    assert _instances_of(alpha) == []
    assert _audit_actions() == audit_before
    # 表单页自带固定防抖脚本（XSS 计数守卫，见 _assert_only_theme_script）
    _assert_only_theme_script(response.text, extra_scripts=1)


def test_instance_test_failure_banner_shows_core_messages(server_client, world, monkeypatch):
    """失败横幅直接上屏 core 的中文 messages；同样不落库。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="fail", elapsed_ms=12.0, version="",
            messages=["连接被拒绝：Connection refused"],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={"csrf_token": token, "instance_id": "", **_form()},
    )
    assert response.status_code == 200
    assert "连通性测试失败" in response.text
    assert "连接被拒绝：Connection refused" in response.text
    assert _instances_of(alpha) == []


def test_instance_test_edit_empty_password_uses_saved(server_client, world, monkeypatch):
    """编辑页密码留空 = 用**已保存**的口令测试（解密 AAD = (行 id, slug)）；行零变化。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "编辑留空-用已存密码", password="SavedPass123")
    before = _instance_row(alpha, instance_id)
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="ok", elapsed_ms=30.0, version="8.0.36", messages=[],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": instance_id,
            **_form(name="编辑留空-用已存密码", host="10.9.9.9"),
        },
    )
    assert response.status_code == 200
    assert "连通性测试成功" in response.text
    assert stub.captured["instance"].password == "SavedPass123"
    assert stub.captured["instance"].host == "10.9.9.9"  # 其余字段同样按表单值
    # 行零变化
    assert _instance_row(alpha, instance_id) == before


def test_instance_test_edit_new_password_uses_input(server_client, world, monkeypatch):
    """编辑页密码框非空 = 按**输入值**测（不落库）；清空勾选 = 不带口令测。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "编辑改密-按输入测", password="SavedPass123")
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="ok", elapsed_ms=30.0, version="", messages=[],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    with_new = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": instance_id,
            **_form(name="编辑改密-按输入测", password="NewPass456"),
        },
    )
    assert with_new.status_code == 200
    assert stub.captured["instance"].password == "NewPass456"
    # 行里的密文没动（测试不落库）
    assert _decrypt(alpha, _instance_row(alpha, instance_id)) == "SavedPass123"

    cleared = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": instance_id,
            **_form(name="编辑改密-按输入测", password="NewPass456", clear_password="1"),
        },
    )
    assert cleared.status_code == 200
    assert stub.captured["instance"].password == ""  # 显式清空优先：不带口令测


def test_instance_test_edit_saved_password_not_set_proceeds_empty(server_client, world, monkeypatch):
    """行里本就没存口令 + 编辑留空 = 按"不带口令"测（与保存后的实际状态一致），不报错。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "从未设密-空着测")  # password 默认 ""
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="ok", elapsed_ms=20.0, version="", messages=[],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": instance_id,
            **_form(name="从未设密-空着测"),
        },
    )
    assert response.status_code == 200
    assert "连通性测试成功" in response.text
    assert stub.captured["instance"].password == ""


def test_instance_test_edit_saved_password_unreadable_shows_error(server_client, world, monkeypatch):
    """密钥不可读 + 编辑留空 → 200 中文报错，提示先输入密码；**不发起探测**。"""
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    instance_id = _make_instance(alpha, "密钥坏-留空测", password="SavedPass123")
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def unexpected(*args, **kwargs):
        raise AssertionError("密码不可读时不应发起探测")

    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", unexpected)
    monkeypatch.setattr(mod.secretstore, "load_master_key", lambda: None)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": instance_id,
            **_form(name="密钥坏-留空测"),
        },
    )
    assert response.status_code == 200
    assert "已保存的密码不可读" in response.text
    assert PASSWORD_UNREADABLE_LABEL in response.text


def test_instance_test_create_password_uses_input(server_client, world, monkeypatch):
    """新建页密码框非空 = 按输入值测（口令不回填、不落库）。"""
    from iims_server.core import db_checkers as core_db_checkers
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_connectivity(
        core_db_checkers.DbConnectivityResult(
            verdict="ok", elapsed_ms=25.0, version="7.2.4", messages=[],
        )
    )
    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={"csrf_token": token, "instance_id": "", **_form(password="TypedPass789")},
    )
    assert response.status_code == 200
    assert stub.captured["instance"].password == "TypedPass789"
    # 口令不回填
    assert 'name="password" value=""' in response.text
    assert "TypedPass789" not in response.text


def test_instance_test_empty_host_shows_error(server_client, world, monkeypatch):
    """主机为空 → 200 中文错误，不发起探测。"""
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def unexpected(*args, **kwargs):
        raise AssertionError("主机为空时不应发起探测")

    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", unexpected)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={"csrf_token": token, "instance_id": "", **_form(host="")},
    )
    assert response.status_code == 200
    assert "主机不能为空" in response.text


def test_instance_test_port_out_of_range_shows_error(server_client, world, monkeypatch):
    """端口越界（99999）→ 200 中文错误（与 core 校验同一句文案），不发起探测。"""
    from iims_server.web import routes_instances as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def unexpected(*args, **kwargs):
        raise AssertionError("端口越界时不应发起探测")

    monkeypatch.setattr(mod.core_db_checkers, "check_db_connectivity", unexpected)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={"csrf_token": token, "instance_id": "", **_form(port="99999")},
    )
    assert response.status_code == 200
    assert "端口必须是 1~65535 的整数" in response.text


def test_instance_test_unknown_instance_id_is_404(server_client, world):
    """``instance_id`` 不存在 → 与既有口径一致的 404 页。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "instance_id": "no-such-instance",
            **_form(),
        },
    )
    assert response.status_code == 404


# ---------- 慢 SQL 分析窗口（2026-11-22，全局 app_setting） ----------


class TestSlowSqlWindow:
    """「数据库巡检」页的全局窗口配置：GET 展示 + POST 保存 + 闭集校验 + 审计。"""

    def test_page_shows_card_with_three_options(self, server_client, login, world):
        login("alice", PASSWORD)
        page = server_client.get(f"/projects/{world['alpha']}/instances")
        assert page.status_code == 200
        assert "慢 SQL 分析窗口" in page.text
        assert "全局配置" in page.text
        # 三个选项与默认选中值（默认 7d）
        for option in ("今天", "近 7 天", "近 30 天"):
            assert option in page.text
        assert 'value="7d" selected' in page.text

    def test_save_updates_global_setting_and_audits(
        self, server_client, login, world, server_app
    ):
        login("alice", PASSWORD)
        page = server_client.get(f"/projects/{world['alpha']}/instances")
        csrf = extract_csrf(page.text)
        resp = server_client.post(
            f"/projects/{world['alpha']}/instances/slow-sql-window",
            data={"window": "30d", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "window=saved" in resp.headers["location"]

        from iims_server import db, paths
        conn = db.connect(paths.db_file())
        assert settings_dao.get(conn, "slow_sql_window") == "30d"
        row = conn.execute(
            "SELECT action, project_id, detail_json FROM audit_log "
            "WHERE action = 'set_slow_sql_window' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        conn.close()
        assert row is not None
        # 全局动作：project_id 留空（对一切项目生效，不挂在单个项目名下）
        assert row["project_id"] == ""
        detail = json.loads(row["detail_json"])
        assert detail["key"] == "slow_sql_window" and detail["value"] == "30d"

    def test_save_rejects_unknown_value_without_touching_setting(
        self, server_client, login, world
    ):
        login("alice", PASSWORD)
        csrf = extract_csrf(server_client.get(f"/projects/{world['alpha']}/instances").text)
        resp = server_client.post(
            f"/projects/{world['alpha']}/instances/slow-sql-window",
            data={"window": "365d", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "window=bad" in resp.headers["location"]
        page = server_client.get(f"/projects/{world['alpha']}/instances?window=bad")
        assert "无效的慢 SQL 分析窗口值" in page.text
        from iims_server import db, paths
        conn = db.connect(paths.db_file())
        assert settings_dao.get(conn, "slow_sql_window") == "7d", "坏值绝不落库"
        conn.close()

    def test_viewer_sees_readonly_card_without_form(
        self, server_client, login, world
    ):
        login("bob", PASSWORD)
        page = server_client.get(f"/projects/{world['beta']}/instances")
        assert page.status_code == 200
        assert "慢 SQL 分析窗口" in page.text
        assert "修改需要数据库巡检管理权限" in page.text
        assert "slow-sql-window" not in page.text.split("当前分析窗口")[1], (
            "viewer 页面不得渲染保存表单"
        )

    def test_global_effect_crosses_projects(self, server_client, login, world):
        """全局语义：在 alpha 改，gamma 读到同一个值（同一 app_setting 键）。"""
        login("alice", PASSWORD)
        csrf = extract_csrf(server_client.get(f"/projects/{world['alpha']}/instances").text)
        server_client.post(
            f"/projects/{world['alpha']}/instances/slow-sql-window",
            data={"window": "today", "csrf_token": csrf},
            follow_redirects=False,
        )
        page = server_client.get(f"/projects/{world['gamma']}/instances")
        assert 'value="today" selected' in page.text
