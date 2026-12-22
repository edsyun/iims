# tests/test_server_routes_logs.py
"""日志监控页（`routes_logs`）的 HTTP 用例。

**硬约束：不连真库**。所有用例要么走"默认不查 Doris"的分支，要么用 monkeypatch 把
`routes_logs.collect` 换成固定载荷——`TestClient` 里出现的任何真实连接都会让用例在
离线环境直接红，那本身就是回归信号。

钉住的六件事（每一条都对应一个真实踩过或极易踩的坑）：

1. **首屏不查库**：`GET /logs` 一次 `collect` 都不能调（单 worker 下查生产库会拖慢全站）；
2. **五个状态可区分**：无实例 / 未载入 / 繁忙 / 失败 / 空 / 正常，文案各自不同；
3. **"拿不到"不显示 0**：失败态的 KPI 是「—」；
4. **导航有入口且可达**：第 11 个 tab 是 `logs`（`test_server_web_project_entries` 另有守卫）；
5. **凭据不外泄**：`password_enc` 与解密口令都不进 HTML；
6. **游标只接受合法形态**：非法 `after_time` 回退首页，不把脏值送进 SQL 参数。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.web import routes_logs
from iims_server.core import log_view


@pytest.fixture(autouse=True)
def _freeze_log_view_today(monkeypatch):
    """把 ``log_view`` 的「今天」固定在 2026-11-20。

    用例里的历史日期（2026-11-13 / 11-19 / 11-20）按当时日期写死；
    ``parse_gen_day`` 会把日期夹到 ``[今天-30天, 今天]``，不冻结的话
    真实日期一过 30 天窗口这些断言就会随日期漂移而失败。
    """
    from datetime import date as _date

    class _FrozenDate(_date):
        @classmethod
        def today(cls):
            return cls(2026, 11, 20)

    monkeypatch.setattr(log_view, "date", _FrozenDate)


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="日志项目")
    finally:
        conn.close()


@pytest.fixture
def doris_instance(server_app, project):
    """项目下的一台 Doris 实例（口令真加密，但用例从不真正连它）。"""
    conn = db.connect(paths.db_file())
    try:
        return instances_dao.create(
            all_scope(),
            conn,
            project.slug,
            name="prod-doris",
            kind="doris",
            host="10.0.0.9",
            port=9030,
            username="reader",
            password="S3cret-Pass",
            database="demo_db",
            timeout_seconds=10,
            enabled=True,
            note="",
            master_key=server_app[1],
        )
    finally:
        conn.close()


@pytest.fixture
def admin_client(server_client, login, server_admin):
    _, password = server_admin
    assert login("root", password).status_code in (200, 303)
    return server_client


def _ok_payload(**overrides):
    """一个"查询成功"的载荷（结构必须与 `routes_logs.collect` 返回的一致）。"""
    payload = routes_logs._empty_payload(routes_logs.STATE_OK)
    payload.update(
        {
            "summary": {
                "total": 823855,
                "error_cnt": 778,
                "warn_cnt": 45,
                "error_sources": 6,
                "rate": "0.09%",
            },
            "hourly": log_view.build_hourly(
                [
                    {"hour_no": 10, "SOURCE": "demo-pos", "cnt": 30},
                    {"hour_no": 10, "SOURCE": "demo-member", "cnt": 12},
                    {"hour_no": 12, "SOURCE": "demo-pos", "cnt": 90},
                ]
            ),
            "reasons": log_view.build_reasons(
                [
                    {
                        "reason": "Call API failure:<N> 未查到该门店下的商品信息",
                        "cnt": 230,
                        "sample_source": "demo-pos",
                        "last_seen": "2026-11-13 13:02:11",
                    }
                ],
                total=778,
            ),
            "apis": log_view.build_apis(
                [{"api": "/public/prop/getByCode", "cnt": 230}], total=778
            ),
            "detail": log_view.build_detail(
                [
                    {
                        "ID": "2121115880231321601",
                        "GEN_TIME": "2026-11-13 13:40:00",
                        "SOURCE": "demo-pos",
                        "LOGGER_CLASS": "cn.example.log.LogAspect",
                        "content_brief": "手机号 13812345678 token=abcdef123456 查询失败",
                        "exception_brief": "",
                        "REQUEST_ID": "req-1",
                    }
                ]
            ),
            "cursor": {
                "after_time": "2026-11-13 13:40:00.256",
                "after_id": "2121115880231321601",
            },
            "elapsed_ms": 312,
            "cached": False,
        }
    )
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------- 登录 / 权限


def test_logs_page_requires_login(server_client, project):
    resp = server_client.get(f"/projects/{project.slug}/logs", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login")


def test_logs_page_denies_user_without_grant(server_client, login, server_user, project):
    """无项目授权 → 404（`require_project` 的两道校验），**不是 200、不是 500**。"""
    _, password = server_user
    login("alice", password)
    resp = server_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 404


def test_logs_live_json_404_for_unknown_project(admin_client):
    resp = admin_client.get("/projects/no-such-project/logs/live")
    assert resp.status_code == 404


def test_logs_page_404_for_unknown_project(admin_client):
    """不存在的项目：`_not_found` 必须**真的**把 HTTP 状态置成 404（不是 200 + 404 页）。"""
    resp = admin_client.get("/projects/no-such-project/logs")
    assert resp.status_code == 404


# ---------------------------------------------------------------- 首屏


def test_first_paint_does_not_touch_doris(admin_client, project, doris_instance, monkeypatch):
    """**红线 1**：默认渲染一次 `collect` 都不调，也不发任何 Doris 查询。"""

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("首屏不应该查询 Doris")

    monkeypatch.setattr(routes_logs, "collect", _boom)
    monkeypatch.setattr(routes_logs.log_query, "fetch", _boom)

    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert "载入实时数据" in resp.text
    # 没有任何数字可以显示：KPI 一律「—」
    assert "823,855" not in resp.text


def test_first_paint_without_doris_instance_says_so(admin_client, project):
    """项目没有 Doris 实例 → 明确说"还没配置"，而不是"0 条"。"""
    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert "还没有启用的 Doris 实例" in resp.text
    assert f"/projects/{project.slug}/instances" in resp.text  # 给了去哪里配置


def test_nav_has_logs_entry(admin_client, project):
    """第 11 个 tab：日志监控。"""
    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert f'href="/projects/{project.slug}/logs"' in resp.text
    assert "日志监控" in resp.text


# ---------------------------------------------------------------- 五个状态


def test_ok_state_renders_all_blocks(admin_client, project, doris_instance, monkeypatch):
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())

    resp = admin_client.get(f"/projects/{project.slug}/logs?live=1")
    assert resp.status_code == 200
    text = resp.text
    assert "823,855" in text            # 总数（千分位）
    assert "0.09%" in text              # 错误率
    assert "错误趋势" in text
    assert "失败 API" in text
    assert "/public/prop/getByCode" in text
    assert "2121115880231321601" in text
    # 业务噪音被打了标签，但**没有被减计数**
    assert "业务噪音" in text
    assert "230" in text


def test_detail_is_masked(admin_client, project, doris_instance, monkeypatch):
    """正文里的手机号与 token 必须脱敏后才进 HTML。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "13812345678" not in text
    assert "138****5678" in text
    assert "abcdef123456" not in text


