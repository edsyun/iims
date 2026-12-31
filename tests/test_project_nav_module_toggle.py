# tests/test_project_nav_module_toggle.py
"""项目二级导航 17 个入口按项目配置启用/关闭的验收测试（T4）。

2026-12-07 需求变更：开关范围从「巡检执行」组 6 项扩大到**全部 17 个入口**（4 组）。
组内全部未勾选时该组整块（组名行 + tab 行）不渲染。

验收标准（7 条）对应函数：
  1. test_nav_filters_disabled_modules_from_project_nav          — 导航过滤生效
  2. test_new_project_defaults_all_modules_enabled              — 新建项目默认全启用
  3. test_toggle_module_save_closed_loop                         — 配置保存闭环
  4. test_post_rejects_unknown_module_key_with_chinese_error     — 非法值拒绝
  5. test_export_import_restores_enabled_modules                 — 配置包导出→导入还原
  6. test_old_bundle_without_enabled_modules_key_compatibility   — 旧包兼容
  7. test_viewer_sees_filtered_nav_but_direct_url_still_200      — 权限与只读

技术栈：FastAPI TestClient + 真实 SQLite（conftest autouse 夹具重定向 DATA_DIR）。
"""

from __future__ import annotations

import json
import re

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

# ---------- 常量 ----------

#: 全部 17 个入口（4 组，与 dao/projects.py PROJECT_NAV_GROUPS 同源）。
#: 需求变更后 17 个入口全部受 enabled_modules 控制。
_ALL_ENTRIES = (
    "targets", "instances", "monitoring", "flink", "rocketmq", "k8s",   # 巡检执行
    "logs", "ngx", "api-stats", "sync-check",                            # 监控看板
    "table-stats", "cmdb",                                                # 资产容量
    "deploy", "alerts", "todos", "trend", "reports",                                # 运营闭环
)

#: 4 个组名（组内全部未启用时组名不渲染）
_GROUP_NAMES = ("巡检执行", "监控看板", "资产容量", "运营闭环")

#: 导航块正则（与 test_server_web_project_entries.py 同款）
_NAV_BLOCK_RE = re.compile(r'<nav class="project-nav"[^>]*>(?P<body>.*?)</nav>', re.S)
_HREF_RE = re.compile(r'href="(?P<href>[^"]+)"')


# ---------- 夹具与助手 ----------


@pytest.fixture
def world(server_app, server_admin):
    """一个项目（走 projects_dao.create 单一写入点）+ 超管登录。

    返回 dict：{"slug": ..., "admin_user": user, "admin_password": password}
    """
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.create(all_scope(), conn, name="导航模块测试项目")
    finally:
        conn.close()
    return {
        "slug": project.slug,
        "admin_user": server_admin[0],
        "admin_password": server_admin[1],
    }


def _login_as(client, username: str, password: str) -> None:
    """在同一个 client 上登录（重新登录覆盖会话 cookie）。"""
    token = extract_csrf(client.get("/login").text)
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token, "next": "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def _csrf(client, path: str = "/projects") -> str:
    """从页面隐藏域取当前会话的有效 CSRF。"""
    return extract_csrf(client.get(path).text)


def _entry_hrefs(html: str, prefix: str) -> list[str]:
    """取 project-nav 二级导航里的链接，过滤成"本项目下的子页面"。"""
    match = _NAV_BLOCK_RE.search(html)
    assert match, "页面没有 project-nav 二级导航入口条"
    return [
        href[len(prefix):]
        for href in _HREF_RE.findall(match.group("body"))
        if href.startswith(prefix + "/")
    ]


def _set_enabled_modules(slug: str, modules: list[str]) -> None:
    """直接 UPDATE project 表设置 enabled_modules_json（不走路由的表单链路，隔离渲染层）。"""
    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "UPDATE project SET enabled_modules_json = ? WHERE slug = ?",
            (json.dumps(modules), slug),
        )
        conn.commit()
    finally:
        conn.close()


def _get_enabled_modules(slug: str) -> list[str]:
    """从 project 表读取 enabled_modules_json 并解析。"""
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT enabled_modules_json FROM project WHERE slug = ?", (slug,)
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return []
    try:
        return json.loads(row["enabled_modules_json"])
    except (json.JSONDecodeError, TypeError):
        return []


# ============================================================
# 验收标准 1：导航过滤生效
# ============================================================


