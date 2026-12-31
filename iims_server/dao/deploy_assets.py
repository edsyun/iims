"""部署台账及派生拓扑的项目级存取。"""

from __future__ import annotations

import json
import sqlite3
import uuid

from .. import db
from ..deploy_ledger import (
    BUILTIN_MODELS, LedgerModel, RESOURCE_CLASSES, RESOURCE_KINDS,
    validate_ledger_fields, validate_resource_ext,
)
from ..models import now_text
from . import audit as audit_dao
from .scope import Scope

_APPS = BUILTIN_MODELS["apps"]
_ENVIRONMENTS = BUILTIN_MODELS["environments"]
_ARTIFACTS = BUILTIN_MODELS["artifacts"]
_TARGETS = BUILTIN_MODELS["targets"]
_RESOURCES = BUILTIN_MODELS["resources"]

ASSET_REFERENCED = "该资产已绑定部署目标，请解除绑定后再删除"
_HISTORY_REFERENCED = {
    "apps": "该应用被部署需求单引用，请先清理关联需求单",
    "environments": "该环境被部署需求单引用，请先清理关联需求单",
    "artifacts": "该产物版本被部署需求单引用，请先清理关联需求单",
    "targets": "该部署目标被部署需求单引用，请先清理关联需求单",
    "resources": "该部署资源被需求单引用，请先清理关联需求单",
}
_LINK_REFERENCED = {
    "apps": "该应用仍有子服务、产物、模板或部署目标，请先解除关联",
    "environments": "该环境仍有部署目标，请先解除关联",
    "artifacts": _HISTORY_REFERENCED["artifacts"],
    "targets": _HISTORY_REFERENCED["targets"],
    "resources": _HISTORY_REFERENCED["resources"],
}
_DUPLICATE = {
    "apps": "该项目已存在同名应用或服务",
    "environments": "该项目已存在同名环境",
    "artifacts": "该应用已有相同版本的产物",
    "targets": "该应用和环境已绑定此资产",
    "resources": "该项目已存在同名部署资源",
}


def list_entries(scope: Scope, conn: sqlite3.Connection, project_id: str, model: LedgerModel) -> list[dict]:
    scope.require(project_id)
    table = BUILTIN_MODELS[model.path].table
    return [dict(row) for row in conn.execute(
        f"SELECT * FROM {table} WHERE scope = ? ORDER BY created_at, id", (project_id,),
    )]


def get_entry(
    scope: Scope, conn: sqlite3.Connection, project_id: str, model: LedgerModel, entry_id: str,
) -> dict | None:
    scope.require(project_id)
    table = BUILTIN_MODELS[model.path].table
    row = conn.execute(f"SELECT * FROM {table} WHERE scope = ? AND id = ?", (project_id, entry_id)).fetchone()
    return dict(row) if row is not None else None


def _exists(conn: sqlite3.Connection, table: str, column: str, project_id: str, value: str) -> bool:
    # 表和列只来自本模块固定的引用定义。
    return conn.execute(
        f"SELECT 1 FROM {table} WHERE scope = ? AND {column} = ? LIMIT 1", (project_id, value),
    ).fetchone() is not None


def asset_is_bound(
    scope: Scope, conn: sqlite3.Connection, project_id: str, asset_id: str,
) -> bool:
    scope.require(project_id)
    return _exists(conn, "deploy_target", "asset_id", project_id, asset_id)


def _validate_links(
    conn: sqlite3.Connection, project_id: str, model: LedgerModel, entry_id: str, values: dict,
) -> None:
    if model == _APPS:
        parent_id = values["parent_id"]
        if parent_id is not None:
            parent = conn.execute(
                "SELECT kind FROM deploy_app WHERE scope = ? AND id = ?", (project_id, parent_id),
            ).fetchone()
            if parent_id == entry_id or parent is None or parent["kind"] != "application":
                raise ValueError("所属应用须为该项目的其他应用")
        if values["kind"] == "service" and _exists(conn, "deploy_app", "parent_id", project_id, entry_id):
            raise ValueError("请先解除子服务关联，再将该应用改成服务")
    if model in (_ARTIFACTS, _TARGETS):
        if not _exists(conn, "deploy_app", "id", project_id, values["app_id"]):
            raise ValueError("请选择该项目中的应用或服务")
    if model == _TARGETS:
        if not _exists(conn, "deploy_environment", "id", project_id, values["environment_id"]):
            raise ValueError("请选择该项目中的环境")
        if not _exists(conn, "cmdb_asset", "id", project_id, values["asset_id"]):
            raise ValueError("请选择该项目资产台账中的资产")
    if model == _RESOURCES:
        if values.get("class") not in RESOURCE_CLASSES:
            raise ValueError("请选择资源类别：线下 VM 或线上云资源")
        if values.get("kind") and values["kind"] not in RESOURCE_KINDS:
            raise ValueError("请选择有效的资源类型")
        if not _exists(conn, "deploy_environment", "id", project_id, values["environment_id"]):
            raise ValueError("请选择该项目中的环境")
        try:
            raw = json.loads(values.get("ext_json") or "{}")
        except ValueError:
            raise ValueError("扩展属性必须是合法的 JSON 对象") from None
        values["ext_json"] = json.dumps(
            validate_resource_ext(values["class"], raw), ensure_ascii=False, sort_keys=True,
        )


