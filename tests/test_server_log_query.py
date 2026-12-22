"""`iims_server.log_query` 的离线测试：假连接 + 假时钟，不访问任何真实数据库。

覆盖四类必须固定住的行为：

1. **只读守卫**：缺 `GEN_DAY` / 多语句 / 写操作 一律拒绝；但字面量里的
   `'drop table'`、`REGEXP_REPLACE` 里的 `REPLACE` 不能被误杀。
2. **缓存边界**：聚合缓存、明细不缓存、**失败不缓存**（否则故障恢复后仍显示旧错误）。
3. **错误语义**：超时 / 繁忙 / 空结果 三种状态互不混淆——页面上的"暂不可用"和
   "当天 0 条"必须是两个东西。
4. **缓存隔离**：key 含数据源，多实例不会串数据。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from iims_server.core import db_checkers
from iims_server import doris_pool, log_query
from iims_server.doris_pool import DorisPool
from iims_server.log_query import (
    Query,
    QueryCache,
    UnsafeSqlError,
    UnknownQueryError,
    guard,
)

# 与被测代码"按类名判断"的约定同名（见 doris_pool._is_disconnect）。
class OperationalError(Exception):
    pass


# ---------- 假对象 ----------


class _Cursor:
    def __init__(self, conn: "_Conn") -> None:
        self._conn = conn
        self.description = None
        self.closed = False

    def execute(self, sql, params=None) -> None:
        self._conn.backend.executed.append((sql, dict(params or {})))
        error = self._conn.backend.error
        if error is not None:
            raise error
        self.description = tuple(
            (name, None, None, None, None, None, None) for name in self._conn.backend.columns
        )

    def fetchall(self):
        return list(self._conn.backend.rows)

    def close(self) -> None:
        self.closed = True


class _Conn:
    def __init__(self, backend: "_Backend") -> None:
        self.backend = backend
        self.open = True
        self.pings = 0
        self.close_calls = 0

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def ping(self, reconnect: bool = False) -> None:  # noqa: ARG002 - 对齐 pymysql 签名
        self.pings += 1

    def close(self) -> None:
        self.close_calls += 1
        self.open = False


class _Backend:
    """所有连接共享一份结果/异常，便于断言"实际执行了几次"。"""

    def __init__(self, columns=(), rows=()) -> None:
        self.columns = list(columns)
        self.rows = list(rows)
        self.error: BaseException | None = None
        self.conns: list[_Conn] = []
        self.executed: list[tuple[str, dict]] = []

    def __call__(self) -> _Conn:
        conn = _Conn(self)
        self.conns.append(conn)
        return conn

    @property
    def calls(self) -> int:
        return len(self.executed)


class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _make_pool(backend: _Backend, clock: _Clock | None = None, *, size: int = 2,
               name: str = "10.0.0.1:9030/u/db") -> DorisPool:
    return DorisPool(backend, name=name, size=size, acquire_timeout=0.05,
                     clock=clock or _Clock())


@pytest.fixture(autouse=True)
def _clean_state():
    doris_pool.close_all()
    log_query.reset_cache()
    yield
    doris_pool.close_all()
    log_query.reset_cache()


# ---------- 白名单与只读守卫 ----------


def test_all_registered_queries_pass_guard():
    """注册表里的每条 SQL 都必须过守卫——导入时已断言过，这里再固定一次。"""
    for query in (*log_query.LOG_QUERIES.values(), *log_query.SLOW_QUERIES.values()):
        guard(query)
        assert query.sql.strip().upper().startswith("SELECT")


def test_log_queries_carry_gen_day():
    for query in log_query.LOG_QUERIES.values():
        assert query.gen_day_required is True
        assert "GEN_DAY" in query.sql.upper()


def test_page_log_queries_carry_static_filter_segment():
    """页面查询的静态过滤段（应用 / 日内时间段）：参数恒在、条件恒有，不按筛选拆成对查询。

    快照采集器跑的是 `log_view` 共享原文（不带这些参数），两边口径靠"文本派生、原文不动"
    保持一致——这里顺带钉住共享文本没有被误改。
    """
    for name in ("log.summary", "log.hourly", "log.reasons", "log.apis", "log.detail", "log.search"):
        sql = log_query.get_query(name).sql
        assert "%(source)s" in sql, f"{name} 缺应用过滤段"
        assert "GEN_TIME >= %(from_time)s" in sql and "GEN_TIME < %(to_time)s" in sql, f"{name} 缺时间段过滤段"
    # 近 7 天提示是跨天查询：只带应用、不带日内时间
    recent = log_query.get_query("log.recent").sql
    assert "%(source)s" in recent
    assert "GEN_TIME" not in recent
    # log.sources 是应用下拉的数据源：不带应用/级别过滤，筛选生效后仍列全部应用
    sources = log_query.get_query("log.sources").sql
    assert "%(source)s" not in sources
    assert "LOG_LEVEL" not in sources


def test_log_sources_is_cacheable():
    """log.sources 走 30s TTL（同一屏并发拉多条，与聚合查询同一档）。"""
    assert log_query.get_query("log.sources").cacheable


def test_slow_queries_read_audit_log_without_gen_day():
    """`audit_log` 没有 GEN_DAY 这一列，强行要求会写出报错 SQL。"""
    for name, query in log_query.SLOW_QUERIES.items():
        if name == "slow.audit_flag":
            continue
        assert query.gen_day_required is False
        assert "__internal_schema.audit_log" in query.sql
        assert "is_internal = 0" in query.sql      # 少了这条，FE 统计任务会霸榜


def test_guard_rejects_missing_gen_day():
    bad = Query("bad", "SELECT COUNT(*) FROM log_record WHERE TENANT_ID = 1")
    with pytest.raises(UnsafeSqlError) as excinfo:
        guard(bad)
    assert "GEN_DAY" in str(excinfo.value)


def test_guard_rejects_gen_day_hidden_in_comment():
    """注释里的 GEN_DAY 不算数——否则 `/* GEN_DAY */` 就能绕过分区校验。"""
    bad = Query("bad", "SELECT COUNT(*) FROM log_record /* GEN_DAY = 1 */ WHERE TENANT_ID = 1")
    with pytest.raises(UnsafeSqlError):
        guard(bad)


def test_guard_rejects_write_statements():
    for sql in (
        "DELETE FROM log_record WHERE GEN_DAY = 1",
        "WITH x AS (SELECT 1) INSERT INTO log_record SELECT * FROM x WHERE GEN_DAY = 1",
        "UPDATE log_record SET CONTENT = '' WHERE GEN_DAY = 1",
    ):
        with pytest.raises(UnsafeSqlError):
            guard(Query("bad", sql))


def test_guard_rejects_multiple_statements():
    bad = Query(
        "bad",
        "SELECT COUNT(*) FROM log_record WHERE GEN_DAY = 1; DROP TABLE log_record",
    )
    with pytest.raises(UnsafeSqlError):
        guard(bad)


def test_guard_ignores_keywords_inside_literals_and_comments():
    """字面量里的写操作关键字不能误杀，`REGEXP_REPLACE` 里的 `REPLACE` 也不能。"""
    ok = Query(
        "ok",
        """
        SELECT REGEXP_REPLACE(CONTENT, '[0-9]+', '<N>') AS c
        FROM log_record
        WHERE GEN_DAY = 1
          AND CONTENT <> 'drop table log_record'   -- 这行注释里有 DELETE
          /* 这行块注释里有 UPDATE */
        """,
    )
    guard(ok)


def test_guard_requires_select_first():
    with pytest.raises(UnsafeSqlError):
        guard(Query("bad", "SHOW VARIABLES LIKE 'x'", gen_day_required=False))


def test_audit_flag_uses_select_not_show():
    """`SHOW` 不是 SELECT，给 SHOW 开口子等于给整套守卫开口子。"""
    sql = log_query.get_query("slow.audit_flag").sql
    assert sql.strip().upper().startswith("SELECT @@ENABLE_AUDIT_PLUGIN")


def test_unknown_query_raises():
    with pytest.raises(UnknownQueryError):
        log_query.get_query("log.nope")


def test_regex_literals_carry_double_backslash():
    """正则里的反斜杠在 SQL 文本里必须是**两份**：Doris 会先做一层 MySQL 反转义。

    踩过两次：
    - 单份 ``\\[`` → ``Could not compile regexp pattern``（直接报错，好发现）；
    - 单份 ``\\s`` → 被折叠成 ``s``，``System`` 变 ``Sy tem``——**静默改写数据**，
      原因模板看起来仍然正常，危害更大。
    """
    reasons = log_query.get_query("log.reasons").sql
    apis = log_query.get_query("log.apis").sql
    assert "\\\\s+" in reasons      # SQL 文本里是 \\s+
    assert "\\\\[" in apis          # SQL 文本里是 \\[


# ---------- 参数规范化 ----------


def test_norm_params_clamps_limit():
    assert log_query._norm_params({"limit": 99999})["limit"] == log_query.DETAIL_LIMIT
    assert log_query._norm_params({"limit": 0})["limit"] == 1
    assert log_query._norm_params({"limit": "50"})["limit"] == 50


def test_norm_params_rejects_non_scalar_and_bad_limit():
    with pytest.raises(log_query.LogQueryError):
        log_query._norm_params({"level": ["ERROR", "WARN"]})
    with pytest.raises(log_query.LogQueryError):
        log_query._norm_params({"limit": "abc"})


# ---------- 缓存 ----------


def test_cache_ttl_expiry():
    clock = _Clock()
    cache = QueryCache(maxsize=4, clock=clock)
    cache.put("k", "v", ttl=30)

    assert cache.get("k") == "v"
    clock.advance(29.9)
    assert cache.get("k") == "v"
    clock.advance(0.2)
    assert cache.get("k") is None
    assert cache.stats()["expired"] == 1


def test_cache_evicts_when_full():
    clock = _Clock()
    cache = QueryCache(maxsize=2, clock=clock)
    cache.put("a", 1, ttl=30)
    cache.put("b", 2, ttl=30)
    cache.put("c", 3, ttl=60)      # 超出上限，丢最早到期的 a

    assert cache.get("a") is None
    assert cache.get("b") == 2
    assert cache.get("c") == 3
    assert cache.stats()["evicted"] == 1


def test_cache_zero_ttl_is_noop():
    cache = QueryCache(maxsize=4, clock=_Clock())
    cache.put("k", "v", ttl=0)
    assert cache.get("k") is None
    assert cache.stats()["entries"] == 0


# ---------- fetch：成功 / 缓存 ----------


def _summary_backend(rows=((813004, 744, 45, 9),)) -> _Backend:
    return _Backend(columns=("total", "error_cnt", "warn_cnt", "error_sources"), rows=rows)


def test_fetch_returns_rows_as_dicts():
    backend = _summary_backend()
    pool = _make_pool(backend)
    outcome = log_query.fetch(
        "log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1}
    )

    assert outcome.state == "ok"
    assert outcome.ok
    assert outcome.rows[0]["error_cnt"] == 744
    assert outcome.columns == ("total", "error_cnt", "warn_cnt", "error_sources")
    assert outcome.scalar("total") == 813004
    assert outcome.cached is False


def test_fetch_caches_aggregate_query():
    backend = _summary_backend()
    pool = _make_pool(backend)
    cache = QueryCache(maxsize=8, clock=_Clock())
    params = {"gen_day": 20261113, "tenant_id": 1}

    first = log_query.fetch("log.summary", pool=pool, params=params, cache=cache)
    second = log_query.fetch("log.summary", pool=pool, params=params, cache=cache)

    assert backend.calls == 1              # 只打了一次库
    assert first.cached is False
    assert second.cached is True
    assert second.elapsed_ms == 0
    assert second.rows == first.rows


def test_fetch_distinguishes_params_in_cache_key():
    backend = _summary_backend()
    pool = _make_pool(backend)
    cache = QueryCache(maxsize=8, clock=_Clock())

    log_query.fetch("log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1}, cache=cache)
    log_query.fetch("log.summary", pool=pool, params={"gen_day": 20261112, "tenant_id": 1}, cache=cache)

    assert backend.calls == 2


def test_fetch_does_not_share_cache_across_pools():
    """缓存 key 必须含数据源，否则多项目会串数据（比查得慢难查得多）。"""
    backend = _summary_backend()
    pool_a = _make_pool(backend, name="a:9030/u/db")
    pool_b = _make_pool(backend, name="b:9030/u/db")
    cache = QueryCache(maxsize=8, clock=_Clock())
    params = {"gen_day": 20261113, "tenant_id": 1}

    log_query.fetch("log.summary", pool=pool_a, params=params, cache=cache)
    log_query.fetch("log.summary", pool=pool_b, params=params, cache=cache)

    assert backend.calls == 2


def test_fetch_detail_is_never_cached():
    """明细缓存会让"下一页"重复上一页。"""
    backend = _Backend(columns=("ID", "GEN_TIME"), rows=((1, "2026-11-13 10:00:00"),))
    pool = _make_pool(backend)
    cache = QueryCache(maxsize=8, clock=_Clock())
    params = {
        "gen_day": 20261113, "tenant_id": 1, "level": "ERROR",
        "cursor_time": "2026-11-14 00:00:00", "cursor_id": 2 ** 62, "limit": 20,
    }

    for _ in range(3):
        log_query.fetch("log.detail", pool=pool, params=params, cache=cache)

    assert backend.calls == 3


def test_fetch_empty_result_is_not_an_error():
    backend = _summary_backend(rows=())
    pool = _make_pool(backend)
    outcome = log_query.fetch(
        "log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1},
        cache=QueryCache(maxsize=4, clock=_Clock()),
    )

    assert outcome.state == "empty"
    assert outcome.ok is True       # 空结果属于"查询成功"
    assert outcome.empty is True
    assert outcome.rows == ()
    assert outcome.first() is None
    assert outcome.scalar("total") == 0


# ---------- fetch：失败语义 ----------


def test_fetch_timeout_is_unavailable_and_not_retried():
    """超时：一次执行、不重试、连接不丢弃——三件事一起断言。"""
    backend = _summary_backend()
    backend.error = OperationalError(
        1105, "errCode = 2, detailMessage = Query abc get result timeout, get result duration 985 ms"
    )
    pool = _make_pool(backend)

    outcome = log_query.fetch(
        "log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1},
        cache=QueryCache(maxsize=4, clock=_Clock()),
    )

    assert outcome.state == "unavailable"
    assert outcome.ok is False
    assert "超时" in outcome.reason
    assert backend.calls == 1
    assert pool.stats()["discarded"] == 0


def test_fetch_failure_is_not_cached():
    """失败不入缓存：否则故障恢复后页面仍显示"暂不可用"，用户只能干等 TTL。"""
    backend = _summary_backend()
    backend.error = OperationalError(2013, "Lost connection to MySQL server during query")
    pool = _make_pool(backend)
    cache = QueryCache(maxsize=4, clock=_Clock())
    params = {"gen_day": 20261113, "tenant_id": 1}

    first = log_query.fetch("log.summary", pool=pool, params=params, cache=cache)
    assert first.state == "unavailable"

    backend.error = None
    second = log_query.fetch("log.summary", pool=pool, params=params, cache=cache)
    assert second.state == "ok"
    assert second.cached is False
    assert cache.stats()["entries"] == 1


def test_fetch_busy_state_when_pool_exhausted():
    backend = _summary_backend()
    pool = _make_pool(backend, size=1)

    with pool.acquire():
        outcome = log_query.fetch(
            "log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1},
            cache=QueryCache(maxsize=4, clock=_Clock()),
        )

    assert outcome.state == "busy"
    assert "繁忙" in outcome.reason
    assert backend.calls == 0       # 压根没打到库


def test_fetch_never_raises_on_driver_error():
    """路由层不该写 try/except——所有异常都折成 outcome。"""
    backend = _summary_backend()
    backend.error = RuntimeError("意外的驱动错误")
    pool = _make_pool(backend)
    outcome = log_query.fetch(
        "log.summary", pool=pool, params={"gen_day": 20261113, "tenant_id": 1},
        cache=QueryCache(maxsize=4, clock=_Clock()),
    )
    assert outcome.state == "unavailable"
    assert outcome.reason


# ---------- audit_enabled 三态 ----------


def test_audit_enabled_true():
    backend = _Backend(columns=("enabled",), rows=((1,),))
    pool = _make_pool(backend)
    assert log_query.audit_enabled(pool, cache=QueryCache(maxsize=4, clock=_Clock())) is True


def test_audit_enabled_false():
    backend = _Backend(columns=("enabled",), rows=((0,),))
    pool = _make_pool(backend)
    assert log_query.audit_enabled(pool, cache=QueryCache(maxsize=4, clock=_Clock())) is False


def test_audit_enabled_unknown_on_failure():
    """查询失败返回 None，**不是 False**——否则"连不上"会被误报成"审计没开"。"""
    backend = _Backend(columns=("enabled",), rows=())
    backend.error = OperationalError(2013, "lost connection")
    pool = _make_pool(backend)
    assert log_query.audit_enabled(pool, cache=QueryCache(maxsize=4, clock=_Clock())) is None


# ---------- 建连闭包 ----------


def test_build_factory_sets_session_timeout(monkeypatch):
    backend = _Backend()
    monkeypatch.setattr(db_checkers, "open_mysql_connection", lambda instance: backend())

    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")
    conn = log_query.build_factory(instance, timeout_seconds=3)()

    assert backend.executed[0][0] == "SET query_timeout = 3"
    assert conn.open is True


def test_build_factory_closes_connection_when_session_init_fails(monkeypatch):
    """session 初始化失败必须关闭并抛出，否则池里会留一条没有超时保护的连接。"""
    backend = _Backend()
    backend.error = OperationalError(1105, "SET 不被允许")
    monkeypatch.setattr(db_checkers, "open_mysql_connection", lambda instance: backend())

    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")
    factory = log_query.build_factory(instance)

    with pytest.raises(OperationalError):
        factory()
    assert backend.conns[0].close_calls == 1


def test_build_factory_retries_handshake_flake_once(monkeypatch):
    """握手被 FE 掐断（2013）时重试一次——实测这种抖动会成片出现。"""
    backend = _Backend()
    calls = {"n": 0}

    def flaky_open(instance):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError(2013, "Lost connection to MySQL server during query")
        return backend()

    monkeypatch.setattr(db_checkers, "open_mysql_connection", flaky_open)
    slept: list[float] = []
    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")

    conn = log_query.build_factory(instance, sleep=slept.append)()

    assert calls["n"] == 2
    assert slept == [log_query.CONNECT_BACKOFF]
    assert conn.open is True


def test_build_factory_does_not_retry_unreachable_host(monkeypatch):
    """2003（连不上）不重试：重试只是把失败时间翻倍，connect_timeout 已经等满了。"""
    calls = {"n": 0}

    def refused(instance):
        calls["n"] += 1
        raise OperationalError(2003, "Can't connect to MySQL server on '10.0.0.1'")

    monkeypatch.setattr(db_checkers, "open_mysql_connection", refused)
    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")
    factory = log_query.build_factory(instance, sleep=lambda _s: None)

    with pytest.raises(OperationalError):
        factory()
    assert calls["n"] == 1


def test_build_factory_gives_up_after_attempts(monkeypatch):
    """抖动是持续的（不是抖动）就只试 attempts 次，别把线程挂在这里。"""
    calls = {"n": 0}

    def always(instance):
        calls["n"] += 1
        raise OperationalError(2013, "lost")

    monkeypatch.setattr(db_checkers, "open_mysql_connection", always)
    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")
    factory = log_query.build_factory(instance, attempts=3, sleep=lambda _s: None)

    with pytest.raises(OperationalError):
        factory()
    assert calls["n"] == 3


def test_pool_key_has_no_password():
    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u",
                               database="db", password="s3cret")
    key = log_query.pool_key(instance)
    assert key == "10.0.0.1:9030/u/db"
    assert "s3cret" not in key


def test_pool_for_reuses_single_pool_per_instance(monkeypatch):
    """日志与慢 SQL 共用同一个池——分开建会让连接数凭空翻倍。"""
    backend = _Backend()
    monkeypatch.setattr(db_checkers, "open_mysql_connection", lambda instance: backend())
    instance = SimpleNamespace(host="10.0.0.1", port=9030, username="u", database="db")

    assert log_query.pool_for(instance) is log_query.pool_for(instance)
    assert len(doris_pool.pool_stats()) == 1


# ---------------------------------------------------------------- 入口看板时间段（2026-11-20）

def test_ngx_queries_carry_time_filter_and_gen_day():
    """入口看板六条查询的时间段静态过滤段：参数恒在、条件恒有，且不丢分区条件。"""
    for name in (
        "ngx.summary", "ngx.hourly", "ngx.routes", "ngx.top_uris", "ngx.status", "ngx.peak",
    ):
        sql = log_query.get_query(name).sql
        assert "time >= %(from_time)s" in sql, f"{name} 缺时间段过滤段"
        assert "time < %(to_time)s" in sql, f"{name} 缺时间段上界"
        assert "GEN_DAY" in sql.upper(), f"{name} 丢了分区条件"


def test_all_whitelisted_queries_survive_mogrify():
    """pymysql 带参执行会对整句做 % 格式化：字面量 % 必须写成 %%，否则运行期炸。

    实锤（2026-11-20）：ngx.hourly / ngx.peak 的 DATE_FORMAT '%H' 让 Doris 路径的
    小时曲线 / 峰值分钟自上线起静默失败（fetch 把 ValueError 折成"暂不可用"）。
    把每条白名单 SQL 的占位符填上哑值模拟 mogrify——任何漏转义的 % 都在这里炸；
    转义过的 %% 格式化后必须还原成单 %（那才是给 Doris 的合法 SQL）。
    """
    import re

    for query in (*log_query.LOG_QUERIES.values(), *log_query.SLOW_QUERIES.values()):
        dummy = {name: "1" for name in re.findall(r"%\((\w+)\)s", query.sql)}
        formatted = query.sql % dummy  # 不抛即通过
        assert "%%" not in formatted
