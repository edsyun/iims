"""db_engine 模块离线测试：并发、跳过 disabled、进度回调、协作式停止、异常隔离。

通过 monkeypatch db_checkers.check_db_instance 注入假检查器，完全离线。
"""

import inspect
import time

import iims_server.core.db_checkers as db_checkers
import iims_server.core.db_engine as db_engine
import iims_server.core.inspection_runner as inspection_runner
from iims_server.core.config import DB_DEFAULT_CONCURRENCY
from iims_server.core.db_models import DbCheck, DbInstance


def _instance(name: str, enabled: bool = True) -> DbInstance:
    return DbInstance(name=name, kind="mysql", host="10.0.0.1", port=3306,
                      enabled=enabled)


def _ok_check(instance: DbInstance) -> DbCheck:
    return DbCheck(instance=instance, verdict="ok", elapsed_ms=12.0,
                   version="8.0.36", metrics={"连接数使用率": "10/100（10%）"})


def test_run_keeps_input_order_and_ok(monkeypatch):
    instances = [_instance(f"db{i}") for i in range(5)]
    seen = []

    def fake_check(inst):
        seen.append(inst.name)
        return _ok_check(inst)

    monkeypatch.setattr(db_checkers, "check_db_instance", fake_check)
    report = db_engine.run_db_inspection(instances, concurrency=4)
    assert report.total() == 5
    assert report.ok_count() == 5
    assert report.fail_count() == 0
    assert report.stopped is False
    assert report.finished_at is not None
    assert [c.instance.name for c in report.checks] == [i.name for i in instances]
    assert sorted(seen) == sorted(i.name for i in instances)


def test_run_skips_disabled(monkeypatch):
    instances = [_instance("a"), _instance("b", enabled=False), _instance("c")]
    seen = []

    def fake_check(inst):
        seen.append(inst.name)
        return _ok_check(inst)

    monkeypatch.setattr(db_checkers, "check_db_instance", fake_check)
    report = db_engine.run_db_inspection(instances, concurrency=2)
    assert report.total() == 2
    assert [c.instance.name for c in report.checks] == ["a", "c"]
    assert seen == ["a", "c"]


def test_run_progress_callback(monkeypatch):
    instances = [_instance(f"db{i}") for i in range(3)]
    monkeypatch.setattr(db_checkers, "check_db_instance", _ok_check)
    progress = []

    def on_progress(done, total, check):
        progress.append((done, total))

    report = db_engine.run_db_inspection(instances, concurrency=3,
                                         on_progress=on_progress)
    assert report.total() == 3
    assert progress == [(1, 3), (2, 3), (3, 3)]


def test_run_empty_returns_finished_empty_report(monkeypatch):
    report = db_engine.run_db_inspection([], concurrency=1)
    assert report.total() == 0
    assert report.checks == []
    assert report.stopped is False
    assert report.started_at is not None
    assert report.finished_at is not None


def test_run_all_disabled_returns_empty(monkeypatch):
    instances = [_instance("a", enabled=False), _instance("b", enabled=False)]
    monkeypatch.setattr(db_checkers, "check_db_instance", _ok_check)
    report = db_engine.run_db_inspection(instances, concurrency=2)
    assert report.total() == 0
    assert report.finished_at is not None


def test_run_guard_isolates_unexpected_exception(monkeypatch):
    """单个实例抛未预期异常时兜底为 fail，不影响其它实例。"""
    instances = [_instance("a"), _instance("boom"), _instance("c")]

    def fake_check(inst):
        if inst.name == "boom":
            raise RuntimeError("意外炸了")
        return _ok_check(inst)

    monkeypatch.setattr(db_checkers, "check_db_instance", fake_check)
    report = db_engine.run_db_inspection(instances, concurrency=3)
    assert report.total() == 3
    by_name = {c.instance.name: c for c in report.checks}
    assert by_name["a"].is_ok() and by_name["c"].is_ok()
    assert not by_name["boom"].is_ok()
    assert any("意外炸了" in m for m in by_name["boom"].messages)


def test_run_should_stop_sets_stopped(monkeypatch):
    instances = [_instance(f"db{i}") for i in range(8)]

    def slow_check(inst):
        time.sleep(0.05)
        return _ok_check(inst)

    monkeypatch.setattr(db_checkers, "check_db_instance", slow_check)
    done_seen = {"value": 0}

    def on_progress(done, total, check):
        done_seen["value"] = done

    def should_stop():
        return done_seen["value"] >= 1

    report = db_engine.run_db_inspection(instances, concurrency=2,
                                         should_stop=should_stop,
                                         on_progress=on_progress)
    assert report.stopped is True
    assert 0 < len(report.checks) < 8
    assert report.finished_at is not None


def test_run_stop_before_start_yields_no_checks(monkeypatch):
    """提交前即已请求停止：不提交任何任务，checks 为空且 stopped 为 True。"""
    instances = [_instance(f"db{i}") for i in range(3)]
    monkeypatch.setattr(db_checkers, "check_db_instance", _ok_check)
    report = db_engine.run_db_inspection(instances, concurrency=2,
                                         should_stop=lambda: True)
    assert report.stopped is True
    assert report.checks == []
    assert report.finished_at is not None


def test_run_does_not_batch_or_sleep(monkeypatch):
    """DB 巡检不分批、批间不休眠：12 个实例一次性提交，sleep 从不被调用。

    分批编排已收敛到 core/inspection_runner.py，patch 目标随之改为该模块的命名空间
    （db_engine 只传参、不再自己 import time）。仅断言「没睡」不足以证明不分批——
    批间休眠取的是 batch_pause，分批但 batch_pause=0 同样不会睡——故同时统计线程池
    创建次数：12 > HTTP 的 BATCH_SIZE(10)，若 DB 也分批会建 2 个池，这里必须只有 1 个。
    """
    instances = [_instance(f"db{i}") for i in range(12)]
    monkeypatch.setattr(db_checkers, "check_db_instance", _ok_check)

    sleeps = []
    monkeypatch.setattr(inspection_runner._time, "sleep",
                        lambda seconds: sleeps.append(seconds))

    pools = []
    real_executor = inspection_runner.ThreadPoolExecutor

    def counting_executor(*args, **kwargs):
        pools.append(kwargs.get("max_workers"))
        return real_executor(*args, **kwargs)

    monkeypatch.setattr(inspection_runner, "ThreadPoolExecutor", counting_executor)

    report = db_engine.run_db_inspection(instances, concurrency=4)
    assert report.total() == 12
    assert sleeps == []
    assert len(pools) == 1, f"12 个实例应一次性提交，实际建了 {len(pools)} 个线程池"


def test_default_concurrency_is_db_default():
    """默认并发为 DB_DEFAULT_CONCURRENCY（4，低于 HTTP 的 8）。"""
    sig = inspect.signature(db_engine.run_db_inspection)
    assert sig.parameters["concurrency"].default == DB_DEFAULT_CONCURRENCY
    assert DB_DEFAULT_CONCURRENCY == 4
