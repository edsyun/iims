# iims_server/sync_check.py
"""数据同步对账（迁移 0033）：MySQL → 腾讯云 TDSQL-C（DTS 链路）的每日库侧对账。

## 口径（docs/_archive/2026-12-21-process/prompts/2026-11-18-dts-reconciliation-prompt.md；决策点已按规划稿建议档拍板）

```
夜间到点（项目级 sync_check_time，默认 03:30）→ 逐项目逐链路：
  C1 全表行数（每表可开关）  SELECT COUNT(*) 两边比对
  C2 水位对账（有水位列）    SELECT MAX(wm) 两边比对 → 延迟秒数
  C3 窗口校验和（有水位列）  BIT_XOR(CRC32(CONCAT_WS(...))) 昨日窗口比对
  C4 全表校验和              仅手动（单表）
→ SQLite sync_check_run / sync_check_table_result（追加型，retention 90 天）
→ 发现差异（fail/error）→ 只报忧通知（飞书 + SMTP 双通道聚合一条；手动触发不通知）
```

## 关键口径红线（改这里之前先读）

- **窗口是滚动 24h**：``[目标日 00:00 − 缓冲, 次日 00:00 − 缓冲)``（缓冲 =
  `SYNC_CHECK_LAG_GRACE_SECONDS`，默认 300s）。两端同时内缩，窗口**连续、不重不漏**——
  目标日尾部 5 分钟的行（同步可能仍在途）并入下一轮窗口的开头，把「同步延迟」从
  「对账差异」里剥出来；缺口或重叠都是口径 bug。
- **DTS 不是 MySQL 原生复制**：源库 `SHOW REPLICA STATUS` 看不到 DTS 进度，
  延迟的唯一库侧信号是目标端水位比对（`db_replication_lag` 口径不适用本模块）。
- **水位差是 warning 不是 fail**：它主要是延迟信号；**负值（目标超前）同样 warning**
  ——那通常是两边时区/水位列口径不一致，属于要对人说话的异常。
- **校验和**：`BIT_XOR` 行序无关（两边不需要 ORDER BY）；每列 `IFNULL(CAST(col AS CHAR),
  CONCAT(CHAR(1),'N'))` —— `CONCAT_WS` 跳过 NULL，NULL 不哨兵化会让不同 NULL 模式
  碰撞成同一校验和；`CHAR(1)` 用函数而不是字符串字面量（避免转义层歧义）；
  **FLOAT/DOUBLE 列排除**并在结果行 `excluded_columns` 说明（浮点比较两边格式化差异
  不可控，拿不准就不算，不冒充）。
- **单向降级**（AGENTS §4 第 2 条）：单表单维度查询失败只写该维度失败说明，不影响
  其它维度与其它表；所有请求的维度都失败 → verdict=unknown（不用假值冒充，
  AGENTS §4 第 3 条）。
- **全程只读**：对账只发 `SELECT`；表名/列名来自用户配置，一律过 `quote_ident`
  白名单（防注入的闸在配置面同样要挡）。

## 凭据边界

源实例复用 `db_instance` 表（`secretstore` 解密，record_id = 实例行 id）；目标库口令
是 `sync_pair.target_password_enc`（AAD 绑 slug，record_id = 链路行 id）。明文只活在
core 模型与连接生命周期内，不进日志 / 模板 / URL / 审计。
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
from datetime import date, datetime, time, timedelta
from typing import Any, Callable, Iterable, Sequence

from iims_server.core import config
from iims_server.core.db_checkers import cell, open_mysql_connection

from . import db, paths, secretstore
from .dao import instances as instances_dao
from .dao import projects as projects_dao
from .dao import sync_check as dao
from .dao.scope import Scope, internal_scope
from .models import DbInstance

__all__ = [
    "SYNC_GRACE",
    "VERDICT_OK",
    "VERDICT_WARNING",
    "VERDICT_FAIL",
    "VERDICT_UNKNOWN",
    "reconcile_window",
    "quote_ident",
    "parse_tables_text",
    "checksum_columns",
    "checksum_sql",
    "table_verdict",
    "failure_reason",
    "core_probe_instance",
    "check_pair",
    "run_pair_manual",
    "probe_table_names",
    "yesterday_int",
    "due_sync_checks",
    "run_due_sync_checks",
]

_logger = logging.getLogger(__name__)

#: tick 到期判断的宽限窗（与 scheduler.due_weekly_reports 的 GRACE 同量级）。
SYNC_GRACE = timedelta(minutes=10)

VERDICT_OK = "ok"
VERDICT_WARNING = "warning"
VERDICT_FAIL = "fail"
VERDICT_UNKNOWN = "unknown"

#: 不参与校验和的列类型（小写）。DECIMAL 保留：CAST AS CHAR 定长定点、两边确定。
_FLOAT_TYPES = frozenset({"float", "double"})

_IDENT_RE = re.compile(r"^[A-Za-z0-9_$]+$")

#: 表清单解析的布尔字段合法值（"1"/"0" 之外的值直接报中文错，不静默解释）。
_FLAG_VALUES = {"1": True, "0": False, "是": True, "否": False, "y": True, "n": False}


def _to_int(value: Any) -> int | None:
    """聚合列的防御性取整：None / 空串 → None（不冒充 0）；坏值 → None。"""
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def failure_reason(exc: Exception) -> str:
    """把驱动异常收敛成**可操作**的中文短句（原文进服务端日志，不进模板/结果行——
    异常文本可能带主机名与驱动内部细节）。"""
    text = str(exc)
    lowered = text.lower()
    if "timed out" in lowered or "timeout" in lowered:
        return "连接或读取超时（检查网络可达与对账超时配置）"
    if "access denied" in lowered:
        return "认证失败（检查账号与口令）"
    if "unknown database" in lowered:
        return "数据库不存在（检查库名拼写）"
    if "doesn't exist" in lowered or "doesn't exist" in text:
        return "表不存在（检查表名与同步是否建表）"
    if "can't connect" in lowered or "connection refused" in lowered:
        return "无法建立连接（检查地址端口与防火墙）"
    return f"查询失败（{type(exc).__name__}，详见服务端日志）"


# ---------------------------------------------------------------- 纯函数：窗口与标识符

def reconcile_window(day: date, *, grace_seconds: int = config.SYNC_CHECK_LAG_GRACE_SECONDS) -> tuple[str, str]:
    """目标日的对账窗口 ``[起点, 终点)``（**纯函数**，测试钉住连续性）。

    滚动 24h：``[目标日 00:00 − 缓冲, 次日 00:00 − 缓冲)``。两端同时内缩保证
    「尾部残余并入下一轮窗口的开头」成立——只内缩右边界会每天留出一段永远没人
    对账的 5 分钟缺口。返回 SQL 字面值比较用的 ``"%Y-%m-%d %H:%M:%S"`` 文本。
    """
    start = datetime.combine(day, time.min) - timedelta(seconds=grace_seconds)
    end = datetime.combine(day + timedelta(days=1), time.min) - timedelta(seconds=grace_seconds)
    return start.strftime("%Y-%m-%d %H:%M:%S"), end.strftime("%Y-%m-%d %H:%M:%S")


def quote_ident(name: str) -> str:
    """反引号包裹白名单标识符（表名/列名来自用户配置——**配置面也要防注入**）。

    非 ``[A-Za-z0-9_$]`` 一律拒绝并给中文错；刻意不接受空串（调用方先判空）。
    """
    cleaned = str(name).strip().strip("`")
    if not cleaned or not _IDENT_RE.fullmatch(cleaned):
        raise ValueError(f"非法的表名/列名（只允许字母、数字、下划线、$）：{name!r}")
    return f"`{cleaned}`"


def parse_tables_text(text: str) -> list[dict[str, Any]]:
    """表清单文本 → 结构化清单（**纯函数**，坏行直接中文报错，不静默跳过）。

    每行一张表：``表名[,水位列[,行数(1/0)][,校验和(1/0)]]``；``#`` 开头是注释行；
    逗号中英文皆可。默认：行数开；校验和有水位列才默认开。校验和依赖水位列
    （窗口没有边界就无法切增量），配了校验和没配水位列是配置错误，报错不迁就。
    """
    tables: list[dict[str, Any]] = []
    seen: set[str] = set()
    for lineno, raw in enumerate(str(text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        fields = [f.strip() for f in line.replace("，", ",").split(",")]
        table = fields[0]
        try:
            quote_ident(table)
        except ValueError as exc:
            raise ValueError(f"第 {lineno} 行：{exc}") from exc
        if table in seen:
            raise ValueError(f"第 {lineno} 行：表 {table} 重复出现")
        seen.add(table)
        watermark = fields[1] if len(fields) > 1 and fields[1] else ""
        if watermark:
            quote_ident(watermark)
        row_count = True
        if len(fields) > 2 and fields[2]:
            flag = _FLAG_VALUES.get(fields[2].lower())
            if flag is None:
                raise ValueError(f"第 {lineno} 行：行数开关只允许 0/1，得到 {fields[2]!r}")
            row_count = flag
        checksum = bool(watermark)
        if len(fields) > 3 and fields[3]:
            flag = _FLAG_VALUES.get(fields[3].lower())
            if flag is None:
                raise ValueError(f"第 {lineno} 行：校验和开关只允许 0/1，得到 {fields[3]!r}")
            checksum = flag
        if checksum and not watermark:
            raise ValueError(f"第 {lineno} 行：表 {table} 配了校验和但没有水位列（增量校验和需要窗口边界）")
        tables.append({
            "table": table,
            "watermark": watermark,
            "row_count": row_count,
            "checksum": checksum,
            "enabled": True,
        })
    return tables


# ---------------------------------------------------------------- 纯函数：SQL 构造与判定

def checksum_columns(
    columns: Sequence[tuple[str, str]],
) -> tuple[list[str], list[str]]:
    """information_schema 列清单 → ``(参与校验和的列, 排除的浮点列)``（**纯函数**）。"""
    keep: list[str] = []
    excluded: list[str] = []
    for name, dtype in columns:
        if str(dtype or "").strip().lower() in _FLOAT_TYPES:
            excluded.append(name)
        else:
            keep.append(name)
    return keep, excluded


def checksum_sql(
    table: str,
    cols: Sequence[str],
    *,
    watermark: str = "",
    window: tuple[str, str] | None = None,
) -> tuple[str, tuple]:
    """窗口/全表校验和 SQL（**纯函数**，表达式逐字被测试钉住）。

    ``window=None`` = C4 全表校验和（手动）；否则 ``WHERE wm >= %s AND wm < %s``
    （窗口字面值走参数，不拼进 SQL）。哨兵 = ``CONCAT(CHAR(1), 'N')``。
    """
    parts = ", ".join(
        f"IFNULL(CAST({quote_ident(col)} AS CHAR), CONCAT(CHAR(1), 'N'))" for col in cols
    )
    sql = (
        f"SELECT COUNT(*) AS cnt,"
        f" BIT_XOR(CRC32(CONCAT_WS('|', {parts}))) AS ck"
        f" FROM {quote_ident(table)}"
    )
    params: tuple = ()
    if window is not None:
        sql += f" WHERE {quote_ident(watermark)} >= %s AND {quote_ident(watermark)} < %s"
        params = (window[0], window[1])
    return sql, params


def table_verdict(
    row_diff: int | None,
    checksum_match: bool | None,
    watermark_lag_seconds: int | None,
    *,
    computed: bool,
) -> str:
    """表级 verdict（**纯函数**，五场景测试逐格钉住）：fail > warning > ok > unknown。

    ``computed=False``（所有请求的维度都拿不到）→ unknown；``checksum_match is None``
    表示没做校验和（不算失败）；``watermark_lag_seconds < 0``（目标超前）与超阈值
    同样 warning。
    """
    if not computed:
        return VERDICT_UNKNOWN
    if row_diff is not None and row_diff != 0:
        return VERDICT_FAIL
    if checksum_match is False:
        return VERDICT_FAIL
    if watermark_lag_seconds is not None and (
        watermark_lag_seconds > config.SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS
        or watermark_lag_seconds < 0
    ):
        return VERDICT_WARNING
    return VERDICT_OK


# ---------------------------------------------------------------- 连接与取数（可注入）

def core_probe_instance(row: DbInstance, plaintext: str, database: str = ""):
    """探测用的 core 连接模型（库名留空 = 沿用实例行自己的库；路由「探测表清单」用）。"""
    from iims_server.core import db_models as core_db_models

    return core_db_models.DbInstance(
        name=row.name,
        kind="mysql",
        host=row.host,
        port=row.port,
        username=row.username,
        password=plaintext,
        database=database or row.database,
        timeout_seconds=config.SYNC_CHECK_QUERY_TIMEOUT_SECONDS,
        enabled=True,
        note="",
    )


def _core_source_instance(row: DbInstance, pair: dao.SyncPair, plaintext: str):
    """源实例 → core 连接模型：库名用链路配置（覆盖实例行），超时用对账专用大超时
    （COUNT/校验和可能扫大表，巡检默认 5s 不够）。"""
    from iims_server.core import db_models as core_db_models

    return core_db_models.DbInstance(
        name=row.name,
        kind="mysql",
        host=row.host,
        port=row.port,
        username=row.username,
        password=plaintext,
        database=pair.source_database or row.database,
        timeout_seconds=config.SYNC_CHECK_QUERY_TIMEOUT_SECONDS,
        enabled=True,
        note="",
    )


def _core_target_instance(pair: dao.SyncPair, plaintext: str):
    from iims_server.core import db_models as core_db_models

    return core_db_models.DbInstance(
        name=pair.name,
        kind="mysql",
        host=pair.target_host,
        port=pair.target_port,
        username=pair.target_user,
        password=plaintext,
        database=pair.target_database,
        timeout_seconds=config.SYNC_CHECK_QUERY_TIMEOUT_SECONDS,
        enabled=True,
        note="",
    )


def _fetchall(db_conn: Any, sql: str, params: tuple | None = None) -> list[Any]:
    """轻量取数封装：只依赖 cursor 的 execute/fetchall/close（离线假连接同形）。"""
    cur = db_conn.cursor()
    try:
        cur.execute(sql, params)
        return list(cur.fetchall())
    finally:
        cur.close()


def _fetch_columns(db_conn: Any, database: str, table: str) -> list[tuple[str, str]]:
    """information_schema 的列清单 ``[(列名, 类型)]``（按定义序）。空 = 表不存在或无权限。"""
    rows = _fetchall(
        db_conn,
        "SELECT COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS"
        " WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (database, table),
    )
    return [
        (str(cell(row, 0, "COLUMN_NAME") or ""), str(cell(row, 1, "DATA_TYPE") or ""))
        for row in rows
    ]


def _as_datetime(value: Any) -> datetime | None:
    """水位值 → datetime（datetime 原样、字符串按 ISO / 常见格式解析）；解析不了给 None。"""
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, time.min)
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    for fmt in (None, "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.fromisoformat(text) if fmt is None else datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _fmt_watermark(value: Any) -> str:
    """水位值 → 结果行存储文本（datetime 定格式、其余原样；None → 空串）。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.isoformat()
    return str(value).strip()


