"""`iims_server.doris_pool` 的离线测试：全程假连接，不访问任何真实数据库。

覆盖设计文档 `docs/designs/2026-11-13-log-query-cache-pool-assessment.md` §9 的验收项：

- 连续 20 次查询，**建连次数 ≤ 池大小**（这是"池真的生效"的唯一硬证据）；
- 池满时快速失败（``PoolBusyError``），不把请求挂住；
- 断连自动换新连接重试一次；SQL 语法错不重试；
- 探活按闲置时长触发，未到阈值不花那 61ms；
- 建连失败要归还名额，否则池会"假满"到永久不可用；
- ``close_all()`` 幂等，借出中的连接在归还时关闭。
"""

from __future__ import annotations

import threading
import time

import pytest

from iims_server import doris_pool
from iims_server.doris_pool import DorisPool, PoolBusyError, PoolClosedError


# ---------- 假对象 ----------


class _FakeConn:
    """假连接：记录 ping / close 次数，可注入 ping 异常。"""

    def __init__(self, tag: int = 0) -> None:
        self.tag = tag
        self.open = True
        self.pings = 0
        self.close_calls = 0
        self.ping_error: BaseException | None = None

    def ping(self, reconnect: bool = False) -> None:  # noqa: ARG002 - 签名对齐 pymysql
        self.pings += 1
        if self.ping_error is not None:
            raise self.ping_error

    def close(self) -> None:
        self.close_calls += 1
        self.open = False


class _Factory:
    """假 factory：计数建连次数，可前 N 次建连失败。"""

    def __init__(self, fail_times: int = 0) -> None:
        self.calls = 0
        self.conns: list[_FakeConn] = []
        self.fail_times = fail_times

    def __call__(self) -> _FakeConn:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ConnectionRefusedError("建连失败（假）")
        conn = _FakeConn(tag=self.calls)
        self.conns.append(conn)
        return conn