def test_credentials_never_reach_the_page(admin_client, project, doris_instance, monkeypatch):
    """`password_enc`（密文）与明文口令都不能出现在 HTML 里。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "password_enc" not in text
    assert "S3cret-Pass" not in text
    assert doris_instance.password_enc not in text


def test_empty_state_points_at_recent_days(admin_client, project, doris_instance, monkeypatch):
    """空态必须给出"近 N 天有数据"的可操作出口，且不说成"故障"。"""
    payload = routes_logs._empty_payload(routes_logs.STATE_EMPTY)
    payload["summary"] = {
        "total": 0,
        "error_cnt": 0,
        "warn_cnt": 0,
        "error_sources": 0,
        "rate": "—",
    }
    payload["recent"] = log_view.recent_hint(
        [
            {"gen_day": 20261113, "total": 0, "error_cnt": 0},
            {"gen_day": 20261112, "total": 1285789, "error_cnt": 2374},
        ],
        gen_day=20261113,
    )
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "查询成功，不是故障" in text
    assert "1,285,789" in text
    assert "切到那天" in text


def test_failed_state_shows_dash_not_zero(admin_client, project, doris_instance, monkeypatch):
    """失败态的 KPI 是「—」，且明确说"数据暂不可用"。"""
    payload = routes_logs._empty_payload(
        routes_logs.STATE_FAILED, "查询超时（>3s），请缩小时间范围后重试"
    )
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "数据暂不可用" in text
    assert "查询超时" in text
    # 5 张 KPI 卡全是「—」：不能出现"错误数 0"
    assert text.count(">—<") >= 5


def test_busy_state_is_not_empty(admin_client, project, doris_instance, monkeypatch):
    payload = routes_logs._empty_payload(
        routes_logs.STATE_BUSY, "当前查询繁忙，请稍后重试"
    )
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "当前查询繁忙" in text
    assert "不是</b>数据为空" in text


def test_partial_warning_is_rendered(admin_client, project, doris_instance, monkeypatch):
    """概览成功、某一块失败：页面照常出数据，但把失败的那块点名。"""
    payload = _ok_payload(warnings=["错误明细：查询超时（>3s），请缩小时间范围后重试"])
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/logs?live=1").text
    assert "823,855" in text
    assert "错误明细：查询超时" in text


# ---------------------------------------------------------------- JSON


def test_live_json_shape(admin_client, project, doris_instance, monkeypatch):
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())

    resp = admin_client.get(f"/projects/{project.slug}/logs/live?day=2026-11-13")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("state", "summary", "hourly", "reasons", "apis", "detail", "cursor"):
        assert key in body, f"JSON 缺少 {key}"
    assert body["state"] == "ok"
    assert body["gen_day"] == 20261113
    assert body["project"] == project.slug
    assert body["detail"][0]["id"] == "2121115880231321601"


def test_live_json_no_instance_state(admin_client, project):
    body = admin_client.get(f"/projects/{project.slug}/logs/live").json()
    assert body["state"] == "no_instance"
    assert "Doris" in body["reason"]


# ---------------------------------------------------------------- 参数与游标


def test_bad_day_is_clamped_into_partition(admin_client, project, doris_instance, monkeypatch):
    """手改 URL 传 1999-01-01：夹到今天-30 天，画面上是夹紧后的日期。"""
    seen: dict[str, object] = {}

    def _capture(*args, **kwargs):
        seen.update(kwargs)
        return _ok_payload()

    monkeypatch.setattr(routes_logs, "collect", _capture)
    resp = admin_client.get(f"/projects/{project.slug}/logs?live=1&day=1999-01-01")
    assert resp.status_code == 200

    expected = log_view.gen_day_to_date(
        log_view.parse_gen_day("1999-01-01")
    )
    assert seen["gen_day"] == log_view.parse_gen_day("1999-01-01")
    assert expected in resp.text


def test_unknown_level_falls_back_to_error(admin_client, project, doris_instance, monkeypatch):
    seen: dict[str, object] = {}

    def _capture(*args, **kwargs):
        seen.update(kwargs)
        return _ok_payload()

    monkeypatch.setattr(routes_logs, "collect", _capture)
    admin_client.get(f"/projects/{project.slug}/logs?live=1&level=%27%3B%20DROP")
    assert seen["level"] == "ERROR"


def test_cursor_defaults_and_validation():
    """非法游标一律回退"次日零点 + 2^62"，不把脏值送进 SQL 参数。"""
    default = routes_logs._default_cursor(20261113)
    assert default[0] == "2026-11-14 00:00:00.000"
    assert default[1] == 1 << 62

    assert routes_logs._resolve_cursor(20261113, "", "") == default
    assert routes_logs._resolve_cursor(20261113, "not-a-time", "123") == default
    assert routes_logs._resolve_cursor(20261113, "2026-11-13 10:00:00", "abc") == default
    assert routes_logs._resolve_cursor(20261113, "2026-11-13 10:00:00.123", "42") == (
        "2026-11-13 10:00:00.123",
        42,
    )


def test_keyword_switches_to_search_query(admin_client, project, doris_instance, monkeypatch):
    """有关键词时走 `log.search`（倒排索引），无关键词时走 `log.detail`。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/logs?live=1&keyword=mallId%20timeout")
    assert resp.status_code == 200
    assert 'value="mallId timeout"' in resp.text
    assert "关键词" in resp.text


