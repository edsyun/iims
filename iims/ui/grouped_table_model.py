"""按「系统」分组的只读表格模型基类。

HTTP 目标列表（ui/ui_models.py）与数据库巡检列表（ui/db_models.py）的视图行结构
完全一致，因此把这段共用机制收敛到本模块，避免两份实现各自漂移：

- 名称约定为「系统名-项目名」，以第一个 '-' 之前的部分作为系统名（core.models.system_of）；
- 按系统首次出现顺序，在每个系统前插入一条**分组行**（仅首列显示系统名与实时统计），
  随后是该系统的数据行；
- 分组行只显示、不可选中，避免误触「编辑/删除/停用」。

子类只需提供列定义（`COLUMNS`）、数据行的行类型标记（`ROW_KIND`）、分组行量词
（`GROUP_NOUN`），以及逐列的显示文本（`_display_text`）、行背景色（`_row_color`），
可选覆盖悬浮提示（`_tooltip_text`）。子类共用的颜色常量也在此统一定义。
"""

from __future__ import annotations

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QColor, QFont

from iims.core.models import system_of

__all__ = ["GroupedTableModel", "system_of"]

# 结论背景色：正常 绿 / 异常 红 / 预警 黄（verdict=ok 且带预警）
COLOR_OK = QColor("#DFF0D8")
COLOR_FAIL = QColor("#F2DEDE")
COLOR_WARN = QColor("#FCF8E3")
# 分组行背景/前景色
COLOR_GROUP_BG = QColor("#E8EDF5")
COLOR_GROUP_FG = QColor("#1F2A44")

# 视图行类型标记：分组行固定为 ROW_GROUP，数据行由子类的 ROW_KIND 指定
ROW_GROUP = "group"


