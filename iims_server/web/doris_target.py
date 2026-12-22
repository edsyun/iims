# iims_server/web/doris_target.py
"""「挑一个 Doris 实例并解密口令」——日志监控与慢 SQL 实时审计共用。

## 为什么要单独一个模块

两个实时页（`routes_logs` 的日志页、`routes_slow_sql` 的实时审计页）都要做同样三步：
列出项目里**已启用**的 Doris 实例 → 按 id 挑一个（挑不到就回退第一个）→ 解密口令成 core 模型。
这份逻辑里有两个容易写错、且写错后很难发现的点（见 :func:`core_instance` 的文档），
复制一份就等于复制两个坑。所以抽在这里，两侧都只调用、不重写。

名字沿用 `_` 前缀的老名字由各调用方自己决定（`routes_logs` 用别名导入保持调用点不变），
本模块对外只暴露不带下划线的四个函数。

## 口令边界

明文口令只活在返回的 core 模型里，生命周期跟着单次请求的 `pool_for()` 走：
- 不进模板上下文、不进日志、不进 URL、不进 JSON；
- 连接池的 key 是 `host:port/user/database`，**不含口令**（见 `doris_pool.DorisPool.name`）。
"""

from __future__ import annotations

import dataclasses
import sqlite3

from iims_server.core.db_models import DbInstance as CoreDbInstance

from .. import log_query, secretstore
from ..dao import instances as instances_dao
from ..dao.scope import Scope
from ..models import DbInstance, as_core_instance

__all__ = ["doris_instances", "pick_instance", "instance_options", "core_instance"]


def doris_instances(scope: Scope, conn: sqlite3.Connection, slug: str) -> list[DbInstance]:
    """项目里**已启用**的 Doris 实例。

    日志表与审计日志都只存在于 Doris，MySQL / Redis 实例不参与——把它们混进下拉，
    用户选完只会得到一句"连不上"，而真正原因是"这个数据源根本没有审计日志"。
    """
    return [
        item
        for item in instances_dao.list_for_project(scope, conn, slug)
        if item.kind == "doris" and item.enabled
    ]


def pick_instance(rows: list[DbInstance], wanted: str) -> DbInstance | None:
    """按 id 选实例；没指定（或指定的不在本项目）就取第一个。

    **不因"选了个别的项目的实例 id"报 404**：这是只读页面，回退到第一个实例比给人一个
    404 页更合理；越权读取在 `list_for_project` 那一层就已经被 scope 挡住了。
    """
    if not rows:
        return None
    for row in rows:
        if row.id == wanted:
            return row
    return rows[0]


def instance_options(rows: list[DbInstance]) -> list[dict[str, str]]:
    """下拉的展示投影（**不含 `password_enc`**，理由见 `routes_db_tools._instance_options`）。"""
    return [
        {"id": row.id, "name": row.name, "host": row.host, "database": row.database}
        for row in rows
    ]


def core_instance(row: DbInstance, slug: str) -> tuple[CoreDbInstance | None, str]:
    """解密口令 → core 模型。返回 ``(实例, 失败原因)``，**不抛异常**。

    `read_timeout` 必须**大于** `query_timeout`：``open_mysql_connection`` 把
    `instance.timeout_seconds` 同时用作 read_timeout，若它 ≤ 3s，我们会先撞到 socket 超时
    （2013 断链）而看不到 Doris 自己的 `1105 get result timeout`——那样每次超时都会被
    当成断连、丢掉一条好连接。所以这里把过小的超时抬到 `query_timeout + 2`。
    """
    key = secretstore.load_master_key()
    readable, plain_or_reason = secretstore.decrypt_or_reason(
        row.password_enc, key, record_id=row.id, project_id=slug
    )
    if not readable:
        return None, f"数据源口令不可用（{plain_or_reason}），请到「数据库巡检」重新保存口令"
    core = as_core_instance(row, plain_or_reason)
    if core.timeout_seconds <= log_query.QUERY_TIMEOUT_SECONDS:
        core = dataclasses.replace(core, timeout_seconds=log_query.QUERY_TIMEOUT_SECONDS + 2)
    return core, ""
