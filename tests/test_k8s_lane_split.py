# tests/test_k8s_lane_split.py
"""K8s 车道边界钉住：定时车道与巡检轮次车道的严格分离（照 test_rocketmq_collect 形态）。

车道 a（k8s_collect 模块 docstring / 0024 迁移注释）：

- **定时车道**（``run_id=None``）：只写裸指标（``k8s_metrics``，含 ``lane_*`` 健康位），
  **绝不**写 ``k8s_check``、**绝不**判级、**绝不**发通知。
- **巡检轮次车道**（``run_id`` 给了）：判级 + 写 ``k8s_check``（只落 hits + 口径指纹，
  结论现算）；``verdict='fail'`` 计入整轮结论。
- **采集前失败契约**（凭据缺失 / 编排异常，一个请求都没发出去）：只落 ``lane_a_ok=0``
  + ``lane_a_error``（业务 key 绝不写 0）；轮次车道据此合成带标志的 raw 并必出结论
  （K1 两形态：凭据失效 ≠ 集群宕机）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from unittest.mock import patch

import pytest

from iims_server import k8s_collect
from iims_server.dao import k8s_clusters as k8s_dao
from iims_server.dao.scope import for_projects
from iims_server.k8s_collect import K8S_COLLECT_LOCK
from iims_server.k8s_verdict import K8sCheck, K8sRaw, K8sScopeConfig, fail_keys_fingerprint


# ---------------------------------------------------------------------------
# 假集群与假 DAO
# ---------------------------------------------------------------------------

def _make_cluster(cluster_id: str = "k1", name: str = "测试集群") -> k8s_dao.K8sCluster:
    """构造一个假集群配置（只读模型，不碰数据库）。"""
    return k8s_dao.K8sCluster(
        id=cluster_id, name=name,
        base_url="https://ks.example:30880",
        auth_mode="static_token",
        monitoring_namespace="kubesphere-monitoring-system",
        prometheus_service="prometheus-k8s",
        prometheus_port=9090,
        deadline_seconds=60.0,
        expected_master_count=3,
        expected_worker_count=2,
        event_window_seconds=86400.0,
        fail_keys_json="[]",
        in_scope_json='["ns-a"]',
        token_file_path="",
        enabled=True,
        created_at="2026-11-11T00:00:00+08:00",
        updated_at="2026-11-11T00:00:00+08:00",
    )


def _fake_snapshot(client, *, cluster_id="", entry_ids=(), caps=None,
                   deadline_seconds=None, clock=None, **kw) -> K8sRaw:
    """假快照：节点/容器组计数齐、无 gaps、无 flags（采集"真的跑过"形态）。"""
    return K8sRaw(cluster_id=cluster_id, flags=frozenset(), gaps={}, elapsed_ms=80.0)


def _fake_prom(client, **kw):
    return ({}, "")


def _patch_probes():
    """打桩 `collect_cluster` 前置的三个探针（版本 / 认证存活 / API 组能力）。

    用例注入的是 `snapshotter` 与 `prom_round` 两个测试点，**探针不在注入面上**：真跑会
    朝 `ks.example` 发 DNS（违反 §2 第 2 条"测试绝不连真实网络"），并且必然连不上 →
    raw 带 `cluster_unreachable` 标志 → 定时车道落成 `lane_a_ok=0`，即"采集成功"的
    用例其实在演一次假故障。
    """
    return (
        patch.object(k8s_collect.snapshot_mod, "probe_version",
                     return_value={"gitVersion": "v1.25.16"}),
        patch.object(k8s_collect.snapshot_mod, "probe_capabilities", return_value={}),
        patch.object(k8s_collect.K8sClient, "get", return_value=None),
    )


def _patch_dao(inserted_metrics: list, inserted_checks: list, cluster):
    """统一打桩 k8s_dao 的六个函数（照 flink/rocketmq lane 测试的 patch 形态）。"""
    def mock_insert_metrics(scope, conn, project_id, cluster_id, numeric, *, now=None):
        inserted_metrics.append({"cluster_id": cluster_id, "numeric": numeric})
        return 1

    def mock_insert_check(scope, conn, project_id, cluster_id, *, run_id, check,
                          fail_keys=None, now=None):
        inserted_checks.append({
            "cluster_id": cluster_id, "run_id": run_id, "check": check,
            "fail_keys": fail_keys,
        })
        return 1

    def mock_list_clusters(scope, conn, project_id, *, only_enabled=False):
        return [cluster] if (not only_enabled or cluster.enabled) else []

    def mock_latest_check_row(scope, conn, project_id, cluster_id):
        return None

    def mock_fail_keys_for(scope, conn, project_id, cluster_obj):
        return k8s_dao.K8S_FAIL_KEYS

    def mock_scope_config_for(scope, conn, project_id, cluster_obj):
        return K8sScopeConfig(in_scope=frozenset({"ns-a"}))

    return (
        patch.object(k8s_dao, "insert_metrics", side_effect=mock_insert_metrics),
        patch.object(k8s_dao, "insert_check", side_effect=mock_insert_check),
        patch.object(k8s_dao, "list_clusters", side_effect=mock_list_clusters),
        patch.object(k8s_dao, "latest_check_row", side_effect=mock_latest_check_row),
        patch.object(k8s_dao, "fail_keys_for", side_effect=mock_fail_keys_for),
        patch.object(k8s_dao, "scope_config_for", side_effect=mock_scope_config_for),
    )


def _patch_provider():
    """打桩凭据装配：直接给一个假 provider（凭据解密链路在 web/dao 层另有测试）。"""
    return patch.object(
        k8s_collect, "_cluster_provider",
        side_effect=lambda scope, conn, project_id, cluster, master_key: object(),
    )


# ---------------------------------------------------------------------------
# 定时车道（run_id=None）
# ---------------------------------------------------------------------------

class TestScheduledLane:
    """定时车道：只写裸指标，不判级，不写 k8s_check。"""

    def test_scheduled_lane_writes_metrics_only(self, tmp_path):
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_metrics: list = []
        inserted_checks: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster) + (_patch_provider(),) \
            + _patch_probes()
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patches[6], patches[7], patches[8], patches[9]:
            outcomes = k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,  # 定时车道
                collector=_fake_snapshot, prom_round=_fake_prom,
            )

        # 定时车道只写裸指标；lane 健康位 = 成功语义；业务键来自 numeric_metrics
        assert len(inserted_metrics) == 1
        assert inserted_metrics[0]["numeric"]["lane_a_ok"] == 1.0
        assert inserted_metrics[0]["numeric"]["lane_a_error"] == 0.0
        assert inserted_metrics[0]["numeric"]["k8s:nodes:total"] == 0.0
        assert "collected_ts" in inserted_metrics[0]["numeric"]
        # 定时车道绝不写 k8s_check
        assert len(inserted_checks) == 0
        # outcome 不带判级结果之外的落库痕迹（定时车道没有 check 语义占用，此处 raw 有）
        assert len(outcomes) == 1

    def test_scheduled_lane_missing_credentials_writes_lane_flags_only(self, tmp_path):
        """凭据缺失：只落 lane_a_ok=0 + lane_a_error=2（业务 key 绝不写 0）。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_metrics: list = []
        inserted_checks: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster)
        from iims_server.collector.k8s_auth import K8sCredentialUnavailable

        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patch.object(
                 k8s_collect, "_cluster_provider",
                 side_effect=lambda *a, **kw: (_ for _ in ()).throw(
                     K8sCredentialUnavailable("K8s token 未配置")),
             ):
            outcomes = k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,
                collector=_fake_snapshot, prom_round=_fake_prom,
            )

        assert len(outcomes) == 1
        assert outcomes[0].ok is False
        assert "未配置" in outcomes[0].error
        # 只有两个 lane 键，没有任何业务 key
        assert inserted_metrics[0]["numeric"] == {"lane_a_ok": 0.0, "lane_a_error": 2.0}
        assert inserted_checks == []

    def test_scheduled_lane_never_writes_check(self, tmp_path):
        """定时车道在**任何** outcome 下都不写 k8s_check（车道 a 硬边界）。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_checks: list = []
        inserted_metrics: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster) + (_patch_provider(),)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,
                collector=_fake_snapshot, prom_round=_fake_prom,
            )
            k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=None, blocking=False,  # 抢不到锁的形态单独测，这里锁是空的
                collector=_fake_snapshot, prom_round=_fake_prom,
            )
        assert inserted_checks == []


# ---------------------------------------------------------------------------
# 巡检轮次车道（run_id 给了）
# ---------------------------------------------------------------------------

class TestInspectionLane:
    """巡检轮次车道：判级 + 写 k8s_check（只落 hits + 口径指纹）。"""

    def test_inspection_lane_writes_check_with_fingerprint(self, tmp_path):
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_checks: list = []
        inserted_metrics: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster) + (_patch_provider(),)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], patches[6]:
            outcomes = k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=42,  # 巡检轮次
                collector=_fake_snapshot, prom_round=_fake_prom,
            )

        # 轮次车道写 k8s_check；fail_keys 原样传入（dao 落库前算指纹）
        assert len(inserted_checks) == 1
        assert inserted_checks[0]["run_id"] == 42
        assert isinstance(inserted_checks[0]["check"], K8sCheck)
        assert inserted_checks[0]["fail_keys"] == k8s_dao.K8S_FAIL_KEYS
        # 轮次车道**不写** k8s_metrics（lane b 独有；裸指标进时序走 executor）
        assert inserted_metrics == []
        # outcome 带 check 与 raw
        assert outcomes[0].check is not None
        assert outcomes[0].raw is not None

    def test_credential_missing_run_lane_synthesizes_fail_check(self, tmp_path):
        """凭据缺失的轮次车道：合成 credential_invalid raw 并必出 fail 结论。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_checks: list = []
        inserted_metrics: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster)
        from iims_server.collector.k8s_auth import K8sCredentialUnavailable

        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
             patch.object(
                 k8s_collect, "_cluster_provider",
                 side_effect=lambda *a, **kw: (_ for _ in ()).throw(
                     K8sCredentialUnavailable("K8s token 未配置")),
             ):
            outcomes = k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=7,
                collector=_fake_snapshot, prom_round=_fake_prom,
            )

        assert len(outcomes) == 1
        assert outcomes[0].ok is False
        # K1 两形态：凭据失效 ≠ 集群宕机，标志键必须分开
        assert outcomes[0].check.verdict == "fail"
        assert [h["key"] for h in outcomes[0].check.hits] == ["credential_invalid"]
        assert len(inserted_checks) == 1
        assert inserted_checks[0]["check"].verdict == "fail"

    def test_prior_check_feeds_next_round(self, tmp_path):
        """prior（跨轮状态链）取自最后一轮 check，传进 collect_cluster。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_checks: list = []
        inserted_metrics: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster) + (_patch_provider(),)
        prior = K8sCheck(verdict="ok", severity="warning",
                         state={"streak:entry_service_draining": 2.0})
        seen_priors: list = []

        def mock_latest_check_row(scope, conn, project_id, cluster_id):
            from iims_server.dao.k8s_clusters import CheckRow
            return CheckRow(check=prior, fingerprint="fp", collected_at="t",
                            cluster_id=cluster.id, run_id=1)

        # 覆盖 _patch_dao 里的 latest_check_row（位置 3）
        with patches[0], patches[1], patches[2], \
             patch.object(k8s_dao, "latest_check_row", side_effect=mock_latest_check_row), \
             patches[4], patches[5], patches[6], \
             patch.object(
                 k8s_collect, "collect_cluster",
                 side_effect=lambda spec, **kw: seen_priors.append(kw.get("prior"))
                 or k8s_collect.K8sCollectOutcome(
                     cluster_id=spec.cluster_id, cluster_name=spec.name, ok=True,
                     raw=K8sRaw(cluster_id=spec.cluster_id, flags=frozenset()),
                     check=K8sCheck(verdict="ok", severity="ok"),
                 ),
             ):
            k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=43,
                collector=_fake_snapshot, prom_round=_fake_prom,
            )
        assert seen_priors == [prior]


# ---------------------------------------------------------------------------
# 锁行为
# ---------------------------------------------------------------------------

class TestLockBehavior:
    """K8S_COLLECT_LOCK 非阻塞行为（与 FLINK/ROCKETMQ 同款语义）。"""

    def test_non_blocking_skips_when_lock_held(self, tmp_path):
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        K8S_COLLECT_LOCK.acquire()
        try:
            outcomes = k8s_collect.dispatch(
                scope, conn, "test-project",
                run_id=None, blocking=False,
            )
            assert outcomes == []
        finally:
            K8S_COLLECT_LOCK.release()

    def test_run_lane_blocking_waits_for_lock(self, tmp_path):
        """轮次路径阻塞获取：锁被占住时会等到释放再跑（用户点了按钮等一下）。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        cluster = _make_cluster()
        inserted_metrics: list = []
        inserted_checks: list = []
        patches = _patch_dao(inserted_metrics, inserted_checks, cluster) + (_patch_provider(),)

        # ⚠️ 持锁线程必须**显式 release**：`threading.Lock` 不像 RLock 也不随线程退出
        # 自动释放。早先这里 `acquire()` 完就让线程结束，后果是 runner 永远阻塞在
        # `dispatch(blocking=True)` 的抢锁上，而它是**非守护线程** → pytest 进程卡在
        # 解释器退出处等它 join，整条 `pytest -q` 跑不完（且锁从此永久占住，同进程
        # 后续任何 K8s 采集都跟着挂）。等待/释放用两个 Event 显式握手（照
        # `test_flink_lane_split.py::test_blocking_waits_for_lock` 的形态）。
        lock_held = threading.Event()
        lock_released = threading.Event()

        def hold_lock():
            K8S_COLLECT_LOCK.acquire()
            lock_held.set()
            lock_released.wait(timeout=5)
            K8S_COLLECT_LOCK.release()

        thread = threading.Thread(target=hold_lock)
        thread.start()
        assert lock_held.wait(timeout=2), "持锁线程没拿到锁"
        results: list = []

        def fake_collect(spec, **kw):
            """假编排：锁语义才是本用例的主角，不在此处再走一遍采集链（也绝不发真请求）。"""
            return k8s_collect.K8sCollectOutcome(
                cluster_id=spec.cluster_id, cluster_name=spec.name, ok=True,
                raw=K8sRaw(cluster_id=spec.cluster_id, flags=frozenset()),
                check=K8sCheck(verdict="ok", severity="ok"),
            )

        def run_dispatch():
            with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5], \
                 patches[6], patch.object(
                     k8s_collect, "collect_cluster", side_effect=fake_collect):
                results.append(k8s_collect.dispatch(
                    scope, conn, "test-project", run_id=1,
                    collector=_fake_snapshot, prom_round=_fake_prom,
                ))

        runner = threading.Thread(target=run_dispatch)
        runner.start()
        try:
            time.sleep(0.3)
            assert results == [], "锁还占着就已经跑完采集（阻塞语义破防）"
        finally:
            lock_released.set()
            runner.join(timeout=10)
            thread.join(timeout=5)
        assert not runner.is_alive() and not thread.is_alive(), "线程没退干净"
        assert len(results) == 1
        assert len(results[0]) == 1
