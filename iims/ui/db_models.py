"""Qt 表格数据模型：按「系统」分组展示数据库巡检列表与巡检结果。

分组视图行的通用机制（分组行插入、只读约束、结果刷新等）由
ui.grouped_table_model.GroupedTableModel 提供，本模块只保留数据库巡检特有的
列定义与逐列渲染，以及「慢 SQL Top10」面板模型。

安全约定：模型不暴露密码列——表格中任何一列都不显示 password。
"""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor

from iims.core.db_models import KIND_LABELS, DbCheck, DbInstance, SlowSqlEntry
from iims.core.slow_sql_format import (
    format_count,
    format_first_seen,
    format_millis,
    format_rows,
)
from iims.ui.grouped_table_model import (
    COLOR_FAIL,
    COLOR_OK,
    COLOR_WARN,
    GroupedTableModel,
    system_of,
)

__all__ = [
    "DbInstanceTableModel",
    "SlowSqlTableModel",
    "SLOW_SQL_COLUMNS",
    "COLUMNS",
    "system_of",
]

# 列顺序：名称 | 类型 | 主机:端口 | 用户名 | 结论 | 耗时(ms) | 关键指标 | 备注
# 说明：故意不含密码列（安全要求，见模块 docstring）。
COLUMNS = [
    "名称", "类型", "主机:端口", "用户名", "结论", "耗时(ms)", "关键指标", "备注",
]

# 「慢 SQL Top10」面板的列：与报告「慢 SQL TopN」表保持同一组字段
SLOW_SQL_COLUMNS = [
    "SQL 模板", "库", "执行次数", "平均耗时", "最大耗时",
    "扫描行数", "返回行数", "首次出现", "最近出现",
]

#: 指标分隔符（与报告分区保持一致的紧凑拼接风格）
_METRIC_SEP = " · "
#: 无指标时的占位符
_METRIC_EMPTY = "-"


class DbInstanceTableModel(GroupedTableModel):
    """数据库巡检列表 + 巡检结果 表格模型（按系统分组）。

    安全约定：模型不暴露密码列——表格中任何一列都不显示 password。
    """

    COLUMNS = COLUMNS
    ROW_KIND = "instance"
    GROUP_NOUN = "实例"

    def __init__(
        self,
        instances: list[DbInstance] | None = None,
        results: dict[str, DbCheck] | None = None,
        parent=None,
    ) -> None:
        super().__init__(instances, results, parent)

    # —— 供界面使用的便捷方法 ——
    def instances(self) -> list[DbInstance]:
        """当前实例列表（原始顺序）。"""
        return self.entries()

    def instance_at(self, row: int) -> DbInstance | None:
        """返回指定视图行对应实例；分组行或越界返回 None。"""
        return self.entry_at(row)

    def set_instances(self, instances: list[DbInstance]) -> None:
        """整体替换实例列表（新增/删除/编辑/启停后调用），并重新分组。"""
        self.set_entries(instances)

    # —— 内部渲染 ——
    def _display_text(self, instance: DbInstance, col: int) -> str:
        check = self._result_of(instance.name)
        if col == 0:
            return instance.name
        if col == 1:
            # 未知类型回退为原始 kind，避免界面出现空白单元格
            return KIND_LABELS.get(instance.kind, instance.kind)
        if col == 2:
            return f"{instance.host}:{instance.port}"
        if col == 3:
            return instance.username
        if check is None:
            # 结果列（结论/耗时/关键指标）在未巡检时留空；备注始终可读
            return instance.note if col == 7 else ""
        if col == 4:
            return "正常" if check.is_ok() else "异常"
        if col == 5:
            return "" if check.elapsed_ms is None else f"{check.elapsed_ms:.0f}"
        if col == 6:
            return _format_metrics(check)
        if col == 7:
            return instance.note
        return ""

    def _tooltip_text(self, instance: DbInstance, col: int) -> str | None:
        """单元格悬浮提示：主要为「关键指标」列提供慢 SQL TopN 明细。

        表格列宽有限，「慢SQL 3 条（最慢 4.2s）」这类汇总看不出是哪些语句慢，
        因此把明细挂在悬浮提示上（详情对话框属于后续增强，不在本次范围）。
        无内容可补充时返回 None，由 Qt 决定不显示提示。
        """
        check = self._result_of(instance.name)
        if check is None:
            return instance.note or None
        if col == 6 and check.slow_queries:
            return _format_slow_sql_tip(check)
        if col == 7 and instance.note:
            return instance.note
        return None

    def _row_color(self, name: str) -> QColor | None:
        """按结论返回行背景色：未巡检 None；fail 红；ok 有预警黄、否则绿。"""
        check = self._result_of(name)
        if check is None:
            return None
        if not check.is_ok():
            return COLOR_FAIL
        return COLOR_WARN if check.has_warning() else COLOR_OK


