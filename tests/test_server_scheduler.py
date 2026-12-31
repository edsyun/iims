# tests/test_server_scheduler.py
"""S4 调度器：定时采集的到期判定、下次时刻与单轮执行 `run_due`。

不连网、不连 SSH、不碰真实时钟（AGENTS.md §2 第 2 条）：采集器一律注入假实现，
`run_due` 的时钟由 `_now(...)` 注入。
"""

from __future__ import annotations

import errno
import itertools
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# 服务端专属依赖：`scheduler` → `host_collect` → `collector.ssh_collector` 顶层 import paramiko，
# 而 paramiko 只声明在 **server** extra 里（桌面端 `.venv` 没有）。这里按本仓库既有惯例
# （`test_server_web_monitoring.py` 对 fastapi 的同一手法）让**整个文件**在桌面端干净跳过，
# 而不是伪造一个 paramiko 模块塞进 `sys.modules`——假装依赖存在会掩盖真实的导入期缺陷。
# 服务端通道（`.venv311`，装了 `[server]` extra）里本文件照常**真跑**。
pytest.importorskip("paramiko")

from iims_server import host_collect, paths  # noqa: E402
from iims_server import scheduler  # noqa: E402
from iims_server.dao import host_monitor as host_dao  # noqa: E402
from iims_server.dao import projects as projects_dao  # noqa: E402
from iims_server.dao.scope import all_scope  # noqa: E402

TZ = timezone(timedelta(hours=8))


#: 分流入口（`host_collect.dispatch_collection`）的返回类型。**定时路径也走同一条分流**，
#: 所以注入的假实现必须回 `DispatchResult`——返回裸 list 会在 `result.pending` 上炸。
def _dispatched(outcomes):
    return host_collect.DispatchResult(outcomes=list(outcomes), pending=[])


def _now(hh: int, mm: int) -> datetime:
    return datetime(2026, 9, 18, hh, mm, 30, tzinfo=TZ)


def _row(
    slug: str, time: str, *, enabled: int = 1, last: str = "", frequency: str = "daily"
) -> dict:
    return {
        "slug": slug,
        "schedule_enabled": enabled,
        "schedule_time": time,
        "schedule_frequency": frequency,
        "schedule_last_run_at": last,
    }


def test_due_projects_matches_exact_minute():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_disabled():
    rows = [_row("p-a", "02:00", enabled=0)]
    assert scheduler.due_projects(rows, _now(2, 0)) == []


def test_due_projects_window_covers_a_late_tick():
    """tick 被上一轮采集挤掉（02:00 那轮还在跑）时，02:08 必须仍然认账。

    这是"窗口"存在的**唯一理由**：只匹配"当前分钟恰等"会让 02:05 该跑的
    项目被 02:00 那轮永久漏掉。
    """
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 8)) == ["p-a"]


def test_due_projects_window_closes_after_grace():
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(2, 11)) == []


def test_due_projects_window_is_left_open():
    """`fire_at` 恰等于 `now - GRACE` 时**不**跑（左端不含）。

    设计 §6 声称本套用例覆盖"（左开右闭）"，这条与下一条就是那个声称的依据：
    少了它们，把 `window_start < fire_at` 写成 `<=` 也不会有任何用例变红。
    """
    now = datetime(2026, 9, 18, 2, 10, 0, tzinfo=TZ)  # now - GRACE == 02:00:00 == fire_at
    assert scheduler.due_projects([_row("p-a", "02:00")], now) == []


def test_due_projects_window_is_right_closed():
    """`now` 恰等于 `fire_at`（整分整秒）时**要**跑（右端含）。"""
    now = datetime(2026, 9, 18, 2, 0, 0, tzinfo=TZ)  # now == fire_at
    assert scheduler.due_projects([_row("p-a", "02:00")], now) == ["p-a"]


def test_due_projects_does_not_catch_up_after_restart():
    """服务器 09:00 才起来：今天的 02:00 早已在窗口外 ⇒ **不补跑**。"""
    rows = [_row("p-a", "02:00")]
    assert scheduler.due_projects(rows, _now(9, 0)) == []


