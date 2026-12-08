"""数据库检查器：按类型直连数据库，采集可用性与基础容量指标。

全部为普通函数，不依赖任何 Qt 符号。驱动（PyMySQL / redis）采用**延迟导入**：
- 未安装时抛出 `DbDriverMissingError`，由 `check_db_instance` 兜底转为中文 `fail`；
- 测试通过 `_connect` 注入或 monkeypatch `pymysql.connect` / `redis.Redis`，
  不依赖真实数据库。

约定（对齐 core/checkers.py）：
- 容量预警写入 `warnings`（人类可读中文句子），**不改变 verdict**（仍算 ok）；
- 部分指标查询失败只写入 `messages` 并跳过该指标，不影响可用性结论；
- 顶层 `try/except` 兜底：任何异常都转为中文 `messages` 且 `verdict='fail'`。
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime
from typing import NamedTuple

from .config import (
    DB_BE_ALIVE_WARN_RATIO,
    DB_CONN_WARN_RATIO,
    DB_DORIS_SLOW_SQL_SPIKE_MIN_COUNT,
    DB_DORIS_SLOW_SQL_SPIKE_RATIO,
    DB_DORIS_SLOW_SQL_TOP_N,
    DB_LONG_TRX_WARN_SECONDS,
    DB_MEM_WARN_RATIO,
    DB_SLOW_SQL_DEFAULT_SECONDS,
    DB_SLOW_SQL_EXCLUDE_TEMPLATES,
    DB_SLOW_SQL_TOP_N,
    DB_SLOW_SQL_WINDOW_DEFAULT,
    DB_TABLE_STATS_TOP_N,
)
from . import config, db_metrics_history, log_view
from .db_models import DbCheck, DbInstance, LogErrorEntry, SlowSqlEntry, TableStatEntry
from .slow_audit_view import RANGES as SLOW_SQL_WINDOW_RANGES, range_window
from .slow_sql_format import SLOW_SQL_UNAVAILABLE_PREFIX

__all__ = [
    "check_db_instance",
    "check_db_connectivity",
    "DbConnectivityResult",
    "DbDriverMissingError",
    "cell",
    "open_mysql_connection",
    "row_field",
]

#: INFO keyspace 形如 'db0:keys=1000,expires=10' 的条目名
_KEYSPACE_KEY_RE = re.compile(r"db\d+")


class DbDriverMissingError(RuntimeError):
    """数据库驱动未安装（延迟导入失败）。"""


def check_db_instance(
    instance: DbInstance,
    now: datetime | None = None,
    _connect=None,
    slow_sql_window: str | None = None,
    slow_sql_since: datetime | None = None,
) -> DbCheck:
    """对单个数据库巡检执行巡检并给出判定。

    内部按 `instance.kind` 分派到 `_check_mysql` / `_check_redis` / `_check_doris`。
    连接成功即视为可用（verdict='ok'）；容量接近阈值写入 `warnings`，不改变 verdict。

    注入参数 `_connect` 为 `Callable[[DbInstance], connection]`，便于离线测试替换
    真实驱动；`now` 为本次巡检的基准时间（慢 SQL 分析窗口按它对齐自然日，
    不传则取当前时间），同时用于对齐 `checkers.check_target` 的签名。

    `slow_sql_window` 是慢 SQL 分析窗口（`slow_audit_view.RANGES` 闭集键：
    today / 7d / 30d），服务端从 app_setting 现读后传入；None（桌面 / CLI 不传）
    落到 `DB_SLOW_SQL_WINDOW_DEFAULT`（近 7 天）。历史太久的慢 SQL 不在窗口内，
    不作为巡检对象（2026-11-22 窗口口径）。

    `slow_sql_since` 是**上一轮巡检的开始时间**（2026-12-08）：Doris 侧据此多算一列
    「本轮窗口内执行次数」（`SlowSqlEntry.window_count`），供告警侧算「慢 SQL 速率」。
    None（桌面 / CLI / 首轮）＝不算这一列，指标按不可得处理。MySQL 的 summary 表
    只有累计 `COUNT_STAR`，给不出窗口计数，该参数对它无影响。
    """
    start = time.perf_counter()
    # 闭集校验在**入口**做一次：未知键（含 app_setting 被手改的坏值）回落采集默认
    # （近 7 天），绝不让 `parse_range` 的审计页默认（today）漏进来。
    window = (
        slow_sql_window if slow_sql_window in SLOW_SQL_WINDOW_RANGES
        else DB_SLOW_SQL_WINDOW_DEFAULT
    )
    try:
        if instance.kind == "mysql":
            return _check_mysql(instance, start, _connect, now, window)
        if instance.kind == "redis":
            return _check_redis(instance, start, _connect)
        if instance.kind == "doris":
            return _check_doris(instance, start, _connect, now, window, slow_sql_since)
        return DbCheck(
            instance=instance,
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            messages=[f"不支持的数据库类型：{instance.kind}"],
        )
    except DbDriverMissingError as exc:
        return DbCheck(
            instance=instance,
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            messages=[str(exc)],
        )
    except Exception as exc:  # noqa: BLE001 - 兜底：任何异常都转为可读中文
        return DbCheck(
            instance=instance,
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            messages=[_describe_error(exc)],
        )


# ---------- 轻量连通性探测（Web 表单的「测试连通性」按钮） ----------


class DbConnectivityResult(NamedTuple):
    """单次连通性探测的结果（轻量：只连不采，不带任何巡检指标）。

    ``version`` 只在成功且驱动报告了版本时非空；失败路径 ``messages`` 至少一条中文。
    """

    verdict: str  # 'ok' | 'fail'
    elapsed_ms: float
    version: str
    messages: list[str]


def check_db_connectivity(instance: DbInstance, *, _connect=None) -> DbConnectivityResult:
    """对单个数据库实例做一次「只连不采」的即时探测（Web 表单测试按钮专用）。

    与 ``check_db_instance`` 的区别：连接成功 + 一条最小握手（MySQL/Doris
    ``SELECT VERSION()``、Redis ``PING``）即判 ok，**不跑**任何容量 / 慢 SQL
    指标查询——表单按钮要的是秒级反馈。连接与错误描述复用同一份实现
    （``open_mysql_connection`` / ``_open_redis`` / ``_describe_error``），绝不另写一套。

    ``_connect`` 注入参数与 ``check_db_instance`` 同义：离线测试的连接工厂
    （``callable(instance) -> connection``）。
    """
    start = time.perf_counter()
    try:
        if instance.kind == "redis":
            return _connectivity_redis(instance, start, _connect)
        if instance.kind in ("mysql", "doris"):
            return _connectivity_mysql(instance, start, _connect)
        return DbConnectivityResult(
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            version="",
            messages=[f"不支持的数据库类型：{instance.kind}"],
        )
    except DbDriverMissingError as exc:
        return DbConnectivityResult(
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            version="",
            messages=[str(exc)],
        )
    except Exception as exc:  # noqa: BLE001 - 兜底：任何异常都转为可读中文
        return DbConnectivityResult(
            verdict="fail",
            elapsed_ms=_elapsed_ms(start),
            version="",
            messages=[_describe_error(exc)],
        )


def _connectivity_mysql(
    instance: DbInstance, start: float, _connect
) -> DbConnectivityResult:
    """MySQL / Doris 连通性：建连 + ``SELECT VERSION()``（一条语句同时证明连通与拿版本）。"""
    conn = open_mysql_connection(instance, _connect)
    try:
        cur = conn.cursor()
        try:
            version = str(_fetch_scalar(cur, "SELECT VERSION()") or "")
        finally:
            cur.close()
    finally:
        conn.close()
    return DbConnectivityResult(
        verdict="ok", elapsed_ms=_elapsed_ms(start), version=version, messages=[]
    )


def _connectivity_redis(
    instance: DbInstance, start: float, _connect
) -> DbConnectivityResult:
    """Redis 连通性：建连 + ``PING``；版本号 best-effort（拿不到不影响结论）。"""
    client = _open_redis(instance, _connect)
    try:
        if not _is_pong(client.ping()):
            return DbConnectivityResult(
                verdict="fail",
                elapsed_ms=_elapsed_ms(start),
                version="",
                messages=["PING 未返回 PONG，实例不可用"],
            )
        version = ""
        try:
            info = client.info() or {}
            version = str(info.get("redis_version") or "")
        except Exception:  # noqa: BLE001 - 版本拿不到不算失败（PING 已证明连通）
            pass
        return DbConnectivityResult(
            verdict="ok", elapsed_ms=_elapsed_ms(start), version=version, messages=[]
        )
    finally:
        client.close()


# ---------- 连接（延迟导入驱动） ----------


def open_mysql_connection(instance: DbInstance, _connect=None):
    """打开 MySQL/Doris 连接（Doris 复用 MySQL 协议与 PyMySQL 驱动）。

    公开给服务端的结构对比工具复用——连库实现只有这一份。

    ``_connect`` 是**离线测试用的连接工厂**（``callable(instance) -> connection``），
    不是连接对象；传入时不会 import PyMySQL。生产路径不传。
    """
    if _connect is not None:
        return _connect(instance)
    try:
        import pymysql
    except ImportError as exc:
        raise DbDriverMissingError(
            "未安装 PyMySQL 驱动，请先安装：pip install PyMySQL"
        ) from exc
    return pymysql.connect(
        host=instance.host,
        port=int(instance.port),
        user=instance.username or None,
        password=instance.password or None,
        database=instance.database or None,
        connect_timeout=instance.timeout_seconds,
        read_timeout=instance.timeout_seconds,
        write_timeout=instance.timeout_seconds,
    )


def _open_redis(instance: DbInstance, _connect):
    """打开 Redis 客户端。"""
    if _connect is not None:
        return _connect(instance)
    try:
        import redis
    except ImportError as exc:
        raise DbDriverMissingError(
            "未安装 redis 驱动，请先安装：pip install redis"
        ) from exc
    db_raw = str(instance.database).strip()
    db = int(db_raw) if db_raw.isdigit() else 0
    return redis.Redis(
        host=instance.host,
        port=int(instance.port),
        username=instance.username or None,
        password=instance.password or None,
        db=db,
        socket_connect_timeout=instance.timeout_seconds,
        socket_timeout=instance.timeout_seconds,
        decode_responses=True,
    )


# ---------- MySQL ----------


def _check_mysql(
    instance: DbInstance, start: float, _connect, now: datetime | None = None,
    window: str = DB_SLOW_SQL_WINDOW_DEFAULT,
) -> DbCheck:
    conn = open_mysql_connection(instance, _connect)
    try:
        cur = conn.cursor()
        try:
            _fetch_rows(cur, "SELECT 1")
            metrics: dict[str, str] = {}
            prometheus: dict[str, str] = {}
            warnings: list[str] = []
            messages: list[str] = []
            slow_entries: list[SlowSqlEntry] = []
            # SELECT 1 成功（连接已建立）→ 存活指示器固定为 1；
            # 连接失败时走外层异常分支，该 key 自然不出现（fail 路径不输出指标）
            prometheus["mysql_up"] = "1"

            version = _fetch_scalar(cur, "SELECT VERSION()")
            if version is not None:
                metrics["版本"] = str(version)
            _collect_mysql_connections(cur, metrics, prometheus, warnings, messages)
            _collect_mysql_buffer_pool(cur, metrics, messages)
            _collect_mysql_uptime(cur, metrics, messages)
            _collect_capacity(cur, instance, metrics, messages)
            # 表空间统计（2026-11-19）：紧随数据容量之后——metrics 是保序 dict，
            # 「表统计」排「数据容量」后即报告展示顺序（两个容量口径相邻可对照）。
            table_stats, table_stats_total = _collect_table_stats(
                cur, instance, metrics, messages, _TABLE_STATS_SQL_MYSQL
            )
            _collect_mysql_long_trx(cur, metrics, prometheus, warnings, messages)
            # 慢查询计数器**先采**（「明细到底有没有」要用它当证据），但**后写**：
            # 「慢SQL → 慢查询计数 → 慢查询5分钟增量」的展示顺序不能变（既有报告/用例钉着）。
            slow_counter_metrics: dict[str, str] = {}
            slow_counter = _collect_mysql_slow_counter(
                cur, instance, slow_counter_metrics, prometheus, messages, now=now
            )
            _collect_mysql_slow_queries(
                cur, metrics, warnings, messages, slow_entries,
                slow_counter=slow_counter, now=now, window=window,
            )
            metrics.update(slow_counter_metrics)
            slave_failure = _collect_mysql_slave(
                cur, version, metrics, prometheus, messages
            )
        finally:
            cur.close()
        if slave_failure:
            messages.append(slave_failure)
        return DbCheck(
            instance=instance,
            verdict="fail" if slave_failure else "ok",
            elapsed_ms=_elapsed_ms(start),
            version=str(version) if version is not None else None,
            metrics=metrics,
            prometheus_metrics=prometheus,
            warnings=warnings,
            messages=messages,
            slow_queries=slow_entries,
            table_stats=table_stats,
            table_stats_total=table_stats_total,
        )
    finally:
        conn.close()


def _collect_mysql_connections(cur, metrics, prometheus, warnings, messages) -> None:
    """采集连接数：一次查询同时产出「连接数使用率」聚合与两个原子指标。

    Threads_connected 与 max_connections 只查这一次——聚合值与原子值同源，
    既省往返，也不会出现「同一实例同一轮里两个数对不上」。
    """
    def gather():
        threads = _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Threads_connected'")
        maximum = _show_number(cur, "SHOW GLOBAL VARIABLES LIKE 'max_connections'")
        return threads, maximum

    result = _guard(messages, "连接数使用率", gather)
    if not result:
        return
    threads, maximum = result
    if threads is not None:
        prometheus["mysql_global_status_threads_connected"] = str(threads)
    if maximum:
        prometheus["mysql_global_variables_max_connections"] = str(maximum)
    if threads is None or not maximum:
        return
    ratio = threads / maximum
    metrics["连接数使用率"] = f"{threads}/{maximum}（{ratio * 100:.0f}%）"
    if ratio >= DB_CONN_WARN_RATIO:
        warnings.append(f"连接数使用率已达 {ratio * 100:.0f}%，接近上限")


def _collect_mysql_buffer_pool(cur, metrics, messages) -> None:
    """采集 InnoDB 缓冲池占用率（MySQL 侧唯一与「内存」相关的可读指标）。

    MySQL 通过 SQL 协议拿不到主机 CPU / RAM / 磁盘空间，能反映内存压力的只有
    缓冲池：`Innodb_buffer_pool_pages_data / Innodb_buffer_pool_pages_total`。
    它是**实例内部**的内存占用率，不是主机内存使用率——主机级指标需 OS 侧采集
    （不在本设计内），因此报告里对 MySQL 不输出「剩余磁盘」等字段。
    """
    def gather():
        used = _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Innodb_buffer_pool_pages_data'")
        total = _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Innodb_buffer_pool_pages_total'")
        return used, total

    result = _guard(messages, "缓冲池占用", gather)
    if not result:
        return
    used, total = result
    if used is None or not total:
        return
    metrics["缓冲池占用"] = f"{used / total * 100:.0f}%"


def _collect_mysql_uptime(cur, metrics, messages) -> None:
    uptime = _guard(
        messages, "运行时长", lambda: _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Uptime'")
    )
    if uptime is None:
        return
    metrics["运行时长"] = _format_duration(uptime)


#: 主从状态探测的两种方言（MySQL 8.4 起移除旧语句与旧列名别名，见 8.4 适配设计 §2.1）
_REPLICA_PROBE_OLD = ("SHOW SLAVE STATUS", ("Slave_IO_Running", "Slave_SQL_Running", "Seconds_Behind_Master"))
_REPLICA_PROBE_NEW = ("SHOW REPLICA STATUS", ("Replica_IO_Running", "Replica_SQL_Running", "Seconds_Behind_Source"))


def mysql_version_numbers(version: str | None) -> tuple[int, ...] | None:
    """取 VERSION() 串开头的数字段（如 '8.4.6' → (8, 4, 6)）；取不到返回 None。

    后缀（'-log'、'11.4.3-MariaDB'）在首个非数字处截断，比较时只看已取到的段。

    **公开**（2026-11-08 Flink CDC 巡检设计 §5.2）：binlog 保留窗口检查也要按
    VERSION() 选语句（≥ 8.4 用 ``SHOW BINARY LOG STATUS``，其余旧语句）——
    版本判断只有这一份实现，服务端采集器复用它，不许另写。
    """
    if not version:
        return None
    parts: list[int] = []
    for piece in str(version).strip().split("."):
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or None


def _replica_probe_style(version: str | None) -> tuple[str, tuple[str, str, str]]:
    """按 VERSION() 选主从探测方言：MySQL ≥ 8.4 用新语句新列名，其余一律旧方言。

    MariaDB 没有 `SHOW REPLICA STATUS`、8.0 兼容两条语句——两者都走旧语句，
    行为零变化；版本串解析失败也回旧方言，最坏情况是 8.4 上降级为一条
    messages（单向降级），不会误判复制健康。
    """
    text = str(version or "").lower()
    if "mariadb" not in text:
        numbers = mysql_version_numbers(text)
        if numbers is not None and numbers >= (8, 4):
            return _REPLICA_PROBE_NEW
    return _REPLICA_PROBE_OLD


def _collect_mysql_slave(
    cur, version, metrics: dict[str, str], prometheus: dict[str, str], messages: list[str]
) -> str | None:
    """采集主从复制三项；返回「应使 verdict=fail 的中文原因」，无问题返回 None。

    判定（对齐设计 §5.2）：IO 与 SQL 线程都必须为 'Yes'；两者都 Yes 却拿不到延迟
    （NULL）同样视为异常。未配置复制（空结果集）不是故障——不输出任何主从指标，
    只在 messages 记一句说明（与 Doris「审计日志未开启」的降级写法一致），
    不影响 verdict。

    语句与列名按 `version` 分派（8.4 适配设计 §2.1）：MySQL ≥ 8.4 用
    `SHOW REPLICA STATUS` + Replica_* 新列名；prometheus key **保持旧名**——
    它们已进时序，改名会让趋势曲线断档。
    """
    statement, (io_col, sql_col, lag_col) = _replica_probe_style(version)
    rows = _guard(messages, "主从状态", lambda: _fetch_rows(cur, statement))
    if rows is None:
        return None
    if not rows:
        messages.append("未配置主从复制")
        return None
    if len(rows) > 1:
        # 多源复制会返回多行；本次只检查第一个通道（已知限制，见设计 §12）
        messages.append(f"存在 {len(rows)} 个复制通道，仅检查第一个")
    positions = _column_positions(cur)
    row = rows[0]
    io_state = _column_value(row, positions, io_col)
    sql_state = _column_value(row, positions, sql_col)
    lag_raw = _column_value(row, positions, lag_col)
    io_text = str(io_state).strip() if io_state is not None else ""
    sql_text = str(sql_state).strip() if sql_state is not None else ""
    lag = _to_int(lag_raw)

    metrics["主从IO线程"] = io_text or "-"
    metrics["主从SQL线程"] = sql_text or "-"
    # 延迟为 0（完全同步）是最常见的健康值；`_format_seconds(0)` 会渲染成 "0us"
    # （它是为亚秒级慢 SQL 设计的），用在延迟上语义误导，故 0 显式写成 "0s"
    if lag is None:
        metrics["主从延迟"] = "-"
    elif lag <= 0:
        metrics["主从延迟"] = "0s"
    else:
        metrics["主从延迟"] = _format_seconds(lag)
    prometheus["mysql_slave_status_slave_io_running"] = "1" if io_text == "Yes" else "0"
    prometheus["mysql_slave_status_slave_sql_running"] = "1" if sql_text == "Yes" else "0"
    if lag is not None:
        prometheus["mysql_slave_status_seconds_behind_master"] = str(lag)

    if io_text != "Yes":
        return f"主从 IO 线程未运行（{io_text or '未知'}）"
    if sql_text != "Yes":
        return f"主从 SQL 线程未运行（{sql_text or '未知'}）"
    if lag is None:
        return "主从延迟不可读（疑似配置异常）"
    return None


def _collect_mysql_long_trx(
    cur, metrics: dict[str, str], prometheus: dict[str, str],
    warnings: list[str], messages: list[str],
) -> None:
    """采集长事务与回滚段历史队列（8.4 适配设计 §4）：黄标，不改 verdict。

    时长由服务端 `TIMESTAMPDIFF` 计算（避免客户端时钟漂移）；超阈值事务清单一次
    查询取回（服务端过滤，不在客户端全量拉事务）。三条子查询各自降级：任一失败
    只记 messages 跳过该子项，互不影响。
    """
    total = _guard(
        messages, "活动事务数",
        lambda: _to_int(_fetch_scalar(cur, "SELECT COUNT(*) FROM information_schema.innodb_trx")),
    )
    if total is not None:
        prometheus["mysql_innodb_trx_count"] = str(total)

    def gather():
        sql = (
            "SELECT trx_mysql_thread_id, trx_id, "
            "TIMESTAMPDIFF(SECOND, trx_started, NOW()) AS trx_age_seconds "
            "FROM information_schema.innodb_trx "
            "WHERE trx_started < NOW() - INTERVAL %s SECOND"
        )
        rows = _fetch_rows(cur, sql, DB_LONG_TRX_WARN_SECONDS)
        positions = _column_positions(cur)
        longs: list[tuple[int, object]] = []
        for row in rows:
            age = _to_int(_column_value(row, positions, "trx_age_seconds"))
            if age is not None:
                longs.append((age, _column_value(row, positions, "trx_mysql_thread_id")))
        return longs

    longs = _guard(messages, "长事务", gather)
    if longs is not None:
        prometheus["mysql_long_trx_count"] = str(len(longs))
        if longs:
            oldest, thread_id = max(longs, key=lambda item: item[0])
            prometheus["mysql_long_trx_oldest_seconds"] = str(oldest)
            metrics["长事务"] = f"{len(longs)} 个（最老 {_format_duration(oldest)}）"
            warnings.append(
                f"存在 {len(longs)} 个长事务（超过 {DB_LONG_TRX_WARN_SECONDS} 秒）："
                f"最老已持续 {_format_duration(oldest)}，事务线程 {thread_id}"
            )
        else:
            metrics["长事务"] = "无"

    history = _guard(
        messages, "历史队列长度",
        lambda: _to_int(_fetch_scalar(
            cur,
            "SELECT `COUNT` FROM information_schema.innodb_metrics "
            "WHERE NAME = 'trx_rseg_history_len'",
        )),
    )
    if history is not None:
        metrics["回滚段历史队列"] = str(history)
        prometheus["mysql_trx_rseg_history_len"] = str(history)


def _collect_capacity(cur, instance: DbInstance, metrics, messages) -> None:
    def gather():
        base = (
            "SELECT COALESCE(SUM(DATA_LENGTH + INDEX_LENGTH), 0) AS total "
            "FROM information_schema.TABLES"
        )
        if instance.database:
            rows = _fetch_rows(cur, base + " WHERE TABLE_SCHEMA=%s", instance.database)
        else:
            rows = _fetch_rows(cur, base)
        if not rows or not rows[0] or rows[0][0] is None:
            return None
        return _to_int(rows[0][0])

    total = _guard(messages, "数据容量", gather)
    if total is None:
        return
    metrics["数据容量"] = _format_bytes(total)


# —— 表记录数与存储空间统计（2026-11-19，随巡检一并采集） ——
#: 表级明细 SQL（**原始字节**，不在 SQL 里 ROUND——PyMySQL 对 ROUND 返回 Decimal，
#: Python 统一换算 MB 避免两套单位分叉；`TABLE_TYPE = 'BASE TABLE'` 过滤视图——
#: 视图的长度/行数列是 NULL，不进统计，db_tools/snapshot.py 先例）。
#: Doris 无 DATA_FREE 碎片空间口径，两份常量分开定义、不抹平。
_TABLE_STATS_SQL_MYSQL = (
    "SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH, DATA_FREE"
    " FROM information_schema.TABLES"
    " WHERE TABLE_TYPE = 'BASE TABLE'"
)
_TABLE_STATS_SQL_DORIS = (
    "SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH"
    " FROM information_schema.TABLES"
    " WHERE TABLE_TYPE = 'BASE TABLE'"
)
#: 明细排序尾巴：按总占用降序（需求方口径），表名兜底保证稳定排序可测。
_TABLE_STATS_ORDER_TAIL = " ORDER BY (DATA_LENGTH + INDEX_LENGTH) DESC, TABLE_NAME"


def _table_stat_entry(row) -> TableStatEntry:
    """一行 information_schema 结果 → TableStatEntry（None 保持 None，绝不 0 冒充）。

    列序由 `_TABLE_STATS_SQL_*` 决定，位置解包与 SQL 常量严格一致
    （`_SLOW_SQL_COLUMNS` 同款约定）；Doris 缺 DATA_FREE 列时保持 None。
    """
    return TableStatEntry(
        table_name=str(row[0] or ""),
        table_rows=_to_int(row[1]),
        data_bytes=_to_int(row[2]),
        index_bytes=_to_int(row[3]),
        data_free_bytes=_to_int(row[4]) if len(row) > 4 else None,
    )


def _collect_table_stats(
    cur, instance: DbInstance, metrics, messages, sql: str
) -> tuple[list[TableStatEntry], int | None]:
    """表记录数与存储空间统计：两个维度一次往返（只读，随巡检一并采集）。

    - 维度一（汇总）：所配库的表数 / 估算行数 / 数据+索引空间 → ``metrics["表统计"]``；
    - 维度二（明细）：表级行按总占用降序取 TopN（``DB_TABLE_STATS_TOP_N``）→ 返回值，
      由调用方挂到 ``DbCheck.table_stats``（与 slow_queries 同模式）。

    范围与 `_collect_capacity` 完全同 WHERE 分支（``instance.database`` 为空则不筛
    schema）；汇总在 Python 内对明细行求和——一次往返，且汇总与明细口径恒一致
    （对 GROUP BY 再发一条会二次扫 information_schema，还会与 TopN 截断后脱节）。

    失败走单向降级：messages 记录原因（与 `_guard` 同文案）**并**写 metrics 显式说明
    ——`_db_notes` 对 ok 实例不渲染 messages，只写 messages 等于报告里看不见
    （慢 SQL「明细不可得」评审同款教训）；verdict 与其余指标不受影响。

    返回 ``(TopN 明细, 表总数)``；查询失败返回 ``([], None)``（未采集），
    确实无表返回 ``([], 0)``（真实测量值）。
    """
    try:
        if instance.database:
            rows = _fetch_rows(
                cur, sql + " AND TABLE_SCHEMA=%s" + _TABLE_STATS_ORDER_TAIL,
                instance.database,
            )
        else:
            rows = _fetch_rows(cur, sql + _TABLE_STATS_ORDER_TAIL)
    except Exception as exc:  # noqa: BLE001 - 单项失败不影响可用性（_guard 同款）
        messages.append(f"表统计查询失败：{exc}")
        metrics["表统计"] = f"明细不可得：{exc}"
        return [], None

    entries = [_table_stat_entry(row) for row in rows if row and row[0] is not None]
    if not entries:
        metrics["表统计"] = "无表"
        return [], 0

    # 汇总（维度一）：记录数 None 按 0 计入求和（本就是估算值）；全部 None 则行数写「-」
    row_counts = [e.table_rows for e in entries if e.table_rows is not None]
    rows_text = f"约 {sum(row_counts):,} 行" if row_counts else "行数 -"
    data_sum = sum(e.data_bytes or 0 for e in entries)
    index_sum = sum(e.index_bytes or 0 for e in entries)
    metrics["表统计"] = (
        f"{len(entries)} 张表 · {rows_text}"
        f" · 数据 {_format_bytes(data_sum)} + 索引 {_format_bytes(index_sum)}"
        f" · 共 {_format_bytes(data_sum + index_sum)}"
    )
    top_n = entries[:DB_TABLE_STATS_TOP_N] if DB_TABLE_STATS_TOP_N > 0 else []
    return top_n, len(entries)


#: performance_schema 计时器单位为皮秒
_P_S_TIMER_PS = 1e12


#: 事务控制语句排除子句（内联字面量而非 ``%s`` 占位符）：既有测试按**位置**断言
#: 两条 digest 查询的参数（阈值 / 窗口起点 / 条数上限），加占位符会把断言全部
#: 错位。清单内容来自 ``DB_SLOW_SQL_EXCLUDE_TEMPLATES``，注入安全——清单是代码
#: 里的常量元组，不含用户输入；DIGEST_TEXT 已归一为大写无参数模板，等值精确匹配
#: 不会误伤业务 SQL（真实查询的 digest 至少带 ``SELECT`` / ``UPDATE`` 等前缀）。
_SLOW_SQL_EXCLUDE_CLAUSE = (
    " AND DIGEST_TEXT NOT IN ("
    + ", ".join(f"'{name}'" for name in DB_SLOW_SQL_EXCLUDE_TEMPLATES)
    + ")"
)

#: TopN 明细列顺序（与 _slow_sql_entry 的解包顺序严格一致）
_SLOW_SQL_COLUMNS = (
    "DIGEST_TEXT",
    "SCHEMA_NAME",
    "COUNT_STAR",
    "AVG_TIMER_WAIT",
    "MAX_TIMER_WAIT",
    "SUM_ROWS_EXAMINED",
    "SUM_ROWS_SENT",
    "FIRST_SEEN",
    # —— 归因证据（2026-11-19）——
    # 这些列只在「新增采集」时请求；老测试 / 老库列数不足时 _slow_sql_entry 按缺省 None 处理。
    "SUM_NO_INDEX_USED",
    "SUM_NO_GOOD_INDEX_USED",
    "SUM_SELECT_SCAN",
    "SUM_SORT_ROWS",
    "SUM_CREATED_TMP_DISK_TABLES",
)


#: digest 表健康度扫描（一次查询同时回答「有没有慢 SQL」与「明细可不可信」）
#:
#: 为什么要连表总行数与折叠行一起查：`performance_schema_digests_size`（默认 10000）用尽后，
#: MySQL 把**新** digest 的统计全部累加到 index 0 那一行（`DIGEST` / `DIGEST_TEXT` 均为 NULL，
#: 见 perfschema/pfs_digest.cc 的 `statements_digest_stat_array[0]` + `digest_lost++`）。而
#: 「慢 SQL 明细」查询按 `DIGEST_TEXT IS NOT NULL` 过滤，正好把这一行滤掉——只看明细就会
#: 得出「慢SQL 无」的假阴性（实测现场：实例累计慢查询 2616 条，报告却写「无」、TopN 整段消失）。
#:
#: 四个列的含义：
#: - `slow_digests`：有模板、最慢一次超过阈值**且窗口内仍在执行**（LAST_SEEN >= 窗口起点）
#:   的 digest 条数——2026-11-22 起慢 SQL 分析窗口口径（`slow_audit_view.RANGES`）；
#:   健康检测用的 `digest_rows` / `folded_statements` **保持全局口径**（窗口与它们无关）；
#: - `digest_rows`：digest 表总行数。0 = performance_schema 根本没在记录语句统计
#:   （未启用 / `statements_digest` 消费关闭），这不是「没有慢 SQL」；
#: - `folded_statements` / `folded_max_wait`：被折叠进 catch-all 行的语句数与其中最大耗时（皮秒）。
#: 占位符依次：阈值皮秒、窗口起点（LAST_SEEN 下界）。
#: ``_SLOW_SQL_EXCLUDE_CLAUSE`` 排除事务控制语句（COMMIT / BEGIN 等）的 digest——
#: 它们不是业务查询，COMMIT 的耗时来自提交时 fsync，累计口径下会长期霸榜 TopN
#: （2026-12-08 现场实例：COMMIT 1669 万次 / 最慢 32.1s 占掉 10 个 TopN 名额中的 2 个）。
#: 计数（slow_digests）与明细同用该子句，「慢SQL N 条」与明细条数口径保持一致。
#: 不排除折叠行（``DIGEST IS NULL``）：那条本来就无模板可匹配。
_DIGEST_SCAN_SQL = (
    "SELECT "
    "COALESCE(SUM((DIGEST_TEXT IS NOT NULL) AND (MAX_TIMER_WAIT >= %s) "
    "AND (LAST_SEEN >= %s)" + _SLOW_SQL_EXCLUDE_CLAUSE + "), 0) AS slow_digests, "
    "COUNT(*) AS digest_rows, "
    "COALESCE(SUM(CASE WHEN DIGEST IS NULL THEN COUNT_STAR END), 0) AS folded_statements, "
    "COALESCE(MAX(CASE WHEN DIGEST IS NULL THEN MAX_TIMER_WAIT END), 0) AS folded_max_wait "
    "FROM performance_schema.events_statements_summary_by_digest"
)

#: digest 表满后累计「丢弃」的 digest 次数（表已满的直接证据，比推断折叠行更直白）
_DIGEST_LOST_SQL = "SHOW GLOBAL STATUS LIKE 'Performance_schema_digest_lost'"

#: 慢 SQL TopN 明细（按平均耗时降序；占位符依次为阈值、窗口起点、条数上限）。
#: 窗口过滤只淘汰「窗口内不再执行」的死 digest（LAST_SEEN 下界）；**存留行的
#: COUNT_STAR / AVG / MAX 仍是实例启动以来累计**（summary 表没有窗口内统计），
#: 文案必须写「近 N 天」而不是暗示计数是窗口值。
_SLOW_SQL_TOP_SQL = (
    "SELECT " + ", ".join(_SLOW_SQL_COLUMNS) + " "
    "FROM performance_schema.events_statements_summary_by_digest "
    "WHERE DIGEST_TEXT IS NOT NULL AND MAX_TIMER_WAIT >= %s AND LAST_SEEN >= %s"
    + _SLOW_SQL_EXCLUDE_CLAUSE + " "
    "ORDER BY AVG_TIMER_WAIT DESC"
)


def _collect_mysql_slow_queries(
    cur,
    metrics,
    warnings,
    messages,
    slow_entries: list,
    *,
    slow_counter: int | None = None,
    now: datetime | None = None,
    window: str = DB_SLOW_SQL_WINDOW_DEFAULT,
) -> None:
    """    用 performance_schema 的 digest 统计采集慢 SQL（只读，不依赖慢日志文件）。

    阈值取实例自身的 `long_query_time`，读不到时回退 `DB_SLOW_SQL_DEFAULT_SECONDS`。
    口径为**慢 SQL 分析窗口内的快照**（2026-11-22 窗口口径）：`LAST_SEEN >= 窗口起点`
    只淘汰「窗口内不再执行」的死 digest，**存留行的计数 / 平均 / 最慢仍是实例启动
    以来累计**（summary 表没有窗口内统计）——文案写「近 N 天」时指的是"窗口内仍在
    执行"，不是"窗口内发生的次数"。不做跨次差分。命中即为性能预警：汇总写入
    metrics、明细追加到 `slow_entries` 并在 warnings 追加中文说明，**不改变
    verdict**；无 `PROCESS` 权限或 performance_schema 关闭时只记 messages 并跳过
    该指标。事务控制语句（COMMIT / BEGIN 等，见 `DB_SLOW_SQL_EXCLUDE_TEMPLATES`）
    在计数与明细两条查询里**一并排除**：它们不是业务查询，无法优化，靠累计口径
    会长期霸榜 TopN；`Slow_queries` 全局计数器不排除（独立证据源，含慢 COMMIT）。

    明细按 `AVG_TIMER_WAIT`（平均耗时）降序取前 `DB_SLOW_SQL_TOP_N` 条，与「慢 SQL
    监控」页要求的排序口径一致；计数仍按 `MAX_TIMER_WAIT`（最慢一次）与阈值比较，
    避免「单次偶发很慢但平均不慢」的语句被漏掉。

    **拿不到明细时绝不写「无」**：digest 表可能已满（新语句全被折叠进 catch-all 行）、
    可能根本没在记录（performance_schema 未启用），也可能被清理过——这三种情形下
    「0 条明细」都不等于「没有慢 SQL」（AGENTS.md §4.3：不可得不得用 0/假值冒充）。
    判定见 `_slow_sql_detail_unavailable`；`slow_counter` 是实例自己的累计计数器，
    是「确实有过慢查询」的独立证据（读不到时传 None）。第四种情形是**窗口语义下
    的正常空态**：表健康、累计计数 > 0、但窗口内没有仍在执行的慢 digest——历史
    语句不作为巡检对象（2026-11-22 拍板），写「近 N 天无慢 SQL」而不是「明细不可得」。
    """

    def gather():
        threshold = _show_float(cur, "SHOW GLOBAL VARIABLES LIKE 'long_query_time'")
        threshold_from_instance = threshold is not None and threshold > 0
        if not threshold_from_instance:
            threshold = DB_SLOW_SQL_DEFAULT_SECONDS
        limit_ps = threshold * _P_S_TIMER_PS
        w = range_window(window, today=(now or datetime.now()).date())
        cutoff = w["from_time"]
        rows = _fetch_rows(cur, _DIGEST_SCAN_SQL, (limit_ps, cutoff))
        count, digest_rows, folded_statements, folded_max_ms = _digest_scan(rows)
        # digest 表满计数单独兜底：读不到（老版本/权限）只是少一条证据，不能让整个指标失败
        digest_lost = _guard(
            messages, "digest 表满计数", lambda: _show_number(cur, _DIGEST_LOST_SQL)
        )
        entries: list = []
        if count > 0 and DB_SLOW_SQL_TOP_N > 0:
            detail_rows = _fetch_rows(
                cur, _SLOW_SQL_TOP_SQL + " LIMIT %s",
                (limit_ps, cutoff, int(DB_SLOW_SQL_TOP_N)),
            )
            entries = [
                entry
                for entry in (_slow_sql_entry(row) for row in detail_rows)
                if entry is not None
            ]
        return _SlowSqlScan(
            count=count,
            entries=entries,
            digest_rows=digest_rows,
            folded_statements=folded_statements,
            folded_max_ms=folded_max_ms,
            digest_lost=digest_lost,
            threshold_from_instance=threshold_from_instance,
            window_label=str(w["label"]),
        )

    scan = _guard(messages, "慢 SQL", gather)
    if scan is None:
        return

    if scan.count == 0:
        unavailable = _slow_sql_detail_unavailable(scan, slow_counter)
        if unavailable is None:
            # 唯一允许说「无」的情形：digest 表在正常记录、没有折叠，且实例累计计数为 0
            metrics["慢SQL"] = "无"
            return
        metrics["慢SQL"], note = unavailable
        messages.append(note)
        return

    if scan.saturated:
        # 有明细但采集不完整：表里还留着旧 digest，新语句已被折叠。
        # 折叠条数**必须进指标值**（不能只写 messages）：`_db_notes` 对 ok 实例不渲染
        # messages，只写那里等于报告里根本看不见"采集不完整"（评审发现）。
        messages.append(_digest_full_message(scan, detail_available=True))

    worst = scan.entries[0] if scan.entries else None
    worst_ms = worst.max_ms if worst is not None else None
    worst_text = _format_seconds(worst_ms / 1000.0) if worst_ms is not None else "未知"
    folded = _digest_folded_suffix(scan) if scan.saturated else ""
    metrics["慢SQL"] = f"{scan.count} 条（最慢 {worst_text}{folded}，{scan.window_label}）"
    # 慢 SQL 是**性能**问题（不是容量/资源），不写进 `warnings`——后者专给「容量预警」
    # 徽标与汇总口径用（连接数 / 内存 / BE 可用率）。慢 SQL 信息已经透过：
    # 1) `metrics["慢SQL"]` 给卡片指标网格；
    # 2) `slow_entries` 给报告底部 TopN；
    # 3) `_db_card_badges` 新加的「慢 SQL · N 条」徽标给卡头视觉提示。
    slow_entries.extend(scan.entries)


class _SlowSqlScan(NamedTuple):
    """`_DIGEST_SCAN_SQL` 的解包结果 + 判定所需的上下文。"""

    count: int                     # 窗口内仍在执行且命中阈值的 digest 条数
    entries: list                  # TopN 明细（拿不到时为空的列表）
    digest_rows: int               # digest 表总行数（健康检测，全局口径）
    folded_statements: int         # 被折叠进 catch-all 行的语句数（健康检测，全局口径）
    folded_max_ms: float | None    # 折叠语句中的最慢耗时（毫秒；0 → None）
    digest_lost: int | None        # Performance_schema_digest_lost（None = 读不到）
    threshold_from_instance: bool  # 阈值是否来自实例的 long_query_time（False = 用了兜底值）
    window_label: str              # 窗口中文标签（今天 / 近 7 天 / 近 30 天），进 metrics 文案

    @property
    def saturated(self) -> bool:
        """digest 表是否已满（有折叠行，或满计数 > 0）。"""
        return self.folded_statements > 0 or bool(self.digest_lost)


def _digest_scan(rows) -> tuple[int, int, int, float | None]:
    """解包 `_DIGEST_SCAN_SQL` 的一行：``(慢 digest 条数, 表总行数, 折叠条数, 折叠最慢 ms)``。

    列缺失或为空一律按 0 处理——查询里已 COALESCE，这里只是对老版本驱动/异常形状兜底。
    """
    row = rows[0] if rows else None
    count = _to_int(cell(row, 0, "slow_digests")) or 0
    digest_rows = _to_int(cell(row, 1, "digest_rows")) or 0
    folded = _to_int(cell(row, 2, "folded_statements")) or 0
    folded_max_ps = _to_float(cell(row, 3, "folded_max_wait"))
    return count, digest_rows, folded, (_ps_to_ms(folded_max_ps) if folded_max_ps else None)


def _slow_sql_detail_unavailable(
    scan: _SlowSqlScan, slow_counter: int | None
) -> tuple[str, str] | None:
    """明细为 0 条时，判断是「确实没有慢 SQL」还是「拿不到明细」。

    返回 ``(metrics 文本, 报告说明)``；返回 ``None`` 表示**确实没有**慢 SQL（照旧写「无」）。
    顺序即优先级：表根本没记录 > 表已满（折叠） > 实例计数器说有慢查询。
    """
    if scan.digest_rows == 0:
        return (
            "明细不可得（performance_schema 未记录语句统计）",
            "慢 SQL 明细不可得：performance_schema 未记录任何语句统计"
            "（events_statements_summary_by_digest 为空），"
            "疑似 performance_schema 未启用或 statements_digest 消费未开启",
        )
    if scan.saturated:
        return _digest_full_metrics_text(scan), _digest_full_message(
            scan, detail_available=False
        )
    # 实例自己的计数器 > 0 → 一定有过慢查询，窗口内明细为 0 有两种解释：
    # - **窗口口径下的正常空态**（阈值来自实例）：累计慢查询都在窗口外执行过、
    #   窗口内没有仍在执行的慢 digest——历史语句不作为巡检对象（2026-11-22
    #   拍板），写「近 N 天无慢 SQL」而不是「明细不可得」；
    # - **阈值是兜底值**：`long_query_time` 读不到或为 0 时 `Slow_queries` 会计入
    #   所有语句，与兜底阈值口径不同——两者都无法断言，仍走「明细不可得」
    #   （报告里「慢SQL 无 + 慢查询计数 2616」并排出现是自相矛盾的，评审发现）。
    if slow_counter:
        if scan.threshold_from_instance:
            return (
                f"{scan.window_label}无慢 SQL（历史累计 {slow_counter} 条，均在窗口外）",
                f"慢 SQL 分析窗口为「{scan.window_label}」：实例累计慢查询 {slow_counter} 条"
                "（自实例启动以来），窗口内没有仍在执行的慢 SQL——历史语句不作为巡检"
                "对象。若近期确实出现过慢查询，请核对窗口设置或扩大分析窗口",
            )
        return (
            f"明细不可得（阈值不可用，累计计数 {slow_counter} 条）",
            f"慢 SQL 明细不可得：实例的 long_query_time 读不到或为 0，"
            f"本次按兜底阈值 {DB_SLOW_SQL_DEFAULT_SECONDS:g}s 过滤 digest；"
            f"实例自己的 Slow_queries 累计为 {slow_counter} 条"
            "（long_query_time 为 0 时它会计入所有语句），两者口径不同、无法比对",
        )
    return None


def _digest_full_metrics_text(scan: _SlowSqlScan) -> str:
    """digest 表已满时的 metrics 汇总文本（没有折叠计数就不编数字）。"""
    if scan.folded_statements <= 0:
        return "明细不可得（digest 表已满）"
    slowest = (
        f"，最慢 {_format_seconds(scan.folded_max_ms / 1000.0)}"
        if scan.folded_max_ms
        else ""
    )
    return f"明细不可得（digest 表已满，已折叠 {scan.folded_statements} 条{slowest}）"


def _digest_folded_suffix(scan: _SlowSqlScan) -> str:
    """`metrics["慢SQL"]` 里「另有折叠」的短后缀（有明细但表已满时的让读者知情）。"""
    if scan.folded_statements > 0:
        return f"，另有 {scan.folded_statements} 条被折叠"
    return "，另有折叠语句未计入"


def _digest_full_message(scan: _SlowSqlScan, *, detail_available: bool) -> str:
    """digest 表已满时的中文说明（含可操作建议；系统只读，绝不代改库）。"""
    lost = (
        f"（Performance_schema_digest_lost={scan.digest_lost}）"
        if scan.digest_lost is not None
        else ""
    )
    folded = (
        f"{scan.folded_statements} 条语句被折叠进同一行、无法区分模板"
        if scan.folded_statements > 0
        else "新语句被折叠进同一行、无法区分模板"
    )
    head = "慢 SQL 明细不可得" if not detail_available else "慢 SQL 采集不完整"
    return (
        f"{head}：performance_schema digest 表已满{lost}，{folded}；"
        "建议清理该表（TRUNCATE performance_schema.events_statements_summary_by_digest）"
        "或调大 performance_schema_digests_size（需重启）；"
        "本系统只读，不会自动改库"
    )


def _collect_mysql_slow_counter(
    cur, instance: DbInstance, metrics, prometheus, messages, *, now: datetime | None = None
) -> int | None:
    """采集 `Slow_queries` 累计计数器，并与 JSONL 基线差分出「近 5 分钟增量」。

    口径（见设计 §6）：`Slow_queries` 是自实例启动以来的累计值（counter），单轮只能看到
    总数。本函数先读快照基线、再追加本轮取值，供下一轮差分；**先读后写**是关键，
    顺序反了本轮会自己当自己的基线。

    增量不可得的情形一律只跳过「增量」这一项，累计值与 verdict 都不受影响
    （AGENTS.md §4 单向降级）：无基线 / 实例重启导致计数回落 / 快照读写失败。

    返回本轮累计值（读不到为 None）供 `_collect_mysql_slow_queries` 当证据；
    ``metrics`` 由调用方传入**待写字典**——计数指标必须在「慢SQL」之后落位，
    以保持既有展示顺序（见 `_check_mysql`）。
    """
    current = _guard(
        messages,
        "慢查询计数",
        lambda: _show_number(cur, "SHOW GLOBAL STATUS LIKE 'Slow_queries'"),
    )
    if current is None:
        return None
    metrics["慢查询计数"] = str(current)
    prometheus["mysql_global_status_slow_queries"] = str(current)

    now_ts = (now or datetime.now()).timestamp()
    path = config.db_metrics_history_path()
    instance_name = str(instance.name)
    # 读基线：找不到/损坏/文件不存在都由 read_baseline 内部吞掉并返回 None
    baseline = db_metrics_history.read_baseline(
        path,
        instance_name,
        now_ts=now_ts,
        lookback_seconds=config.DB_METRICS_LOOKBACK_SECONDS,
        tail_lines=config.DB_METRICS_HISTORY_TAIL_LINES,
    )
    if baseline is not None and current > baseline:
        delta = current - baseline
        metrics["慢查询5分钟增量"] = f"+{delta}"
        prometheus["mysql_global_status_slow_queries:rate5m"] = str(delta)
    try:
        db_metrics_history.append_snapshot(path, instance_name, current, now_ts=now_ts)
    except OSError as exc:
        messages.append(f"指标快照落盘失败：{exc}")
    return current


def _slow_sql_entry(row) -> SlowSqlEntry | None:
    """把一行 performance_schema 结果转为 SlowSqlEntry；列数不足时返回 None。

    计时列单位为皮秒，统一换算为毫秒（保留 1 位小数，避免报告里出现长浮点串）。

    归因证据列（末尾 5 个）允许缺失：老测试假行 / 老版本库只返回核心 8 列时，
    按「不可得」降级为 None，而不是失败——核心计数不受影响（单向降级）。
    """
    if not row or len(row) < 8:
        return None
    base_cols = 8  # _SLOW_SQL_COLUMNS 的前 8 列是所有版本都有的核心列
    (
        digest_text,
        schema_name,
        count_star,
        avg_timer_wait,
        max_timer_wait,
        rows_examined,
        rows_sent,
        first_seen,
    ) = row[:base_cols]
    evidence = list(row[base_cols : len(_SLOW_SQL_COLUMNS)])
    # 不足 5 个证据列时用 None 补齐；None 保持「不可得」，不写 0（AGENTS §4 第 3 条）
    evidence += [None] * (len(_SLOW_SQL_COLUMNS) - base_cols - len(evidence))
    return SlowSqlEntry(
        # 查询已过滤 NULL，但此处仍按空串兜底，避免出现字面量 "None"
        sql_template=_shorten(digest_text or "", limit=200),
        schema=str(schema_name or ""),
        count=_to_int(count_star) or 0,
        avg_ms=_ps_to_ms(avg_timer_wait),
        max_ms=_ps_to_ms(max_timer_wait),
        rows_examined=_to_int(rows_examined) or 0,
        rows_sent=_to_int(rows_sent) or 0,
        first_seen=_to_datetime(first_seen),
        no_index_used=_to_int(evidence[0]),
        no_good_index_used=_to_int(evidence[1]),
        select_scan=_to_int(evidence[2]),
        sort_rows=_to_int(evidence[3]),
        tmp_disk_tables=_to_int(evidence[4]),
    )


def _ps_to_ms(value) -> float:
    """皮秒 → 毫秒（保留 1 位小数）。"""
    number = _to_float(value)
    if number is None:
        return 0.0
    return round(number / _P_S_TIMER_PS * 1000.0, 1)


def _to_datetime(value) -> datetime | None:
    """容错解析时间列：已是 datetime 直接返回，字符串按常见格式尝试解析。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