def test_auto_refresh_only_after_load(admin_client, project, doris_instance, monkeypatch):
    """`auto` 只在 live=1 时生效；首屏带 auto 也不能把页面变成自动查库。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())

    first = admin_client.get(f"/projects/{project.slug}/logs?auto=30")
    assert "http-equiv" not in first.text

    loaded = admin_client.get(f"/projects/{project.slug}/logs?live=1&auto=30")
    assert 'content="30"' in loaded.text


# ---------------------------------------------------------------- 首屏快照通道（2026-11-13）


def _seed_snapshot(slug: str, *, gen_day: int | None = None, error: int = 784,
                   total: int = 827876, instance_id: str = "inst-1") -> None:
    """造一轮已完成巡检 + 一条日志错误快照（走真实的 DAO 落库路径）。"""
    import json

    from iims_server.dao import log_snapshot

    day = gen_day or log_view.today_gen_day()
    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "INSERT OR IGNORE INTO user(username, password_json, created_at)"
            " VALUES ('admin', '{}', '2026-11-13T00:00:00')"
        )
        conn.execute(
            "INSERT INTO inspection_run(id, project_slug, kind, triggered_by,"
            " started_at, finished_at, status)"
            " VALUES (901, ?, 'db', 'admin',"
            " '2026-11-13T10:00:00', '2026-11-13T10:01:00', 'ok')",
            (slug,),
        )
        detail = json.dumps(
            {"instance": {"id": instance_id, "kind": "doris"}, "log_errors": [{
                "gen_day": str(day), "tenant_id": 1,
                "total_count": total, "error_count": error, "warn_count": 43,
                "error_rate": None, "affected_apps": 46,
                "reasons": [{"reason": "Call API failure: <UUID> timeout", "count": 300,
                             "first_seen": "", "last_seen": "2026-11-13 09:00:00",
                             "sample_source": "com.a.b"}],
            }]},
            ensure_ascii=False,
        )
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
            " elapsed_ms, detail_json) VALUES (901, 'db', 1, 'prod-doris', 'prod', 'ok', 100, ?)",
            (detail,),
        )
        log_snapshot.archive_log_errors(901, slug, conn)
    finally:
        conn.close()


def test_first_paint_shows_snapshot_when_available(
    admin_client, project, doris_instance, monkeypatch
):
    """首屏快照通道：当天有快照 → 直接渲染数字，一次 `collect` 都不调。"""

    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("快照通道不应该查询 Doris")

    monkeypatch.setattr(routes_logs, "collect", _boom)
    monkeypatch.setattr(routes_logs.log_query, "fetch", _boom)
    _seed_snapshot(project.slug)

    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert "巡检快照" in resp.text                     # 来源徽标
    assert "784" in resp.text                          # KPI 出真数字
    assert "827,876" in resp.text                      # 千分位
    assert "Call API failure" in resp.text             # 原因 Top 来自快照
    # 快照通道没有这三块——整块隐藏，而不是渲染空壳（断言用 h2 标题全文，
    # 横幅里的"趋势 / 失败 API / 明细"字样不算区块）
    assert "错误趋势 · 按小时" not in resp.text
    assert "失败 API Top" not in resp.text
    assert "错误明细</h2>" not in resp.text
    # 「载入实时数据」仍在——看趋势/明细的后路


def test_first_paint_skips_snapshot_on_filter_mismatch(
    admin_client, project, doris_instance, monkeypatch
):
    """快照按默认租户 + ERROR 采集：筛选口径对不上就退回 not_loaded，不给错口径的数字。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    _seed_snapshot(project.slug)
    resp = admin_client.get(f"/projects/{project.slug}/logs?tenant=2")
    assert resp.status_code == 200
    assert "以上数字来自" not in resp.text
    assert "载入实时数据" in resp.text