class _Clock:
    """可控单调时钟，避免测试真的 sleep。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


# 刻意与被测代码"按类名判断"的约定同名（见 doris_pool._is_disconnect）。
class OperationalError(Exception):
    pass


class InterfaceError(Exception):
    pass


class ProgrammingError(Exception):
    pass


def _pool(factory: _Factory | None = None, clock: _Clock | None = None, **kwargs) -> DorisPool:
    factory = factory if factory is not None else _Factory()
    clock = clock if clock is not None else _Clock()
    options = dict(size=2, acquire_timeout=0.05, idle_ping_after=60.0,
                   max_lifetime=1800.0, clock=clock, name="test:9030/db")
    options.update(kwargs)
    return DorisPool(factory, **options)


@pytest.fixture(autouse=True)
def _clean_registry():
    """模块级注册表是全局状态，每个用例前后都清干净。"""
    doris_pool.close_all()
    yield
    doris_pool.close_all()


# ---------- 复用与名额 ----------


def test_reuses_one_connection_for_many_queries():
    """20 次查询只建 1 条连接——池生效的硬证据（评估文档 §9 第 1 条）。"""
    factory = _Factory()
    pool = _pool(factory, size=4)

    for _ in range(20):
        assert pool.run(lambda conn: conn.tag) == 1

    stats = pool.stats()
    assert factory.calls == 1
    assert stats["creations"] == 1
    assert stats["reuses"] == 19
    assert stats["idle"] == 1
    assert stats["created"] == 1


def test_creates_up_to_size_then_reuses():
    factory = _Factory()
    pool = _pool(factory, size=2)

    ctxs = [pool.acquire() for _ in range(2)]
    conns = [c.__enter__() for c in ctxs]
    assert factory.calls == 2
    assert conns[0] is not conns[1]

    # 归还两条，再借两次应复用，不新建
    for c in ctxs:
        c.__exit__(None, None, None)
    for _ in range(2):
        with pool.acquire() as conn:
            assert conn in conns
    assert factory.calls == 2


def test_busy_when_pool_exhausted():
    """池满时不排队硬等，2s 内（这里是 50ms）回"繁忙"。"""
    factory = _Factory()
    pool = _pool(factory, size=1)

    with pool.acquire():
        with pytest.raises(PoolBusyError) as excinfo:
            with pool.acquire():
                pass
    assert "繁忙" in str(excinfo.value)
    assert pool.stats()["busy"] == 1


def test_factory_failure_releases_slot():
    """建连失败必须归还名额，否则池会在第一次故障后永久"假满"。"""
    factory = _Factory(fail_times=2)
    pool = _pool(factory, size=1)

    for _ in range(2):
        with pytest.raises(ConnectionRefusedError):
            with pool.acquire():
                pass

    assert pool.stats()["created"] == 0        # 名额已回滚
    with pool.acquire() as conn:               # 第三次成功
        assert conn is factory.conns[0]
    assert pool.stats()["created"] == 1


# ---------- 探活与寿命 ----------


def test_no_ping_before_idle_threshold():
    """闲置未到阈值直接复用，不花那 61ms 探活。"""
    factory = _Factory()
    clock = _Clock()
    pool = _pool(factory, clock, idle_ping_after=60.0)

    with pool.acquire() as conn:
        first = conn
    clock.advance(10)
    with pool.acquire() as conn:
        assert conn is first
    assert first.pings == 0
    assert pool.stats()["pings"] == 0


def test_ping_after_idle_threshold():
    factory = _Factory()
    clock = _Clock()
    pool = _pool(factory, clock, idle_ping_after=60.0)

    with pool.acquire() as conn:
        first = conn
    clock.advance(61)
    with pool.acquire() as conn:
        assert conn is first
    assert first.pings == 1
    assert pool.stats()["pings"] == 1


def test_ping_failure_discards_and_rebuilds():
    """探活失败 → 丢弃 + 重建（不依赖已废弃的 ping(reconnect=True)）。"""
    factory = _Factory()
    clock = _Clock()
    pool = _pool(factory, clock, idle_ping_after=60.0)

    with pool.acquire() as conn:
        broken = conn
    broken.ping_error = OperationalError(2013, "Lost connection")
    clock.advance(61)

    with pool.acquire() as conn:
        assert conn is not broken
        assert conn is factory.conns[1]
    assert broken.close_calls == 1
    assert factory.calls == 2
    assert pool.stats()["discarded"] == 1


def test_max_lifetime_forces_rebuild():
    factory = _Factory()
    clock = _Clock()
    pool = _pool(factory, clock, max_lifetime=1800.0)

    with pool.acquire() as conn:
        old = conn
    clock.advance(1801)

    with pool.acquire() as conn:
        assert conn is not old
    assert factory.calls == 2
    assert old.close_calls == 1


# ---------- 断连重试 ----------


def test_disconnect_retried_once_with_new_connection():
    factory = _Factory()
    pool = _pool(factory, size=2)
    attempts = []

    def flaky(conn):
        attempts.append(conn.tag)
        if len(attempts) == 1:
            raise OperationalError(2013, "Lost connection to MySQL server during query")
        return "ok"

    assert pool.run(flaky) == "ok"
    assert len(attempts) == 2
    assert factory.calls == 2            # 第二次换了新连接
    assert attempts[1] != attempts[0]


def test_disconnect_retries_only_once_then_raises():
    factory = _Factory()
    pool = _pool(factory, size=2)
    attempts = []

    def always_dead(conn):
        attempts.append(conn.tag)
        raise OperationalError(2013, "Lost connection")

    with pytest.raises(OperationalError):
        pool.run(always_dead)
    assert len(attempts) == 2            # 只重试一次，不无限重连
    assert pool.stats()["discarded"] == 2


def test_programming_error_not_retried():
    """SQL 语法错不该触发重试（重试只会重复犯错，还多占一条连接）。"""
    factory = _Factory()
    pool = _pool(factory, size=2)
    calls = []

    def bad_sql(conn):
        calls.append(1)
        raise ProgrammingError(1064, "You have an error in your SQL syntax")

    with pytest.raises(ProgrammingError):
        pool.run(bad_sql)
    assert len(calls) == 1
    assert factory.calls == 1
    assert pool.stats()["discarded"] == 0


def test_is_disconnect_semantics():
    assert doris_pool._is_disconnect(OperationalError(2013, "x")) is True
    assert doris_pool._is_disconnect(OperationalError(1105, "Unknown thread id")) is True
    assert doris_pool._is_disconnect(InterfaceError(0, "")) is True
    assert doris_pool._is_disconnect(ProgrammingError(1064, "syntax")) is False
    assert doris_pool._is_disconnect(TimeoutError("x")) is False


# ---------- 关闭语义 ----------


def test_close_all_is_idempotent_and_blocks_acquire():
    factory = _Factory()
    pool = _pool(factory, size=2)
    with pool.acquire() as conn:
        pass

    pool.close_all()
    pool.close_all()                     # 第二次不应抛
    assert conn.close_calls == 1
    assert pool.stats()["idle"] == 0

    with pytest.raises(PoolClosedError):
        with pool.acquire():
            pass


def test_in_use_connection_closed_on_return_after_close_all():
    factory = _Factory()
    pool = _pool(factory, size=1)

    ctx = pool.acquire()
    conn = ctx.__enter__()
    pool.close_all()                     # 借出中的连接此刻不会被强关
    assert conn.close_calls == 0
    ctx.__exit__(None, None, None)       # 归还时才关
    assert conn.close_calls == 1
    assert pool.stats()["idle"] == 0


def test_closed_connection_discarded_on_return():
    factory = _Factory()
    pool = _pool(factory, size=1)
    with pool.acquire() as conn:
        conn.open = False                # 模拟对端已关
    assert conn.close_calls == 1
    assert pool.stats()["idle"] == 0


# ---------- 并发 ----------


def test_concurrent_queries_do_not_exceed_pool_size():
    """8 线程 × 5 次并发查询，建连数不得超过池大小——否则等于没池。"""
    factory = _Factory()
    pool = _pool(factory, size=4, acquire_timeout=2.0)
    errors: list[BaseException] = []
    barrier = threading.Barrier(8)

    def worker() -> None:
        barrier.wait()
        try:
            for _ in range(5):
                time.sleep(0.005)        # 制造真实的并发重叠
                pool.run(lambda conn: time.sleep(0.002))
        except BaseException as exc:     # noqa: BLE001 - 收集后在主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert factory.calls <= 4, f"建连 {factory.calls} 次，超过池大小 4"
    assert pool.stats()["created"] <= 4


# ---------- 模块级注册表 ----------


def test_get_pool_returns_same_instance_per_key():
    factory = _Factory()
    a = doris_pool.get_pool("10.0.0.1:9030/user/db", factory)
    b = doris_pool.get_pool("10.0.0.1:9030/user/db", _Factory())
    assert a is b
    assert doris_pool.pool_stats()[0]["name"] == "10.0.0.1:9030/user/db"


def test_invalidate_removes_and_closes_pool():
    factory = _Factory()
    pool = doris_pool.get_pool("k", factory)
    with pool.acquire() as conn:
        pass
    doris_pool.invalidate("k")
    assert conn.close_calls == 1
    assert doris_pool.pool_stats() == []
    # 同一个 key 再取是新池
    assert doris_pool.get_pool("k", _Factory()) is not pool


def test_run_helper_and_stats_shape():
    factory = _Factory()
    assert doris_pool.run("h:9030/u/d", factory, lambda conn: 42) == 42
    stats = doris_pool.pool_stats()[0]
    for field in ("name", "size", "created", "idle", "creations", "reuses",
                  "busy", "discarded", "pings", "closed"):
        assert field in stats


# ---------- 1105：同一个码，两种相反含义 ----------


def test_is_disconnect_1105_timeout_is_false():
    """Doris 查询超时回 1105 + `get result timeout`，**连接是好的**。

    实测：超时后在同一连接上 `SELECT 1` 正常返回。若判成断连，每次超时都会
    丢掉一条健康连接并重试，把一次慢查询放大成两次。
    """
    exc = OperationalError(
        1105,
        "errCode = 2, detailMessage = Query abc-123 get result timeout, "
        "get result duration 985 ms",
    )
    assert doris_pool._is_disconnect(exc) is False


def test_is_disconnect_1105_unknown_thread_is_true():
    """同一个 1105，`Unknown thread id` 才是真的连接没了（会话被 KILL）。"""
    exc = OperationalError(1105, "errCode = 2, detailMessage = Unknown thread id: 31905")
    assert doris_pool._is_disconnect(exc) is True


def test_timeout_does_not_retry_and_keeps_connection():
    """超时：不重试、不丢连接、不新建——三件事一次断言完。"""
    factory = _Factory()
    pool = _pool(factory)
    timeout_exc = OperationalError(1105, "errCode = 2, detailMessage = query x get result timeout")

    calls = {"n": 0}

    def boom(conn):
        calls["n"] += 1
        raise timeout_exc

    with pytest.raises(OperationalError):
        pool.run(boom)

    stats = pool.stats()
    assert calls["n"] == 1          # 没重试
    assert stats["creations"] == 1  # 没新建连接
    assert stats["discarded"] == 0  # 没丢连接
    assert factory.conns[0].close_calls == 0

    # 连接确实还能用
    assert pool.run(lambda conn: conn.tag) == 1


def test_1105_unknown_thread_is_retried_once():
    """KILL 场景：换新连接重试一次，成功。"""
    factory = _Factory()
    pool = _pool(factory)
    dead = OperationalError(1105, "errCode = 2, detailMessage = Unknown thread id: 1")

    calls = {"n": 0}

    def flaky(conn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise dead
        return "ok"

    assert pool.run(flaky) == "ok"
    stats = pool.stats()
    assert calls["n"] == 2
    assert stats["creations"] == 2
    assert stats["discarded"] == 1


def test_pool_name_property_has_no_secret():
    """`name` 会进日志与缓存 key，绝不能含密码——这里固定住"只有标识"这个形状。"""
    pool = _pool()
    assert pool.name == "test:9030/db"