def _watermark_lag_seconds(source_value: Any, target_value: Any) -> int | None:
    """源/目标 MAX(wm) 的时间差（秒，源 − 目标）；任一端解析不了 → None（不冒充 0）。"""
    src = _as_datetime(source_value)
    tgt = _as_datetime(target_value)
    if src is None or tgt is None:
        return None
    return int((src - tgt).total_seconds())


# ---------------------------------------------------------------- 单表对账

def _check_one_table(
    source_conn: Any,
    target_conn: Any,
    cfg: dict[str, Any],
    *,
    source_database: str,
    target_database: str,
    window: tuple[str, str] | None,
) -> dict[str, Any]:
    """对一张表执行启用的维度，产出结果行（单表内**单向降级**：维度失败不影响其它维度）。

    ``window=None`` = C4 全表校验和模式（全表 COUNT + 全表校验和）。
    """
    table = str(cfg.get("table") or "")
    watermark = str(cfg.get("watermark") or "")
    result: dict[str, Any] = {
        "table_name": table,
        "source_rows": None,
        "target_rows": None,
        "row_diff": None,
        "source_window_rows": None,
        "target_window_rows": None,
        "source_checksum": "",
        "target_checksum": "",
        "checksum_match": None,
        "source_watermark": "",
        "target_watermark": "",
        "watermark_lag_seconds": None,
        "excluded_columns": "",
        "verdict": VERDICT_UNKNOWN,
        "message": "",
    }

    # 列清单：源端缺失 → unknown；目标端缺失 → fail（数据完整性被破坏，不是"拿不到"）。
    source_cols = _fetch_columns(source_conn, source_database, table)
    if not source_cols:
        result["message"] = "源端表不存在（或账号无列权限），无法对账"
        return result
    target_cols = _fetch_columns(target_conn, target_database, table)
    if not target_cols:
        result["message"] = "目标端表不存在（同步未建表或表已删除）"
        result["verdict"] = VERDICT_FAIL
        return result

    keep_cols, excluded = checksum_columns(source_cols)
    notes: list[str] = []
    if excluded:
        result["excluded_columns"] = "、".join(excluded)
        notes.append(f"浮点列不参与校验和：{result['excluded_columns']}")
    if {name for name, _ in source_cols} != {name for name, _ in target_cols}:
        notes.append("两端列清单不一致（校验和以源端列为准）")

    computed = False
    row_diff: int | None = None
    checksum_match: bool | None = None
    lag: int | None = None

    # C1 全表行数
    if cfg.get("row_count"):
        try:
            src_rows = _to_int(cell(_fetchall(source_conn, f"SELECT COUNT(*) AS cnt FROM {quote_ident(table)}")[0], 0, "cnt"))
            tgt_rows = _to_int(cell(_fetchall(target_conn, f"SELECT COUNT(*) AS cnt FROM {quote_ident(table)}")[0], 0, "cnt"))
            if src_rows is None or tgt_rows is None:
                raise ValueError("COUNT 结果不可解析")
            result["source_rows"], result["target_rows"] = src_rows, tgt_rows
            row_diff = src_rows - tgt_rows
            result["row_diff"] = row_diff
            computed = True
            if row_diff != 0:
                notes.append(f"全表行数差 {row_diff}（源 {src_rows} / 目标 {tgt_rows}）")
        except Exception as exc:  # noqa: BLE001 —— 单维度降级（AGENTS §4 第 2 条）
            _logger.warning("对账表 %s 的行数查询失败：%s", table, exc)
            notes.append(f"行数对账未执行（{failure_reason(exc)}）")

    # C2 水位差（延迟信号）
    if watermark:
        try:
            src_wm = cell(_fetchall(source_conn, f"SELECT MAX({quote_ident(watermark)}) AS wm FROM {quote_ident(table)}")[0], 0, "wm")
            tgt_wm = cell(_fetchall(target_conn, f"SELECT MAX({quote_ident(watermark)}) AS wm FROM {quote_ident(table)}")[0], 0, "wm")
            result["source_watermark"] = _fmt_watermark(src_wm)
            result["target_watermark"] = _fmt_watermark(tgt_wm)
            if src_wm is not None or tgt_wm is not None:
                lag = _watermark_lag_seconds(src_wm, tgt_wm)
                result["watermark_lag_seconds"] = lag
                computed = True
                if lag is None:
                    notes.append("水位值无法解析成时间（检查水位列类型与两边时区）")
                elif lag > config.SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS:
                    notes.append(f"水位差 {lag} 秒，超过告警线 {config.SYNC_CHECK_WATERMARK_LAG_WARN_SECONDS} 秒（延迟信号）")
                elif lag < 0:
                    notes.append(f"目标端水位比源端新 {abs(lag)} 秒（检查两边时区与水位列口径）")
        except Exception as exc:  # noqa: BLE001
            _logger.warning("对账表 %s 的水位查询失败：%s", table, exc)
            notes.append(f"水位对账未执行（{failure_reason(exc)}）")

    # C3 窗口校验和（window=None 时为 C4 全表校验和）
    if cfg.get("checksum") and watermark and keep_cols:
        try:
            sql, params = checksum_sql(table, keep_cols, watermark=watermark, window=window)
            src_row = _fetchall(source_conn, sql, params)[0]
            tgt_row = _fetchall(target_conn, sql, params)[0]
            src_cnt = _to_int(cell(src_row, 0, "cnt"))
            tgt_cnt = _to_int(cell(tgt_row, 0, "cnt"))
            src_ck = _to_int(cell(src_row, 1, "ck"))
            tgt_ck = _to_int(cell(tgt_row, 1, "ck"))
            if None in (src_cnt, tgt_cnt, src_ck, tgt_ck):
                raise ValueError("校验和结果不可解析")
            result["source_window_rows"], result["target_window_rows"] = src_cnt, tgt_cnt
            result["source_checksum"] = str(src_ck)
            result["target_checksum"] = str(tgt_ck)
            checksum_match = bool(src_cnt == tgt_cnt and src_ck == tgt_ck)
            result["checksum_match"] = 1 if checksum_match else 0
            computed = True
            if not checksum_match:
                where = "全表" if window is None else "窗口"
                notes.append(
                    f"{where}校验和不一致（源 {src_cnt} 行 ck={src_ck} / 目标 {tgt_cnt} 行 ck={tgt_ck}）"
                )
        except Exception as exc:  # noqa: BLE001
            _logger.warning("对账表 %s 的校验和查询失败：%s", table, exc)
            notes.append(f"校验和未执行（{failure_reason(exc)}）")
    elif cfg.get("checksum") and not keep_cols:
        notes.append("全部列都是浮点类型，校验和无从计算")

    result["verdict"] = table_verdict(row_diff, checksum_match, lag, computed=computed)
    result["message"] = "；".join(notes)
    return result