# ---------- Doris 慢 SQL（__internal_schema.audit_log） ----------

#: 审计日志聚合列顺序（与 _doris_slow_sql_entry 的解包顺序严格一致）。
#: 前 8 列是历史最小集合；末尾 6 列是新增的可选增强维度，老版本审计表或假驱动
#: 只返回前 8 列时按「不可得」降级——不拿 0 冒充真实值（AGENTS.md §4.3）。
_DORIS_AUDIT_COLUMNS = (
    "group_key",
    "db",
    "sql_template",
    "exec_count",
    "max_query_time_ms",
    "total_scan_rows",
    "first_time",
    "last_time",
    "avg_query_time_ms",
    "total_return_rows",
    "client_ip",
    "total_cpu_time_ms",
    "peak_memory_bytes",
    "total_scan_bytes",
)
_DORIS_AUDIT_MIN_COLUMNS = 8

#: Doris 审计日志仅记录「执行成功」的查询：EOF/OK 为成功，ERR 为失败
_DORIS_OK_STATES = ("EOF", "OK")


def _collect_doris_slow_queries(
    cur, metrics, warnings, messages, slow_entries: list,
    now: datetime | None = None,
    window: str = DB_SLOW_SQL_WINDOW_DEFAULT,
    since: datetime | None = None,
) -> None:
    """用 `__internal_schema.audit_log` 采集 Doris 慢 SQL（只读，不做写操作）。

    Doris 没有 MySQL 的 `performance_schema` 与 `long_query_time`，审计日志表
    （2.1 起提供，按天分区、默认保留 30 天）才是官方的慢查询排查数据源。本函数：

    - 阈值取 `DB_SLOW_SQL_DEFAULT_SECONDS`，分析窗口取 `slow_audit_view.RANGES`
      闭集（today / 7d / 30d，默认近 7 天；2026-11-22 起与 MySQL 共用一套窗口，
      `window` 由 `check_db_instance` 传入）；窗口按**自然日对齐**（`range_window`）；
    - 按 `sql_digest` 聚合，digest 为空时退到 `sql_hash`（生产实测 digest 可全为空串）；
      模板用 `MAX_BY(stmt, query_time)` 取自组内最慢那一行，避免与耗时错配；
    - 只统计成功状态的查询（`state` 为 EOF/OK），并排除 `is_internal=1` 的
      Doris 内部统计采集（它是 FE 维护任务，不是业务慢 SQL，会稳定占掉 TopN）；
    - 按最慢耗时降序取前 `DB_DORIS_SLOW_SQL_TOP_N` 条；
    - 顺带采集平均耗时、返回行数、客户端 IP、CPU / 内存 / 扫描字节等维度，
      新版本审计表才有这些列，缺失时按「不可得」降级。

    审计日志未开启、表不存在或无权限时：写 `metrics["慢SQL"]` 的「明细不可得」文案，
    让报告慢 SQL 分区**显式说明原因**（而不是整段消失被误读成「没有慢 SQL」），
    同时记 messages；**不影响可用性结论、不写 warnings**（容量预警徽标口径专用）。
    """

    # TOP_N<=0 是「配置主动关闭」，不是「明细不可得」——直接返回，既不查库也不写指标。
    if DB_DORIS_SLOW_SQL_TOP_N <= 0:
        return

    w = range_window(window, today=(now or datetime.now()).date())
    cutoff = str(w["from_time"])
    window_label = str(w["label"])

    def gather():
        # 审计日志默认关闭；显式读到 false 时直接跳过，避免无谓的失败查询
        if _doris_audit_disabled(cur):
            reason = "Doris 审计日志未开启（需 set global enable_audit_plugin = true）"
            metrics["慢SQL"] = f"{SLOW_SQL_UNAVAILABLE_PREFIX}：{reason}"
            messages.append(f"慢 SQL 跳过：{reason}")
            return None
        threshold_ms = DB_SLOW_SQL_DEFAULT_SECONDS * 1000.0
        limit = int(max(0, DB_DORIS_SLOW_SQL_TOP_N))
        if since is None:
            return _fetch_rows(
                cur, _DORIS_SLOW_SQL_SQL + " LIMIT %s",
                (threshold_ms, cutoff, limit),
            )
        # 窗口计数列的占位符在 SELECT 里，排在 WHERE 的两个之前
        return _fetch_rows(
            cur, _doris_slow_sql_sql(with_window_count=True) + " LIMIT %s",
            (
                since.strftime("%Y-%m-%d %H:%M:%S"),
                threshold_ms,
                cutoff,
                limit,
            ),
        )

    rows = _guard(messages, "慢 SQL", gather)
    if rows is None:
        # 查询失败同样走「明细不可得」；审计日志关闭那条已写好，不重复覆盖。
        if not metrics.get("慢SQL"):
            metrics["慢SQL"] = (
                f"{SLOW_SQL_UNAVAILABLE_PREFIX}：审计日志查询失败，详见巡检提示"
            )
        return
    entries = [
        entry for entry in (_doris_slow_sql_entry(row) for row in rows) if entry is not None
    ]
    if not entries:
        metrics["慢SQL"] = "无"
        return
    worst = max(entries, key=lambda entry: entry.max_ms)
    worst_text = _format_seconds(worst.max_ms / 1000.0)
    metrics["慢SQL"] = (
        f"{len(entries)} 条（最慢 {worst_text} · {window_label}）"
    )
    # 同 MySQL：慢 SQL 是性能问题，不写 warnings（容量预警徽标口径专用）——见 _collect_mysql_slow_queries 的注释。
    slow_entries.extend(entries)
    _collect_doris_slow_sql_spike(
        cur,
        metrics,
        messages,
        (DB_SLOW_SQL_DEFAULT_SECONDS * 1000.0, cutoff),
    )