def test_due_projects_skips_when_already_ran_today():
    rows = [_row("p-a", "02:00", last="2026-09-18T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 3)) == []


def test_due_projects_runs_again_next_day():
    rows = [_row("p-a", "02:00", last="2026-09-17T02:00:01+08:00")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]


def test_due_projects_ignores_bad_time_and_sorts():
    rows = [
        _row("p-z", "02:00"),
        _row("p-a", "02:00"),
        _row("p-bad", "25:00"),
        _row("p-empty", ""),
    ]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a", "p-z"]


def test_due_projects_midnight_wrap_is_not_late_arrival():
    """`fire_at` 用**今天**的日期 ⇒ `schedule_time` 落在 23:5x 的项目，
    在次日 00:0x 不会被当成"迟到的 23:58"补跑（与设计 §4.2 的已知边界一致）。"""
    rows = [_row("p-a", "23:58")]
    assert scheduler.due_projects(rows, datetime(2026, 9, 19, 0, 2, tzinfo=TZ)) == []


def test_next_run_at_today_and_tomorrow():
    assert scheduler.next_run_at("03:15", _now(2, 0)) == datetime(
        2026, 9, 18, 3, 15, tzinfo=TZ
    )
    assert scheduler.next_run_at("02:00", _now(2, 0)) == datetime(
        2026, 9, 19, 2, 0, tzinfo=TZ
    )


def test_next_run_at_none_for_bad_time():
    assert scheduler.next_run_at("25:00", _now(2, 0)) is None


def test_collection_lock_is_a_shared_plain_lock():
    """锁必须是**模块级、可复用**的同一把：两路采集靠它互斥。

    这里钉的是"模块级、能当普通不可重入锁用"（第二条断言就是非重入：重入锁会让
    ``acquire`` 返回 ``True``）。**路由在采集期间真的持锁**这条跨线程保证不在这里——
    那由 ``tests/test_server_web_monitoring.py`` 的假采集器用例驱动真实
    「立即采集」POST 来钉（本文件只碰锁对象、碰不到路由）。

    整段包在 ``try/finally`` 里：第二个断言若失败（典型是锁被误做成可重入，
    那次 ``acquire`` 其实已经成功），单次 ``release`` 会留下未释放的计数、
    污染后续用例。这里按"实际成功了几次"逐个释放，保证任何断言失败都不泄漏锁。
    """
    from iims_server import host_collect

    lock = host_collect.COLLECTION_LOCK
    acquired = 0
    try:
        first = lock.acquire(blocking=False)
        if first:
            acquired += 1
        assert first is True

        second = lock.acquire(blocking=False)
        if second:
            acquired += 1
        assert second is False
    finally:
        for _ in range(acquired):
            lock.release()

    # 释放后必须还能用（证明是普通锁、且没被留在持有状态）
    assert lock.acquire(blocking=False) is True
    lock.release()


# ---------- Task 5：`run_due`（单轮执行 + 失败隔离） ----------

_SEQ = itertools.count(1)


class _FakeOutcome:
    """只带 `run_due` 真正读的三个字段（`HostCollectOutcome` 的替身）。"""

    def __init__(self, ip: str, ok: bool, error: str | None = None):
        self.ip, self.ok, self.error = ip, ok, error


@pytest.fixture
def scheduled_db(server_conn, monkeypatch):
    """`server_conn`，外加"让 `run_due` **默认**开的那条连接落在同一个库上"。

    `server_conn` 按 `paths.db_file()`（= 调用时的 `$IIMS_DATA_DIR/iims.db`）建库；
    `run_due` 的默认 `conn_factory=db.connect` 也开 `paths.db_file()`——**同一个表达式**，
    所以只要把 `IIMS_DATA_DIR` 钉到"建库那一刻的值"，两边就必然指向同一个文件，
    又**不需要**把夹具连接传进 `run_due`（它会在 `finally` 里 `close()` 掉自己开的那条）。

    库文件路径**从连接本体读**（`PRAGMA database_list`）而不是拼 `tmp_path`：
    拼路径等于把 conftest 里的落点假设复制一份，夹具一改这里就静默对不上。
    `assert paths.db_file().exists()` 是前置条件护栏——它响亮地失败，而不是让
    `run_due` 去读一张没迁移的空库（那会报 "no such table: project"）。
    """
    db_path = Path(
        server_conn.execute("PRAGMA database_list").fetchone()[2]
    )
    monkeypatch.setenv("IIMS_DATA_DIR", str(db_path.parent))
    # 前置条件要**响亮**地成立：conftest 若改了 `server_conn` 的落点，这里立刻红。
    assert paths.db_file() == db_path and db_path.exists()
    return server_conn


def _world(
    conn,
    *,
    enabled: bool,
    time: str = "02:00",
    hosts: tuple[str, ...] = ("10.0.0.1",),
) -> str:
    """建一个项目（可选开启定时）+ 若干主机，返回 slug。"""
    project = projects_dao.create(all_scope(), conn, name=f"项目{next(_SEQ)}")
    for ip in hosts:
        host_dao.upsert_asset(all_scope(), conn, project.slug, ip, "应用服务器", "腾讯云", "")
    if enabled:
        projects_dao.set_schedule_config(
            all_scope(), conn, project.slug, enabled=True, time=time
        )
    return project.slug


def test_run_due_only_collects_due_projects(scheduled_db):
    due_slug = _world(scheduled_db, enabled=True, time="02:00")
    not_due_slug = _world(scheduled_db, enabled=True, time="09:00")
    disabled_slug = _world(scheduled_db, enabled=False, time="02:00")

    called: list[str] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return _dispatched([_FakeOutcome(ips[0], True)])

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)

    assert called == [due_slug]
    assert not_due_slug not in called and disabled_slug not in called
    assert [(r.project_id, r.ok, r.failed) for r in results] == [(due_slug, 1, 0)]


def test_run_due_writes_last_run_state(scheduled_db):
    slug = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        return _dispatched([_FakeOutcome(ips[0], True), _FakeOutcome("10.0.0.9", False, "连不上")])

    scheduler.run_due(_now(2, 0), collect=fake_collect)

    view = projects_dao.schedule_view(all_scope(), scheduled_db, slug)
    assert view["last_ok"] == 1
    assert view["last_failed"] == 1
    assert view["last_error"] == "连不上"
    assert view["last_run_at"].startswith("2026-09-18")


def test_run_due_records_credential_failure_without_crashing(scheduled_db):
    """凭据缺失是**一个请求都不发**的失败方向：记成该项目的结果，不中断整轮。"""
    bad = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        raise host_collect.CredentialUnavailable("SSH 凭据未配置")

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    assert [(r.project_id, r.error) for r in results] == [(bad, "SSH 凭据未配置")]


def test_run_due_isolates_one_project_failure(scheduled_db):
    first = _world(scheduled_db, enabled=True, time="02:00")
    second = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        if project_id == first:
            raise RuntimeError("炸了")
        return _dispatched([_FakeOutcome(ips[0], True)])

    results = {r.project_id: r for r in scheduler.run_due(_now(2, 0), collect=fake_collect)}
    assert "炸了" in results[first].error
    assert results[second].ok == 1


def test_run_due_records_no_enabled_hosts(scheduled_db):
    """项目一台主机都没有／主机全停用：记 `没有已启用的主机`，**仍然写 last-run**。

    这一条原稿建了默认主机 `10.0.0.1` 却只停用后加的 `10.0.0.7`，于是还剩一台启用主机
    （`host_assets.enabled` 默认 1）——断言与场景对不上。这里改成 `hosts=()`，
    场景才真的是"有一台主机但它被停用了"。
    """
    slug = _world(scheduled_db, enabled=True, time="02:00", hosts=())
    host_dao.upsert_asset(all_scope(), scheduled_db, slug, "10.0.0.7", "应用服务器", "腾讯云", "")
    host_dao.set_enabled_many(all_scope(), scheduled_db, slug, ["10.0.0.7"], enabled=False)

    def fake_collect(scope, conn, project_id, ips, **kwargs):  # pragma: no cover
        raise AssertionError("没有启用主机时不该调用采集器")

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    assert [r.error for r in results] == ["没有已启用的主机"]


def test_run_due_skips_without_writing_state_when_lock_is_held(scheduled_db):
    """抢不到锁 ⇒ **不写 last-run**，这样 10 分钟窗口内后续 tick 还能补上。

    对设计 §4.4 的细化：原文只说"跳过"，但若同时写掉 last-run，一次与手动采集的
    撞车就会让**当天**的定时采集彻底作废；不写状态则窗口内还有机会。
    """
    slug = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):  # pragma: no cover
        raise AssertionError("抢不到锁时不该调用采集器")

    assert host_collect.COLLECTION_LOCK.acquire(blocking=False)
    try:
        results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    finally:
        host_collect.COLLECTION_LOCK.release()

    assert results == []
    assert projects_dao.schedule_view(all_scope(), scheduled_db, slug)["last_run_at"] == ""