def test_first_paint_without_snapshot_says_so(
    admin_client, project, doris_instance, monkeypatch
):
    """当天没有快照 → not_loaded + 指路文案；collect 被调即红（仍不查库）。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("首屏不查库")))
    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert "当天还没有可用的日志快照" in resp.text
    assert "载入实时数据" in resp.text


def test_snapshot_with_unavailable_counts_says_not_loaded(
    admin_client, project, doris_instance, monkeypatch
):
    """快照在但计数字段全 NULL（该轮采集失败）→ not_loaded，不冒充 0。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("首屏不查库")))
    import json as _json

    from iims_server.dao import log_snapshot as _snap

    conn = db.connect(paths.db_file())
    try:
        conn.execute(
            "INSERT OR IGNORE INTO user(username, password_json, created_at)"
            " VALUES ('admin', '{}', '2026-11-13T00:00:00')"
        )
        conn.execute(
            "INSERT INTO inspection_run(id, project_slug, kind, triggered_by,"
            " started_at, finished_at, status)"
            " VALUES (902, ?, 'db', 'admin',"
            " '2026-11-13T11:00:00', '2026-11-13T11:01:00', 'ok')",
            (project.slug,),
        )
        detail = _json.dumps({"instance": {"id": "inst-1", "kind": "doris"}, "log_errors": [{
            "gen_day": str(log_view.today_gen_day()), "tenant_id": 1,
            "total_count": None, "error_count": None, "warn_count": None,
            "error_rate": None, "affected_apps": None, "reasons": [],
        }]})
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict,"
            " elapsed_ms, detail_json) VALUES (902, 'db', 1, 'prod-doris', 'prod', 'ok', 100, ?)",
            (detail,),
        )
        _snap.archive_log_errors(902, project.slug, conn)
    finally:
        conn.close()

    resp = admin_client.get(f"/projects/{project.slug}/logs")
    assert resp.status_code == 200
    assert "以上数字来自" not in resp.text
    assert "摘要不可得" in resp.text