class GroupedTableModel(QAbstractTableModel):
    """按系统分组的只读表格模型基类（模板方法：通用机制在此，逐列渲染交给子类）。"""

    #: 列标题；子类必须覆盖
    COLUMNS: list[str] = []
    #: 数据行的行类型标记；子类必须覆盖
    ROW_KIND: str = "entry"
    #: 分组行统计中的量词（如「项」「实例」）；子类按场景覆盖
    GROUP_NOUN: str = "项"

    def __init__(self, entries=None, results=None, parent=None) -> None:
        super().__init__(parent)
        self._entries: list = list(entries or [])
        # 结果键为数据项名称；同名取最后一次 update_result 的结果（防御）
        self._results: dict = dict(results or {})
        # 视图行：("group", 系统名, 该组数据下标元组) 或 (ROW_KIND, 数据下标, None)
        self._rows: list[tuple[str, object, object]] = []
        self._rebuild_rows()

    # —— 行结构 ——
    def _rebuild_rows(self) -> None:
        """按系统首次出现顺序重建视图行（分组行 + 数据行）。"""
        order: list[str] = []
        groups: dict[str, list[int]] = {}
        for i, entry in enumerate(self._entries):
            system = system_of(entry.name)
            if system not in groups:
                groups[system] = []
                order.append(system)
            groups[system].append(i)
        rows: list[tuple[str, object, object]] = []
        for system in order:
            indices = tuple(groups[system])
            rows.append((ROW_GROUP, system, indices))
            for i in indices:
                rows.append((self.ROW_KIND, i, None))
        self._rows = rows

    # —— 行/列/头 ——
    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802 - Qt 命名
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802 - Qt 命名
        return 0 if parent.isValid() else len(self.COLUMNS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(self.COLUMNS):
            return self.COLUMNS[section]
        return None

    def flags(self, index):  # noqa: N802 - Qt 命名
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        if self.is_group_row(index.row()):
            # 分组行只展示、不可选中，避免被「编辑/删除/停用」
            return Qt.ItemFlag.ItemIsEnabled
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    # —— 数据 ——
    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if not index.isValid() or not (0 <= index.row() < len(self._rows)):
            return None
        kind, first, second = self._rows[index.row()]
        col = index.column()
        if kind == ROW_GROUP:
            return self._group_cell(str(first), second, col, role)
        entry = self._entries[first]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self._display_text(entry, col)
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._tooltip_text(entry, col)
        if role == Qt.ItemDataRole.BackgroundRole:
            return self._row_color(entry.name)
        return None

    def _group_cell(self, system: str, indices, col: int, role):
        """分组行单元格：仅首列有文本，整行统一底色/前景色并加粗。"""
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return self._group_label(system, indices) if col == 0 else ""
        if role == Qt.ItemDataRole.BackgroundRole:
            return COLOR_GROUP_BG
        if role == Qt.ItemDataRole.ForegroundRole:
            return COLOR_GROUP_FG
        if role == Qt.ItemDataRole.FontRole:
            font = QFont()
            font.setBold(True)
            return font
        return None

    # —— 供界面使用的便捷方法 ——
    def entries(self) -> list:
        """当前数据列表（原始顺序）。"""
        return list(self._entries)

    def is_group_row(self, row: int) -> bool:
        """该视图行是否为分组行。"""
        return 0 <= row < len(self._rows) and self._rows[row][0] == ROW_GROUP

    def entry_at(self, row: int):
        """返回指定视图行对应的数据项；分组行或越界返回 None。"""
        if 0 <= row < len(self._rows):
            kind, first, _second = self._rows[row]
            if kind == self.ROW_KIND:
                return self._entries[first]
        return None

    def position_at(self, row: int) -> int:
        """返回指定视图行对应数据项在下标列表中的位置；分组行或越界返回 -1。"""
        if 0 <= row < len(self._rows):
            kind, first, _second = self._rows[row]
            if kind == self.ROW_KIND:
                return int(first)
        return -1

    def find_row(self, name: str) -> int:
        """按名称查找数据项所在视图行；找不到返回 -1。"""
        for r, (kind, first, _second) in enumerate(self._rows):
            if kind == self.ROW_KIND and self._entries[first].name == name:
                return r
        return -1

    def set_entries(self, entries) -> None:
        """整体替换数据列表（新增/删除/编辑/启停后调用），并重新分组。"""
        self.beginResetModel()
        self._entries = list(entries)
        # 已删除/改名的数据项，其旧结果一并丢弃
        names = {e.name for e in self._entries}
        self._results = {k: v for k, v in self._results.items() if k in names}
        self._rebuild_rows()
        self.endResetModel()

    def clear_results(self) -> None:
        """清空巡检结果（新一轮巡检开始前调用）。"""
        if self._results:
            self.beginResetModel()
            self._results = {}
            self.endResetModel()

    def update_result(self, name: str, check) -> None:
        """写入单项结果并通知视图刷新对应行及所在分组行。"""
        row = self.find_row(name)
        if row < 0:
            # 同名数据项已不存在（巡检期间被改名/删除），忽略该陈旧结果
            return
        self._results[name] = check
        self.dataChanged.emit(
            self.index(row, 0),
            self.index(row, len(self.COLUMNS) - 1),
            [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.BackgroundRole],
        )
        group_row = self._group_row_of(row)
        if group_row is not None:
            self.dataChanged.emit(
                self.index(group_row, 0),
                self.index(group_row, 0),
                [Qt.ItemDataRole.DisplayRole],
            )

    # —— 内部渲染 ——
    def _result_of(self, name: str):
        """取某项的巡检结果；未巡检返回 None。"""
        return self._results.get(name)

    def _group_row_of(self, row: int) -> int | None:
        """返回该行所属（上方最近的）分组行行号；不存在返回 None。"""
        for r in range(row, -1, -1):
            if self._rows[r][0] == ROW_GROUP:
                return r
        return None

    def _group_label(self, system: str, indices) -> str:
        """分组行文本：系统名 + 数量，已有结果时附带正常/异常统计。"""
        idxs = tuple(indices or ())
        checks = [self._result_of(self._entries[i].name) for i in idxs]
        done = [c for c in checks if c is not None]
        if not done:
            return f"{system}（{len(idxs)} {self.GROUP_NOUN}）"
        ok = sum(1 for c in done if c.is_ok())
        return (
            f"{system}（{len(idxs)} {self.GROUP_NOUN}"
            f" · 正常 {ok} · 异常 {len(done) - ok}）"
        )

    # —— 子类钩子 ——
    def _display_text(self, entry, col: int) -> str:
        """数据行第 col 列的显示文本；子类必须覆盖。"""
        raise NotImplementedError

    def _row_color(self, name: str) -> QColor | None:
        """数据行背景色：未巡检 None / 正常绿 / 异常红 / 预警黄；子类必须覆盖。"""
        raise NotImplementedError

    def _tooltip_text(self, entry, col: int) -> str | None:
        """数据行悬浮提示文本；默认无提示，子类可覆盖。"""
        return None
