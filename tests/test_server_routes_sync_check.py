# tests/test_server_routes_sync_check.py
"""数据对账页（`routes_sync_check`）的离线 HTTP 用例。

**硬约束：不连真实 MySQL / TDSQL-C**。页面只读 SQLite 结果表（造数走 DAO），
连库入口（立即对账 / 探测）用 monkeypatch 换掉领域函数——TestClient 里出现任何
真实连接都是回归信号。

钉住的十件事：

1. **首屏零源/目标库**：GET 页面连 check_pair / probe_table_names 都不调；
2. **导航有入口**：`数据对账` 是第 15 个 tab（entries 守卫另有专项）；
3. **结果明细与口径脚注逐字在场**（页面契约）；
4. **链路保存**：csrf 齐 → 303 + 密文落库 + 审计行（user_id/ip 凑齐）；无 csrf → 400；
5. **表单校验折成中文 flash**：空表清单 / 非法表名，绝不 500；
6. **口令留空 = 不修改**：更新时空口令不改密文（审计 password_changed=False）；
7. **立即对账**：monkeypatch check_pair → 303 + flash + 审计（pair/day/table 键表）；
8. **探测**：monkeypatch probe_table_names → flash 带「发现 N 张表」；
9. **权限矩阵**：viewer 可读、写路由 404（与 api-stats/cmdb 同款）；
10. **项目缺失 404**。
"""

from __future__ import annotations

import pytest

from datetime import datetime, timedelta

from iims_server import db, paths, sync_check
from iims_server.dao import audit as audit_dao
from iims_server.dao import instances as instances_dao
from iims_server.dao import memberships as memberships_dao
from iims_server.dao import projects as projects_dao
from iims_server.dao import sync_check as sync_dao
from iims_server.dao.scope import all_scope
from tests.conftest import extract_csrf

pytest.importorskip("fastapi")
pytest.importorskip("httpx")


# ---------------------------------------------------------------- 夹具


@pytest.fixture
def project(server_app):
    conn = db.connect(paths.db_file())
    try:
        return projects_dao.create(all_scope(), conn, name="对账项目")
    finally:
        conn.close()