# ---------------------------------------------------------------- 应用 / 日内时间段筛选（2026-11-20）

def _patch_collect_pipeline(monkeypatch, calls, *, summary_total=10):
    """让 `collect()` 离线跑通：假实例解密 + 假池 + 捕获参数的假 fetch。

    与 HTTP 层 monkeypatch `collect` 不同：这一组用例要验证的是 collect **内部**
    把筛选值送进每条 SQL 参数的管道，所以沉到 fetch 这一层截。
    `summary_total=0` 时走空态分支（补查 `log.recent`）。
    """
    from iims_server.log_query import QueryOutcome

    def _fetch(name, *, pool, params):
        calls.append((name, dict(params)))
        if name == "log.summary":
            return QueryOutcome(
                "ok",
                rows=({
                    "total": summary_total, "error_cnt": 4, "warn_cnt": 1, "error_sources": 2,
                },),
                columns=("total", "error_cnt", "warn_cnt", "error_sources"),
            )
        if name == "log.sources":
            return QueryOutcome(
                "ok",
                rows=({"source": "demo-pos", "cnt": 3}, {"source": "demo-member", "cnt": 1}),
                columns=("source", "cnt"),
            )
        return QueryOutcome("empty")

    monkeypatch.setattr(routes_logs, "_core_instance", lambda row, slug: (object(), ""))
    monkeypatch.setattr(routes_logs.log_query, "pool_for", lambda core, **kw: object())
    monkeypatch.setattr(routes_logs.log_query, "fetch", _fetch)


