"""服务端配置包导出适配器测试（`iims_server/bundle_export.py`）。

**与 ``test_server_bundle_import.py`` 是一对**：那边用 ``core.import_bundle`` 当预言机
验"表口径与文件口径等价"，本模块验"`bundle_export.build_payload` 的产物能被
``core_bundle.read_bundle`` 解出、且字段一致"。

头号验收是 `test_payload_round_trips_through_seal_and_read_bundle`：用 DAO 造表里的
HTTP+DB 数据，``build_payload`` → ``_seal`` → 写盘 → ``read_bundle``，逐字段比对
`Bundle.projects[0].targets` / `.db_instances` / `.share` 与原始 DAO 行的解析结果。

**顺序不比**：表侧按 `ORDER BY system, name`（DAO 既定口径），导出的 dict 也是同序；
``read_bundle`` 解析后到 ``BundleProject.targets`` 时仍保持原序。**只对齐集合与字段**。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from iims_server.core import project_bundle as core_bundle
from iims_server import agent_collect, bundle_export, paths, secretstore
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import targets as targets_dao
from iims_server.dao.scope import all_scope
from iims_server.models import NewInstance, NewTarget

PP = "导出适配器测试口令-123456"
WEBHOOK = "https://open.feishu.cn/open-apis/bot/v2/hook/very-secret-token"
PASSWORD = "Secret123456"


# ============ 夹具与种子 ============


@pytest.fixture
def master_key():
    """生成并落盘主密钥（`set_webhook_enc` 与 ``build_payload`` 都按调用时读
    `IIMS_SECRET_KEY_PATH`，本环境变量由 autouse 夹具 ``_isolate_server_paths`` 重定向
    到 ``tmp_path``，所以这里写盘也只是写到该临时目录）。"""
    from iims_server.core import secrets as core_secrets

    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    return key


def _make_project(conn: sqlite3.Connection, master_key: bytes):
    """建一个项目：1 条 HTTP + 1 条 DB（带口令）+ 1 个 webhook。

    **返回的是写完 webhook 后再读一次**的 ``Project``（``Project`` 是不可变快照，
    ``create`` 返回的实例在 ``set_webhook_enc`` 之后 webhook_enc 仍是空串；导出读的就是
    这个对象上的密文字段，所以必须重读一次）。
    """
    project = projects_dao.create(
        all_scope(), conn, name="导出适配器项目",
        customer="客户X", note="适配器测试",
    )
    targets_dao.replace_all(
        all_scope(), conn, project.slug,
        [NewTarget(
            name="健康检查", url="https://example.com/health",
            expected_status=200, timeout_seconds=5.0,
            skip_verify=True, enabled=True, note="核心入口",
        )],
    )
    instances_dao.replace_all(
        all_scope(), conn, project.slug,
        [NewInstance(
            name="主库", kind="mysql", host="10.0.0.1", port=3306,
            username="reader", password="s3cret-pwd", database="ops",
            timeout_seconds=5.0, enabled=True, note="只读账号",
        )],
        master_key=master_key,
    )
    projects_dao.set_webhook_enc(
        all_scope(), conn, project.slug, WEBHOOK, master_key=master_key,
    )
    # 刷新快照：导出读的是 ``project.feishu_webhook_enc``，而 ``set_webhook_enc`` 之后
    # 内存里这份仍是空串——重读一行让快照与表一致。
    return projects_dao.get(all_scope(), conn, project.slug)


def _target_dict_via_core(row_dict: dict) -> dict:
    """表行（``HttpTarget.from_row`` 后）→ ``core.Target.to_dict()`` 形态。

    字段名由 ``core.models.Target`` 定义；``build_payload`` 也按这套字段名输出，所以
    两者必须**逐字段一致**。
    """
    return {
        "name": row_dict["name"],
        "url": row_dict["url"],
        "expected_status": row_dict["expected_status"],
        "timeout_seconds": row_dict["timeout_seconds"],
        "enabled": bool(row_dict["enabled"]),
        "note": row_dict["note"] or "",
        "skip_verify": bool(row_dict["skip_verify"]),
    }


def _instance_dict_via_core(row_dict: dict, *, master_key: bytes, project_slug: str) -> dict:
    """表行（``DbInstance.from_row`` 后）→ ``core.DbInstance.to_dict()`` 形态（含明文口令）。"""
    password = secretstore.decrypt_secret(
        row_dict["password_enc"] or "", master_key,
        record_id=row_dict["id"], project_id=project_slug,
    )
    return {
        "name": row_dict["name"],
        "kind": row_dict["kind"],
        "host": row_dict["host"],
        "port": int(row_dict["port"]),
        "username": row_dict["username"] or "",
        "password": password,
        "database": row_dict["database"] or "",
        "timeout_seconds": float(row_dict["timeout_seconds"]),
        "enabled": bool(row_dict["enabled"]),
        "note": row_dict["note"] or "",
    }


# ============ 测试 ============


class TestBuildPayloadShape:
    """``build_payload`` 的形态：返回的 dict 与 ``core_bundle.build_payload`` 等价。"""

    def test_payload_keys_match_core_oracle(self, server_conn, master_key):
        """顶层 key 集合与 ``core_bundle.build_payload`` 一致（``app_version`` + ``projects``）。"""
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        assert set(payload.keys()) == {"app_version", "projects"}
        assert isinstance(payload["app_version"], str)
        assert len(payload["projects"]) == 1

    def test_project_entry_fields_match_core_oracle(self, server_conn, master_key):
        """项目条目字段与 ``core.BundleProject`` 字段一致（含 ``source_slug``、``share`` 等）。

        ``enabled_modules`` 是 2026-12-07 导航模块开关加的字段（非密文、无条件写入，
        不受 ``include_secrets`` 影响）——core 解析端已同步支持，所以键集合含它。
        """
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        entry = payload["projects"][0]
        assert set(entry.keys()) == {
            "project_id", "name", "customer", "note", "created_at", "source_slug",
            "targets", "db_instances", "share", "host_assets",
            "enabled_modules",
        }
        assert entry["project_id"] == project.project_id
        assert entry["name"] == "导出适配器项目"
        assert entry["customer"] == "客户X"
        assert entry["note"] == "适配器测试"
        assert entry["source_slug"] == project.slug

    def test_targets_dict_matches_target_dao(self, server_conn, master_key):
        """HTTP 检查项的 dict 与 ``targets_dao`` 行的 ``core.Target.to_dict()`` 逐字段一致。"""
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        # 原表行（用 core 的模型类反序列化，字段类型与 dict 对齐）
        target_rows = targets_dao.list_for_project(all_scope(), server_conn, project.slug)
        expected = [_target_dict_via_core(t.__dict__) for t in target_rows]
        assert payload["projects"][0]["targets"] == expected

    def test_db_instances_dict_matches_instance_dao_with_secrets(self, server_conn, master_key):
        """``include_secrets=True`` 时 DB 实例的 dict 与 ``instances_dao`` 行的明文一致。"""
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        instance_rows = instances_dao.list_for_project(all_scope(), server_conn, project.slug)
        expected = [
            _instance_dict_via_core(
                i.__dict__, master_key=master_key, project_slug=project.slug,
            )
            for i in instance_rows
        ]
        # ``expected`` 用了 ``to_dict()`` 形态（多 ``password`` 字段）；payload 同款
        assert payload["projects"][0]["db_instances"] == expected

    def test_share_dict_contains_webhook_when_secrets_included(self, server_conn, master_key):
        """``include_secrets=True`` 且 webhook 密文可读时 ``share`` 含 ``feishu_webhook``。"""
        project = _make_project(server_conn, master_key)
        # 重新读一次：``Project`` 是不可变快照，``set_webhook_enc`` 之后内存里的副本
        # 仍是 webhook_enc=""。导出适配器读的是 ``project.feishu_webhook_enc``，路由层
        # 永远按"刚查出来的 project"走（DAO 拿的是新行），所以测试也按同款走。
        project = projects_dao.get(all_scope(), server_conn, project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        assert payload["projects"][0]["share"] == {"feishu_webhook": WEBHOOK}


class TestSecretsExclusion:
    """``include_secrets=False`` 时 password / webhook 字段不出现（键直接不存在）。"""

    def test_password_key_absent_when_secrets_excluded(self, server_conn, master_key):
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=False,
        )
        for inst in payload["projects"][0]["db_instances"]:
            assert "password" not in inst
            # 其他非密码字段仍要带（这是"剥离"而不是"清空"）
            assert "name" in inst
            assert "host" in inst

    def test_share_empty_dict_when_secrets_excluded(self, server_conn, master_key):
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=False,
        )
        # ``core_bundle.build_payload`` 在 ``include_secrets=False`` 时 ``share: {}``
        # （不是 ``{"feishu_webhook": ""}``，也不是 ``None``）——见 ``iims_server/core/project_bundle.py``
        # 第 432 行。本适配器同样输出空 dict。
        assert payload["projects"][0]["share"] == {}


class TestEmptyOrMissingFields:
    """空 / 缺失的字段：键不出现、字典为空——与 ``core_bundle`` 的"文件缺失按空算"一致。"""

    def test_no_webhook_means_empty_share(self, server_conn, master_key):
        """没设置 webhook 的项目，``share`` 是空 dict（不是 ``None``，也不是 ``{"feishu_webhook": ""}``）。"""
        project = projects_dao.create(all_scope(), server_conn, name="无webhook项目")
        # 不调用 ``set_webhook_enc``
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        assert payload["projects"][0]["share"] == {}

    def test_instance_without_password_omits_key(self, server_conn, master_key):
        """实例 ``password_enc == ''``（"没有这个秘密"）时，``include_secrets=True`` 也不写 password 键。

        ``secretstore.encrypt_secret("")`` 返回 ``""``（"空串 = 没有秘密" 的硬约定），所以
        本来就没密文可解，``_decrypt_password`` 应当**不**写出 key。这与 ``include_secrets=False``
        的语义看起来一样，但路径不同——前者是"没有秘密"，后者是"用户不要凭据"。
        """
        project = projects_dao.create(all_scope(), server_conn, name="无密码实例")
        instances_dao.replace_all(
            all_scope(), server_conn, project.slug,
            [NewInstance(
                name="匿名库", kind="redis", host="127.0.0.1", port=6379,
                username="", password="", database="0",
                timeout_seconds=5.0, enabled=True, note="",
            )],
            master_key=master_key,
        )
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        inst = payload["projects"][0]["db_instances"][0]
        assert "password" not in inst


class TestEndToEndRoundTrip:
    """``build_payload`` → ``_seal`` → ``read_bundle`` 的完整往返。"""

    def test_payload_round_trips_through_seal_and_read_bundle(
        self, server_conn, master_key, tmp_path,
    ):
        """加密 → 写盘 → 解密：``read_bundle`` 后的 ``BundleProject`` 字段与 payload 一致。

        这是头号验收：服务端表里造的数据，导出后能再用 ``core_bundle.read_bundle`` 解出来，
        且解出来的 ``targets`` / ``db_instances`` / ``share`` 与原始 DAO 行**逐字段相等**。
        """
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        envelope = core_bundle._seal(
            payload, PP, contains_secrets=core_bundle._payload_has_secrets(payload),
        )
        path = tmp_path / "roundtrip.iims.json"
        path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
        bundle = core_bundle.read_bundle(path, passphrase=PP)

        assert len(bundle.projects) == 1
        parsed = bundle.projects[0]
        assert parsed.name == project.name
        assert parsed.project_id == project.project_id
        assert parsed.customer == "客户X"
        assert parsed.note == "适配器测试"
        assert parsed.source_slug == project.slug

        # HTTP 检查项
        assert len(parsed.targets) == 1
        target = parsed.targets[0]
        assert target.name == "健康检查"
        assert target.url == "https://example.com/health"
        assert target.expected_status == 200
        assert target.skip_verify is True
        assert target.enabled is True
        assert target.note == "核心入口"

        # 数据库实例：含**明文** password
        assert len(parsed.db_instances) == 1
        instance = parsed.db_instances[0]
        assert instance.name == "主库"
        assert instance.kind == "mysql"
        assert instance.host == "10.0.0.1"
        assert instance.port == 3306
        assert instance.username == "reader"
        assert instance.password == "s3cret-pwd"     # 关键：明文可解
        assert instance.database == "ops"
        assert instance.note == "只读账号"

        # webhook
        assert parsed.share == {"feishu_webhook": WEBHOOK}

    def test_payload_excluding_secrets_round_trips_without_password_key(
        self, server_conn, master_key, tmp_path,
    ):
        """``include_secrets=False`` 时，``DbInstance.password`` **属性**不存在（被 from_dict
        回退成空串的细节**绕开**——直接看 payload 的 dict）。"""
        project = _make_project(server_conn, master_key)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=False,
        )
        # 直接看 dict 层："password" 键不存在 = ``_instance_payload`` 的语义一致
        for inst in payload["projects"][0]["db_instances"]:
            assert "password" not in inst
        # share 也是空 dict
        assert payload["projects"][0]["share"] == {}


class TestScopeEnforcement:
    """``scope.require()`` 走 DAO 同款防线：越权抛 ``PermissionError``。"""

    def test_unauthorized_project_raises_permission_error(self, server_conn, master_key):
        """无项目授权的 scope 取一个项目 → ``PermissionError``（与 DAO 同款，路由层统一 404）。"""
        from iims_server.dao.scope import for_projects

        project = _make_project(server_conn, master_key)
        # 空 scope：可见集是空集 → 一切 `scope.require(slug)` 都抛 `PermissionError`
        empty_scope = for_projects([])
        with pytest.raises(PermissionError):
            bundle_export.build_payload(
                [project], server_conn, empty_scope,
                master_key=master_key, include_secrets=True,
            )


class TestWebHookRoundTrip:
    """webhook 的加密/解密独立于检查项口令走另一条 AAD 路径，必须单独验。"""

    def test_webhook_preserved_through_seal_and_read(
        self, server_conn, master_key, tmp_path,
    ):
        """``set_webhook_enc`` 写入 → ``build_payload(include_secrets=True)`` → ``_seal`` →
        ``read_bundle`` 后 ``share`` 仍含原 webhook。"""
        project = projects_dao.create(all_scope(), server_conn, name="webhook项目")
        projects_dao.set_webhook_enc(
            all_scope(), server_conn, project.slug, WEBHOOK, master_key=master_key,
        )
        # 重读一次：``Project`` 是不可变快照，``set_webhook_enc`` 之后内存里那份的
        # ``feishu_webhook_enc`` 仍是空串；导出读的是这个字段。
        project = projects_dao.get(all_scope(), server_conn, project.slug)

        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=True,
        )
        envelope = core_bundle._seal(
            payload, PP, contains_secrets=core_bundle._payload_has_secrets(payload),
        )
        path = tmp_path / "webhook.iims.json"
        path.write_text(json.dumps(envelope, ensure_ascii=False), encoding="utf-8")
        bundle = core_bundle.read_bundle(path, passphrase=PP)

        assert bundle.projects[0].share == {"feishu_webhook": WEBHOOK}

    def test_webhook_omitted_when_secrets_excluded(self, server_conn, master_key):
        """``include_secrets=False`` 时 ``share`` 是空 dict（与 core 同）。"""
        project = projects_dao.create(all_scope(), server_conn, name="webhook项目2")
        projects_dao.set_webhook_enc(
            all_scope(), server_conn, project.slug, WEBHOOK, master_key=master_key,
        )
        project = projects_dao.get(all_scope(), server_conn, project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=master_key, include_secrets=False,
        )
        assert payload["projects"][0]["share"] == {}

    def test_webhook_omitted_when_key_unavailable(self, server_conn):
        """**关键**安全边界：密钥不可读时，``include_secrets=True`` 也不写出 webhook
        （而不是把"密钥坏了"伪装成"用户没设置"）。

        这里的 master_key 用一个**错**的 key：``encrypt_secret`` 用了对的 key 加密，
        ``build_payload`` 拿到的是**对不上**的 key，``decrypt_or_reason`` 应返回 ``False``，
        适配器按"键不出现"处理。
        """
        from iims_server.core import secrets as core_secrets

        real_key = core_secrets.generate_key()
        core_secrets.write_key(paths.secret_key_file(), real_key)
        project = projects_dao.create(all_scope(), server_conn, name="webhook项目3")
        projects_dao.set_webhook_enc(
            all_scope(), server_conn, project.slug, WEBHOOK, master_key=real_key,
        )
        project = projects_dao.get(all_scope(), server_conn, project.slug)
        # 加密时是 real_key；导出时换成"不匹配"的 key → 解密失败 → 字段不出现
        wrong_key = core_secrets.generate_key()
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(),
            master_key=wrong_key, include_secrets=True,
        )
        assert payload["projects"][0]["share"] == {}


# ============ 上报令牌哈希随包导出（v1.1.4）============
#
# 服务端只存 sha256，导出的也是 sha256（不可逆、不绑本机密钥）——已装 agent 持有原明文，
# 导入端还原哈希后直接通过鉴权，零重装。哈希不受 include_secrets 控制，也不计入
# contains_secrets（core `_payload_has_secrets` 只认 password / webhook）。

_TEST_TOKEN_IP = "10.0.0.30"


def _seed_agent_host(conn, slug, *, with_token=True, revoke=False):
    """建一台主机并（可选）生成令牌；返回 ``TokenIssued``（含一次性明文）或 ``None``。"""
    from iims_server import agent_collect
    from iims_server.dao import host_monitor as host_dao

    host_dao.upsert_asset(all_scope(), conn, slug, _TEST_TOKEN_IP, "linux", "production", "")
    if not with_token:
        return None
    issued = agent_collect.generate_token(all_scope(), conn, slug, _TEST_TOKEN_IP)
    if revoke:
        agent_collect.revoke_token(all_scope(), conn, slug, _TEST_TOKEN_IP)
        return None
    return issued


def _host_entry_of(payload: dict) -> dict:
    return payload["projects"][0]["host_assets"][0]


class TestAgentTokenExport:
    def test_host_with_token_exports_hash_and_created_at(
        self, server_conn, server_project, master_key
    ):
        from iims_server.dao import host_agent as agent_dao

        issued = _seed_agent_host(server_conn, server_project.slug)
        project = projects_dao.get(all_scope(), server_conn, server_project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(), master_key=master_key
        )

        entry = _host_entry_of(payload)
        state = agent_dao.get_agent(all_scope(), server_conn, server_project.slug, _TEST_TOKEN_IP)
        assert entry["agent_token_hash"] == state.token_hash
        assert entry["agent_token_hash"] == agent_collect.hash_token(issued.token)
        assert entry["agent_token_created_at"] == state.token_created_at
        # **明文绝不进包**（包里只有哈希；明文只活在 generate_token 那一次返回值里）
        assert issued.token not in json.dumps(payload, ensure_ascii=False)

    def test_host_without_token_omits_the_keys(self, server_conn, server_project, master_key):
        _seed_agent_host(server_conn, server_project.slug, with_token=False)
        project = projects_dao.get(all_scope(), server_conn, server_project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(), master_key=master_key
        )
        entry = _host_entry_of(payload)
        assert "agent_token_hash" not in entry
        assert "agent_token_created_at" not in entry

    def test_revoked_token_exports_no_keys(self, server_conn, server_project, master_key):
        """吊销（哈希清空但行还在）⇒ 导出形态与"从未生成"一致：键缺席。"""
        _seed_agent_host(server_conn, server_project.slug, with_token=True, revoke=True)
        project = projects_dao.get(all_scope(), server_conn, server_project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(), master_key=master_key
        )
        entry = _host_entry_of(payload)
        assert "agent_token_hash" not in entry

    def test_token_hash_exported_even_when_secrets_excluded(
        self, server_conn, server_project, master_key
    ):
        """``include_secrets=False`` 只管 password / webhook；令牌哈希照常导出。"""
        _seed_agent_host(server_conn, server_project.slug)
        project = projects_dao.get(all_scope(), server_conn, server_project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(), master_key=b"",
            include_secrets=False,
        )
        entry = _host_entry_of(payload)
        assert entry["agent_token_hash"]

    def test_sealed_envelope_never_contains_the_plaintext_token(
        self, server_conn, server_project, master_key
    ):
        issued = _seed_agent_host(server_conn, server_project.slug)
        project = projects_dao.get(all_scope(), server_conn, server_project.slug)
        payload = bundle_export.build_payload(
            [project], server_conn, all_scope(), master_key=master_key
        )
        envelope = core_bundle.seal_envelope(payload, PP)
        raw = json.dumps(envelope, ensure_ascii=False)
        assert issued.token not in raw
        assert issued.token.split("_", 1)[1] not in raw   # 随机主体部分也不在
