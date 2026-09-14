"""项目选择 / 管理对话框（v0.3）。

启动时「先选项目再进主界面」；主界面也可通过「切换项目」再次打开本对话框。
对话框只负责选择与增删改，**不负责切换作用域**——由调用方（main.py / MainWindow）
调用 config.set_active_project 生效，避免对话框带副作用。

约定：
- 项目名可改，slug（目录名与历史报告路径）创建后不变；
- 当前已打开的项目不能在对话框里删除（防止把自己脚下的目录删掉），
  想删它请先切到别的项目。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from iims.core import projects, storage
from iims.ui import icons, theme
from iims.ui.storage_dialog import StorageDialog

__all__ = ["ProjectPickerDialog", "ProjectEditDialog"]


class ProjectEditDialog(QDialog):
    """新建项目（existing=None）或重命名项目（existing 非空）。

    重命名只改显示名，不提供"初始内容"选项（目录已存在）。
    """

    def __init__(self, existing=None, sources=None, parent=None) -> None:
        super().__init__(parent)
        self._existing = existing
        self._sources = list(sources or [])
        self.setWindowTitle("编辑项目" if existing is not None else "新建项目")
        self.setMinimumWidth(480)

        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("例如：中免海南")
        self._customer_edit = QLineEdit()
        self._note_edit = QLineEdit()

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("项目名称：", self._name_edit)
        form.addRow("客户：", self._customer_edit)
        form.addRow("备注：", self._note_edit)

        # 初始内容仅在新建时可选
        self._blank_radio = QCheckBox("空白项目")
        self._seed_radio = QCheckBox("装入全部内置清单（46 个 HTTPS 目标）")
        self._copy_radio = QCheckBox("复制现有项目：")
        self._source_combo = QComboBox()
        for project in self._sources:
            self._source_combo.addItem(project.name, project.slug)
        self._source_combo.setEnabled(False)
        self._blank_radio.setChecked(True)
        # 三个选项互斥：勾选一个即取消其余
        for box in (self._blank_radio, self._seed_radio, self._copy_radio):
            box.toggled.connect(self._sync_initial_options)
        self._copy_radio.toggled.connect(self._source_combo.setEnabled)
        if not self._sources:
            self._copy_radio.setEnabled(False)
            self._copy_radio.setToolTip("还没有可复制的项目")

        initial_row = QVBoxLayout()
        initial_row.setSpacing(6)
        initial_row.addWidget(self._blank_radio)
        initial_row.addWidget(self._seed_radio)
        copy_row = QHBoxLayout()
        copy_row.addWidget(self._copy_radio)
        copy_row.addWidget(self._source_combo, 1)
        initial_row.addLayout(copy_row)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.addLayout(form)
        if existing is None:
            card_layout.addSpacing(6)
            card_layout.addWidget(QLabel("初始内容"))
            card_layout.addLayout(initial_row)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        ok = self._buttons.addButton("保存", QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setProperty("variant", "primary")
        self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(16)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

        if existing is not None:
            self._name_edit.setText(existing.name)
            self._customer_edit.setText(existing.customer)
            self._note_edit.setText(existing.note)

    def _sync_initial_options(self, checked: bool) -> None:
        """保证三个初始内容选项互斥（Qt 的 QCheckBox 本身不互斥）。"""
        sender = self.sender()
        if not checked:
            return
        for box in (self._blank_radio, self._seed_radio, self._copy_radio):
            if box is not sender:
                box.setChecked(False)
        self._source_combo.setEnabled(self._copy_radio.isChecked())

    def collect(self) -> dict:
        """读取当前字段值（不做重名校验，由调用方负责）。"""
        return {
            "name": self._name_edit.text().strip(),
            "customer": self._customer_edit.text().strip(),
            "note": self._note_edit.text().strip(),
            "seed_defaults": self._seed_radio.isChecked(),
            "copy_from": (
                self._source_combo.currentData()
                if self._copy_radio.isChecked() and self._sources
                else None
            ),
        }

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        if not self._name_edit.text().strip():
            QMessageBox.warning(self, "输入有误", "项目名称不能为空")
            return
        super().accept()


class ProjectPickerDialog(QDialog):
    """项目列表：选择进入、新建、重命名、删除。"""

    def __init__(self, parent=None, *, preselect: str | None = None,
                 locked_slug: str | None = None) -> None:
        super().__init__(parent)
        self._locked_slug = locked_slug
        self._projects: list[projects.Project] = []
        self.setWindowTitle("选择项目")
        self.setMinimumSize(520, 460)

        self._list = QListWidget()
        self._list.setAlternatingRowColors(False)
        self._list.itemDoubleClicked.connect(lambda _item: self._open())
        self._list.currentRowChanged.connect(lambda _row: self._refresh_actions())

        self._detail = QLabel("")
        self._detail.setProperty("role", "muted")
        self._detail.setWordWrap(True)

        self._new_btn = QPushButton("新建…")
        self._new_btn.setIcon(icons.button_icon(self._new_btn, "plus"))
        self._new_btn.clicked.connect(self._create)
        self._rename_btn = QPushButton("重命名…")
        self._rename_btn.setIcon(icons.button_icon(self._rename_btn, "edit"))
        self._rename_btn.clicked.connect(self._rename)
        self._delete_btn = QPushButton("删除")
        self._delete_btn.setProperty("variant", "danger")
        self._delete_btn.setIcon(icons.button_icon(self._delete_btn, "trash"))
        self._delete_btn.clicked.connect(self._delete)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        toolbar.addWidget(self._new_btn)
        toolbar.addWidget(self._rename_btn)
        toolbar.addWidget(self._delete_btn)
        toolbar.addStretch(1)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(10)
        card_layout.addLayout(toolbar)
        card_layout.addWidget(self._list, 1)
        card_layout.addWidget(self._detail)

        # 数据存储目录：只读展示 + 可从这里修改（保存后需重启生效）
        self._storage_label = QLabel("")
        self._storage_label.setProperty("role", "muted")
        self._storage_label.setWordWrap(True)
        self._storage_btn = QPushButton("存储目录…")
        self._storage_btn.setIcon(icons.button_icon(self._storage_btn, "folder"))
        self._storage_btn.clicked.connect(self._change_storage_dir)
        storage_row = QHBoxLayout()
        storage_row.setSpacing(8)
        storage_row.addWidget(self._storage_label, 1)
        storage_row.addWidget(self._storage_btn)
        card_layout.addLayout(storage_row)
        self._refresh_storage_label()
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        self._open_btn = self._buttons.addButton("打开项目", QDialogButtonBox.ButtonRole.AcceptRole)
        self._open_btn.setProperty("variant", "primary")
        self._buttons.addButton("退出", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self._open)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(QLabel("请选择要巡检的项目"))
        layout.addWidget(card, 1)
        layout.addWidget(self._buttons)

        self.reload(preselect=preselect)

    # —— 数据存储目录 ——
    def _refresh_storage_label(self) -> None:
        layout = storage.load() or storage.default_layout()
        self._storage_label.setText(f"数据存储：{storage.display_root(layout)}")
        self._storage_label.setToolTip(storage.describe(layout))

    def _change_storage_dir(self) -> None:
        """修改数据存储目录：只保存设置，重启后生效（不在本会话中途换目录）。"""
        current = storage.load() or storage.default_layout()
        dialog = StorageDialog(self, current=current, first_run=False)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        layout = dialog.selected_layout()
        try:
            storage.save(layout)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", f"无法保存数据存储目录设置：{exc}")
            return
        self._refresh_storage_label()
        QMessageBox.information(
            self, "已保存", "数据存储目录已保存，重启程序后生效。"
        )

    # —— 列表与状态 ——
    def reload(self, preselect: str | None = None) -> None:
        """重新读取注册表并刷新列表（保留/应用预选项）。"""
        recovered = False
        self._projects, recovered = projects.load_projects_with_status()
        self._list.clear()
        for project in self._projects:
            item = QListWidgetItem(project.name)
            item.setData(Qt.ItemDataRole.UserRole, project.slug)
            item.setToolTip(project.customer or project.name)
            self._list.addItem(item)

        if not self._projects:
            placeholder = QListWidgetItem("暂无项目，请先「新建…」")
            placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
            self._list.addItem(placeholder)
        else:
            row = 0
            if preselect:
                for index, project in enumerate(self._projects):
                    if project.slug == preselect:
                        row = index
                        break
            self._list.setCurrentRow(row)

        if recovered:
            QMessageBox.warning(self, "配置提示", "项目清单损坏，已备份并重置为空")
        self._refresh_actions()

    def _refresh_actions(self) -> None:
        project = self.selected_project()
        has_selection = project is not None
        self._open_btn.setEnabled(has_selection)
        self._rename_btn.setEnabled(has_selection)
        locked = project is not None and project.slug == self._locked_slug
        self._delete_btn.setEnabled(has_selection and not locked)
        self._delete_btn.setToolTip(
            "当前打开的项目不能在这里删除，请先切换到其他项目" if locked else ""
        )
        if project is None:
            self._detail.setText("")
            return
        targets, instances = projects.count_project_items(project.slug)
        parts = [f"目录：{projects.project_dir(project.slug)}",
                 f"内容：{targets} 个 HTTPS 目标 · {instances} 个数据库实例"]
        if project.customer:
            parts.insert(0, f"客户：{project.customer}")
        if project.note:
            parts.append(f"备注：{project.note}")
        self._detail.setText("\n".join(parts))

    # —— 取值 ——
    def selected_project(self) -> projects.Project | None:
        """当前选中的项目；无选中（占位项）返回 None。"""
        item = self._list.currentItem()
        if item is None or not (item.flags() & Qt.ItemFlag.ItemIsSelectable):
            return None
        slug = item.data(Qt.ItemDataRole.UserRole)
        for project in self._projects:
            if project.slug == slug:
                return project
        return None

    def selected_slug(self) -> str | None:
        project = self.selected_project()
        return project.slug if project else None

    # —— 动作 ——
    def _open(self) -> None:
        if self.selected_project() is None:
            QMessageBox.information(self, "提示", "请先选择一个项目，或新建项目")
            return
        self.accept()

    def _create(self) -> None:
        dialog = ProjectEditDialog(sources=self._projects, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        fields = dialog.collect()
        try:
            created = projects.create_project(**fields)
        except projects.ProjectError as exc:
            QMessageBox.warning(self, "新建失败", str(exc))
            return
        self.reload(preselect=created.slug)

    def _rename(self) -> None:
        project = self.selected_project()
        if project is None:
            return
        dialog = ProjectEditDialog(existing=project, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        fields = dialog.collect()
        try:
            projects.rename_project(project.slug, fields["name"])
        except projects.ProjectError as exc:
            QMessageBox.warning(self, "重命名失败", str(exc))
            return
        self.reload(preselect=project.slug)

    def _delete(self) -> None:
        project = self.selected_project()
        if project is None or project.slug == self._locked_slug:
            return
        typed, ok = QInputDialog.getText(
            self,
            "确认删除",
            f"删除项目会移除它的目标与实例配置。\n请输入项目名称「{project.name}」以确认：",
        )
        if not ok:
            return
        if typed.strip() != project.name:
            QMessageBox.warning(self, "已取消", "输入的项目名称不匹配，未删除")
            return
        delete_reports = (
            QMessageBox.question(
                self,
                "删除报告",
                "是否同时删除该项目的报告文件？\n选择「No」将保留报告。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            == QMessageBox.StandardButton.Yes
        )
        try:
            projects.delete_project(project.slug, delete_reports=delete_reports)
        except projects.ProjectError as exc:
            QMessageBox.warning(self, "删除失败", str(exc))
            return
        self.reload()
