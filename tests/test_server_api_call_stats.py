# tests/test_server_api_call_stats.py
"""接口调用分析（迁移 0032）：纯函数 / 白名单 SQL / DAO 幂等 / 跑批编排 / 调度兜底 / 自监控。

**硬约束：全部离线，绝不连真实 Doris**。Doris 侧用注入的 `fetch_impl`（固定
QueryOutcome）；HTTP 无关；SQLite 走 server_app 临时目录。

钉住的九件事：

1. **正则口径**（生产 GEN_DAY=20261116 验证过的样例钉住）：接口路径 / 耗时 / 响应码
   的 Python 镜像正则提取结果逐字断言——Doris 的 REGEXP_EXTRACT 是权威实现，这里的
   Python 镜像只为钉「样侧行必须提取出什么」，防止 SQL 侧正则被无意改坏；
2. **白名单 SQL 对齐**：`api.call_stats` / `api.failure_stats` 在 LOG_QUERIES 里、
   raw string 双反斜杠、LIKE 的 `%%`、`max_rows` 参数（不叫 `limit`，避开
   `_norm_params` 的 DETAIL_LIMIT 夹紧）；
3. **merge_stats**：failure 行并入同 (source, api) 组、failure-only 组补行、
   Decimal/str 防御转换、确定性排序；
4. **对账锚点**：生产实测数字穿过 merge_stats 不变形（验收标准 2 的单测形态）；
5. **DAO 幂等**：replace_day 同日重跑不产生重复行（先删后写）；
6. **collect_and_store**：成功写库清状态、查询失败写状态不抛、无实例写状态；
7. **run_daily 逐项目隔离**：单项目失败不影响其它项目、候选=有已启用 Doris 实例；
8. **调度兜底**：整轮失败写 `system_health['api_daily_error']`、成功清空；
9. **自监控 C6/C7**：项目列失败 25h 窗口内报、整轮失败全局键报、成功不报。
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from iims_server import api_call_stats, db, log_query, paths, self_check
from iims_server import scheduler as scheduler_mod
from iims_server.dao import instances as instances_dao
from iims_server.dao import log_api_daily as log_api_daily_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope

# ---------------------------------------------------------------- 生产的样例与对账锚点

#: 生产日志样例（结构原样，ID 类值已替换；2026-11-17 真实格式）。
SAMPLE_CALL_LINE = (
    "[--1794844740457--]-Call API:[/public/jobExecuteRecord/updateStatus]-[updateStatus]-"
    '[{"executeStatus":"SUCCESS","jobExecuteRecordId":"3854461577387769875","tenantId":"1"}]'
    '-[2ms]-[{"code":"ok","msg":"success","time":1794844740460}]'
)
SAMPLE_FAIL_LINE = "-Call API failure:[/public/prop/getByCode]-…"
SAMPLE_EMPTY_PATH_LINE = (
    '-Call API:[]-[]-[]-[15ms]-[{"code":"ok","data":[],"msg":"success","time":1794758400055}].'
)

#: 对账锚点（20261116 生产实测，docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md 验收标准 2）。
PROD_ANCHOR_CALL_ROWS = [
    {"api": "/public/jobExecuteRecord/updateStatus", "source": "demo-job",
     "cnt": 114371, "avg_ms": 40.5, "p95_ms": 140.0, "err_cnt": 0},
    {"api": "/public/ofsSyncData/updateResult", "source": "demo-job",
     "cnt": 105292, "avg_ms": 5.3, "p95_ms": 6.0, "err_cnt": 0},
    {"api": "/posApi/order/finish", "source": "demo-pos",
     "cnt": 644, "avg_ms": 166.6, "p95_ms": 483.2, "err_cnt": 0},
    {"api": "/posApi/hxInvoice/qrcode", "source": "demo-pos",
     "cnt": 795, "avg_ms": 13.3, "p95_ms": 32.0, "err_cnt": 530},
    {"api": "/public/prop/getByCode", "source": "demo-security",
     "cnt": 87240, "avg_ms": 0.5, "p95_ms": 1.0, "err_cnt": 0},
]
PROD_ANCHOR_FAILURE_ROWS = [
    {"api": "/public/prop/getByCode", "source": "demo-security", "cnt": 631},
]


# ---------------------------------------------------------------- 1. 正则口径

#: SQL 侧正则的 Python 镜像（**权威在 Doris SQL**；这里钉样侧行的提取结果）。
_PY_API_RE = re.compile(r"Call API:\[([^\]]+)\]")
_PY_MS_RE = re.compile(r"\]\-\[(\d+)ms\]\-\[")
_PY_CODE_RE = re.compile(r"\]\-\[\d+ms\]\-\[\{\"code\":\"([^\"]+)\"")


def _extract_api(content: str) -> str:
    """镜像 Doris `REGEXP_EXTRACT` 的语义：无匹配返回**空串**（不是 None）——
    这正是空路径行天然聚成 api='' 组的机制。"""
    m = _PY_API_RE.search(content)
    return m.group(1) if m else ""


def test_sample_call_line_extraction():
    assert _PY_API_RE.findall(SAMPLE_CALL_LINE) == ["/public/jobExecuteRecord/updateStatus"]
    assert _PY_MS_RE.findall(SAMPLE_CALL_LINE) == ["2"]
    assert _PY_CODE_RE.findall(SAMPLE_CALL_LINE) == ["ok"]


def test_sample_empty_path_line_extraction():
    """空路径行：`Call API:[]` 让正则无匹配 → REGEXP_EXTRACT 返回空串 →
    天然聚成 api='' 组，耗时与响应码段照常提取。"""
    assert _extract_api(SAMPLE_EMPTY_PATH_LINE) == ""
    assert _PY_MS_RE.findall(SAMPLE_EMPTY_PATH_LINE) == ["15"]
    assert _PY_CODE_RE.findall(SAMPLE_EMPTY_PATH_LINE) == ["ok"]


def test_sample_fail_line_has_no_ms_segment():
    """failure 模板行没有 ms 段——它进 failure_cnt 口径、永不进耗时统计。"""
    assert _PY_MS_RE.findall(SAMPLE_FAIL_LINE) == []


def test_ms_anchor_not_confused_by_params():
    """响应码正则锚在 ms 段之后：参数 JSON 里以 {"code":… 开头时**不会**被误吃
    （生产实测不锚会误吃 8.7 万行 hsCode/hxInvoice 配置键）。"""
    tricky = (
        '[--1--]-Call API:[/public/prop/getByCode]-[getByCode]-'
        '[{"code":"hsCode.config#controlClassification","k":"v"}]-[3ms]-[{"code":"ok"}]'
    )
    assert _PY_CODE_RE.findall(tricky) == ["ok"]
    assert _PY_MS_RE.findall(tricky) == ["3"]


# ---------------------------------------------------------------- 2. 白名单 SQL 对齐


def test_call_stats_query_registered_and_offline_safe():
    q = log_query.get_query("api.call_stats")
    log_query.guard(q)
    assert q.gen_day_required is True
    assert q.cacheable is False  # 跑批的中间产物不缓存（手动补算必须拿到新值）
    assert "GEN_DAY = %(gen_day)s" in q.sql
    assert "TENANT_ID = %(tenant_id)s" in q.sql
    assert "LIKE '%%-Call API:%%'" in q.sql  # pymysql % 格式化的字面 % 必须写 %%
    assert "LIMIT %(max_rows)s" in q.sql     # 刻意不叫 limit（避开 DETAIL_LIMIT 夹紧）
    assert "\\\\[" in q.sql                  # SQL 文本里是双反斜杠（raw string）


def test_failure_stats_query_registered_and_offline_safe():
    q = log_query.get_query("api.failure_stats")
    log_query.guard(q)
    assert q.gen_day_required is True
    assert "Call API failure" in q.sql
    assert "LIKE '%%-Call API failure:%%'" in q.sql
    assert "\\\\[" in q.sql


def test_max_rows_param_is_not_clamped():
    """`max_rows` 不触发 _norm_params 的 limit 夹紧——聚合结果不能被 DETAIL_LIMIT 截断。"""
    norm = log_query._norm_params({"gen_day": 20261116, "tenant_id": 1, "max_rows": 2000})
    assert norm["max_rows"] == 2000


# ---------------------------------------------------------------- 3-4. 纯函数 + 对账锚点


def test_merge_stats_merges_failure_into_call_group():
    rows = api_call_stats.merge_stats(
        [{"api": "/a", "source": "demo-bus", "cnt": 10, "avg_ms": 1.5,
          "p95_ms": 3.0, "err_cnt": 2}],
        [{"api": "/a", "source": "demo-bus", "cnt": 3}],
    )
    assert rows == [{
        "source": "demo-bus", "api": "/a", "call_cnt": 10, "avg_ms": 1.5,
        "p95_ms": 3.0, "err_cnt": 2, "failure_cnt": 3,
    }]


def test_merge_stats_failure_only_row_and_decimal_conversion():
    """failure-only 组补行：call_cnt=0、耗时为 None（拿不到不给 key，不用 0 冒充）。"""
    from decimal import Decimal

    rows = api_call_stats.merge_stats(
        [], [{"api": "/b", "source": "demo-pos", "cnt": Decimal("7")}]
    )
    assert rows == [{
        "source": "demo-pos", "api": "/b", "call_cnt": 0, "avg_ms": None,
        "p95_ms": None, "err_cnt": 0, "failure_cnt": 7,
    }]


def test_merge_stats_prod_anchor_passthrough():
    """对账锚点：生产实测行穿过 merge_stats 不变形，顺序 = 调用量倒序。"""
    rows = api_call_stats.merge_stats(PROD_ANCHOR_CALL_ROWS, PROD_ANCHOR_FAILURE_ROWS)
    assert [r["api"] for r in rows] == [
        "/public/jobExecuteRecord/updateStatus",
        "/public/ofsSyncData/updateResult",
        "/public/prop/getByCode",
        "/posApi/hxInvoice/qrcode",
        "/posApi/order/finish",
    ]
    by_key = {(r["source"], r["api"]): r for r in rows}
    assert by_key[("demo-job", "/public/jobExecuteRecord/updateStatus")]["call_cnt"] == 114371
    assert by_key[("demo-pos", "/posApi/order/finish")]["avg_ms"] == 166.6
    assert by_key[("demo-pos", "/posApi/order/finish")]["p95_ms"] == 483.2
    assert by_key[("demo-pos", "/posApi/hxInvoice/qrcode")]["err_cnt"] == 530
    assert by_key[("demo-security", "/public/prop/getByCode")]["failure_cnt"] == 631
    assert by_key[("demo-security", "/public/prop/getByCode")]["err_cnt"] == 0


def test_merge_stats_empty_path_group_is_kept():
    """空路径组照存（api=''）：它是数据质量事实，页面拿它做汇总提示。"""
    rows = api_call_stats.merge_stats(
        [{"api": "", "source": "demo-product", "cnt": 233143,
          "avg_ms": 4.1, "p95_ms": 12.0, "err_cnt": 0}], []
    )
    assert rows[0]["api"] == "" and rows[0]["call_cnt"] == 233143


def test_day_summary_weighted_avg_and_unpathed():
    rows = api_call_stats.merge_stats(
        [{"api": "/a", "source": "s1", "cnt": 100, "avg_ms": 10.0, "p95_ms": 20.0, "err_cnt": 5},
         {"api": "", "source": "s2", "cnt": 50, "avg_ms": 100.0, "p95_ms": 200.0, "err_cnt": 0},
         {"api": "/b", "source": "s1", "cnt": 10, "avg_ms": None, "p95_ms": None, "err_cnt": 1}],
        [{"api": "/b", "source": "s1", "cnt": 4}],
    )
    summary = api_call_stats.day_summary(rows)
    assert summary["total_calls"] == 160
    # 加权：(100*10 + 50*100) / 150 = 40.0（avg_ms 为 None 的组不计入分母）
    assert summary["avg_ms"] == 40.0
    assert summary["err_cnt"] == 6 and summary["failure_cnt"] == 4
    assert summary["api_count"] == 2 and summary["unpathed_calls"] == 50


def test_rank_rows_filters_and_sorts():
    rows = api_call_stats.merge_stats(
        [{"api": "/a", "source": "s1", "cnt": 5, "avg_ms": 50.0, "p95_ms": 60.0, "err_cnt": 0},
         {"api": "/b", "source": "s2", "cnt": 100, "avg_ms": 2.0, "p95_ms": 4.0, "err_cnt": 0},
         {"api": "", "source": "s2", "cnt": 999, "avg_ms": 1.0, "p95_ms": 1.0, "err_cnt": 0}],
        [],
    )
    # 空路径组永不进排名
    assert all(r["api"] for r in api_call_stats.rank_rows(rows, top=10))
    # 默认档 = P95 倒序：/b 调用量最高但 P95 最低，默认不再按频次霸榜
    assert [r["api"] for r in api_call_stats.rank_rows(rows, top=10)] == ["/a", "/b"]
    assert [r["api"] for r in api_call_stats.rank_rows(rows, sort="cnt", top=2)] == ["/b", "/a"]
    # 按平均耗时**倒序**（慢接口优先）：/a 50ms 排在 /b 2ms 前面
    assert [r["api"] for r in api_call_stats.rank_rows(rows, sort="avg_ms", top=10)][0] == "/a"
    # 服务筛选
    assert [r["api"] for r in api_call_stats.rank_rows(rows, source="s1", top=10)] == ["/a"]
    # 坏 sort 回落默认档 p95；坏 top 回落 1
    assert api_call_stats.rank_rows(rows, sort="bogus", top=0)[0]["api"] == "/a"
    assert len(api_call_stats.rank_rows(rows, sort="cnt", top=0)) == 1


def test_rank_rows_p95_none_last():
    """P95 拿不到的组排最后、不冒充 0：高频但无耗时数据的行不霸榜。"""
    rows = [
        {"api": "/slow", "source": "s1", "call_cnt": 1, "avg_ms": 1.0,
         "p95_ms": 900.0, "err_cnt": 0, "failure_cnt": 0},
        {"api": "/hot", "source": "s1", "call_cnt": 999, "avg_ms": 2.0,
         "p95_ms": 5.0, "err_cnt": 0, "failure_cnt": 0},
        {"api": "/nometric", "source": "s1", "call_cnt": 500, "avg_ms": None,
         "p95_ms": None, "err_cnt": 0, "failure_cnt": 0},
    ]
    assert [r["api"] for r in api_call_stats.rank_rows(rows, top=10)] == [
        "/slow", "/hot", "/nometric"
    ]


# ---------------------------------------------------------------- 5-7. DAO / 跑批编排


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="接口分析项目")
    finally:
        conn.close()


@pytest.fixture
def doris_instance(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        return instances_dao.create(
            all_scope(), conn, project.slug,
            name="prod-doris", kind="doris", host="10.0.0.9", port=9030,
            username="reader", password="S3cret-Pass", database="demo_db",
            timeout_seconds=10, enabled=True, note="", master_key=server_app[1],
        )
    finally:
        conn.close()


def _ok(name_rows: dict[str, list[dict]]):
    """按查询名返回固定结果的 fetch_impl 替身。"""

    def _fetch(name, *, pool, params):
        rows = name_rows.get(name, [])
        state = "ok" if rows else "empty"
        return log_query.QueryOutcome(state, rows=tuple(rows))

    return _fetch


def test_replace_day_is_idempotent(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        rows = api_call_stats.merge_stats(
            [{"api": "/a", "source": "s", "cnt": 3, "avg_ms": 1.0, "p95_ms": 2.0, "err_cnt": 0}],
            [{"api": "/a", "source": "s", "cnt": 1}],
        )
        first = log_api_daily_dao.replace_day(
            all_scope(), conn, project.slug, 20261116, instance_id="inst-1", rows=rows
        )
        second = log_api_daily_dao.replace_day(
            all_scope(), conn, project.slug, 20261116, instance_id="inst-1", rows=rows
        )
        assert first == second == 1
        assert len(log_api_daily_dao.list_day(all_scope(), conn, project.slug, 20261116)) == 1
    finally:
        conn.close()


def test_replace_day_is_scoped_per_instance(server_app, project):
    """补算其中一个实例不碰其它实例同天的行（DELETE 范围带 instance_id）。"""
    conn = db.connect(paths.db_file())
    try:
        for inst in ("inst-1", "inst-2"):
            log_api_daily_dao.replace_day(
                all_scope(), conn, project.slug, 20261116, instance_id=inst,
                rows=[{"source": "s", "api": f"/{inst}", "call_cnt": 1,
                       "avg_ms": None, "p95_ms": None, "err_cnt": 0, "failure_cnt": 0}],
            )
        log_api_daily_dao.replace_day(
            all_scope(), conn, project.slug, 20261116, instance_id="inst-1", rows=[]
        )
        rows = log_api_daily_dao.list_day(all_scope(), conn, project.slug, 20261116)
        assert [r["instance_id"] for r in rows] == ["inst-2"]
    finally:
        conn.close()


def test_latest_and_available_days(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        assert log_api_daily_dao.latest_day(all_scope(), conn, project.slug) is None
        # 先验证空写入的语义：没有 Call API 行的一天在聚合表里不产生任何行
        log_api_daily_dao.replace_day(all_scope(), conn, project.slug, 20261114, instance_id="i", rows=[])
        assert log_api_daily_dao.latest_day(all_scope(), conn, project.slug) is None
        for day in (20261115, 20261116):
            log_api_daily_dao.replace_day(
                all_scope(), conn, project.slug, day, instance_id="i",
                rows=[{"source": "s", "api": "/a", "call_cnt": 1,
                       "avg_ms": None, "p95_ms": None, "err_cnt": 0, "failure_cnt": 0}],
            )
        assert log_api_daily_dao.latest_day(all_scope(), conn, project.slug) == 20261116
        assert log_api_daily_dao.available_days(all_scope(), conn, project.slug) == [20261116, 20261115]
    finally:
        conn.close()


def test_collect_and_store_success(server_app, project, doris_instance, monkeypatch):
    """成功路径：两条聚合 → 入库 → 状态清空。"""
    monkeypatch.setattr(api_call_stats.log_query, "pool_for", lambda core: object())
    conn = db.connect(paths.db_file())
    try:
        written, reason = api_call_stats.collect_and_store(
            all_scope(), conn, project.slug, gen_day=20261116,
            fetch_impl=_ok({
                "api.call_stats": PROD_ANCHOR_CALL_ROWS,
                "api.failure_stats": PROD_ANCHOR_FAILURE_ROWS,
            }),
        )
        assert reason == "" and written == len(PROD_ANCHOR_CALL_ROWS)
        rows = log_api_daily_dao.list_day(all_scope(), conn, project.slug, 20261116)
        assert rows and rows[0]["instance_id"] == doris_instance.id
        state = projects_dao.api_daily_state_view(all_scope(), conn, project.slug)
        assert state["last_error"] == "" and state["last_run_at"]
    finally:
        conn.close()


def test_collect_and_store_query_failure_records_state(server_app, project, doris_instance, monkeypatch):
    """查询失败折成 reason 并写项目状态列——绝不往上抛（调度器不因此整轮崩）。"""

    def _boom(name, *, pool, params):
        return log_query.QueryOutcome("unavailable", reason="Doris 查询失败：连接超时")

    monkeypatch.setattr(api_call_stats.log_query, "pool_for", lambda core: object())
    conn = db.connect(paths.db_file())
    try:
        written, reason = api_call_stats.collect_and_store(
            all_scope(), conn, project.slug, gen_day=20261116, fetch_impl=_boom
        )
        assert written == 0 and "连接超时" in reason
        assert log_api_daily_dao.list_day(all_scope(), conn, project.slug, 20261116) == []
        state = projects_dao.api_daily_state_view(all_scope(), conn, project.slug)
        assert "连接超时" in state["last_error"]
    finally:
        conn.close()


def test_collect_and_store_without_doris_instance(server_app, project):
    """没有 Doris 实例：写状态不抛——但这样的项目根本不进 run_daily 候选。"""
    conn = db.connect(paths.db_file())
    try:
        written, reason = api_call_stats.collect_and_store(
            all_scope(), conn, project.slug, gen_day=20261116,
            fetch_impl=_ok({}),
        )
        assert written == 0 and "Doris 实例" in reason
    finally:
        conn.close()


def test_run_daily_isolates_projects(server_app, project, doris_instance, monkeypatch):
    """逐项目隔离：一个项目炸了写它自己的状态，其它项目继续。"""
    conn = db.connect(paths.db_file())
    try:
        projects_dao.create(all_scope(), conn, name="另一个项目")
    finally:
        conn.close()

    calls: list[str] = []

    def _collect(scope, conn, slug, *, gen_day, **kwargs):
        calls.append(slug)
        if slug == project.slug:
            raise RuntimeError("数据库写崩")
        return 5, ""

    results = api_call_stats.run_daily(now=datetime(2026, 11, 17, 3, 10), collect=_collect)
    # 候选 = 有已启用 Doris 实例的项目：只有 project 一个（另一个没有）
    assert [r["slug"] for r in results] == [project.slug]
    assert calls == [project.slug]
    assert results[0]["error"] and "数据库写崩" in results[0]["error"]
    conn = db.connect(paths.db_file())
    try:
        state = projects_dao.api_daily_state_view(all_scope(), conn, project.slug)
        assert "数据库写崩" in state["last_error"]
        assert projects_dao.list_api_daily_candidates(all_scope(), conn) == [project.slug]
    finally:
        conn.close()


# ---------------------------------------------------------------- 8. 调度兜底


def test_tick_success_clears_global_state(server_app, monkeypatch):
    monkeypatch.setattr(
        api_call_stats, "run_daily",
        lambda *a, **k: [{"slug": "p", "gen_day": 20261116, "rows": 3, "error": ""}],
    )
    scheduler_mod._api_call_stats_tick()
    conn = db.connect(paths.db_file())
    try:
        row = self_check.get_state(conn, "api_daily_error")
        assert row is not None and row["value_text"] == ""
    finally:
        conn.close()


def test_tick_failure_records_global_state(server_app, monkeypatch):
    def boom():
        raise RuntimeError("SQLite 磁盘满")

    monkeypatch.setattr(api_call_stats, "run_daily", boom)
    scheduler_mod._api_call_stats_tick()
    conn = db.connect(paths.db_file())
    try:
        row = self_check.get_state(conn, "api_daily_error")
        assert row is not None and "磁盘满" in row["value_text"]
    finally:
        conn.close()


# ---------------------------------------------------------------- 9. 自监控 C6/C7


def test_self_check_reports_project_api_daily_failure(server_app, project):
    conn = db.connect(paths.db_file())
    try:
        # now 必须带时区（self_check 的窗口比较语义与生产一致：now_text 一定写带偏移的串）
        now = datetime(2026, 11, 17, 9, 0).astimezone()
        projects_dao.set_api_daily_state(
            all_scope(), conn, project.slug, error="Doris 查询失败：连接超时", now=now
        )
        findings = self_check.collect_findings(conn, now)
        keys = {f.key for f in findings}
        assert f"api_daily_fail:{project.slug}" in keys
        # 成功（error 清空）后不再报
        projects_dao.set_api_daily_state(all_scope(), conn, project.slug, error="", now=now)
        findings = self_check.collect_findings(conn, now)
        assert f"api_daily_fail:{project.slug}" not in {f.key for f in findings}
    finally:
        conn.close()


def test_self_check_reports_global_api_daily_error(server_app):
    conn = db.connect(paths.db_file())
    try:
        now = datetime(2026, 11, 17, 9, 0).astimezone()
        self_check.set_state(conn, "api_daily_error", "SQLite 磁盘满")
        findings = self_check.collect_findings(conn, now)
        assert "api_daily_error" in {f.key for f in findings}
    finally:
        conn.close()