def test_run_due_isolates_list_assets_failure(scheduled_db, monkeypatch):
    """**取主机清单**失败也必须只影响本项目。

    这曾经是真洞：`list_assets` 在 try 之外，它一抛，`_run_one` 的异常就穿到 `run_due`
    的循环外，**整轮中止**——后面按 slug 排序的到期项目一个都不跑。这个洞没有用例覆盖，
    所以修完后必须用这条钉住。到期项目按 slug 排序执行，`victim` 取排序在前的那个，
    这样"失败发生在前面"这一前提是**断言出来的**，而不是靠建项目顺序碰运气。
    """
    first = _world(scheduled_db, enabled=True, time="02:00")
    second = _world(scheduled_db, enabled=True, time="02:00")
    victim, survivor = sorted([first, second])

    real_list_assets = host_dao.list_assets

    def fake_list_assets(scope, conn, project_id, **kwargs):
        if project_id == victim:
            raise RuntimeError("库炸了")
        return real_list_assets(scope, conn, project_id, **kwargs)

    monkeypatch.setattr(host_dao, "list_assets", fake_list_assets)

    called: list[str] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return _dispatched([_FakeOutcome(ips[0], True)])

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)

    assert called == [survivor]  # 排序在前的项目失败，没有再中止整轮
    assert {r.project_id for r in results} == {victim, survivor}
    # 失败也**写回状态**，页面才看得到原因（这是修洞的另一半：不是只吞异常）
    view = projects_dao.schedule_view(all_scope(), scheduled_db, victim)
    assert view["last_error"].startswith("取主机清单失败：")
    assert view["last_run_at"].startswith("2026-09-18")


