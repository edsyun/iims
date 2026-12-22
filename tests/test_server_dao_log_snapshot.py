# tests/test_server_dao_log_snapshot.py
"""`log_error_snapshot` DAO 的离线单测：幂等 upsert / NULL 三态 / 每实例最新轮 / 按天聚合。

全部离线（`server_conn` 夹具已把数据目录重定向并迁移到版本 26），不连任何真实目标。
快照采集（Doris 侧）的用例在 `tests/test_db_checkers.py`；首屏快照通道的路由用例在
`tests/test_server_routes_logs.py`——本模块只管"落库之后读得对"。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from iims_server import db
from iims_server.dao import log_snapshot
from iims_server.dao.scope import all_scope, for_projects


# ---------------------------------------------------------------- 造数


def _seed_run(conn, slug: str, run_id: int = 7, day: str = "2026-11-13"):
    conn.execute(
        "INSERT INTO user(username, password_json, created_at)"
        " VALUES ('admin', '{}', '2026-11-13T00:00:00')"
    )
    conn.execute(
        "INSERT INTO inspection_run(id, project_slug, kind, triggered_by,"
        " started_at, finished_at, status)"
        f" VALUES ({run_id}, ?, 'db', 'admin',"
        f" '{day}T10:00:00', '{day}T10:01:00', 'ok')",
        (slug,),
    )


def _seed_run2(conn, slug: str, run_id: int, day: str = "2026-11-13"):
    conn.execute(
        "INSERT INTO inspection_run(id, project_slug, kind, triggered_by,"
        " started_at, finished_at, status)"
        f" VALUES ({run_id}, ?, 'db', 'admin',"
        f" '{day}T20:00:00', '{day}T20:01:00', 'ok')",
        (slug,),
    )


def _seed_item(conn, run_id: int, ordinal: int, instance_id: str, entries: list[dict]):
    detail = json.dumps(
        {"instance": {"id": instance_id, "kind": "doris"}, "log_errors": entries},
        ensure_ascii=False,
    )
    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
        " elapsed_ms, detail_json) VALUES (?, 'db', ?, 'prod-doris', 'prod', 'ok', 100, ?)",
        (run_id, ordinal, detail),
    )


def _entry(
    *,
    gen_day: str = "20261113",
    total: int | None = 827876,
    error: int | None = 784,
    warn: int | None = 43,
    rate: float | None = 0.0947,
    apps: int | None = 46,
    reasons: list[dict] | None = None,
) -> dict:
    return {
        "gen_day": gen_day,
        "tenant_id": 1,
        "total_count": total,
        "error_count": error,
        "warn_count": warn,
        "error_rate": rate,
        "affected_apps": apps,
        "reasons": reasons
        if reasons is not None
        else [{"reason": "Call API failure: <UUID> timeout", "count": 300}],
    }


# ---------- 迁移 ----------


def test_migration_27_is_idempotent(server_conn):
    """迁移幂等：对已迁移到最新版的库再跑一遍 `migrate()` 不报错、版本不变。

    版本比对接 `migrations.SCHEMA_VERSION`（钉死字面量会在下一个迁移合入时无意义地红——
    本条钉的是"幂等"不是"停在 27"；27 的来历：合入 develop 时从 26 重编号，
    26 已被 weekly_report_email 占用）。
    """
    from iims_server.migrations import SCHEMA_VERSION

    assert db.migrate(server_conn) == SCHEMA_VERSION
    names = {
        row["name"]
        for row in server_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    assert "log_error_snapshot" in names


# ---------- 归档 ----------


def test_archive_is_upsert_idempotent(server_conn, server_project):
    """同一 (run_id, instance_uuid, gen_day) 重复归档不产生重复行（ON CONFLICT DO UPDATE）。"""
    _seed_run(server_conn, server_project.slug)
    _seed_item(server_conn, 7, 1, "inst-1", [_entry()])
    assert log_snapshot.archive_log_errors(7, server_project.slug, server_conn) == 1
    assert log_snapshot.archive_log_errors(7, server_project.slug, server_conn) == 1
    count = server_conn.execute(
        "SELECT COUNT(*) AS c FROM log_error_snapshot"
    ).fetchone()["c"]
    assert count == 1


def test_archive_second_write_wins(server_conn, server_project):
    """重复归档时后写的值覆盖先写的（UPDATE 而不是 INSERT 被静默丢掉）。"""
    _seed_run(server_conn, server_project.slug)
    _seed_item(server_conn, 7, 1, "inst-1", [_entry(error=784)])
    log_snapshot.archive_log_errors(7, server_project.slug, server_conn)
    _seed_item(server_conn, 7, 1, "inst-1", [_entry(error=999)])
    log_snapshot.archive_log_errors(7, server_project.slug, server_conn)
    row = server_conn.execute(
        "SELECT error_count FROM log_error_snapshot LIMIT 1"
    ).fetchone()
    assert row["error_count"] == 999


def test_archive_skips_non_db_rows_and_missing_instance(server_conn, server_project):
    """kind != 'db' 的行与没有 instance.id 的行都跳过（不抛、不写半行）。"""
    _seed_run(server_conn, server_project.slug)
    server_conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
        " elapsed_ms, detail_json) VALUES (7, 'http', 2, '门户', '', 'ok', 50, '{}')"
    )
    server_conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
        " elapsed_ms, detail_json) VALUES (7, 'db', 3, '无id', 'prod', 'ok', 50, '{}')"
    )
    assert log_snapshot.archive_log_errors(7, server_project.slug, server_conn) == 0


# ---------- NULL 三态 ----------


def test_none_counts_survive_the_roundtrip(server_conn, server_project):
    """NULL = 不可得：读取层原样返回 None，不许 `or 0` 兜底（AGENTS §4.3）。"""
    _seed_run(server_conn, server_project.slug)
    _seed_item(server_conn, 7, 1, "inst-2", [_entry(total=None, error=None, warn=None,
                                                  rate=None, apps=None, reasons=[])])
    log_snapshot.archive_log_errors(7, server_project.slug, server_conn)
    rows = log_snapshot.latest_for_day(
        all_scope(), server_project.slug, "20261113", conn=server_conn
    )
    assert len(rows) == 1
    row = rows[0]
    assert row["total_count"] is None
    assert row["error_count"] is None
    assert row["error_rate"] is None
    assert row["reasons"] == []


def test_zero_is_a_real_zero(server_conn, server_project):
    """0 = 确实是 0：与 None 可区分。"""
    _seed_run(server_conn, server_project.slug)
    _seed_item(server_conn, 7, 1, "inst-3", [_entry(total=0, error=0, warn=0, rate=None, apps=0)])
    log_snapshot.archive_log_errors(7, server_project.slug, server_conn)
    row = log_snapshot.latest_for_day(
        all_scope(), server_project.slug, "20261113", conn=server_conn
    )[0]
    assert row["total_count"] == 0 and row["error_count"] == 0


# ---------- 每实例最新轮 ----------


def test_latest_for_day_takes_max_run_per_instance(server_conn, server_project):
    """同一天两轮巡检：每实例只出最新一轮的行。"""
    conn = server_conn
    _seed_run(conn, server_project.slug, run_id=7)
    _seed_run2(conn, server_project.slug, run_id=8)
    _seed_item(conn, 7, 1, "inst-1", [_entry(error=100)])
    _seed_item(conn, 8, 1, "inst-1", [_entry(error=200)])
    log_snapshot.archive_log_errors(7, server_project.slug, conn)
    log_snapshot.archive_log_errors(8, server_project.slug, conn)

    rows = log_snapshot.latest_for_day(
        all_scope(), server_project.slug, "20261113", conn=conn
    )
    assert len(rows) == 1
    assert rows[0]["error_count"] == 200
    assert rows[0]["run_id"] == 8


def test_latest_for_day_empty_day_returns_empty_list(server_conn, server_project):
    rows = log_snapshot.latest_for_day(
        all_scope(), server_project.slug, "20261201", conn=server_conn
    )
    assert rows == []


def test_scope_line_denies_other_project(server_conn, server_project):
    """scope 防线：空 scope 对该天取数直接拒（与其它 DAO 同一道 require）。"""
    _seed_run(server_conn, server_project.slug)
    _seed_item(server_conn, 7, 1, "inst-1", [_entry()])
    log_snapshot.archive_log_errors(7, server_project.slug, server_conn)
    with pytest.raises(PermissionError):
        log_snapshot.latest_for_day(for_projects([]), server_project.slug, "20261113",
                                    conn=server_conn)
    with pytest.raises(PermissionError):
        log_snapshot.daily_series(for_projects([]), server_project.slug,
                                  conn=server_conn)


# ---------- 按天聚合 ----------


def test_daily_series_sums_latest_per_instance(server_conn, server_project):
    """两天 × 两实例：每天 = 该日各实例最新一轮之和，新日期在前。"""
    # 两天取「昨天 / 前天」**相对今天**播种：daily_series(days=7) 的窗口随今天滑动，
    # 硬编码日期会在跨天后滑出窗口（2026-11-19、2026-11-20 两次真实发生过）。
    day1 = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    day2 = (date.today() - timedelta(days=2)).strftime("%Y-%m-%d")
    gen_day1 = day1.replace("-", "")
    gen_day2 = day2.replace("-", "")

    conn = server_conn
    _seed_run(conn, server_project.slug, run_id=7, day=day1)
    _seed_run2(conn, server_project.slug, run_id=8, day=day2)
    _seed_item(conn, 7, 1, "inst-1", [_entry(gen_day=gen_day1, total=300, error=30)])
    _seed_item(conn, 7, 2, "inst-2", [_entry(gen_day=gen_day1, total=500, error=70)])
    _seed_item(conn, 8, 1, "inst-1", [_entry(gen_day=gen_day2, total=200, error=10)])
    log_snapshot.archive_log_errors(7, server_project.slug, conn)
    log_snapshot.archive_log_errors(8, server_project.slug, conn)

    series = log_snapshot.daily_series(
        all_scope(), server_project.slug, days=7, conn=conn
    )
    assert [row["gen_day"] for row in series] == [gen_day1, gen_day2]
    assert series[0]["total_count"] == 800
    assert series[0]["error_count"] == 100
    # 日错误率用聚合后的和重算（不是各行 rate 平均）——与实时通道同口径
    assert abs(series[0]["error_rate"] - 100 / 800 * 100) < 1e-9
    assert series[0]["instances"] == 2


def test_daily_series_null_instance_is_skipped_not_zero(server_conn, server_project):
    """某实例当天计数字段全 NULL：SUM 跳过它；有值的实例仍给出和——部分可得 > 全部不可得。"""
    # 播种在「昨天」：硬编码日期（2026-11-13）在 2026-11-20 滑出 7 天窗，series 因此为空。
    day = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    gen_day = day.replace("-", "")

    conn = server_conn
    _seed_run(conn, server_project.slug, day=day)
    _seed_item(conn, 7, 1, "inst-1", [_entry(gen_day=gen_day, total=300, error=30)])
    _seed_item(conn, 7, 2, "inst-2", [_entry(gen_day=gen_day, total=None, error=None,
                                             rate=None, apps=None, reasons=[])])
    log_snapshot.archive_log_errors(7, server_project.slug, conn)

    series = log_snapshot.daily_series(
        all_scope(), server_project.slug, days=7, conn=conn
    )
    assert series[0]["total_count"] == 300
    assert series[0]["error_count"] == 30


def test_daily_series_all_null_stays_none(server_conn, server_project):
    """所有实例都取不到：聚合值是 None（不是 0）——三态在聚合层也不塌缩。"""
    # 同上：相对今天播种，别让硬编码日期滑出 7 天窗。
    day = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")
    gen_day = day.replace("-", "")

    conn = server_conn
    _seed_run(conn, server_project.slug, day=day)
    _seed_item(conn, 7, 1, "inst-1", [_entry(gen_day=gen_day, total=None, error=None,
                                             rate=None, apps=None, reasons=[])])
    log_snapshot.archive_log_errors(7, server_project.slug, conn)

    series = log_snapshot.daily_series(
        all_scope(), server_project.slug, days=7, conn=conn
    )
    assert series[0]["total_count"] is None
    assert series[0]["error_rate"] is None


def test_daily_series_empty_project_returns_empty_list(server_conn, server_project):
    assert log_snapshot.daily_series(
        all_scope(), server_project.slug, days=7, conn=server_conn
    ) == []