def _collect_doris_log_errors(
    cur, metrics, messages, entries: list, now: datetime | None = None
) -> None:
    """采集当天 `log_record` 错误摘要 → `LogErrorEntry`（`log_error_snapshot` 的行来源）。

    与日志监控页实时通道的**口径单源**：概览与原因归一化用的是
    `log_view.LOG_SUMMARY_SQL` / `log_view.LOG_REASONS_TOP_SQL` 同一条文本
    （`log_query` 注册的也是它们），租户默认值同 `DB_LOG_ERROR_TENANT_ID`。
    这样"快照与实时的错误数一致"是结构保证，不是巧合。

    失败语义：任何一步失败只写 messages、不产生条目（不影响 verdict、不写 warnings
    ——与慢 SQL 采集同一口径）。部分成功（概览成功、原因失败）也产出条目，
    `reasons` 留空并在 messages 说明——"取不到"不能让整个快照消失。
    """
    if not config.DB_LOG_ERROR_ENABLED or config.DB_LOG_ERROR_REASON_TOP_N <= 0:
        # 配置主动关闭：不查库、不写指标、不写消息（与 TOP_N<=0 的慢 SQL 语义一致）。
        return

    gen_day = int((now or datetime.now()).strftime("%Y%m%d"))
    tenant_id = config.DB_LOG_ERROR_TENANT_ID

    # `_fetch_rows_with_columns` 不收参数，而本采集器的 SQL 全是命名占位符；
    # 包一个「带参执行 + 列下标快照」，语义与它逐字一致（description 属于最近一次 execute）。
    def _exec_named(sql: str, params: dict):
        cur.execute(sql, params)
        rows = cur.fetchall()
        return rows, _column_positions(cur)

    try:
        rows, positions = _exec_named(
            log_view.LOG_SUMMARY_SQL, {"gen_day": gen_day, "tenant_id": tenant_id}
        )
    except Exception as exc:  # noqa: BLE001 —— 同 _guard：失败只记 messages
        messages.append(f"日志错误概览查询失败：{exc}")
        return
    summary = (
        {
            name: _column_value(rows[0], positions, name)
            for name in ("total", "error_cnt", "warn_cnt", "error_sources")
        }
        if rows
        else None
    )
    if summary is None:
        # 查询成功但零行：对聚合 SQL 不该发生（无 GROUP BY 必回一行），
        # 真遇到说明表结构异常——按「不可得」处理，不冒充 0。
        messages.append("日志错误概览无返回行（聚合 SQL 零行异常），本轮跳过日志快照")
        return

    total = summary["total"]
    error_cnt = summary["error_cnt"]
    warn_cnt = summary["warn_cnt"]
    error_sources = summary["error_sources"]
    # 0/0 → None（率不可得）；正常 0 总数也是真 0，此时 error_rate 为 None 但 total=0。
    rate = log_view.error_rate(error_cnt, total)

    try:
        reason_rows, reason_positions = _exec_named(
            log_view.LOG_REASONS_TOP_SQL,
            {
                "gen_day": gen_day,
                "tenant_id": tenant_id,
                "level": log_view.DEFAULT_LEVEL,
                "limit": int(config.DB_LOG_ERROR_REASON_TOP_N),
            },
        )
    except Exception as exc:  # noqa: BLE001 —— 部分失败：条目照产，原因留空
        messages.append(f"日志错误原因查询失败：{exc}")
        reason_rows, reason_positions = None, None

    reasons = (
        [
            {
                "reason": str(_column_value(row, reason_positions, "reason") or ""),
                "count": log_view.as_int(_column_value(row, reason_positions, "cnt"), 0),
                "first_seen": log_view._sql_time(
                    _column_value(row, reason_positions, "first_seen")
                ),
                "last_seen": log_view._sql_time(
                    _column_value(row, reason_positions, "last_seen")
                ),
                "sample_source": str(
                    _column_value(row, reason_positions, "sample_source") or ""
                ),
            }
            for row in (reason_rows or [])
        ]
        if reason_rows is not None
        else []
    )

    entry = LogErrorEntry(
        gen_day=str(gen_day),
        tenant_id=tenant_id,
        total_count=log_view.as_int(total, 0) if total is not None else None,
        error_count=log_view.as_int(error_cnt, 0) if error_cnt is not None else None,
        warn_count=log_view.as_int(warn_cnt, 0) if warn_cnt is not None else None,
        error_rate=rate,
        affected_apps=log_view.as_int(error_sources, 0)
        if error_sources is not None
        else None,
        reasons=reasons,
    )
    entries.append(entry)

    # 展示指标：与「慢SQL」同风格的一句话。任何计数为 None 都按「—」展示——
    # SUM 在零行表上回 NULL 的场景下，「拿不到」不许冒充 0。
    err_text = "—" if entry.error_count is None else str(entry.error_count)
    warn_text = "—" if entry.warn_count is None else str(entry.warn_count)
    total_text = "—" if entry.total_count is None else str(entry.total_count)
    metrics["日志错误"] = (
        f"ERROR {err_text} / WARN {warn_text}（共 {total_text} 条，"
        f"{log_view.format_rate(rate)}）"
    )
    if reason_rows is None:
        metrics["日志错误"] += "；原因明细不可得"


