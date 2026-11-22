# iims_server/web/routes_llm_settings.py
"""系统设置-模型设置（2026-11-22，迁移 0038）：大模型供应商与模型清单的页面管理。

路由「页面 / 写操作」两段（本页无独立 JSON 段）。全部路由挂全局能力
``MANAGE_SETTINGS``——该能力位自 v1.0 起预留，**本页是第一个使用者**；
只有超管能过（非超管 404，不暴露存在性）。

配置语义（``llm_settings.resolve_config`` 唯一装配点）：页面优先、环境变量兜底；
供应商清单 + 每供应商的模型清单是全局事实，项目级只从模型清单里选一个
（``project.llm_model_id``，写在 routes_projects 的项目卡片）。

密文红线：API Key 明文只在表单 POST 与解密内存中出现，**绝不**进模板上下文 /
flash / 审计 detail / 日志；页面只显示「已设置 / 未设置 / 不可读原因」三态
（`llm_settings.provider_api_key_state`），明文与密文都不回显。

测试连接：照 ``smtp-test`` 先例——测**已保存**的配置（供应商 + 选中的模型条目），
走 `llm_gateway._TRANSPORT` 可离线测试；不重试；结果折成 flash，绝不满 500。
"""

from __future__ import annotations

import sqlite3
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse

from .. import llm_gateway, llm_settings, rbac, secretstore
from ..dao import audit as audit_dao
from ..dao import llm_settings as dao
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()

#: 全局能力守卫（唯一正确用法形状，见 ``deps.require`` docstring）。
_REQUIRE_MANAGE_SETTINGS = [Depends(deps.require(rbac.Capability.MANAGE_SETTINGS))]


def _redirect(request: Request, flash: str = "", **params: str) -> RedirectResponse:
    """写操作成功后的 303（POST → GET）；查询串带 flash / error / provider 等。

    ``flash`` / ``error`` 二选一传：flash 走绿色横幅，error 走红色横幅（同一个
    查询串契约，模板分两处渲染）。
    """
    pairs: list[str] = []
    if flash:
        pairs.append(f"flash={quote(flash)}")
    for key, value in params.items():
        if value:
            pairs.append(f"{key}={quote(value)}")
    query = "&".join(pairs)
    return RedirectResponse(
        deps.context_url(request, f"/settings/llm?{query}"), status_code=303
    )


def _checked(raw: str) -> bool:
    """复选框是否勾选（``"1"`` 才算勾，照 ``routes_projects._checked`` 口径）。"""
    return (raw or "").strip() == "1"


def _int_value(raw: str) -> int | None:
    """可选正整数字段；空串 → ``None``（未知），非数字按 ``None``（校验层已拦）。"""
    text = (raw or "").strip()
    if not text:
        return None
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value > 0 else None


def _not_found(request: Request):
    """与全站一致的 HTML 404（不用 HTTPException 的 JSON 形态，避免存在性 oracle）。"""
    response = render(request, "404.html")
    response.status_code = 404
    return response


# ---------- 页面投影（绝不带密文） ----------


def _provider_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """供应商行 → 页面投影；API Key 只有「是否设置 / 是否可读」两枚布尔，明文与
    密文都**不进**上下文。"""
    key_ok, key_reason = llm_settings.provider_api_key_state(
        conn, row["id"], row["api_key_enc"] or ""
    )
    return {
        "id": row["id"],
        "name": row["name"],
        "api_format": row["api_format"],
        "api_format_label": llm_settings.API_FORMAT_LABELS.get(
            row["api_format"], row["api_format"]
        ),
        "base_url": row["base_url"] or "",
        "enabled": bool(row["enabled"]),
        "api_key_set": bool(row["api_key_enc"]),
        "api_key_ok": key_ok,
        "api_key_reason": key_reason,
        "model_count": len(dao.list_models(conn, row["id"])),
    }


def _model_view(row: sqlite3.Row) -> dict:
    """模型行 → 页面投影（闭集串 → 标签列表）。"""
    return {
        "id": row["id"],
        "provider_id": row["provider_id"],
        "model_id": row["model_id"],
        "context_window": row["context_window"],
        "max_output_tokens": row["max_output_tokens"],
        "input_kinds": [k for k in (row["input_kinds"] or "").split(",") if k],
        "capabilities": [c for c in (row["capabilities"] or "").split(",") if c],
        "reasoning_levels": [k for k in (row["reasoning_levels"] or "").split(",") if k],
        "reasoning_param_map": row["reasoning_param_map"] or "",
        "enabled": bool(row["enabled"]),
        "is_default": bool(row["is_default"]),
    }


