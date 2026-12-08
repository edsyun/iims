# tests/test_server_alert_slow_sql_diagnosis.py
"""慢 SQL 告警增强（2026-11-22）：明细快照 + 只读证据采集 + AI 深度诊断。

全部离线：假连接注入（采集器）、`llm_gateway._TRANSPORT` 注入（模型）、
TestClient + 临时 SQLite（Web）——绝不连真实数据库与模型服务（AGENTS §2）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from iims_server.core.config import DB_SLOW_SQL_TOP_N
from iims_server.core.db_models import DbInstance, SlowSqlEntry
from iims_server import llm_gateway, slow_sql_diagnostics
from iims_server.alert_engine import process_alerts_for_run
from iims_server.dao import alert_snapshots as snapshots_dao
from iims_server.dao.scope import all_scope
from iims_server.llm import diagnosis
from iims_server.llm.client import LlmError

# ---------------------------------------------------------------------------
# 夹具与辅助


def _entry(template: str, *, schema: str = "shop", count: int = 12,
           avg_ms: float = 1820.0, max_ms: float = 4300.0,
           examined: int = 120000, sent: int = 42, **signals) -> SlowSqlEntry:
    return SlowSqlEntry(
        sql_template=template, schema=schema, count=count,
        avg_ms=avg_ms, max_ms=max_ms,
        rows_examined=examined, rows_sent=sent,
        sources={"类型": "MySQL"},
        **signals,
    )


def _db_report(checks: list) -> SimpleNamespace:
    return SimpleNamespace(checks=checks)


def _check(host: str, port: int, entries: list[SlowSqlEntry]) -> SimpleNamespace:
    return SimpleNamespace(
        instance=SimpleNamespace(host=host, port=port, kind="mysql"),
        prometheus_metrics={},
        slow_queries=entries,
    )


_MYSQL_TEMPLATE = "SELECT * FROM orders WHERE user_id = ? AND created_at > ?"


# ---------------------------------------------------------------------------
# A. 快照：engine 落库点 + DAO scope 过滤


class TestAlertSnapshot:
    def test_snapshot_written_on_unsuppressed_alert(self, server_conn, server_project):
        slug = server_project.slug
        entries = [_entry(f"SELECT {i} FROM t{i} WHERE id = ?") for i in range(6)]
        check = _check("10.0.0.8", 3306, entries)
        result = process_alerts_for_run(
            server_conn, slug, 1, {}, db_report=_db_report([check])
        )
        # 三维（2026-12-08）：6 条 → 规模 warning；max_ms=4300 → 严重度 warning。
        assert result["triggered"] == 2
        row = server_conn.execute(
            "SELECT alert_id, entries FROM alert_slow_sql_snapshot"
        ).fetchone()
        assert row is not None
        entries = json.loads(row["entries"])
        assert len(entries) == 6
        assert entries[0]["sql_template"] == "SELECT 0 FROM t0 WHERE id = ?"
        # 证据信号字段原样进快照（None = 不可得，不写 0）
        assert entries[0]["no_index_used"] is None

    def test_suppressed_trigger_writes_no_snapshot(self, server_conn, server_project,
                                                   monkeypatch):
        slug = server_project.slug
        check = _check("10.0.0.8", 3306,
                       [_entry(f"SELECT {i} FROM t{i} WHERE id = ?") for i in range(6)])
        # F-04：抑制只认触达成功（notified=1）的记录 —— 假邮件通道必成功。
        # 慢 SQL 走聚合邮件（2026-12-08 方案 C），两条通道都要假通。
        monkeypatch.setattr(
            "iims_server.alert_engine.email_notify.send_threshold_alert_email",
            lambda *args, **kwargs: SimpleNamespace(sent=True, reason=""),
        )
        monkeypatch.setattr(
            "iims_server.alert_engine.email_notify.send_slow_sql_grouped_email",
            lambda *args, **kwargs: SimpleNamespace(sent=True, reason=""),
        )
        process_alerts_for_run(server_conn, slug, 1, {}, db_report=_db_report([check]))
        # 第二轮同一问题：抑制窗口内 → suppressed 记录，不重复写快照
        process_alerts_for_run(server_conn, slug, 2, {}, db_report=_db_report([check]))
        alerts = server_conn.execute(
            "SELECT suppressed, COUNT(*) AS c FROM alert_records GROUP BY suppressed"
        ).fetchall()
        counts = {row["suppressed"]: row["c"] for row in alerts}
        # 每轮两个 trigger（规模 + 严重度）：首轮 2 条触达，次轮 2 条被抑制
        assert counts == {0: 2, 1: 2}
        assert server_conn.execute(
            "SELECT COUNT(*) AS c FROM alert_slow_sql_snapshot"
        ).fetchone()["c"] == 1

    def test_get_snapshot_scoped(self, server_conn, server_project):
        slug = server_project.slug
        from iims_server.dao.alert_records import create_record

        alert_id = create_record(
            all_scope(), server_conn, slug, ip="10.0.0.8",
            metric="slow_sql_count", value=6.0, threshold=5.0, level="warning",
        )
        snapshots_dao.save_snapshot(
            all_scope(), server_conn, slug, alert_id,
            [{"sql_template": _MYSQL_TEMPLATE}],
        )
        entries = snapshots_dao.get_snapshot(all_scope(), server_conn, slug, alert_id)
        assert entries is not None and len(entries) == 1
        # 跨项目（scope 不同）拿不到：join alert_records 复核生效
        from iims_server.dao.scope import Scope

        assert snapshots_dao.get_snapshot(
            Scope({"其他项目"}), server_conn, "其他项目", alert_id
        ) is None
        # 不存在的告警
        assert snapshots_dao.get_snapshot(all_scope(), server_conn, slug, 99999) is None

    def test_alert_row_delete_cascades_snapshot(self, server_conn, server_project):
        slug = server_project.slug
        from iims_server.dao.alert_records import create_record

        alert_id = create_record(
            all_scope(), server_conn, slug, ip="10.0.0.8",
            metric="slow_sql_count", value=6.0, threshold=5.0, level="warning",
        )
        snapshots_dao.save_snapshot(
            all_scope(), server_conn, slug, alert_id, [{"sql_template": _MYSQL_TEMPLATE}]
        )
        server_conn.execute("DELETE FROM alert_records WHERE id = ?", (alert_id,))
        assert server_conn.execute(
            "SELECT COUNT(*) AS c FROM alert_slow_sql_snapshot"
        ).fetchone()["c"] == 0


# ---------------------------------------------------------------------------
# B. 采集器纯函数


class TestDiagnosticsPure:
    def test_extract_tables(self):
        assert slow_sql_diagnostics.extract_tables(
            "SELECT * FROM orders WHERE id = ?", "shop"
        ) == [("shop", "orders")]
        assert slow_sql_diagnostics.extract_tables(
            "SELECT * FROM `shop`.`orders` o JOIN users u ON 1=1"
        ) == [("shop", "orders"), ("", "users")]
        assert slow_sql_diagnostics.extract_tables(
            "UPDATE orders SET a=1 WHERE id=?"
        ) == [("", "orders")]
        assert slow_sql_diagnostics.extract_tables("SELECT 1") == []
        assert slow_sql_diagnostics.extract_tables("") == []

    def test_ident_ok(self):
        assert slow_sql_diagnostics.ident_ok("orders")
        assert slow_sql_diagnostics.ident_ok("t_1$")
        assert not slow_sql_diagnostics.ident_ok("")
        assert not slow_sql_diagnostics.ident_ok("a; drop")
        assert not slow_sql_diagnostics.ident_ok("a-b")
        assert not slow_sql_diagnostics.ident_ok("a b")

    def test_summarize_explain(self):
        raw = json.dumps({
            "query_block": {
                "select_id": 1,
                "cost_info": {"query_cost": "120.50"},
                "table": {
                    "table_name": "orders",
                    "access_type": "ALL",
                    "key": None,
                    "rows_examined_per_scan": 1200000,
                    "filtered": 10.0,
                    "using_temporary_table": True,
                },
            }
        })
        summary = slow_sql_diagnostics.summarize_explain(raw)
        assert summary["query_cost"] == "120.50"
        assert summary["tables"][0]["access_type"] == "ALL"
        assert summary["tables"][0]["using_temporary_table"] is True
        assert "key" not in summary["tables"][0]
        assert slow_sql_diagnostics.summarize_explain("not-json") is None

    def test_is_explainable(self):
        assert slow_sql_diagnostics.is_explainable("SELECT * FROM t")
        assert not slow_sql_diagnostics.is_explainable("INSERT INTO t VALUES (1)")
        assert not slow_sql_diagnostics.is_explainable("SELECT 1; DROP TABLE t")
        assert not slow_sql_diagnostics.is_explainable(None)
        assert not slow_sql_diagnostics.is_explainable("")


# ---------------------------------------------------------------------------
# C. 采集器编排（假连接）


class _FakeCursor:
    """按 SQL 片段分派的假游标（PyMySQL 元组行形态，与真实驱动一致）。"""

    def __init__(self, routes: dict[str, list] | None = None):
        self.routes = routes or {}
        self.executed: list[str] = []

    def execute(self, sql, params=None):
        self.executed.append(sql)
        self._last_sql = sql

    def _rows(self):
        for key, rows in self.routes.items():
            if key in self._last_sql:
                return rows
        return []

    def fetchone(self):
        rows = self._rows()
        return rows[0] if rows else None

    def fetchall(self):
        return list(self._rows())


class _FakeConn:
    def __init__(self, routes=None):
        self.cursor_obj = _FakeCursor(routes)
        self.closed = False

    def cursor(self):
        return self.cursor_obj

    def close(self):
        self.closed = True


_EXPLAIN_JSON = json.dumps({
    "query_block": {
        "select_id": 1,
        "cost_info": {"query_cost": "55.00"},
        "table": {"table_name": "orders", "access_type": "ref",
                  "key": "idx_user", "rows_examined_per_scan": 120},
    }
})


def _fake_routes() -> dict[str, list]:
    return {
        "events_statements_history_long": [("SELECT * FROM orders WHERE user_id = 7",)],
        "EXPLAIN": [(_EXPLAIN_JSON,)],
        "SHOW CREATE TABLE": [("orders", "CREATE TABLE `orders` (`id` int)")],
        "SHOW INDEX": [("orders", 0, "idx_user", 1, "user_id")],
        "information_schema.TABLES": [(8_500_000, 1_200_000_000, 300_000_000)],
    }


class TestCollectEvidence:
    def _routes(self) -> dict[str, list]:
        return _fake_routes()

    def test_mysql_full_path(self):
        instance = DbInstance(name="x", kind="mysql", host="h", port=3306,
                              username="u", password="p")
        conn = _FakeConn(self._routes())
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": _MYSQL_TEMPLATE, "schema": "shop"}],
            _connect=lambda _inst: conn,
        )
        assert outcome.note == ""
        ev = outcome.evidence[_MYSQL_TEMPLATE]
        assert ev["kind"] == "mysql"
        assert ev["real_sql"] == "SELECT * FROM orders WHERE user_id = 7"
        assert ev["explain"]["query_cost"] == "55.00"
        assert ev["explain"]["tables"][0]["key"] == "idx_user"
        assert ev["tables"] == ["shop.orders"]
        table_ev = ev["table_evidence"][0]
        assert table_ev["ddl"].startswith("CREATE TABLE")
        assert table_ev["indexes"][0]["name"] == "idx_user"
        assert table_ev["scale"]["rows_estimate"] == 8_500_000
        assert conn.closed, "采集结束必须关闭连接"

    def test_real_sql_unavailable_degrades(self):
        instance = DbInstance(name="x", kind="mysql", host="h", port=3306)
        # 只有表级证据的路由：history / current / EXPLAIN 都查不到
        conn = _FakeConn({
            "SHOW CREATE TABLE": [("orders", "CREATE TABLE `orders` (`id` int)")],
            "SHOW INDEX": [("orders", 0, "idx_user", 1, "user_id")],
            "information_schema.TABLES": [(8_500_000, 1_200_000_000, 300_000_000)],
        })
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": _MYSQL_TEMPLATE, "schema": "shop"}],
            _connect=lambda _inst: conn,
        )
        ev = outcome.evidence[_MYSQL_TEMPLATE]
        assert ev["real_sql"] is None
        assert ev["explain"] is None
        assert any("真实语句不可得" in err for err in ev["errors"])
        # 表结构 / 规模证据不受影响（不需要真实 SQL）
        assert ev["table_evidence"][0]["scale"]["rows_estimate"] == 8_500_000

    def test_doris_uses_stmt_as_real_sql(self):
        instance = DbInstance(name="x", kind="doris", host="h", port=9030)
        template = "SELECT * FROM doris_t WHERE day = '2026-01-01'"
        routes = {"EXPLAIN": [("PLAN FRAGMENT 0\n" * 3,)]}
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": template, "schema": "doris_db"}],
            _connect=lambda _inst: _FakeConn(routes),
        )
        ev = outcome.evidence[template]
        assert ev["kind"] == "doris"
        assert ev["real_sql"] == template
        assert ev["explain"]["text_rows"]

    def test_doris_write_statement_not_explained(self):
        instance = DbInstance(name="x", kind="doris", host="h", port=9030)
        template = "INSERT INTO t SELECT * FROM t2"
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": template}], _connect=lambda _inst: _FakeConn({})
        )
        ev = outcome.evidence[template]
        assert ev["real_sql"] is None
        assert ev["explain"] is None

    def test_connection_failure_degrades(self):
        instance = DbInstance(name="x", kind="mysql", host="h", port=3306)
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": _MYSQL_TEMPLATE}],
            _connect=lambda _inst: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert outcome.evidence == {}
        assert "证据采集失败" in outcome.note

    def test_table_whitelist_skips_weird_names(self):
        instance = DbInstance(name="x", kind="mysql", host="h", port=3306)
        template = "SELECT * FROM `bad-table` WHERE id = 1"
        outcome = slow_sql_diagnostics.collect_evidence(
            instance, [{"sql_template": _MYSQL_TEMPLATE}, {"sql_template": template}],
            _connect=lambda _inst: _FakeConn(self._routes()),
        )
        ev = outcome.evidence[template]
        # 边界 lookahead：`bad-table` 剥反引号后 "bad" 后面跟着 "-"（非边界），
        # 整段放弃——绝不把截断出来的错误表名拿去代查
        assert ev["tables"] == []
        assert ev["table_evidence"] == []

    def test_top_n_entries_do_not_explode_queries(self):
        # TopN 上限内条数各自独立成证据；同 digest 不重复采集
        entries = [{"sql_template": _MYSQL_TEMPLATE}, {"sql_template": _MYSQL_TEMPLATE}]
        outcome = slow_sql_diagnostics.collect_evidence(
            DbInstance(name="x", kind="mysql", host="h", port=3306),
            entries, _connect=lambda _inst: _FakeConn(self._routes()),
        )
        assert len(outcome.evidence) == 1


# ---------------------------------------------------------------------------
# D. llm.diagnosis：输入哈希 / 校验 / 组包脱敏


class TestDiagnosisPrompt:
    def _validated_item(self) -> dict:
        return {
            "digest": _MYSQL_TEMPLATE,
            "attribution": ["疑似缺索引", "高扫描返回比"],
            "evidence": ["EXPLAIN: type=ALL"],
            "explain_findings": [{"aspect": "访问类型", "finding": "全表扫描",
                                  "evidence": "access_type=ALL"}],
            "data_scale": {"rows_estimate": 8_500_000, "data_mb": None,
                           "comment": "规模已达临界（估算）"},
            "suggestions": [{"category": "索引", "action": "建 (user_id, created_at) 复合索引",
                             "expected_gain": "扫描行降 99%", "risk": "写入放大",
                             "verify": "EXPLAIN SELECT ..."}],
            "priority": 1,
            "disclaimer": "",
        }

    def test_input_hash_stable_and_evidence_sensitive(self):
        entry = {"sql_template": _MYSQL_TEMPLATE, "count": 12}
        ev1 = {"indexes": ["idx_a"]}
        ev2 = {"indexes": ["idx_b"]}
        h1 = diagnosis.diagnosis_input_hash(_MYSQL_TEMPLATE, entry, ev1)
        assert h1 == diagnosis.diagnosis_input_hash(_MYSQL_TEMPLATE, entry, ev1)
        assert h1 != diagnosis.diagnosis_input_hash(_MYSQL_TEMPLATE, entry, ev2)
        entry2 = dict(entry, count=13)
        assert h1 != diagnosis.diagnosis_input_hash(_MYSQL_TEMPLATE, entry2, ev1)

    def test_validate_ok(self):
        item = self._validated_item()
        raw = json.dumps([item])
        out = diagnosis.validate_diagnosis(raw, {_MYSQL_TEMPLATE})
        assert out[0]["digest"] == _MYSQL_TEMPLATE
        assert out[0]["suggestions"][0]["category"] == "索引"
        assert out[0]["disclaimer"]  # 空声明被默认值补上

    def test_validate_rejects(self):
        with pytest.raises(LlmError):
            diagnosis.validate_diagnosis("not json", {_MYSQL_TEMPLATE})
        with pytest.raises(LlmError):
            diagnosis.validate_diagnosis("{}", {_MYSQL_TEMPLATE})
        bad_digest = self._validated_item() | {"digest": "别处的语句"}
        with pytest.raises(LlmError, match="digest"):
            diagnosis.validate_diagnosis(json.dumps([bad_digest]), {_MYSQL_TEMPLATE})
        bad_category = self._validated_item() | {}
        bad_category["suggestions"] = [{"category": "玄学", "action": "x"}]
        with pytest.raises(LlmError, match="分类"):
            diagnosis.validate_diagnosis(json.dumps([bad_category]), {_MYSQL_TEMPLATE})
        with pytest.raises(LlmError, match="空数组"):
            diagnosis.validate_diagnosis(json.dumps([]), {_MYSQL_TEMPLATE})

    def test_prompt_redacts_and_carries_context(self):
        entry = {
            "sql_template": "SELECT * FROM orders WHERE phone = '13812345678'",
            "count": 3, "avg_ms": 900.0, "max_ms": 1200.0,
            "rows_examined": 10, "rows_sent": 1,
            "no_index_used": 3, "select_scan": None,
        }
        evidence = {
            "SELECT * FROM orders WHERE phone = '13812345678'": {
                "kind": "mysql", "errors": [], "real_sql": None,
                "explain": None, "table_evidence": [],
            }
        }
        prompt = diagnosis.build_diagnosis_prompt(
            {"instance_kind": "mysql", "alert_value": 6.0, "alert_threshold": 5.0},
            [entry], evidence,
        )
        assert "13812345678" not in prompt, "手机号必须脱敏后才出网"
        assert "<PHONE>" in prompt
        assert "alert_threshold=5.0" in prompt or "阈值=5.0" in prompt
        assert "no_index_used=3" in prompt
        assert "select_scan=不可得" in prompt
        assert "host" not in prompt.lower().replace("history_long", ""), "提示词不携带主机信息"


# ---------------------------------------------------------------------------
# E. 端点 Web 冒烟（离线：假连接 + 假模型传输）


def _fake_llm_response(payload: list[dict]) -> object:
    content = json.dumps(payload, ensure_ascii=False)
    return SimpleNamespace(
        status_code=200,
        json=lambda: {"choices": [{"message": {"content": content}}]},
    )


def _diag_item(template: str) -> dict:
    return {
        "digest": template,
        "attribution": ["疑似缺索引"],
        "evidence": ["EXPLAIN: type=ref"],
        "explain_findings": [],
        "data_scale": {"rows_estimate": 8_500_000, "data_mb": None,
                       "comment": "估算行数较大"},
        "suggestions": [{"category": "索引", "action": "建复合索引",
                         "expected_gain": "-", "risk": "-", "verify": "EXPLAIN ..."}],
        "priority": 1,
        "disclaimer": "",
    }


class TestDiagnosisEndpoint:
    def _seed(self, server_app, host="10.0.0.9", port=3306):
        from iims_server import db, paths
        from iims_server.dao import instances as instances_dao
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.alert_records import create_record

        master_key = server_app[1]
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="诊断演示项目")
        inst = instances_dao.create(
            all_scope(), conn, project.slug,
            name="诊断演示-订单库", kind="mysql", host=host, port=port,
            username="insp", password="pass", database="shop",
            timeout_seconds=3.0, enabled=True, note="",
            master_key=master_key,
        )
        alert_id = create_record(
            all_scope(), conn, project.slug, ip=f"{host}:{port}",
            metric="slow_sql_count", value=6.0, threshold=5.0, level="warning",
        )
        snapshots_dao.save_snapshot(
            all_scope(), conn, project.slug, alert_id,
            [dict(_asdict_entry(_entry(_MYSQL_TEMPLATE)))],
        )
        conn.close()
        return project.slug, alert_id, inst.id

    def test_requires_csrf(self, server_app, server_client, login, server_admin):
        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = self._seed(server_app)
        resp = server_client.post(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-diagnosis",
            follow_redirects=False,
        )
        assert resp.status_code == 400

    def test_unconfigured_llm_never_touches_instance(
        self, server_app, server_client, login, server_admin, monkeypatch
    ):
        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = self._seed(server_app)

        def _boom(*_a, **_k):
            raise AssertionError("未配置 LLM 时绝不允许连实例代查证据")

        monkeypatch.setattr(slow_sql_diagnostics, "collect_evidence", _boom)
        from tests.conftest import extract_csrf

        page = server_client.get(f"/projects/{slug}/alerts")
        resp = server_client.post(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-diagnosis",
            headers={"X-CSRF-Token": extract_csrf(page.text)},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["status"] == "unavailable"
        assert "IIMS_LLM_BASE_URL" in body["reason"]

    def test_full_flow_and_cache(
        self, server_app, server_client, login, server_admin, monkeypatch
    ):
        from tests.conftest import extract_csrf

        login(server_admin[0].username, server_admin[1])
        slug, alert_id, inst_id = self._seed(server_app)
        monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://llm.internal:8000")
        monkeypatch.setenv(llm_gateway.MODEL_ENV, "qwen2.5-7b")

        # 采集器连库 → 假连接；模型 → 假传输（计数器）
        monkeypatch.setattr(
            slow_sql_diagnostics, "open_mysql_connection",
            lambda inst: _FakeConn(_fake_routes()),
        )
        calls = {"n": 0}

        def _fake_post(_url, **_kwargs):
            calls["n"] += 1
            return _fake_llm_response([_diag_item(_MYSQL_TEMPLATE)])

        monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", _fake_post)

        token = extract_csrf(server_client.get(f"/projects/{slug}/alerts").text)
        resp = server_client.post(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-diagnosis",
            headers={"X-CSRF-Token": token}, follow_redirects=False,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True and body["status"] == "ok"
        assert body["cached"] is False
        assert body["items"][0]["digest"] == _MYSQL_TEMPLATE
        assert body["items"][0]["suggestions"][0]["category"] == "索引"
        assert calls["n"] == 1

        # 同输入第二次点按：命中缓存，不再调模型（也不重连实例——fake 连接被
        # 消费即断言成功；这里断言模型零调用）
        resp2 = server_client.post(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-diagnosis",
            headers={"X-CSRF-Token": token}, follow_redirects=False,
        )
        body2 = resp2.json()
        assert body2["status"] == "ok" and body2["cached"] is True
        assert calls["n"] == 1, "缓存命中时不得重复出网"

        # 证据变化（索引清单变了）→ input_hash 变 → 重新出网
        from iims_server import db, paths as _paths

        conn = db.connect(_paths.db_file())
        row = conn.execute(
            "SELECT input_hash FROM ai_slow_sql_diagnosis"
        ).fetchone()
        conn.execute(
            "UPDATE ai_slow_sql_diagnosis SET input_hash = 'sha256:old' WHERE input_hash = ?",
            (row["input_hash"],),
        )
        conn.commit()
        conn.close()
        resp3 = server_client.post(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-diagnosis",
            headers={"X-CSRF-Token": token}, follow_redirects=False,
        )
        assert resp3.json()["cached"] is False
        assert calls["n"] == 2

    def test_detail_page_renders_snapshot(
        self, server_app, server_client, login, server_admin
    ):

        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = self._seed(server_app)
        page = server_client.get(f"/projects/{slug}/alerts/{alert_id}")
        assert page.status_code == 200
        assert "触发轮次慢 SQL 明细" in page.text
        assert "orders" in page.text
        assert "TopN 明细" in page.text
        assert "aiDiagnosisBtn" in page.text

    def test_detail_page_shows_full_sql_expandable(
        self, server_app, server_client, login, server_admin
    ):
        """SQL 列给全文 + 展开块 + 复制按钮（2026-12-09：此前只有 160 字截断的 title）。"""
        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = self._seed(server_app)
        page = server_client.get(f"/projects/{slug}/alerts/{alert_id}")
        from html import escape

        full = escape(_MYSQL_TEMPLATE, quote=True)
        assert full in page.text, "表格 title / 展开块都要有完整模板"
        assert 'class="sql-full"' in page.text
        assert f'data-copy="{full}"' in page.text
        assert "归一模板" in page.text, "含 ? 占位的模板必须标注不能直接执行"
        assert "sqlDetail1" in page.text, "展开行锚点"

    def test_other_slow_sql_metrics_get_guidance(
        self, server_app, server_client, login, server_admin
    ):
        """最慢耗时 / 突增 / 速率三条告警没有快照时，要给引导而不是空白。"""
        from iims_server import db, paths
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.alert_records import create_record

        login(server_admin[0].username, server_admin[1])
        slug, _, _ = self._seed(server_app)
        conn = db.connect(paths.db_file())
        alert_id = create_record(
            all_scope(), conn, slug, ip="10.0.0.9:3306",
            metric="slow_sql_max_ms", value=516358.0, threshold=10000.0,
            level="critical",
        )
        conn.close()
        page = server_client.get(f"/projects/{slug}/alerts/{alert_id}")
        assert page.status_code == 200
        assert "触发轮次慢 SQL 明细" in page.text
        assert "未落明细快照" in page.text
        assert "/slow-sql" in page.text, "引导入口指向慢 SQL 监控页"
        assert "按「最慢」排序列即可定位" in page.text
        assert "aiDiagnosisBtn" not in page.text, "非条数指标不渲染深度诊断入口"

    def test_max_ms_alert_filters_snapshot_by_value(
        self, server_app, server_client, login, server_admin
    ):
        """最慢耗时告警：有快照时只留 ≥ 告警值的语句，并说明裁剪口径。"""
        from iims_server import db, paths
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.alert_records import create_record

        login(server_admin[0].username, server_admin[1])
        master_key = server_app[1]
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="最慢耗时告警项目")
        alert_id = create_record(
            all_scope(), conn, project.slug, ip="10.0.0.11:3306",
            metric="slow_sql_max_ms", value=4000.0, threshold=1000.0,
            level="critical",
        )
        snapshots_dao.save_snapshot(
            all_scope(), conn, project.slug, alert_id,
            [
                dict(_asdict_entry(_entry("SELECT * FROM slow_one WHERE id = ?",
                                         max_ms=5000.0))),
                dict(_asdict_entry(_entry("SELECT * FROM fast_two WHERE id = ?",
                                         max_ms=800.0))),
            ],
        )
        conn.close()
        assert master_key  # 夹具只为建库，不影响断言
        page = server_client.get(f"/projects/{project.slug}/alerts/{alert_id}")
        assert page.status_code == 200
        assert "slow_one" in page.text
        assert "fast_two" not in page.text
        assert "仅显示最慢耗时 ≥ 4000 ms 的语句" in page.text

    def test_detail_page_history_alert_shows_unavailable(
        self, server_app, server_client, login, server_admin
    ):
        from iims_server import db, paths
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.alert_records import create_record

        login(server_admin[0].username, server_admin[1])
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="历史告警项目")
        alert_id = create_record(
            all_scope(), conn, project.slug, ip="10.0.0.7:3306",
            metric="slow_sql_count", value=6.0, threshold=5.0, level="warning",
        )
        conn.close()
        page = server_client.get(f"/projects/{project.slug}/alerts/{alert_id}")
        assert page.status_code == 200
        assert "明细快照不可得" in page.text
        assert "aiDiagnosisBtn" not in page.text, "无快照不渲染诊断入口"


def _asdict_entry(entry: SlowSqlEntry) -> dict:
    from dataclasses import asdict

    return asdict(entry)


# TopN 口径守卫：告警值语义（明细打满 ≠ 总数）——超上限条目不进快照（采集侧已裁），
# 这里钉住引擎快照条数与 DB_SLOW_SQL_TOP_N 的关系。
def test_snapshot_entries_capped_by_collector_semantics(server_conn, server_project):
    entries = [_entry(f"SELECT {i} FROM t{i} WHERE id = ?") for i in range(DB_SLOW_SQL_TOP_N + 3)]
    check = _check("10.0.0.10", 3306, entries[:DB_SLOW_SQL_TOP_N])
    process_alerts_for_run(server_conn, server_project.slug, 1, {}, db_report=_db_report([check]))
    row = server_conn.execute("SELECT entries FROM alert_slow_sql_snapshot").fetchone()
    assert len(json.loads(row["entries"])) == DB_SLOW_SQL_TOP_N


# 页面侧「哪些指标要给语句明细」的集合必须与引擎检测的四档一致——漏一个就是
# 「告警触发了，详情页却只显示指标名、没有语句」（2026-12-09 修的就是这个）。
def test_slow_sql_metric_sets_aligned():
    from iims_server.alert_engine import _SLOW_SQL_METRICS
    from iims_server.web.routes_alert_pages import _SLOW_SQL_ALERT_METRICS

    assert set(_SLOW_SQL_METRICS) == set(_SLOW_SQL_ALERT_METRICS)


# ---------------------------------------------------------------------------
# F. 「查看完整 SQL」（events_statements_history_long 原文）——离线


class TestFetchRealSql:
    """`slow_sql_diagnostics.fetch_real_sql`：与诊断链路同一取数实现，单独入口。"""

    def test_mysql_returns_literal_sql_from_history_long(self):
        conn = _FakeConn(_fake_routes())
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="mysql", host="h", port=3306,
                       username="u", password="p"),
            _MYSQL_TEMPLATE,
            _connect=lambda _inst: conn,
        )
        assert outcome.ok
        assert outcome.sql_text == "SELECT * FROM orders WHERE user_id = 7"
        assert "history_long" in outcome.source
        assert conn.closed, "取完必须关连接（明文口令只活在这段生命周期）"
        # 只查 P_S，不执行/不 EXPLAIN
        assert all("explain" not in s.lower() for s in conn.cursor_obj.executed)

    def test_falls_back_to_current_when_long_unavailable(self):
        routes = {"events_statements_current": [("SELECT * FROM orders WHERE user_id = 9",)]}
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="mysql", host="h", port=3306),
            _MYSQL_TEMPLATE, _connect=lambda _inst: _FakeConn(routes),
        )
        assert outcome.ok
        assert "user_id = 9" in outcome.sql_text

    def test_no_match_is_unavailable_not_error(self):
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="mysql", host="h", port=3306),
            _MYSQL_TEMPLATE, _connect=lambda _inst: _FakeConn({}),
        )
        assert not outcome.ok
        assert "不可得" in outcome.reason

    def test_connection_failure_degrades(self):
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="mysql", host="h", port=3306),
            _MYSQL_TEMPLATE,
            _connect=lambda _inst: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        assert not outcome.ok
        assert "连接实例失败" in outcome.reason

    def test_doris_explains_no_performance_schema(self):
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="doris", host="h", port=9030), "SELECT 1"
        )
        assert not outcome.ok
        assert "performance_schema" in outcome.reason
        assert "审计日志" in outcome.reason

    def test_empty_template(self):
        outcome = slow_sql_diagnostics.fetch_real_sql(
            DbInstance(name="x", kind="mysql", host="h", port=3306), ""
        )
        assert not outcome.ok


class TestRealSqlEndpoint:
    """`GET .../alerts/{id}/slow-sql-text`：页面按需回查原文（不连真库）。"""

    def test_returns_literal_sql(self, server_app, server_client, login, server_admin,
                                 monkeypatch):
        from iims_server import slow_sql_diagnostics as diag_mod

        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = TestDiagnosisEndpoint()._seed(server_app)
        called: dict = {}

        def fake(instance, template, **_kw):
            called["template"] = template
            return diag_mod.RealSqlOutcome(
                sql_text="SELECT * FROM orders WHERE user_id = 7 AND created_at > '2026-12-01'",
                source="events_statements_history_long / events_statements_current",
            )

        monkeypatch.setattr(diag_mod, "fetch_real_sql", fake)
        resp = server_client.get(f"/projects/{slug}/alerts/{alert_id}/slow-sql-text?index=0")
        data = resp.json()
        assert data["ok"] is True
        assert "user_id = 7" in data["sql"]
        assert called["template"] == _MYSQL_TEMPLATE

    def test_unavailable_degrades_to_reason(self, server_app, server_client, login,
                                            server_admin, monkeypatch):
        from iims_server import slow_sql_diagnostics as diag_mod

        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = TestDiagnosisEndpoint()._seed(server_app)
        monkeypatch.setattr(
            diag_mod, "fetch_real_sql",
            lambda *a, **k: diag_mod.RealSqlOutcome(reason="真实语句不可得（未开启 consumer）"),
        )
        data = server_client.get(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-text?index=0"
        ).json()
        assert data["ok"] is False
        assert "未开启 consumer" in data["reason"]

    def test_index_out_of_range(self, server_app, server_client, login, server_admin):
        login(server_admin[0].username, server_admin[1])
        slug, alert_id, _ = TestDiagnosisEndpoint()._seed(server_app)
        data = server_client.get(
            f"/projects/{slug}/alerts/{alert_id}/slow-sql-text?index=99"
        ).json()
        assert data["ok"] is False
        assert "越界" in data["reason"]

    def test_non_slow_sql_alert_rejected(self, server_app, server_client, login,
                                         server_admin):
        from iims_server import db, paths
        from iims_server.dao import projects as projects_dao
        from iims_server.dao.alert_records import create_record

        login(server_admin[0].username, server_admin[1])
        conn = db.connect(paths.db_file())
        project = projects_dao.create(all_scope(), conn, name="磁盘告警项目")
        alert_id = create_record(
            all_scope(), conn, project.slug, ip="10.0.0.20", metric="disk_usage",
            value=95.0, threshold=90.0, level="warning",
        )
        conn.close()
        data = server_client.get(
            f"/projects/{project.slug}/alerts/{alert_id}/slow-sql-text?index=0"
        ).json()
        assert data["ok"] is False
        assert "不是慢 SQL" in data["reason"]
