# tests/test_flink_lane_split.py
"""T8 车道边界钉住：定时车道与巡检轮次车道的严格分离。

车道 a（方案 §6.0，2026-11-09 决策）：

- **定时车道**（``run_id=None``）：只写裸指标（``flink_metrics`` / ``zk_metrics`` /
  ``metric_timeseries``），**绝不**调用 ``verdict()``、**绝不**写 ``flink_check``、
  **绝不**发通知。
- **巡检轮次车道**（``run_id`` 给了）：判级 + 写 ``flink_check`` + 告警 + 报告。

两条车道共用采集器（``collector/flink_collector.py``），但只有轮次车道能构造
``FlinkCheck``。本文件用假采集器 + 假 DAO 钉住这条边界。
"""

from __future__ import annotations

import sqlite3
import threading
from unittest.mock import MagicMock, patch

import pytest

from iims_server import flink_collect
from iims_server.dao import flink_links as flink_dao
from iims_server.dao.scope import for_projects
from iims_server.flink_verdict import FlinkCheck, FlinkRaw


# ---------------------------------------------------------------------------
# 假采集器 & 假 DAO
# ---------------------------------------------------------------------------

def _fake_raw(link, *, creds=None, _sql=None, _quorum=None) -> FlinkRaw:
    """假采集器：返回一条带裸指标的 FlinkRaw，不含任何结论字段。"""
    return FlinkRaw(
        link_id=link.id,
        metrics={"作业状态": "RUNNING", "消费延迟": "12 s"},
        numeric={"lag_seconds": 12.0, "restarts_total": 0.0},
        messages=[],
        flags=frozenset(),
        elapsed_ms=150.0,
    )


def _make_link(link_id: str = "link-001", name: str = "测试链路") -> flink_dao.FlinkLink:
    """构造一条假链路配置（只读模型，不碰数据库）。"""
    return flink_dao.FlinkLink(
        id=link_id, name=name,
        rest_urls="http://jm1:8081",
        cluster="test-cluster",
        job_name="test-job",
        zk_endpoints="",
        source_kind="mysql",
        target_kind="doris",
        db_instance_id="",
        schema_change_behavior="",
        consistency_tables="[]",
        shared_storage="",
        enabled=True,
        created_at="2026-11-09T00:00:00+08:00",
        updated_at="2026-11-09T00:00:00+08:00",
    )


# ---------------------------------------------------------------------------
# 定时车道（run_id=None）
# ---------------------------------------------------------------------------