def test_run_due_isolates_set_schedule_state_failure(scheduled_db, monkeypatch):
    """写回状态失败也不能中止整轮，而且**不递归再写一次**。

    吞掉它是安全的：`schedule_last_run_at` 没落库 ⇒ 该项目在 10 分钟窗口内会被后续 tick
    重试，窗口一关就等到明天；重试有界，不会死循环也不会刷状态。这条用例同时钉住
    "写失败的项目 last_run_at 仍为空"（重试的依据）与"整轮照常返回两个项目的结果"。
    """
    first = _world(scheduled_db, enabled=True, time="02:00")
    second = _world(scheduled_db, enabled=True, time="02:00")
    victim, survivor = sorted([first, second])

    real_set_state = projects_dao.set_schedule_state

    def fake_set_state(scope, conn, project_id, **kwargs):
        if project_id == victim:
            raise RuntimeError("写不进去")
        return real_set_state(scope, conn, project_id, **kwargs)

    monkeypatch.setattr(projects_dao, "set_schedule_state", fake_set_state)

    called: list[str] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return _dispatched([_FakeOutcome(ips[0], True)])

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)

    # 写状态发生在采集**之后**：本项目的采集结果照常进返回值，整轮也没有被中止
    assert called == [victim, survivor]
    assert [r.project_id for r in results] == [victim, survivor]
    # 写失败 ⇒ last_run_at 没落库 ⇒ 窗口内后续 tick 还会重试它（这正是吞掉安全的原因）
    assert (
        projects_dao.schedule_view(all_scope(), scheduled_db, victim)["last_run_at"] == ""
    )


def test_run_due_recomputes_due_set_so_a_project_becoming_due_mid_round_is_collected(
    scheduled_db, monkeypatch
):
    """长轮次**不许**漏掉窗口内到期的项目：到期集合每轮重算，用**新的**时刻。

    场景：02:00 那轮先采 `early`（它很长），其间 02:05 的 `late` 到期。开场只算一次的话
    `late` 永远进不了候选，而且什么都没写——页面继续显示「还没跑过」，是一整天的静默丢失。

    时钟用**脚本化**的 `_moment`：前两次仍是 02:00（开场判定 + 采 early），之后推进到
    02:06。`now=` 是单个值表达不了"轮次中间变晚"，所以才必须替换模块的时钟助手。
    """
    early = _world(scheduled_db, enabled=True, time="02:00")
    late = _world(scheduled_db, enabled=True, time="02:05")

    script = [_now(2, 0), _now(2, 0), _now(2, 6)]
    calls = iter(script)

    def scripted(now):  # noqa: ARG001 —— 刻意忽略注入的 `now`，改由脚本控制
        return next(calls, script[-1])

    monkeypatch.setattr(scheduler, "_moment", scripted)

    called: list[str] = []

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        called.append(project_id)
        return _dispatched([_FakeOutcome(ips[0], True)])

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)

    assert called == [early, late], "轮次中间才到期的 late 也必须被采到"
    assert {r.project_id for r in results} == {early, late}


