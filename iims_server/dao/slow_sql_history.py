# iims_server/dao/slow_sql_history.py
"""`slow_sql_history` 表 DAO（S+）：慢 SQL 历史归档与查询。

职责：
- `archive_entries()`：将指定轮次的慢 SQL 明细写入 `slow_sql_history`
- `list_by_project()`：项目级汇总（合并近期 + 远期）
- `list_by_instance()`：单实例历史明细（分页）

近期/远期合并策略：
- 近期（30 天内）：从 `item_result.detail_json` 实时提取
- 远期（30 天前）：从 `slow_sql_history` 表查询
- 两者合并去重（按 `run_id + sql_digest`），按 `max_ms` 降序

scope 约定与其它 DAO 同款（防线 1）：按项目取数的查询函数 `scope` 第一位、无默认值，
漏传即 ``TypeError``（`tests/test_server_memberships.py` 自动扫描本模块）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..core.config import DB_SLOW_SQL_EXCLUDE_TEMPLATES
from .scope import Scope

__all__ = [
    "archive_entries",
    "list_by_project",
    "list_by_instance",
    "trend_for_digest",
]


#: 排除模板的快速判别集合（大写归一；digest 模板本就无参数、归一为大写）。
#: 展示侧过滤与采集侧（``db_checkers._SLOW_SQL_EXCLUDE_CLAUSE``）同一份清单
#: （``config.DB_SLOW_SQL_EXCLUDE_TEMPLATES``），确保新轮次与 30 天历史口径一致：
#: 只改采集不改展示，存量归档里的 COMMIT / START TRANSACTION 还会在页面上
#: 霸榜最多 30 天（归档保留期）。模板文本两侧都按**全等**比较，不做前缀 /
#: LIKE 匹配，避免误伤带同名前缀的业务语句。
_EXCLUDE_TEMPLATES = frozenset(t.strip().upper() for t in DB_SLOW_SQL_EXCLUDE_TEMPLATES)


def _is_excluded_template(sql: Any) -> bool:
    """该慢 SQL 模板是否在采集排除清单里（事务控制语句，非业务查询）。"""
    return str(sql or "").strip().upper() in _EXCLUDE_TEMPLATES


def archive_entries(
    run_id: int,
    project_slug: str,
    conn: sqlite3.Connection,
) -> None:
    """将指定轮次的慢 SQL 明细写入 `slow_sql_history`。

    从 `item_result` 的 `kind='db'` 行中提取 `detail_json['slow_queries']`，
    逐条写入 `slow_sql_history`。不修改 `item_result`。

    Args:
        run_id: 轮次 ID。
        project_slug: 项目 slug。
        conn: SQLite 连接（已设置 `row_factory = sqlite3.Row`）。
    """
    from ..dao import item_results as results_dao

    # `collected_at` 是 NOT NULL，且"远期/近期"分界就靠它 —— 必须拿到一个真时刻。
    # 优先级：finished_at（本轮真实结束）→ started_at（至少是本轮开始时）→ now（兜底）。
    # 单取 finished_at 会在"成功但没写结束时刻"的轮次上撞 NOT NULL，异常又被归档线程
    # 静默吞掉 ⇒ 表现为"归档永远是空的"，很难查（`executor._run_finished_at` 已修根因，
    # 这里是纵深防御）。
    run_row = conn.execute(
        "SELECT finished_at, started_at FROM inspection_run WHERE id = ?", (run_id,)
    ).fetchone()
    collected_at = None
    if run_row is not None:
        collected_at = run_row["finished_at"] or run_row["started_at"]
    if not collected_at:
        collected_at = datetime.now().isoformat(timespec="seconds")

    rows = results_dao.list_for_run(run_id, conn=conn)
    for row in rows:
        if row["kind"] != "db":
            continue
        detail = json.loads(row["detail_json"] or "{}")
        instance = detail.get("instance") or {}
        instance_id = instance.get("id")
        if not instance_id:
            continue
        for entry in (detail.get("slow_queries") or []):
            sql_template_raw = entry.get("sql_template", "")
            # 排除清单内的模板（COMMIT / BEGIN 等事务控制语句）不落历史表：
            # 采集侧已不采它们，归档同样过滤；万一老版本采集轮次的 detail_json
            # 里还带着（升级窗口期），也不会把噪声写进 30 天保留的归档。
            if _is_excluded_template(sql_template_raw):
                continue
            # sql_digest: 完整归一化 SQL（不做截断）
            sql_digest = sql_template_raw
            # sql_template: ≤200 字符截断版（用于列表展示）
            sql_template = (
                sql_template_raw[:199] + "\u2026"
                if len(sql_template_raw) > 200
                else sql_template_raw
            )
            conn.execute(
                "INSERT INTO slow_sql_history("
                "run_id, project_id, instance_id, "
                "sql_digest, sql_template, schema_name, "
                "count, avg_ms, max_ms, rows_examined, rows_sent, "
                "first_seen, last_seen, collected_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    project_slug,
                    instance_id,
                    sql_digest,
                    sql_template,
                    entry.get("schema", ""),
                    entry.get("count", 0),
                    entry.get("avg_ms", 0.0),
                    entry.get("max_ms", 0.0),
                    entry.get("rows_examined", 0),
                    entry.get("rows_sent", 0),
                    entry.get("first_seen"),
                    entry.get("last_seen"),
                    collected_at,
                ),
            )


def list_by_project(
    scope: Scope,
    project_id: str,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """项目级汇总：所有实例的慢 SQL 按最慢耗时排序。

    合并近期（`item_result.detail_json`）和远期（`slow_sql_history`）数据，
    按 `run_id + sql_digest` 去重，取最大 `max_ms` 作为排序依据。

    Args:
        scope: 项目作用域（本模块纳入防线 1 扫描）。
        project_id: 项目 ID（slug）。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    scope.require(project_id)
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 近期：从 item_result.detail_json 提取
        recent = _recent_entries(project_id, cutoff, conn)

        # 远期：从 slow_sql_history 表查询
        archived = _archived_entries(project_id, cutoff, conn)

        # 合并去重（按 run_id + instance_id + sql_digest），再按 sql_digest 折叠成
        # 汇总行（同一条 SQL 跨轮次只出一行，计数字段走"窗口内增量"口径）
        merged = _aggregate_by_digest(_merge_and_sort(recent, archived), conn)
        total = len(merged)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": merged[start:end],
        }
    finally:
        if close:
            conn.close()


