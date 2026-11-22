# iims_server/core/slow_sql_thresholds.py
"""慢 SQL 展示分档：**全站唯一来源**。

为什么放 ``iims_server/core``：``iims_server/core/report.py``（巡检日报）与 ``iims_server``（Web 页）
都要这套分档，而 ``iims_server/core`` **绝不允许 import ``iims_server``**
（AGENTS.md §2 第 1 条）。定义放这里，让两端单向引用
——与 ``iims_server/core/host_thresholds.py`` 同一先例。

三条口径：

1. **青/黄分界不引入新数字**：``SLOW_SQL_WATCH_MS`` 就是采集侧的慢查询兜底阈值
   ``DB_SLOW_SQL_DEFAULT_SECONDS``（1.0s）换算成毫秒。低于它的行正常**不该出现**在明细里。
2. **``5s`` 是唯一新增数字**（``SLOW_SQL_SEVERE_MS``）：1s 以上「用户可感知」，5s 以上「可能触发
   超时 / 连接池耗尽」。按 AGENTS.md §4.4，新增展示阈值必须登记在唯一来源，
   并写进数据库巡检设计文档 §7。
3. **分档只影响展示**：**不参与** ``verdict`` 计算（慢 SQL 不影响实例红黄结论）。

⚠️ ``max_ms`` 在 MySQL 侧是 ``MAX_TIMER_WAIT``，即**实例启动以来累计窗口**内的最慢一次
（AGENTS.md §4.6）：一条历史尖峰会让该 digest **长期挂红**。这正是趋势列存在的意义。
"""

from __future__ import annotations

__all__ = [
    "SLOW_SQL_WATCH_MS",
    "SLOW_SQL_SEVERE_MS",
    "KIND_FINE",
    "KIND_NOTICE",
    "KIND_SEVERE",
    "KIND_UNKNOWN",
    "slow_query_tier",
]

#: 青/黄分界（毫秒）= ``config.DB_SLOW_SQL_DEFAULT_SECONDS``（1.0s）× 1000。
SLOW_SQL_WATCH_MS = 1000.0
#: 黄/红分界（毫秒）。
SLOW_SQL_SEVERE_MS = 5000.0

#: 展示分档词表（页面/报告的青/黄/红/灰由调用方映射到自己的 class）。
KIND_FINE = "fine"
KIND_NOTICE = "notice"
KIND_SEVERE = "severe"
KIND_UNKNOWN = "unknown"


def _number(value) -> float | None:
    """收敛成 float；拿不到 / 不是数 → ``None``（``bool`` 显式排除，它是 ``int`` 子类）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def slow_query_tier(max_ms) -> str:
    """按最慢耗时给出一条慢 SQL 的展示分档。

    ``max_ms`` <= 0 或不可解析 → ``KIND_UNKNOWN``（拿不到 ≠ 0 毫秒；AGENTS.md §4.3）。
    """
    value = _number(max_ms)
    if value is None or value <= 0:
        return KIND_UNKNOWN
    if value >= SLOW_SQL_SEVERE_MS:
        return KIND_SEVERE
    if value >= SLOW_SQL_WATCH_MS:
        return KIND_NOTICE
    return KIND_FINE