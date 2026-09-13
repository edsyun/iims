"""Qt 表格数据模型：按「系统」分组展示目标列表与对应的巡检结果。

分组视图行的通用机制（分组行插入、只读约束、结果刷新等）由
ui.grouped_table_model.GroupedTableModel 提供，本模块只保留 HTTP 目标特有的
列定义与逐列渲染。

数据源为 targets: list[Target] 与 results: dict[str, TargetCheck]，
键为 target.name（新增/编辑由对话框调用方保证不重名；此处对同名
取最后一次 update_result 的结果作为防御）。
"""

from __future__ import annotations

from PySide6.QtGui import QColor

from iims.core.models import Target, TargetCheck
from iims.ui.grouped_table_model import (
    COLOR_FAIL,
    COLOR_OK,
    COLOR_WARN,
    GroupedTableModel,
    system_of,
)

__all__ = ["TargetTableModel", "system_of"]

# 列顺序：名称 | URL | 预期状态 | 结论 | 状态码 | 耗时(ms)
# 说明：DNS、证书到期、备注等字段已从首页列表移除（仍在详情/报告中保留）
COLUMNS = [
    "名称", "URL", "预期状态", "结论", "状态码", "耗时(ms)",
]


class TargetTableModel(GroupedTableModel):
    """目标列表 + 巡检结果 表格模型（按系统分组）。"""

    COLUMNS = COLUMNS
    ROW_KIND = "target"
    GROUP_NOUN = "项"

    def __init__(
        self,
        targets: list[Target] | None = None,
        results: dict[str, TargetCheck] | None = None,
        parent=None,
    ) -> None:
        super().__init__(targets, results, parent)

    # —— 供界面使用的便捷方法 ——
    def targets(self) -> list[Target]:
        """当前目标列表（原始顺序）。"""
        return self.entries()

    def target_at(self, row: int) -> Target | None:
        """返回指定视图行对应目标；分组行或越界返回 None。"""
        return self.entry_at(row)

    def set_targets(self, targets: list[Target]) -> None:
        """整体替换目标列表（新增/删除/编辑/启停后调用），并重新分组。"""
        self.set_entries(targets)

    # —— 内部渲染 ——
    def _display_text(self, target: Target, col: int) -> str:
        check = self._result_of(target.name)
        if col == 0:
            return target.name
        if col == 1:
            return target.url
        if col == 2:
            # expected_status 为 None 显示 2xx，否则显示数字
            return "2xx" if target.expected_status is None else str(target.expected_status)
        if check is None:
            return ""
        if col == 3:
            return "正常" if check.is_ok() else "异常"
        if col == 4:
            return "" if check.http_status is None else str(check.http_status)
        if col == 5:
            return "" if check.elapsed_ms is None else f"{check.elapsed_ms:.0f}"
        return ""

    def _row_color(self, name: str) -> QColor | None:
        """按结论返回行背景色：未巡检 None；ok 绿；fail 红；warning 黄。"""
        check = self._result_of(name)
        if check is None:
            return None
        if not check.is_ok():
            return COLOR_FAIL
        return COLOR_WARN if check.warning else COLOR_OK
