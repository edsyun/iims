#!/usr/bin/env python3
"""v1.1 演示数据灌入：告警记录 + 指标时序（页面框架验收 / 渲染测试用）。

向指定数据目录的 ``iims.db`` 灌入：
- ``alert_records``：覆盖 warning/critical × pending/acknowledged/resolved × 抑制/通知 的组合；
- ``metric_timeseries``：默认 30 天 × 每天 1 个采集点的主机指标（CPU/内存/磁盘/inode）
  与数据库指标（慢 SQL 数 / 连接数），数值带固定随机波动（可复现）。

**绝不默认碰真实用户数据目录**：``--data-dir`` 必须显式传入；项目必须已存在
（``alert_records`` / ``metric_timeseries`` 对 ``project.slug`` 有外键）。表缺失时提示先跑
``iims-server migrate``（metric_timeseries 与 status 列是 migration 0018 新增）。

用法::

    python3 scripts/seed_v11_demo.py --data-dir /tmp/iims-demo --project <slug>
    python3 scripts/seed_v11_demo.py --data-dir /tmp/iims-demo --project <slug> --days 30 --wipe
"""

from __future__ import annotations

import argparse
import random
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

HOST_METRICS = ("cpu_usage", "memory_usage", "disk_usage", "inode_usage")
DB_METRICS = ("slow_sql_count", "connections", "memory_usage", "disk_usage")

#: 演示对象的 scope_id（host_assets / db_instance 的标识与时序数据的 scope_id 一致；
#: db_instance.id 走 uuid 形态，避免与"实例标识必须是 uuid"的页面校验冲突）
DEMO_HOST_IP = "127.0.0.1"
DEMO_DB_ID = "00000000-0000-0000-0000-000000000001"

# 每个指标的 (基准值, 日波动幅度)：让趋势图有"起伏"而不是一条直线
_BASELINES = {
    "cpu_usage": (62.0, 18.0),
    "memory_usage": (71.0, 8.0),
    "disk_usage": (66.0, 1.5),   # 磁盘缓慢增长
    "inode_usage": (43.0, 2.0),
    "slow_sql_count": (12.0, 9.0),
    "connections": (85.0, 30.0),
}


def _check_schema(conn: sqlite3.Connection) -> list[str]:
    """返回缺失的 v1.1 表/列清单（空 = schema 就绪）。"""
    missing: list[str] = []
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    if "metric_timeseries" not in tables:
        missing.append("metric_timeseries 表（migration 0018）")
    if "alert_records" in tables:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(alert_records)").fetchall()}
        if "status" not in cols:
            missing.append("alert_records.status 列（migration 0018）")
    else:
        missing.append("alert_records 表")
    return missing


def _seed_objects(conn: sqlite3.Connection, slug: str, now: datetime) -> None:
    """确保演示对象存在（页面趋势筛选要选主机/实例，光有时序数据不够）。

    主机 ``127.0.0.1`` 与实例 ``demo-mysql-01`` 的 scope_id 与 `_seed_metrics` 一致；
    ``INSERT OR IGNORE``：项目里已有的真实资产不动。
    """
    conn.execute(
        "INSERT OR IGNORE INTO host_assets (scope, ip, type, environment, notes, updated_at) "
        "VALUES (?, '127.0.0.1', 'Linux', 'demo', 'seed_v11_demo 灌入', ?)",
        (slug, now.isoformat(timespec="seconds")),
    )
    conn.execute(
        """INSERT OR IGNORE INTO db_instance
           (id, project_id, name, system, kind, host, port, username, password_enc,
            database, timeout_seconds, enabled, note, created_at, updated_at)
           VALUES (?, ?, '演示 MySQL', 'demo', 'mysql', '127.0.0.1', 3306, '',
                   '', 'demo', 5.0, 0, 'seed_v11_demo 灌入（已停用，不参与巡检）', ?, ?)""",
        (
            DEMO_DB_ID, slug, now.isoformat(timespec="seconds"),
            now.isoformat(timespec="seconds"),
        ),
    )