def _doris_audit_disabled(cur) -> bool:
    """审计日志是否被显式关闭；读不到该变量（老版本/无权限）时按未关闭处理。"""
    try:
        rows = _fetch_rows(cur, "SHOW GLOBAL VARIABLES LIKE 'enable_audit_plugin'")
    except Exception:  # noqa: BLE001 - 读不到变量不应影响后续尝试
        return False
    if not rows or len(rows[0]) < 2:
        return False
    return str(rows[0][1]).strip().lower() in ("false", "0", "off")


#: Doris 慢 SQL 聚合（占位符依次为：阈值毫秒、窗口起点、条数上限）。
#:
#: 三处承重修复（2026-11-10 腾讯云生产实测，依据见
#: ``docs/designs/2026-11-10-doris-slow-sql-inspection-assessment.md``）：
#: 1. 分组键 ``COALESCE(NULLIF(sql_digest, ''), sql_hash)``：实测该环境 audit_log 的
#:    ``sql_digest`` 171/171 全为空串，原 ``GROUP BY sql_digest, db`` 退化为按 db 分组，
#:    171 条慢查询被压成 2 行。digest 缺失时退到 ``sql_hash``（原文哈希）粒度，
#:    此时 ``count`` 是「同一原文命中次数」而非模板次数——拿不到模板就不冒充模板聚合。
#: 2. ``MAX_BY(stmt, query_time)``：原 ``MAX(stmt)`` 与 ``MAX(query_time)`` 是两个独立
#:    聚合，不保证同一行；实测把连接池校验语句 ``select @@session.transaction_read_only``
#:    配着 4865ms 一起报出。MAX_BY 保证模板取自组内最慢那一行。
#: 3. ``is_internal = 0``：Doris FE 的列统计采集（``__internal_schema``）会稳定产生
#:    5~6s 的内部慢查询，不是业务 SQL，不该占 TopN。
#:
#: 已知限制：digest 缺失退到 ``sql_hash`` 后，分组是「SQL 原文」而非模板，因此
#: ``count`` 多为 1，且模板含字面量会让 ``slow_sql_history`` 的趋势键随参数漂移。
#: 这是「拿不到模板就不冒充模板」的代价——准确性优先于趋势连续性。彻底解决需要
#: 在归档侧引入稳定的 digest 列，属独立改动，不塞进本次采集层修复。
#:
#: 末尾 6 列是可选增强维度；``_doris_slow_sql_entry`` 对只返回前 8 列的行保持兼容。
#: 列拆成元组是为了让「本轮窗口计数」这一列**只追加在末尾**（见下方 builder）——
#: 插在中间会让所有增强列的下标错位。
_DORIS_SLOW_SQL_COLUMNS: tuple[str, ...] = (
    "COALESCE(NULLIF(sql_digest, ''), sql_hash) AS group_key, db",
    "MAX_BY(stmt, query_time) AS sql_template",
    "COUNT(*) AS exec_count",
    "MAX(query_time) AS max_query_time_ms",
    "SUM(scan_rows) AS total_scan_rows",
    "MIN(time) AS first_time",
    "MAX(time) AS last_time",
    "AVG(query_time) AS avg_query_time_ms",
    "SUM(return_rows) AS total_return_rows",
    "MAX(client_ip) AS client_ip",
    "SUM(cpu_time_ms) AS total_cpu_time_ms",
    "MAX(peak_memory_bytes) AS peak_memory_bytes",
    "SUM(scan_bytes) AS total_scan_bytes",
)

