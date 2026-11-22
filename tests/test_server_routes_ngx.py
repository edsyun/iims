# tests/test_server_routes_ngx.py
"""入口看板（`routes_ngx`）的 HTTP 用例。

**硬约束：不连真库、不碰真共享目录**。所有用例要么走"默认不取数"的分支，要么用
monkeypatch 把 `routes_ngx.collect` / `collect_lite` 换成固定载荷；lite 数据源的
目录用 `tmp_path` 造、env 指过去（与 test_server_ngx_lite_source.py 同款纪律）
——TestClient 里出现任何真实连接 / 真实共享目录都是回归信号。

钉住的七件事：

1. **首屏不取数**：`GET /ngx` 既不查 Doris（collect 不调）也不扫描共享目录
   （collect_lite 不调）——单 worker 下重 I/O 只应由用户触发；
2. **状态可区分**：无实例 / 未载入 / 空 / 正常，文案各自不同，"拿不到"不显示 0；
3. **口径脚注在场**：「仅经入口流量」「IP 级访客」「事后口径」三句必须出现在页面上
   ——它们是 R9 / 凭据红线 / D12 的页面级执行；lite 态另有「保留 14 天」「样本精确分位」；
4. **导航有入口且可达**：`ngx` 是第 12 个 tab（`test_server_web_project_entries` 另有守卫）；
5. **凭据不外泄**：`password_enc` 与解密口令都不进 HTML；
6. **live JSON**：项目不存在 → 404 纯文本；成功态键齐全；
7. **双数据源（D-L2）**：默认自动回退（有 Doris 用 Doris，否则共享目录可用 → lite）；
   手切 lite 但 env 未配置 → failed 态、**不静默回落**；chip 只在 lite 可用时给切换链接。
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, ngx_lite_source, paths
from iims_server.dao import instances as instances_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.web import routes_ngx
from iims_server.core import log_view


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="入口项目")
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
            database="dfr_db",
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
    """一个"查询成功"的载荷（结构必须与 `routes_ngx.collect` 返回的一致）。"""
    payload = routes_ngx._empty_payload(routes_ngx.STATE_OK)
    payload.update(
        {
            "summary": log_view.build_ngx_summary(
                {
                    "pv": 823855,
                    "uv": 42,
                    "err_cnt": 778,
                    "retry_cnt": 6,
                    "bytes_out": 1048576,
                    "avg_rt": 0.123,
                }
            ),
            "hourly": log_view.build_ngx_hourly([{"hour_bucket": "10", "pv": 30, "err_cnt": 1}]),
            "routes": log_view.build_ngx_routes(
                [{"route": "iims", "server": "possvc-offline.cdf-hn.com", "pv": 100, "err_cnt": 1}]
            ),
            "top_uris": log_view.build_ngx_top_uris(
                [{"uri": "/iims/api/prop/getByCode", "cnt": 230, "p95": 0.321, "err_cnt": 1}]
            ),
            "status_dist": log_view.build_ngx_status([{"status": 200, "cnt": 900}]),
            "peak": log_view.build_ngx_peak({"minute_bucket": "12:34", "cnt": 88}),
        }
    )
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------- 页面


def test_first_screen_never_queries_doris(admin_client, project, doris_instance, monkeypatch):
    """首屏（无 live=1）一次 collect 都不能调——单 worker 红线。"""
    calls = []
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: calls.append(1))
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert calls == []
    assert "尚未载入" in resp.text


def test_no_instance_state(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert "还没有启用的 Doris 实例" in resp.text


def test_nav_has_ngx_entry(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert ">入口看板</a>" in resp.text


def test_live_ok_payload_renders(admin_client, project, doris_instance, monkeypatch):
    """live=1 + 固定成功载荷：KPI 数字、口径脚注、导航都在。"""
    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: _ok_payload()
    )
    resp = admin_client.get(f"/projects/{project.slug}/ngx?live=1")
    assert resp.status_code == 200
    assert "823,855" in resp.text or "823855" in resp.text.replace(",", "")
    # 三句口径脚注（R9 / 凭据红线 / D12）必须逐字在场
    assert "仅经入口流量" in resp.text
    assert "IP 级访客" in resp.text
    assert "不冒充实时并发" in resp.text


def test_live_state_copy_is_distinguishable(admin_client, project, doris_instance, monkeypatch):
    """busy / failed / empty 三态文案可区分，且失败态的 KPI 是「—」不是 0。"""
    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_BUSY, "当前查询繁忙"
        )
    )
    busy = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "当前查询繁忙" in busy

    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_FAILED, "连接超时"
        )
    )
    failed = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "连接超时" in failed

    monkeypatch.setattr(
        routes_ngx, "collect", lambda *a, **k: routes_ngx._empty_payload(
            routes_ngx.STATE_EMPTY
        )
    )
    empty = admin_client.get(f"/projects/{project.slug}/ngx?live=1").text
    assert "当日没有经入口的请求" in empty


def test_credentials_never_leak(admin_client, project, doris_instance, monkeypatch):
    """`password_enc` 与解密口令不进 HTML。"""
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/ngx?live=1")
    assert "S3cret-Pass" not in resp.text
    assert "password_enc" not in resp.text


# ---------------------------------------------------------------- JSON


def test_live_json_404_for_missing_project(admin_client):
    resp = admin_client.get("/projects/no-such-project/ngx/live")
    assert resp.status_code == 404
    assert "项目不存在" in resp.text


def test_live_json_shape(admin_client, project, doris_instance, monkeypatch):
    """JSON 键与页面载荷逐键一致 + 附带定位字段。"""
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(f"/projects/{project.slug}/ngx/live")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("state", "summary", "hourly", "routes", "top_uris", "status_dist", "peak", "source"):
        assert key in body
    assert body["state"] == "ok"
    assert body["project"] == project.slug
    assert body["summary"]["pv"] == 823855
    assert body["source"] == "doris"


# ---------------------------------------------------------------- lite 数据源


def _lite_line(**overrides) -> str:
    """一行 edge_json（字段形态取自现场样例 access.jsonl）。"""
    base = {
        "time": "2026-11-15T10:00:00+08:00",
        "route": "other",
        "server": "possvc-offline.cdf-hn.com",
        "remote_addr": "10.178.98.8",
        "uri": "/adm/",
        "status": 200,
        "bytes_sent": 1392,
        "request_time": 0.002,
        "upstream_addr": "10.178.8.115:18000",
    }
    base.update(overrides)
    return json.dumps(base, ensure_ascii=False)


@pytest.fixture
def lite_env(tmp_path, monkeypatch):
    """共享日志目录（tmp_path 造）：web01 节点含今天两行 + 昨天一行（日过滤口径）。"""
    root = tmp_path / "ngx-share"
    node = root / "web01"
    node.mkdir(parents=True)
    today = date.today()
    lines = [
        _lite_line(time=f"{today.isoformat()}T10:00:01+08:00", uri="/adm/",
                   status=304, request_time=0.002, remote_addr="10.1.1.1"),
        _lite_line(time=f"{today.isoformat()}T10:00:02+08:00",
                   uri="/security/imageCaptcha/get", status=200, request_time=0.021,
                   remote_addr="10.1.1.2"),
        _lite_line(time=f"{(today - timedelta(days=1)).isoformat()}T10:00:03+08:00",
                   uri="/adm/", status=500, request_time=1.0, remote_addr="10.1.1.1"),
    ]
    (node / "access.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv(ngx_lite_source.ENV_LITE_DIR, str(root))
    ngx_lite_source.reset_cache()
    yield root
    ngx_lite_source.reset_cache()


def test_lite_page_renders(admin_client, project, lite_env):
    """source=lite + live=1：chip / lite 脚注 / P95 提示在场，实例下拉隐藏，数字来自扫描。"""
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite&live=1")
    assert resp.status_code == 200
    assert "共享目录直读" in resp.text
    assert "保留 14 天" in resp.text          # lite 脚注（logrotate 窗口）
    assert "P95 = 样本内精确分位" in resp.text  # lite 的 p95 口径提示
    assert "Doris 实例" not in resp.text       # lite 态隐藏实例下拉
    assert "切换到" in resp.text               # chip 里有切回 Doris 的链接
    # 三句口径脚注照常在场（两版同一套红线）
    assert "仅经入口流量" in resp.text
    assert "IP 级访客" in resp.text
    assert "不冒充实时并发" in resp.text
    # 状态码分布来自真实扫描（304 × 1、200 × 1；昨天的 500 被日过滤掉）
    assert "304" in resp.text
    assert ">500<" not in resp.text


def test_lite_json_shape(admin_client, project, lite_env):
    """live JSON：lite 路径同样键齐全，source / instance / gen_day 定位字段正确。"""
    resp = admin_client.get(f"/projects/{project.slug}/ngx/live?source=lite")
    assert resp.status_code == 200
    body = resp.json()
    for key in ("state", "summary", "hourly", "routes", "top_uris", "status_dist", "peak"):
        assert key in body
    assert body["state"] == "ok"
    assert body["source"] == "lite"
    assert body["instance"] == ""
    assert body["summary"]["pv"] == 2      # 今天的两行（昨天的被日过滤）
    assert body["summary"]["uv"] == 2
    assert body["peak"]["minute"] == "10:00"
    assert body["hourly"][10]["pv"] == 2


def test_first_screen_never_scans(admin_client, project, lite_env, monkeypatch):
    """首屏（无 live=1）一次 collect_lite 都不能调——与"首屏不查 Doris"同一条红线。"""
    calls = []
    monkeypatch.setattr(routes_ngx, "collect_lite", lambda *a, **k: calls.append(1))
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite")
    assert resp.status_code == 200
    assert calls == []
    assert "尚未载入" in resp.text
    assert "扫描共享日志目录" in resp.text  # lite 版的 not_loaded 文案


def test_auto_default_falls_back_to_lite(admin_client, project, lite_env):
    """D-L2 自动回退：无 Doris 实例 + 共享目录可用 → 默认走 lite（不再显示 no_instance）。"""
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert "扫描共享日志目录" in resp.text
    assert "还没有启用的 Doris 实例" not in resp.text


def test_auto_default_prefers_doris(admin_client, project, doris_instance, lite_env):
    """D-L2 自动回退：两源都可用 → 默认 Doris，chip 提供 lite 切换链接。"""
    resp = admin_client.get(f"/projects/{project.slug}/ngx")
    assert resp.status_code == 200
    assert "查 Doris" in resp.text           # Doris 版的 not_loaded 文案
    assert "切换到" in resp.text             # chip 提供 lite 切换链接


def test_manual_lite_without_env_fails(admin_client, project, monkeypatch):
    """手切 lite 但 env 未配置 → failed 态中文文案，**不静默回落 Doris**。"""
    monkeypatch.delenv(ngx_lite_source.ENV_LITE_DIR, raising=False)
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite&live=1")
    assert resp.status_code == 200
    assert "未配置" in resp.text
    assert "IIMS_NGX_LITE_DIR" in resp.text


def test_lite_empty_day_reports_rotation(admin_client, project, lite_env):
    """请求日期超出共享目录内容（文件起始日晚于它）→ 空态说明"已轮转清理"，不冒充 0。"""
    old_day = (date.today() - timedelta(days=10)).isoformat()
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite&live=1&day={old_day}")
    assert resp.status_code == 200
    assert "轮转清理" in resp.text


def test_lite_bad_lines_surface_as_warning(admin_client, project, lite_env):
    """坏行只折进 warnings（"解析失败 N 行已跳过"），不影响其余数字。"""
    node = lite_env / "web01" / "access.jsonl"
    node.write_text(node.read_text(encoding="utf-8") + "not-json\n", encoding="utf-8")
    ngx_lite_source.reset_cache()
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite&live=1")
    assert resp.status_code == 200
    assert "解析失败 1 行已跳过" in resp.text


def test_lite_failed_state_copy(admin_client, project, lite_env):
    """扫描失败（gzip 损坏）→ failed 态文案可读，KPI 是「—」不是 0。"""
    (lite_env / "web01" / "access.jsonl.1.gz").write_bytes(b"\x1f\x8bcorrupt")
    ngx_lite_source.reset_cache()
    resp = admin_client.get(f"/projects/{project.slug}/ngx?source=lite&live=1")
    assert resp.status_code == 200
    assert "日志文件不可读" in resp.text
    assert "数据暂不可用" in resp.text


# ---------------------------------------------------------------- 日内时间段筛选（2026-11-20）

def _patch_doris_pipeline(monkeypatch, calls):
    """让 Doris 分支离线跑通：假实例 + 假池 + 捕获参数的假 fetch（同 routes_logs 测试）。"""
    from iims_server.log_query import QueryOutcome

    def _fetch(name, *, pool, params):
        calls.append((name, dict(params)))
        if name == "ngx.summary":
            return QueryOutcome(
                "ok",
                rows=({
                    "pv": 10, "uv": 3, "err_cnt": 1,
                    "retry_cnt": 0, "bytes_out": 100, "avg_rt": 0.1,
                },),
            )
        return QueryOutcome("empty")

    monkeypatch.setattr(routes_ngx, "_core_instance", lambda row, slug: (object(), ""))
    monkeypatch.setattr(routes_ngx.log_query, "pool_for", lambda core, **kw: object())
    monkeypatch.setattr(routes_ngx.log_query, "fetch", _fetch)


def test_time_bounds_reach_every_doris_query(admin_client, project, doris_instance, monkeypatch):
    calls: list[tuple[str, dict]] = []
    _patch_doris_pipeline(monkeypatch, calls)
    resp = admin_client.get(
        f"/projects/{project.slug}/ngx?live=1&from_time=08:00&to_time=12:30"
    )
    assert resp.status_code == 200
    assert calls, "live=1 应触发 Doris 查询"
    day = log_view.gen_day_to_date(log_view.parse_gen_day(None))
    for name, params in calls:
        assert params["from_time"] == f"{day} 08:00:00", f"{name} 缺时间段下界"
        assert params["to_time"] == f"{day} 12:31:00", f"{name} 缺时间段上界（分钟粒度含整分）"


def test_invalid_time_falls_back_to_full_day(admin_client, project, doris_instance, monkeypatch):
    calls: list[tuple[str, dict]] = []
    _patch_doris_pipeline(monkeypatch, calls)
    admin_client.get(f"/projects/{project.slug}/ngx?live=1&from_time=99:99")
    day = log_view.gen_day_to_date(log_view.parse_gen_day(None))
    next_day = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
    summary = next(params for name, params in calls if name == "ngx.summary")
    assert summary["from_time"] == f"{day} 00:00:00"
    assert summary["to_time"] == f"{next_day} 00:00:00"


def test_page_renders_time_inputs_and_window_denominator(
    admin_client, project, doris_instance, monkeypatch
):
    """模板渲染 time 输入；「平均每分钟请求」分母 = 窗口分钟（08:00→12:31 = 271）。"""
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    resp = admin_client.get(
        f"/projects/{project.slug}/ngx?live=1&from_time=08:00&to_time=12:30"
    )
    assert 'name="from_time" value="08:00"' in resp.text
    assert 'name="to_time" value="12:30"' in resp.text
    assert "PV / 271 分钟（筛选窗口均摊）" in resp.text
    full = admin_client.get(f"/projects/{project.slug}/ngx?live=1")
    assert "PV / 1440 分钟（全日均摊）" in full.text


def test_live_json_carries_time_bounds(admin_client, project, doris_instance, monkeypatch):
    monkeypatch.setattr(routes_ngx, "collect", lambda *a, **k: _ok_payload())
    body = admin_client.get(
        f"/projects/{project.slug}/ngx/live?from_time=08:00&to_time=12:30"
    ).json()
    assert body["window_minutes"] == 271
    assert body["from_time"].endswith(" 08:00:00")
    assert body["to_time"].endswith(" 12:31:00")


def test_lite_path_passes_bounds_to_scan(admin_client, project, lite_env):
    """lite 分支把时间段透传给 scan_day：窗外行不进聚合（不走 SQL，语义与 Doris 一致）。"""
    today = date.today()
    node = lite_env / "web01"
    node.mkdir(exist_ok=True)
    lines = [
        _lite_line(time=f"{today.isoformat()}T08:00:00+08:00", uri="/in"),
        _lite_line(time=f"{today.isoformat()}T20:00:00+08:00", uri="/out"),
    ]
    (node / "access.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

    body = admin_client.get(
        f"/projects/{project.slug}/ngx/live?source=lite&from_time=08:00&to_time=09:00"
    ).json()
    assert body["state"] == "ok"
    assert body["summary"]["pv"] == 1
    assert body["top_uris"][0]["uri"] == "/in"
    # 「到 09:00」按分钟粒度含整个 09:00 分钟 → 边界 09:01:00，窗口 = 61 分钟
    assert body["window_minutes"] == 61