def _format_metrics(check: DbCheck) -> str:
    """把 check.metrics 紧凑拼接为一行文本（如「连接 42/100 · 容量 3.2 GB」）。

    值已由 checker 格式化为可读字符串；空指标显示占位符「-」。
    """
    if not check.metrics:
        return _METRIC_EMPTY
    return _METRIC_SEP.join(f"{k} {v}" for k, v in check.metrics.items())


def _format_slow_sql_tip(check: DbCheck) -> str:
    """慢 SQL TopN 的悬浮提示文本（多行纯文本）。

    各数据库可得指标不同（Doris 审计日志没有平均耗时与返回行数），故只拼接
    可得的字段，并用「来源」标注数据源与口径。
    """
    lines = ["慢 SQL TopN："]
    for index, entry in enumerate(check.slow_queries, start=1):
        lines.append(f"{index}. {_slow_sql_tip_summary(entry)}")
        lines.append(f"   {entry.sql_template}")
    return "\n".join(lines)


def _slow_sql_tip_summary(entry) -> str:
    """单条慢 SQL 的一行摘要：只展示实际采集到的指标。"""
    parts: list[str] = []
    if entry.avg_ms > 0:
        parts.append(f"{format_millis(entry.avg_ms)} 均")
    parts.append(f"{format_millis(entry.max_ms)} 最大")
    if entry.count > 0:
        parts.append(f"{entry.count} 次")
    if entry.rows_examined > 0:
        parts.append(f"扫描 {entry.rows_examined} 行")
    if entry.rows_sent > 0:
        parts.append(f"返回 {entry.rows_sent} 行")
    label = entry.source_label()
    if label:
        parts.append(f"来源 {label}")
    return "· ".join(parts)


class SlowSqlTableModel(QAbstractTableModel):
    """「慢 SQL Top10」面板的表格模型：展示**单个实例**的慢 SQL 明细。

    数据来自 `DbCheck.slow_queries`（MySQL 按平均耗时降序、Doris 按最慢耗时降序，
    均由采集侧按 TOP_N=10 截断），本模型只负责展示，不做排序与截断——
    采集器返回几条就展示几条，避免界面与报告出现两套口径。

    「-」统一表示该数据库不提供该项指标（如 Doris 审计日志没有平均耗时与返回行数）。
    """

    def __init__(self, entries: list[SlowSqlEntry] | None = None, parent=None) -> None:
        super().__init__(parent)
        self._entries: list[SlowSqlEntry] = list(entries or [])

    # —— 行/列/头 ——
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802 - Qt 命名
        return 0 if parent.isValid() else len(self._entries)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802 - Qt 命名
        return 0 if parent.isValid() else len(SLOW_SQL_COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(SLOW_SQL_COLUMNS):
            return SLOW_SQL_COLUMNS[section]
        return None

    def flags(self, index):  # noqa: N802 - Qt 命名
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        # 只读展示：允许选中以便复制 SQL
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if not index.isValid() or not (0 <= index.row() < len(self._entries)):
            return None
        entry = self._entries[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return _slow_sql_cell(entry, index.column())
        # SQL 模板列宽有限，悬浮显示完整语句
        if role == Qt.ItemDataRole.ToolTipRole:
            return entry.sql_template or None
        return None

    # —— 数据装载 ——
    def entries(self) -> list[SlowSqlEntry]:
        """当前展示的明细（原始顺序）。"""
        return list(self._entries)

    def set_entries(self, entries: list[SlowSqlEntry] | None) -> None:
        """整体替换明细（切换实例或新一轮巡检开始时调用）。"""
        self.beginResetModel()
        self._entries = list(entries or [])
        self.endResetModel()


def _slow_sql_cell(entry: SlowSqlEntry, col: int) -> str:
    """慢 SQL 单元格文本；不可得的指标统一显示「-」。"""
    if col == 0:
        return entry.sql_template
    if col == 1:
        return entry.schema or _METRIC_EMPTY
    if col == 2:
        return format_count(entry.count)
    if col == 3:
        return format_millis(entry.avg_ms)
    if col == 4:
        return format_millis(entry.max_ms)
    if col == 5:
        return format_rows(entry.rows_examined)
    if col == 6:
        return format_rows(entry.rows_sent)
    if col == 7:
        return format_first_seen(entry.first_seen)
    if col == 8:
        return format_first_seen(entry.last_seen)
    return ""
