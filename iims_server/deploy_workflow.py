"""部署规格冻结、审批状态及审计事务。"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import datetime, timedelta

from . import cmdb_ledger, db
from .dao import deploy_assets, deploy_orders, deploy_runs, deploy_templates, projects
from .dao import audit as audit_dao
from .dao.scope import Scope
from .deploy_adapters import read_deploy_json, validate_spec
from .deploy_ledger import BUILTIN_MODELS, RESOURCE_CLASSES, validate_deploy_text
from .models import now_text, parse_text

DEPLOY_APPROVAL_TTL_HOURS = 24
ORDER_LABELS = {
    "pending_approval": "待审批", "approved": "已批准", "rejected": "已拒绝",
    "cancelled": "已取消", "expired": "已过期",
}
RUN_STATUS_LABELS = {
    "queued": "排队中", "running": "执行中", "succeeded": "成功",
    "failed": "失败", "interrupted": "已中断",
}
SNAPSHOT_MISMATCH = "需求单快照校验不一致，已阻止执行或审批"
_SPEC_HASH = re.compile(r"[a-f0-9]{64}")


def _canonical(data) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def canonical_payload(spec: dict, target_rows: list[dict], resource_rows: list[dict] | None = None) -> bytes:
    """规格 + 冻结目标(+ 冻结资源)的规范序列化。

    资源行仅在非空时进入载荷:0052 之前的需求单没有资源行,
    这样保证旧单据的 spec_hash 校验逐字节兼容,不会批量 SNAPSHOT_MISMATCH。
    """
    if not isinstance(spec, dict):
        raise ValueError("部署快照规格须为对象")
    ordered_targets = [
        {key: target[key] for key in deploy_orders.TARGET_FIELDS}
        for target in sorted(target_rows, key=lambda row: row["seq"])
    ]
    payload: dict = {"spec": spec, "targets": ordered_targets}
    if resource_rows:
        payload["resources"] = [
            {key: row[key] for key in deploy_orders.RESOURCE_FIELDS}
            for row in sorted(resource_rows, key=lambda row: row["seq"])
        ]
    return _canonical(payload).encode("utf-8")


def effective_status(order: dict, *, now: datetime | None = None) -> str:
    status = order["status"]
    if status not in deploy_orders.ACTIVE_STATES or order.get("run_id") is not None:
        return status
    expires = parse_text(order["expires_at"])
    moment = parse_text(now_text(now))
    return "expired" if expires is None or expires <= moment else status


def frozen_snapshot(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order: dict,
) -> tuple[dict, list[dict]]:
    """仅以数据库快照及其稳定目标字段复核规格摘要。"""
    try:
        spec = read_deploy_json(order["spec_json"], "部署快照")
        targets = deploy_orders.list_targets(scope, conn, project_id, order["id"])
        resources = deploy_orders.list_resources(scope, conn, project_id, order["id"])
        calculated = hashlib.sha256(canonical_payload(spec, targets, resources)).hexdigest()
    except (KeyError, ValueError, TypeError, RecursionError):
        raise ValueError(SNAPSHOT_MISMATCH) from None
    if calculated != order["spec_hash"]:
        raise ValueError(SNAPSHOT_MISMATCH)
    return spec, targets


def _select(scope, conn, project_id, model, value, reason):
    item = deploy_assets.get_entry(scope, conn, project_id, BUILTIN_MODELS[model], value)
    if item is None:
        raise ValueError(reason)
    return item


def _freeze_targets(scope, conn, project_id, app_id, environment_id, target_ids):
    if len(set(target_ids)) != len(target_ids):
        raise ValueError("部署目标不能重复选择")
    if not target_ids:
        return []
    available = {
        row["id"]: row for row in deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["targets"])
        if row["app_id"] == app_id and row["environment_id"] == environment_id
    }
    if any(target_id not in available for target_id in target_ids):
        raise ValueError("请选择所选应用和环境下的部署目标")
    ledger = cmdb_ledger.build_ledger_view(scope, conn, project_id)
    asset_rows = {row["id"]: row for row in ledger["rows"]}
    frozen = []
    for index, target_id in enumerate(target_ids):
        target = available[target_id]
        asset = asset_rows.get(target["asset_id"])
        if asset is None:
            raise ValueError("目标对应资产不可用，请刷新台账")
        asset_name = validate_deploy_text(asset["name"], "资产名称")
        asset_key = validate_deploy_text(asset["asset_key"], "资产键")
        target_note = validate_deploy_text(target["note"], "部署目标备注")
        role = validate_deploy_text(target["role"], "部署目标角色")
        frozen.append({
            "seq": index, "target_id": target_id, "asset_id": asset["id"], "asset_type": asset["asset_type"],
            "asset_key": asset_key, "asset_name": asset_name, "role": role, "note": target_note,
        })
    return frozen


def _freeze_resources(scope, conn, project_id, resource_ids):
    """冻结需求单勾选的统一部署资源(线下 VM / 线上云资源)。

    资源必须存在且属于本项目;ext_json 重新规范序列化,保证快照哈希稳定。
    """
    if not resource_ids:
        return []
    if len(set(resource_ids)) != len(resource_ids):
        raise ValueError("部署资源不能重复选择")
    available = {
        row["id"]: row for row in deploy_assets.list_entries(scope, conn, project_id, BUILTIN_MODELS["resources"])
    }
    frozen = []
    for index, resource_id in enumerate(resource_ids):
        resource = available.get(resource_id)
        if resource is None:
            raise ValueError("请选择本项目登记的部署资源")
        ext = read_deploy_json(resource["ext_json"] or "{}", "资源扩展属性")
        frozen.append({
            "seq": index, "resource_id": resource["id"], "class": resource["class"],
            "kind": resource["kind"], "name": validate_deploy_text(resource["name"], "资源名称"),
            "ip": resource["ip"], "spec_text": resource["spec_text"], "apps": resource["apps"],
            "note": validate_deploy_text(resource["note"], "资源备注"),
            "ext_json": _canonical(ext),
        })
    return frozen


def _record_created(conn, project_id, order, spec, targets, *, user_id, ip):
    audit_dao.record_in_tx(
        conn, action="deploy_order_created", project_id=project_id, user_id=user_id, ip=ip,
        object_type="deploy_order", object_id=order["id"],
        detail={**{key: order[key] for key in ("app_id", "environment_id", "template_id", "artifact_id")},
                "executor_kind": spec["template"]["executor_kind"], "target_count": len(targets),
                "spec_hash": order["spec_hash"]},
    )


def _create_in_tx(
    scope, conn, project_id, spec, targets, *, title, reason, health_check, user_id, ip,
    now=None, rollback_of_run_id=None, resources=(),
):
    moment = parse_text(now_text(now))
    order = {
        "id": uuid.uuid4().hex, "title": title, "reason": reason,
        "app_id": spec["app"]["id"], "environment_id": spec["environment"]["id"],
        "template_id": spec["template"]["id"], "artifact_id": spec["artifact"]["id"],
        "spec_json": _canonical(spec),
        "spec_hash": hashlib.sha256(canonical_payload(spec, targets, list(resources))).hexdigest(),
        "health_check": int(health_check), "requested_by": user_id, "requested_at": now_text(moment),
        "expires_at": now_text(moment + timedelta(hours=DEPLOY_APPROVAL_TTL_HOURS)),
        "rollback_of_run_id": rollback_of_run_id,
    }
    deploy_orders.create_in_tx(scope, conn, project_id, order, targets, resources=list(resources))
    _record_created(conn, project_id, order, spec, targets, user_id=user_id, ip=ip)
    return order["id"]


def create_order(
    scope: Scope, conn: sqlite3.Connection, project_id: str, *,
    title: str, reason: str, app_id: str, environment_id: str, template_id: str, artifact_id: str,
    target_ids: list[str], params: dict, health_check: bool, user_id: str, ip: str = "",
    now: datetime | None = None, resource_ids: list[str] | None = None,
) -> str:
    scope.require(project_id)
    title = validate_deploy_text(title, "变更标题").strip()
    reason = validate_deploy_text(reason, "变更原因").strip()
    if not title or not reason or len(title) > 200 or len(reason) > 1000:
        raise ValueError("请填写变更标题和原因，标题限 200 字、原因限 1000 字")
    with db.transaction(conn):
        if projects.get(scope, conn, project_id) is None:
            raise PermissionError
        app = _select(scope, conn, project_id, "apps", app_id, "请选择本项目下的应用")
        env = _select(scope, conn, project_id, "environments", environment_id, "请选择本项目下的环境")
        artifact = _select(scope, conn, project_id, "artifacts", artifact_id, "请选择本项目下的产物版本")
        template = deploy_templates.get_template(scope, conn, project_id, template_id)
        if template is None or template["app_id"] != app_id or artifact["app_id"] != app_id:
            raise ValueError("请选择所选应用的模板和产物版本")
        validate_deploy_text(template["name"], "部署模板名称")
        spec = {
            "app": {key: app[key] for key in ("id", "name", "kind", "parent_id")},
            "environment": {key: env[key] for key in ("id", "name", "kind")},
            "artifact": {key: artifact[key] for key in ("id", "version", "kind", "reference", "digest")},
            "template": {
                **{key: template[key] for key in ("id", "name", "executor_kind")},
                "definition": read_deploy_json(template["definition_json"], "执行器定义"),
                "param_schema": read_deploy_json(template["param_schema_json"], "参数定义"),
            },
            "params": params, "meta": {"format_version": 1},
        }
        spec, _, _ = validate_spec(spec, apply_defaults=True)
        targets = _freeze_targets(scope, conn, project_id, app_id, environment_id, target_ids)
        if template["executor_kind"] == "ansible" and not any(row["asset_type"] == "host" for row in targets):
            raise ValueError("Ansible 需求单至少需要一个主机目标")
        resources = _freeze_resources(scope, conn, project_id, list(resource_ids or []))
        return _create_in_tx(
            scope, conn, project_id, spec, targets, title=title, reason=reason, health_check=health_check,
            user_id=user_id, ip=ip, now=now, resources=resources,
        )


def expire_order_in_tx(scope, conn, project_id, order, *, user_id, ip, stamp):
    changed = deploy_orders.expire_in_tx(scope, conn, project_id, order["id"], stamp=stamp)
    if changed:
        audit_dao.record_in_tx(
            conn, action="deploy_order_expired", user_id=user_id, ip=ip, project_id=project_id,
            object_type="deploy_order", object_id=order["id"], detail={"spec_hash": _safe_hash(order)},
        )
    return changed


def _audit_decision(conn, project_id, order, action, user_id, ip, note):
    common = {"user_id": user_id, "ip": ip, "project_id": project_id,
              "object_type": "deploy_order", "object_id": order["id"]}
    if action == "approve":
        audit_dao.record_in_tx(conn, action="deploy_order_approved", detail={"spec_hash": order["spec_hash"]}, **common)
    elif action == "reject":
        audit_dao.record_in_tx(
            conn, action="deploy_order_rejected", detail={"spec_hash": order["spec_hash"], "reason": bool(note)}, **common,
        )
    else:
        audit_dao.record_in_tx(
            conn, action="deploy_order_cancelled", detail={"spec_hash": _safe_hash(order), "reason": bool(note)}, **common,
        )


def _safe_hash(order: dict) -> str:
    value = order.get("spec_hash", "")
    return value if isinstance(value, str) and _SPEC_HASH.fullmatch(value) else ""


def record_snapshot_refusal_in_tx(conn, project_id, order, *, user_id, ip):
    audit_dao.record_in_tx(
        conn, action="deploy_snapshot_refused", user_id=user_id, ip=ip, project_id=project_id,
        object_type="deploy_order", object_id=order["id"], detail={"reason": "spec_hash_mismatch"},
    )


def change_order(
    scope: Scope, conn: sqlite3.Connection, project_id: str, order_id: str, *,
    action: str, note: str, user_id: str, can_edit: bool, can_run: bool,
    reauthenticate, ip: str = "", now: datetime | None = None,
) -> str:
    """返回中文错误或空串；过期和摘要拒绝证据随正常退出提交。"""
    scope.require(project_id)
    if action not in {"approve", "reject", "cancel"}:
        raise ValueError("请选择有效的需求单操作")
    note = validate_deploy_text(note, "操作说明").strip()
    if len(note) > 1000 or (action in {"reject", "cancel"} and not note):
        raise ValueError("请填写不超过 1000 字的操作说明")
    with db.transaction(conn):
        stamp = now_text(now)
        moment = parse_text(stamp)
        order = deploy_orders.get_order(scope, conn, project_id, order_id)
        if order is None:
            raise PermissionError
        state = order["status"]
        mine = order["requested_by"] == user_id
        if action == "cancel":
            if not can_edit and not (can_run and mine and state == "pending_approval"):
                raise PermissionError
            if state == "approved":
                reauthenticate()
        else:
            if not can_edit:
                raise PermissionError
            reauthenticate()
            if mine:
                return "不能审批自己提交的部署需求单"
        if order["run_id"] is not None:
            return "需求单已有部署运行"
        if effective_status(order, now=moment) == "expired":
            if not expire_order_in_tx(scope, conn, project_id, order, user_id=user_id, ip=ip, stamp=stamp):
                return "需求单状态已变化，请刷新页面"
            return "部署需求单已过期，请重新提交"
        if state not in deploy_orders.ACTIVE_STATES or (action != "cancel" and state != "pending_approval"):
            return "需求单状态已变化，请刷新页面"
        if action != "cancel":
            try:
                frozen_snapshot(scope, conn, project_id, order)
            except ValueError:
                record_snapshot_refusal_in_tx(conn, project_id, order, user_id=user_id, ip=ip)
                return SNAPSHOT_MISMATCH
            changed = deploy_orders.decide_in_tx(
                scope, conn, project_id, order_id, status="approved" if action == "approve" else "rejected",
                user_id=user_id, stamp=stamp, note=note,
            )
        else:
            changed = deploy_orders.cancel_in_tx(
                scope, conn, project_id, order_id, expected=state, user_id=user_id, stamp=stamp, note=note,
            )
        if not changed:
            return "需求单状态已变化，请刷新页面"
        _audit_decision(conn, project_id, order, action, user_id, ip, note)
        return ""


def _validate_rollback_snapshot(raw: str) -> tuple[dict, list[dict], list[dict]]:
    """校验回滚点完整快照，返回规范规格与按 seq 排序的目标/资源列表。

    resources 是 0052 之后写入的可选段;旧快照(仅 spec+targets)保持有效。
    """
    if not isinstance(raw, str) or not raw:
        raise ValueError("该运行没有可用的回滚快照")
    payload = read_deploy_json(raw, "回滚快照")
    if not isinstance(payload, dict) or not {"spec", "targets"} <= set(payload) \
            or set(payload) - {"spec", "targets", "resources"}:
        raise ValueError("回滚快照格式无效")
    spec, raw_targets = payload["spec"], payload["targets"]
    if not isinstance(spec, dict) or not isinstance(raw_targets, list):
        raise ValueError("回滚快照格式无效")
    normalized, _, _ = validate_spec(spec, apply_defaults=False)
    for section in ("app", "environment", "template", "artifact"):
        item = normalized.get(section)
        if not isinstance(item, dict):
            raise ValueError("回滚快照缺少必要字段")
        identifier = validate_deploy_text(item.get("id", ""), "快照对象 id").strip()
        if not identifier:
            raise ValueError("回滚快照缺少必要字段")
    expected_fields = set(deploy_orders.TARGET_FIELDS)
    targets: list[dict] = []
    seen_ids: set[str] = set()
    seen_keys: set[tuple[str, str]] = set()
    for index, item in enumerate(raw_targets):
        if not isinstance(item, dict) or set(item) != expected_fields:
            raise ValueError("回滚快照目标字段无效")
        target = dict(item)
        if type(target["seq"]) is not int or target["seq"] != index:
            raise ValueError("回滚快照目标序号不连续")
        for key in ("target_id", "asset_id", "asset_type", "asset_key", "asset_name", "role", "note"):
            target[key] = validate_deploy_text(target[key], "回滚快照目标字段")
        if not target["target_id"] or not target["asset_id"] or not target["asset_key"] or not target["asset_name"]:
            raise ValueError("回滚快照目标缺少必要字段")
        if target["asset_type"] not in cmdb_ledger.TYPE_LABELS:
            raise ValueError("回滚快照目标类型无效")
        if target["target_id"] in seen_ids:
            raise ValueError("回滚快照目标不能重复")
        seen_ids.add(target["target_id"])
        asset_key = (target["asset_type"], target["asset_key"])
        if asset_key in seen_keys:
            raise ValueError("回滚快照目标不能重复")
        seen_keys.add(asset_key)
        targets.append(target)
    if normalized["template"]["executor_kind"] == "ansible" and not any(
        row["asset_type"] == "host" for row in targets
    ):
        raise ValueError("Ansible 需求单至少需要一个主机目标")
    expected_resource_fields = set(deploy_orders.RESOURCE_FIELDS)
    resources: list[dict] = []
    for index, item in enumerate(payload.get("resources") or []):
        if not isinstance(item, dict) or set(item) != expected_resource_fields:
            raise ValueError("回滚快照资源字段无效")
        resource = dict(item)
        if type(resource["seq"]) is not int or resource["seq"] != index:
            raise ValueError("回滚快照资源序号不连续")
        for key in ("resource_id", "class", "kind", "name", "ip", "spec_text", "apps", "note"):
            resource[key] = validate_deploy_text(resource[key], "回滚快照资源字段")
        read_deploy_json(resource["ext_json"] or "{}", "回滚快照资源扩展属性")
        if resource["class"] not in RESOURCE_CLASSES:
            raise ValueError("回滚快照资源类别无效")
        if not resource["name"]:
            raise ValueError("回滚快照资源缺少名称")
        resources.append(resource)
    return normalized, targets, resources


def create_rollback_order(
    scope: Scope, conn: sqlite3.Connection, project_id: str, run_id: int, *,
    user_id: str, ip: str = "", now: datetime | None = None,
) -> str:
    """以已结束运行的回滚点新建待审批需求单（不绕过审批）。"""
    scope.require(project_id)
    with db.transaction(conn):
        if projects.get(scope, conn, project_id) is None:
            raise PermissionError
        run = deploy_runs.get_run(scope, conn, project_id, run_id)
        if run is None:
            raise PermissionError
        if run["status"] not in ("succeeded", "failed", "interrupted"):
            raise ValueError("仅已结束的部署运行可基于回滚点新建需求单")
        spec, targets, resources = _validate_rollback_snapshot(run["rollback_spec_json"])
        title = f"回滚：{run['order_title']}"[:200]
        reason = f"基于运行 #{run['id']}（需求单：{run['order_title']}）的回滚点新建需求单"[:1000]
        title = validate_deploy_text(title, "变更标题")
        reason = validate_deploy_text(reason, "变更原因")
        new_order_id = _create_in_tx(
            scope, conn, project_id, spec, targets, title=title, reason=reason,
            health_check=run["order_health_check"], user_id=user_id, ip=ip,
            now=now, rollback_of_run_id=run["id"], resources=resources,
        )
        audit_dao.record_in_tx(
            conn, action="deploy_rollback_requested", project_id=project_id, user_id=user_id, ip=ip,
            object_type="deploy_order", object_id=new_order_id,
            detail={"source_run_id": run["id"], "source_order_id": run["order_id"], "new_order_id": new_order_id},
        )
        return new_order_id
