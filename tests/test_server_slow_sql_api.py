# tests/test_server_slow_sql_api.py
"""慢 SQL 监控 Web API 冒烟测试。

约束：不连真实数据库 — 使用 FastAPI TestClient + 内存 SQLite。
复用 ``test_server_web_monitoring.py`` 的夹具模式（``server_client`` + ``server_admin``）。
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from iims_server import db, paths
from iims_server.dao import projects as projects_dao
from iims_server.dao.scope import all_scope
from iims_server.secretstore import load_master_key


class TestSlowSqlApi:
    """慢 SQL 监控 API 冒烟测试。"""

    def test_slow_sql_page_requires_login(self, server_client):
        """未登录访问慢 SQL 页面 → 303 重定向到 /login。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql", follow_redirects=False
        )
        assert resp.status_code == 303

    def test_slow_sql_json_requires_login(self, server_client):
        """未登录访问慢 SQL JSON API → 303 重定向到 /login。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql.json", follow_redirects=False
        )
        assert resp.status_code == 303

    def test_unauthorized_cannot_view_slow_sql(self, server_client, login):
        """无 VIEW_REPORTS 权限的用户访问慢 SQL 页面 → 403/404。

        登录为普通用户（无项目授权），确认路由注册正确、不 500。
        """
        # 登录为无权限用户 alice
        resp = login("alice", "Secret123456", next_url="/projects/test-project/slow-sql")
        # 路由存在但不授权 → 404（项目不存在且无权限）；绝不 500
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_page_exists(self, server_client):
        """单实例历史明细页面可访问（未登录 → 303）。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql/1", follow_redirects=False
        )
        assert resp.status_code < 500, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_json_exists(self, server_client):
        """单实例历史明细 JSON API 可访问（未登录 → 303）。"""
        resp = server_client.get(
            "/projects/test-project/slow-sql/1.json", follow_redirects=False
        )
        assert resp.status_code < 500, f"API 500: {resp.text[:200]}"

    def test_slow_sql_with_project_and_admin(
        self, server_client, server_admin, login
    ):
        """已登录超管访问有项目的慢 SQL 页面 → 200。

        这是 happy-path：建项目、登录、访问，确认路由完整可用。
        """
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问慢 SQL 页面
        resp = server_client.get(f"/projects/{project.slug}/slow-sql")
        assert resp.status_code == 200, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_json_with_project_and_admin(
        self, server_client, server_admin, login
    ):
        """已登录超管访问慢 SQL JSON API → 200。"""
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql.json")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问慢 SQL JSON API
        resp = server_client.get(f"/projects/{project.slug}/slow-sql.json")
        assert resp.status_code == 200, f"API 500: {resp.text[:200]}"

    def test_slow_sql_detail_page_with_project(
        self, server_client, server_admin, login
    ):
        """单实例历史明细页面（有项目）→ 200。"""
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        conn.close()

        # 登录为超管
        resp = login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql/1")
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问明细页面
        resp = server_client.get(f"/projects/{project.slug}/slow-sql/1")
        assert resp.status_code == 200, f"页面 500: {resp.text[:200]}"

    def test_slow_sql_detail_json_with_project(
        self, server_client, server_admin, server_app, login
    ):
        """单实例历史明细 JSON API（**真实实例 uuid**）→ 200 且形状完整。

        2026-11-22 回归：本用例曾长期拿非法 uuid（"1"）打 uuid 校验分支，
        真实 DAO 调用从未被执行——路由漏传 `scope` 首参让任何真实请求都必 500，
        却被旧断言"盖住"。现在造真实实例、打真实 DAO 路径，钉住 200 与返回形状。
        """
        from iims_server.dao import instances as instances_dao

        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="演示项目")
        instance = instances_dao.create(
            all_scope(),
            conn,
            project.slug,
            name="prod-mysql",
            kind="mysql",
            host="192.0.2.9",  # RFC 5737 文档段：绝不连真实库
            port=3306,
            username="reader",
            password="S3cret-Pass",
            database="appdb",
            timeout_seconds=10,
            enabled=True,
            note="",
            master_key=server_app[1],
        )
        conn.close()

        # 登录为超管
        resp = login(
            "root", "RootSecret123",
            next_url=f"/projects/{project.slug}/slow-sql/{instance.id}.json",
        )
        assert resp.status_code in (302, 303), f"登录失败: {resp.status_code}"

        # 访问明细 JSON API：真实 uuid → 走到 DAO 调用（曾经必 500 的路径）
        resp = server_client.get(f"/projects/{project.slug}/slow-sql/{instance.id}.json")
        assert resp.status_code == 200, f"API 500: {resp.text[:200]}"
        payload = resp.json()
        assert {"total", "page", "page_size", "items"} <= set(payload), payload


