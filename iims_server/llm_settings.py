# iims_server/llm_settings.py
"""大模型供应商配置域（页面优先、环境变量兜底）——配置装配与表单校验的唯一入口。

配置来源优先级（2026-11-22 设计稿 §4，拍板「页面优先、env 兜底」）：

1. **项目级选择**：``project.llm_model_id`` 指向的 ``llm_model`` 行（供应商与模型
   都得启用，Base URL 得有值）；
2. **全局默认**：``llm_model.is_default = 1`` 的那一行（同样校验启用与 Base URL）；
3. **环境变量兜底**：`llm_gateway.config()`（``IIMS_LLM_*``）——存量 env 部署
   **零行为变化**（页面两表默认空 → 走第 3/4 行，与历史完全一致）；
4. 都没有 → 未配置（``reason`` 可操作文案，页面 / env 两条路径都给）。

`resolve_config` 是**唯一装配点**（照 2026-11-20 提示稿 D4 拍板）：
`llm_gateway.config()` 保持 env-only 原语不动，全部 AI 调用方走这里；每次调用
现读库（照「路径按现值计算」纪律，绝不模块级缓存配置）。

密文口径：API Key 用 `secretstore` 加密入库，AAD = ``record_aad(<provider id>,
GLOBAL_AAD_SCOPE)``。``GLOBAL_AAD_SCOPE = "__global__"`` 是 slug 校验**永远不可能
产生**的值；**一经上线永不可改**（改了 = 已存密文全部解不开，secretstore 头号教训）。
明文只在本次调用的内存中出现，绝不进日志 / 审计 / 模板上下文。

校验数字：本模块没有业务阈值；表单校验界（正整数等）不是告警口径，不进
``alert_rules``（§4 第 4 条挂号原则）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from . import llm_gateway, secretstore
from .dao import llm_settings as dao
from .dao.scope import Scope

__all__ = [
    "GLOBAL_AAD_SCOPE",
    "LLM_API_FORMATS",
    "API_FORMAT_LABELS",
    "INPUT_KINDS",
    "INPUT_KIND_LABELS",
    "MODEL_CAPABILITIES",
    "CAPABILITY_LABELS",
    "SOURCE_LABELS",
    "EffectiveLlmConfig",
    "resolve_config",
    "model_config",
    "provider_api_key_state",
    "encrypt_provider_api_key",
    "validate_provider_form",
    "validate_model_form",
    "normalize_input_kinds",
    "normalize_capabilities",
    "normalize_reasoning_levels",
    "normalize_reasoning_param_map",
    "project_selection",
]


#: 全局密文的 AAD scope（slug 校验永远不可能产生的值）；**一经上线永不可改**。
GLOBAL_AAD_SCOPE = "__global__"

#: API 格式闭集（下拉直接取它，不许另写清单）。
LLM_API_FORMATS = ("openai", "anthropic")

API_FORMAT_LABELS = {
    "openai": "OpenAI 兼容 (/v1/chat/completions)",
    "anthropic": "Anthropic Messages (/v1/messages)",
}

#: 模型输入类型闭集（``text`` 恒有——IIMS 只发文本 prompt，其余是展示型留痕）。
INPUT_KINDS = ("text", "image", "video", "pdf")

INPUT_KIND_LABELS = {
    "text": "文本",
    "image": "图片",
    "video": "视频",
    "pdf": "PDF",
}

#: 模型能力闭集（展示型留痕；当前链路不据此改变行为）。
MODEL_CAPABILITIES = ("structured", "web_search", "system_message")

CAPABILITY_LABELS = {
    "structured": "结构化输出",
    "web_search": "原生联网搜索",
    "system_message": "对话中系统消息",
}

#: 生效来源 → 中文（生效状态条与项目卡片共用）。
SOURCE_LABELS = {
    "project": "项目选择",
    "global": "全局默认",
    "env": "环境变量兜底",
    "unset": "未配置",
}

#: 两级配置都不可用、env 也没有时的可操作文案（页面 / env 两条路径都给）。
_UNSET_REASON = (
    "未配置大模型接口：可在系统设置-模型设置页配置供应商，"
    "或设置环境变量 IIMS_LLM_BASE_URL"
)


@dataclass(frozen=True)
class EffectiveLlmConfig:
    """装配结果：``config`` 为 ``None`` 时 ``reason`` 给出可操作中文。"""

    config: llm_gateway.LlmConfig | None
    source: str  # "project" / "global" / "env" / "unset"
    reason: str = ""
    provider_name: str = ""
    model_name: str = ""

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)


def _page_config_from(
    conn: sqlite3.Connection, model_row: sqlite3.Row
) -> tuple[llm_gateway.LlmConfig | None, str, str, str]:
    """``llm_model`` 行 → ``(cfg, 失败原因, 供应商名, 模型名)``。

    供应商停用 / 模型停用 / Base URL 为空 / Key 解不开都算「这一级不可用」，
    返回 ``(None, 原因, …)`` 让上层继续往下兜（不是直接判死）。
    """
    provider = dao.get_provider(conn, model_row["provider_id"])
    provider_name = (provider["name"] if provider is not None else "") or ""
    model_name = model_row["model_id"] or ""
    if provider is None or not provider["enabled"]:
        return None, f"供应商「{provider_name or '未知'}」已停用，跳过该级配置", provider_name, model_name
    if not model_row["enabled"]:
        return None, f"模型「{model_name}」已停用，跳过该级配置", provider_name, model_name
    base_url = (provider["base_url"] or "").strip()
    if not base_url:
        return None, f"供应商「{provider_name}」未填写服务地址（Base URL）", provider_name, model_name
    ok, key_or_reason = secretstore.decrypt_or_reason(
        provider["api_key_enc"] or "",
        secretstore.load_master_key(),
        record_id=provider["id"],
        project_id=GLOBAL_AAD_SCOPE,
    )
    if not ok:
        return (
            None,
            f"供应商「{provider_name}」的 API Key {key_or_reason}：请在模型设置页重新保存",
            provider_name, model_name,
        )
    cfg = llm_gateway.LlmConfig(
        base_url=base_url.rstrip("/"),
        api_key=key_or_reason,
        model=model_name,
        timeout_seconds=llm_gateway.env_timeout_seconds(),
        profile=llm_gateway.env_redact_profile(),
        api_format=provider["api_format"] or "openai",
        max_output_tokens=model_row["max_output_tokens"],
    )
    return cfg, "", provider_name, model_name


def resolve_config(conn: sqlite3.Connection, project_id: str = "") -> EffectiveLlmConfig:
    """页面优先、env 兜底的**唯一装配点**（语义见模块 docstring 的四级表）。"""
    # 某一级"配了但不可用"的原因（停用 / 缺地址 / 密钥不可读）：有它时优先于
    # 笼统的未配置文案——比"未配置"更可操作。
    fallback_reason = ""
    # 1) 项目级选择：行不存在 / 停用 / 供应商不可用都静默回落下一级（与
    #    user.default_project 的"每次 GET 重新校验"同款 fail-closed）。
    if project_id:
        row = conn.execute(
            "SELECT llm_model_id FROM project WHERE slug = ?", (project_id,)
        ).fetchone()
        selected_id = (row["llm_model_id"] or "") if row else ""
        if selected_id:
            model_row = dao.get_model_row(conn, selected_id)
            if model_row is not None:
                cfg, reason, provider_name, model_name = _page_config_from(conn, model_row)
                if cfg is not None:
                    return EffectiveLlmConfig(
                        config=cfg, source="project",
                        provider_name=provider_name, model_name=model_name,
                    )
                # 所选级不可用：如实记下原因继续兜底（页面据此提示"选择已失效"）
                fallback_reason = reason

    # 2) 全局默认模型。
    default_row = dao.get_default_model(conn)
    if default_row is not None:
        cfg, reason, provider_name, model_name = _page_config_from(conn, default_row)
        if cfg is not None:
            return EffectiveLlmConfig(
                config=cfg, source="global",
                provider_name=provider_name, model_name=model_name,
            )
        fallback_reason = reason

    # 3) 环境变量兜底（存量部署零行为变化）。
    cfg = llm_gateway.config()
    if cfg is not None:
        return EffectiveLlmConfig(
            config=cfg, source="env",
            provider_name="环境变量", model_name=cfg.model,
        )

    # 4) 都没有：上面某一级"配了但不可用"的原因优先于笼统的未配置文案。
    return EffectiveLlmConfig(
        config=None, source="unset", reason=fallback_reason or _UNSET_REASON
    )


def model_config(conn: sqlite3.Connection, model_row_id: str) -> EffectiveLlmConfig:
    """装配**单个**模型条目的配置（设置页「测试连接」用；照 ``smtp-test`` 口径，
    测**已保存**的配置而不是表单草稿）。不存在 / 不可用 → ``config=None`` + 原因。"""
    model_row = dao.get_model_row(conn, model_row_id)
    if model_row is None:
        return EffectiveLlmConfig(
            config=None, source="unset", reason="模型不存在或已被删除，请刷新页面"
        )
    cfg, reason, provider_name, model_name = _page_config_from(conn, model_row)
    return EffectiveLlmConfig(
        config=cfg,
        source="global" if cfg is not None else "unset",
        reason=reason,
        provider_name=provider_name,
        model_name=model_name,
    )


# ---------- API Key 密文 ----------


def encrypt_provider_api_key(plaintext: str, master_key: bytes, provider_id: str) -> str:
    """API Key → 密文；空串按"没有这个秘密"返回 ``""``（secretstore 既有语义）。"""
    return secretstore.encrypt_secret(
        plaintext, master_key, record_id=provider_id, project_id=GLOBAL_AAD_SCOPE
    )


def provider_api_key_state(
    conn: sqlite3.Connection, provider_id: str, api_key_enc: str
) -> tuple[bool, str]:
    """供应商 Key 三态：``(是否可读, 不可读时的中文原因)``——页面**只许**用这个渲染，
    明文与密文都不进模板上下文。"""
    ok, value_or_reason = secretstore.decrypt_or_reason(
        api_key_enc or "",
        secretstore.load_master_key(),
        record_id=provider_id,
        project_id=GLOBAL_AAD_SCOPE,
    )
    return ok, ("" if ok else value_or_reason)


# ---------- 表单校验（纯函数；全部中文可操作文案） ----------


def _norm_url(value: str) -> str:
    return (value or "").strip()


def _url_problems(base_url: str, api_format: str) -> str:
    """Base URL 的公共校验；返回错误文案，空串 = 通过。"""
    if not base_url.startswith(("http://", "https://")):
        return "服务地址必须以 http:// 或 https:// 开头"
    # 填错完整路径尾是最常见的接入失败原因：gateway 只接受"根地址 + 网关拼路径"。
    for tail, label in (
        ("/chat/completions", "/chat/completions"),
        ("/v1/messages", "/v1/messages"),
    ):
        if base_url.rstrip("/").endswith(tail):
            return f"只填到根地址，不要带 {label} 路径（网关会自动拼接）"
    if api_format == "anthropic" and base_url.rstrip("/").endswith("/v1"):
        # anthropic 网关对 /v1 结尾做了兼容归一，但表单上仍提示更常见的域名根写法
        return "Anthropic 格式建议填域名根地址（如 https://api.anthropic.com），不要带 /v1"
    return ""


def validate_provider_form(values: dict) -> dict[str, str]:
    """供应商表单校验：``{字段名: 中文错误}``，空 dict = 通过（照 ``smtp_settings`` 形状）。

    API Key **不在**这里校验（三态语义归路由层：留空 = 不修改、勾选 = 清空、填值 = 加密写入）。
    """
    errors: dict[str, str] = {}
    name = (values.get("name") or "").strip()
    if not name:
        errors["name"] = "供应商名称不能为空"
    api_format = (values.get("api_format") or "").strip()
    if api_format not in LLM_API_FORMATS:
        errors["api_format"] = (
            f"API 格式只支持 {' / '.join(LLM_API_FORMATS)}"
        )
    base_url = _norm_url(values.get("base_url") or "")
    enabled = values.get("enabled") == "1"
    problem = _url_problems(base_url, api_format) if base_url else ""
    if problem:
        errors["base_url"] = problem
    elif enabled and not base_url:
        errors["base_url"] = "启用供应商必须填写服务地址（Base URL）"
    return errors


def _int_field(raw: str, label: str) -> tuple[int | None, str]:
    """可选正整数字段：空串 = ``None``（未知）；非法 → ``(None, 错误文案)``。"""
    text = (raw or "").strip()
    if not text:
        return None, ""
    try:
        value = int(text)
    except ValueError:
        return None, f"{label}必须是正整数"
    if value <= 0:
        return None, f"{label}必须是正整数"
    return value, ""


def normalize_input_kinds(values: dict) -> str:
    """输入类型勾选 → 逗号分隔闭集串（``text`` 恒有，模板里锁定勾选）。"""
    chosen = ["text"]
    for kind in INPUT_KINDS[1:]:
        if values.get(f"input_{kind}") == "1":
            chosen.append(kind)
    return ",".join(chosen)


def normalize_capabilities(values: dict) -> str:
    """模型能力勾选 → 逗号分隔闭集串。"""
    chosen = [cap for cap in MODEL_CAPABILITIES if values.get(f"cap_{cap}") == "1"]
    return ",".join(chosen)


def normalize_reasoning_levels(raw: str) -> str:
    """推理等级（从低到高）：逗号 / 顿号 / 空白分隔 → 去重保序的逗号串。"""
    items: list[str] = []
    for chunk in (raw or "").replace("，", ",").replace("、", ",").replace(" ", ",").split(","):
        item = chunk.strip()
        if item and item not in items:
            items.append(item)
    return ",".join(items)


def normalize_reasoning_param_map(raw: str) -> str:
    """推理参数映射：空串 = 未配置；非空必须是 JSON 对象，压缩成紧凑串存储。

    校验失败返回 ``None``（调用方据此报错）——解析与存储是同一条路径，不让
    "能存进去但读出来不是对象"的坏数据发生。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True)


