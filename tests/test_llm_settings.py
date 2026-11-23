# tests/test_llm_settings.py
"""大模型供应商配置域（迁移 0038）：DAO / 装配 / 校验 / AAD 隔离（全部离线）。

覆盖：
- ``resolve_config`` 四级矩阵逐行对应（项目选择 > 全局默认 > env 兜底 > 未配置），
  含"存量 env 部署零行为变化"的回归（页面键全空 → 走 env 路径）；
- 供应商 / 模型 CRUD 与密文三态（None 不修改 / "" 清空 / 值覆盖）；
- 删模型 / 删供应商清掉项目选择（同事务，不留悬空引用）；
- 全局默认至多一个（部分唯一索引 + set_default 同事务换位）；
- AAD 隔离：供应商 A 的密文用供应商 B 的 record_id 解必失败；
- 表单校验纯函数（中文可操作文案、闭集归一）。
"""

from __future__ import annotations

import json

import pytest

from iims_server import db, paths, secretstore
from iims_server import llm_gateway, llm_settings
from iims_server.dao import llm_settings as dao
from iims_server.dao.scope import all_scope, for_projects

API_KEY = "FAKE-Sk-1-8f3c1d9a4b6e2f70"


@pytest.fixture(autouse=True)
def _clear_llm_env(monkeypatch):
    """清掉全部 LLM 环境变量：resolve_config 的矩阵用例显式 setenv 自己需要的。"""
    for name in (
        llm_gateway.BASE_URL_ENV, llm_gateway.API_KEY_ENV, llm_gateway.MODEL_ENV,
        llm_gateway.TIMEOUT_ENV, llm_gateway.PROFILE_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def conn(server_app):
    """已迁移的库连接（server_app 已把数据目录 / 密钥路径重定向到临时目录）。"""
    connection = db.connect(paths.db_file())
    yield connection
    connection.close()


@pytest.fixture
def master_key(server_app):
    return server_app[1]


@pytest.fixture
def proj(conn):
    """两个真实项目行（``project.llm_model_id`` 的 UPDATE 需要行存在）。"""
    from iims_server.dao import projects as projects_dao

    alpha = projects_dao.create(all_scope(), conn, name="甲项目")
    beta = projects_dao.create(all_scope(), conn, name="乙项目")
    return {"alpha": alpha.slug, "beta": beta.slug}


def _provider(conn, master_key, *, name="内网 vLLM", base_url="http://llm.internal:8000/v1",
              api_format="openai", enabled=True, key=API_KEY):
    provider_id = dao.create_provider(conn, name=name, api_format=api_format,
                                      base_url=base_url, enabled=enabled)
    if key:
        enc = llm_settings.encrypt_provider_api_key(key, master_key, provider_id)
        dao.update_provider(conn, provider_id, api_key_enc=enc)
    return provider_id


def _model(conn, provider_id, *, model_id="qwen2.5-7b", enabled=True, is_default=False,
           max_output_tokens=None, context_window=None):
    return dao.create_model(
        conn, provider_id, model_id=model_id, enabled=enabled,
        is_default=is_default, max_output_tokens=max_output_tokens,
        context_window=context_window,
    )


# ---------- DAO：供应商 ----------


def test_provider_crud_and_key_three_states(conn, master_key):
    provider_id = _provider(conn, master_key)
    row = dao.get_provider(conn, provider_id)
    assert row["name"] == "内网 vLLM" and row["enabled"] == 1
    assert row["api_key_enc"].startswith("v1.")

    # 密文三态：None = 不修改（密文逐字节不变）；"" = 清空
    before = row["api_key_enc"]
    dao.update_provider(conn, provider_id, name="改名")
    after = dao.get_provider(conn, provider_id)
    assert after["name"] == "改名" and after["api_key_enc"] == before
    dao.update_provider(conn, provider_id, api_key_enc="")
    assert dao.get_provider(conn, provider_id)["api_key_enc"] == ""

    ok, reason = llm_settings.provider_api_key_state(conn, provider_id, "")
    assert ok is False and reason == secretstore.NOT_SET


def test_delete_provider_clears_project_selection(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id, is_default=True)
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_row)
    assert dao.project_model_id(all_scope(), conn, proj["alpha"]) == model_row

    dao.delete_provider(conn, provider_id)
    # 项目选择同事务清空；模型随 FK 级联消失；默认模型随之不存在。
    assert dao.project_model_id(all_scope(), conn, proj["alpha"]) == ""
    assert dao.get_model_row(conn, model_row) is None
    assert dao.get_default_model(conn) is None
    assert dao.get_provider(conn, provider_id) is None


