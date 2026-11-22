# iims_server/dao/llm_settings.py
"""大模型供应商 / 模型配置（0038 两张全局表）+ 项目级模型选择的读写。

分层口径：

- ``llm_provider`` / ``llm_model`` 是**全局**配置表（不属于任何项目），本模块的
  供应商 / 模型函数**不接 scope**——与 `dao/settings.py`（app_setting 键值）同款；
  项目级选择写在 ``project.llm_model_id`` 上，那两个函数按 §2.9 接 ``scope``
  第一参数且无默认值（守卫测试按参数名识别，漏接会响）。
- API Key 密文只在本模块出入库：DAO 接口收发**密文**（``api_key_enc``），明文只在
  `llm_settings` 装配层的内存中出现。加密 AAD = ``record_aad(<provider id>,
  llm_settings.GLOBAL_AAD_SCOPE)``，由调用方（装配层 / 路由层）先算好传入。
- 供应商删除 → 模型 FK 级联；全局默认模型随行消失；引用它的 ``project.llm_model_id``
  在**同一事务**里清空（绝不留悬空选择）。
- 两张表都是 upsert 型配置表（非追加），**不登记** ``retention._TABLES``。
"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime

from .. import db
from ..models import now_text
from .scope import Scope

__all__ = [
    "ProviderNotFoundError",
    "ModelNotFoundError",
    "list_providers",
    "get_provider",
    "create_provider",
    "update_provider",
    "delete_provider",
    "list_models",
    "get_model",
    "get_model_row",
    "create_model",
    "update_model",
    "delete_model",
    "set_default_model",
    "get_default_model",
    "project_model_id",
    "set_project_model",
]


class ProviderNotFoundError(LookupError):
    """供应商不存在（或已被删除）。"""


class ModelNotFoundError(LookupError):
    """模型不存在（或已被删除）。"""


#: 「调用方没传这个参数」的哨兵——与显式传 ``None``（清空数值列）区分开。
_UNSET = object()


# ---------- 供应商 ----------


def list_providers(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """全部供应商（按创建顺序；``sort`` 列留给将来手工排序，当前恒 0）。"""
    return conn.execute(
        "SELECT * FROM llm_provider ORDER BY sort, created_at, id"
    ).fetchall()


def get_provider(conn: sqlite3.Connection, provider_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM llm_provider WHERE id = ?", (provider_id,)
    ).fetchone()


def create_provider(
    conn: sqlite3.Connection,
    *,
    name: str,
    api_format: str = "openai",
    base_url: str = "",
    api_key_enc: str = "",
    enabled: bool = True,
    now: datetime | None = None,
) -> str:
    """新建供应商，返回行 id（uuid4 hex，AAD 的 record_id 用它）。"""
    provider_id = uuid.uuid4().hex
    ts = now_text(now)
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO llm_provider"
            "(id, name, api_format, base_url, api_key_enc, enabled, sort, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,0,?,?)",
            (provider_id, name, api_format, base_url, api_key_enc,
             1 if enabled else 0, ts, ts),
        )
    return provider_id


def update_provider(
    conn: sqlite3.Connection,
    provider_id: str,
    *,
    name: str | None = None,
    api_format: str | None = None,
    base_url: str | None = None,
    api_key_enc: str | None = None,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> None:
    """部分更新：``None`` = 不修改（密文三态语义与 ``db_instance.update`` 同款）；
    ``api_key_enc=""`` = 显式清空；非空 = 新密文整体覆盖。"""
    sets: list[str] = []
    params: list[object] = []
    for column, value in (
        ("name", name), ("api_format", api_format), ("base_url", base_url),
        ("api_key_enc", api_key_enc),
    ):
        if value is not None:
            sets.append(f"{column} = ?")
            params.append(value)
    if enabled is not None:
        sets.append("enabled = ?")
        params.append(1 if enabled else 0)
    if not sets:
        return
    sets.append("updated_at = ?")
    params.append(now_text(now))
    params.append(provider_id)
    with db.transaction(conn):
        cur = conn.execute(
            f"UPDATE llm_provider SET {', '.join(sets)} WHERE id = ?", params
        )
        if cur.rowcount == 0:
            raise ProviderNotFoundError(f"供应商不存在：{provider_id}")


def delete_provider(conn: sqlite3.Connection, provider_id: str) -> bool:
    """删除供应商（模型级联），同事务清掉引用其模型的项目选择。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET llm_model_id = '' WHERE llm_model_id IN "
            "(SELECT id FROM llm_model WHERE provider_id = ?)",
            (provider_id,),
        )
        cur = conn.execute("DELETE FROM llm_provider WHERE id = ?", (provider_id,))
        return cur.rowcount > 0


# ---------- 模型 ----------


def list_models(conn: sqlite3.Connection, provider_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM llm_model WHERE provider_id = ? ORDER BY sort, created_at, id",
        (provider_id,),
    ).fetchall()


def get_model_row(conn: sqlite3.Connection, model_id: str) -> sqlite3.Row | None:
    """``llm_model`` 单行（不 join；供应商另查）。"""
    return conn.execute(
        "SELECT * FROM llm_model WHERE id = ?", (model_id,)
    ).fetchone()


def get_model(conn: sqlite3.Connection, model_id: str) -> dict | None:
    """模型行 + 所属供应商（``provider`` 键），装配层的常用形状；不存在 → ``None``。"""
    row = get_model_row(conn, model_id)
    if row is None:
        return None
    provider = get_provider(conn, row["provider_id"])
    return {"model": row, "provider": provider}


