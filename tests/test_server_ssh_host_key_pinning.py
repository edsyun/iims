"""0053 迁移及采集入口的 SSH 主机身份回归，全部使用临时库和假传输。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3
import threading
from unittest.mock import Mock

import paramiko
import pytest

from iims_server import db, host_collect, paths
from iims_server.collector import ssh_collector
from iims_server.core import secrets
from iims_server.dao import host_keys_dao, host_monitor, projects
from iims_server.dao.scope import all_scope, for_projects

_IP = "192.0.2.17"
_OTHER_IP = "192.0.2.18"
_FIRST_KEY = b"test-ssh-public-key"
_OTHER_KEY = b"other-test-ssh-public-key"
_STAMP = "2026-12-31T00:00:00"


def _fingerprint(key):
    return ssh_collector._calculate_host_key_fingerprint(key)


def test_migrate_0052_with_existing_host_and_fresh_database(tmp_path):
    for previous in (0, 52):
        with closing(db.connect(tmp_path / f"from-{previous}.db")) as conn:
            if previous:
                assert db.migrate(conn, target=previous) == previous
                conn.execute(
                    "INSERT INTO project(slug,project_id,name,created_at,updated_at) "
                    "VALUES('legacy','legacy-id','旧项目',?,?)",
                    (_STAMP, _STAMP),
                )
                conn.execute(
                    "INSERT INTO host_assets(scope,ip,updated_at) VALUES('legacy',?,?)",
                    (_IP, _STAMP),
                )
            assert db.migrate(conn) == db.SCHEMA_VERSION
            assert db.migrate(conn) == db.SCHEMA_VERSION
            assert conn.execute("SELECT count(*) FROM host_key_trust").fetchone()[0] == 0
            if previous:
                assert host_monitor.get_asset(all_scope(), conn, "legacy", _IP).ip == _IP


def test_trust_keeps_projects_and_ports_separate_and_survives_inventory_replace(
    server_conn, server_project
):
    project_id = server_project.slug
    other = projects.create(all_scope(), server_conn, name="另一项目").slug
    scope = for_projects([project_id])
    first = _fingerprint(_FIRST_KEY)
    updated = _fingerprint(_OTHER_KEY)
    assert host_keys_dao.replace(
        scope, server_conn, project_id, _IP, 0, expected_revision=0, fingerprint=first + "="
    )
    assert host_keys_dao.get(scope, server_conn, project_id, _IP, 22) == first
    assert host_keys_dao.get(scope, server_conn, project_id, _IP, 2222) is None
    assert host_keys_dao.get(all_scope(), server_conn, other, _IP, 22) is None
    with pytest.raises(PermissionError):
        host_keys_dao.get(scope, server_conn, other, _IP, 22)
    with pytest.raises(PermissionError):
        host_keys_dao.replace(
            scope, server_conn, other, _IP, 22, expected_revision=0, fingerprint=updated
        )
    assert not host_keys_dao.replace(
        scope, server_conn, project_id, _IP, 22, expected_revision=0, fingerprint=updated
    )
    assert host_keys_dao.replace(
        scope, server_conn, project_id, _IP, 22, expected_revision=1, fingerprint=updated
    )
    assert not host_keys_dao.replace(
        scope, server_conn, project_id, _IP, 22, expected_revision=1, fingerprint=first
    )
    host_monitor.upsert_asset(scope, server_conn, project_id, _IP, "应用", "测试", "")
    host_monitor.replace_assets(scope, server_conn, project_id, [], merge=False)
    assert host_monitor.get_asset(scope, server_conn, project_id, _IP) is None
    assert host_keys_dao.get(scope, server_conn, project_id, _IP, 22) == updated
    server_conn.execute("DELETE FROM project WHERE slug = ?", (project_id,))
    assert host_keys_dao.get(scope, server_conn, project_id, _IP, 22) is None


def test_trust_revision_rejects_stale_value_even_after_rotation_back(server_conn, server_project):
    project_id = server_project.slug
    scope = for_projects([project_id])
    endpoint = (scope, server_conn, project_id, _IP, 22)
    first = _fingerprint(_FIRST_KEY)
    second = _fingerprint(_OTHER_KEY)

    assert host_keys_dao.get_state(*endpoint) is None
    assert host_keys_dao.replace(*endpoint, expected_revision=0, fingerprint=first)
    assert host_keys_dao.get_state(*endpoint) == (first, 1)
    assert host_keys_dao.replace(*endpoint, expected_revision=1, fingerprint=second)
    assert host_keys_dao.get_state(*endpoint) == (second, 2)
    assert host_keys_dao.replace(*endpoint, expected_revision=2, fingerprint=first)
    assert host_keys_dao.get_state(*endpoint) == (first, 3)
    assert not host_keys_dao.replace(*endpoint, expected_revision=1, fingerprint=second)
    assert host_keys_dao.replace(*endpoint, expected_revision=3, fingerprint=first)
    assert host_keys_dao.get_state(*endpoint) == (first, 3)


def test_trust_normalizes_ipv6_and_rolls_back_with_outer_transaction(server_conn, server_project):
    project_id = server_project.slug
    scope = for_projects([project_id])
    first = _fingerprint(_FIRST_KEY)
    with db.transaction(server_conn):
        assert host_keys_dao.replace(
            scope, server_conn, project_id, "2001:0db8::1", 22, expected_revision=0, fingerprint=first
        )
    assert host_keys_dao.get(scope, server_conn, project_id, "2001:db8::1", 22) == first
    with pytest.raises(RuntimeError), db.transaction(server_conn):
        assert host_keys_dao.replace(
            scope, server_conn, project_id, "2001:db8::1", 22, expected_revision=1,
            fingerprint=_fingerprint(_OTHER_KEY),
        )
        raise RuntimeError("模拟事务内审计失败")
    assert host_keys_dao.get_state(scope, server_conn, project_id, "2001:db8::1", 22) == (first, 1)


def test_concurrent_first_host_key_writes_keep_one_fingerprint(server_project):
    barrier = threading.Barrier(2, timeout=5)
    project_id = server_project.slug
    scope = for_projects([project_id])

    def record(key):
        fingerprint = _fingerprint(key)
        with closing(db.connect(paths.db_file())) as conn:
            barrier.wait()
            saved = host_keys_dao.replace(
                scope, conn, project_id, _IP, 22, expected_revision=0, fingerprint=fingerprint
            )
            return saved, fingerprint, host_keys_dao.get(scope, conn, project_id, _IP, 22)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(record, (_FIRST_KEY, _OTHER_KEY)))
    winner, = (fingerprint for saved, fingerprint, _ in results if saved)
    assert {stored for _, _, stored in results} == {winner}


@pytest.fixture
def collection(server_conn, server_project, monkeypatch):
    """走生产采集编排和 Paramiko connect，替换 socket、传输与用户认证。"""
    project_id = server_project.slug
    scope = for_projects([project_id])
    key = secrets.generate_key()
    host_monitor.upsert_credential(
        scope, server_conn, project_id, username="user", password="test-password", key_path=None,
        master_key=key,
    )
    key_by_ip = {_IP: _FIRST_KEY, _OTHER_IP: _OTHER_KEY}
    authenticated = []
    executed = []
    closed = []

    class OfflineClient(paramiko.SSHClient):
        def connect(self, hostname, *, port, **kwargs):
            self.endpoint = (hostname, port)
            transport = Mock()
            transport.get_remote_server_key.return_value.asbytes.return_value = key_by_ip[hostname]
            super().connect(
                hostname, port=port, sock=object(), transport_factory=lambda *a, **kw: transport,
                **kwargs,
            )

        def _auth(self, *args):
            # 使用独立连接确认事务在用户认证前已提交。
            with closing(db.connect(paths.db_file())) as conn:
                ip, port = self.endpoint
                authenticated.append((ip, port, host_keys_dao.get(scope, conn, project_id, ip, port)))

        def close(self):
            closed.append(self.endpoint[0])
            super().close()

    def execute(client, command, timeout):
        executed.append(client.endpoint[0])
        return "1", "", 0

    monkeypatch.setattr(ssh_collector, "_open_ssh_client", OfflineClient)
    monkeypatch.setattr(ssh_collector, "_execute_command", execute)

    def collect(*ips):
        return {
            result.ip: result
            for result in host_collect.collect_hosts(scope, server_conn, project_id, ips, master_key=key)
        }

    return collect, key_by_ip, authenticated, executed, closed


def test_pins_first_key_before_auth_and_reuses_key_on_next_collection(collection):
    collect, _, authenticated, executed, closed = collection
    assert collect(_IP)[_IP].ok
    assert collect(_IP)[_IP].ok
    assert authenticated == [(_IP, 22, _fingerprint(_FIRST_KEY))] * 2
    assert len(executed) == 2 * len(ssh_collector.COLLECTION_COMMANDS)
    assert closed == [_IP, _IP]


def test_changed_key_stops_authentication_and_commands_for_only_that_host(
    server_conn, server_project, collection
):
    collect, key_by_ip, authenticated, executed, closed = collection
    assert collect(_IP)[_IP].ok
    authenticated.clear()
    executed.clear()
    key_by_ip[_IP] = _OTHER_KEY
    results = collect(_IP, _OTHER_IP)
    assert not results[_IP].ok and "指纹已变化" in results[_IP].error
    assert results[_IP].metrics_saved == 0
    assert results[_OTHER_IP].ok
    assert authenticated == [(_OTHER_IP, 22, _fingerprint(_OTHER_KEY))]
    assert set(executed) == {_OTHER_IP}
    assert closed.count(_IP) == 2
    assert host_keys_dao.get(
        all_scope(), server_conn, server_project.slug, _IP, 22
    ) == _fingerprint(_FIRST_KEY)


def test_trust_write_failure_stops_before_authentication(collection, monkeypatch):
    collect, _, authenticated, executed, closed = collection

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("临时故障")

    monkeypatch.setattr(host_keys_dao, "replace", fail)
    result = collect(_IP)[_IP]
    assert not result.ok and "无法读取或保存" in result.error
    assert result.metrics_saved == 0
    assert authenticated == executed == []
    assert closed == [_IP]
