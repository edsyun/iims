"""db_checkers 模块离线测试：通过注入假驱动/假连接，不访问真实数据库。

按设计文档 §12：monkeypatch `pymysql.connect` / `redis.Redis`，覆盖每种 kind 的
正常路径、容量预警路径、连接异常路径、驱动缺失路径。
"""

import sys
import types
from datetime import datetime, timedelta

import pytest

from iims_server.core.config import (
    DB_DORIS_SLOW_SQL_TOP_N,
    DB_SLOW_SQL_DEFAULT_SECONDS,
    DB_SLOW_SQL_TOP_N,
    DB_TABLE_STATS_TOP_N,
)
from iims_server.core.db_checkers import check_db_connectivity, check_db_instance
from iims_server.core.db_models import DbInstance


@pytest.fixture(autouse=True)
def _no_log_snapshot(monkeypatch):
    """默认关闭日志错误快照采集（2026-11-13 新增的 Doris 采集项）。

    本文件既有 250+ 用例的假连接只认识慢 SQL 那套语句，快照采集的两条
    `log_record` SQL 会让它们以「未预期的 SQL」炸掉；逐个改不现实也没必要——
    快照与这些用例断言的行为无关。相关新用例用 ``monkeypatch.setattr(config,
    "DB_LOG_ERROR_ENABLED", True)`` 自行打开。
    """
    from iims_server.core import config as cfg
    monkeypatch.setattr(cfg, "DB_LOG_ERROR_ENABLED", False)


def _inst(**overrides) -> DbInstance:
    data = dict(
        name="门户系统-主库",
        kind="mysql",
        host="10.0.0.1",
        port=3306,
        timeout_seconds=5.0,
    )
    data.update(overrides)
    return DbInstance(**data)


# ---------- 假 MySQL / Doris 连接 ----------


#: 需要按列名取值的假查询：列名顺序必须与 handler 返回的**行元组顺序**一致。
#: 真实驱动由 cursor.description 提供这份信息；假驱动只能在这里手工给。
_FAKE_DESCRIPTIONS: dict[str, tuple[str, ...]] = {
    "show slave status": (
        "Slave_IO_State", "Master_Host", "Master_User", "Master_Port", "Connect_Retry",
        "Master_Log_File", "Read_Master_Log_Pos", "Relay_Log_File", "Relay_Log_Pos",
        "Relay_Master_Log_File", "Slave_IO_Running", "Slave_SQL_Running",
        "Replicate_Do_DB", "Replicate_Ignore_DB", "Replicate_Do_Table",
        "Replicate_Ignore_Table", "Replicate_Wild_Do_Table",
        "Replicate_Wild_Ignore_Table", "Last_Errno", "Last_Error", "Skip_Counter",
        "Exec_Master_Log_Pos", "Relay_Log_Space", "Until_Condition", "Until_Log_File",
        "Until_Log_Pos", "Master_SSL_Allowed", "Master_SSL_CA_File",
        "Master_SSL_CA_Path", "Master_SSL_Cert", "Master_SSL_Cipher", "Master_SSL_Key",
        "Seconds_Behind_Master",
    ),
    # MySQL 8.4 的真实列型：旧语句与旧列名别名一并移除，只剩 Replica_* / Source_* 新名
    "show replica status": (
        "Replica_IO_State", "Source_Host", "Source_User", "Source_Port", "Connect_Retry",
        "Source_Log_File", "Read_Source_Log_Pos", "Relay_Log_File", "Relay_Log_Pos",
        "Relay_Source_Log_File", "Replica_IO_Running", "Replica_SQL_Running",
        "Replicate_Do_DB", "Replicate_Ignore_DB", "Replicate_Do_Table",
        "Replicate_Ignore_Table", "Replicate_Wild_Do_Table",
        "Replicate_Wild_Ignore_Table", "Last_Errno", "Last_Error", "Skip_Counter",
        "Exec_Source_Log_Pos", "Relay_Log_Space", "Until_Condition", "Until_Log_File",
        "Until_Log_Pos", "Source_SSL_Allowed", "Source_SSL_CA_File",
        "Source_SSL_CA_Path", "Source_SSL_Cert", "Source_SSL_Cipher", "Source_SSL_Key",
        "Seconds_Behind_Source",
    ),
    # Doris 三条 SHOW 的真实列型（列序按 3.x 文档/真机输出排布，布尔列故意排在
    # Alive 前面——钉住「按列名定位、绝不按位置猜布尔」的生产路径）。
    "show frontends": (
        "Name", "Host", "EditLogPort", "HttpPort", "QueryPort", "Role", "IsMaster",
        "ClusterId", "Join", "Alive", "ReplayedJournalId", "Version",
    ),
    "show backends": (
        "BackendId", "Host", "SystemDecommission", "TabletNum", "DataUsedCapacity",
        "TrashUsedCapacity", "AvailCapacity", "TotalCapacity", "UsedPct", "ErrMsg",
        "Alive", "MemUsed", "CpuCores", "Version",
    ),
    "show proc '/statistic'": (
        "DbId", "DbName", "TabletNum", "HealthyNum", "UnhealthyTabletNum",
        "InconsistentTabletNum",
    ),
    # 长事务清单查询只选了三列（列序与 db_checkers._collect_mysql_long_trx 的 SELECT 一致）；
    # 用列别名当 key 精确匹配——同名表的两条查询（COUNT(*) / TIMESTAMPDIFF）不会互相误中
    "trx_age_seconds": (
        "trx_mysql_thread_id", "trx_id", "trx_age_seconds",
    ),
}


def _description_for(sql):
    """按 SQL 片段给出 cursor.description 形状（仅 SHOW SLAVE STATUS 需要）。"""
    text = " ".join(str(sql).lower().split())
    for key, columns in _FAKE_DESCRIPTIONS.items():
        if key in text:
            return [(name,) + (None,) * 6 for name in columns]
    return None


class _FakeMysqlCursor:
    def __init__(self, handler):
        self._handler = handler
        self._rows: list = []
        self.description = None

    def execute(self, sql, params=None):
        self._rows = list(self._handler(sql, params))
        self.description = _description_for(sql)
        return len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def close(self):
        pass


class _FakeMysqlConn:
    def __init__(self, handler):
        self._handler = handler
        self.closed = False
        self.cursors: list[_FakeMysqlCursor] = []

    def cursor(self):
        cur = _FakeMysqlCursor(self._handler)
        self.cursors.append(cur)
        return cur

    def close(self):
        self.closed = True


def _mysql_handler(sql, params):
    s = " ".join(str(sql).lower().split())
    if s.startswith("select 1"):
        return [(1,)]
    if "version()" in s:
        return [("8.0.36",)]
    if "threads_connected" in s:
        return [("Threads_connected", "42")]
    if "max_connections" in s:
        return [("max_connections", "100")]
    if "innodb_buffer_pool_pages_data" in s:
        return [("Innodb_buffer_pool_pages_data", "900")]
    if "innodb_buffer_pool_pages_total" in s:
        return [("Innodb_buffer_pool_pages_total", "1000")]
    if s.startswith("show global status like 'uptime'") or "uptime" in s:
        return [("Uptime", "100000")]
    if "table_rows" in s:
        # 表统计明细查询（2026-11-19）：既有用例默认「无表」——该采集项与它们的
        # 断言行为无关（同 DB_LOG_ERROR_ENABLED 的 autouse 处理思路）；表统计专属
        # 用例用 _table_stats_handler 覆盖这一支。分支必须在 information_schema.tables
        # 之前：表统计 SQL 同样包含该表名，会先撞上容量查询的兜底行。
        return []
    if "information_schema.tables" in s:
        return [(3435973837,)]
    if "timestampdiff" in s:
        # 长事务清单（超 DB_LONG_TRX_WARN_SECONDS 的事务）：默认无（先于 innodb_trx 判断，
        # 该 SQL 同样含表名）
        return []
    if "innodb_trx" in s:
        # 活动事务总数
        return [(0,)]
    if "trx_rseg_history_len" in s:
        # 回滚段历史队列长度
        return [(261,)]
    if "long_query_time" in s:
        return [("long_query_time", "1.000000")]
    if "performance_schema_digest_lost" in s:
        return [("Performance_schema_digest_lost", "0")]
    if "slow_queries" in s:
        return [("Slow_queries", "0")]
    if "show slave status" in s:
        return []
    if "events_statements_summary_by_digest" in s:
        # digest 表健康度扫描行：慢 digest 条数 / 表总行数 / 折叠语句数 / 折叠最慢（皮秒）。
        # 表总行数给 100 而不是 0——跑过一段时间的实例，digest 表不会是空的。
        return [(0, 100, 0, 0)]
    raise AssertionError(f"未预期的 SQL: {sql}")


def _install_fake_pymysql(monkeypatch, connect):
    fake = types.ModuleType("pymysql")
    fake.connect = connect
    monkeypatch.setitem(sys.modules, "pymysql", fake)
    return fake


def _install_fake_redis(monkeypatch, factory):
    fake = types.ModuleType("redis")
    fake.Redis = factory
    monkeypatch.setitem(sys.modules, "redis", fake)
    return fake


# ---------- MySQL ----------


def test_mysql_ok_path(monkeypatch):
    conn = _FakeMysqlConn(_mysql_handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="mysql"))

    assert check.is_ok()
    assert check.version == "8.0.36"
    assert check.metrics["版本"] == "8.0.36"
    assert check.metrics["连接数使用率"] == "42/100（42%）"
    assert check.metrics["缓冲池占用"] == "90%"
    assert check.metrics["运行时长"] == "1天3小时"
    assert check.metrics["数据容量"] == "3.2 GB"
    assert check.warnings == []
    # 未配置主从复制（单实例）属正常情形：不输出主从指标，仅记一句说明
    assert check.messages == ["未配置主从复制"]
    assert check.elapsed_ms is not None and check.elapsed_ms >= 0
    assert conn.closed is True


def test_mysql_connection_ratio_warning_keeps_ok(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s:
            return [("Threads_connected", "85")]
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="mysql"), _connect=lambda instance: conn
    )

    assert check.is_ok()
    assert check.metrics["连接数使用率"] == "85/100（85%）"
    assert len(check.warnings) == 1
    assert "连接数使用率" in check.warnings[0]
    assert "接近上限" in check.warnings[0]


def test_mysql_capacity_scoped_to_database(monkeypatch):
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="mysql", database="portal"),
        _connect=lambda instance: conn,
    )

    assert check.is_ok()
    capacity_calls = [p for (s, p) in seen if "information_schema.tables" in s.lower()]
    assert capacity_calls and capacity_calls[0] == "portal"


def test_mysql_partial_metric_failure_keeps_ok(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="mysql"), _connect=lambda instance: conn
    )

    assert check.is_ok()
    assert "连接数使用率" not in check.metrics
    assert any("查询失败" in m for m in check.messages)


def test_mysql_availability_error_fails(monkeypatch):
    def handler(sql, params):
        raise RuntimeError("boom")

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="mysql"), _connect=lambda instance: conn
    )

    assert not check.is_ok()
    assert check.messages


