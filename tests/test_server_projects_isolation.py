# tests/test_server_projects_isolation.py
"""S2 出口标准套件：项目级隔离、越权零副作用、密文不泄露、导入等价与迁移（Task 16）。

与 S1 的 ``tests/test_server_isolation.py`` 并列：那边是"身份与授权"的出口不变量，这边把
计划 §A 的 S2 出口标准逐条落成一个**具名用例**，每条都带**非空跑护栏**（空跑护栏比断言本身
更重要——一条"扫到 0 条也全绿"的守卫等于没有守卫）。

14 条与计划 Task 16 的编号一一对应：

1. ``test_two_users_two_projects_see_only_their_own``（HTTP 层隔离）
2. ``test_every_project_scoped_write_route_is_404_for_an_outsider``（参数化打一遍 Task 10–13
   的全部写路由 + 整库/整盘快照证明零副作用）
3. ``test_outsider_and_nonexistent_project_responses_are_byte_identical``（无存在性 oracle）
4. ``test_no_response_body_ever_contains_a_secret``（S2 全部 GET 页面，含导入预览）
5. ``test_database_never_stores_plaintext_secrets``（库级扫描 + 能解密回原文）
6. ``test_audit_details_never_contain_secrets``（审计全表全列，含导入路径）
7. ``test_import_equivalence_summary_via_http``（路由级导入与 ``core.import_bundle`` 等价）
8. ``test_migration_v1_to_v2_and_downgrade_protection``（走 ``db.migrate`` 完整路径）
9. ``test_capability_matrix_unchanged_after_manage_projects``（三个项目角色能力集合没变）
10. ``test_scope_first_guard_covers_every_dao_module``（Task 6 的守卫在这里再跑一次）
11. ``test_every_project_route_names_its_path_param_project_id``（源码扫描护栏）
12. ``test_bundle_router_is_included_before_projects_router``（``original_router`` 下标）
13. ``test_no_template_interpolates_into_inline_js_strings``（模板源码扫描护栏）
14. ``test_exit_criteria_no_page_nests_forms`` + 覆盖护栏（复用 ``test_server_web_nested_forms``）

**第 11/12 条为什么都留在源码/装配层**：本环境实测（``fastapi 0.141.1`` / ``starlette 1.6.0``）
``include_router`` 在 ``app.routes`` 里产出的是 ``fastapi.routing._IncludedRouter`` 包装对象
（``path is None``、**没有** ``.routes``，只有 ``.original_router``）⇒ 按 ``route.path`` 找
``APIRoute`` 一条都找不到；源码里的路径字符串却始终是明文。第 12 条因此按**包装对象下标** +
``is`` 比较来断言，不用路径匹配、也不碰 ``.routes``（那会 ``AttributeError``）。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims.core import auth as core_auth  # noqa: E402
from iims.core import project_bundle as core_bundle  # noqa: E402
from iims_server import db, paths, rbac, secretstore  # noqa: E402
from iims_server.dao import audit as audit_dao  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.web import (  # noqa: E402
    routes_bundle,
    routes_instances,
    routes_projects,
    routes_targets,
)
from tests.conftest import extract_csrf  # noqa: E402
from tests.test_server_bundle_import import (  # noqa: E402
    PP,
    _INCOMING,
    _LOCAL,
    _build_bundle,
    _core_paths,
    _instance,
    _modes,
    _oracle_state,
    _project_count,
    _seed_core,
    _seed_server,
    _server_state,
    _target,
)
from tests.test_server_web_nested_forms import (  # noqa: E402
    PAGES,
    _login_as,
    _page_url,
    forms_world,
    scan_form_nesting,
)

#: 服务端源码根（源码扫描护栏用）。
SERVER_ROOT = Path(__file__).resolve().parents[1] / "iims_server"
#: 模板目录（第 13 条）。
TEMPLATES_DIR = SERVER_ROOT / "web" / "templates"

#: 两个用户 / 两个项目的统一口令与超管口令。
USER_PASSWORD = "Secret123456"
ADMIN_PASSWORD = "RootSecret123"

#: 第 4/5/6 条用的假秘密（独特到不可能是任何字段名的子串）。
SECRET_PW = "FAKE-Isolation-Pa55w0rd-7c1e9a4b2d6f8031"
SECRET_WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/fake-isolation-8b2d4068"
#: 导入包里的口令（第 6 条的导入路径）。
BUNDLE_PW = "FAKE-Bundle-Pa55w0rd-3ad9f1c7e5b20468"
#: 导入包的项目身份。
BUNDLE_PROJECT_ID = "id-isolation-bundle"

#: 整库快照覆盖的表（刻意**不含** ``session``：每个请求都会滑动过期刷新它）。
_SNAP_TABLES = ("project", "http_target", "db_instance", "audit_log", "membership", "user")


# ==================== 夹具 ====================


@pytest.fixture
def two_project_world(server_app):
    """alice@(p-alpha, project_admin) 与 bob@(p-beta, project_admin)；两个项目各有条目。"""
    conn = db.connect(paths.db_file())
    try:
        record = core_auth.make_password_record(USER_PASSWORD)
        alice = users_dao.create(conn, username="alice", password_record=record)
        bob = users_dao.create(conn, username="bob", password_record=record)
        alpha = projects_dao.create(all_scope(), conn, name="甲项目", slug="p-alpha")
        beta = projects_dao.create(all_scope(), conn, name="乙项目", slug="p-beta")
        grants.grant(conn, user_id=alice.id, project_id="p-alpha", role_code="project_admin")
        grants.grant(conn, user_id=bob.id, project_id="p-beta", role_code="project_admin")
        master_key = secretstore.load_master_key()
        targets_dao.create(
            all_scope(), conn, "p-alpha", name="甲系统-门户", url="https://alpha.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        instances_dao.create(
            all_scope(), conn, "p-alpha", name="甲系统-缓存", kind="redis", host="10.0.0.1",
            port=None, username="root", password="", database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=master_key,
        )
        beta_target = targets_dao.create(
            all_scope(), conn, "p-beta", name="乙系统-门户", url="https://beta.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        beta_instance = instances_dao.create(
            all_scope(), conn, "p-beta", name="乙系统-缓存", kind="redis", host="10.0.0.2",
            port=None, username="root", password="", database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=master_key,
        )
    finally:
        conn.close()
    return {
        "alpha_slug": alpha.slug,
        "beta_slug": beta.slug,
        "beta_target_id": beta_target.id,
        "beta_instance_id": beta_instance.id,
    }


@pytest.fixture
def secret_world(server_app):
    """一个带**真口令实例 + 真 webhook** 的项目（第 4/5/6 条的素材）。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="密文项目", slug="p-secret")
        target = targets_dao.create(
            all_scope(), conn, project.slug, name="门户系统-密文", url="https://secret.example/",
            expected_status=200, timeout_seconds=5.0, skip_verify=True, enabled=True, note="",
        )
        instance = instances_dao.create(
            all_scope(), conn, project.slug, name="缓存系统-密文", kind="redis", host="10.0.0.5",
            port=None, username="root", password=SECRET_PW, database="", timeout_seconds=5.0,
            enabled=True, note="", master_key=secretstore.load_master_key(),
        )
        projects_dao.set_webhook_enc(all_scope(), conn, project.slug, SECRET_WEBHOOK)
    finally:
        conn.close()
    return {"slug": project.slug, "target_id": target.id, "instance_id": instance.id}


