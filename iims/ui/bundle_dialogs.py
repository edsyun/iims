"""项目配置包对话框（v1.0）：导出、口令、导入预览。

三个对话框都只负责**收集输入与展示计划**，不做加解密与落盘——那些在
`core/project_bundle.py`。这样界面层没有副作用，也便于离屏测试。

约定：
- 导出**总是加密**（没有明文导出这条路径），因此口令必填且要二次确认；
- 导入预览里，`project_id` 命中的项目预选「合并」，仅同名或全新的预选「新建」。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from iims.core import project_bundle, projects, report
from iims.ui import icons, theme

__all__ = ["BundleExportDialog", "BundlePassphraseDialog", "BundleImportDialog"]

_BUNDLE_FILTER = "IIMS 配置包 (*.iims.json);;所有文件 (*)"
_MODE_LABELS = {"new": "新建", "overwrite": "覆盖", "merge": "合并"}


def suggested_filename(name: str, *, when: datetime | None = None) -> str:
    """建议的包文件名：`<项目名>_IIMS配置_<日期>.iims.json`（项目名先清洗）。"""
    date = f"{(when or datetime.now().astimezone()):%Y-%m-%d}"
    label = report.safe_name_component(name) or "项目"
    return f"{label}_IIMS配置_{date}.iims.json"


class BundleExportDialog(QDialog):
    """导出配置包：选范围、选文件、设口令、（可选）剥离凭据。"""

    def __init__(self, current=None, all_projects=(), parent=None) -> None:
        super().__init__(parent)
        self._current = current
        self._all = list(all_projects)
        self.setWindowTitle("导出项目配置包")
        self.setMinimumWidth(620)

        # —— 范围 ——
        self._current_radio = QRadioButton(
            f"当前项目：{current.name}" if current is not None else "当前项目（未选中）"
        )
        self._current_radio.setEnabled(current is not None)
        self._all_radio = QRadioButton(f"全部项目（{len(self._all)} 个）")
        self._all_radio.setEnabled(bool(self._all))
        (self._current_radio if current is not None else self._all_radio).setChecked(True)

        # —— 文件路径 ——
        default_name = (
            suggested_filename(current.name) if current is not None else suggested_filename("全部项目")
        )
        self._path_edit = QLineEdit(str(Path.home() / "Documents" / default_name))
        self._path_edit.setMinimumWidth(360)
        browse = QPushButton("浏览…")
        browse.setIcon(icons.button_icon(browse, "folder"))
        browse.clicked.connect(self._browse)
        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        path_row.addWidget(self._path_edit, 1)
        path_row.addWidget(browse)

        # —— 口令 ——
        self._passphrase_edit = QLineEdit()
        self._passphrase_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._confirm_edit = QLineEdit()
        self._confirm_edit.setEchoMode(QLineEdit.EchoMode.Password)

        # —— 凭据 ——
        self._secrets_check = QCheckBox("包含数据库密码与飞书 webhook")
        self._secrets_check.setChecked(True)
        secrets_hint = QLabel(
            "配置包始终加密保存；勾选后密码也随包带走（换机器导入即可直接用）。"
            "取消勾选则剥离凭据，导入后需重新填写。"
        )
        secrets_hint.setProperty("role", "muted")
        secrets_hint.setWordWrap(True)

        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        form.addRow("导出范围：", self._current_radio)
        form.addRow("", self._all_radio)
        form.addRow("保存到：", path_row)
        form.addRow("口令：", self._passphrase_edit)
        form.addRow("确认口令：", self._confirm_edit)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(10)
        card_layout.addLayout(form)
        card_layout.addWidget(self._secrets_check)
        card_layout.addWidget(secrets_hint)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        ok = self._buttons.addButton("导出", QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setProperty("variant", "primary")
        self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

    # —— 交互 ——
    def _browse(self) -> None:
        chosen, _ = QFileDialog.getSaveFileName(
            self, "保存配置包", self._path_edit.text().strip() or str(Path.home()),
            _BUNDLE_FILTER,
        )
        if chosen:
            self._path_edit.setText(chosen)

    def selected_projects(self) -> list[projects.Project]:
        """按当前范围返回要导出的项目。"""
        if self._all_radio.isChecked():
            return list(self._all)
        return [self._current] if self._current is not None else []

    def collect(self) -> dict:
        """读取当前字段值（不做校验）。"""
        return {
            "path": self._path_edit.text().strip(),
            "passphrase": self._passphrase_edit.text(),
            "include_secrets": self._secrets_check.isChecked(),
        }

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        if not self.selected_projects():
            QMessageBox.warning(self, "无法导出", "请选择要导出的项目")
            return
        if not self._path_edit.text().strip():
            QMessageBox.warning(self, "输入有误", "请填写保存路径")
            return
        passphrase = self._passphrase_edit.text()
        if not passphrase:
            QMessageBox.warning(self, "输入有误", "配置包必须设置口令（加密保存）")
            return
        if passphrase != self._confirm_edit.text():
            QMessageBox.warning(self, "输入有误", "两次输入的口令不一致")
            return
        super().accept()


class BundlePassphraseDialog(QDialog):
    """输入配置包口令（最多尝试若干次，由调用方循环控制）。"""

    def __init__(self, parent=None, *, hint: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("输入配置包口令")
        self.setMinimumWidth(420)

        self._passphrase_edit = QLineEdit()
        self._passphrase_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._passphrase_edit.setPlaceholderText("请输入导出时设置的口令")
        self._passphrase_edit.returnPressed.connect(self.accept)

        form = QFormLayout()
        form.addRow("口令：", self._passphrase_edit)

        self._hint = QLabel(hint or "口令丢失后配置包将无法打开，请向提供方索取。")
        self._hint.setProperty("role", "muted")
        self._hint.setWordWrap(True)

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(20, 18, 20, 18)
        card_layout.setSpacing(10)
        card_layout.addLayout(form)
        card_layout.addWidget(self._hint)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        ok = self._buttons.addButton("打开", QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setProperty("variant", "primary")
        self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

    def passphrase(self) -> str:
        return self._passphrase_edit.text()

    def set_hint(self, text: str) -> None:
        self._hint.setText(text)

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        if not self._passphrase_edit.text():
            QMessageBox.warning(self, "输入有误", "口令不能为空")
            return
        super().accept()


class BundleImportDialog(QDialog):
    """导入预览：逐个项目选择「新建 / 覆盖 / 合并」。"""

    def __init__(self, bundle, plans, parent=None) -> None:
        super().__init__(parent)
        self._bundle = bundle
        self._plans = list(plans)
        self._combos: dict[str, QComboBox] = {}
        self.setWindowTitle("导入项目配置包")
        self.setMinimumSize(720, 460)

        source = (
            f"IIMS v{bundle.app_version}" if bundle.app_version
            else (bundle.generated_by or "未知来源")
        )
        summary = (
            # "配置项"而不是"检查项"：条目数含主机资产（服务端导入会写；桌面端不写主机，
            # 桌面端的包本来也不含主机，所以这里对桌面端口径不变）
            f"包内有 {len(bundle.projects)} 个项目、共 {bundle.item_count()} 条配置项"
            f"（来自 {source}，{bundle.generated_at or '时间未知'}）"
        )
        self._summary = QLabel(summary)
        self._summary.setWordWrap(True)

        warnings: list[str] = []
        if bundle.contains_secrets:
            warnings.append("⚠️ 该包含数据库密码与飞书 webhook，请妥善保管")
        if bundle.skipped:
            warnings.append(f"⚠️ 有 {bundle.skipped} 条非法项将被跳过")
        if warnings:
            self._warning = QLabel("\n".join(warnings))
            self._warning.setWordWrap(True)
        else:
            self._warning = QLabel("")
        self._warning.setProperty("role", "muted")

        self._table = QTableWidget(len(self._plans), 4)
        self._table.setHorizontalHeaderLabels(["项目", "检查项", "与现有项目", "处理方式"])
        self._table.verticalHeader().setVisible(False)
        self._table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(1, 110)
        self._table.setColumnWidth(2, 160)
        self._table.setColumnWidth(3, 260)

        for row, plan in enumerate(self._plans):
            self._table.setItem(row, 0, QTableWidgetItem(plan.incoming.name))
            self._table.setItem(row, 1, QTableWidgetItem(
                f"{len(plan.incoming.targets)} / {len(plan.incoming.db_instances)}"
            ))
            self._table.setItem(row, 2, QTableWidgetItem(self._conflict_text(plan)))
            self._table.setCellWidget(row, 3, self._mode_combo(plan))

        card = QFrame()
        card.setObjectName("card")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(16, 14, 16, 14)
        card_layout.setSpacing(10)
        card_layout.addWidget(self._summary)
        card_layout.addWidget(self._warning)
        card_layout.addWidget(self._table, 1)
        theme.add_shadow(card)

        self._buttons = QDialogButtonBox()
        ok = self._buttons.addButton("开始导入", QDialogButtonBox.ButtonRole.AcceptRole)
        ok.setProperty("variant", "primary")
        self._buttons.addButton("取消", QDialogButtonBox.ButtonRole.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 20, 20, 20)
        layout.setSpacing(14)
        layout.addWidget(card)
        layout.addWidget(self._buttons)

    # —— 表格内容 ——
    @staticmethod
    def _conflict_text(plan) -> str:
        if plan.matched is None:
            return "无（全新项目）"
        if plan.match_kind == "id":
            return f"同一项目：{plan.matched.name}"
        return f"同名：{plan.matched.name}"

    def _mode_combo(self, plan) -> QComboBox:
        """每个一行一个下拉；非冲突项目只能新建（禁用）。"""
        combo = QComboBox()
        combo.addItem(_MODE_LABELS["new"], "new")
        if plan.conflict():
            combo.addItem(
                f"覆盖（整组替换；本地独有 {plan.overwrite_removed} 条将被删除）", "overwrite"
            )
            combo.addItem(
                f"合并（新增 {plan.merge_added} / 更新 {plan.merge_updated} / "
                f"保留 {plan.merge_kept}）", "merge",
            )
        else:
            combo.setEnabled(False)
        index = combo.findData(plan.default_mode)
        combo.setCurrentIndex(index if index >= 0 else 0)
        self._combos[plan.key] = combo
        return combo

    # —— 取值 ——
    def selected_modes(self) -> dict[str, str]:
        """每个项目的处理方式：`{plan.key: mode}`。"""
        return {
            key: str(combo.currentData())
            for key, combo in self._combos.items()
        }

    def accept(self) -> None:  # noqa: N802 - 覆写 Qt
        overwrites = [p for p in self._plans
                      if self.selected_modes().get(p.key) == "overwrite"]
        if overwrites:
            names = "、".join(p.incoming.name for p in overwrites)
            answer = QMessageBox.question(
                self, "确认覆盖",
                f"以下项目将被**整组替换**，本地独有的检查项会被删除（会自动备份）：\n\n{names}\n\n"
                "确认继续？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        super().accept()