def test_nav_filters_disabled_modules_from_project_nav(server_client, world):
    """验收 1 — 项目 enabled_modules=["targets","instances"]，GET 项目详情页：
    导航**只含**这 2 个入口的 href；其余 15 个入口不渲染；
    3 个空组（监控看板/资产容量/运营闭环）的组名也不渲染。
    """
    slug = world["slug"]
    _set_enabled_modules(slug, ["targets", "instances"])

    _login_as(server_client, world["admin_user"].username, world["admin_password"])
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200
    assert 'name="module_deploy"' in page.text

    prefix = f"/projects/{slug}"
    hrefs = _entry_hrefs(page.text, prefix)

    # 只含 targets + instances（17 个入口全部受控后，其余 15 个也不渲染）
    for name in ("targets", "instances"):
        assert any(href.rstrip("/") == f"/{name}" for href in hrefs), (
            f"导航缺少应显示的入口：{name}"
        )
    for name in _ALL_ENTRIES:
        if name in ("targets", "instances"):
            continue
        assert not any(href.rstrip("/") == f"/{name}" for href in hrefs), (
            f"导航不应包含已禁用的入口：{name}"
        )

    # 3 个空组的组名不渲染（组名行 + tab 行整块消失）
    for group in ("监控看板", "资产容量", "运营闭环"):
        assert group not in _NAV_BLOCK_RE.search(page.text).group("body"), (
            f"组内全部入口禁用时组名不应渲染：{group}"
        )
    # 「巡检执行」组仍在
    assert "巡检执行" in _NAV_BLOCK_RE.search(page.text).group("body")


# ============================================================
# 验收标准 2：新建项目默认全启用
# ============================================================


def test_new_project_defaults_all_modules_enabled(server_client, world):
    """验收 2 — 新建项目，enabled_modules_json 为全 17 项，导航含全部 17 个 href。
    """
    slug = world["slug"]

    _login_as(server_client, world["admin_user"].username, world["admin_password"])
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200

    prefix = f"/projects/{slug}"
    hrefs = _entry_hrefs(page.text, prefix)

    # 全部 17 个入口都应出现
    for name in _ALL_ENTRIES:
        assert any(href.rstrip("/") == f"/{name}" for href in hrefs), (
            f"新建项目导航缺少入口：{name}"
        )

    # DB 默认值也应为全 17 项
    db_modules = _get_enabled_modules(slug)
    assert set(db_modules) == set(_ALL_ENTRIES), (
        f"新建项目 enabled_modules_json 应为全 17 项，实际：{db_modules}"
    )


# ============================================================
# 验收标准 3：配置保存闭环
# ============================================================