# ==================== 公共助手 ====================


def _snapshot_db() -> dict:
    conn = db.connect(paths.db_file())
    try:
        return {
            table: [
                tuple(row)
                for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            ]
            for table in _SNAP_TABLES
        }
    finally:
        conn.close()


def _snapshot_disk() -> dict:
    """数据目录全量文件快照（SQLite 文件由 :func:`_snapshot_db` 负责，且 WAL 一直在变）。"""
    root = paths.data_dir()
    snapshot: dict[str, bytes] = {}
    if not root.exists():
        return snapshot
    for path in sorted(root.rglob("*")):
        if path.is_dir() or path.name.startswith("iims.db"):
            continue
        snapshot[str(path.relative_to(root))] = path.read_bytes()
    return snapshot


def _instance_id_named(project_slug: str, name: str) -> str:
    """按项目 + 名字取实例 id（uuid4 主键上 ``ORDER BY id`` 顺序随机，不能用来定位刚建的行）。"""
    conn = db.connect(paths.db_file())
    try:
        return str(
            conn.execute(
                "SELECT id FROM db_instance WHERE project_id = ? AND name = ?",
                (project_slug, name),
            ).fetchone()["id"]
        )
    finally:
        conn.close()


def _secret_ciphertexts() -> tuple[list[str], list[str]]:
    """库里现存的口令密文与 webhook 密文（第 4/5/6 条的密文探针）。"""
    conn = db.connect(paths.db_file())
    try:
        passwords = [
            row["password_enc"]
            for row in conn.execute(
                "SELECT password_enc FROM db_instance WHERE password_enc <> ''"
            ).fetchall()
        ]
        webhooks = [
            row["feishu_webhook_enc"]
            for row in conn.execute(
                "SELECT feishu_webhook_enc FROM project WHERE feishu_webhook_enc <> ''"
            ).fetchall()
        ]
        return [value for value in passwords if value], [value for value in webhooks if value]
    finally:
        conn.close()


def _bundle_spec(*, name: str = "预览项目", slug: str = "p-preview",
                 project_id: str = BUNDLE_PROJECT_ID, targets=(), instances=()) -> dict:
    return {
        "name": name,
        "slug": slug,
        "project_id": project_id,
        "customer": "",
        "note": "",
        "targets": [dict(item) for item in targets],
        "instances": [dict(item) for item in instances],
        "share": {},
    }


def _upload_bundle(client, bundle: Path, *, filename: str = "隔离包.iims.json"):
    return client.post(
        "/projects/import",
        data={"csrf_token": extract_csrf(client.get("/projects/import").text), "passphrase": PP},
        files={"file": (filename, Path(bundle).read_bytes(), "application/json")},
        follow_redirects=False,
    )


def _upload_token(response) -> str:
    location = response.headers.get("location", "")
    assert location.startswith("/projects/import/"), location
    return location.rsplit("/", 1)[-1]


def _apply_bundle(client, token: str, *, mode_key: str = BUNDLE_PROJECT_ID, mode: str = "new"):
    return client.post(
        f"/projects/import/{token}",
        data={
            "csrf_token": extract_csrf(client.get(f"/projects/import/{token}").text),
            "passphrase": PP,
            "confirm": "1",
            f"mode:{mode_key}": mode,
        },
        follow_redirects=False,
    )


# ==================== 1. 两用户两项目：HTTP 层互不可见 ====================


def test_two_users_two_projects_see_only_their_own(server_client, two_project_world, login):
    """alice 的 ``/projects`` 与详情页看不到 bob 的项目；bob 反之（S1 出口标准的 S2 延续）。"""
    login("alice", USER_PASSWORD)
    page = server_client.get("/projects").text
    assert "甲项目" in page and "p-alpha" in page
    assert "乙项目" not in page and "p-beta" not in page
    own = server_client.get("/projects/p-alpha")
    assert own.status_code == 200 and "甲项目" in own.text
    forbidden = server_client.get("/projects/p-beta")
    assert forbidden.status_code == 404
    assert "乙项目" not in forbidden.text

    login("bob", USER_PASSWORD)
    page = server_client.get("/projects").text
    assert "乙项目" in page and "p-beta" in page
    assert "甲项目" not in page and "p-alpha" not in page
    assert server_client.get("/projects/p-alpha").status_code == 404
    assert server_client.get("/projects/p-beta").status_code == 200


# ==================== 2. 全部写路由对越权者 404 且零副作用 ====================


