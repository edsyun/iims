# tests/test_server_web_home_overview.py
"""首页「巡检总览」（``/``）：KPI、图表、需要关注、我的项目。

为什么单开一个模块：``/`` 的取数从"一张授权表"变成"跨项目汇总 + 派生结论"，
而汇总最容易出错的地方正是**行级隔离**——一个数若漏了 scope，超管之外的用户会看到
全站规模。所以这里的用例一半在断言数字对不对，一半在断言**别人的数字没进来**。

覆盖的三层：

1. **装配层**（``web.overview`` 纯函数）：环形图几何、结论分档——不需要 app；
2. **DAO 层**（``host_monitor.latest_usage``）：水位只取启用主机、只取可见项目；
3. **接口层**（``GET /``）：KPI 数值、图表存在、需要关注、隔离与空态。

首页原有的两条契约（``test_server_web_skeleton`` 的授权表、``test_server_isolation``
的"只列我的项目"）仍由那两个模块守着，本模块只补总览新增的部分。
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server.core import auth as core_auth  # noqa: E402
from iims_server import db, paths  # noqa: E402
from iims_server.dao import (  # noqa: E402
    host_monitor as host_dao,
    instances as instances_dao,
    inspection_runs as runs_dao,
    item_results as results_dao,
    memberships as grants,
    projects as projects_dao,
    targets as targets_dao,
    users as users_dao,
)
from iims_server.dao.scope import all_scope, for_projects  # noqa: E402
from iims_server.models import now_text  # noqa: E402
from iims_server.web import overview as overview_mod  # noqa: E402

_KPI_RE = re.compile(
    r'<div class="t">(?P<title>[^<]+)</div>\s*<div class="v">(?P<value>\d+)<small>\s*(?P<unit>[^<]*)</small></div>'
)


def _kpis(page_html: str) -> dict[str, int]:
    """从首页 HTML 里抠出 ``{KPI 标题: 数值}``。

    按**渲染结果**取值而不是去看上下文：KPI 的意义就是"页面上那个数字"，
    模板漏渲染 / 类名写错都会在这里变红（读上下文则两者都发现不了）。
    """
    found = {m.group("title"): int(m.group("value")) for m in _KPI_RE.finditer(page_html)}
    assert found, "首页没渲染出任何 KPI 卡（类名或结构变了？）"
    return found


def _add_target(conn, slug: str, name: str) -> None:
    targets_dao.create(
        all_scope(), conn, slug, name=name, url=f"https://{name}.example.com/health",
        expected_status=200, timeout_seconds=10, skip_verify=False, enabled=True, note="",
    )


def _add_instance(conn, slug: str, name: str, master_key: bytes) -> None:
    instances_dao.create(
        all_scope(), conn, slug, name=name, kind="mysql", host="10.0.0.1", port=None,
        username="root", password="", database="app", timeout_seconds=10,
        enabled=True, note="", master_key=master_key,
    )


def _add_host(conn, slug: str, ip: str) -> None:
    host_dao.upsert_asset(
        all_scope(), conn, slug, ip=ip, type="Linux", environment="测试", notes="",
    )


def _finish_run(conn, slug: str, username: str, status: str) -> int:
    """造一轮**已完成**的巡检（含逐项结果），返回 run_id。"""
    run_id = runs_dao.create(slug, "http", username, conn=conn)
    conn.execute(
        "UPDATE inspection_run SET status=?, finished_at=? WHERE id=?",
        (status, now_text(), run_id),
    )
    results_dao.replace_for_run(
        run_id,
        [{"kind": "http", "name": "站点 A", "verdict": status, "detail": {}}],
        conn=conn,
    )
    conn.commit()
    return run_id


def _archive_report(slug: str, name: str, date: str) -> None:
    """在项目报告目录里放一份**认得出日期**的归档报告。"""
    directory = paths.reports_dir() / slug
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}_{date}.html").write_text("<html></html>", encoding="utf-8")


@pytest.fixture
def world(server_app, server_admin):
    """两个项目 + 一个只在甲项目有授权的普通用户。

    甲项目：2 个应用巡检项 / 1 个数据库实例 / 2 台主机（其中一台内存 91%）。
    乙项目：1 个应用巡检项 / 0 实例 / 1 台主机（水位正常）。
    """
    app, master_key = server_app
    admin, admin_password = server_admin
    conn = db.connect(paths.db_file())

    alpha = projects_dao.create(all_scope(), conn, name="甲项目", slug="p-alpha")
    beta = projects_dao.create(all_scope(), conn, name="乙项目", slug="p-beta")

    _add_target(conn, alpha.slug, "甲站点一")
    _add_target(conn, alpha.slug, "甲站点二")
    _add_instance(conn, alpha.slug, "甲库", master_key)
    _add_host(conn, alpha.slug, "10.1.0.1")
    _add_host(conn, alpha.slug, "10.1.0.2")
    host_dao.insert_metrics(
        all_scope(), conn, alpha.slug, "10.1.0.1",
        [("disk_usage", 30.0, None), ("memory_usage", 91.0, None)],
    )

    _add_target(conn, beta.slug, "乙站点一")
    _add_host(conn, beta.slug, "10.2.0.1")
    host_dao.insert_metrics(
        all_scope(), conn, beta.slug, "10.2.0.1",
        [("disk_usage", 40.0, None), ("memory_usage", 50.0, None)],
    )

    alice = users_dao.create(
        conn, username="alice",
        password_record=core_auth.make_password_record("Secret123456"),
    )
    grants.grant(conn, user_id=alice.id, project_id=alpha.slug, role_code="viewer")
    conn.close()

    return {
        "app": app, "master_key": master_key,
        "admin": admin, "admin_password": admin_password,
        "alpha": alpha, "beta": beta,
        "alice": alice, "password": "Secret123456",
    }


# ---------- 装配层：纯函数 ----------


def test_donut_geometry_handles_single_slice_as_full_circle():
    """只有一档时退化成整圆（``full=True``）。

    360° 的 arc 首尾重合，多数浏览器**什么都不画**——这一档会凭空消失，
    于是"5 个项目全正常"看起来像"没有数据"。
    """
    slices = [{"key": "ok", "label": "正常", "color": "#4E9A51", "count": 5}]
    segments = overview_mod.donut_geometry(slices, 5)
    assert len(segments) == 1
    assert segments[0]["full"] is True
    assert segments[0]["d"] == ""


def test_donut_geometry_sums_to_a_closed_ring():
    """多档时每片都是一条闭合 path，且片数等于档数。"""
    slices = [
        {"key": "ok", "label": "正常", "color": "#4E9A51", "count": 2},
        {"key": "fail", "label": "异常", "color": "#C0504D", "count": 1},
        {"key": "none", "label": "未巡检", "color": "#8a99ad", "count": 1},
    ]
    segments = overview_mod.donut_geometry(slices, 4)
    assert [segment["key"] for segment in segments] == ["ok", "fail", "none"]
    assert all(segment["d"].endswith("Z") for segment in segments)
    # 占比 50% 的那一片必须置 large-arc-flag，否则弧走短边
    assert " 0 1 " in segments[0]["d"] and " 0 0 " in segments[0]["d"]


def test_verdict_counts_only_finished_runs(server_conn, server_project):
    """分档只认 ok / fail；没跑过的项目是「未巡检」，**不是**「正常」。"""
    rows = [
        {"verdict": "ok"},
        {"verdict": "fail"},
        {"verdict": "none"},
        {"verdict": "running"},  # 正在跑：没有结论，落到「未巡检」
    ]
    verdict = overview_mod._verdict(rows)
    assert verdict["total"] == 4
    assert {item["key"]: item["count"] for item in verdict["slices"]} == {
        "ok": 1, "fail": 1, "none": 2,
    }


# ---------- DAO 层：主机水位 ----------


def test_latest_usage_only_returns_enabled_and_visible_hosts(server_conn, server_project):
    """水位图不该出现停用主机，也不该出现**别人项目**的主机。"""
    slug = server_project.slug
    other = projects_dao.create(all_scope(), server_conn, name="乙项目", slug="p-other")
    _add_host(server_conn, slug, "10.0.0.1")
    _add_host(server_conn, slug, "10.0.0.2")
    _add_host(server_conn, other.slug, "10.9.9.9")
    host_dao.set_enabled_many(all_scope(), server_conn, slug, ["10.0.0.2"], enabled=False)
    host_dao.insert_metrics(
        all_scope(), server_conn, slug, "10.0.0.1", [("disk_usage", 55.0, None)],
    )

    visible = host_dao.latest_usage(for_projects({slug}), server_conn)
    assert [(row["slug"], row["ip"]) for row in visible] == [(slug, "10.0.0.1")]
    assert visible[0]["disk_usage"] == 55.0
    # 内存这条没采到 → ``None``，绝不能拿 0 冒充"0%"
    assert visible[0]["memory_usage"] is None


def test_latest_usage_keeps_hosts_without_metrics(server_conn, server_project):
    """一台指标都没采到的主机**仍然要出现**（页面才能显示"尚未采到指标"）。

    INNER JOIN 会让它悄悄消失，表现成"这台机器不存在"。
    """
    _add_host(server_conn, server_project.slug, "10.0.0.7")
    rows = host_dao.latest_usage(all_scope(), server_conn)
    assert [row["ip"] for row in rows] == ["10.0.0.7"]
    assert rows[0]["disk_usage"] is None and rows[0]["memory_usage"] is None


def test_latest_usage_returns_nothing_for_empty_scope(server_conn, server_project):
    """空 scope（新用户没授权）必须回空——不能因为拼出 `IN ()` 而 500。"""
    _add_host(server_conn, server_project.slug, "10.0.0.1")
    assert host_dao.latest_usage(for_projects(set()), server_conn) == []


# ---------- 接口层：首页 ----------


def test_home_kpis_count_only_visible_projects(world, login, server_client):
    """超管看到两个项目的合计；alice 只看到甲项目那一半。"""
    login("root", world["admin_password"])
    admin_kpis = _kpis(server_client.get("/").text)
    assert admin_kpis["可见项目"] == 2
    assert admin_kpis["应用巡检项"] == 3   # 甲 2 + 乙 1
    assert admin_kpis["数据库实例"] == 1
    assert admin_kpis["主机资产"] == 3
    assert admin_kpis["从未巡检"] == 2

    login("alice", world["password"])
    alice_kpis = _kpis(server_client.get("/").text)
    assert alice_kpis["可见项目"] == 1
    assert alice_kpis["应用巡检项"] == 2   # 只看得到甲项目那 2 个
    assert alice_kpis["主机资产"] == 2
    # 乙项目的数字**绝不能**出现在 alice 的页面上
    assert alice_kpis["应用巡检项"] < admin_kpis["应用巡检项"]


def test_home_kpis_are_zero_for_a_user_without_grants(server_app, server_user, login, server_client):
    """没有授权 ≠ 看到全部：KPI 全 0 且给出未授权提示（不是报错）。"""
    user, password = server_user
    login(user.username, password)
    page = server_client.get("/").text
    assert "你还没有被授权任何项目" in page
    assert 'class="kpi' not in page


def test_home_renders_charts_as_inline_svg(world, login, server_client):
    """四张图都渲染成 inline SVG（**不引第三方图表库**，内网无 CDN 也要能看）。"""
    # 趋势图的数据源是"项目报告目录里认得出日期的归档文件"，没有归档就没有点、
    # 整块走空态不画 SVG —— 先放两天归档再断言。
    _archive_report(world["alpha"].slug, "甲项目", "2026-10-01")
    _archive_report(world["alpha"].slug, "甲项目", "2026-10-02")
    login("root", world["admin_password"])
    page = server_client.get("/").text
    for label in ("各项目巡检对象构成", "项目最近结论分布", "主机资源水位", "报告产出趋势"):
        assert f'aria-label="{label}"' in page, f"缺少图表：{label}"
    # 主机水位取到真值（91% 内存 → 告警档红）。色值 2026-11-12 起走主题变量
    # （style="fill:var(--chart-critline)"），不再断言字面 hex。
    assert "10.1.0.1" in page and "var(--chart-critline)" in page


def test_home_watch_lists_failed_project_and_over_threshold_host(world, login, server_client):
    """「需要关注」由巡检结果派生：异常项目 + 超阈值主机都在里面。"""
    conn = db.connect(paths.db_file())
    try:
        _finish_run(conn, world["alpha"].slug, "root", "fail")
    finally:
        conn.close()

    login("root", world["admin_password"])
    page = server_client.get("/").text
    assert "需要关注" in page
    assert "巡检异常" in page and "甲项目" in page
    assert "主机超阈值" in page and "10.1.0.1" in page
    assert "内存 91% ≥ 80%" in page


def test_home_report_trend_counts_archived_reports(world, login, server_client):
    """趋势图的点来自项目报告目录里**认得出日期**的归档文件。"""
    _archive_report(world["alpha"].slug, "甲项目", "2026-10-01")
    _archive_report(world["alpha"].slug, "甲项目", "2026-10-02")
    _archive_report(world["beta"].slug, "乙项目", "2026-10-02")

    login("root", world["admin_password"])
    page = server_client.get("/").text
    assert "2026-10-01：1 份" in page
    assert "2026-10-02：2 份" in page


def test_home_recent_runs_show_latest_first(world, login, server_client):
    """「最近巡检动态」列出已完成轮次，最近的一条在最上面。"""
    conn = db.connect(paths.db_file())
    try:
        _finish_run(conn, world["alpha"].slug, "root", "ok")
        _finish_run(conn, world["beta"].slug, "root", "fail")
    finally:
        conn.close()

    login("root", world["admin_password"])
    page = server_client.get("/").text
    assert "最近巡检动态" in page
    assert page.index("乙项目") < page.index("甲项目")  # 后建的轮次在前


def test_home_project_table_merges_grant_without_project_row(
    server_app, server_user, login, server_client
):
    """授权存在但项目行缺失时，这一行**仍然显示**（名称退化成 slug）。

    S1 的首页契约是"我被授权了哪些项目"：项目行被删而授权没清的情况下，
    按项目表取数会让用户"被授权了却什么都看不见"，且无从发现原因。
    """
    from iims_server.dao import memberships as grants

    user, password = server_user
    conn = db.connect(paths.db_file())
    grants.grant(conn, user_id=user.id, project_id="p-ghost", role_code="viewer")
    conn.close()

    login(user.username, password)
    page = server_client.get("/").text
    assert "p-ghost" in page
    assert "只读访客" in page


def test_home_keeps_superadmin_system_summary(world, login, server_client):
    """超管的「系统概览」仍在（用户数 / 授权数 / 审计数）。"""
    login("root", world["admin_password"])
    page = server_client.get("/").text
    assert "系统概览" in page
    assert "条审计记录" in page