#: 本轮窗口计数列（占位符：``since``）：只数「上一轮巡检之后」的执行次数。
#: ``COUNT(*)`` 的分母是**分析窗口**（today/7d/30d，随页面设置变化），不能用来
#: 做「本轮速率」——那会让一个展示设置悄悄改变告警口径。
_DORIS_WINDOW_EXEC_COLUMN = (
    "SUM(CASE WHEN time >= %s THEN 1 ELSE 0 END) AS window_exec_count"
)

_DORIS_SLOW_SQL_TAIL = (
    "FROM __internal_schema.audit_log "
    "WHERE is_query = 1 AND state IN ('EOF', 'OK') AND is_internal = 0 "
    "AND query_time >= %s AND time >= %s "
    "GROUP BY COALESCE(NULLIF(sql_digest, ''), sql_hash), db "
    "ORDER BY max_query_time_ms DESC"
)

_DORIS_SLOW_SQL_SQL = (
    "SELECT " + ", ".join(_DORIS_SLOW_SQL_COLUMNS) + " " + _DORIS_SLOW_SQL_TAIL
)


def _doris_slow_sql_sql(*, with_window_count: bool = False) -> str:
    """拼 Doris 慢 SQL 聚合 SQL；``with_window_count`` 时在**末尾**追加窗口计数列。

    ⚠️ 追加列会**多一个占位符**，且它在 SELECT 里、排在 WHERE 的两个占位符之前：
    参数顺序必须是 ``(since, 阈值毫秒, 窗口起点, limit)``。
    """
    columns = _DORIS_SLOW_SQL_COLUMNS
    if with_window_count:
        columns = columns + (_DORIS_WINDOW_EXEC_COLUMN,)
    return "SELECT " + ", ".join(columns) + " " + _DORIS_SLOW_SQL_TAIL


