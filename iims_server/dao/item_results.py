# iims_server/dao/item_results.py
"""`item_result` 表 DAO（S3+）：每轮巡检的**逐项结果**与快照。

**为什么要有这张表**（v1.0 §8.1 的原始要求）：`GET /runs/{id}/report` 必须
「**从 DB 重建**后渲染，永久有效」。报告文件是按 `<项目名>_<日期>.html` 落盘的
（与桌面端一致的"每天覆盖"），同一天跑两轮时第一轮的 `report_path` 指向的正是被覆盖后的
内容 —— 通知说"异常 2 项"、点开却是"正常"。逐项结果落库之后，"那一轮的报告"才是
**不可变**的。

表形状（见 `migrations._M0010_ITEM_RESULT`）：

- 一行 = 该轮的一个检查项（HTTP 检查项 / 数据库实例各一行），`kind` ∈ ``http`` / ``db``；
- ``kind='hosts'`` 的单行是**快照**：`detail_json` 放该轮采集到的主机指标摘与失败原因
  （报告的主机分区要靠它重建；不为它单开一张只有一个用途的表）；
- ``detail_json`` 放类型特有的字段（状态码、证书、指标、慢 SQL……），
  ``verdict`` 冗余成列，便于将来按结论查询（轮次历史 / 连续失败升级告警）。

约定：写函数由**执行器**调用（已经内部许可），所以与 `inspection_runs` 一样**不接 scope**；
读函数只有执行器 / 调度器用得到，也不对外暴露行级过滤（轮次的可见性由
`inspection_runs.get(scope, …)` 决定——**先验轮次、再取结果**，别在这里重做一遍权限）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from typing import Any, Iterable

from .. import db

__all__ = ["HOSTS_KIND", "replace_for_run", "list_for_run", "snapshot_for_run", "delete_for_run"]

#: 快照行的 `kind`：该轮的主机指标摘 / 采集失败原因（报告主机分区的重建数据）。
HOSTS_KIND = "hosts"


def replace_for_run(
    run_id: int,
    rows: Iterable[dict[str, Any]],
    *,
    conn: sqlite3.Connection,
) -> None:
    """**整体替换**某一轮的全部结果行（先删后插，同一事务）。

    为什么不是"逐条 upsert"：一轮的结果要么整批在、要么整批不在（重建/重跑都按轮次为单位），
    整体替换既没有"半新半旧"的中间态，也不需要维系行身份。重跑同一 `run_id` 的场景只有
    "迁移/补救"，那时整批覆盖正是想要的行为。

    Args:
        run_id: 轮次 id（外键 → ``inspection_run(id)`` ON DELETE CASCADE）。
        rows: ``{"kind","ordinal","name","system","verdict","elapsed_ms","detail"}``；
            ``detail`` 会被 `json.dumps(..., ensure_ascii=False)` 成 ``detail_json``
            （报表里全是中文，转义成 ``\\uXXXX`` 会让人没法排查）。
    """
    rows = list(rows)
    with db.transaction(conn):
        conn.execute("DELETE FROM item_result WHERE run_id = ?", (run_id,))
        conn.executemany(
            "INSERT INTO item_result(run_id, kind, ordinal, name, system, verdict, "
            "elapsed_ms, detail_json) VALUES (?,?,?,?,?,?,?,?)",
            [
                (
                    run_id,
                    row["kind"],
                    int(row.get("ordinal") or 0),
                    row.get("name") or "",
                    row.get("system") or "",
                    row.get("verdict") or "",
                    row.get("elapsed_ms"),
                    json.dumps(row.get("detail") or {}, ensure_ascii=False),
                )
                for row in rows
            ],
        )


def list_for_run(run_id: int, *, conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """某一轮的结果行（按写入顺序 ``ordinal, id``）。**不**做权限过滤（见模块说明）。"""
    return list(
        conn.execute(
            "SELECT * FROM item_result WHERE run_id = ? ORDER BY ordinal, id", (run_id,)
        ).fetchall()
    )


def snapshot_for_run(
    run_id: int, *, kind: str = HOSTS_KIND, conn: sqlite3.Connection
) -> dict[str, Any] | None:
    """取某一轮的**快照行**并还原成 dict；没有这一行返回 ``None``。

    ``None`` 与"空 dict"是两件事：前者 = 这一轮没有快照（老轮次 / 巡检时没采主机），
    后者 = 有快照但内容为空。报告重建要靠这个区别决定"要不要渲染主机分区"。
    """
    row = conn.execute(
        "SELECT detail_json FROM item_result WHERE run_id = ? AND kind = ? ORDER BY id LIMIT 1",
        (run_id, kind),
    ).fetchone()
    if row is None:
        return None
    return json.loads(row["detail_json"] or "{}")


def delete_for_run(run_id: int, *, conn: sqlite3.Connection) -> None:
    """删掉某一轮的结果行（外键 CASCADE 其实会兜住，这里给"显式清理"一个入口）。"""
    with db.transaction(conn):
        conn.execute("DELETE FROM item_result WHERE run_id = ?", (run_id,))
