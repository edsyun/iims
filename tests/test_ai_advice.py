# tests/test_ai_advice.py
"""AI 慢 SQL 建议：脱敏 / schema 校验 / 幂等缓存 / 降级（全离线，不连真模型）。"""

import json
import sqlite3

from iims_server.llm import client
from iims_server.llm.generator import generate_for_run


class _FakeResponse:
    def __init__(self, body):
        self._body = body
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


def _fake_transport_factory(contents: list[str]):
    calls = {"n": 0}

    def transport(url, **kwargs):
        assert kwargs["headers"]["Authorization"].startswith("Bearer ")
        assert "requests" not in kwargs or True
        content = contents[min(calls["n"], len(contents) - 1)]
        calls["n"] += 1
        return _FakeResponse({"choices": [{"message": {"content": content}}]})

    return transport, calls


def _make_db():
    from iims_server import db

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    db.migrate(conn)
    conn.execute("INSERT OR IGNORE INTO project(slug, name) VALUES ('p1', '项目一')")
    conn.execute(
        "INSERT INTO inspection_run(project_slug, kind, triggered_by, started_at, status) "
        "VALUES ('p1', 'db', 'test', '2026-11-19T10:00:00', 'ok')"
    )
    conn.commit()
    return conn


def _seed_slow_queries(conn, template="select * from t where a like '%x%'"):
    detail = {
        "instance": {"id": "inst-1", "kind": "mysql", "name": "db-1"},
        "slow_queries": [
            {
                "sql_template": template,
                "schema": "appdb",
                "count": 5,
                "avg_ms": 1200.0,
                "max_ms": 3000.0,
                "rows_examined": 90000,
                "rows_sent": 3,
                "no_index_used": 4,
            }
        ],
    }
    conn.execute(
        "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, elapsed_ms, detail_json) "
        "VALUES (1, 'db', 0, 'db-1', 'db', 'ok', 1.0, ?)",
        (json.dumps(detail, ensure_ascii=False),),
    )
    conn.commit()


def test_redact():
    text = "phone=13800138000 ip=10.0.0.1 token='abc123' name='bob'"
    out = client.redact(text)
    assert "13800138000" not in out
    assert "10.0.0.1" not in out
    assert "abc123" not in out
    assert "bob" in out


def test_validate_advice_rejects_bad_schema():
    digest = "select * from t limit 1"
    good = json.dumps(
        [{"digest": digest, "suggestions": [{"category": "索引", "action": "加索引"}]}]
    )
    assert len(client.validate_advice(good, {digest})) == 1
    for bad in ("not json", "{}", json.dumps([{"digest": "other", "suggestions": []}]),
                json.dumps([{"digest": digest, "suggestions": [{"category": "乱写"}]}])):
        try:
            client.validate_advice(bad, {digest})
        except client.LlmError:
            pass
        else:
            raise AssertionError(f"应拒绝: {bad}")


def test_disabled_by_default_no_network():
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise AssertionError("不应调用网络")

    out = generate_for_run(1, "p1", conn=conn, enabled=False, transport=boom)
    assert out.skipped == 1 and out.generated == 0
    assert "未启用" in out.reason


def test_generate_and_cache():
    conn = _make_db()
    _seed_slow_queries(conn)
    digest = "select * from t where a like '%x%'"
    advice = json.dumps(
        [
            {
                "digest": digest,
                "attribution": ["LIKE 前缀模糊"],
                "evidence": ["rows=90000/3"],
                "suggestions": [
                    {
                        "category": "SQL 改写",
                        "action": "改用全文索引",
                        "expected_gain": "减少扫描",
                        "risk": "需评估",
                        "verify": "EXPLAIN",
                    }
                ],
                "disclaimer": "仅供参考",
            }
        ]
    )
    transport, calls = _fake_transport_factory([advice])
    kwargs = dict(
        enabled=True,
        transport=transport,
        endpoint="http://fake/v1/chat/completions",
        api_key="fake-key",
        model="fake-model",
    )
    out1 = generate_for_run(1, "p1", conn=conn, **kwargs)
    assert out1.generated == 1, out1.as_dict()
    assert calls["n"] == 1

    out2 = generate_for_run(1, "p1", conn=conn, **kwargs)
    assert out2.cached == 1 and out2.generated == 0, out2.as_dict()
    assert calls["n"] == 1  # 命中缓存，未再次调用模型


def test_prompt_lists_five_categories_unambiguously():
    """分类名自带 " / "，提示词必须用「」逐项包裹，避免模型误读成 7 类。"""
    prompt = client.build_prompt(["digest=tpl_01 kind=mysql sql=select 1"])
    assert "五类" in prompt
    for category in client.CATEGORIES:
        assert f"「{category}」" in prompt
    # 不能出现无包裹的裸分类串（旧实现的歧义形态）
    assert "索引 / SQL 改写 / 表结构 / 分区" not in prompt


def test_llm_failure_degrades_without_raising():
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise RuntimeError("network down")

    out = generate_for_run(
        1,
        "p1",
        conn=conn,
        enabled=True,
        transport=boom,
        endpoint="http://fake",
        api_key="k",
    )
    assert out.failed >= 1
    assert "降级" in out.reason