def _seed_metrics(
    conn: sqlite3.Connection, slug: str, days: int, now: datetime
) -> int:
    """灌时序数据：每天一个采集点，主机 127.0.0.1 + 演示数据库实例各一套。"""
    rng = random.Random(20261105)  # 固定种子：同样命令跑出来同样的曲线
    rows: list[tuple] = []
    start = (now - timedelta(days=days)).date()

    for day_offset in range(days):
        ts = datetime.combine(
            start + timedelta(days=day_offset), datetime.min.time()
        ).replace(hour=10, minute=0, second=0).isoformat(timespec="seconds")
        progress = day_offset / max(1, days - 1)

        for metric in HOST_METRICS:
            base, wobble = _BASELINES[metric]
            drift = progress * wobble * 0.4 if metric == "disk_usage" else 0.0
            value = base + drift + rng.uniform(-wobble, wobble)
            rows.append((slug, "host", DEMO_HOST_IP, metric, round(value, 2), ts))

        for metric in DB_METRICS:
            base, wobble = _BASELINES[metric]
            value = max(0.0, base + rng.uniform(-wobble, wobble))
            rows.append((slug, "db_instance", DEMO_DB_ID, metric, round(value, 2), ts))

    conn.executemany(
        """INSERT INTO metric_timeseries
           (project_id, scope, scope_id, metric_name, metric_value, collected_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        [
            (*row, now.isoformat(timespec="seconds")) for row in rows
        ],
    )
    return len(rows)


def _seed_alerts(conn: sqlite3.Connection, slug: str, now: datetime) -> int:
    """灌告警记录：覆盖级别 × 状态 × 抑制 × 通知的组合。"""
    base = now.replace(microsecond=0)
    cases = [
        # (ip, metric, value, threshold, level, status, notified, suppressed)
        ("127.0.0.1", "disk_usage", 93.5, 85.0, "critical", "pending", True, False),
        ("127.0.0.1", "memory_usage", 88.2, 80.0, "warning", "pending", True, False),
        ("127.0.0.1", "cpu_usage", 74.1, 70.0, "warning", "acknowledged", True, False),
        ("10.0.0.8", "disk_usage", 87.0, 85.0, "critical", "acknowledged", False, False),
        ("10.0.0.8", "memory_usage", 92.7, 80.0, "critical", "resolved", True, False),
        ("127.0.0.1", "disk_usage", 86.1, 85.0, "critical", "resolved", True, True),
        ("10.0.0.8", "inode_usage", 81.3, 80.0, "warning", "pending", False, False),
    ]
    rows = []
    for i, (ip, metric, value, threshold, level, status, notified, suppressed) in enumerate(cases):
        ts = (base - timedelta(hours=3 * i)).isoformat(timespec="seconds")
        rows.append(
            (
                slug, ip, metric, value, threshold, level, ts,
                1 if notified else 0,
                ts if notified else "",
                "email" if notified else "",
                "" if notified else "SMTP 未配置",
                1 if suppressed else 0,
                "窗口内已有告警（同问题 12h 内只告警一次）" if suppressed else "",
                status,
            )
        )
    conn.executemany(
        """INSERT INTO alert_records
           (scope, ip, metric, value, threshold, level, triggered_at,
            notified, notified_at, notify_channel, notify_error,
            suppressed, suppress_reason, status)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        rows,
    )
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="v1.1 演示数据灌入（告警记录 + 指标时序）")
    parser.add_argument("--data-dir", required=True, help="服务端数据目录（含 iims.db），必须显式指定")
    parser.add_argument("--project", required=True, help="目标项目 slug（必须已存在）")
    parser.add_argument("--days", type=int, default=30, help="时序数据天数（默认 30）")
    parser.add_argument(
        "--wipe", action="store_true",
        help="先清掉该项目已有的演示数据（alert_records + metric_timeseries）再灌",
    )
    args = parser.parse_args()

    db_path = Path(args.data_dir) / "iims.db"
    if not db_path.is_file():
        print(f"错误：数据库文件不存在：{db_path}")
        return 1

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        project = conn.execute(
            "SELECT slug FROM project WHERE slug = ?", (args.project,)
        ).fetchone()
        if not project:
            print(f"错误：项目 {args.project!r} 不存在（alert_records 外键要求项目先建好）")
            return 1

        missing = _check_schema(conn)
        if missing:
            print("错误：schema 缺少 v1.1 结构，请先跑 `iims-server migrate`：")
            for m in missing:
                print(f"  - 缺 {m}")
            return 1

        now = datetime.now()
        if args.wipe:
            cur = conn.execute(
                "DELETE FROM alert_records WHERE scope = ?", (args.project,)
            )
            print(f"已清空 {cur.rowcount} 条旧告警记录")
            cur = conn.execute(
                "DELETE FROM metric_timeseries WHERE project_id = ?", (args.project,)
            )
            print(f"已清空 {cur.rowcount} 条旧时序数据")

        n_objects_before = conn.execute(
            "SELECT COUNT(*) FROM host_assets WHERE scope = ?", (args.project,)
        ).fetchone()[0]
        _seed_objects(conn, args.project, now)
        if n_objects_before == 0:
            print("已创建演示对象：主机 127.0.0.1 + 演示 MySQL（已停用）")

        n_metrics = _seed_metrics(conn, args.project, args.days, now)
        n_alerts = _seed_alerts(conn, args.project, now)
        conn.commit()
        print(f"完成：项目 {args.project} 灌入 {n_metrics} 条时序数据 + {n_alerts} 条告警记录")
        print("验证：打开该项目 → 告警管理 / 趋势分析 页面查看效果")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