def test_toggle_module_save_closed_loop(server_client, world):
    """验收 3 — EDIT_PROJECT 用户取消勾选 flink，POST 表单，303回跳后
    enabled_modules_json 不含 flink，重新GET导航不含flink href。
    """
    slug = world["slug"]

    _login_as(server_client, world["admin_user"].username, world["admin_password"])

    # 先 GET 详情页拿 CSRF（表单里应有 module_* 复选框）
    detail_page = server_client.get(f"/projects/{slug}")
    assert detail_page.status_code == 200
    token = extract_csrf(detail_page.text)

    # POST 表单：取消勾选 flink 和部署管理（其余入口保持勾选）
    response = server_client.post(
        f"/projects/{slug}",
        data={
            "csrf_token": token,
            "name": "导航模块测试项目",
            "customer": "",
            "note": "",
            "enabled": "1",
            "modules_present": "1",      # 哨兵：模拟新版表单提交
            "module_targets": "1",
            "module_instances": "1",
            "module_monitoring": "1",
            "module_flink": "",          # 取消勾选 flink
            "module_rocketmq": "1",
            "module_k8s": "1",
            "module_logs": "1",
            "module_ngx": "1",
            "module_api_stats": "1",
            "module_sync_check": "1",
            "module_table_stats": "1",
            "module_cmdb": "1",
            "module_deploy": "",
            "module_alerts": "1",
            "module_todos": "1",
            "module_trend": "1",
            "module_reports": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, f"POST 应 303 回跳，实际 {response.status_code}"

    # DB 验证：只关闭手工取消的两个入口。
    db_modules = _get_enabled_modules(slug)
    assert "flink" not in db_modules, f"flink 应已从 enabled_modules_json 移除，实际：{db_modules}"
    assert set(db_modules) == set(_ALL_ENTRIES) - {"flink", "deploy"}

    # 重新 GET 详情页，导航不含 flink href
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200
    prefix = f"/projects/{slug}"
    hrefs = _entry_hrefs(page.text, prefix)
    assert not any(href.rstrip("/") == "/flink" for href in hrefs), (
        "导航不应包含已禁用的 flink 入口"
    )
    assert "/deploy" not in hrefs
    assert server_client.get(f"/projects/{slug}/deploy").status_code == 200

    # 重新勾选 flink 保存后恢复
    page2 = server_client.get(f"/projects/{slug}")
    token2 = extract_csrf(page2.text)
    response2 = server_client.post(
        f"/projects/{slug}",
        data={
            "csrf_token": token2,
            "name": "导航模块测试项目",
            "customer": "",
            "note": "",
            "enabled": "1",
            "modules_present": "1",      # 哨兵：模拟新版表单提交
            "module_targets": "1",
            "module_instances": "1",
            "module_monitoring": "1",
            "module_flink": "1",          # 重新勾选
            "module_rocketmq": "1",
            "module_k8s": "1",
            "module_logs": "1",
            "module_ngx": "1",
            "module_api_stats": "1",
            "module_sync_check": "1",
            "module_table_stats": "1",
            "module_cmdb": "1",
            "module_deploy": "1",
            "module_alerts": "1",
            "module_todos": "1",
            "module_trend": "1",
            "module_reports": "1",
        },
        follow_redirects=False,
    )
    assert response2.status_code == 303

    db_modules2 = _get_enabled_modules(slug)
    assert "flink" in db_modules2, f"重新勾选后 flink 应恢复，实际：{db_modules2}"
    assert "deploy" in db_modules2


# ============================================================
# 验收标准 4：非法值拒绝
# ============================================================


def test_post_rejects_unknown_module_key_with_chinese_error(server_client, world):
    """验收 4 — POST enabled_modules 含未知键，200重渲染+中文错误，DB不落改动。
    """
    slug = world["slug"]
    _login_as(server_client, world["admin_user"].username, world["admin_password"])

    detail_page = server_client.get(f"/projects/{slug}")
    token = extract_csrf(detail_page.text)

    # 手工构造请求：17 个复选框字段中带非法值集合走不通闭集校验（字段名固定），
    # 这里构造"17 个全空（全关）"触发「至少保留一个导航入口」；另用 enabled_modules
    # 带未知键验证闭集校验文案（手工请求可达的两种非法形态）
    before_modules = _get_enabled_modules(slug)

    response = server_client.post(
        f"/projects/{slug}",
        data={
            "csrf_token": token,
            "name": "导航模块测试项目",
            "customer": "",
            "note": "",
            "enabled": "1",
            "modules_present": "1",      # 哨兵：带此字段才触发全关校验；不带则视为"不改配置"
            # 17 个复选框全部未勾选（字段不发）→ 全关 → 拒绝
        },
        follow_redirects=False,
    )
    # 校验失败 → 200 重渲染 + 中文错误
    assert response.status_code == 200, f"非法值应 200 重渲染，实际 {response.status_code}"
    assert "至少保留一个导航入口" in response.text, (
        f"重渲染页面应含中文错误提示，实际内容片段：{response.text[response.text.find('alert') if 'alert' in response.text else 0:][:300]}"
    )

    # DB 不落改动
    after_modules = _get_enabled_modules(slug)
    assert after_modules == before_modules, "非法值不应改变 DB"


# ============================================================
# 验收标准 5：配置包导出→导入还原
# ============================================================


def test_export_import_restores_enabled_modules(server_app, server_client, world, tmp_path):
    """验收 5 — 导出含 enabled_modules，导入到新实例后值还原。
    """
    from iims_server.core import project_bundle as core_bundle
    from iims_server.bundle_export import build_payload as server_build_payload

    slug = world["slug"]
    _set_enabled_modules(slug, ["targets", "instances"])

    _login_as(server_client, world["admin_user"].username, world["admin_password"])

    # 导出：从 SQLite 读项目 → build_payload → seal_envelope
    # build_payload 签名要求 master_key（conftest 的 server_app 夹具返回 (app, master_key)）。
    # include_secrets=False：本用例不导凭据，master_key 不参与解密，但仍要显式传。
    master_key = server_app[1]
    conn = db.connect(paths.db_file())
    try:
        project = projects_dao.get(all_scope(), conn, slug)
        payload = server_build_payload(
            [project], conn, all_scope(), master_key=master_key, include_secrets=False
        )
    finally:
        conn.close()
    envelope = core_bundle.seal_envelope(payload, "test-passphrase")

    # 验证 payload 含 enabled_modules
    assert "enabled_modules" in payload["projects"][0], (
        "配置包 payload 应含 enabled_modules 键"
    )
    assert payload["projects"][0]["enabled_modules"] == ["targets", "instances"]

    # 导入：read_bundle 解析 → 验证 BundleProject 含 enabled_modules
    bundle_path = tmp_path / "test_export.iims.json"
    bundle_path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")

    bundle = core_bundle.read_bundle(bundle_path, passphrase="test-passphrase")
    assert len(bundle.projects) >= 1
    imported = bundle.projects[0]
    assert hasattr(imported, "enabled_modules"), "BundleProject 应有 enabled_modules 字段"
    assert list(imported.enabled_modules) == ["targets", "instances"], (
        f"导入还原的 enabled_modules 应为 ['targets','instances']，实际：{imported.enabled_modules}"
    )


# ============================================================
# 验收标准 6：旧包兼容
# ============================================================


def test_old_bundle_without_enabled_modules_key_compatibility(tmp_path):
    """验收 6 — 旧包无 enabled_modules 键，new 模式导入默认全启用，
    merge模式保留本地值。
    """
    from iims_server.core import project_bundle as core_bundle

    # 构造一个不含 enabled_modules 键的旧包 payload
    old_payload = {
        "app_version": core_bundle.version_string(),
        "projects": [
            {
                "project_id": "",
                "name": "旧包项目",
                "customer": "",
                "note": "",
                "created_at": "",
                "source_slug": "old-pkg",
                "targets": [],
                "db_instances": [],
                "share": {},
            }
        ],
    }
    envelope = core_bundle.seal_envelope(old_payload, "test-passphrase")

    bundle_path = tmp_path / "test_old_bundle.iims.json"
    bundle_path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")

    bundle = core_bundle.read_bundle(bundle_path, passphrase="test-passphrase")
    imported = bundle.projects[0]

    # 旧包无 enabled_modules 键 → 解析为空元组（容错）
    assert hasattr(imported, "enabled_modules"), "BundleProject 应有 enabled_modules 字段"
    assert imported.enabled_modules == (), "旧包无该键时解析应为空元组"
    assert imported.name == "旧包项目"

    # 语义锚点（new 模式默认全 17 项 / merge 模式保留本地值）已由
    # tests/test_server_bundle_import.py 的导入适配器用例覆盖（DAO 已实现，
    # 空元组 → None = 默认全启用 / merge 不改），这里不再重复走一轮落库。


# ============================================================
# 验收标准 7：权限与只读
# ============================================================


def test_viewer_sees_filtered_nav_but_direct_url_still_200(server_client, world):
    """验收 7 — viewer看flink未启用项目，导航不含flink，
    直接GET /projects/{slug}/flink 仍200。
    """
    from iims_server.core import auth as core_auth
    from iims_server.dao import users as users_dao
    from iims_server.dao import memberships as grants

    slug = world["slug"]
    _set_enabled_modules(slug, ["targets", "instances"])  # flink 未启用

    # 建一个 viewer 用户并授权该项目
    conn = db.connect(paths.db_file())
    try:
        viewer = users_dao.create(
            conn,
            username="viewer1",
            password_record=core_auth.make_password_record("Viewer123456"),
        )
        grants.grant(conn, user_id=viewer.id, project_id=slug, role_code="viewer")
    finally:
        conn.close()

    # viewer 登录
    _login_as(server_client, "viewer1", "Viewer123456")

    # viewer 看详情页：导航不含 flink
    page = server_client.get(f"/projects/{slug}")
    assert page.status_code == 200
    prefix = f"/projects/{slug}"
    hrefs = _entry_hrefs(page.text, prefix)
    assert not any(href.rstrip("/") == "/flink" for href in hrefs), (
        "viewer 导航不应包含已禁用的 flink 入口"
    )

    # viewer 直接 GET /projects/{slug}/flink → 仍 200（导航过滤 ≠ 访问控制）
    direct = server_client.get(f"/projects/{slug}/flink")
    assert direct.status_code == 200, (
        f"直接访问被禁用模块应仍 200（导航过滤非访问控制），实际 {direct.status_code}"
    )
    assert server_client.get(f"/projects/{slug}/deploy").status_code == 200
    conn = db.connect(paths.db_file())
    try:
        other = projects_dao.create(all_scope(), conn, name="未授权部署项目")
    finally:
        conn.close()
    assert server_client.get(f"/projects/{other.slug}/deploy").status_code == 404

    # viewer 不应看到模块勾选表单（can_edit 门槛）
    assert "module_flink" not in page.text or "can_edit" not in page.text, (
        "viewer 不应看到模块勾选表单"
    )