def test_run_due_uses_the_real_collector_path(scheduled_db, monkeypatch):
    """**生产采集路径**必须真跑一遍（此前每条用例都注入假 `collect`）。

    没被覆盖的是默认分支 `collector = collect or host_collect.collect_hosts` 以及
    `master_key=` / `now=` 的关键字透传：签名一旦漂移，异常只在 `_tick` 的 blanket
    `except` 里留一行日志，测试全绿也没人发现。这里 monkeypatch 的是**最内层**的
    `host_collect.collect_all_hosts`，所以 `collect_hosts`（凭据装载 / 停用过滤 / 落库）
    整条真实代码都跑到了，且**不发任何网络请求**。
    """
    from iims_server.core import secrets as core_secrets
    from iims_server.collector.ssh_collector import MetricResult, _calculate_host_key_fingerprint
    from iims_server.dao import host_keys_dao
    from iims_server.models import now_text

    slug = _world(scheduled_db, enabled=True, time="02:00")

    # 生产路径下 `master_key=None` 会让 `collect_hosts` 现读密钥文件（AGENTS.md §2 第 5 条），
    # 所以这里把密钥真的写进 `paths.secret_key_file()`，而不是顺手把 master_key 传进去。
    key = core_secrets.generate_key()
    core_secrets.write_key(paths.secret_key_file(), key)
    host_dao.upsert_credential(
        all_scope(),
        scheduled_db,
        slug,
        username="root",
        password="Secret123",
        key_path=None,
        master_key=key,
    )

    calls: list[dict] = []
    fingerprint = _calculate_host_key_fingerprint(b"test-scheduler-ssh-key")

    def spy(hosts, credentials_by_ip, *, verify_host_key, **kwargs):
        calls.append({"hosts": hosts, "credentials": credentials_by_ip, "kwargs": kwargs})
        for host in hosts:
            verify_host_key(host.ip, 22, fingerprint)
        return {
            host.ip: [MetricResult(ip=host.ip, metric="cpu_usage", value=7.0)]
            for host in hosts
        }

    monkeypatch.setattr(host_collect, "collect_all_hosts", spy)

    moment = _now(2, 0)
    scheduler.run_due(moment)  # 刻意**不传** collect：走默认的 `collect_hosts`

    assert len(calls) == 1, "生产路径应当为到期项目调用一次真实编排"
    assert [host.ip for host in calls[0]["hosts"]] == ["10.0.0.1"]
    assert set(calls[0]["credentials"]) == {"10.0.0.1"}
    assert calls[0]["kwargs"] == {}, "默认路径无额外采集参数"
    assert host_keys_dao.get(all_scope(), scheduled_db, slug, "10.0.0.1", 22) == fingerprint
    # `now` 从 run_due → collect_hosts → insert_metrics 一路透传：落库时间戳就是注入的固定时刻。
    # 为什么必须钉到这里而不是只断言"采集器被调用过"：`collect_hosts` 有 `**collector_kwargs`，
    # 把 `now=` 写成 `now2=` 不会报错——坏关键字会被当成"透传给采集器的参数"吞掉，`now` 退回
    # `None`，落库时间戳变成真实当前时刻（实测这条断言就是这么抓到签名漂移的）。
    # 窗口**相对注入的那个时刻**算（`now=moment`），而不是相对真实当前时刻：
    # 夹具的"今天"是 2026-09-18，用例跑在 7 天之后时数据会掉出默认窗口、断言假红。
    metrics = host_dao.list_metrics(all_scope(), scheduled_db, slug, "10.0.0.1", now=moment)
    assert [m.metric for m in metrics] == ["cpu_usage"]
    assert metrics[0].collected_at == now_text(moment)


def test_run_due_writes_no_audit_row(scheduled_db):
    """设计 §2 决策 7：配置变更记审计，**定时执行本身不记**（那是机器动作，不是用户动作）。"""
    slug = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        return _dispatched([_FakeOutcome(ips[0], True)])

    before = scheduled_db.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE project_id = ?", (slug,)
    ).fetchone()["n"]
    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    after = scheduled_db.execute(
        "SELECT COUNT(*) AS n FROM audit_log WHERE project_id = ?", (slug,)
    ).fetchone()["n"]

    assert [r.ok for r in results] == [1], "这一轮必须真的采到了东西"
    assert (before, after) == (0, 0), "定时采集不该写审计行"


# ---------------------------------------------------------------------------
# start / stop（Task 6）
#
# 这两条**不需要任何夹具**：`scheduler.start()` 只要求数据目录存在，而 conftest 的
# autouse 夹具已把 `IIMS_DATA_DIR` 重定向到临时目录；`_acquire_process_lock` 自己会
# `mkdir(parents=True, exist_ok=True)`。刻意不用 `server_app` 夹具——它会
# `importorskip("fastapi")`，把这两条无关于 web 的用例也绑死在服务端依赖上。
# ---------------------------------------------------------------------------


