# tests/test_server_web_targets.py
"""HTTP 检查项页面：``/projects/{project_id}/targets``（列表 + 增改删 + 批量）。

四条与 Task 10 一致的口径：无能力 / 越权 → **404**（HTML，且越权、不存在项目、
不属于本项目的 ``target_id`` 三者**字节一致** ⇒ 无存在性 oracle）；CSRF → **400**；
表单校验失败 → **200** 原地重渲染 + 中文 error + **回填用户输入**；成功 → **303**。

**权限（Task 11 表）**：列表 = ``require_project(VIEW_REPORTS)``；增 / 改 / 删 / 批量 =
``require_project(EDIT_PROJECT)``。

**分组**：按 DAO 持久化的 ``http_target.system`` 列（写入时由 ``core.system_of(name)`` 派生），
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
from iims_server.core import models as core_models  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf, inline_event_handlers  # noqa: E402

PASSWORD = "Secret123456"

#: 本模块**全部** POST 路由（路径模板；``{pid}``/``{tid}`` 由用例填真实值）。
#: 下面 ``test_post_route_table_covers_every_targets_post_route`` 扫 ``router.routes`` 证明这张表是全量。
POST_ROUTES = [
    ("target_create", "/projects/{pid}/targets"),
    ("target_edit", "/projects/{pid}/targets/{tid}/edit"),
    ("target_delete", "/projects/{pid}/targets/{tid}/delete"),
    ("target_batch", "/projects/{pid}/targets/batch"),
    ("target_test", "/projects/{pid}/targets/test"),
]


# ---------- 夹具与助手 ----------


@pytest.fixture
def world(server_app, server_admin):
    """两用户三项目（超管 ``root`` 由 ``server_admin`` 另建）：

    - ``alice`` 是 ``alpha`` 与 ``gamma`` 的项目管理员（``EDIT_PROJECT``，没有全局能力）；
    - ``bob`` 是 ``beta`` 的只读访客（能看不能写）。

    ``gamma`` 是**同一个人有两个项目**的场景：跨项目 ``target_id`` 的 IDOR 用例必须在这种
    情况下才可判别——只挂在"对 beta 完全无授权"上的话，``scope`` 本身就会挡住，路由即使
    忽略路径里的 ``project_id`` 也测不出来（该 mutation 见偏差记录的第 ⑤ 条）。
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


def _make_target(slug: str, name: str, *, url: str = "", **overrides) -> str:
    """直接走 DAO 造一条检查项（页面用例的夹具数据），返回 ``target_id``。"""
    conn = db.connect(paths.db_file())
    try:
        row = targets_dao.create(
            all_scope(),
            conn,
            slug,
            name=name,
            url=url or f"https://t{uuid.uuid4().hex[:8]}.example.com/",
            expected_status=overrides.get("expected_status"),
            timeout_seconds=overrides.get("timeout_seconds", 5.0),
            skip_verify=overrides.get("skip_verify", True),
            enabled=overrides.get("enabled", True),
            note=overrides.get("note", ""),
        )
        return row.id
    finally:
        conn.close()


def _rows_of(slug: str) -> list[dict]:
    """该项目的检查项原始列（排序与页面同源：``ORDER BY system, name``）。"""
    conn = db.connect(paths.db_file())
    try:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM http_target WHERE project_id = ? ORDER BY system, name", (slug,)
            ).fetchall()
        ]
    finally:
        conn.close()


def _row_of(slug: str, target_id: str) -> dict | None:
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT * FROM http_target WHERE project_id = ? AND id = ?", (slug, target_id)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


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


# ---------- 页面结构解析（用模板标记断言，不断言整页字符串） ----------

_TR_RE = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.S)
_SYSTEM_RE = re.compile(r'data-system="([^"]*)"')
_TARGET_ID_RE = re.compile(r'data-target-id="([^"]*)"')
_NAME_RE = re.compile(r'<td class="target-name">(.*?)</td>', re.S)
_GROUP_CELL_RE = re.compile(r'<th[^>]*colspan="(\d+)"[^>]*scope="colgroup"', re.S)
#: 数据行的每个 ``<td>``（本页的 td 不嵌套，非贪婪够用）；按列序取"选择格 / 操作格"。
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S)


def _rows(page_text: str) -> list[dict]:
    """把表格里的 ``<tr>`` 解析成结构化行：分组行 / 数据行。

    只认模板里的**分组标记**（``class="group-row"`` + ``data-group-row="1"``）与行标记
    （``data-target-id`` / ``td.target-name``），不靠"整页字符串包含"来断言。
    """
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
        elif "data-target-id=" in attrs:
            target_id = _TARGET_ID_RE.search(attrs).group(1)
            name_match = _NAME_RE.search(body)
            parsed.append(
                {
                    "kind": "row",
                    "system": system,
                    "id": target_id,
                    "name": html.unescape(name_match.group(1).strip()) if name_match else None,
                    "body": body,
                }
            )
    return parsed


def _groups(page_text: str) -> list[dict]:
    """``[{"system": ..., "rows": [name, ...]}, ...]``，按页面顺序。"""
    groups: list[dict] = []
    for row in _rows(page_text):
        if row["kind"] == "group":
            groups.append({"system": row["system"], "rows": [], "body": row["body"], "colspan": row["colspan"]})
        else:
            assert groups, "出现了没有分组标题的数据行"
            assert row["system"] == groups[-1]["system"], "数据行列的 system 与所在分组不一致"
            groups[-1]["rows"].append(row["name"])
    return groups


def _list_url(slug: str) -> str:
    return f"/projects/{slug}/targets"


def _row_by_id(page_text: str, target_id: str) -> dict:
    """按 ``data-target-id`` 取数据行（找不到就响亮失败，别让 ``next()`` 的 ``StopIteration`` 当护栏）。"""
    matches = [
        row for row in _rows(page_text) if row["kind"] == "row" and row["id"] == target_id
    ]
    assert len(matches) == 1, f"页面上应有且仅有一条 data-target-id={target_id} 的数据行"
    return matches[0]


def _cells(row: dict) -> list[str]:
    """数据行的各 ``<td>`` 内容，按列序（列数与表头一致时 len == 8）。"""
    return _TD_RE.findall(row["body"])


# ---------- 1. 列表：按 system 分组 + 组内按 name 排序 + 分组行不可操作 ----------