def validate_model_form(values: dict) -> dict[str, str]:
    """模型表单校验（照截图字段全集）。"""
    errors: dict[str, str] = {}
    if not (values.get("model_id") or "").strip():
        errors["model_id"] = "模型 ID 不能为空"
    for field, label in (("context_window", "上下文窗口"), ("max_output_tokens", "最大输出 Token")):
        _value, problem = _int_field(values.get(field) or "", label)
        if problem:
            errors[field] = problem
    param_map = (values.get("reasoning_param_map") or "").strip()
    if param_map and normalize_reasoning_param_map(param_map) is None:
        errors["reasoning_param_map"] = "推理参数映射必须是 JSON 对象（如 {\"high\": {\"reasoning_effort\": \"high\"}}）"
    return errors


# ---------- 项目卡片上下文 ----------


def project_selection(
    scope: Scope, conn: sqlite3.Connection, project_id: str
) -> dict:
    """项目页「AI 大模型」卡片的装配：选择状态 + 选项清单 + 生效配置。

    ``options`` 只含**启用**的供应商与其**启用**的模型（停用的选了也会被
    ``resolve_config`` 跳过，不给用户一个注定无效的选项）；不返回任何密文。
    """
    selected_id = dao.project_model_id(scope, conn, project_id)
    options: list[dict] = []
    for provider in dao.list_providers(conn):
        if not provider["enabled"]:
            continue
        models = [
            {"id": m["id"], "model_id": m["model_id"], "enabled": bool(m["enabled"])}
            for m in dao.list_models(conn, provider["id"])
            if m["enabled"]
        ]
        if models:
            options.append({
                "id": provider["id"],
                "name": provider["name"],
                "models": models,
            })

    selected_label = ""
    selection_valid = True
    if selected_id:
        found = dao.get_model(conn, selected_id)
        if (
            found is None
            or found["provider"] is None
            or not found["model"]["enabled"]
            or not found["provider"]["enabled"]
        ):
            selection_valid = False
        else:
            selected_label = (
                f"{found['provider']['name']} / {found['model']['model_id']}"
            )

    effective = resolve_config(conn, project_id)
    return {
        "selected_model_id": selected_id,
        "selection_valid": selection_valid,
        "selected_label": selected_label,
        "options": options,
        "effective": effective,
    }