def test_start_registers_one_tick_job_and_stop_is_idempotent():
    assert scheduler.start() is True
    try:
        jobs = scheduler._scheduler.get_jobs()  # noqa: SLF001 —— 测试要看真实注册结果
        # 恰好六个 job（B4 保留清理、0026 周报 tick、0028 自检 tick、0032 接口跑批、
        # 0033 数据对账 tick）：`start()` 里若不小心 add_job 重复，这里立刻抓到——
        # 精确集合断言，新增 job 必须显式更新本条。get_jobs() 按**下次触发时间**排序
        # （interval 立即触发排 cron 前面），所以按集合+计数比对，不钉注册顺序。
        assert sorted(job.id for job in jobs) == sorted([
            "host-collect-tick", "retention-cleanup", "weekly-report-tick",
            "self-check-tick", "api-call-stats-tick", "sync-check-tick",
        ])
        cleanup_job = next(job for job in jobs if job.id == "retention-cleanup")
        # 清理跑在每天 02:30 低峰期（devops 商定的口径）
        trigger = cleanup_job.trigger
        assert getattr(trigger, "fields", None) is not None
        hour = next(f for f in trigger.fields if f.name == "hour")
        minute = next(f for f in trigger.fields if f.name == "minute")
        assert str(hour) == "2" and str(minute) == "30"
        api_job = next(job for job in jobs if job.id == "api-call-stats-tick")
        # 接口跑批每天 03:10（错开 02:30 的保留清理；聚合上一天）
        trigger = api_job.trigger
        assert getattr(trigger, "fields", None) is not None
        hour = next(f for f in trigger.fields if f.name == "hour")
        minute = next(f for f in trigger.fields if f.name == "minute")
        assert str(hour) == "3" and str(minute) == "10"
    finally:
        scheduler.stop()
        scheduler.stop()  # 幂等：第二次不许抛
    assert scheduler._scheduler is None  # noqa: SLF001


def test_start_refuses_when_another_process_holds_the_lock(monkeypatch):
    """多副本防线：抢不到 `scheduler.lock` 的进程**不启动**调度器（返回 False）。

    这条是唯一能真正挡住"docker compose 起两个副本 → 定时任务跑两遍"的机制
    （`_cmd_serve` 只挡得住 `--workers`）。
    """
    monkeypatch.setattr(scheduler, "_acquire_process_lock", lambda: None)
    assert scheduler.start() is False
    assert scheduler._scheduler is None  # noqa: SLF001
    scheduler.stop()  # 没启动时调用也不许抛


def test_start_refuses_without_fcntl(monkeypatch):
    """没有 `fcntl` 的平台**不启动**：文件锁是多副本防线的前提，防线不成立宁可不起。

    这条分支在 Unix 上永远走不到，所以把 `_has_fcntl` 抽成函数专门留个测试口。
    同时确认此时**根本不去碰锁**——否则日志会把"本平台没有 fcntl"误报成"另一个进程持锁"。
    """

    def _must_not_be_called():
        raise AssertionError("没有 fcntl 时不该去抢锁（那会把原因误报成'别的进程持锁'）")

    monkeypatch.setattr(scheduler, "_has_fcntl", lambda: False)
    monkeypatch.setattr(scheduler, "_acquire_process_lock", _must_not_be_called)
    assert scheduler.start() is False
    assert scheduler._scheduler is None  # noqa: SLF001
    scheduler.stop()  # 没启动时调用也不许抛


def test_start_releases_lock_when_scheduler_start_raises(monkeypatch, caplog):
    """启动**中途**失败（apscheduler 注册/启动抛异常）必须把 `scheduler.lock` 还回去。

    为什么必须还：`flock` 是按"打开的文件描述"计的，**同一个进程**第二次 open 一样抢不到
    自己持有的锁。不还的话重试 `start()` 会看到 `None`，日志把原因误报成"另一个进程持锁"，
    而且 `_lock_handle` 被覆盖成 `None`，唯一引用也丢了（CPython 靠 GC 回收 fd 侥幸自愈，
    那不是设计）。

    断言分三层：返回值 / 模块状态、**锁真的能再抢到**（这是"已释放"唯一可靠的证据——
    fd 还开着的话同一进程的第二次 flock 会拿到 `EWOULDBLOCK`）、以及失败原因如实进日志。
    """
    shutdowns: list[dict] = []

    class _BoomScheduler:
        """替身：`start()` 抛异常，`shutdown` 只记录（半成品清理是被允许的）。"""

        def add_job(self, *args, **kwargs):
            return None

        def start(self):
            raise RuntimeError("boom: 启动失败")

        def shutdown(self, **kwargs):
            shutdowns.append(kwargs)

    monkeypatch.setattr(
        "apscheduler.schedulers.background.BackgroundScheduler", _BoomScheduler
    )
    with caplog.at_level(logging.ERROR, logger="iims_server.scheduler"):
        assert scheduler.start() is False

    assert scheduler._scheduler is None  # noqa: SLF001
    assert scheduler._lock_handle is None  # noqa: SLF001
    assert "启动失败" in caplog.text
    # 半成品收掉了，但"收不掉也不许改变返回值"由上面的 assert 保证（shutdown 只是尽力）
    assert shutdowns == [{"wait": False}]

    # **唯一可靠的证据**：同一进程立刻能再抢到锁
    handle = scheduler._acquire_process_lock()
    try:
        assert handle is not None
    finally:
        if handle is not None:
            handle.close()
    assert scheduler._lock_handle is None  # noqa: SLF001
    scheduler.stop()  # 收尾：确保不给后面的用例留下任何状态