#: 慢 SQL 按天分布（占位符：阈值毫秒、窗口起点）。过滤条件与主查询**逐字一致**
#: （含 is_internal=0），否则「按天次数」和「TopN 明细」会来自两个不同的总体。
_DORIS_SLOW_SQL_BY_DAY_SQL = (
    "SELECT DATE(time) AS day, COUNT(*) AS exec_count "
    "FROM __internal_schema.audit_log "
    "WHERE is_query = 1 AND state IN ('EOF', 'OK') AND is_internal = 0 "
    "AND query_time >= %s AND time >= %s "
    "GROUP BY DATE(time) ORDER BY day"
)


def _collect_doris_slow_sql_spike(cur, metrics, messages, params) -> None:
    """按天聚合慢 SQL 次数，最近一日显著高于此前日均时写展示指标 + messages。

    这是**额外一次**审计表扫描，用独立 `_guard` 包住：失败只影响突增提示，
    不影响已采到的慢 SQL 明细与可用性结论。阈值常量只在 `config.py` 定义。
    """
    rows = _guard(
        messages, "慢 SQL 按天分布",
        lambda: _fetch_rows(cur, _DORIS_SLOW_SQL_BY_DAY_SQL, params),
    )
    note = _doris_spike_note(rows)
    if note:
        metrics["慢SQL突增"] = note
        messages.append(f"慢 SQL 按天突增：{note}")


def _doris_spike_note(rows) -> str:
    """纯函数：按天行数 → 突增提示；数据不足或行型不符时返回空串。

    只认「第一列能解析成日期、第二列能解析成非负数」的行。假驱动返回的
    慢 SQL 明细行（8 / 14 列，首列是摘要字符串）会被整行忽略，历史用例不受影响。
    """
    series: list[tuple[date, int]] = []
    for row in rows or []:
        if not row or len(row) < 2:
            continue
        try:
            day = date.fromisoformat(str(row[0])[:10])
        except (ValueError, TypeError):
            continue
        count = _to_int(row[1])
        if count is None or count < 0:
            continue
        series.append((day, count))
    if len(series) < 2:
        return ""
    series.sort(key=lambda item: item[0])
    latest_day, latest_count = series[-1]
    baseline = [count for _day, count in series[:-1]]
    mean = sum(baseline) / len(baseline)
    if (
        latest_count < DB_DORIS_SLOW_SQL_SPIKE_MIN_COUNT
        or mean <= 0
        or latest_count < mean * DB_DORIS_SLOW_SQL_SPIKE_RATIO
    ):
        return ""
    return (
        f"{latest_day.strftime('%m-%d')} 出现 {latest_count} 次，"
        f"为此前 {len(baseline)} 天日均 {mean:.1f} 次的 "
        f"{latest_count / mean:.1f} 倍"
    )


def _doris_slow_sql_entry(row) -> SlowSqlEntry | None:
    """把一行 Doris 审计日志聚合结果转为 SlowSqlEntry；列数不足时返回 None。

    前 8 列是最小必需集合。末尾 6 列为可选增强维度（新版本审计表才有），缺失时
    ``avg_ms`` / ``rows_sent`` 保持 0（报告以「-」展示）、资源维度不写进 ``sources``。

    ``count`` 语义随分组键变化：``sql_digest`` 有值时是模板执行次数；digest 全空、
    退到 ``sql_hash`` 时是同一 SQL 原文的命中次数。
    """
    if not row or len(row) < _DORIS_AUDIT_MIN_COLUMNS:
        return None
    (
        group_key,
        schema_name,
        sql_template,
        exec_count,
        max_query_time_ms,
        total_scan_rows,
        first_time,
        last_time,
    ) = row[:_DORIS_AUDIT_MIN_COLUMNS]

    # 可选增强列按固定下标取；越界 / 空值一律按「不可得」降级
    def extra(index):
        return row[index] if len(row) > index else None

    avg_ms = round(_to_float(extra(8)) or 0.0, 1)
    rows_sent = _to_int(extra(9)) or 0
    client_ip = str(extra(10) or "").strip()
    cpu_ms = _to_int(extra(11)) or 0
    peak_mem = _to_int(extra(12)) or 0
    scan_bytes = _to_int(extra(13)) or 0
    # 本轮窗口计数（2026-12-08）：只在采集侧传了 `since` 时才有这一列。
    # 列缺失 / NULL → None（不可得），**不写 0**：0 会被读成「本轮确实没执行」。
    window_count = _to_int(extra(14))

    sources = {"类型": "Doris", "来源": "__internal_schema.audit_log"}
    if client_ip:
        sources["客户端"] = client_ip
    if cpu_ms > 0:
        sources["CPU 累计"] = f"{cpu_ms} ms"
    if peak_mem > 0:
        sources["内存峰值"] = _format_bytes(peak_mem)
    if scan_bytes > 0:
        sources["扫描字节"] = _format_bytes(scan_bytes)

    return SlowSqlEntry(
        sql_template=_shorten(sql_template or group_key or "", limit=200),
        schema=str(schema_name or ""),
        count=_to_int(exec_count) or 0,
        avg_ms=avg_ms,
        max_ms=round(_to_float(max_query_time_ms) or 0.0, 1),
        rows_examined=_to_int(total_scan_rows) or 0,
        rows_sent=rows_sent,
        first_seen=_to_datetime(first_time),
        last_seen=_to_datetime(last_time),
        sources=sources,
        window_count=window_count,
    )


