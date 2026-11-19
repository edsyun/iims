"""表空间统计的「值 → 文本」格式化（单源）：日报 HTML 与 Web 一览页共用。

与 `slow_sql_format` 同款分工：这里只管「值怎么变文本」，行装配与 markup 由
各端自写——共享 markup 会逼两端迁就最低公分母，共享**逻辑**才是防漂移的关键。

语义约定（AGENTS.md §4 第 3 条 / `TableStatEntry` 三态）：
- ``None`` 表示"取不到"（引擎不提供 / 列为 NULL / detail_json 往返坏形状）→「-」；
- ``0`` 是真实测量值 → 照常显示（「0.00」/「0」，绝不渲染成「-」冒充不可得）。
"""

from __future__ import annotations

__all__ = ["BYTES_PER_MB", "format_mb", "format_table_rows", "total_bytes"]

#: 字节 → MB 的换算基数（1024² ；明细表列头写「(MB)」，两位小数）。
BYTES_PER_MB = 1048576


def format_mb(value) -> str:
    """字节 → MB 文本（两位小数）。None / 非数值（含 bool）→「-」。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value / BYTES_PER_MB:.2f}"
    return "-"


def format_table_rows(value) -> str:
    """估算行数文本：整数走千分位；None / 非数值 →「-」。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return f"{value:,}"
    return "-"


def total_bytes(data_bytes, index_bytes):
    """总占用 = 数据 + 索引（与「数据容量」同口径）；任一取不到 → None →「-」。"""
    if isinstance(data_bytes, (int, float)) and not isinstance(data_bytes, bool) \
            and isinstance(index_bytes, (int, float)) and not isinstance(index_bytes, bool):
        return data_bytes + index_bytes
    return None