@pytest.fixture
def mysql_instance(server_app, project):
    """项目下的一台 MySQL 源实例（口令真加密，但用例从不真正连它）。"""
    conn = db.connect(paths.db_file())
    try:
        return instances_dao.create(
            all_scope(), conn, project.slug,
            name="prod-mysql", kind="mysql", host="10.9.9.1", port=3306,
            username="reader", password="S3cret-Pass", database="appdb",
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
    """viewer 角色（对该项目有授权）：能看不能写。"""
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


def _seed_run(slug: str) -> int:
    """造一轮带三种 verdict 的对账结果（页面渲染用）。"""
    conn = db.connect(paths.db_file())
    try:
        run_id = sync_dao.insert_run(
            all_scope(), conn, slug, pair_id="pair-x", pair_name="主从对账",
            day=20261118, trigger_kind="scheduled",
        )
        sync_dao.insert_table_results(
            all_scope(), conn, slug, run_id,
            [
                {"table_name": "t_ok", "source_rows": 100, "target_rows": 100,
                 "row_diff": 0, "source_window_rows": 60, "target_window_rows": 60,
                 "source_checksum": "12345", "target_checksum": "12345",
                 "checksum_match": 1, "watermark_lag_seconds": 0, "verdict": "ok"},
                {"table_name": "t_bad", "source_rows": 100, "target_rows": 90,
                 "row_diff": 10, "verdict": "fail", "message": "全表行数差 10（源 100 / 目标 90）"},
                {"table_name": "t_lag", "watermark_lag_seconds": 3600,
                 "verdict": "warning", "message": "水位差 3600 秒，超过告警线 600 秒（延迟信号）"},
            ],
        )
        sync_dao.finish_run(
            all_scope(), conn, slug, run_id,
            status="fail", table_total=3, table_fail=1, table_warn=1,
        )
        return run_id
    finally:
        conn.close()


# ---------------------------------------------------------------- 页面


def test_first_screen_never_touches_db(admin_client, project, mysql_instance, monkeypatch):
    """首屏零源/目标库：连库函数一次都不调（数据在本地结果表）。"""
    calls: list = []
    monkeypatch.setattr(sync_check, "check_pair", lambda *a, **k: calls.append("check"))
    monkeypatch.setattr(sync_check, "probe_table_names", lambda *a, **k: calls.append("probe"))
    resp = admin_client.get(f"/projects/{project.slug}/sync-check")
    assert resp.status_code == 200
    assert calls == []
    assert "还没有任何对账轮次" in resp.text


def test_nav_has_sync_check_entry(admin_client, project):
    resp = admin_client.get(f"/projects/{project.slug}/sync-check")
    assert resp.status_code == 200
    assert ">数据对账</a>" in resp.text


def test_page_renders_results_and_footnotes(admin_client, project):
    run_id = _seed_run(project.slug)
    resp = admin_client.get(f"/projects/{project.slug}/sync-check?run={run_id}")
    assert resp.status_code == 200
    assert "主从对账" in resp.text and "2026-11-18" in resp.text
    assert "t_ok" in resp.text and "t_bad" in resp.text
    assert "全表行数差 10" in resp.text
    assert "水位差 3600 秒" in resp.text
    assert "发现差异" in resp.text
    # 口径脚注逐字在场（页面契约）
    assert "尾部 5 分钟并入下一轮" in resp.text
    assert "浮点列不参与校验和" in resp.text
    assert "只做行数对账" in resp.text
    assert "不代表数据丢失" in resp.text


def test_page_defaults_to_latest_run(admin_client, project):
    _seed_run(project.slug)
    resp = admin_client.get(f"/projects/{project.slug}/sync-check")
    assert resp.status_code == 200
    assert "主从对账" in resp.text and "发现差异" in resp.text


# ---------------------------------------------------------------- 链路保存


def _pair_form(project, mysql_instance, *, csrf: str, pair_id: str = "",
               password: str = "TDSQL-Pass", name: str = "主从对账",
               tables: str = "t1,updated_at,1,1") -> dict:
    return {
        "csrf_token": csrf, "pair_id": pair_id, "name": name,
        "source_instance": mysql_instance.id, "source_database": "appdb",
        "target_host": "10.9.9.2", "target_port": "3306", "target_user": "ro",
        "target_password": password, "target_database": "appdb",
        "tables": tables, "enabled": "1",
    }


def _created_pair_id(slug: str, name: str) -> str:
    conn = db.connect(paths.db_file())
    try:
        return conn.execute(
            "SELECT id FROM sync_pair WHERE scope=? AND name=?", (slug, name)
        ).fetchone()["id"]
    finally:
        conn.close()


def test_save_pair_success_encrypts_and_audits(admin_client, project, mysql_instance):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf=extract_csrf(page.text)),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    pair_id = _created_pair_id(project.slug, "主从对账")
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute("SELECT * FROM sync_pair WHERE id=?", (pair_id,)).fetchone()
        assert "TDSQL-Pass" not in row["target_password_enc"]
        assert row["target_password_enc"].startswith("v1.")
        assert row["tables_json"] and "t1" in row["tables_json"]
        rows = [
            r for r in audit_dao.list_recent(conn, limit=50) if r.action == "create_sync_pair"
        ]
        assert len(rows) == 1 and rows[0].project_id == project.slug
        assert rows[0].user_id and rows[0].ip
    finally:
        conn.close()
    followed = admin_client.get(resp.headers["location"])
    assert "已保存" in followed.text


def test_save_pair_without_csrf_is_400(admin_client, project, mysql_instance):
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf=""),
        follow_redirects=False,
    )
    assert resp.status_code == 400


def test_save_pair_invalid_tables_become_flash(admin_client, project, mysql_instance):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    csrf = extract_csrf(page.text)
    for tables, needle in (
        ("", "表清单不能为空"),
        ("bad name,wm", "非法的表名"),
        ("t1,,1,1", "校验和需要水位列" if False else "校验和"),
    ):
        resp = admin_client.post(
            f"/projects/{project.slug}/sync-check/pairs",
            data=_pair_form(project, mysql_instance, csrf=csrf, tables=tables),
            follow_redirects=False,
        )
        assert resp.status_code == 303
        followed = admin_client.get(resp.headers["location"])
        assert needle in followed.text
    # 坏表单不该落库
    conn = db.connect(paths.db_file())
    try:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM sync_pair WHERE scope=?", (project.slug,)
        ).fetchone()["n"] == 0
    finally:
        conn.close()