def test_mysql_connection_refused(monkeypatch):
    def connect(**kw):
        raise ConnectionRefusedError(61, "Connection refused")

    _install_fake_pymysql(monkeypatch, connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert any("连接被拒绝" in m for m in check.messages)


def test_mysql_auth_failed(monkeypatch):
    def connect(**kw):
        raise Exception("Access denied for user 'root'@'10.0.0.1'")

    _install_fake_pymysql(monkeypatch, connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert any("认证失败" in m for m in check.messages)


def test_mysql_timeout(monkeypatch):
    def connect(**kw):
        raise TimeoutError("timed out")

    _install_fake_pymysql(monkeypatch, connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert any("连接超时" in m for m in check.messages)


def test_mysql_driver_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert any("PyMySQL" in m for m in check.messages)


# ---------- MySQL 连接数原子指标 ----------


def test_mysql_atomic_connection_metrics(monkeypatch):
    conn = _FakeMysqlConn(_mysql_handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.prometheus_metrics["mysql_global_status_threads_connected"] == "42"
    assert check.prometheus_metrics["mysql_global_variables_max_connections"] == "100"
    assert check.metrics["连接数使用率"] == "42/100（42%）"


def test_mysql_connection_queries_are_not_duplicated(monkeypatch):
    """原子指标必须复用同一次 gather：每个变量只查一次（避免多 2 次往返/取值不一致）。"""
    calls: list[str] = []

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s or "max_connections" in s:
            calls.append(s)
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert len(calls) == 2


def test_mysql_connection_atomic_metrics_skipped_on_failure(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "threads_connected" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert "mysql_global_status_threads_connected" not in check.prometheus_metrics
    assert "mysql_global_variables_max_connections" not in check.prometheus_metrics
    assert "连接数使用率" not in check.metrics


# ---------- MySQL 慢查询计数与跨轮增量 ----------


def _slow_counter_handler(value):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "slow_queries" in s:
            return [("Slow_queries", value)]
        return _mysql_handler(sql, params)

    return handler


_NOW = datetime.fromtimestamp(1_700_000_100.0)


def test_mysql_slow_counter_and_delta(monkeypatch, tmp_path):
    from iims_server.core import config
    from iims_server.core.db_metrics_history import append_snapshot

    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 1000, now_ts=1_700_000_000.0)
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("1027"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.metrics["慢查询计数"] == "1027"
    assert check.metrics["慢查询5分钟增量"] == "+27"
    assert check.prometheus_metrics["mysql_global_status_slow_queries"] == "1027"
    assert check.prometheus_metrics["mysql_global_status_slow_queries:rate5m"] == "27"


def test_mysql_slow_counter_delta_skipped_on_restart(monkeypatch, tmp_path):
    from iims_server.core import config
    from iims_server.core.db_metrics_history import append_snapshot

    path = tmp_path / "h.jsonl"
    append_snapshot(path, "门户系统-主库", 5000, now_ts=1_700_000_000.0)
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("3"))  # 实例重启后计数回落
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "3"
    assert "慢查询5分钟增量" not in check.metrics
    assert "mysql_global_status_slow_queries:rate5m" not in check.prometheus_metrics


def test_mysql_slow_counter_without_baseline_still_appends(monkeypatch, tmp_path):
    from iims_server.core import config

    path = tmp_path / "h.jsonl"
    monkeypatch.setattr(config, "db_metrics_history_path", lambda: path)

    conn = _FakeMysqlConn(_slow_counter_handler("1027"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "1027"
    assert "慢查询5分钟增量" not in check.metrics
    assert path.exists()  # 本轮仍落盘，供下一轮做基线


def test_mysql_slow_counter_missing_metric_keeps_ok(monkeypatch, tmp_path):
    from iims_server.core import config

    monkeypatch.setattr(config, "db_metrics_history_path", lambda: tmp_path / "h.jsonl")

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "slow_queries" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert "慢查询计数" not in check.metrics
    assert any("慢查询计数查询失败" in m for m in check.messages)


def test_mysql_slow_counter_append_failure_keeps_ok(monkeypatch, tmp_path):
    from iims_server.core import config

    target = tmp_path / "blocked"  # 用文件占住目录名，mkdir 必然失败
    target.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        config, "db_metrics_history_path", lambda: target / "h.jsonl"
    )

    conn = _FakeMysqlConn(_slow_counter_handler("5"))
    check = check_db_instance(_inst(kind="mysql"), now=_NOW, _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["慢查询计数"] == "5"
    assert any("指标快照落盘失败" in m for m in check.messages)


# ---------- MySQL 主从复制 ----------


def _slave_row(**overrides):
    """按 SHOW SLAVE STATUS 的列顺序构造一行；未指定的列填空串。"""
    columns = _FAKE_DESCRIPTIONS["show slave status"]
    values = {name: "" for name in columns}
    values.update(overrides)
    return tuple(values[name] for name in columns)


def _slave_handler(row):
    """row=None 表示未配置复制（空结果集）。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "show slave status" in s:
            return [] if row is None else [row]
        return _mysql_handler(sql, params)

    return handler


def test_mysql_slave_healthy(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=12
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["主从IO线程"] == "Yes"
    assert check.metrics["主从SQL线程"] == "Yes"
    assert check.metrics["主从延迟"] == "12s"
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "1"
    assert check.prometheus_metrics["mysql_slave_status_slave_sql_running"] == "1"
    assert check.prometheus_metrics["mysql_slave_status_seconds_behind_master"] == "12"
    assert "未配置主从复制" not in check.messages


def test_mysql_slave_zero_lag_renders_as_0s(monkeypatch):
    """延迟为 0（完全同步）是最常见的健康值，必须渲染成 "0s" 而不是 "0us"。"""

    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["主从延迟"] == "0s"
    assert check.prometheus_metrics["mysql_slave_status_seconds_behind_master"] == "0"


def test_mysql_slave_io_not_running_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="No", Slave_SQL_Running="Yes", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从 IO 线程未运行" in m for m in check.messages)
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "0"


def test_mysql_slave_sql_not_running_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="No", Seconds_Behind_Master=0
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从 SQL 线程未运行" in m for m in check.messages)


def test_mysql_slave_connecting_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Connecting", Slave_SQL_Running="Yes", Seconds_Behind_Master=None
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("Connecting" in m for m in check.messages)
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "0"


def test_mysql_slave_lag_null_fails(monkeypatch):
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=None
    )
    conn = _FakeMysqlConn(_slave_handler(row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从延迟不可读" in m for m in check.messages)
    assert check.metrics["主从延迟"] == "-"
    # 延迟不可得 → 该 Prometheus key 不输出（对齐「拿不到的指标不要输出 key」）
    assert "mysql_slave_status_seconds_behind_master" not in check.prometheus_metrics


def test_mysql_no_replication_keeps_ok(monkeypatch):
    conn = _FakeMysqlConn(_slave_handler(None))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    for key in ("主从IO线程", "主从SQL线程", "主从延迟"):
        assert key not in check.metrics
    for key in (
        "mysql_slave_status_slave_io_running",
        "mysql_slave_status_slave_sql_running",
        "mysql_slave_status_seconds_behind_master",
    ):
        assert key not in check.prometheus_metrics
    assert "未配置主从复制" in check.messages


def test_mysql_slave_query_failure_keeps_ok(monkeypatch):
    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "show slave status" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert any("主从状态查询失败" in m for m in check.messages)
    assert "主从IO线程" not in check.metrics


def test_mysql_up_present_on_success(monkeypatch):
    conn = _FakeMysqlConn(_mysql_handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)
    assert check.prometheus_metrics["mysql_up"] == "1"


def test_mysql_up_absent_on_connection_failure(monkeypatch):
    def connect(**kw):
        raise ConnectionRefusedError(61, "Connection refused")

    _install_fake_pymysql(monkeypatch, connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert "mysql_up" not in check.prometheus_metrics


# ---------- MySQL 8.4 复制探测与长事务（8.4 适配设计 §2/§3/§4） ----------


def _replica_row(**overrides):
    """按 SHOW REPLICA STATUS 的列顺序构造一行；未指定的列填空串。"""
    columns = _FAKE_DESCRIPTIONS["show replica status"]
    values = {name: "" for name in columns}
    values.update(overrides)
    return tuple(values[name] for name in columns)


def _versioned_handler(version, replica_sql, row):
    """按指定版本串与复制语句造 handler；row=None 表示未配置复制。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "version()" in s:
            return [(version,)]
        if replica_sql in s:
            return [] if row is None else [row]
        return _mysql_handler(sql, params)

    return handler


def test_mysql84_uses_replica_statement_and_new_columns(monkeypatch):
    """MySQL ≥ 8.4 走 SHOW REPLICA STATUS + Replica_* 新列名；prometheus key 保持旧名（时序连续）。"""
    executed: list[str] = []

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        executed.append(s)
        row = _replica_row(
            Replica_IO_Running="Yes", Replica_SQL_Running="Yes", Seconds_Behind_Source=12
        )
        if "version()" in s:
            return [("8.4.6",)]
        if "show replica status" in s:
            return [row]
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert any(s.startswith("show replica status") for s in executed)
    assert not any(s.startswith("show slave status") for s in executed)
    assert check.metrics["主从IO线程"] == "Yes"
    assert check.metrics["主从SQL线程"] == "Yes"
    assert check.metrics["主从延迟"] == "12s"
    assert check.prometheus_metrics["mysql_slave_status_seconds_behind_master"] == "12"
    assert check.prometheus_metrics["mysql_slave_status_slave_io_running"] == "1"


def test_mariadb_keeps_slave_statement(monkeypatch):
    """MariaDB 没有 SHOW REPLICA STATUS，必须继续走旧语句旧列名。"""
    row = _slave_row(
        Slave_IO_Running="Yes", Slave_SQL_Running="Yes", Seconds_Behind_Master=3
    )
    conn = _FakeMysqlConn(_versioned_handler("11.4.3-MariaDB", "show slave status", row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.metrics["主从IO线程"] == "Yes"
    assert check.metrics["主从延迟"] == "3s"


def test_mysql84_lag_null_fails(monkeypatch):
    """新列名下延迟 NULL 同样判 fail（判定语义与版本无关）。"""
    row = _replica_row(
        Replica_IO_Running="Yes", Replica_SQL_Running="Yes", Seconds_Behind_Source=None
    )
    conn = _FakeMysqlConn(_versioned_handler("8.4.6", "show replica status", row))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert not check.is_ok()
    assert any("主从延迟不可读" in m for m in check.messages)


def test_mysql84_no_replication_noted(monkeypatch):
    conn = _FakeMysqlConn(_versioned_handler("8.4.6", "show replica status", None))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert "未配置主从复制" in check.messages


def test_garbage_version_falls_back_to_slave_statement(monkeypatch):
    """版本串解析失败回旧方言：最坏降级为一条 messages，不误判复制健康。"""
    conn = _FakeMysqlConn(_versioned_handler("", "show slave status", None))
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert "未配置主从复制" in check.messages


def test_mysql_native_password_error_gives_actionable_hint(monkeypatch):
    """8.4 默认禁用 mysql_native_password：报错必须带可操作处置文案（设计 §3）。"""

    def _connect(**kw):
        raise Exception('(1524, "Plugin \'mysql_native_password\' is not loaded")')

    _install_fake_pymysql(monkeypatch, _connect)
    check = check_db_instance(_inst(kind="mysql"))

    assert not check.is_ok()
    assert any("认证插件不可用" in m for m in check.messages)
    assert any("caching_sha2_password" in m for m in check.messages)


def test_mysql_long_trx_warns_but_keeps_ok(monkeypatch):
    """长事务是黄标：warnings 有内容、verdict 仍是 ok（对齐容量预警口径）。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "timestampdiff" in s:
            # 列序与 _FAKE_DESCRIPTIONS["trx_age_seconds"] 严格一致（线程号 / 事务号 / 年龄秒）
            return [(3307, 12345, 400)]
        if "innodb_trx" in s:
            return [(3,)]
        if "trx_rseg_history_len" in s:
            return [(520,)]
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.warnings and "长事务" in check.warnings[0]
    assert check.metrics["长事务"] == "1 个（最老 6分40秒）"
    assert check.metrics["回滚段历史队列"] == "520"
    assert check.prometheus_metrics["mysql_innodb_trx_count"] == "3"
    assert check.prometheus_metrics["mysql_long_trx_count"] == "1"
    assert check.prometheus_metrics["mysql_long_trx_oldest_seconds"] == "400"
    assert check.prometheus_metrics["mysql_trx_rseg_history_len"] == "520"


def test_mysql_no_long_trx_shows_none(monkeypatch):
    """查询成功且无命中才输出「无」（查证过的 0，不是冒充）。"""
    conn = _FakeMysqlConn(_mysql_handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert check.warnings == []
    assert check.metrics["长事务"] == "无"
    assert check.prometheus_metrics["mysql_long_trx_count"] == "0"
    assert check.prometheus_metrics["mysql_trx_rseg_history_len"] == "261"


def test_mysql_long_trx_failure_degrades_only_that_item(monkeypatch):
    """长事务子查询失败只跳过该子项：总数 / 历史队列照常（单向降级）。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "timestampdiff" in s:
            raise RuntimeError("no privilege")
        return _mysql_handler(sql, params)

    conn = _FakeMysqlConn(handler)
    check = check_db_instance(_inst(kind="mysql"), _connect=lambda i: conn)

    assert check.is_ok()
    assert any("长事务查询失败" in m for m in check.messages)
    assert "长事务" not in check.metrics  # 拿不到不输出
    assert "mysql_long_trx_count" not in check.prometheus_metrics
    assert check.prometheus_metrics["mysql_innodb_trx_count"] == "0"
    assert check.prometheus_metrics["mysql_trx_rseg_history_len"] == "261"


# ---------- MySQL 慢 SQL（performance_schema） ----------


def _slow_sql_row(
    template,
    *,
    schema="appdb",
    count=12,
    avg_ps=4.2e12,
    max_ps=9.9e12,
    examined=120000,
    sent=3,
    first_seen="2026-09-01 08:30:00",
):
    """构造一行 performance_schema digest 明细（列顺序与生产查询一致）。"""
    return (template, schema, count, avg_ps, max_ps, examined, sent, first_seen)


def _slow_sql_handler(
    *,
    threshold="1.000000",
    count=0,
    rows=None,
    error=None,
    digest_rows=100,
    folded_statements=0,
    folded_max_ps=0,
    digest_lost="0",
    slow_queries="0",
):
    """构造带慢 SQL 应答的 MySQL 假处理器。

    threshold 为 long_query_time 的字符串值（None 表示查不到该变量）；
    count 为命中阈值的 digest 条数；rows 为明细行列表（见 _slow_sql_row，顺序即
    生产 SQL 的 `ORDER BY AVG_TIMER_WAIT DESC LIMIT n` 结果）；
    error 非空时让 performance_schema 查询抛错，用于验证降级路径；
    digest_rows / folded_statements / folded_max_ps / digest_lost 是 digest 表健康度
    （总行数、被折叠进 catch-all 行的语句数与最慢耗时、Performance_schema_digest_lost
    计数），用于覆盖「digest 表已满」「表为空」两种拿不到明细的情形。
    """

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "long_query_time" in s:
            if threshold is None:
                return []
            return [("long_query_time", threshold)]
        if "performance_schema_digest_lost" in s:
            return [("Performance_schema_digest_lost", digest_lost)]
        if "slow_queries" in s:
            return [("Slow_queries", slow_queries)]
        if "events_statements_summary_by_digest" in s:
            if error is not None:
                raise error
            if "digest_rows" in s:
                return [(count, digest_rows, folded_statements, folded_max_ps)]
            return list(rows or [])
        return _mysql_handler(sql, params)

    return handler


def _digest_error_handler(exc):
    """仅在 digest 查询上抛错的处理器（long_query_time 仍可正常读取）。"""

    def handler(sql, params):
        if "events_statements_summary_by_digest" in " ".join(str(sql).lower().split()):
            raise exc
        return _slow_sql_handler()(sql, params)

    return handler


def _run_slow_sql(handler, **overrides):
    conn = _FakeMysqlConn(handler)
    return check_db_instance(
        _inst(kind="mysql", **overrides), _connect=lambda instance: conn
    )


def test_mysql_slow_sql_none_keeps_ok_without_warning():
    check = _run_slow_sql(_slow_sql_handler(count=0))

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "无"
    assert check.warnings == []
    assert check.slow_queries == []
    assert check.has_slow_queries() is False


# ---------- MySQL 慢 SQL：拿不到明细 ≠ 没有慢 SQL（假阴性回归） ----------


def test_mysql_slow_digest_table_full_reports_unavailable():
    """digest 表已满：新语句全被折叠进 `DIGEST IS NULL` 那一行，明细查询恒为 0。

    此时**不能**输出「慢SQL 无」——那是把「拿不到」说成「没有」（AGENTS.md §4.3），
    而 MySQL 自己的计数器明确记着 2616 条慢查询。
    """
    handler = _slow_sql_handler(
        count=0, digest_rows=10000, folded_statements=2616,
        folded_max_ps=3.2e12, digest_lost="2616",
    )
    check = _run_slow_sql(handler)

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "明细不可得（digest 表已满，已折叠 2616 条，最慢 3.2s）"
    # 拿不到明细时不得凭空造明细，也不得触发慢 SQL 预警
    assert check.slow_queries == []
    assert check.has_slow_queries() is False
    assert check.warnings == []
    assert any("digest 表已满" in m and "TRUNCATE" in m for m in check.messages)


def test_mysql_slow_empty_digest_table_reports_unavailable():
    """digest 表一行都没有（performance_schema 没在记录）同样不是「没有慢 SQL」。"""
    check = _run_slow_sql(_slow_sql_handler(count=0, digest_rows=0))

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "明细不可得（performance_schema 未记录语句统计）"
    assert any("performance_schema" in m for m in check.messages)
    assert check.slow_queries == []


def test_mysql_slow_counter_without_detail_reports_unavailable():
    """实例累计慢查询 > 0 但 digest 里一条明细都没有：只能是拿不到明细。

    单个 digest 行可能已被清理（TRUNCATE / 容量淘汰），而 `Slow_queries` 计数器
    不回退——「0 条明细」于是不能解释成「没有慢 SQL」。
    """
    handler = _slow_sql_handler(count=0, digest_rows=500, slow_queries="2616")
    check = _run_slow_sql(handler)

    assert check.is_ok()
    # 窗口口径（2026-11-22）：累计计数 > 0 但窗口内无仍在执行的慢 digest
    # = 正常空态（历史语句不作为巡检对象），不再是「明细不可得」
    assert check.metrics["慢SQL"] == "近 7 天无慢 SQL（历史累计 2616 条，均在窗口外）"
    assert check.metrics["慢查询计数"] == "2616"
    assert any("2616" in m for m in check.messages)


def test_mysql_slow_zero_counter_with_empty_detail_still_says_none():
    """计数器为 0（实例自己都说没有慢查询）时，才允许输出「无」。"""
    check = _run_slow_sql(_slow_sql_handler(count=0, digest_rows=500, slow_queries="0"))

    assert check.metrics["慢SQL"] == "无"
    assert check.messages == ["未配置主从复制"]


def test_mysql_slow_detail_with_saturated_table_notes_incomplete_collection():
    """有明细但 digest 表已满：明细照旧渲染，**指标值本身**也要带出折叠条数。

    只写进 messages 是不够的：`_db_notes` 对 ok 实例不渲染 messages，于是"采集不完整"
    在报告里根本看不见（评审发现）。折叠条数必须进 `metrics["慢SQL"]`。
    """
    handler = _slow_sql_handler(
        count=3,
        rows=[_slow_sql_row("SELECT * FROM orders WHERE status = ?",
                            avg_ps=2.0e12, max_ps=4.2e12)],
        digest_rows=10000, folded_statements=88, digest_lost="88",
    )
    check = _run_slow_sql(handler)

    assert check.metrics["慢SQL"] == "3 条（最慢 4.2s，另有 88 条被折叠，近 7 天）"
    assert any("digest 表已满" in m for m in check.messages)


def test_mysql_slow_unusable_threshold_with_counter_reports_unavailable():
    """阈值不可用（读不到 / 为 0）时，计数器的 2616 条不能与「无」并排出现。

    `long_query_time` 为 0 时 `Slow_queries` 会计入**所有**语句，与兜底阈值（1.0s）口径不同：
    既不能断言「无慢 SQL」（报告里「慢SQL 无 · 慢查询计数 2616」自相矛盾），也不能说
    「有 2616 条慢 SQL」，只能如实写「明细不可得」并说明原因。
    """
    for threshold in (None, "0.000000"):
        check = _run_slow_sql(_slow_sql_handler(
            threshold=threshold, count=0, digest_rows=500, slow_queries="2616",
        ))

        assert check.metrics["慢SQL"].startswith("明细不可得"), check.metrics["慢SQL"]
        assert "2616" in check.metrics["慢SQL"]
        assert any("2616" in m for m in check.messages)


def test_mysql_slow_unavailable_reaches_report_html():
    """采集 → 展示的接缝：digest 表满时报告卡片必须写「明细不可得」，不能写「无」。

    这次改动的两个提交分别落在采集侧与展示侧，单侧用例都过、接缝却可能说错话——
    所以钉一条真接缝用例（假驱动 → DbCheck → render_html）。
    """
    from iims_server.core.db_models import DbInspectionReport
    from iims_server.core.models import InspectionReport
    from iims_server.core.report import render_html

    check = _run_slow_sql(_slow_sql_handler(
        count=0, digest_rows=10000, folded_statements=2616,
        folded_max_ps=3.2e12, digest_lost="2616", slow_queries="2616",
    ))
    now = datetime(2026, 9, 30, 10, 0)
    html = render_html(
        InspectionReport(started_at=now, checks=[]),
        db_report=DbInspectionReport(started_at=now, checks=[check]),
    )

    # 「明细不可得（…）」很长 → 走整行的 colspan 单元格；关键是**不能**是「无」
    assert '<th>慢SQL</th><td colspan="3">明细不可得' in html
    assert "<th>慢SQL</th><td>无</td>" not in html
    assert "慢查询计数</th><td>2616</td>" in html


def test_mysql_slow_counter_written_after_slow_sql_metric():
    """「慢查询计数」仍排在「慢SQL」之后（既有展示顺序不能被打乱）。"""
    check = _run_slow_sql(_slow_sql_handler(count=3, digest_rows=100))

    keys = list(check.metrics)
    assert keys[-2:] == ["慢SQL", "慢查询计数"]


def test_mysql_slow_sql_hits_warn_but_keep_ok():
    """慢 SQL 是**性能**问题（不是容量），不写 ``warnings``（容量预警徽标口径专用）。

    历史口径会把"存在 N 条慢 SQL…"写进 warnings，结果让 ``has_warning()=True`` →
    徽标显示「容量预警」——语义错配。修后：metrics["慢SQL"] + slow_queries 已能完整
    表达慢 SQL，``warnings`` 只给真正的容量/资源紧张（连接数 / 内存 / BE 可用率）。
    卡片底部的"存在 N 条慢 SQL…"由 `_db_slow_sql_note` 现生成（不依赖 warnings）。
    """
    handler = _slow_sql_handler(
        count=3,
        rows=[_slow_sql_row(
            "SELECT * FROM orders WHERE status = ?",
            avg_ps=2.0e12, max_ps=4.2e12,
        )],
    )
    check = _run_slow_sql(handler)

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "3 条（最慢 4.2s，近 7 天）"
    # 关键改动：warnings 不再有慢 SQL 文案——徽标不再误判为「容量预警」
    assert check.warnings == []
    # 详情模型：一行完整明细（慢 SQL 信息仍在这里）
    assert check.has_slow_queries() is True
    assert len(check.slow_queries) == 1


def test_mysql_slow_sql_uses_instance_long_query_time():
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(threshold="0.500000", count=0)(sql, params)

    _run_slow_sql(handler)

    limits = [p for (s, p) in seen if "events_statements_summary_by_digest" in s.lower()]
    assert limits and limits[0][0] == 0.5e12


def test_mysql_slow_sql_subsecond_uses_milliseconds():
    handler = _slow_sql_handler(
        count=1,
        rows=[_slow_sql_row("SELECT 1", avg_ps=1.0e11, max_ps=3.5e11)],
    )
    check = _run_slow_sql(handler)

    assert check.metrics["慢SQL"] == "1 条（最慢 350ms，近 7 天）"
    # 慢 SQL 不再写 warnings（容量预警口径专用），毫秒格式化只在 metrics 里
    assert check.warnings == []
    # 平均耗时走毫秒显示：100ms
    assert check.slow_queries[0].avg_ms == 100.0
    assert check.slow_queries[0].max_ms == 350.0


def test_mysql_slow_sql_unreadable_threshold_falls_back():
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(threshold=None, count=0)(sql, params)

    _run_slow_sql(handler)

    limits = [p for (s, p) in seen if "events_statements_summary_by_digest" in s.lower()]
    scan_params = limits[0]
    assert scan_params[0] == DB_SLOW_SQL_DEFAULT_SECONDS * 1e12
    assert isinstance(scan_params[1], str) and "00:00:00" in scan_params[1], (
        "scan 查询第二个参数应是窗口起点（自然日 00:00:00）"
    )


# ---------- MySQL 慢 SQL TopN 明细 ----------


def test_mysql_slow_sql_excludes_transaction_control_templates():
    """事务控制语句（COMMIT / START TRANSACTION 等）不进计数与明细。

    现场实例：COMMIT 执行 1669 万次、最慢 32.1s，靠 MAX_TIMER_WAIT 累计口径
    长期霸榜 TopN——它们不是业务查询（无法建索引 / 改写），必须在**两条** digest
    查询里一并排除：只排明细不排计数，会出现「慢SQL N 条」与明细条数不一致。
    参数位置不能错位：排除子句是内联字面量，阈值 / 窗口起点 / 条数上限仍按
    原顺序占位（既有用例按位置断言参数）。
    """
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(
            count=2,
            rows=[_slow_sql_row("SELECT * FROM orders WHERE status = ?",
                                avg_ps=2.0e12, max_ps=4.2e12)],
        )(sql, params)

    check = _run_slow_sql(handler)

    digest_calls = [
        s for (s, _p) in seen
        if "events_statements_summary_by_digest" in s.lower()
    ]
    assert digest_calls, "应发起 digest 查询"
    for sql_text in digest_calls:
        assert "digest_text not in ('commit', 'start transaction', 'begin', 'rollback')" \
            in " ".join(sql_text.lower().split()), (
            f"计数与明细查询都必须携带排除子句：{sql_text}"
        )
    # 明细参数顺序不变：阈值、窗口起点、条数上限（排除子句不占位）
    detail_calls = [
        (s, p) for (s, p) in seen
        if "events_statements_summary_by_digest" in s.lower()
        and "count(*)" not in s.lower()
    ]
    assert detail_calls and len(detail_calls[0][1]) == 3, "排除子句不得新增占位符"
    # 采集侧不返回排除模板，明细自然只有业务 SQL
    assert [e.sql_template for e in check.slow_queries] == [
        "SELECT * FROM orders WHERE status = ?"
    ]


def test_mysql_slow_sql_topn_detail_fields():
    handler = _slow_sql_handler(
        count=5,
        rows=[_slow_sql_row(
            "SELECT * FROM orders WHERE status = ?",
            schema="appdb", count=12, avg_ps=2.0e12, max_ps=4.2e12,
            examined=120000, sent=3, first_seen="2026-09-01 08:30:00",
        )],
    )
    check = _run_slow_sql(handler)

    assert len(check.slow_queries) == 1
    entry = check.slow_queries[0]
    assert entry.sql_template == "SELECT * FROM orders WHERE status = ?"
    assert entry.schema == "appdb"
    assert entry.count == 12
    assert entry.avg_ms == 2000.0
    assert entry.max_ms == 4200.0
    assert entry.rows_examined == 120000
    assert entry.rows_sent == 3
    assert entry.first_seen == datetime(2026, 9, 1, 8, 30, 0)


def test_mysql_slow_sql_topn_limit_and_order_passed_to_db():
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(
            count=2,
            rows=[
                _slow_sql_row("SELECT slow_a", avg_ps=3.0e12, max_ps=5.0e12),
                _slow_sql_row("SELECT slow_b", avg_ps=2.0e12, max_ps=6.0e12),
            ],
        )(sql, params)

    check = _run_slow_sql(handler)

    detail_calls = [
        (s, p) for (s, p) in seen
        if "events_statements_summary_by_digest" in s.lower() and "count(*)" not in s.lower()
    ]
    assert detail_calls, "应发起明细查询"
    sql, params = detail_calls[0]
    assert "order by avg_timer_wait desc" in sql.lower(), "应按平均耗时降序"
    # 参数依次为阈值、窗口起点与条数上限
    assert params[0] == 1.0e12
    assert isinstance(params[1], str) and "00:00:00" in params[1]
    assert params[2] == DB_SLOW_SQL_TOP_N
    assert "last_seen >= " in sql.lower(), "窗口过滤（LAST_SEEN 下界）必须下推到 SQL"
    # 顺序保持数据库返回顺序（平均耗时降序）
    assert [e.sql_template for e in check.slow_queries] == ["SELECT slow_a", "SELECT slow_b"]


def test_mysql_slow_sql_topn_zero_limit_skips_detail_query():
    seen: list = []

    def handler(sql, params):
        seen.append(str(sql))
        return _slow_sql_handler(count=8)(sql, params)

    monkeypatch_target = None
    import iims_server.core.db_checkers as db_checkers_mod

    monkeypatch_target = db_checkers_mod.DB_SLOW_SQL_TOP_N
    try:
        db_checkers_mod.DB_SLOW_SQL_TOP_N = 0
        check = _run_slow_sql(handler)
    finally:
        db_checkers_mod.DB_SLOW_SQL_TOP_N = monkeypatch_target

    assert check.is_ok()
    # 汇总仍在，明细为空
    assert check.metrics["慢SQL"] == "8 条（最慢 未知，近 7 天）"
    assert check.slow_queries == []
    detail_calls = [
        s for s in seen
        if "events_statements_summary_by_digest" in s.lower() and "count(*)" not in s.lower()
    ]
    assert detail_calls == [], "TOP_N=0 时不应发起明细查询"


def test_mysql_slow_sql_entry_skips_malformed_rows():
    handler = _slow_sql_handler(
        count=2,
        rows=[
            ("SELECT only_two_columns", 1.0),  # 列数不足 → 跳过
            _slow_sql_row("SELECT good", avg_ps=1.0e12, max_ps=2.0e12),
        ],
    )
    check = _run_slow_sql(handler)

    assert [e.sql_template for e in check.slow_queries] == ["SELECT good"]
    # 慢 SQL 不再写 warnings（容量预警口径专用）；malformed 时只剩一条 entry，
    # 因此也不需要"最慢模板"出现在说明里——仅 metrics["慢SQL"] 仍带"最慢 2s"。
    assert check.warnings == []


def test_mysql_slow_sql_entry_tolerates_null_cells():
    handler = _slow_sql_handler(
        count=1,
        rows=[(None, None, None, None, None, None, None, None)],
    )
    check = _run_slow_sql(handler)

    # 全 NULL 行不应崩溃；模板与库名为空、数值回落 0
    assert len(check.slow_queries) == 1
    entry = check.slow_queries[0]
    assert entry.sql_template == ""
    assert entry.schema == ""
    assert entry.count == 0
    assert entry.avg_ms == 0.0
    assert entry.first_seen is None


def test_mysql_slow_sql_long_template_is_truncated():
    handler = _slow_sql_handler(
        count=1,
        rows=[_slow_sql_row("SELECT " + "col, " * 200 + "x FROM t")],
    )
    check = _run_slow_sql(handler)

    template = check.slow_queries[0].sql_template
    assert len(template) <= 200
    assert template.endswith("…")


def test_mysql_slow_sql_permission_denied_keeps_ok():
    handler = _digest_error_handler(RuntimeError("Access denied; PROCESS required"))
    check = _run_slow_sql(handler)

    assert check.is_ok()
    assert "慢SQL" not in check.metrics
    assert check.slow_queries == []
    assert any("慢 SQL" in m and "查询失败" in m for m in check.messages)


# ---------- Redis ----------


class _FakeRedis:
    def __init__(self, info, ping=True):
        self._info = info
        self._ping = ping
        self.closed = False

    def ping(self):
        return self._ping

    def info(self):
        return dict(self._info)

    def close(self):
        self.closed = True


_REDIS_INFO = {
    "redis_version": "7.2.4",
    "used_memory": 134217728,
    "maxmemory": 536870912,
    "connected_clients": 12,
    "keyspace_hits": 9850,
    "keyspace_misses": 150,
    "db0": "keys=1000,expires=10",
    "db1": "keys=24,expires=0",
}


def test_redis_ok_path(monkeypatch):
    client = _FakeRedis(_REDIS_INFO)
    _install_fake_redis(monkeypatch, lambda **kw: client)

    check = check_db_instance(_inst(kind="redis", port=6379))

    assert check.is_ok()
    assert check.version == "7.2.4"
    assert check.metrics["内存使用"] == "128.0 MB/512.0 MB（25%）"
    assert check.metrics["客户端连接数"] == "12"
    assert check.metrics["键数量"] == "1024"
    assert check.metrics["命中率"] == "98.5%"
    assert check.warnings == []
    assert client.closed is True


def test_redis_memory_warning_keeps_ok(monkeypatch):
    info = dict(_REDIS_INFO, used_memory=966367641, maxmemory=1073741824)
    client = _FakeRedis(info)
    check = check_db_instance(
        _inst(kind="redis"), _connect=lambda instance: client
    )

    assert check.is_ok()
    assert check.metrics["内存使用"] == "921.6 MB/1.0 GB（90%）"
    assert len(check.warnings) == 1
    assert "内存使用率" in check.warnings[0]


def test_redis_no_maxmemory_no_warning(monkeypatch):
    info = dict(_REDIS_INFO, maxmemory=0)
    client = _FakeRedis(info)
    check = check_db_instance(
        _inst(kind="redis"), _connect=lambda instance: client
    )

    assert check.is_ok()
    assert check.metrics["内存使用"] == "128.0 MB"
    assert check.warnings == []


def test_redis_keyspace_supports_nested_dict(monkeypatch):
    info = dict(_REDIS_INFO)
    info.pop("db0")
    info.pop("db1")
    info["db0"] = {"keys": 1000, "expires": 10}
    info["db1"] = {"keys": 24, "expires": 0}
    client = _FakeRedis(info)
    check = check_db_instance(
        _inst(kind="redis"), _connect=lambda instance: client
    )

    assert check.metrics["键数量"] == "1024"


def test_redis_no_requests_omits_hit_rate(monkeypatch):
    info = dict(_REDIS_INFO, keyspace_hits=0, keyspace_misses=0)
    client = _FakeRedis(info)
    check = check_db_instance(
        _inst(kind="redis"), _connect=lambda instance: client
    )

    assert check.is_ok()
    assert "命中率" not in check.metrics


def test_redis_ping_not_pong_fails(monkeypatch):
    client = _FakeRedis(_REDIS_INFO, ping=False)
    check = check_db_instance(
        _inst(kind="redis"), _connect=lambda instance: client
    )

    assert not check.is_ok()
    assert any("PING" in m for m in check.messages)


def test_redis_connection_error_fails(monkeypatch):
    def factory(**kw):
        raise ConnectionRefusedError(61, "Connection refused")

    _install_fake_redis(monkeypatch, factory)
    check = check_db_instance(_inst(kind="redis"))

    assert not check.is_ok()
    assert any("连接被拒绝" in m for m in check.messages)


def test_redis_driver_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "redis", None)
    check = check_db_instance(_inst(kind="redis"))

    assert not check.is_ok()
    assert any("redis" in m.lower() for m in check.messages)


# ---------- Redis 资源指标（累计 CPU / 持久化文件） ----------


def test_redis_reports_cumulative_cpu_and_aof_size():
    info = dict(_REDIS_INFO, used_cpu_sys=11.0, used_cpu_user=3.2,
                aof_current_size=52428800)
    client = _FakeRedis(info)
    check = check_db_instance(_inst(kind="redis"), _connect=lambda instance: client)

    assert check.is_ok()
    # user + sys 的累计秒数（非占用率）
    assert check.metrics["累计 CPU"] == "14秒"
    assert check.metrics["AOF 文件"] == "50.0 MB"


def test_redis_without_aof_falls_back_to_rdb_bgsave():
    info = dict(_REDIS_INFO, rdb_last_bgsave_time_sec=3)
    client = _FakeRedis(info)
    check = check_db_instance(_inst(kind="redis"), _connect=lambda instance: client)

    assert "AOF 文件" not in check.metrics
    assert check.metrics["RDB 保存耗时"] == "3秒"


def test_redis_partial_cpu_info_still_reported():
    """只有一个 CPU 字段时也要展示（老版本可能缺 used_cpu_user）。"""
    info = dict(_REDIS_INFO, used_cpu_sys=5.0)
    client = _FakeRedis(info)
    check = check_db_instance(_inst(kind="redis"), _connect=lambda instance: client)

    assert check.metrics["累计 CPU"] == "5秒"


def test_redis_without_resource_fields_omits_metrics():
    """INFO 无相关字段时不产生指标，也不报错（旧版本兼容）。"""
    client = _FakeRedis(_REDIS_INFO)
    check = check_db_instance(_inst(kind="redis"), _connect=lambda instance: client)

    assert check.is_ok()
    for key in ("累计 CPU", "AOF 文件", "RDB 保存耗时", "剩余磁盘"):
        assert key not in check.metrics


def test_redis_does_not_claim_host_disk_space():
    """Redis 拿不到主机剩余磁盘——不得输出「剩余磁盘」这类会误导的字段。"""
    info = dict(_REDIS_INFO, aof_current_size=1024)
    client = _FakeRedis(info)
    check = check_db_instance(_inst(kind="redis"), _connect=lambda instance: client)

    assert "剩余磁盘" not in check.metrics
    assert "磁盘使用率" not in check.metrics


# ---------- Doris ----------


def _doris_be(*, alive=True, avail=120 * 1024**3, total=200 * 1024**3,
              used_pct=40, cpu_cores=16, mem_used=8 * 1024**3):
    """构造一行 SHOW BACKENDS 结果（真实结构为字典：列名 → 值）。"""
    return {
        "BackendId": 10001,
        "Host": "10.0.0.11",
        "Alive": alive,
        "AvailCapacity": avail,
        "TotalCapacity": total,
        "UsedPct": used_pct,
        "CpuCores": cpu_cores,
        "MemUsed": mem_used,
    }


def _doris_fe(*, alive=True):
    """构造一行 SHOW FRONTENDS 结果（字典行）。"""
    return {"Name": "fe1", "Host": "10.0.0.10", "Alive": alive}


def _doris_handler(frontends, backends, capacity=1073741824, capacity_error=None,
                   audit="true", audit_rows=None, audit_error=None, seen=None,
                   statistic_rows=None, statistic_error=None, day_rows=None,
                   log_summary_rows=None, log_summary_error=None,
                   log_reason_rows=None, log_reason_error=None):
    """构造 Doris（MySQL 协议）假处理器。

    audit 为 enable_audit_plugin 的字符串值（None 表示变量不存在/读不到）；
    audit_rows 为审计日志聚合结果行；audit_error 非空时让审计查询抛错；
    statistic_rows 为 SHOW PROC '/statistic' 结果行（None → 空结果，指标静默跳过）；
    statistic_error 非空时让该查询抛错（模拟权限不足等）；seen 传入 list 时
    记录每条 (sql, params)，便于断言下推的参数；day_rows 为按天分布查询的结果行。
    log_summary_rows / log_reason_rows 为日志错误快照的两条 `log_record` 查询的
    结果行（字典行）；对应 `log_*_error` 非空时让该查询抛错。
    """

    def handler(sql, params):
        if seen is not None:
            seen.append((str(sql), params))
        s = " ".join(str(sql).lower().split())
        if s.startswith("select 1"):
            return [(1,)]
        if "version()" in s:
            return [("5.1.0",)]
        if "show frontends" in s:
            return frontends
        if "show backends" in s:
            return backends
        if "show proc" in s:
            if statistic_error is not None:
                raise statistic_error
            return list(statistic_rows or [])
        if "table_rows" in s:
            # 表统计明细查询（2026-11-19）：既有 Doris 用例默认「无表」；专属用例
            # 覆盖这一支。必须在 information_schema.tables 之前——表统计 SQL 同样
            # 含该表名，撞上容量查询的 1 元组兜底行会在解包时 IndexError。
            return []
        if "information_schema.tables" in s:
            if capacity_error is not None:
                raise capacity_error
            return [(capacity,)]
        if "enable_audit_plugin" in s:
            return [] if audit is None else [("enable_audit_plugin", audit)]
        if "group by date(time)" in s and "__internal_schema.audit_log" in s:
            return list(day_rows or [])
        if "__internal_schema.audit_log" in s:
            if audit_error is not None:
                raise audit_error
            return list(audit_rows or [])
        # 日志错误快照（2026-11-13）：原因 SQL 含 REGEXP_REPLACE，概览 SQL 含 COUNT(*)；
        # 原因分支必须在前（它也有 COUNT(*)，按"没有 REGEXP_REPLACE"区分会撞）。
        if "log_record" in s and "regexp_replace" in s:
            if log_reason_error is not None:
                raise log_reason_error
            return list(log_reason_rows or [])
        if "log_record" in s and "count(*)" in s:
            if log_summary_error is not None:
                raise log_summary_error
            return list(log_summary_rows or [])
        raise AssertionError(f"未预期的 SQL: {sql}")

    return handler


def test_doris_ok_path(monkeypatch):
    handler = _doris_handler(
        frontends=[_doris_fe(), _doris_fe()],
        backends=[_doris_be(), _doris_be(), _doris_be()],
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.is_ok()
    assert check.version == "5.1.0"
    assert check.metrics["FE 节点"] == "2/2"
    assert check.metrics["BE 节点"] == "3/3"
    assert check.metrics["数据容量"] == "1.0 GB"
    assert check.warnings == []


def test_doris_backend_ratio_warning_keeps_ok(monkeypatch):
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be(), _doris_be(), _doris_be(), _doris_be(alive=False)],
    )
    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="doris"), _connect=lambda instance: conn
    )

    assert check.is_ok()
    assert check.metrics["BE 节点"] == "3/4"
    assert len(check.warnings) == 1
    assert "BE" in check.warnings[0]


def test_doris_frontend_not_alive_fails(monkeypatch):
    handler = _doris_handler(
        frontends=[_doris_fe(), _doris_fe(alive=False)],
        backends=[_doris_be()],
    )
    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="doris"), _connect=lambda instance: conn
    )

    assert not check.is_ok()
    assert check.metrics["FE 节点"] == "1/2"
    assert any("FE" in m for m in check.messages)


def test_doris_capacity_permission_denied_keeps_ok(monkeypatch):
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
        capacity_error=RuntimeError("denied"),
    )
    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="doris"), _connect=lambda instance: conn
    )

    assert check.is_ok()
    assert "数据容量" not in check.metrics
    assert any("容量" in m for m in check.messages)