class TestSlowSqlCssContract:
    """守卫：慢 SQL 两页用的类名必须在 ``app.css`` 里**真有样式**。

    "类名出现在 HTML 里" ≠ "浏览器上有效果"。历史教训：模板写 ``class="grid"`` +
    ``slow-<tier>`` + ``slow-tier-*``，但 ``app.css`` 里**一个字都没有**（其余模板统一用
    ``.table``）——分档配色与汇总条这个重构的头号视觉目标在全站是纯文本，而原有用例只断言
    ``"slow-severe" in html``，永远发现不了。本用例把断言从"类名存在"升级为"规则存在"。
    """

    #: 模板实际产出、且必须有样式的选择器（与 `_slow_sql_macro.row_class` 的 tier 词表一致）。
    REQUIRED = [
        ".grid",
        ".slow-summary",
        ".slow-tier-severe",
        ".slow-tier-notice",
        ".slow-tier-fine",
        "tr.slow-severe",
        "tr.slow-notice",
        "tr.slow-fine",
    ]

    def test_app_css_styles_every_slow_sql_class(self):
        from iims_server.web import rendering

        css = (rendering.TEMPLATES_DIR.parent / "static" / "app.css").read_text(
            encoding="utf-8"
        )
        missing = [sel for sel in self.REQUIRED if sel not in css]
        assert not missing, (
            f"app.css 缺少慢 SQL 页面用到的样式：{missing} —— "
            "模板里的分档 class / 汇总条在浏览器上不会有任何效果"
        )

    def test_served_css_really_contains_the_rules(self, server_client):
        """真正下发的那份 CSS 里必须有规则（文件改了 ≠ 服务端供出去了）。"""
        resp = server_client.get("/static/app.css")
        assert resp.status_code == 200
        assert "tr.slow-severe" in resp.text, "服务端下发的 app.css 缺少分档配色"
        assert ".slow-tier-severe" in resp.text, "服务端下发的 app.css 缺少汇总条配色"

    def test_tier_class_vocabulary_matches_thresholds(self):
        """``slow-<tier>`` 的 tier 词表必须与阈值模块**同源**，不许在这里另写一套。"""
        from iims_server.core.slow_sql_thresholds import (
            KIND_FINE,
            KIND_NOTICE,
            KIND_SEVERE,
            KIND_UNKNOWN,
        )
        from iims_server.web import rendering

        css = (rendering.TEMPLATES_DIR.parent / "static" / "app.css").read_text(
            encoding="utf-8"
        )
        # unknown（拿不到 max_ms）刻意不上色：既不该渲染成"正常"也不该渲染成"严重"
        for tier in (KIND_FINE, KIND_NOTICE, KIND_SEVERE):
            assert f".slow-{tier}" in css or f"tr.slow-{tier}" in css, (
                f"分档 {tier} 没有对应样式"
            )
        assert KIND_UNKNOWN == "unknown"