def test_list_groups_by_system_and_orders(server_client, world):
    """3 个系统（含"未分组"）→ 断言分组顺序、组内顺序、分组行的"只读"结构。

    顺序口径是 ``ORDER BY system, name``（SQLite 字节序），所以真实期望由 Python 的
    ``sorted`` 现算，不写死中文排序（那会把"顺序变了"误报成"字节序不一样"）。
    """
    alpha = world["alpha"]
    _make_target(alpha, "乙系统-二号")
    _make_target(alpha, "乙系统-一号")
    _make_target(alpha, "甲系统-唯一")
    _make_target(alpha, "无分隔符目标")  # → system_of() = 未分组
    ungrouped = core_models.system_of("无分隔符目标")

    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200

    groups = _groups(page.text)
    assert [group["system"] for group in groups] == sorted(["乙系统", "甲系统", ungrouped])
    assert [group["rows"] for group in groups] == [
        ["乙系统-一号", "乙系统-二号"],
        ["无分隔符目标"],
        ["甲系统-唯一"],
    ]
    # 每个系统恰好一个分组行（没有重复标题、也没有漏掉）
    assert len(groups) == 3

    # 分组行"只显示不可操作"：结构上没有任何可交互控件，只有 colspan 标题格 + .tag
    for group in groups:
        body = group["body"]
        for forbidden in ("<input", "<button", "<form", "<select", "<a "):
            assert forbidden not in body, f"分组行里出现了 {forbidden}"
        assert 'class="tag"' in body
        assert group["colspan"] == 8
    # 数据行才带 checkbox（供批量操作）
    data_rows = [row for row in _rows(page.text) if row["kind"] == "row"]
    assert data_rows and all("<input" in row["body"] for row in data_rows)


def test_grouping_follows_persisted_system_column(server_client, world):
    """分组只认持久化的 ``http_target.system`` 列，**不在页面层重新派生**。

    直接改库把 ``system`` 与 ``name`` 弄成不一致（DAO 正常写入时两者永远一致）：
    页面若偷懒写 ``system_of(target.name)``，就会把这条归到「甲系统」而不是库里那个值。
    """
    alpha = world["alpha"]
    target_id = _make_target(alpha, "甲系统-门户")
    conn = db.connect(paths.db_file())
    conn.execute(
        "UPDATE http_target SET system = ? WHERE id = ?", ("人工改过的系统", target_id)
    )
    conn.commit()
    conn.close()

    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    groups = _groups(page.text)
    assert [group["system"] for group in groups] == ["人工改过的系统"]
    assert groups[0]["rows"] == ["甲系统-门户"]