def test_doris_driver_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "pymysql", None)
    check = check_db_instance(_inst(kind="doris"))

    assert not check.is_ok()
    assert any("PyMySQL" in m for m in check.messages)


# ---------- Doris 资源指标（磁盘 / 内存 / CPU） ----------


def test_doris_reports_disk_memory_cpu_from_backends():
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[
            _doris_be(avail=120 * 1024**3, used_pct=40, cpu_cores=16,
                      mem_used=8 * 1024**3),
        ],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["剩余磁盘"] == "120.0 GB"
    assert check.metrics["磁盘使用率"] == "40%（单盘最高）"
    assert check.metrics["BE 内存"] == "8.0 GB"
    assert check.metrics["CPU 核心"] == "16"


def test_doris_disk_takes_tightest_backend():
    """多台 BE 时取最紧张的一台（剩余磁盘最小值、使用率最大值）。"""
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[
            _doris_be(avail=120 * 1024**3, used_pct=40),
            _doris_be(avail=9 * 1024**3, used_pct=91),
            _doris_be(avail=50 * 1024**3, used_pct=60),
        ],
    )
    check = _run_doris(handler)

    assert check.metrics["剩余磁盘"] == "9.0 GB（最紧张 / 3 台 BE）"
    assert check.metrics["磁盘使用率"] == "91%（单盘最高）"