#: Task 10–13 的四个 router（写路由清单**从这里派生**，见 ``_derived_write_paths``）。
_S2_WRITE_ROUTERS = (routes_projects, routes_targets, routes_instances, routes_bundle)

#: 手写冻结的期望集合 + 下面的集合一致性护栏：新增一条 POST 路由而不补测试会**响亮失败**。
_EXPECTED_WRITE_PATHS = frozenset(
    {
        "/projects",
        "/projects/{project_id}",
        "/projects/{project_id}/webhook",
        "/projects/{project_id}/delete",
        "/projects/{project_id}/targets",
        "/projects/{project_id}/targets/{target_id}/edit",
        "/projects/{project_id}/targets/{target_id}/delete",
        "/projects/{project_id}/targets/batch",
        "/projects/{project_id}/instances",
        "/projects/{project_id}/instances/{instance_id}/edit",
        "/projects/{project_id}/instances/{instance_id}/delete",
        "/projects/{project_id}/instances/batch",
        "/projects/import",
        "/projects/import/{token}",
    }
)


def _derived_write_paths() -> set[str]:
    """从各 router 的 ``routes`` 派生全部 POST 路径（**不碰** ``app.routes`` 的包装对象）。"""
    paths: set[str] = set()
    for module in _S2_WRITE_ROUTERS:
        for route in module.router.routes:
            if "POST" in set(getattr(route, "methods", ()) or ()):
                paths.add(route.path)
    return paths


def test_write_route_inventory_matches_routers():
    """**路由清单不许手写后失同步**：派生集合必须与冻结的期望集合逐字一致，且 ≥ 14 条。

    这就是"（手写 + 一条数量/集合与 ``router.routes`` 一致的护栏）"里的那条护栏：
    删掉一条写路由 → 派生集合变小 → 红；新增一条写路由 → 派生集合变大 → 红（提醒补覆盖）。
    """
    derived = _derived_write_paths()
    assert derived == set(_EXPECTED_WRITE_PATHS), (
        f"写路由清单与 router.routes 不一致：只在 router 里 {sorted(derived - set(_EXPECTED_WRITE_PATHS))}，"
        f"只在清单里 {sorted(set(_EXPECTED_WRITE_PATHS) - derived)}"
    )
    # 非空跑护栏：清单至少覆盖 Task 10–13 的 14 条写路由
    assert len(derived) >= 14, f"派生的写路由只有 {len(derived)} 条：{sorted(derived)}"


def _fill(path: str, world: dict) -> str:
    """把路由模板里的占位符换成**别人的**真实 id（越权用例的靶子）。"""
    return (
        path.replace("{project_id}", world["beta_slug"])
        .replace("{target_id}", world["beta_target_id"])
        .replace("{instance_id}", world["beta_instance_id"])
        .replace("{token}", "b" * 32)
    )