def create_model(
    conn: sqlite3.Connection,
    provider_id: str,
    *,
    model_id: str,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
    input_kinds: str = "text",
    capabilities: str = "",
    reasoning_levels: str = "",
    reasoning_param_map: str = "",
    enabled: bool = True,
    is_default: bool = False,
    now: datetime | None = None,
) -> str:
    """在供应商下新建模型条目，返回行 id。

    供应商不存在 → ``ProviderNotFoundError``（FK 级联由外键兜，这里先显式查一次
    给出可读错误）；``is_default=True`` 时同事务清掉旧默认（部分唯一索引强制至多一个）。
    """
    ts = now_text(now)
    model_row_id = uuid.uuid4().hex
    with db.transaction(conn):
        if get_provider(conn, provider_id) is None:
            raise ProviderNotFoundError(f"供应商不存在：{provider_id}")
        if is_default:
            conn.execute("UPDATE llm_model SET is_default = 0 WHERE is_default = 1")
        conn.execute(
            "INSERT INTO llm_model"
            "(id, provider_id, model_id, context_window, max_output_tokens,"
            " input_kinds, capabilities, reasoning_levels, reasoning_param_map,"
            " enabled, is_default, sort, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                model_row_id, provider_id, model_id, context_window,
                max_output_tokens, input_kinds, capabilities, reasoning_levels,
                reasoning_param_map, 1 if enabled else 0,
                1 if is_default else 0, 0, ts, ts,
            ),
        )
    return model_row_id


def update_model(
    conn: sqlite3.Connection,
    model_id: str,
    *,
    model_id_text: str | None = None,
    context_window: int | None | object = _UNSET,
    max_output_tokens: int | None | object = _UNSET,
    input_kinds: str | None = None,
    capabilities: str | None = None,
    reasoning_levels: str | None = None,
    reasoning_param_map: str | None = None,
    enabled: bool | None = None,
    now: datetime | None = None,
) -> None:
    """部分更新；``model_id_text`` 是 API 里的模型名（列名 ``model_id`` 与行 id 撞名，
    所以形参改名）。``context_window`` / ``max_output_tokens`` 用 ``_UNSET`` 哨兵区分
    「不修改（缺省）」与「显式清空（``None``）」。"""
    sets: list[str] = []
    params: list[object] = []
    text_updates = (
        ("model_id", model_id_text), ("input_kinds", input_kinds),
        ("capabilities", capabilities), ("reasoning_levels", reasoning_levels),
        ("reasoning_param_map", reasoning_param_map),
    )
    for column, value in text_updates:
        if value is not None:
            sets.append(f"{column} = ?")
            params.append(value)
    for column, value in (
        ("context_window", context_window), ("max_output_tokens", max_output_tokens),
    ):
        if value is not _UNSET:
            sets.append(f"{column} = ?")
            params.append(value)
    if enabled is not None:
        sets.append("enabled = ?")
        params.append(1 if enabled else 0)
    if not sets:
        return
    sets.append("updated_at = ?")
    params.append(now_text(now))
    params.append(model_id)
    with db.transaction(conn):
        cur = conn.execute(
            f"UPDATE llm_model SET {', '.join(sets)} WHERE id = ?", params
        )
        if cur.rowcount == 0:
            raise ModelNotFoundError(f"模型不存在：{model_id}")


def delete_model(conn: sqlite3.Connection, model_id: str) -> bool:
    """删除模型，同事务清掉引用它的项目选择（默认标记随行消失）。"""
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET llm_model_id = '' WHERE llm_model_id = ?",
            (model_id,),
        )
        cur = conn.execute("DELETE FROM llm_model WHERE id = ?", (model_id,))
        return cur.rowcount > 0


def set_default_model(conn: sqlite3.Connection, model_id: str) -> None:
    """设全局默认模型：同事务先清旧默认再置新（部分唯一索引兜底至多一个）。"""
    with db.transaction(conn):
        if get_model_row(conn, model_id) is None:
            raise ModelNotFoundError(f"模型不存在：{model_id}")
        conn.execute("UPDATE llm_model SET is_default = 0 WHERE is_default = 1")
        conn.execute("UPDATE llm_model SET is_default = 1 WHERE id = ?", (model_id,))


def get_default_model(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM llm_model WHERE is_default = 1"
    ).fetchone()


# ---------- 项目级选择（scope 第一参数：project 行级写） ----------


def project_model_id(scope: Scope, conn: sqlite3.Connection, project_id: str) -> str:
    """项目当前选择的模型行 id（空串 = 跟随全局默认）。"""
    scope.require(project_id)
    row = conn.execute(
        "SELECT llm_model_id FROM project WHERE slug = ?", (project_id,)
    ).fetchone()
    return (row["llm_model_id"] or "") if row else ""


def set_project_model(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    model_row_id: str,
) -> None:
    """写项目级选择；空串 = 清除（跟随全局默认）。非空时模型必须存在。"""
    scope.require(project_id)
    if model_row_id and get_model_row(conn, model_row_id) is None:
        raise ModelNotFoundError(f"模型不存在：{model_row_id}")
    with db.transaction(conn):
        conn.execute(
            "UPDATE project SET llm_model_id = ? WHERE slug = ?",
            (model_row_id, project_id),
        )