def test_doris_be_memory_takes_tightest():
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be(mem_used=8 * 1024**3), _doris_be(mem_used=2 * 1024**3)],
    )
    check = _run_doris(handler)

    assert check.metrics["BE 内存"] == "2.0 GB"


def test_doris_missing_resource_columns_are_tolerated():
    """老版本 SHOW BACKENDS 缺列时不得报错，也不产生对应指标。"""
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[{"BackendId": 1, "Host": "10.0.0.11", "Alive": True}],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["BE 节点"] == "1/1"
    for key in ("剩余磁盘", "磁盘使用率", "BE 内存", "CPU 核心", "BE 回收站"):
        assert key not in check.metrics


def test_doris_no_backends_omits_resource_metrics():
    handler = _doris_handler(frontends=[_doris_fe()], backends=[])
    check = _run_doris(handler)

    assert "剩余磁盘" not in check.metrics
    assert "BE 内存" not in check.metrics


def test_doris_dict_rows_used_for_alive_counting():
    """SHOW BACKENDS 返回字典行（真实结构）时 Alive 统计仍正确。"""
    handler = _doris_handler(
        frontends=[_doris_fe(), _doris_fe(alive=False)],
        backends=[_doris_be(), _doris_be(alive=False), _doris_be()],
    )
    check = _run_doris(handler)

    assert check.metrics["FE 节点"] == "1/2"
    assert check.metrics["BE 节点"] == "2/3"
    # FE 非 Alive → fail
    assert not check.is_ok()


