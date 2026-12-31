# iims_server/retention.py
"""数据保留策略（B4）：按分级保留天数清理历史表，防止无限增长。

分级保留（与 DevOps 商定的口径，`docs/designs/v1.1-api-spec.md`）：

| 表 | 保留天数 | 理由 |
|---|---|---|
| `metric_timeseries` | 90 | 时序数据，量大，90 天满足趋势分析 |
| `host_metrics` | 90 | 与 metric_timeseries 对齐 |
| `slow_sql_history` | 90 | 慢 SQL 归档，90 天足够回溯 |
| `flink_check` / `flink_metrics` / `zk_metrics` | 90 | Flink 轮次结论与裸指标快照（追加型，v22 起漏登记过——2026-11-11 补上） |
| `rocketmq_check` / `rocketmq_metrics` | 90 | RocketMQ 轮次结论与裸指标快照（同上，0023 起登记） |
| `k8s_check` / `k8s_metrics` | 90 | K8s 轮次命中集与裸指标快照（同上，0024 起登记） |
| `alert_records` | 180 | 告警历史，审计需要更长保留 |
| `inspection_run`（含 `item_result` 级联） | 180 | 巡检轮次记录，合规需求 |
| `audit_log` | 365 | 审计日志，年度保留 |

> `flink_check` / `rocketmq_check` / `k8s_check` 虽带 `run_id` 但**没有外键**（各 migration
> 注释），180 天的轮次清理不会级联带走它们，必须单独登记；90 天后旧轮次的**重建**报告
> 不再含这三类分区（与 `slow_sql_history` 同款取舍），磁盘按日文件不受影响。

**清理时机**：每天凌晨 2:30（低峰期），`scheduler` 注册 cron job 调 :func:`run_retention_cleanup`。

**批量删除**：每批 ``_BATCH_SIZE`` 行、逐批提交，避免 WAL 模式下大 DELETE 长锁阻塞读
（DevOps 给出的批次 SQL 模式）。`item_result` 靠外键 ``ON DELETE CASCADE`` 随
`inspection_run` 一起删，不需要单独清理。

**审计**：每次清理写一条 `audit_log`（action=`cleanup_retention`，detail 记每张表删除行数）。
定时任务没有操作者：`user_id` / `ip` 留空——与 `inspection_run.triggered_by` 同一例外口径
（带 project_id 的行必须凑齐 user_id+ip 的规则**不适用**于 project_id 为空的行）。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta

from . import db, paths
from .dao import audit as audit_dao
from .models import now_text

__all__ = [
    "RETENTION_DAYS",
    "BATCH_SIZE",
    "run_retention_cleanup",
]

logger = logging.getLogger(__name__)

#: 各历史表的保留天数（分级口径，改这里就改全局）。
RETENTION_DAYS: dict[str, int] = {
    "metric_timeseries": 90,
    "host_metrics": 90,
    "slow_sql_history": 90,
    "flink_check": 90,
    "flink_metrics": 90,
    "zk_metrics": 90,
    "rocketmq_check": 90,
    "rocketmq_metrics": 90,
    "k8s_check": 90,
    "k8s_metrics": 90,
    # 日志错误快照（0026，2026-11-13）：90 天足够日志趋势回溯；与 slow_sql_history 同款取舍。
    # run_id 的外键是 ON DELETE CASCADE，但 180 天的轮次清理不会级联带走 90 天的它，必须单独登记。
    "log_error_snapshot": 90,
    # 接口调用分析聚合表（0032，2026-11-17）：每天每个 (source, api) 一行的追加型表，
    # 没有任何外键，漏登记就是只增不减；90 天与其它日志类聚合同档。
    "log_api_daily": 90,
    # 数据同步对账（0033，2026-11-18）：对账轮次与表级明细都是追加型，run 与明细的
    # pair_id 刻意无外键（链路删除后历史可追溯），必须两处都单独登记；90 天与巡检类数据同档。
    "sync_check_run": 90,
    "sync_check_table_result": 90,
    # AI 解读缓存（0034，2026-11-19）：S1 轮次摘要 / S2 告警与待办解读的追加型缓存表，
    # ref_key 对 run_summary 刻意无外键，必须两处登记；90 天与巡检类数据同档
    # （90 天后旧轮次的重建报告不再含 AI 摘要区块，与 flink/rocketmq 分区同款取舍）。
    "ai_interpretation": 90,
    # AI 慢 SQL 优化建议结果（0035，2026-11-19）：追加型，带 (digest,input_hash) 幂等键
    # （rebase 重编号：原 0034 与 ai_interpretation 撞号，让位顺延为 0035。）
    "ai_slow_sql_advice": 90,
    # AI 慢 SQL 告警深度诊断缓存（0037，2026-11-22）：追加型，幂等键
    # (scope,instance_id,digest,input_hash) 含证据面摘要；只缓存 ok 行，90 天同档。
    "ai_slow_sql_diagnosis": 90,
    "alert_records": 180,
    "inspection_run": 180,
    "audit_log": 365,
}

#: 每批删除行数：SQLite WAL 下大 DELETE 会阻塞读，分批提交让读能插进来。
BATCH_SIZE = 1000

#: 审批申请（0041）终止态保留天数。pending 不在此清理——那等于替人做决定。
#: 与 audit_log 同级（365 天），但不并入 `_TABLES`：后者是 90/180 天追加型表的契约。
APPROVAL_RETENTION_DAYS = 365

#: 部署变更历史（v2.1 `deploy_order`，级联带走 deploy_run / deploy_run_log /
#: deploy_run_health / deploy_order_target）保留天数。与 audit_log 同级（365 天），
#: 但不并入 `_TABLES`（同款理由：它是业务单据不是追加型历史表），清理走
#: ``deploy_orders.delete_terminal_older_than`` 专用块；计数只写服务日志、
#: **不并入** `cleanup_retention` 审计 detail 键集。
DEPLOY_ORDER_RETENTION_DAYS = 365


def _batched_delete(
    conn: sqlite3.Connection, sql: str, params: tuple, *, batch_size: int = BATCH_SIZE
) -> int:
    """按 ``DELETE … WHERE id IN (SELECT id … LIMIT ?)`` 模式分批删除，返回总删除行数。

    ``sql`` 必须是 ``DELETE FROM <表> WHERE id IN (SELECT id FROM <表> <条件> LIMIT ?)``
    的模板（含两个 ``?``：截止时间与批次大小）。子查询限定 ``id`` 使每批删除集合固定，
    不会因为行被删掉而跳行。
    """
    total = 0
    while True:
        with db.transaction(conn):
            cursor = conn.execute(sql, (*params, batch_size))
            deleted = cursor.rowcount
        total += deleted
        if deleted < batch_size:
            break
    return total


# 每张表的分批删除 SQL 模板（两个 ``?`` = 截止时间、批次大小）。
# `inspection_run` 的 CASCADE 会带走 `item_result`（外键 ON DELETE CASCADE），
# 所以这里只需要删轮次行本身。
_TABLES: dict[str, str] = {
    "metric_timeseries": (
        "DELETE FROM metric_timeseries WHERE id IN "
        "(SELECT id FROM metric_timeseries WHERE collected_at < ? LIMIT ?)"
    ),
    "host_metrics": (
        "DELETE FROM host_metrics WHERE id IN "
        "(SELECT id FROM host_metrics WHERE collected_at < ? LIMIT ?)"
    ),
    "slow_sql_history": (
        "DELETE FROM slow_sql_history WHERE id IN "
        "(SELECT id FROM slow_sql_history WHERE collected_at < ? LIMIT ?)"
    ),
    "flink_check": (
        "DELETE FROM flink_check WHERE id IN "
        "(SELECT id FROM flink_check WHERE collected_at < ? LIMIT ?)"
    ),
    "flink_metrics": (
        "DELETE FROM flink_metrics WHERE id IN "
        "(SELECT id FROM flink_metrics WHERE collected_at < ? LIMIT ?)"
    ),
    "zk_metrics": (
        "DELETE FROM zk_metrics WHERE id IN "
        "(SELECT id FROM zk_metrics WHERE collected_at < ? LIMIT ?)"
    ),
    "rocketmq_check": (
        "DELETE FROM rocketmq_check WHERE id IN "
        "(SELECT id FROM rocketmq_check WHERE collected_at < ? LIMIT ?)"
    ),
    "rocketmq_metrics": (
        "DELETE FROM rocketmq_metrics WHERE id IN "
        "(SELECT id FROM rocketmq_metrics WHERE collected_at < ? LIMIT ?)"
    ),
    "k8s_check": (
        "DELETE FROM k8s_check WHERE id IN "
        "(SELECT id FROM k8s_check WHERE collected_at < ? LIMIT ?)"
    ),
    "k8s_metrics": (
        "DELETE FROM k8s_metrics WHERE id IN "
        "(SELECT id FROM k8s_metrics WHERE collected_at < ? LIMIT ?)"
    ),
    "log_error_snapshot": (
        "DELETE FROM log_error_snapshot WHERE id IN "
        "(SELECT id FROM log_error_snapshot WHERE collected_at < ? LIMIT ?)"
    ),
    "log_api_daily": (
        "DELETE FROM log_api_daily WHERE id IN "
        "(SELECT id FROM log_api_daily WHERE created_at < ? LIMIT ?)"
    ),
    "sync_check_run": (
        "DELETE FROM sync_check_run WHERE id IN "
        "(SELECT id FROM sync_check_run WHERE started_at < ? LIMIT ?)"
    ),
    "sync_check_table_result": (
        "DELETE FROM sync_check_table_result WHERE id IN "
        "(SELECT id FROM sync_check_table_result WHERE created_at < ? LIMIT ?)"
    ),
    "ai_interpretation": (
        "DELETE FROM ai_interpretation WHERE id IN "
        "(SELECT id FROM ai_interpretation WHERE created_at < ? LIMIT ?)"
    ),
    "ai_slow_sql_advice": (
        "DELETE FROM ai_slow_sql_advice WHERE id IN "
        "(SELECT id FROM ai_slow_sql_advice WHERE created_at < ? LIMIT ?)"
    ),
    "ai_slow_sql_diagnosis": (
        "DELETE FROM ai_slow_sql_diagnosis WHERE id IN "
        "(SELECT id FROM ai_slow_sql_diagnosis WHERE created_at < ? LIMIT ?)"
    ),
    "alert_records": (
        "DELETE FROM alert_records WHERE id IN "
        "(SELECT id FROM alert_records WHERE triggered_at < ? LIMIT ?)"
    ),
    "inspection_run": (
        "DELETE FROM inspection_run WHERE id IN "
        "(SELECT id FROM inspection_run WHERE started_at < ? LIMIT ?)"
    ),
    "audit_log": (
        "DELETE FROM audit_log WHERE id IN "
        "(SELECT id FROM audit_log WHERE at < ? LIMIT ?)"
    ),
}


def run_retention_cleanup(conn: sqlite3.Connection | None = None) -> dict[str, int]:
    """执行一次全量保留清理，返回每张表的删除行数。

    ``conn`` 为空时自己开一条连接（scheduler 调用形态），用完关掉。
    全程 try/except 兜底：清理失败只记日志，**绝不让调度器停摆**（与 `_tick` 同一口径）。
    """
    own_conn = conn is None
    if own_conn:
        conn = db.connect(paths.db_file())
    deleted: dict[str, int] = {}
    try:
        now = datetime.now().astimezone()
        for table, sql in _TABLES.items():
            days = RETENTION_DAYS[table]
            cutoff = now_text(now - timedelta(days=days))
            try:
                deleted[table] = _batched_delete(conn, sql, (cutoff,))
                if deleted[table]:
                    logger.info("保留清理：表=%s 截止=%s 删除=%d 行", table, cutoff, deleted[table])
            except Exception:  # noqa: BLE001 —— 单表失败不拖垮其余表
                logger.exception("保留清理失败：表=%s", table)
                deleted[table] = -1  # -1 = 该表本轮失败（与 0 区分，审计可见）
        # 组合鉴别（M1）：挑战与绑定许可**只删已过期行**，留一天宽限供排障。
        # 刻意不进 `_TABLES`：那是"按天数删历史"的语义，而这两张表是短生命周期状态；
        # 更要紧的是 `user_mfa_factor` / `mfa_recovery_code` **绝不能**被保留任务碰到
        # （它们是认证材料，与账号同生命周期，清掉等于悄悄解绑所有人的第二因子）。
        # 结果**不并入** `deleted`：`cleanup_retention` 的 detail 键集是既有审计契约
        # （`test_server_timeseries_retention` 逐表比对），多出来的键会让契约漂移。
        try:
            from .dao import mfa as mfa_dao

            stale_challenges, stale_permits = mfa_dao.delete_expired(conn)
            if stale_challenges or stale_permits:
                logger.info(
                    "保留清理：MFA 过期挑战=%d 许可=%d",
                    stale_challenges,
                    stale_permits,
                )
        except Exception:  # noqa: BLE001 —— 单表失败不拖垮其余表
            logger.exception("保留清理失败：MFA 过期挑战/许可")
        # 到期先终结并写审计，再清理超过保留期的终态行。计数不并入既有审计键集。
        try:
            from . import global_roles
            from .dao import approvals as approvals_dao

            expired_approvals = global_roles.expire_overdue(conn, now=now)
            if expired_approvals:
                logger.info("保留清理：终结到期审批=%d", expired_approvals)
            approval_cutoff = now_text(now - timedelta(days=APPROVAL_RETENTION_DAYS))
            stale_approvals = approvals_dao.delete_terminal_older_than(
                conn, approval_cutoff
            )
            if stale_approvals:
                logger.info(
                    "保留清理：过期审批=%d 截止=%s",
                    stale_approvals,
                    approval_cutoff,
                )
        except Exception:  # noqa: BLE001 —— 单表失败不拖垮其余表
            logger.exception("保留清理失败：审批申请")
        # v2.1 部署变更历史（设计 §7.4）：只删"有效终态"且超期的需求单（级联带走
        # 运行/日志/健康行），在途订单与未过期单永不删。计数只写服务日志，
        # **不并入** `deleted` —— `cleanup_retention` 的 detail 键集是既有审计契约。
        try:
            from .dao import deploy_orders as deploy_orders_dao

            deploy_cutoff = now_text(now - timedelta(days=DEPLOY_ORDER_RETENTION_DAYS))
            stale_deploy_orders = deploy_orders_dao.delete_terminal_older_than(
                conn, deploy_cutoff
            )
            if stale_deploy_orders:
                logger.info(
                    "保留清理：部署需求单=%d 截止=%s", stale_deploy_orders, deploy_cutoff,
                )
        except Exception:  # noqa: BLE001 —— 单表失败不拖垮其余表
            logger.exception("保留清理失败：部署需求单")
        # 清理本身也进审计（"清理时间、各表删除行数"）；没有操作者，user_id/ip 留空。
        try:
            audit_dao.record(
                conn,
                action="cleanup_retention",
                object_type="retention",
                detail={"deleted": deleted, "retention_days": dict(RETENTION_DAYS)},
            )
        except Exception:  # noqa: BLE001 —— 审计失败不影响清理结果
            logger.exception("保留清理的审计写入失败（已忽略）")
        return deleted
    finally:
        if own_conn:
            conn.close()
