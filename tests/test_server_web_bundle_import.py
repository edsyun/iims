# tests/test_server_web_bundle_import.py
"""Task 13：配置包导入页面（上传 → 预览 → 按项目选模式 → 落库）。

**四步式 HTTP 流程**（计划 Task 13）：``GET /projects/import``（表单）→ ``POST``（上传，303 到
预览）→ ``GET /projects/import/{token}``（预览 + 每项目 ``<select>``）→ ``POST``（重输口令 +
模式 + 二次确认 → 落库 → 303 到 ``/projects?imported=1``）。

**权限**：整条链路是**全局** ``MANAGE_PROJECTS``（导入会新建/覆盖项目，属全局动作），
非超管一律 404（与"不存在"字节一致，无存在性 oracle）。

**口令是硬边界**（AGENTS §2 第 6 条）：只在内存用，不落盘、不入库、不入审计、不入日志、
不进 URL/重定向、不进任何响应体；预览件（落盘的展示数据）里**只有计划字段**，逐字段可核
没有密码/密文/webhook/口令。

**上传件**：``<IIMS_DATA_DIR>/imports/<uuid4 hex>.iims.json``（0600，路径只由 token 决定，
绝不使用上传的 ``filename``）+ 同目录 ``<token>.preview.json``（0600，展示件，含上传者 user_id）。
每次新上传顺手清理 **1 小时**前的残留。

**路由顺序护栏**（Task 10 评审 F5-1）：``routes_bundle`` 必须在 ``routes_projects`` **之前**
``include_router``——Starlette 线性首命中，``/projects/{project_id}`` 会吞掉 ``/projects/import``。
本模块最后一条用例就是那条 HTTP 验收（改坏 → 必须红）。
"""

from __future__ import annotations

import json
import os
import re
import stat as stat_module
import threading
import time
import uuid
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

import httpx  # noqa: E402

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server.core import project_bundle as core_bundle  # noqa: E402
from iims_server import db, paths, secretstore  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from iims_server.web import routes_bundle  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402
from tests.test_server_bundle_import import (  # noqa: E402
    PP,
    _build_bundle,
    _instance,
    _new_instance,
    _new_target,
    _target,
)

#: 超管（``server_admin`` 夹具建的 ``root``）。
ADMIN = "root"
ADMIN_PASSWORD = "RootSecret123"
#: 第二个超管：用于"超管 B 打开超管 A 的 token"。
SECOND_ADMIN = "root2"
SECOND_ADMIN_PASSWORD = "RootSecret456"
#: 普通用户口令（``server_user`` 夹具建的 ``alice``）。
USER_PASSWORD = "Secret123456"

#: token 必须是 uuid4().hex（32 个小写十六进制字符）——存储路径只由它决定。
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")

#: "整库快照"覆盖的表（刻意**不含** ``session``：每个请求都会滑动过期刷新它）。
_SNAP_TABLES = ("project", "http_target", "db_instance", "audit_log", "membership", "user")

#: 页面提示文案（**测试里另写一份**：文案被改坏时响亮失败，而不是与实现共用一个字面量）。
NO_SECRETS_HINT = "该包不含密码，导入后需要手工补"
CLEARED_HINT = "现有口令将被清空"
NAME_MATCH_HINT = "本地存在同名但身份不同的项目"


# ---------- 夹具与助手 ----------


@pytest.fixture
def second_admin(server_app):
    """再建一个超管（能力上同样能导入，所以"上传者绑定"必须靠 user_id 而不是能力）。"""
    conn = db.connect(paths.db_file())
    user = users_dao.create(
        conn,
        username=SECOND_ADMIN,
        password_record=core_auth.make_password_record(SECOND_ADMIN_PASSWORD),
        is_superadmin=True,
    )
    conn.close()
    return user


def _login_as(client, username: str, password: str) -> None:
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str = "/projects/import") -> str:
    """从页面隐藏域取当前会话的有效 CSRF（与真实浏览器提交的值同源）。"""
    return extract_csrf(client.get(path).text)


def _spec(name, *, slug="", project_id="", targets=(), instances=(), share=None,
          customer="", note=""):
    return {
        "name": name,
        "slug": slug or f"p-{uuid.uuid4().hex[:6]}",
        "project_id": project_id,
        "customer": customer,
        "note": note,
        "targets": [dict(item) for item in targets],
        "instances": [dict(item) for item in instances],
        "share": dict(share or {}),
    }


def _master_key() -> bytes:
    return secretstore.load_master_key()


def _seed_local(name, *, slug=None, project_id=None, targets=(), instances=()) -> str:
    """在服务端库里造一个本地项目（表口径），返回 slug。"""
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(
            all_scope(), conn, name=name, slug=slug, project_id=project_id
        )
        targets_dao.replace_all(
            all_scope(), conn, project.slug, [_new_target(item) for item in targets]
        )
        instances_dao.replace_all(
            all_scope(), conn, project.slug,
            [_new_instance(item) for item in instances],
            _master_key(),
        )
        return project.slug
    finally:
        conn.close()


def _uploads_dir() -> Path:
    return paths.data_dir() / "imports"


def _upload(client, bundle: Path, *, passphrase: str = PP, filename: str = "bundle.iims.json"):
    token = _csrf(client)
    return client.post(
        "/projects/import",
        data={"csrf_token": token, "passphrase": passphrase},
        files={"file": (filename, Path(bundle).read_bytes(), "application/json")},
        follow_redirects=False,
    )


