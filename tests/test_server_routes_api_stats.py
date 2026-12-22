# tests/test_server_routes_api_stats.py
"""接口调用分析看板（`routes_api_stats`）的离线 HTTP 用例。

**硬约束：不连真实 Doris**。页面只读 SQLite 聚合表（造数走 DAO），手动补算用
monkeypatch 换掉 `api_call_stats.collect_and_store`——TestClient 里出现任何真实
连接都是回归信号。

钉住的八件事：

1. **首屏零 Doris**：GET 页面连 collect_and_store 都不调（数据在本地聚合表）；
2. **默认日期 = 最近一个已聚合日**（不是今天）；
3. **排名只排有路径接口**：空路径组（40%+）不进表，只出现在汇总提示；
4. **口径脚注逐字在场**（页面契约）：仅统计 Call API / p95 近似分位 / 两类失败信号互补；
5. **导航有入口**：`接口调用分析` 是第 14 个 tab（entries 守卫另有专项）；
6. **手动补算**：csrf 齐 → 303 + flash + 审计行（user_id/ip 凑齐）；无 csrf → 400；
7. **权限矩阵**：viewer 可读、写路由 404（与 cmdb/todos 同款）；
8. **补算失败折成中文 flash**，绝不 500。
"""

from __future__ import annotations

import pytest

from iims_server import api_call_stats, db, paths
from iims_server.dao import audit as audit_dao
from iims_server.dao import instances as instances_dao
from iims_server.dao import log_api_daily as log_api_daily_dao
from iims_server.dao import memberships as memberships_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.core import log_view
from tests.conftest import extract_csrf

pytest.importorskip("fastapi")
pytest.importorskip("httpx")