def _record_change(conn, project_id, model, row, op, user_id, ip):
    common = {
        "user_id": user_id, "ip": ip, "project_id": project_id,
        "object_type": model.table, "object_id": row["id"],
    }
    if model == _APPS:
        audit_dao.record_in_tx(conn, action="change_deploy_app", detail={"op": op, "name": row["name"]}, **common)
    elif model == _ENVIRONMENTS:
        audit_dao.record_in_tx(
            conn, action="change_deploy_environment", detail={"op": op, "name": row["name"]}, **common,
        )
    elif model == _ARTIFACTS:
        audit_dao.record_in_tx(
            conn, action="change_deploy_artifact",
            detail={"op": op, "app_id": row["app_id"], "version": row["version"]}, **common,
        )
    elif model == _TARGETS:
        audit_dao.record_in_tx(
            conn, action="change_deploy_target",
            detail={"op": op, **{key: row[key] for key in ("app_id", "environment_id", "asset_id")}},
            **common,
        )
    elif model == _RESOURCES:
        audit_dao.record_in_tx(
            conn, action="change_deploy_resource",
            detail={"op": op, "class": row["class"], "name": row["name"]},
            **common,
        )


def save_entry(
    scope: Scope, conn: sqlite3.Connection, project_id: str, model: LedgerModel, values: dict,
    *, user_id: str, ip: str = "", entry_id: str | None = None,
) -> str:
    scope.require(project_id)
    if model.path not in _DUPLICATE:
        raise ValueError("请选择有效的部署台账")
    model = BUILTIN_MODELS[model.path]
    cleaned = validate_ledger_fields(model, values)
    row_id = uuid.uuid4().hex if entry_id is None else entry_id
    stamp = now_text()
    with db.transaction(conn):
        if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
            raise PermissionError
        if entry_id is not None and get_entry(scope, conn, project_id, model, entry_id) is None:
            raise PermissionError
        _validate_links(conn, project_id, model, row_id, cleaned)
        cleaned["updated_at"] = stamp
        try:
            if entry_id is None:
                cleaned.update(scope=project_id, id=row_id, created_at=stamp)
                if model == _ARTIFACTS:
                    cleaned["created_by"] = user_id
                columns = ", ".join(cleaned)
                placeholders = ", ".join("?" for _ in cleaned)
                conn.execute(f"INSERT INTO {model.table} ({columns}) VALUES ({placeholders})", tuple(cleaned.values()))
            else:
                assignments = ", ".join(f"{column} = ?" for column in cleaned)
                conn.execute(
                    f"UPDATE {model.table} SET {assignments} WHERE scope = ? AND id = ?",
                    (*cleaned.values(), project_id, row_id),
                )
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise ValueError(_DUPLICATE[model.path]) from None
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                raise ValueError("关联台账已变化，请刷新页面后重试") from None
            raise
        _record_change(conn, project_id, model, {**cleaned, "id": row_id},
                       "create" if entry_id is None else "update", user_id, ip)
    return row_id


def _delete_precheck(conn: sqlite3.Connection, project_id: str, model: LedgerModel, entry_id: str) -> None:
    references = {
        "apps": ("deploy_order", "app_id"),
        "environments": ("deploy_order", "environment_id"),
        "artifacts": ("deploy_order", "artifact_id"),
        "targets": ("deploy_order_target", "target_id"),
        "resources": ("deploy_order_resource", "resource_id"),
    }
    if _exists(conn, *references[model.path], project_id, entry_id):
        raise ValueError(_HISTORY_REFERENCED[model.path])
    if model == _APPS:
        child_links = (
            ("deploy_app", "parent_id"), ("deploy_artifact", "app_id"),
            ("deploy_template", "app_id"), ("deploy_target", "app_id"),
        )
        if any(_exists(conn, table, column, project_id, entry_id) for table, column in child_links):
            raise ValueError(_LINK_REFERENCED[model.path])
    if model == _ENVIRONMENTS and (
        _exists(conn, "deploy_target", "environment_id", project_id, entry_id)
        or _exists(conn, "deploy_resource", "environment_id", project_id, entry_id)
    ):
        raise ValueError(_LINK_REFERENCED[model.path])


def delete_entry(
    scope: Scope, conn: sqlite3.Connection, project_id: str, model: LedgerModel, entry_id: str,
    *, user_id: str, ip: str = "",
) -> None:
    scope.require(project_id)
    if model.path not in _DUPLICATE:
        raise ValueError("请选择有效的部署台账")
    model = BUILTIN_MODELS[model.path]
    with db.transaction(conn):
        row = get_entry(scope, conn, project_id, model, entry_id)
        if row is None:
            raise PermissionError
        _delete_precheck(conn, project_id, model, entry_id)
        try:
            conn.execute(f"DELETE FROM {model.table} WHERE scope = ? AND id = ?", (project_id, entry_id))
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
                raise
            raise ValueError(_LINK_REFERENCED[model.path]) from None
        _record_change(conn, project_id, model, row, "delete", user_id, ip)


def latest_successes(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[dict]:
    """每个应用与环境最新一次成功部署的冻结快照。"""
    scope.require(project_id)
    rows = conn.execute("""
        WITH ranked AS (
            SELECT id, app_id, environment_id, order_id, finished_at,
                   ROW_NUMBER() OVER (PARTITION BY app_id, environment_id ORDER BY finished_at DESC, id DESC) AS rank
            FROM deploy_run WHERE scope = ? AND status = 'succeeded'
        )
        SELECT ranked.*, orders.spec_json
        FROM ranked JOIN deploy_order AS orders ON orders.scope = ? AND orders.id = ranked.order_id
        WHERE ranked.rank = 1
        ORDER BY ranked.app_id, ranked.environment_id
    """, (project_id, project_id))
    return [dict(row) for row in rows]