def test_delete_model_clears_project_selection(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id)
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_row)
    dao.delete_model(conn, model_row)
    assert dao.project_model_id(all_scope(), conn, proj["alpha"]) == ""


def test_set_default_model_swaps_and_rejects_missing(conn, master_key):
    provider_id = _provider(conn, master_key)
    model_a = _model(conn, provider_id, model_id="a")
    model_b = _model(conn, provider_id, model_id="b")
    dao.set_default_model(conn, model_a)
    assert dao.get_default_model(conn)["id"] == model_a
    dao.set_default_model(conn, model_b)
    assert dao.get_default_model(conn)["id"] == model_b
    with pytest.raises(dao.ModelNotFoundError):
        dao.set_default_model(conn, "no-such-model")


def test_set_project_model_requires_scope_and_existing_model(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id)
    # scope 不含该项目 → 拒绝（不是静默写）
    with pytest.raises(PermissionError):
        dao.set_project_model(for_projects(("p-0001",)), conn, "p-0002", model_row)
    with pytest.raises(dao.ModelNotFoundError):
        dao.set_project_model(all_scope(), conn, "p-0001", "no-such-model")
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_row)
    # 空串 = 清除（跟随全局默认）
    dao.set_project_model(all_scope(), conn, proj["alpha"], "")
    assert dao.project_model_id(all_scope(), conn, proj["alpha"]) == ""


# ---------- AAD 隔离 ----------


def test_api_key_aad_is_per_provider(conn, master_key):
    provider_a = _provider(conn, master_key, name="A")
    provider_b = dao.create_provider(conn, name="B")
    enc = llm_settings.encrypt_provider_api_key(API_KEY, master_key, provider_a)
    ok, _ = llm_settings.provider_api_key_state(conn, provider_a, enc)
    assert ok is True  # 自己的 record_id 解得开
    # 换一个供应商的 record_id（AAD 不同）→ 必失败（混用 slug/uuid 的头号陷阱）
    ok, reason = llm_settings.provider_api_key_state(conn, provider_b, enc)
    assert ok is False and reason == secretstore.DECRYPT_FAILED


def test_global_aad_scope_never_collides_with_slug(conn, master_key):
    provider_id = _provider(conn, master_key, name="G")
    enc = llm_settings.encrypt_provider_api_key(API_KEY, master_key, provider_id)
    # 同一 record_id 配上任意真实 slug 形态的 scope 也解不开（__global__ 是保留值）
    ok, _ = secretstore.decrypt_or_reason(
        enc, master_key, record_id=provider_id, project_id="p-0001"
    )
    assert ok is False


# ---------- resolve_config 四级矩阵 ----------


def test_matrix_unset_without_anything(conn):
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.config is None and effective.source == "unset"
    assert "系统设置" in effective.reason and "IIMS_LLM_BASE_URL" in effective.reason


def test_matrix_env_fallback_keeps_legacy_behavior(conn, monkeypatch):
    """存量 env 部署零行为变化：页面两表全空 → env 生效（source=env）。"""
    monkeypatch.setenv(llm_gateway.BASE_URL_ENV, "http://legacy:8000/v1")
    monkeypatch.setenv(llm_gateway.MODEL_ENV, "legacy-model")
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.source == "env"
    assert effective.config.model == "legacy-model"
    assert effective.config.api_format == "openai"  # env 路径恒为 OpenAI 兼容