def list_by_instance(
    scope: Scope,
    project_id: str,
    instance_id: str,
    since: str | None = None,
    page: int = 1,
    page_size: int = 50,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """单实例历史明细：该实例历次巡检的慢 SQL 记录（分页）。

    优先从 ``slow_sql_history`` 表查询；如果历史表为空（刚上线、归档未完成），
    回退到从 ``item_result.detail_json`` 实时提取。

    Args:
        scope: 项目作用域（本模块纳入防线 1 扫描）。
        project_id: 项目 ID（slug）。
        instance_id: 数据库巡检 ID（uuid 字符串）。
        since: ISO 时间戳，只返回此时间之后的数据；默认最近 30 天。
        page: 页码（从 1 开始）。
        page_size: 每页条数。
        conn: SQLite 连接；None 时新建。

    Returns:
        ``{"total", "page", "page_size", "items"}``。
    """
    scope.require(project_id)
    close = conn is None
    if close:
        import iims_server.db as db_mod

        conn = db_mod.connect()
    try:
        cutoff = (since or (datetime.now() - timedelta(days=30)).isoformat())

        # 优先查历史表
        archived = _archived_entries_for_instance(
            project_id, instance_id, cutoff, conn
        )

        # 同 digest 跨轮次折叠成一行（"累计执行 / 扫描行数"才有意义），
        # 然后按 max_ms 降序排。
        if archived:
            items = sorted(
                archived, key=lambda e: float(e.get("max_ms") or 0), reverse=True
            )
        else:
            # 历史表为空（刚上线），回退到 item_result
            recent = _recent_entries(
                project_id, cutoff, conn, instance_id=instance_id
            )
            items = sorted(
                recent, key=lambda e: float(e.get("max_ms") or 0), reverse=True
            )

        items = _aggregate_by_digest(items, conn)

        total = len(items)
        start = (page - 1) * page_size
        end = start + page_size
        return {
            "total": total,
            "page": page,
            "page_size": page_size,
            "items": items[start:end],
        }
    finally:
        if close:
            conn.close()


# ---------- 内部辅助函数 ----------


def _recent_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection,
    *, instance_id: str | None = None,
) -> list[dict[str, Any]]:
    """从 ``item_result.detail_json`` 提取近期慢 SQL（30 天内）。

    可选 ``instance_id`` 过滤：只保留该实例的条目。

    时间列用 ``COALESCE(finished_at, started_at)`` 而不是裸 ``finished_at``：
    NULL 参与比较恒为假，会让"成功但没写结束时刻"的历史轮次**整轮消失**；
    这个兜底与 ``archive_entries`` 的 ``collected_at`` 口径一致。
    """
    from ..dao import item_results as results_dao

    runs = conn.execute(
        "SELECT id, COALESCE(finished_at, started_at) AS finished_at FROM inspection_run "
        "WHERE project_slug = ? AND COALESCE(finished_at, started_at) >= ? "
        "ORDER BY 2 DESC",
        (project_id, cutoff),
    ).fetchall()

    entries: list[dict[str, Any]] = []
    for run_row in runs:
        run_id = run_row["id"]
        collected_at = run_row["finished_at"]
        rows = results_dao.list_for_run(run_id, conn=conn)
        for row in rows:
            if row["kind"] != "db":
                continue
            detail = json.loads(row["detail_json"] or "{}")
            inst = detail.get("instance") or {}
            if instance_id and inst.get("id") != instance_id:
                continue
            for entry in (detail.get("slow_queries") or []):
                # 排除清单内的模板（COMMIT / BEGIN 等事务控制语句）不进历史表：
                # 采集侧已不采它们，这里同步过滤让口径一致；老轮次归档的存量
                # 也一并滤掉，避免它们在页面上继续霸榜到 30 天保留期结束。
                if _is_excluded_template(entry.get("sql_template")):
                    continue
                entries.append({
                    "run_id": run_id,
                    "instance_id": inst.get("id"),
                    "instance_name": (inst.get("name") or ""),
                    "sql_digest": entry.get("sql_template", ""),
                    "sql_template": (
                        entry.get("sql_template", "")[:199] + "\u2026"
                        if len(entry.get("sql_template", "")) > 200
                        else entry.get("sql_template", "")
                    ),
                    "schema_name": entry.get("schema", ""),
                    "count": entry.get("count", 0),
                    "avg_ms": entry.get("avg_ms", 0.0),
                    "max_ms": entry.get("max_ms", 0.0),
                    "rows_examined": entry.get("rows_examined", 0),
                    "rows_sent": entry.get("rows_sent", 0),
                    "first_seen": entry.get("first_seen"),
                    "last_seen": entry.get("last_seen"),
                    "collected_at": collected_at,
                    # 归因证据（2026-11-19）：从 detail_json 透传；老轮次无这些键 → None（不可得）
                    "no_index_used": entry.get("no_index_used"),
                    "no_good_index_used": entry.get("no_good_index_used"),
                    "select_scan": entry.get("select_scan"),
                    "sort_rows": entry.get("sort_rows"),
                    "tmp_disk_tables": entry.get("tmp_disk_tables"),
                })
    return entries