def _form_for(path: str, world: dict) -> dict:
    """每条写路由"能让它看起来会成功"的表单字段。

    ``path`` 由 :func:`_derived_write_paths` 派生；这里**没有对应条目就断言失败**——
    新增写路由时会在测试收集后立刻红，而不是被静默跳过。
    """
    target_id = world["beta_target_id"]
    instance_id = world["beta_instance_id"]
    forms = {
        "/projects": {"name": "入侵项目", "customer": "", "note": "", "slug": ""},
        "/projects/{project_id}": {"name": "入侵改名", "customer": "", "note": "", "enabled": "1"},
        "/projects/{project_id}/webhook": {"webhook": "https://open.feishu.cn/hook/evil"},
        "/projects/{project_id}/delete": {"delete_reports": "1"},
        "/projects/{project_id}/targets": {
            "name": "入侵-门户", "url": "https://evil.example/", "expected_status": "200",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
        "/projects/{project_id}/targets/{target_id}/edit": {
            "name": "入侵-门户改", "url": "https://evil.example/", "expected_status": "200",
            "timeout_seconds": "5", "skip_verify": "1", "enabled": "1", "note": "",
        },
        "/projects/{project_id}/targets/{target_id}/delete": {},
        "/projects/{project_id}/targets/batch": {"op": "delete", "target_id": [target_id]},
        "/projects/{project_id}/instances": {
            "name": "入侵-缓存", "kind": "redis", "host": "10.0.0.9", "port": "",
            "username": "root", "password": "evil-pw", "database": "", "timeout_seconds": "",
            "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances/{instance_id}/edit": {
            "name": "入侵-缓存改", "kind": "redis", "host": "10.0.0.9", "port": "",
            "username": "root", "password": "evil-pw", "database": "", "timeout_seconds": "",
            "enabled": "1", "note": "",
        },
        "/projects/{project_id}/instances/{instance_id}/delete": {},
        "/projects/{project_id}/instances/batch": {"op": "delete", "instance_id": [instance_id]},
        "/projects/import": {},
        "/projects/import/{token}": {"passphrase": "evil-passphrase"},
    }
    assert path in forms, f"新增的写路由 {path} 没有对应的表单字段：请补进 _form_for"
    return forms[path]


@pytest.mark.parametrize("path", sorted(_EXPECTED_WRITE_PATHS))
def test_every_project_scoped_write_route_is_404_for_an_outsider(
    server_client, two_project_world, login, path
):
    """越权者拿**有效会话 + 有效 CSRF** 打每条写路由：全部 404，且整库/整盘零副作用。

    token 刻意从 ``/me`` 取（真浏览器提交的那个值）：否则请求会被 CSRF 的 400 提前挡下，
    用例就"靠别的机制侥幸通过"了（Task 15/S1 同一先例）。
    """
    login("alice", USER_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    assert token, "/me 没有可提交的 csrf_token"
    # 快照取在登录**之后**：登录自己会写审计，不能算成越权的副作用。
    before_db, before_disk = _snapshot_db(), _snapshot_disk()

    url = _fill(path, two_project_world)
    response = server_client.post(
        url, data={"csrf_token": token, **_form_for(path, two_project_world)},
        follow_redirects=False,
    )
    assert response.status_code == 404, f"{url} 没校验能力，返回 {response.status_code}"
    # 被能力/scope 拦下 ⇒ 应用统一渲染的 404 页（这条路由**确实存在**）。
    assert response.headers["content-type"].startswith("text/html"), url
    assert _snapshot_db() == before_db, f"{url} 越权写入产生了数据库副作用"
    assert _snapshot_disk() == before_disk, f"{url} 越权写入产生了磁盘副作用"


# ==================== 3. 越权与不存在：响应字节一致（无存在性 oracle） ====================


#: 代表性路由：读（详情/子资源）+ 写（改名/webhook/新建/批量）。
_ORACLE_ROUTES = (
    ("GET", "/projects/{project_id}"),
    ("GET", "/projects/{project_id}/targets"),
    ("GET", "/projects/{project_id}/instances"),
    ("POST", "/projects/{project_id}"),
    ("POST", "/projects/{project_id}/webhook"),
    ("POST", "/projects/{project_id}/targets"),
    ("POST", "/projects/{project_id}/instances/batch"),
)


@pytest.mark.parametrize("method,path", _ORACLE_ROUTES, ids=[f"{m}-{p}" for m, p in _ORACLE_ROUTES])
def test_outsider_and_nonexistent_project_responses_are_byte_identical(
    server_client, two_project_world, login, method, path
):
    """同一条真实路由下，"别人的**存在**项目"与"**不存在**的项目"响应必须字节一致。

    能力依赖发生在"这个项目存在吗"之前，所以越权者无法从响应差异反推存在性。
    哪天把能力检查挪到目标查询之后，两者就会分叉，这条立刻红。
    """
    login("alice", USER_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    existing = _fill(path, two_project_world)
    missing = existing.replace(two_project_world["beta_slug"], "p-no-such-project-at-all")
    assert missing != existing

    def call(url: str):
        if method == "GET":
            return server_client.get(url, follow_redirects=False)
        return server_client.post(
            url, data={"csrf_token": token}, follow_redirects=False
        )

    real, ghost = call(existing), call(missing)
    assert real.status_code == ghost.status_code == 404, (real.status_code, ghost.status_code)
    assert real.headers["content-type"] == ghost.headers["content-type"]
    assert real.content == ghost.content, (
        f"{method} {path}：越权与不存在的响应字节不同（存在性 oracle）\n"
        f"real={real.text[:200]!r}\nghost={ghost.text[:200]!r}"
    )
    # 非空跑护栏：真实路由被权限拦下 ⇒ 应用渲染的 404 页（不是框架 JSON）
    assert real.headers["content-type"].startswith("text/html")


# ==================== 4. 任何响应体都不含秘密 ====================


def _all_get_pages(world: dict, import_token: str) -> list[tuple[str, str]]:
    """S2 全部会渲染页面的 GET 路由（含导入表单与**导入预览**）。"""
    slug = world["slug"]
    return [
        ("home", "/"),
        ("me", "/me"),
        ("about", "/about"),
        ("projects", "/projects"),
        ("project_detail", f"/projects/{slug}"),
        ("targets_list", f"/projects/{slug}/targets"),
        ("targets_new", f"/projects/{slug}/targets/new"),
        ("targets_edit", f"/projects/{slug}/targets/{world['target_id']}/edit"),
        ("instances_list", f"/projects/{slug}/instances"),
        ("instances_new", f"/projects/{slug}/instances/new"),
        ("instances_edit", f"/projects/{slug}/instances/{world['instance_id']}/edit"),
        ("admin_users", "/admin/users"),
        ("admin_grants", "/admin/grants"),
        ("admin_audit", "/admin/audit"),
        ("bundle_import", "/projects/import"),
        ("bundle_preview", f"/projects/import/{import_token}"),
    ]


def test_no_response_body_ever_contains_a_secret(
    server_client, server_admin, secret_world, login, tmp_path
):
    """遍历 S2 全部 GET 页面（含导入预览）：明文口令 / webhook / 密文都**不许出现**。

    这是规格 §12 第 2 条在出口套件里的落点：页面只显示"已设置 / 未设置"这类三态文案。
    """
    bundle = _build_bundle(
        tmp_path, "isolation-preview",
        [_bundle_spec(instances=[_instance("预览缓存", "redis", "10.0.0.6", BUNDLE_PW)])],
    )
    login("root", ADMIN_PASSWORD)
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    import_token = _upload_token(upload)

    password_ciphertext, webhook_ciphertext = _secret_ciphertexts()
    assert password_ciphertext, "库里没有口令密文：第 4 条的密文扫描是空跑"
    assert webhook_ciphertext, "库里没有 webhook 密文：第 4 条的密文扫描是空跑"
    secrets = [SECRET_PW, SECRET_WEBHOOK, BUNDLE_PW, *password_ciphertext, *webhook_ciphertext]

    pages = _all_get_pages(secret_world, import_token)
    # 非空跑护栏：页面数（16）与探针数都不能是"扫了个空"。
    assert len(pages) >= 14, f"页面清单只有 {len(pages)} 条：{pages}"
    for label, url in pages:
        response = server_client.get(url)
        assert response.status_code == 200, f"{label}（{url}）打不开：{response.status_code}"
        leaks = [secret for secret in secrets if secret in response.text]
        assert not leaks, f"{label}（{url}）的响应体里出现敏感串：{leaks}"


# ==================== 5. 库级：明文永不落库，且能解密回原文 ====================


def _all_db_values() -> list[tuple[str, str, object]]:
    conn = db.connect(paths.db_file())
    try:
        tables = [
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        values: list[tuple[str, str, object]] = []
        for table in tables:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                for column in row.keys():
                    values.append((table, column, row[column]))
        return values
    finally:
        conn.close()


def test_database_never_stores_plaintext_secrets(server_app, secret_world):
    """直接查库：``password_enc`` / ``feishu_webhook_enc`` 都不是明文，且能解密回原文。"""
    key = secretstore.load_master_key()
    slug = secret_world["slug"]
    conn = db.connect(paths.db_file())
    try:
        instance = instances_dao.get(all_scope(), conn, slug, secret_world["instance_id"])
        project = projects_dao.get(all_scope(), conn, slug)
    finally:
        conn.close()
    assert instance is not None and instance.password_enc, "夹具没写出密文：扫描是空跑"
    assert project is not None and project.feishu_webhook_enc, "夹具没写出 webhook 密文"
    assert instance.password_enc != SECRET_PW
    assert project.feishu_webhook_enc != SECRET_WEBHOOK
    # 能解密回原文（证明存的是"可用的密文"而不是随机串）
    assert (
        secretstore.decrypt_secret(
            instance.password_enc, key, record_id=instance.id, project_id=slug
        )
        == SECRET_PW
    )
    assert (
        secretstore.decrypt_secret(
            project.feishu_webhook_enc, key,
            record_id=projects_dao.WEBHOOK_RECORD_ID, project_id=slug,
        )
        == SECRET_WEBHOOK
    )
    # 全库全表全列扫描：明文不许出现在任何位置
    leaks = [
        (table, column)
        for table, column, value in _all_db_values()
        if isinstance(value, str) and (SECRET_PW in value or SECRET_WEBHOOK in value)
    ]
    assert not leaks, f"库里有明文口令/webhook：{leaks}"


# ==================== 6. 审计全表全列无秘密（含导入路径） ====================


def _audit_rows() -> list[dict]:
    conn = db.connect(paths.db_file())
    try:
        return [dict(row) for row in conn.execute("SELECT * FROM audit_log ORDER BY id").fetchall()]
    finally:
        conn.close()


def test_audit_details_never_contain_secrets(
    server_client, server_admin, secret_world, login, tmp_path
):
    """审计全表全列扫描，且专门覆盖**导入路径**的 ``import_bundle`` 行。

    与 ``tests/test_server_audit_secrets.py`` 同一口径（明文 + 密文、全列），不是另写一份
    互相矛盾的扫描：那边走的是"全部写动作一次跑完"的穷举流程，这边在 S2 出口套件里
    用**两用户两项目以外**的最小流程复钉一遍导入路径。
    """
    bundle = _build_bundle(
        tmp_path, "isolation-audit",
        [_bundle_spec(instances=[_instance("审计缓存", "redis", "10.0.0.7", BUNDLE_PW)])],
    )
    login("root", ADMIN_PASSWORD)
    token = extract_csrf(server_client.get("/me").text)
    slug = secret_world["slug"]

    created = server_client.post(
        f"/projects/{slug}/instances",
        data={
            "csrf_token": token, "name": "缓存系统-审计新增", "kind": "redis", "host": "10.0.0.8",
            "port": "", "username": "root", "password": SECRET_PW, "database": "",
            "timeout_seconds": "", "enabled": "1", "note": "",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303, created.text
    # 按**名字**取刚建的那一行：`ORDER BY id` 在 uuid4 主键上顺序随机，
    # `_first_id` 可能拿到夹具里那条（改名会撞 UNIQUE(project_id, name) → 200 而非 303）。
    instance_id = _instance_id_named(slug, "缓存系统-审计新增")
    assert (
        server_client.post(
            f"/projects/{slug}/instances/{instance_id}/edit",
            data={
                "csrf_token": token, "name": "缓存系统-审计改", "kind": "redis", "host": "10.0.0.8",
                "port": "", "username": "root", "password": SECRET_PW, "database": "",
                "timeout_seconds": "", "enabled": "1", "note": "",
            },
            follow_redirects=False,
        ).status_code
        == 303
    )
    assert (
        server_client.post(
            f"/projects/{slug}/webhook",
            data={"csrf_token": token, "webhook": SECRET_WEBHOOK},
            follow_redirects=False,
        ).status_code
        == 303
    )
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    assert _apply_bundle(server_client, _upload_token(upload)).status_code == 303

    rows = _audit_rows()
    assert rows, "一条审计都没有：写路径没跑起来，扫描是空跑"
    assert any(row["action"] == "import_bundle" for row in rows), "导入路径没被走到"
    password_ciphertext, webhook_ciphertext = _secret_ciphertexts()
    assert password_ciphertext, "库里没有口令密文：扫描是空跑"
    assert webhook_ciphertext, "库里没有 webhook 密文：扫描是空跑"
    secrets = [SECRET_PW, SECRET_WEBHOOK, BUNDLE_PW, *password_ciphertext, *webhook_ciphertext]

    leaks = [
        (row["id"], row["action"], column, secret)
        for row in rows
        for column, value in row.items()
        if isinstance(value, str)
        for secret in secrets
        if secret in value
    ]
    assert not leaks, f"审计行里出现敏感串：{leaks}"


# ==================== 7. 导入等价性（路由级 vs core 预言机） ====================


@pytest.mark.parametrize("mode", ["new", "overwrite", "merge"])
def test_import_equivalence_summary_via_http(
    server_client, server_admin, server_app, login, tmp_path, mode
):
    """通过 Task 13 的路由导入真包，结果与 ``core.import_bundle`` **一字不差**。

    ``core`` 用**调用时全局路径**：预言机必须显式切走 ``config.DATA_DIR`` /
    ``config.REPORTS_DIR`` / ``db_config.DATA_DIR`` / ``report.REPORTS_DIR`` 并在结束后还原，
    否则它会静默写进服务端数据目录。切走期间断言四处都指向预言机目录，还原后断言回到服务端
    目录——"显式切换/还原"因此不是口头承诺。
    """
    from iims.core import config as core_config
    from iims.core import db_config, report

    master_key = server_app[1]
    bundle = _build_bundle(tmp_path, f"http-equiv-{mode}", _INCOMING)
    conn = db.connect(paths.db_file())
    try:
        _seed_server(conn, master_key, _LOCAL)
        before = _project_count(conn)
    finally:
        conn.close()

    modes = _modes(bundle, mode)

    # 先跑 core 预言机：**此时服务端库还没被 HTTP 导入动过**，所以"项目数不变"这条护栏
    # 只可能被"预言机写进了服务端目录"打破（Task 8 的同一顺序与同一护栏）。
    server_paths = (
        core_config.DATA_DIR, core_config.REPORTS_DIR, db_config.DATA_DIR, report.REPORTS_DIR
    )
    oracle_data = tmp_path / "oracle" / "data"
    with _core_paths(oracle_data, tmp_path / "oracle" / "reports"):
        # 显式切换（不是"希望它自己会切"）
        assert core_config.DATA_DIR == oracle_data
        assert core_config.REPORTS_DIR == tmp_path / "oracle" / "reports"
        assert db_config.DATA_DIR == oracle_data
        assert report.REPORTS_DIR == tmp_path / "oracle" / "reports"
        _seed_core(_LOCAL)
        core_bundle.import_bundle(
            core_bundle.read_bundle(bundle, passphrase=PP), modes=modes
        )
    # 显式还原（否则后面的用例会读上一个用例的临时目录）
    assert (
        core_config.DATA_DIR, core_config.REPORTS_DIR, db_config.DATA_DIR, report.REPORTS_DIR
    ) == server_paths

    conn = db.connect(paths.db_file())
    try:
        # 护栏：预言机跑完，服务端库一行都没多（否则就是"预言机写进了服务端目录"）
        assert _project_count(conn) == before, "core 预言机写进了服务端库（路径没切干净）"
    finally:
        conn.close()

    # 再走 Task 13 的上传 + apply 路由（同一包、同一模式）
    login("root", ADMIN_PASSWORD)
    upload = _upload_bundle(server_client, bundle)
    assert upload.status_code == 303, upload.text
    token = _upload_token(upload)
    applied = server_client.post(
        f"/projects/import/{token}",
        data={
            "csrf_token": extract_csrf(server_client.get(f"/projects/import/{token}").text),
            "passphrase": PP,
            "confirm": "1",
            **{f"mode:{key}": value for key, value in modes.items()},
        },
        follow_redirects=False,
    )
    assert applied.status_code == 303, applied.text

    conn = db.connect(paths.db_file())
    try:
        server_state = _server_state(conn, master_key)
    finally:
        conn.close()
    oracle_state = _oracle_state(oracle_data)
    assert server_state, "服务端状态为空：导入没落库"
    assert server_state == oracle_state, "路由级导入与 core 预言机的结果不一致"


# ==================== 8. 迁移 v1 → v2 与降级保护 ====================


def _table_names(conn) -> set[str]:
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }


def test_migration_v1_to_v2_and_downgrade_protection(tmp_path):
    """走 ``db.migrate`` 的完整路径：v1 库升 v2、幂等、且"库比程序新"被拒绝。"""
    conn = db.connect(tmp_path / "iims.db")
    assert db.migrate(conn, target=1) == 1
    assert db.SCHEMA_VERSION == 2
    assert {"project", "http_target", "db_instance"} & _table_names(conn) == set()
    # 造一行 v1 数据，证明升级不改写历史
    conn.execute(
        "INSERT INTO user(id, username, password_json, created_at) VALUES ('u1','v1user','{}',?)",
        ("2026-09-16T00:00:00",),
    )
    conn.execute(
        "INSERT INTO membership(user_id, project_id, role_code, created_at) "
        "VALUES ('u1','p-0001','viewer','2026-09-16T00:00:00')"
    )

    assert db.migrate(conn) == 2
    assert {"project", "http_target", "db_instance"} <= _table_names(conn)
    assert [row["version"] for row in conn.execute("SELECT version FROM schema_version")] == [1, 2]
    indexes = {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    assert {"idx_session_expires", "idx_membership_project"} <= indexes
    assert conn.execute("SELECT COUNT(*) AS c FROM user").fetchone()["c"] == 1
    assert conn.execute("SELECT COUNT(*) AS c FROM membership").fetchone()["c"] == 1

    # 幂等：再跑一次不新增版本行
    assert db.migrate(conn) == 2
    assert conn.execute("SELECT COUNT(*) AS c FROM schema_version").fetchone()["c"] == 2

    # 降级保护：库比目标新 → 拒绝，且不留下半个迁移
    with pytest.raises(db.SchemaTooNewError) as err:
        db.migrate(conn, target=1)
    assert "降级保护" in str(err.value)
    assert db.schema_version(conn) == 2


# ==================== 9. 能力矩阵没被 S2 改动 ====================


def test_capability_matrix_unchanged_after_manage_projects(server_app):
    """三个**项目角色**的能力集合与 S1 完全一致；``MANAGE_PROJECTS`` 只属全局。"""
    assert {
        code: sorted(cap.value for cap in caps) for code, caps in rbac.ROLE_CAPABILITIES.items()
    } == {
        "project_admin": sorted(
            ["configure_schedule", "edit_project", "run_inspection", "share_reports", "view_reports"]
        ),
        "operator": sorted(["run_inspection", "view_reports"]),
        "viewer": sorted(["view_reports"]),
    }
    assert rbac.Capability.MANAGE_PROJECTS in rbac.GLOBAL_CAPABILITIES
    assert rbac.Capability.MANAGE_PROJECTS in rbac.ALL_CAPABILITIES
    for code, caps in rbac.ROLE_CAPABILITIES.items():
        assert rbac.Capability.MANAGE_PROJECTS not in caps, f"{code} 不该有 MANAGE_PROJECTS"
    # 非空跑护栏：矩阵本身真的被读到了（而不是空字典恒等）
    assert len(rbac.ROLE_CAPABILITIES) == 3


# ==================== 10. Task 6 的 scope-first 守卫再跑一次 ====================


def test_scope_first_guard_covers_every_dao_module():
    """Task 6 的守卫在这里**再跑一次**（同一个函数对象，不是抄一份弱的）。

    为什么重复：出口套件要能独立证明"行级防线 1 的签名约束没被 S2 的后续任务破坏"，
    而不是靠"去另一个模块翻"。
    """
    from tests.test_server_memberships import (
        test_every_scoped_dao_function_puts_scope_first_without_default as guard,
    )

    guard()


# ==================== 11. 源码扫描：项目路由的路径参数必须叫 project_id ====================


#: ``@router.<verb>("<path>"`` 的字面量（**只认源码里的字符串**——包装对象的 ``path`` 全是 None）。
_ROUTE_DECORATOR_RE = re.compile(
    r"""@router\.(?:get|post|put|patch|delete)\(\s*["']([^"']+)["']"""
)
#: ``/projects/`` 之下的路径占位符。
_PARAM_RE = re.compile(r"\{([^}/]+)\}")
#: 刻意例外：``/projects/import/{token}`` 的占位符标识"一次上传"而不是项目，不吃
#: ``require_project``。**显式列进允许清单**（而不是放宽断言），这样将来新增一条
#: ``/projects/import/{whatever}`` 之外的同形路由会响亮失败。
_PROJECT_ROUTE_ALLOWED = frozenset({"/projects/import/{token}"})


def _scan_project_routes() -> tuple[list[str], list[str]]:
    """扫 ``routes_*.py`` 源码，返回 ``(紧跟 /projects/ 之后是占位符的路由, 其余带占位符的项目路由)``。"""
    direct: list[str] = []
    other: list[str] = []
    for path in sorted((SERVER_ROOT / "web").glob("routes_*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = _ROUTE_DECORATOR_RE.search(line)
            if not match:
                continue
            route = match.group(1)
            if not route.startswith("/projects/"):
                continue
            if not _PARAM_RE.search(route):
                continue
            head = route[len("/projects/"):].split("/", 1)[0]
            (direct if head.startswith("{") else other).append(route)
    return direct, other


def test_every_project_route_names_its_path_param_project_id():
    """每条 ``/projects/{...}`` 路由的占位符都必须逐字叫 ``project_id``（源码扫描护栏）。

    理由：``deps.require_project`` **只从** ``request.path_params`` 取这个键。名字写错时
    依赖里的 ``project_id`` 为空 ⇒ 旧实现会退回查询串取值，实测 ``?project_id=<有权 slug>``
    是 **200 静默越权**（校验的 id ≠ 实际使用的 id）。单条页面用例会漏，只有扫描能长期钉住。

    **非空跑护栏**：先断言扫到的这类路由 ≥ 4——Task 10–13 落地后实际 17 条（见偏差记录），
    少了就说明扫描范围失效（glob 写错 / 正则不匹配），而不是"仓库里真的没有"。
    """
    direct, other = _scan_project_routes()
    assert len(direct) >= 4, f"只扫到 {len(direct)} 条 /projects/{{…}} 路由：扫描失效了？{direct}"
    offenders = [route for route in direct if not route.startswith("/projects/{project_id}")]
    assert not offenders, (
        f"这些项目路由的路径参数不叫 project_id（写成别的名字会让 require_project 拿不到 id）："
        f"{offenders}"
    )
    # 允许清单必须**恰好**覆盖"非直接占位符"的那几条：新增同形路由会响亮失败。
    assert set(other) == _PROJECT_ROUTE_ALLOWED, (
        f"/projects/ 之下带占位符但不在允许清单里的路由：{sorted(set(other) - _PROJECT_ROUTE_ALLOWED)}；"
        f"允许清单里却没扫到：{sorted(_PROJECT_ROUTE_ALLOWED - set(other))}"
    )
    assert "/projects/import/{token}" in other


# ==================== 12. bundle router 必须在 projects router 之前注册 ====================


def test_bundle_router_is_included_before_projects_router(server_app):
    """``app.routes`` 里 ``routes_bundle.router`` 的包装对象下标必须**小于** projects 的。

    **本环境实测（fastapi 0.141.1 / starlette 1.6.0）**：``include_router`` 产出的是
    ``fastapi.routing._IncludedRouter`` 包装对象（``path is None``、没有 ``.routes``，只有
    ``.original_router``）⇒ 不能按 ``route.path`` 找 ``APIRoute``。这里用
    ``getattr(r, "original_router", r)`` 解包（两种布局都成立）再按 **``is``** 找下标。
    """
    app = server_app[0]
    originals = [getattr(route, "original_router", route) for route in app.routes]
    assert originals, "app.routes 是空的：create_app 没挂任何路由？"

    def index_of(target) -> int | None:
        return next((i for i, candidate in enumerate(originals) if candidate is target), None)

    bundle_index = index_of(routes_bundle.router)
    projects_index = index_of(routes_projects.router)
    # **先断言两条都找到了**，别让裸 index() 的 ValueError 当护栏。
    assert bundle_index is not None, "app.routes 里找不到 routes_bundle.router 的包装对象"
    assert projects_index is not None, "app.routes 里找不到 routes_projects.router 的包装对象"
    assert bundle_index < projects_index, (
        f"routes_bundle 必须在 routes_projects **之前** include（否则 /projects/import 会被 "
        f"/projects/{{project_id}} 吞掉）：bundle 下标 {bundle_index}，projects 下标 {projects_index}"
    )


# ==================== 13. 模板源码扫描：插值不进内联 JS 字符串 ====================


#: 内联事件处理器属性里出现 Jinja 插值（``|tojson`` 修法也被否证：它在双引号属性里输出裸 ``"``）。
#: 正则比计划给的 ``\son[a-z]+="[^"]*\{\{`` 略宽（允许 ``=`` 两侧空白），是它的超集。
_INLINE_JS_INTERPOLATION_RE = re.compile(r"\son[a-z]+\s*=\s*\"[^\"]*\{\{")


def test_no_template_interpolates_into_inline_js_strings():
    """扫描模板**源码**：禁止把 Jinja 插值放进 ``on*="…"`` 内联事件处理器（存储型 XSS 面）。

    Task 10 评审实测复现过完整链路（项目管理员改项目名 → 超管点删除 → payload 在超管会话执行）。
    这条是那一类缺陷的长期源码护栏；它读模板文件内容，与框架版本无关。

    **非空跑护栏**：先断言扫到的模板文件数 ≥ 5（本轮实测 16 个 ``.html``）。
    阈值刻意保持 5 而不是钉成 16：它防的是"模板目录挪走 / glob 写错 ⇒ 扫到 0 条也全绿"，
    不是"模板数量不许缩水"。
    """
    files = sorted(TEMPLATES_DIR.glob("*.html"))
    assert len(files) >= 5, f"只扫到 {len(files)} 个模板（目录 {TEMPLATES_DIR}）：扫描失效了？"
    hits: list[tuple[str, int, str]] = []
    for path in files:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _INLINE_JS_INTERPOLATION_RE.search(line):
                hits.append((path.name, lineno, line.strip()))
    assert not hits, (
        "模板把 Jinja 插值放进了内联事件处理器的 JS 字符串（存储型 XSS）："
        f"{hits}"
    )


# ==================== 14. 出口套件：任何页面都不嵌套 form ====================


@pytest.mark.parametrize("label,template", PAGES, ids=[label for label, _ in PAGES])
def test_exit_criteria_no_page_nests_forms(server_client, forms_world, label, template):
    """把 ``tests/test_server_web_nested_forms.py`` 的扫描器**复用**进出口套件（不抄第二份）。

    真浏览器实测过这个缺陷（HTML5 form element pointer：内层 form 被忽略、行内删除按钮的
    form owner 变成批量表单），而 HTTP 层用例**看不到**它——所以出口套件必须包含渲染层扫描。
    """
    _login_as(server_client, "root", ADMIN_PASSWORD)
    url = _page_url(forms_world, template)
    response = server_client.get(url)
    assert response.status_code == 200, f"{label} 打不开：{response.status_code}"
    scanned = scan_form_nesting(response.text)
    assert scanned.max_depth <= 1, (
        f"{label}（{url}）出现嵌套 <form>（深度 {scanned.max_depth}）："
        f"行内按钮的 form owner 会被偷给外层表单。{scanned}"
    )
    assert scanned.opens == scanned.closes, f"{label} 的 <form>/</form> 不配对：{scanned}"
    assert scanned.final_depth == 0, f"{label} 渲染结束时还有未闭合的 form：{scanned}"


def _canonical_route(path: str) -> str:
    """把占位符名字抹平，好让 PAGES 的 ``{pid}`` 与路由的 ``{project_id}`` 可比。"""
    return _PARAM_RE.sub("{p}", path)


#: PAGES 覆盖不到、但有独立用例覆盖的 S2 GET 页面（**新增页面必须进 PAGES 或这里**）。
_PAGES_EXCEPTIONS = {
    _canonical_route("/projects/import/{token}"): (
        "导入预览页需要一个真实上传 token，无法静态渲染；"
        "它的嵌套 form 由 tests/test_server_web_bundle_import.py::"
        "test_preview_page_has_no_nested_forms 覆盖"
    ),
}


def _called_names(node: ast.AST) -> set[str]:
    """函数体里以裸名字调用的全部函数名（本模块的``_list_page`` / ``render`` 都在内）。"""
    return {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }


def _s2_page_get_routes() -> set[str]:
    """S2 各 ``routes_*.py`` 里**会渲染页面**的 GET 路由。

    路由函数普遍把渲染委托给 ``_list_page`` / ``_form_page`` / ``_not_found`` 这类同模块助手，
    所以"是否渲染"要用**一次传递闭包**判：直接或间接调用到 ``render(...)`` 的函数都算。
    只看路由函数自己有没有 ``render`` 会得到 0 条（实测），那正是"扫描失效"的假绿。
    """
    routes: set[str] = set()
    for module in (routes_projects, routes_targets, routes_instances, routes_bundle):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        functions = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        renders = {node.name for node in functions if "render" in _called_names(node)}
        changed = True
        while changed:
            changed = False
            for node in functions:
                if node.name in renders:
                    continue
                if _called_names(node) & renders:
                    renders.add(node.name)
                    changed = True
        for node in functions:
            if node.name not in renders:
                continue
            for decorator in node.decorator_list:
                if not (
                    isinstance(decorator, ast.Call)
                    and isinstance(decorator.func, ast.Attribute)
                    and decorator.func.attr == "get"
                    and decorator.args
                    and isinstance(decorator.args[0], ast.Constant)
                    and isinstance(decorator.args[0].value, str)
                ):
                    continue
                routes.add(decorator.args[0].value)
    return routes


def test_exit_criteria_pages_list_covers_every_s2_get_page():
    """**源码扫描护栏**：``PAGES`` 清单必须覆盖 S2 各 ``routes_*.py`` 里所有渲染页面的 GET 路由。

    少了任何一条就红——这样 Task 13/后续新增页面不会被漏出"无嵌套 form"的出口扫描。
    动态 token 的导入预览页走 :data:`_PAGES_EXCEPTIONS`（有独立用例覆盖），
    但它同样在"必须显式登记"的意义上被这条守着：新增一个页面既不进 PAGES 也不进例外表 → 红。
    """
    routes = _s2_page_get_routes()
    # 非空跑护栏：实际 10 条（projects 2 + targets 3 + instances 3 + bundle 2）
    assert len(routes) >= 6, f"S2 里会渲染页面的 GET 路由只扫到 {len(routes)} 条：{sorted(routes)}"
    covered = {_canonical_route(template) for _, template in PAGES}
    assert covered, "PAGES 清单是空的：扫描失效"
    missing = sorted(
        route
        for route in routes
        if _canonical_route(route) not in covered
        and _canonical_route(route) not in _PAGES_EXCEPTIONS
    )
    assert not missing, (
        f"这些 S2 GET 页面没被 PAGES 清单覆盖（新增页面请补进 PAGES 或 _PAGES_EXCEPTIONS）：{missing}"
    )
