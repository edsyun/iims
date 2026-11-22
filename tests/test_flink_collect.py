# tests/test_flink_collect.py
"""T3 编排层用例：假采集器 + 假探针，零网络零 SSH（AGENTS.md §2 第 2 条）。

覆盖：车道分派（定时只写裸指标 / 轮次判级写 flink_check）、跨轮派生（斜率 / Old GC
增量 / TM id 集合比对）、停用过滤、锁非阻塞跳过、凭据坏掉如实报错、
共享存储探针（假 SSH）三判据。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from iims_server import flink_collect
from iims_server.collector.ssh_collector import CollectCredentials
from iims_server.dao import flink_links as flink_dao
from iims_server.dao.scope import all_scope
from iims_server.flink_verdict import FlinkRaw, numeric_metrics, verdict


# ---- 假件 ---------------------------------------------------------------------


@dataclass
class FakeLink:
    id: str = "link-1"
    name: str = "订单库→Doris"
    rest_urls: str = "http://10.178.8.132:8081"
    job_name: str = "mysql-orders"
    zk_endpoints: str = ""
    shared_storage: str = ""
    db_instance_id: str = ""
    schema_change_behavior: str = ""
    enabled: bool = True

    def rest_url_list(self):
        return [self.rest_urls]

    def zk_endpoint_list(self):
        return [e.strip() for e in self.zk_endpoints.split(",") if e.strip()]


def _healthy_raw(link_id="link-1", **numeric_extra) -> FlinkRaw:
    numeric = {
        "job_running": 1.0, "lag_seconds": 5.0, "binlog_days_left": 7.0,
        "restart_policy_fixed_delay": 1.0, "restart_attempts": 3.0,
        "restarts_total": 0.0, "checkpoint_tolerable_failed": 0.0,
        "checkpoint_failed_recent": 0.0, "old_gc_count": 3.0,
        "tm_id_set_hash": 111.0,
    }
    numeric.update(numeric_extra)
    return FlinkRaw(link_id=link_id, numeric=numeric)


def _fake_collector(raw: FlinkRaw | None = None, calls: list | None = None):
    def _collect(link, **kwargs):
        if calls is not None:
            calls.append((link, kwargs))
        result = raw or _healthy_raw(link_id=link.id)
        quorum = kwargs.get("_quorum")
        if quorum is not None and link.zk_endpoint_list():
            quorum(link.zk_endpoint_list())  # 与真采集器一致：按端点组取（缓存后只探一次）
        return result

    return _collect


@pytest.fixture
def link_row(server_project, server_conn):
    return flink_dao.create_link(
        all_scope(), server_conn, server_project.slug, name="订单库→Doris",
        rest_urls="http://10.178.8.132:8081",
    )


# ---- 车道分派（车道 a 核心） ----------------------------------------------------


def test_scheduled_lane_writes_only_bare_metrics(server_project, server_conn, link_row):
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        run_id=None,  # 定时车道
        collector=_fake_collector(),
        quorum_probe=lambda endpoints: None,
    )
    assert len(outcomes) == 1 and outcomes[0].ok
    assert outcomes[0].verdict is None  # 定时车道不判级
    rows = server_conn.execute(
        "SELECT * FROM flink_check WHERE scope = ?", (server_project.slug,)
    ).fetchall()
    assert rows == []  # 不写 flink_check
    metrics_rows = server_conn.execute(
        "SELECT * FROM flink_metrics WHERE scope = ?", (server_project.slug,)
    ).fetchall()
    assert len(metrics_rows) == 1
    stored = metrics_rows[0]["metrics_json"]
    for banned in ("verdict", "severity", "warnings", "alerts"):
        assert banned not in stored


def test_round_lane_judges_and_writes_check(server_project, server_conn, link_row):
    raw = _healthy_raw()
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        run_id=42,
        collector=_fake_collector(raw),
        quorum_probe=lambda endpoints: None,
    )
    assert outcomes[0].verdict == "ok"
    check_rows = server_conn.execute(
        "SELECT * FROM flink_check WHERE scope = ? AND run_id = ?",
        (server_project.slug, 42),
    ).fetchall()
    assert len(check_rows) == 1
    assert check_rows[0]["verdict"] == "ok"


def test_fail_raw_becomes_fail_verdict_in_round_lane(server_project, server_conn, link_row):
    raw = _healthy_raw(job_running=0.0, restarts_total=0.0)
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        run_id=7, collector=_fake_collector(raw),
        quorum_probe=lambda endpoints: None,
    )
    assert outcomes[0].verdict == "fail"


def test_disabled_links_are_skipped(server_project, server_conn):
    flink_dao.create_link(
        all_scope(), server_conn, server_project.slug, name="停用链路",
        rest_urls="http://10.0.0.9:8081", enabled=False,
    )
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        collector=_fake_collector(), quorum_probe=lambda e: None,
    )
    assert outcomes == []


def test_zk_cluster_collected_once_for_multiple_links(server_project, server_conn):
    """两条链路引用同一组 ZK → quorum 只探一次（§5.5）。"""
    zk = "10.178.8.125:2181,10.178.8.126:2181,10.178.8.127:2181"
    flink_dao.create_link(
        all_scope(), server_conn, server_project.slug, name="链路1",
        rest_urls="http://10.0.0.1:8081", zk_endpoints=zk,
    )
    flink_dao.create_link(
        all_scope(), server_conn, server_project.slug, name="链路2",
        rest_urls="http://10.0.0.2:8081", zk_endpoints=zk,
    )
    probes: list[list[str]] = []

    def fake_quorum(endpoints):
        probes.append(list(endpoints))
        from iims_server.collector.zk_collector import ZkQuorumResult, ZkNodeResult

        return ZkQuorumResult(
            nodes=[ZkNodeResult(endpoint=e, reachable=True, mode="leader") for e in endpoints],
            numeric={"zk_quorum_lost": 0.0, "zk_node_down": 0.0},
            summary="ok", messages=[],
        )

    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        collector=_fake_collector(), quorum_probe=fake_quorum,
    )
    assert len(outcomes) == 2
    assert len(probes) == 1  # 只探一次
    zk_rows = server_conn.execute(
        "SELECT * FROM zk_metrics WHERE scope = ?", (server_project.slug,)
    ).fetchall()
    assert len(zk_rows) == 3  # 3 台节点各一行裸指标


def test_lock_nonblocking_returns_empty(server_project, server_conn, link_row, monkeypatch):
    assert flink_collect.FLINK_COLLECT_LOCK.acquire(blocking=False)
    try:
        outcomes = flink_collect.dispatch(
            all_scope(), server_conn, server_project.slug,
            blocking=False, collector=_fake_collector(),
        )
        assert outcomes == []  # 抢不到锁跳过，不报错
    finally:
        flink_collect.FLINK_COLLECT_LOCK.release()


# ---- 跨轮派生 -----------------------------------------------------------------


def test_slope_and_gc_delta_and_tm_signal_derived_from_prior(
    server_project, server_conn, link_row,
):
    prior_raw = _healthy_raw()
    prior = verdict(prior_raw)  # state 里带 lag_seconds / ts / 0 失败
    state = dict(prior.state)
    state["old_gc_count"] = 3.0
    state["tm_id_set_hash"] = 111.0
    prior = __import__("dataclasses").replace(prior, state=state)
    flink_dao.insert_check(
        all_scope(), server_conn, server_project.slug, link_row.id,
        run_id=1, check=prior,
    )

    now_raw = _healthy_raw(
        lag_seconds=125.0, old_gc_count=4.0, tm_id_set_hash=999.0,
    )
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        run_id=2, collector=_fake_collector(now_raw),
        quorum_probe=lambda e: None,
    )
    assert outcomes[0].ok
    # 派生结果进了本轮判定：斜率/增量/OOM 信号不能直接从表里看，但可以从 prior 对照。
    # 这里直接调派生函数断言（纯函数）。
    from dataclasses import replace

    enriched = flink_collect._derive_cross_round(now_raw, prior)
    assert enriched.numeric["lag_slope_seconds_per_min"] > 0
    assert enriched.numeric["old_gc_delta"] == 1.0
    assert enriched.numeric["tm_oom_signal"] == 1.0
    assert any("TM id 集合" in m for m in enriched.messages)


def test_no_prior_no_slope(server_project, server_conn, link_row):
    enriched = flink_collect._derive_cross_round(_healthy_raw(lag_seconds=600.0), None)
    assert "lag_slope_seconds_per_min" not in enriched.numeric


# ---- 凭据边界 -----------------------------------------------------------------


def test_bad_proxy_credential_reports_and_skips(
    server_project, server_conn, link_row, tmp_path
):
    from iims_server.core import secrets as core_secrets
    from iims_server import paths
    from iims_server.dao import projects as projects_dao

    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    # 写入一个用**别的链路 id** 当 AAD 的密文 → 解密必然失败
    cipher = __import__("iims_server.secretstore", fromlist=["encrypt_secret"]).encrypt_secret(
        "Secret", key, record_id="other-link", project_id=server_project.slug,
    )
    with __import__("iims_server.db", fromlist=["transaction"]).transaction(server_conn):
        server_conn.execute(
            "INSERT INTO flink_link_credential (scope, link_id, auth_user,"
            " auth_password_enc, updated_at) VALUES (?, ?, ?, ?, '2026-11-08T00:00:00')",
            (server_project.slug, link_row.id, "u", cipher),
        )
    outcomes = flink_collect.dispatch(
        all_scope(), server_conn, server_project.slug,
        master_key=key, collector=_fake_collector(),
    )
    assert outcomes[0].ok is False
    assert "代理凭据不可用" in outcomes[0].error


# ---- 共享存储探针（假 SSH） ----------------------------------------------------


class FakeSSHClient:
    def __init__(self, responses: dict[str, tuple[str, str, int]]):
        self.responses = responses

    def exec_command(self, command, timeout=None):
        # 返回形状与 _execute_command 一致：(已解码 stdout, stderr, 退出码 int)
        return self.responses.get(command, ("", "no route", 1))

    def close(self):
        pass


def test_shared_storage_mismatch_detected():
    """两台类型不一致 → mismatch（假 HA）。"""
    responses = {
        "stat -f -c '%T' /mnt/shared": None,  # 占位，下面按 host 区分
    }
    clients = {
        "h1": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("nfs", "", 0),
            "df -P /mnt/shared": ("Filesystem 1024-blocks Used Available Capacity Mounted\n"
                                  "srv:/vol 100 10 90 10% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("ok", "", 0),
        }),
        "h2": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("ext2/ext3", "", 0),
            "df -P /mnt/shared": ("Filesystem 1024-blocks Used Available Capacity Mounted\n"
                                  "/dev/sda1 100 10 90 10% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("ok", "", 0),
        }),
    }
    creds = {
        h: CollectCredentials(username="root", password="x", key_path=None)
        for h in ("h1", "h2")
    }
    numeric, messages = flink_collect.probe_shared_storage(
        ["h1", "h2"], "/mnt/shared", creds_by_host=creds,
        _connect=lambda h, c: clients[h], _exec=lambda client, cmd, timeout=10: client.exec_command(cmd),
    )
    assert numeric["shared_storage_mismatch"] == 1.0
    assert any("不一致" in m for m in messages)
    assert numeric["shared_storage_used_pct"] == 10.0


def test_shared_storage_local_fs_is_fake_ha():
    clients = {
        "h1": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("ext2/ext3", "", 0),
            "df -P /mnt/shared": ("f 1 1 1 5% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("ok", "", 0),
        }),
        "h2": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("ext2/ext3", "", 0),
            "df -P /mnt/shared": ("f 1 1 1 5% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("ok", "", 0),
        }),
    }
    creds = {h: CollectCredentials(username="root", password="x", key_path=None)
             for h in ("h1", "h2")}
    numeric, messages = flink_collect.probe_shared_storage(
        ["h1", "h2"], "/mnt/shared", creds_by_host=creds,
        _connect=lambda h, c: clients[h], _exec=lambda client, cmd, timeout=10: client.exec_command(cmd),
    )
    assert numeric["shared_storage_mismatch"] == 1.0
    assert any("假 HA" in m for m in messages)


def test_shared_storage_unwritable_on_probe_failure():
    clients = {
        "h1": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("nfs", "", 0),
            "df -P /mnt/shared": ("f 1 1 1 5% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("", "Read-only", 1),
        }),
        "h2": FakeSSHClient({
            "stat -f -c '%T' /mnt/shared": ("nfs", "", 0),
            "df -P /mnt/shared": ("f 1 1 1 5% /mnt/shared", "", 0),
            "touch /mnt/shared/.iims-probe && rm -f /mnt/shared/.iims-probe && echo ok": ("ok", "", 0),
        }),
    }
    creds = {h: CollectCredentials(username="root", password="x", key_path=None)
             for h in ("h1", "h2")}
    numeric, messages = flink_collect.probe_shared_storage(
        ["h1", "h2"], "/mnt/shared", creds_by_host=creds,
        _connect=lambda h, c: clients[h], _exec=lambda client, cmd, timeout=10: client.exec_command(cmd),
    )
    assert numeric["shared_storage_unwritable"] == 1.0
    assert numeric.get("shared_storage_mismatch", 0.0) == 0.0  # 类型一致不误报
    assert any("不可写" in m for m in messages)


def test_hosts_derived_from_rest_urls():
    assert flink_collect._hosts_from_rest_urls(
        ["http://10.178.8.132:8081", "http://10.178.8.133:8081"]
    ) == ["10.178.8.132", "10.178.8.133"]