def _archived_entries(
    project_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询远期数据，补 ``instance_name``。

    排除清单内的模板（事务控制语句）在 SQL 里用 ``UPPER(sql_digest) NOT IN``
    滤掉——老数据在 ``DB_SLOW_SQL_EXCLUDE_TEMPLATES`` 出现前就已归档，存量行
    不会自愈，必须查询侧过滤。
    """
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND collected_at >= ? "
        f"AND UPPER(sql_digest) NOT IN ({_exclude_placeholders()}) "
        "ORDER BY collected_at DESC",
        (project_id, cutoff, *_EXCLUDE_TEMPLATES),
    ).fetchall()
    entries = [dict(r) for r in rows]
    # 历史表没有存 instance_name，按 instance_id 一次性回填（一次查询，O(实例数)）
    _backfill_instance_name(entries, conn)
    return entries


def _exclude_placeholders() -> str:
    """排除清单的 SQL 占位符串（``?,?,?,?``）；清单为空时调用方不该走到这里。"""
    return ",".join("?" for _ in _EXCLUDE_TEMPLATES)


def _archived_entries_for_instance(
    project_id: str, instance_id: str, cutoff: str, conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """从 `slow_sql_history` 表查询指定实例的远期数据（排除清单同样生效）。"""
    rows = conn.execute(
        "SELECT * FROM slow_sql_history "
        "WHERE project_id = ? AND instance_id = ? AND collected_at >= ? "
        f"AND UPPER(sql_digest) NOT IN ({_exclude_placeholders()}) "
        "ORDER BY collected_at DESC",
        (project_id, instance_id, cutoff, *_EXCLUDE_TEMPLATES),
    ).fetchall()
    return [dict(r) for r in rows]


def _merge_and_sort(
    recent: list[dict[str, Any]], archived: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """合并近期和远期数据去重，按 `max_ms` 降序。

    去重键是 ``(run_id, instance_id, sql_digest)``：**必须带 instance_id**——
    同一轮里两个实例完全可能采到同一条 SQL 模板，只用 ``(run_id, sql_digest)``
    会把其中一个实例的记录整条丢掉。
    """
    seen: dict[tuple[int | None, Any, str], dict[str, Any]] = {}
    for entry in archived + recent:
        key = (
            entry.get("run_id"),
            entry.get("instance_id"),
            entry.get("sql_digest"),
        )
        if key not in seen or float(entry.get("max_ms") or 0) > float(
            seen[key].get("max_ms") or 0
        ):
            seen[key] = entry
    return sorted(
        seen.values(),
        key=lambda e: float(e.get("max_ms") or 0),
        reverse=True,
    )


def _backfill_instance_name(
    entries: list[dict[str, Any]], conn: sqlite3.Connection
) -> None:
    """按 ``instance_id`` 一次性回填 ``instance_name``（历史表本身不存）。"""
    ids = {e.get("instance_id") for e in entries if e.get("instance_id")}
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, name FROM db_instance WHERE id IN ({placeholders})",
        list(ids),
    ).fetchall()
    name_by_id = {r["id"]: r["name"] for r in rows}
    for e in entries:
        iid = e.get("instance_id")
        if iid and not e.get("instance_name"):
            e["instance_name"] = name_by_id.get(iid, "")


# ---------- 窗口口径（跨轮次不能直接相加） ----------

#: 「累计快照」型数据库：``performance_schema`` 的 ``COUNT_STAR`` /
#: ``SUM_ROWS_EXAMINED`` / ``SUM_ROWS_SENT`` 都是**实例启动以来**的累计值，
#: 跨轮直接相加会重复计数（AGENTS.md §4.6）。
#: 其余（Doris ``audit_log``）每次采集本身就给出**近 N 天窗口**的值，同样不能相加——
#: 但要用**另一套**处理（取最近一次，而不是算差）。
_CUMULATIVE_KINDS = frozenset({"mysql"})

#: 参与"窗口口径"的三个字段：三者同源（要么全是累计型，要么全是窗口型），
#: 必须一起处理——只改一个会让同一行里出现两种口径。
_WINDOW_VALUE_FIELDS = ("count", "rows_examined", "rows_sent")


def _is_cumulative(kind: Any) -> bool:
    """该数据库的慢 SQL 计数是不是"实例启动以来"的累计快照。"""
    return (kind or "").strip().lower() in _CUMULATIVE_KINDS


def _as_int(value: Any) -> int:
    """收敛成 int；拿不到 / 非数 → 0（0 是"不可得"的哨兵，见 ``slow_sql_format``）。"""
    if isinstance(value, bool):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _instance_kinds(
    entries: list[dict[str, Any]], conn: sqlite3.Connection
) -> dict[Any, str]:
    """``instance_id → kind``（``slow_sql_history`` 不存 kind，按 id 一次性回填）。"""
    ids = {e.get("instance_id") for e in entries if e.get("instance_id")}
    if not ids:
        return {}
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT id, kind FROM db_instance WHERE id IN ({placeholders})",
        list(ids),
    ).fetchall()
    return {r["id"]: (r["kind"] or "") for r in rows}


def _series_increments(
    series: list[dict[str, Any]], field: str, *, cumulative: bool
) -> list[int]:
    """按 ``collected_at`` 升序的观测序列里，**每次观测贡献的增量**。

    - 累计型：与上一次观测的正差；计数**回落**说明实例重启过，把回落后的值整体
      算作增量（重启前那部分已经无从得知）。
    - 窗口型：每次观测本身就是一个独立窗口，没有"增量"概念 → 等权（全 1，
      只为让加权平均退化成算术平均）。
    """
    values = [_as_int(e.get(field)) for e in series]
    if not cumulative:
        return [1] * len(values)
    out: list[int] = []
    prev: int | None = None
    for cur in values:
        if prev is None:
            out.append(0)  # 首个观测是本窗口的基线，本身不代表增量
        else:
            out.append(cur - prev if cur >= prev else cur)
        prev = cur
    return out


def _series_window_value(
    series: list[dict[str, Any]], field: str, *, cumulative: bool
) -> int:
    """**一个实例**在该窗口内的字段取值。

    - 累计型：各次增量之和。只有 1 次观测 → **算不出增量**（缺基线）→ 0，
      按 AGENTS.md §4.3「拿不到不要用 0 冒充」的既有约定展示为「-」。
    - 窗口型：取**最近一次**观测的值（那次采集给的就是近 N 天窗口）。
    """
    if not series:
        return 0
    if not cumulative:
        return _as_int(series[-1].get(field))
    return sum(_series_increments(series, field, cumulative=True))


def _aggregate_by_digest(
    entries: list[dict[str, Any]], conn: sqlite3.Connection
) -> list[dict[str, Any]]:
    """按 ``sql_digest`` 折叠成汇总行，计数字段一律走**窗口口径**。

    各列取法（必须与表头语义一致）：

    - ``max_ms``：**MAX**（窗口内最慢一次，也是排序依据）。
    - ``window_count`` / ``window_rows_examined`` / ``window_rows_sent``：
      **窗口内增量**，分两层算：
        1. **实例内部**按 ``collected_at`` 升序算（见 ``_series_window_value``）；
        2. 再把各实例的窗口值**相加**——每个都是真实增量/真实窗口值，相加有意义。
      不同实例的数据库类型可能不同，所以增量规则**按实例**取（见 ``_is_cumulative``）。
    - ``avg_ms``：按**各次观测贡献的增量**加权，而不是按累计次数——用累计次数加权
      会让越靠后的观测权重越大（它的累计值天然更大），等于把早期观测挤没。
      所有增量都不可得（都只有 1 次观测）时退回**最慢那条**的均值。
    - **身份字段**（``instance_id`` / ``instance_name`` / ``sql_template`` /
      ``schema_name`` / ``first_seen`` / ``last_seen`` / ``collected_at`` / ``run_id``）
      整组取**最慢那条**。

    身份字段"整组一起换"是刻意的：早先只换 ``max_ms``/``instance_id``/``instance_name``，
    于是"后来者更慢"时会产出**混血行**（实例来自 A，``first_seen/last_seen`` 却来自 B）——
    页面上看起来像"这台机器的这条 SQL 首次出现在另一个时间"，属于会误导排查的错误事实。

    ⚠️ 本函数**不依赖入参已排序**：早先靠两个调用方"先按 max_ms 以降序排"才让
    ``instance_name`` 恰好等于最慢那条，是隐式耦合。
    """
    #: 跟随"最慢那条"整体替换的字段（窗口字段绝不能进这个集合）
    _IDENTITY_KEYS = (
        "max_ms",
        "sql_template",
        "schema_name",
        "first_seen",
        "last_seen",
        "collected_at",
        "run_id",
        "instance_id",
        "instance_name",
    )

    kinds = _instance_kinds(entries, conn)

    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        digest = entry.get("sql_digest") or ""
        if not digest:
            continue
        grouped.setdefault(digest, []).append(entry)

    out: list[dict[str, Any]] = []
    for group in grouped.values():
        slowest = max(group, key=lambda e: float(e.get("max_ms") or 0))
        row: dict[str, Any] = {**slowest}

        # 按实例切段：每段是一条独立的时间序列，增量只在段内算
        by_instance: dict[Any, list[dict[str, Any]]] = {}
        for entry in group:
            by_instance.setdefault(entry.get("instance_id"), []).append(entry)

        totals = {field: 0 for field in _WINDOW_VALUE_FIELDS}
        weighted_sum = 0.0
        weight_total = 0.0
        for instance_id, bucket in by_instance.items():
            series = sorted(bucket, key=lambda e: (e.get("collected_at") or ""))
            cumulative = _is_cumulative(kinds.get(instance_id))
            for field in _WINDOW_VALUE_FIELDS:
                totals[field] += _series_window_value(
                    series, field, cumulative=cumulative
                )
            for entry, weight in zip(
                series, _series_increments(series, "count", cumulative=cumulative)
            ):
                if weight <= 0:
                    continue
                weighted_sum += float(entry.get("avg_ms") or 0.0) * weight
                weight_total += weight

        for field in _WINDOW_VALUE_FIELDS:
            row[f"window_{field}"] = totals[field]
        row["avg_ms"] = (
            weighted_sum / weight_total
            if weight_total > 0
            else float(slowest.get("avg_ms") or 0.0)
        )
        row.update({key: slowest.get(key) for key in _IDENTITY_KEYS})
        out.append(row)

    return sorted(
        out,
        key=lambda e: float(e.get("max_ms") or 0),
        reverse=True,
    )


def trend_for_digest(
    scope: Scope,
    sql_digest: str,
    project_id: str,
    instance_id: str,
    *,
    exclude_run_id: int | None = None,
    days: int = 30,
    min_age_seconds: int = 0,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    """指定 digest 在指定实例上的**上一轮** ``max_ms`` 与 ``count``。

    取窗口内**最近一次不等于 ``exclude_run_id``** 的那条记录（``collected_at`` 倒序）。
    查不到 → ``None``（调用方降级为「首次出现」，绝不报错）。
    ``prev_count`` 供跨轮次数突增判定（``core/slow_sql_view``，AGENTS §4.4 挂号）。

    排除"本轮自己"有**两条**互不替代的通道，选哪条取决于调用方知不知道本轮是谁：

    - ``exclude_run_id``（**精确**）：报告路径（``executor.collect_trend_for_report``）
      手里就有本轮 ``run_id``，直接排掉那一轮即可，**不该**再用时间猜。
    - ``min_age_seconds``（**启发式，默认 0 = 关闭**）：详情/汇总页是**无状态 GET**，
      不知道"当前轮"是哪个 ``run_id``；刚跑完一轮就刷新页面时，会把"本轮自己"当成
      "上轮"（永远持平、「首次出现」失效）。此时只能按时间躲——调用方传正数启用。

    ⚠️ 默认值是 ``0``（**不排除**）而不是那个 1 小时经验值：``min_age_seconds`` 是
    "无状态页面"的补偿手段，把它设成全局默认会让**精确知道本轮**的报告路径也一起被
    误伤——1 小时内跑过两轮（手动补跑 / 手动+定时）时，上一轮明明存在却被时间窗排除，
    报告趋势退化成「首次出现」。经验值属于调用方（见 ``routes_slow_sql``）。

    Args:
        scope: 项目作用域（本模块纳入防线 1 扫描）。
        sql_digest: 已归一的 SQL 模板（= ``slow_sql_history.sql_digest``）。
        project_id: 项目 slug。
        instance_id: 实例 uuid 字符串。
        exclude_run_id: 要排除的轮次（就是"本轮"），避免自己跟自己比。
        days: 回看天数（默认 30）。
        min_age_seconds: ``collected_at`` 必须**早于** ``now - min_age_seconds``；
            ``0``（默认）表示不设下界。仅当调用方**不知道本轮 run_id** 时才该传正数。
        conn: SQLite 连接。
    """
    scope.require(project_id)
    now = datetime.now()
    cutoff = (now - timedelta(days=days)).isoformat()
    params: list[Any] = [project_id, instance_id, sql_digest, cutoff]
    sql = (
        'SELECT max_ms, "count" AS prev_cnt, collected_at FROM slow_sql_history '
        "WHERE project_id = ? AND instance_id = ? AND sql_digest = ? "
        "AND collected_at >= ?"
    )
    if min_age_seconds > 0:
        # 上界 = now - min_age_seconds：只认"够旧"的记录
        sql += " AND collected_at < ?"
        params.append((now - timedelta(seconds=min_age_seconds)).isoformat())
    if exclude_run_id is not None:
        sql += " AND run_id != ?"
        params.append(exclude_run_id)
    sql += " ORDER BY collected_at DESC LIMIT 1"

    try:
        row = conn.execute(sql, tuple(params)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "prev_max_ms": float(row["max_ms"] or 0.0),
        "prev_count": int(row["prev_cnt"] or 0),
        "prev_collected_at": row["collected_at"],
    }