@pytest.mark.parametrize(
    ("err_no", "expected", "misleading"),
    [
        (errno.EWOULDBLOCK, "另一个进程已持有", "不支持 flock"),
        (errno.ENOLCK, "不支持 flock", "另一个进程"),
    ],
)
def test_acquire_process_lock_tells_the_two_failure_causes_apart(
    monkeypatch, caplog, err_no, expected, misleading
):
    """`_acquire_process_lock` 的 `None` 有两种含义，日志必须按 `errno` 分开说。

    "锁被持有"和"这个文件系统不支持 flock"的排查方向完全不同（前者去看是不是起了多副本，
    后者得换数据目录/换文件系统）。把后者说成前者，会把排查从一开始就带偏。
    """
    import fcntl

    def _flock_fails(fd, operation):
        raise OSError(err_no, "flock 失败")

    monkeypatch.setattr(fcntl, "flock", _flock_fails)
    with caplog.at_level(logging.WARNING, logger="iims_server.scheduler"):
        assert scheduler._acquire_process_lock() is None  # noqa: SLF001
    assert expected in caplog.text
    assert misleading not in caplog.text


# ---------------------------------------------------------------------------
# lifespan 接线（Task 7）：应用启动时**按 schema 门控**起调度器，退出时停掉
# ---------------------------------------------------------------------------


def test_lifespan_starts_scheduler_when_schema_matches(server_client):
    """`server_client` 用过 `with TestClient(...)` ⇒ 进过 lifespan ⇒ 调度器应当已启动。

    （`server_app` 夹具**不进** lifespan，只有 TestClient 的 `with` 才会——所以这条
    必须用 `server_client`，用 `server_app` 会永远看不到调度器。）
    """
    assert scheduler._scheduler is not None  # noqa: SLF001


def test_lifespan_skips_scheduler_when_schema_missing(server_app):
    """schema 版本不符 ⇒ **不启动调度器**，但应用照常起来（lifespan 的防御性硬要求）。

    照既有 `tests/test_server_web_skeleton.py::test_readyz_reports_not_ready_when_schema_missing`
    的做法：**删掉库 = 没跑过 init**，比手工造一个坏 schema 更简单也更贴近真实故障。
    `/healthz` 与 schema 断言都对齐那条兄弟用例，把"应用照常起来"钉得一样紧。
    """
    from fastapi.testclient import TestClient

    app, _ = server_app
    paths.db_file().unlink()
    scheduler.stop()  # 夹具本身没进过 lifespan，先确保干净
    with TestClient(app) as client:
        assert scheduler._scheduler is None  # noqa: SLF001
        response = client.get("/readyz")
        assert response.status_code == 503
        assert "schema" in response.text
        # 存活探针不碰库 ⇒ 必须照常 200（"应用照常起来"的证据）
        assert client.get("/healthz").status_code == 200


def test_run_due_does_not_count_pending_agent_hosts_as_failures(scheduled_db):
    """上报模式的主机被下发请求 ⇒ 不计失败，但错误说明里必须**说清楚**。"""
    slug = _world(scheduled_db, enabled=True, time="02:00")

    def fake_collect(scope, conn, project_id, ips, **kwargs):
        return host_collect.DispatchResult(outcomes=[], pending=list(ips))

    results = scheduler.run_due(_now(2, 0), collect=fake_collect)
    run = next(r for r in results if r.project_id == slug)
    assert (run.ok, run.failed) == (0, 0)
    assert "已下发采集请求" in run.error


# ---------- hourly 模式测试 ----------


def test_due_projects_hourly_fires_at_top_of_hour():
    """hourly 模式：整点触发（14:00 时刻，now=14:00 应到期）。"""
    rows = [_row("p-a", "02:00", frequency="hourly")]
    now = datetime(2026, 9, 18, 14, 0, 0, tzinfo=TZ)
    assert scheduler.due_projects(rows, now) == ["p-a"]