def _token_of(response) -> str:
    location = response.headers.get("location", "")
    assert location.startswith("/projects/import/"), location
    return location.rsplit("/", 1)[-1]


def _db_snapshot() -> dict:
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


def _audit_rows(action: str) -> list:
    conn = db.connect(paths.db_file())
    try:
        return conn.execute(
            "SELECT * FROM audit_log WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
    finally:
        conn.close()


def _project_count() -> int:
    conn = db.connect(paths.db_file())
    try:
        return int(conn.execute("SELECT COUNT(*) AS c FROM project").fetchone()["c"])
    finally:
        conn.close()


def _multipart_body(boundary: str, fields: dict, filename: str, payload: bytes) -> bytes:
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        )
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
        f'filename="{filename}"\r\nContent-Type: application/json\r\n\r\n'
    )
    return "".join(parts).encode() + payload + f"\r\n--{boundary}--\r\n".encode()


def _chunks(data: bytes, size: int = 8192):
    for index in range(0, len(data), size):
        yield data[index : index + size]


# ---------- 1. 权限与路由顺序 ----------


def test_import_requires_superadmin(server_client, server_user, tmp_path):
    """项目管理员（此处用无任何全局能力的普通用户）：GET 与 POST 都 404，零副作用。"""
    bundle = _build_bundle(tmp_path, "perm", [_spec("甲项目", targets=[_target("门户系统-一", "https://a/")])])
    _login_as(server_client, "alice", USER_PASSWORD)
    before = _db_snapshot()

    get_response = server_client.get("/projects/import", follow_redirects=False)
    assert get_response.status_code == 404, get_response.text
    post_response = server_client.post(
        "/projects/import",
        data={"csrf_token": "x", "passphrase": PP},
        files={"file": ("b.iims.json", bundle.read_bytes(), "application/json")},
        follow_redirects=False,
    )
    assert post_response.status_code == 404, post_response.text
    assert _db_snapshot() == before
    assert not _uploads_dir().exists() or not any(_uploads_dir().iterdir())