def test_matrix_global_default(conn, master_key):
    provider_id = _provider(conn, master_key, base_url="http://llm.internal:8000/v1/")
    _model(conn, provider_id, model_id="qwen2.5-7b", is_default=True,
           max_output_tokens=512, context_window=32768)
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.source == "global"
    assert effective.provider_name == "内网 vLLM" and effective.model_name == "qwen2.5-7b"
    cfg = effective.config
    assert cfg.model == "qwen2.5-7b"
    assert cfg.base_url == "http://llm.internal:8000/v1"  # 去尾斜杠
    assert cfg.api_key == API_KEY
    assert cfg.api_format == "openai"
    assert cfg.max_output_tokens == 512
    # 超时 / 脱敏档沿用 env 语义（页面不提供这两项）
    assert cfg.timeout_seconds == llm_gateway.DEFAULT_TIMEOUT_SECONDS
    assert cfg.profile == "public"


def test_matrix_project_selection_beats_global(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    _model_default = _model(conn, provider_id, model_id="default-model", is_default=True)
    model_picked = _model(conn, provider_id, model_id="picked-model")
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_picked)
    effective = llm_settings.resolve_config(conn, proj["alpha"])
    assert effective.source == "project" and effective.model_name == "picked-model"
    # 其它项目仍走全局默认
    other = llm_settings.resolve_config(conn, proj["beta"])
    assert other.source == "global" and other.model_name == "default-model"


def test_matrix_invalid_project_selection_falls_back(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id, model_id="gone")
    _model_keep = _model(conn, provider_id, model_id="keep", is_default=True)
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_row)
    dao.delete_model(conn, model_row)  # 项目选择悬挂 → 回落全局默认
    effective = llm_settings.resolve_config(conn, proj["alpha"])
    assert effective.source == "global" and effective.model_name == "keep"


def test_matrix_disabled_provider_or_model_skipped(conn, master_key):
    provider = _provider(conn, master_key)
    _model(conn, provider, model_id="m", is_default=True)
    dao.update_provider(conn, provider, enabled=False)
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.config is None and effective.source == "unset"
    assert "已停用" in effective.reason
    dao.update_provider(conn, provider, enabled=True)
    row = dao.get_default_model(conn)
    dao.update_model(conn, row["id"], enabled=False)
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.config is None and "已停用" in effective.reason


def test_matrix_no_base_url_reports_actionable_reason(conn, master_key):
    provider_id = dao.create_provider(conn, name="半成品", base_url="")
    _model(conn, provider_id, model_id="m", is_default=True)
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.config is None
    assert "Base URL" in effective.reason


def test_matrix_key_unreadable_degrades(conn, master_key, monkeypatch):
    provider_id = _provider(conn, master_key)
    _model(conn, provider_id, model_id="m", is_default=True)
    monkeypatch.setattr(secretstore, "load_master_key", lambda: None)
    effective = llm_settings.resolve_config(conn, "p-0001")
    assert effective.config is None
    assert "API Key" in effective.reason and "密钥不可读" in effective.reason


def test_anthropic_provider_config_carries_format(conn, master_key):
    provider_id = _provider(conn, master_key, api_format="anthropic",
                            base_url="https://api.anthropic.com")
    _model(conn, provider_id, model_id="claude-haiku", is_default=True)
    cfg = llm_settings.resolve_config(conn, "p-0001").config
    assert cfg.api_format == "anthropic"


# ---------- model_config（测试连接用的单点装配） ----------


def test_model_config_for_missing_model(conn):
    effective = llm_settings.model_config(conn, "no-such-model")
    assert effective.config is None and "不存在" in effective.reason


def test_model_config_ok(conn, master_key):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id, model_id="m")
    effective = llm_settings.model_config(conn, model_row)
    assert effective.config is not None and effective.model_name == "m"


# ---------- 表单校验（纯函数） ----------