def test_due_projects_hourly_fires_within_grace_window():
    """hourly 模式：GRACE 窗口内仍认账（14:08 时刻，fire_at=14:00 在窗口内）。"""
    rows = [_row("p-a", "02:00", frequency="hourly")]
    now = datetime(2026, 9, 18, 14, 8, 0, tzinfo=TZ)
    assert scheduler.due_projects(rows, now) == ["p-a"]


def test_due_projects_hourly_skips_after_grace():
    """hourly 模式：超过 GRACE 窗口不触发（14:11 时刻，fire_at=14:00 已过期）。"""
    rows = [_row("p-a", "02:00", frequency="hourly")]
    now = datetime(2026, 9, 18, 14, 11, 0, tzinfo=TZ)
    assert scheduler.due_projects(rows, now) == []


def test_due_projects_hourly_skips_when_already_ran_this_hour():
    """hourly 模式：同小时内已跑过则不再触发。"""
    rows = [_row("p-a", "02:00", frequency="hourly", last="2026-09-18T14:00:30+08:00")]
    now = datetime(2026, 9, 18, 14, 5, 0, tzinfo=TZ)
    assert scheduler.due_projects(rows, now) == []


def test_due_projects_hourly_runs_again_next_hour():
    """hourly 模式：下一小时可以再次触发。"""
    rows = [_row("p-a", "02:00", frequency="hourly", last="2026-09-18T14:00:30+08:00")]
    now = datetime(2026, 9, 18, 15, 0, 0, tzinfo=TZ)
    assert scheduler.due_projects(rows, now) == ["p-a"]


def test_due_projects_hourly_does_not_catch_up_after_restart():
    """hourly 模式：服务器迟到不补跑（14:30 启动，14:00 那轮已过期）。"""
    rows = [_row("p-a", "02:00", frequency="hourly")]
    now = datetime(2026, 9, 18, 14, 30, 0, tzinfo=TZ)
    # fire_at=14:00, now-GRACE=14:20, 14:00 < 14:20 ⇒ 不在窗口内
    assert scheduler.due_projects(rows, now) == []


def test_due_projects_hourly_fires_if_within_grace_after_restart():
    """hourly 模式：服务器迟到但在 GRACE 窗口内仍触发（14:08 启动，fire_at=14:00 在窗口内）。"""
    rows = [_row("p-a", "02:00", frequency="hourly")]
    now = datetime(2026, 9, 18, 14, 8, 0, tzinfo=TZ)
    # fire_at=14:00, now-GRACE=13:58, 13:58 < 14:00 <= 14:08 ⇒ 在窗口内
    assert scheduler.due_projects(rows, now) == ["p-a"]


def test_next_run_at_hourly_returns_next_hour():
    """hourly 模式：next_run_at 返回下一个整点。"""
    now = datetime(2026, 9, 18, 14, 5, 30, tzinfo=TZ)
    expected = datetime(2026, 9, 18, 15, 0, 0, tzinfo=TZ)
    assert scheduler.next_run_at("02:00", now, frequency="hourly") == expected


def test_next_run_at_hourly_at_exact_hour():
    """hourly 模式：恰在整点时，next_run_at 返回下一个整点（不是当前）。"""
    now = datetime(2026, 9, 18, 14, 0, 0, tzinfo=TZ)
    expected = datetime(2026, 9, 18, 15, 0, 0, tzinfo=TZ)
    assert scheduler.next_run_at("02:00", now, frequency="hourly") == expected


def test_due_projects_daily_unchanged_with_frequency_field():
    """daily 模式：新增 frequency 字段后行为不变（向后兼容）。"""
    rows = [_row("p-a", "02:00", frequency="daily")]
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]
    # last 为空时，项目仍被视为"今天没跑过"，所以 02:03 仍在窗口内且到期
    assert scheduler.due_projects(rows, _now(2, 3)) == ["p-a"]
    # 设置 last 为今天后，不再到期
    rows_with_last = [_row("p-a", "02:00", frequency="daily", last="2026-09-18T02:00:30+08:00")]
    assert scheduler.due_projects(rows_with_last, _now(2, 3)) == []


def test_due_projects_ignores_invalid_frequency():
    """非法 frequency 值回落到调用方传入的默认值（daily）。"""
    rows = [{"slug": "p-a", "schedule_enabled": 1, "schedule_time": "02:00",
             "schedule_frequency": "invalid", "schedule_last_run_at": ""}]
    # 调用方传入 frequency="daily"（默认），非法值被忽略
    assert scheduler.due_projects(rows, _now(2, 0)) == ["p-a"]

