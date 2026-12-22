# iims_server/dao/alert_snapshots.py
"""`alert_slow_sql_snapshot` 表 DAO（迁移 0037）：slow_sql_count 告警的明细快照。

**快照语义**：只在告警记录**未被抑制**落库（= 新开一个抑制窗口）时写一行，
entries 是当轮 `check.slow_queries` 的 JSON 序列化——之后同一问题的后续触发只产生
suppressed 记录，不重复写快照（与 `notified_at` 抑制记录同口径）。

`alert_id` 主键 + FK `ON DELETE CASCADE`：告警行被保留清理（180 天）删掉时快照随行
级联消失，**刻意不单独登记 retention**（与 item_result 随 inspection_run 级联同思路）。

读路径在路由层调用（告警详情页），scope 第一参数并 join `alert_records` 复核——
即使 alert_id 被猜出来，跨项目也拿不到内容（与 `get_by_id` 同款存在性口径）。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from ..db import transaction
from ..models import now_text
from .scope import Scope

__all__ = ["save_snapshot", "get_snapshot"]


def save_snapshot(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
    entries: list[dict[str, Any]],
    *,
    now: datetime | None = None,
) -> None:
    """为一条未抑制的 slow_sql_count 告警写入当轮明细快照（幂等：主键即 alert_id）。"""
    scope.require(project_id)
    with transaction(conn):
        conn.execute(
            """INSERT OR IGNORE INTO alert_slow_sql_snapshot
               (alert_id, entries, created_at) VALUES (?, ?, ?)""",
            (alert_id, json.dumps(entries, ensure_ascii=False, default=str),
             now_text(now)),
        )


def get_snapshot(
    scope: Scope,
    conn: sqlite3.Connection,
    project_id: str,
    alert_id: int,
) -> list[dict[str, Any]] | None:
    """取告警的明细快照；没有快照行返回 ``None``（历史告警，转「不可得」文案）。

    join `alert_records` 复核 scope：快照表自身没有 scope 列，行级过滤靠父表。
    """
    scope.require(project_id)
    row = conn.execute(
        """SELECT s.entries
           FROM alert_slow_sql_snapshot s
           JOIN alert_records a ON a.id = s.alert_id
           WHERE s.alert_id = ? AND a.scope = ?""",
        (alert_id, project_id),
    ).fetchone()
    if row is None:
        return None
    try:
        entries = json.loads(row["entries"] or "[]")
    except ValueError:
        return []
    return entries if isinstance(entries, list) else []