def _page(
    request: Request,
    conn: sqlite3.Connection,
    *,
    provider_id: str = "",
    edit_model: str = "",
    flash: str = "",
    error: str = "",
    provider_form: dict | None = None,
    model_form: dict | None = None,
) -> Any:
    """渲染设置页（校验失败 → 200 原地重渲染的落点；``*_form`` 是回显值）。"""
    providers = [_provider_view(conn, row) for row in dao.list_providers(conn)]
    selected = next(
        (view for view in providers if view["id"] == provider_id), None
    ) if provider_id else None
    models: list[dict] = []
    if selected is not None:
        models = [_model_view(row) for row in dao.list_models(conn, selected["id"])]
    editing = next(
        (view for view in models if view["id"] == edit_model), None
    ) if edit_model else None
    effective = llm_settings.resolve_config(conn)
    return render(
        request,
        "llm_settings.html",
        active="llm_settings",
        providers=providers,
        selected=selected,
        models=models,
        editing=editing,
        effective=effective,
        api_formats=[
            {"value": value, "label": llm_settings.API_FORMAT_LABELS[value]}
            for value in llm_settings.LLM_API_FORMATS
        ],
        api_format_labels=llm_settings.API_FORMAT_LABELS,
        input_kinds=llm_settings.INPUT_KINDS,
        input_kind_labels=llm_settings.INPUT_KIND_LABELS,
        model_capabilities=llm_settings.MODEL_CAPABILITIES,
        capability_labels=llm_settings.CAPABILITY_LABELS,
        provider_form=provider_form or {},
        model_form=model_form or {},
        flash=flash,
        error=error,
    )


@router.get("/settings/llm", dependencies=_REQUIRE_MANAGE_SETTINGS)
def llm_settings_page(
    request: Request,
    provider: str = Query(""),
    edit_model: str = Query(""),
    flash: str = Query(""),
    error: str = Query(""),
    conn: sqlite3.Connection = Depends(deps.get_conn),
    user: User = Depends(deps.get_current_user),
) -> Any:
    """模型设置页：左侧供应商清单 + 右侧所选供应商详情（Base URL / API 格式 /
    API Key / 模型列表）。``?provider=<id>`` 选中、``?edit_model=<id>`` 进编辑态。"""
    return _page(
        request, conn,
        provider_id=provider, edit_model=edit_model, flash=flash, error=error,
    )


# ---------- 供应商写操作 ----------