def test_doris_resource_metrics_do_not_add_warnings():
    """资源指标是展示型信息，不引入新的容量预警阈值（保持 ui doc 的阈值集合）。"""
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be(avail=1024**3, used_pct=99)],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.warnings == []


# ---------- Doris 慢 SQL（__internal_schema.audit_log） ----------


def _doris_audit_row(
    digest="abc123",
    *,
    db="appdb",
    template="SELECT * FROM orders WHERE status = ?",
    count=5,
    max_ms=4200,
    scan_rows=120000,
    first="2026-09-12 08:30:00",
    last="2026-09-13 09:00:00",
    enhanced=None,
):
    """构造一行 Doris 审计日志聚合结果（前 8 列与历史查询一致）。

    ``enhanced`` 给 dict 时追加末尾 6 列（avg_ms / return_rows / client_ip /
    cpu_ms / peak_mem / scan_bytes），模拟新版本审计表；不给时保持 8 列，
    用来钉住「老版本 / 假驱动短行」的降级兼容。
    """
    row = (digest, db, template, count, max_ms, scan_rows, first, last)
    if enhanced is None:
        return row
    return row + (
        enhanced.get("avg_ms", 0),
        enhanced.get("return_rows", 0),
        enhanced.get("client_ip", ""),
        enhanced.get("cpu_ms", 0),
        enhanced.get("peak_mem", 0),
        enhanced.get("scan_bytes", 0),
    )


def _run_doris(handler, **overrides):
    conn = _FakeMysqlConn(handler)
    return check_db_instance(
        _inst(kind="doris", port=9030, **overrides), _connect=lambda instance: conn
    )


# ---------- Doris 元组行生产路径（FE Master / 副本健康 / BE 回收站） ----------
#
# 真实 PyMySQL 默认 cursor 返回元组行，必须按 cursor.description 的列名定位。
# 此前的字典行假设让资源指标在生产元组行下整组静默缺失，Alive 统计的布尔扫描
# 兜底也会取错列（IsMaster/Join 排在 Alive 前面）——这组用例把生产路径钉住。


def _doris_fe_tuple(*, alive=True, is_master=False):
    """按 `show frontends` description 顺序的元组行（3.x：Master 行 Role 也是 FOLLOWER）。"""
    return (
        "fe1", "10.0.0.10", 9010, 8030, 9030, "FOLLOWER",
        "true" if is_master else "false", 90001, "true",
        "true" if alive else "false", 10086, "doris-2.1.7",
    )


def _doris_be_tuple(*, alive=True, avail=120 * 1024**3, used_pct=40,
                    mem_used=8 * 1024**3, cpu_cores=16, trash=0):
    """按 `show backends` description 顺序的元组行。"""
    values = {
        "BackendId": 10001, "Host": "10.0.0.11", "SystemDecommission": "false",
        "TabletNum": 5000, "DataUsedCapacity": "80.000 GB", "TrashUsedCapacity": trash,
        "AvailCapacity": avail, "TotalCapacity": 200 * 1024**3, "UsedPct": used_pct,
        "ErrMsg": "", "Alive": "true" if alive else "false", "MemUsed": mem_used,
        "CpuCores": cpu_cores, "Version": "doris-2.1.7",
    }
    order = _FAKE_DESCRIPTIONS["show backends"]
    return tuple(values[name] for name in order)


def _doris_stat_row(db_id, *, tablet=100, healthy=None, unhealthy=None):
    """按 `show proc '/statistic'` description 顺序的元组行（ unhealthy=None 模拟老版本缺列）。"""
    return (db_id, f"db{db_id}", tablet, healthy, unhealthy, 0)


def _doris_stat_total(*, tablet=100, healthy=None, unhealthy=None):
    """结果末尾的 Total 汇总行：DbId 为字符串，求和时必须排除。"""
    return ("Total", "", tablet, healthy, unhealthy, 0)


def test_doris_tuple_rows_parse_master_and_resources():
    handler = _doris_handler(
        frontends=[_doris_fe_tuple(is_master=True), _doris_fe_tuple()],
        backends=[_doris_be_tuple(),
                  _doris_be_tuple(avail=9 * 1024**3, trash=3 * 1024**3)],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["FE 节点"] == "2/2"
    assert check.metrics["FE Master"] == "10.0.0.10"
    assert check.metrics["BE 节点"] == "2/2"
    assert check.metrics["剩余磁盘"] == "9.0 GB（最紧张 / 2 台 BE）"
    assert check.metrics["磁盘使用率"] == "40%（单盘最高）"
    assert check.metrics["BE 内存"] == "8.0 GB"
    assert check.metrics["BE 回收站"] == "3.0 GB"


def test_doris_tuple_alive_counts_alive_column_not_first_boolean():
    """元组行里 Alive 不是第一个布尔列（前面有 IsMaster/Join/SystemDecommission），
    统计必须认 Alive 列本身——一台 Master 掉线 + 一台存活 BE 的组合若取错列即穿帮。"""
    handler = _doris_handler(
        frontends=[_doris_fe_tuple(is_master=True, alive=False), _doris_fe_tuple()],
        backends=[_doris_be_tuple(), _doris_be_tuple(alive=False)],
    )
    check = _run_doris(handler)

    assert not check.is_ok()
    assert check.metrics["FE 节点"] == "1/2"
    assert check.metrics["BE 节点"] == "1/2"


def test_doris_master_missing_fails():
    """0 个 Master（选主失败）是元数据硬故障 → fail，指标写「无」而不是 0。"""
    handler = _doris_handler(
        frontends=[_doris_fe_tuple(), _doris_fe_tuple()],
        backends=[_doris_be_tuple()],
    )
    check = _run_doris(handler)

    assert not check.is_ok()
    assert check.metrics["FE Master"] == "无"
    assert any("Master" in m for m in check.messages)


def test_doris_two_masters_fails_and_role_column_recognized():
    """多个 Master（脑裂）→ fail；Role 列直写 MASTER 的老版本列型也要认出。"""
    order = _FAKE_DESCRIPTIONS["show frontends"]
    values_a = {"Name": "fe1", "Host": "10.0.0.10", "EditLogPort": 9010,
                "HttpPort": 8030, "QueryPort": 9030, "Role": "MASTER",
                "IsMaster": "true", "ClusterId": 1, "Join": "true",
                "Alive": "true", "ReplayedJournalId": 100, "Version": "v"}
    values_b = {**values_a, "Name": "fe2", "Host": "10.0.0.11"}
    handler = _doris_handler(
        frontends=[tuple(values_a[n] for n in order),
                   tuple(values_b[n] for n in order)],
        backends=[_doris_be_tuple()],
    )
    check = _run_doris(handler)

    assert not check.is_ok()
    assert check.metrics["FE Master"] == "10.0.0.10、10.0.0.11"
    assert any("Master" in m and "2 个" in m for m in check.messages)


def test_doris_master_absent_columns_skipped_silently():
    """FE 结果里没有 Role/IsMaster（无法判断）→ 静默跳过，不输出指标也不 fail。"""
    handler = _doris_handler(
        frontends=[_doris_fe(), _doris_fe()],
        backends=[_doris_be()],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert "FE Master" not in check.metrics
    assert check.messages == []


def test_doris_unhealthy_tablet_warning_keeps_ok():
    """UnhealthyTabletNum 汇总 > 0 → 黄标，不改 verdict；Total 汇总行不重复计数。"""
    rows = [
        _doris_stat_row(10002, tablet=60, healthy=58, unhealthy=2),
        _doris_stat_row(10003, tablet=40, healthy=40, unhealthy=0),
        _doris_stat_total(tablet=100, healthy=98, unhealthy=2),
    ]
    handler = _doris_handler(
        frontends=[_doris_fe_tuple(is_master=True)], backends=[_doris_be_tuple()],
        statistic_rows=rows,
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["不健康 Tablet"] == "2（共 100）"
    assert check.warnings == ["Doris 存在 2 个不健康 Tablet（副本缺失或补齐中），"
                              "请结合 BE 存活状态检查对应库表的副本补齐进度"]


def test_doris_unhealthy_derived_from_healthy_column():
    """老版本列型：UnhealthyTabletNum 缺失（NULL）时用 TabletNum - HealthyNum 派生。"""
    rows = [
        _doris_stat_row(1, tablet=10, healthy=8),
        _doris_stat_total(tablet=10, healthy=8),
    ]
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()], statistic_rows=rows,
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["不健康 Tablet"] == "2（共 10）"


def test_doris_statistic_without_health_columns_skipped():
    """3.x 列型（只有 TableNum/ReplicaNum 等，无健康列）→ 指标不输出，不冒充 0。"""
    rows = [
        {"DbId": 10002, "DbName": "db1", "TableNum": 4, "PartitionNum": 12,
         "IndexNum": 12, "TabletNum": 21, "ReplicaNum": 21},
        {"DbId": "Total", "DbName": "", "TableNum": 4, "PartitionNum": 12,
         "IndexNum": 12, "TabletNum": 21, "ReplicaNum": 21},
    ]
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()], statistic_rows=rows,
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert "不健康 Tablet" not in check.metrics
    assert check.warnings == []


def test_doris_statistic_permission_denied_degrades():
    """SHOW PROC 需要 ADMIN_PRIV：权限不足 → 只记 messages，不影响 verdict。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        statistic_error=RuntimeError("denied"),
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert "不健康 Tablet" not in check.metrics
    assert any("副本健康" in m for m in check.messages)


def test_doris_trash_historical_spelling_recognized():
    """回收站列历史拼写 TrashUsedCapCacity（老版本 SHOW BACKENDS）也要解析。"""
    be = _doris_be()
    be["TrashUsedCapCacity"] = 512 * 1024**2
    handler = _doris_handler(frontends=[_doris_fe()], backends=[be])
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["BE 回收站"] == "512.0 MB"


def test_doris_trash_zero_renders_zero_bytes():
    """回收站为 0 是拿得到的正常值（区别于「列缺失不输出」），如实渲染。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be_tuple(trash=0)],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["BE 回收站"] == "0 B"


