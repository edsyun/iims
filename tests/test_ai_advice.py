# tests/test_ai_advice.py
"""AI 慢 SQL 建议：脱敏 / schema 校验 / 幂等缓存 / 降级（全离线，不连真模型）。

provider 配置 2026-11-22 起统一走 `llm_gateway` 的 `IIMS_LLM_*`：用例 setenv 配置 +
monkeypatch `llm_gateway._TRANSPORT` 注入假传输（与 test_server_llm_gateway 同款），
绝不连真网络。
"""

import json
import sqlite3

import pytest

from iims_server import llm_gateway
from iims_server.llm import client
from iims_server.llm.generator import generate_for_run


class _FakeResponse:
    def __init__(self, body, status_code=200):
        self._body = body
        self.status_code = status_code

    def json(self):
        return self._body


def _fake_transport_factory(contents: list[str]):
    calls = {"n": 0}

    def transport(url, **kwargs):
        assert url.endswith("/chat/completions")
        assert kwargs["headers"]["Authorization"].startswith("Bearer ")
        content = contents[min(calls["n"], len(contents) - 1)]
        calls["n"] += 1
        return _FakeResponse({"choices": [{"message": {"content": content}}]})

    return transport, calls


@pytest.fixture(autouse=True)
def _isolate_llm_env(monkeypatch):
    """隔离真实环境：LLM 变量一律清空，用例显式 setenv 自己需要的。"""
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV, "IIMS_AI_ADVICE_ENABLED",
        "IIMS_AI_ADVICE_TOP_N",
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(monkeypatch):
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://fake")
    monkeypatch.setenv(llm_gateway.API_KEY_ENV, "fake-key")
    monkeypatch.setenv(llm_gateway.MODEL_ENV, "fake-model")


def _make_db():
    from iims_server import db

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    db.migrate(conn)
    # inspection_run 有两条外键：project_slug→project(slug) 与
    # triggered_by→user(username)（迁移 0011 重建后 triggered_by 可空）。
    # 原夹具两处都不满足：project 行因 NOT NULL 列不全被 INSERT OR IGNORE 静默
    # 跳过、'test' 用户又不存在，8 例同源炸 FOREIGN KEY constraint failed。
    # 按其他夹具（test_server_db._insert_project、test_server_slow_sql_api）的
    # 口径补全 project 整行，triggered_by 干脆省略。
    conn.execute(
        "INSERT INTO project(slug, project_id, name, created_at, updated_at) VALUES (?,?,?,?,?)",
        ("p1", "pid-p1", "项目一", "2026-11-19T10:00:00", "2026-11-19T10:00:00"),
    )
    conn.execute(
        "INSERT INTO inspection_run(project_slug, kind, started_at, status) "
        "VALUES ('p1', 'db', '2026-11-19T10:00:00', 'ok')"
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


def test_disabled_by_default_no_network(monkeypatch):
    """默认（env 未设）即关闭：零出网。"""
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise AssertionError("不应调用网络")

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", boom)
    out = generate_for_run(1, "p1", conn=conn)
    assert out.skipped == 1 and out.generated == 0
    assert "未启用" in out.reason


def test_unconfigured_base_url_skips(monkeypatch):
    """开了闸门但 IIMS_LLM_BASE_URL 为空：skip 且零出网（provider 配置统一后的语义）。"""
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise AssertionError("不应调用网络")

    monkeypatch.setenv("IIMS_AI_ADVICE_ENABLED", "1")
    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", boom)
    out = generate_for_run(1, "p1", conn=conn)
    assert out.skipped == 1
    assert "IIMS_LLM_BASE_URL" in out.reason


def test_enabled_flag_is_read_at_call_time(monkeypatch):
    """闸门按调用时读（2026-11-22 修掉导入期固读）：同进程内改 env 立即生效。"""
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise AssertionError("不应调用网络")

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", boom)
    monkeypatch.setenv("IIMS_AI_ADVICE_ENABLED", "0")
    out = generate_for_run(1, "p1", conn=conn)
    assert out.skipped == 1 and "未启用" in out.reason

    # 同进程内改 env：闸门放行，走到 gateway 调用层（用 500 假响应证明真的出了调用）
    monkeypatch.setenv("IIMS_AI_ADVICE_ENABLED", "1")
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://fake")
    monkeypatch.setenv(llm_gateway.MODEL_ENV, "fake-model")
    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse({}, status_code=500),
    )
    out = generate_for_run(1, "p1", conn=conn)
    assert out.skipped == 0
    assert "HTTP 500" in out.reason


def test_generate_and_cache(monkeypatch):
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
    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", transport)
    _configure(monkeypatch)

    out1 = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out1.generated == 1, out1.as_dict()
    assert out1.entries[0]["model"] == "fake-model"  # 留痕 model 来自 IIMS_LLM_MODEL
    assert calls["n"] == 1

    out2 = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out2.cached == 1 and out2.generated == 0, out2.as_dict()
    assert calls["n"] == 1  # 命中缓存，未再次调用模型