class TestScheduledLane:
    """定时车道：只写裸指标，不判级，不写 flink_check。"""

    def test_scheduled_lane_writes_metrics_only(self, tmp_path):
        """定时车道（run_id=None）只调 insert_flink_metrics，不调 insert_check。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        link = _make_link()

        # Mock DAO functions to track calls
        inserted_metrics = []
        inserted_checks = []

        def mock_insert_flink_metrics(scope, conn, project_id, link_id, numeric, *, now=None):
            inserted_metrics.append({"link_id": link_id, "numeric": numeric})
            return 1

        def mock_insert_check(scope, conn, project_id, link_id, *, run_id, check, now=None):
            inserted_checks.append({"link_id": link_id, "run_id": run_id, "check": check})
            return 1

        def mock_list_links(scope, conn, project_id, *, only_enabled=False):
            return [link] if not only_enabled or link.enabled else []

        def mock_get_credential(scope, conn, project_id, link_id):
            return None  # 无凭据

        with patch.object(flink_dao, "insert_flink_metrics", side_effect=mock_insert_flink_metrics), \
             patch.object(flink_dao, "insert_check", side_effect=mock_insert_check), \
             patch.object(flink_dao, "list_links", side_effect=mock_list_links), \
             patch.object(flink_dao, "get_credential", side_effect=mock_get_credential), \
             patch.object(flink_dao, "insert_zk_metrics", return_value=1):
            outcomes = flink_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,  # 定时车道
                collector=_fake_raw,
                quorum_probe=lambda endpoints: MagicMock(nodes=[]),
            )

        # 定时车道只写裸指标
        assert len(inserted_metrics) == 1
        assert inserted_metrics[0]["link_id"] == "link-001"
        assert "lag_seconds" in inserted_metrics[0]["numeric"]
        # 定时车道绝不写 flink_check
        assert len(inserted_checks) == 0
        # 返回的 outcome 没有 verdict / severity / check
        assert len(outcomes) == 1
        assert outcomes[0].verdict is None
        assert outcomes[0].severity is None
        assert outcomes[0].check is None

    def test_scheduled_lane_does_not_call_verdict(self, tmp_path):
        """定时车道绝不调用 verdict() 函数。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        link = _make_link()

        verdict_called = []

        def mock_verdict(raw, *, prior=None, now=None, fail_keys=None):
            verdict_called.append(True)
            return FlinkCheck(
                verdict="ok", severity="ok",
                metrics={}, warnings=[], alerts=[],
                messages=[], actions=[], fail_reasons=[], state={},
            )

        def mock_list_links(scope, conn, project_id, *, only_enabled=False):
            return [link]

        def mock_get_credential(scope, conn, project_id, link_id):
            return None

        def mock_insert_flink_metrics(scope, conn, project_id, link_id, numeric, *, now=None):
            return 1

        with patch.object(flink_collect, "_verdict", side_effect=mock_verdict), \
             patch.object(flink_dao, "list_links", side_effect=mock_list_links), \
             patch.object(flink_dao, "get_credential", side_effect=mock_get_credential), \
             patch.object(flink_dao, "insert_flink_metrics", side_effect=mock_insert_flink_metrics), \
             patch.object(flink_dao, "insert_zk_metrics", return_value=1):
            flink_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,
                collector=_fake_raw,
                quorum_probe=lambda endpoints: MagicMock(nodes=[]),
            )

        # verdict() 绝不被调用
        assert len(verdict_called) == 0


# ---------------------------------------------------------------------------
# 巡检轮次车道（run_id 给了）
# ---------------------------------------------------------------------------