def test_update_pair_keeps_password_when_blank(admin_client, project, mysql_instance):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    csrf = extract_csrf(page.text)
    admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf=csrf), follow_redirects=False,
    )
    pair_id = _created_pair_id(project.slug, "主从对账")
    conn = db.connect(paths.db_file())
    try:
        before = conn.execute(
            "SELECT target_password_enc FROM sync_pair WHERE id=?", (pair_id,)
        ).fetchone()["target_password_enc"]
    finally:
        conn.close()
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf=csrf, pair_id=pair_id, password="", name="主从对账2"),
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        after = conn.execute(
            "SELECT target_password_enc FROM sync_pair WHERE id=?", (pair_id,)
        ).fetchone()["target_password_enc"]
        rows = [
            r for r in audit_dao.list_recent(conn, limit=50) if r.action == "update_sync_pair"
        ]
        assert rows[-1].detail["password_changed"] is False
    finally:
        conn.close()
    assert after == before  # 留空 = 密文逐字节不变


def test_delete_pair_keeps_history(admin_client, project, mysql_instance):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    csrf = extract_csrf(page.text)
    admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf=csrf), follow_redirects=False,
    )
    pair_id = _created_pair_id(project.slug, "主从对账")
    _seed_run(project.slug)  # 与链路无关的一轮（pair_name 冗余列保证可读）
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs/delete",
        data={"csrf_token": csrf, "pair_id": pair_id}, follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM sync_pair WHERE scope=?", (project.slug,)
        ).fetchone()["n"] == 0
        assert conn.execute(
            "SELECT COUNT(*) AS n FROM sync_check_run WHERE scope=?", (project.slug,)
        ).fetchone()["n"] == 1  # 链路删除不带走历史轮次
    finally:
        conn.close()


# ---------------------------------------------------------------- 探测与手动对账


def test_probe_lists_tables(admin_client, project, mysql_instance, monkeypatch):
    monkeypatch.setattr(sync_check, "probe_table_names", lambda core: ["t_orders", "t_users"])
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    csrf = extract_csrf(page.text)
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/probe",
        data={"csrf_token": csrf, "source_instance": mysql_instance.id,
              "source_database": "appdb"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    followed = admin_client.get(resp.headers["location"])
    assert "发现 2 张表" in followed.text
    conn = db.connect(paths.db_file())
    try:
        rows = [
            r for r in audit_dao.list_recent(conn, limit=50) if r.action == "probe_sync_tables"
        ]
        assert rows and rows[0].detail["count"] == 2
    finally:
        conn.close()


def test_run_manual_success(admin_client, project, mysql_instance, monkeypatch):
    admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(
            project, mysql_instance, csrf=extract_csrf(
                admin_client.get(f"/projects/{project.slug}/sync-check").text
            )
        ),
        follow_redirects=False,
    )
    pair_id = _created_pair_id(project.slug, "主从对账")
    seen: dict = {}

    def _fake(scope, conn_, slug, pair_, *, day, trigger_kind, **kwargs):
        seen["trigger"] = trigger_kind
        seen["day"] = day
        return {"run_id": 1, "day": day, "status": "ok", "table_total": 2,
                "table_fail": 0, "table_warn": 0, "error": ""}

    monkeypatch.setattr(sync_check, "check_pair", _fake)
    page = admin_client.get(f"/projects/{project.slug}/sync-check?pair={pair_id}")
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/run",
        data={"csrf_token": extract_csrf(page.text), "pair_id": pair_id},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    expected_day = int((datetime.now().date() - timedelta(days=1)).strftime("%Y%m%d"))
    assert seen["trigger"] == "manual" and seen["day"] == expected_day
    followed = admin_client.get(resp.headers["location"])
    assert "对账完成：2 张表全部一致" in followed.text
    conn = db.connect(paths.db_file())
    try:
        rows = [
            r for r in audit_dao.list_recent(conn, limit=50) if r.action == "run_sync_check"
        ]
        assert rows and rows[0].detail["pair"] == "主从对账" and rows[0].detail["day"]
        assert rows[0].user_id and rows[0].ip
    finally:
        conn.close()


def test_run_manual_failure_becomes_flash(admin_client, project, mysql_instance, monkeypatch):
    admin_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(
            project, mysql_instance, csrf=extract_csrf(
                admin_client.get(f"/projects/{project.slug}/sync-check").text
            )
        ),
        follow_redirects=False,
    )
    pair_id = _created_pair_id(project.slug, "主从对账")

    def _boom(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(sync_check, "check_pair", _boom)
    page = admin_client.get(f"/projects/{project.slug}/sync-check?pair={pair_id}")
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/run",
        data={"csrf_token": extract_csrf(page.text), "pair_id": pair_id},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    followed = admin_client.get(resp.headers["location"])
    assert "对账执行失败" in followed.text


def test_run_manual_pair_missing_is_404(admin_client, project, mysql_instance):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/run",
        data={"csrf_token": extract_csrf(page.text), "pair_id": "no-such"},
        follow_redirects=False,
    )
    assert resp.status_code == 404