def test_doris_slow_sql_none_keeps_ok_without_warning():
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()], audit_rows=[]
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "无"
    assert check.slow_queries == []
    assert check.warnings == []


def test_doris_slow_sql_hits_warn_but_keep_ok():
    """Doris 慢 SQL 同样不再写 warnings（容量预警口径专用），见 MySQL 同源说明。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "1 条（最慢 4.2s · 近 7 天）"
    assert check.warnings == []


def test_doris_slow_sql_detail_fields():
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()],
    )
    check = _run_doris(handler)

    assert len(check.slow_queries) == 1
    entry = check.slow_queries[0]
    assert entry.sql_template == "SELECT * FROM orders WHERE status = ?"
    assert entry.schema == "appdb"
    assert entry.count == 5
    assert entry.max_ms == 4200.0
    assert entry.rows_examined == 120000
    # 审计日志不记录返回行数，保持 0（报告以「-」展示）
    assert entry.rows_sent == 0
    # 平均耗时不可得，保持 0；有窗口内首次/最近一次时间
    assert entry.avg_ms == 0.0
    assert entry.first_seen == datetime(2026, 9, 12, 8, 30, 0)
    assert entry.last_seen == datetime(2026, 9, 13, 9, 0, 0)
    assert entry.sources["类型"] == "Doris"
    assert entry.source_label() == "Doris"


def test_doris_slow_sql_query_uses_threshold_window_and_limit():
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()], seen=seen,
    )
    _run_doris(handler)

    calls = [
        (s, p) for (s, p) in seen if "__internal_schema.audit_log" in s.lower()
    ]
    assert calls, "应查询审计日志"
    sql, params = calls[0]
    assert params[0] == DB_SLOW_SQL_DEFAULT_SECONDS * 1000.0, "阈值以毫秒下推"
    assert params[2] == DB_DORIS_SLOW_SQL_TOP_N, "条数上限下推"
    # 窗口起点 = 自然日对齐（今天 00:00 - (7-1) 天），覆盖最近 7 个自然日
    cutoff = datetime.strptime(params[1], "%Y-%m-%d %H:%M:%S")
    expect = datetime.combine(datetime.now().date(), datetime.min.time()) - timedelta(days=6)
    assert cutoff == expect
    # 只统计成功状态的查询，并按最慢耗时降序
    assert "state in ('eof', 'ok')" in sql.lower()
    assert "is_query = 1" in sql.lower()
    assert "order by max_query_time_ms desc" in sql.lower()


def test_doris_slow_sql_window_count_uses_since():
    """传了 since 才多算「本轮窗口执行次数」，且参数顺序是 (since, 阈值, 窗口起点, limit)。"""
    seen: list = []
    row = _doris_audit_row(enhanced={"avg_ms": 1500}) + (40,)
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[row], seen=seen,
    )
    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="doris", port=9030),
        _connect=lambda instance: conn,
        slow_sql_since=datetime(2026, 12, 8, 9, 0, 0),
    )

    calls = [(s, p) for (s, p) in seen if "__internal_schema.audit_log" in s.lower()]
    sql, params = calls[0]
    assert "window_exec_count" in sql
    # 窗口计数列在 SELECT 里，占位符排在 WHERE 的两个之前
    assert params[0] == "2026-12-08 09:00:00"
    assert params[1] == DB_SLOW_SQL_DEFAULT_SECONDS * 1000.0
    assert params[3] == DB_DORIS_SLOW_SQL_TOP_N
    assert check.slow_queries[0].window_count == 40


def test_doris_slow_sql_window_count_absent_without_since():
    """不传 since（桌面 / CLI / 首轮）→ 不算这一列，条目按「不可得」保持 None。"""
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row(enhanced={"avg_ms": 1500})], seen=seen,
    )
    conn = _FakeMysqlConn(handler)
    check = check_db_instance(
        _inst(kind="doris", port=9030), _connect=lambda instance: conn,
    )

    calls = [(s, p) for (s, p) in seen if "__internal_schema.audit_log" in s.lower()]
    sql, _params = calls[0]
    assert "window_exec_count" not in sql
    assert check.slow_queries[0].window_count is None


def test_doris_slow_sql_uses_injected_now_for_window():
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[], seen=seen,
    )
    check_db_instance(
        _inst(kind="doris", port=9030),
        now=datetime(2026, 9, 13, 12, 0, 0),
        _connect=lambda instance: _FakeMysqlConn(handler),
    )

    calls = [(s, p) for (s, p) in seen if "__internal_schema.audit_log" in s.lower()]
    # 自然日对齐（2026-11-22 窗口口径）：近 7 天 = 9/07 00:00 起（覆盖 9/07–9/13 七个自然日）
    assert calls and calls[0][1][1] == "2026-09-07 00:00:00"


def test_doris_slow_sql_multiple_entries_sorted_by_max():
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[
            _doris_audit_row("d1", template="SELECT slow_a", max_ms=5000),
            _doris_audit_row("d2", template="SELECT slow_b", max_ms=2000),
        ],
    )
    check = _run_doris(handler)

    assert check.metrics["慢SQL"] == "2 条（最慢 5s · 近 7 天）"  # 默认窗口 7d，label 不变
    # 顺序保持数据库返回顺序
    assert [e.sql_template for e in check.slow_queries] == [
        "SELECT slow_a", "SELECT slow_b",
    ]
    # 慢 SQL 不再写 warnings（容量预警口径专用）；"5s" 在 metrics["慢SQL"] 里
    assert check.warnings == []


def test_doris_slow_sql_audit_disabled_keeps_ok():
    """审计日志未开启：显式预警「明细不可得」，不静默跳过、不影响结论。

    旧行为是不写 metrics 让慢 SQL 分区整段消失，读者会误以为「没有慢 SQL」。
    """
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()], audit="false",
    )
    check = _run_doris(handler)

    from iims_server.core.slow_sql_format import slow_sql_unavailable_note

    assert check.is_ok()
    assert slow_sql_unavailable_note(check.metrics.get("慢SQL")), (
        "报告必须显式说明明细不可得"
    )
    assert "审计日志未开启" in check.metrics["慢SQL"]
    assert check.slow_queries == []
    assert check.warnings == [], "不得污染容量预警徽标口径"
    assert any("审计日志未开启" in m for m in check.messages)
    assert any("enable_audit_plugin" in m for m in check.messages)


def test_doris_slow_sql_audit_variable_missing_still_queries():
    """读不到 enable_audit_plugin（老版本/无权限）时仍应尝试查询。"""
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit=None, audit_rows=[_doris_audit_row()], seen=seen,
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert check.metrics["慢SQL"] == "1 条（最慢 4.2s · 近 7 天）"
    assert any("__internal_schema.audit_log" in s.lower() for (s, _p) in seen)


def test_doris_slow_sql_permission_denied_keeps_ok():
    """审计表不存在/无权限：记 messages，并同样显式说明「明细不可得」。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_error=RuntimeError("Table not found: audit_log"),
    )
    check = _run_doris(handler)

    from iims_server.core.slow_sql_format import slow_sql_unavailable_note

    assert check.is_ok()
    assert slow_sql_unavailable_note(check.metrics.get("慢SQL")), (
        "查询失败也必须说明明细不可得，不能让分区整段消失"
    )
    assert check.slow_queries == []
    assert check.warnings == []
    assert any("慢 SQL" in m and "查询失败" in m for m in check.messages)


def test_doris_slow_sql_entry_skips_malformed_rows():
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[
            ("only-three", "db", "SELECT x"),          # 列数不足 → 跳过
            _doris_audit_row("d9", template="SELECT good", max_ms=1500),
        ],
    )
    check = _run_doris(handler)

    assert [e.sql_template for e in check.slow_queries] == ["SELECT good"]
    assert check.metrics["慢SQL"] == "1 条（最慢 1.5s · 近 7 天）"


def test_doris_slow_sql_entry_tolerates_null_cells():
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[(None, None, None, None, None, None, None, None)],
    )
    check = _run_doris(handler)

    entry = check.slow_queries[0]
    assert entry.sql_template == ""
    assert entry.count == 0
    assert entry.max_ms == 0.0
    assert entry.first_seen is None and entry.last_seen is None


def test_doris_slow_sql_falls_back_to_digest_when_template_empty():
    """stmt 可能被审计长度限制截断/为空，此时用 digest 兜底展示。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row("digest_xyz", template=None)],
    )
    check = _run_doris(handler)

    assert check.slow_queries[0].sql_template == "digest_xyz"


def test_doris_slow_sql_zero_top_n_skips_query():
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()], seen=seen,
    )
    import iims_server.core.db_checkers as db_checkers_mod

    original = db_checkers_mod.DB_DORIS_SLOW_SQL_TOP_N
    try:
        db_checkers_mod.DB_DORIS_SLOW_SQL_TOP_N = 0
        check = _run_doris(handler)
    finally:
        db_checkers_mod.DB_DORIS_SLOW_SQL_TOP_N = original

    assert check.is_ok()
    assert "慢SQL" not in check.metrics
    assert not [
        s for (s, _p) in seen if "__internal_schema.audit_log" in s.lower()
    ], "TOP_N=0 时不应查询审计日志"


def test_doris_slow_sql_query_fixes_digest_fallback_same_row_and_internal_filter():
    """生产实测：sql_digest 171/171 全空 → 171 条慢查询被压成 2 组，
    MAX(stmt) 又把连接池校验语句配着 4865ms 一起报出。

    三处修复必须体现在 SQL 里：digest 空串退到 sql_hash、模板取组内最慢那一行、
    排除 Doris FE 内部列统计采集（is_internal=1）。
    """
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()], seen=seen,
    )
    _run_doris(handler)

    sql = [s for (s, _p) in seen if "__internal_schema.audit_log" in s.lower()][0].lower()
    assert "coalesce(nullif(sql_digest, ''), sql_hash)" in sql, "digest 为空时退到 sql_hash"
    assert "max_by(stmt, query_time)" in sql, "模板须取自最慢那一行，不能用 MAX(stmt)"
    assert "is_internal = 0" in sql, "排除 FE 内部统计采集"
    assert "group by coalesce(nullif(sql_digest, ''), sql_hash), db" in sql, (
        "分组键须与 SELECT 一致，不能退化成按 db 分组"
    )


def test_doris_slow_sql_enhanced_columns_fill_metrics():
    """新版本审计表的增强维度：平均耗时 / 返回行数 / 客户端 / CPU / 内存 / 扫描字节。

    实测这几列填充率分别为 162/171（return_rows）、139/171（client_ip）、
    168/171（cpu）、170/171（peak_memory），旧代码把它们一律当「不可得」。
    """
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row(
            "f8acd602deb36e5bd0b0c322cdb27181",
            db="demo_db",
            template="SELECT COUNT(*) FROM LOG_RECORD WHERE CONTENT LIKE '%N100796%'",
            count=1, max_ms=4865, scan_rows=2127569,
            enhanced={
                "avg_ms": 4865.0,
                "return_rows": 1,
                "client_ip": "203.0.113.34:58709",
                "cpu_ms": 38210,
                "peak_mem": 256 * 1024**2,
                "scan_bytes": 8 * 1024**3,
            },
        )],
    )
    check = _run_doris(handler)
    entry = check.slow_queries[0]

    assert entry.avg_ms == 4865.0
    assert entry.rows_sent == 1
    assert entry.max_ms == 4865.0
    assert entry.sources["类型"] == "Doris"
    assert entry.sources["客户端"] == "203.0.113.34:58709"
    assert entry.sources["CPU 累计"] == "38210 ms"
    assert entry.sources["内存峰值"] == "256.0 MB"
    assert entry.sources["扫描字节"] == "8.0 GB"


def test_doris_slow_sql_short_row_degrades_enhanced_fields():
    """老版本审计表 / 假驱动只返回前 8 列：增强维度按「不可得」降级。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()],
    )
    entry = _run_doris(handler).slow_queries[0]

    assert entry.avg_ms == 0.0
    assert entry.rows_sent == 0
    assert entry.sources == {"类型": "Doris", "来源": "__internal_schema.audit_log"}