# ---------------------------------------------------------------- 链路对账（编排）

def check_pair(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    pair: dao.SyncPair,
    *,
    day: int,
    trigger_kind: str,
    now: datetime | None = None,
    only_table: str = "",
    full_checksum: bool = False,
    _connect: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """对一条链路跑一次对账并落库，返回
    ``{"run_id", "status", "table_total", "table_fail", "table_warn", "error"}``。

    ``full_checksum=True``（配 ``only_table``）= C4 全表校验和；链路级失败（连不上/
    密钥不可读/没有启用的表）→ run status=error，**不抛**——失败原因同时给调用方
    与 run 行。``_connect`` 供离线测试注入连接工厂（生产不传）。
    """
    run_id = dao.insert_run(
        scope, conn, project_id,
        pair_id=pair.id, pair_name=pair.name, day=int(day), trigger_kind=trigger_kind, now=now,
    )
    summary = {"run_id": run_id, "day": int(day), "status": "error", "table_total": 0,
               "table_fail": 0, "table_warn": 0, "error": ""}

    tables = [t for t in pair.tables if t.get("enabled", True)]
    if only_table:
        tables = [t for t in tables if t.get("table") == only_table]
        if not tables:
            reason = f"表 {only_table} 不在链路「{pair.name}」的清单里（或未启用）"
            dao.finish_run(scope, conn, project_id, run_id, status="error", error=reason, now=now)
            summary["error"] = reason
            return summary
    if not tables:
        reason = f"链路「{pair.name}」没有启用的对账表"
        dao.finish_run(scope, conn, project_id, run_id, status="error", error=reason, now=now)
        summary["error"] = reason
        return summary

    master_key = secretstore.load_master_key()
    if master_key is None:
        reason = "密钥不可读（IIMS_SECRET_KEY_PATH 指向的密钥文件缺失或损坏），无法解密连接口令"
        dao.finish_run(scope, conn, project_id, run_id, status="error", error=reason, now=now)
        summary["error"] = reason
        return summary

    try:
        inst_row = instances_dao.get(scope, conn, project_id, pair.source_instance_id)
        if inst_row is None or inst_row.kind != "mysql":
            raise RuntimeError(f"源实例不存在或不是 MySQL 实例：{pair.source_instance_id}")
        source_plain = secretstore.decrypt_secret(
            inst_row.password_enc, master_key, record_id=inst_row.id, project_id=project_id
        )
        target_plain = secretstore.decrypt_secret(
            pair.password_enc, master_key, record_id=pair.id, project_id=project_id
        )
    except Exception as exc:  # noqa: BLE001 —— 凭据/配置失败折成 run error，不外抛
        _logger.warning("对账链路 %s 的凭据解析失败：%s", pair.name, exc)
        reason = failure_reason(exc) if not isinstance(exc, RuntimeError) else str(exc)
        dao.finish_run(scope, conn, project_id, run_id, status="error", error=reason, now=now)
        summary["error"] = reason
        return summary

    source_conn = target_conn = None
    window = None if full_checksum else reconcile_window(_day_to_date(day))
    try:
        try:
            source_conn = open_mysql_connection(
                _core_source_instance(inst_row, pair, source_plain), _connect=_connect
            )
            target_conn = open_mysql_connection(
                _core_target_instance(pair, target_plain), _connect=_connect
            )
        except Exception as exc:  # noqa: BLE001 —— 连接失败 = 整条链路无法对账
            _logger.warning("对账链路 %s 连接失败：%s", pair.name, exc)
            reason = failure_reason(exc)
            dao.finish_run(scope, conn, project_id, run_id, status="error", error=reason, now=now)
            summary["error"] = reason
            return summary

        rows = []
        for cfg in tables:
            # 单表隔离（AGENTS §4 第 2 条的单表版）：列清单查询等任何未捕获异常都
            # 折成该表的 unknown 行，绝不拖垮链路里其余表。
            try:
                rows.append(_check_one_table(
                    source_conn, target_conn, cfg,
                    source_database=pair.source_database or inst_row.database,
                    target_database=pair.target_database,
                    window=window,
                ))
            except Exception as exc:  # noqa: BLE001
                _logger.exception("对账表 %s 执行失败（链路 %s）", cfg.get("table"), pair.name)
                rows.append({
                    "table_name": str(cfg.get("table") or ""),
                    "source_rows": None, "target_rows": None, "row_diff": None,
                    "source_window_rows": None, "target_window_rows": None,
                    "source_checksum": "", "target_checksum": "", "checksum_match": None,
                    "source_watermark": "", "target_watermark": "",
                    "watermark_lag_seconds": None, "excluded_columns": "",
                    "verdict": VERDICT_UNKNOWN,
                    "message": f"对账未执行（{failure_reason(exc)}）",
                })
        dao.insert_table_results(scope, conn, project_id, run_id, rows, now=now)
        total = len(rows)
        fails = sum(1 for row in rows if row["verdict"] == VERDICT_FAIL)
        warns = sum(
            1 for row in rows
            if row["verdict"] == VERDICT_WARNING or row["verdict"] == VERDICT_UNKNOWN
        )
        status = "fail" if fails else "ok"
        dao.finish_run(
            scope, conn, project_id, run_id, status=status,
            table_total=total, table_fail=fails, table_warn=warns, now=now,
        )
        summary.update(status=status, table_total=total, table_fail=fails, table_warn=warns)
        return summary
    finally:
        for db_conn in (source_conn, target_conn):
            if db_conn is not None:
                try:
                    db_conn.close()
                except Exception:  # noqa: BLE001 —— 关连接失败不影响结果
                    pass


def run_pair_manual(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    pair_id: str,
    *,
    only_table: str = "",
    full_checksum: bool = False,
    now: datetime | None = None,
    _connect: Callable[[Any], Any] | None = None,
) -> dict[str, Any]:
    """手动触发一条链路（路由入口）：trigger=manual、目标日 = 昨天、**不发通知**
    （结果当场可见）。链路不存在 → `PairNotFoundError`（路由转 404）。
    """
    pair = dao.get_pair(scope, conn, project_id, pair_id)
    if pair is None:
        raise dao.PairNotFoundError(f"同步链路不存在：{pair_id}")
    return check_pair(
        scope, conn, project_id, pair,
        day=yesterday_int(now), trigger_kind="manual", now=now,
        only_table=only_table, full_checksum=full_checksum, _connect=_connect,
    )


def probe_table_names(core_instance: Any) -> list[str]:
    """探测源实例某库的表清单（信息由 information_schema 提供；连接失败抛给调用方收敛）。"""
    db_conn = open_mysql_connection(core_instance)
    try:
        rows = _fetchall(
            db_conn,
            "SELECT TABLE_NAME FROM information_schema.TABLES"
            " WHERE TABLE_SCHEMA = %s ORDER BY TABLE_NAME",
            (core_instance.database,),
        )
        return [str(cell(row, 0, "TABLE_NAME") or "") for row in rows if row]
    finally:
        try:
            db_conn.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 到期判断与跑批

def _parse_hhmm(text: str) -> tuple[int, int] | None:
    parts = str(text or "").strip().split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def due_sync_checks(
    rows: Iterable[Any],
    now: datetime,
    *,
    grace: timedelta = SYNC_GRACE,
) -> list[str]:
    """到期的对账项目 slug（**纯函数**，不碰库不碰时钟；与 ``due_weekly_reports`` 同骨架）。

    三道闸：``now`` 落在 ``(scheduled, scheduled + grace]``（晚起必然窗口外 → 不补跑
    在结构上成立）；``sync_check_last_run_at`` 日期部分 != 今天（同日判重：窗口内
    多个 tick 只跑一次；失败也写了 run_at，当天不再重试——错误在页面可见，明天再试）。
    """
    due: list[str] = []
    today = now.date().isoformat()
    for row in rows:
        hm = _parse_hhmm(row["sync_check_time"])
        if hm is None:
            continue  # 坏配置按"这个项目跳过"（DAO 已挡，纵深防御）
        scheduled = now.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        if not (scheduled < now <= scheduled + grace):
            continue
        if (row["sync_check_last_run_at"] or "")[:10] == today:
            continue
        due.append(str(row["slug"]))
    return due


def yesterday_int(now: datetime | None = None) -> int:
    moment = now or datetime.now()
    return int((moment.date() - timedelta(days=1)).strftime("%Y%m%d"))


def _day_to_date(day: int) -> date:
    text = str(int(day))
    return date(int(text[:4]), int(text[4:6]), int(text[6:8]))


def _notify_differences(
    conn: sqlite3.Connection,
    slug: str,
    project_name: str,
    pair_results: list[dict[str, Any]],
    *,
    day: int,
    now: datetime | None,
    notify: Callable[..., Any] | None,
) -> None:
    """把本轮 fail/error 的链路合成**一条**双通道通知（只报忧；手动触发不走这里）。

    发送失败绝不影响跑批结果（结论早已落库）——整个函数吞异常只记日志。
    """
    bad = [item for item in pair_results if item.get("status") in ("fail", "error")]
    if not bad:
        return
    try:
        from . import feishu_card, notify_policy, project_notify
        from .notify import BASE_URL_ENV, FEISHU_RUN_FORMAT_ENV

        # 项目级推送开关（迁移 0048）：关掉「数据对账」即不发飞书与邮件。
        # 对账结论已落库，这里只决定推不推。
        if not notify_policy.scene_enabled(slug, "sync_check", conn=conn):
            _logger.info(
                "数据对账通知按项目配置跳过：项目=%s 异常链路=%d", slug, len(bad),
            )
            return

        base = os.environ.get(BASE_URL_ENV, "").strip()
        link = f"{base.rstrip('/')}/projects/{slug}/sync-check" if base else \
            f"/projects/{slug}/sync-check"
        lines = [f"【数据对账】{project_name}（目标日 {day}）：{len(bad)} 条链路异常"]
        html_items: list[str] = []
        card_items: list[dict] = []
        for item in bad:
            if item.get("status") == "error":
                text = f"无法对账：{item.get('error') or '原因未知'}"
            else:
                text = (
                    f"fail {item.get('table_fail', 0)} 张"
                    f" / warning {item.get('table_warn', 0)} 张"
                    f" / 共 {item.get('table_total', 0)} 表"
                )
            lines.append(f"- 链路「{item['pair']}」：{text}")
            html_items.append(f"<li>链路「{item['pair']}」：{text}</li>")
            card_items.append({
                "kind": "数据对账",
                "name": str(item.get("pair", "")),
                "reason": text,
            })
        lines.append(f"详情：{link}")

        # 卡片只在部署显式开启且有**绝对可点击地址**时发；否则走纯文本。
        card = None
        if base and os.environ.get(FEISHU_RUN_FORMAT_ENV, "").strip() == "card":
            card = feishu_card.todo_card(
                title=f"{project_name} · 数据对账异常",
                subtitle=f"目标日 {day} ｜ {len(bad)} 条链路异常",
                items=card_items,
                button_label="前往数据对账",
                button_url=link,
                footer="此消息由 IIMS 自动发送（只报忧），请勿直接回复。",
            )

        outcome = (notify or project_notify.send_project_notice)(
            slug,
            conn=conn,
            subject=f"【数据对账】{project_name}：{len(bad)} 条链路异常",
            text="\n".join(lines),
            html_body=(
                f"<h3>【数据对账】{project_name}</h3>"
                f"<p>目标日 {day}，{len(bad)} 条链路异常：</p>"
                f"<ul>{''.join(html_items)}</ul>"
                f"<p><a href='{link}'>前往数据对账</a></p>"
                f"<p style='color:#666;font-size:12px;'>此消息由 IIMS 自动发送（只报忧），请勿直接回复。</p>"
            ),
            card=card,
        )
        if not getattr(outcome, "sent", False):
            _logger.warning("数据对账通知未发出：项目=%s", slug)
    except Exception:  # noqa: BLE001 —— 通知失败不重试、不影响跑批
        _logger.exception("数据对账通知发送失败（项目 %s）", slug)


def run_due_sync_checks(
    now: datetime | None = None,
    *,
    conn_factory: Callable[[Any], sqlite3.Connection] = db.connect,
    check: Callable[..., dict[str, Any]] | None = None,
    notify: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """跑一轮"到点的"数据对账（调度器入口；逐项目隔离）。

    候选与到期判断见 :func:`due_sync_checks`；目标日 = 昨天。单项目失败写它自己的
    ``sync_check_last_error``（只记"执行失败"——发现差异不是执行失败），不影响其它
    项目。整轮崩溃不在这里兜——由 scheduler tick 的 try/except 接住并写
    ``system_health['sync_check_error']``。``check`` / ``notify`` / ``now`` /
    ``conn_factory`` 供测试注入。
    """
    scope = internal_scope()
    moment = now or datetime.now()
    day = yesterday_int(moment)
    conn = conn_factory(paths.db_file())
    results: list[dict[str, Any]] = []
    try:
        rows = dao.list_sync_check_projects(scope, conn)
        for slug in due_sync_checks(rows, moment):
            project = projects_dao.get(scope, conn, slug)
            error = ""
            pair_results: list[dict[str, Any]] = []
            try:
                pairs = dao.list_enabled_pairs(scope, conn, slug)
                impl = check or check_pair
                for pair in pairs:
                    summary = impl(
                        scope, conn, slug, pair,
                        day=day, trigger_kind="scheduled", now=moment,
                    )
                    pair_results.append({"pair": pair.name, **summary})
                if any(item["status"] == "error" for item in pair_results):
                    error = "；".join(
                        f"链路「{item['pair']}」无法对账：{item['error'] or '原因未知'}"
                        for item in pair_results if item["status"] == "error"
                    )
            except Exception as exc:  # noqa: BLE001 —— 单项目隔离：一个失败不影响别人
                _logger.exception("项目 %s 的数据对账跑批失败（其它项目继续）", slug)
                error = f"数据对账跑批失败：{exc}"
            try:
                dao.set_project_state(scope, conn, slug, error=error, now=moment)
            except Exception:  # noqa: BLE001 —— 状态写不进只记日志
                _logger.exception("项目 %s 的对账 last-run 写回失败", slug)
            results.append({"slug": slug, "day": day, "pairs": pair_results, "error": error})
            _notify_differences(
                conn, slug, project.name if project else slug, pair_results,
                day=day, now=moment, notify=notify,
            )
    finally:
        conn.close()
    return results