@pytest.fixture(autouse=True)
def _freeze_log_view_today(monkeypatch):
    """把 ``log_view`` 的「今天」固定在 2026-11-20。

    用例按 2026-11-16 写死聚合日期；``parse_gen_day`` 会把日期夹到
    ``[今天-30天, 今天]``，不冻结的话真实日期一过窗口断言就会失败。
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
        return projects_dao.create(all_scope(), conn, name="接口分析项目")
    finally:
        conn.close()


@pytest.fixture
def doris_instance(server_app, project):
    """项目下的一台 Doris 实例（口令真加密，但用例从不真正连它）。"""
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


@pytest.fixture
def admin_client(server_client, login, server_admin):
    _, password = server_admin
    assert login("root", password).status_code in (200, 303)
    return server_client


@pytest.fixture
def viewer_client(server_client, login, server_user, project):
    """viewer 角色（对该项目有授权）：能看不能补算。"""
    user, password = server_user
    conn = db.connect(paths.db_file())
    try:
        memberships_dao.grant(
            conn, user_id=user.id, project_id=project.slug, role_code="viewer"
        )
    finally:
        conn.close()
    assert login("alice", password).status_code in (200, 303)
    return server_client


#: 生产对账锚点的子集（形态与 docs/_archive/2026-12-21-process/prompts/2026-11-17-api-call-stats-prompt.md 一致）。
_SEEDED_CALL_ROWS = [
    {"api": "/public/jobExecuteRecord/updateStatus", "source": "demo-job",
     "call_cnt": 114371, "avg_ms": 40.5, "p95_ms": 140.0, "err_cnt": 0, "failure_cnt": 0},
    {"api": "/posApi/hxInvoice/qrcode", "source": "demo-pos",
     "call_cnt": 795, "avg_ms": 13.3, "p95_ms": 32.0, "err_cnt": 530, "failure_cnt": 0},
    {"api": "", "source": "demo-product",
     "call_cnt": 374015, "avg_ms": 4.1, "p95_ms": 12.0, "err_cnt": 0, "failure_cnt": 0},
]
_SEEDED_FAILURE_ROWS = [
    {"api": "/public/prop/getByCode", "source": "demo-security",
     "call_cnt": 0, "avg_ms": None, "p95_ms": None, "err_cnt": 0, "failure_cnt": 631},
]


def _seed(slug: str, gen_day: int = 20261116) -> None:
    conn = db.connect(paths.db_file())
    try:
        log_api_daily_dao.replace_day(
            all_scope(), conn, slug, gen_day, instance_id="inst-1",
            rows=_SEEDED_CALL_ROWS + _SEEDED_FAILURE_ROWS,
        )
    finally:
        conn.close()


# ---------------------------------------------------------------- 页面


def test_first_screen_never_touches_doris(admin_client, project, doris_instance, monkeypatch):
    """首屏零 Doris：collect_and_store 一次都不调（数据在本地聚合表）。"""
    calls = []
    monkeypatch.setattr(api_call_stats, "collect_and_store", lambda *a, **k: calls.append(1))
    resp = admin_client.get(f"/projects/{project.slug}/api-stats")
    assert resp.status_code == 200
    assert calls == []
    assert "还没有聚合数据" in resp.text


def test_nav_has_api_stats_entry(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/api-stats")
    assert resp.status_code == 200
    assert ">接口调用分析</a>" in resp.text


def test_page_renders_ranking_and_footnotes(admin_client, project):
    _seed(project.slug)
    resp = admin_client.get(f"/projects/{project.slug}/api-stats?day=2026-11-16")
    assert resp.status_code == 200
    # 排名表：有路径接口在场、按调用量倒序
    assert "/public/jobExecuteRecord/updateStatus" in resp.text
    assert "114,371" in resp.text or "114371" in resp.text.replace(",", "")
    assert "demo-job" in resp.text
    # 空路径组不进排名表（只出现在汇总提示里）
    assert resp.text.count("374015") + resp.text.count("374,015") >= 1
    assert "<code></code>" not in resp.text
    # 错误次数带比率；failure-only 行出现在表里且耗时列是「—」
    assert "530" in resp.text and "66.7%" in resp.text
    assert "/public/prop/getByCode" in resp.text
    # 口径脚注逐字在场（页面契约）
    assert "仅统计 Call API 日志行" in resp.text
    assert "近似分位" in resp.text
    assert "两类互补的失败信号" in resp.text


def test_default_day_is_latest_aggregated(admin_client, project):
    _seed(project.slug, 20261115)
    _seed(project.slug, 20261116)
    resp = admin_client.get(f"/projects/{project.slug}/api-stats")
    assert resp.status_code == 200
    # 不带 day 参数时默认最近一个已聚合日（2026-11-16），不是今天
    assert "2026-11-16" in resp.text


def test_source_filter_and_sort(admin_client, project):
    _seed(project.slug)
    resp = admin_client.get(
        f"/projects/{project.slug}/api-stats?day=2026-11-16&source=demo-pos&sort=avg_ms"
    )
    assert resp.status_code == 200
    assert "/posApi/hxInvoice/qrcode" in resp.text
    assert "/public/jobExecuteRecord/updateStatus" not in resp.text


def test_default_sort_is_p95(admin_client, project):
    """不带 sort 参数 = 默认按 P95 倒序：提示行写明档位、下拉选中 P95。"""
    _seed(project.slug)
    resp = admin_client.get(f"/projects/{project.slug}/api-stats?day=2026-11-16")
    assert resp.status_code == 200
    assert "按 P95 耗时倒序" in resp.text
    assert '<option value="p95" selected>' in resp.text
    # 表序：P95 最高的接口在前（updateStatus 140ms > hxInvoice 32ms）
    assert resp.text.index("/public/jobExecuteRecord/updateStatus") < resp.text.index(
        "/posApi/hxInvoice/qrcode"
    )
    # 坏 sort 回落默认档 P95（不是 cnt）
    resp2 = admin_client.get(f"/projects/{project.slug}/api-stats?day=2026-11-16&sort=bogus")
    assert "按 P95 耗时倒序" in resp2.text


# ---------------------------------------------------------------- 手动补算（写操作）


def _recompute(client, slug: str, *, csrf: str = "", day: str = "2026-11-16"):
    return client.post(
        f"/projects/{slug}/api-stats/recompute",
        data={"day": day, "csrf_token": csrf},
        follow_redirects=False,
    )


def test_recompute_success(admin_client, project, doris_instance, monkeypatch):
    _seed(project.slug)
    seen: dict = {}

    def _fake(scope, conn, slug, *, gen_day, **kwargs):
        seen["gen_day"] = gen_day
        return 5, ""

    monkeypatch.setattr(api_call_stats, "collect_and_store", _fake)
    page = admin_client.get(f"/projects/{project.slug}/api-stats?day=2026-11-16")
    resp = _recompute(admin_client, project.slug, csrf=extract_csrf(page.text))
    assert resp.status_code == 303
    assert seen["gen_day"] == 20261116
    followed = admin_client.get(resp.headers["location"])
    assert followed.status_code == 200
    assert "补算完成：5 行" in followed.text
    # 审计行凑齐 user_id + ip（带 project_id 的审计行必须两样都有）
    conn = db.connect(paths.db_file())
    try:
        rows = [
            r for r in audit_dao.list_recent(conn, limit=50) if r.action == "recompute_api_stats"
        ]
        assert len(rows) == 1 and rows[0].project_id == project.slug
        assert rows[0].user_id and rows[0].ip
    finally:
        conn.close()


def test_recompute_without_csrf_is_400(admin_client, project, doris_instance):
    resp = _recompute(admin_client, project.slug)
    assert resp.status_code == 400


def test_recompute_failure_becomes_flash(admin_client, project, doris_instance, monkeypatch):
    def _fake(scope, conn, slug, *, gen_day, **kwargs):
        return 0, "Doris 查询失败：连接超时"

    monkeypatch.setattr(api_call_stats, "collect_and_store", _fake)
    page = admin_client.get(f"/projects/{project.slug}/api-stats")
    resp = _recompute(admin_client, project.slug, csrf=extract_csrf(page.text))
    assert resp.status_code == 303
    followed = admin_client.get(resp.headers["location"])
    assert "补算未完成" in followed.text and "连接超时" in followed.text


def test_viewer_can_read_but_cannot_recompute(viewer_client, project, doris_instance):
    _seed(project.slug)
    resp = viewer_client.get(f"/projects/{project.slug}/api-stats?day=2026-11-16")
    assert resp.status_code == 200
    # 补算按钮只对可写者渲染（viewer 页面没有任何补算表单）
    assert ">补算 2026-11-16</button>" not in resp.text
    resp = _recompute(viewer_client, project.slug, csrf="x")
    assert resp.status_code == 404


def test_project_missing_is_404(admin_client):
    resp = admin_client.get("/projects/no-such/api-stats")
    assert resp.status_code == 404
