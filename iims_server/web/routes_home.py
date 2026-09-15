# iims_server/web/routes_home.py
"""首页。

S1 的首页是**真实的"我的权限概览"**：我被授权了哪些项目、每个项目是什么角色；
超管另加一行系统规模统计。S2 起这里会补上"今天跑过没有/失败项/下次调度"。
（``/me``、``/about`` 属 Task 14，本任务不建。）
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request

from .. import rbac
from ..dao import audit as audit_dao
from ..dao import memberships as grants
from ..dao import users as users_dao
from ..models import User
from . import deps
from .rendering import render

__all__ = ["router"]

router = APIRouter()


@router.get("/")
def index(
    request: Request,
    user: User = Depends(deps.get_current_user),
    roles: dict[str, str] = Depends(deps.get_roles),
    capabilities=Depends(deps.get_capabilities),
    conn: sqlite3.Connection = Depends(deps.get_conn),
):
    my_grants = [
        {"project_id": project_id, "role_code": role, "role_label": rbac.ROLE_LABELS.get(role, role)}
        for project_id, role in sorted(roles.items())
    ]
    summary = None
    if user.is_superadmin:
        summary = {
            "users": users_dao.count(conn),
            "grants": len(grants.list_all(conn)),
            "audit": audit_dao.count(conn),
        }
    return render(
        request,
        "index.html",
        user=user,
        my_grants=my_grants,
        summary=summary,
        capabilities=capabilities,
        active="home",
    )
