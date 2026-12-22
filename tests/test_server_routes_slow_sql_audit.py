# tests/test_server_routes_slow_sql_audit.py
"""慢 SQL「实时审计」页（`routes_slow_sql` 的 `/slow-sql/audit`）HTTP 用例。

**硬约束：不连真库**。所有用例都走"首屏不查"或 monkeypatch `collect_audit` 的分支。

钉住的六件事：

1. **路由不被 `/{instance_id}` 吞掉**：`/slow-sql/audit` 必须先匹配到审计页，
   否则会被详情路由当成实例 UUID（校验不过 → 404）；
2. **首屏不查库**：`collect_audit` 一次都不能调；
3. **四种"没有数字"的原因可分**：无实例 / 未载入 / 审计未开 / 查询失败，文案各不相同，
   且都不显示 0；只有 `empty`（查询成功且确实 0 条）才显示 0；
4. **阈值与窗口被收窄**：`min_ms=1` 夹到 100，`range=999d` 回默认；
5. **凭据与敏感字面量不外泄**：`password_enc`、明文口令、语句里的口令都打码；
6. **JSON 与页面同一套状态判定**：不带 `live=1` 时返回 `not_loaded` 且**没有副作用**。
"""

from __future__ import annotations

from datetime import datetime

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import slow_audit_view
from iims_server import db, paths
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.web import routes_slow_sql


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="慢SQL审计项目")
    finally:
        conn.close()


@pytest.fixture
def doris_instance(server_app, project):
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


# ---------------------------------------------------------------- 载荷


def _ok_payload(window):
    payload = routes_slow_sql._audit_payload(routes_slow_sql.STATE_OK, "", window)
    payload.update(
        {
            "summary": slow_audit_view.build_summary(
                {
                    "total": 132,
                    "max_ms": 2648,
                    "avg_ms": 1100,
                    "scan_rows": 5_709_000_000,
                    "dbs": 2,
                    "clients": 1,
                }
            ),
            "top": slow_audit_view.build_top(
                [
                    {
                        "group_key": "hash-1",
                        "db": "demo_db",
                        "sql_template": "select * from log_record where content like %s",
                        "exec_count": 129,
                        "max_ms": 2648,
                        "avg_ms": 1100,
                        "scan_rows": 5_700_000_000,
                        "client_ip": "203.0.113.34",
                        "first_seen": datetime(2026, 11, 9, 1, 2, 3),
                        "last_seen": datetime(2026, 11, 9, 2, 3, 4),
                    }
                ],
                total=132,
            ),
            "trend": slow_audit_view.build_trend(
                [{"day": window["to_day"].isoformat(), "cnt": 129}], window
            ),
            "detail": slow_audit_view.build_detail(
                [
                    {
                        "time": datetime(2026, 11, 9, 1, 2, 3),
                        "query_time": 2648,
                        "db": "demo_db",
                        "user": "root",
                        "client_ip": "203.0.113.34",
                        "stmt_brief": "select * from t where password='hunter2hunter2'",
                    }
                ]
            ),
            "cursor": "2026-11-09 01:02:03",
            "elapsed_ms": 280,
            "cached": False,
        }
    )
    return payload


def _patch_collect(monkeypatch, builder=_ok_payload):
    """把取数换掉，同时记录调用参数（用于断言阈值/窗口/游标的收窄）。"""
    calls: list[dict] = []

    def fake(project, row, *, window, min_ms, after_time="", limit=0):
        calls.append(
            {
                "window": window,
                "min_ms": min_ms,
                "after_time": after_time,
                "limit": limit,
                "instance": row.name,
            }
        )
        return builder(window)

    monkeypatch.setattr(routes_slow_sql, "collect_audit", fake)
    return calls


# ---------------------------------------------------------------- 路由 / 权限


def test_audit_page_requires_login(server_client, project):
    resp = server_client.get(
        f"/projects/{project.slug}/slow-sql/audit", follow_redirects=False
    )
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/login")


def test_audit_page_denies_user_without_grant(server_client, login, server_user, project):
    _, password = server_user
    login("alice", password)
    assert server_client.get(f"/projects/{project.slug}/slow-sql/audit").status_code == 404


def test_audit_page_404_for_unknown_project(admin_client):
    assert admin_client.get("/projects/no-such-project/slow-sql/audit").status_code == 404