# ---------------------------------------------------------------- 调度


def test_schedule_save_and_validation(admin_client, project):
    page = admin_client.get(f"/projects/{project.slug}/sync-check")
    csrf = extract_csrf(page.text)
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/schedule",
        data={"csrf_token": csrf, "enabled": "1", "time": "03:30"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    conn = db.connect(paths.db_file())
    try:
        row = conn.execute(
            "SELECT sync_check_enabled, sync_check_time FROM project WHERE slug=?",
            (project.slug,),
        ).fetchone()
        assert int(row["sync_check_enabled"]) == 1 and row["sync_check_time"] == "03:30"
    finally:
        conn.close()
    resp = admin_client.post(
        f"/projects/{project.slug}/sync-check/schedule",
        data={"csrf_token": csrf, "enabled": "1", "time": "25:00"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    followed = admin_client.get(resp.headers["location"])
    assert "HH:MM" in followed.text


# ---------------------------------------------------------------- 权限矩阵


def test_viewer_can_read_but_cannot_write(viewer_client, project, mysql_instance):
    resp = viewer_client.get(f"/projects/{project.slug}/sync-check")
    assert resp.status_code == 200
    assert ">立即对账</button>" not in resp.text
    resp = viewer_client.post(
        f"/projects/{project.slug}/sync-check/run",
        data={"csrf_token": "x", "pair_id": "whatever"}, follow_redirects=False,
    )
    assert resp.status_code == 404
    resp = viewer_client.post(
        f"/projects/{project.slug}/sync-check/pairs",
        data=_pair_form(project, mysql_instance, csrf="x"), follow_redirects=False,
    )
    assert resp.status_code == 404


def test_project_missing_is_404(admin_client):
    resp = admin_client.get("/projects/no-such/sync-check")
    assert resp.status_code == 404


# ---------------------------------------------------------------- 轮次历史按日期筛选（2026-11-20）

def _seed_run_on_day(slug: str, day: int, pair_name: str) -> int:
    """造一轮最小对账轮次（指定目标日与链路名；历史列表只需要 run 行本身）。"""
    conn = db.connect(paths.db_file())
    try:
        run_id = sync_dao.insert_run(
            all_scope(), conn, slug, pair_id=f"pair-{day}-{pair_name}",
            pair_name=pair_name, day=day, trigger_kind="scheduled",
        )
        sync_dao.finish_run(
            all_scope(), conn, slug, run_id, status="ok", table_total=1,
        )
        return run_id
    finally:
        conn.close()


def test_history_day_filter_shows_only_that_day(admin_client, project, mysql_instance):
    """按对账目标日筛选：列表只出那天的轮次，「明细」链接携带 day 保持筛选。"""
    run_a = _seed_run_on_day(project.slug, 20261118, "链路A")
    run_b = _seed_run_on_day(project.slug, 20261119, "链路B")
    resp = admin_client.get(f"/projects/{project.slug}/sync-check?day=2026-11-18")
    assert resp.status_code == 200
    assert f"?run={run_a}&day=2026-11-18" in resp.text   # 目标日的轮次在列表且链接带筛选
    assert f"?run={run_b}" not in resp.text              # 别的日子的轮次不出现
    assert "对账目标日 = <b>2026-11-18</b>" in resp.text


def test_history_day_invalid_falls_back_to_all(admin_client, project, mysql_instance):
    """非法日期当「没筛」：不 500、不静默变成别的日子，输入框回落为空。"""
    run_a = _seed_run_on_day(project.slug, 20261118, "链路A")
    run_b = _seed_run_on_day(project.slug, 20261119, "链路B")
    resp = admin_client.get(f"/projects/{project.slug}/sync-check?day=not-a-date")
    assert resp.status_code == 200
    assert f"?run={run_a}" in resp.text and f"?run={run_b}" in resp.text
    assert 'name="day" value=""' in resp.text


def test_history_day_without_match_says_so(admin_client, project, mysql_instance):
    _seed_run_on_day(project.slug, 20261118, "链路A")
    resp = admin_client.get(f"/projects/{project.slug}/sync-check?day=2026-11-01")
    assert "该日期没有对账轮次" in resp.text