def test_source_filter_flows_into_every_page_query(project, doris_instance, monkeypatch):
    """应用筛选进所有页面查询的参数；log.sources 是下拉数据源，刻意不带（列全部应用）。"""
    calls: list[tuple[str, dict]] = []
    _patch_collect_pipeline(monkeypatch, calls)
    payload = routes_logs.collect(
        project, doris_instance,
        gen_day=20261120, level="ERROR", tenant_id=1, source="demo-pos",
    )
    by_name: dict[str, list[dict]] = {}
    for name, params in calls:
        by_name.setdefault(name, []).append(params)
    for name in ("log.summary", "log.hourly", "log.reasons", "log.apis", "log.detail"):
        assert by_name[name][0]["source"] == "demo-pos", f"{name} 缺 source 参数"
    assert "source" not in by_name["log.sources"][0]
    assert payload["sources"] == [
        {"source": "demo-pos", "cnt": 3},
        {"source": "demo-member", "cnt": 1},
    ]


def test_source_filter_flows_into_recent_hint_query(project, doris_instance, monkeypatch):
    """空态分支补查的「近 7 天」也按该应用口径（"该应用近 7 天有 N 条"）。"""
    calls: list[tuple[str, dict]] = []
    _patch_collect_pipeline(monkeypatch, calls, summary_total=0)
    payload = routes_logs.collect(
        project, doris_instance,
        gen_day=20261120, level="ERROR", tenant_id=1, source="demo-pos",
    )
    assert payload["state"] == "empty"
    recent = next(params for name, params in calls if name == "log.recent")
    assert recent["source"] == "demo-pos"
    # 空态也带应用候选，用户能换个应用再查
    assert payload["sources"][0]["source"] == "demo-pos"


def test_time_range_bounds_reach_sql_params(project, doris_instance, monkeypatch):
    """时间段换算成当天完整时间进参数；「到 12:30」分钟粒度含整个 12:30（to=12:31:00）。"""
    calls: list[tuple[str, dict]] = []
    _patch_collect_pipeline(monkeypatch, calls)
    routes_logs.collect(
        project, doris_instance,
        gen_day=20261120, level="ERROR", tenant_id=1,
        from_time="08:00", to_time="12:30",
    )
    summary = next(params for name, params in calls if name == "log.summary")
    assert summary["from_time"] == "2026-11-20 08:00:00"
    assert summary["to_time"] == "2026-11-20 12:31:00"


def test_invalid_time_falls_back_to_full_day(project, doris_instance, monkeypatch):
    """非法时间段当"没填"：回退全天边界，不把脏值送进 SQL 参数。"""
    calls: list[tuple[str, dict]] = []
    _patch_collect_pipeline(monkeypatch, calls)
    routes_logs.collect(
        project, doris_instance,
        gen_day=20261120, level="ERROR", tenant_id=1, from_time="99:99",
    )
    summary = next(params for name, params in calls if name == "log.summary")
    assert summary["from_time"] == "2026-11-20 00:00:00"
    assert summary["to_time"] == "2026-11-21 00:00:00"


def test_first_paint_skips_snapshot_on_source_or_time_filter(
    admin_client, project, doris_instance, monkeypatch
):
    """快照按「默认租户 + ERROR + 全天 + 全部应用」采集：设了应用/时间段不给快照数字。"""
    monkeypatch.setattr(
        routes_logs, "collect", lambda *a, **k: (_ for _ in ()).throw(AssertionError("首屏不查库"))
    )
    _seed_snapshot(project.slug)
    for query in ("source=demo-pos", "from_time=08:00", "to_time=12:30"):
        resp = admin_client.get(f"/projects/{project.slug}/logs?{query}")
        assert resp.status_code == 200
        assert "以上数字来自" not in resp.text
        assert "载入实时数据" in resp.text


