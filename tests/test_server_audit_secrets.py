# tests/test_server_audit_secrets.py
"""Task 15：审计 ``detail_json`` 的**内容**边界（规格 §12 第 2 条 / AGENTS §2 第 6 条）。

``tests/test_server_audit_labels.py`` 守的是"**动作**有没有中文标签"（结构性）；本模块守的是
"**明细里装了什么**"（内容性）。两者正交，缺一个都留有盲区：标签全绿而 ``detail`` 里躺着一行
明文口令，页面与将来的导出/检索照样会把口令暴露给每一个能看审计页的人。

本模块用**一条走完全部写路径**的流程，把三类硬边界一次钉住：

1. **全表扫描** ``audit_log.detail_json``：任何一行都不许出现明文密码 / 明文 webhook；
   连**密文**也不许出现（密文进审计就是"密文进日志"，与页面上不回显是同一条边界的两面）。
   ``audit_log`` 是**只增不改**的表，所以这条扫描是"从建库到此刻的所有写动作"的全局性质，
   不是某一条路由的局部性质——新增一个"顺手把 payload 记进 detail"的路由会在这里响。
2. **项目作用域口径**：``project_id != ''`` 的审计行必须同时有非空 ``user_id`` 与 ``ip``。
   项目页的 ``ip`` 由 Task 10 评审单独补过断言，本模块把它升成**一次性全局检查**，
   覆盖 Task 11/12/13 的动作（实例/检查项/批量）——单条页面的用例各断言各的，
   漏一条就漏一条；这里是"只要带 project_id 就必须凑齐"。
3. **反向**：``create_user`` / ``change_password`` 这类**全局**动作不得写 ``project_id``，
   否则口径 2 会以为它们是项目动作，掩盖真正漏了 project_id 的那条。

密码用**定长且足够独特**的假值（``FAKE_...`` 前缀 + 32 位随机串），并把它拼进
``db_instance`` 的 ``username``/``host`` 里当"陪跑诱饵"：字符串包含断言最怕"口令恰好是
一个常见子串"（例如 ``"root"`` 就在 ``username='root'`` 里）而变成恒真的假绿。
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

#: 超管口令（``server_admin`` 夹具建的 ``root``）。
ADMIN_PASSWORD = "RootSecret123"

#: 明文口令：前缀让它**不可能**是任何文件名/字段名/用户名的子串。
SECRET_1 = "FAKE-Pa55w0rd-1-8f3c1d9a4b6e2f70"
SECRET_2 = "FAKE-Pa55w0rd-2-1a2b3c4d5e6f7081"
#: ``/me`` 改密用的第三个口令。
SECRET_3 = "FAKE-Pa55w0rd-3-90fe12cd34ab56ef"
#: 明文 webhook：路径尾巴足够独特（真实 webhook 的 token 也是这个形状）。
SECRET_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fake-3f9a1c7e5b2d4068"

#: 每个动作的 ``detail`` **键集合**（Task 15 的核心交付物：后续导出/检索按这张表取字段）。
#: 值也是"防手滑"的守卫：某个路由不小心把值（URL / 备注 / 口令）塞进 detail 时，
#: 键集合会多出来一个，这里立刻红。
DETAIL_KEYS = {
    "create_project": {"name", "slug", "customer"},
    "update_project": {"changed", "enabled"},
    "set_project_webhook": {"state"},
    "create_target": {"name", "system"},
    "update_target": {"changed"},
    "delete_target": {"name"},
    "batch_targets": {"op", "hits"},
    "create_instance": {"name", "system", "password_changed"},
    "update_instance": {"changed", "password_changed"},
    "delete_instance": {"name"},
    "batch_instances": {"op", "hits"},
    "delete_project": {"name", "delete_reports"},
}
#: 这些动作的 ``detail`` 是**空对象**（没有可记的结构事实，或值本身就是硬边界）。
EMPTY_DETAIL_ACTIONS = {"change_password"}
#: ``object_type="project"`` 的多项目动作：没有单一项目 ⇒ ``project_id`` 必须为空。
GLOBAL_ACTIONS = {"create_user", "change_password", "login", "logout", "import_bundle"}


def _csrf(client, path: str) -> str:
    return extract_csrf(client.get(path).text)


def _rows() -> list[dict]:
    """``audit_log`` 全表的原始行（本模块的判据就是"全表"）。"""
    conn = db.connect(paths.db_file())
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def _ciphertexts() -> list[str]:
    """库里存着的两段**密文**（口令 / webhook）——它们也不许出现在审计里。"""
    conn = db.connect(paths.db_file())
    try:
        password_enc = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM db_instance WHERE password_enc <> ''"
            ).fetchall()
        ]
        webhook_enc = [
            row["feishu_webhook_enc"]
            for row in conn.execute(
                "SELECT feishu_webhook_enc FROM project WHERE feishu_webhook_enc <> ''"
            ).fetchall()
        ]
        return [value for value in (*password_enc, *webhook_enc) if value]
    finally:
        conn.close()


class Secrets:
    """本次流程里出现过的**全部**敏感字符串（明文 + 密文）。"""

    def __init__(self, plaintext: list[str], ciphertext: list[str]) -> None:
        self.plaintext = plaintext
        self.ciphertext = ciphertext

    @property
    def all(self) -> list[str]:
        return [*self.plaintext, *self.ciphertext]


@pytest.fixture
def world(server_app, server_admin):
    """一个项目 + 一个**指向它的** webhook 空位；敏感串的密文在流程跑完后现取。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="审计项目")
    finally:
        conn.close()
    return {"project": project}