def test_rename_moves_the_row_to_the_new_system_group(server_client, world):
    """**web 层端到端**：把名称从「甲系统-一」改成「乙系统-二」→ 重新 GET 列表页，
    该行出现在**「乙系统」分组**下（旧的「甲系统」分组随之消失）。

    与上面那条互补：那条钉"库列与名称不一致时**不重算**"，这条钉"改名后分组**跟着库列走**"
    ——两条合起来才说明页面只认持久化列（DAO 写入时用 ``core.system_of(name)`` 派生）。
    只测 DAO 派生不够：这里要的是"页面刷新后真的换了组"的观测证据。
    """
    alpha = world["alpha"]
    target_id = _make_target(alpha, "甲系统-一", url="https://a.example.com/")
    _login_as(server_client, "alice")

    before = _groups(server_client.get(_list_url(alpha)).text)
    assert [group["system"] for group in before] == ["甲系统"]
    assert before[0]["rows"] == ["甲系统-一"]

    renamed = server_client.post(
        f"{_list_url(alpha)}/{target_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            "name": "乙系统-二",
            "url": "https://a.example.com/",
            "expected_status": "",
            "timeout_seconds": "5",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert renamed.status_code == 303
    assert _row_of(alpha, target_id)["system"] == "乙系统"  # 持久化列已随名称派生

    after = _groups(server_client.get(_list_url(alpha)).text)
    assert [group["system"] for group in after] == ["乙系统"]
    assert after[0]["rows"] == ["乙系统-二"]


# ---------- 2. 新建默认值与 core 一致 ----------


def test_create_target_defaults_match_core(server_client, world):
    """不填 ``expected_status`` → ``None``（页面显示「任意 2xx」）；``skip_verify`` 勾/不勾两个方向。

    ``skip_verify`` 的默认必须与 core 的 ``Target.skip_verify=True`` 一致：新建表单渲染为**勾选**；
    未勾选（浏览器根本不发这个字段）= **False**，勾选 = True。
    """
    alpha = world["alpha"]
    _login_as(server_client, "alice")

    form = server_client.get(f"{_list_url(alpha)}/new")
    assert form.status_code == 200
    assert re.search(r'name="skip_verify"[^>]*checked', form.text), "新建表单的 skip_verify 必须默认勾选"
    assert re.search(r'name="enabled"[^>]*checked', form.text)

    token = _csrf(server_client)
    created = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            "name": "门户系统-首页",
            "url": "https://portal.example.com/",
            "expected_status": "",  # 留空 = 期望任意 2xx
            "timeout_seconds": "",  # 留空 = core 默认 5 秒
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    assert created.headers["location"] == _list_url(alpha)

    rows = _rows_of(alpha)
    assert len(rows) == 1
    assert rows[0]["expected_status"] is None
    assert rows[0]["timeout_seconds"] == 5.0
    assert rows[0]["skip_verify"] == 1
    assert rows[0]["system"] == "门户系统"

    page = server_client.get(_list_url(alpha))
    assert '<td class="expected-status">任意 2xx</td>' in page.text

    # 方向二：不勾 skip_verify（浏览器不送该字段）→ False
    second = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            "name": "门户系统-接口",
            "url": "https://api.example.com/",
            "expected_status": "204",
            "timeout_seconds": "2.5",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert second.status_code == 303
    stored = {row["name"]: row for row in _rows_of(alpha)}["门户系统-接口"]
    assert stored["skip_verify"] == 0
    assert stored["expected_status"] == 204
    assert stored["timeout_seconds"] == 2.5
    # 期望状态码非空时列表显示原值，而不是「任意 2xx」
    assert '<td class="expected-status">204</td>' in server_client.get(_list_url(alpha)).text


# ---------- 3. 校验失败：200 + 中文 + 回填 ----------


def test_validation_error_rerenders_with_200_and_keeps_input(server_client, world):
    """非法 URL → **200** 原地重渲染 + 中文 error，且用户输入**回填**（表单不清空）。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": _csrf(server_client),
            "name": "坏目标",
            "url": "ftp://bad.example.com/",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "备注也要留着",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200, "表单校验失败必须是 200 重渲染，不是 303/400/500"
    assert "URL 必须以 http:// 或 https:// 开头" in response.text
    assert 'value="坏目标"' in response.text
    assert 'value="ftp://bad.example.com/"' in response.text
    assert 'value="备注也要留着"' in response.text
    assert _rows_of(alpha) == []


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("expected_status", "两百", "期望状态码必须是 100~599 的整数"),
        ("expected_status", "700", "期望状态码必须是 100~599 的整数"),
        ("timeout_seconds", "五秒", "超时时间必须大于 0 秒"),
        ("timeout_seconds", "0", "超时时间必须大于 0 秒"),
        # 非有限值：``float("nan"/"inf")`` 都能解析成功，而 ``core.validate_target`` 的
        # ``timeout <= 0`` 对 nan 判 False **会放行**。删掉路由层的 ``math.isfinite`` 后实测：
        # ``nan`` → sqlite3 把 NaN 存成 NULL、撞 ``timeout_seconds REAL NOT NULL`` ⇒
        # IntegrityError（生产 500）；``inf`` → SQLite 的 REAL 接受 Inf ⇒ **303 + 库里多一行
        # ``inf``**（静默脏数据）。三条参数化分别钉住（``-inf`` 恒被 core 的 ``<=0`` 拦下）。
        ("timeout_seconds", "nan", "超时时间必须大于 0 秒"),
        ("timeout_seconds", "inf", "超时时间必须大于 0 秒"),
        ("timeout_seconds", "-inf", "超时时间必须大于 0 秒"),
    ],
)
def test_non_numeric_and_out_of_range_fields_are_200_chinese(
    server_client, world, field, value, message
):
    """非数字 / 越界 / **非有限**的状态码与超时：**200 中文提示**，绝不 500。

    ``"nan"`` / ``"inf"`` / ``"-inf"`` 是解析会成功、但 core 的校验放行（nan）或 sqlite 存不进
    NOT NULL 列的一类值，必须在路由层收口（解析失败不能漏成 TypeError，也不能漏成 IntegrityError）。
    """
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    data = {
        "csrf_token": _csrf(server_client),
        "name": "参数目标",
        "url": "https://ok.example.com/",
        "expected_status": "",
        "timeout_seconds": "",
        "skip_verify": "1",
        "enabled": "1",
        "note": "",
    }
    data[field] = value
    response = server_client.post(_list_url(alpha), data=data, follow_redirects=False)
    assert response.status_code == 200
    assert message in response.text
    assert f'value="{value}"' in response.text  # 原样回填
    assert _rows_of(alpha) == []


# ---------- 4. 重名：中文 200 ----------


def test_duplicate_name_conflict_is_chinese_200(server_client, world):
    """同项目重名 → **200** + 中文可操作提示，且库里原行**一字未改**。"""
    alpha = world["alpha"]
    _make_target(alpha, "门户系统-首页", url="https://first.example.com/")
    before = _rows_of(alpha)

    _login_as(server_client, "alice")
    response = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": _csrf(server_client),
            "name": "门户系统-首页",
            "url": "https://second.example.com/",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert response.status_code == 200
    assert "同名检查项已存在：门户系统-首页" in response.text
    assert _rows_of(alpha) == before


# ---------- 5. 批量启停 / 删除 ----------


def test_batch_enable_disable_delete(server_client, world):
    """一次 POST 影响多行；回列表页用 ``?batch=<op>&hits=<n>`` 提示命中数。"""
    alpha = world["alpha"]
    ids = [
        _make_target(alpha, "门户系统-一"),
        _make_target(alpha, "门户系统-二"),
        _make_target(alpha, "门户系统-三"),
    ]
    first, second, third = ids
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    disabled = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable", "target_id": [first, second]},
        follow_redirects=False,
    )
    assert disabled.status_code == 303
    assert disabled.headers["location"] == f"{_list_url(alpha)}?batch=disable&hits=2"
    page = server_client.get(disabled.headers["location"])
    assert "已停用 2 条检查项" in page.text
    stored = {row["id"]: row for row in _rows_of(alpha)}
    assert (stored[first]["enabled"], stored[second]["enabled"], stored[third]["enabled"]) == (0, 0, 1)

    enabled = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "enable", "target_id": [first, second]},
        follow_redirects=False,
    )
    assert enabled.headers["location"].endswith("?batch=enable&hits=2")
    assert "已启用 2 条检查项" in server_client.get(enabled.headers["location"]).text
    stored = {row["id"]: row for row in _rows_of(alpha)}
    assert (stored[first]["enabled"], stored[second]["enabled"]) == (1, 1)

    # ``hits`` 是 DAO 的 **SQLite rowcount 语义**：值本来就没变也计入命中。对已经启用的行
    # 再"启用"一次仍是 hits=1（页面文案照实说"命中 1 条"）——想断言"真的变了 N 行"必须比
    # 前后快照，别信 hits；这里就是把这条语义钉一行，免得下一个人把 hits 当"变更行数"用。
    again = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "enable", "target_id": [first]},
        follow_redirects=False,
    )
    assert again.headers["location"] == f"{_list_url(alpha)}?batch=enable&hits=1"
    assert _row_of(alpha, first)["enabled"] == 1

    removed = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "target_id": [first, second]},
        follow_redirects=False,
    )
    assert removed.headers["location"].endswith("?batch=delete&hits=2")
    page = server_client.get(removed.headers["location"])
    assert "已删除 2 条检查项" in page.text
    remaining = _rows_of(alpha)
    assert [row["id"] for row in remaining] == [third]

    # 一个都没勾：不报错，提示命中 0（DAO 对空 id 列表短路返回 0）
    empty = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable"},
        follow_redirects=False,
    )
    assert empty.headers["location"] == f"{_list_url(alpha)}?batch=disable&hits=0"
    assert "已停用 0 条检查项" in server_client.get(empty.headers["location"]).text

    # 未知 op：200 中文提示（闭集合，避免把自由文本反显到页面）
    bogus = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "explode", "target_id": [third]},
        follow_redirects=False,
    )
    assert bogus.status_code == 200
    assert "未知的批量操作" in bogus.text
    assert _rows_of(alpha)[0]["enabled"] == 1


def test_batch_cross_project_id_is_a_noop_like_a_missing_id(server_client, world):
    """批量里的跨项目 ``target_id``：**既不命中也不报错**（303 + hits=0），与"不存在的 id"完全等价。

    **这是对计划字面要求（"跨项目 ``target_id`` → 404"）的显式偏差**（见偏差记录 M-1）：
    批量收到的是一个 id **集合**，"全有或全无"的 404 语义在这里不成立——混合集合里既有本项目的
    行、又有外项目的 id 时，计划没给"整批拒绝还是跳过"的答案。本实现按 ``project_id`` 过滤，
    外项目 id 自然不命中：少一次存在性查询、不引入部分写入语义、也不构成存在性 oracle
    （两种输入的回包与页面都逐字节相同）。这条用例把"no-op + 响应等价 + 零副作用"三件事钉住。
    """
    alpha, gamma = world["alpha"], world["gamma"]
    alpha_target = _make_target(alpha, "甲系统-自己的")
    gamma_target = _make_target(gamma, "丙系统-同僚", url="https://gamma.example.com/")
    alpha_before = _rows_of(alpha)
    gamma_before = _rows_of(gamma)

    _login_as(server_client, "alice")
    token = _csrf(server_client)

    # alice 对 gamma 也有 EDIT —— 所以"被挡下"只可能来自路径里的 project_id，不是 scope
    foreign = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "target_id": [gamma_target]},
        follow_redirects=False,
    )
    missing = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "delete", "target_id": [uuid.uuid4().hex]},
        follow_redirects=False,
    )
    assert foreign.status_code == missing.status_code == 303
    assert foreign.headers["location"] == f"{_list_url(alpha)}?batch=delete&hits=0"
    assert foreign.headers["location"] == missing.headers["location"]
    # 提示页也逐字节相同：跨项目 id 不产生任何"这个 id 存在过"的差异
    assert server_client.get(foreign.headers["location"]).text == server_client.get(
        missing.headers["location"]
    ).text

    # 零副作用：两个项目的行都逐字段未动
    assert _rows_of(alpha) == alpha_before
    assert _rows_of(gamma) == gamma_before
    assert _row_of(gamma, gamma_target) is not None
    assert _row_of(alpha, alpha_target) is not None


def test_batch_with_zero_hits_is_still_audited(server_client, world):
    """``hits=0`` 的批量**照样插一行审计**（``{"op": ..., "hits": 0}``）。

    与 Task 10 的「webhook 留空 = 没动作、不插审计」不同：批量请求本身是一次真实操作请求，
    只是没命中任何行。零命中往往正是"勾错了项目 / 别人刚删了"的痕迹，属于最该留下的那类审计；
    不插的话，"谁在什么时候对着哪个项目发过一次空批量"就永久查无此事。
    """
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": _csrf(server_client), "op": "disable", "target_id": [uuid.uuid4().hex]},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{_list_url(alpha)}?batch=disable&hits=0"

    rows = [row for row in _audit_rows() if row["action"] == "batch_targets"]
    assert len(rows) == 1, "hits=0 的批量也必须留下审计"
    assert rows[0]["project_id"] == alpha
    assert rows[0]["object_type"] == "target"
    assert rows[0]["object_id"] == ""  # 批量没有单一对象
    assert json.loads(rows[0]["detail_json"]) == {"op": "disable", "hits": 0}


# ---------- 6. 只读访客：GET 200 / POST 404 ----------


def test_viewer_cannot_post_but_can_view(server_client, world):
    """``viewer`` 有 ``VIEW_REPORTS``（列表 200）但没有 ``EDIT_PROJECT``（全部 POST 404）。"""
    beta = world["beta"]
    target_id = _make_target(beta, "门户系统-只读")
    before = _rows_of(beta)

    _login_as(server_client, "bob")
    page = server_client.get(_list_url(beta))
    assert page.status_code == 200
    assert "门户系统-只读" in page.text
    # 体验层也不给编辑入口（权限仍由路由依赖兜底）
    assert "新建检查项" not in page.text
    assert "启用所选" not in page.text

    # **计划外新增**的 `GET .../targets/new`（新建表单）同样挂 EDIT_PROJECT：viewer 连表单都
    # 不该拿到（404），而列表页仍是 200（上面的断言）。把它改成 `_REQUIRE_VIEW` 时本断言必须红——
    # 只靠"页面上没有新建入口"钉不住它：GET 一条 URL 不需要页面上的链接。
    new_form = server_client.get(f"{_list_url(beta)}/new")
    assert new_form.status_code == 404, "只读访客不该拿到新建表单（该路由挂 EDIT_PROJECT）"

    token = _csrf(server_client)
    for path, data in (
        (_list_url(beta), {"name": "越权", "url": "https://x.example.com/"}),
        (f"{_list_url(beta)}/{target_id}/edit", {"name": "越权改"}),
        (f"{_list_url(beta)}/{target_id}/delete", {}),
        (f"{_list_url(beta)}/batch", {"op": "delete", "target_id": [target_id]}),
    ):
        response = server_client.post(
            path, data={"csrf_token": token, **data}, follow_redirects=False
        )
        assert response.status_code == 404, f"{path} 没被能力拦下"
    assert _rows_of(beta) == before


def test_viewer_list_row_has_no_checkbox_and_dash_actions(server_client, world):
    """只读访客的**数据行**：选择格没有 checkbox、操作格是「—」，8 列结构保持不变。

    权限由路由依赖兜底（上面那条 POST 用例）；这条钉的是**渲染层**（偏差记录第 8 条）：
    ``can_edit`` 为假时不能把可操作控件渲染出来——否则 viewer 看到的是"点了没用的 checkbox /
    编辑链接"，既误导也会把 csrf_token 白白铺到只读页上。
    把模板里选择格的 ``{% if can_edit %}`` 去掉（checkbox 永远渲染）时本断言必须红。
    """
    beta = world["beta"]
    target_id = _make_target(beta, "门户系统-只读")

    _login_as(server_client, "bob")
    page = server_client.get(_list_url(beta))
    assert page.status_code == 200

    row = _row_by_id(page.text, target_id)
    cells = _cells(row)
    assert len(cells) == 8, "8 列结构必须保持一致（只读也不能少列）"
    assert "<input" not in cells[0], "只读访客的选择格不该有 checkbox"
    assert cells[0].strip() == "", "只读访客的选择格应为空"
    assert cells[-1].strip() == "—", "只读访客的操作格应为「—」而不是空/按钮"
    assert "<a " not in cells[-1] and "<form" not in cells[-1] and "<button" not in cells[-1]


# ---------- 6b. 批量选择（全选 / 计数 / 联动）：渲染层与脚本契约 ----------


def test_batch_bar_and_check_all_render_for_editors(server_client, world):
    """有编辑权：工具栏在**表格上方**、表头有全选、每行 checkbox 都 ``form="batch-form"``。

    「表格上方」不是审美偏好：动作原先在表格底部，行数一多就要先滚到底才能点。
    这里同时钉住三件结构事实：
    1. ``.batch-bar`` 出现在 ``<table`` **之前**（顺序断言，不是"页面上存在"）；
    2. 表头 ``th.col-check`` 里有 ``id="checkAll"`` 且**不带 name**——带 name 会被
       批量表单一起提交，服务端就会收到一个非 ID 的脏值；
    3. 每个数据行 checkbox 都靠 ``form="batch-form"`` 关联到表外表单（避免嵌套表单，
       见 ``test_server_web_nested_forms.py``）。
    """
    alpha = world["alpha"]
    _make_target(alpha, "甲系统-门户")
    _make_target(alpha, "甲系统-接口", url="https://api.example.com/health")
    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200

    html = page.text
    assert 'class="batch-bar"' in html, "缺少批量工具栏"
    assert html.index('class="batch-bar"') < html.index("<table"), "批量工具栏必须在表格上方"

    # 表头全选：有 id、无 name、只渲染一次
    assert html.count('id="checkAll"') == 1
    head = re.search(r'<th class="col-check">(.*?)</th>', html, re.S)
    assert head and 'id="checkAll"' in head.group(1)
    assert 'name="checkAll"' not in html and 'name="target_id" value="__' not in html

    # 行 checkbox：数量等于数据行数（world 夹具可能已预置检查项，故按 data-target-id 行数比对），
    # 且全部关联到表外批量表单。注意按 ``<input type="checkbox"`` 计数——页面脚本里还有一处
    # 字符串形式的 ``'input[name="target_id"]'`` 选择器，裸 count 会把它也算进去。
    row_count = len(re.findall(r'<tr data-target-id="', html))
    assert row_count >= 2
    checkbox_re = r'<input type="checkbox" name="target_id"'
    assert len(re.findall(checkbox_re, html)) == row_count
    assert re.search(checkbox_re + r' value="[^"]+"\s*\n?\s*form="batch-form"', html), (
        "行 checkbox 没有用 form=\"batch-form\" 关联（会退化成嵌套表单）"
    )


def test_batch_script_is_first_party_and_free_of_jinja_interpolation(server_client, world):
    """批量选择脚本必须**零 Jinja 插值**：脚本体内不得出现任何用户可控文本。

    这是本页 XSS 防线的关键一条——脚本是"可执行上下文"，一旦把 ``row.name`` 之类插进去，
    autoescape 也救不了（``</script>`` 闭合标签可以提前结束脚本块）。
    做法：把脚本块整段取出来，断言里面不含任何检查项名称 / URL，且不含模板定界符残留。
    """
    alpha = world["alpha"]
    marker = "ZZ_UNIQUE_NAME_ZZ"
    _make_target(alpha, marker)
    _login_as(server_client, "alice")
    html = server_client.get(_list_url(alpha)).text

    assert BATCH_SELECT_SCRIPT_FINGERPRINT in html, "批量选择脚本缺失"
    script = html.split(BATCH_SELECT_SCRIPT_FINGERPRINT, 1)
    # 从指纹往前找到脚本起始，往后找到结束，取整段
    start = html.rindex("<script", 0, html.index(BATCH_SELECT_SCRIPT_FINGERPRINT))
    end = html.index("</script>", start)
    body = html[start:end]
    assert marker not in body, "脚本里出现了检查项名称（存在注入面）"
    assert "{{" not in body and "{%" not in body, "脚本里残留 Jinja 定界符"
    assert len(script) == 2


def test_viewer_sees_no_batch_bar_and_no_check_all(server_client, world):
    """只读访客：既没有批量工具栏，也没有表头全选（与行 checkbox 的处置一致）。"""
    beta = world["beta"]
    _make_target(beta, "门户系统-只读")
    _login_as(server_client, "bob")
    html = server_client.get(_list_url(beta)).text

    assert 'class="batch-bar"' not in html, "只读访客不该看到批量工具栏"
    assert 'id="checkAll"' not in html, "只读访客不该看到表头全选"
    assert 'name="target_id"' not in html, "只读访客不该看到行 checkbox"
    assert BATCH_SELECT_SCRIPT_FINGERPRINT not in html, "只读访客不该加载批量选择脚本"


# ---------- 7. 非成员 / 不存在项目 / 跨项目 target_id：都是同一个 404 ----------


def test_non_member_404_and_no_existence_oracle(server_client, world):
    """无权限、项目不存在、``target_id`` 不属于本 ``project_id``（IDOR）→ **响应字节一致**。

    三者若长得不一样，就等于给出一个存在性 oracle；这条是 Task 16 第 2/3 条的雏形。

    IDOR 用 **``gamma``**（alice 对 alpha 与 gamma 都是项目管理员）：路由若忽略路径里的
    ``project_id``、改成"在可见项目里按 id 找"，这条就会红。用 beta 测不出来——alice 对 beta
    完全没有授权，``scope`` 本身就会挡住（这是偏差记录第 ⑤ 条 mutation 能证红的前提）。
    """
    alpha, beta, gamma = world["alpha"], world["beta"], world["gamma"]
    beta_target = _make_target(beta, "乙系统-机密")
    gamma_target = _make_target(gamma, "丙系统-同僚", url="https://gamma.example.com/")
    alpha_target = _make_target(alpha, "甲系统-自己的")
    alpha_before = _rows_of(alpha)
    beta_before = _rows_of(beta)
    gamma_before = _rows_of(gamma)

    _login_as(server_client, "alice")
    token = _csrf(server_client)

    unauthorised_project = server_client.get(_list_url(beta))
    missing_project = server_client.get(_list_url("no-such-slug-at-all"))
    assert unauthorised_project.status_code == missing_project.status_code == 404
    assert unauthorised_project.text == missing_project.text
    assert "乙系统-机密" not in unauthorised_project.text

    # IDOR：alice 对 alpha 有 EDIT，但拿的是 **gamma（她也有权）的 target_id**
    foreign_target = server_client.post(
        f"{_list_url(alpha)}/{gamma_target}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    missing_target = server_client.post(
        f"{_list_url(alpha)}/{uuid.uuid4().hex}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert foreign_target.status_code == missing_target.status_code == 404
    assert foreign_target.text == missing_target.text
    # 与"项目本身无权/不存在"也是同一张页
    assert foreign_target.text == unauthorised_project.text

    # GET 编辑表单跨项目同样 404（不是 200 也不是 500）
    foreign_edit = server_client.get(f"{_list_url(alpha)}/{gamma_target}/edit")
    assert foreign_edit.status_code == 404
    assert foreign_edit.text == unauthorised_project.text

    # 零副作用：三个项目的行都一字未动（"行还在"不算数，逐字段比）
    assert _rows_of(alpha) == alpha_before
    assert _rows_of(beta) == beta_before
    assert _rows_of(gamma) == gamma_before
    assert _row_of(alpha, alpha_target) is not None
    assert _row_of(beta, beta_target) is not None


def test_cross_project_edit_does_not_touch_the_other_project_row(server_client, world):
    """跨项目 ``target_id`` 的**写**（edit POST）→ 404 且目标行逐字段不变。

    同样用 **``gamma``**（two-project 场景）：路由忽略路径 ``project_id`` 时这条必须红。
    """
    alpha, gamma = world["alpha"], world["gamma"]
    gamma_target = _make_target(gamma, "丙系统-只读", url="https://secret.example.com/")
    before = _row_of(gamma, gamma_target)

    _login_as(server_client, "alice")
    response = server_client.post(
        f"{_list_url(alpha)}/{gamma_target}/edit",
        data={
            "csrf_token": _csrf(server_client),
            "name": "越权改名",
            "url": "https://evil.example.com/",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "越权备注",
        },
        follow_redirects=False,
    )
    assert response.status_code == 404
    assert _row_of(gamma, gamma_target) == before


# ---------- 8. 每个 POST 都要 CSRF ----------


def test_post_route_table_covers_every_targets_post_route(server_app):
    """非空跑护栏：``POST_ROUTES`` 必须是本模块**全部** POST 路由（不是"我记得的那几条"）。"""
    from iims_server.web import routes_targets

    found = set()
    for route in routes_targets.router.routes:
        if "POST" not in getattr(route, "methods", set()):
            continue
        found.add(
            route.path.replace("{project_id}", "{pid}").replace("{target_id}", "{tid}")
        )
    assert len(found) >= 4, f"扫到的 POST 路由太少，扫描方式可能失效：{found}"
    assert found == {path for _, path in POST_ROUTES}, f"POST_ROUTES 没覆盖全部路由：{found}"


@pytest.mark.parametrize("name,path", POST_ROUTES, ids=[n for n, _ in POST_ROUTES])
def test_csrf_required_on_every_post(server_client, world, name, path):
    """错误 token → **400**（不是 200、不是 303），且没有任何写入。"""
    alpha = world["alpha"]
    target_id = _make_target(alpha, "CSRF 目标")
    before = _rows_of(alpha)

    _login_as(server_client, "alice")
    url = path.format(pid=alpha, tid=target_id)
    response = server_client.post(
        url,
        data={
            "csrf_token": "not-the-token",
            "name": "被 CSRF 挡下",
            "url": "https://x.example.com/",
            "op": "delete",
            "target_id": [target_id],
        },
        follow_redirects=False,
    )
    assert response.status_code == 400, f"{name} 没校验 CSRF"
    assert _rows_of(alpha) == before


# ---------- 9. 四类审计 ----------


def test_audit_records_each_action(server_client, world):
    """create / update / delete / batch 各一行；``detail`` 只记字段名 / op / hits，绝不放值。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    created = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            "name": "门户系统-审计",
            "url": "https://audit.example.com/",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303
    target_id = _rows_of(alpha)[0]["id"]

    edited = server_client.post(
        f"{_list_url(alpha)}/{target_id}/edit",
        data={
            "csrf_token": token,
            "name": "门户系统-审计",
            "url": "https://changed.example.com/",
            "expected_status": "200",
            "timeout_seconds": "9",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert edited.status_code == 303

    batched = server_client.post(
        f"{_list_url(alpha)}/batch",
        data={"csrf_token": token, "op": "disable", "target_id": [target_id]},
        follow_redirects=False,
    )
    assert batched.status_code == 303

    deleted = server_client.post(
        f"{_list_url(alpha)}/{target_id}/delete",
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert deleted.status_code == 303

    actions = _audit_actions()
    for action in ("create_target", "update_target", "delete_target", "batch_targets"):
        assert action in actions, f"缺少审计动作：{action}"

    rows = {
        row["action"]: row
        for row in _audit_rows()
        if row["action"] in ("create_target", "update_target", "delete_target", "batch_targets")
    }
    assert len(rows) == 4
    for row in rows.values():
        assert row["project_id"] == alpha
        assert row["ip"] == "testclient", row["action"]
        assert row["object_type"] == "target"
    assert rows["create_target"]["object_id"] == target_id
    assert rows["update_target"]["object_id"] == target_id
    assert rows["delete_target"]["object_id"] == target_id
    # 批量没有单一对象；明细在 detail 里
    assert rows["batch_targets"]["object_id"] == ""

    # update 的 detail 只记**改了哪些字段名**，不记值
    update_detail = json.loads(rows["update_target"]["detail_json"])
    assert update_detail["changed"] == ["url", "expected_status", "timeout_seconds"]
    assert "changed.example.com" not in rows["update_target"]["detail_json"]
    # 批量记 op + hits
    assert json.loads(rows["batch_targets"]["detail_json"]) == {"op": "disable", "hits": 1}
    # create / delete 只记名称与系统，不放 URL
    assert set(json.loads(rows["create_target"]["detail_json"])) == {"name", "system"}
    assert set(json.loads(rows["delete_target"]["detail_json"])) == {"name"}


def test_failed_form_is_not_audited(server_client, world):
    """校验失败 / 重名：没有动作发生 ⇒ 不插审计（与 Task 10 的"留空不插审计"同款）。"""
    alpha = world["alpha"]
    _make_target(alpha, "门户系统-已有")
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    before = _audit_actions()

    bad = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            "name": "坏目标",
            "url": "not-a-url",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert bad.status_code == 200
    duplicate = server_client.post(
        _list_url(alpha),
        data={
            "csrf_token": token,
            "name": "门户系统-已有",
            "url": "https://x.example.com/",
            "expected_status": "",
            "timeout_seconds": "",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
        follow_redirects=False,
    )
    assert duplicate.status_code == 200
    assert _audit_actions() == before


# ---------- 10. 编辑不改 id / URL ----------


def test_edit_does_not_change_id(server_client, world):
    """编辑整行覆盖，但 ``id`` / ``created_at`` / 编辑页 URL 全部稳定。"""
    alpha = world["alpha"]
    target_id = _make_target(alpha, "门户系统-原", url="https://before.example.com/")
    before = _row_of(alpha, target_id)

    _login_as(server_client, "alice")
    form = server_client.get(f"{_list_url(alpha)}/{target_id}/edit")
    assert form.status_code == 200
    assert 'value="门户系统-原"' in form.text
    assert 'value="https://before.example.com/"' in form.text
    assert 'value="5"' in form.text  # 现有超时回填

    response = server_client.post(
        f"{_list_url(alpha)}/{target_id}/edit",
        data={
            "csrf_token": _csrf(server_client),
            "name": "门户系统-新",
            "url": "https://after.example.com/",
            "expected_status": "201",
            "timeout_seconds": "3",
            "skip_verify": "",  # 不勾 → False
            "enabled": "1",
            "note": "改过",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == _list_url(alpha)

    after = _row_of(alpha, target_id)
    assert after["id"] == before["id"]
    assert after["created_at"] == before["created_at"]
    assert after["project_id"] == alpha
    assert (after["name"], after["url"], after["expected_status"]) == (
        "门户系统-新",
        "https://after.example.com/",
        201,
    )
    assert after["timeout_seconds"] == 3.0
    assert after["skip_verify"] == 0
    assert after["note"] == "改过"
    # 编辑页 URL（用 id）没变，且回填的是新值
    again = server_client.get(f"{_list_url(alpha)}/{target_id}/edit")
    assert again.status_code == 200
    assert 'value="门户系统-新"' in again.text


# ---------- 11. 详情页入口 ----------


#: 模板自己写死的两个内联 confirm（**固定中文、零 Jinja 插值**，见 Task 10 评审 F1 与
#: Task 12 评审修复 F1）：它们是本页唯一允许出现的内联事件处理器。任何**多出来的**
#: （尤其是 ``aria-label`` 被 ``|safe`` 打破口后注入的 ``onerror=``）都会让断言红；
#: 集合相等也顺带证明两个确认框**依然存在**。
ALLOWED_INLINE_HANDLERS = {
    ("form", "onsubmit", "return confirm('确定删除该检查项？该操作不可恢复。');"),
    ("button", "onclick", "return confirm('确定删除所选检查项？该操作不可恢复。');"),
}


#: 列表页（``project_targets.html``）自带的那段批量选择脚本的**固定指纹**。
#: 用它替代"按数量计数"，因为计数断言无法区分"模板新增的第一方脚本"与"注入的脚本"——
#: 模板一加脚本守卫就红，守卫一改宽又可能放过注入。指纹必须足够独特：
#: ``getElementById("selectedCount")`` 只出现在这一段里，用户自由文本（名称 / URL / 备注）
#: 不可能**未转义**地渲染成这串（``"`` 会被 autoescape 成 ``&quot;``）。
BATCH_SELECT_SCRIPT_FINGERPRINT = 'var countEl = document.getElementById("selectedCount");'


def _assert_only_theme_script(html: str, *, extra_scripts: int = 0, batch_script: bool = False) -> None:
    """整页只允许 base.html 的两段**第一方**主题脚本 + 页面自带的固定第一方脚本。

    2026-11-12 起 base.html 有 ``<head>`` 防 FOUC 脚本 + 尾部切换器各一段；
    2026-11-16 起表单页（``target_form.html``）自带一段固定防抖脚本（``extra_scripts=1``，
    零 Jinja 插值）；2026-12-07 起列表页自带一段批量选择脚本（``batch_script=True``，
    同样零 Jinja 插值，靠 ``BATCH_SELECT_SCRIPT_FINGERPRINT`` 认领）。

    XSS 守卫语义不变：``<script`` 总数仍须等于"预期数"，任何被注入的 ``<script``
    （用户 payload 走了 ``|safe``、模板新加脚本……）都会让计数超出预期而变红。
    """
    expected = 2 + extra_scripts + (1 if batch_script else 0)
    assert html.count("<script") == expected, (
        f"页面 <script 数量异常（疑似注入）：{html.count('<script')}，预期 {expected}"
    )
    assert html.count('try{if(localStorage.getItem("iims-theme")') == 1, "缺少 head 防FOUC 主题脚本"
    assert html.count("/* 主题切换") == 1, "缺少尾部主题切换脚本"
    if batch_script:
        assert html.count(BATCH_SELECT_SCRIPT_FINGERPRINT) == 1, "缺少批量选择脚本（或指纹被改动）"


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

    评审实测缺口：Task 12 的原用例只把 payload 放在 ``note`` 上，而 ``note`` **不显示在
    列表**——给列表的 ``{{ row.name }}`` 加 ``|safe``，整个模块照样全绿。检查项页同样有
    这个面（名称 / URL / 备注都是自由文本），这里把 payload 放进**名称**，覆盖它出现的
    每一个位置：``td.target-name``（文本）、选择框的 ``aria-label``（**属性位置**）、
    以及分组标题 ``.tag``（``system_of(name)`` 从名称派生，名称带 ``-`` 让标题也带上 payload）。
    """
    alpha = world["alpha"]
    target_id = _make_target(alpha, payload + "-门户")
    _login_as(server_client, "alice")
    page = server_client.get(_list_url(alpha))
    assert page.status_code == 200

    # 正向：payload 真的渲染了，且是**转义后**的形态（不是被静默丢掉，那样断言语义就空了）
    assert escaped in page.text, f"名称列没出现转义后的 payload：{escaped!r}"
    # 反向：整页除第一方主题脚本 + 列表页固定的批量选择脚本外没有可执行形态（裸 <script / 裸 <img）
    _assert_only_theme_script(page.text, batch_script=True)
    assert "<img" not in page.text, "名称列出现可执行的 <img>"
    # 属性位置：真标签上的内联事件处理器只允许模板那两个固定 confirm
    handlers = inline_event_handlers(page.text)
    assert set(handlers) == ALLOWED_INLINE_HANDLERS, (
        f"内联事件处理器集合与模板里的两个固定 confirm 不一致（多出来的就是注入的）：{handlers}"
    )
    assert payload not in page.text, "payload 原样出现在页面上（某个插值加了 |safe？）"

    row = _row_by_id(page.text, target_id)
    label = re.search(r'aria-label="([^"]*)"', row["body"])
    assert label, "数据行应有 aria-label 选择框"
    assert not set(label.group(1)) & {'"', "'", "<", ">"}, (
        f"aria-label 属性值里出现裸的引号/尖括号：{label.group(1)!r}"
    )


def test_project_detail_links_to_targets(server_client, world):
    """详情页的「HTTP 检查项」入口必须指向 ``/projects/{project_id}/targets``（不是死链/占位）。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    detail = server_client.get(f"/projects/{alpha}")
    assert detail.status_code == 200
    assert f'href="/projects/{alpha}/targets"' in detail.text


# ---------- 11. 连通性测试（POST .../targets/test，不落库、不记审计） ----------


def _stub_check(result):
    """构造一个替代 ``core_checkers.check_target`` 的桩（记录调用 + 固定返回）。"""
    def check(target, **kwargs):
        check.captured = {"target": target, "kwargs": kwargs}
        check_target_result = result
        return check_target_result

    check.captured = {}
    return check


def test_target_test_success_banner_and_no_writes(server_client, world, monkeypatch):
    """成功横幅按表单值探测（免重试口径）；**不落库、无审计**。"""
    from iims_server.web import routes_targets as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    audit_before = _audit_actions()

    stub = _stub_check(
        core_models.TargetCheck(
            target=core_models.Target(name="x", url="https://probe.example.com/"),
            verdict="ok", http_status=200, elapsed_ms=123.0,
            dns_ok=True, dns_ips=["93.184.216.34"],
            cert_not_after="2027-01-01 08:00", cert_days_left=365.0,
            messages=[],
        )
    )
    monkeypatch.setattr(mod.core_checkers, "check_target", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token,
            "target_id": "",
            "name": "门户系统-连通",
            "url": "https://probe.example.com/health",
            "expected_status": "",
            "timeout_seconds": "5",
            "skip_verify": "1",
            "enabled": "1",
            "note": "",
        },
    )
    assert response.status_code == 200
    assert "连通性测试成功" in response.text
    assert "HTTP 状态码 200" in response.text
    assert "耗时 123 ms" in response.text
    assert "证书有效期至 2027-01-01 08:00" in response.text
    # 探测按**表单**值（不是库里的行），且是免重试口径
    assert stub.captured["target"].url == "https://probe.example.com/health"
    assert stub.captured["kwargs"] == {"max_attempts": 1}
    # 不落库、无审计
    assert _rows_of(alpha) == []
    assert _audit_actions() == audit_before


def test_target_test_failure_banner_shows_core_messages(server_client, world, monkeypatch):
    """失败横幅直接上屏 core 的中文 messages；同样不落库。"""
    from iims_server.web import routes_targets as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_check(
        core_models.TargetCheck(
            target=core_models.Target(name="x", url="https://probe.example.com/"),
            verdict="fail", messages=["DNS 解析失败：NXDOMAIN"],
        )
    )
    monkeypatch.setattr(mod.core_checkers, "check_target", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "target_id": "", "name": "门户系统-连通",
            "url": "https://probe.example.com/", "expected_status": "",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
    )
    assert response.status_code == 200
    assert "连通性测试失败" in response.text
    assert "DNS 解析失败：NXDOMAIN" in response.text
    assert _rows_of(alpha) == []


def test_target_test_empty_url_shows_error_not_probe(server_client, world, monkeypatch):
    """URL 为空 → 200 中文错误，**不发起探测**（避免无意义的网络调用）。"""
    from iims_server.web import routes_targets as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def unexpected(*args, **kwargs):
        raise AssertionError("URL 为空时不应发起探测")

    monkeypatch.setattr(mod.core_checkers, "check_target", unexpected)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "target_id": "", "name": "门户系统-连通",
            "url": "", "expected_status": "", "timeout_seconds": "5",
            "skip_verify": "1", "enabled": "1", "note": "",
        },
    )
    assert response.status_code == 200
    assert "URL 不能为空" in response.text


def test_target_test_bad_timeout_shows_form_error(server_client, world, monkeypatch):
    """timeout_seconds 非数字 → 200 表单校验错误（与保存路径同一句文案）。"""
    from iims_server.web import routes_targets as mod

    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    def unexpected(*args, **kwargs):
        raise AssertionError("超时非法时不应发起探测")

    monkeypatch.setattr(mod.core_checkers, "check_target", unexpected)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "target_id": "", "name": "门户系统-连通",
            "url": "https://probe.example.com/", "expected_status": "",
            "timeout_seconds": "abc", "skip_verify": "1", "enabled": "1", "note": "",
        },
    )
    assert response.status_code == 200
    assert "超时时间必须大于 0 秒" in response.text
    # 回填用户输入
    assert 'value="abc"' in response.text


def test_target_test_edit_page_roundtrip_keeps_action(server_client, world, monkeypatch):
    """编辑页测试：带 ``target_id``；重渲染后表单 action 仍指向该行的 ``/edit``。"""
    from iims_server.web import routes_targets as mod

    alpha = world["alpha"]
    target_id = _make_target(alpha, "编辑回填-连通", url="https://before.example.com/")
    _login_as(server_client, "alice")
    token = _csrf(server_client)

    stub = _stub_check(
        core_models.TargetCheck(
            target=core_models.Target(name="x", url="https://probe.example.com/"),
            verdict="ok", http_status=204, elapsed_ms=10.0,
        )
    )
    monkeypatch.setattr(mod.core_checkers, "check_target", stub)

    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "target_id": target_id, "name": "编辑回填-连通",
            "url": "https://changed.example.com/", "expected_status": "",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
    )
    assert response.status_code == 200
    assert "连通性测试成功" in response.text
    assert f'action="/projects/{alpha}/targets/{target_id}/edit"' in response.text
    # 行本身零变化（目标行仍是原 URL）
    assert _row_of(alpha, target_id)["url"] == "https://before.example.com/"
    # 探测按表单新输入的 URL
    assert stub.captured["target"].url == "https://changed.example.com/"


def test_target_test_unknown_target_id_is_404(server_client, world):
    """``target_id`` 不存在 → 与既有口径一致的 404 页。"""
    alpha = world["alpha"]
    _login_as(server_client, "alice")
    token = _csrf(server_client)
    response = server_client.post(
        f"{_list_url(alpha)}/test",
        data={
            "csrf_token": token, "target_id": "no-such-target", "name": "x",
            "url": "https://probe.example.com/", "expected_status": "",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
    )
    assert response.status_code == 404
