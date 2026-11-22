# iims_server/api_call_stats.py
"""接口调用分析（迁移 0032）：夜间跑批聚合 Doris 应用日志的 Call API 行 + 看板装配。

## 数据链路与口径（docs/prompts/2026-11-17-api-call-stats-prompt.md，生产已验证）

```
Doris dfrhn_db.log_record（LOGGER_CLASS=cn.marmot.common.log.LogAspect 的 Call API 行）
  → log_query 白名单 api.call_stats / api.failure_stats（CONTENT 正则提取路径/耗时/响应码）
  → merge_stats 纯函数合并（failure 模板行并入同 (source, api) 组）
  → SQLite log_api_daily（dao.replace_day 先删后写幂等）
  → 看板 /projects/{id}/api-stats 只读聚合表（首屏零 Doris 查询）
```

## 数据质量坑（全部写进页面脚注，不许抹平）

- **空路径行占 40%+**：业务侧 LogAspect 未记录路径（`Call API:[]`），集中在
  dfr-product / dfr-starfish / dfr-stats / dfr-base——IIMS 侧无法补救；聚合为
  `api=''` 组照存，不进排名，页面单独呈现。
- **两类失败信号互补**：`err_cnt`（响应码提取到且 ≠ ok）与 `failure_cnt`
  （独立 `Call API failure:` 模板行）——生产实测两者不重合（一个走响应码 0001、
  一个响应非 JSON），都保留、不合并。
- **p95 是近似分位**（percentile_approx），页面展示需 ROUND 并写明口径。

## 凭据与连接边界

实例挑选与口令解密复用 `web/doris_target.py`（fastapi-free，日志页/慢 SQL 页同款，
不新增第二条凭据通道）；跑批目标 = 项目**第一个已启用的 Doris 实例**（与日志页
「留空 = 第一个已启用实例」同口径）。明文口令只活在 core 模型与连接池生命周期内，
不进日志 / 模板 / URL。
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any, Callable

from iims_server.core import config

from . import db, log_query, paths
from .dao import instances as instances_dao
from .dao import log_api_daily as log_api_daily_dao
from .dao import projects as projects_dao
from .dao.scope import Scope, internal_scope
from .web import doris_target

__all__ = [
    "MAX_ROWS",
    "merge_stats",
    "day_summary",
    "rank_rows",
    "day_sources",
    "collect_and_store",
    "run_daily",
]

_logger = logging.getLogger(__name__)

#: 单日聚合的 (source, api) 组数上限。实测一天约几百组，2000 是宽松兜底：
#: 超限意味着截断低频接口——宁可 LIMIT 大也不静默丢行（LIMIT 参数刻意不叫
#: `limit`，`log_query._norm_params` 会把 `limit` 夹到页面用的 DETAIL_LIMIT）。
MAX_ROWS = 2000


def _to_int(value: Any) -> int:
    """Doris 聚合列的防御性取整：Decimal / str / None 都折成 int。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _to_float(value: Any) -> float | None:
    """Doris 聚合列的防御性取浮点：None / 空串 / 非数值 → None（不冒充 0）。"""
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def merge_stats(
    call_rows: Iterable[Mapping[str, Any]],
    failure_rows: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """两条聚合查询的行 → 存储行（纯函数，离线单测钉住）。

    call_rows：`api.call_stats` 的行（api/source/cnt/avg_ms/p95_ms/err_cnt）；
    failure_rows：`api.failure_stats` 的行（api/source/cnt）。failure 组有 Call API
    行就并进去（failure_cnt 列），没有就补一行 `call_cnt=0`、耗时为 None 的行——
    失败次数不并进 err_cnt 也不与之相加，两类信号互补（见模块 docstring）。
    排序：call_cnt 倒序、api/source 升序（确定性，测试可断言）。
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in call_rows:
        source = str(row.get("source") or "")
        api = str(row.get("api") or "")
        merged[(source, api)] = {
            "source": source,
            "api": api,
            "call_cnt": _to_int(row.get("cnt")),
            "avg_ms": _to_float(row.get("avg_ms")),
            "p95_ms": _to_float(row.get("p95_ms")),
            "err_cnt": _to_int(row.get("err_cnt")),
            "failure_cnt": 0,
        }
    for row in failure_rows:
        source = str(row.get("source") or "")
        api = str(row.get("api") or "")
        slot = merged.get((source, api))
        if slot is None:
            merged[(source, api)] = {
                "source": source,
                "api": api,
                "call_cnt": 0,
                "avg_ms": None,
                "p95_ms": None,
                "err_cnt": 0,
                "failure_cnt": _to_int(row.get("cnt")),
            }
        else:
            slot["failure_cnt"] = _to_int(row.get("cnt"))
    return sorted(
        merged.values(), key=lambda r: (-r["call_cnt"], r["api"], r["source"])
    )


def day_summary(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """一天的汇总卡片数字（纯函数）：总量 / 整体平均耗时 / 两类失败 / 接口数 / 空路径量。

    整体平均耗时 = 各组 avg_ms 按调用次数加权（只对拿到耗时的组）——耗时拿不到的
    组不计入分母，绝不冒充 0；没任何耗时数据时整体平均耗时为 None。
    """
    items = list(rows)
    total = sum(_to_int(r.get("call_cnt")) for r in items)
    weight = sum(
        _to_int(r.get("call_cnt")) for r in items if r.get("avg_ms") is not None
    )
    weighted = sum(
        float(r["avg_ms"]) * _to_int(r.get("call_cnt"))
        for r in items
        if r.get("avg_ms") is not None
    )
    return {
        "total_calls": total,
        "avg_ms": round(weighted / weight, 1) if weight else None,
        "err_cnt": sum(_to_int(r.get("err_cnt")) for r in items),
        "failure_cnt": sum(_to_int(r.get("failure_cnt")) for r in items),
        "api_count": len({str(r.get("api")) for r in items if r.get("api")}),
        "unpathed_calls": sum(
            _to_int(r.get("call_cnt")) for r in items if not r.get("api")
        ),
    }


def rank_rows(
    rows: Iterable[Mapping[str, Any]], *, source: str = "", sort: str = "p95", top: int = 20
) -> list[dict[str, Any]]:
    """排名视图（纯函数）：只排**有路径**接口；`source` 空 = 全部服务；
    `sort` ∈ {p95, avg_ms, cnt}（坏值回落 p95，默认档）；`top` 切片。
    耗时拿不到的组排最后（None 不冒充 0）。"""
    if sort not in ("p95", "avg_ms", "cnt"):
        sort = "p95"
    picked = [
        dict(r)
        for r in rows
        if r.get("api") and (not source or str(r.get("source")) == source)
    ]
    if sort in ("avg_ms", "p95"):
        field = "p95_ms" if sort == "p95" else "avg_ms"
        picked.sort(
            key=lambda r: (
                r.get(field) is None,
                -(float(r[field]) if r.get(field) is not None else 0.0),
                -_to_int(r.get("call_cnt")),
            )
        )
    else:
        picked.sort(
            key=lambda r: (-_to_int(r.get("call_cnt")), str(r.get("api")), str(r.get("source")))
        )
    return picked[: max(1, int(top))]


def day_sources(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    """当天出现过的服务清单（升序，服务下拉用）。"""
    return sorted({str(r.get("source")) for r in rows if r.get("source")})


def collect_and_store(
    scope: Scope,
    conn: sqlite3.Connection,
    project_slug: str,
    *,
    gen_day: int,
    now: datetime | None = None,
    max_rows: int = MAX_ROWS,
    fetch_impl: Callable[..., log_query.QueryOutcome] | None = None,
) -> tuple[int, str]:
    """聚合一天并入库，返回 ``(写入行数, 失败原因)``——原因空串 = 成功。

    状态列（`api_daily_last_run_at` / `api_daily_last_error`）在**尝试后总是写回**
    （成功清空 error）：调度器与手动补算共用这一条路径，页面由此看到最近一次尝试。
    `fetch_impl` 供测试注入（默认 `log_query.fetch`，白名单只读）。
    """
    fetch_one = fetch_impl or log_query.fetch
    instances = doris_target.doris_instances(scope, conn, project_slug)
    if not instances:
        reason = "项目还没有已启用的 Doris 实例，无法聚合接口调用数据"
        projects_dao.set_api_daily_state(scope, conn, project_slug, error=reason, now=now)
        return 0, reason
    # 与日志页「留空 = 第一个已启用实例」同口径；v1 每项目只跑批这一台。
    inst = instances[0]
    core, reason = doris_target.core_instance(inst, project_slug)
    if core is None:
        projects_dao.set_api_daily_state(scope, conn, project_slug, error=reason, now=now)
        return 0, reason
    try:
        pool = log_query.pool_for(core)
    except Exception as exc:  # noqa: BLE001 —— 建池失败折成 reason（与日志页同款）
        _logger.warning("接口调用跑批：创建连接池失败（项目 %s）：%s", project_slug, exc)
        reason = "数据源连接池初始化失败，请稍后重试"
        projects_dao.set_api_daily_state(scope, conn, project_slug, error=reason, now=now)
        return 0, reason

    params = {
        "gen_day": int(gen_day),
        "tenant_id": config.DB_LOG_ERROR_TENANT_ID,
        "max_rows": int(max_rows),
    }
    calls = fetch_one("api.call_stats", pool=pool, params=params)
    failures = fetch_one("api.failure_stats", pool=pool, params=params)
    if not calls.ok or not failures.ok:
        # 两条聚合要**一起成**：只写一半会让 err/failure 口径当天不齐。
        reason = calls.reason or failures.reason or "Doris 查询失败"
        projects_dao.set_api_daily_state(scope, conn, project_slug, error=reason, now=now)
        return 0, reason
    rows = merge_stats(calls.rows, failures.rows)
    written = log_api_daily_dao.replace_day(
        scope, conn, project_slug, gen_day, instance_id=str(inst.id), rows=rows, now=now
    )
    projects_dao.set_api_daily_state(scope, conn, project_slug, error="", now=now)
    _logger.info(
        "接口调用跑批完成：项目 %s gen_day=%s 行数=%d（实例 %s）",
        project_slug, gen_day, written, inst.id,
    )
    return written, ""


def run_daily(
    now: datetime | None = None,
    *,
    conn_factory: Callable[[Any], sqlite3.Connection] = db.connect,
    collect: Callable[..., tuple[int, str]] | None = None,
) -> list[dict[str, Any]]:
    """对全部候选项目跑一轮「聚合上一天」（调度器入口；逐项目隔离）。

    候选 = 启用 ∧ 有已启用 Doris 实例（:func:`projects_dao.list_api_daily_candidates`）；
    单项目失败写它自己的 `api_daily_last_error`，不影响其它项目。`now` / `collect`
    供测试注入。整轮崩溃不在这里兜——由 scheduler tick 的 try/except 接住并写
    `system_health['api_daily_error']`。
    """
    scope = internal_scope()
    moment = now or datetime.now()
    gen_day = int((moment.date() - timedelta(days=1)).strftime("%Y%m%d"))
    conn = conn_factory(paths.db_file())
    results: list[dict[str, Any]] = []
    try:
        for slug in projects_dao.list_api_daily_candidates(scope, conn):
            error = ""
            written = 0
            try:
                impl = collect or collect_and_store
                written, error = impl(scope, conn, slug, gen_day=gen_day)
            except Exception as exc:  # noqa: BLE001 —— 单项目隔离：一个失败不影响别人
                # 走到这里说明 collect_and_store 自己都没写完状态列（它处理过的失败
                # 都以 reason 返回）——这里补写一次，口径同 _send_one_weekly 的兜底。
                _logger.exception("项目 %s 的接口调用跑批失败（其它项目继续）", slug)
                error = f"接口调用跑批失败：{exc}"
                try:
                    projects_dao.set_api_daily_state(scope, conn, slug, error=error, now=moment)
                except Exception:  # noqa: BLE001 —— 状态写不进只记日志
                    _logger.exception("项目 %s 的接口跑批 last-run 写回失败", slug)
            results.append({"slug": slug, "gen_day": gen_day, "rows": written, "error": error})
    finally:
        conn.close()
    return results