# ---------- Redis ----------


def _check_redis(instance: DbInstance, start: float, _connect) -> DbCheck:
    client = _open_redis(instance, _connect)
    try:
        metrics: dict[str, str] = {}
        warnings: list[str] = []
        messages: list[str] = []
        if not _is_pong(client.ping()):
            return DbCheck(
                instance=instance,
                verdict="fail",
                elapsed_ms=_elapsed_ms(start),
                metrics=metrics,
                messages=["PING 未返回 PONG，实例不可用"],
            )
        info = _guard(messages, "INFO", client.info) or {}
        version = info.get("redis_version")
        if version:
            metrics["版本"] = str(version)
        _collect_redis_memory(info, metrics, warnings)
        clients = _to_int(info.get("connected_clients"))
        if clients is not None:
            metrics["客户端连接数"] = str(clients)
        keys = _parse_keyspace(info)
        if keys is not None:
            metrics["键数量"] = str(keys)
        hits = _to_int(info.get("keyspace_hits"))
        misses = _to_int(info.get("keyspace_misses"))
        if hits is not None and misses is not None and (hits + misses) > 0:
            metrics["命中率"] = f"{hits / (hits + misses) * 100:.1f}%"
        _collect_redis_resources(info, metrics)
        return DbCheck(
            instance=instance,
            verdict="ok",
            elapsed_ms=_elapsed_ms(start),
            version=str(version) if version else None,
            metrics=metrics,
            warnings=warnings,
            messages=messages,
        )
    finally:
        client.close()


def _collect_redis_memory(info: dict, metrics, warnings) -> None:
    used = _to_int(info.get("used_memory"))
    maximum = _to_int(info.get("maxmemory")) or 0
    if used is None:
        return
    if maximum > 0:
        ratio = used / maximum
        metrics["内存使用"] = (
            f"{_format_bytes(used)}/{_format_bytes(maximum)}（{ratio * 100:.0f}%）"
        )
        if ratio >= DB_MEM_WARN_RATIO:
            warnings.append(f"内存使用率已达 {ratio * 100:.0f}%，接近上限")
    else:
        metrics["内存使用"] = _format_bytes(used)


def _collect_redis_resources(info: dict, metrics) -> None:
    """采集 Redis 的 CPU 与持久化文件大小（`INFO` 既有字段，无需额外命令）。

    边界（与 MySQL/Doris 的口径不同，报告说明栏会标注）：
    - `used_cpu_sys`/`used_cpu_user` 是**自启动以来的累计 CPU 秒数**（含后台线程），
      不是占用率——单次巡检无法得出百分比（需两次采样求差），故按累计时长展示；
    - Redis 不提供「剩余磁盘空间」；`aof_current_size` 是 AOF 文件当前大小、
      `rdb_last_bgsave_time_sec` 是最近一次 RDB 保存耗时，
      它们只能反映持久化文件的体积/状态，不能替代主机磁盘余量。
    """
    cpu_total = _redis_cpu_seconds(info)
    if cpu_total is not None:
        metrics["累计 CPU"] = _format_duration(cpu_total)

    aof_size = _to_int(info.get("aof_current_size"))
    if aof_size is not None:
        metrics["AOF 文件"] = _format_bytes(aof_size)
    else:
        # 未开启 AOF 时退回 RDB 最近一次保存的耗时（体积不在 INFO 中）
        bgsave = _to_int(info.get("rdb_last_bgsave_time_sec"))
        if bgsave is not None and bgsave >= 0:
            metrics["RDB 保存耗时"] = _format_duration(bgsave)


def _redis_cpu_seconds(info: dict) -> float | None:
    """累计 CPU 秒数 = user + sys（两者都缺失时返回 None）。"""
    total = 0.0
    found = False
    for key in ("used_cpu_sys", "used_cpu_user"):
        seconds = _to_float(info.get(key))
        if seconds is not None:
            total += seconds
            found = True
    return total if found else None


def _parse_keyspace(info: dict) -> int | None:
    total = 0
    found = False
    for key, value in info.items():
        if not _KEYSPACE_KEY_RE.fullmatch(str(key)):
            continue
        found = True
        if isinstance(value, dict):
            count = _to_int(value.get("keys"))
        else:
            match = re.search(r"keys=(\d+)", str(value))
            count = int(match.group(1)) if match else None
        if count:
            total += count
    return total if found else None


def _is_pong(value) -> bool:
    if value is True:
        return True
    return str(value).strip().upper() == "PONG"


# ---------- Doris ----------
#
# 说明：Doris 是三者中唯一能在协议内拿到真实主机侧容量的数据库——
# `SHOW BACKENDS` 直接给出每个 BE 的磁盘与内存/CPU 信息。


def _check_doris(
    instance: DbInstance, start: float, _connect, now: datetime | None = None,
    window: str = DB_SLOW_SQL_WINDOW_DEFAULT,
    since: datetime | None = None,
) -> DbCheck:
    conn = open_mysql_connection(instance, _connect)
    try:
        cur = conn.cursor()
        try:
            _fetch_rows(cur, "SELECT 1")
            metrics: dict[str, str] = {}
            warnings: list[str] = []
            messages: list[str] = []
            slow_entries: list[SlowSqlEntry] = []
            log_entries: list[LogErrorEntry] = []
            version = _fetch_scalar(cur, "SELECT VERSION()")
            if version is not None:
                metrics["版本"] = str(version)
            fe_result = _guard(
                messages, "FE 节点",
                lambda: _fetch_rows_with_columns(cur, "SHOW FRONTENDS"),
            )
            be_result = _guard(
                messages, "BE 节点",
                lambda: _fetch_rows_with_columns(cur, "SHOW BACKENDS"),
            )
            verdict = "ok"
            if fe_result is not None:
                fe_rows, fe_columns = fe_result
                alive, total = _alive_counts(fe_rows, fe_columns)
                metrics["FE 节点"] = f"{alive}/{total}"
                if alive < total:
                    verdict = "fail"
                    messages.append(f"Doris FE 存在非 Alive 节点（Alive {alive}/{total}）")
                if _doris_master_check(fe_rows, fe_columns, metrics, messages):
                    verdict = "fail"
            if be_result is not None:
                be_rows, be_columns = be_result
                alive, total = _alive_counts(be_rows, be_columns)
                metrics["BE 节点"] = f"{alive}/{total}"
                if total and alive / total < DB_BE_ALIVE_WARN_RATIO:
                    warnings.append(
                        f"Doris BE 可用率 {alive}/{total}"
                        f"（{alive / total * 100:.0f}%），低于阈值"
                    )
            _collect_capacity(cur, instance, metrics, messages)
            # 表空间统计（2026-11-19）：与 MySQL 同款（Doris SQL 无 DATA_FREE 列），
            # 紧随数据容量——展示顺序与 MySQL 分支对齐。
            table_stats, table_stats_total = _collect_table_stats(
                cur, instance, metrics, messages, _TABLE_STATS_SQL_DORIS
            )
            if be_result is not None:
                _collect_doris_resources(be_rows, be_columns, metrics)
            _collect_doris_tablet_health(cur, metrics, warnings, messages)
            _collect_doris_slow_queries(
                cur, metrics, warnings, messages, slow_entries, now, window, since
            )
            # 日志错误快照（2026-11-13）：与慢 SQL 同位（都在 Doris 分支末尾）、
            # 同语义（失败只写 messages，不影响 verdict）。
            _collect_doris_log_errors(cur, metrics, messages, log_entries, now)
        finally:
            cur.close()
        return DbCheck(
            instance=instance,
            verdict=verdict,
            elapsed_ms=_elapsed_ms(start),
            version=str(version) if version is not None else None,
            metrics=metrics,
            warnings=warnings,
            messages=messages,
            slow_queries=slow_entries,
            log_errors=log_entries,
            table_stats=table_stats,
            table_stats_total=table_stats_total,
        )
    finally:
        conn.close()


def _fetch_rows_with_columns(cur, sql: str) -> tuple[list, dict[str, int]]:
    """取行并快照「列名 → 下标」表：`cur.description` 属于**最近一次** execute，
    必须在执行后立即快照，否则会被后续语句覆盖。"""
    rows = _fetch_rows(cur, sql)
    return rows, _column_positions(cur)


def _doris_master_check(fe_rows, columns, metrics, messages) -> bool:
    """FE Master 唯一性：恰好一个 Master 属正常，0 个/多个都是元数据硬故障。

    返回 True 表示异常（调用方据此把 verdict 置为 fail——元数据无主与 FE 非 Alive
    同级，是比容量预警更硬的故障）。兼容两代 SHOW FRONTENDS 列型：新版本
    `IsMaster` 列为 true，老版本/部分发行版 `Role` 列直接写 MASTER。整份结果里
    两列都取不到时属「无法判断」——静默跳过，不输出指标也不影响 verdict
    （拿不到的不冒充结论）。
    """
    masters: list[str] = []
    determined = False
    for row in fe_rows:
        role = _column_value(row, columns, "Role")
        is_master = _column_value(row, columns, "IsMaster")
        if role is not None or is_master is not None:
            determined = True
        by_role = role is not None and str(role).strip().lower() == "master"
        by_flag = (
            is_master is not None
            and str(is_master).strip().lower() in ("true", "1", "yes")
        )
        if by_role or by_flag:
            host = _column_value(row, columns, "Host")
            masters.append(str(host).strip() if host is not None else "未知主机")
    if not determined:
        return False
    if len(masters) == 1:
        metrics["FE Master"] = masters[0]
        return False
    if not masters:
        metrics["FE Master"] = "无"
        messages.append(
            "Doris FE 无 Master 节点，元数据服务不可用，"
            "请检查各 FE 进程状态与 BDBJE 复制日志"
        )
        return True
    metrics["FE Master"] = "、".join(masters)
    messages.append(
        f"Doris FE 出现 {len(masters)} 个 Master 节点（{'、'.join(masters)}），"
        "选主状态异常，请检查 FE 集群元数据（常见于脑裂或元数据故障）"
    )
    return True


#: 回收站占用列的两代拼写：Apache Doris 文档正名为 TrashUsedCapacity，
#: 老版本 SHOW BACKENDS 输出过 TrashUsedCapCacity 的历史拼写，一并兼容。
_DORIS_TRASH_COLUMNS = ("TrashUsedCapacity", "TrashUsedCapCacity")


#: 各版本 SHOW PROC '/statistic' 里「不健康 Tablet」的候选列名
#: （该命令的列集随版本差异很大，取到哪个用哪个）。
_DORIS_UNHEALTHY_COLUMNS = ("UnhealthyTabletNum", "UnhealthyNum")


