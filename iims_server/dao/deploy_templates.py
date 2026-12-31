"""部署模板的项目级存取、校验和事务审计。"""

from __future__ import annotations

import json
import sqlite3
import uuid

from .. import db
from ..deploy_adapters import adapter_for, read_deploy_json
from ..deploy_ledger import BUILTIN_MODELS, validate_deploy_text
from ..models import now_text
from . import audit as audit_dao
from . import deploy_assets
from .scope import Scope


def list_templates(scope: Scope, conn: sqlite3.Connection, project_id: str) -> list[dict]:
    scope.require(project_id)
    rows = conn.execute(
        "SELECT id, app_id, name, executor_kind, note, updated_at FROM deploy_template "
        "WHERE scope = ? ORDER BY name, id", (project_id,),
    )
    return [dict(row) for row in rows]


def get_template(
    scope: Scope, conn: sqlite3.Connection, project_id: str, template_id: str,
) -> dict | None:
    scope.require(project_id)
    row = conn.execute(
        "SELECT * FROM deploy_template WHERE scope = ? AND id = ?", (project_id, template_id),
    ).fetchone()
    return None if row is None else dict(row)


def _record_change(conn, project_id, row, op, user_id, ip):
    audit_dao.record_in_tx(
        conn, action="change_deploy_template", project_id=project_id, user_id=user_id, ip=ip,
        object_type="deploy_template", object_id=row["id"],
        detail={"op": op, "app_id": row["app_id"], "name": row["name"], "executor_kind": row["executor_kind"]},
    )


def save_template(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    app_id: str, name: str, executor_kind: str, definition_json: str, param_schema_json: str,
    user_id: str, ip: str = "", note: str = "", template_id: str | None = None,
) -> str:
    scope.require(project_id)
    name = validate_deploy_text(name, "模板名称").strip()
    note = validate_deploy_text(note, "备注").strip()
    if not name or len(name) > 200 or len(note) > 1000:
        raise ValueError("请填写不超过 200 字的模板名称，备注限 1000 字")
    adapter = adapter_for(executor_kind)
    definition, schema, _ = adapter.validate_definition(
        read_deploy_json(definition_json, "执行器定义"), read_deploy_json(param_schema_json, "参数定义"),
    )
    item_id = uuid.uuid4().hex if template_id is None else template_id
    stamp = now_text()
    fields = (
        app_id, name, executor_kind, json.dumps(definition, ensure_ascii=False, allow_nan=False),
        json.dumps(schema, ensure_ascii=False, allow_nan=False), note, user_id, stamp,
    )
    with db.transaction(conn):
        if conn.execute("SELECT 1 FROM project WHERE slug = ?", (project_id,)).fetchone() is None:
            raise PermissionError
        if template_id is not None and get_template(scope, conn, project_id, template_id) is None:
            raise PermissionError
        if deploy_assets.get_entry(scope, conn, project_id, BUILTIN_MODELS["apps"], app_id) is None:
            raise ValueError("请选择本项目下的应用或服务")
        try:
            if template_id is None:
                conn.execute(
                    "INSERT INTO deploy_template (app_id, name, executor_kind, definition_json, param_schema_json,"
                    " note, updated_by, updated_at, scope, id, created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (*fields, project_id, item_id, user_id, stamp),
                )
            else:
                conn.execute(
                    "UPDATE deploy_template SET app_id=?, name=?, executor_kind=?, definition_json=?,"
                    " param_schema_json=?, note=?, updated_by=?, updated_at=? WHERE scope=? AND id=?",
                    (*fields, project_id, item_id),
                )
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_UNIQUE:
                raise
            raise ValueError("该项目已存在同名部署模板") from None
        _record_change(
            conn, project_id, {"id": item_id, "app_id": app_id, "name": name, "executor_kind": executor_kind},
            "create" if template_id is None else "update", user_id, ip,
        )
    return item_id


def delete_template(
    scope: Scope, conn: sqlite3.Connection, project_id: str, template_id: str,
    *, user_id: str, ip: str = "",
) -> None:
    scope.require(project_id)
    with db.transaction(conn):
        row = get_template(scope, conn, project_id, template_id)
        if row is None:
            raise PermissionError
        active = conn.execute("""
            SELECT 1 FROM deploy_order AS orders
            LEFT JOIN deploy_run AS runs ON runs.scope = orders.scope AND runs.order_id = orders.id
            WHERE orders.scope = ? AND orders.template_id = ? AND (
                runs.status IN ('queued', 'running')
                OR (
                    runs.id IS NULL AND orders.status IN ('pending_approval', 'approved')
                    AND (julianday(orders.expires_at) > julianday(?) OR julianday(orders.expires_at) IS NULL)
                )
            ) LIMIT 1
        """, (project_id, template_id, now_text())).fetchone()
        if active is not None:
            raise ValueError("该模板被未完成的部署需求单引用，请先处理关联单据")
        conn.execute("DELETE FROM deploy_template WHERE scope = ? AND id = ?", (project_id, template_id))
        _record_change(conn, project_id, row, "delete", user_id, ip)