def test_audit_route_is_not_swallowed_by_instance_detail(admin_client, project):
    """`audit` 不能被 `/slow-sql/{instance_id}` 当成实例 UUID 吞掉（那会 404）。"""
    resp = admin_client.get(f"/projects/{project.slug}/slow-sql/audit")
    assert resp.status_code == 200
    assert "实时审计" in resp.text
    # 详情页的标题不该出现——出现即说明匹配错了路由
    assert "慢 SQL 实例详情" not in resp.text


def test_subnav_links_both_channels(admin_client, project):
    """历史页与审计页互相可达（页签不能只在一边有），且当前页有自己的 `aria-current`。"""
    history = admin_client.get(f"/projects/{project.slug}/slow-sql")
    assert history.status_code == 200
    assert f'href="/projects/{project.slug}/slow-sql/audit"' in history.text

    audit = admin_client.get(f"/projects/{project.slug}/slow-sql/audit")
    assert audit.status_code == 200
    assert f'href="/projects/{project.slug}/slow-sql"' in audit.text
    # 高亮落在「实时审计」上，而不是「历史采集」——两个页签共用一套样式，写错就分不出当前页
    assert 'aria-current="page">实时审计' in audit.text
    assert 'aria-current="page">历史采集' not in audit.text


# ---------------------------------------------------------------- 首屏不查库