def _collect_doris_resources(be_rows, columns, metrics) -> None:
    """从 SHOW BACKENDS 行采集 BE 资源指标（磁盘 / 内存 / CPU / 回收站）。

    这是三者中唯一能拿到**真实主机侧容量**的来源：
    - 剩余磁盘：取所有 BE 中最紧张的一台（`AvailCapacity` 最小值），并显示 BE 台数；
    - 磁盘使用率：取 `UsedPct` 最大值（注意口径是「所有磁盘中最高的那个盘」）；
    - 内存占用：取 `MemUsed` 最小值（最吃紧的 BE，按 bytes 展示）；
    - CPU 核心数：取 `CpuCores` 最大值（静态配置，仅作上下文，不代表负载）；
    - 回收站：取最大值（最占盘的一台；回收站挤占数据盘配额，是磁盘"没满却写不进"
      的常见根因）。

    行按 `columns`（cursor.description 快照）解析：真实 PyMySQL 默认 cursor 返回
    元组，`row_field` 取不到——此前按字典行解析的写法在生产元组行下整组静默失效，
    故统一走 `_column_value`。老版本缺列时该指标不输出，不冒充 0。

    这些是**数据库自带指标**：磁盘是 BE 数据盘的剩余空间，内存/CPU 是 BE 进程的
    视角，不等于整台主机的 CPU 使用率——主机级资源需要 OS 侧采集（不在本设计内）。
    """
    avail_values: list[float] = []
    used_pct_values: list[float] = []
    mem_values: list[float] = []
    core_values: list[float] = []
    trash_values: list[float] = []
    for row in be_rows:
        for name, bucket in (
            ("AvailCapacity", avail_values),
            ("UsedPct", used_pct_values),
            ("MemUsed", mem_values),
            ("CpuCores", core_values),
        ):
            value = _to_float(_column_value(row, columns, name))
            if value is not None:
                bucket.append(value)
        trash = _doris_first_column(row, columns, _DORIS_TRASH_COLUMNS)
        if trash is not None:
            trash_values.append(trash)

    if avail_values:
        tightest = min(avail_values)
        suffix = ""
        if len(avail_values) > 1:
            suffix = f"（最紧张 / {len(avail_values)} 台 BE）"
        metrics["剩余磁盘"] = f"{_format_bytes(tightest)}{suffix}"
    if used_pct_values:
        metrics["磁盘使用率"] = f"{max(used_pct_values):.0f}%（单盘最高）"
    if mem_values:
        metrics["BE 内存"] = _format_bytes(min(mem_values))
    if core_values:
        metrics["CPU 核心"] = f"{max(core_values):.0f}"
    if trash_values:
        metrics["BE 回收站"] = _format_bytes(max(trash_values))


def _doris_first_column(row, columns, names: tuple[str, ...]) -> float | None:
    """候选列名依次取数值：两代 SHOW 命令列名拼写不同，哪个认得用哪个。"""
    for name in names:
        value = _to_float(_column_value(row, columns, name))
        if value is not None:
            return value
    return None


def _collect_doris_tablet_health(cur, metrics, warnings, messages) -> None:
    """采集副本健康（`SHOW PROC '/statistic'`，跨库汇总不健康 Tablet 数）。

    需要 ADMIN_PRIV：权限不足/该路径不可用时走 _guard 单向降级，只记 messages，
    不影响 verdict。「不健康数」按版本择路：有 UnhealthyTabletNum / UnhealthyNum
    列就直接求和；只有老版 HealthyNum 列时用 TabletNum - HealthyNum 派生；
    两列都没有（如 3.x 文档列型）→ 指标不输出，不冒充 0。> 0 是黄标（warnings），
    不改变 verdict——副本补齐是瞬常态，长期不收敛才需要人工介入。
    """
    rows = _guard(
        messages, "副本健康", lambda: _fetch_rows(cur, "SHOW PROC '/statistic'")
    )
    if not rows:
        return
    columns = _column_positions(cur)
    tablet_total = _doris_stat_sum(rows, columns, "TabletNum")
    if tablet_total is None:
        return
    unhealthy = _doris_stat_sum_any(rows, columns)
    if unhealthy is None:
        healthy = _doris_stat_sum(rows, columns, "HealthyNum")
        if healthy is None:
            return
        unhealthy = max(tablet_total - healthy, 0)
    metrics["不健康 Tablet"] = f"{unhealthy}（共 {tablet_total}）"
    if unhealthy > 0:
        warnings.append(
            f"Doris 存在 {unhealthy} 个不健康 Tablet（副本缺失或补齐中），"
            "请结合 BE 存活状态检查对应库表的副本补齐进度"
        )


def _doris_stat_sum(rows, columns, name: str) -> int | None:
    """SHOW PROC '/statistic' 数值列跨库求和；列缺失或任一行不可解析时返回 None。

    只累加 `DbId` 为整数的行——结果末尾的 Total 汇总行已是全量合计，再累加会翻倍。
    """
    total = 0
    seen = False
    for row in rows:
        if _to_int(_column_value(row, columns, "DbId")) is None:
            continue
        value = _to_int(_column_value(row, columns, name))
        if value is None:
            return None
        total += value
        seen = True
    return total if seen else None


def _doris_stat_sum_any(rows, columns) -> int | None:
    """候选列名逐一尝试跨库求和，哪个列在用哪个（版本兼容）。"""
    for name in _DORIS_UNHEALTHY_COLUMNS:
        total = _doris_stat_sum(rows, columns, name)
        if total is not None:
            return total
    return None


def _alive_counts(rows, columns) -> tuple[int, int]:
    """统计节点 Alive 数：元组行按 description 定位、字典行按名直取（见 `_column_value`）。

    行可能是元组（真实驱动默认 cursor）或字典（DictCursor）——PyMySQL 两种都可能返回。
    旧版「扫描行里第一个布尔值」的兜底已删除：IsMaster / Join 等布尔列排在 Alive
    前面时会取错列，把健康集群误判成 FE 大面积掉线。
    """
    alive = 0
    for row in rows:
        value = _column_value(row, columns, "Alive")
        if value is not None and str(value).strip().lower() in ("true", "1", "yes"):
            alive += 1
    return alive, len(rows)


# ---------- 通用工具 ----------


def row_field(row, name: str):
    """按列名取一列的值（列名大小写不敏感、忽略两端空白）。

    只对**字典行**（DictCursor）有效；元组等其它行型一律返回 ``None``。

    ⚠️ ``None`` 有**三种**来源，**不能**只凭 ``value is None`` 断定"这是元组行"：
      1. 行不是 dict（元组行）——只有这一种才该回退位置索引；
      2. 字典行里没有这一列；
      3. 字典行里该列的值是 SQL NULL。
    要"按名优先 + 非字典行回退索引"，用 :func:`cell`——那条规则只在那里实现一次；
    自己写 ``if value is None: row[index]`` 会对字典行抛 KeyError。
    """
    if isinstance(row, dict):
        target = name.strip().lower()
        for key, value in row.items():
            if str(key).strip().lower() == target:
                return value
    return None


def _column_positions(cur) -> dict[str, int]:
    """从 cursor.description 建立「列名小写 → 下标」映射。

    所有「必须按列名取值」的 SHOW 命令（MySQL `SHOW SLAVE STATUS`、Doris
    `SHOW FRONTENDS/BACKENDS/PROC`）都需要它：默认 cursor 返回元组，`row_field`
    只认字典行、取不到值；拿到 description 里的下标后交给 `cell()`
    （名优先、非字典行回退下标）。

    description 缺失（部分假驱动 / 未执行过语句）时返回空 dict——元组行于是取不到值，
    降级为 None，不会误取某一列。
    """
    positions: dict[str, int] = {}
    for index, column in enumerate(getattr(cur, "description", None) or []):
        try:
            name = str(column[0]).strip().lower()
        except (TypeError, IndexError):
            continue
        if name:
            positions[name] = index
    return positions


def _column_value(row, positions: dict[str, int], name: str):
    """按列名取一列的值；元组行按 description 定位、字典行按名直取，取不到返回 None。

    用「越界哨兵」串起 `cell()` 的既有语义：description 里没有该列时传 `len(row)`
    作为下标，`row[len(row)]` 必然 IndexError 被 `cell` 吞掉返回 None——
    避免退化成 `row[-1]`（那会静默取到最后一列，即把别列的值当成本列的值）。
    """
    return cell(row, positions.get(name.strip().lower(), len(row)), name)


def cell(row, index: int, name: str):
    """按列名取一列的值；行**不是字典**（元组/序列）时自动回退到位置索引。

    为什么要有它：``row_field`` 的 ``None`` 有三种来源（行不是字典 / 没这一列 / 值是 NULL），
    只凭 ``None`` 判定"这是元组行"是错的——对字典行用 ``row[index]`` 会 KeyError。
    "按名优先 + 回退索引"这条规则只在这里实现一次，跨包消费者（服务端）直接用本函数，
    **不要**各自再写一遍 ``isinstance(row, dict)`` 判断。

    行越界、或行型既不支持按名也不支持按下标时返回 ``None``。
    """
    value = row_field(row, name)
    if value is None and not isinstance(row, dict):
        try:
            return row[index]
        except (IndexError, KeyError, TypeError):
            return None
    return value


def _fetch_rows(cur, sql: str, params=None) -> list:
    cur.execute(sql, params)
    return list(cur.fetchall() or [])


def _fetch_scalar(cur, sql: str, params=None):
    rows = _fetch_rows(cur, sql, params)
    return rows[0][0] if rows and rows[0] else None


def _show_number(cur, sql: str):
    rows = _fetch_rows(cur, sql)
    if not rows or len(rows[0]) < 2:
        return None
    return _to_int(rows[0][1])


def _show_float(cur, sql: str):
    rows = _fetch_rows(cur, sql)
    if not rows or len(rows[0]) < 2:
        return None
    return _to_float(rows[0][1])


def _guard(messages: list[str], label: str, func):
    """执行单项指标查询：失败时记入中文 messages 并返回 None（不影响 verdict）。"""
    try:
        return func()
    except Exception as exc:  # noqa: BLE001 - 单项失败不应影响整体可用性
        messages.append(f"{label}查询失败：{exc}")
        return None


def _describe_error(exc: BaseException) -> str:
    """把驱动异常转成面向用户的中文说明。"""
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if "mysql_native_password" in text:
        # MySQL 8.4 起默认禁用该插件，老账号升级后连接失败是最高频故障（设计 §3）；
        # 文案要可操作：给出账号迁移与临时启用两条处置路径
        return (
            f"认证插件不可用：{exc}\n"
            "实例可能已禁用 mysql_native_password 认证插件（MySQL 8.4 起默认关闭）。\n"
            "处置：把巡检账号改为 caching_sha2_password"
            "（ALTER USER … IDENTIFIED WITH caching_sha2_password BY '…'），"
            "或在实例配置 mysql_native_password=ON 临时启用。"
        )
    if "timeout" in name or "timed out" in text or "timeout" in text:
        return f"连接超时：{exc}"
    if "access denied" in text or "authentication" in text or "auth" in name:
        return f"认证失败：{exc}"
    if "refused" in name or "refused" in text:
        return f"连接被拒绝：{exc}"
    return f"连接失败：{exc}"


def _to_int(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_duration(seconds) -> str:
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}天{hours}小时" if hours else f"{days}天"
    if hours:
        return f"{hours}小时{minutes}分"
    if minutes:
        return f"{minutes}分{secs}秒"
    return f"{secs}秒"


def _format_bytes(num) -> str:
    size = float(num)
    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    order = 0
    while size >= 1024 and order < len(units) - 1:
        size /= 1024
        order += 1
    if order == 0:
        return f"{int(size)} B"
    return f"{size:.1f} {units[order]}"


def _format_seconds(seconds) -> str:
    """把秒数格式化为「4.2s」「350ms」这类紧凑可读文本（亚秒降级为毫秒）。"""
    value = float(seconds)
    if value >= 1.0:
        text = f"{value:.1f}"
        if text.endswith(".0"):
            text = text[:-2]
        return f"{text}s"
    milliseconds = value * 1000.0
    if milliseconds >= 1.0:
        return f"{milliseconds:.0f}ms"
    return f"{value * 1e6:.0f}us"


def _shorten(text: str, limit: int = 60) -> str:
    """压缩空白并截断过长文本，便于把 digest 放进单行预警说明。"""
    compact = " ".join(str(text).split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1] + "…"


def _elapsed_ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000.0, 3)
