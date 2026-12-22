# tests/test_server_host_credential.py
"""项目级 SSH 凭据（`host_credential` 表）：三态语义、AAD 绑定、密钥不可读时的失败方向。

三条要守住的语义（与 `db_instance.password_enc` / `project.feishu_webhook_enc` 完全同源）：

1. **三态**：``None`` = 不修改（表单留空）、``""`` = 显式清空（"清除"复选框）、其它 = 加密落库；
2. **AAD 绑定项目与字段**：密码的 ``record_id`` 与私钥路径的**刻意不同**——两者互换必须
   响亮地解密失败，而不是"密码框里显示了一条路径"；
3. **失败方向**：要写非空密文而密钥读不出来时抛 `SecretKeyUnavailableError`，**绝不**退化成
   写空串（那会把"加密失败"伪装成"用户没设置"，凭据静默丢失）。

时间戳与全仓一致走 ``models.now_text()``（规划 §0 的 M8）。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from iims_server.core import secrets as core_secrets
from iims_server import secretstore
from iims_server.dao import host_monitor as host_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.projects import SecretKeyUnavailableError
from iims_server.dao.scope import all_scope, for_projects
from iims_server.models import now_text

_NOW = datetime(2026, 9, 17, 10, 0, 0)
_LATER = datetime(2026, 9, 17, 11, 0, 0)

_PASSWORD = "SmokeP@ss123"
_KEY_PATH = "/home/iims/.ssh/id_ed25519"


@pytest.fixture
def key() -> bytes:
    """AES-256-GCM 主密钥（32 字节），与 `tests/test_server_secretstore.py` 同源。"""
    return core_secrets.generate_key()


def _upsert(conn, slug, key, *, now=_NOW, **overrides):
    fields = {"username": "root", "password": None, "key_path": None, **overrides}
    return host_dao.upsert_credential(
        all_scope(), conn, slug, master_key=key, now=now, **fields
    )


def _row(conn, slug):
    row = conn.execute("SELECT * FROM host_credential WHERE scope = ?", (slug,)).fetchone()
    return dict(row) if row is not None else None


def _read_password(cred, key, slug):
    return secretstore.decrypt_or_reason(
        cred.password_enc, key, record_id=host_dao.HOST_CREDENTIAL_RECORD_ID, project_id=slug
    )


def _read_key_path(cred, key, slug):
    return secretstore.decrypt_or_reason(
        cred.key_path_enc, key, record_id=host_dao.HOST_KEY_RECORD_ID, project_id=slug
    )


# ---------- 默认值 ----------

def test_default_username_matches_the_ddl_default(server_conn, server_project, key):
    """``DEFAULT_CREDENTIAL_USERNAME`` 必须与 DDL 的 ``DEFAULT 'root'`` 一致。"""
    assert host_dao.DEFAULT_CREDENTIAL_USERNAME == "root"
    ddl_default = server_conn.execute(
        "SELECT dflt_value FROM pragma_table_info('host_credential') WHERE name = 'username'"
    ).fetchone()["dflt_value"]
    assert ddl_default.strip("'") == host_dao.DEFAULT_CREDENTIAL_USERNAME


# ---------- 三态 ----------

def test_first_write_stores_ciphertext_not_plaintext(server_conn, server_project, key):
    cred = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    assert cred.password_enc.startswith("v1.")
    assert _PASSWORD not in cred.password_enc
    assert _PASSWORD not in str(_row(server_conn, server_project.slug))
    assert _read_password(cred, key, server_project.slug) == (True, _PASSWORD)


def test_none_keeps_the_existing_secret(server_conn, server_project, key):
    """表单留空（``None``）→ **保留**原密文，而不是清掉。"""
    first = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)
    second = _upsert(server_conn, server_project.slug, key, now=_LATER, password=None)

    assert second.password_enc == first.password_enc
    assert _read_password(second, key, server_project.slug) == (True, _PASSWORD)
    assert second.updated_at == now_text(_LATER)


def test_empty_string_clears_the_secret(server_conn, server_project, key):
    """显式清空（``""``）→ 密文变空串，页面会显示"未设置"。"""
    _upsert(server_conn, server_project.slug, key, password=_PASSWORD)
    cleared = _upsert(server_conn, server_project.slug, key, now=_LATER, password="")

    assert cleared.password_enc == ""
    assert _read_password(cleared, key, server_project.slug) == (False, secretstore.NOT_SET)


def test_password_and_key_path_are_independent(server_conn, server_project, key):
    """两个秘密字段各管各的：清密码不该动私钥路径，反之亦然。"""
    _upsert(server_conn, server_project.slug, key, password=_PASSWORD, key_path=_KEY_PATH)
    only_key = _upsert(server_conn, server_project.slug, key, now=_LATER, password="")

    assert only_key.password_enc == ""
    assert _read_key_path(only_key, key, server_project.slug) == (True, _KEY_PATH)

    both = _upsert(server_conn, server_project.slug, key, now=_LATER, key_path="")
    assert both.key_path_enc == ""
    assert both.password_enc == ""


def test_username_is_updated_alongside(server_conn, server_project, key):
    _upsert(server_conn, server_project.slug, key, username="root", password=_PASSWORD)
    cred = _upsert(server_conn, server_project.slug, key, now=_LATER, username="ops", password=None)

    assert cred.username == "ops"
    assert _row(server_conn, server_project.slug)["username"] == "ops"


def test_replacing_the_password_uses_a_fresh_ciphertext(server_conn, server_project, key):
    """换密码 → 密文必须变（AES-GCM 每次随机 nonce），且解得回新值。"""
    first = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)
    second = _upsert(server_conn, server_project.slug, key, now=_LATER, password="NewP@ss456")

    assert second.password_enc != first.password_enc
    assert _read_password(second, key, server_project.slug) == (True, "NewP@ss456")


# ---------- AAD 绑定 ----------

def test_swapping_password_and_key_path_ciphertext_fails_loudly(
    server_conn, server_project, key
):
    """把密码密文搬到私钥路径列 ⇒ 解不开（AAD 里的 record_id 不同）。

    这正是"两个 record_id 刻意不同"的意义：不做这一步的话，运维会在"私钥路径"框里
    看到自己的密码，而且**看起来完全正常**。
    """
    cred = _upsert(server_conn, server_project.slug, key, password=_PASSWORD, key_path=_KEY_PATH)

    # 手动互换两列（模拟备份恢复错位 / DAO 写错列）
    server_conn.execute(
        "UPDATE host_credential SET password_enc = ?, key_path_enc = ? WHERE scope = ?",
        (cred.key_path_enc, cred.password_enc, server_project.slug),
    )
    swapped = host_dao.get_credential(all_scope(), server_conn, server_project.slug)

    ok_password, _ = _read_password(swapped, key, server_project.slug)
    ok_key, _ = _read_key_path(swapped, key, server_project.slug)
    assert (ok_password, ok_key) == (False, False)


def test_credential_cannot_be_decrypted_with_another_projects_aad(
    server_conn, server_project, key
):
    """AAD 绑定了 slug：换一个项目名去解同一条密文必须失败。"""
    cred = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    ok, _ = _read_password(cred, key, "p-other-project")

    assert ok is False


def test_credential_cannot_be_decrypted_with_another_key(server_conn, server_project, key):
    cred = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    ok, _ = _read_password(cred, core_secrets.generate_key(), server_project.slug)

    assert ok is False


# ---------- 密钥不可读时的失败方向 ----------

def test_missing_key_refuses_to_write_a_plaintext_or_empty_secret(server_conn, server_project):
    """密钥不可读 + 要写非空秘密 ⇒ 抛错，**绝不**落一个空串冒充"没设置"。"""
    with pytest.raises(SecretKeyUnavailableError):
        _upsert(server_conn, server_project.slug, key=None, password=_PASSWORD)

    assert _row(server_conn, server_project.slug) is None


def test_missing_key_still_allows_clearing(server_conn, server_project, key):
    """密钥不可读**不该**妨碍"清空"——那是纯粹的 SQL 操作，不需要加密。

    否则密钥文件一丢，用户就再也删不掉一条（可能已泄漏的）凭据。
    """
    _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    cleared = _upsert(server_conn, server_project.slug, key=None, now=_LATER, password="")

    assert cleared.password_enc == ""


def test_missing_key_and_no_change_is_a_noop_not_an_error(server_conn, server_project, key):
    """密钥不可读 + 什么都没改（``None``/``None``）⇒ 不抛错、也不动库。"""
    first = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    second = _upsert(server_conn, server_project.slug, key=None, now=_LATER)

    assert second.password_enc == first.password_enc


# ---------- 读取与删除 ----------

def test_get_credential_returns_none_when_never_set(server_conn, server_project):
    assert host_dao.get_credential(all_scope(), server_conn, server_project.slug) is None


def test_delete_credential_reports_whether_it_hit(server_conn, server_project, key):
    assert host_dao.delete_credential(all_scope(), server_conn, server_project.slug) is False

    _upsert(server_conn, server_project.slug, key, password=_PASSWORD)
    assert host_dao.delete_credential(all_scope(), server_conn, server_project.slug) is True
    assert host_dao.get_credential(all_scope(), server_conn, server_project.slug) is None


def test_deleting_the_project_cascades_the_credential(server_conn, server_project, key):
    """``host_credential.scope`` 有 FK → 删项目时凭据必须一起走（不能留下别人的凭据）。"""
    _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    server_conn.execute("DELETE FROM project WHERE slug = ?", (server_project.slug,))

    assert _row(server_conn, server_project.slug) is None


# ---------- 时间戳口径 ----------

def test_updated_at_follows_models_now_text(server_conn, server_project, key):
    cred = _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    assert cred.updated_at == now_text(_NOW)
    assert not cred.updated_at.endswith("Z")


# ---------- scope ----------

def test_credential_writes_reject_out_of_scope_project(server_conn, server_project, key):
    with pytest.raises(PermissionError):
        host_dao.upsert_credential(
            for_projects([]),
            server_conn,
            server_project.slug,
            master_key=key,
            now=_NOW,
            username="root",
            password=_PASSWORD,
            key_path=None,
        )
    assert _row(server_conn, server_project.slug) is None


def test_credential_reads_reject_out_of_scope_project(server_conn, server_project, key):
    _upsert(server_conn, server_project.slug, key, password=_PASSWORD)

    with pytest.raises(PermissionError):
        host_dao.get_credential(for_projects([]), server_conn, server_project.slug)
    with pytest.raises(PermissionError):
        host_dao.delete_credential(for_projects([]), server_conn, server_project.slug)


def test_credentials_are_per_project(server_conn, server_project, key):
    """同 ip 的资产可以跨项目，但凭据按项目各存一份、互不可解。"""
    other = projects_dao.create(all_scope(), server_conn, name="另一个项目")
    first = _upsert(server_conn, server_project.slug, key, password="P@ss-alpha")
    second = _upsert(server_conn, other.slug, key, password="P@ss-beta")

    assert _read_password(first, key, server_project.slug) == (True, "P@ss-alpha")
    assert _read_password(second, key, other.slug) == (True, "P@ss-beta")
    # 拿 A 项目的 AAD 解 B 项目的密文 → 失败
    assert _read_password(second, key, server_project.slug)[0] is False