def test_payload_shape_temperature_zero_no_max_tokens(monkeypatch):
    """慢 SQL 建议的请求形态钉住：temperature=0（JSON 稳定）、不传 max_tokens（批量 JSON 不套 700 截断）。"""
    conn = _make_db()
    _seed_slow_queries(conn)
    digest = "select * from t where a like '%x%'"
    advice = json.dumps(
        [{"digest": digest, "suggestions": [{"category": "索引", "action": "加索引"}]}]
    )
    captured = {}

    def transport(url, **kwargs):
        captured.update(url=url, kwargs=kwargs)
        return _FakeResponse({"choices": [{"message": {"content": advice}}]})

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", transport)
    _configure(monkeypatch)
    out = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out.generated == 1, out.as_dict()
    body = captured["kwargs"]["json"]
    assert body["temperature"] == 0
    assert "max_tokens" not in body
    assert body["stream"] is False
    assert "只返回 JSON" in body["messages"][0]["content"]


def test_prompt_lists_five_categories_unambiguously():
    """分类名自带 " / "，提示词必须用「」逐项包裹，避免模型误读成 7 类。"""
    prompt = client.build_prompt(["digest=tpl_01 kind=mysql sql=select 1"])
    assert "五类" in prompt
    for category in client.CATEGORIES:
        assert f"「{category}」" in prompt
    # 不能出现无包裹的裸分类串（旧实现的歧义形态）
    assert "索引 / SQL 改写 / 表结构 / 分区" not in prompt


def test_llm_failure_degrades_without_raising(monkeypatch):
    conn = _make_db()
    _seed_slow_queries(conn)

    def boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", boom)
    _configure(monkeypatch)
    out = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out.failed >= 1
    assert "降级" in out.reason


def test_llm_http_error_degrades_with_actionable_reason(monkeypatch):
    """gateway 七分类错误折进降级原因：401 → 认证失败文案可操作。"""
    conn = _make_db()
    _seed_slow_queries(conn)

    monkeypatch.setitem(
        llm_gateway._TRANSPORT, "POST",
        lambda *a, **k: _FakeResponse({}, status_code=401),
    )
    _configure(monkeypatch)
    out = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out.failed >= 1
    # 2026-11-22 文案中立化：key 可来自页面配置或 env，认证失败不再点名 env 变量。
    assert "认证失败" in out.reason and "API Key" in out.reason


# —— M4 复现：缓存键不含 instance_id/schema，跨实例串味 ——


def test_input_hash_isolated_by_instance_and_schema():
    """缓存哈希必须随 instance_id 与 schema 变化，否则跨实例/跨库串味。"""
    from iims_server.llm.generator import _input_hash

    digest = "select * from t where a like '%x%'"
    fields = {
        "sql_template": digest,
        "schema": "appdb",
        "count": 5,
        "avg_ms": 1200.0,
        "max_ms": 3000.0,
        "rows_examined": 90000,
        "rows_sent": 3,
    }
    base = _input_hash(digest, {**fields, "instance_id": "inst-1"})
    assert base != _input_hash(digest, {**fields, "instance_id": "inst-2"}), (
        "不同实例的相同 SQL + 相同指标不得命中同一缓存"
    )
    assert base != _input_hash(
        digest, {**fields, "instance_id": "inst-1", "schema": "otherdb"}
    ), "同实例不同 schema 不得命中同一缓存"


def test_two_instances_same_sql_do_not_share_cache(monkeypatch):
    """串味时序：实例 2 的相同 SQL 不得命中实例 1 先前建立的缓存。

    ``generate_for_run`` 把同一轮的多条慢 SQL 打进一次模型调用，所以调用次数在单轮内
    恒为 1；真正的串味发生在**跨轮次**：第 2 轮加入实例 2 后，它若命中第 1 轮实例 1
    留下的缓存，就不会触发新的模型调用——这正是要钉住的行为。
    """
    conn = _make_db()
    digest = "select * from t where a like '%x%'"

    def _add_result(ordinal, inst_id):
        detail = {
            "instance": {"id": inst_id, "kind": "mysql", "name": inst_id},
            "slow_queries": [
                {
                    "sql_template": digest,
                    "schema": "appdb",
                    "count": 5,
                    "avg_ms": 1200.0,
                    "max_ms": 3000.0,
                    "rows_examined": 90000,
                    "rows_sent": 3,
                }
            ],
        }
        conn.execute(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, "
            "elapsed_ms, detail_json) VALUES (1, 'db', ?, ?, 'db', 'ok', 1.0, ?)",
            (ordinal, inst_id, json.dumps(detail, ensure_ascii=False)),
        )
        conn.commit()

    advice = json.dumps(
        [{"digest": digest, "suggestions": [{"category": "索引", "action": "加索引"}]}]
    )
    transport, calls = _fake_transport_factory([advice, advice])
    monkeypatch.setitem(llm_gateway._TRANSPORT, "POST", transport)
    _configure(monkeypatch)

    # 第 1 轮：只有实例 1 → 生成一次，建立缓存
    _add_result(0, "inst-1")
    out1 = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out1.generated == 1 and calls["n"] == 1, out1.as_dict()

    # 第 2 轮：加入实例 2（相同 digest + 指标，不同实例）
    _add_result(1, "inst-2")
    out2 = generate_for_run(1, "p1", conn=conn, enabled=True)
    assert out2.cached == 1, out2.as_dict()  # 实例 1 命中自己的缓存
    assert calls["n"] == 2, (
        f"实例 2 不应命中实例 1 的缓存，应触发第 2 次模型调用；实际调用 {calls['n']} 次"
    )