@router.post("/settings/llm/providers", dependencies=_REQUIRE_MANAGE_SETTINGS)
def create_llm_provider(
    request: Request,
    csrf_token: str = Form(""),
    name: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """新建供应商（先建名字拿到行，详情在右侧表单里补）。"""
    deps.check_csrf(request, csrf_token)
    name = (name or "").strip()
    if not name:
        return _page(request, conn, error="供应商名称不能为空", provider_form={"name": name})
    provider_id = dao.create_provider(conn, name=name)
    audit_dao.record(
        conn,
        action="llm_provider_created",
        user_id=user.id,
        object_type="llm_provider",
        object_id=provider_id,
        detail={"name": name},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"供应商「{name}」已创建，请补全服务地址与 API Key", provider=provider_id)


@router.post("/settings/llm/providers/{provider_id}", dependencies=_REQUIRE_MANAGE_SETTINGS)
def update_llm_provider(
    request: Request,
    provider_id: str,
    csrf_token: str = Form(""),
    name: str = Form(""),
    base_url: str = Form(""),
    api_format: str = Form("openai"),
    api_key: str = Form(""),
    clear_api_key: str = Form(""),
    enabled: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """保存供应商详情。API Key 三态（照 SMTP 密码口径）：勾「清除」= 置空、
    填新值 = 加密写入、留空 = 原密文不动——**绝不回显**。"""
    deps.check_csrf(request, csrf_token)
    row = dao.get_provider(conn, provider_id)
    if row is None:
        return _page(request, conn, error="供应商不存在或已被删除")

    form_values = {
        "name": name, "base_url": base_url,
        "api_format": api_format, "enabled": "1" if _checked(enabled) else "",
    }
    errors = llm_settings.validate_provider_form(form_values)
    if errors:
        return _page(
            request, conn, provider_id=provider_id,
            error="；".join(errors.values()), provider_form=form_values,
        )

    key_state = "kept"
    api_key_enc: str | None = None  # None = 不修改（secretstore 的 DAO 层三态语义）
    if _checked(clear_api_key):
        api_key_enc = ""
        key_state = "cleared"
    elif api_key:
        master_key = secretstore.load_master_key()
        if master_key is None:
            return _page(
                request, conn, provider_id=provider_id,
                error="密钥不可读，无法加密 API Key（请检查 IIMS_SECRET_KEY_PATH 与密钥文件）",
                provider_form=form_values,
            )
        api_key_enc = llm_settings.encrypt_provider_api_key(api_key, master_key, provider_id)
        key_state = "set"

    dao.update_provider(
        conn, provider_id,
        name=(name or "").strip(),
        api_format=api_format,
        base_url=(base_url or "").strip(),
        api_key_enc=api_key_enc,
        enabled=_checked(enabled),
    )
    audit_dao.record(
        conn,
        action="llm_provider_updated",
        user_id=user.id,
        object_type="llm_provider",
        object_id=provider_id,
        detail={
            "changed": ["name", "base_url", "api_format", "enabled"],
            "api_key_state": key_state,
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, "供应商配置已保存", provider=provider_id)


@router.post(
    "/settings/llm/providers/{provider_id}/delete", dependencies=_REQUIRE_MANAGE_SETTINGS
)
def delete_llm_provider(
    request: Request,
    provider_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """删除供应商（模型级联；引用其模型的项目选择同事务清空、回落全局默认）。"""
    deps.check_csrf(request, csrf_token)
    row = dao.get_provider(conn, provider_id)
    if row is None:
        return _page(request, conn, error="供应商不存在或已被删除")
    dao.delete_provider(conn, provider_id)
    audit_dao.record(
        conn,
        action="llm_provider_deleted",
        user_id=user.id,
        object_type="llm_provider",
        object_id=provider_id,
        detail={"name": row["name"]},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"供应商「{row['name']}」已删除（模型与项目引用一并清理）")


# ---------- 模型写操作 ----------


def _model_form_values(**kwargs: str) -> dict[str, str]:
    """模型表单的字段全集（create / update 共用一份校验与回显形状）。"""
    return {
        "model_id": kwargs.get("model_id", ""),
        "context_window": kwargs.get("context_window", ""),
        "max_output_tokens": kwargs.get("max_output_tokens", ""),
        "input_image": kwargs.get("input_image", ""),
        "input_video": kwargs.get("input_video", ""),
        "input_pdf": kwargs.get("input_pdf", ""),
        "cap_structured": kwargs.get("cap_structured", ""),
        "cap_web_search": kwargs.get("cap_web_search", ""),
        "cap_system_message": kwargs.get("cap_system_message", ""),
        "reasoning_levels": kwargs.get("reasoning_levels", ""),
        "reasoning_param_map": kwargs.get("reasoning_param_map", ""),
        "enabled": kwargs.get("enabled", ""),
    }


def _model_fields_from(form: dict[str, str]) -> dict[str, Any]:
    """校验通过的表单值 → DAO 字段（闭集归一 + 数值解析在装配层单点完成）。"""
    return {
        "model_id": (form.get("model_id") or "").strip(),
        "context_window": _int_value(form.get("context_window") or ""),
        "max_output_tokens": _int_value(form.get("max_output_tokens") or ""),
        "input_kinds": llm_settings.normalize_input_kinds(form),
        "capabilities": llm_settings.normalize_capabilities(form),
        "reasoning_levels": llm_settings.normalize_reasoning_levels(
            form.get("reasoning_levels") or ""
        ),
        "reasoning_param_map": llm_settings.normalize_reasoning_param_map(
            form.get("reasoning_param_map") or ""
        ) or "",
        "enabled": _checked(form.get("enabled") or ""),
    }


@router.post(
    "/settings/llm/providers/{provider_id}/models", dependencies=_REQUIRE_MANAGE_SETTINGS
)
def create_llm_model(
    request: Request,
    provider_id: str,
    csrf_token: str = Form(""),
    model_id: str = Form(""),
    context_window: str = Form(""),
    max_output_tokens: str = Form(""),
    input_image: str = Form(""),
    input_video: str = Form(""),
    input_pdf: str = Form(""),
    cap_structured: str = Form(""),
    cap_web_search: str = Form(""),
    cap_system_message: str = Form(""),
    reasoning_levels: str = Form(""),
    reasoning_param_map: str = Form(""),
    enabled: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """在供应商下添加模型条目（照截图字段全集；输入类型的「文本」恒有，无需传）。"""
    deps.check_csrf(request, csrf_token)
    provider_row = dao.get_provider(conn, provider_id)
    if provider_row is None:
        return _page(request, conn, error="供应商不存在或已被删除")
    form = _model_form_values(
        model_id=model_id, context_window=context_window,
        max_output_tokens=max_output_tokens, input_image=input_image,
        input_video=input_video, input_pdf=input_pdf,
        cap_structured=cap_structured, cap_web_search=cap_web_search,
        cap_system_message=cap_system_message,
        reasoning_levels=reasoning_levels, reasoning_param_map=reasoning_param_map,
        enabled=enabled,
    )
    errors = llm_settings.validate_model_form(form)
    if errors:
        return _page(
            request, conn, provider_id=provider_id,
            error="；".join(errors.values()), model_form=form,
        )
    fields = _model_fields_from(form)
    model_row_id = dao.create_model(conn, provider_id, is_default=False, **fields)
    audit_dao.record(
        conn,
        action="llm_model_created",
        user_id=user.id,
        object_type="llm_model",
        object_id=model_row_id,
        detail={"provider": provider_row["name"], "model": fields["model_id"]},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"模型「{fields['model_id']}」已添加", provider=provider_id)


@router.post(
    "/settings/llm/providers/{provider_id}/models/{model_row_id}",
    dependencies=_REQUIRE_MANAGE_SETTINGS,
)
def update_llm_model(
    request: Request,
    provider_id: str,
    model_row_id: str,
    csrf_token: str = Form(""),
    model_id: str = Form(""),
    context_window: str = Form(""),
    max_output_tokens: str = Form(""),
    input_image: str = Form(""),
    input_video: str = Form(""),
    input_pdf: str = Form(""),
    cap_structured: str = Form(""),
    cap_web_search: str = Form(""),
    cap_system_message: str = Form(""),
    reasoning_levels: str = Form(""),
    reasoning_param_map: str = Form(""),
    enabled: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """更新模型条目（编辑态 = ``?edit_model=<id>`` 的同一张表单回提交）。"""
    deps.check_csrf(request, csrf_token)
    row = dao.get_model_row(conn, model_row_id)
    if row is None or row["provider_id"] != provider_id:
        return _page(request, conn, provider_id=provider_id, error="模型不存在或已被删除")
    provider_row = dao.get_provider(conn, provider_id)
    form = _model_form_values(
        model_id=model_id, context_window=context_window,
        max_output_tokens=max_output_tokens, input_image=input_image,
        input_video=input_video, input_pdf=input_pdf,
        cap_structured=cap_structured, cap_web_search=cap_web_search,
        cap_system_message=cap_system_message,
        reasoning_levels=reasoning_levels, reasoning_param_map=reasoning_param_map,
        enabled=enabled,
    )
    errors = llm_settings.validate_model_form(form)
    if errors:
        return _page(
            request, conn, provider_id=provider_id, edit_model=model_row_id,
            error="；".join(errors.values()), model_form=form,
        )
    fields = _model_fields_from(form)
    # update_model 的「模型名」形参叫 model_id_text（列名 model_id 与行 id 撞名）。
    dao.update_model(
        conn, model_row_id,
        model_id_text=fields["model_id"],
        **{key: value for key, value in fields.items() if key != "model_id"},
    )
    audit_dao.record(
        conn,
        action="llm_model_updated",
        user_id=user.id,
        object_type="llm_model",
        object_id=model_row_id,
        detail={
            "changed": ["model", "context_window", "max_output_tokens", "input_kinds",
                        "capabilities", "reasoning_levels", "reasoning_param_map", "enabled"],
        },
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"模型「{fields['model_id']}」已更新", provider=provider_id)


@router.post(
    "/settings/llm/providers/{provider_id}/models/{model_row_id}/delete",
    dependencies=_REQUIRE_MANAGE_SETTINGS,
)
def delete_llm_model(
    request: Request,
    provider_id: str,
    model_row_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """删除模型条目（引用它的项目选择同事务清空、回落全局默认）。"""
    deps.check_csrf(request, csrf_token)
    row = dao.get_model_row(conn, model_row_id)
    if row is None or row["provider_id"] != provider_id:
        return _page(request, conn, provider_id=provider_id, error="模型不存在或已被删除")
    dao.delete_model(conn, model_row_id)
    audit_dao.record(
        conn,
        action="llm_model_deleted",
        user_id=user.id,
        object_type="llm_model",
        object_id=model_row_id,
        detail={"model": row["model_id"]},
        ip=deps.client_ip(request),
    )
    return _redirect(request, f"模型「{row['model_id']}」已删除", provider=provider_id)


@router.post(
    "/settings/llm/providers/{provider_id}/models/{model_row_id}/default",
    dependencies=_REQUIRE_MANAGE_SETTINGS,
)
def set_default_llm_model(
    request: Request,
    provider_id: str,
    model_row_id: str,
    csrf_token: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """设为全局默认模型（未做项目选择的所有项目用它；至多一个，部分唯一索引兜底）。"""
    deps.check_csrf(request, csrf_token)
    row = dao.get_model_row(conn, model_row_id)
    if row is None or row["provider_id"] != provider_id:
        return _page(request, conn, provider_id=provider_id, error="模型不存在或已被删除")
    if not row["enabled"]:
        return _page(
            request, conn, provider_id=provider_id,
            error="已停用的模型不能设为全局默认（先启用再设）",
        )
    dao.set_default_model(conn, model_row_id)
    audit_dao.record(
        conn,
        action="llm_default_model_set",
        user_id=user.id,
        object_type="llm_model",
        object_id=model_row_id,
        detail={"model": row["model_id"]},
        ip=deps.client_ip(request),
    )
    return _redirect(
        request, f"已设为全局默认模型：{row['model_id']}", provider=provider_id,
    )


# ---------- 测试连接 ----------


@router.post("/settings/llm/test", dependencies=_REQUIRE_MANAGE_SETTINGS)
def test_llm_connection(
    request: Request,
    csrf_token: str = Form(""),
    provider_id: str = Form(""),
    model_row_id: str = Form(""),
    user: User = Depends(deps.get_current_user),
    conn: sqlite3.Connection = Depends(deps.get_conn),
) -> Any:
    """对**已保存**的供应商 + 模型发一次极小请求（照 ``smtp-test`` 先例：
    通知类配置平时看不出来配没配错，必须能当场验证）。不重试，结果折成 flash。"""
    deps.check_csrf(request, csrf_token)
    provider_row = dao.get_provider(conn, provider_id)
    if provider_row is None:
        return _redirect(request, error="供应商不存在或已被删除")

    model_row: sqlite3.Row | None = None
    if model_row_id:
        candidate = dao.get_model_row(conn, model_row_id)
        if candidate is None or candidate["provider_id"] != provider_id:
            return _redirect(request, error="所选模型不属于该供应商", provider=provider_id)
        model_row = candidate
    if model_row is None:
        # 不指定模型时取该供应商下默认（若有）→ 第一个启用的模型。
        enabled_models = [m for m in dao.list_models(conn, provider_id) if m["enabled"]]
        model_row = next(
            (m for m in enabled_models if m["is_default"]), None
        ) or (enabled_models[0] if enabled_models else None)
    if model_row is None:
        return _redirect(
            request, error="该供应商还没有启用的模型，先添加并启用一个模型", provider=provider_id,
        )

    effective = llm_settings.model_config(conn, model_row["id"])
    if effective.config is None:
        audit_dao.record(
            conn, action="test_llm", user_id=user.id,
            object_type="llm_provider", object_id=provider_id,
            detail={"state": "failed"}, ip=deps.client_ip(request),
        )
        return _redirect(request, error=f"连接失败：{effective.reason}", provider=provider_id)

    text, reason = llm_gateway.chat(
        "你是连通性测试助手。", "只回复 OK", config_override=effective.config,
    )
    if reason is not None or text is None:
        audit_dao.record(
            conn, action="test_llm", user_id=user.id,
            object_type="llm_provider", object_id=provider_id,
            detail={"state": "failed"}, ip=deps.client_ip(request),
        )
        return _redirect(
            request, error=f"连接失败：{reason or '返回内容为空'}", provider=provider_id,
        )
    audit_dao.record(
        conn, action="test_llm", user_id=user.id,
        object_type="llm_provider", object_id=provider_id,
        detail={"state": "ok"}, ip=deps.client_ip(request),
    )
    return _redirect(
        request,
        f"连接成功：模型 {effective.model_name} 回复 {len(text)} 字",
        provider=provider_id,
    )