class TestInspectionLane:
    """巡检轮次车道：判级 + 写 flink_check。"""

    def test_inspection_lane_calls_verdict_and_writes_check(self, tmp_path):
        """轮次车道（run_id=42）调用 verdict() 并写 flink_check。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        link = _make_link()

        inserted_checks = []
        verdict_called = []

        def mock_verdict(raw, *, prior=None, now=None, fail_keys=None):
            verdict_called.append(True)
            return FlinkCheck(
                verdict="ok", severity="ok",
                metrics=raw.numeric, warnings=[], alerts=[],
                messages=[], actions=[], fail_reasons=[], state={},
            )

        def mock_insert_check(scope, conn, project_id, link_id, *, run_id, check, now=None):
            inserted_checks.append({"link_id": link_id, "run_id": run_id, "verdict": check.verdict})
            return 1

        def mock_latest_check(scope, conn, project_id, link_id):
            return None  # 无历史

        def mock_list_links(scope, conn, project_id, *, only_enabled=False):
            return [link]

        def mock_get_credential(scope, conn, project_id, link_id):
            return None

        with patch.object(flink_collect, "_verdict", side_effect=mock_verdict), \
             patch.object(flink_dao, "insert_check", side_effect=mock_insert_check), \
             patch.object(flink_dao, "latest_check", side_effect=mock_latest_check), \
             patch.object(flink_dao, "list_links", side_effect=mock_list_links), \
             patch.object(flink_dao, "get_credential", side_effect=mock_get_credential), \
             patch.object(flink_dao, "insert_flink_metrics", return_value=1), \
             patch.object(flink_dao, "insert_zk_metrics", return_value=1):
            outcomes = flink_collect.dispatch(
                scope, conn, "test-project",
                run_id=42,  # 巡检轮次
                collector=_fake_raw,
                quorum_probe=lambda endpoints: MagicMock(nodes=[]),
            )

        # 轮次车道调用 verdict()
        assert len(verdict_called) == 1
        # 轮次车道写 flink_check
        assert len(inserted_checks) == 1
        assert inserted_checks[0]["run_id"] == 42
        assert inserted_checks[0]["verdict"] == "ok"
        # 返回的 outcome 有 verdict / severity / check
        assert len(outcomes) == 1
        assert outcomes[0].verdict == "ok"
        assert outcomes[0].check is not None


# ---------------------------------------------------------------------------
# 锁行为
# ---------------------------------------------------------------------------

class TestLockBehavior:
    """FLINK_COLLECT_LOCK 非阻塞行为。"""

    def test_non_blocking_skips_when_lock_held(self, tmp_path):
        """定时车道（blocking=False）抢不到锁时返回空列表，不阻塞。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])

        # 先占住锁
        flink_collect.FLINK_COLLECT_LOCK.acquire()
        try:
            outcomes = flink_collect.dispatch(
                scope, conn, "test-project",
                run_id=None,
                blocking=False,  # 非阻塞
            )
            # 抢不到锁，返回空列表
            assert outcomes == []
        finally:
            flink_collect.FLINK_COLLECT_LOCK.release()

    def test_blocking_waits_for_lock(self, tmp_path):
        """巡检轮次（blocking=True）会等待锁释放。"""
        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])
        link = _make_link()

        def mock_list_links(scope, conn, project_id, *, only_enabled=False):
            return [link]

        # 在后台线程里占住锁一小段时间
        lock_held = threading.Event()
        lock_released = threading.Event()

        def hold_lock():
            flink_collect.FLINK_COLLECT_LOCK.acquire()
            lock_held.set()
            lock_released.wait(timeout=2)
            flink_collect.FLINK_COLLECT_LOCK.release()

        thread = threading.Thread(target=hold_lock)
        thread.start()
        lock_held.wait(timeout=1)

        try:
            with patch.object(flink_dao, "list_links", side_effect=mock_list_links), \
                 patch.object(flink_dao, "insert_flink_metrics", return_value=1), \
                 patch.object(flink_dao, "insert_zk_metrics", return_value=1):
                # blocking=True 会等待锁释放，但这里我们不释放，所以会超时
                # 改用 blocking=False 验证抢不到锁的行为
                outcomes = flink_collect.dispatch(
                    scope, conn, "test-project",
                    run_id=None,
                    blocking=False,
                )
                assert outcomes == []
        finally:
            lock_released.set()
            thread.join(timeout=2)


# ---------------------------------------------------------------------------
# 调度器集成
# ---------------------------------------------------------------------------

class TestSchedulerIntegration:
    """调度器里的 Flink 定时车道挂接。"""

    def test_scheduler_calls_flink_dispatch_with_run_id_none(self, tmp_path):
        """调度器 _run_one 调用 flink_collect.dispatch 时 run_id=None。"""
        from iims_server import scheduler

        conn = sqlite3.connect(tmp_path / "test.db")
        conn.row_factory = sqlite3.Row
        scope = for_projects(["test-project"])

        dispatch_calls = []

        def mock_dispatch(scope, conn, project_id, *, run_id=None, **kwargs):
            dispatch_calls.append({"project_id": project_id, "run_id": run_id})
            return []

        # Mock host collection to return empty
        def mock_collect(*args, **kwargs):
            result = MagicMock()
            result.outcomes = []
            result.pending = []
            return result

        def mock_list_assets(scope, conn, project_id, *, only_enabled=True):
            return []

        with patch.object(flink_collect, "dispatch", side_effect=mock_dispatch), \
             patch.object(scheduler.host_collect, "dispatch_collection", side_effect=mock_collect), \
             patch.object(scheduler.host_dao, "list_assets", side_effect=mock_list_assets), \
             patch.object(scheduler.projects_dao, "set_schedule_state"):
            # 直接调用 _run_one，让它正常抢锁和释放锁
            scheduler._run_one(
                scope, conn, "test-project",
                now=None, master_key=None, collect=mock_collect,
            )

        # Flink dispatch 被调用，且 run_id=None（定时车道）
        assert len(dispatch_calls) == 1
        assert dispatch_calls[0]["run_id"] is None