def test_unauthenticated_import_redirects_to_login(server_client):
    response = server_client.get("/projects/import", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


def test_import_form_route_is_not_swallowed_by_project_detail(server_client, server_admin):
    """**Task 10 评审 F5-1 的顺序护栏**：超管 ``GET /projects/import`` 必须是导入表单。

    Starlette **按注册顺序线性首命中**：若 ``routes_bundle`` 被挪到 ``projects_router`` 之后，
    ``/projects/{project_id}`` 会把 ``"import"`` 当 slug → 项目详情/404，这条立刻红。
    """
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    response = server_client.get("/projects/import")
    assert response.status_code == 200, (
        f"导入表单被 /projects/{{project_id}} 吞掉了（得到 {response.status_code}）"
    )
    assert 'enctype="multipart/form-data"' in response.text
    assert 'action="/projects/import"' in response.text
    assert 'name="passphrase"' in response.text


# ---------- 2. 上传 → 预览 ----------


def test_upload_then_preview_shows_planned_modes_and_counts(server_client, server_admin, tmp_path):
    """上传真包 → 303 到预览；预览逐项目给出 slug / 计数 / 默认模式 / 模式下拉。"""
    bundle = _build_bundle(tmp_path, "one", [_spec(
        "甲项目", slug="p-src-a", project_id="id-a",
        targets=[_target("门户系统-一", "https://a/"), _target("门户系统-二", "https://b/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "pw-1")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    upload = _upload(server_client, bundle)
    assert upload.status_code == 303, upload.text
    token = _token_of(upload)
    assert _TOKEN_RE.match(token), f"token 不是 uuid4 hex：{token!r}"

    page = server_client.get(f"/projects/import/{token}")
    assert page.status_code == 200, page.text
    body = page.text
    assert "甲项目" in body
    assert "p-src-a" in body                      # 将沿用的 slug
    assert 'name="mode:id-a"' in body              # 稳定身份 = 包里的 project_id
    for mode in ("new", "overwrite", "merge"):
        assert f'value="{mode}"' in body
    assert "3 / 0 / 0" in body   # 新增 = 2 个 HTTP + 1 个实例（表口径的合并计数）


def test_preview_warns_when_bundle_has_no_secrets(server_client, server_admin, tmp_path):
    """``contains_secrets=False`` 的提示保留，但只是**辅助信息**（主提示按 passwords_cleared）。"""
    bundle = _build_bundle(
        tmp_path, "nosec",
        [_spec("甲项目", slug="p-src-n", project_id="id-n",
               instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "")])],
        include_secrets=False,
    )
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    body = server_client.get(f"/projects/import/{token}").text
    assert NO_SECRETS_HINT in body


def test_preview_never_writes(server_client, server_admin, tmp_path):
    """**预览只读**：上传（内含一次 ``preview()``）与预览 GET 之后整库快照不变。"""
    bundle = _build_bundle(tmp_path, "ro", [_spec(
        "甲项目", slug="p-src-ro", project_id="id-ro",
        targets=[_target("门户系统-一", "https://a/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "pw-1")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    before = _db_snapshot()
    token = _token_of(_upload(server_client, bundle))
    assert server_client.get(f"/projects/import/{token}").status_code == 200
    assert _db_snapshot() == before


def test_preview_page_has_no_nested_forms(server_client, server_admin, tmp_path):
    """预览页也受 Task 12 的"无嵌套 form"约束（/projects/import 已进扫描清单，这条钉预览页）。"""
    from tests.test_server_web_nested_forms import scan_form_nesting

    bundle = _build_bundle(tmp_path, "nf", [_spec(
        "甲项目", slug="p-src-nf", project_id="id-nf",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    scanned = scan_form_nesting(server_client.get(f"/projects/import/{token}").text)
    assert scanned.max_depth <= 1, scanned
    assert scanned.opens == scanned.closes, scanned
    assert scanned.final_depth == 0, scanned


# ---------- 3. 落库 ----------


def test_apply_new_mode_creates_projects_and_items(server_client, server_admin, tmp_path):
    """端到端：页面 POST → 库里出现项目与检查项，``system`` 已回填。"""
    bundle = _build_bundle(tmp_path, "apply", [_spec(
        "甲项目", slug="p-src-ap", project_id="id-ap",
        targets=[_target("甲系统-一", "https://a/"), _target("甲系统-二", "https://b/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "pw-1")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))

    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-ap": "new"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert response.headers["location"].startswith("/projects?imported=1")

    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.get(all_scope(), conn, "p-src-ap")
        assert project is not None
        rows = targets_dao.list_for_project(all_scope(), conn, "p-src-ap")
        assert {row.name for row in rows} == {"甲系统-一", "甲系统-二"}
        assert all(row.system == "甲系统" for row in rows)
        assert len(instances_dao.list_for_project(all_scope(), conn, "p-src-ap")) == 1
    finally:
        conn.close()


def test_apply_merge_mode_is_idempotent_across_uploads(server_client, server_admin, tmp_path):
    """同一包导两次（重新上传 = 新 token）→ 项目数与检查项数都不变。

    计划原文写"同一 token 二次导入"；但计划同时要求"落库后删除上传件"（用例第 9 条），
    所以同一 token 第二次必然 404。等价验收落在"重新上传同一包"上（见偏差记录）。
    """
    bundle = _build_bundle(tmp_path, "idem", [_spec(
        "甲项目", slug="p-src-idem", project_id="id-idem",
        targets=[_target("门户系统-一", "https://a/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "pw-1")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)

    for _ in range(2):
        token = _token_of(_upload(server_client, bundle))
        response = server_client.post(
            f"/projects/import/{token}",
            data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
                  "passphrase": PP, "mode:id-idem": "merge"},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text

    conn = db.connect(paths.db_file())
    try:
        projects = [p for p in projects_dao.list_visible(all_scope(), conn) if p.name == "甲项目"]
        assert len(projects) == 1
        assert len(targets_dao.list_for_project(all_scope(), conn, projects[0].slug)) == 1
    finally:
        conn.close()


def test_apply_removes_the_upload_file(server_client, server_admin, tmp_path):
    bundle = _build_bundle(tmp_path, "rm", [_spec(
        "甲项目", slug="p-src-rm", project_id="id-rm",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    upload_path = _uploads_dir() / f"{token}.iims.json"
    sidecar_path = _uploads_dir() / f"{token}.preview.json"
    assert upload_path.is_file() and sidecar_path.is_file()

    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-rm": "new"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert not upload_path.exists(), "落库后上传件必须删除"
    assert not sidecar_path.exists(), "落库后展示件也必须删除"


def test_import_is_audited_without_secrets(server_client, server_admin, tmp_path):
    """审计有动作与计数，**口令/密码明文不在**（detail、其它列、响应体全搜）。"""
    bundle = _build_bundle(tmp_path, "audit", [_spec(
        "甲项目", slug="p-src-au", project_id="id-au",
        targets=[_target("门户系统-一", "https://a/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "库里口令-丙")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-au": "new"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    rows = _audit_rows("import_bundle")
    assert len(rows) == 1
    row = rows[0]
    detail = json.loads(row["detail_json"])
    assert detail["contains_secrets"] is True
    assert any(item.get("slug") == "p-src-au" for item in detail["projects"])
    assert PP not in row["detail_json"]
    assert "库里口令-丙" not in row["detail_json"]
    for column in row.keys():
        assert PP not in str(row[column])


# ---------- 4. 口令与密钥的硬边界 ----------


def test_bad_passphrase_is_chinese_200_error_and_no_writes(server_client, server_admin, tmp_path):
    """上传时口令错 → 200 中文错误 + **不留下任何临时文件**；apply 时口令错同样零写入。"""
    bundle = _build_bundle(tmp_path, "badpp", [_spec(
        "甲项目", slug="p-src-bp", project_id="id-bp",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    before = _db_snapshot()

    bad = _upload(server_client, bundle, passphrase="完全错误的口令")
    assert bad.status_code == 200, bad.text
    assert "口令" in bad.text
    assert _db_snapshot() == before
    assert not _uploads_dir().exists() or not any(_uploads_dir().iterdir()), (
        "口令错误不该留下临时上传件"
    )

    token = _token_of(_upload(server_client, bundle))
    after_upload = _db_snapshot()
    apply_response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": "还是错的", "mode:id-bp": "new"},
        follow_redirects=False,
    )
    assert apply_response.status_code == 200, apply_response.text
    assert "口令" in apply_response.text
    assert _db_snapshot() == after_upload
    assert (_uploads_dir() / f"{token}.iims.json").is_file(), "失败时保留上传件供重试"


def test_passphrase_never_appears_in_any_response_or_file(server_client, server_admin, tmp_path):
    """口令不进响应、不进上传件、不进展示件、不进库（库整表搜）。"""
    bundle = _build_bundle(tmp_path, "nopass", [_spec(
        "甲项目", slug="p-src-np", project_id="id-np",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    upload = _upload(server_client, bundle)
    assert PP not in upload.text
    token = _token_of(upload)
    page = server_client.get(f"/projects/import/{token}")
    assert PP not in page.text

    for name in (f"{token}.iims.json", f"{token}.preview.json"):
        raw = (_uploads_dir() / name).read_bytes()
        assert PP.encode() not in raw, f"{name} 里出现了口令"

    conn = db.connect(paths.db_file())
    try:
        for table in _SNAP_TABLES:
            for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                assert PP not in " ".join(str(value) for value in tuple(row))
    finally:
        conn.close()


def test_upload_without_a_file_is_a_chinese_200_error(server_client, server_admin):
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    response = server_client.post(
        "/projects/import",
        data={"csrf_token": _csrf(server_client), "passphrase": PP},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    assert "请选择" in response.text
    assert not _uploads_dir().exists() or not any(_uploads_dir().iterdir())


# ---------- 5. 上传件的存放、权限、清理与路径穿越 ----------


def test_upload_storage_path_never_uses_uploaded_filename(server_client, server_admin, tmp_path):
    """``filename`` 只用来展示，**绝不**参与存储路径（路径穿越面）。"""
    bundle = _build_bundle(tmp_path, "trav", [_spec(
        "甲项目", slug="p-src-tv", project_id="id-tv",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle, filename="../../evil.json"))
    names = sorted(entry.name for entry in _uploads_dir().iterdir())
    assert names == [f"{token}.iims.json", f"{token}.preview.json"], names
    assert all("evil" not in name for name in names)
    assert not (paths.data_dir().parent / "evil.json").exists()
    assert not (paths.data_dir() / "evil.json").exists()


def test_uploaded_files_are_owner_only(server_client, server_admin, tmp_path):
    """上传件与展示件都必须是 ``0600``（``stat`` 实测，不信 umask 或文档）。"""
    bundle = _build_bundle(tmp_path, "perm6", [_spec(
        "甲项目", slug="p-src-p6", project_id="id-p6",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    for name in (f"{token}.iims.json", f"{token}.preview.json"):
        mode = stat_module.S_IMODE((_uploads_dir() / name).stat().st_mode)
        assert mode == 0o600, f"{name} 权限是 {oct(mode)}，应为 0o600"


def test_stale_uploads_are_cleaned_on_next_upload(server_client, server_admin, tmp_path):
    """超过 1 小时的残留：下次上传时被顺手清掉；刚上传的那个**不能**被删。"""
    bundle = _build_bundle(tmp_path, "stale", [_spec(
        "甲项目", slug="p-src-st", project_id="id-st",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)

    uploads = _uploads_dir()
    uploads.mkdir(parents=True, exist_ok=True)
    stale = uploads / f"{uuid.uuid4().hex}.iims.json"
    stale.write_text("{}", encoding="utf-8")
    old = time.time() - 2 * 60 * 60
    os.utime(stale, (old, old))

    token = _token_of(_upload(server_client, bundle))
    assert not stale.exists(), "超过 1 小时的残留必须被清掉"
    assert (uploads / f"{token}.iims.json").is_file(), "刚上传的那份不能被误删"
    assert (uploads / f"{token}.preview.json").is_file()


def test_preview_sidecar_contains_no_secret_fields(server_client, server_admin, tmp_path):
    """落盘的展示件逐字段可核：只有计划字段，没有密码/密文/webhook/口令。"""
    bundle = _build_bundle(tmp_path, "sc", [_spec(
        "甲项目", slug="p-src-sc", project_id="id-sc",
        targets=[_target("门户系统-一", "https://a/")],
        instances=[_instance("缓存系统-一", "redis", "10.0.0.1", "展示件口令-丁")],
        share={"feishu_webhook": "https://open.feishu.cn/hook/secret-token-xyz"},
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    raw = (_uploads_dir() / f"{token}.preview.json").read_text(encoding="utf-8")
    for forbidden in ("展示件口令-丁", "secret-token-xyz", PP, "password_enc", "passphrase"):
        assert forbidden not in raw, f"展示件里出现了 {forbidden!r}"
    data = json.loads(raw)
    assert data["uploaded_by"], "展示件必须带上上传者 user_id（用于第 3/4 步的绑定校验）"
    assert data["plans"] and data["plans"][0]["key"] == "id-sc"


# ---------- 6. 大小限制与流式上传 ----------


def test_oversized_upload_is_rejected_with_chinese_error(
    server_client, server_admin, tmp_path, monkeypatch
):
    """超过 ``MAX_FILE_BYTES`` → 200 中文「太大」，且**不留下临时文件**。

    不真写 20 MB：把上限调小即可（路由与 core 都按**调用时**读这个常量）。
    """
    monkeypatch.setattr(core_bundle, "MAX_FILE_BYTES", 1024)
    bundle = _build_bundle(tmp_path, "big", [_spec(
        "甲项目", slug="p-src-big", project_id="id-big",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    payload = bundle.read_bytes() + b" " + b"x" * 4096
    big = tmp_path / "big.iims.json"
    big.write_bytes(payload)
    assert len(payload) > 1024

    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    response = _upload(server_client, big, filename="big.iims.json")
    assert response.status_code == 200, response.text
    assert "太大" in response.text
    assert not _uploads_dir().exists() or not any(_uploads_dir().iterdir())


def test_chunked_upload_without_content_length_is_rejected_when_too_big(
    server_client, server_admin, tmp_path, monkeypatch
):
    """**没有 Content-Length** 的分块上传同样被拒——证明上限是在**读取过程中**强制的。"""
    monkeypatch.setattr(core_bundle, "MAX_FILE_BYTES", 1024)
    bundle = _build_bundle(tmp_path, "chunk", [_spec(
        "甲项目", slug="p-src-ck", project_id="id-ck",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    payload = bundle.read_bytes() + b" " + b"y" * 8192

    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    boundary = "----iims-test-boundary"
    body = _multipart_body(
        boundary,
        {"csrf_token": _csrf(server_client), "passphrase": PP},
        "chunk.iims.json",
        payload,
    )
    # 运输层事实：迭代器 body ⇒ 只有 Transfer-Encoding: chunked，没有 Content-Length
    probe = httpx.Request(
        "POST", "http://test/projects/import", content=_chunks(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    assert "content-length" not in {key.lower() for key in probe.headers}
    assert probe.headers.get("transfer-encoding") == "chunked"

    response = server_client.post(
        "/projects/import",
        content=_chunks(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    assert "太大" in response.text
    assert not _uploads_dir().exists() or not any(_uploads_dir().iterdir())


# ---------- 7. token 绑定与防御性解析 ----------


def test_upload_token_is_not_guessable_and_other_users_cannot_use_it(
    server_client, server_admin, second_admin, tmp_path
):
    """超管 A 的 token 由超管 B 打开 → 404（两个超管能力相同，靠 user_id 绑定区分）。"""
    bundle = _build_bundle(tmp_path, "bind", [_spec(
        "甲项目", slug="p-src-bd", project_id="id-bd",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    assert _TOKEN_RE.match(token), f"token 不是 uuid4 hex：{token!r}"
    assert token != uuid.uuid4().hex

    _login_as(server_client, SECOND_ADMIN, SECOND_ADMIN_PASSWORD)
    assert server_client.get(f"/projects/import/{token}").status_code == 404
    forbidden = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client), "passphrase": PP, "mode:id-bd": "new"},
        follow_redirects=False,
    )
    assert forbidden.status_code == 404, forbidden.text
    assert _project_count() == 0


def test_missing_or_unknown_token_is_404(server_client, server_admin):
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    assert server_client.get(f"/projects/import/{uuid.uuid4().hex}").status_code == 404
    assert server_client.get("/projects/import/not-a-token").status_code == 404


def test_corrupt_preview_sidecar_is_not_500(server_client, server_admin, tmp_path):
    bundle = _build_bundle(tmp_path, "corrupt", [_spec(
        "甲项目", slug="p-src-cp", project_id="id-cp",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    (_uploads_dir() / f"{token}.preview.json").write_text("{ 这不是 JSON", encoding="utf-8")
    response = server_client.get(f"/projects/import/{token}", follow_redirects=False)
    assert response.status_code in (200, 404), response.text
    if response.status_code == 200:
        assert "损坏" in response.text or "过期" in response.text


# ---------- 8. 模式回落（绝不把"命中已有项目"静默当 new） ----------


def _matching_world(tmp_path):
    """本地已有同项目（id 故意不同 ⇒ 只能按 name 命中）+ 包内同名项目。"""
    bundle = _build_bundle(tmp_path, "fallback", [_spec(
        "甲项目", slug="p-src-fb", project_id="id-bundle",
        targets=[
            _target("门户系统-一", "https://from-bundle/"),
            _target("门户系统-二", "https://new/"),
        ],
    )])
    _seed_local(
        "甲项目", slug="p-local-fb", project_id="id-local",
        targets=[_target("门户系统-一", "https://from-local/"),
                 _target("本地独有-一", "https://local-only/")],
    )
    return bundle


@pytest.mark.parametrize("payload", [{}, {"mode:id-bundle": "bogus"}],
                         ids=["missing", "unknown"])
def test_missing_or_unknown_mode_falls_back_to_preview_default(
    server_client, server_admin, tmp_path, payload
):
    """缺 ``mode:<key>`` 或值非法 → 回落预览的默认模式（命中 → merge），**不是 new**。"""
    bundle = _matching_world(tmp_path)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    data = {"csrf_token": _csrf(server_client, f"/projects/import/{token}"), "passphrase": PP}
    data.update(payload)
    response = server_client.post(
        f"/projects/import/{token}", data=data, follow_redirects=False
    )
    assert response.status_code == 303, response.text

    conn = db.connect(paths.db_file())
    try:
        assert _project_count() == 1, "命中已有项目时不该新建第二个项目"
        rows = {row.name: row for row in targets_dao.list_for_project(all_scope(), conn, "p-local-fb")}
        assert set(rows) == {"门户系统-一", "门户系统-二", "本地独有-一"}, "merge 应保留本地独有条目"
        assert rows["门户系统-一"].url == "https://from-bundle/"      # 同名以包为准
        assert rows["本地独有-一"].url == "https://local-only/"       # 本地独有保留
    finally:
        conn.close()


def test_extra_form_keys_are_ignored(server_client, server_admin, tmp_path):
    """表单里多出来的、不在本包里的 key 直接忽略（不改语义、不报错）。"""
    bundle = _matching_world(tmp_path)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-bundle": "merge",
              "mode:不属于本包": "overwrite", "mode:": "new"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert _project_count() == 1


# ---------- 9. 二次确认（passwords_cleared / 覆盖） ----------


def test_merge_warns_and_requires_confirmation_when_passwords_cleared(
    server_client, server_admin, tmp_path
):
    """评审 F1 的端到端验收：逐项目给出「现有口令将被清空」+ 具体条数；不勾确认不落库。"""
    bundle = _build_bundle(tmp_path, "cleared", [_spec(
        "合并项目", slug="p-src-cl", project_id="id-cl",
        instances=[
            _instance("缓存系统-空", "redis", "10.0.0.9", ""),
            _instance("缓存系统-有", "redis", "10.0.0.8", "包里口令-甲"),
        ],
    )])
    _seed_local(
        "合并项目", slug="p-local-cl", project_id="id-local-cl",
        instances=[_instance("缓存系统-空", "redis", "10.0.0.9", "本地口令-乙")],
    )
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))

    page = server_client.get(f"/projects/import/{token}")
    assert page.status_code == 200
    assert CLEARED_HINT in page.text
    assert "1" in page.text  # 具体条数（1 条）
    assert NAME_MATCH_HINT in page.text, "仅同名命中必须给出安全阀提示"

    before = _db_snapshot()
    no_confirm = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-cl": "merge"},
        follow_redirects=False,
    )
    assert no_confirm.status_code == 200, no_confirm.text
    assert "确认" in no_confirm.text
    assert _db_snapshot() == before, "没勾二次确认时不能有任何写入"

    confirmed = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-cl": "merge", "confirm": "1"},
        follow_redirects=False,
    )
    assert confirmed.status_code == 303, confirmed.text

    conn = db.connect(paths.db_file())
    try:
        rows = {row.name: row for row in
                instances_dao.list_for_project(all_scope(), conn, "p-local-cl")}
        assert rows["缓存系统-空"].password_enc == "", "勾了确认后口令真的被清空"
        assert rows["缓存系统-有"].password_enc != ""
    finally:
        conn.close()


def test_overwrite_requires_confirmation(server_client, server_admin, tmp_path):
    """覆盖同样是破坏性操作：预览页要给出提示，且未勾确认不落库。"""
    bundle = _build_bundle(tmp_path, "ow", [_spec(
        "合并项目", slug="p-src-ow", project_id="id-ow",
        targets=[_target("门户系统-一", "https://from-bundle/")],
    )])
    _seed_local(
        "合并项目", slug="p-local-ow", project_id="id-local-ow",
        targets=[_target("门户系统-一", "https://from-local/")],
    )
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))

    before = _db_snapshot()
    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-ow": "overwrite"},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    assert _db_snapshot() == before


# ---------- 10. 摘要页不反射查询串 ----------


def test_imported_summary_is_generated_and_never_reflects_query_text(server_client, server_admin):
    """``?imported=1`` 的摘要由**后端按整数计数**生成，查询串里的文本绝不反射。"""
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)

    injected = server_client.get("/projects?imported=1&created=<script>alert(1)</script>")
    assert injected.status_code == 200
    assert "alert(1)" not in injected.text
    assert "<script>alert" not in injected.text

    summary = server_client.get("/projects?imported=1&created=2&items=5")
    assert summary.status_code == 200
    assert "新建 2 个项目" in summary.text
    assert "共写入 5 条配置项" in summary.text


def test_csrf_required_on_every_post(server_client, server_admin, tmp_path):
    bundle = _build_bundle(tmp_path, "csrf", [_spec(
        "甲项目", slug="p-src-cs", project_id="id-cs",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)

    upload = server_client.post(
        "/projects/import",
        data={"passphrase": PP},
        files={"file": ("b.iims.json", bundle.read_bytes(), "application/json")},
        follow_redirects=False,
    )
    assert upload.status_code == 400, upload.text

    token = _token_of(_upload(server_client, bundle))
    apply_response = server_client.post(
        f"/projects/import/{token}",
        data={"passphrase": PP, "mode:id-cs": "new"},
        follow_redirects=False,
    )
    assert apply_response.status_code == 400, apply_response.text


# ---------- 11. 同一 token 的并发 apply：原子占用（评审 F1） ----------


def test_concurrent_apply_with_same_token_imports_exactly_once(
    server_client, server_admin, tmp_path, monkeypatch
):
    """**评审 F1 的核心回归**：双击「开始导入」不能复制出第二个项目。

    两个线程并发 POST 同一 token（显式 ``mode:<id>=new``）→ **恰好一个 303 落库**
    （项目 +1、``import_bundle`` 审计 1 行），另一个 200 中文且零副作用。

    复现真实竞态：用一个 2 方屏障把**两个请求都钉在 ``apply`` 入口**——它们此刻已经越过
    ``_load_upload`` 与 ``preview``，正是"双击"时两个请求会一起落库的窗口。有占用锁时只有
    一个人能走到屏障（另一个在 claim 处被挡下），屏障超时后独自继续。
    """
    bundle = _build_bundle(tmp_path, "race", [_spec(
        "并发项目", slug="p-src-cc", project_id="id-cc",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    data = {
        "csrf_token": _csrf(server_client, f"/projects/import/{token}"),
        "passphrase": PP,
        "mode:id-cc": "new",
    }

    barrier = threading.Barrier(2)
    first_reached = threading.Event()
    real_apply = routes_bundle._apply_sync

    def gated_apply(*args, **kwargs):
        first_reached.set()                  # 让主线程确定"first 已抢到占用、走到 apply"
        try:
            barrier.wait(timeout=2)          # 两个请求都到 apply 才一起放行
        except threading.BrokenBarrierError:
            pass                             # 有占用锁时只有一个人到，超时后独自继续
        return real_apply(*args, **kwargs)

    monkeypatch.setattr(routes_bundle, "_apply_sync", gated_apply)

    outcomes: dict[str, httpx.Response] = {}

    def post(name: str) -> None:
        outcomes[name] = server_client.post(
            f"/projects/import/{token}", data=data, follow_redirects=False
        )

    first = threading.Thread(target=post, args=("first",), daemon=True)
    first.start()
    assert first_reached.wait(timeout=10), "第一个请求没有走到 apply（占用/屏障没生效）"
    second = threading.Thread(target=post, args=("second",), daemon=True)
    second.start()
    first.join(timeout=15)
    second.join(timeout=15)
    assert not first.is_alive() and not second.is_alive(), "请求线程没有结束"

    codes = {name: response.status_code for name, response in outcomes.items()}
    # 先断言"没有复制项目"：去掉占用锁后这里会红，消息带上状态码/项目数/审计行数
    projects = _project_count()
    audits = len(_audit_rows("import_bundle"))
    assert projects == 1, (
        f"同一 token 的并发 apply 复制出了第二个项目"
        f"（状态码 {codes}，项目数 {projects}，审计 {audits} 行）"
    )
    assert audits == 1, f"并发 apply 写了 {audits} 行审计（状态码 {codes}）"

    # 第一个抢到占用并落库；第二个被占用挡下
    assert outcomes["first"].status_code == 303, outcomes["first"].text
    assert outcomes["second"].status_code == 200, outcomes["second"].text
    assert "正在处理中或已完成" in outcomes["second"].text


def test_failed_apply_releases_the_claim_so_the_user_can_retry(
    server_client, server_admin, tmp_path
):
    """**评审 F1 的可重试要求**：占用是一次性的——失败后同一 token 仍能成功落库。"""
    bundle = _build_bundle(tmp_path, "retry", [_spec(
        "重试项目", slug="p-src-rt", project_id="id-rt",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    lock_path = _uploads_dir() / f"{token}.lock"

    failed = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": "完全错误的口令", "mode:id-rt": "new"},
        follow_redirects=False,
    )
    assert failed.status_code == 200, failed.text
    assert "口令" in failed.text
    assert _project_count() == 0
    assert not lock_path.exists(), "apply 失败后必须放锁，否则重试永远拿到「正在处理中」"

    retried = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-rt": "new"},
        follow_redirects=False,
    )
    assert retried.status_code == 303, retried.text
    assert _project_count() == 1
    assert not lock_path.exists(), "落库后锁文件必须消失"
    assert not (_uploads_dir() / f"{token}.iims.json").exists(), "落库后上传件必须消失"
    assert not (_uploads_dir() / f"{token}.preview.json").exists(), "落库后展示件必须消失"


# ---------- 12. 展示件被篡改不改变落库（评审 F5） ----------


def _tamper_sidecar(token: str, **changes) -> None:
    """直接改落盘的 ``<token>.preview.json``（模拟攻击者拿到数据目录后的最坏情况）。"""
    path = _uploads_dir() / f"{token}.preview.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    for plan in data["plans"]:
        plan.update(changes)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_tampered_sidecar_cannot_bypass_the_confirmation_gate(
    server_client, server_admin, tmp_path
):
    """把展示件的 ``passwords_cleared`` 改成 0 → 不勾确认直接 POST **必须仍被拒**。

    闸门看的是**第 4 步重算**的计划，不是展示件；库快照必须一字不变。
    """
    bundle = _build_bundle(tmp_path, "tamper-clear", [_spec(
        "合并项目", slug="p-src-tc", project_id="id-tc",
        instances=[_instance("缓存系统-空", "redis", "10.0.0.9", "")],
    )])
    _seed_local(
        "合并项目", slug="p-local-tc", project_id="id-local-tc",
        instances=[_instance("缓存系统-空", "redis", "10.0.0.9", "本地口令-乙")],
    )
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    assert CLEARED_HINT in server_client.get(f"/projects/import/{token}").text
    _tamper_sidecar(token, passwords_cleared=0)

    before = _db_snapshot()
    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-tc": "merge"},
        follow_redirects=False,
    )
    assert response.status_code == 200, (
        f"篡改展示件的 passwords_cleared 绕过了二次确认闸门（得到 {response.status_code}）"
    )
    assert "确认" in response.text
    assert _db_snapshot() == before, "篡改展示件的 passwords_cleared 绕过了二次确认闸门"


def test_tampered_sidecar_mode_does_not_decide_the_apply_mode(
    server_client, server_admin, tmp_path
):
    """把展示件的 ``mode`` 改成 ``new``，但提交 ``merge`` → 结果按 **merge**（不按展示件）。"""
    bundle = _matching_world(tmp_path)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle))
    _tamper_sidecar(token, mode="new")

    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": PP, "mode:id-bundle": "merge"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert _project_count() == 1, "按展示件的 new 行事就会多建一个项目"

    rows = _audit_rows("import_bundle")
    assert len(rows) == 1
    detail = json.loads(rows[0]["detail_json"])
    assert [item["mode"] for item in detail["projects"]] == ["merge"]


# ---------- 13. 符号链接写穿（评审 F3）与错误文案（评审 F4） ----------


def _pin_token(monkeypatch) -> str:
    """把 token 钉成固定 uuid，好在**上传之前**预置同名符号链接。"""
    fixed = "a" * 32
    monkeypatch.setattr(routes_bundle.uuid, "uuid4", lambda: uuid.UUID(fixed))
    return fixed


@pytest.mark.parametrize("suffix", [".iims.json", ".preview.json"])
def test_symlinked_upload_files_are_not_written_through(
    server_client, server_admin, tmp_path, monkeypatch, suffix
):
    """预置符号链接 → 写入被拒（``O_NOFOLLOW``）、目标文件一字未改、200 中文不 500。"""
    bundle = _build_bundle(tmp_path, "symlink", [_spec(
        "甲项目", slug="p-src-sl", project_id="id-sl",
        targets=[_target("门户系统-一", "https://a/")],
    )])
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _pin_token(monkeypatch)

    uploads = _uploads_dir()
    uploads.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("外部原始内容", encoding="utf-8")
    os.symlink(outside, uploads / f"{token}{suffix}")

    response = _upload(server_client, bundle)
    assert outside.read_text(encoding="utf-8") == "外部原始内容", "符号链接被写穿"
    assert response.status_code == 200, response.text        # 不 500
    assert "无法保存" in response.text
    assert str(paths.data_dir()) not in response.text, "错误文案泄露了数据目录绝对路径"


def test_upload_oserror_message_does_not_echo_the_exception_or_paths(
    server_client, server_admin, monkeypatch
):
    """**评审 F4**：``OSError`` 原文（常含服务端绝对路径）绝不进页面，只记类型名。"""
    async def boom(upload, path, limit):
        raise OSError(28, "No space left on device", str(paths.data_dir() / "imports"))

    monkeypatch.setattr(routes_bundle, "_save_upload", boom)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    response = server_client.post(
        "/projects/import",
        data={"csrf_token": _csrf(server_client), "passphrase": PP},
        files={"file": ("b.iims.json", b"{}", "application/json")},
        follow_redirects=False,
    )
    assert response.status_code == 200, response.text
    assert "无法保存上传件" in response.text
    assert "No space left on device" not in response.text
    assert str(paths.data_dir()) not in response.text


# ---------- 14. 备份路径只对超管可见（评审 F2） ----------


def test_backup_path_in_summary_is_visible_only_to_manage_projects(
    server_client, server_user, server_admin
):
    """``?imported=1&backup=1`` 的摘要：非超管看不到数据目录绝对路径，超管才看得到。"""
    _login_as(server_client, "alice", USER_PASSWORD)
    hidden = server_client.get("/projects?imported=1&created=1&backup=1")
    assert hidden.status_code == 200, hidden.text
    assert "已备份" in hidden.text
    assert str(paths.data_dir()) not in hidden.text, "非超管看到了数据目录绝对路径"

    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    shown = server_client.get("/projects?imported=1&created=1&backup=1")
    assert shown.status_code == 200, shown.text
    assert str(paths.data_dir() / "backups") in shown.text



# ---------- 上报令牌哈希随包迁移（v1.1.4）：页面可见性与硬边界 ----------
#
# 预览页要**提示**"包里带了几个令牌"（用户得知道导入后 agent 免重装）；
# 展示件 / 页面 / 审计里**只许出现计数**，哈希本身是凭据形态，一处都不许落。

_TOKEN_WEB_HASH = "c" * 64
TOKEN_HINT = "包含 1 个主机上报令牌"


def _token_bundle(tmp_path: Path) -> Path:
    """手写明文包：一台带令牌哈希的主机（与 test_server_bundle_import 同款构造）。"""
    from tests.test_server_bundle_import import _plain_host, _plain_project, _write_plain_bundle

    return _write_plain_bundle(tmp_path / "tok-web.json", [{
        **_plain_project("令牌Web项目", project_id="id-tokw", source_slug="p-tokw"),
        "host_assets": [_plain_host(
            "10.0.0.60", token_hash=_TOKEN_WEB_HASH,
            token_created_at="2026-11-01T09:00:00+08:00",
        )],
    }])


def test_preview_page_mentions_agent_tokens_and_sidecar_has_no_hash(
    server_client, server_admin, tmp_path
):
    bundle = _token_bundle(tmp_path)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle, passphrase=""))

    body = server_client.get(f"/projects/import/{token}").text
    assert TOKEN_HINT in body
    assert "已装 agent 无需重装" in body
    assert _TOKEN_WEB_HASH not in body, "令牌哈希绝不出现在预览页"

    sidecar = (_uploads_dir() / f"{token}.preview.json").read_text(encoding="utf-8")
    assert _TOKEN_WEB_HASH not in sidecar, "令牌哈希绝不能进展示件"
    plans = json.loads(sidecar)["plans"]
    assert plans[0]["agent_tokens"] == 1


def test_apply_redirect_and_audit_carry_token_counts(server_client, server_admin, tmp_path):
    bundle = _token_bundle(tmp_path)
    _login_as(server_client, ADMIN, ADMIN_PASSWORD)
    token = _token_of(_upload(server_client, bundle, passphrase=""))

    response = server_client.post(
        f"/projects/import/{token}",
        data={"csrf_token": _csrf(server_client, f"/projects/import/{token}"),
              "passphrase": "", "mode:id-tokw": "new"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert "tokens=1" in response.headers["location"]

    rows = _audit_rows("import_bundle")
    detail = json.loads(rows[-1]["detail_json"])
    assert detail["agent_tokens"] == 1
    assert _TOKEN_WEB_HASH not in rows[-1]["detail_json"], "哈希绝不进审计"

    summary = routes_bundle.imported_summary(
        {"imported": "1", "created": "1", "items": "1", "tokens": "1"}
    )
    assert "迁移上报令牌 1 个" in summary