def test_doris_slow_sql_zero_enhanced_cells_do_not_write_fake_sources():
    """增强列存在但全为 0 / 空：不许写出「0 ms」「0 B」这类假值。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row(enhanced={})],
    )
    entry = _run_doris(handler).slow_queries[0]

    assert entry.avg_ms == 0.0
    assert entry.rows_sent == 0
    assert not any(
        k in entry.sources for k in ("客户端", "CPU 累计", "内存峰值", "扫描字节")
    )


def test_doris_slow_sql_partial_enhanced_row_does_not_crash():
    """只返回部分增强列（如刚好 9 列）时按固定下标取，不得越界。"""
    row = _doris_audit_row()[:8] + (1500.0,)
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()], audit_rows=[row],
    )
    entry = _run_doris(handler).slow_queries[0]

    assert entry.avg_ms == 1500.0
    assert entry.rows_sent == 0


def test_doris_spike_note_detects_surge():
    """生产实测形状：11-09 业务慢查询 129 次，此前 4 天日均 2.5 次。"""
    from iims_server.core.db_checkers import _doris_spike_note

    rows = [
        ("2026-11-03", 3), ("2026-11-04", 4), ("2026-11-05", 1),
        ("2026-11-06", 2), ("2026-11-09", 129),
    ]
    note = _doris_spike_note(rows)

    assert "11-09" in note
    assert "129 次" in note
    assert "倍" in note


def test_doris_spike_note_ignores_bad_rows_and_small_samples():
    """慢 SQL 明细行（首列是摘要）与低次数小样本都不该判成突增。"""
    from iims_server.core.db_checkers import _doris_spike_note

    assert _doris_spike_note([_doris_audit_row()]) == ""
    assert _doris_spike_note([("2026-11-03", 1), ("2026-11-04", 4)]) == ""
    assert _doris_spike_note([]) == ""
    assert _doris_spike_note([("2026-11-04", 10)]) == ""


def test_doris_slow_sql_spike_writes_metric_and_message():
    """按天查询返回突增序列：写展示指标 + messages，不改 verdict / warnings。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()],
        day_rows=[
            ("2026-11-03", 3), ("2026-11-04", 4),
            ("2026-11-05", 1), ("2026-11-09", 129),
        ],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert "慢SQL突增" in check.metrics
    assert "129 次" in check.metrics["慢SQL突增"]
    assert check.warnings == []
    assert any("按天突增" in m for m in check.messages)
    assert len(check.slow_queries) == 1, "突增检测不得影响主明细"


