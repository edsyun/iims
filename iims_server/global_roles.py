# iims_server/global_roles.py
"""职责分离（M2）的服务层：申请、审批、执行、离线条目。

**唯一写入点**：`user_global_role` / `approval_request` 的业务写入都经过本模块；
路由只做能力依赖、CSRF、再鉴别与页面渲染，不直接拼 SQL。设计见
``docs/designs/2026-12-01-rbac-separation-design.md``。

三条硬约束（PRD v4 §5.2）：

1. 申请人 / 审批人 / 目标用户**两两不同**；
2. 不允许移除、停用或删除**最后一名有效**的任一管理职责人员（有效 = 启用 ∧ 已完成 MFA）；
3. 申请参数绑定 ``payload_hash``，执行时以**实时**人员状态复核，不凭申请时快照放行。

事务边界：``db.transaction`` 不可嵌套，所以执行审批时**不调用**会自开事务的 DAO 包装函数，
而是统一使用各 DAO 的 ``*_in_tx`` 低层版本 + ``audit_dao.record_in_tx``，一个事务落
"申请状态 + 授权变更 + 审计"（设计 §6.4）。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime
from typing import Mapping

from . import db, mfa, rbac
from .dao import api_tokens as api_tokens_dao
from .dao import approvals as approvals_dao
from .dao import audit as audit_dao
from .dao import global_roles as roles_dao
from .dao import memberships as grants
from .dao import mfa as mfa_dao
from .dao import sessions as sessions_dao
from .dao import users as users_dao
from .models import User, now_text

__all__ = [
    "DutyError",
    "POLICY_KEYS",
    "current",
    "holders",
    "has_active_mfa",
    "count_valid",
    "is_valid_holder",
    "strict_mode",
    "payload_digest",
    "project_role_conflict",
    "request",
    "approve",
    "reject",
    "policy_changes_are_weaker",
    "apply_policy_changes_directly",
    "grant_duty_offline",
    "revoke_duty_offline",
]


class DutyError(Exception):
    """服务层拒绝（中文、可操作）；路由层显示 200 原页 + 原因，不抛 500。"""


#: 组合鉴别策略里 M2 允许走审批变更的键（模式切换留到 M4 的发布流程）
POLICY_KEYS = (
    "mfa_challenge_ttl_minutes",
    "mfa_challenge_max_failures",
    "mfa_account_max_failures",
    "mfa_lock_minutes",
)

#: 项目角色里与"审计管理员"互斥的两个写角色（viewer 允许）
_AUDIT_CONFLICT_ROLES = frozenset({"operator", "project_admin"})

#: 申请类型 → 发起能力（PRD v4 §5.1/§5.2；路由依赖是第一道，服务层是第二道）
_REQUEST_CAPABILITY = {
    "grant_duty": rbac.Capability.MANAGE_GRANTS,
    "revoke_duty": rbac.Capability.MANAGE_GRANTS,
    "disable_user": rbac.Capability.MANAGE_GRANTS,
    "enable_user": rbac.Capability.MANAGE_GRANTS,
    "delete_user": rbac.Capability.MANAGE_GRANTS,
    "mfa_reset": rbac.Capability.MANAGE_IDENTITY_POLICY,
    "identity_policy_change": rbac.Capability.MANAGE_IDENTITY_POLICY,
}


def _actor_can(conn: sqlite3.Connection, user: User, capability: rbac.Capability) -> bool:
    """按**实时**职责判断能力（准备模式下旧超管仍全通）。"""
    return rbac.can(
        user,
        capability,
        global_role=roles_dao.current(conn, user.id),
        strict=strict_mode(conn),
    )


# ---------- 读 ----------


def current(conn: sqlite3.Connection, user_id: str) -> str | None:
    return roles_dao.current(conn, user_id)


def holders(conn: sqlite3.Connection) -> list[roles_dao.DutyHolder]:
    return roles_dao.holders(conn)


def has_active_mfa(conn: sqlite3.Connection, user_id: str) -> bool:
    return roles_dao.has_active_mfa(conn, user_id)


def count_valid(
    conn: sqlite3.Connection, role_code: str, *, exclude_user_id: str = ""
) -> int:
    return roles_dao.count_valid(conn, role_code, exclude_user_id=exclude_user_id)


def is_valid_holder(conn: sqlite3.Connection, user_id: str, role_code: str) -> bool:
    return roles_dao.is_valid_holder(conn, user_id, role_code)


def strict_mode(conn: sqlite3.Connection) -> bool:
    """强制模式 = 组合鉴别强制启用（M1 的 ``mfa_mode=enforced``）。

    不新增第二个 RBAC 开关：两套开关必然漂移（设计 §1）。准备模式下旧超管仍全通。
    """
    return mfa.policy(conn).enforced


# ---------- 参数摘要 ----------


def legacy_payload_digest(payload: Mapping[str, object]) -> str:
    """M2 首版的摘要口径（只哈希 payload），仅用于兼容已存在的 pending 行。"""
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def payload_digest(
    *,
    kind: str,
    target_user_id: str,
    payload: Mapping[str, object],
    expires_at: str,
) -> str:
    """规范化的审批摘要：绑定 kind、目标、参数与到期时间。

    只哈希 payload 时，审批行被改成另一个 target（或延长 expires_at）摘要仍然匹配，
    违背“审批绑定目标/到期时间”的要求。新行带 ``v2:`` 前缀；旧行保留裸 hex 口径，
    由 :func:`payload_hash_matches` 兼容读取。
    """
    envelope = {
        "kind": kind,
        "target_user_id": target_user_id,
        "payload": payload,
        "expires_at": expires_at,
    }
    raw = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "v2:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def payload_hash_matches(
    stored_hash: str,
    *,
    kind: str,
    target_user_id: str,
    payload: Mapping[str, object],
    expires_at: str,
) -> bool:
    """校验摘要；新行 must 匹配 v2，旧行回落到首版口径（只保护 payload）。"""
    if stored_hash == payload_digest(
        kind=kind,
        target_user_id=target_user_id,
        payload=payload,
        expires_at=expires_at,
    ):
        return True
    return stored_hash == legacy_payload_digest(payload)


# ---------- 不变量 ----------


def _target_user(conn: sqlite3.Connection, target: User | None) -> User:
    fresh = users_dao.get(conn, target.id) if target is not None else None
    if fresh is None:
        raise DutyError("目标账号不存在")
    return fresh


def _assert_not_self(actor: User, target: User, action: str) -> None:
    if actor.id == target.id:
        raise DutyError(f"不能{action}自己的账号")


def _assert_role_can_be_assigned(
    conn: sqlite3.Connection, target: User, role_code: str
) -> None:
    """授予职责的前置校验（申请时与执行时各跑一次）。"""
    if role_code not in rbac.GLOBAL_ROLES:
        raise DutyError(f"未知的全局职责：{role_code}")
    fresh = _target_user(conn, target)
    if not fresh.enabled:
        raise DutyError("目标账号已停用，不能授予全局职责")
    if not roles_dao.has_active_mfa(conn, fresh.id):
        raise DutyError("目标账号尚未完成组合鉴别绑定，不能授予全局职责")
    existing = roles_dao.current(conn, fresh.id)
    if existing == role_code:
        return  # 幂等：同一职责重复授予不报错
    if existing is not None:
        raise DutyError("该账号已持有另一项全局职责；请先走撤销审批，再授予新职责")
    if role_code == "audit_admin":
        conflicting = set(grants.roles_of(conn, fresh.id).values()) & _AUDIT_CONFLICT_ROLES
        if conflicting:
            raise DutyError("审计管理员不得兼任项目 operator/project_admin，请先收回项目角色")


def _assert_role_can_be_revoked(
    conn: sqlite3.Connection, target: User, role_code: str
) -> None:
    """撤销/停用/删除的最后一名有效人员守卫（申请时与执行时各跑一次）。"""
    fresh = _target_user(conn, target)
    if roles_dao.current(conn, fresh.id) != role_code:
        raise DutyError("目标账号当前不持有该全局职责")
    if roles_dao.is_valid_holder(conn, fresh.id, role_code) and (
        roles_dao.count_valid(conn, role_code, exclude_user_id=fresh.id) == 0
    ):
        raise DutyError(
            "不能移除最后一名有效的该职责人员；请先补充并验证另一名管理人员，"
            "或走受控离线恢复流程"
        )


def project_role_conflict(
    conn: sqlite3.Connection, user_id: str, role_code: str
) -> str:
    """项目角色授予的互斥检查；返回中文原因（空串 = 允许）。

    唯一规则来自 PRD v4 §5.1：审计管理员不得兼任项目 operator/project_admin（viewer 允许）。
    """
    if (
        role_code in _AUDIT_CONFLICT_ROLES
        and roles_dao.current(conn, user_id) == "audit_admin"
    ):
        return "审计管理员不得兼任项目 operator/project_admin，请先撤销全局职责"
    return ""


def _assert_management_account(conn: sqlite3.Connection, target: User) -> str:
    """管理职责账号的启停/删除：目标必须持有全局职责，返回其 role_code。"""
    fresh = _target_user(conn, target)
    role_code = roles_dao.current(conn, fresh.id)
    if role_code is None:
        raise DutyError("目标账号不是管理职责账号，普通账号请直接在用户管理页操作")
    return role_code


# ---------- 申请 ----------


def _request_payload(kind: str, payload: Mapping[str, object]) -> dict:
    """按 kind 收敛参数：只保留允许的键（未知键直接丢弃，避免"夹带参数"）。"""
    if kind in ("grant_duty", "revoke_duty"):
        role_code = str(payload.get("role_code") or "")
        if role_code not in rbac.GLOBAL_ROLES:
            raise DutyError(f"未知的全局职责：{role_code}")
        return {"role_code": role_code}
    if kind == "identity_policy_change":
        changes = payload.get("changes")
        if not isinstance(changes, Mapping) or not changes:
            raise DutyError("策略变更内容为空")
        clean: dict[str, str] = {}
        for key, value in changes.items():
            if key not in POLICY_KEYS:
                raise DutyError(f"不支持的策略项：{key}")
            low, high = mfa.POLICY_RANGES[key]
            try:
                number = int(value)
            except (TypeError, ValueError):
                raise DutyError(f"策略项 {key} 必须是整数") from None
            if not low <= number <= high:
                raise DutyError(f"策略项 {key} 超出允许范围（{low}–{high}）")
            clean[key] = str(number)
        return {"changes": clean}
    return {}


def request(
    conn: sqlite3.Connection,
    *,
    actor: User,
    kind: str,
    target: User | None,
    payload: Mapping[str, object] | None = None,
    note: str = "",
    ip: str = "",
    now: datetime | None = None,
) -> approvals_dao.ApprovalRow:
    """发起审批申请；同一 (kind, target, 参数摘要) 的 pending 申请幂等返回既有行。

    **能力校验有两道**：路由依赖是第一道（快速失败、统一 404），本函数按实时职责再判一次
    （第二道纵深，CLI/服务层调用也绕不过）。业务不变量（目标/职责/最后一人/两两不同）
    只在这里实现，离线入口复用同一套校验。
    """
    if kind not in approvals_dao.KINDS:
        raise DutyError(f"未知的审批类型：{kind}")
    required = _REQUEST_CAPABILITY.get(kind)
    if required is not None and not _actor_can(conn, actor, required):
        raise DutyError(f"缺少能力：{required.value}")
    payload = dict(payload or {})
    clean = _request_payload(kind, payload)
    moment = now or datetime.now().astimezone()
    expires_at = approvals_dao.expires_at_for(moment)
    target_id = target.id if target else ""
    digest = payload_digest(
        kind=kind,
        target_user_id=target_id,
        payload=clean,
        expires_at=expires_at,
    )

    if kind in ("grant_duty", "revoke_duty"):
        if target is None:
            raise DutyError("请选择目标账号")
        _assert_not_self(actor, target, "申请变更")
        role_code = clean["role_code"]
        if kind == "grant_duty":
            _assert_role_can_be_assigned(conn, target, role_code)
        else:
            _assert_role_can_be_revoked(conn, target, role_code)
    elif kind in ("disable_user", "enable_user", "delete_user"):
        if target is None:
            raise DutyError("请选择目标账号")
        _assert_not_self(actor, target, "申请变更")
        role_code = _assert_management_account(conn, target)
        if kind in ("disable_user", "delete_user"):
            # 停用与删除都会让职责失效（删除走 user 的 CASCADE）——同样受"最后一人"约束。
            _assert_role_can_be_revoked(conn, target, role_code)
        elif kind == "enable_user":
            if _target_user(conn, target).enabled:
                raise DutyError("目标账号已是启用状态")
    elif kind == "mfa_reset":
        if target is None:
            raise DutyError("请选择目标账号")
        _assert_not_self(actor, target, "重置")
        # 重置会让目标暂时失去"有效"资格（state=reset）；最后一名有效职责人员的因子恢复
        # 只能走 §5.3 的受控离线流程（PRD v4 §5.3 明确禁止在线批量重置替代）。
        role_code = roles_dao.current(conn, target.id)
        if (
            role_code is not None
            and roles_dao.is_valid_holder(conn, target.id, role_code)
            and roles_dao.count_valid(conn, role_code, exclude_user_id=target.id) == 0
        ):
            raise DutyError(
                "不能重置最后一名有效职责人员的第二因子；请先补充并验证另一名管理人员，"
                "或走受控离线恢复流程"
            )
    elif kind == "identity_policy_change":
        if "changes" not in clean:
            raise DutyError("策略变更内容为空")
    else:  # pragma: no cover - KINDS 已穷举
        raise DutyError(f"未知的审批类型：{kind}")

    # 幂等闸门必须在写锁内：事务外“先查再插”在并发双击时会生成两条 pending。
    target_name = _target_user(conn, target).username if target else ""
    approval_id = secrets.token_urlsafe(18)
    with db.transaction(conn):
        for row in approvals_dao.list_pending_for_target(
            conn, kind=kind, target_user_id=target_id
        ):
            if row.is_expired(now):
                continue
            # 用**既有行自己的 expires_at** 重算摘要：新请求的到期时间必然晚几秒，
            # 拿它去比会让同一逻辑申请永远不幂等。
            if payload_hash_matches(
                row.payload_hash,
                kind=kind,
                target_user_id=target_id,
                payload=clean,
                expires_at=row.expires_at,
            ):
                return row
        row = approvals_dao.create_in_tx(
            conn,
            approval_id=approval_id,
            kind=kind,
            target_user_id=target_id,
            requested_by=actor.id,
            payload_json=json.dumps(clean, ensure_ascii=False, sort_keys=True),
            payload_hash=digest,
            note=note.strip()[:500],
            expires_at=expires_at,
            now=moment,
        )
        audit_dao.record_in_tx(
            conn,
            action="approval_requested",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            detail={
                "kind": kind,
                "target_username": target_name,
                "approval_id": row.id,
                "role_code": clean.get("role_code", ""),
            },
            ip=ip,
            now=moment,
        )
    return row


# ---------- 审批 ----------


def _mark_expired_in_tx(
    conn: sqlite3.Connection,
    row: approvals_dao.ApprovalRow,
    *,
    now: datetime | None,
) -> bool:
    """惰性标记过期并写审计（调用方事务）；行已被别人标记时返回 False。"""
    if not approvals_dao.mark_expired_in_tx(conn, row.id, now=now):
        return False
    audit_dao.record_in_tx(
        conn,
        action="approval_expired",
        user_id="",
        object_type="user",
        object_id=row.target_user_id,
        detail={
            "kind": row.kind,
            "target_username": "",
            "approval_id": row.id,
            "role_code": str(row.payload.get("role_code") or ""),
        },
        now=now,
    )
    return True


def expire_overdue(conn: sqlite3.Connection, *, now: datetime, batch_size: int = 500) -> int:
    """定期终结到期申请，每批状态与审计在同一事务提交。"""
    total = 0
    while True:
        with db.transaction(conn):
            rows = approvals_dao.list_overdue(conn, limit=batch_size, now=now)
            if not rows:
                return total
            total += sum(_mark_expired_in_tx(conn, row, now=now) for row in rows)
        if len(rows) < batch_size:
            return total


def _load_pending(
    conn: sqlite3.Connection, approval_id: str, *, now: datetime | None
) -> approvals_dao.ApprovalRow:
    row = approvals_dao.get(conn, approval_id)
    if row is None:
        raise DutyError("审批申请不存在")
    if row.status == approvals_dao.STATUS_PENDING and row.is_expired(now):
        with db.transaction(conn):
            _mark_expired_in_tx(conn, row, now=now)
        raise DutyError("审批申请已过期，请重新发起")
    return row


def _verify_execution(
    conn: sqlite3.Connection,
    *,
    actor: User,
    row: approvals_dao.ApprovalRow,
) -> dict:
    """执行前复核：摘要、两两不同、实时人员状态。返回收敛后的 payload。"""
    if row.requested_by == actor.id:
        raise DutyError("不能审批自己发起的申请")
    if row.target_user_id and row.target_user_id == actor.id:
        raise DutyError("不能审批涉及自己的申请")
    if not payload_hash_matches(
        row.payload_hash,
        kind=row.kind,
        target_user_id=row.target_user_id,
        payload=row.payload,
        expires_at=row.expires_at,
    ):
        raise DutyError("申请参数与审批版本不一致，请拒绝后重新发起")
    # PRD v4 §5.2：执行时复核**实时**人员状态——申请人已停用/失权则不再执行。
    requester = users_dao.get(conn, row.requested_by)
    if requester is None or not requester.enabled:
        raise DutyError("申请人账号已不可用，申请不能执行")
    required = _REQUEST_CAPABILITY.get(row.kind)
    if required is not None and not _actor_can(conn, requester, required):
        raise DutyError("申请人已失去发起该类申请的权限，请拒绝后重新发起")

    target = users_dao.get(conn, row.target_user_id) if row.target_user_id else None
    if row.kind in ("grant_duty", "revoke_duty"):
        if target is None:
            raise DutyError("目标账号已不存在")
        role_code = str(row.payload.get("role_code") or "")
        if row.kind == "grant_duty":
            _assert_role_can_be_assigned(conn, target, role_code)
        else:
            _assert_role_can_be_revoked(conn, target, role_code)
    elif row.kind in ("disable_user", "enable_user", "delete_user"):
        if target is None:
            raise DutyError("目标账号已不存在")
        role_code = _assert_management_account(conn, target)
        if row.kind in ("disable_user", "delete_user"):
            _assert_role_can_be_revoked(conn, target, role_code)
        elif row.kind == "enable_user" and target.enabled:
            raise DutyError("目标账号已是启用状态")
    elif row.kind == "mfa_reset":
        if target is None:
            raise DutyError("目标账号已不存在")
        role_code = roles_dao.current(conn, target.id)
        if (
            role_code is not None
            and roles_dao.is_valid_holder(conn, target.id, role_code)
            and roles_dao.count_valid(conn, role_code, exclude_user_id=target.id) == 0
        ):
            raise DutyError("不能重置最后一名有效职责人员的第二因子，请走受控离线恢复流程")
    elif row.kind == "identity_policy_change":
        if not row.payload.get("changes"):
            raise DutyError("策略变更内容为空")
    return row.payload


def _apply_in_tx(
    conn: sqlite3.Connection,
    *,
    row: approvals_dao.ApprovalRow,
    actor: User,
    moment: str,
    ip: str,
) -> None:
    """在一个事务里执行变更 + 写领域审计（调用方已开事务）。"""
    payload = row.payload
    target_id = row.target_user_id
    target = users_dao.get(conn, target_id) if target_id else None
    target_name = target.username if target is not None else ""

    if row.kind == "grant_duty":
        role_code = str(payload.get("role_code") or "")
        roles_dao.grant_in_tx(
            conn, user_id=target_id, role_code=role_code, granted_by=actor.id
        )
        audit_dao.record_in_tx(
            conn,
            action="global_role_granted",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            detail={
                "role_code": role_code,
                "target_username": target_name,
                "approval_id": row.id,
                "offline": False,
            },
            ip=ip,
        )
    elif row.kind == "revoke_duty":
        role_code = str(payload.get("role_code") or "")
        roles_dao.revoke_in_tx(conn, target_id)
        audit_dao.record_in_tx(
            conn,
            action="global_role_revoked",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            detail={
                "role_code": role_code,
                "target_username": target_name,
                "approval_id": row.id,
                "offline": False,
            },
            ip=ip,
        )
    elif row.kind == "disable_user":
        users_dao.set_enabled_in_tx(conn, target_id, False)
        sessions_dao.revoke_all_in_tx(conn, target_id)
        api_tokens_dao.revoke_all_in_tx(conn, target_id)
        # 领域动作的 detail 形状与直接路由**逐字一致**（enable/disable 为空），
        # 审批关联由紧随其后的 `approval_approved` 行承担——同一动作两种键集会
        # 让下游导出/检索 KeyError（M1 `mfa_bind_started` 先例）。
        audit_dao.record_in_tx(
            conn,
            action="disable_user",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            ip=ip,
        )
    elif row.kind == "enable_user":
        users_dao.set_enabled_in_tx(conn, target_id, True)
        audit_dao.record_in_tx(
            conn,
            action="enable_user",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            ip=ip,
        )
    elif row.kind == "delete_user":
        users_dao.delete_in_tx(conn, target_id)
        audit_dao.record_in_tx(
            conn,
            action="delete_user",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            detail={"username": target_name},
            ip=ip,
        )
    elif row.kind == "mfa_reset":
        # 审批人是重置执行人（reset_by），申请人（安全管理员）随后可以签发重绑许可：
        # issue_permit 的"重置人不得签发"检查因此不会被申请人触发。
        mfa_dao.reset_factor_in_tx(conn, user_id=target_id, reset_by=actor.id, moment=moment)
        sessions_dao.revoke_all_in_tx(conn, target_id)
        api_tokens_dao.revoke_all_in_tx(conn, target_id)
        audit_dao.record_in_tx(
            conn,
            action="mfa_reset",
            user_id=actor.id,
            object_type="user",
            object_id=target_id,
            detail={"target_username": target_name},
            ip=ip,
        )
    elif row.kind == "identity_policy_change":
        _apply_policy_in_tx(conn, payload.get("changes") or {})
        audit_dao.record_in_tx(
            conn,
            action="identity_policy_changed",
            user_id=actor.id,
            object_type="setting",
            object_id="mfa_policy",
            detail={
                "keys": ",".join(sorted((payload.get("changes") or {}).keys())),
                "approval_id": row.id,
            },
            ip=ip,
        )
    else:  # pragma: no cover - KINDS 已穷举
        raise DutyError(f"未知的审批类型：{row.kind}")

    audit_dao.record_in_tx(
        conn,
        action="approval_approved",
        user_id=actor.id,
        object_type="user",
        object_id=target_id,
        detail={
            "kind": row.kind,
            "target_username": target_name,
            "approval_id": row.id,
            "role_code": str(payload.get("role_code") or ""),
        },
        ip=ip,
    )


def approve(
    conn: sqlite3.Connection,
    *,
    actor: User,
    approval_id: str,
    note: str = "",
    ip: str = "",
    now: datetime | None = None,
) -> tuple[approvals_dao.ApprovalRow, bool]:
    """审批并执行；返回 ``(行, 是否此前已执行)``。

    已执行 → 幂等返回 ``(行, True)``；已拒绝/已过期 → :class:`DutyError`。
    """
    if not _actor_can(conn, actor, rbac.Capability.APPROVE_IDENTITY_REQUEST):
        raise DutyError("缺少能力：approve_identity_request")
    row = _load_pending(conn, approval_id, now=now)
    if row.status == approvals_dao.STATUS_EXECUTED:
        return row, True
    if row.status != approvals_dao.STATUS_PENDING:
        raise DutyError("该申请已被拒绝或已过期，不能再次审批")

    moment = now_text(now)
    outcome = "changed"
    with db.transaction(conn):
        # 关键：复核必须在 BEGIN IMMEDIATE 之后。预检（`_load_pending`）与写锁之间
        # 另一个审批可能已经改变了目标职责/有效人数；拿旧快照做最后一人/一人一职责
        # 判断会让两个并发审批同时通过，随后依次执行破坏不变量。
        current = approvals_dao.get(conn, approval_id)
        if current is None:
            outcome = "missing"
        elif current.status == approvals_dao.STATUS_EXECUTED:
            outcome = "already"
        elif current.status != approvals_dao.STATUS_PENDING:
            outcome = "changed"
        elif current.is_expired(now):
            _mark_expired_in_tx(conn, current, now=now)
            outcome = "expired"
        else:
            if not _actor_can(conn, actor, rbac.Capability.APPROVE_IDENTITY_REQUEST):
                raise DutyError("缺少能力：approve_identity_request")
            _verify_execution(conn, actor=actor, row=current)
            if not approvals_dao.mark_executed_in_tx(
                conn,
                approval_id,
                decided_by=actor.id,
                decision_note=note.strip()[:500],
                now=now,
            ):
                # 写锁内状态仍是 pending 却更新失败，只可能是刚好跨过 expires_at；
                # 按过期收尾，不能把一条过期申请执行掉。
                latest = approvals_dao.get(conn, approval_id)
                if latest is not None and latest.status == approvals_dao.STATUS_PENDING:
                    _mark_expired_in_tx(conn, latest, now=now)
                    outcome = "expired"
                else:
                    outcome = "changed"
            else:
                _apply_in_tx(conn, row=current, actor=actor, moment=moment, ip=ip)
                outcome = "executed"

    if outcome == "executed":
        fresh = approvals_dao.get(conn, approval_id)
        assert fresh is not None
        return fresh, False
    if outcome == "already":
        fresh = approvals_dao.get(conn, approval_id)
        if fresh is not None and fresh.status == approvals_dao.STATUS_EXECUTED:
            return fresh, True
        raise DutyError("该申请已被处理，请刷新页面查看结果")
    if outcome == "expired":
        raise DutyError("审批申请已过期，请重新发起")
    if outcome == "missing":
        raise DutyError("审批申请不存在")
    raise DutyError("该申请已被处理，请刷新页面查看结果")


def reject(
    conn: sqlite3.Connection,
    *,
    actor: User,
    approval_id: str,
    note: str = "",
    ip: str = "",
    now: datetime | None = None,
) -> approvals_dao.ApprovalRow:
    """拒绝申请；已执行/已拒绝/已过期都明确报错（不静默成功）。"""
    if not _actor_can(conn, actor, rbac.Capability.APPROVE_IDENTITY_REQUEST):
        raise DutyError("缺少能力：approve_identity_request")
    row = _load_pending(conn, approval_id, now=now)
    if row.status != approvals_dao.STATUS_PENDING:
        raise DutyError("该申请已处理（执行/拒绝/过期），不能再次拒绝")
    if row.requested_by == actor.id:
        raise DutyError("不能审批自己发起的申请")
    if row.target_user_id and row.target_user_id == actor.id:
        raise DutyError("不能审批涉及自己的申请")
    with db.transaction(conn):
        if not approvals_dao.mark_rejected_in_tx(
            conn, approval_id, decided_by=actor.id, decision_note=note.strip()[:500], now=now
        ):
            raise DutyError("该申请已被处理，请刷新页面查看结果")
        target = users_dao.get(conn, row.target_user_id) if row.target_user_id else None
        audit_dao.record_in_tx(
            conn,
            action="approval_rejected",
            user_id=actor.id,
            object_type="user",
            object_id=row.target_user_id,
            detail={
                "kind": row.kind,
                "target_username": target.username if target else "",
                "approval_id": row.id,
                "role_code": str(row.payload.get("role_code") or ""),
            },
            ip=ip,
            now=now,
        )
    fresh = approvals_dao.get(conn, approval_id)
    assert fresh is not None
    return fresh


# ---------- 策略变更 ----------


def policy_changes_are_weaker(
    conn: sqlite3.Connection, changes: Mapping[str, object]
) -> bool:
    """是否包含"向较弱方向"的调整（任一项变弱即需审批）。

    - 挑战有效期 ↑、失败阈值 ↑、锁定时长 ↓ = 更弱；
    - 其余方向（更严）可由安全管理员直接执行。
    """
    current = mfa.policy(conn)
    for key, raw in changes.items():
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return True
        if key == "mfa_challenge_ttl_minutes" and value > current.challenge_ttl_minutes:
            return True
        if key == "mfa_challenge_max_failures" and value > current.challenge_max_failures:
            return True
        if key == "mfa_account_max_failures" and value > current.account_max_failures:
            return True
        if key == "mfa_lock_minutes" and value < current.lock_minutes:
            return True
    return False


def _apply_policy_in_tx(conn: sqlite3.Connection, changes: Mapping[str, object]) -> None:
    for key, value in changes.items():
        if key not in POLICY_KEYS:
            raise DutyError(f"不支持的策略项：{key}")
        conn.execute(
            "INSERT INTO app_setting(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def apply_policy_changes_directly(
    conn: sqlite3.Connection,
    *,
    actor: User,
    changes: Mapping[str, object],
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """更严方向的策略变更：安全管理员直接执行（不生成审批），仍写审计。"""
    clean = _request_payload("identity_policy_change", {"changes": changes})["changes"]
    with db.transaction(conn):
        _apply_policy_in_tx(conn, clean)
        audit_dao.record_in_tx(
            conn,
            action="identity_policy_changed",
            user_id=actor.id,
            object_type="setting",
            object_id="mfa_policy",
            detail={"keys": ",".join(sorted(clean)), "approval_id": ""},
            ip=ip,
            now=now,
        )


# ---------- 离线运维（CLI） ----------


def grant_duty_offline(
    conn: sqlite3.Connection,
    *,
    username: str,
    role_code: str,
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """离线授予职责（宿主机 root 信任域；``granted_by='offline-cli'``）。

    离线通道**不要求目标已绑定 MFA**：首次初始化时还没有任何人能在线审批，
    这正是 PRD §5.3"首次初始化走离线命令"的场景；绑定完成后再启用强制模式。
    """
    if role_code not in rbac.GLOBAL_ROLES:
        raise DutyError(f"未知的全局职责：{role_code}")
    target = users_dao.get_by_username(conn, username)
    if target is None:
        raise DutyError(f"用户不存在：{username}")
    existing = roles_dao.current(conn, target.id)
    if existing is not None and existing != role_code:
        raise DutyError("该账号已持有另一项全局职责；请先 duty-revoke")
    if role_code == "audit_admin":
        conflicting = set(grants.roles_of(conn, target.id).values()) & _AUDIT_CONFLICT_ROLES
        if conflicting:
            raise DutyError("审计管理员不得兼任项目 operator/project_admin，请先收回项目角色")
    with db.transaction(conn):
        roles_dao.grant_in_tx(
            conn, user_id=target.id, role_code=role_code, granted_by="offline-cli", now=now
        )
        audit_dao.record_in_tx(
            conn,
            action="global_role_granted",
            user_id="",
            object_type="user",
            object_id=target.id,
            detail={
                "role_code": role_code,
                "target_username": target.username,
                "approval_id": "",
                "offline": True,
            },
            ip=ip,
            now=now,
        )


def revoke_duty_offline(
    conn: sqlite3.Connection,
    *,
    username: str,
    ip: str = "",
    now: datetime | None = None,
) -> None:
    """离线撤销职责；仍校验最后一名有效职责人员不变量（离线也不能把最后一根柱子拆掉）。"""
    target = users_dao.get_by_username(conn, username)
    if target is None:
        raise DutyError(f"用户不存在：{username}")
    role_code = roles_dao.current(conn, target.id)
    if role_code is None:
        raise DutyError("该账号没有全局职责")
    if roles_dao.is_valid_holder(conn, target.id, role_code) and (
        roles_dao.count_valid(conn, role_code, exclude_user_id=target.id) == 0
    ):
        raise DutyError("不能移除最后一名有效的该职责人员")
    with db.transaction(conn):
        roles_dao.revoke_in_tx(conn, target.id)
        audit_dao.record_in_tx(
            conn,
            action="global_role_revoked",
            user_id="",
            object_type="user",
            object_id=target.id,
            detail={
                "role_code": role_code,
                "target_username": target.username,
                "approval_id": "",
                "offline": True,
            },
            ip=ip,
            now=now,
        )