def _run_every_write(client, world) -> None:
    """把 S2 的全部写路径走一遍（项目 / 检查项 / 实例 / webhook / 批量 / 账户口令）。

    顺序是刻意的：**改自己的密码放最后**——它会吊销并重签会话，若放在中间，后面每个请求
    都要重新登一次，反而把"会话轮换"这个无关变量混进来。
    """
    slug = world["project"].slug
    token = _csrf(client, "/projects")

    # ---------- 项目：新建一个一次性项目（拿 create_project 审计）→ 最后删掉它 ----------
    assert (
        client.post(
            "/projects",
            data={
                "csrf_token": token,
                "name": "一次性项目",
                "customer": "甲方",
                "note": f"备注：{SECRET_1}",
                "slug": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    throwaway = _latest_slug()

    # ---------- 项目：改名（含启停）+ webhook ----------
    assert (
        client.post(
            f"/projects/{slug}",
            data={
                "csrf_token": token,
                "name": "审计项目（改名）",
                "customer": "",
                "note": f"备注里也可以放口令：{SECRET_1}",
                "enabled": "1",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": SECRET_WEBHOOK},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 检查项：增 / 改 / 批量 / 删 ----------
    created_target = client.post(
        f"/projects/{slug}/targets",
        data={
            "csrf_token": token,
            "name": "门户系统-审计",
            "url": f"https://audit.example.com/{SECRET_1}",
            "expected_status": "200",
            "timeout_seconds": "5",
            "skip_verify": "1",
            "enabled": "1",
            "note": f"口令也可能写在备注里：{SECRET_2}",
        },
        follow_redirects=False,
    )
    assert created_target.status_code == 303
    target_id = _first_id("http_target")
    assert (
        client.post(
            f"/projects/{slug}/targets/{target_id}/edit",
            data={
                "csrf_token": token,
                "name": "门户系统-审计改",
                "url": f"https://audit.example.com/{SECRET_2}",
                "expected_status": "204",
                "timeout_seconds": "9",
                "skip_verify": "1",
                "enabled": "1",
                "note": SECRET_WEBHOOK,
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/targets/batch",
            data={"csrf_token": token, "op": "disable", "target_id": [target_id]},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/targets/{target_id}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 数据库实例：新建（带口令）/ 改口令 / 批量 / 删 ----------
    created_instance = client.post(
        f"/projects/{slug}/instances",
        data={
            "csrf_token": token,
            "name": "缓存系统-审计",
            "kind": "mysql",
            "host": "10.0.0.9",
            "port": "",
            "username": f"root-{SECRET_1}",  # 陪跑诱饵：口令不是任何字段值的子串
            "password": SECRET_1,
            "database": "",
            "timeout_seconds": "",
            "enabled": "1",
            "note": f"备注：{SECRET_2}",
        },
        follow_redirects=False,
    )
    assert created_instance.status_code == 303
    instance_id = _first_id("db_instance")
    assert (
        client.post(
            f"/projects/{slug}/instances/{instance_id}/edit",
            data={
                "csrf_token": token,
                "name": "缓存系统-审计改",
                "kind": "mysql",
                "host": "10.0.0.10",
                "port": "",
                "username": "root",
                "password": SECRET_2,  # 改口令
                "database": "",
                "timeout_seconds": "",
                "enabled": "1",
                "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/instances/batch",
            data={"csrf_token": token, "op": "disable", "instance_id": [instance_id]},
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        client.post(
            f"/projects/{slug}/instances/{instance_id}/delete",
            data={"csrf_token": token},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 项目：删掉一次性项目（拿 delete_project 审计） ----------
    assert (
        client.post(
            f"/projects/{throwaway}/delete",
            data={"csrf_token": token, "delete_reports": "1"},
            follow_redirects=False,
        ).status_code
        == 303
    )

    # ---------- 账户：新建用户 + 失败登录 + 自己改密码 ----------
    assert (
        client.post(
            "/admin/users",
            data={
                "csrf_token": _csrf(client, "/admin/users"),
                "username": "bob",
                "display_name": "",
                "password": SECRET_2,
                "confirm_password": SECRET_2,
                "is_superadmin": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    # 失败登录的 detail 里带着 reason；口令（错误口令 = root 的真口令）绝不许进去
    assert (
        client.post(
            "/login",
            data={
                "username": "root",
                "password": f"wrong-{SECRET_1}",
                "csrf_token": _csrf(client, "/login"),
                "next": "/",
            },
            follow_redirects=False,
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/me",
            data={
                "csrf_token": _csrf(client, "/me"),
                "current_password": ADMIN_PASSWORD,
                "new_password": SECRET_3,
                "confirm_password": SECRET_3,
            },
            follow_redirects=False,
        ).status_code
        == 303
    )


def _first_id(table: str) -> str:
    conn = db.connect(paths.db_file())
    try:
        return str(conn.execute(f"SELECT id FROM {table} ORDER BY id LIMIT 1").fetchone()["id"])
    finally:
        conn.close()


def _latest_slug() -> str:
    """项目表里最后创建的那个 slug（刚 POST 出来的"一次性项目"）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute("SELECT slug FROM project ORDER BY created_at DESC, slug DESC LIMIT 1")
            .fetchone()["slug"]
        )
    finally:
        conn.close()


@pytest.fixture
def written(server_client, server_admin, login, world):
    """跑完所有写路径，返回 ``(audit 全表行, Secrets)``。"""
    admin, password = server_admin
    login(admin.username, password)
    _run_every_write(server_client, world)
    secrets = Secrets(
        plaintext=[
            ADMIN_PASSWORD,
            SECRET_1,
            SECRET_2,
            SECRET_3,
            SECRET_WEBHOOK,
            f"wrong-{SECRET_1}",
        ],
        ciphertext=_ciphertexts(),
    )
    return _rows(), secrets


# ---------- 1. 全表扫描：detail_json 不含任何明文/密文敏感串 ----------


def test_audit_details_never_contain_secrets(written):
    """**全表**扫描：任何审计行的 ``detail_json`` 都不含明文口令 / webhook（也不含密文）。

    扫描的是 ``detail_json`` 这一个字段——它是唯一由调用点自由填写的审计字段；
    ``user_id`` / ``object_id`` 是 UUID、``ip`` 是地址、``action`` 是代码字面量，
    都不可能含用户输入的口令。
    """
    rows, known = written
    assert rows, "一条审计都没有：写路径没跑起来，扫描是空跑"
    assert known.plaintext, "没有采集到任何明文探针"
    assert known.ciphertext, "库里没有密文探针：口令/webhook 没写进去，这条扫描是空跑"

    leaks = [
        (row["id"], row["action"], secret)
        for row in rows
        for secret in known.all
        if secret in row["detail_json"]
    ]
    assert not leaks, f"审计 detail_json 里出现敏感串：{leaks}"


def test_audit_secrets_are_absent_from_every_column(written):
    """更宽的扫描：敏感串不许出现在审计行的**任一列**（含 ``object_id`` / ``ip``）。

    比上一条严：``detail`` 之外还有 ``object_id`` 这类"随手塞 id 进去"的位置，将来若有人
    把 webhook 当 object_id 记进来，上一条查不到、这一条查得到。
    """
    rows, known = written
    leaks = [
        (row["id"], row["action"], column, secret)
        for row in rows
        for column, value in row.items()
        if isinstance(value, str)
        for secret in known.all
        if secret in value
    ]
    assert not leaks, f"审计行里出现敏感串：{leaks}"


# ---------- 2. detail 键集合（核心交付物：后续导出/检索按这张表取字段） ----------


def test_every_action_detail_has_the_expected_keys(written):
    """每条动作的 ``detail`` 键集合与 ``DETAIL_KEYS`` 逐字一致。

    这条既是"键表"的可执行文档，也是"值混进 detail"的守卫：把 URL / 备注 / 口令塞进
    detail 会多出一个键，这里立刻红（而不是等到有人肉眼看审计页才发现）。
    """
    rows, _ = written
    seen: dict[str, set[str]] = {}
    for row in rows:
        detail = json.loads(row["detail_json"])
        assert isinstance(detail, dict), row
        seen.setdefault(row["action"], set()).update(detail)

    missing = sorted(set(DETAIL_KEYS) - set(seen))
    assert not missing, f"这些动作在本次流程里没被触发，键表无从核对：{missing}"
    for action, expected in DETAIL_KEYS.items():
        assert seen[action] == expected, f"{action} 的 detail 键是 {seen[action]}，期望 {expected}"
    for action in EMPTY_DETAIL_ACTIONS:
        assert action in seen, f"{action} 没被触发"
        assert seen[action] == set(), f"{action} 的 detail 应当为空：{seen[action]}"


# ---------- 3. 项目作用域口径：带 project_id 的行必须凑齐 user_id 与 ip ----------


def test_project_scoped_audit_rows_carry_project_user_and_ip(written):
    """``project_id != ''`` ⇒ ``user_id != ''`` 且 ``ip != ''``（一次性全局检查）。

    覆盖 Task 10/11/12/13 的全部项目动作：单条页面的用例各断言各的动作，
    漏一条就是漏一条；这里把口径升成"**只要**带 project_id 就必须凑齐"。
    """
    rows, _ = written
    scoped = [row for row in rows if row["project_id"]]
    assert len(scoped) >= 8, f"项目作用域审计行只有 {len(scoped)} 条，覆盖不足：{rows}"
    for row in scoped:
        assert row["user_id"], f"{row['action']} 带 project_id 却没有 user_id：{row}"
        assert row["ip"], f"{row['action']} 带 project_id 却没有 ip：{row}"

    # 反向：全局动作（建用户 / 改自己密码）不得写 project_id
    for row in rows:
        if row["action"] in GLOBAL_ACTIONS:
            assert row["project_id"] == "", f"{row['action']} 不该有 project_id：{row}"


def test_audit_rows_are_ordered_by_autoincrement_id(written):
    """审计全表的 ``id`` 严格递增——本模块的"全表扫描"与审计页分页都按它定序。

    ``at`` 是本地时区字符串，同一秒内可能并列；``id`` 不会。这条钉住的是**扫描本身的前提**，
    不是页面行为（页面那条在 ``test_server_web_admin_grants.py``）。
    """
    rows, _ = written
    ids = [row["id"] for row in rows]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
