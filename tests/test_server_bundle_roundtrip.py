"""Task 5：配置包导出 → 导入闭环测试。

验证"服务端导出 → 服务端导入"的完整往返：导出加密包，解密后与原始 SQLite 表数据逐字段比对。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

import pytest

from iims_server.core import project_bundle as core_bundle
from iims_server import db, paths  # noqa: E402
from iims_server.dao import instances as instances_dao  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import memberships as grants  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao import targets as targets_dao  # noqa: E402
from iims_server.dao import users as users_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server import secretstore  # noqa: E402
from tests.conftest import extract_csrf  # noqa: E402

PASSWORD = "Secret123456"
PP = "闭环测试口令-987654"


@pytest.fixture
def roundtrip_world(server_app, server_admin):
    """一个项目（含 HTTP + DB + webhook）+ alice（project_admin）。

    返回 ``{"alice": User, "proj_slug": str}``。
    """
    app, master_key = server_app
    conn = db.connect(paths.db_file())
    try:
        record = core_auth.make_password_record(PASSWORD)
        alice = users_dao.create(conn, username="rt_alice", password_record=record)
        proj = projects_dao.create(all_scope(), conn, name="闭环测试项目")

        targets_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="闭环HTTP", url="https://roundtrip.example.com",
            expected_status=200, timeout_seconds=5.0, skip_verify=True,
            enabled=True, note="roundtrip test",
        )
        instances_dao.create(
            all_scope(), conn, project_id=proj.slug,
            name="闭环DB", kind="mysql", host="10.0.0.99", port=3306,
            username="admin", password="roundtrip_pw_123",
            database="rtdb", timeout_seconds=10.0, enabled=True,
            note="roundtrip db", master_key=master_key,
        )
        # 设置 webhook（密文）
        projects_dao.set_webhook_enc(
            all_scope(), conn, project_id=proj.slug,
            token="https://open.feishu.cn/open-apis/bot/v2/hook/roundtrip",
            master_key=master_key,
        )
        # 主机资产：两台（启用 / 停用各一）
        host_dao.upsert_asset(
            all_scope(), conn, project_id=proj.slug,
            ip="10.0.0.10", type="linux", environment="production",
            notes="web 节点 1", collection_method="ssh",
        )
        host_dao.upsert_asset(
            all_scope(), conn, project_id=proj.slug,
            ip="10.0.0.11", type="linux", environment="staging",
            notes="web 节点 2", collection_method="agent",
        )
        host_dao.set_enabled_many(
            all_scope(), conn, proj.slug, ["10.0.0.11"], enabled=False,
        )
        grants.grant(conn, user_id=alice.id, project_id=proj.slug, role_code="project_admin")
        conn.close()
        return {"alice": alice, "proj_slug": proj.slug}
    except Exception:
        conn.close()
        raise


def _login_as(client, username):
    token = extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": username, "password": PASSWORD, "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def _csrf(client, path):
    return extract_csrf(client.get(path).text)


class TestExportImportRoundtrip:
    """导出 → 导入闭环：导出加密包，解密后与原始数据逐字段比对。"""

    def test_roundtrip_includes_http_and_db(self, roundtrip_world, server_app, tmp_path):
        """导出包含 HTTP 检查项与数据库实例，解密后字段与原始 SQLite 一致。"""
        app, master_key = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        # 1. 导出
        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert "data" in body
        assert "filename" in body

        # 2. 解密验证
        envelope = json.loads(body["data"])
        assert envelope["encrypted"] is True

        bundle_path = tmp_path / "roundtrip.iims.json"
        bundle_path.write_text(body["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
        assert len(bundle.projects) == 1

        project = bundle.projects[0]
        http_targets = [t for t in project.targets if t.enabled]
        db_instances = [d for d in project.db_instances if d.enabled]

        assert len(http_targets) == 1
        assert http_targets[0].name == "闭环HTTP"
        assert http_targets[0].url == "https://roundtrip.example.com"

        assert len(db_instances) == 1
        assert db_instances[0].name == "闭环DB"
        assert db_instances[0].host == "10.0.0.99"
        assert db_instances[0].password == "roundtrip_pw_123"

    def test_roundtrip_includes_webhook(self, roundtrip_world, server_app, tmp_path):
        """导出包含飞书 webhook 密文，解密后与原始 SQLite 一致。"""
        app, master_key = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        bundle_path = tmp_path / "webhook_roundtrip.iims.json"
        bundle_path.write_text(resp.json()["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)

        project = bundle.projects[0]
        share = project.share or {}
        webhook = share.get("feishu_webhook")
        assert webhook is not None, "导出包中应包含飞书 webhook"
        assert "roundtrip" in webhook

    def test_roundtrip_strips_passwords_when_not_included(self, roundtrip_world, server_app, tmp_path):
        """不包含密码时，导出的包中数据库实例没有 password 字段。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        envelope = json.loads(resp.json()["data"])
        payload = core_bundle._open(envelope, PP)
        project_entry = payload["projects"][0]
        for inst in project_entry.get("db_instances") or []:
            assert "password" not in inst

    def test_roundtrip_import_to_new_project(self, roundtrip_world, server_app, server_admin, tmp_path):
        """**导出 → 导入闭环**：服务端导出 → 超管经 HTTP 导入为**新项目** → 断言落库的行。

        这是 spec §8 明确要求的闭环，旧版只走到"上传预览"就断言
        ``A in text or B in text``（几乎恒真，什么也没证明）。

        包里的项目身份要改成"另一个项目"才能用 ``new`` 模式：原包的 ``project_id`` 已被
        本地项目占用（``project.project_id`` 有 UNIQUE 约束），直接 ``new`` 会撞约束。
        """
        app, _ = server_app

        # 1. 用 alice 导出（HTTP + DB + webhook + 两台主机）
        export_client = TestClient(app)
        _login_as(export_client, "rt_alice")
        slug = roundtrip_world["proj_slug"]
        export_resp = export_client.post(
            f"/projects/{slug}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": _csrf(export_client, f"/projects/{slug}"),
            },
        )
        assert export_resp.status_code == 200, export_resp.text

        # 2. 解包 → 换身份（新 project_id / 新名字 / 不沿用 slug）→ 重新封包
        envelope = json.loads(export_resp.json()["data"])
        payload = core_bundle._open(envelope, PP)
        entry = payload["projects"][0]
        assert entry["host_assets"], "服务端导出的包必须带主机清单（权威）"
        entry["project_id"] = "id-roundtrip-copy"
        entry["name"] = "闭环导入副本"
        entry["source_slug"] = ""
        bundle_path = tmp_path / "import_test.iims.json"
        bundle_path.write_text(
            json.dumps(core_bundle.seal_envelope(payload, PP), ensure_ascii=False),
            encoding="utf-8",
        )

        # 3. 超管上传 → 预览页（303 到预览地址）
        admin_client = TestClient(app)
        admin_token = extract_csrf(admin_client.get("/login").text)
        login_resp = admin_client.post(
            "/login",
            data={"username": "root", "password": "RootSecret123", "csrf_token": admin_token},
            follow_redirects=False,
        )
        assert login_resp.status_code == 303
        upload = admin_client.post(
            "/projects/import",
            data={"passphrase": PP, "csrf_token": _csrf(admin_client, "/projects/import")},
            files={
                "file": (
                    "import_test.iims.json",
                    bundle_path.read_text(encoding="utf-8"),
                    "application/json",
                )
            },
            follow_redirects=False,
        )
        assert upload.status_code == 303, upload.text
        preview_location = upload.headers["location"]
        assert preview_location.startswith("/projects/import/"), preview_location
        token = preview_location.rsplit("/", 1)[-1]
        preview = admin_client.get(preview_location)
        assert preview.status_code == 200
        assert "闭环导入副本" in preview.text

        # 4. 落库（new 模式）
        applied = admin_client.post(
            preview_location,
            data={
                "csrf_token": extract_csrf(preview.text),
                "passphrase": PP,
                "mode:id-roundtrip-copy": "new",
            },
            follow_redirects=False,
        )
        assert applied.status_code == 303, applied.text

        # 5. 断言新项目的行真的写进去了（表口径：targets / instances / hosts）
        conn = db.connect(paths.db_file())
        try:
            row = conn.execute(
                "SELECT slug FROM project WHERE name = ?", ("闭环导入副本",)
            ).fetchone()
            assert row is not None, "新项目应被创建"
            new_slug = row["slug"]
            assert new_slug != slug, "new 模式必须重新分配 slug（原 slug 已被占用）"
            counts = {}
            for table, column, value in (
                ("http_target", "project_id", new_slug),
                ("db_instance", "project_id", new_slug),
                ("host_assets", "scope", new_slug),
            ):
                counts[table] = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE {column} = ?", (value,)
                ).fetchone()["n"]
            assert counts == {"http_target": 1, "db_instance": 1, "host_assets": 2}, counts
            # 口令随包过来（密文非空），说明 include_secrets 一路通了
            enc = conn.execute(
                "SELECT password_enc FROM db_instance WHERE project_id = ?", (new_slug,)
            ).fetchone()["password_enc"]
            assert enc, "导入的实例口令密文不应为空"
        finally:
            conn.close()

    def test_roundtrip_no_password_on_server_when_export_excluded(self, roundtrip_world, server_app):
        """服务端不导出密码时，响应 envelope 中不包含密码信息。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        envelope = json.loads(resp.json()["data"])
        payload = core_bundle._open(envelope, PP)
        project_entry = payload["projects"][0]

        for inst in project_entry.get("db_instances") or []:
            assert "password" not in inst, "不包含密码时不应有 password 字段"

    def test_roundtrip_includes_host_assets(self, roundtrip_world, server_app, tmp_path):
        """导出包含主机资产（启用 / 停用各一），解密后字段与原始 SQLite 一致。"""
        app, _ = server_app
        client = TestClient(app)
        _login_as(client, "rt_alice")
        token = _csrf(client, f"/projects/{roundtrip_world['proj_slug']}")

        resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": token,
            },
        )
        assert resp.status_code == 200

        bundle_path = tmp_path / "host_roundtrip.iims.json"
        bundle_path.write_text(resp.json()["data"], encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)

        project = bundle.projects[0]
        hosts = list(project.host_assets)
        assert len(hosts) == 2, f"应有两台主机（启用 + 停用），实际 {len(hosts)}"

        by_ip = {h.ip: h for h in hosts}
        assert "10.0.0.10" in by_ip
        assert "10.0.0.11" in by_ip

        h1 = by_ip["10.0.0.10"]
        assert h1.type == "linux"
        assert h1.environment == "production"
        assert h1.notes == "web 节点 1"
        assert h1.enabled is True
        assert h1.collection_method == "ssh"

        h2 = by_ip["10.0.0.11"]
        assert h2.environment == "staging"
        assert h2.enabled is False, "停用主机的 enabled 应为 False"
        assert h2.collection_method == "agent"

    def test_roundtrip_import_writes_hosts(self, roundtrip_world, server_app, tmp_path):
        """导出包导入后，主机资产被正确写入项目的 host_assets 表。

        用 ``overwrite`` 模式：先把项目存在的事实抛开，重置 host_assets 表再写。
        """
        from iims_server import bundle_import

        app, master_key = server_app
        # 用 alice 导出
        client = TestClient(app)
        _login_as(client, "rt_alice")
        export_resp = client.post(
            f"/projects/{roundtrip_world['proj_slug']}/export/bundle",
            data={
                "passphrase": PP,
                "include_secrets": "1",
                "csrf_token": _csrf(client, f"/projects/{roundtrip_world['proj_slug']}"),
            },
        )
        assert export_resp.status_code == 200

        envelope_data = export_resp.json()["data"]
        bundle_path = tmp_path / "import_with_hosts.iims.json"
        bundle_path.write_text(envelope_data, encoding="utf-8")

        conn = db.connect(paths.db_file())
        try:
            from iims_server.dao.scope import all_scope
            # **不再**先手工清空本地主机：overwrite 的整组替换语义本身就该把包内主机
            # upsert 进来、把包外主机删掉（`host_dao.replace_assets`）。旧实现要先删光
            # 才能写对，正是 C1 那个数据丢失缺陷的形态。
            # "包外主机被删 / 包内主机凭据与指标保留" 由
            # `TestOverwriteImportPreservesHostState` 专门覆盖。
            bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
            bundle_key = core_bundle.bundle_key(bundle.projects[0])

            report = bundle_import.apply(
                bundle_path, passphrase=PP,
                modes={bundle_key: "overwrite"},
                scope=all_scope(), conn=conn, master_key=master_key, backup=False,
            )
            assert len(report.overwritten) >= 1, "应当 overwrite 命中已有项目"

            rows = host_dao.list_assets(all_scope(), conn, roundtrip_world['proj_slug'])
            ips = sorted(r.ip for r in rows)
            assert ips == ["10.0.0.10", "10.0.0.11"], f"导出的主机资产应被落库，实际 {ips}"
            # 停用状态保留
            enabled_map = {r.ip: r.enabled for r in rows}
            assert enabled_map["10.0.0.10"] is True
            assert enabled_map["10.0.0.11"] is False
        finally:
            conn.close()


# ---------- C1 回归：overwrite 导入**不能**毁掉本地主机状态 ----------
#
# 旧实现是"先把该项目的 host_assets 全删一遍，再按包重建"。删资产会：
#   ① 显式删掉 host_metrics（`delete_asset` 的行为）；
#   ② 由外键级联删掉 host_credential_override（主机级 SSH 凭据密文）；
#   ③ 由外键级联删掉 host_agent（agent 令牌哈希）。
# 而导入备份当时**不含**后两张表 ⇒ 不可恢复的数据丢失。更隐蔽的是触发条件：
# 桌面端 / CLI 导出的包（走 core 的 `build_payload`）本来**没有** host_assets 键，
# 旧代码把"键缺失"与"空列表"当成同一件事 ⇒ 一次 overwrite 导入清空全部主机配置。


def _seed_host_state(conn, slug: str, ip: str, *, with_metrics: bool = True) -> None:
    """给一台主机配上"用户手工配的、包里恢复不出来的"三样东西。"""
    host_dao.upsert_asset(
        all_scope(), conn, slug, ip=ip, type="linux", environment="production",
        notes="", collection_method="agent",
    )
    if with_metrics:
        host_dao.insert_metrics(all_scope(), conn, slug, ip, [("cpu_cores", 8.0, None)])
    conn.execute(
        "INSERT INTO host_credential_override(scope, ip, username, password_enc,"
        " key_path_enc, updated_at, port) VALUES (?,?,?,?,?,?,?)",
        (slug, ip, "root", "v1.fakecipher", "", "2026-09-28T00:00:00", 22),
    )
    conn.execute(
        "INSERT INTO host_agent(scope, ip, token_hash, token_created_at) VALUES (?,?,?,?)",
        # 令牌哈希按 ip 派生：`host_agent.token_hash` 上有**唯一**索引（部分索引，
        # token_hash <> '' 时生效），两台主机用同一个哈希会撞约束。
        (slug, ip, hashlib.sha256(ip.encode()).hexdigest(), "2026-09-28T00:00:00"),
    )


def _host_state(conn, slug: str, ip: str) -> dict:
    """某台主机的四类行是否还在。"""
    def count(table: str) -> int:
        return conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE scope = ? AND ip = ?", (slug, ip)
        ).fetchone()["n"]

    return {
        "asset": count("host_assets"),
        "metrics": count("host_metrics"),
        "override": count("host_credential_override"),
        "agent": count("host_agent"),
    }


def _write_plain_bundle(path, projects: list[dict]):
    """写一个**明文**包（读取端兼容明文），用于精确控制 payload 形状。

    比调 `core.export_bundle` 更直接：这些用例要区分的正是"有没有 host_assets 这个键"。
    """
    path.write_text(
        json.dumps(
            {
                "format": core_bundle.FORMAT,
                "format_version": core_bundle.FORMAT_VERSION,
                "encrypted": False,
                "contains_secrets": False,
                "projects": projects,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _overwrite_bundle(conn, tmp_path, slug: str, *, host_assets_key):
    """构造并 overwrite 导入一个"只有项目身份"的包。

    ``host_assets_key``：``None`` = 不带该键（桌面端 / CLI 包的形状）；
    给了值（list）= 带该键（服务端包的形状，权威）。
    """
    from iims_server import bundle_import

    row = conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()
    entry = {
        "project_id": row["project_id"],
        "name": row["name"],
        "customer": row["customer"] or "",
        "note": row["note"] or "",
        "created_at": row["created_at"] or "",
        "source_slug": slug,
        "targets": [],
        "db_instances": [],
        "share": {},
    }
    if host_assets_key is not None:
        entry["host_assets"] = host_assets_key
    path = tmp_path / "hosts.iims.json"
    _write_plain_bundle(path, [entry])
    return bundle_import.apply(
        path, passphrase=None, modes={row["project_id"]: "overwrite"},
        scope=all_scope(), conn=conn, master_key=None, backup=False,
    )


class TestOverwriteImportPreservesHostState:
    """overwrite 导入对本地主机状态的影响（C1 回归）。"""

    def test_bundle_without_hosts_key_keeps_everything(
        self, roundtrip_world, server_app, tmp_path
    ):
        """包**不带** host_assets 键 ⇒ 本地主机、凭据、令牌、指标**一个都不能少**。"""
        slug = roundtrip_world["proj_slug"]
        conn = db.connect(paths.db_file())
        try:
            _seed_host_state(conn, slug, "10.0.0.42")
            before = _host_state(conn, slug, "10.0.0.42")
            assert before == {"asset": 1, "metrics": 1, "override": 1, "agent": 1}

            _overwrite_bundle(conn, tmp_path, slug, host_assets_key=None)

            after = _host_state(conn, slug, "10.0.0.42")
            assert after == before, f"不带主机信息的包不该动本地主机，实际 {after}"
        finally:
            conn.close()

    def test_bundle_with_hosts_key_replaces_and_preserves_kept_hosts(
        self, roundtrip_world, server_app, tmp_path
    ):
        """包**带** host_assets（权威）⇒ 包外主机被移除，但**包内主机**的凭据/令牌/指标全保住。

        这正是旧实现与"整组替换"的分水岭：旧实现把每台主机都删一遍，于是连**包内**主机的
        覆盖凭据与 agent 令牌也一起没了。
        """
        slug = roundtrip_world["proj_slug"]
        conn = db.connect(paths.db_file())
        try:
            _seed_host_state(conn, slug, "10.0.0.10")   # 包内保留
            _seed_host_state(conn, slug, "10.0.0.99")   # 包外，应被移除

            _overwrite_bundle(
                conn, tmp_path, slug,
                host_assets_key=[{
                    "ip": "10.0.0.10", "type": "linux", "environment": "production",
                    "enabled": True, "notes": "", "collection_method": "agent",
                }],
            )

            kept = _host_state(conn, slug, "10.0.0.10")
            assert kept == {"asset": 1, "metrics": 1, "override": 1, "agent": 1}, (
                f"包内主机的凭据/令牌/指标必须原样保留，实际 {kept}"
            )

            gone = _host_state(conn, slug, "10.0.0.99")
            assert gone["asset"] == 0, "包外主机应被移除（整组替换）"
            # 指标历史**刻意保留**（导入是配置操作，不该毁掉时序数据）
            assert gone["metrics"] == 1, "被移除主机的指标历史应保留"
            # 凭据与令牌由外键级联删除——这台机器已不属于本项目，留着才是问题
            assert gone["override"] == 0 and gone["agent"] == 0
        finally:
            conn.close()

    def test_merge_never_removes_local_hosts(self, roundtrip_world, server_app, tmp_path):
        """merge 只 upsert，**不删**任何本地主机（连包外的也留）。"""
        from iims_server import bundle_import

        slug = roundtrip_world["proj_slug"]
        conn = db.connect(paths.db_file())
        try:
            _seed_host_state(conn, slug, "10.0.0.10")
            _seed_host_state(conn, slug, "10.0.0.99")

            row = conn.execute("SELECT * FROM project WHERE slug = ?", (slug,)).fetchone()
            path = tmp_path / "merge.iims.json"
            _write_plain_bundle(path, [{
                "project_id": row["project_id"], "name": row["name"],
                "customer": "", "note": "", "created_at": "", "source_slug": slug,
                "targets": [], "db_instances": [], "share": {},
                "host_assets": [{
                    "ip": "10.0.0.10", "type": "linux", "environment": "staging",
                    "enabled": True, "notes": "合并更新", "collection_method": "agent",
                }],
            }])
            bundle_import.apply(
                path, passphrase=None, modes={row["project_id"]: "merge"},
                scope=all_scope(), conn=conn, master_key=None, backup=False,
            )

            assert _host_state(conn, slug, "10.0.0.99")["asset"] == 1, "merge 不该删包外主机"
            kept = _host_state(conn, slug, "10.0.0.10")
            assert kept == {"asset": 1, "metrics": 1, "override": 1, "agent": 1}
            # 元数据按包更新
            updated = host_dao.get_asset(all_scope(), conn, slug, "10.0.0.10")
            assert updated.environment == "staging"
            assert updated.notes == "合并更新"
        finally:
            conn.close()

    def test_backup_covers_credentials_and_agent_rows(
        self, roundtrip_world, server_app
    ):
        """导入备份必须覆盖"会被级联删掉且包里没有"的两张表，否则"可手工恢复"是假话。"""
        from iims_server import bundle_import

        slug = roundtrip_world["proj_slug"]
        conn = db.connect(paths.db_file())
        try:
            _seed_host_state(conn, slug, "10.0.0.42")
            snap = bundle_import._snapshot_rows(conn, slug)
            assert snap["host_assets"], "资产行应在快照里"
            assert snap["host_credential_overrides"], "主机级凭据覆盖必须在快照里"
            assert snap["host_agents"], "agent 令牌行必须在快照里"
            # 备份里只有密文/哈希，没有明文口令
            dumped = json.dumps(snap, ensure_ascii=False)
            assert "v1.fakecipher" in dumped
            assert hashlib.sha256(b"10.0.0.42").hexdigest() in dumped
        finally:
            conn.close()


# ---------- 上报令牌哈希随包迁移（v1.1.4）：端到端验收 ----------
#
# 完整故事：A 服务器上有一台装好 agent 的主机 → 导出配置包 → B 服务器（空主机表）导入
# → 主机上**同一份** agent.conf（同一个明文令牌）直接心跳成功，零重装——
# 这正是"批量导出配置包 + 迁移 agent 令牌"这条需求的验收标准。

_RT_TOKEN_IP = "10.0.0.12"


def _agent_heartbeat_body() -> str:
    from iims_server import agent_protocol as proto

    return (
        "agent_version\t1\n"
        f"hostname\t{proto.b64_encode('web-01'.encode())}\n"
        "host_time\t2026-11-08T10:00:00+08:00\n"
    )


class TestAgentTokenMigration:
    def test_token_hash_roundtrip_lets_installed_agent_heartbeat_without_reinstall(
        self, roundtrip_world, server_app, tmp_path
    ):
        from iims_server import agent_collect, bundle_import

        app, master_key = server_app
        slug = roundtrip_world["proj_slug"]

        # 0. A 服务器：装 agent = 生成令牌（明文只在这里拿到一次，主机侧 agent.conf 持有它）
        conn = db.connect(paths.db_file())
        try:
            host_dao.upsert_asset(
                all_scope(), conn, slug, ip=_RT_TOKEN_IP, type="linux",
                environment="production", notes="", collection_method="ssh",
            )
            issued = agent_collect.generate_token(all_scope(), conn, slug, _RT_TOKEN_IP)
        finally:
            conn.close()

        # 1. 导出配置包（HTTP 路由，与页面批量导出同一实现）
        client = TestClient(app)
        _login_as(client, "rt_alice")
        resp = client.post(
            f"/projects/{slug}/export/bundle",
            data={"passphrase": PP, "include_secrets": "1",
                  "csrf_token": _csrf(client, f"/projects/{slug}")},
        )
        assert resp.status_code == 200
        bundle_path = tmp_path / "token_migration.iims.json"
        bundle_path.write_text(resp.json()["data"], encoding="utf-8")

        # 2. 包里是**哈希**不是明文；主机条目随包带出令牌状态
        assert issued.token not in bundle_path.read_text(encoding="utf-8")
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
        entry = {h.ip: h for h in bundle.projects[0].host_assets}[_RT_TOKEN_IP]
        assert entry.agent_token_hash == agent_collect.hash_token(issued.token)
        assert entry.collection_method == "agent"

        # 3. 模拟迁移到 B 服务器：主机表全新（主机 / 令牌 / 覆盖凭据 / 指标都没带走）
        conn = db.connect(paths.db_file())
        try:
            conn.execute("DELETE FROM host_metrics")
            conn.execute("DELETE FROM host_agent")
            conn.execute("DELETE FROM host_credential_override")
            conn.execute("DELETE FROM host_assets")
            conn.commit()
            report = bundle_import.apply(
                bundle_path, passphrase=PP,
                modes={core_bundle.bundle_key(bundle.projects[0]): "overwrite"},
                scope=all_scope(), conn=conn, master_key=master_key, backup=False,
            )
            assert report.agent_tokens_restored == 1
        finally:
            conn.close()

        # 4. **验收核心**：主机上 agent.conf 还是那个明文令牌 → 心跳直接 200，零重装
        beat = client.post(
            "/api/agent/heartbeat",
            content=_agent_heartbeat_body(),
            headers={"Authorization": f"Bearer {issued.token}"},
        )
        assert beat.status_code == 200, beat.text
        assert "COLLECT\tno" in beat.text, "令牌有效、方式为 agent，只是没有待采请求"


class TestBatchExportThenWebImportTokenFlow:
    """复刻真实迁移链路：**批量导出路由**（`POST /projects/export/bundle`）出包 →
    **Web 四步导入**（上传 → 预览 → 落库）→ 主机上同一份明文令牌直接心跳成功。
    每一环都走 HTTP 路由，与页面上的操作完全同构。"""

    def test_batch_export_then_web_import_restores_token(
        self, roundtrip_world, server_app, server_admin, tmp_path
    ):
        from iims_server import agent_collect, bundle_import

        app, master_key = server_app
        slug = roundtrip_world["proj_slug"]

        # 0. 源服务器：装 agent（生成令牌 = 主机 agent.conf 里那份明文）
        conn = db.connect(paths.db_file())
        try:
            host_dao.upsert_asset(
                all_scope(), conn, slug, ip=_RT_TOKEN_IP, type="linux",
                environment="production", notes="", collection_method="ssh",
            )
            issued = agent_collect.generate_token(all_scope(), conn, slug, _RT_TOKEN_IP)
        finally:
            conn.close()

        # 1. 批量导出（超管走列表页那条 `POST /projects/export/bundle`）
        client = TestClient(app)
        _login_as_admin(client)
        resp = client.post(
            "/projects/export/bundle",
            data={"slugs": slug, "passphrase": PP, "include_secrets": "1",
                  "csrf_token": extract_csrf(client.get("/projects").text)},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["project_count"] == 1
        bundle_path = tmp_path / "batch.iims.json"
        bundle_path.write_text(body["data"], encoding="utf-8")

        # 2. Web 导入第 1-2 步：上传 → 303 到预览
        csrf = extract_csrf(client.get("/projects/import").text)
        upload = client.post(
            "/projects/import",
            data={"csrf_token": csrf, "passphrase": PP},
            files={"file": ("batch.iims.json", bundle_path.read_bytes(), "application/json")},
            follow_redirects=False,
        )
        assert upload.status_code == 303, upload.text
        import_token = upload.headers["location"].rsplit("/", 1)[-1]
        preview_page = client.get(f"/projects/import/{import_token}")
        assert preview_page.status_code == 200
        assert "包含 1 个主机上报令牌" in preview_page.text

        # 3. Web 导入第 3 步：落库。先把主机表清空（模拟 B 服务器的全新主机表——
        #    本测试源与目标共用一个库，不清空就成了"同服务器重导"，令牌是幂等 no-op）
        bundle = core_bundle.read_bundle(bundle_path, passphrase=PP)
        bundle_key = core_bundle.bundle_key(bundle.projects[0])
        conn = db.connect(paths.db_file())
        try:
            conn.execute("DELETE FROM host_metrics")
            conn.execute("DELETE FROM host_agent")
            conn.execute("DELETE FROM host_credential_override")
            conn.execute("DELETE FROM host_assets")
            conn.commit()
        finally:
            conn.close()
        applied = client.post(
            f"/projects/import/{import_token}",
            data={"csrf_token": extract_csrf(client.get(f"/projects/import/{import_token}").text),
                  "passphrase": PP, f"mode:{bundle_key}": "overwrite",
                  "confirm": "1"},
            follow_redirects=False,
        )
        assert applied.status_code == 303, applied.text
        assert "tokens=1" in applied.headers["location"]

        # 4. 验收：主机上 agent.conf 还是原明文 → 心跳 200，零重装
        beat = client.post(
            "/api/agent/heartbeat",
            content=_agent_heartbeat_body(),
            headers={"Authorization": f"Bearer {issued.token}"},
        )
        assert beat.status_code == 200, beat.text
        assert "COLLECT\tno" in beat.text


def _login_as_admin(client):
    """超管登录（conftest `server_admin` 的固定凭据）。"""
    from tests.conftest import extract_csrf as _csrf_of

    token = _csrf_of(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"username": "root", "password": "RootSecret123", "csrf_token": token,
              "next": "/"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