def test_first_paint_does_not_touch_doris(admin_client, project, doris_instance, monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("首屏不应该查询 Doris")

    monkeypatch.setattr(routes_slow_sql, "collect_audit", _boom)
    monkeypatch.setattr(routes_slow_sql.log_query, "fetch", _boom)

    resp = admin_client.get(f"/projects/{project.slug}/slow-sql/audit")
    assert resp.status_code == 200
    assert "载入实时数据" in resp.text
    assert "尚未载入" in resp.text
    assert "57.09 亿" not in resp.text  # 一个数字都不许有


def test_first_paint_without_doris_instance(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/slow-sql/audit")
    assert resp.status_code == 200
    assert "还没有启用的 Doris 实例" in resp.text
    assert f"/projects/{project.slug}/instances" in resp.text


# ---------------------------------------------------------------- 状态


def test_audit_off_shows_no_numbers(admin_client, project, doris_instance, monkeypatch):
    """审计没开 → 一个数字都不显示，且明说"审计未开启"（不是"没有慢 SQL"）。"""
    payload = routes_slow_sql._audit_payload(
        routes_slow_sql.STATE_AUDIT_OFF,
        "审计日志未开启：Doris 的 audit plugin 没启用，这里查不到任何慢 SQL。",
        slow_audit_view.range_window("today"),
    )
    monkeypatch.setattr(routes_slow_sql, "collect_audit", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "审计日志未开启" in text
    # 五个 KPI 全部「—」：审计没开时**一个数字都不许出现**（0 会被读成"没有慢 SQL"）
    assert text.count("—") >= 4


def test_failed_state_shows_dash_not_zero(admin_client, project, doris_instance, monkeypatch):
    payload = routes_slow_sql._audit_payload(
        routes_slow_sql.STATE_FAILED,
        "查询超时（>3s），请缩小时间范围后重试",
        slow_audit_view.range_window("today"),
    )
    monkeypatch.setattr(routes_slow_sql, "collect_audit", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "查询超时" in text
    assert "不显示 0" in text


def test_busy_state_shows_dash_not_zero(admin_client, project, doris_instance, monkeypatch):
    payload = routes_slow_sql._audit_payload(
        routes_slow_sql.STATE_BUSY, "当前查询繁忙，请稍后重试", slow_audit_view.range_window("today")
    )
    monkeypatch.setattr(routes_slow_sql, "collect_audit", lambda *a, **k: payload)

    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "当前查询繁忙" in text
    assert "不是" in text  # "这不是数据为空"


def test_empty_state_shows_real_zero_and_hint(admin_client, project, doris_instance, monkeypatch):
    """`empty` 是**查询成功且确实 0 条**，所以这里显示 0 是对的，并给出下一步。"""
    window = slow_audit_view.range_window("today")

    def builder(_window):
        payload = routes_slow_sql._audit_payload(routes_slow_sql.STATE_EMPTY, "", window)
        payload["summary"] = slow_audit_view.build_summary(
            {"total": 0, "max_ms": 0, "avg_ms": 0, "scan_rows": 0, "dbs": 0, "clients": 0}
        )
        return payload

    _patch_collect(monkeypatch, builder)
    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "查询是成功的，这个 0 是真值" in text
    assert "阈值调到 500ms" in text
    assert "历史采集" in text  # 提醒两个口径不必一致


def test_ok_state_renders_all_blocks(admin_client, project, doris_instance, monkeypatch):
    _patch_collect(monkeypatch)
    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text

    assert "132" in text                 # 条数
    assert "2.6s" in text                # 最慢
    assert "57.09 亿" in text            # 扫描行数
    assert "慢 SQL 按天分布" in text
    assert "203.0.113.34" in text       # 客户端
    assert "97.73%" in text              # 占比 = 129 / 132
    assert "下一页" in text              # 有游标就应出现翻页入口


def test_detail_statement_is_masked(admin_client, project, doris_instance, monkeypatch):
    _patch_collect(monkeypatch)
    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "hunter2hunter2" not in text
    # Jinja2 自动转义把 `'` 变成 `&#39;`，断言要按页面实际形态写
    assert "password=&#39;h***&#39;" in text


def test_credentials_never_reach_the_page(admin_client, project, doris_instance, monkeypatch):
    _patch_collect(monkeypatch)
    text = admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1").text
    assert "password_enc" not in text
    assert "S3cret-Pass" not in text
    assert doris_instance.password_enc not in text


# ---------------------------------------------------------------- 入参收窄


def test_min_ms_is_clamped(admin_client, project, doris_instance, monkeypatch):
    calls = _patch_collect(monkeypatch)
    admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1&min_ms=1")
    assert calls[0]["min_ms"] == slow_audit_view.MIN_MS_FLOOR

    admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1&min_ms=999999")
    assert calls[1]["min_ms"] == slow_audit_view.MIN_MS_CEIL


def test_bad_range_falls_back(admin_client, project, doris_instance, monkeypatch):
    calls = _patch_collect(monkeypatch)
    admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1&range=999d")
    assert calls[0]["window"]["range"] == slow_audit_view.DEFAULT_RANGE


def test_illegal_cursor_falls_back_to_window_end(admin_client, project, doris_instance, monkeypatch):
    """游标是用户可控字符串且进 SQL：非法形态必须回退，而不是送进参数让 Doris 报错。"""
    calls = _patch_collect(monkeypatch)
    admin_client.get(f"/projects/{project.slug}/slow-sql/audit?live=1&after_time=not-a-date")
    window = calls[0]["window"]
    assert routes_slow_sql._audit_cursor("not-a-date", window) == window["to_time"]
    assert routes_slow_sql._audit_cursor("", window) == window["to_time"]
    assert routes_slow_sql._audit_cursor("2026-11-09 01:02:03", window) == "2026-11-09 01:02:03"
    # 毫秒/微秒形态也要收
    assert routes_slow_sql._audit_cursor("2026-11-09 01:02:03.123", window) == (
        "2026-11-09 01:02:03.123"
    )


def test_legal_cursor_passes_through(admin_client, project, doris_instance, monkeypatch):
    calls = _patch_collect(monkeypatch)
    admin_client.get(
        f"/projects/{project.slug}/slow-sql/audit?live=1&after_time=2026-11-09 01:02:03"
    )
    assert calls[0]["after_time"] == "2026-11-09 01:02:03"


# ---------------------------------------------------------------- JSON


def test_audit_json_without_live_is_not_loaded_and_side_effect_free(
    admin_client, project, doris_instance, monkeypatch
):
    def _boom(*args, **kwargs):  # pragma: no cover
        raise AssertionError("不带 live=1 的 JSON 不许查库")

    monkeypatch.setattr(routes_slow_sql, "collect_audit", _boom)

    body = admin_client.get(f"/projects/{project.slug}/slow-sql/audit.json").json()
    assert body["state"] == "not_loaded"
    assert body["summary"] is None
    assert body["detail"] == []
    # 窗口信息即使没查库也要给出来（脚本要先知道"我将会查哪一段"）
    assert body["range"] == "today"
    assert body["from_time"] and body["to_time"]
    assert body["min_ms"] == slow_audit_view.DEFAULT_MIN_MS


def test_audit_json_ok_shape(admin_client, project, doris_instance, monkeypatch):
    _patch_collect(monkeypatch)
    body = admin_client.get(f"/projects/{project.slug}/slow-sql/audit.json?live=1").json()
    assert body["state"] == "ok"
    assert body["summary"]["total"] == 132
    assert body["top"][0]["exec_count"] == 129
    assert body["detail"][0]["query_ms"] == 2648.0
    assert body["cursor"] == "2026-11-09 01:02:03"
    assert body["instance_id"] == doris_instance.id