def test_validate_provider_form_cases():
    assert llm_settings.validate_provider_form({"name": "x", "api_format": "openai",
                                                "base_url": "http://a/v1", "enabled": "1"}) == {}
    errors = llm_settings.validate_provider_form({"name": "", "api_format": "bogus",
                                                  "base_url": "ftp://x", "enabled": "1"})
    assert "name" in errors and "api_format" in errors
    assert "http" in errors["base_url"]
    # 带完整路径尾是最常见错误：明确拦下并说明网关会自动拼
    errors = llm_settings.validate_provider_form({"name": "x", "api_format": "openai",
                                                  "base_url": "http://a/v1/chat/completions"})
    assert "chat/completions" in errors["base_url"]
    # 启用但没填地址
    errors = llm_settings.validate_provider_form({"name": "x", "api_format": "openai",
                                                  "base_url": "", "enabled": "1"})
    assert "Base URL" in errors["base_url"]
    # 停用可以只存名字（地址留空合法）
    assert llm_settings.validate_provider_form({"name": "x", "api_format": "openai",
                                                "base_url": "", "enabled": ""}) == {}
    # anthropic 的 /v1 结尾提示域名根写法
    errors = llm_settings.validate_provider_form({"name": "x", "api_format": "anthropic",
                                                  "base_url": "https://a.com/v1"})
    assert "anthropic" in errors["base_url"]


def test_validate_model_form_cases():
    assert llm_settings.validate_model_form({"model_id": "qwen"}) == {}
    errors = llm_settings.validate_model_form({"model_id": ""})
    assert "模型 ID" in errors["model_id"]
    errors = llm_settings.validate_model_form({"model_id": "q", "context_window": "abc"})
    assert "上下文窗口" in errors["context_window"]
    errors = llm_settings.validate_model_form({"model_id": "q", "max_output_tokens": "-3"})
    assert "最大输出" in errors["max_output_tokens"]
    errors = llm_settings.validate_model_form({"model_id": "q", "reasoning_param_map": "[]"})
    assert "JSON 对象" in errors["reasoning_param_map"]
    assert llm_settings.validate_model_form(
        {"model_id": "q", "reasoning_param_map": '{"high": {"reasoning_effort": "high"}}'}
    ) == {}


def test_normalize_helpers():
    assert llm_settings.normalize_input_kinds({"input_image": "1", "input_pdf": "1"}) == \
        "text,image,pdf"
    assert llm_settings.normalize_input_kinds({}) == "text"  # 文本恒有
    assert llm_settings.normalize_capabilities({"cap_web_search": "1"}) == "web_search"
    assert llm_settings.normalize_reasoning_levels("high, low ，low、medium") == \
        "high,low,medium"
    assert llm_settings.normalize_reasoning_param_map("") == ""
    parsed = llm_settings.normalize_reasoning_param_map('{"high": 1}')
    assert json.loads(parsed) == {"high": 1}
    assert llm_settings.normalize_reasoning_param_map("not json") is None
    assert llm_settings.normalize_reasoning_param_map("[1]") is None


# ---------- project_selection（项目卡片装配） ----------


def test_project_selection_shape(conn, master_key, proj):
    provider_id = _provider(conn, master_key)
    model_row = _model(conn, provider_id, model_id="m", is_default=True)
    dao.set_project_model(all_scope(), conn, proj["alpha"], model_row)
    selection = llm_settings.project_selection(all_scope(), conn, proj["alpha"])
    assert selection["selected_model_id"] == model_row
    assert selection["selection_valid"] is True
    assert selection["selected_label"] == "内网 vLLM / m"
    assert [group["name"] for group in selection["options"]] == ["内网 vLLM"]
    assert selection["effective"].source == "project"
    # 停用供应商不出现在选项里（选了也会被 resolve 跳过）
    dao.update_provider(conn, provider_id, enabled=False)
    selection = llm_settings.project_selection(all_scope(), conn, proj["alpha"])
    assert selection["options"] == []
    assert selection["selection_valid"] is False
