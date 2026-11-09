# tests/test_flink_collector.py
"""T2 采集层用例：假 REST 客户端 + 假 SQL，**绝不连真实 Flink / 数据库**（AGENTS.md §2 第 2 条）。

覆盖：多地址全探（#21）、指标预热（FLINK-32173 陈旧首读）、算子名匹配不到降级不判红、
多子任务取最差、指标缺失不冒充 0、binlog 两态余量、#25 externalization、
同名作业取最新、job 缺失判 fail。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from iims_server.collector import flink_collector as fc
from iims_server.collector.flink_client import FlinkUnreachableError

REST_A = "http://10.178.8.132:8081"
REST_B = "http://10.178.8.133:8081"


@dataclass
class FakeLink:
    """check_link 需要的鸭子类型链路（不真建 DAO 行）。"""

    id: str = "link-1"
    name: str = "订单库→Doris"
    job_name: str = "mysql-orders"
    rest_urls: str = f"{REST_A},{REST_B}"
    zk_endpoints: str = ""
    schema_change_behavior: str = ""
    db_instance_id: str = "db-1"

    def rest_url_list(self) -> list[str]:
        return [u.strip() for u in self.rest_urls.split(",") if u.strip()]

    def zk_endpoint_list(self) -> list[str]:
        return [u.strip() for u in self.zk_endpoints.split(",") if u.strip()]


class FakeClient:
    """按路径表应答的假客户端；``metrics`` 端点支持两段式（首读陈旧 → 正式读）。"""

    def __init__(self, routes: dict, *, metrics_phases: list | None = None):
        self.routes = routes
        self.metrics_phases = metrics_phases or []
        self._phase = 0
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, **params):
        self.calls.append((path, params))
        if params.get("get") and path.startswith(("/jobs/", "/taskmanagers/")):
            index = min(self._phase, len(self.metrics_phases) - 1) if self.metrics_phases else 0
            self._phase += 1
            payload = self.metrics_phases[index]
            return payload
        handler = self.routes.get(path)
        if handler is None:
            raise FlinkUnreachableError(f"no route for {path}")
        if isinstance(handler, Exception):
            raise handler
        return handler


def _client_factory(clients: dict[str, FakeClient]):
    return lambda base: clients[base]


def _ok_routes() -> dict:
    """一套健康集群的最小路由（字段名按 1.20 REST 口径）。"""
    return {
        "/overview": {"taskmanagers": 2, "slots-total": 12, "slots-available": 10},
        "/jobs/overview": {"jobs": [{
            "jid": "jid-1", "name": "mysql-orders", "state": "RUNNING",
            "start-time": 1700000000000,
            "tasks": {"running": 4, "total": 4},
        }]},
        "/jobs/jid-1": {"jid": "jid-1", "state": "RUNNING", "vertices": [
            {"id": "v-src", "name": "Source: MySQL Source", "parallelism": 2},
            {"id": "v-schema", "name": "Schema Operator", "parallelism": 2},
            {"id": "v-sink", "name": "Sink: Doris Sink", "parallelism": 2},
        ]},
        "/jobs/jid-1/config": {"executionConfig": {}},
        "/jobmanager/config": [
            {"key": "execution.restart-strategy", "value": "fixed-delay"},
            {"key": "execution.restart-strategy.fixed-delay.attempts", "value": "3"},
        ],
        "/jobs/jid-1/checkpoints/config": {
            "interval": 300000, "timeout": 600000,
            "tolerable_failed_checkpoints": 0,
            "externalization": {"enabled": False, "delete_on_cancellation": True},
        },
        "/jobs/jid-1/checkpoints": {
            "counts": {"completed": 9, "failed": 0, "total": 9},
            "history": [
                {"status": "COMPLETED", "end_to_end_duration": 60000, "end_time": 1700000600000},
                {"status": "COMPLETED", "end_to_end_duration": 90000},
            ],
        },
        "/jobs/jid-1/exceptions": {"rootException": ""},
        "/config": {"features": {"web-submit": True, "web-cancel": True}},
        "/taskmanagers": [
            {"id": "10.178.8.132:41651-80cbbf"},
            {"id": "10.178.8.133:39777-91aef"},
        ],
    }


def _metrics_payload(stale: bool) -> list:
    if stale:
        return [{"id": "numRestarts", "value": "99"}]  # FLINK-32173：首读是陈旧的
    return [
        {"id": "numRestarts", "value": "0"},
        {"id": "0.currentFetchEventTimeLag", "value": "1000"},
        {"id": "1.currentFetchEventTimeLag", "value": "5000"},
        {"id": "0.isSnapshotting", "value": "0"},
        {"id": "1.isSnapshotting", "value": "0"},
        {"id": "0.numRecordsInErrors", "value": "0"},
        {"id": "1.numRecordsInErrors", "value": "0"},
        {"id": "0.numRecordsInPerSecond", "value": "120"},
        {"id": "1.numRecordsInPerSecond", "value": "120"},
        {"id": "0.numRecordsOutPerSecond", "value": "118"},
        {"id": "1.numRecordsOutPerSecond", "value": "117"},
        {"id": "v-src.0.backPressuredTimeMsPerSecond", "value": "10"},
        {"id": "Status.JVM.GarbageCollector.G1_Old_Generation.Count", "value": "3"},
        {"id": "Status.JVM.GarbageCollector.All.TimeMsPerSecond", "value": "12"},
    ]


def _run(routes=None, *, metrics_stale_first=True, client=None, **kwargs):
    routes = routes if routes is not None else _ok_routes()
    if client is None:
        client = FakeClient(routes, metrics_phases=[
            _metrics_payload(metrics_stale_first), _metrics_payload(False),
        ])
    clients = {REST_A: client, REST_B: client}
    sleeps: list[float] = []

    def fake_quorum(endpoints):
        from iims_server.collector.zk_collector import ZkQuorumResult, ZkNodeResult

        return ZkQuorumResult(
            nodes=[ZkNodeResult(endpoint=e, reachable=True, mode="leader") for e in endpoints],
            numeric={"zk_quorum_lost": 0.0, "zk_node_down": 0.0},
            summary="1 leader + 0 follower（1/1 可达）", messages=[],
        )

    raw = fc.check_link(
        FakeLink(),
        _client_factory=_client_factory(clients),
        _sleep=sleeps.append,
        _quorum=fake_quorum,
        **kwargs,
    )
    return raw, client, sleeps


# ---- 基线 --------------------------------------------------------------------


def test_healthy_link_collects_core_metrics():
    raw, _, sleeps = _run()
    assert raw.numeric["job_running"] == 1.0
    assert raw.numeric["lag_seconds"] == 5.0  # 多子任务取最大：1s 与 5s 取 5s
    assert raw.numeric["restarts_total"] == 0.0  # 预热后的二读，不是陈旧的 99
    assert raw.numeric["restart_policy_fixed_delay"] == 1.0
    assert raw.numeric["restart_attempts"] == 3.0
    assert raw.numeric["checkpoint_tolerable_failed"] == 0.0
    assert raw.numeric["checkpoint_failed_recent"] == 0.0
    assert raw.numeric["backpressure_ms_per_sec"] == 10.0
    assert raw.numeric["tm_id_set_hash"] > 0
    assert "消费延迟" in raw.metrics
    assert sleeps and sleeps[0] == fc.METRICS_WARMUP_WAIT_SECONDS  # 预热等待发生过


def test_externalized_checkpoints_disabled_flagged():
    raw, _, _ = _run()
    assert raw.numeric["externalized_checkpoints_disabled"] == 1.0  # #25 只提示
    assert raw.numeric["web_submit_enabled"] == 1.0  # #24 只提示


def test_slot_display_uses_used_total():
    raw, _, _ = _run()
    assert raw.metrics["slot（已用/总）"] == "2/12"
    assert raw.numeric["slots_total"] == 12.0


def test_schema_change_behavior_from_config():
    raw, _, _ = _run()
    # FakeLink.schema_change_behavior = "" → 不落事件键
    assert "schema_change_ignore" not in raw.numeric
    clients = {
        REST_A: FakeClient(_ok_routes(), metrics_phases=[_metrics_payload(False)]),
        REST_B: FakeClient(_ok_routes(), metrics_phases=[_metrics_payload(False)]),
    }
    raw3 = fc.check_link(
        FakeLink(schema_change_behavior="ignore"),
        _client_factory=_client_factory(clients), _sleep=lambda _s: None,
    )
    assert raw3.numeric["schema_change_ignore"] == 1.0


# ---- 集群可达性（#21） ---------------------------------------------------------


def test_single_jm_down_flags_ha_redundancy_lost():
    """两台里一台不通 → jm_unreachable_count=1（HA 冗余已失），数据照常取。"""
    clients = {
        REST_A: FakeClient(_ok_routes(), metrics_phases=[_metrics_payload(False)]),
        REST_B: FakeClient({}, ),  # 全部 404 → 不可达
    }
    raw = fc.check_link(
        FakeLink(), _client_factory=_client_factory(clients), _sleep=lambda _s: None,
    )
    assert raw.numeric["jm_unreachable_count"] == 1.0
    assert raw.numeric["job_running"] == 1.0  # 数据仍来自可达的那台
    assert any("HA 已失去冗余" in m for m in raw.messages)


def test_all_jm_down_is_cluster_unreachable():
    def fake_quorum(endpoints):
        from iims_server.collector.zk_collector import ZkQuorumResult

        return ZkQuorumResult(
            nodes=[], numeric={"zk_quorum_lost": 0.0, "zk_node_down": 0.0},
            summary="", messages=[],
        )

    clients = {REST_A: FakeClient({}), REST_B: FakeClient({})}
    raw = fc.check_link(
        FakeLink(zk_endpoints="10.178.8.125:2181"),
        _client_factory=_client_factory(clients), _sleep=lambda _s: None,
        _quorum=fake_quorum,
    )
    assert raw.numeric["cluster_unreachable"] == 1.0
    assert raw.numeric["zk_quorum_lost"] == 0.0  # ZK 结果仍随收束并入


def test_auth_error_mentions_proxy_credentials():
    class AuthFailClient(FakeClient):
        def get(self, path, **params):
            raise FlinkUnreachableError(
                f"{REST_A} 返回 401：集群不可达或需代理凭据（Flink REST 自身不认证）"
            )

    clients = {REST_A: AuthFailClient({}), REST_B: AuthFailClient({})}
    raw = fc.check_link(
        FakeLink(), _client_factory=_client_factory(clients), _sleep=lambda _s: None,
    )
    assert raw.numeric["cluster_unreachable"] == 1.0
    assert any("集群不可达" in m for m in raw.messages)


# ---- 作业定位 -----------------------------------------------------------------


def test_missing_job_is_fail_shaped():
    routes = _ok_routes()
    routes["/jobs/overview"] = {"jobs": []}
    raw, _, _ = _run(routes)
    assert raw.numeric["job_running"] == 0.0
    assert raw.metrics["作业状态"] == "未找到"
    assert any("找不到名为" in m for m in raw.messages)


def test_duplicate_job_names_pick_latest():
    routes = _ok_routes()
    routes["/jobs/overview"] = {"jobs": [
        {"jid": "old", "name": "mysql-orders", "state": "FINISHED",
         "start-time": 1600000000000, "tasks": {"running": 0, "total": 4}},
        {"jid": "new", "name": "mysql-orders", "state": "RUNNING",
         "start-time": 1700000000000, "tasks": {"running": 4, "total": 4}},
    ]}
    raw, client, _ = _run(routes)
    assert raw.numeric["job_running"] == 1.0
    assert any("同名作业" in m for m in raw.messages)
    # 详情请求命中的是最新 jid
    assert any("/jobs/new" in path for path, _ in client.calls)


# ---- 算子匹配 / 指标缺失语义 ----------------------------------------------------


def test_operator_name_miss_degrades_without_red():
    """算子名匹配不到 → 记 messages 不判红，且绝不给 lag 填 0。"""
    routes = _ok_routes()
    routes["/jobs/jid-1"] = {"jid": "jid-1", "state": "RUNNING", "vertices": [
        {"id": "v-x", "name": "custom-ops", "parallelism": 2},
    ]}
    raw, _, _ = _run(routes)
    assert "lag_seconds" not in raw.numeric  # 拿不到就不输出 key
    assert any("未找到 source 算子" in m for m in raw.messages)


def test_missing_metric_keys_are_not_zero():
    """正式读返回空数组 → 该项不可得（缺 key），绝不按 0 判绿。"""
    client = FakeClient(_ok_routes(), metrics_phases=[[], []])
    raw, _, _ = _run(client=client)
    assert "restarts_total" not in raw.numeric
    assert "lag_seconds" not in raw.numeric
    assert any("不可得" in m for m in raw.messages)


def test_snapshot_stage_flagged_with_progress():
    routes = _ok_routes()
    # 直接在二读 payload 里打开 isSnapshotting
    payload = _metrics_payload(False)
    for entry in payload:
        if "isSnapshotting" in entry["id"]:
            entry["value"] = "1"
    payload += [
        {"id": "0.numSnapshotSplitsFinished", "value": "6"},
        {"id": "0.numSnapshotSplitsRemaining", "value": "2"},
    ]
    client = FakeClient(routes, metrics_phases=[_metrics_payload(False), payload])
    raw, _, _ = _run(client=client)
    assert "snapshot" in raw.flags
    assert raw.numeric["snapshot_progress"] == pytest.approx(0.75)
    assert "全量进度" in raw.metrics


# ---- binlog 两态余量（§5.2 / #10） ---------------------------------------------


def _sql_runner(retention_seconds=86400 * 7, log_bin="ON"):
    def sql(statement: str) -> list[dict]:
        if "VERSION()" in statement:
            return [{"v": "8.0.36"}]
        if "'log_bin'" in statement:
            return [{"Variable_name": "log_bin", "Value": log_bin}]
        if "binlog_expire_logs_seconds" in statement:
            return [{"Variable_name": "binlog_expire_logs_seconds",
                     "Value": str(retention_seconds)}]
        if "SHOW MASTER STATUS" in statement or "SHOW BINARY LOG STATUS" in statement:
            return [{"File": "binlog.000123", "Position": "456"}]
        return []

    return sql


def test_binlog_margin_running_uses_lag():
    """RUNNING：余量 = 保留窗口 − 消费延迟。"""
    raw, _, _ = _run(_sql=_sql_runner())
    # 保留 7 天，lag 5 s → ≈ 6.99994 天
    assert raw.numeric["binlog_days_left"] == pytest.approx(7 - 5 / 86400, abs=1e-3)
    assert "log_bin_off" not in raw.numeric


def test_binlog_margin_stopped_uses_last_checkpoint():
    """非 RUNNING（停止态）：余量 = 保留窗口 − 距最近 completed checkpoint 的时长。"""
    routes = _ok_routes()
    routes["/jobs/overview"]["jobs"][0]["state"] = "FINISHED"
    stopped_at_ms = 1700000600000  # 最新 completed 的 end_time
    raw, _, _ = _run(routes, _sql=_sql_runner(), _now=lambda: stopped_at_ms / 1000.0)
    # 停了 0 秒（now 恰好 = checkpoint 时刻）→ 余量 ≈ 7 天
    assert raw.numeric["binlog_days_left"] == pytest.approx(7.0, abs=0.01)


def test_log_bin_off_flagged():
    raw, _, _ = _run(_sql=_sql_runner(log_bin="OFF"))
    assert raw.numeric["log_bin_off"] == 1.0


def test_unlinked_source_db_is_announced():
    """未关联源库 → 明说「位点不可校验」，不许这一项悄悄消失（计划 §11.2）。"""
    link_no_db = FakeLink(db_instance_id="")
    clients = {REST_A: FakeClient(_ok_routes(), metrics_phases=[_metrics_payload(False)]),
               REST_B: FakeClient(_ok_routes(), metrics_phases=[_metrics_payload(False)])}
    raw = fc.check_link(
        link_no_db, _client_factory=_client_factory(clients),
        _sleep=lambda _s: None, _sql=None,
    )
    assert any("未关联源库" in m for m in raw.messages)
    assert "binlog_days_left" not in raw.numeric


def test_binlog_query_failure_does_not_flag_log_bin_off():
    """源库查询失败 ≠ log_bin=OFF：误判会把健康链路送进 fail。"""

    def broken_sql(_statement: str):
        raise RuntimeError("connection refused")

    raw, _, _ = _run(_sql=broken_sql)
    assert "log_bin_off" not in raw.numeric
    assert any("查询失败" in m for m in raw.messages)


# ---- 根异常 / TM 基线 -----------------------------------------------------------


def test_binlog_purged_from_root_exception():
    routes = _ok_routes()
    routes["/jobs/jid-1/exceptions"] = {
        "rootException": "The connector is trying to read binlog 'binlog.000001' "
                         "but this is no longer available on the server.",
    }
    raw, _, _ = _run(routes)
    assert raw.numeric["binlog_purged"] == 1.0


def test_tm_and_slot_below_baseline():
    routes = _ok_routes()
    routes["/overview"] = {"taskmanagers": 1, "slots-total": 6, "slots-available": 6}
    raw, _, _ = _run(routes)
    assert raw.numeric["tm_below_baseline"] == 1.0
    assert raw.numeric["slot_below_baseline"] == 1.0


def test_tasks_missing_flag_when_partial():
    routes = _ok_routes()
    routes["/jobs/overview"]["jobs"][0]["tasks"] = {"running": 3, "total": 4}
    raw, _, _ = _run(routes)
    assert raw.numeric["tasks_missing"] == 1.0


def test_stable_hash_is_deterministic_across_order():
    assert fc._stable_hash(["a", "b"]) == fc._stable_hash(["b", "a"])
    assert fc._stable_hash(["a", "b"]) != fc._stable_hash(["a", "c"])