def test_page_renders_source_dropdown_and_keeps_filters(
    admin_client, project, doris_instance, monkeypatch
):
    """应用下拉渲染候选与选中态；分页/切日链接（base_query）要保留筛选。"""
    payload = _ok_payload()
    payload["sources"] = [{"source": "demo-pos", "cnt": 3}, {"source": "demo-member", "cnt": 1}]
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)
    resp = admin_client.get(
        f"/projects/{project.slug}/logs?live=1&source=demo-pos&from_time=08:00&to_time=12:30"
    )
    assert resp.status_code == 200
    assert 'name="source"' in resp.text
    assert '<option value="demo-pos" selected>' in resp.text
    assert "demo-pos（3）" in resp.text
    assert 'name="from_time" value="08:00"' in resp.text
    assert 'name="to_time" value="12:30"' in resp.text
    assert "source=demo-pos" in resp.text
    assert "from_time=08%3A00" in resp.text


def test_invalid_time_inputs_render_empty(admin_client, project, doris_instance, monkeypatch):
    """URL 里塞非法时间段：输入框回落为空（= 查全天），不 500、不回显脏值。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/logs?live=1&from_time=99:99&to_time=abc")
    assert 'name="from_time" value=""' in resp.text
    assert 'name="to_time" value=""' in resp.text


# ---------------------------------------------------------------- 页内链接的分隔符（2026-11-20 真实踩坑）

def _extract_href(page_text: str, label: str) -> str:
    """从渲染出的 HTML 里抽链接并解码（Jinja 属性转义把 & 写成 &amp;，浏览器会解码，
    测试里也要 unescape 还原才是真实点击发出的 URL）。"""
    import html
    import re

    match = re.search(r'href="([^"]*)">' + label, page_text)
    assert match, f"页面上应有「{label}」链接"
    return html.unescape(match.group(1))


def test_next_page_link_is_parseable(admin_client, project, doris_instance, monkeypatch):
    """「下一页」链接 = keep + 游标：base_query 非空时追加参数必须带 &。

    曾因少分隔符拼出 `tenant=1live=1`，FastAPI 整型解析直接 422——点下一页就报错。
    """
    payload = _ok_payload()  # 自带 cursor → 渲染「下一页」
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)
    page = admin_client.get(f"/projects/{project.slug}/logs?live=1")
    assert "tenant=1live=1" not in page.text
    href = _extract_href(page.text, "下一页")
    assert "live=1" in href and "after_time=" in href
    resp = admin_client.get(href)
    assert resp.status_code == 200                     # 游标可解析，不 422


def test_load_live_button_href_is_parseable(admin_client, project, doris_instance, monkeypatch):
    """「载入实时数据」按钮的 href 要能直接打开（上线起它就拼出 tenant=1live=1，422）。"""
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: _ok_payload())
    first = admin_client.get(f"/projects/{project.slug}/logs")
    href = _extract_href(first.text, "载入实时数据")
    assert href.endswith("live=1")
    loaded = admin_client.get(href)
    assert loaded.status_code == 200
    assert "823,855" in loaded.text                    # live=1 生效（collect 已 mock 成功载荷）


def test_switch_day_link_is_parseable(admin_client, project, doris_instance, monkeypatch):
    """空态「切到那天」链接不能把 tenant 和 day 拼进同一个参数。"""
    payload = routes_logs._empty_payload(routes_logs.STATE_EMPTY)
    payload["summary"] = {
        "total": 0, "error_cnt": 0, "warn_cnt": 0, "error_sources": 0, "rate": "0.00%",
    }
    payload["recent"] = {
        "days": [], "other_total": 132, "other_days": 3,
        "best": {
            "gen_day": 20261119, "date": "2026-11-19",
            "total": 100, "error_cnt": 90, "current": False,
        },
        "has_other_data": True,
    }
    monkeypatch.setattr(routes_logs, "collect", lambda *a, **k: payload)
    page = admin_client.get(f"/projects/{project.slug}/logs?live=1")
    href = _extract_href(page.text, "切到那天")
    assert "day=2026-11-19" in href
    resp = admin_client.get(href)
    assert resp.status_code == 200                     # tenant/day 均可解析，不 422