def test_doris_slow_sql_flat_series_has_no_spike_metric():
    """平稳序列不写突增指标，避免日报天天挂一条无用提示。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row()],
        day_rows=[("2026-11-03", 3), ("2026-11-04", 3), ("2026-11-05", 3)],
    )
    check = _run_doris(handler)

    assert check.is_ok()
    assert "慢SQL突增" not in check.metrics


# ---------- 其他 ----------


def test_unsupported_kind_fails():
    check = check_db_instance(_inst(kind="oracle"))

    assert not check.is_ok()
    assert any("不支持" in m for m in check.messages)


def test_public_connect_and_row_helpers_are_exported():
    """服务端要复用连库与取行，所以这三个必须是公开名（不是 `_` 前缀的内部名）：

    `open_mysql_connection` / `row_field` / `cell`。

    三者都是"服务端与 desktop 必须拿到同一份实现"的东西：连库（延迟导入驱动 +
    中文 DbDriverMissingError + `_connect` 注入）、按列名取行（字典或元组都吃得下）、
    按名优先 + 非字典行回退索引（规则只实现一次，见 `cell`）。
    """
    from iims_server.core import db_checkers

    assert "open_mysql_connection" in db_checkers.__all__
    assert "row_field" in db_checkers.__all__
    assert "cell" in db_checkers.__all__
    assert callable(db_checkers.open_mysql_connection)
    assert callable(db_checkers.row_field)
    assert callable(db_checkers.cell)


def test_open_mysql_connection_uses_injected_connect(monkeypatch):
    """`_connect` 注入优先：注入时**连 pymysql 都不碰**（离线测试的全部依据）。

    刻意把 pymysql 换成"一被调用就炸"的假模块（本机装了真驱动）：若哪天短路判断被
    **删掉**，这里会立刻 `AssertionError`，而不是去连真实的 10.0.0.1 —— 那会违反
    AGENTS §2 第 2 条：测试与冒烟绝不发真实网络请求。

    注意本用例的**射程**：假模块只在"被调用 connect"时发作，所以它证明的是
    "不会真的去连"，**不**证明"连 import 都没发生"——把短路挪到 `import pymysql`
    之后仍会绿（此时没有网络请求，只是多一次 import）。
    """
    from iims_server.core import db_checkers

    def _boom(**_kwargs):
        raise AssertionError("注入 `_connect` 时不应触碰 pymysql")

    _install_fake_pymysql(monkeypatch, _boom)
    instance = _inst(kind="mysql")
    sentinel = object()
    seen = []

    got = db_checkers.open_mysql_connection(
        instance, lambda item: (seen.append(item), sentinel)[1]
    )

    assert got is sentinel
    assert len(seen) == 1 and seen[0] is instance   # 连接工厂必须拿到 instance 本身


def test_row_field_accepts_dict_rows_and_rejects_tuple_rows():
    """字典行按列名取值（大小写不敏感）；元组行返回 None，由调用方回退到位置索引。"""
    from iims_server.core import db_checkers

    assert db_checkers.row_field({"SCHEMA_NAME": "db1"}, "schema_name") == "db1"
    assert db_checkers.row_field({"schema_name": "db1"}, "SCHEMA_NAME") == "db1"
    assert db_checkers.row_field(("db1",), "SCHEMA_NAME") is None
    assert db_checkers.row_field({"schema_name": None}, "SCHEMA_NAME") is None


def test_cell_falls_back_to_position_only_for_non_dict_rows():
    """回退规则只有一条：**非字典行**才按下标取；字典行绝不回退。"""
    from iims_server.core import db_checkers

    assert db_checkers.cell({"SCHEMA_NAME": "db1"}, 0, "SCHEMA_NAME") == "db1"
    assert db_checkers.cell(("db1",), 0, "SCHEMA_NAME") == "db1"      # 元组行回退
    assert db_checkers.cell(["db1"], 0, "SCHEMA_NAME") == "db1"       # 非 tuple 的序列同样回退
    assert db_checkers.cell(("db1",), 5, "SCHEMA_NAME") is None       # 越界 → None，不抛
    # 字典行**绝不**回退：列不存在、值为 NULL、行根本不是序列，都安静返回 None
    assert db_checkers.cell({"OTHER": 1}, 0, "SCHEMA_NAME") is None
    assert db_checkers.cell({"SCHEMA_NAME": None}, 0, "SCHEMA_NAME") is None
    assert db_checkers.cell(None, 0, "SCHEMA_NAME") is None


def test_row_field_edge_shapes_return_none_without_raising():
    """非字典行型一律安静返回 None（契约是安全的，但要被钉住）。"""
    from iims_server.core import db_checkers

    assert db_checkers.row_field({}, "SCHEMA_NAME") is None
    assert db_checkers.row_field(["db1"], "SCHEMA_NAME") is None      # 非 tuple 的序列
    assert db_checkers.row_field(None, "SCHEMA_NAME") is None
    assert db_checkers.row_field(42, "SCHEMA_NAME") is None


def test_open_mysql_connection_raises_chinese_error_without_driver(monkeypatch):
    """公开入口的"驱动缺失"契约：中文、可操作、且是 `DbDriverMissingError`。

    服务端会**直接**调这个公开函数，所以这条契约要在公开层被钉住，
    而不是只靠经 `check_db_instance` 的间接覆盖。
    """
    from iims_server.core import db_checkers

    monkeypatch.setitem(sys.modules, "pymysql", None)   # None ⇒ import 时抛 ImportError
    with pytest.raises(db_checkers.DbDriverMissingError, match="未安装 PyMySQL 驱动"):
        db_checkers.open_mysql_connection(_inst(kind="mysql"))


# ---------- Doris 日志错误快照采集（2026-11-13） ----------
#
# 本节用例逐个用 monkeypatch 打开 `config.DB_LOG_ERROR_ENABLED`——模块级 autouse
# fixture 把它默认关掉（见文件头），既有 250+ 用例不受影响。


def _log_error_enabled(monkeypatch):
    from iims_server.core import config as cfg
    monkeypatch.setattr(cfg, "DB_LOG_ERROR_ENABLED", True)


def _log_summary_row(total=827876, error=784, warn=43, sources=46):
    return {"total": total, "error_cnt": error, "warn_cnt": warn, "error_sources": sources}


def test_doris_log_error_snapshot_ok_path(monkeypatch):
    """概览 + 原因都成功 → LogErrorEntry 入 DbCheck.log_errors，指标一句话汇总。"""
    _log_error_enabled(monkeypatch)
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
        log_summary_rows=[_log_summary_row()],
        log_reason_rows=[
            {"reason": "Call API failure: <UUID> timeout", "cnt": 300,
             "first_seen": "2026-11-13 01:02:03", "last_seen": "2026-11-13 09:00:00",
             "sample_source": "com.a.b"},
        ],
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.is_ok()
    assert check.messages == []            # 采集失败才写 messages；成功一条都不该有
    assert len(check.log_errors) == 1
    entry = check.log_errors[0]
    assert entry.gen_day == datetime.now().strftime("%Y%m%d")
    assert entry.total_count == 827876 and entry.error_count == 784
    assert entry.warn_count == 43 and entry.affected_apps == 46
    assert entry.error_rate is not None and entry.error_rate > 0
    assert len(entry.reasons) == 1
    assert entry.reasons[0]["reason"].startswith("Call API failure")
    assert "ERROR 784 / WARN 43" in check.metrics["日志错误"]


def test_doris_log_error_reasons_fail_keeps_entry(monkeypatch):
    """部分失败：原因查询炸 → 条目照产（reasons 空）、messages 有具体原因。

    「概览成功、原因失败」不该让整个快照消失——KPI 还有用。"""
    _log_error_enabled(monkeypatch)
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
        log_summary_rows=[_log_summary_row()],
        log_reason_error=RuntimeError("Could not compile regexp pattern"),
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.is_ok()                    # 采集失败不影响巡检结论
    assert len(check.log_errors) == 1
    assert check.log_errors[0].reasons == []
    assert check.log_errors[0].error_count == 784
    assert any("日志错误原因查询失败" in m for m in check.messages)
    assert "原因明细不可得" in check.metrics["日志错误"]


def test_doris_log_error_summary_fail_no_entry(monkeypatch):
    """概览失败 → 无条目、无指标，只有 messages；不影响 verdict。"""
    _log_error_enabled(monkeypatch)
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
        log_summary_error=RuntimeError("connection reset"),
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.is_ok()
    assert check.log_errors == []
    assert "日志错误" not in check.metrics
    assert any("日志错误概览查询失败" in m for m in check.messages)


def test_doris_log_error_disabled_by_default(monkeypatch):
    """配置关闭（本文件的默认态）→ 不查库、不写指标、不写消息。"""
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.log_errors == []
    assert "日志错误" not in check.metrics
    assert check.messages == []


def test_doris_log_error_summary_zero_rows_is_not_zero(monkeypatch):
    """聚合 SQL 意外返回零行 → 按不可得处理（messages），绝不冒充 0。"""
    _log_error_enabled(monkeypatch)
    handler = _doris_handler(
        frontends=[_doris_fe()],
        backends=[_doris_be()],
        log_summary_rows=[],                 # 无 GROUP BY 的聚合不该零行，真遇到就是异常
    )
    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)

    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.log_errors == []
    assert "日志错误" not in check.metrics
    assert any("零行" in m for m in check.messages)


# ---------- check_db_connectivity（Web 表单「测试连通性」，只连不采） ----------


def test_connectivity_mysql_ok():
    """MySQL 连通性：建连 + SELECT VERSION() 即 ok；不跑任何巡检指标、连接已关闭。"""
    conn = _FakeMysqlConn(_mysql_handler)
    result = check_db_connectivity(_inst(kind="mysql"), _connect=lambda instance: conn)

    assert result.verdict == "ok"
    assert result.version == "8.0.36"
    assert result.messages == []
    assert result.elapsed_ms is not None and result.elapsed_ms >= 0
    assert conn.closed is True


def test_connectivity_doris_ok():
    """Doris 复用 MySQL 协议路径（与 open_mysql_connection 同一份实现）。"""
    conn = _FakeMysqlConn(_mysql_handler)
    result = check_db_connectivity(
        _inst(kind="doris", port=9030), _connect=lambda instance: conn
    )

    assert result.verdict == "ok"
    assert result.version == "8.0.36"
    assert conn.closed is True


def test_connectivity_redis_ok_and_closed():
    """Redis 连通性：PING 返回 PONG 即 ok，版本 best-effort；客户端已关闭。"""
    client = _FakeRedis(_REDIS_INFO)
    result = check_db_connectivity(_inst(kind="redis"), _connect=lambda instance: client)

    assert result.verdict == "ok"
    assert result.version == "7.2.4"
    assert result.messages == []
    assert client.closed is True


def test_connectivity_redis_ping_false_fails():
    """PING 未返回 PONG → fail（与巡检同一句中文）。"""
    client = _FakeRedis(_REDIS_INFO, ping=False)
    result = check_db_connectivity(_inst(kind="redis"), _connect=lambda instance: client)

    assert result.verdict == "fail"
    assert any("PING" in m for m in result.messages)
    assert client.closed is True


def test_connectivity_redis_info_failure_still_ok():
    """info() 拿不到版本不影响结论——PING 已证明连通（best-effort）。"""
    client = _FakeRedis(_REDIS_INFO)

    def _boom():
        raise RuntimeError("info boom")

    client.info = _boom
    result = check_db_connectivity(_inst(kind="redis"), _connect=lambda instance: client)

    assert result.verdict == "ok"
    assert result.version == ""


def test_connectivity_connection_error_is_chinese_fail():
    """连接异常 → 中文 fail（与巡检共用 _describe_error 描述链，绝不 500）。"""
    def boom(instance):
        raise ConnectionRefusedError(61, "Connection refused")

    result = check_db_connectivity(_inst(kind="mysql"), _connect=boom)

    assert result.verdict == "fail"
    assert result.messages and result.version == ""


def test_connectivity_mysql_driver_missing(monkeypatch):
    """驱动未装 → 沿用 DbDriverMissingError 的可操作安装文案。"""
    monkeypatch.setitem(sys.modules, "pymysql", None)
    result = check_db_connectivity(_inst(kind="mysql"))

    assert result.verdict == "fail"
    assert any("PyMySQL" in m for m in result.messages)


def test_connectivity_unknown_kind_fails():
    """未知类型 → 中文 fail（不碰网络）。"""
    result = check_db_connectivity(_inst(kind="pg", port=5432))

    assert result.verdict == "fail"
    assert any("不支持的数据库类型" in m for m in result.messages)


# ---------- 表记录数与存储空间统计（2026-11-19） ----------


def _table_stats_handler(rows):
    """表统计明细查询返回给定行（其余语句走共享 handler）。

    行形状 = (TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH[, DATA_FREE])，
    与 ``_TABLE_STATS_SQL_*`` 的列序严格一致；Doris 用例传 4 列行（无碎片列）。
    """

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "table_rows" in s:
            return list(rows)
        return _mysql_handler(sql, params)

    return handler


def _run_table_stats(handler, **overrides):
    conn = _FakeMysqlConn(handler)
    return check_db_instance(_inst(**overrides), _connect=lambda instance: conn)


def test_mysql_table_stats_ok_path():
    """全可得：汇总四数字正确；碎片 0 是真实测量值，行数/碎片 NULL 保持 None。"""
    rows = [
        ("t_orders", 300, 2 * 1024**3, 20 * 1024**2, 0),
        ("t_users", 150, 1024**3, 10 * 1024**2, 4 * 1024**2),
        ("t_logs", None, 512 * 1024**2, 0, None),  # 行数与碎片都取不到
    ]
    check = _run_table_stats(_table_stats_handler(rows), kind="mysql")

    assert check.is_ok()
    assert check.metrics["表统计"] == (
        "3 张表 · 约 450 行 · 数据 3.5 GB + 索引 30.0 MB · 共 3.5 GB"
    )
    assert check.table_stats_total == 3
    assert len(check.table_stats) == 3
    orders = check.table_stats[0]
    assert orders.table_name == "t_orders"
    assert orders.table_rows == 300
    assert orders.data_bytes == 2 * 1024**3
    assert orders.index_bytes == 20 * 1024**2
    assert orders.data_free_bytes == 0  # 0 是真实测量值，不得写成 None
    logs = check.table_stats[2]
    assert logs.table_rows is None      # NULL 保持 None，绝不 0 冒充（AGENTS §4.3）
    assert logs.data_free_bytes is None


def test_mysql_table_stats_metrics_key_follows_capacity():
    """「表统计」紧跟「数据容量」——保序 dict 的展示顺序钉住（提示词挂点口径）。"""
    check = _run_table_stats(_table_stats_handler([("t1", 1, 1024, 0, 0)]), kind="mysql")

    keys = list(check.metrics)
    assert keys[keys.index("数据容量") + 1] == "表统计"


def test_mysql_table_stats_topn_sliced_by_total_desc():
    """TopN 截断：表总数 25 > TopN(20) → 明细 20 条、总数字段仍记 25。"""
    rows = [
        (f"t{i:02d}", 100 + i, (100 - i) * 1024**2, 0, 0)  # 数据空间递减 → 顺序稳定
        for i in range(25)
    ]
    check = _run_table_stats(_table_stats_handler(rows), kind="mysql")

    assert DB_TABLE_STATS_TOP_N == 20  # 提示词 D3 拍板值
    assert check.table_stats_total == 25
    assert len(check.table_stats) == DB_TABLE_STATS_TOP_N
    assert check.table_stats[0].table_name == "t00"  # 最大者在前（SQL 降序保证）


def test_mysql_table_stats_query_failure_degrades():
    """查询失败 → 单向降级：messages 记原因、metrics 显式「明细不可得」、verdict ok。"""

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "table_rows" in s:
            raise RuntimeError("commands out of sync")
        return _mysql_handler(sql, params)

    check = _run_table_stats(handler, kind="mysql")

    assert check.is_ok()
    assert check.metrics["表统计"].startswith("明细不可得")
    assert any(m.startswith("表统计查询失败：") for m in check.messages)
    assert check.table_stats == []
    assert check.table_stats_total is None
    # 其余指标不受影响（单向降级，AGENTS §4 第 2 条）
    assert check.metrics["数据容量"] == "3.2 GB"


def test_mysql_table_stats_no_base_table_is_zero():
    """查询成功但无 BASE TABLE → 「无表」；total=0 是真实测量值（≠未采集 None）。"""
    check = _run_table_stats(_table_stats_handler([]), kind="mysql")

    assert check.metrics["表统计"] == "无表"
    assert check.table_stats == []
    assert check.table_stats_total == 0


def test_mysql_table_stats_pushes_schema_param():
    """实例配置 database → 与 _collect_capacity 同 WHERE 分支下推 schema 参数。"""
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _table_stats_handler([("t1", 1, 1024, 0, 0)])(sql, params)

    check = _run_table_stats(handler, kind="mysql", database="orders_db")

    assert check.metrics["表统计"].startswith("1 张表")
    stat_sqls = [s for (s, p) in seen if "table_rows" in s.lower()]
    assert len(stat_sqls) == 1
    assert "AND TABLE_SCHEMA=%s" in stat_sqls[0]
    upper = stat_sqls[0].upper()
    assert upper.index("TABLE_SCHEMA") < upper.index("ORDER BY")


def test_mysql_table_stats_all_rows_unknown_rows_text():
    """全部行 TABLE_ROWS 为 NULL → 汇总行数写「-」，绝不 0 冒充。"""
    rows = [("t1", None, 1024, 0, 0), ("t2", None, 1024, 0, 0)]
    check = _run_table_stats(_table_stats_handler(rows), kind="mysql")

    assert check.metrics["表统计"] == "2 张表 · 行数 - · 数据 2.0 KB + 索引 0 B · 共 2.0 KB"


def test_doris_table_stats_no_free_column(monkeypatch):
    """Doris：SQL 无 DATA_FREE 列（4 列行）→ 碎片恒 None，汇总与 MySQL 同款。"""
    rows = [
        ("t_visit", 2048, 3 * 1024**3, 100 * 1024**2),
        ("t_bill", None, 1024**3, 50 * 1024**2),
    ]

    def handler(sql, params):
        s = " ".join(str(sql).lower().split())
        if "table_rows" in s:
            return list(rows)
        return _doris_handler(frontends=[_doris_fe()], backends=[_doris_be()])(sql, params)

    conn = _FakeMysqlConn(handler)
    _install_fake_pymysql(monkeypatch, lambda **kw: conn)
    check = check_db_instance(_inst(kind="doris", port=9030))

    assert check.is_ok()
    assert check.metrics["表统计"] == (
        "2 张表 · 约 2,048 行 · 数据 4.0 GB + 索引 150.0 MB · 共 4.1 GB"
    )
    assert check.table_stats_total == 2
    assert all(entry.data_free_bytes is None for entry in check.table_stats)
    assert check.table_stats[0].table_name == "t_visit"


# ---------- 慢 SQL 分析窗口（2026-11-22）：窗口单源 range_window + 自然日对齐 ----------


def test_mysql_window_today_uses_natural_day_cutoff():
    """窗口=今天：LAST_SEEN 过滤的下界是今天 00:00:00（自然日对齐，不是 now-24h）。"""
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(count=0)(sql, params)

    conn = _FakeMysqlConn(handler)
    check_db_instance(
        _inst(kind="mysql"), _connect=lambda instance: conn,
        now=datetime(2026, 11, 22, 10, 30, 0), slow_sql_window="today",
    )
    # count=0 时明细查询不发起；scan 查询同样携带窗口起点（params[1]）
    scan_calls = [
        (s, p) for (s, p) in seen
        if "events_statements_summary_by_digest" in s.lower()
        and "count(*)" in s.lower()
    ]
    assert scan_calls, "应发起 digest 扫描查询"
    assert scan_calls[0][1][1] == "2026-11-22 00:00:00"


def test_mysql_window_unknown_key_falls_back_to_default():
    """未知窗口键回落 DB_SLOW_SQL_WINDOW_DEFAULT（近 7 天），绝不带任意天数进 SQL。"""
    seen: list = []

    def handler(sql, params):
        seen.append((str(sql), params))
        return _slow_sql_handler(count=0)(sql, params)

    conn = _FakeMysqlConn(handler)
    check_db_instance(
        _inst(kind="mysql"), _connect=lambda instance: conn,
        now=datetime(2026, 11, 22, 10, 30, 0), slow_sql_window="365d",
    )
    scan_calls = [
        (s, p) for (s, p) in seen
        if "events_statements_summary_by_digest" in s.lower()
        and "count(*)" in s.lower()
    ]
    expect = "2026-11-16 00:00:00"  # 今天 00:00 - 6 天
    assert scan_calls and scan_calls[0][1][1] == expect


def test_doris_window_30d_cutoff_is_natural_day():
    """窗口=近 30 天：cutoff = 今天 00:00 - 29 天（覆盖 30 个自然日）。"""
    seen: list = []
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row("d1", template="SELECT 1", max_ms=1500)],
        seen=seen,
    )
    check = check_db_instance(
        _inst(kind="doris", port=9030), _connect=lambda instance: _FakeMysqlConn(handler),
        now=datetime(2026, 9, 13, 12, 0, 0), slow_sql_window="30d",
    )
    assert check.metrics["慢SQL"] == "1 条（最慢 1.5s · 近 30 天）"
    calls = [(s, p) for (s, p) in seen if "__internal_schema.audit_log" in s.lower()]
    assert calls and calls[0][1][1] == "2026-08-15 00:00:00"


def test_doris_window_today_has_no_daily_spike():
    """窗口=今天：按天序列只剩 1 天 → 按天突增静默跳过（拿不到不冒充）。"""
    handler = _doris_handler(
        frontends=[_doris_fe()], backends=[_doris_be()],
        audit_rows=[_doris_audit_row("d1", template="SELECT 1", max_ms=1500)],
        day_rows=[("2026-09-13", 40)],
    )
    check = check_db_instance(
        _inst(kind="doris", port=9030), _connect=lambda instance: _FakeMysqlConn(handler),
        now=datetime(2026, 9, 13, 12, 0, 0), slow_sql_window="today",
    )
    assert check.is_ok()
    assert check.metrics["慢SQL"] == "1 条（最慢 1.5s · 今天）"
    assert not any("突增" in value for value in check.metrics.values()), (
        "窗口内仅一天时按天突增不可得，不得伪造"
    )


def test_run_db_inspection_threads_window_to_check_one(monkeypatch):
    """`run_db_inspection(slow_sql_window=…)` 必须把窗口绑定到每个实例的检查调用。"""
    from iims_server.core import db_checkers as mod
    from iims_server.core.db_engine import run_db_inspection

    captured: list = []

    def fake_check(instance, now=None, _connect=None, slow_sql_window=None):
        captured.append(slow_sql_window)
        from iims_server.core.db_models import DbCheck
        return DbCheck(instance=instance, verdict="ok")

    monkeypatch.setattr(mod, "check_db_instance", fake_check)
    report = run_db_inspection(
        [_inst(kind="mysql"), _inst(kind="mysql", host="10.0.0.2")],
        concurrency=2,
        slow_sql_window="30d",
    )
    assert len(report.checks) == 2
    assert captured == ["30d", "30d"], "窗口必须透传给 check_db_instance"
