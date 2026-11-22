"""engine 模块离线测试：并发、跳过 disabled、提前停止、顺序保持。"""

import time

import iims_server.core.checkers as checkers
import iims_server.core.engine as engine
from iims_server.core.models import Target, TargetCheck


def _target(name: str, enabled: bool = True) -> Target:
    return Target(name=name, url=f"https://{name}.example.com", enabled=enabled)


def _ok_check(target: Target) -> TargetCheck:
    return TargetCheck(target=target, verdict="ok", http_status=200,
                       elapsed_ms=50.0, dns_ok=True)


def test_run_keeps_input_order_and_ok(monkeypatch):
    targets = [_target(f"t{i}") for i in range(5)]
    seen = []

    def fake_check(t):
        seen.append(t.name)
        return _ok_check(t)

    monkeypatch.setattr(checkers, "check_target", fake_check)
    report = engine.run_inspection(targets, concurrency=4)
    assert report.total() == 5
    assert report.ok_count() == 5
    assert report.fail_count() == 0
    assert report.stopped is False
    assert report.finished_at is not None
    # checks 顺序与输入顺序一致
    assert [c.target.name for c in report.checks] == [t.name for t in targets]
    assert sorted(seen) == sorted(t.name for t in targets)


def test_run_skips_disabled(monkeypatch):
    targets = [_target("a", enabled=True), _target("b", enabled=False),
               _target("c", enabled=True)]
    seen = []

    def fake_check(t):
        seen.append(t.name)
        return _ok_check(t)

    monkeypatch.setattr(checkers, "check_target", fake_check)
    report = engine.run_inspection(targets, concurrency=2)
    assert report.total() == 2
    assert [c.target.name for c in report.checks] == ["a", "c"]
    assert seen == ["a", "c"]


def test_run_progress_callback(monkeypatch):
    targets = [_target(f"t{i}") for i in range(3)]
    monkeypatch.setattr(checkers, "check_target", _ok_check)
    progress = []

    def on_progress(done, total, check):
        progress.append((done, total))

    report = engine.run_inspection(targets, concurrency=3, on_progress=on_progress)
    assert report.total() == 3
    assert progress == [(1, 3), (2, 3), (3, 3)]


def test_run_should_stop_sets_stopped(monkeypatch):
    targets = [_target(f"t{i}") for i in range(5)]

    def slow_check(t):
        time.sleep(0.05)
        return _ok_check(t)

    monkeypatch.setattr(checkers, "check_target", slow_check)
    done_seen = {"value": 0}

    def on_progress(done, total, check):
        done_seen["value"] = done

    def should_stop():
        # 第一个目标完成后即请求停止
        return done_seen["value"] >= 1

    report = engine.run_inspection(targets, concurrency=2,
                                   should_stop=should_stop, on_progress=on_progress)
    assert report.stopped is True
    assert 0 < len(report.checks) < 5  # 未完成的（队列中未开始的）不再执行
    assert report.finished_at is not None