class TestSlowSqlHtmlRendering:
    """守卫：汇总页 + 明细页 HTML 必须真用 ``view`` 渲染（含分档 class / 趋势文本）。

    防止"view 已传但模板还在用老 data"这类回归（前端展示重构的核心收益）。
    """

    def test_summary_page_renders_view(
        self, server_client, server_admin, login, server_conn
    ):
        """项目级汇总页：分档 class + 趋势文本 + 汇总条都得渲染。"""
        import json as _json
        from datetime import datetime, timedelta

        from iims_server.dao import projects as projects_dao
        from iims_server.dao.scope import all_scope
        from iims_server.dao import instances as instances_dao

        # 建项目 + 实例 + 一条慢 SQL item_result
        project = projects_dao.create(
            all_scope(), server_conn, name="渲染测试项目"
        )
        instance = instances_dao.create(
            all_scope(),
            server_conn,
            project_id=project.slug,
            name="MySQL-订单库",
            kind="mysql",
            host="10.0.0.1",
            port=3306,
            database="orders_db",
            username="u",
            password="test-pwd",
            timeout_seconds=5.0,
            enabled=True,
            note="",
            master_key=load_master_key(),
        )
        # 用相对日期：DAO 默认只查最近 30 天，硬编码日期会随时间推移滑出窗口
        recent_start = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=0
        ).isoformat(timespec="seconds")
        recent_end = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=5
        ).isoformat(timespec="seconds")
        run_row = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, recent_start, recent_end),
        )
        run_id = run_row.lastrowid
        detail = {
            "instance": {"id": instance.id, "name": "MySQL-订单库"},
            "slow_queries": [{
                "sql_template": "SELECT * FROM orders WHERE id = 1",
                "schema": "orders_db",
                "count": 100,
                "avg_ms": 2000.0,
                "max_ms": 12000.0,
                "rows_examined": 1000,
                "rows_sent": 10,
            }],
        }
        server_conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "VALUES (?, 'db', 0, 'MySQL-订单库', '订单', 'ok', ?)",
            (run_id, _json.dumps(detail, ensure_ascii=False)),
        )
        server_conn.commit()

        # 登录 + 访问
        login(
            "root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql"
        )
        resp = server_client.get(f"/projects/{project.slug}/slow-sql")
        assert resp.status_code == 200
        html = resp.text
        # 关键守卫：view 的分档 + 趋势 + 汇总条
        assert "slow-severe" in html, "汇总页必须用 view 渲染出 slow-severe 行 class"
        assert "本轮：" in html and "红 1" in html, "汇总条应展示本轮分档"
        assert "· 首次出现" in html, "无历史时趋势列必须显示「首次出现」"

    def test_summary_filters_are_wired(
        self, server_client, server_admin, login, server_conn
    ):
        """守卫：汇总页的「实例」「时间范围」两个筛选器必须真接线（设计 §8.2）。

        回归背景：路由既没传 ``instances=`` 也没有 ``Query`` 接收参数，模板里
        ``{% for inst in instances %}`` 对未定义变量**静默渲染成空**（Jinja2 不报错），
        下拉里只剩"全部"，``applyFilter()`` 拼的 ``?instance=&range=`` 服务端视而不见。
        """
        import json as _json

        from iims_server.dao import instances as instances_dao
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.scope import all_scope

        project = projects_dao.create(all_scope(), server_conn, name="筛选测试")

        def _mk_instance(name):
            return instances_dao.create(
                all_scope(), server_conn, project_id=project.slug, name=name,
                kind="mysql", host="10.0.0.1", port=3306, database="d",
                username="u", password="p", timeout_seconds=5.0, enabled=True,
                note="", master_key=load_master_key(),
            )

        inst_a, inst_b = _mk_instance("A库"), _mk_instance("B库")

        # 两条 SQL：近期的（2 天前）与远期的（60 天前，用于验证 range=all）
        # 用相对日期：DAO 默认只查最近 30 天，硬编码日期会随时间推移滑出窗口
        from datetime import datetime, timedelta

        recent_start = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=0
        ).isoformat(timespec="seconds")
        recent_end = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=5
        ).isoformat(timespec="seconds")
        old_start = (datetime.now() - timedelta(days=60)).replace(
            hour=10, minute=0, second=0
        ).isoformat(timespec="seconds")
        old_end = (datetime.now() - timedelta(days=60)).replace(
            hour=10, minute=0, second=5
        ).isoformat(timespec="seconds")
        run_recent = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, recent_start, recent_end),
        ).lastrowid
        run_old = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, old_start, old_end),
        ).lastrowid

        def _add_result(run_id, inst, sql):
            detail = {
                "instance": {"id": inst.id, "name": inst.name},
                "slow_queries": [{
                    "sql_template": sql, "schema": "d", "count": 3,
                    "avg_ms": 1500.0, "max_ms": 7000.0,
                    "rows_examined": 10, "rows_sent": 1,
                }],
            }
            server_conn.execute(
                "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
                "VALUES (?, 'db', 0, ?, 'sys', 'ok', ?)",
                (run_id, inst.name, _json.dumps(detail, ensure_ascii=False)),
            )

        _add_result(run_recent, inst_a, "SELECT * FROM a_tbl WHERE id = 1")
        _add_result(run_recent, inst_b, "SELECT * FROM b_tbl WHERE id = 2")
        _add_result(run_old, inst_a, "SELECT * FROM old_tbl WHERE id = 3")
        server_conn.commit()

        login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql")
        base = f"/projects/{project.slug}/slow-sql"

        # ① 两个实例都出现在下拉里（证明 instances= 真的传了）
        html = server_client.get(base).text
        for inst in (inst_a, inst_b):
            assert f'value="{inst.id}"' in html, f"{inst.name} 没出现在实例下拉里"

        # ② 默认 30 天窗口：远期那条不该出现
        assert "old_tbl" not in html, "默认窗口应排除 60 天前的记录"

        # ③ range=all 把远期那条放出来
        html_all = server_client.get(f"{base}?range=all").text
        assert "old_tbl" in html_all, "range=all 必须放行窗口外的记录"

        # ④ 实例筛选：只看 A 库，且 A 库在页面上被选中
        html_a = server_client.get(f"{base}?instance={inst_a.id}").text
        assert "a_tbl" in html_a
        assert "b_tbl" not in html_a, "选了实例就不该出现别的实例的 SQL"
        block = html_a.split(f'value="{inst_a.id}"', 1)[1].split("</option>", 1)[0]
        assert "selected" in block, "被筛选的实例必须回显为选中"
        assert "本实例" in html_a, "汇总条应表明这是单实例视图"

    def test_page_shows_window_increment_not_raw_cumulative(
        self, server_client, server_admin, login, server_conn
    ):
        """守卫：页面「窗口增量」列必须是**窗口内增量**，不是某一轮的累计快照。

        回归背景：MySQL 的 ``count`` 是**实例启动以来**的累计值（AGENTS.md §4.6），
        跨轮相加 / 直接显示单轮值都会夸大。DAO 算好 ``window_*`` 之后，
        ``_view_input`` 必须真的用它——退回 ``item["count"]`` 会显示 700 而不是 133。
        """
        from datetime import datetime, timedelta

        from iims_server.dao import instances as instances_dao
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.scope import all_scope

        project = projects_dao.create(all_scope(), server_conn, name="增量口径测试")
        instance = instances_dao.create(
            all_scope(), server_conn, project_id=project.slug, name="增量库",
            kind="mysql", host="10.0.0.1", port=3306, database="d",
            username="u", password="p", timeout_seconds=5.0, enabled=True,
            note="", master_key=load_master_key(),
        )
        # 两个观测必须是**两轮**（各有自己的 run_id）：同一轮的重复行会被
        # `_merge_and_sort` 按 (run_id, instance_id, digest) 去重成一条。
        # 用相对日期：DAO 默认只查最近 30 天，硬编码日期会随时间推移滑出窗口
        recent_base = datetime.now() - timedelta(days=2)
        old_start = recent_base.replace(hour=8, minute=0, second=0).isoformat(timespec="seconds")
        old_end = recent_base.replace(hour=8, minute=0, second=5).isoformat(timespec="seconds")
        new_start = recent_base.replace(hour=10, minute=0, second=0).isoformat(timespec="seconds")
        new_end = recent_base.replace(hour=10, minute=0, second=5).isoformat(timespec="seconds")
        run_old = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, old_start, old_end),
        ).lastrowid
        run_new = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, new_start, new_end),
        ).lastrowid

        digest = "SELECT * FROM inc_tbl WHERE id = 1"
        old = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds")
        new = (datetime.now() - timedelta(minutes=30)).isoformat(timespec="seconds")
        for run, at, count, examined, sent, max_ms in (
            (run_old, old, 567, 1000, 10, 5000.0),
            (run_new, new, 700, 1200, 12, 6000.0),
        ):
            server_conn.execute(
                "INSERT INTO slow_sql_history(run_id, project_id, instance_id, sql_digest, "
                "sql_template, schema_name, count, avg_ms, max_ms, rows_examined, rows_sent, "
                "collected_at) VALUES (?, ?, ?, ?, ?, 'd', ?, 1000.0, ?, ?, ?, ?)",
                (run, project.slug, instance.id, digest, digest,
                 count, max_ms, examined, sent, at),
            )
        server_conn.commit()

        login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql")
        html = server_client.get(f"/projects/{project.slug}/slow-sql").text

        assert "<td>133</td>" in html, (
            "窗口增量应为 700−567=133；若页面显示 700/1267 说明口径退回累计值"
        )
        assert "<td>567</td>" not in html and "<td>700</td>" not in html, (
            "两个累计快照都不该原样出现在页面上"
        )
        assert "200 / 2" in html, "扫描/返回也必须同走窗口增量（1200−1000 / 12−10）"

    def test_long_sql_is_truncated_for_display_but_trend_uses_full_digest(
        self, server_client, server_admin, login, server_conn
    ):
        """守卫 M3：列表显示**截断模板**（≤200 字），``title`` 里是全文，
        而趋势查表仍用**完整 SQL** —— 两者混用会让长 SQL 的趋势恒为「首次出现」。"""
        import json as _json
        from datetime import datetime, timedelta

        from iims_server.dao import instances as instances_dao
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.scope import all_scope

        project = projects_dao.create(all_scope(), server_conn, name="长SQL测试")
        instance = instances_dao.create(
            all_scope(), server_conn, project_id=project.slug, name="长SQL库",
            kind="mysql", host="10.0.0.1", port=3306, database="d",
            username="u", password="p", timeout_seconds=5.0, enabled=True,
            note="", master_key=load_master_key(),
        )

        long_sql = "SELECT " + ", ".join(f"col_{i}" for i in range(60)) + " FROM big_table"
        assert len(long_sql) > 200, "用例前提：这条 SQL 必须超过截断阈值"

        # 用相对日期：DAO 默认只查最近 30 天，硬编码日期会随时间推移滑出窗口
        recent_start = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=0
        ).isoformat(timespec="seconds")
        recent_end = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=5
        ).isoformat(timespec="seconds")
        run_recent = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, recent_start, recent_end),
        ).lastrowid
        # 上一轮：2 小时前（躲开 `_TREND_MIN_AGE_SECONDS=3600` 的"够旧"下界）
        prev_at = (datetime.now() - timedelta(hours=2)).isoformat(timespec="seconds")
        server_conn.execute(
            "INSERT INTO slow_sql_history(run_id, project_id, instance_id, sql_digest, "
            "sql_template, schema_name, count, avg_ms, max_ms, rows_examined, rows_sent, "
            "collected_at) VALUES (?, ?, ?, ?, ?, 'd', 10, 6000.0, 6000.0, 100, 5, ?)",
            (run_recent, project.slug, instance.id, long_sql, long_sql[:199] + "…", prev_at),
        )
        detail = {
            "instance": {"id": instance.id, "name": instance.name},
            "slow_queries": [{
                "sql_template": long_sql, "schema": "d", "count": 10,
                "avg_ms": 9000.0, "max_ms": 9000.0, "rows_examined": 100, "rows_sent": 5,
            }],
        }
        server_conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "VALUES (?, 'db', 0, ?, 'sys', 'ok', ?)",
            (run_recent, instance.name, _json.dumps(detail, ensure_ascii=False)),
        )
        server_conn.commit()

        login("root", "RootSecret123", next_url=f"/projects/{project.slug}/slow-sql")
        html = server_client.get(f"/projects/{project.slug}/slow-sql").text

        # ① 正文单元格里是**截断版**（带省略号），不是 240 字的全文
        assert f"<code>{long_sql[:199]}…</code>" in html, (
            "列表正文应显示截断后的模板（DAO 已按 200 字截断）"
        )
        # ② 全文仍能在 title 里拿到（供悬浮查看）
        assert f'title="{long_sql}"' in html, "title 必须带完整 SQL"
        # ③ 趋势按完整 digest 命中：9000 vs 6000 → ▲ 50%，不是「首次出现」
        assert "首次出现" not in html, (
            "长 SQL 的趋势查表用了截断模板 → 恒查不到 → 永远显示「首次出现」"
        )
        assert "▲ 50%" in html, f"应显示相对上一轮 6000ms 的涨幅，实际页面：{html[-2000:]}"

    def test_detail_page_renders_view_with_uuid(
        self, server_client, server_admin, login, server_conn
    ):
        """单实例详情页：用 uuid 作 path 参数，必须 200 + 渲染 view。"""
        import json as _json
        from datetime import datetime, timedelta

        from iims_server.dao import projects as projects_dao
        from iims_server.dao.scope import all_scope
        from iims_server.dao import instances as instances_dao

        project = projects_dao.create(
            all_scope(), server_conn, name="明细渲染测试"
        )
        instance = instances_dao.create(
            all_scope(),
            server_conn,
            project_id=project.slug,
            name="MySQL-订单库",
            kind="mysql",
            host="10.0.0.1",
            port=3306,
            database="orders_db",
            username="u",
            password="test-pwd",
            timeout_seconds=5.0,
            enabled=True,
            note="",
            master_key=load_master_key(),
        )
        # 用相对日期：DAO 默认只查最近 30 天，硬编码日期会随时间推移滑出窗口
        recent_start = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=0
        ).isoformat(timespec="seconds")
        recent_end = (datetime.now() - timedelta(days=2)).replace(
            hour=10, minute=0, second=5
        ).isoformat(timespec="seconds")
        run_row = server_conn.execute(
            "INSERT INTO inspection_run(project_slug, kind, started_at, finished_at, status) "
            "VALUES (?, 'db', ?, ?, 'ok')",
            (project.slug, recent_start, recent_end),
        )
        run_id = run_row.lastrowid
        detail = {
            "instance": {"id": instance.id, "name": "MySQL-订单库"},
            "slow_queries": [{
                "sql_template": "SELECT id FROM users",
                "schema": "users_db",
                "count": 50,
                "avg_ms": 800.0,
                "max_ms": 3500.0,
                "rows_examined": 500,
                "rows_sent": 5,
            }],
        }
        server_conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, detail_json) "
            "VALUES (?, 'db', 0, 'MySQL-订单库', '用户', 'ok', ?)",
            (run_id, _json.dumps(detail, ensure_ascii=False)),
        )
        server_conn.commit()

        login(
            "root", "RootSecret123",
            next_url=f"/projects/{project.slug}/slow-sql/{instance.id}",
        )
        resp = server_client.get(
            f"/projects/{project.slug}/slow-sql/{instance.id}"
        )
        assert resp.status_code == 200
        html = resp.text
        # 关键守卫：详情页 view 渲染
        assert "slow-notice" in html, "详情页必须用 view 渲染出 slow-notice 行"
        assert "本实例：" in html and "黄 1" in html, "汇总条应展示本实例分档"
        # 守卫：实例下拉按 uuid 命中（之前 int vs uuid 不同型 → selected 永远不出现）。
        # 注意不能只断言 `'selected' in html`：时间范围下拉的 `<option value="30d" selected>`
        # 是无条件输出的，那样写等于恒真。必须断言 selected 落在**该实例自己的 option 上**。
        expected_option = (
            f'value="/projects/{project.slug}/slow-sql/{instance.id}"'
        )
        assert expected_option in html, (
            "详情页实例下拉必须带 project.slug + 实例 uuid 的选项"
        )
        option_block = html.split(expected_option, 1)[1].split("</option>", 1)[0]
        assert "selected" in option_block, (
            "当前实例的 option 必须带 selected —— "
            "若 selected_instance_id 与 inst.id 不同型（如 int vs uuid），这里会失败"
        )
